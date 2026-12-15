"""B3 contract: applicable observed hard limits bind without pricing specs."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import allocator
import account_fleet
import quota_pools
import dispatch_flow
import dispatch_registry as registry
import usage_reading
from router_test_support import isolated_router_state


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup)


class ApplicableQuotaTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.accounts=account_fleet.load_accounts(account_fleet.REFERENCES/'accounts.json')
        self.accounts['accounts']={'codex':self.accounts['accounts']['codex']}
        self.accounts['accounts']['codex'].update(verified=True,plan='Plus')
        self.accounts['accounts']['codex']['bundles']={'sol_high':{'provider':'codex','harness':'codex','model':'gpt-6.1-sol','effort':'high'}}
        self.accounts['_discovery']={'accounts':{},'launchers':{}}
        self.assertEqual(list(self.accounts['accounts']['codex']['windows']),['usage'])
        self.bundle={**account_fleet.bundles(self.accounts)['sol_high'],'bundle_id':'sol_high'}
        self.task={'task_id':'quota-contract','parent_agent_id':'parent-a',
                   'objective':'Implement the independent scoped helper change',
                   'work_kind':'code_implementation','difficulty':'hard','expected_hours':0.2,
                   'needs':{'local_only':True,'local_only_reason':'fixture code'}}

    def usage(self, remaining=0, **window):
        return {'read_ok':True,'accounts':{'codex':{'status':'fresh','fetched_at':self.now.isoformat(),
            'windows':[{'id':'usage','remaining_pct_before_reset':95,'observed_remaining_pct':95,
                        'resets_at':(self.now+timedelta(hours=100)).isoformat()},
                       {'id':'five_hour','remaining_pct_before_reset':remaining,
                        'observed_remaining_pct':remaining,'resets_at':(self.now+timedelta(hours=3)).isoformat(),**window}]}}}

    def declare_five_hour(self):
        """An observed window the account does not declare binds launches but has no capacity, so automatic routing needs it
        declared (the plan's community capacity then prices it)."""
        self.accounts['accounts']['codex']['windows']['five_hour']={'hours':5,'launch_min_remaining_pct':5}

    def plan(self, usage):
        return allocator.plan(self.task,usage,self.now,accounts=self.accounts,overrides=[],host_policy_config=None)

    def rejected(self, usage, bundle=None):
        try:
            registry.check_launch_quota(bundle or self.bundle,self.accounts,usage,self.now)
        except ValueError:
            return True
        return False

    def test_missing_five_hour_spec_blocks_then_fresh_recovery_and_alternative_allow(self):
        exhausted=self.usage(0)
        self.assertTrue(self.rejected(exhausted))
        denied=self.plan(exhausted)
        self.assertIn(denied['choice'],(None,'none'))
        recovered=self.usage(80)
        self.assertFalse(self.rejected(recovered))
        self.declare_five_hour()
        self.assertEqual(self.plan(recovered)['selected_bundle']['account'],'codex')
        alternative=copy.deepcopy(self.accounts['accounts']['codex'])
        alternative['bundles']={'other_sol_high':{'provider':'codex','harness':'codex',
                              'model':'gpt-6.1-sol','effort':'high'}}
        self.accounts['accounts']['codex-other']=alternative
        exhausted['accounts']['codex-other']=copy.deepcopy(recovered['accounts']['codex'])
        self.assertEqual(self.plan(exhausted)['selected_bundle']['account'],'codex-other')

    def test_scope_and_explicit_draws_preserve_the_actual_consumed_pool(self):
        cases=[
            ({'id':'five_hour'},None,True),
            ({'id':'five_hour','models':['claude']},None,False),
            ({'id':'weekly_fable'},None,True),
            ({'id':'weekly_fable','models':['fable']},None,False),
            ({'id':'extra','models':['gpt']},None,True),
            ({'id':'extra','models':['claude']},None,False),
            ({'id':'unknown_scope'},None,True),
            ({'id':'five_hour'},[],False),
            ({'id':'five_hour'},['usage'],False),
            ({'id':'five_hour'},['five_hour'],True),
        ]
        for window,draws,blocked in cases:
            with self.subTest(window=window,draws=draws):
                bundle=dict(self.bundle)
                if draws is not None: bundle['draws']=draws
                self.assertEqual(self.rejected(self.usage(0,**window),bundle),blocked)
        # A configured model restriction remains authoritative too.
        self.accounts['accounts']['codex']['windows']['five_hour']={'hours':5,'models':['claude']}
        self.assertFalse(self.rejected(self.usage(0)))

    def test_declared_quota_source_wins_over_the_launcher_named_row(self):
        self.accounts['quota_sources']={'codex':'shared-subscription'}
        usage=self.usage(80)
        usage['accounts']['shared-subscription']=self.usage(0)['accounts']['codex']
        self.assertTrue(self.rejected(usage))
        self.assertIn(self.plan(usage)['choice'],(None,'none'))
        usage['accounts']['shared-subscription']=self.usage(80)['accounts']['codex']
        self.assertFalse(self.rejected(usage))
        self.declare_five_hour()
        self.assertEqual(self.plan(usage)['selected_bundle']['account'],'codex')

    def test_uncertain_or_inactive_telemetry_retains_existing_non_exhaustion_policy(self):
        for change in ({'status':'unknown'},{'status':'stale'},{'stale':True},
                       {'fetched_at':(self.now-timedelta(hours=1)).isoformat()}, {'windows':[]}):
            usage=self.usage(0)
            usage['accounts']['codex'].update(change)
            with self.subTest(change=change): self.assertFalse(self.rejected(usage))
        for remaining in (None,'unknown',float('nan')):
            with self.subTest(remaining=remaining): self.assertFalse(self.rejected(self.usage(remaining)))
        self.assertFalse(self.rejected(self.usage(0,resets_at=(self.now-timedelta(seconds=1)).isoformat())))
        # No spec is invented to price a newly observed hard limit.
        inferred=[spec for wid,spec,_ in quota_pools.applicable_windows(
            self.accounts['accounts']['codex'],self.bundle['model'],self.usage()['accounts']['codex'],
            self.bundle,self.accounts) if wid=='five_hour']
        self.assertEqual(inferred,[{}])

    def test_real_claim_preflight_creates_no_worker_until_a_fresh_recovery(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(__import__('os').environ,
                {'ROUTER_DISPATCH_DB':str(Path(tmp)/'dispatch.sqlite3'),'PASEO_AGENT_ID':''}):
            healthy=self.usage(80)
            decision=registry.issue({'stage':'record','choice':'sol_high','selected_bundle':self.bundle,
                'constraint':'user_override','basis':'Test fixture user selected model'},self.task,self.now)
            launch={'title':'Quota fixture','initialPrompt':'Only the scoped fixture assignment'}
            row=registry.prepare(decision['decision_id'],self.task,launch,healthy,accounts=self.accounts,now=self.now)
            host=Mock()
            with patch.object(account_fleet,'load_accounts',return_value=self.accounts), \
                 patch.object(usage_reading,'usage_snapshot',return_value=self.usage(0)):
                with self.assertRaises(ValueError):
                    dispatch_flow.launch(row['dispatch_id'],'parent-a',host=host,watch_seconds=0)
            host.assert_not_called()  # the only path which could create a worker/process
            self.assertEqual(registry.inspect(row['dispatch_id'])['state'],'prepared')
            snapshot={'id':'same-fixture-worker','provider':'codex','model':self.bundle['model'],
                'status':'running','updatedAt':(self.now+timedelta(seconds=10)).isoformat(),
                'currentModeId':'full-access','thinkingOptionId':'high','labels':row['request']['labels']}
            calls=[]
            def available(request):
                calls.append(request['operation'])
                return {'ok':True,'agent':snapshot}
            with patch.object(account_fleet,'load_accounts',return_value=self.accounts), \
                 patch.object(usage_reading,'usage_snapshot',return_value=healthy):
                started=dispatch_flow.launch(row['dispatch_id'],'parent-a',host=available,watch_seconds=0)
            self.assertEqual(started['state'],'started')
            self.assertEqual(calls.count('create'),1)

    def test_usage_projection_retains_only_valid_observed_model_scopes(self):
        raw={'id':'extra','used_pct':100,'resets_at':(self.now+timedelta(hours=3)).isoformat(),
             'models':['claude'],'unrelated_secret':'never expose'}
        projected=usage_reading.window_state(raw,self.now)
        self.assertEqual(projected['models'],['claude'])
        self.assertNotIn('unrelated_secret',projected)
        for malformed in ('claude',[None],[]):
            self.assertNotIn('models',usage_reading.window_state({**raw,'models':malformed},self.now))


    def test_stale_unstarted_long_window_is_not_treated_as_full_cycle(self):
        import usage_cache
        ag_spec = {
            'provider': 'antigravity',
            'starts_on_first_use': True,
            'plan_usd': {'week': 100.0},
            'windows': {'week': {'hours': 168, 'starts_on_first_use': True}},
        }
        claude_spec = {
            'provider': 'claude',
            'plan_usd': {'five_hour': 10.0, 'seven_day': 100.0},
            'windows': {
                'five_hour': {'hours': 5, 'starts_on_first_use': True},
                'seven_day': {'hours': 168},
            },
        }
        cache_doc = {
            'collected_at': self.now.isoformat(),
            'providers': {
                'antigravity': {
                    'available': True,
                    'fetched_at': self.now.isoformat(),
                    'windows': [{'id': 'week', 'used_pct': 0, 'resets_at': None}],
                },
                'claude': {
                    'available': True,
                    'fetched_at': (self.now - timedelta(minutes=25)).isoformat(),
                    'windows': [
                        {'id': 'five_hour', 'used_pct': 0, 'resets_at': None},
                        {'id': 'seven_day', 'used_pct': 20, 'resets_at': (self.now + timedelta(days=5)).isoformat()},
                    ],
                },
                'antigravity-2': {
                    'available': False,
                    'fetched_at': (self.now - timedelta(days=30)).isoformat(),
                    'windows': [{'id': 'week', 'used_pct': 0, 'resets_at': None}],
                },
            }
        }
        import json
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = Path(tmpdir) / 'usage_cache.json'
            cache_file.write_text(json.dumps(cache_doc), encoding='utf-8')
            snap = usage_reading.usage_snapshot(
                path=cache_file,
                accounts={'antigravity': ag_spec, 'claude': claude_spec, 'antigravity-2': ag_spec},
                now=self.now,
                inventory={'antigravity': {'installed': True}, 'claude': {'installed': True}, 'antigravity-2': {'installed': True}},
            )

        # 1. Fresh all-unstarted account via usage_snapshot is routable.
        ag_obs = quota_pools.cycle_observation(ag_spec['windows']['week'], snap['accounts']['antigravity']['windows'][0], snap['accounts']['antigravity'], self.now, read_failed_ok=True)
        self.assertIsNotNone(ag_obs)
        ag_state = quota_pools.window_state('week', ag_spec['windows']['week'], ag_obs, ag_spec, self.now, 24, account_stale=True)
        self.assertTrue(ag_state['known'])
        self.assertTrue(ag_state['unstarted'])

        # 2. Fresh partial-unstarted 5h short window still deducts in-flight reservations ($9.50 / $10.0 = 95%).
        fh_obs = quota_pools.cycle_observation(claude_spec['windows']['five_hour'], snap['accounts']['claude']['windows'][0], snap['accounts']['claude'], self.now, read_failed_ok=True)
        self.assertIsNotNone(fh_obs)
        fh_state = quota_pools.window_state('five_hour', claude_spec['windows']['five_hour'], fh_obs, claude_spec, self.now, 24, account_stale=False)
        self.assertTrue(fh_state['known'])
        self.assertEqual(fh_state['remaining'], 100.0)

        # 3. 30-day stale reset-less reading is excluded and cannot be revived by expected_reset_at.
        self.assertIsNone(quota_pools.cycle_observation(ag_spec['windows']['week'], snap['accounts']['antigravity-2']['windows'][0], snap['accounts']['antigravity-2'], self.now, read_failed_ok=True))
        stale_state = quota_pools.window_state('week', ag_spec['windows']['week'], None, ag_spec, self.now, 24, account_stale=True, expected_reset_at=self.now + timedelta(hours=12))
        self.assertFalse(stale_state['known'])


if __name__=='__main__':
    unittest.main()
