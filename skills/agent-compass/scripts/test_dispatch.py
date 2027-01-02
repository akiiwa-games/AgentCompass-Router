"""Dispatch lifecycle tests: isolated DB, fake host, no live creation or services."""
import copy
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pytest

import allocator
import account_fleet
import axis_scores
import decision_reading
import provider_inventory
import quota_economy
import quota_pools
import scorer_client
import subscription_cli
import usage_reading
import worker_sessions
import dispatch_flow as flow
import dispatch_registry as registry

from router_test_support import cli_on_path, isolated_router_state, profile, profile_for, temporary_root


def fake_owners(test):
    """The usage reading and subscription CLI a fake-judge roll runs with: the test's usage, this environment, and the
    CLI name itself as its command. The test's usage is the reading held, so a roll decides on it without a live read
    (the reread of a decision is covered by test_decision_reading.py)."""
    stack = ExitStack()
    stack.enter_context(patch.object(usage_reading, 'usage_snapshot', side_effect=lambda *_, **__: test.usage))
    stack.enter_context(patch.object(decision_reading, 'held_is_recent', return_value=True))
    stack.enter_context(patch.object(subscription_cli, 'subscription_env', side_effect=lambda account=None: dict(os.environ)))
    stack.enter_context(patch.object(subscription_cli, 'cli_prefix', side_effect=lambda name: [name]))
    return stack


def roll_judge(test, plan_stage):
    """A fake judge for `roll.run`: `plan_stage` plans an automatic roll; an explicit `--resume` goes through the real
    `route_judge.record_resume` on the worker's bundle, with the task classified as `plan_stage` classifies it."""
    import argparse
    import route_judge

    def classify_pinned(task, args):
        return {'task': dict(task, work_kind=task.get('work_kind', 'code_implementation'),
                             difficulty=task.get('difficulty', 'hard')),
                'scorer': None, 'hours_estimate': None, 'alerts': []}

    def record_resume(args, task, classified, bundle, agent_id):
        with patch.object(account_fleet, 'load_accounts', return_value=test.accounts):
            return route_judge.record_resume(argparse.Namespace(**{'accounts': None, **vars(args)}), task, classified,
                                             bundle, agent_id)

    return planning_judge(plan_stage, classify_pinned=classify_pinned, record_resume=record_resume)


def planning_judge(plan_stage, **more):
    """A fake judge whose `plan_stage` plans a roll; a relaunch plans the stored task (route_judge.plan_task), which
    this fake plans as its plan_stage plans a roll."""
    def plan_task(task, args, unavailable=None):
        return plan_stage({'task': task, 'unavailable': list(unavailable or ())}, args)
    return type('Judge', (), {'plan_stage': staticmethod(plan_stage), 'plan_task': staticmethod(plan_task),
                              **{name: staticmethod(call) for name, call in more.items()}})


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, policy=False)


def test_host_bridge_does_not_open_a_console():
    """The panel's live-model refresh starts the bridge without a Windows console."""
    calls = []

    def launch(args, **kwargs):
        calls.append(kwargs)
        kwargs['stdout'].write(b'{"ok": true}')
        return SimpleNamespace(wait=lambda timeout: None)

    with patch.object(flow.subprocess, 'Popen', side_effect=launch):
        assert flow.host_call({'operation': 'models'})['ok']
    if os.name == 'nt':
        assert calls[0]['creationflags'] & subprocess.CREATE_NO_WINDOW
    else:
        assert calls[0]['creationflags'] == 0


def worker_argv(command):
    """The CLI worker's own argument vector inside roll.cli's launch, which runs it through cli_worker_exit."""
    assert Path(command[3]).name == 'cli_worker_exit.py', command
    return command[5:]


class DispatchTests(unittest.TestCase):
    def test_fast_opt_out_after_record_is_rechecked_at_prepare(self):
        # Rule (fast-modes.md): fast runs only on a verified contract (the Codex service tier here). A contract withdrawn
        # after the record makes prepare launch the decision plain with the note; one withdrawn after prepare is
        # refused at the claim. Neither is launched fast.
        import fast_modes
        selected = {'provider': 'codex', 'account': 'codex', 'model': 'gpt-6-astra', 'effort': 'high', 'fast': True}
        recorded = self.override_decision(effort='high', selected_bundle=selected)
        self.accounts['models']['gpt-6-astra']['fast_capable'] = False
        plain = self.prepare(recorded)
        self.assertFalse(plain['bundle'].get('fast'))
        self.assertEqual(plain['request']['settings']['features'], {'service_tier': 'default'})
        self.assertIn(fast_modes.not_applied('gpt-6-astra has no verified fast mode on codex'), plain['warnings'])
        self.accounts['models']['gpt-6-astra']['fast_capable'] = True
        self.task = dict(self.task, task_id='test-task-claim')
        decision = self.override_decision(effort='high', selected_bundle=selected)
        row = self.prepare(decision)
        self.assertTrue(row['bundle']['fast'])
        self.assertEqual(row['request']['settings']['features'], {'service_tier': 'priority'})
        self.accounts['models']['gpt-6-astra']['fast_capable'] = False
        import usage_reading
        with patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(usage_reading, 'usage_snapshot', return_value=self.usage):
            with self.assertRaisesRegex(ValueError, 'has no verified fast mode on codex'):
                registry.claim(row['request'], parent_id='parent-a', call_id='fixture', now=self.now)
            self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'prepared')
            self.accounts['models']['gpt-6-astra']['fast_capable'] = True
            self.assertEqual(registry.claim(row['request'], parent_id='parent-a',
                                           call_id='fixture', now=self.now)['state'], 'launching')

    def test_prepare_admits_a_named_route_out_of_automatic_routing_and_the_router_never_picks_it(self):
        # Rule (router-internals.md, Pins): the host-policy exclusion is the router's own choice; prepare lifts it for the
        # user's naming (user_override), keeps it for a plan decision, and a refused record is never dispatchable.
        import host_policy
        outside = {'allowed_accounts': [a for a in self.accounts['accounts'] if a != 'claude-lab']}
        with patch.object(host_policy, 'load_policy', return_value=outside):
            named = self.issue(stage='record', choice='constraint', constraint='user_override', basis='User named it')
            self.assertEqual(self.prepare(named)['bundle']['account'], 'claude-lab')
            with self.assertRaisesRegex(registry.CapacityChanged, 'excluded by host policy'):
                self.prepare(self.issue(task=dict(self.task, task_id='automatic')), task=dict(self.task, task_id='automatic'))
            refused = self.issue(stage='record', choice='constraint', constraint='hard_constraint', basis='Project rule',
                                 host_policy_violation={'account': 'claude-lab', 'dispatch_allowed': False},
                                 task=dict(self.task, task_id='project-rule'))
            with self.assertRaisesRegex(ValueError, 'requires a new route'):
                self.prepare(refused, task=dict(self.task, task_id='project-rule'))

    def test_the_full_capacity_rule_holds_automatic_and_project_routes_and_warns_a_route_the_user_named(self):
        """Rule (candidate_eval.renewal_capacity_refusal, owner's answer 2026-11-24): a window whose full capacity is short
        of the work's estimate plus its margin keeps the bundle out of automatic routing and out of a project rule
        (hard_constraint); a route the user named (user_override) launches past it with one warning that states the
        rule's own estimate. Same task, same window, same reading."""
        task = found = None
        for hours in (1, 2, 4, 8, 16, 40, 120):     # the first length of work this window's full capacity cannot hold
            task = dict(self.task, task_id=f'long-work-{hours}', expected_hours=hours)
            task['profile'] = profile_for(task)
            plan = allocator.plan(copy.deepcopy(task), self.usage, self.now, accounts=copy.deepcopy(self.accounts),
                                  host_policy_config={'allowed_accounts': ['claude-lab']}, read_local_state=False)
            row = next(c for c in plan['ranking'] if c['id'] == 'lab_sonnet55_high')
            found = row.get('full_capacity_short')
            if found:
                break
        self.assertIsNotNone(found, 'no length of work reaches the full-capacity rule on this window')
        self.assertTrue(row['excluded'])
        automatic = dict(task, task_id='automatic')
        with self.assertRaises(registry.CapacityChanged):
            self.prepare(self.issue(task=automatic), task=automatic)
        project = dict(task, task_id='project-rule')
        with self.assertRaises(registry.CapacityChanged):
            self.prepare(self.issue(stage='record', choice='constraint', constraint='hard_constraint',
                                    basis='Project rule', task=project), task=project)
        named = dict(task, task_id='user-named')
        row = self.prepare(self.issue(stage='record', choice='constraint', constraint='user_override',
                                      basis='User named it', task=named), task=named)
        self.assertEqual(row['bundle']['bundle_id'], 'lab_sonnet55_high')
        # The one warning states the rule's own estimate of the same windows: each window of the structured shortfall the
        # automatic plan was refused on, with its estimate (no sentence parsed: the window and the number are looked for).
        self.assertEqual(len(row['warnings']), 1, row.get('warnings'))
        for wid, short in found.items():
            self.assertIn(wid, row['warnings'][0])
            self.assertIn(f"{short['need_pct']:.0f}%", row['warnings'][0])

    def test_the_re_plan_counts_the_cadence_from_the_records_the_plan_read(self):
        # Rule (quota_pools.cadence_dispatches): a `record` row with no registry row is a launch outside roll and counts;
        # the re-plan in prepare reads the ledger as the plan does, without counting the decision it prepares. The
        # decision is a project rule, held to the cadence (a route the user names reaches past it and proves nothing).
        self.accounts['accounts']['claude-lab']['cadence'] = {'window_seconds': 43200, 'limit': 1}
        outside = {'v': 1, 'at': (self.now - timedelta(hours=1)).isoformat(), 'stage': 'record', 'choice': 'constraint',
                   'decision_id': 'launched-outside-roll', 'bundle': dict(self.bundle)}
        ledger = self.root / 'ledger.jsonl'
        held = self.issue(stage='record', choice='constraint', constraint='hard_constraint', basis='Project rule')
        own = dict(outside, at=self.now.isoformat(), decision_id=held['decision_id'])
        ledger.write_text(json.dumps(own) + '\n', encoding='utf-8')
        prepared = self.prepare(held)                   # its own record is not a launch before it
        self.assertEqual(prepared['bundle']['account'], 'claude-lab')
        registry.release(prepared['dispatch_id'], 'parent-a', 'fixture: never launched', now=self.now)
        ledger.write_text(json.dumps(outside) + '\n', encoding='utf-8')
        automatic = dict(self.task, task_id='after-the-named-launch')
        with self.assertRaisesRegex(registry.CapacityChanged, 'cadence frees'):    # the wait in words, never "not observed"
            self.prepare(self.issue(task=automatic), task=automatic)

    def test_pi_request_omits_unsupported_mode_including_saved_legacy_value(self):
        for legacy_mode in (None, 'full-access'):
            bundle = {'provider': 'pi', 'model': 'gpt-6-astra',
                      'launch_model': 'openai-codex/gpt-6-astra', 'effort': 'high', 'modeId': legacy_mode}
            request = registry.launch_request(bundle, {'title': 'Pi fixture', 'initialPrompt': 'Read fixture'})
            self.assertEqual(request['provider'], 'pi/openai-codex/gpt-6-astra')
            self.assertEqual(request['settings'], {'thinkingOptionId': 'high'})

    def setUp(self):
        self.root = temporary_root(self.addCleanup)
        # Subprocess integration also uses isolated, signed-in local fixtures.
        for folder, filename, document in (
            ('.codex', 'auth.json', {'tokens': {'access_token': 'fixture-codex', 'account_id': 'fixture-account',
                'id_token': 'header.' + base64.urlsafe_b64encode(json.dumps({
                    'https://api.openai.com/auth': {'chatgpt_plan_type': 'pro'}}).encode()).decode().rstrip('=') + '.signature'}}),
            ('.claude-lab', '.credentials.json', {'claudeAiOauth': {'accessToken': 'fixture-claude', 'subscriptionType': 'pro'}}),
            ('.paseo', 'config.json', {'agents': {'providers': {'claude-lab': {'extends': 'claude', 'enabled': True,
               'env': {'CLAUDE_CONFIG_DIR': str(self.root / '.claude-lab')}}}}}),
        ):
            (self.root / folder).mkdir()
            (self.root / folder / filename).write_text(json.dumps(document), encoding='utf-8')
        self.now = registry.utcnow()
        self.accounts = account_fleet.load_accounts(account_fleet.reference_fleet_path())
        self.accounts['accounts']['claude-lab']['plan'] = 'max20'       # in-process planning sees a Max 20x account; the CLI subprocesses read the fixture credential's Pro plan
        (self.root / 'host.json').write_text(json.dumps({'allowed_accounts': ['claude-lab', 'codex', 'antigravity']}))
        env = patch.dict(os.environ, {
            'ROUTER_DISPATCH_DB': str(self.root / 'dispatch.sqlite3'),
            'ROUTER_OVERRIDES': str(self.root / 'overrides.json'),
            'ROUTER_CAPACITY': str(self.root / 'capacity.json'),
            'ROUTER_LEDGER': str(self.root / 'ledger.jsonl'),
            'ROUTER_LAUNCH_FAILURES': str(self.root / 'launch-failures.json'),
            'ROUTER_USAGE_CACHE': str(self.root / 'usage.json'),
            'ROUTER_HOST_POLICY': str(self.root / 'host.json'), 'PYTHONDONTWRITEBYTECODE': '1',
            'ROUTER_DISABLE_LIVE_SCORER': '1',
            'ROUTER_PROVIDER_HOME': str(self.root), 'PASEO_HOME': str(self.root / '.paseo'),
            'PASEO_AGENT_ID': '',
        })
        env.start()
        self.addCleanup(env.stop)
        # Launchers are admitted by discovered family, not by name: report the fixture's Claude account.
        discovered = patch.object(registry.provider_inventory, 'current', return_value={
            'accounts': {}, 'launchers': {'claude-lab': {'family': 'claude', 'status': 'ready'}}})
        discovered.start()
        self.addCleanup(discovered.stop)
        self.task = {'task_id': 'test-task', 'parent_agent_id': 'parent-a', 'objective': 'fixture work',
                     'work_kind': 'code_implementation', 'difficulty': 'hard', 'expected_hours': 0.7,
                     'needs': {'local_only': True, 'local_only_reason': 'requires local daemon state'}}
        self.task['profile'] = profile_for(self.task)    # the CLI subprocesses of these tests plan this task too
        self.usage = {'accounts': {'claude-lab': {'status': 'fresh', 'fetched_at': self.now.isoformat(), 'windows': [
            {'id': wid, 'used_pct': 100 - rem, 'remaining_pct_before_reset': rem,
             'resets_at': (self.now + timedelta(hours=hours)).isoformat(), 'seconds_until_reset': hours * 3600}
            for wid, rem, hours in [('five_hour', 100, 2.5), ('seven_day', 100, 130)]]}}}
        # The router prices a claude-lab launch only from a current quota observation, so the cache the CLI reads has one.
        # It is bound to the fixture's credential, as the collector writes it.
        key = registry.provider_inventory.discover(home=self.root)['accounts']['claude-lab']['credential_key']
        # The plan is the live OAuth profile's, cached with the reading (plan_source profile_api), never the login file's.
        reading = {'fetched_at': self.now.isoformat(), 'stale': False, 'available': True, 'credential_key': key,
                   'plan_label': 'pro', 'plan_source': 'profile_api',
                   'windows': self.usage['accounts']['claude-lab']['windows']}
        (self.root / 'usage.json').write_text(json.dumps({'providers': {'claude-lab': reading}}))
        self.bundle = dict(account_fleet.bundles(self.accounts)['lab_sonnet55_high'], bundle_id='lab_sonnet55_high')
        self.launch = {'title': 'Fixture task', 'initialPrompt': 'Only fixture work'}

    def issue(self, task=None, **changes):
        result = dict(stage='plan', choice='lab_sonnet55_high', selected_bundle=self.bundle,
                      decision={'action': 'start'})
        result.update(changes)
        return registry.issue(result, task or self.task, self.now)

    def prepare(self, decision=None, task=None):
        return registry.prepare((decision or self.issue())['decision_id'], task or self.task, self.launch,
                                self.usage, accounts=self.accounts, now=self.now)

    def snapshot(self, row, status='running', **changes):
        value = {'id': 'agent-fixture', 'provider': 'claude-lab', 'model': 'claude-sonnet-5-5',
                 'currentModeId': 'bypassPermissions', 'thinkingOptionId': 'high',
                 'status': status, 'updatedAt': (max(self.now, registry.utcnow()) + timedelta(seconds=10)).isoformat(),
                 'labels': row['request']['labels']}
        value.update(changes)
        return value

    def test_bare_plan_and_record_do_not_reserve_or_allow_unbound_dispatch(self):
        for stage in ('plan', 'record'):
            decision = self.issue(stage=stage)
            self.assertTrue(decision['bound'])
        self.assertEqual(registry.reservations(self.now), [])
        unbound = self.issue(task={'objective': 'legacy'})
        with self.assertRaisesRegex(ValueError, 'actual addressable parent'):
            registry.prepare(unbound['decision_id'], {'objective': 'legacy'}, self.launch, self.usage, now=self.now)
        spec = self.accounts['accounts']['claude-lab']
        for stage in ('plan', 'record'):
            self.assertEqual(quota_pools.inflight_reserved_usd('claude-lab', spec, 'five_hour', spec['windows']['five_hour'],
                {'remaining': 40}, 18, [{'stage': stage, 'expected_usd': 100, 'bundle': self.bundle}],
                self.accounts, self.accounts['scoring'], self.now), 0)

    def test_local_disable_after_prepare_blocks_launch_and_reenable_recovers(self):
        prepared = self.prepare()
        snapshot = {'accounts': {'claude-lab': {'family': 'claude', 'status': 'paused',
                    'reason': 'account_disabled_in_magpie', 'plan': 'pro'}}, 'launchers': {}}
        paused = provider_inventory.apply(copy.deepcopy(self.accounts), snapshot)
        with patch.object(account_fleet, 'load_accounts', return_value=paused):
            with self.assertRaisesRegex(ValueError, 'account_disabled_in_magpie'):
                registry.claim(prepared['request'], parent_id='parent-a', now=self.now)
        self.assertEqual(registry.inspect(prepared['dispatch_id'])['state'], 'prepared')
        snapshot['accounts']['claude-lab'].update(status='ready', reason=None)
        restored = provider_inventory.apply(copy.deepcopy(self.accounts), snapshot)
        with patch.object(account_fleet, 'load_accounts', return_value=restored):
            self.assertEqual(registry.claim(prepared['request'], parent_id='parent-a', now=self.now)['state'], 'launching')

    @pytest.mark.slow
    def test_cli_explicit_astra_low_override_is_bound_and_capacity_priced_at_low(self):
        packet = self.root / 'task.json'
        packet.write_text(json.dumps({'task': self.task}))
        command = [sys.executable, '-B', str(Path(registry.__file__).with_name('route_judge.py')),
            'record', '--input', str(packet), '--constraint', 'user_override', '--basis',
            'Synthetic test fixture: explicitly request Astra low', '--provider', 'codex',
            '--account', 'codex', '--model', 'gpt-6-astra', '--effort', 'low']
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        decision = json.loads(result.stdout)
        self.assertTrue(decision['bound'])
        self.assertEqual(registry.reservations(), [])
        row = self.prepare(decision)
        self.assertEqual(row['request']['provider'], 'codex/gpt-6-astra')
        self.assertEqual(row['request']['settings'], {'thinkingOptionId': 'low', 'modeId': 'full-access', 'features': {'service_tier': 'default'}})
        priced = axis_scores.five_axis_overlay(account_fleet.load_accounts())     # what the CLI plans with
        info = priced['models']['gpt-6-astra']
        at = lambda effort: quota_economy.bundle_task_usd(priced['accounts']['codex'], 'gpt-6-astra',
            self.task['expected_hours'] * quota_economy.duration_at(info, effort)[0], info)
        # Priced at the effort the user named: a Low run spends less than the same work at High, and the reservation says so.
        self.assertGreater(row['expected_usd'], 0)
        self.assertLess(row['expected_usd'], round(at('high'), 2))
        altered = copy.deepcopy(row['request'])
        altered['settings']['thinkingOptionId'] = 'high'
        with self.assertRaisesRegex(ValueError, 'configuration changed'):
            registry.claim(altered, parent_id='parent-a')
        with self.assertRaisesRegex(ValueError, 'another parent'):
            registry.claim(row['request'], parent_id='other-parent')
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'setup'))
        import router_gate_hook as gate
        with patch.dict(os.environ, {'ROUTER_GATE_BYPASS': '0'}):
            allowed = gate.evaluate_payload({'tool_name': 'create_agent', 'tool_input': row['request'],
                'parent_agent_id': 'parent-a', 'tool_use_id': 'override-fixture'})
        self.assertEqual(allowed, {})

    @pytest.mark.slow
    def test_cli_pi_fast_records_the_plain_route_with_the_note_and_no_unlaunchable_feature(self):
        pi_home = self.root / '.pi' / 'agent'
        pi_home.mkdir(parents=True)
        (pi_home / 'auth.json').write_text(json.dumps({'openai-codex': {
            'access': 'fixture-pi', 'accountId': 'fixture-account'}}))
        command = [sys.executable, '-B', str(Path(registry.__file__).with_name('route_judge.py')),
            'record', '--constraint', 'user_override', '--basis', 'Synthetic unsupported fast fixture',
            '--provider', 'pi', '--account', 'codex', '--model', 'gpt-6-astra', '--effort', 'high', '--fast']
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        decision = json.loads(result.stdout)
        self.assertNotIn('fast', decision['selected_bundle'])
        self.assertIn('--fast was not applied: gpt-6-astra has no verified fast mode on pi; the route runs in its plain mode.',
                      decision['warnings'])
        self.assertEqual(registry.reservations(), [])

    def override_decision(self, effort='low', **changes):
        bundle = {'provider': 'codex', 'account': 'codex', 'model': 'gpt-6-astra', 'effort': effort}
        result = dict(stage='record', constraint='user_override', basis='Synthetic explicit override fixture',
                      choice='constraint', selected_bundle=bundle)
        result.update(changes)
        return registry.issue(result, self.task, self.now)

    def test_override_requires_explicit_record_and_known_effort_identity(self):
        for changes in ({'stage': 'plan'}, {'constraint': 'hard_constraint'}, {'basis': ''}):
            with self.assertRaisesRegex(ValueError, 'requires a new route'):
                self.prepare(self.override_decision(**changes))
        # A refusal states its fact (router-internals.md, record): an effort the launch contract does not list, a
        # model with no row on the named account and provider.
        with self.assertRaisesRegex(ValueError, r'^turbo is not an effort codex/gpt-6-astra accepts \('):
            self.override_decision(effort='turbo')
        for changes in ({'account': 'claude-lab'}, {'provider': 'grok'}, {'model': 'unknown-model'}):
            bundle = dict(provider='codex', account='codex', model='gpt-6-astra', effort='low')
            bundle.update(changes)
            with self.assertRaisesRegex(ValueError, '^named_model_unavailable: .* has no row on '):
                self.override_decision(selected_bundle=bundle)

    def test_explicit_low_override_keeps_capacity_checks_and_reaches_an_account_out_of_automatic_routing(self):
        # Rule 3: the user's naming does not lift a fact (an exhausted window); rule 2: it does lift host policy.
        decision = self.override_decision()
        exhausted = {'accounts': {'codex': {'status': 'fresh', 'fetched_at': self.now.isoformat(), 'windows': [
            {'id': 'usage', 'used_pct': 99, 'remaining_pct_before_reset': 1,
             'seconds_until_reset': 86400, 'resets_at': (self.now + timedelta(days=1)).isoformat()}]}}}
        for allowed in (['codex'], ['claude-lab']):
            (self.root / 'host.json').write_text(json.dumps({'allowed_accounts': allowed}))
            with self.subTest(allowed=allowed), self.assertRaisesRegex(registry.RouteFactRefused, "window 'usage'"):
                registry.prepare(decision['decision_id'], self.task, self.launch, exhausted, now=self.now)
        self.assertEqual(self.prepare(decision)['bundle']['account'], 'codex')

    def test_fresh_claude2_eighty_percent_protects_prepare_mcp_and_sdk_claim(self):
        import scorer_client
        import usage_reading
        self.task['expected_hours'] = 0.001
        row = self.prepare()  # Existing quota permits preparation; it can change before launch.
        raw = {'providers': {'claude-lab': {'available': True, 'stale': False, 'fetched_at': self.now.isoformat(),
            'windows': [{'id': 'five_hour', 'used_pct': 80,
                         'resets_at': (self.now + timedelta(hours=2)).isoformat()}]}}}
        (self.root / 'usage.json').write_text(json.dumps(raw))
        usage = usage_reading.usage_snapshot(now=self.now)
        other_task = dict(self.task, task_id='another-task')
        decision = self.issue(other_task)
        with self.assertRaisesRegex(ValueError, 'launch protection'):
            registry.prepare(decision['decision_id'], other_task, self.launch, usage, now=self.now)
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'setup'))
        import router_gate_hook as gate
        with patch.dict(os.environ, {'ROUTER_GATE_BYPASS': '0'}):
            blocked = gate.evaluate_payload({'tool_name': 'create_agent', 'tool_input': row['request'],
                'parent_agent_id': 'parent-a'}, now=self.now)
        self.assertEqual(blocked['decision'], 'block')
        calls = []
        with self.assertRaisesRegex(ValueError, 'launch protection'):
            flow.launch(row['dispatch_id'], 'parent-a', host=lambda request: calls.append(request), watch_seconds=0)
        self.assertEqual(calls, [])
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'prepared')
        # Stale or inactive observations do not introduce a new launch hard-stop.
        for changes in ({'stale': True}, {'fetched_at': (self.now - timedelta(hours=1)).isoformat()},
                        {'windows': [{'id': 'five_hour', 'used_pct': 80, 'resets_at': self.now.isoformat()}]}):
            observation = copy.deepcopy(raw)
            observation['providers']['claude-lab'].update(changes)
            (self.root / 'usage.json').write_text(json.dumps(observation))
            registry.check_launch_quota(row['bundle'], self.accounts, usage_reading.usage_snapshot(now=self.now), self.now)
        # A local 429 session limit in .claude-lab blocks launch until resets_at even when usage.json is stale.
        stale_obs = copy.deepcopy(raw)
        stale_obs['providers']['claude-lab'].update({'stale': True, 'fetched_at': (self.now - timedelta(minutes=20)).isoformat()})
        (self.root / 'usage.json').write_text(json.dumps(stale_obs))
        log_file = self.root / '.claude-lab' / 'projects' / 'proj' / 'rate-limited.jsonl'
        log_file.parent.mkdir(parents=True, exist_ok=True)
        reset_utc = (self.now + timedelta(hours=2)).strftime('%I:%M%p').lstrip('0').lower()
        log_file.write_text(json.dumps({
            'type': 'assistant',
            'timestamp': (self.now - timedelta(minutes=2)).isoformat(),
            'isApiErrorMessage': True,
            'error': 'rate_limit',
            'message': {'content': [{'type': 'text', 'text': f"API Error: Request rejected (429) · Claude Code: You've hit your session limit · resets {reset_utc} (UTC)"}]},
        }) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'launch protection'):
            registry.check_launch_quota(row['bundle'], self.accounts, usage_reading.usage_snapshot(now=self.now), self.now)
        log_file.unlink()
        (self.root / '.agent-compass' / 'rate-limits.json').unlink(missing_ok=True)

    @pytest.mark.slow
    def test_cli_actual_parent_blocks_foreign_prepare_launch_release_but_operator_works(self):
        decision = self.issue()
        packet = self.root / 'dispatch.json'
        packet.write_text(json.dumps({'decision_id': decision['decision_id'], 'task': self.task, 'launch': self.launch}))
        script = str(Path(registry.__file__).with_name('route_judge.py'))
        def cli(*args, actual=None):
            env = dict(os.environ)
            env.pop('PASEO_AGENT_ID', None)
            if actual is not None:
                env['PASEO_AGENT_ID'] = actual
            return subprocess.run([sys.executable, '-B', script, *args], env=env,
                                  capture_output=True, text=True, timeout=30)
        prepare_args = ('dispatch', '--dispatch-action', 'prepare', '--input', str(packet))
        denied = cli(*prepare_args, actual='foreign-parent')
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn('actual PASEO_AGENT_ID', denied.stdout)
        self.assertEqual(registry.reservations(), [])
        prepared = cli(*prepare_args, actual='parent-a')
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        dispatch_id = json.loads(prepared.stdout)['dispatch_id']
        for action in (('launch', '--watch-seconds', '0'),
                       ('dispatch', '--dispatch-action', 'release', '--basis', 'fixture cancellation')):
            denied = cli(*action, '--dispatch-id', dispatch_id, '--parent-id', 'parent-a', actual='foreign-parent')
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn('actual PASEO_AGENT_ID', denied.stdout)
            self.assertEqual(registry.inspect(dispatch_id)['state'], 'prepared')
        # Non-agent operator can explicitly identify the parent; no actual agent is launched.
        same = cli(*prepare_args)
        self.assertEqual(json.loads(same.stdout)['dispatch_id'], dispatch_id)
        released = cli('dispatch', '--dispatch-action', 'release', '--dispatch-id', dispatch_id,
                       '--parent-id', 'parent-a', '--basis', 'operator fixture cancellation')
        self.assertEqual(json.loads(released.stdout)['state'], 'canceled')
        receipt = cli('launch', '--dispatch-id', dispatch_id, '--parent-id', 'parent-a', '--watch-seconds', '0')
        self.assertEqual(json.loads(receipt.stdout)['state'], 'canceled')

    def test_prepare_is_idempotent_rejects_changed_task_and_revises_prompt_in_place(self):
        decision = self.issue()
        first = self.prepare(decision)
        self.assertEqual(self.prepare(decision)['dispatch_id'], first['dispatch_id'])
        self.assertEqual(len(registry.reservations(self.now)), 1)
        for task in (dict(self.task, parent_agent_id='parent-b'), dict(self.task, task_id='other'),
                     dict(self.task, objective='different work')):
            with self.assertRaises(ValueError):
                self.prepare(decision, task)
        revised = registry.prepare(decision['decision_id'], self.task,
            dict(self.launch, initialPrompt='revised work', title='revised'), self.usage, now=self.now)
        self.assertEqual(revised['dispatch_id'], first['dispatch_id'])
        self.assertEqual(revised['request']['initialPrompt'], 'revised work')
        self.assertEqual(revised['request']['labels'], first['request']['labels'])
        self.assertEqual(len(registry.reservations(self.now)), 1)
        self.assertEqual(registry.claim(revised['request'], parent_id='parent-a', now=self.now)['state'], 'launching')

    def test_claim_cannot_replay_or_change_bundle_account_task_or_mode(self):
        row = self.prepare()
        for key in ('router.account', 'router.task_id', 'router.parent_id', 'router.decision_id'):
            request = copy.deepcopy(row['request'])
            request['labels'][key] = 'other'
            with self.assertRaises(ValueError):
                registry.claim(request, now=self.now)
        changed = dict(row['request'], provider='claude/claude-sonnet-5-5')
        with self.assertRaises(ValueError):
            registry.claim(changed, now=self.now)
        with self.assertRaises(ValueError):
            registry.claim(row['request'], parent_id='other', now=self.now)
        first = registry.claim(row['request'], parent_id='parent-a', call_id='call-a', now=self.now)
        self.assertEqual(first['state'], 'launching')
        self.assertEqual(registry.claim(row['request'], call_id='call-a', now=self.now)['state'], 'launching')
        with self.assertRaisesRegex(ValueError, 'already claimed'):
            registry.claim(row['request'], call_id='call-b', now=self.now)

    def test_start_duplicate_ack_terminal_release_and_wrong_agent(self):
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        snapshot = self.snapshot(row)
        started = registry.observe(row['dispatch_id'], snapshot, now=self.now + timedelta(seconds=10))
        self.assertEqual(started['state'], 'started')
        again = registry.observe(row['dispatch_id'], snapshot, now=self.now + timedelta(seconds=11))
        self.assertEqual(again['events'], started['events'])
        with self.assertRaises(ValueError):
            registry.observe(row['dispatch_id'], dict(snapshot, id='wrong-agent'), now=self.now + timedelta(seconds=12))
        terminal = registry.observe(row['dispatch_id'], self.snapshot(row, 'idle', attentionReason='finished'),
                                    now=self.now + timedelta(seconds=12))
        self.assertEqual(terminal['state'], 'completed')
        self.assertEqual(registry.reservations(self.now + timedelta(seconds=13)), [])
        self.assertEqual(registry.observe(row['dispatch_id'], snapshot)['state'], 'completed')

    def test_expired_leases_release_and_cannot_launch(self):
        row = self.prepare()
        late = self.now + timedelta(seconds=registry.PREPARE_LEASE + 1)
        self.assertEqual(registry.reservations(late), [])
        with self.assertRaises(ValueError):
            registry.claim(row['request'], now=late)
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'expired')

    def test_launch_and_terminal_recovery_expose_notification_receipt(self):
        row = self.prepare()
        notice = {'status': 'watching', 'pid': 123, 'state_file': 'fixture.json'}
        calls = []

        def host(request):
            calls.append(request['operation'])
            return {'ok': True, 'agent': self.snapshot(row, 'idle', attentionReason='finished'),
                    'completion_notification': notice}

        result = flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        self.assertEqual(result['completion_notification'], notice)
        self.assertEqual(calls, ['create'])
        notice['status'] = 'delivered'
        result = flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        self.assertEqual(result['completion_notification']['status'], 'delivered')
        self.assertEqual(calls, ['create', 'observe'])

    def test_cancel_before_launch_and_reject_freeing_a_running_agent(self):
        row = self.prepare()
        with self.assertRaises(ValueError):
            registry.release(row['dispatch_id'], 'other-parent', 'cancel')
        result = registry.release(row['dispatch_id'], 'parent-a', 'canceled before submission')
        self.assertEqual(result['state'], 'canceled')
        self.assertEqual(registry.release(row['dispatch_id'], 'parent-a', 'again')['events'], result['events'])
        row2 = self.prepare(self.issue())
        registry.claim(row2['request'], now=self.now)
        registry.observe(row2['dispatch_id'], self.snapshot(row2), now=self.now)
        with self.assertRaisesRegex(ValueError, 'terminal status'):
            registry.release(row2['dispatch_id'], 'parent-a', 'cannot release live worker')

    def test_planning_reconciles_finished_agents_and_dry_read_has_no_side_effects(self):
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        terminal = {'ok': True, 'agent': self.snapshot(row, 'idle', attentionReason='finished')}
        with patch.object(flow, 'host_call', return_value=terminal) as host:
            before = registry.db_path().read_bytes()
            self.assertEqual(len(flow.reservation_records(read_only=True)), 1)
            host.assert_not_called()
            self.assertEqual(registry.db_path().read_bytes(), before)
            self.assertEqual(flow.reservation_records(), [])
            host.assert_called_once()
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'completed')

    def launched(self):
        row = self.prepare(self.issue())
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        return row

    def test_late_observation_keeps_a_finished_worker_completed(self):
        # 11-05: a worker finished, Paseo collected its idle runtime an hour later (status closed), and the first
        # observation after that recorded it canceled. 11-01: a finished worker read as failed after a plugin reload.
        later = self.now + timedelta(hours=2)
        closed = self.launched()
        registry.observe(closed['dispatch_id'], self.snapshot(closed, 'closed', attentionReason='finished',
                                                              updatedAt=later.isoformat()), now=later)
        self.assertEqual(registry.inspect(closed['dispatch_id'])['state'], 'completed')

        seen_finished = {'reason': 'finished', 'status': 'idle', 'at': (self.now + timedelta(minutes=5)).isoformat()}
        for snapshot in ({'status': 'error'}, {'status': 'closed'}, {'archivedAt': later.isoformat(), 'status': 'idle'},
                         {'status': 'idle', 'providerUnavailable': True}):
            row = self.launched()
            registry.observe(row['dispatch_id'], self.snapshot(row, updatedAt=later.isoformat(), **snapshot),
                             now=later, terminal=seen_finished)
            self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'completed', snapshot)

        # Without a finish the same snapshots still mean what they did, and an older finish does not count.
        cases = (({'status': 'closed'}, None, 'canceled'), ({'status': 'error'}, None, 'failed'),
                 ({'status': 'error'}, {'reason': 'error', 'at': later.isoformat()}, 'failed'),
                 ({'status': 'closed'}, {'reason': 'finished', 'at': (self.now - timedelta(days=1)).isoformat()}, 'canceled'))
        for snapshot, terminal, expected in cases:
            row = self.launched()
            registry.observe(row['dispatch_id'], self.snapshot(row, updatedAt=later.isoformat(), **snapshot),
                             now=later, terminal=terminal)
            self.assertEqual(registry.inspect(row['dispatch_id'])['state'], expected, (snapshot, terminal))

        # Reconcile hands the notifier's sighting through from the bridge's observe answer.
        row = self.launched()
        answer = {'ok': True, 'agent': self.snapshot(row, 'error', updatedAt=later.isoformat()),
                  'completion_notification': {'status': 'delivered', 'terminal': seen_finished}}
        flow.reconcile(row['dispatch_id'], host=lambda _: answer, now=later)
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'completed')

    def test_resumed_worker_previous_finish_is_not_this_dispatch_finish(self):
        # Resume now relabels before sending; the worker then still shows the previous turn's idle/finished.
        row = registry.prepare(self.issue()['decision_id'], self.task, self.launch, self.usage,
                               accounts=self.accounts, now=self.now, resume_agent_id='agent-old')
        registry.claim(row['request'], now=self.now)
        later = (self.now + timedelta(seconds=30)).isoformat()
        stale = self.snapshot(row, 'idle', id='agent-old', attentionReason='finished', updatedAt=later,
                              lastUserMessageAt=(self.now - timedelta(days=14)).isoformat())
        bound = registry.observe(row['dispatch_id'], stale, now=self.now)
        self.assertEqual(bound['state'], 'launched')
        closed = registry.observe(row['dispatch_id'], dict(stale, status='closed'), now=self.now)
        self.assertEqual((closed['state'], closed['lease_until']), ('launched', bound['lease_until']))
        landed = dict(self.snapshot(row, 'idle', id='agent-old', attentionReason='finished', updatedAt=later),
                      lastUserMessageAt=later)
        self.assertEqual(registry.observe(row['dispatch_id'], landed, now=self.now)['state'], 'completed')

    def test_reuse_skips_closed_and_long_idle_workers(self):
        agents = self.root / '.paseo' / 'agents' / 'workspace'
        agents.mkdir(parents=True)
        rows = {}
        for name, status in (('idle', 'idle'), ('closed', 'closed')):
            row = self.prepare(self.issue())
            registry.claim(row['request'], now=self.now)
            registry.observe(row['dispatch_id'], self.snapshot(row, id=f'agent-{name}'), now=self.now)
            registry.observe(row['dispatch_id'], self.snapshot(row, 'idle', attentionReason='finished', id=f'agent-{name}'),
                             now=self.now)
            (agents / f'agent-{name}.json').write_text(json.dumps(
                {'id': f'agent-{name}', 'status': status, 'labels': {'router.parent_id': 'parent-a'}}), encoding='utf-8')
            rows[name] = row
        ids = [w['agent_id'] for w in registry.reusable_workers('parent-a', now=self.now + timedelta(minutes=1))]
        self.assertEqual(ids, ['agent-idle'])
        stale = self.now + timedelta(hours=registry.REUSE_MAX_IDLE_HOURS, minutes=1)
        self.assertEqual(registry.reusable_workers('parent-a', now=stale), [])
        # The age of a last dispatch keeps a worker from being matched; a worker the caller names is held whatever
        # its age, and a fact about it (Paseo collected its runtime) still refuses it, with the reason said.
        named = [w['agent_id'] for w in registry.reusable_workers('parent-a', now=stale, named='agent-idle')]
        self.assertEqual(named, ['agent-idle'])
        self.assertIsNone(registry.reuse_refusal('parent-a', 'agent-idle', now=stale))
        self.assertEqual(registry.reusable_workers('parent-a', now=stale, named='agent-closed'), [])
        self.assertIn('closed', registry.reuse_refusal('parent-a', 'agent-closed', now=stale).reason)
        self.assertIn('no dispatch of this parent', registry.reuse_refusal('parent-a', 'agent-unknown', now=stale).reason)
        self.assertIn('no dispatch of this parent', registry.reuse_refusal('parent-b', 'agent-idle', now=stale).reason)

    def test_reuse_needs_overlap_with_the_new_brief(self):
        import argparse
        import roll
        for banned in ('_MATCH_STOP_WORDS', '_match_tokens'):
            self.assertFalse(hasattr(roll, banned), f'{banned} must be removed from roll')
        worker = {'agent_id': 'agent-review', 'task_ids': ['roll-old'], 'brief_paths': ['/tmp/step1.md'],
                  'chain_ids': ['chain-1'], 'titles': ['Independent review: s01-telegram fix (b)'],
                  'updated_at': self.now.isoformat()}
        args = argparse.Namespace(new_worker=False, resume=None, task_id='roll-new', title=None)
        task = {'task_id': 'roll-new', 'brief_path': '/tmp/step1-rev.md'}
        # Stem overlap ('step1' vs 'step1-rev') and title word overlap ('telegram', 'fix', 'review') never match
        self.assertIsNone(roll.match_reusable_worker(args, task, '# Telegram fix: second review round', 'parent-a',
                                                     workers=[worker]))
        # Exact task_id matches
        by_tid = roll.match_reusable_worker(
            argparse.Namespace(new_worker=False, resume=None, task_id='roll-old', title=None),
            {'task_id': 'roll-old', 'brief_path': None}, '# Any text', 'parent-a', workers=[worker])
        self.assertEqual(by_tid['agent_id'], 'agent-review')
        # Exact brief_path matches
        by_brief = roll.match_reusable_worker(
            args, {'task_id': 'roll-new', 'brief_path': '/tmp/step1.md'}, '# Any text', 'parent-a', workers=[worker])
        self.assertEqual(by_brief['agent_id'], 'agent-review')
        # Explicit dispatch chain matches
        by_chain = roll.match_reusable_worker(
            args, {'task_id': 'roll-new', 'brief_path': None, 'chain': 'chain-1'}, '# Any text', 'parent-a',
            workers=[worker])
        self.assertEqual(by_chain['agent_id'], 'agent-review')
        # Explicit --resume matches
        by_resume = roll.match_reusable_worker(
            argparse.Namespace(new_worker=False, resume='agent-review', task_id='roll-new', title=None),
            task, '# Any text', 'parent-a', workers=[worker])
        self.assertEqual(by_resume['agent_id'], 'agent-review')

    def test_a_review_never_goes_back_to_a_worker_that_wrote_the_code(self):
        import roll
        for banned in ('_REVIEW_RE', '_AUTHORING_RE', 'is_review_title'):
            self.assertFalse(hasattr(roll, banned), f'{banned} must be removed from roll')
        review_prof = {'work_kind': 'code_audit', 'read_only_review': True, 'access': 'read-only'}
        fix_prof = {'work_kind': 'code_implementation', 'read_only_review': False, 'access': 'write'}
        self.assertTrue(roll.is_readonly_review_profile(review_prof))
        self.assertTrue(roll.is_readonly_review_profile({'work_kind': 'code_audit'}))
        self.assertFalse(roll.is_readonly_review_profile(fix_prof))
        self.assertFalse(roll.is_readonly_review_profile({'work_kind': 'code_implementation'}))
        implementer = {
            'agent_id': 'agent-fixer',
            'titles': ['Independent review of the s01 telegram change'],
            'profiles': [fix_prof, review_prof],
            'read_only_review': False,
        }
        reviewer = {
            'agent_id': 'agent-review',
            'titles': ['任务：修复"代码包增量更新"审查发现的问题'],
            'profiles': [review_prof],
            'read_only_review': True,
        }
        unclassified = {
            'agent_id': 'agent-unknown',
            'titles': ['Unclassified worker'],
            'profiles': [],
        }
        self.assertEqual([w['agent_id'] for w in roll.independent_reviewers([implementer, reviewer, unclassified])],
                         ['agent-review'])

    def test_definitive_create_failure_cools_the_account_down_and_a_start_clears_it(self):
        import launch_failures
        store = self.root / 'launch-failures.json'
        with patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)}):
            row = self.prepare(self.issue())
            refused = {'ok': False, 'sent': False, 'error': 'host_creation_failed',
                       'failure_class': 'provider_refresh_timeout'}
            result = flow.launch(row['dispatch_id'], 'parent-a', host=lambda _: refused, watch_seconds=0)
            self.assertEqual(result['state'], 'create_failed')
            self.assertEqual(result['error'], 'host_creation_failed')
            events = registry.inspect(row['dispatch_id'])['events']
            self.assertEqual(events[-1]['reason'], 'host_creation_failed:provider_refresh_timeout')
            plan = allocator.plan(dict(self.task), self.usage, self.now, accounts=self.accounts)
            for candidate in plan['ranking']:
                if candidate['bundle'].get('account') == 'claude-lab':
                    self.assertTrue(any('cooling down' in e for e in candidate['excluded']), candidate['id'])
            self.assertNotEqual(plan['choice'], 'lab_sonnet55_high')
            # A pending decision for the cooling bundle is refused at prepare instead of launching again.
            with self.assertRaisesRegex(ValueError, 'cooling down'):
                self.prepare(self.issue())
            launch_failures.clear('claude-lab')
            self.launched()
            self.assertEqual(launch_failures.active(), {})

    def test_launch_failure_cooldown_scope_and_backoff(self):
        import launch_failures
        from datetime import datetime, timezone
        store = self.root / 'cooldown.json'
        t0 = datetime(2026, 11, 3, 5, 1, tzinfo=timezone.utc)
        with patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)}):
            bundle = {'account': 'claude-2', 'model': 'claude-sonnet-5-5'}
            other = {'account': 'claude-2', 'model': 'claude-opus-5-5'}
            launch_failures.record(bundle, 'model_unavailable', now=t0)
            active = launch_failures.active(now=t0)
            self.assertIsNotNone(launch_failures.reason(bundle, active, now=t0))
            self.assertIsNone(launch_failures.reason(other, active, now=t0))   # model-scoped
            launch_failures.record(bundle, 'provider_refresh_timeout', now=t0)
            active = launch_failures.active(now=t0)
            self.assertIn('account', launch_failures.reason(other, active, now=t0))
            first = launch_failures.record(bundle, 'provider_refresh_timeout', now=t0 + timedelta(seconds=17))
            self.assertEqual(first['streak'], 2)
            until = datetime.fromisoformat(first['until'])
            self.assertEqual(until - (t0 + timedelta(minutes=launch_failures.COOLDOWN_MINUTES)), timedelta(minutes=30))
            self.assertEqual(launch_failures.active(now=until + timedelta(seconds=1)), {})
            much_later = until + timedelta(minutes=launch_failures.MAX_COOLDOWN_MINUTES + 1)
            self.assertEqual(launch_failures.record(bundle, 'provider_refresh_timeout', now=much_later)['streak'], 1)
            # Uncertain outcomes never cool anything down.
            with patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': 'off'}):
                self.assertIsNone(launch_failures.record(bundle, 'unknown'))
                self.assertFalse(launch_failures.enabled())

    def test_authoritative_missing_agent_releases_but_unknown_submission_does_not(self):
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        flow.reconcile(row['dispatch_id'], host=lambda _: {'ok': True, 'agent': None})
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'launching')
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        flow.reconcile(row['dispatch_id'], host=lambda _: {'ok': True, 'agent': None, 'missing': True})
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'canceled')

    def test_lease_renews_from_host_and_failed_agent_releases(self):
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        later = self.now + timedelta(seconds=registry.RUN_LEASE - 1)
        started = registry.observe(row['dispatch_id'], self.snapshot(row), now=later)
        self.assertGreater(registry.parse(started['lease_until']), self.now + timedelta(seconds=registry.RUN_LEASE))
        failed = registry.observe(row['dispatch_id'], self.snapshot(row, 'error'), now=later)
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(registry.reservations(later), [])

    @pytest.mark.slow
    def test_concurrent_prepare_checks_and_reserves_atomically(self):
        # On the Pro plan of the fixture credential one task takes about three quarters of the five-hour window.
        jobs = []
        for number in range(2):
            task = dict(self.task, task_id='task-' + str(number))
            decision = self.issue(task)
            packet = self.root / (str(number) + '.json')
            packet.write_text(json.dumps({'decision_id': decision['decision_id'], 'task': task,
                                          'launch': self.launch, 'usage': self.usage}))
            jobs.append(packet)
        source = """import json,sys
sys.path.insert(0,sys.argv[1])
import dispatch_registry as r
p=json.load(open(sys.argv[2]))
try:
 print(json.dumps({'ok':True,'row':r.prepare(p['decision_id'],p['task'],p['launch'],p['usage'])['dispatch_id']}))
except ValueError as e:
 print(json.dumps({'ok':False,'error':str(e)}))
"""
        procs = [subprocess.Popen([sys.executable, '-B', '-c', source, str(Path(registry.__file__).parent), str(p)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for p in jobs]
        try:
            replies = []
            for proc in procs:
                out, err = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, err)
                replies.append(json.loads(out))
            self.assertEqual(sum(r['ok'] for r in replies), 1, replies)
            self.assertEqual(len(registry.reservations()), 1)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()

    def test_failed_start_and_ambiguous_create_have_different_lifecycles(self):
        row = self.prepare()
        calls = []
        def rejected(request):
            calls.append(request['operation'])
            return {'ok': False, 'sent': False, 'error': 'fixture_pre_send_failure'}
        result = flow.launch(row['dispatch_id'], 'parent-a', rejected, watch_seconds=0)
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(calls, ['create'])
        self.assertEqual(registry.reservations(), [])
        row2 = self.prepare(self.issue())
        def uncertain(request):
            calls.append(request['operation'])
            return {'ok': False, 'sent': True} if request['operation'] == 'create' else {'ok': True, 'agent': None}
        result = flow.launch(row2['dispatch_id'], 'parent-a', uncertain, watch_seconds=0)
        self.assertEqual(result['state'], 'launching')
        self.assertEqual(result['continuation_argv'][-6:],
                         ['--dispatch-id', row2['dispatch_id'], '--parent-id', 'parent-a', '--watch-seconds', '120'])
        previous_creates = calls.count('create')
        flow.launch(row2['dispatch_id'], 'parent-a', uncertain, watch_seconds=0)
        self.assertEqual(calls.count('create'), previous_creates)
        recovered = flow.reconcile(row2['dispatch_id'], host=lambda _: {'ok': True, 'agent': self.snapshot(row2, 'idle', attentionReason='finished')})
        self.assertEqual(recovered[0]['state'], 'completed')
        self.assertEqual(registry.reservations(), [])

    def test_roll_lost_create_then_unavailable_observation_is_pending_and_recovers_same_worker(self):
        import roll
        from types import SimpleNamespace
        row=self.prepare()
        calls=[]
        reachable=False
        finished=False
        def host(request):
            calls.append(request['operation'])
            notice={'status':'delivered' if finished else 'watching'}
            if request['operation']=='create':
                return {'ok':False,'sent':True,'error':'create_answer_lost','completion_notification':notice}
            if not reachable:
                return {'ok':False,'error':'observe_temporarily_unavailable'}
            return {'ok':True,'agent':self.snapshot(row,'idle' if finished else 'running',
                **({'attentionReason':'finished'} if finished else {})), 'completion_notification':notice}
        args=SimpleNamespace(title='fixture',workspace=None,wait=0)
        decision={'decision_id':row['decision_id'],'selected_bundle':self.bundle}
        with patch.object(flow,'host_call',side_effect=host), patch.object(registry,'prepare',return_value=row):
            unknown,code=roll.paseo(args,{},decision,self.task,'fixture','parent-a',self.usage)
            self.assertEqual(code,0)
            self.assertEqual(registry.inspect(row['dispatch_id'])['state'],'launching')
            self.assertIsNone(unknown['launched'])
            compact=roll.compact(unknown,roll.status_of(unknown,code),'detail.json')
            self.assertEqual(compact['status'],'pending')
            self.assertEqual(compact['next_argv'][-6:],['--dispatch-id',row['dispatch_id'],
                '--parent-id','parent-a','--watch-seconds','120'])
            self.assertNotIn('completion arrives as a notification',compact['next_action'])
            reachable=True
            recovered,code=roll.paseo(args,{},decision,self.task,'fixture','parent-a',self.usage)
            self.assertEqual(code,0)
            self.assertTrue(recovered['launched'])
            self.assertEqual(recovered['worker']['dispatch_id'],row['dispatch_id'])
            self.assertEqual(recovered['worker']['agent_id'],'agent-fixture')
            self.assertEqual(recovered['worker']['state'],'started')
            self.assertEqual(calls.count('create'),1)
            finished=True
            completed,code=roll.paseo(args,{},decision,self.task,'fixture','parent-a',self.usage)
            self.assertTrue(completed['launched'])
            self.assertEqual(completed['worker']['state'],'completed')
            self.assertEqual(completed['worker']['completion_notification']['status'],'delivered')
            self.assertEqual(calls.count('create'),1)
    def test_initial_idle_is_not_finished_and_wrong_settings_not_acked(self):
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        initial = registry.observe(row['dispatch_id'], self.snapshot(row, 'idle'), now=self.now)
        self.assertEqual(initial['state'], 'launched')
        for changes in ({'currentModeId': 'read-only'}, {'thinkingOptionId': 'low'},
                        {'model': 'other'}, {'provider': 'claude'}):
            with self.assertRaises(ValueError):
                registry.observe(row['dispatch_id'], self.snapshot(row, **changes), now=self.now)

    def test_permission_wait_is_not_terminal(self):
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        waiting = registry.observe(row['dispatch_id'], self.snapshot(row, 'idle', attentionReason='permission'), now=self.now)
        self.assertEqual(waiting['state'], 'started')
        self.assertNotIn('released_at', waiting)
        waiting = registry.observe(row['dispatch_id'], self.snapshot(row, 'idle', pendingPermissionCount=1), now=self.now)
        self.assertEqual(waiting['state'], 'started')

    def test_a_create_cut_off_before_the_host_says_why_the_continuation_cannot_bind(self):
        # The roll is killed while its bridge is mid-create (zero_dispatch S29 on CI): the bridge's answer never
        # arrives, and no host agent carries the dispatch labels. The continuation observes only, never creates again.
        row = self.prepare()
        calls = []

        def host(request):
            calls.append(request['operation'])
            if request['operation'] == 'create':
                return {'ok': False, 'sent': True, 'error': 'invalid_host_response'}
            self.assertIsNone(request['agent_id'])
            return {'ok': True, 'agent': None, 'missing': False}

        first = flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        self.assertEqual((first['state'], first['agent_id']), ('launching', None))
        again = flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        self.assertEqual(again['state'], 'launching')
        self.assertTrue(again['creating'])
        self.assertNotIn('observe_error', again)
        self.assertIn('continuation', again)
        self.assertEqual(calls, ['create', 'observe', 'observe'])

    def test_launch_recovers_expired_started_lease_by_observation_only(self):
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        registry.reservations(now=self.now + timedelta(seconds=registry.RUN_LEASE + 1))
        calls = []
        def host(request):
            calls.append(request['operation'])
            return {'ok': True, 'agent': self.snapshot(row, 'idle', attentionReason='finished')}
        result = flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(calls, ['observe'])

    def test_expired_dispatch_is_not_revived_without_a_live_run(self):
        # An expired launch whose host snapshot is merely idle is not evidence the worker is still running.
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row, 'initializing'), now=self.now)
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'launched')
        later = self.now + timedelta(seconds=registry.RUN_LEASE + 1)
        registry.reservations(now=later)
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'expired')
        revived = registry.observe(row['dispatch_id'], self.snapshot(
            row, 'idle', updatedAt=(later + timedelta(seconds=1)).isoformat()), now=later + timedelta(seconds=1))
        self.assertEqual(revived['state'], 'expired')
        self.assertNotIn('started', [event['state'] for event in revived['events']])

    def test_expired_dispatch_restarts_only_with_recorded_running_evidence(self):
        row = self.launched()
        later = self.now + timedelta(seconds=registry.RUN_LEASE + 1)
        registry.reservations(now=later)
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'expired')
        when = later + timedelta(seconds=1)
        back = registry.observe(row['dispatch_id'], self.snapshot(row, 'running', updatedAt=when.isoformat()), now=when)
        self.assertEqual(back['state'], 'started')
        self.assertIn('host_still_running', back['events'][-1].get('reason', ''))
        self.assertIn('status=running', back['events'][-1]['reason'])
        self.assertNotIn('released_at', back)

    def test_one_agent_holds_quota_once_when_an_older_dispatch_is_still_open(self):
        # Resuming the same worker must not add its unreleased previous hold to the new round.
        spec = self.accounts['accounts']['claude-lab']
        window = spec['windows']['five_hour']
        old = {'stage': 'dispatch', 'dispatch_id': 'old-round', 'state': 'started', 'agent_id': 'worker-1',
               'at': self.now.isoformat(), 'lease_until': (self.now + timedelta(minutes=5)).isoformat(),
               'bundle': dict(self.bundle), 'expected_usd': 4.0}
        new = dict(old, dispatch_id='new-round', at=(self.now + timedelta(seconds=1)).isoformat(), expected_usd=5.0)
        one = quota_pools.inflight_reserved_usd(
            'claude-lab', spec, 'five_hour', window, {}, 100, [new], self.accounts, {}, self.now)
        both = quota_pools.inflight_reserved_usd(
            'claude-lab', spec, 'five_hour', window, {}, 100, [old, new], self.accounts, {}, self.now)
        self.assertEqual(one, 5.0)
        self.assertEqual(both, one)

    def test_reservation_read_settles_a_worker_paseo_has_already_ended(self):
        # The watcher can die after the worker is idle. The next reservation read must not wait out the lease.
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        folder = self.root / '.paseo' / 'agents' / 'workspace'
        folder.mkdir(parents=True)
        (folder / f"{stored['agent_id']}.json").write_text(json.dumps({
            'id': stored['agent_id'], 'status': 'idle', 'attentionReason': 'finished',
            'labels': {'router.dispatch_id': stored['dispatch_id']},
        }), encoding='utf-8')
        held = registry.reservations(now=self.now + timedelta(seconds=30))
        self.assertEqual(held, [])
        settled = registry.inspect(row['dispatch_id'])
        self.assertEqual(settled['state'], 'completed')
        self.assertTrue(settled.get('released_at'))
        self.assertIn('paseo_agent_record', settled['events'][-1].get('reason', ''))

    def test_readonly_reservation_settles_only_an_ended_worker(self):
        # A read finishes a worker Paseo has already ended, and does not lapse a lease that is still running.
        ended = self.launched()
        live_task = dict(self.task, task_id='still-running')
        live = self.prepare(self.issue(live_task), live_task)
        registry.claim(live['request'], now=self.now)
        registry.observe(live['dispatch_id'], self.snapshot(live, id='agent-live'), now=self.now)
        soon = self.now + timedelta(seconds=30)
        before = registry.db_path().read_bytes()
        held = registry.reservations(now=soon, read_only=True)
        self.assertEqual(sorted(item['dispatch_id'] for item in held),
                         sorted([ended['dispatch_id'], live['dispatch_id']]))
        self.assertEqual(registry.db_path().read_bytes(), before)
        ended_row = registry.inspect(ended['dispatch_id'])
        folder = self.root / '.paseo' / 'agents' / 'workspace'
        folder.mkdir(parents=True)
        (folder / f"{ended_row['agent_id']}.json").write_text(json.dumps({
            'id': ended_row['agent_id'], 'status': 'idle', 'attentionReason': 'finished',
            'labels': {'router.dispatch_id': ended_row['dispatch_id']},
        }), encoding='utf-8')
        after = registry.reservations(now=soon, read_only=True)
        self.assertEqual([item['dispatch_id'] for item in after], [live['dispatch_id']])
        self.assertEqual(registry.inspect(ended['dispatch_id'])['state'], 'completed')
        self.assertEqual(registry.inspect(live['dispatch_id'])['state'], 'started')
        past = self.now + timedelta(seconds=registry.RUN_LEASE + 5)
        registry.reservations(now=past, read_only=True)
        self.assertEqual(registry.inspect(live['dispatch_id'])['state'], 'started')

    def test_reservation_read_does_not_finish_a_worker_waiting_on_permission(self):
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        folder = self.root / '.paseo' / 'agents' / 'workspace'
        folder.mkdir(parents=True)
        (folder / f"{stored['agent_id']}.json").write_text(json.dumps({
            'id': stored['agent_id'], 'status': 'idle', 'attentionReason': 'permission',
            'pendingPermissions': [{'tool': 'bash'}],
            'labels': {'router.dispatch_id': stored['dispatch_id']},
        }), encoding='utf-8')
        held = registry.reservations(now=self.now + timedelta(seconds=30))
        self.assertEqual([item['dispatch_id'] for item in held], [stored['dispatch_id']])
        self.assertEqual(registry.inspect(stored['dispatch_id'])['state'], 'started')

    def test_reservation_read_does_not_finish_a_resume_whose_turn_never_landed(self):
        row = self.launched()
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored['operation'] = 'resume'
            stored.pop('started_at', None)
            stored['state'] = 'launched'
            registry.save(connection, stored)
            agent_id = stored['agent_id']
        folder = self.root / '.paseo' / 'agents' / 'workspace'
        folder.mkdir(parents=True)
        (folder / f'{agent_id}.json').write_text(json.dumps({
            'id': agent_id, 'status': 'idle', 'attentionReason': 'finished',
            'labels': {'router.dispatch_id': row['dispatch_id']},
        }), encoding='utf-8')
        held = registry.reservations(now=self.now + timedelta(seconds=30))
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'launched')
        self.assertEqual([item['dispatch_id'] for item in held], [row['dispatch_id']])

    def test_reservations_count_the_newest_open_round_of_one_worker(self):
        first = self.launched()
        stored = registry.inspect(first['dispatch_id'])
        second_task = dict(self.task, task_id='round-2')
        second = self.prepare(self.issue(second_task), second_task)
        with registry.transaction() as connection:
            old = registry.get(connection, 'dispatches', stored['dispatch_id'])
            new = registry.get(connection, 'dispatches', second['dispatch_id'])
            new.update(state='started', agent_id=old['agent_id'], expected_usd=5.0,
                       launched_at=registry.stamp(self.now + timedelta(seconds=2)),
                       started_at=registry.stamp(self.now + timedelta(seconds=2)),
                       lease_until=registry.stamp(self.now + timedelta(minutes=5)))
            old['expected_usd'] = 4.0
            registry.save(connection, old)
            registry.save(connection, new)
        held = registry.reservations(now=self.now + timedelta(seconds=30))
        self.assertEqual([item['dispatch_id'] for item in held], [second['dispatch_id']])
        self.assertEqual(held[0]['expected_usd'], 5.0)
        self.assertEqual(registry.inspect(stored['dispatch_id'])['state'], 'started')

    def _agent_file(self, stored, document):
        folder = self.root / '.paseo' / 'agents' / 'workspace'
        folder.mkdir(parents=True, exist_ok=True)
        body = {'id': stored['agent_id'], 'labels': {'router.dispatch_id': stored['dispatch_id']}}
        body.update(document)
        path = folder / f"{stored['agent_id']}.json"
        path.write_text(json.dumps(body), encoding='utf-8')
        return path

    def _receipt(self, stored, document, state):
        note = Path(state) / 'paseo-notifications' / f"{stored['dispatch_id']}.json"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(json.dumps(document), encoding='utf-8')
        return note

    def test_unbound_resume_is_not_settled_from_the_previous_rounds_document(self):
        old = self.launched()
        stored = registry.inspect(old['dispatch_id'])
        later = self.now + timedelta(minutes=1)
        registry.observe(old['dispatch_id'], self.snapshot(
            old, 'idle', attentionReason='finished', updatedAt=later.isoformat()), now=later)
        self.assertEqual(registry.inspect(old['dispatch_id'])['state'], 'completed')
        self._agent_file(stored, {
            'status': 'idle', 'attentionReason': 'finished',
            'updatedAt': (later + timedelta(seconds=5)).isoformat(),
            'labels': {'router.dispatch_id': stored['dispatch_id']},
        })
        new_task = dict(self.task, task_id='resume-before-relabel')
        when = later + timedelta(seconds=10)
        prepared = registry.prepare(self.issue(new_task)['decision_id'], new_task, self.launch, self.usage,
                                    accounts=self.accounts, now=when, resume_agent_id=stored['agent_id'])
        held = registry.reservations(now=when + timedelta(seconds=5), read_only=True)
        self.assertEqual(registry.inspect(prepared['dispatch_id'])['state'], 'prepared')
        self.assertIn(prepared['dispatch_id'], [item['dispatch_id'] for item in held])
        claimed = registry.claim(prepared['request'], parent_id='parent-a', now=when + timedelta(seconds=5))
        self.assertEqual(claimed['state'], 'launching')

    def test_agent_json_older_than_the_launch_does_not_finish_the_round(self):
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        self._agent_file(stored, {
            'status': 'idle', 'attentionReason': 'finished',
            'updatedAt': (self.now - timedelta(hours=1)).isoformat(),
        })
        registry.reservations(now=self.now + timedelta(seconds=30))
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'started')
        fresh = self.now + timedelta(minutes=2)
        seen = registry.observe(row['dispatch_id'], self.snapshot(row, 'running', updatedAt=fresh.isoformat()), now=fresh)
        self.assertEqual(seen['state'], 'started')

    def test_a_parent_reply_reopens_the_same_rounds_reservation(self):
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        hold = stored['expected_usd']
        when = self.now + timedelta(seconds=30)
        path = self._agent_file(stored, {
            'status': 'idle', 'attentionReason': 'finished', 'updatedAt': when.isoformat(),
        })
        self.assertEqual(registry.reservations(now=when), [])
        done = registry.inspect(row['dispatch_id'])
        self.assertEqual(done['state'], 'completed')
        self.assertEqual(done['expected_usd'], hold)
        reply = when + timedelta(seconds=20)
        path.write_text(json.dumps({
            'id': stored['agent_id'], 'status': 'running', 'updatedAt': reply.isoformat(),
            'lastUserMessageAt': reply.isoformat(),
            'labels': {'router.dispatch_id': stored['dispatch_id']},
        }), encoding='utf-8')
        held = registry.reservations(now=reply)
        again = registry.inspect(row['dispatch_id'])
        self.assertEqual(again['state'], 'started')
        self.assertEqual(again['expected_usd'], hold)
        self.assertTrue(registry.unresolved(again, reply))
        self.assertIn(again['dispatch_id'], [item['dispatch_id'] for item in held])
        # dispatch-lifecycle.md §2: a parent continuation is an event whose kind is host_followup.
        followups = [item for item in again['events'] if item.get('kind') == 'host_followup']
        self.assertEqual(followups, [{'state': 'started', 'at': registry.stamp(reply),
                                      'reason': 'host_followup status=running', 'kind': 'host_followup'}])
        seen = registry.observe(row['dispatch_id'], self.snapshot(
            row, 'running', updatedAt=reply.isoformat(), lastUserMessageAt=reply.isoformat()), now=reply)
        self.assertEqual(seen['state'], 'started')
        ended = reply + timedelta(seconds=30)
        path.write_text(json.dumps({
            'id': stored['agent_id'], 'status': 'idle', 'attentionReason': 'finished',
            'updatedAt': ended.isoformat(), 'lastUserMessageAt': reply.isoformat(),
            'labels': {'router.dispatch_id': stored['dispatch_id']},
        }), encoding='utf-8')
        self.assertEqual(registry.reservations(now=ended), [])
        closed = registry.inspect(row['dispatch_id'])
        self.assertEqual(closed['state'], 'completed')
        self.assertEqual(closed.get('end_notice'), {
            'state': 'sent', 'message_id': registry.end_notice_message_id(row['dispatch_id']),
            'source': 'notify_on_finish',
        })

    def test_a_reason_prefix_is_not_a_parent_continuation(self):
        # dispatch-lifecycle.md §2: the reason text is not what counts the parent's notice.
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        with registry.transaction() as connection:
            current = registry.get(connection, 'dispatches', row['dispatch_id'])
            current.setdefault('events', []).append({
                'state': 'started', 'at': registry.stamp(self.now),
                'reason': 'host_followup status=running',
            })
            registry.save(connection, current)
        state = self.root / 'state'
        when = self.now + timedelta(seconds=30)
        self._agent_file(stored, {
            'status': 'idle', 'attentionReason': 'finished', 'updatedAt': when.isoformat(),
        })
        self._receipt(stored, {
            'dispatch_id': stored['dispatch_id'], 'parent_id': 'parent-a', 'status': 'watching',
            'delivered': [], 'terminal': {'reason': 'finished', 'status': 'idle', 'at': when.isoformat()},
        }, state)
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            self.assertEqual(registry.reservations(now=when), [])
        closed = registry.inspect(row['dispatch_id'])
        self.assertEqual(closed['state'], 'completed')
        self.assertEqual(closed.get('end_notice'), {
            'state': 'due', 'message_id': registry.end_notice_message_id(row['dispatch_id']),
        })

    def test_a_failed_receipt_beats_a_later_idle_document_in_either_order(self):
        import provider_retry
        state = self.root / 'state'
        when = self.now + timedelta(seconds=20)

        def one(order):
            row = self.launched()
            stored = registry.inspect(row['dispatch_id'])
            self._agent_file(stored, {
                'status': 'idle', 'attentionReason': 'finished', 'updatedAt': when.isoformat(),
            })
            self._receipt(stored, {
                'dispatch_id': stored['dispatch_id'], 'parent_id': 'parent-a', 'status': 'watching',
                'delivered': [], 'terminal': {
                    'reason': 'provider retry stuck', 'failure_code': 'provider_retry_stuck',
                    'status': 'idle', 'at': when.isoformat(),
                },
            }, state)
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}), \
                    patch.object(provider_retry, 'classify_scope', return_value=('model', {})):
                if order == 'disk_first':
                    registry.reservations(now=when)
                    flow.settle(stored['dispatch_id'], now=when)
                else:
                    flow.settle(stored['dispatch_id'], now=when)
                    registry.reservations(now=when)
            after = registry.inspect(stored['dispatch_id'])
            self.assertEqual(after['state'], 'failed', order)
            self.assertEqual(after['failure_code'], 'provider_retry_stuck', order)
            self.assertEqual(registry.reservations(now=when + timedelta(seconds=1)), [])

        one('disk_first')
        one('watcher_first')

    def test_a_replied_receipt_completes_and_clears_the_provider_hold_in_either_order(self):
        import provider_retry
        state = self.root / 'state'
        when = self.now + timedelta(seconds=20)
        cleared = []

        def one(order):
            row = self.launched()
            stored = registry.inspect(row['dispatch_id'])
            self._agent_file(stored, {
                'status': 'idle', 'attentionReason': 'finished', 'updatedAt': when.isoformat(),
            })
            self._receipt(stored, {
                'dispatch_id': stored['dispatch_id'], 'parent_id': 'parent-a', 'status': 'delivered',
                'delivered': ['terminal'], 'terminal': {
                    'reason': 'finished', 'status': 'idle', 'attentionReason': 'finished',
                    'replied': True, 'at': when.isoformat(),
                },
            }, state)
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}), \
                    patch.object(provider_retry, 'clear', side_effect=lambda *args, **kwargs: cleared.append(kwargs)):
                if order == 'disk_first':
                    registry.reservations(now=when)
                    flow.settle(stored['dispatch_id'], now=when + timedelta(seconds=1))
                else:
                    flow.settle(stored['dispatch_id'], now=when)
                    registry.reservations(now=when + timedelta(seconds=1))
            after = registry.inspect(stored['dispatch_id'])
            self.assertEqual(after['state'], 'completed', order)
            self.assertEqual(registry.reservations(now=when + timedelta(seconds=2)), [])

        one('disk_first')
        one('watcher_first')
        self.assertTrue(any(item.get('include_account') for item in cleared))

    def test_a_superseded_receipt_cancels_the_old_row(self):
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        state = self.root / 'state'
        when = self.now + timedelta(seconds=20)
        self._receipt(stored, {
            'dispatch_id': stored['dispatch_id'], 'status': 'delivered', 'delivered': ['terminal'],
            'terminal': {'reason': 'superseded by a later dispatch', 'status': 'running', 'at': when.isoformat()},
        }, state)
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            held = registry.reservations(now=when)
        after = registry.inspect(row['dispatch_id'])
        self.assertEqual(after['state'], 'canceled')
        self.assertEqual(held, [])
        self.assertIn('superseded', after['events'][-1].get('reason', ''))

    def test_a_later_dispatch_label_cancels_only_a_bound_previous_round(self):
        first = self.launched()
        stored = registry.inspect(first['dispatch_id'])
        second_task = dict(self.task, task_id='later-label')
        second = self.prepare(self.issue(second_task), second_task)
        with registry.transaction() as connection:
            new = registry.get(connection, 'dispatches', second['dispatch_id'])
            new.update(state='started', agent_id=stored['agent_id'],
                       launched_at=registry.stamp(self.now + timedelta(seconds=2)),
                       started_at=registry.stamp(self.now + timedelta(seconds=2)),
                       lease_until=registry.stamp(self.now + timedelta(minutes=5)))
            registry.save(connection, new)
        when = self.now + timedelta(seconds=30)
        self._agent_file(stored, {
            'status': 'running', 'updatedAt': when.isoformat(),
            'labels': {'router.dispatch_id': second['dispatch_id']},
        })
        registry.reservations(now=when)
        self.assertEqual(registry.inspect(stored['dispatch_id'])['state'], 'canceled')
        self.assertEqual(registry.inspect(second['dispatch_id'])['state'], 'started')

    def test_a_killed_watcher_is_caught_up_once_and_a_missing_receipt_is_not(self):
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        state = self.root / 'state'
        when = self.now + timedelta(seconds=20)
        self._agent_file(stored, {
            'status': 'idle', 'attentionReason': 'finished', 'updatedAt': when.isoformat(),
        })
        calls = []

        def host(payload):
            calls.append(payload)
            return {'ok': True, 'sent': True}

        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            registry.reservations(now=when)
            self.assertEqual(flow.deliver_end_notices(now=when, host=host), [])
        self.assertEqual(calls, [])
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'completed')

        watched = self.launched()
        watched_row = registry.inspect(watched['dispatch_id'])
        self._receipt(watched_row, {
            'dispatch_id': watched_row['dispatch_id'], 'parent_id': 'parent-a', 'status': 'watching',
            'delivered': [], 'terminal': {'reason': 'finished', 'status': 'idle', 'at': when.isoformat()},
        }, state)
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            registry.reservations(now=when)
            sent = flow.deliver_end_notices(now=when, host=host)
            self.assertEqual(sent, [watched_row['dispatch_id']])
            notice = registry.inspect(watched_row['dispatch_id'])['end_notice']
            self.assertEqual(notice['state'], 'sent')
            self.assertEqual(notice['source'], 'catchup')
            self.assertEqual(notice['message_id'], registry.end_notice_message_id(watched_row['dispatch_id']))
            self.assertEqual(calls[0]['operation'], 'notify_end')
            self.assertEqual(calls[0]['ended_as'], registry.inspect(watched_row['dispatch_id'])['state'])
            self.assertEqual(flow.deliver_end_notices(now=when + timedelta(seconds=1), host=host), [])
            self.assertEqual(len(calls), 1)

    @unittest.skipUnless(shutil.which('node'), 'node reads the vocabulary the bridge exports')
    def test_every_token_the_bridge_can_send_has_a_row_on_the_python_side(self):
        """The bridge names a cause by a token (`CONDITIONS`) and Python holds what it means and what to do
        (`HOST_CONDITIONS`, `WORKER_STATES`); a catch-up notice names the registry's state (`RECORDED_ENDS`). A token
        on one side only is advice that presumes no cause, or a state the notice calls unknown."""
        bridge = Path(__file__).resolve().parents[3] / 'setup' / 'paseo_dispatch_bridge.mjs'
        script = (f"const bridge = await import({json.dumps(bridge.as_uri())});"
                  'console.log(JSON.stringify({conditions: bridge.CONDITIONS, ends: bridge.RECORDED_ENDS}));')
        done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        exported = json.loads(done.stdout)
        conditions = exported['conditions']
        for code in ('worker_not_idle', 'worker_not_found'):
            self.assertEqual(set(conditions[code]) - set(registry.WORKER_STATES), set(), code)
        for code in ('host_connection_failed', 'host_request_failed', 'host_resume_failed'):
            self.assertEqual(set(conditions[code]) - set(flow.HOST_CONDITIONS), set(), code)
        sent = {token for code in ('host_connection_failed', 'host_request_failed', 'host_resume_failed')
                for token in conditions[code]}
        self.assertEqual(set(flow.HOST_CONDITIONS) - sent, set(), 'a row no token of the bridge reads')
        self.assertEqual(set(exported['ends']), set(registry._END_NOTICE_STATES))

    def test_a_notice_without_delivery_evidence_stays_due(self):
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        state = self.root / 'state'
        when = self.now + timedelta(seconds=20)
        self._agent_file(stored, {
            'status': 'idle', 'attentionReason': 'finished', 'updatedAt': when.isoformat(),
        })
        self._receipt(stored, {
            'dispatch_id': stored['dispatch_id'], 'parent_id': 'parent-a', 'status': 'delivery_failed',
            'delivered': [], 'pending': {'key': 'terminal', 'text': 'final answer'},
            'terminal': {'reason': 'finished', 'status': 'idle', 'at': when.isoformat()},
        }, state)

        def host(_payload):
            return {'ok': True, 'sent': False, 'already': True}

        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            registry.reservations(now=when)
            self.assertEqual(flow.deliver_end_notices(now=when, host=host), [])
            notice = registry.inspect(stored['dispatch_id'])['end_notice']
            self.assertEqual(notice['state'], 'due')
            self.assertNotIn('source', notice)

    def _due_notice(self, receipt_status='watching', **receipt):
        """A completed row whose watcher left its end notice due, and the state directory of its receipt."""
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        state = self.root / 'state'
        when = self.now + timedelta(seconds=20)
        self._agent_file(stored, {'status': 'idle', 'attentionReason': 'finished', 'updatedAt': when.isoformat()})
        self._receipt(stored, dict({
            'dispatch_id': stored['dispatch_id'], 'parent_id': stored['parent_id'], 'status': receipt_status,
            'delivered': [], 'terminal': {'reason': 'finished', 'status': 'idle', 'at': when.isoformat()},
        }, **receipt), state)
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            registry.reservations(now=when)
        with registry.transaction() as connection:   # the fixture's rows share one worker; this one has its own
            current = registry.get(connection, 'dispatches', row['dispatch_id'])
            current['agent_id'] = 'worker-' + row['dispatch_id']
            registry.save(connection, current)
        return registry.inspect(row['dispatch_id']), state, when

    def _resume(self, stored, task_id, parent_id=None, launched=None):
        """A later `roll --resume` of the stored row's worker, claimed and relabeled, its turn not yet observed."""
        task = dict(self.task, task_id=task_id)
        later = self.prepare(self.issue(task), task)
        launched = launched or self.now + timedelta(minutes=5)
        registry.claim(later['request'], now=self.now)
        with registry.transaction() as connection:
            row = registry.get(connection, 'dispatches', later['dispatch_id'])
            row.update(operation='resume', agent_id=stored['agent_id'], parent_id=parent_id or stored['parent_id'],
                       launched_at=registry.stamp(launched))
            registry.save(connection, row)
        return later, launched

    def _observe_resume(self, later, stored, launched, landed):
        """What `observe` writes for the resume: its prompt landed and its turn already finished (a newer user message,
        idle/finished: no run was seen), or the worker still shows the previous turn, idle/finished with no newer one."""
        changes = {'attentionReason': 'finished'}
        if landed:
            changes['lastUserMessageAt'] = (launched + timedelta(seconds=2)).isoformat()
        registry.observe(later['dispatch_id'], self.snapshot(later, 'idle', id=stored['agent_id'],
                         updatedAt=(launched + timedelta(seconds=5)).isoformat(), **changes), now=launched + timedelta(seconds=6))
        return registry.inspect(later['dispatch_id'])

    def test_a_later_turn_of_the_same_parent_decides_a_due_notice_only_once_it_landed(self):
        # dispatch-lifecycle.md: the parent owns the end message of a worker it gave a later turn that landed. A later
        # turn still on its way decides nothing; one that ended without landing leaves this notice to be sent.
        # Two paths: the watcher saw the later labels and left a claim; the watcher died with the notice pending.
        paths = {
            'claim': dict(receipt_status='continued', continued_by='set-below',
                          pending={'key': 'terminal', 'text': 'notice'},
                          terminal={'reason': 'superseded by a later dispatch', 'status': 'idle'}),
            'pending': dict(pending={'key': 'terminal', 'text': 'notice'}),
        }
        for path_name, receipt in paths.items():
            calls = []

            def host(payload):
                calls.append(payload)
                return {'ok': True, 'sent': True, 'message_id': registry.end_notice_message_id(payload['dispatch_id'])}

            # landed: the parent continued the worker, nothing is sent
            stored, state, when = self._due_notice(**receipt)
            self.assertEqual(stored['end_notice']['state'], 'due', path_name)
            later, launched = self._resume(stored, f'{path_name}-landed')
            self.assertTrue(self._observe_resume(later, stored, launched, landed=True).get('started_at'))
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
                self.assertEqual(flow.deliver_end_notices(now=when, host=host), [])
            self.assertEqual(calls, [], path_name)
            self.assertEqual(registry.inspect(stored['dispatch_id'])['end_notice'], {
                'state': 'sent', 'message_id': registry.end_notice_message_id(stored['dispatch_id']),
                'source': 'continued', 'continued_by': later['dispatch_id']}, path_name)

            # on its way: observed bound, its prompt not landed (the shape `observe` writes), nothing decided
            stored, state, when = self._due_notice(**receipt)
            later, launched = self._resume(stored, f'{path_name}-unlanded')
            observed = self._observe_resume(later, stored, launched, landed=False)
            self.assertTrue(observed.get('observed_at'))
            self.assertIsNone(observed.get('started_at'))
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
                self.assertEqual(flow.deliver_end_notices(now=when, host=host), [])
            self.assertEqual(calls, [], path_name)
            self.assertEqual(registry.inspect(stored['dispatch_id'])['end_notice']['state'], 'due', path_name)

            # it ended without landing (a refused or rolled-back resume): this notice is sent with its own reply
            with registry.transaction() as connection:
                row = registry.get(connection, 'dispatches', later['dispatch_id'])
                registry.event(row, 'create_failed', launched + timedelta(seconds=30), 'host_resume_failed')
                registry.save(connection, row)
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
                self.assertEqual(flow.deliver_end_notices(now=when, host=host), [stored['dispatch_id']])
            self.assertEqual([call['dispatch_id'] for call in calls], [stored['dispatch_id']], path_name)
            self.assertEqual(registry.inspect(stored['dispatch_id'])['end_notice']['source'], 'catchup', path_name)

        # Another parent's turn and an earlier turn continue nothing, landed or not.
        for task_id, parent_id, launched in (('other-parent', 'parent-b', None),
                                             ('earlier', None, self.now - timedelta(minutes=5))):
            stored, state, when = self._due_notice()
            later, launched = self._resume(stored, task_id, parent_id=parent_id, launched=launched)
            with registry.transaction() as connection:
                row = registry.get(connection, 'dispatches', later['dispatch_id'])
                row['started_at'] = registry.stamp(launched)
                registry.save(connection, row)
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
                self.assertEqual(flow.deliver_end_notices(now=when, host=lambda _p: {'ok': True, 'sent': True}),
                                 [stored['dispatch_id']], task_id)

    def test_a_notice_whose_send_outcome_was_unknown_records_how_it_ended_and_the_id_it_ended_on(self):
        # paseo_dispatch_bridge.mjs deliverNotice: found in the parent's timeline, sent once under a new id, or given up.
        used = hashlib.sha256(b'another id').hexdigest()
        for answer, source, sent in (
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'outcome': 'found', 'message_id': used},
                 'catchup_found', False),
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'outcome': 'native', 'message_id': used},
                 'catchup_native', False),
                ({'ok': True, 'sent': True, 'message_id': used, 'outcome': 'resent'}, 'catchup_resent', True),
                # a catch-up retry reading a receipt settled by catch-up preserves catchup_* provenance
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'delivery_owner': 'catchup',
                  'delivery_outcome': 'native', 'message_id': used}, 'catchup_native', False),
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'delivery_owner': 'catchup',
                  'delivery_outcome': 'found', 'message_id': used}, 'catchup_found', False),
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'delivery_owner': 'catchup',
                  'delivery_outcome': 'resent', 'message_id': used}, 'catchup_resent', False),
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'delivery_owner': 'catchup',
                  'message_id': used}, 'catchup', False),
                # a catch-up that reads a receipt the watcher resolved (or older receipt without delivery_owner)
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'delivery_outcome': 'resent',
                  'message_id': used}, 'watcher_resent', False),
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'delivery_outcome': 'native',
                  'message_id': used}, 'watcher_native', False),
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered', 'delivery_outcome': 'found',
                  'message_id': used}, 'watcher_found', False),
                ({'ok': True, 'sent': False, 'already': True, 'evidence': 'delivered',
                  'message_id': used}, 'watcher', False)):
            stored, state, when = self._due_notice()
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
                got = flow.deliver_end_notices(now=when, host=lambda _payload, answer=answer: answer)
            self.assertEqual(got, [stored['dispatch_id']] if sent else [])
            notice = registry.inspect(stored['dispatch_id'])['end_notice']
            self.assertEqual((notice['source'], notice['message_id']), (source, used))
        for outcome in ('found', 'resent', 'native'):
            stored, _state, _when = self._due_notice('delivered', delivered=['terminal'], delivery_outcome=outcome,
                                                     delivery_message_id=used)
            self.assertEqual((stored['end_notice']['source'], stored['end_notice']['message_id']), ('watcher_' + outcome, used))
        stored, _state, _when = self._due_notice('delivered', delivered=['terminal'])
        self.assertEqual((stored['end_notice']['source'], stored['end_notice']['message_id']),
                         ('watcher', registry.end_notice_message_id(stored['dispatch_id'])))

    def test_a_collectors_notice_paseo_left_unknown_goes_out_under_a_new_id_and_one_given_up_is_named(self):
        # Rule (dispatch_flow.deliver_notice): Paseo answers an id whose first send failed `outcome_unknown` for good.
        def paseo(takes_from):
            ids = []

            def send(payload):
                if payload['message_id'] not in ids:
                    ids.append(payload['message_id'])
                return {'sent': True} if len(ids) >= takes_from else {'sent': False, 'error': 'agent_request_outcome_unknown'}
            return ids, send
        row = registry.record_external_launch('dot', 'task_a', 'decision-dot', {'provider': 'dot'}, parent_id='parent-a')
        with patch.object(flow.time, 'sleep') as slept:
            ids, send = paseo(takes_from=2)
            self.assertTrue(flow.deliver_notice('parent-a', 'done', 'key', dispatch_id=row['dispatch_id'], send=send)['sent'])
            self.assertEqual(ids, [flow.notice_message_id('key'), flow.notice_message_id('key', 1)])
            self.assertEqual([call.args[0] for call in slept.call_args_list],
                             [*flow.NOTICE_RETRY_SECONDS, flow.NOTICE_RESEND_SECONDS[0]])
            self.assertEqual(registry.name_undelivered('parent-a'), [])
            _, send = paseo(takes_from=99)
            self.assertFalse(flow.deliver_notice('parent-a', 'done', 'key', dispatch_id=row['dispatch_id'], send=send)['sent'])
            self.assertEqual([item['dispatch_id'] for item in registry.name_undelivered('parent-a')], [row['dispatch_id']])
            # Given up again and then delivered by a later run of the collector: nothing is left to name.
            flow.deliver_notice('parent-a', 'done', 'key', dispatch_id=row['dispatch_id'], send=send)
            flow.deliver_notice('parent-a', 'done', 'key', dispatch_id=row['dispatch_id'], send=lambda payload: {'already': True, 'message_id': 'c' * 64})
        self.assertEqual(registry.name_undelivered('parent-a'), [])
        self.assertEqual(registry.inspect(row['dispatch_id'])['end_notice']['message_id'], 'c' * 64)   # the id it arrived under

    def test_collector_key_conflict_is_not_retryable_or_parent_unavailable(self):
        row = registry.record_external_launch('dot', 'task_a', 'decision-dot', {'provider': 'dot'}, parent_id='parent-a')
        with patch.object(flow.time, 'sleep') as slept:
            sent = []
            def send(payload):
                sent.append(payload)
                return {'sent': False, 'error': 'agent_request_key_conflict'}
            self.assertFalse(flow.deliver_notice('parent-a', 'done', 'key', dispatch_id=row['dispatch_id'], send=send)['sent'])
            self.assertEqual(len(sent), 1)
            slept.assert_not_called()
        # Given up at once, with no hour of tries: the parent's answer says so without naming a time.
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}):
            named = flow.name_undelivered({}, SimpleNamespace(stage='plan', dry_run=False))
        self.assertEqual([item['dispatch_id'] for item in named['undelivered_end_notices']], [row['dispatch_id']])
        meaning = named['undelivered_end_notices_meaning']
        self.assertNotIn('more than an hour', meaning)
        self.assertIn('get_agent_status', meaning)
        self.assertIn('continuation_argv', meaning)

    def test_a_due_notice_waits_while_its_live_watcher_holds_the_receipt(self):
        # dispatch_registry._watcher_owns_receipt: the bridge refuses a catch-up (watcher_pending) while a live
        # `--watch <id>` process holds the receipt's lock, so a reader does not ask it. Only that process counts.
        receipt = {'pending': {'key': 'terminal', 'text': 'notice'}}
        children = []

        def start(*args):
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', *args])
            children.append(child)
            return child

        def readers(stored, state, when, pid):
            note = state / 'paseo-notifications' / f"{stored['dispatch_id']}.json"
            document = json.loads(note.read_text(encoding='utf-8'))
            note.write_text(json.dumps(dict(document, pid=pid)), encoding='utf-8')
            note.with_name(note.name + '.lock').write_text(str(pid), encoding='utf-8')
            mine = [stored['dispatch_id']]
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
                return ([d for d in registry.needs_reader(now=when)['due'] if d in mine],
                        [item['dispatch_id'] for item in registry.due_end_notices(now=when) if item['dispatch_id'] in mine])
        try:
            stored, state, when = self._due_notice(**receipt)
            did = stored['dispatch_id']
            watcher = start('paseo_dispatch_bridge.mjs', '--watch', did)
            other = start()
            self.assertEqual(readers(stored, state, when, watcher.pid), ([], []))
            self.assertEqual(readers(stored, state, when, other.pid), ([did], [did]))
            watcher.terminate()
            watcher.wait(10)
            self.assertEqual(readers(stored, state, when, watcher.pid), ([did], [did]))

            # a later turn of the parent that landed is still recorded while a live watcher holds the receipt
            stored, state, when = self._due_notice(**receipt)
            watcher = start('paseo_dispatch_bridge.mjs', '--watch', stored['dispatch_id'])
            later, launched = self._resume(stored, 'watched-landed')
            self._observe_resume(later, stored, launched, landed=True)
            self.assertEqual(readers(stored, state, when, watcher.pid), ([stored['dispatch_id']], []))
            notice = registry.inspect(stored['dispatch_id'])['end_notice']
            self.assertEqual((notice['state'], notice['source'], notice['continued_by']),
                             ('sent', 'continued', later['dispatch_id']))
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
                child.wait(10)

    def test_a_notice_given_up_as_undelivered_is_named_once_in_its_own_parents_next_router_answer(self):
        # dispatch_flow.name_undelivered: no read's answer carries it (a gate read, a watcher's settle, the tray's log);
        # the row's end_notice is the record, and the parent's own router call is the first sign it takes turns again.
        used = hashlib.sha256(b'third id').hexdigest()
        answers = {'catchup': {'ok': True, 'sent': False, 'error': 'notice_undelivered', 'outcome': 'undelivered', 'message_id': used},
                   'catchup_retry': {'ok': True, 'sent': False, 'error': 'notice_undelivered', 'delivery_owner': 'catchup', 'message_id': used},
                   'watcher': {'ok': True, 'sent': False, 'error': 'notice_undelivered', 'message_id': used}}
        parent = self.task['parent_agent_id']
        given_up = []
        for who, answer in answers.items():
            receipt = {'pending': {'key': 'terminal', 'text': 'notice'}} if who == 'catchup' else {'pending': None}
            stored, state, when = self._due_notice('watching' if who == 'catchup' else 'undelivered', **receipt)
            with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}), \
                    patch.object(flow, 'paseo_config', return_value={'daemon': 'fixture'}), \
                    patch.object(flow, 'host_call', return_value=answer):
                self.assertEqual(flow.end_notices({}, now=when), {}, who)
            notice = registry.inspect(stored['dispatch_id'])['end_notice']
            expected_source = 'watcher_undelivered' if who == 'watcher' else 'catchup_undelivered'
            self.assertEqual((notice['state'], notice['source'], notice['message_id']), ('sent', expected_source, used))
            given_up.append(stored['dispatch_id'])

        def answer_of(stage, action=None, actual=parent, table=False):
            args = SimpleNamespace(stage=stage, dispatch_action=action, dry_run=False)
            with patch.dict(os.environ, {'PASEO_AGENT_ID': actual}):
                return flow.name_undelivered({'status': 'ok'}, args, table)
        # Not to another parent, not to a caller with no Paseo parent (the tray), not to a watcher's own steps.
        self.assertEqual(answer_of('roll', actual='parent-b'), {'status': 'ok'})
        self.assertEqual(answer_of('roll', actual=''), {'status': 'ok'})
        self.assertEqual(answer_of('dispatch', 'settle'), {'status': 'ok'})
        self.assertEqual(answer_of('dispatch', 'fallback'), {'status': 'ok'})
        # Not in an answer printed as the plan table, which shows no such key; nothing is spent there.
        self.assertEqual(answer_of('plan', table=True), {'status': 'ok'})
        self.assertFalse(any(registry.inspect(d)['end_notice'].get('named_at') for d in given_up))
        named = answer_of('roll')
        self.assertEqual(sorted(item['dispatch_id'] for item in named['undelivered_end_notices']), sorted(given_up))
        self.assertEqual(named['undelivered_end_notices_meaning'], flow.UNDELIVERED_MEANING)
        self.assertEqual(answer_of('dispatch', 'reconcile'), {'status': 'ok'})   # named once
        # Every stage's answer goes through it (route_judge._run_stage).
        import route_judge
        seen = []
        for table in (False, True):
            with patch.object(route_judge, '_stage_result', return_value=({'status': 'ok'}, 0, table)), \
                    patch.object(flow, 'name_undelivered',
                                 side_effect=lambda result, args, table: seen.append((args.stage, table)) or result), \
                    patch.object(route_judge, 'render', return_value=''), patch('builtins.print'):
                route_judge._run_stage(route_judge.build_parser().parse_args(['plan', '--input', '-']))
        self.assertEqual(seen, [('plan', False), ('plan', True)])

    def _failed_attempt(self, code=None):
        """A launched dispatch whose worker ended in an error, its watcher dead with the end notice due: the end time."""
        self._attempts = getattr(self, '_attempts', 0) + 1
        task = dict(self.task, task_id=f'attempt-{self._attempts}')
        row = self.prepare(self.issue(task), task)
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        ended = self.now + timedelta(seconds=30)
        with registry.transaction() as connection:
            current = registry.get(connection, 'dispatches', row['dispatch_id'])
            current['agent_id'] = 'worker-' + row['dispatch_id']
            registry.save(connection, current)
        registry.observe(row['dispatch_id'], self.snapshot(row, 'error', id='worker-' + row['dispatch_id'],
                         attentionReason='error', updatedAt=ended.isoformat()), now=ended)
        with registry.transaction() as connection:
            current = registry.get(connection, 'dispatches', row['dispatch_id'])
            if code:
                current['failure_code'] = code
            current['end_notice'] = {'state': 'due', 'message_id': registry.end_notice_message_id(row['dispatch_id'])}
            registry.save(connection, current)
        stored = registry.inspect(row['dispatch_id'])
        self.assertEqual(stored['state'], 'failed')
        return stored, ended

    def test_an_attempt_whose_fallback_may_still_relaunch_has_no_end_notice_until_its_chain_is_final(self):
        # dispatch_registry._chain_hold: one brief gets one end notice, when its chain is final. Fallback is on, as by
        # default. Each case is one attempt; the notice is asked for through the catch-up (deliver_end_notices).
        import dispatch_fallback
        self.assertTrue(dispatch_fallback.enabled())
        soon = timedelta(seconds=registry.RUN_LEASE // 2)

        def handled(stored, outcome, **fields):
            def change(fallback):
                fallback.update(fields)
                fallback['handled'] = {**(fallback.get('handled') or {}), stored['dispatch_id']: outcome}
            registry.update_fallback(stored['dispatch_id'], change)

        def ask(stored, at):
            calls = []

            def host(payload):
                calls.append(payload['dispatch_id'])
                return {'ok': True, 'sent': True, 'message_id': registry.end_notice_message_id(payload['dispatch_id'])}
            flow.deliver_end_notices(now=at, host=host)
            return stored['dispatch_id'] in calls, registry.inspect(stored['dispatch_id'])['end_notice']

        # A covered failure no observer took yet: it waits while a fallback step may still take it ...
        stored, ended = self._failed_attempt()
        self.assertTrue(dispatch_fallback.failure_of(stored)['covered'])
        self.assertEqual(ask(stored, ended + soon), (False, {'state': 'due', 'message_id': registry.end_notice_message_id(stored['dispatch_id'])}))
        # ... and past the time a fallback step holds its claim it is closed in its chain and sent; no later step relaunches it.
        sent, notice = ask(stored, ended + timedelta(seconds=registry.RUN_LEASE + 1))
        self.assertEqual((sent, notice['state'], notice['source']), (True, 'sent', 'catchup'))
        closed = registry.inspect(stored['dispatch_id'])['fallback']['handled'][stored['dispatch_id']]
        self.assertEqual((closed['action'], closed['result']), ('final', 'not_handled'))
        self.assertEqual(dispatch_fallback.handle(stored['dispatch_id'], judge=object(), host=lambda _p: {'ok': False}), closed)

        # A step in progress (its claim inside its own until) waits; a scheduled retry waits while its guard holds.
        stored, ended = self._failed_attempt()
        handled(stored, {'action': 'pending', 'at': registry.stamp(ended), 'until': registry.stamp(ended + soon * 2)})
        self.assertFalse(ask(stored, ended + soon)[0])
        stored, ended = self._failed_attempt()
        handled(stored, {'action': 'scheduled', 'retry_at': registry.stamp(ended + soon)}, state='retrying',
                retry_of=stored['dispatch_id'], retry_at=registry.stamp(ended + soon), until=registry.stamp(ended + soon * 3))
        self.assertFalse(ask(stored, ended + soon * 2)[0])
        # Past the guard the retry never starts (its claim retires it), so the notice goes.
        self.assertTrue(ask(stored, ended + soon * 4)[0])

        # Relaunched: another attempt carries the brief and its own notice reports it; this one is not owed.
        stored, ended = self._failed_attempt()
        handled(stored, {'action': 'relaunched', 'dispatch_id': 'attempt-2'})
        sent, notice = ask(stored, ended + soon)
        self.assertEqual((sent, notice['state'], notice['source']), (False, 'sent', 'relaunched'))

        # Final: sent at once.
        stored, ended = self._failed_attempt()
        handled(stored, {'action': 'final', 'result': 'blocked'})
        self.assertTrue(ask(stored, ended + soon)[0])

        # A failure the fallback does not cover, and any failure once the fallback is switched off, is sent at once.
        stored, ended = self._failed_attempt('task_input_rejected')
        self.assertFalse(dispatch_fallback.failure_of(stored)['covered'])
        self.assertTrue(ask(stored, ended + soon)[0])
        stored, ended = self._failed_attempt()
        with patch.dict(os.environ, {'AGENTCOMPASS_ROLL_FALLBACK': 'off'}):
            self.assertTrue(ask(stored, ended + soon)[0])

    def test_a_covered_failure_settled_by_a_read_without_reconcile_still_gets_its_fallback(self):
        # dispatch_registry._awaits_fallback: whichever reader settled a dead watcher's failure (here the reservation read
        # that settles from Paseo's agent JSON, as the gate's read and another watcher's settle do), reconcile observes
        # the failed attempt inside its hold, so its watcher is restarted and the fallback runs.
        self._attempts = getattr(self, '_attempts', 0) + 1
        task = dict(self.task, task_id=f'attempt-{self._attempts}')
        row = self.prepare(self.issue(task), task)
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        stored = registry.inspect(row['dispatch_id'])
        state = self.root / 'state'
        when = self.now + timedelta(seconds=20)
        self._agent_file(stored, {'status': 'error', 'attentionReason': 'error', 'updatedAt': when.isoformat()})
        self._receipt(stored, {'dispatch_id': stored['dispatch_id'], 'parent_id': stored['parent_id'], 'status': 'watching',
                               'delivered': [], 'pending': None, 'seen': True}, state)
        observed = []

        def host(payload):
            observed.append((payload['operation'], payload['dispatch_id']))
            return {'ok': True, 'agent': None}
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            registry.reservations(now=when)
            settled = registry.inspect(stored['dispatch_id'])
            self.assertEqual((settled['state'], settled['end_notice']['state']), ('failed', 'due'))
            self.assertNotIn('fallback', settled)
            flow.reconcile(None, host=host, now=when + timedelta(seconds=1))
            self.assertEqual(observed, [('observe', stored['dispatch_id'])])
            # The hold is the bound: RUN_LEASE after the registry recorded the end, it is not observed any more.
            observed.clear()
            flow.reconcile(None, host=host, now=registry.parse(settled['released_at']) + timedelta(seconds=registry.RUN_LEASE))
            self.assertEqual(observed, [])

    def test_a_waiting_notice_costs_a_reader_nothing_until_it_can_move(self):
        # dispatch_registry.due_end_notices returns a notice only once it can move: a resend interval's end, a chain
        # hold's end, a scheduled retry's guard. needs_reader answers the same, reading only.
        import re
        bridge = (Path(registry.__file__).resolve().parents[3] / 'setup' / 'paseo_dispatch_bridge.mjs').read_text(encoding='utf-8')
        declared = re.search(r'const RESEND_AFTER_MS = Object\.freeze\(\[([^\]]*)\]\)', bridge).group(1)
        import math
        self.assertEqual(tuple(math.prod(int(n) for n in part.split('*')) // 1000 for part in declared.split(',')),
                         registry.RESEND_AFTER_SECONDS)
        state = self.root / 'state'
        sent_at = self.now + timedelta(seconds=20)
        resend, _state, _when = self._due_notice(pending={'key': 'terminal', 'text': 'x', 'saved_at': sent_at.isoformat(),
                                                          'sent_at': sent_at.isoformat(), 'unknown': True})
        held, ended = self._failed_attempt()
        scheduled, ended_too = self._failed_attempt()
        guard = ended_too + timedelta(seconds=1500)

        def change(fallback):
            fallback.update(state='retrying', retry_of=scheduled['dispatch_id'], retry_at=registry.stamp(guard - timedelta(seconds=600)),
                            until=registry.stamp(guard))
            fallback['handled'] = {scheduled['dispatch_id']: {'action': 'scheduled', 'retry_at': fallback['retry_at']}}
        registry.update_fallback(scheduled['dispatch_id'], change)
        times = {resend['dispatch_id']: sent_at + timedelta(seconds=registry.RESEND_AFTER_SECONDS[0]),
                 held['dispatch_id']: ended + timedelta(seconds=registry.RUN_LEASE), scheduled['dispatch_id']: guard}
        calls = []

        def host(payload):
            calls.append(payload['dispatch_id'])
            return {'ok': True, 'sent': True, 'message_id': registry.end_notice_message_id(payload['dispatch_id'])}
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            early = ended + timedelta(seconds=60)
            for _read in range(3):
                flow.deliver_end_notices(now=early, host=host)
            self.assertEqual(calls, [], 'three reads, three waiting notices, no host call')
            answer = registry.needs_reader(now=early)
            # Only the unhandled failure needs a reader now: reconcile observes it so its fallback runs.
            self.assertEqual((answer['needed'], answer['due'], answer['observe']), (True, [], [held['dispatch_id']]))
            self.assertEqual(registry.parse(answer['next_at']), min(times.values()))
            # Each is returned once its time has come, and not before.
            for dispatch_id, at in sorted(times.items(), key=lambda item: item[1]):
                before = registry.needs_reader(now=at - timedelta(seconds=1))
                self.assertNotIn(dispatch_id, before['due'])
                self.assertIn(dispatch_id, registry.needs_reader(now=at)['due'])
                self.assertEqual(registry.inspect(dispatch_id)['end_notice']['state'], 'due', 'needs_reader writes nothing')
                calls.clear()
                flow.deliver_end_notices(now=at - timedelta(seconds=1), host=host)
                self.assertNotIn(dispatch_id, calls)
                flow.deliver_end_notices(now=at, host=host)
                self.assertIn(dispatch_id, calls)
            self.assertEqual(registry.needs_reader(now=guard + timedelta(seconds=1)),
                             {'needed': False, 'due': [], 'observe': [], 'next_at': None})

    def _resume_row(self):
        self._resumes = getattr(self, '_resumes', 0) + 1
        task = dict(self.task, task_id=f'resume-{self._resumes}')
        return registry.prepare(self.issue(task)['decision_id'], task, self.launch, self.usage, accounts=self.accounts,
                                now=self.now, resume_agent_id='w-vanished', fallback_prompt='Only fixture work')

    def test_a_launching_claim_belongs_to_the_roll_that_made_it(self):
        # dispatch_registry._in_flight_claim and fallback_to_create: a reconcile that runs while roll's automatic resume
        # is in flight, the worker no longer listed, leaves the claim to roll; roll creates a worker only on a claim that
        # is still its own, so no worker runs without the row that binds it. The two run interleaved for real.
        import threading
        import account_fleet as fleet
        import usage_reading as readings

        def run(lose_claim):
            row = self._resume_row()
            in_resume, go_on, created = threading.Event(), threading.Event(), []

            def host(payload):
                if payload['operation'] == 'resume':
                    in_resume.set()
                    go_on.wait(10)
                    return {'ok': False, 'sent': False, 'error': 'worker_not_found', 'condition': 'absent'}
                if payload['operation'] == 'create':
                    created.append(payload['dispatch_id'])
                    return {'ok': True, 'sent': True, 'agent': self.snapshot(row, id='w-new'),
                            'completion_notification': {'status': 'watching'}}
                if payload.get('agent_id') == 'w-new':
                    return {'ok': True, 'agent': self.snapshot(row, id='w-new')}
                return {'ok': True, 'agent': None, 'missing': True}
            result = {}
            with patch.object(fleet, 'load_accounts', return_value=self.accounts), \
                    patch.object(readings, 'usage_snapshot', return_value=self.usage):
                roll_thread = threading.Thread(target=lambda: result.update(
                    flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)))
                roll_thread.start()
                self.assertTrue(in_resume.wait(10))
                claimed = registry.inspect(row['dispatch_id'])
                self.assertEqual((claimed['state'], claimed['agent_id']), ('launching', 'w-vanished'))
                # The periodic reconcile, while roll's resume is still out.
                flow.reconcile(None, host=lambda payload: {'ok': True, 'agent': None, 'missing': True})
                if lose_claim:   # another step settled the row in the meantime
                    registry.release(row['dispatch_id'], 'parent-a', 'settled elsewhere', failed=True)
                go_on.set()
                roll_thread.join(10)
            return row, result, created

        row, result, created = run(lose_claim=False)
        after = registry.inspect(row['dispatch_id'])
        self.assertEqual(created, [row['dispatch_id']])
        self.assertEqual((after['state'], after['agent_id'], after['operation']), ('started', 'w-new', 'create'))
        self.assertEqual((result['state'], result['agent_id']), ('started', 'w-new'))
        self.assertIn(row['dispatch_id'], [r['dispatch_id'] for r in registry.reservations()])

        row, result, created = run(lose_claim=True)
        self.assertEqual(created, [])
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'failed')
        self.assertEqual(result['state'], 'failed')

        # Past its create window a claim no observation bound is no roll's any more: a removed worker cancels it.
        row = self._resume_row()
        registry.claim(row['request'], now=self.now)
        late = registry.create_deadline(registry.inspect(row['dispatch_id']))
        flow.reconcile(row['dispatch_id'], host=lambda _p: {'ok': True, 'agent': None, 'missing': True}, now=late)
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'canceled')

    def test_a_create_observed_idle_after_its_prompt_reads_as_before(self):
        # The `started_at` an observation keeps for a delivered prompt is a resume's (its turn landing on a worker an
        # earlier round used); a create's states stay as they were: launched until its run is seen or it finishes.
        row = self.prepare()
        registry.claim(row['request'], now=self.now)
        prompt = (self.now + timedelta(seconds=5)).isoformat()
        first = registry.observe(row['dispatch_id'], self.snapshot(row, 'idle', lastUserMessageAt=prompt,
                                 updatedAt=(self.now + timedelta(seconds=6)).isoformat()), now=self.now + timedelta(seconds=7))
        self.assertEqual((first['state'], first.get('started_at')), ('launched', None))
        second = registry.observe(row['dispatch_id'], self.snapshot(row, 'idle', lastUserMessageAt=prompt,
                                  updatedAt=(self.now + timedelta(seconds=8)).isoformat()), now=self.now + timedelta(seconds=9))
        self.assertEqual(second['state'], 'launched')

    def test_a_removed_worker_leaves_its_notice_due_for_the_catch_up(self):
        # missing_agent is a terminal writer like settle_create and observe: it records the end notice too.
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        state = self.root / 'state'
        self._receipt(stored, {'dispatch_id': stored['dispatch_id'], 'parent_id': stored['parent_id'], 'status': 'watching',
                               'delivered': [], 'pending': None, 'seen': True}, state)
        calls = []
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}):
            registry.missing_agent(stored['dispatch_id'], stored['agent_id'], now=self.now + timedelta(minutes=1))
            removed = registry.inspect(stored['dispatch_id'])
            self.assertEqual(removed['state'], 'canceled')
            self.assertEqual(removed['end_notice']['state'], 'due')
            sent = flow.deliver_end_notices(now=self.now, host=lambda payload: calls.append(payload) or {'ok': True, 'sent': True})
        self.assertEqual(sent, [stored['dispatch_id']])
        self.assertEqual([(c['operation'], c['ended_as']) for c in calls], [('notify_end', 'canceled')])
        self.assertEqual(registry.inspect(stored['dispatch_id'])['end_notice']['source'], 'catchup')

    def test_one_report_channel_is_injected_and_a_watched_prompt_can_be_rebuilt_unwatched(self):
        import roll
        watched, _ = roll.prepare_worker_prompt('Do work', 'parent-a', watched=True)
        plain, _ = roll.prepare_worker_prompt('Do work', 'parent-a', watched=False)
        self.assertIn('本派发有完成监视', watched)
        self.assertIn('不要发送 `[Worker final report]`', watched)
        self.assertNotIn('## 无完成监视', watched)
        self.assertIn('[Worker final report]', plain)
        self.assertNotIn('## 有完成监视', plain)
        self.assertIn('send_agent_prompt', watched)
        self.assertIn('notifyOnFinish: false', watched)
        again, _ = roll.prepare_worker_prompt(watched, 'parent-a', watched=True)
        self.assertEqual(watched, again)
        self.assertEqual(again.count('Parent session agent ID: `parent-a`.'), 1)
        rebuilt, _ = roll.prepare_worker_prompt(watched, 'parent-a', watched=False)
        self.assertIn('## 无完成监视', rebuilt)
        self.assertNotIn('## 有完成监视', rebuilt)
        self.assertEqual(rebuilt.count('Parent session agent ID: `parent-a`.'), 1)

    def test_bridge_env_hands_the_watcher_a_settle_command(self):
        argv = json.loads(flow.bridge_env()['AGENTCOMPASS_SETTLE_ARGV'])
        self.assertIn('--dispatch-action', argv)
        self.assertIn('settle', argv)

    def test_settle_writes_completed_from_the_watcher_receipt_without_a_host_call(self):
        row = self.launched()
        stored = registry.inspect(row['dispatch_id'])
        state = self.root / 'state'
        note = state / 'paseo-notifications' / f"{stored['dispatch_id']}.json"
        note.parent.mkdir(parents=True)
        when = self.now + timedelta(seconds=20)
        note.write_text(json.dumps({
            'dispatch_id': stored['dispatch_id'], 'status': 'delivered',
            'terminal': {'reason': 'finished', 'status': 'idle', 'attentionReason': 'finished',
                         'at': when.isoformat(), 'replied': True},
        }), encoding='utf-8')
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}), \
                patch.object(flow, 'host_call', side_effect=AssertionError('host')):
            settled = flow.settle(stored['dispatch_id'], now=when)
            self.assertEqual(settled['state'], 'completed')
            self.assertEqual(registry.reservations(now=when), [])
            again = flow.settle(stored['dispatch_id'], now=when + timedelta(seconds=1))
            self.assertEqual(again['state'], 'completed')
            with self.assertRaises(ValueError):
                flow.settle('../outside', now=when)

    def test_argon_and_flash_budget_units_agree_in_both_windows(self):
        accounts = axis_scores.five_axis_overlay(self.accounts)
        account = accounts['accounts']['antigravity']
        account['capacity_usd'] = {'gemini-weekly': 120.0, 'gemini-5h': 18.0}      # fixture capacity: the units are what is tested
        for model in ('gemini-4-argon-high', 'gemini-3.8-flash-high'):
            info = accounts['models'][model]
            budget = quota_economy.bundle_task_usd(account, model, 1, info=info)
            for wid in ('gemini-weekly', 'gemini-5h'):
                pct = quota_economy.unit_rate(account, wid, model, info=info)
                self.assertAlmostEqual(pct * quota_economy.capacity_usd(account, wid) / 100, budget)

    @pytest.mark.slow
    def test_cli_prepare_launch_and_automatic_status_reconcile_fake_host(self):
        # Exercise the executable entrypoints, not only the in-memory state machine.
        import route_judge
        import scorer_client
        import usage_reading
        raw = {'providers': {'claude-lab': {'fetched_at': self.now.isoformat(), 'stale': False,
                    'available': True, 'windows': self.usage['accounts']['claude-lab']['windows']}}}
        (self.root / 'usage.json').write_text(json.dumps(raw))
        packet = self.root / 'packet.json'
        script = str(Path(route_judge.__file__))
        def cli(*args):
            result = subprocess.run([sys.executable, '-B', script, *args], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)
        self.task['constraints'] = {'bundle': 'lab_sonnet55_high'}
        task_file = self.root / 'task.json'
        task_file.write_text(json.dumps({'task': self.task}))
        decision = cli('plan', '--input', str(task_file))
        self.assertTrue(decision['bound'])
        self.assertEqual(decision['choice'], 'lab_sonnet55_high')
        self.assertEqual(registry.reservations(), [])
        packet.write_text(json.dumps({'decision_id': decision['decision_id'], 'task': self.task, 'launch': self.launch}))
        prepared = cli('dispatch', '--input', str(packet))
        fake = self.root / 'fake-host.mjs'
        fake.write_text("""import fs from 'node:fs';
const p=JSON.parse(fs.readFileSync(0,'utf8')); const f=process.env.FAKE_HOST_STATE;
if(p.operation==='create') {
 const agent={id:p.dispatch_id,provider:'claude-lab',model:'claude-sonnet-5-5',status:'running',
 currentModeId:'bypassPermissions',thinkingOptionId:'high',updatedAt:new Date().toISOString(),labels:p.request.labels};
 fs.writeFileSync(f,JSON.stringify(agent)); console.log(JSON.stringify({ok:true,agent}));
} else {const agent=JSON.parse(fs.readFileSync(f,'utf8'));agent.status='idle';agent.attentionReason='finished';
 agent.updatedAt=new Date().toISOString();console.log(JSON.stringify({ok:true,agent}));}
""")
        with patch.dict(os.environ, {'ROUTER_PASEO_BRIDGE': str(fake), 'FAKE_HOST_STATE': str(self.root / 'agent.json')}):
            result = cli('launch', '--dispatch-id', prepared['dispatch_id'], '--parent-id', 'parent-a', '--watch-seconds', '0')
            self.assertEqual(result['state'], 'completed')
            # Idempotent launch never creates a second agent after terminal receipt.
            self.assertEqual(cli('launch', '--dispatch-id', prepared['dispatch_id'], '--parent-id', 'parent-a', '--watch-seconds', '0')['state'], 'completed')
        self.assertEqual(registry.reservations(), [])


def wait_for_exit(pid, seconds):
    """True once the process `pid` has exited (or never existed), waiting at most `seconds`."""
    if os.name == 'nt':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000, False, int(pid))      # SYNCHRONIZE
        if not handle:
            return True
        try:
            return kernel32.WaitForSingleObject(handle, int(seconds * 1000)) == 0
        finally:
            kernel32.CloseHandle(handle)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if os.waitpid(int(pid), os.WNOHANG)[0]:
                return True
        except ChildProcessError:
            return True
        time.sleep(0.02)
    return False


def roll_module_for_tests():
    import roll
    return roll


class RollTests(unittest.TestCase):
    """roll: brief in, routed launch out. Reuses the isolated registry; no live host, Dot or scorer."""
    setUp, snapshot = DispatchTests.setUp, DispatchTests.snapshot

    def roll(self, decision, parent='parent-a', reachable=False, env=None, **flags):
        import argparse
        import roll
        brief = self.root / 'task.md'
        brief.write_bytes(self.brief.encode('utf-8'))
        args = argparse.Namespace(brief=brief, file=[], apply_to=None, local_only=None, hours=0.5, title=None,
            workspace=None, task_id='test-task', parent_id=None, parent_host=None, parent_address=None, provider=None, model=None, effort=None,
            basis=None, usage_cache=None, dry_run=False, verbose='task' not in flags)    # tests of the full result ask for it; inline-task tests check the short one
        vars(args).update(flags)
        seen = {}

        def plan_stage(document, _):
            seen.update(document)
            return dict(decision, **registry.issue(decision, document['task'], self.now)), 0
        judge = type('Judge', (), {'plan_stage': staticmethod(plan_stage)})
        self.enterContext(fake_owners(self))
        base_env = {
            'PASEO_AGENT_ID': parent,
            'ROUTER_PARENT_AGENT_ID': '',
            'ANTIGRAVITY_CONVERSATION_ID': '',
            'CLAUDE_SESSION_ID': '',
            'CLAUDE_CODE_SESSION_ID': '',
            'CODEX_THREAD_ID': '',
            'CODEX_SESSION_ID': '',
            'PI_SESSION_ID': '',
            'OPENCODE_SESSION_ID': '',
            'CLAUDECODE': '',
            'CODEX_SANDBOX': '',
            'CODEX_CI': '',
            **(env or {}),
        }
        with patch.dict(os.environ, base_env), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'worker-prompts'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'roll-results'), \
                patch.object(flow, 'paseo_reachable', return_value=reachable):
            return roll.run(args, judge), seen

    brief = '# Fixture brief\n\nKeep only the current rules.\n'

    def assert_worker_prompt(self, result, parent=None):
        import roll
        prompt = Path(result['worker_prompt_file']).read_bytes().decode('utf-8')
        self.assertTrue(prompt.startswith(self.brief + '\n'))
        watched = '## 有完成监视' in prompt
        unwatched = '## 无完成监视' in prompt
        self.assertNotEqual(watched, unwatched)
        self.assertIn(roll.communication_contract(watched).strip(), prompt)
        self.assertEqual(prompt.count('## 有完成监视') + prompt.count('## 无完成监视'), 1)
        if parent:
            self.assertIn(f'Parent session agent ID: `{parent}`.', prompt)
        self.assertEqual((self.root / 'task.md').read_bytes().decode('utf-8'), self.brief)
        return prompt

    def test_paseo_route_launches_the_brief_with_communication_contract_and_routed_bundle(self):
        calls = []

        def host(request):
            calls.append(request)
            if request['operation'] == 'create':
                return {'ok': True, 'agent': self.snapshot({'request': request['request']})}
            return {'ok': True, 'agent': None}
        decision = dict(stage='plan', choice='lab_sonnet55_high', selected_bundle=self.bundle, decision={'action': 'start'})
        with patch.object(flow, 'host_call', host):
            (result, code), seen = self.roll(decision)
        self.assertEqual(code, 0)
        self.assertTrue(result['launched'])
        self.assertEqual(seen['task']['objective'], self.brief)
        request = calls[0]['request'] if calls[0]['operation'] == 'create' else next(
            c['request'] for c in calls if c['operation'] == 'create')
        self.assertEqual(request['initialPrompt'], self.assert_worker_prompt(result, parent='parent-a'))
        self.assertEqual(request['title'], 'Fixture brief')
        self.assertEqual(request['provider'], 'claude-lab/' + (self.bundle.get('launch_model') or self.bundle['model']))
        self.assertEqual(request['settings']['thinkingOptionId'], self.bundle['effort'])

    def test_inline_task_without_hours_gets_a_compact_result_and_states_the_assumption(self):
        def host(request):
            return {'ok': True, 'agent': self.snapshot({'request': request['request']}) if request['operation'] == 'create' else None}
        decision = dict(stage='plan', choice='lab_sonnet55_high', selected_bundle=self.bundle,
                        decision={'action': 'start'},
                        hours_estimate={'hours': 0.4, 'source': 'classifier_estimate'})
        with patch.object(flow, 'host_call', host), patch.object(account_fleet, 'load_accounts', return_value=self.accounts):
            (result, code), seen = self.roll(decision, brief=None, task='Rename foo to bar in util.py', hours=None, task_id=None)
        self.assertEqual(code, 0)
        self.assertEqual((result['status'], result['worker']['model']), ('launched', self.bundle['model']))
        # A launched worker has an agent id, so the compact result also carries its continuation verdict (roll.run).
        self.assertEqual(set(result) - {'worker', 'reason'},
                         {'status', 'next_action', 'next_argv', 'assumptions', 'continuation', 'details'})
        self.assertIn('No completion notification is confirmed', result['next_action'])
        self.assertIn('budgeted 0.4h from the classifier estimate;', result['assumptions'][0])
        self.assertEqual(seen['task']['objective'], 'Rename foo to bar in util.py')
        self.assertNotIn('expected_hours', seen['task'])
        self.assertEqual(seen['task']['hours_source'], 'classifier_estimate')
        full = json.loads(Path(result['details']).read_text(encoding='utf-8'))
        self.assertTrue(full['launched'] and 'worker' in full)

    def test_long_multiline_unicode_task_reaches_the_worker_whole_through_stdin(self):
        import io
        import roll as roll_module
        line = '第{}行：修复“解析器”\t\\路径 `code` $HOME %PATH% "quote" \'x\' 🙂\r\n'
        text = ''.join(line.format(i) for i in range(4000)) + '  尾部空白  \n\n'
        self.assertGreater(len(text), 100_000)  # far beyond any command-line limit
        decision = dict(stage='plan', choice='none', selected_bundle={}, decision={'action': 'none'})
        stdin = type('S', (), {'buffer': io.BytesIO(text.encode('utf-8'))})()
        with patch.object(roll_module.sys, 'stdin', stdin):
            (result, code), seen = self.roll(decision, brief=None, task='-', hours=None, task_id=None)
        self.assertEqual(seen['task']['objective'], text)  # the classifier gets the whole text, not a head/tail view
        self.assertNotIn('omitted', json.dumps(result, ensure_ascii=False))

    def test_worker_prompt_and_brief_file_keep_the_original_bytes(self):
        import argparse
        import roll as roll_module
        text = ('长文本\r\n第二行\n' * 5000) + '  末尾  \n'
        with patch.object(roll_module, 'WORKER_PROMPTS_DIR', self.root / 'wp'):
            full, path = roll_module.prepare_worker_prompt(text, 'parent-a')
        saved = path.read_bytes().decode('utf-8')
        self.assertTrue(saved.startswith(text))
        self.assertEqual(hashlib.sha256(saved[:len(text)].encode()).hexdigest(), hashlib.sha256(text.encode()).hexdigest())
        brief = self.root / 'crlf.md'
        brief.write_bytes(text.encode('utf-8'))
        self.assertEqual(roll_module.read_task_text(argparse.Namespace(brief=brief, task=None)), text)

    def test_verbose_keeps_the_full_result(self):
        decision = dict(stage='plan', choice='none', selected_bundle={}, decision={'action': 'none'})
        (result, code), seen = self.roll(decision, hours=2)
        self.assertEqual((code, result['status'], result['dispatch_mode'], seen['task']['expected_hours']), (2, 'blocked', 'none', 2.0))
        self.assertNotIn('assumptions', result)

    def test_a_brief_gets_the_same_short_result_as_inline_text(self):
        decision = dict(stage='plan', choice='none', selected_bundle={}, decision={'action': 'none'})
        with patch.object(roll_module_for_tests(), 'RESULTS_DIR', self.root / 'results'):
            (result, code), _ = self.roll(decision, verbose=False)
        self.assertEqual((code, result['status']), (2, 'blocked'))
        self.assertEqual(sorted(result), ['details', 'next_action', 'status'])
        self.assertTrue(Path(result['details']).is_file())
        self.assertEqual(json.loads(Path(result['details']).read_text(encoding='utf-8'))['dispatch_mode'], 'none')

    def test_status_never_reports_uncertain_delivery_as_not_launched(self):
        import roll as roll_module
        self.assertEqual(roll_module.status_of({'launched': None, 'caller_action': 'check_delivery_do_not_resend'}, 1), 'pending')
        self.assertEqual(roll_module.status_of({'launched': False, 'dispatch_mode': 'none'}, 2), 'blocked')
        self.assertEqual(roll_module.status_of({'launched': False, 'dispatch_mode': 'paseo'}, 1), 'error')
        compact = roll_module.compact({'launched': None, 'worker': {'continuation_argv': ['x', 'status']}, 'route': {}}, 'pending', 'p')
        self.assertEqual((compact['next_argv'], 'rolling' in compact['next_action'] or 'roll again' in compact['next_action']), (['x', 'status'], True))

    def test_rolling_the_same_task_again_returns_its_dispatch_without_classifying_or_launching(self):
        creates = []

        def host(request):
            if request['operation'] == 'create':
                creates.append(request)
                return {'ok': True, 'agent': self.snapshot({'request': request['request']})}
            return {'ok': True, 'agent': None}
        decision = dict(stage='plan', choice='lab_sonnet55_high', selected_bundle=self.bundle, decision={'action': 'start'})
        with patch.object(flow, 'host_call', host):
            (first, _), _ = self.roll(decision)
            (again, code), seen = self.roll(decision)
            with patch.object(flow, 'ensure_watcher', return_value={'status': 'watching', 'pid': os.getpid()}):
                (watched_again, _), _ = self.roll(decision)
        self.assertEqual((len(creates), seen, code), (1, {}, 0))  # one create, no second classification
        self.assertEqual((first['launched'], again['launched'], again['caller_action']),
                         (True, None, 'run_next_argv'))
        self.assertIn('run next_argv', again['next_action'].lower())
        self.assertEqual(watched_again['caller_action'], 'wait_for_notification')
        self.assertIn('nothing is required', watched_again['next_action'])
        self.assertEqual(again['worker']['continuation_argv'][4:9], ['launch', '--dispatch-id', again['worker']['dispatch_id'], '--parent-id', 'parent-a'])
        self.assertFalse(any(part.endswith('.py') for part in again['worker']['continuation_argv']))
        self.assertEqual(again['status'], 'pending')

    def test_pending_output_conflict_does_not_relaunch_or_change_the_contract(self):
        decision = dict(stage='plan', selected_bundle=self.bundle, choice=self.bundle['bundle_id'], decision={'action': 'start'})
        target = self.root / 'old.md'
        def answer(request):
            return {'ok': True, 'agent': started(request) if request['operation'] == 'create' else None}

        with patch.object(flow, 'host_call', side_effect=answer) as host:
            (first, _), _ = self.roll(decision, output=str(target))
            (conflict, code), seen = self.roll(decision, output=str(self.root / 'new.md'), verbose=False)
            (same, _), _ = self.roll(decision, output=str(target))
        self.assertEqual((code, conflict.get('cause')), (1, 'active_output_conflict'))
        self.assertIn('--output', conflict['next_action'])
        self.assertEqual((same['status'], same['output_path']), ('pending', str(target.resolve())))
        self.assertEqual(first['worker']['dispatch_id'], same['worker']['dispatch_id'])
        self.assertEqual((seen, sum(c.args[0]['operation'] == 'create' for c in host.call_args_list)), ({}, 1))

    def test_compact_states_say_exactly_what_the_caller_must_do(self):
        import roll as roll_module
        bundle = {'provider': 'claude', 'account': 'a', 'model': 'm', 'effort': 'high', 'modeId': 'bypassPermissions'}
        route = {'bundle': bundle, 'reason': 'r'}
        native = roll_module.compact({'route': route, 'worker_prompt_file': 'p.md', 'dispatch_mode': 'native', 'next': 'long'}, 'native', 'd')
        self.assertEqual((native['route_bundle'], native['worker_prompt_file']), (bundle, 'p.md'))
        self.assertIn('modeId', native['next_action'])
        running = roll_module.compact({'route': route, 'dispatch_mode': 'cli', 'launched': True,
                                       'worker': {'pid': 7, 'exit': None, 'output': 'o.txt', 'stderr': 'e.txt'}}, 'launched', 'd')
        self.assertIn('PID 7', running['next_action'])
        self.assertEqual((running['worker_output'], running['worker_stderr']), ('o.txt', 'e.txt'))
        self.assertNotIn('notification', running['next_action'])
        failed = roll_module.compact({'route': route, 'launched': False, 'error': 'upstream said no'}, 'error', 'd')
        self.assertEqual(failed['cause'], 'upstream said no')

    def test_several_briefs_are_classified_together_then_routed_one_after_another(self):
        import argparse
        import roll
        briefs = []
        for n in (1, 2):
            path = self.root / f'line{n}.md'
            path.write_text(f'# Line {n}')
            briefs.append(path)
        order, prefetched = [], []

        def plan_stage(document, _):
            order.append(document['task']['objective'])
            return dict(stage='plan', choice='none', selected_bundle={}, decision={'action': 'none'}), 0
        judge = type('Judge', (), {'plan_stage': staticmethod(plan_stage)})
        self.enterContext(patch.object(scorer_client, 'prefetch_scores', side_effect=lambda tasks, timeout: prefetched.append(
            [t['objective'] for t in tasks])))
        args = argparse.Namespace(brief=briefs, task=None, file=[], apply_to=None, local_only=None, keep_whole=None,
                                  hours=None, title=None, workspace=None, task_id=None, parent_id=None,
                                  parent_host=None, parent_address=None, provider=None, account=None, model=None,
                                  effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                                  score_timeout=30)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), patch.object(roll, 'RESULTS_DIR', self.root / 'r'):
            result, code = roll.run_batch(args, judge)
            self.assertEqual(prefetched, [['# Line 1', '# Line 2']])
            self.assertEqual(order, ['# Line 1', '# Line 2'])
            self.assertEqual((result['status'], [r['status'] for r in result['results']], code), ('batch', ['blocked', 'blocked'], 2))
            with self.assertRaisesRegex(ValueError, '--hours'):
                roll.run_batch(argparse.Namespace(**{**vars(args), 'hours': 2.0}), judge)
            with self.assertRaisesRegex(ValueError, 'twice'):
                roll.run_batch(argparse.Namespace(**{**vars(args), 'brief': [briefs[0], briefs[0]]}), judge)

    def test_a_multi_task_brief_is_handed_back_to_the_parent_unlaunched(self):
        decision = dict(stage='split', choice='split', task_count='3', reason='three deliverables', next='split it')
        with patch.object(flow, 'host_call', side_effect=AssertionError('a split brief must not launch anything')):
            (res, code), _ = self.roll(decision, verbose=False)
        self.assertEqual((res['status'], code), ('split', 2))
        self.assertEqual((res['task_count'], res['next_action'], res['reason']), ('3', 'split it', 'three deliverables'))
        self.assertNotIn('worker', res)

    def test_ready_grok_acp_launcher_launches_through_paseo_not_the_cli_fallback(self):
        import roll as roll_module
        (self.root / '.paseo' / 'config.json').write_text(json.dumps({'agents': {'providers': {
            'grok': {'extends': 'acp', 'enabled': True, 'command': ['grok-fixture', 'stdio']}}}}))
        bundle = {'provider': 'grok', 'account': 'grok', 'model': 'grok-4.7', 'effort': 'high', 'bundle_id': 'grok47_high'}
        decision = dict(stage='plan', choice='grok47_high', selected_bundle=bundle, decision={'action': 'start'})
        (self.root / 'host.json').write_text(json.dumps({'allowed_accounts': ['grok']}))
        for status, launched in (('ready', True), ('disabled', False)):
            calls = []

            def host(request):
                calls.append(request)
                if request['operation'] == 'create':
                    return {'ok': True, 'agent': self.snapshot({'request': request['request']}, provider='grok',
                                                               model='grok-4.7', currentModeId=None)}
                return {'ok': True, 'agent': None}
            inventory = {'accounts': {'grok': {'family': 'grok', 'provider': 'grok', 'sources': ['native', 'paseo', 'usage-cache'],
                                               'status': status, 'plan': 'subscription', 'billing': 'subscription'}},
                         'launchers': {'grok': {'family': 'grok', 'status': status}}}
            with self.subTest(status), patch.object(provider_inventory, 'current', return_value=inventory), \
                    patch.object(flow, 'host_call', host), \
                    patch.object(roll_module.subprocess, 'Popen', side_effect=AssertionError('must not use the CLI')):
                if launched:
                    (result, code), _ = self.roll(decision)
                    request = next(c['request'] for c in calls if c['operation'] == 'create')
                    self.assertEqual((result['launched'], result['dispatch_mode'], code), (True, 'paseo', 0))
                    self.assertEqual(request['provider'], 'grok/grok-4.7')
                    self.assertEqual(request['settings'], {'thinkingOptionId': 'high'})
                else:
                    (result, code), _ = self.roll(decision, task_id='second-task')  # the same task would return the first dispatch
                    self.assertEqual((result['launched'], result['dispatch_mode'], code, calls), (False, 'none', 2, []))

    FAKE_GROK = (
        "import json, os, sys\n"
        "out = {'argv': sys.argv[1:], 'cwd': os.getcwd(), 'stdin': sys.stdin.read(), 'env': dict(os.environ),\n"
        "       'prompt': open(sys.argv[sys.argv.index('--prompt-file') + 1], encoding='utf-8').read()}\n"
        "open(os.environ['FAKE_GROK_RECORD'], 'w', encoding='utf-8').write(json.dumps(out))\n"
        "print('grok reply')\n"
        "sys.exit(int(os.environ.get('FAKE_GROK_EXIT', '0')))\n")

    def grok_roll(self, command, **flags):
        import roll as roll_module
        (self.root / '.paseo' / 'config.json').write_text(json.dumps({'agents': {'providers': {
            'grok': {'extends': 'acp', 'enabled': True, 'env': {'GROK_FIXTURE_ACCOUNT': 'bound'}}}}}))
        (self.root / 'host.json').write_text(json.dumps({'allowed_accounts': ['grok']}))
        bundle = {'provider': 'grok', 'account': 'grok', 'model': 'grok-4.7', 'effort': 'high', 'bundle_id': 'grok47_high'}
        decision = dict(stage='plan', choice='grok47_high', selected_bundle=bundle, decision={'action': 'start'})
        inventory = {'accounts': {}, 'launchers': {'grok': {'family': 'grok', 'status': 'ready'}}}
        host = {'PASEO_HOME': str(self.root / '.paseo'), 'CLAUDECODE': '1', 'CODEX_HOME': 'C:/host/.codex-work',
                'FAKE_GROK_RECORD': str(self.root / 'grok-record.json'), **(flags.pop('env', None) or {})}
        with patch.object(provider_inventory, 'current', return_value=inventory), \
                patch.object(roll_module, 'CLI_RUNS_DIR', self.root / 'runs'), \
                patch.object(flow, 'host_call', side_effect=AssertionError('no Paseo')), \
                patch.object(roll_module, 'cli_command', command):
            return self.roll(decision, parent='', parent_id='parent-a', parent_host='paseo', env=host, **flags)[0]

    def test_no_daemon_grok_runs_headless_with_prompt_file_on_its_bound_account(self):
        fake = self.root / 'fake_grok.py'
        fake.write_text(self.FAKE_GROK, encoding='utf-8')
        seen = []

        def command(family, provider):
            seen.append((family, provider))
            return [sys.executable, '-I', str(fake)]
        rec_file = self.root / 'grok-record.json'
        rec_file.unlink(missing_ok=True)
        with patch.dict(os.environ, {'FAKE_GROK_EXIT': '0'}):
            result, code = self.grok_roll(command)
        # The worker runs on its own after roll returns; what it records and prints is complete once it has exited, and
        # it holds its output file until then, which would fail the temp root's teardown (WinError 32).
        self.assertTrue(wait_for_exit(result['worker']['pid'], 60.0), result['worker']['pid'])
        record = json.loads(rec_file.read_text(encoding='utf-8'))
        prompt = self.assert_worker_prompt(result, parent='parent-a')
        run_dir = Path(result['worker']['output']).parent
        self.assertEqual((result['launched'], result['dispatch_mode'], code), (True, 'cli', 0))
        self.assertEqual(result['caller_action'], 'already_launched_do_not_respawn')
        self.assertEqual(seen[-1], ('grok', 'grok'))
        self.assertEqual(record['argv'], ['--always-approve', '-m', 'grok-4.7', '--reasoning-effort', 'high',
                                          '--cwd', str(Path.cwd()), '--prompt-file', str(run_dir / 'brief.md')])
        self.assertEqual((record['cwd'], record['stdin'], record['prompt']), (str(Path.cwd()), '', prompt))
        self.assertEqual(record['env']['GROK_FIXTURE_ACCOUNT'], 'bound')
        self.assertEqual((record['env']['AGENTCOMPASS_WORKER'], record['env']['ROUTER_PARENT_AGENT_ID']), ('1', 'parent-a'))
        self.assertFalse({'CLAUDECODE', 'CODEX_HOME'} & set(record['env']))
        self.assertIsNone(result['worker']['exit'])
        self.assertEqual(Path(result['worker']['output']).read_text(encoding='utf-8').strip(), 'grok reply')
        # roll named the worker's process on its claim, so the registry settles the claim once that process has exited.
        claim = next(r for r in registry.read_dispatches() if r.get('dispatch_mode') == 'cli')
        self.assertEqual(claim['worker_process'], {'pid': result['worker']['pid'], 'started': result['worker']['started']})
        registry.reservations()
        self.assertEqual(registry.inspect(claim['dispatch_id'])['state'], 'completed')

    def test_grok_launch_failure_blocks_when_inexpressible_and_hands_over_inside_orca_without_a_second_start(self):
        import roll as roll_module
        starts = []

        def missing(command, **_):
            starts.append(command)
            raise FileNotFoundError(command[0])

        def not_installed(*_):
            raise RuntimeError('Subscription CLI is not installed.')
        for label, command in (('no installed CLI', not_installed), ('executable vanished', lambda *_: ['grok-missing'])):
            with self.subTest(label), patch.object(roll_module.subprocess, 'Popen', missing):
                result, code = self.grok_roll(command)
            self.assertEqual((result['launched'], result['dispatch_mode'], code), (False, 'none', 2))
            self.assertEqual(result['error'], 'cli_launch_failed')
        self.assertEqual(starts, [])   # a vanished executable is refused before anything starts
        # Inside Orca (whose worker-start expresses grok), CLI fallback records a real one-use native hand-over:
        with patch.object(roll_module.subprocess, 'Popen', missing):
            orca_res, orca_code = self.grok_roll(
                not_installed, task_id='grok-orca', env={'CLAUDECODE': '', 'ORCA_AGENT_SESSION_ID': 'orca-grok'},
            )
        self.assertEqual((orca_res['launched'], orca_res['dispatch_mode'], orca_code), (False, 'native', 0))
        self.assertEqual(orca_res['native_tool'], 'shell:orca worker launch')
        self.assertEqual(orca_res['launch_fields'], {'--agent': 'grok', '--model': 'grok-4.7', '--effort': 'high'})
        self.assertEqual(len(registry.native_handovers()), 1)

    def test_grok_cli_command_uses_the_providers_configured_executable_then_discovery(self):
        import roll as roll_module
        bin_dir = self.root / 'grok-bin'
        bin_dir.mkdir()
        agent, grok = bin_dir / 'agent.exe', bin_dir / 'grok.exe'
        agent.write_bytes(b'')
        self.enterContext(patch.object(subscription_cli, 'cli_prefix', side_effect=lambda name: ['discovered-' + name]))

        def configure(providers):
            (self.root / '.paseo' / 'config.json').write_text(json.dumps({'agents': {'providers': providers}}))
        with patch.dict(os.environ, {'PASEO_HOME': str(self.root / '.paseo')}):
            configure({'grok': {'extends': 'acp', 'command': [str(agent), 'agent', '--always-approve', 'stdio']},
                       'grok-2': {'extends': 'grok'}})
            self.assertEqual(roll_module.cli_command('grok', 'grok'), [str(agent)])
            grok.write_bytes(b'')  # the sibling grok binary is the CLI when the definition names agent
            self.assertEqual(roll_module.cli_command('grok', 'grok-2'), [str(grok)])
            agent.unlink()
            grok.unlink()
            with self.assertRaisesRegex(RuntimeError, 'configured for .grok.*missing'):
                roll_module.cli_command('grok', 'grok')
            for command in (['wrapper.cmd', 'stdio'], ['npx', '-y', 'some-grok-acp']):
                configure({'grok': {'extends': 'acp', 'command': command}})
                with self.assertRaisesRegex(RuntimeError, 'not a Grok executable'):
                    roll_module.cli_command('grok', 'grok')
            bare = self.root / 'on-path' / 'agent.exe'
            bare.parent.mkdir()
            bare.write_bytes(b'')
            configure({'grok': {'extends': 'acp', 'command': ['agent', 'stdio']}})
            with patch.object(roll_module.shutil, 'which', lambda name: str(bare) if name == 'agent' else None):
                self.assertEqual(roll_module.cli_command('grok', 'grok'), [str(bare)])
            (self.root / 'agent').write_bytes(b'')  # a file in the worker's cwd is never the configured command
            here = os.getcwd()
            os.chdir(self.root)
            self.addCleanup(os.chdir, here)
            with patch.object(roll_module.shutil, 'which', return_value=None),                     self.assertRaisesRegex(RuntimeError, 'missing: agent'):
                roll_module.cli_command('grok', 'grok')
            os.chdir(here)
            configure({'grok': {'extends': 'acp'}})
            self.assertEqual(roll_module.cli_command('grok', 'grok'), ['discovered-grok'])
            self.assertEqual(roll_module.cli_command('codex', 'codex'), ['discovered-codex'])

    def test_routes_that_cannot_launch_here_do_not_launch(self):
        paseo = dict(stage='plan', choice='lab_sonnet55_high', selected_bundle=self.bundle, decision={'action': 'start'})
        cases = (('deferred', dict(paseo, decision={'action': 'defer', 'start_after_hours': 1.5}), 'parent-a', 2),
                 ('no worker', dict(stage='plan', choice='none', selected_bundle={}, decision={}), 'parent-a', 2))
        for label, decision, parent, expected in cases:
            with self.subTest(label), patch.object(flow, 'host_call', side_effect=AssertionError('must not launch')):
                (result, code), _ = self.roll(decision, parent=parent)
                self.assertEqual((result['launched'], code), (False, expected))
                self.assertIn('next', result)
                self.assertNotIn('worker_prompt_file', result)
                self.assertFalse((self.root / 'worker-prompts').exists())

    def test_missing_parent_stops_before_routing_even_with_daemon(self):
        for parent in ('', ' ', 'top-level', 'unknown'):
            with self.subTest(parent=parent), patch.object(flow, 'host_call', side_effect=AssertionError('must not launch')):
                with self.assertRaisesRegex(ValueError, 'actual addressable parent'):
                    self.roll({}, parent=parent, reachable=True)
        self.assertFalse((self.root / 'worker-prompts').exists())
        self.assertEqual(registry.reservations(), [])

    def test_roll_inside_orca_and_t3_hands_back_the_host_command_without_paseo(self):
        sonnet_bundle = dict(account_fleet.bundles(self.accounts)['sonnet55_high'], bundle_id='sonnet55_high')
        decision = dict(stage='plan', choice='sonnet55_high', selected_bundle=sonnet_bundle, decision={'action': 'start'})
        self.usage['accounts']['claude'] = self.usage['accounts']['claude-lab']
        cases = (
            ({'ORCA_AGENT_SESSION_ID': 'orca-sess', 'ORCA_TERMINAL_HANDLE': 'term_1'}, {}, 'orca',
             'orca_session_id:orca-sess', 'worker-start',
             {'--agent': 'claude', '--model': 'claude-sonnet-5-5', '--effort': 'high'}),
            ({'CODEX_THREAD_ID': 'thread-7'}, {'parent_host': 't3'}, 't3', 'thread-7', 'delegate_task',
             {'target': {'driverKind': 'claudeAgent', 'model': 'claude-sonnet-5-5', 'options': {'effort': 'high'}}}),
        )
        for env, flags, host, address, command, expected_fields in cases:
            with self.subTest(host=host), \
                    patch.object(flow, 'host_call', side_effect=AssertionError('must not use Paseo')):
                (result, code), _ = self.roll(decision, parent='', env=env, reachable=True, **flags)
            self.assertEqual((result['launched'], result['dispatch_mode'], code), (False, 'native', 0))
            self.assertEqual(result['launch_fields'], expected_fields)
            self.assertEqual((result['parent_host'], result['parent_address']), (host, address))
            self.assertIn(command, result['next'])
            self.assertIn(f'Parent host: `{host}`. Parent message address: `{address}`.', self.assert_worker_prompt(result))

    def test_explicit_parent_and_native_address_survive_native_handoff(self):
        decision = dict(stage='plan', choice='lab_sonnet55_high', selected_bundle=self.bundle, decision={'action': 'start'})
        lab_home = self.root / '.claude-lab'
        disc_accounts = json.loads(json.dumps(self.accounts))
        disc_accounts['_discovery'] = {'accounts': {'claude-lab': {'family': 'claude', 'status': 'ready', 'home': str(lab_home)}}}
        with patch.object(flow, 'host_call', side_effect=AssertionError('must not switch to Paseo')), \
                patch.object(account_fleet, 'load_accounts', return_value=disc_accounts):
            (result, code), seen = self.roll(
                decision, parent='', parent_host='native',
                parent_id='coordinator-session', parent_address='run:coordinator-run', reachable=True,
                parent_model='claude-sonnet-5-5',
                env={'CLAUDE_CODE_SESSION_ID': 'coordinator-session', 'CLAUDE_CONFIG_DIR': str(lab_home)},
            )
        self.assertEqual((result['launched'], result['dispatch_mode'], code), (False, 'native', 0))
        self.assertEqual((result['native_tool'], result['launch_fields']), ('Agent', {'model': 'sonnet', 'effort': 'high'}))
        prompt = self.assert_worker_prompt(result, parent='coordinator-session')
        self.assertIn('run:coordinator-run', prompt)
        self.assertIn('request_user_input_async', prompt)
        self.assertEqual(seen['task']['parent_agent_id'], 'coordinator-session')
        self.assertIn('launch_fields', result['next'])
        with self.assertRaisesRegex(ValueError, '--parent-address'):
            self.roll(decision, parent='', parent_host='native', parent_id='coordinator-session')
        with self.assertRaisesRegex(ValueError, '--parent-id another-session differs from PASEO_AGENT_ID'):
            self.roll(decision, parent_id='another-session')
        with self.assertRaisesRegex(ValueError, 'message address must equal'):
            self.roll(decision, parent_address='another-session')

    def test_dry_run_without_parent_does_not_launch(self):
        with patch.object(flow, 'host_call', side_effect=AssertionError('must not launch')):
            (result, code), _ = self.roll({'choice': 'none'}, parent='', dry_run=True)
        self.assertEqual((result['launched'], code), (False, 0))
        self.assertNotIn('worker_prompt_file', result)

    def test_no_daemon_runs_the_routed_bundle_through_its_cli_on_the_providers_account(self):
        import roll
        (self.root / 'paseo').mkdir()
        (self.root / 'paseo' / 'config.json').write_text(json.dumps({'agents': {'providers': {
            'claude-lab': {'extends': 'claude', 'env': {'CLAUDE_CONFIG_DIR': 'C:/fixture/.claude-lab'}}}}}))
        host = {'PASEO_HOME': str(self.root / 'paseo'), 'CLAUDECODE': '1', 'CLAUDE_CONFIG_DIR': 'C:/host/.claude-lab',
                'CODEX_HOME': 'C:/host/.codex-work'}
        bundles = account_fleet.bundles(self.accounts)
        brief = ['--print']
        cases = (('claude-lab via its Paseo definition', 'lab_sonnet55_high',
                  ['claude', '-p', '--model', 'claude-sonnet-5-5', '--effort', 'high', '--permission-mode', 'bypassPermissions', '--settings', '{"fastMode": false}'],
                  'C:/fixture/.claude-lab', self.brief),
                 ('claude does not inherit the caller account', 'sonnet55_high',
                  ['claude', '-p', '--model', 'claude-sonnet-5-5', '--effort', 'high', '--permission-mode', 'bypassPermissions', '--settings', '{"fastMode": false}'],
                  None, self.brief),
                 # agy's own model ids carry the effort; the bundle holds the bare model and the effort apart.
                 ('agy takes the brief as its last argument', 'flash_high',
                  ['agy', '--dangerously-skip-permissions', '--model', 'gemini-3.8-flash-high', '--add-dir',
                   str(Path.cwd())] + brief, None, None))
        for label, choice, argv, config_dir, stdin in cases:
            calls = []

            class Process:
                pid = 4242
                poll = staticmethod(lambda: None)   # still running

                def __init__(self, command, stdin=None, stdout=None, env=None, **_):
                    calls.append({'argv': worker_argv(command), 'env': env,
                                  'stdin': stdin.read().decode() if hasattr(stdin, 'read') else None})
                    stdout.write(b'worker reply')
            bundle = dict(bundles[choice], bundle_id=choice)
            decision = dict(stage='plan', choice=choice, selected_bundle=bundle, decision={'action': 'start'})
            with self.subTest(label), cli_on_path(argv[0]), patch.object(roll, 'CLI_RUNS_DIR', self.root / 'runs'), \
                    patch.object(roll.subprocess, 'Popen', Process), \
                    patch.object(flow, 'host_call', side_effect=AssertionError('no Paseo')):
                (result, code), _ = self.roll(decision, parent='', parent_id='parent-a', parent_host='paseo', env=host)
                self.assertEqual((result['launched'], code), (True, 0))
                prompt = self.assert_worker_prompt(result, parent='parent-a')
                self.assertEqual(calls[0]['env']['AGENTCOMPASS_WORKER'], '1')
                self.assertEqual(calls[0]['env']['ROUTER_PARENT_AGENT_ID'], 'parent-a')
                self.assertEqual(calls[0]['argv'], argv + [prompt] if stdin is None else argv)
                self.assertEqual(calls[0]['env'].get('CLAUDE_CONFIG_DIR'), config_dir)
                self.assertFalse({'CLAUDECODE', 'CODEX_HOME'} & set(calls[0]['env']))
                self.assertEqual(calls[0]['stdin'], prompt if stdin is not None else None)
                self.assertIsNone(result['worker'].get('exit'))
                self.assertIn('4242', result.get('next', ''))

    def test_no_daemon_opencode_cli_uses_v25_flags_without_dir_or_variant(self):
        import roll
        (self.root / 'paseo-opencode').mkdir()
        (self.root / 'paseo-opencode' / 'config.json').write_text(json.dumps({
            'agents': {'providers': {'opencode-go': {'extends': 'opencode'}}}}))
        cases = (
            ('opencode-go without effort',
             {'provider': 'opencode-go', 'harness': 'opencode', 'account': 'opencode-go',
              'model': 'muse-ember-1.1', 'launch_model': 'opencode-go/muse-ember-1.1'},
             ['opencode', 'run', '-m', 'opencode-go/muse-ember-1.1', '--auto']),
            ('bare opencode model with effort rides as model#variant',
             {'provider': 'opencode', 'harness': 'opencode', 'account': 'opencode',
              'model': 'deepseek-v4.1-flash-free', 'effort': 'high'},
             ['opencode', 'run', '-m', 'opencode/deepseek-v4.1-flash-free#high', '--auto']),
        )
        for label, bundle, expected_argv in cases:
            calls = []

            class Process:
                pid = 4243
                poll = staticmethod(lambda: None)

                def __init__(self, command, stdin=None, stdout=None, cwd=None, **_):
                    calls.append({'argv': worker_argv(command), 'cwd': cwd,
                                  'stdin': stdin.read().decode() if hasattr(stdin, 'read') else None})
                    stdout.write(b'worker reply')

            decision = dict(stage='plan', choice=f'auto:{bundle["account"]}:opencode:{bundle["model"]}',
                            selected_bundle=dict(bundle, bundle_id='oc_test'), decision={'action': 'start'})
            with self.subTest(label), cli_on_path('opencode'), patch.object(roll, 'CLI_RUNS_DIR', self.root / 'runs'), \
                    patch.object(roll.subprocess, 'Popen', Process), \
                    patch.object(flow, 'host_call', side_effect=AssertionError('no Paseo')):
                (result, code), _ = self.roll(decision, parent='', parent_id='parent-a', parent_host='paseo',
                                              env={'PASEO_HOME': str(self.root / 'paseo-opencode')})
                self.assertEqual((result['launched'], code), (True, 0))
                prompt = self.assert_worker_prompt(result, parent='parent-a')
                self.assertEqual(calls[0]['argv'], expected_argv + [prompt])
                self.assertNotIn('--dir', calls[0]['argv'])
                self.assertNotIn('--variant', calls[0]['argv'])
                self.assertEqual(calls[0]['cwd'], str(Path.cwd()))
                self.assertIsNone(calls[0]['stdin'])

    def test_no_daemon_and_no_cli_does_not_launch(self):
        import roll
        decision = dict(stage='plan', choice='x', selected_bundle={'provider': 'acp', 'account': 'x', 'model': 'm'},
                        decision={'action': 'start'})
        with patch.object(roll.subprocess, 'Popen', side_effect=AssertionError('must not launch')):
            (result, code), _ = self.roll(decision, parent='', parent_id='parent-a', parent_host='paseo', env={'PASEO_HOME': str(self.root / 'none')})
        self.assertEqual((result['launched'], result['dispatch_mode'], code), (False, 'none', 2))
        self.assertEqual(result['error'], 'no_launcher_available')
        self.assertIn('no CLI', result['next'])
        self.assert_worker_prompt(result, parent='parent-a')

    def test_auto_environment_dispatch_and_litellm_proxy_cli_launch(self):
        import roll
        override = self.root / 'accounts-override.json'
        override.write_text(json.dumps({
            'schema_version': 2,
            'accounts': {
                'team-proxy': {
                    'billing': 'metered',
                    'endpoint': 'https://proxy.example.test',
                    'api_key': 'sk-proxy-test',
                    'models': ['gpt-6.1-sol'],
                }
            }
        }))
        calls = []

        class Process:
            pid = 5151
            poll = staticmethod(lambda: None)   # still running

            def __init__(self, command, stdin=None, stdout=None, env=None, **_):
                calls.append({'argv': worker_argv(command), 'env': env})
                stdout.write(b'proxy reply')

            def wait(self, timeout=None):
                return 0

        decision = dict(stage='plan', choice='team_proxy_sol',
                        selected_bundle={'provider': 'team-proxy', 'account': 'team-proxy', 'model': 'gpt-6.1-sol', 'effort': 'high'},
                        decision={'action': 'start'})
        with cli_on_path('codex'), patch.object(roll, 'CLI_RUNS_DIR', self.root / 'runs'), \
                patch.object(roll.subprocess, 'Popen', Process), \
                patch.object(flow, 'host_call', side_effect=AssertionError('router-only proxy must not call Paseo')):
            (result, code), _ = self.roll(
                decision,
                parent='',
                parent_id=None,
                parent_host=None,
                env={
                    'CLAUDE_SESSION_ID': 'claude-host-session-1',
                    'AGENTCOMPASS_ACCOUNTS_OVERRIDE': str(override),
                    'PASEO_HOME': str(self.root / 'none'),
                },
                reachable=True,
                wait=5,
            )
        self.assertEqual((result['launched'], code), (True, 0))
        self.assertEqual(result['dispatch_mode'], 'cli')
        self.assertEqual(result['caller_action'], 'already_launched_do_not_respawn')
        self.assertEqual(result['parent_id'], 'claude-host-session-1')
        self.assertEqual(calls[0]['env']['OPENAI_BASE_URL'], 'https://proxy.example.test/v1')
        self.assertEqual(calls[0]['env']['OPENAI_API_KEY'], 'sk-proxy-test')

        # Multi-model proxy dispatches Claude models via `claude` harness + ANTHROPIC_* env, not `codex`.
        calls.clear()
        claude_proxy_decision = dict(
            stage='plan',
            choice='team_proxy_sonnet',
            selected_bundle={'provider': 'team-proxy', 'harness': 'claude', 'account': 'team-proxy',
                             'model': 'claude-sonnet-5-5', 'effort': 'high'},
            decision={'action': 'start'},
        )
        with cli_on_path('claude'), patch.object(roll, 'CLI_RUNS_DIR', self.root / 'runs'), \
                patch.object(roll.subprocess, 'Popen', Process), \
                patch.object(flow, 'host_call', side_effect=AssertionError('router-only proxy must not call Paseo')):
            (c_res, c_code), _ = self.roll(
                claude_proxy_decision,
                parent='',
                parent_id=None,
                parent_host=None,
                env={
                    'CLAUDE_SESSION_ID': 'claude-host-session-1',
                    'AGENTCOMPASS_ACCOUNTS_OVERRIDE': str(override),
                    'PASEO_HOME': str(self.root / 'none'),
                },
                reachable=True,
                wait=5,
            )
        self.assertEqual((c_res['launched'], c_code), (True, 0))
        self.assertEqual(c_res['route']['bundle']['harness'], 'claude')
        self.assertEqual(calls[0]['argv'][0], 'claude')
        self.assertEqual(calls[0]['env']['ANTHROPIC_BASE_URL'], 'https://proxy.example.test')
        self.assertEqual(calls[0]['env']['ANTHROPIC_API_KEY'], 'sk-proxy-test')

        # Auto-detected non-Paseo host session (e.g. Antigravity / Claude Code) with a standard provider
        # must launch via CLI even when Paseo daemon is reachable in the background.
        calls.clear()
        std_decision = dict(stage='plan', choice='lab_sonnet55_high', selected_bundle=self.bundle, decision={'action': 'start'})
        with cli_on_path('claude'), patch.object(roll, 'CLI_RUNS_DIR', self.root / 'runs'), \
                patch.object(roll.subprocess, 'Popen', Process), \
                patch.object(flow, 'host_call', side_effect=AssertionError('auto-detected non-Paseo host must not call Paseo')):
            (std_res, std_code), _ = self.roll(
                std_decision,
                parent='',
                parent_id=None,
                parent_host=None,
                env={'ANTIGRAVITY_CONVERSATION_ID': 'agy-conv-123'},
                reachable=True,
                wait=5,
            )
        self.assertEqual((std_res['launched'], std_code), (True, 0))
        self.assertEqual(std_res['dispatch_mode'], 'cli')
        self.assertEqual(std_res['parent_id'], 'agy-conv-123')

    def test_dot_route_hands_the_brief_and_files_to_the_dot_runner(self):
        import roll
        source = self.root / 'x.py'
        source.write_text('foo = 1\n')
        ran = []

        def fake_run(command, **_):
            ran.append(command)
            return subprocess.CompletedProcess(command, 0, 'dot-task-1\n', 'task_id=dot-task-1\n')
        decision = dict(stage='plan', choice='dot_text', selected_bundle={'provider': 'dot', 'account': 'dot', 'model': 'dot'},
                        decision={'action': 'start'})
        with patch.object(roll.subprocess, 'run', fake_run), \
             patch.object(roll, '_start_dot_watcher', return_value=(43210, self.root / 'dot.log')):
            (result, code), _ = self.roll(decision, file=[source], apply_to=self.root)
        command = ran[0]
        self.assertEqual(code, 0)
        self.assertEqual(command[command.index('--prompt-file') + 1], result['worker_prompt_file'])
        self.assert_worker_prompt(result, parent='parent-a')
        self.assertEqual(command[command.index('--file') + 1], str(source))
        self.assertIn('--no-wait', command)
        self.assertEqual(result['worker']['task_id'], 'dot-task-1')
        self.assertEqual(result['continuation_argv'][4:8], ['dot', 'status', '--task-id', 'dot-task-1'])
        self.assertFalse(any(part.endswith('.py') for part in result['continuation_argv']))

    def test_grok_bot_external_route_preserves_parent_and_receipt(self):
        import run_grok_bot as runner
        decision = dict(stage='record', choice='constraint', selected_bundle={
            'provider': 'grok-bot', 'account': 'grok-bot', 'model': 'grok-bot'}, decision={'action': 'start'})
        receipt = {'provider': 'grok-bot', 'task_id': 'a' * 32, 'state': 'accepted', 'delivery': 'accepted'}
        with patch.object(runner, 'submit', return_value=receipt) as submit, \
                patch.object(flow, 'host_call', side_effect=AssertionError('external runner must not call Paseo')):
            (result, code), _ = self.roll(decision)
        self.assertEqual((code, result['launched'], result['dispatch_mode']), (0, True, 'grok-bot'))
        prompt = self.assert_worker_prompt(result, parent='parent-a')
        self.assertEqual(submit.call_args.args[:2], (prompt, 'parent-a'))
        self.assertEqual(result['worker'], receipt)
        self.assertIn(receipt['task_id'], result['continuation_argv'])

    def test_named_model_without_user_quote_is_refused(self):
        with self.assertRaisesRegex(ValueError, '--basis'):
            self.roll({}, model='claude-opus-5-5')

    def test_non_positive_hours_is_refused(self):
        for bad in (0, -1, False, float("inf")):
            with self.subTest(hours=bad), self.assertRaisesRegex(ValueError, '--hours'):
                self.roll({}, hours=bad)

    def test_opencode_deepseek_explicit_override_prepares_paseo_request(self):
        (self.root / 'host.json').write_text(json.dumps({'allowed_accounts': ['claude-lab', 'codex', 'antigravity', 'opencode']}))
        for effort in ('high', 'default'):
            with self.subTest(effort=effort):
                task = dict(self.task, task_id=f'opencode-{effort}')
                result = {'stage': 'record', 'choice': 'constraint', 'constraint': 'user_override',
                          'basis': 'User asked for DeepSeek',
                          'selected_bundle': {'provider': 'opencode', 'account': 'opencode',
                                              'model': 'opencode/deepseek-v4.1-flash-free', 'effort': effort}}
                decision = registry.issue(result, task, self.now)
                row = registry.prepare(decision['decision_id'], task, self.launch, self.usage, self.accounts, self.now)
                self.assertEqual(row['request']['provider'], 'opencode/opencode/deepseek-v4.1-flash-free')
                self.assertEqual(row['request']['settings'], {'modeId': 'build', 'thinkingOptionId': effort})
                self.assertGreater(row['expected_usd'], 0.0)      # priced at the model's cited list price, not free

    def test_fast_mode_bundle_emits_paseo_fast_feature_and_prices_expected_usd_at_the_cited_multiplier(self):
        # Rule (fast-modes.md, router-internals.md): a fast candidate's spend is the plain spend times the cited price
        # multiplier, and its launch asks Paseo for the fast feature. No shipped Codex row cites its multipliers, so a
        # synthetic cited row stands in; the account is on a plan whose window capacity the shipped data cites.
        from router_test_support import cited_fast
        self.accounts['accounts']['codex']['plan'] = 'pro'
        usage = copy.deepcopy(self.usage)
        usage['accounts']['codex'] = {'status': 'fresh', 'fetched_at': self.now.isoformat(), 'windows': [
            {'id': 'usage', 'used_pct': 10, 'remaining_pct_before_reset': 90,
             'resets_at': (self.now + timedelta(hours=100)).isoformat(), 'seconds_until_reset': 100 * 3600}]}
        task = {**self.task, 'task_id': 'task-normal-1', 'work_kind': 'code_implementation', 'expected_hours': 0.2}
        task['profile'] = profile_for(task)
        with cited_fast('gpt-6.1-sol') as data:
            cited = data['models']['gpt-6.1-sol']['fast_mode']['price_multiplier']
            normal_plan = allocator.plan({**task, 'disable_fast': True}, usage, self.now, accounts=self.accounts,
                                         route={'pinned_bundle': 'sol_high'})
            self.assertEqual(normal_plan['choice'], 'sol_high')
            normal_dec = registry.issue(dict(normal_plan, stage='plan'), task, self.now)
            normal_row = registry.prepare(normal_dec['decision_id'], task, self.launch, usage, self.accounts, self.now)
            self.assertEqual(normal_row['request']['settings']['features'], {'service_tier': 'default'})

            fast_task = {**task, 'task_id': 'task-fast-1'}
            fast_plan = allocator.plan(fast_task, usage, self.now, accounts=self.accounts,
                                       route={'pinned_bundle': 'sol_high', 'force_fast': True})
            self.assertTrue(fast_plan['selected_bundle'].get('fast'))
            fast_dec = registry.issue(dict(fast_plan, stage='plan'), fast_task, self.now)
            fast_row = registry.prepare(fast_dec['decision_id'], fast_task, self.launch, usage, self.accounts, self.now)
        self.assertEqual(fast_row['request']['settings']['features'], {'service_tier': 'priority'})
        self.assertAlmostEqual(fast_row['expected_usd'], normal_row['expected_usd'] * cited, delta=0.02)

    def test_followup_brief_resumes_completed_worker_and_new_worker_flag_forces_create(self):
        operations = []
        active_labels = {}

        def host(request):
            op = request['operation']
            operations.append((op, request.get('agent_id'), request.get('dispatch_id')))
            if op in ('create', 'resume'):
                active_labels.clear()
                active_labels.update(request['request']['labels'])
                return {'ok': True, 'agent': self.snapshot(
                    {'request': request['request']}, status='running', id='agent-fixture')}
            return {'ok': True, 'agent': self.snapshot(
                {'request': {'labels': dict(active_labels)}},
                status='idle', attentionReason='finished', id='agent-fixture')}

        def real_plan_stage(document, _):
            task = dict(document['task'])
            task.setdefault('work_kind', 'code_implementation')
            task.setdefault('difficulty', 'hard')
            planned = allocator.plan(task, self.usage, self.now, accounts=self.accounts)
            res = dict(planned, stage='plan', _allocation_task=task)
            res.update(registry.issue(res, document['task'], self.now, allocation_task=task))
            return res, 0

        import argparse
        import roll
        b1 = self.root / 'step1.md'
        b2 = self.root / 'step1-rev.md'
        b3 = self.root / 'step1-fresh.md'
        b1.write_text('# Step 1: Initial implementation\n', encoding='utf-8')
        b2.write_text('# Step 1-Rev: Address review comments\n', encoding='utf-8')
        b3.write_text('# Step 1-Fresh: Independent task\n', encoding='utf-8')
        judge = roll_judge(self, real_plan_stage)
        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only='local daemon test', keep_whole=None,
                         hours=0.5, title=None, workspace=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=True, fast=False,
                         resume=None, new_worker=False)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(flow, 'host_call', host):
            res1, code1 = roll.run(argparse.Namespace(brief=b1, **base_args), judge)
            self.assertEqual((code1, res1['launched'], res1['worker']['state']), (0, True, 'completed'))
            self.assertEqual([op for op, _, _ in operations], ['create', 'observe'])

            # A different brief path with stem/token overlap ('step1-rev.md') does NOT auto-resume without --resume
            operations.clear()
            res_unmatched, code_unmatched = roll.run(argparse.Namespace(brief=b2, **base_args), judge)
            self.assertEqual((code_unmatched, res_unmatched['launched']), (0, True))
            self.assertEqual(operations[0][0], 'create')
            self.assertFalse(res_unmatched['worker'].get('resumed', False))

            # Explicit --resume (or exact brief_path/task_id) resumes the worker
            operations.clear()
            res2, code2 = roll.run(argparse.Namespace(brief=b2, **{**base_args, 'resume': 'agent-fixture'}), judge)
            self.assertEqual((code2, res2['launched'], res2['worker']['state']), (0, True, 'completed'))
            self.assertEqual(operations[0][:2], ('resume', 'agent-fixture'))
            self.assertTrue(res2['worker'].get('resumed'))
            self.assertEqual(res2['worker']['agent_id'], 'agent-fixture')
            # Resumed turns carry a slim initialPrompt (brief + parent address footer, no repeated contract)
            contract_text = roll.WORKER_COMMUNICATION.read_text(encoding='utf-8').strip()
            resume_req = registry.inspect(operations[0][2])['request']
            self.assertIn('# Step 1-Rev: Address review comments', resume_req.get('initialPrompt', ''))
            self.assertIn('Parent session agent ID: `parent-a`.', resume_req.get('initialPrompt', ''))
            self.assertNotIn(contract_text, resume_req.get('initialPrompt', ''))
            # Calling prepare_worker_prompt twice on already-injected text does not duplicate the contract
            once, _ = roll.prepare_worker_prompt('Do work', 'parent-a')
            twice, _ = roll.prepare_worker_prompt(once, 'parent-a')
            self.assertEqual(once, twice)
            self.assertEqual(twice.count('Parent session agent ID: `parent-a`.'), 1)

            # --new-worker forces a fresh create even when brief_path matches
            operations.clear()
            res3, code3 = roll.run(argparse.Namespace(brief=b1, **{**base_args, 'new_worker': True}), judge)
            self.assertEqual((code3, res3['launched']), (0, True))
            self.assertEqual(operations[0][0], 'create')
            self.assertFalse(res3['worker'].get('resumed', False))

    def test_followup_brief_rotates_worn_worker_at_two_million_tokens(self):
        operations = []
        active_labels = {}

        def host(request):
            op = request['operation']
            operations.append((op, request.get('agent_id')))
            if op in ('create', 'resume'):
                active_labels.clear()
                active_labels.update(request['request']['labels'])
                return {'ok': True, 'agent': self.snapshot(
                    {'request': request['request']}, status='running', id='agent-worn')}
            return {'ok': True, 'agent': self.snapshot(
                {'request': {'labels': dict(active_labels)}},
                status='idle', attentionReason='finished', id='agent-worn')}

        def real_plan_stage(document, _):
            task = dict(document['task'])
            task.setdefault('work_kind', 'code_implementation')
            task.setdefault('difficulty', 'hard')
            planned = allocator.plan(task, self.usage, self.now, accounts=self.accounts)
            res = dict(planned, stage='plan', _allocation_task=task)
            res.update(registry.issue(res, document['task'], self.now, allocation_task=task))
            return res, 0

        import argparse
        import roll
        b1 = self.root / 'turn1.md'
        b1.write_text('# Turn 1: Heavy exploration\n', encoding='utf-8')
        judge = type('Judge', (), {'plan_stage': staticmethod(real_plan_stage)})
        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only='local daemon test', keep_whole=None,
                         hours=0.5, title=None, workspace=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=True, fast=False,
                         resume=None, new_worker=False)
        worn_state = {'compactions': 3, 'compacted_tokens': 1_800_000,
                      'context_tokens': 300_000, 'historical_context_tokens': 2_100_000}
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(flow, 'host_call', host):
            roll.run(argparse.Namespace(brief=b1, **base_args), judge)
            operations.clear()
            with patch.object(worker_sessions, 'session_state', return_value=worn_state):
                # Explicit --resume on a worn worker returns a structured refusal rather than raising or creating a new worker
                res_worn, code_worn = roll.run(argparse.Namespace(brief=b1, **{**base_args, 'resume': 'agent-worn'}), judge)
                self.assertEqual((code_worn, res_worn['launched'], res_worn['status']), (2, False, 'blocked'))
                self.assertEqual(res_worn['error'], 'resume_worker_worn')
                self.assertTrue(res_worn.get('next_action'))
                # Automatic reuse via exact brief_path rotates to a fresh worker
                res2, code2 = roll.run(argparse.Namespace(brief=b1, **base_args), judge)
            self.assertEqual((code2, res2['launched']), (0, True))
            self.assertEqual(operations[0][0], 'create')
            self.assertFalse(res2['worker'].get('resumed', False))

    def test_batch_revision_briefs_resume_matching_workers_without_collision(self):
        operations = []
        agent_labels = {}
        created_count = 0

        def host(request):
            nonlocal created_count
            op = request['operation']
            if op == 'create':
                created_count += 1
                aid = f'worker-1{"a" if created_count == 1 else "b"}'
                agent_labels[aid] = dict(request['request']['labels'])
                operations.append(('create', aid, request['request']['title']))
                return {'ok': True, 'agent': self.snapshot({'request': request['request']}, status='running', id=aid)}
            if op == 'resume':
                aid = request['agent_id']
                agent_labels[aid] = dict(request['request']['labels'])
                operations.append(('resume', aid, request['request']['title']))
                return {'ok': True, 'agent': self.snapshot({'request': request['request']}, status='running', id=aid)}
            aid = request.get('agent_id')
            return {'ok': True, 'agent': self.snapshot(
                {'request': {'labels': dict(agent_labels[aid])}},
                status='idle', attentionReason='finished', id=aid)}

        def real_plan_stage(document, _):
            task = dict(document['task'])
            task.setdefault('work_kind', 'code_implementation')
            task.setdefault('difficulty', 'hard')
            planned = allocator.plan(task, self.usage, self.now, accounts=self.accounts)
            res = dict(planned, stage='plan', _allocation_task=task)
            res.update(registry.issue(res, document['task'], self.now, allocation_task=task))
            return res, 0

        import argparse
        import roll
        b1a = self.root / 'brief-step1a.md'
        b1b = self.root / 'brief-step1b.md'
        b1a.write_text('# Step 1A: Refactor auth module\n', encoding='utf-8')
        b1b.write_text('# Step 1B: Refactor storage module\n', encoding='utf-8')
        judge = type('Judge', (), {'plan_stage': staticmethod(real_plan_stage)})
        self.enterContext(fake_owners(self))
        self.enterContext(patch.object(scorer_client, 'prefetch_scores'))
        batch_args = dict(task=None, file=[], apply_to=None, local_only=None, keep_whole=None,
                          hours=None, title=None, workspace=None, task_id=None, wait=0, parent_id=None,
                          parent_host=None, parent_address=None, provider=None, account=None, model=None,
                          effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                          score_timeout=30, resume=None, new_worker=False)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(flow, 'host_call', host):
            r1, c1 = roll.run_batch(argparse.Namespace(brief=[b1a, b1b], **batch_args), judge)
            self.assertEqual(c1, 0)
            self.assertEqual([(op, aid) for op, aid, _ in operations], [('create', 'worker-1a'), ('create', 'worker-1b')])

            operations.clear()
            # Re-rolling the exact brief_paths in reverse order resumes each matching worker without collision
            r2, c2 = roll.run_batch(argparse.Namespace(brief=[b1b, b1a], **batch_args), judge)
            self.assertEqual(c2, 0)
            self.assertEqual([(op, aid) for op, aid, _ in operations], [('resume', 'worker-1b'), ('resume', 'worker-1a')])
            self.assertTrue(all(item['worker'].get('resumed') for item in r2['results']))

    def test_review_independence_and_explicit_resume_and_blocked_status(self):
        import argparse
        import roll
        # m9: empty --local-only is rejected
        ns_empty = argparse.Namespace(brief=None, task='Do work', file=[], apply_to=None, local_only='   ',
                                      keep_whole=None, hours=1.0, title=None, workspace=None, task_id='t-1',
                                      fast=False, resume=None, new_worker=False)
        with self.assertRaisesRegex(ValueError, '--local-only'):
            roll.build_task(ns_empty, 'Do work', {'id': 'p-1'})

        # m5: scorer_unavailable maps to status='blocked' and reason='scorer_unavailable' in both full and compact output
        judge_blocked = type('Judge', (), {
            'plan_stage': staticmethod(lambda doc, _: (
                {'stage': 'plan', 'status': 'blocked', 'choice': 'none', 'error': 'scorer_unavailable',
                 'scorer': {'source': 'scorer_unavailable', 'fallback_reason': 'no_classifier_available'}}, 2)),
        })
        self.enterContext(fake_owners(self))
        ns = argparse.Namespace(brief=None, task='Do work', file=[], apply_to=None, local_only='local daemon',
                                keep_whole=None, hours=1.0, title=None, workspace=None, task_id='t-blocked',
                                wait=0, parent_id='parent-a', parent_host=None, parent_address=None,
                                provider=None, account=None, model=None, effort=None, basis=None,
                                usage_cache=None, dry_run=False, verbose=True, fast=False,
                                resume=None, new_worker=False, no_score=False)
        with patch.object(roll, 'resolve_parent', return_value=('parent-a', 'paseo', 'parent-a')):
            res_b, code_b = roll.run(ns, judge_blocked)
            self.assertEqual((code_b, res_b['status'], res_b['reason'], res_b['error']),
                             (2, 'blocked', 'scorer_unavailable', 'scorer_unavailable'))
            comp = roll.compact(res_b, res_b['status'], None)
            self.assertEqual((comp['status'], comp['reason'], comp['error']),
                             ('blocked', 'scorer_unavailable', 'scorer_unavailable'))

        # m7: prepare() does not copy implementer chain_id onto a fresh read-only review worker
        review_task = dict(self.task, task_id='t-review', chain={'id': 'chain-impl-1', 'worker': {'agent_id': 'agent-impl', 'bundle': 'lab_sonnet55_high', 'read_only_review': False}}, profile={
            'work_kind': 'code_audit', 'primary_level': 2, 'secondary_kind': 'none', 'secondary_level': 0,
            'needs_visual': False, 'needs_gui': False,
            'needs_repo_files': False,
            'local_only': True, 'wants_fast': False, 'read_only_review': True, 'access': 'read-only',
            'multi_task': False, 'task_count': '1',
            'axis_demand': {'creativity': 1, 'coding': 2, 'aesthetics': 0, 'tool_operation': 0},
            'reason': 'review'})
        review_dec = registry.issue({'stage': 'plan', 'choice': 'lab_sonnet55_high', 'selected_bundle': self.bundle,
                                     'decision': {'action': 'start'}}, review_task, self.now)
        rev_row = registry.prepare(review_dec['decision_id'], review_task, self.launch, self.usage,
                                   accounts=self.accounts, now=self.now, resume_agent_id=None)
        self.assertIsNone(rev_row.get('chain_id'))
        registry.claim(rev_row['request'], now=self.now)
        registry.observe(rev_row['dispatch_id'], self.snapshot(rev_row, 'idle', attentionReason='finished'), now=self.now)

        # M1 & m6: named-model review rejects explicit --resume of an implementer worker
        impl_worker = {'agent_id': 'agent-impl', 'task_ids': ['t-impl'], 'brief_paths': [],
                       'chain_id': 'chain-impl-1', 'session_state': {'context_tokens': 1000, 'compacted_tokens': 0},
                       'profiles': [{'work_kind': 'code_implementation', 'primary_level': 2, 'read_only_review': False}],
                       'read_only_review': False, 'bundle_id': 'lab_sonnet55_high',
                       'bundle': self.bundle}
        review_prof = dict(review_task['profile'])
        def fake_record_constraint(a, t, classified=None):
            t['profile'] = review_prof
            base_dec = {'stage': 'record', 'choice': 'lab_sonnet55_high', 'constraint': 'user_override',
                        'basis': a.basis, 'task_profile': review_prof, 'selected_bundle': self.bundle}
            return {**base_dec, **registry.issue(base_dec, t, self.now)}

        def fake_record_resume(a, t, classified, bundle, agent_id):
            base_dec = {'stage': 'record', 'choice': 'constraint', 'constraint': 'explicit_resume',
                        'basis': f'roll --resume {agent_id}', 'task_profile': review_prof, 'selected_bundle': bundle}
            return {**base_dec, **registry.issue(base_dec, t, self.now)}

        judge_named = type('Judge', (), {
            'classify_pinned': staticmethod(lambda t, a: {'task': dict(t, profile=review_prof), 'scorer': None,
                                                         'hours_estimate': None, 'alerts': []}),
            'record_constraint': staticmethod(fake_record_constraint),
            'record_resume': staticmethod(fake_record_resume),
        })
        self.enterContext(fake_owners(self))
        ns_named_resume = argparse.Namespace(
            brief=None, task='Review the diff only', file=[], apply_to=None, local_only='local daemon',
            keep_whole=None, hours=0.5, title=None, workspace=None, task_id='t-impl',
            wait=0, parent_id='parent-a', parent_host=None, parent_address=None,
            provider='claude-lab', account='claude-lab', model='claude-sonnet-5-5', effort='high',
            basis='User asked for Sonnet review', usage_cache=None, dry_run=False, verbose=True,
            fast=False, resume='agent-impl', new_worker=False, no_score=False)
        with patch.object(roll, 'resolve_parent', return_value=('parent-a', 'paseo', 'parent-a')), \
                patch.object(registry, 'pending', return_value=[]), \
                patch.object(registry, 'reusable_workers', return_value=[impl_worker]), \
                patch.object(roll.dispatch_flow, 'paseo_reachable', return_value=True), \
                patch.object(roll.dispatch_flow, 'reconcile'), \
                patch.object(roll.dispatch_flow, 'launch', return_value={'state': 'running', 'agent_id': 'fresh-rev', 'observed_at': self.now.isoformat()}):
            res_refused, code_refused = roll.run(ns_named_resume, judge_named)
            self.assertEqual((code_refused, res_refused['launched'], res_refused['status']), (2, False, 'blocked'))
            self.assertEqual(res_refused['error'], 'resume_writer_for_review')
            self.assertIn('wrote or modified code', res_refused['next_action'])
            # Without explicit --resume, even with matching task_id='t-impl', named-model review does not reuse implementer
            ns_named_auto = argparse.Namespace(**{**vars(ns_named_resume), 'resume': None})
            res_auto, code_auto = roll.run(ns_named_auto, judge_named)
            self.assertEqual(code_auto, 0)
            self.assertFalse(res_auto['worker'].get('resumed'))


class PinnedRollTests(unittest.TestCase):
    """`roll --provider/--account/--model --basis` pins the model only: the task is classified like an automatic roll's,
    and the pinned bundle is priced and reserved from that profile."""
    setUp, issue = DispatchTests.setUp, DispatchTests.issue

    def args(self, **changes):
        import argparse
        return argparse.Namespace(**{
            'basis': 'User asked for Sonnet', 'provider': 'claude-lab', 'account': 'claude-lab',
            'model': 'claude-sonnet-5-5', 'effort': 'high', 'input': None, 'usage_cache': None, 'accounts': None,
            'constraint': 'user_override', 'specialty': None, 'reason_category': None, 'fast': False, 'parent_id': None,
            'dry_run': False, 'no_score': False, 'score': False, 'score_timeout': 10, 'keep_whole': None, 'hours': None,
            **changes})

    def unhoured(self):
        # What roll builds without --hours: no expected_hours, no profile, the classifier asked for its estimate.
        task = {k: v for k, v in self.task.items() if k not in ('profile', 'expected_hours', 'work_kind', 'difficulty')}
        return dict(task, hours_source='classifier_estimate')

    def judged(self, scored):
        import route_judge
        import scorer_client
        import usage_reading
        return route_judge, (patch.object(account_fleet, 'load_accounts', return_value=self.accounts),
                             patch.object(usage_reading, 'usage_snapshot', return_value=copy.deepcopy(self.usage)),
                             patch.object(scorer_client, 'score_task', return_value=scored))

    def test_a_pinned_roll_past_automatic_routing_is_marked_in_the_ledger(self):
        # Rule (router-internals.md, Pins): a route the user names reaches an account out of automatic routing, and the
        # ledger row carries `outside_automatic_routing` so the audit can find it; nothing is marked otherwise.
        import decision_ledger
        import host_policy
        judge, patches = self.judged((profile_for(self.task), {'source': 'system_one', 'model': 'fixture-scorer'}))
        for allowed, marked in (([a for a in self.accounts['accounts'] if a != 'claude-lab'], ['account']),
                                (list(self.accounts['accounts']), None)):
            task, args = dict(self.unhoured(), task_id=f'pinned-{len(allowed)}'), self.args()
            with patches[0], patches[1], patches[2], \
                    patch.object(host_policy, 'load_policy', return_value={'allowed_accounts': allowed}):
                decision = judge.record_constraint(args, task, judge.classify_pinned(task, args))
            row = next(r for r in reversed(decision_ledger.read_ledger()) if r.get('decision_id') == decision['decision_id'])
            self.assertEqual(row.get('outside_automatic_routing'), marked)

    def test_a_pinned_roll_gets_the_classifier_hours_and_a_nonzero_reservation(self):
        import roll
        classified_profile = dict(profile_for(self.task), expected_hours=0.7)
        judge, patches = self.judged((classified_profile, {'source': 'system_one', 'model': 'fixture-scorer'}))
        task, args = self.unhoured(), self.args()
        with patches[0], patches[1], patches[2] as scorer:
            classified = judge.classify_pinned(task, args)
            decision = judge.record_constraint(args, task, classified)
        scorer.assert_called_once()                       # the classifier ran although the model was named
        self.assertEqual(decision['hours_estimate'], {'hours': 0.7, 'source': 'classifier_estimate'})
        self.assertEqual(decision['task_profile']['expected_hours'], 0.7)
        self.assertFalse(decision['classifier_skipped'])
        self.assertEqual(decision['selected_bundle']['bundle_id'], 'lab_sonnet55_high')
        self.assertGreater(decision['expected_usd'], 0)    # priced like any other launch
        self.assertEqual(roll.hours_assumption(args, decision),
                         '--hours not given: budgeted 0.7h from the classifier estimate; an estimate, '
                         'not a measurement. Pass --hours for a large or unusually small task.')
        self.assertEqual(registry.reservations(self.now), [])
        row = registry.prepare(decision['decision_id'], task, self.launch, self.usage, accounts=self.accounts, now=self.now)
        self.assertGreater(row['expected_usd'], 0)
        held = registry.reservations(self.now)
        self.assertEqual([r['dispatch_id'] for r in held], [row['dispatch_id']])
        spec = self.accounts['accounts']['claude-lab']
        self.assertGreater(quota_pools.inflight_reserved_usd('claude-lab', spec, 'five_hour', spec['windows']['five_hour'],
                           {'remaining': 100}, 1000, held, self.accounts, self.accounts['scoring'], self.now), 0)

    def test_the_full_capacity_rule_is_no_fact_of_the_named_route_path(self):
        """Merged with the named-route refusals (addendum 3, points 1 and 3). The full-capacity rule
        (candidate_eval.renewal_capacity_refusal) is an estimate, not a fact of the account: record's fact checks
        (route_judge._check_record_launch, RouteFactRefused -> blocked / tell_user) never apply it. A route the user
        named (user_override) is recorded and launches with its one warning; a project rule (hard_constraint) is recorded
        and refused at prepare with CapacityChanged, a Refused that is no RouteFactRefused, so its answer is the request
        refused as given (route_judge.failure_answer: status error), with no schedule since no renewal could hold it."""
        import route_judge
        judge, _ = self.judged((profile_for(self.task), {'source': 'system_one', 'model': 'fixture-scorer'}))
        task = found = None
        for hours in (1, 2, 4, 8, 16, 40, 120):     # the first length of work this window's full capacity cannot hold
            task = dict(self.task, task_id=f'named-long-{hours}', expected_hours=hours)
            task['profile'] = profile_for(task)
            plan = allocator.plan(copy.deepcopy(task), self.usage, self.now, accounts=copy.deepcopy(self.accounts),
                                  host_policy_config={'allowed_accounts': ['claude-lab']}, read_local_state=False)
            found = next(c for c in plan['ranking'] if c['id'] == 'lab_sonnet55_high').get('full_capacity_short')
            if found:
                break
        self.assertIsNotNone(found, 'no length of work reaches the full-capacity rule on this window')
        import scorer_client
        import usage_reading
        answers = {}
        # The project rule first: it reserves nothing, where the named launch's reservation would leave the windows
        # below their floors for a record after it.
        for constraint in ('hard_constraint', 'user_override'):
            named = dict(task, task_id=f'named-{constraint}')
            args = self.args(constraint=constraint, hours=named['expected_hours'])
            with patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                    patch.object(usage_reading, 'usage_snapshot', return_value=copy.deepcopy(self.usage)), \
                    patch.object(scorer_client, 'score_task',
                                 return_value=(named['profile'], {'source': 'system_one', 'model': 'fixture-scorer'})):
                decision = judge.record_constraint(args, named, judge.classify_pinned(named, args))
            self.assertNotEqual(decision.get('status'), 'blocked', decision)
            try:
                answers[constraint] = registry.prepare(decision['decision_id'], named, self.launch, self.usage,
                                                       accounts=self.accounts, now=self.now)
            except registry.Refused as refused:
                answers[constraint] = refused
        launched = answers['user_override']
        self.assertIsInstance(launched, dict)
        self.assertEqual(len(launched['warnings']), 1, launched.get('warnings'))
        refused = answers['hard_constraint']
        self.assertIsInstance(refused, registry.CapacityChanged)
        self.assertNotIsInstance(refused, registry.RouteFactRefused)
        answer = route_judge.failure_answer(refused, 'dispatch')
        self.assertEqual(answer['status'], 'error')
        self.assertNotIn('start_after_hours', answer)
        # Review round 4 N2: the answer itself says what refused, in the rule's numbers (each short window and its
        # estimate), and a way out of its own, not the generic error and next action of a failed run.
        generic = route_judge.failure_answer(registry.CapacityChanged('fixture'), 'dispatch')
        for wid, short in found.items():
            self.assertIn(wid, answer['cause'])
            self.assertIn(f"{short['need_pct']:.0f}%", answer['cause'])
        self.assertTrue(answer['next_action'].strip())
        self.assertNotEqual(answer['next_action'], generic['next_action'])
        self.assertNotEqual(answer['error'], generic['error'])

    def test_no_classifier_and_no_hours_says_so_and_never_prints_none(self):
        import roll
        judge, patches = self.judged((None, {'source': 'scorer_unavailable', 'fallback_reason': 'all_classifiers_failed'}))
        task = self.unhoured()
        ns = self.args(brief=None, task=task['objective'], file=[], apply_to=None, local_only='local daemon',
                       title=None, workspace=None, task_id=task['task_id'], wait=0, parent_id='parent-a',
                       parent_host=None, parent_address=None, verbose=True, resume=None, new_worker=True)
        with patches[0], patches[1], patches[2], \
                patch.object(roll, 'resolve_parent', return_value=('parent-a', 'paseo', 'parent-a')), \
                patch.object(registry, 'pending', return_value=[]), \
                patch.object(registry, 'reusable_workers', return_value=[]):
            result, code = roll.run(ns, judge)
        self.assertEqual((code, result['status'], result['launched']), (2, 'blocked', False))
        self.assertIn('--hours was not given, so there is nothing to price or reserve the launch from', result['cause'])
        self.assertIn('nothing was launched', result['cause'])
        self.assertIn('--hours', result['next'])
        self.assertEqual(result['assumptions'], [
            '--hours not given and no classifier estimate: no hours were budgeted, and none were invented. '
            'Pass --hours, or roll again when the classifier answers.'])
        said = ' '.join([result['cause'], result['next'], *result['assumptions']])
        self.assertNotIn('None', said)
        self.assertNotIn('Noneh', json.dumps(result, ensure_ascii=False))
        self.assertEqual(registry.reservations(self.now), [])
        # An estimate missing its figure is "no estimate", never "budgeted Noneh".
        self.assertNotIn('None', roll.hours_assumption(ns, {'hours_estimate': {'source': 'caller_profile', 'hours': None}}))


class CreateLifecycleTests(unittest.TestCase):
    """A create nobody has seen finish: the daemon's durable record decides, and only an ended one is terminal."""
    setUp, snapshot, issue, prepare = DispatchTests.setUp, DispatchTests.snapshot, DispatchTests.issue, DispatchTests.prepare

    def claimed(self, provider=None):
        row = self.prepare()
        if provider:
            with registry.transaction() as connection:
                stored = registry.get(connection, 'dispatches', row['dispatch_id'])
                stored['bundle']['provider'] = provider
                registry.save(connection, stored)
        return self.claim_row(row)

    def claim_row(self, row):
        import scorer_client
        import usage_reading
        with patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(usage_reading, 'usage_snapshot', return_value=self.usage):
            return registry.claim(registry.inspect(row['dispatch_id'])['request'], parent_id='parent-a', now=self.now)

    def observe_only(self, creation):
        def host(request):
            self.assertEqual(request['operation'], 'observe')
            return {'ok': True, 'agent': None, 'missing': False, 'creation': creation}
        return host

    def test_daemon_failure_after_the_bridge_gave_up_is_terminal_releasable_and_rerollable(self):
        # dispatch 32e17e1b: the daemon recorded a definitive failure 131 s in, long after the bridge's 25 s cut-off.
        import launch_failures
        store = self.root / 'launch-failures.json'
        with patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)}):
            row = self.claimed()
            host = self.observe_only({'phase': 'failed', 'outcome_unknown': False, 'failure_class': 'model_unavailable'})
            result = flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
            self.assertEqual(result['state'], 'create_failed')
            self.assertEqual(result['error'], 'create_failed')
            self.assertEqual(result['next_action'], flow.CREATE_FAILED_NEXT)   # AgentCompass relaunches it
            self.assertNotIn('continuation_argv', result)
            self.assertEqual(registry.reservations(), [])
            self.assertEqual(registry.release(row['dispatch_id'], 'parent-a', 'give up')['state'], 'create_failed')
            self.assertTrue(json.loads(store.read_text(encoding='utf-8')))
            launch_failures.clear('claude-lab')
            self.assertEqual(self.prepare(self.issue())['state'], 'prepared')

    def settle_text_failure(self, message, answer):
        """A definitive create failure no field names, with Paseo's message, read by a faked classifier answer."""
        import provider_retry
        store = self.root / 'launch-failures.json'
        asked = []

        def classify(account, provider, model, text, failure):
            asked.append((text, failure))
            return answer
        with patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)}),                 patch.object(provider_retry, 'classify_scope', side_effect=classify):
            row = self.claimed()
            creation = {'phase': 'failed', 'outcome_unknown': False, 'agent_created': False, 'failure_class': 'unknown',
                        'provider_message': message}
            settled = flow.reconcile(row['dispatch_id'], self.observe_only(creation), now=self.now)[0]
        return settled, registry.inspect(row['dispatch_id']), store, asked

    def test_a_create_failure_no_field_names_is_classified_from_its_text_and_a_request_refusal_cools_nothing(self):
        """Rule (audit F1): the classifier, not a word of the text, attributes a create failure; a refusal it reads as
        the request's own (`none`) cools nothing, switches nothing, and the caller's answer quotes Paseo's message. The
        message stays out of event reasons, the cause and the ledger."""
        message = 'Invalid thinkingOptionId "xhigh" for model gpt-5.5 secret-canary'
        settled, row, store, asked = self.settle_text_failure(message, ('none', {'source': 'system_one'}))
        self.assertEqual(asked, [(message, 'host_creation_failed')])
        self.assertEqual((row['state'], row['failure_class']), ('create_failed', 'request_invalid'))
        self.assertFalse(store.exists())
        self.assertIs(settled['create_failure_attributed'], False)
        self.assertTrue(settled['next_action'].startswith(flow.REQUEST_CREATE_FAILED_NEXT))
        self.assertIn(message, settled['next_action'])
        self.assertFalse(any('canary' in str(e.get('reason')) for e in row['events']))
        self.assertNotIn('canary', flow.failure_cause(row))
        ledger = self.root / 'ledger.jsonl'
        self.assertNotIn('canary', ledger.read_text(encoding='utf-8') if ledger.exists() else '')

    def test_a_create_failure_the_classifier_reads_as_the_models_cools_that_model(self):
        """Rule (provider_retry.CREATION_SCOPE_CLASSES): a `model` answer is the candidate's failure: cooled, switched."""
        settled, row, store, _ = self.settle_text_failure('Unknown model gpt-x', ('model', {'source': 'system_one'}))
        self.assertEqual(row['failure_class'], 'model_unavailable')
        self.assertTrue(json.loads(store.read_text(encoding='utf-8'))['entries'])
        self.assertIs(settled['create_failure_attributed'], True)
        self.assertEqual(settled['next_action'], flow.CREATE_FAILED_NEXT)

    def test_a_create_failure_the_classifier_reads_as_transient_cools_only_that_model(self):
        """Rule (provider_retry.CREATION_SCOPE_CLASSES): a `transient` answer holds only the model, as it does for a
        failed turn; the account's other models stay eligible."""
        import launch_failures
        _, row, store, _ = self.settle_text_failure('upstream connect error', ('transient', {'source': 'system_one'}))
        bundle = row['bundle']
        with patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)}):
            entries = launch_failures.active(now=self.now)
        self.assertIsNotNone(launch_failures.reason(bundle, entries, now=self.now))
        other = dict(bundle, model=f"{bundle['model']}-other")
        self.assertIsNone(launch_failures.reason(other, entries, now=self.now))

    def test_a_create_failure_the_classifier_cannot_answer_stays_unknown_and_quotes_the_host(self):
        """Degrade (audit F1): no answer is `unknown`: no cooldown, no switch, Paseo's message in next_action."""
        message = 'Failed to start agent: unknown error (model gpt-5.5)'
        settled, row, store, _ = self.settle_text_failure(message, ('unknown', {'source': 'scorer_unavailable'}))
        self.assertEqual(row['failure_class'], 'unknown')
        self.assertFalse(store.exists())
        self.assertIs(settled['create_failure_attributed'], False)
        self.assertTrue(settled['next_action'].endswith(flow.HOST_ERROR_TEXT.format(error=message)))

    def refused_on_create(self, message, answer, refusal=None):
        """A launch whose create the host refuses at once (the synchronous path), with a failure no field names;
        `refusal` is the host's answer when given."""
        import provider_retry
        import usage_reading
        refusal = refusal or {'ok': False, 'sent': False, 'error': 'host_creation_failed', 'failure_class': 'unknown',
                              'provider_message': message}

        def host(request):
            if request['operation'] == 'create':
                return refusal
            return {'ok': True, 'agent': None, 'missing': False, 'creation': None}
        row = self.prepare()
        with patch.object(provider_retry, 'classify_scope', return_value=answer), \
                patch.object(usage_reading, 'usage_snapshot', return_value=self.usage):
            result = flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        return result, registry.inspect(row['dispatch_id'])

    def test_a_used_up_quota_refused_on_create_is_settled_then_latched(self):
        """Rule (dispatch_flow.settle_create): the synchronous create path settles a definitive refusal the classifier
        reads as a used-up quota, with the time taken on entry, and latches the windows the bundle draws after it."""
        import quota_exhaustion
        state = self.root / 'state'
        state.mkdir()
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts):
            result, row = self.refused_on_create("You've hit your usage limit.",
                                                 ('account', {'source': 'system_one', 'quota_exhausted': True}))
            drawn = registry.quota_latch(row['bundle'], self.accounts)
            latch = quota_exhaustion._read(quota_exhaustion.store_path())['accounts'].get(row['bundle']['account'])
        self.assertEqual((result['state'], row['state'], row['failure_class']), ('create_failed', 'create_failed', 'quota'))
        self.assertIsNotNone(drawn)
        self.assertEqual((latch or {}).get('windows'), sorted(drawn.windows) if drawn.windows else None)

    def test_a_quota_latch_that_cannot_be_written_never_stops_the_settlement(self):
        """Degrade (dispatch_flow.settle_create): a quota store that refuses the write loses the latch, not the
        settlement: the row is create_failed and the caller gets the ordinary answer of a refused create."""
        import quota_exhaustion
        state = self.root / 'state'
        state.mkdir()
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(quota_exhaustion, 'record', side_effect=PermissionError('store busy')):
            result, row = self.refused_on_create("You've hit your usage limit.",
                                                 ('account', {'source': 'system_one', 'quota_exhausted': True}))
        self.assertEqual((result['state'], result['error'], row['state'], row['failure_class']),
                         ('create_failed', 'host_creation_failed', 'create_failed', 'quota'))
        self.assertIs(result['create_failure_attributed'], True)

    def test_a_lone_surrogate_in_the_hosts_answer_still_settles(self):
        """Degrade (dispatch_registry.host_json): a host that cut a message inside a character sends a lone surrogate;
        the answer is read with it replaced, so the refusal settles and its text is stored."""
        raw = json.dumps({'ok': False, 'sent': False, 'error': 'host_creation_failed', 'failure_class': 'unknown',
                          'provider_message': 'refused here \ud83d'})

        def bridge(args, **kwargs):
            kwargs['stdout'].write(raw.encode('utf-8'))
            return SimpleNamespace(wait=lambda timeout: None)
        with patch.object(flow.subprocess, 'Popen', side_effect=bridge):
            refusal = flow.host_call({'operation': 'create'})
        result, row = self.refused_on_create(None, ('none', {'source': 'system_one'}), refusal)
        self.assertEqual((result['state'], row['state']), ('create_failed', 'create_failed'))
        self.assertEqual(row['failure_detail']['host_error'], 'refused here �')

    def test_a_flag_on_a_create_failure_has_the_consequence_it_has_on_a_failed_turn(self):
        """Rule (provider_retry.flagged, latch_quota): a flag counts only on an `account` answer, on a create failure as
        on a failed turn. A `model` answer with any flag latches nothing on the account; `account` with
        `quota_exhausted` latches the windows the bundle draws; `account` with `subscription_inactive` latches the plan."""
        import account_state
        import quota_exhaustion
        state = self.root / 'state'
        state.mkdir()
        with patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)}), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts):
            both = {'source': 'system_one', 'quota_exhausted': True, 'subscription_inactive': True}
            _, row, store, _ = self.settle_text_failure('Your plan is no longer active', ('model', both))
            account = row['bundle']['account']
            self.assertEqual(row['failure_class'], 'model_unavailable')
            self.assertEqual(account_state.latched(), {})
            self.assertIsNone(quota_exhaustion.ends(account))
            store.unlink()

            _, row, store, _ = self.settle_text_failure("You've hit your usage limit.",
                                                        ('account', {'source': 'system_one', 'quota_exhausted': True}))
            drawn = registry.quota_latch(row['bundle'], self.accounts)
            self.assertIsNotNone(drawn)
            latch = quota_exhaustion._read(quota_exhaustion.store_path())['accounts'][account]
            self.assertEqual(latch.get('windows'), sorted(drawn.windows) if drawn.windows else None)
            self.assertEqual(account_state.latched(), {})
            quota_exhaustion.clear(account)
            store.unlink(missing_ok=True)

            _, row, _, _ = self.settle_text_failure('Your plan is no longer active',
                                                    ('account', {'source': 'system_one', 'subscription_inactive': True}))
            self.assertIn(account, account_state.latched())
            self.assertIsNone(quota_exhaustion.ends(account))

    def test_a_request_never_admitted_fails_only_after_its_provider_deadline(self):
        for provider, seconds in (('claude-lab', registry.CREATE_DEADLINE),
                                  ('antigravity-resilient', registry.CREATE_DEADLINES['antigravity-resilient'])):
            with self.subTest(provider=provider):
                row = self.claimed(provider)
                launched = registry.parse(row['launched_at'])
                self.assertEqual(registry.create_deadline(row), launched + timedelta(seconds=seconds))
                self.assertGreater(seconds, registry.CREATE_SEND_WINDOW + flow.HOST_TIMEOUT)
                before = flow.reconcile(row['dispatch_id'], self.observe_only(None), now=launched + timedelta(seconds=seconds - 1))
                self.assertEqual(before[0]['state'], 'launching')
                self.assertTrue(before[0]['creating'])
                after = flow.reconcile(row['dispatch_id'], self.observe_only(None), now=launched + timedelta(seconds=seconds))
                self.assertEqual(after[0]['state'], 'create_failed')
                self.assertEqual(registry.inspect(row['dispatch_id'])['events'][-1]['reason'], 'host_never_admitted_create')
                registry.reservations()
                with registry.transaction() as connection:
                    connection.execute('DELETE FROM dispatches')

    def test_an_admitted_create_stays_open_past_its_deadline_because_the_host_cannot_cancel_it(self):
        row = self.claimed()
        late = registry.parse(row['launched_at']) + timedelta(seconds=registry.CREATE_DEADLINE + 5)
        observed = flow.reconcile(row['dispatch_id'], self.observe_only({'phase': 'accepted'}), now=late)
        self.assertEqual(observed[0]['state'], 'launching')
        self.assertIn('no cancel', observed[0]['next_action'])
        with self.assertRaisesRegex(ValueError, 'Observe terminal status'):
            registry.release(row['dispatch_id'], 'parent-a', 'give up')
        # The lease lapses, but the expired row still refuses a release that would free a worker about to appear.
        registry.reservations(now=late + timedelta(seconds=registry.RUN_LEASE))
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'expired')
        with self.assertRaisesRegex(ValueError, 'still creating'):
            registry.release(row['dispatch_id'], 'parent-a', 'give up')
        # When it does arrive, the same dispatch binds it.
        agent = self.snapshot(row, updatedAt=(late + timedelta(seconds=1)).isoformat())
        recovered = flow.reconcile(row['dispatch_id'], lambda _: {'ok': True, 'agent': agent}, now=late + timedelta(seconds=2))
        self.assertEqual(recovered[0]['state'], 'started')

    # What the bridge emits when the daemon answers {snapshot: null, error: 'Previously created agent no longer exists'}.
    REMOVED = {'phase': 'completed', 'outcome_unknown': False, 'agent_id': None, 'agent_created': True}

    def test_a_worker_removed_before_it_was_observed_ends_the_dispatch_and_frees_the_workspace(self):
        ws_dir = self.root / 'W'
        ws_dir.mkdir()
        task = dict(self.task, task_id='removed', expected_hours=0.001)
        launch = {'title': 'A task', 'initialPrompt': 'Only fixture work', 'cwd': str(ws_dir)}
        row = registry.prepare(self.issue(task)['decision_id'], task, launch, self.usage, accounts=self.accounts,
                               now=self.now, workspace=str(ws_dir))
        claimed = self.claim_row(row)
        self.assertTrue(registry.writers_at(str(ws_dir), now=self.now))
        # An expired lease that once saw the create in flight: the state the review found stuck.
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', claimed['dispatch_id'])
            stored.update(state='expired', creation={'phase': 'accepted', 'in_flight': True})
            registry.save(connection, stored)
        settled = flow.reconcile(claimed['dispatch_id'], self.observe_only(self.REMOVED), now=self.now)
        self.assertEqual(settled[0]['state'], 'canceled')
        self.assertIn('removed', settled[0]['next_action'])
        self.assertEqual(registry.writers_at(str(ws_dir), now=self.now), [])
        self.assertEqual(registry.release(claimed['dispatch_id'], 'parent-a', 'give up')['state'], 'canceled')

    def test_a_worker_that_failed_at_its_prompt_and_was_removed_is_not_reported_as_never_created(self):
        row = self.claimed()
        store = self.root / 'prompt-failed.json'
        creation = {'phase': 'failed', 'outcome_unknown': True, 'agent_id': row['dispatch_id'], 'agent_created': True, 'failure_class': 'unknown'}
        with patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)}):
            settled = flow.reconcile(row['dispatch_id'], self.observe_only(creation), now=self.now)
        self.assertEqual(settled[0]['state'], 'canceled')
        self.assertIn('part of the work', settled[0]['next_action'])
        self.assertNotIn('safe to roll', settled[0]['next_action'])
        self.assertFalse(store.exists())

    def test_a_failure_before_any_worker_existed_stays_create_failed(self):
        row = self.claimed()
        creation = {'phase': 'failed', 'outcome_unknown': True, 'agent_id': row['dispatch_id'], 'agent_created': False, 'failure_class': 'unknown'}
        settled = flow.reconcile(row['dispatch_id'], self.observe_only(creation), now=self.now)
        self.assertEqual(settled[0]['state'], 'create_failed')
        self.assertTrue(settled[0]['next_action'].startswith(flow.REQUEST_CREATE_FAILED_NEXT))
        self.assertIs(settled[0]['create_failure_attributed'], False)
        cand_row = self.claim_row(self.prepare(self.issue(dict(self.task, task_id='cand-fail', expected_hours=0.001)),
                                               dict(self.task, task_id='cand-fail', expected_hours=0.001)))
        cand_settled = flow.reconcile(cand_row['dispatch_id'],
                                      self.observe_only({'phase': 'failed', 'outcome_unknown': False, 'agent_created': False,
                                                         'failure_class': 'model_unavailable'}), now=self.now)
        self.assertEqual(cand_settled[0]['next_action'], flow.CREATE_FAILED_NEXT)
        with patch.dict(os.environ, {'AGENTCOMPASS_ROLL_FALLBACK': 'off'}):
            self.assertIn('safe to roll', flow.public(registry.inspect(cand_row['dispatch_id']))['next_action'])

    def test_roll_reports_a_removed_worker_as_over_not_as_an_unconfirmed_delivery(self):
        import roll
        row = self.prepare()

        def host(request):
            if request['operation'] == 'create':
                return {'ok': False, 'sent': True, 'error': 'host_timeout'}
            return {'ok': True, 'agent': None, 'creation': self.REMOVED}
        args = SimpleNamespace(title='fixture', workspace=None, wait=0)
        decision = {'decision_id': row['decision_id'], 'selected_bundle': self.bundle}
        with patch.object(flow, 'host_call', host), patch.object(registry, 'prepare', return_value=row):
            result, code = roll.paseo(args, {}, decision, self.task, 'fixture', 'parent-a', self.usage)
        self.assertEqual((roll.status_of(result, code), code), ('blocked', 2))
        self.assertIn('removed', result['next'])
        self.assertNotIn('continuation_argv', result['worker'])

    def test_a_resume_is_never_settled_from_the_create_record(self):
        row = self.claimed()
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored['operation'] = 'resume'
            registry.save(connection, stored)
        much_later = registry.parse(row['launched_at']) + timedelta(seconds=registry.CREATE_DEADLINE + 5)
        self.assertEqual(registry.resolve_creation(row['dispatch_id'], None, now=much_later), (registry.inspect(row['dispatch_id']), False))

    def cooldowns(self):
        store = self.root / 'cooldowns.json'
        return store, patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)})

    def test_an_unknown_or_request_invalid_create_refusal_ends_the_dispatch_but_cools_nothing_down(self):
        store, scope = self.cooldowns()
        with scope:
            for idx, creation in enumerate((
                {'phase': 'failed', 'outcome_unknown': True, 'failure_class': 'unknown'},
                {'phase': 'failed', 'outcome_unknown': False, 'failure_class': 'unknown'},
                {'phase': 'failed', 'outcome_unknown': False, 'failure_class': 'request_invalid'},
            )):
                task = dict(self.task, task_id=f'nocool-{idx}', expected_hours=0.001)
                row = self.claim_row(self.prepare(self.issue(task), task))
                settled = flow.settle_create(row, creation, self.now, None)
                self.assertEqual(settled['state'], 'create_failed')
        self.assertFalse(store.exists())

    def test_two_processes_settling_one_row_count_one_failure(self):
        store, scope = self.cooldowns()
        with scope:
            stale = self.claimed()  # Both read the row while it was still open.
            for _ in range(2):
                flow.settle_create(stale, {'phase': 'failed', 'outcome_unknown': False, 'failure_class': 'model_unavailable'}, self.now, None)
        entries = json.loads(store.read_text(encoding='utf-8'))['entries']
        self.assertEqual([entry['streak'] for entry in entries.values()], [1])

    def test_a_cooldown_that_cannot_be_written_stops_neither_the_settlement_nor_the_other_rows(self):
        rows = []
        for task_id in ('one', 'two'):
            task = dict(self.task, task_id=task_id, expected_hours=0.001)
            rows.append(self.claim_row(self.prepare(self.issue(task), task)))
        import launch_failures
        with patch.object(launch_failures, 'record', side_effect=PermissionError(5, 'denied')):
            settled = flow.reconcile(host=self.observe_only({'phase': 'failed', 'outcome_unknown': False, 'failure_class': 'model_unavailable'}), now=self.now)
        self.assertEqual({row['dispatch_id'] for row in settled}, {row['dispatch_id'] for row in rows})
        self.assertEqual({row['state'] for row in settled}, {'create_failed'})

    def test_a_cooldown_store_that_cannot_be_cleared_does_not_lose_the_observation(self):
        row = self.claimed()
        import launch_failures
        with patch.object(launch_failures, 'clear', side_effect=PermissionError(5, 'denied')):
            observed = registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now + timedelta(seconds=11))
        self.assertEqual(observed['state'], 'started')

    def test_a_quota_store_read_denied_for_a_moment_is_retried(self):
        import override_store
        import quota_exhaustion
        store = self.root / 'quota.json'
        store.write_text('{"accounts": {"seen": {}}}', encoding='utf-8')
        real, calls = Path.read_text, []

        def read_text(path, *args, **options):
            calls.append(path)
            if len(calls) < 3:
                raise PermissionError(5, 'denied')
            return real(path, *args, **options)
        with patch.object(Path, 'read_text', read_text), patch.object(override_store.time, 'sleep'):
            self.assertEqual(quota_exhaustion._read(store), {'accounts': {'seen': {}}})
        self.assertEqual(len(calls), 3)

    def test_a_store_replace_denied_for_a_moment_is_retried(self):
        import override_store
        store = self.root / 'store.json'
        real, calls = os.replace, []

        def replace(source, target):
            calls.append(source)
            if len(calls) < 3:
                raise PermissionError(5, 'denied')
            real(source, target)
        with patch.object(override_store.os, 'replace', replace), patch.object(override_store.time, 'sleep'):
            override_store.write(store, {'entries': {}})
        self.assertEqual(json.loads(store.read_text(encoding='utf-8')), {'entries': {}})
        self.assertEqual(len(calls), 3)

    def test_a_cooldown_reader_denied_sees_none_and_a_writer_denied_keeps_the_store(self):
        import launch_failures
        import override_store
        store = self.root / 'denied.json'
        launch_failures.record(self.bundle, 'model_unavailable', path=store)
        before = store.read_text(encoding='utf-8')
        with patch.object(Path, 'read_text', side_effect=PermissionError(5, 'denied')), patch.object(override_store.time, 'sleep'):
            self.assertEqual(launch_failures.active(path=store), {})
            with self.assertRaises(PermissionError):
                launch_failures.record(self.bundle, 'model_unavailable', path=store)
        self.assertEqual(store.read_text(encoding='utf-8'), before)

    def sent_create(self, pause, **prepare):
        """The create a launch sends when the process stalls for `pause` seconds right after the claim."""
        import account_fleet
        import scorer_client
        import usage_reading
        row = self.prepare() if not prepare else registry.prepare(self.issue()['decision_id'], self.task, self.launch, self.usage,
                                                                  accounts=self.accounts, now=self.now, **prepare)
        sent, offset = {}, [0]
        real_now, real_claim = registry.utcnow, registry.claim

        def claim(*args, **kwargs):
            claimed = real_claim(*args, **kwargs)
            offset[0] = pause
            return claimed

        def host(request):
            if request['operation'] == 'resume':
                return {'ok': False, 'sent': False, 'error': 'worker_not_found'}
            if request['operation'] == 'create':
                sent.update(request)
                return {'ok': False, 'sent': True, 'error': 'host_timeout'}
            return {'ok': True, 'agent': None, 'creation': None}
        with patch.object(registry, 'claim', claim), patch.object(registry, 'utcnow', lambda: real_now() + timedelta(seconds=offset[0])), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(usage_reading, 'usage_snapshot', return_value=self.usage):
            flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        launched = registry.parse(registry.inspect(row['dispatch_id'])['launched_at'])
        return sent, launched, real_now

    def test_a_stall_after_the_claim_cannot_move_the_send_window(self):
        sent, launched, _ = self.sent_create(300)
        self.assertEqual(registry.parse(sent['send_by']), launched + timedelta(seconds=registry.CREATE_SEND_WINDOW))
        self.assertLessEqual(registry.parse(sent['send_by']), registry.parse(sent['create_deadline']))

    def test_a_resume_falling_back_to_create_gets_a_fresh_window_capped_at_the_deadline(self):
        sent, launched, real_now = self.sent_create(30, resume_agent_id='agent-old', fallback_prompt='Only fixture work')
        self.assertLess(abs((registry.parse(sent['send_by']) - (real_now() + timedelta(seconds=30 + registry.CREATE_SEND_WINDOW))).total_seconds()), 10)
        self.assertLess(registry.parse(sent['send_by']), registry.parse(sent['create_deadline']))
        with registry.transaction() as connection:
            connection.execute('DELETE FROM dispatches')
        sent, launched, _ = self.sent_create(300, resume_agent_id='agent-old', fallback_prompt='Only fixture work')
        self.assertEqual(registry.parse(sent['send_by']), registry.parse(sent['create_deadline']))

    def test_the_create_carries_its_send_window_and_deadline(self):
        row = self.prepare()
        sent = {}

        def host(request):
            if request['operation'] == 'create':
                sent.update(request)
                return {'ok': False, 'sent': True, 'error': 'host_timeout'}
            return {'ok': True, 'agent': None, 'creation': None}
        flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)
        launched = registry.parse(registry.inspect(row['dispatch_id'])['launched_at'])
        self.assertEqual(registry.parse(sent['send_by']), launched + timedelta(seconds=registry.CREATE_SEND_WINDOW))
        self.assertEqual(registry.parse(sent['create_deadline']), launched + timedelta(seconds=registry.CREATE_DEADLINE))

    def test_inside_the_window_nothing_reads_as_a_failure(self):
        import roll
        from types import SimpleNamespace
        row = self.prepare()

        def host(request):
            if request['operation'] == 'create':
                return {'ok': False, 'sent': True, 'error': 'host_timeout'}
            return {'ok': True, 'agent': None, 'missing': False, 'creation': {'phase': 'accepted'},
                    'completion_notification': {'status': 'watching'}}
        args = SimpleNamespace(title='fixture', workspace=None, wait=0)
        decision = {'decision_id': row['decision_id'], 'selected_bundle': self.bundle}
        with patch.object(flow, 'host_call', host), patch.object(registry, 'prepare', return_value=row):
            result, code = roll.paseo(args, {}, decision, self.task, 'fixture', 'parent-a', self.usage)
        status = roll.status_of(result, code)
        self.assertEqual((status, code), ('pending', 0))
        worker = result['worker']
        self.assertEqual((worker['state'], worker['creating'], worker['creation_phase']), ('launching', True, 'accepted'))
        self.assertNotIn('observe_error', worker)
        self.assertNotIn('error', worker)
        compact = roll.compact(result, status, 'detail.json')
        self.assertIn('not a failure', compact['next_action'])
        self.assertIn('Do not roll again', compact['next_action'])
        self.assertNotIn('cause', compact)
        self.assertTrue(compact['next_argv'])

    def test_a_host_that_cannot_be_read_says_so_without_settling(self):
        row = self.claimed()
        late = registry.parse(row['launched_at']) + timedelta(hours=1)
        observed = flow.reconcile(row['dispatch_id'], lambda _: {'ok': False, 'error': 'host_timeout'}, now=late)
        self.assertEqual(observed[0]['error'], 'host_timeout')
        self.assertIsNone(registry.inspect(row['dispatch_id']).get('creation'))

    def test_release_settles_a_finished_create_first(self):
        row = self.claimed()
        args = SimpleNamespace(stage='dispatch', dispatch_action='release', dispatch_id=row['dispatch_id'],
                               parent_id='parent-a', basis='cancel')
        with patch.object(flow, 'host_call', self.observe_only({'phase': 'failed', 'failure_class': 'unknown'})):
            answer = flow.cli(args)
        self.assertEqual((answer['state'], answer['released']), ('create_failed', False))
        self.assertEqual(answer['note'], flow.OBSERVED_OVER.format(state='create_failed'))


class ReleaseTests(unittest.TestCase):
    """release only ends what is over, so a host it cannot read leaves an unsettled launch alone."""
    setUp, snapshot, issue, prepare = DispatchTests.setUp, DispatchTests.snapshot, DispatchTests.issue, DispatchTests.prepare
    claimed, claim_row = CreateLifecycleTests.claimed, CreateLifecycleTests.claim_row

    def release(self, row, host):
        args = SimpleNamespace(stage='dispatch', dispatch_action='release', dispatch_id=row['dispatch_id'],
                               parent_id='parent-a', basis='give up')
        with patch.object(flow, 'host_call', host):
            return flow.cli(args)

    def lapsed(self, **changes):
        row = self.claimed()
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored.update(state='expired', **changes)
            registry.save(connection, stored)
        return row

    def test_an_expired_launch_is_not_released_while_the_host_cannot_be_read(self):
        for changes in ({}, {'agent_id': 'live-worker'}):
            with self.subTest(changes=changes):
                row = self.lapsed(**changes)
                with self.assertRaisesRegex(ValueError, 'could not be read'):
                    self.release(row, lambda _: {'ok': False, 'error': 'host_timeout'})
                self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'expired')
                with registry.transaction() as connection:
                    connection.execute('DELETE FROM dispatches')

    def resumed(self, **stored_changes):
        row = registry.prepare(self.issue()['decision_id'], self.task, self.launch, self.usage, accounts=self.accounts,
                               now=self.now, resume_agent_id='old-worker', fallback_prompt='Only fixture work')
        row = self.claim_row(row)
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored.update(stored_changes)
            registry.save(connection, stored)
        return stored

    def previous_turn(self, row, **changes):
        # The worker as a00ecb3a and 742b43c9 saw it: idle since long before this launch.
        return self.snapshot(row, status='idle', id='old-worker', attentionReason='finished',
                             lastUserMessageAt=(self.now - timedelta(days=2)).isoformat(), **changes)

    def never_bound(self, row):
        labels = dict(row['request']['labels'], **{'router.dispatch_id': 'dispatch-before', 'router.task_id': 'task-before'})
        return self.previous_turn(row, labels=labels, updatedAt=(self.now - timedelta(days=2)).isoformat())

    def test_a_resume_that_never_bound_can_be_released_once_its_lease_has_lapsed(self):
        row = self.resumed(lease_until=registry.stamp(self.now - timedelta(seconds=1)))
        released = self.release(row, lambda _: {'ok': True, 'agent': self.never_bound(row)})
        self.assertEqual(released['state'], 'canceled')
        self.assertFalse(registry.unresolved(registry.inspect(row['dispatch_id']), registry.utcnow()))

    def test_a_resume_that_never_bound_says_so_while_its_lease_runs(self):
        row = self.resumed()
        with self.assertRaises(ValueError) as refused:
            self.release(row, lambda _: {'ok': True, 'agent': self.never_bound(row)})
        self.assertIn("does not carry this dispatch's labels", str(refused.exception))
        self.assertNotIn('could not be read', str(refused.exception))
        self.assertIn(row['lease_until'], str(refused.exception))
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'launching')

    def test_a_resume_that_never_bound_is_still_refused_while_the_host_cannot_be_read(self):
        row = self.resumed(lease_until=registry.stamp(self.now - timedelta(seconds=1)))
        with self.assertRaisesRegex(ValueError, 'could not be read'):
            self.release(row, lambda _: {'ok': False, 'error': 'host_timeout'})
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'expired')

    def test_a_bound_resume_whose_turn_never_landed_keeps_no_lease_and_can_be_released(self):
        row = self.resumed()
        idle = self.previous_turn(row)
        watched = registry.observe(row['dispatch_id'], idle, now=self.now + timedelta(minutes=5))
        self.assertEqual((watched['state'], watched['lease_until']), ('launched', row['lease_until']))
        lapsed = registry.observe(row['dispatch_id'], idle, now=self.now + timedelta(minutes=11))
        self.assertEqual(lapsed['state'], 'expired')
        self.assertEqual(registry.observe(row['dispatch_id'], idle, now=self.now + timedelta(minutes=12))['state'], 'expired')
        self.assertEqual(self.release(row, lambda _: {'ok': True, 'agent': idle})['state'], 'canceled')

    def test_a_turn_that_lands_after_the_lease_brings_the_dispatch_back(self):
        landed = (self.now + timedelta(minutes=12)).isoformat()
        for changes, state in (({'status': 'running'}, 'started'),
                               ({'lastUserMessageAt': landed, 'status': 'initializing', 'attentionReason': None}, 'launched')):
            with self.subTest(state=state):
                row = self.resumed(task_id=state)
                registry.observe(row['dispatch_id'], self.previous_turn(row), now=self.now + timedelta(minutes=11))
                back = registry.observe(row['dispatch_id'], {**self.previous_turn(row), **changes},
                                        now=self.now + timedelta(minutes=12))
                self.assertEqual(back['state'], state)
                self.assertGreater(registry.parse(back['lease_until']), self.now + timedelta(minutes=12))
                with self.assertRaisesRegex(ValueError, 'Observe terminal status'):
                    registry.release(row['dispatch_id'], 'parent-a', 'give up', now=self.now + timedelta(minutes=12))
                with registry.transaction() as connection:
                    connection.execute('DELETE FROM dispatches')

    def watcher_marker(self, row):
        state = self.root / 'watcher-state'
        patcher = patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        notifications = state / 'paseo-notifications'
        notifications.mkdir(parents=True)
        (notifications / f"{row['dispatch_id']}.json").write_text('{}', encoding='utf-8')
        return notifications / f"{row['dispatch_id']}.json.creation-failed"

    def test_release_stops_the_dispatchs_watcher(self):
        row = self.resumed(lease_until=registry.stamp(self.now - timedelta(seconds=1)))
        marker = self.watcher_marker(row)
        self.release(row, lambda _: {'ok': True, 'agent': self.never_bound(row)})
        self.assertTrue(marker.exists())

    def test_release_of_what_was_already_over_leaves_its_watcher_to_finish(self):
        # A finished worker's notice may still be on its way.
        row = self.resumed()
        marker = self.watcher_marker(row)
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored['state'] = 'completed'
            registry.save(connection, stored)
        self.assertEqual(self.release(row, lambda _: {'ok': True, 'agent': self.never_bound(row)})['state'], 'completed')
        self.assertFalse(marker.exists())

    def test_release_with_no_watcher_leaves_nothing_behind(self):
        row = self.prepare()
        marker = self.watcher_marker(row)
        (marker.parent / f"{row['dispatch_id']}.json").unlink()
        self.assertEqual(self.release(row, lambda _: self.fail('nothing was sent'))['state'], 'canceled')
        self.assertFalse(marker.exists())

    def test_a_marker_that_cannot_be_written_does_not_undo_the_release(self):
        row = self.resumed(lease_until=registry.stamp(self.now - timedelta(seconds=1)))
        marker = self.watcher_marker(row)
        with patch.object(Path, 'write_text', side_effect=PermissionError(5, 'denied')):
            self.assertEqual(self.release(row, lambda _: {'ok': True, 'agent': self.never_bound(row)})['state'], 'canceled')
        self.assertFalse(marker.exists())

    def test_the_same_release_goes_through_once_the_host_says_it_is_over(self):
        row = self.lapsed(agent_id='gone-worker')
        released = self.release(row, lambda _: {'ok': True, 'agent': None, 'missing': True})
        self.assertEqual(released['state'], 'canceled')

    def test_a_dispatch_never_sent_needs_no_host_to_be_released(self):
        row = self.prepare()

        def host(_):
            self.fail('nothing was sent, so there is nothing to observe')
        self.assertEqual(self.release(row, host)['state'], 'canceled')


class WatchLimitTests(unittest.TestCase):
    """--watch-seconds against the real host_call: a real process that never answers, whose child keeps stdout open."""
    setUp, snapshot, issue, prepare = DispatchTests.setUp, DispatchTests.snapshot, DispatchTests.issue, DispatchTests.prepare
    claimed, claim_row = CreateLifecycleTests.claimed, CreateLifecycleTests.claim_row

    @pytest.mark.slow
    def test_watch_seconds_is_a_hard_limit_on_a_hung_bridge(self):
        bridge = self.root / 'hung_bridge.mjs'
        bridge.write_text("import {spawn} from 'node:child_process';\n"
                          "spawn(process.execPath, ['-e', 'setTimeout(() => {}, 40000)'], {stdio: 'inherit', detached: true}).unref();\n"
                          "setTimeout(() => {}, 60000);\n", encoding='utf-8')
        row = self.claimed()
        with patch.dict(os.environ, {'ROUTER_PASEO_BRIDGE': str(bridge)}):
            started = time.monotonic()
            result = flow.launch(row['dispatch_id'], 'parent-a', watch_seconds=2, poll_seconds=1)
            elapsed = time.monotonic() - started
            self.assertEqual(result['state'], 'launching')
            self.assertEqual(result['observe_error'], 'host_timeout')
            self.assertTrue(result['continuation_argv'])
            self.assertLess(elapsed, 3.5)
            started = time.monotonic()
            flow.launch(row['dispatch_id'], 'parent-a', watch_seconds=0, poll_seconds=1)
            self.assertLess(time.monotonic() - started, flow.OBSERVE_FLOOR + 1.5)

    def test_each_observation_is_cut_at_what_is_left_of_the_watch(self):
        row = self.claimed()
        timeouts = []

        def host(request):
            timeouts.append(request['timeout_seconds'])
            return {'ok': False, 'error': 'host_timeout'}
        with patch.object(flow, 'OBSERVE_FLOOR', 0.1):
            flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=2, poll_seconds=1)
        self.assertGreater(len(timeouts), 1)
        self.assertLessEqual(timeouts[0], 2)
        self.assertEqual(timeouts, sorted(timeouts, reverse=True))

    def run_on_a_clock(self, watch, poll, observation):
        """launch on a virtual clock against a host that takes `observation` seconds, up to the timeout it is given."""
        row = self.claimed()
        clock = [0.0]
        timeouts = []

        def host(request):
            timeouts.append(request['timeout_seconds'])
            clock[0] += min(observation, request['timeout_seconds'])
            return {'ok': False, 'error': 'host_timeout'}
        fake = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        with patch.object(flow, 'time', fake):
            flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=watch, poll_seconds=poll)
        with registry.transaction() as connection:
            connection.execute('DELETE FROM dispatches')
        return clock[0], timeouts

    def test_no_watch_overruns_whatever_its_observations_cost(self):
        for watch, poll in ((10, 5), (10, 1), (7, 5), (30, 5), (1, 1), (120, 5)):
            for observation in (0.2, 1, 3, 4.6, 5.5, 9, 60):
                with self.subTest(watch=watch, poll=poll, observation=observation):
                    elapsed, _ = self.run_on_a_clock(watch, poll, observation)
                    self.assertLessEqual(elapsed, watch + 0.001)

    def test_only_a_first_observation_can_exceed_a_short_watch(self):
        elapsed, timeouts = self.run_on_a_clock(0, 1, 60)
        self.assertEqual((elapsed, timeouts), (flow.OBSERVE_FLOOR, [flow.OBSERVE_FLOOR]))

    def test_a_clock_crossing_the_floor_between_reads_cannot_make_a_negative_sleep(self):
        row = self.claimed()
        clock = [0.0]

        def monotonic():
            clock[0] += 0.01
            return clock[0]

        def sleep(seconds):
            if seconds < 0:
                raise ValueError('sleep length must be non-negative')
            clock[0] += seconds

        def host(_):
            if clock[0] < 4:  # The next read leaves the floor plus 5 ms, and a read after it less than the floor.
                clock[0] = 10.01 - flow.OBSERVE_FLOOR - 0.015
            return {'ok': False, 'error': 'host_timeout'}
        with patch.object(flow, 'time', SimpleNamespace(monotonic=monotonic, sleep=sleep)):
            self.assertEqual(flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=10, poll_seconds=5)['state'], 'launching')

    def test_a_sleep_leaves_room_for_the_next_observation(self):
        _, timeouts = self.run_on_a_clock(10, 5, 4.6)
        self.assertEqual([round(t, 1) for t in timeouts], [10, 5])

    def test_an_expired_launch_that_recovers_is_observed_once_on_a_zero_watch(self):
        row = self.claimed()
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored['state'] = 'expired'
            registry.save(connection, stored)
        observations = []

        def host(request):
            observations.append(request['operation'])
            return {'ok': True, 'agent': self.snapshot(row, updatedAt=registry.stamp(registry.utcnow()))}
        self.assertEqual(flow.launch(row['dispatch_id'], 'parent-a', host, watch_seconds=0)['state'], 'started')
        self.assertEqual(observations, ['observe'])

    def test_a_killed_bridge_is_reaped(self):
        calls = []

        class Hung:
            def __init__(self, *args, **kwargs):
                pass

            def wait(self, timeout=None):
                calls.append(('wait', timeout))
                if timeout is not None:
                    raise flow.subprocess.TimeoutExpired('node', timeout)

            def kill(self):
                calls.append(('kill', None))
        with patch.object(flow.subprocess, 'Popen', Hung):
            result = flow.host_call({'operation': 'observe', 'timeout_seconds': 1})
        self.assertEqual(result['error'], 'host_timeout')
        self.assertEqual(calls, [('wait', 1), ('kill', None), ('wait', None)])


class WorkspaceWriterTests(unittest.TestCase):
    """One writer per canonical workspace directory, decided from recorded dispatches, the host's running agents and the classifier field."""
    setUp, snapshot, issue = DispatchTests.setUp, DispatchTests.snapshot, DispatchTests.issue

    def ws_dir(self, name='W'):
        target = self.root / name
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    def prepare_in(self, workspace=None, task_id='writer', **options):
        ws = workspace if workspace is not None else self.ws_dir('W')
        task = dict(self.task, task_id=task_id, expected_hours=0.001)
        launch = {'title': 'A task', 'initialPrompt': 'Only fixture work', 'cwd': ws}
        return registry.prepare(self.issue(task)['decision_id'], task, launch, self.usage,
                                accounts=self.accounts, now=self.now, workspace=ws, **options)

    def test_expired_native_writers_recheck_the_workspace_including_the_same_batch(self):
        ws = self.ws_dir()

        def handover(name, at):
            row = registry.record_host_claim('native', {'decision_id': name}, dict(self.task, task_id=name),
                                             self.bundle, workspace=ws, native_handover=True, native_tool='spawn_agent',
                                             launch_fields={'model': 'fixture'}, now=at)
            return ([row['dispatch_id']], name)

        lapse = timedelta(seconds=registry.PREPARE_LEASE + 1)
        a = handover('a', self.now - 2 * lapse)
        b = handover('b', self.now - lapse)
        self.assertIsNone(registry.claim_native_handovers([a, b], now=self.now))
        self.assertEqual(registry.writers_at(ws, now=self.now), [])
        claimed = registry.claim_native_handovers([b], now=self.now)
        self.assertIsNotNone(claimed)
        self.assertEqual(registry.claim_native_handovers([b], now=self.now), claimed)
        self.assertIsNone(registry.claim_native_handovers([a], now=self.now))
        self.assertEqual([r['dispatch_id'] for r in registry.writers_at(ws, now=self.now)], b[0])

    def test_each_open_state_of_a_writer_holds_the_workspace_and_terminal_ones_do_not(self):
        first = self.prepare_in()
        for state in ('prepared', 'launching', 'launched', 'started'):
            with self.subTest(state=state):
                with registry.transaction() as connection:
                    row = registry.get(connection, 'dispatches', first['dispatch_id'])
                    row['state'] = state
                    registry.save(connection, row)
                with self.assertRaises(registry.WorkspaceBusy) as caught:
                    self.prepare_in(task_id='second')
                self.assertEqual(caught.exception.holders[0]['dispatch_id'], first['dispatch_id'])
        for state in ('completed', 'failed', 'create_failed', 'canceled'):
            with self.subTest(state=state):
                with registry.transaction() as connection:
                    row = registry.get(connection, 'dispatches', first['dispatch_id'])
                    row['state'] = state
                    registry.save(connection, row)
                other = self.prepare_in(task_id='third-' + state)
                with registry.transaction() as connection:
                    connection.execute('DELETE FROM dispatches WHERE id=?', (other['dispatch_id'],))

    def test_other_workspaces_and_no_workspace_are_unaffected(self):
        self.prepare_in()
        self.assertEqual(self.prepare_in(self.ws_dir('other'), task_id='elsewhere')['state'], 'prepared')

    def test_read_only_coexists_both_ways(self):
        ws = self.ws_dir('W')
        reader = self.prepare_in(ws, task_id='reader', access='read_only')
        writer = self.prepare_in(ws, task_id='writer')
        self.assertEqual(self.prepare_in(ws, task_id='reader-2', access='read_only')['state'], 'prepared')
        self.assertEqual(registry.writers_at(ws, now=self.now)[0]['dispatch_id'], writer['dispatch_id'])
        self.assertEqual(reader['access'], 'read_only')

    def test_a_row_recorded_before_access_existed_counts_as_a_writer(self):
        row = self.prepare_in()
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            del stored['access']
            registry.save(connection, stored)
        with self.assertRaises(registry.WorkspaceBusy):
            self.prepare_in(task_id='second')

    def test_access_is_the_flag_then_classifier_access_then_read_only_review_then_write_and_never_the_text(self):
        import roll
        cases = (
            (None, None, 'write'), (None, False, 'write'), (None, 'true', 'write'), (None, 1, 'write'),
            (None, True, 'read_only'), ('write', True, 'write'), ('read-only', False, 'read_only'), ('read-only', None, 'read_only'),
            (None, {'access': 'read-only'}, 'read_only'), (None, {'access': 'write'}, 'write'),
            (None, {'access': 'write', 'read_only_review': True}, 'write'),
            ('write', {'access': 'read-only'}, 'write'), ('read-only', {'access': 'write'}, 'read_only'),
        )
        for flag, field, expected in cases:
            with self.subTest(flag=flag, field=field):
                # A title and brief full of review words change nothing.
                args = SimpleNamespace(access=flag, title='Read-only independent code review 只读审查', brief=None)
                self.assertEqual(roll.task_access(args, field), expected)

    def holders(self, agents, parent='parent-a'):
        return flow.workspace_holders(self.ws_dir('W'), parent, host=lambda _: {'ok': True, 'agents': agents, 'placeable': True})

    def test_a_running_router_agent_holds_the_workspace_even_after_its_dispatch_completed(self):
        row = self.prepare_in()
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored['state'] = 'completed'
            registry.save(connection, stored)
        holders, error, _ = self.holders([{'id': 'a1', 'status': 'running', 'dispatch_id': row['dispatch_id']}])
        self.assertIsNone(error)
        self.assertEqual([(h['agent_id'], h['agent_status']) for h in holders], [('a1', 'running')])

    def test_running_read_only_agents_and_the_caller_itself_do_not_hold_it(self):
        reader = self.prepare_in(task_id='reader', access='read_only')
        holders, _, _ = self.holders([{'id': 'a1', 'status': 'running', 'dispatch_id': reader['dispatch_id']},
                                   {'id': 'parent-a', 'status': 'running', 'dispatch_id': 'unknown-dispatch'}])
        self.assertEqual(holders, [])
        holders, _, _ = self.holders([{'id': 'a2', 'status': 'running', 'dispatch_id': 'unknown-dispatch'}])
        self.assertEqual(holders[0]['agent_id'], 'a2')

    def started_as(self, agent, task_id):
        row = self.prepare_in(task_id=task_id)
        with registry.transaction() as connection:
            stored = registry.get(connection, 'dispatches', row['dispatch_id'])
            stored.update(state='started', launched_at=registry.stamp(self.now), agent_id=agent,
                          lease_until=registry.stamp(self.now + timedelta(seconds=600)))
            registry.save(connection, stored)
        return row

    def test_the_callers_own_dispatch_does_not_hold_its_workspace_for_it(self):
        own = self.started_as('parent-a', 'coordinator')
        running = [{'id': 'parent-a', 'status': 'running', 'dispatch_id': own['dispatch_id']}]
        self.assertEqual(flow.workspace_holders(self.ws_dir('W'), 'parent-a', host=lambda _: {'ok': True, 'agents': running}), ([], None, None))
        self.assertEqual(self.prepare_in(task_id='next')['state'], 'prepared')

    def test_anothers_dispatch_still_holds_it_and_so_do_the_callers_own_workers(self):
        ws = self.ws_dir('W')
        self.started_as('parent-a', 'coordinator')
        other = self.started_as('someone-else', 'other')
        holders, _, _ = flow.workspace_holders(ws, 'parent-a', host=lambda _: {'ok': True, 'agents': []})
        self.assertEqual([h['dispatch_id'] for h in holders], [other['dispatch_id']])
        with self.assertRaises(registry.WorkspaceBusy) as caught:
            self.prepare_in(ws, task_id='next')
        self.assertEqual([h['dispatch_id'] for h in caught.exception.holders], [other['dispatch_id']])
        # As seen by the other agent, the coordinator is the one in its way.
        self.assertEqual(len(registry.writers_at(ws, caller='someone-else', now=self.now)), 1)

    def test_an_unreadable_host_leaves_recorded_writers_in_force(self):
        row = self.prepare_in()
        holders, error, _ = flow.workspace_holders(self.ws_dir('W'), 'parent-a', host=lambda _: {'ok': False, 'error': 'host_timeout'})
        self.assertEqual(error, 'host_timeout')
        self.assertEqual(holders[0]['dispatch_id'], row['dispatch_id'])

    def test_concurrent_prepare_lets_exactly_one_writer_in(self):
        ws = self.ws_dir('W')
        decisions = []
        for index in range(2):
            task = dict(self.task, task_id=f'racer-{index}', expected_hours=0.001)
            decisions.append((self.issue(task)['decision_id'], task))
        launch = {'title': 'A task', 'initialPrompt': 'Only fixture work', 'cwd': ws}
        with ThreadPoolExecutor(2) as pool:
            def attempt(item):
                try:
                    return registry.prepare(item[0], item[1], dict(launch), self.usage,
                                            accounts=self.accounts, now=self.now, workspace=ws)['state']
                except registry.WorkspaceBusy:
                    return 'busy'
            self.assertEqual(sorted(pool.map(attempt, decisions)), ['busy', 'prepared'])

    def cli_claim(self, workspace, task_id, *, worker=None):
        """A launched `cli` writer claim on `workspace`, naming `worker`'s process as roll.settle_claim does."""
        claim = registry.record_host_claim('cli', {'decision_id': 'decision-' + task_id},
                                           dict(self.task, task_id=task_id), {'bundle_id': 'fixture'},
                                           workspace=workspace, now=self.now)
        process = {'pid': worker.pid, 'started': registry.process_started(worker.pid)} if worker else None
        return registry.host_claim_launched(claim['dispatch_id'], process=process, now=self.now)

    def cli_worker(self, source='import time; time.sleep(120)', **options):
        """A real child process standing in for a CLI worker; it is ended here whatever the test did with it."""
        worker = subprocess.Popen([sys.executable, '-I', '-c', source], **options)

        def end():
            worker.kill()
            worker.wait()
        self.addCleanup(end)
        return worker

    def test_a_cli_claim_ends_completed_and_frees_the_workspace_when_its_process_has_exited(self):
        # Rule: a CLI worker's claim is decided by its process, so its exit releases the workspace inside the lease.
        ws, worker = self.ws_dir('W'), self.cli_worker()
        claim = self.cli_claim(ws, 'cli-writer', worker=worker)
        self.assertEqual(claim['worker_process']['pid'], worker.pid)
        worker.kill()
        worker.wait()
        soon = self.now + timedelta(seconds=1)
        self.assertEqual(registry.writers_at(ws, now=soon), [])
        settled = registry.inspect(claim['dispatch_id'])
        self.assertEqual((settled['state'], settled['events'][-1].get('reason')), ('completed', 'cli_process_exited'))
        self.assertEqual(self.cli_claim(ws, 'next-writer')['state'], 'launched')

    def test_a_cli_worker_that_ended_before_its_start_time_was_read_ends_its_claim_at_once(self):
        # Rule: an ended process has no start time to read back, so its starter's own word that it ended settles the
        # claim; without it the workspace would stay held for the whole lease.
        ws, worker = self.ws_dir('W'), self.cli_worker('raise SystemExit(2)')
        worker.wait()
        claim = registry.record_host_claim('cli', {'decision_id': 'decision-fast'}, dict(self.task, task_id='fast'),
                                           {'bundle_id': 'fixture'}, workspace=ws, now=self.now)
        started = registry.process_started(worker.pid)
        self.assertIsNone(started)
        settled = registry.host_claim_launched(claim['dispatch_id'], now=self.now,
                                               process={'pid': worker.pid, 'started': started, 'exited': True})
        self.assertEqual((settled['state'], settled['events'][-1].get('reason')), ('completed', 'cli_process_exited'))
        self.assertEqual(registry.writers_at(ws, now=self.now + timedelta(seconds=1)), [])

    def test_cli_reply_and_usage_error_are_not_provider_evidence(self):
        run = Path(self.ws_dir('run'))
        (run / 'exit.json').write_bytes(b'{"code":2}')
        (run / 'output.txt').write_bytes(b'API Error: 403 SYNTHETIC_BODY')
        for diagnostic in (b'', b'usage: unknown option SYNTHETIC_INPUT'):
            (run / 'stderr.txt').write_bytes(diagnostic)
            row = {'dispatch_mode': 'cli', 'cli_run': str(run)}
            registry.end_cli_worker(row, self.now)
            self.assertNotIn('cli_failure', row)
            self.assertNotIn('provider_failure_record', row.get('side_effects_due', []))
            self.assertNotIn('SYNTHETIC', str(row))
            self.assertEqual(flow.public(row)['exit_code'], 2)

    def test_cli_provider_diagnostic_only_records_the_api_status(self):
        # A provider diagnostic on stderr is evidence; its free text and the reply are not.
        import provider_retry
        ws, run = self.ws_dir('W'), Path(self.ws_dir('run'))
        child = [sys.executable, '-I', '-c', "import sys; print('API Error: 403 payment is past due', file=sys.stderr); sys.exit(1)"]
        with open(run / 'stderr.txt', 'wb') as err:
            worker = subprocess.Popen(
                [sys.executable, '-I', str(Path(registry.__file__).with_name('cli_worker_exit.py')),
                 str(run / 'exit.json'), *child], stderr=err)
            worker.wait()
        claim = registry.record_host_claim('cli', {'decision_id': 'decision-denied'}, dict(self.task, task_id='denied'),
                                           {'bundle_id': 'fixture', 'account': 'acct', 'model': 'm'},
                                           workspace=ws, now=self.now)
        with patch.object(provider_retry, 'record') as record:
            settled = registry.host_claim_launched(claim['dispatch_id'], now=self.now,
                                                   process={'pid': worker.pid, 'started': None, 'exited': True,
                                                            'run': str(run)})
            registry.reservations(now=self.now + timedelta(seconds=1))
        self.assertEqual((settled['state'], settled['events'][-1].get('reason')), ('failed', 'cli_process_failed'))
        failure = record.call_args.args[1]
        self.assertEqual(failure['failure_code'], provider_retry.TURN_FAILED_CODE)
        self.assertEqual(failure['provider_message'], 'API Error: 403')
        self.assertNotIn('payment is past due', str(settled))

    @unittest.skipUnless(os.name == 'nt', 'Windows CLI process tree')
    def test_cli_job_refusal_is_a_recorded_launch_failure_not_an_unowned_worker(self):
        import cli_worker_exit
        import host_job
        target = Path(self.ws_dir('run')) / 'exit.json'
        with patch.object(sys, 'path', sys.path.copy()), patch.object(host_job, 'bind_cli_tree', side_effect=OSError), \
                patch.object(subprocess, 'Popen', side_effect=AssertionError('unowned launch')):
            self.assertEqual(cli_worker_exit.main([target, 'fixture']), 127)
        self.assertEqual(json.loads(target.read_text()), {'code': 127})

    @unittest.skipUnless(os.name == 'nt', 'Windows CLI process tree')
    def test_cancel_before_worker_json_ends_the_cli_tree_and_releases_the_claim(self):
        # Stop only the wrapper, as if the caller's tree snapshot missed the new child. Hold publication
        # until a real grandchild exists: neither process may outlive the wrapper even without worker.json.
        ws, run = self.ws_dir('W'), Path(self.ws_dir('run'))
        gate = '''
import sys, time
sys.path.insert(0, sys.argv[1])
import cli_worker_exit
cli_worker_exit.write = lambda *args: time.sleep(60)
sys.exit(cli_worker_exit.main(sys.argv[2:]))
'''
        leaf = '''
from pathlib import Path
import time
for _ in range(1200):
    if Path('end').exists(): break
    time.sleep(0.05)
'''
        cli = '''
from pathlib import Path
import json, os, subprocess, sys
child = subprocess.Popen([sys.executable, '-I', '-c', sys.argv[1]])
Path('tmp').write_text(json.dumps([os.getpid(), child.pid]))
Path('tmp').rename('tree')
child.wait()
'''
        wrapper = subprocess.Popen([sys.executable, '-I', '-c', gate, str(Path(registry.__file__).parent),
                                    str(run / 'exit.json'), sys.executable, '-I', '-c', cli, leaf], cwd=run)
        try:
            claim = registry.record_host_claim('cli', {'decision_id': 'decision-cancel'}, dict(self.task, task_id='cancel'),
                                               {'bundle_id': 'fixture'}, workspace=ws, now=self.now)
            claim = registry.host_claim_launched(claim['dispatch_id'], now=self.now, process={
                'pid': wrapper.pid, 'started': registry.process_started(wrapper.pid), 'run': str(run)})
            deadline = time.monotonic() + 30
            while not (run / 'tree').exists() and wrapper.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            children = json.loads((run / 'tree').read_text())
            self.assertTrue(all(registry.process_started(pid) for pid in children))
            self.assertFalse((run / 'worker.json').exists())
            self.assertIs(registry.cli_worker_runs(claim), True)
            wrapper.kill()
            wrapper.wait(timeout=10)
            for pid in children:
                self.assertTrue(wait_for_exit(pid, 5), f'escaped CLI process {pid}')
            self.assertIs(registry.cli_worker_runs(claim), False)
            self.assertEqual(registry.writers_at(ws, now=self.now), [])
        finally:
            (run / 'end').touch()
            wrapper.kill()
            wrapper.wait(timeout=10)
            if (run / 'tree').exists():
                for pid in json.loads((run / 'tree').read_text()):
                    self.assertTrue(wait_for_exit(pid, 10))

    def test_a_cli_worker_whose_wrapper_was_stopped_alone_holds_its_claim_until_it_ends(self):
        # A worker named by a stopped wrapper (including an older install's) still holds its workspace.
        ws, run = self.ws_dir('W'), Path(self.ws_dir('run'))
        wrapper, child = self.cli_worker(), self.cli_worker()
        (run / 'worker.json').write_text(json.dumps({'pid': child.pid, 'started': registry.process_started(child.pid)}),
                                         encoding='utf-8')
        claim = registry.record_host_claim('cli', {'decision_id': 'decision-orphan'}, dict(self.task, task_id='orphan'),
                                           {'bundle_id': 'fixture'}, workspace=ws, now=self.now)
        claim = registry.host_claim_launched(claim['dispatch_id'], now=self.now, process={
            'pid': wrapper.pid, 'started': registry.process_started(wrapper.pid), 'run': str(run)})
        wrapper.kill()
        wrapper.wait()
        soon = self.now + timedelta(seconds=1)
        self.assertEqual(len(registry.writers_at(ws, now=soon)), 1)
        child.kill()
        child.wait(timeout=10)
        self.assertEqual(registry.writers_at(ws, now=soon), [])
        self.assertEqual(registry.inspect(claim['dispatch_id'])['state'], 'completed')

    def test_a_cli_claim_holds_the_workspace_past_its_lease_while_its_process_runs(self):
        # Rule: a running CLI worker keeps its claim when the lease lapses (renewed, never past hard_until).
        ws, worker = self.ws_dir('W'), self.cli_worker()
        claim = self.cli_claim(ws, 'cli-writer', worker=worker)
        late = self.now + timedelta(seconds=registry.RUN_LEASE + 1)
        self.assertEqual([h['dispatch_id'] for h in registry.writers_at(ws, now=late)], [claim['dispatch_id']])
        held = registry.inspect(claim['dispatch_id'])
        self.assertEqual(held['state'], 'launched')
        self.assertGreater(registry.parse(held['lease_until']), late)
        self.assertLessEqual(registry.parse(held['lease_until']), registry.parse(held['hard_until']))
        with self.assertRaises(registry.WorkspaceBusy):
            self.cli_claim(ws, 'second-writer')

    def test_a_cli_claim_naming_no_process_still_ends_with_its_lease(self):
        # Degrade: with no process fact the lease decides, as before the claim named one.
        ws = self.ws_dir('W')
        claim = self.cli_claim(ws, 'cli-writer')
        self.assertNotIn('worker_process', claim)
        inside = self.now + timedelta(seconds=registry.RUN_LEASE - 1)
        self.assertEqual([h['dispatch_id'] for h in registry.writers_at(ws, now=inside)], [claim['dispatch_id']])
        late = self.now + timedelta(seconds=registry.RUN_LEASE + 1)
        self.assertEqual(registry.writers_at(ws, now=late), [])
        lapsed = registry.inspect(claim['dispatch_id'])
        self.assertEqual((lapsed['state'], lapsed['events'][-1].get('reason')),
                         ('expired', 'lease_elapsed_without_fresh_host_observation'))

    def test_a_cli_claim_whose_process_cannot_be_read_follows_its_lease_and_is_never_read_as_exited(self):
        # Degrade: no answer about the process (a query that fails, a process this user may not open) is not an exit.
        ws, worker = self.ws_dir('W'), self.cli_worker()
        claim = self.cli_claim(ws, 'cli-writer', worker=worker)
        if os.name == 'nt':
            import ctypes
            if not ctypes.windll.shell32.IsUserAnAdmin():   # the System process: access denied, not "no such process"
                self.assertIsNone(registry.process_runs(4, claim['worker_process']['started']))
        with patch.object(registry, 'process_runs', side_effect=OSError('query failed')):
            inside = self.now + timedelta(seconds=registry.RUN_LEASE - 1)
            self.assertEqual([h['dispatch_id'] for h in registry.writers_at(ws, now=inside)], [claim['dispatch_id']])
            self.assertEqual(registry.inspect(claim['dispatch_id'])['state'], 'launched')
            late = self.now + timedelta(seconds=registry.RUN_LEASE + 1)
            self.assertEqual(registry.writers_at(ws, now=late), [])
        lapsed = registry.inspect(claim['dispatch_id'])
        self.assertEqual((lapsed['state'], lapsed['events'][-1].get('reason')),
                         ('expired', 'lease_elapsed_without_fresh_host_observation'))

    def test_a_cli_worker_that_exited_with_code_259_is_read_as_exited(self):
        # Rule: an ended process is told by its handle, not by its exit code; 259 is Windows' STILL_ACTIVE.
        ws = self.ws_dir('W')
        worker = self.cli_worker('import sys; sys.stdin.read(); sys.exit(259)', stdin=subprocess.PIPE)
        claim = self.cli_claim(ws, 'cli-writer', worker=worker)
        worker.communicate()
        if os.name == 'nt':
            self.assertEqual(worker.returncode, 259)
        self.assertIs(registry.cli_worker_runs(claim), False)   # the Popen object still holds the process handle
        self.assertEqual(registry.writers_at(ws, now=self.now + timedelta(seconds=1)), [])
        self.assertEqual(registry.inspect(claim['dispatch_id'])['state'], 'completed')


class RollLifecycleTests(unittest.TestCase):
    """roll end to end against a fake host and a fake judge."""
    setUp, snapshot, issue = DispatchTests.setUp, DispatchTests.snapshot, DispatchTests.issue
    roll = RollTests.roll
    brief = RollTests.brief

    def cooldowns(self):
        store = self.root / 'cooldowns.json'
        return store, patch.dict(os.environ, {'ROUTER_LAUNCH_FAILURES': str(store)})

    def setUp(self):
        DispatchTests.setUp(self)
        self.creates = []
        self.create_requests = []
        self.running = []
        self.placeable = True
        self.placement_error = None
        self.enclosing_directories = []

    def ws_dir(self, name='W'):
        target = self.root / name
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    def host(self, request):
        operation = request['operation']
        if operation == 'workspace_agents':
            out = {'ok': True, 'agents': list(self.running), 'cwd': request.get('cwd'), 'placeable': self.placeable}
            if not self.placeable and self.placement_error:
                out['error'] = self.placement_error
            if self.enclosing_directories:
                out['enclosing_directories'] = list(self.enclosing_directories)
            return out
        if operation == 'create':
            self.creates.append(request['dispatch_id'])
            self.create_requests.append(dict(request['request']))
            return {'ok': False, 'sent': True, 'error': 'host_timeout'}
        return {'ok': True, 'agent': None, 'creation': {'phase': 'accepted'}}

    def decision(self):
        return {'stage': 'plan', 'choice': 'lab_sonnet55_high', 'selected_bundle': self.bundle,
                'decision': {'action': 'start'}, 'task_profile': {'work_kind': 'code_implementation'}}

    def fresh_decision(self):
        decision = self.decision()
        decision.pop('decision_id', None)
        return decision

    def go(self, **flags):
        flags.setdefault('hours', 0.001)
        flags.setdefault('task', None)
        flags.setdefault('task_id', None)
        flags.setdefault('new_worker', False)
        flags.setdefault('resume', None)
        flags.setdefault('fast', False)
        flags.setdefault('keep_whole', None)
        flags.setdefault('access', None)
        flags.setdefault('account', None)
        flags.setdefault('verbose', True)
        with patch.object(flow, 'host_call', self.host), patch.object(flow, 'launch', wraps=flow.launch):
            (result, _), _ = self.roll(self.fresh_decision(), reachable=True, **flags)
        return result

    def test_no_work_kind_without_read_only_access_exempts_a_brief_from_the_writer_rule(self):
        # A brief without access='read-only' or read_only_review=True is treated as a writer regardless of work_kind.
        ws = self.ws_dir('W')
        first = self.go(workspace=ws)
        for kind in ('exploration_forensics', 'text_processing', 'architecture_reasoning'):
            with self.subTest(kind=kind), patch.object(self, 'decision', lambda k=kind: {
                    **RollLifecycleTests.decision(self), 'task_profile': {'work_kind': k}}):
                result = self.go(workspace=ws, new_worker=True)
                self.assertEqual(result['status'], 'blocked')
                self.assertEqual(result['blocked_by'][0]['dispatch_id'], first['worker']['dispatch_id'])
        self.assertEqual(len(self.creates), 1)
        # Classifier access='read-only' or read_only_review=True exempts the brief as read_only unless --access write overrides it.
        for ro_profile in ({'work_kind': 'exploration_forensics', 'access': 'read-only'},
                           {'work_kind': 'code_audit', 'read_only_review': True}):
            with self.subTest(profile=ro_profile), patch.object(self, 'decision', lambda: {
                    **RollLifecycleTests.decision(self), 'task_profile': ro_profile}):
                ro_result = self.go(workspace=ws, new_worker=True)
                self.assertEqual(ro_result['status'], 'pending')
                self.assertEqual(ro_result['worker']['access'], 'read_only')
                forced_write = self.go(workspace=ws, new_worker=True, access='write')
                self.assertEqual(forced_write['status'], 'blocked')
        self.assertEqual(len(self.creates), 3)

    def in_cwd(self, cwd):
        return patch.dict(os.environ, {'PASEO_AGENT_CWD': cwd})

    def test_no_workspace_names_other_writers_in_the_same_directory_and_blocks_nothing(self):
        dir_a = self.ws_dir('work-A')
        with self.in_cwd(dir_a):
            first = self.go()
            second = self.go(new_worker=True)
        self.assertEqual(second['status'], 'pending')
        self.assertEqual(len(self.creates), 2)
        self.assertNotIn('warnings', first)
        self.assertTrue(any(first['worker']['dispatch_id'] in note for note in second['warnings']))
        self.assertTrue(any(first['worker']['dispatch_id'] in note for note in second['assumptions']))
        alt = (dir_a.replace('/', '\\').lower() + '\\') if os.name == 'nt' else (dir_a + '/')
        with self.in_cwd(alt):
            compact = self.go(new_worker=True, verbose=False)
        self.assertEqual(compact['status'], 'pending')
        self.assertIn(first['worker']['dispatch_id'], compact['warnings'][0])

    def resuming(self, cwd):
        import roll
        # The registry's answer for the worker carries its directory (dispatch_registry.reusable_workers).
        worker = {'agent_id': 'worker-x', **({'cwd': cwd} if cwd else {})}
        self.enterContext(patch.object(roll, '_worker_gate_refusal', return_value=None))
        self.enterContext(patch.object(roll, '_auto_resumable', return_value=True))
        return (patch.object(registry, 'reusable_workers', return_value=[worker]),
                patch.object(roll, '_bundle_matches_worker', return_value=True),
                patch.object(roll, 'match_reusable_worker', return_value=worker))

    def test_a_resume_with_no_workspace_warns_about_where_the_worker_lives_not_the_parent(self):
        dir_y = self.ws_dir('work-Y')
        dir_p = self.ws_dir('work-P')
        with self.in_cwd(dir_y):
            there = self.go(task_id='writer-there')['worker']['dispatch_id']
        with self.in_cwd(dir_p):
            here = self.go(task_id='writer-here')['worker']['dispatch_id']
            workers, matches, match = self.resuming(dir_y)
            with workers, matches, match:
                resumed = self.go(task_id='follow-up')
        row = registry.inspect(resumed['worker']['dispatch_id'])
        self.assertEqual(row['operation'], 'resume')
        self.assertEqual(Path(row['cwd']).resolve(), Path(dir_y).resolve())
        self.assertEqual(resumed['status'], 'pending')
        self.assertTrue(any(there in note for note in resumed['warnings']))
        self.assertFalse(any(here in note for note in resumed['warnings']))

    def test_a_resumed_worker_of_unknown_directory_is_not_said_to_write_in_the_parents(self):
        # Rule (host_placement.worker_directory): a resumed worker runs in its own directory; when that cannot be read,
        # no directory is named for it, the parent's included.
        dir_p = self.ws_dir('work-P2')
        with self.in_cwd(dir_p):
            here = self.go(task_id='writer-here')['worker']['dispatch_id']
            workers, matches, match = self.resuming(None)
            with workers, matches, match:
                resumed = self.go(task_id='follow-up')
        row = registry.inspect(resumed['worker']['dispatch_id'])
        self.assertEqual(row['operation'], 'resume')
        self.assertFalse(any(here in note for note in resumed.get('warnings', [])), resumed.get('warnings'))
        self.assertIsNone(row.get('cwd'))

    def test_no_warning_elsewhere_for_a_reader_or_once_the_writer_has_ended(self):
        dir_a = self.ws_dir('warn-A')
        dir_b = self.ws_dir('warn-B')
        with self.in_cwd(dir_a):
            self.go()
            reader = self.go(new_worker=True, access='read-only')
        self.assertNotIn('warnings', reader)
        with self.in_cwd(dir_b):
            self.assertNotIn('warnings', self.go(new_worker=True))
        with registry.transaction() as connection:
            for row in registry.rows(connection, 'dispatches'):
                row['state'] = 'completed'
                registry.save(connection, row)
        with self.in_cwd(dir_a):
            self.assertNotIn('warnings', self.go(new_worker=True))

    def test_an_observed_worker_counts_in_the_directory_it_runs_in(self):
        ws = self.ws_dir('W')
        moved = self.ws_dir('moved-W')
        first = self.go(workspace=ws)
        row = registry.inspect(first['worker']['dispatch_id'])
        snapshot = self.snapshot(row, updatedAt=registry.stamp(registry.utcnow()), cwd=moved, status='running')
        registry.observe(row['dispatch_id'], snapshot)
        with self.in_cwd(moved):
            result = self.go(new_worker=True)
        self.assertIn(first['worker']['dispatch_id'], result['warnings'][0])

    def test_same_canonical_directory_across_spellings_and_hosts_blocks_second_writer(self):
        import host_placement
        ws_path = self.root / 'MixedCaseDir'
        ws_path.mkdir(parents=True, exist_ok=True)
        canon = host_placement.canonical_dir(str(ws_path))
        slash_variant = str(ws_path).replace('\\', '/') + '/'
        case_variant = (str(ws_path).upper() + '\\') if os.name == 'nt' else slash_variant

        # First writer claimed on Paseo with slash variant -> blocks Paseo with case/backslash variant, and holds zero host IDs.
        first = self.go(workspace=slash_variant)
        self.assertEqual(first['status'], 'pending')
        stored = registry.inspect(first['worker']['dispatch_id'])
        self.assertEqual(stored['workspace'], canon)
        self.assertNotIn('workspaceId', stored['request'])

        blocked_paseo = self.go(workspace=case_variant, new_worker=True)
        self.assertEqual(blocked_paseo['status'], 'blocked')
        self.assertEqual(blocked_paseo['error'], 'workspace_has_active_writer')
        self.assertEqual(blocked_paseo['blocked_by'][0]['dispatch_id'], first['worker']['dispatch_id'])

        # Same canonical directory also blocks writers on native/orca/t3/herdr/cli, and vice versa.
        for surface, parent_host, parent_id, parent_addr in (
            ('orca', 'orca', 'orca-sess', 'orca_session_id:orca-sess'),
            ('t3', 't3', 't3-thread', 't3-thread'),
            ('native', 'native', 'cindy-sess', 'run:1'),
        ):
            with self.subTest(blocked_surface=surface):
                (native_res, native_code), _ = self.roll(
                    self.fresh_decision(), parent='', reachable=False, workspace=case_variant, new_worker=True,
                    parent_host=parent_host, parent_id=parent_id, parent_address=parent_addr,
                    hours=0.001, task=None, task_id=None, resume=None, fast=False, keep_whole=None,
                    access=None, account=None, verbose=True)
                self.assertEqual((native_res['status'], native_code), ('blocked', 2))
                self.assertEqual(native_res['blocked_by'][0]['dispatch_id'], first['worker']['dispatch_id'])

        # Conversely, a writer claimed on a native host blocks a subsequent Paseo writer in the same directory.
        ws_native = self.ws_dir('native-held')
        self.usage['accounts']['claude'] = self.usage['accounts']['claude-lab']
        orca_decision = dict(
            self.fresh_decision(),
            choice='sonnet55_high',
            selected_bundle=dict(account_fleet.bundles(self.accounts)['sonnet55_high'], bundle_id='sonnet55_high'),
        )
        (held_native, held_code), _ = self.roll(
            orca_decision, parent='', reachable=False, workspace=ws_native, new_worker=True,
            parent_host='orca', parent_id='orca-owner', parent_address='orca_session_id:orca-owner',
            hours=0.001, task=None, task_id='native-writer', resume=None, fast=False, keep_whole=None,
            access=None, account=None, verbose=True)
        self.assertEqual((held_native['dispatch_mode'], held_code), ('native', 0))
        self.assertEqual(held_native['workspace'], host_placement.canonical_dir(ws_native))
        after_native = self.go(workspace=ws_native.replace('\\', '/') + '/', new_worker=True)
        self.assertEqual(after_native['status'], 'blocked')
        self.assertEqual(after_native['error'], 'workspace_has_active_writer')

    def test_invalid_workspace_directory_or_host_id_launches_nothing_and_records_no_cooldown(self):
        missing = str(self.root / 'does-not-exist')
        regular_file = self.root / 'not-a-dir.txt'
        regular_file.write_text('x', encoding='utf-8')
        store, scope = self.cooldowns()
        with scope:
            for bad in (missing, str(regular_file), 'wks_c40ae4f1bd0432d3'):
                with self.subTest(bad=bad), patch.object(flow, 'host_call', side_effect=AssertionError('must not touch host')):
                    (res, code), seen = self.roll(
                        self.fresh_decision(), reachable=True, workspace=bad,
                        hours=0.001, task=None, task_id=None, new_worker=False, resume=None, fast=False,
                        keep_whole=None, access=None, account=None, verbose=True)
                self.assertEqual((res['status'], code), ('error', 1))
                self.assertEqual(res['error'], 'invalid_workspace_directory')
                self.assertEqual(res['caller_action'], 'check_error')
                self.assertEqual(seen, {})
        self.assertEqual(self.creates, [])
        self.assertFalse(store.exists())

    def test_paseo_unplaceable_directory_refuses_before_create_with_no_cooldown_or_fallback(self):
        ws = self.ws_dir('games/space_trader')
        enclosing = str(self.root / 'games')
        self.placeable = False
        self.placement_error = 'paseo_workspace_not_found_for_directory'
        self.enclosing_directories = [enclosing]
        store, scope = self.cooldowns()
        with scope:
            res = self.go(workspace=ws)
        self.assertEqual(res['status'], 'error')
        self.assertEqual(res['error'], 'paseo_workspace_not_found_for_directory')
        self.assertEqual(res['caller_action'], 'check_error')
        self.assertIn(enclosing, res['next'])
        self.assertEqual(self.creates, [])
        self.assertFalse(store.exists())

    def test_a_writer_in_a_workspace_is_named_to_a_roll_with_none_before_its_worker_exists(self):
        checkout = self.ws_dir('checkout')
        first = self.go(workspace=checkout)
        with self.in_cwd(checkout):
            result = self.go(new_worker=True)
        self.assertIn(first['worker']['dispatch_id'], result['warnings'][0])

    def test_an_unreadable_host_refuses_a_workspace_roll_instead_of_failing_open(self):
        ws = self.ws_dir('W')
        self.placeable = False
        self.placement_error = 'paseo_workspaces_unreadable'
        self.enclosing_directories = []
        result = self.go(workspace=ws)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['error'], 'paseo_workspaces_unreadable')
        self.assertEqual(self.creates, [])

    def test_new_worker_beats_the_open_dispatch_of_the_same_brief(self):
        first = self.go()
        again = self.go()
        self.assertEqual(again['worker']['dispatch_id'], first['worker']['dispatch_id'])
        self.assertEqual(len(self.creates), 1)
        fresh = self.go(new_worker=True)
        self.assertNotEqual(fresh['worker']['dispatch_id'], first['worker']['dispatch_id'])
        self.assertEqual(len(self.creates), 2)

    def test_second_writer_in_a_workspace_is_blocked_even_with_new_worker(self):
        ws = self.ws_dir('W')
        first = self.go(workspace=ws)
        self.assertEqual(first['status'], 'pending')
        result = self.go(workspace=ws, new_worker=True)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['error'], 'workspace_has_active_writer')
        self.assertEqual(result['blocked_by'][0]['dispatch_id'], first['worker']['dispatch_id'])
        for needle in (first['worker']['dispatch_id'], '--access read-only'):
            self.assertIn(needle, result['next'])
        self.assertNotIn('--allow-concurrent', result['next'])
        self.assertEqual(len(self.creates), 1)

    def test_compact_blocked_names_the_holder_and_the_way_out(self):
        ws = self.ws_dir('W')
        first = self.go(workspace=ws)
        compact = self.go(workspace=ws, new_worker=True, verbose=False)
        self.assertEqual(compact['status'], 'blocked')
        self.assertEqual(compact['blocked_by'][0]['dispatch_id'], first['worker']['dispatch_id'])
        self.assertIn('--access read-only', compact['next_action'])
        self.assertNotIn('--allow-concurrent', compact['next_action'])
        self.assertEqual(compact['cause'], 'workspace_has_active_writer')

    def test_a_running_router_agent_blocks_a_workspace_with_no_open_dispatch(self):
        ws = self.ws_dir('W')
        self.running = [{'id': 'old-worker', 'status': 'running', 'dispatch_id': 'unknown'}]
        result = self.go(workspace=ws)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['blocked_by'][0]['agent_id'], 'old-worker')
        self.assertEqual(self.creates, [])

    def test_read_only_flag_gets_through_and_only_local_only_marks_the_work_local(self):
        import host_placement
        import roll
        ws = self.ws_dir('W')
        canon = host_placement.canonical_dir(ws)
        self.go(workspace=ws)
        reader = self.go(workspace=ws, new_worker=True, access='read-only')
        self.assertEqual(reader['status'], 'pending')
        self.assertEqual(reader['worker']['access'], 'read_only')
        args = SimpleNamespace(hours=0.5, task_id='t-ws', local_only=None, workspace=canon, keep_whole=None,
                               file=[], provider=None, account=None, model=None, effort=None, basis=None,
                               fast=False, can_wait_hours=None)
        # Rule (roll.build_task; owner 2026-12-07): --workspace says where the work is and marks nothing local-only.
        task = roll.build_task(args, 'implement feature', 'parent-a')
        self.assertNotIn('local_only', task['needs'])
        self.assertEqual(task['needs']['workspace']['dir'], canon)
        explicit = SimpleNamespace(**{**vars(args), 'local_only': 'needs local DB'})
        self.assertEqual(roll.build_task(explicit, 'implement feature', 'parent-a')['needs'],
                         {'local_only': True, 'local_only_reason': 'needs local DB', 'local_only_by': '--local-only'})

    def test_exit_status_of_a_settled_create_separates_candidate_from_request_refusal(self):
        import roll

        def settled_unclassified(request):
            return {'ok': True, 'agent': None, 'creation': {'phase': 'failed', 'failure_class': 'unknown'}}

        def settled_candidate(request):
            return {'ok': True, 'agent': None, 'creation': {'phase': 'failed', 'failure_class': 'model_unavailable'}}

        args = SimpleNamespace(title='fixture', workspace=None)
        decision = {'decision_id': 'unused', 'selected_bundle': self.bundle}

        first = self.go()
        with patch.object(flow, 'host_call', settled_unclassified), \
                patch.object(registry, 'prepare', return_value=registry.inspect(first['worker']['dispatch_id'])):
            req_result, req_code = roll.paseo(args, {}, decision, self.task, 'fixture', 'parent-a', self.usage)
        self.assertEqual((roll.status_of(req_result, req_code), req_code), ('error', 1))
        self.assertEqual(req_result['caller_action'], 'check_error')

        # Unclassified refusal recorded no cooldown, so the same bundle can still be prepared and launched next.
        second = self.go(new_worker=True)
        with patch.object(flow, 'host_call', settled_candidate), patch.dict(os.environ, {'AGENTCOMPASS_ROLL_FALLBACK': 'off'}), \
                patch.object(registry, 'prepare', return_value=registry.inspect(second['worker']['dispatch_id'])):
            result, code = roll.paseo(args, {}, decision, self.task, 'fixture', 'parent-a', self.usage)
        self.assertEqual((roll.status_of(result, code), code), ('error', 1))
        self.assertEqual(result['caller_action'], 'roll_again_safe')
        self.assertIn('safe to roll', result['next'])


def started(row_or_request, status='running', **changes):
    """The host snapshot of the worker a create request (or a prepared row) asked for, as the bridge projects it."""
    request = row_or_request.get('request') if isinstance(row_or_request.get('request'), dict) else row_or_request
    dispatch_id = request['labels']['router.dispatch_id'] if 'labels' in request else row_or_request['dispatch_id']
    provider, _, model = request['provider'].partition('/')
    settings = request.get('settings') or {}
    return {'id': dispatch_id, 'provider': provider, 'model': model, 'status': status,
            'currentModeId': settings.get('modeId'), 'thinkingOptionId': settings.get('thinkingOptionId'),
            'updatedAt': registry.stamp(registry.utcnow() + timedelta(seconds=5)), 'labels': request['labels'], **changes}


class ModelLatchTests(unittest.TestCase):
    """2026-11-09: agy stopped offering Gemini 4 Argon, discovery still listed it, and three rolls in a row picked it and
    failed. A create the provider refused with a structured model code latches that model out of routing."""
    setUp_dispatch, snapshot = DispatchTests.setUp, DispatchTests.snapshot
    issue, prepare = DispatchTests.issue, DispatchTests.prepare
    brief = RollTests.brief

    def setUp(self):
        self.setUp_dispatch()
        # A second account that can take the work when the first one's model is refused.
        self.usage['accounts']['codex'] = {'status': 'fresh', 'fetched_at': self.now.isoformat(), 'windows': [
            {'id': 'usage', 'used_pct': 0, 'remaining_pct_before_reset': 100,
             'resets_at': (self.now + timedelta(hours=100)).isoformat(), 'seconds_until_reset': 100 * 3600}]}
        self.store = self.root / 'model-unavailable.json'
        env = patch.dict(os.environ, {'ROUTER_MODEL_LATCH': str(self.store), 'ROUTER_STATE_DIR': str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.creates, self.chosen, self.refused = [], [], None
        self.refusal = {'ok': False, 'sent': False, 'error': 'host_creation_failed', 'failure_class': 'unknown',
                        'failure_code': 'INVALID_MODEL'}

    def host(self, request):
        if request['operation'] == 'create':
            self.creates.append(request['request']['provider'])
            return dict(self.refusal)
        return {'ok': True, 'agent': None, 'creation': None}

    def roll(self, host=None):
        """One real roll: the fake judge plans with the allocator, so a latch changes what is chosen."""
        import argparse
        import roll
        brief = self.root / 'task.md'
        brief.write_bytes(self.brief.encode('utf-8'))
        args = argparse.Namespace(brief=brief, file=[], apply_to=None, local_only=None, hours=0.5, title=None,
            workspace=None, task_id=f'test-task-{len(self.chosen)}', parent_id=None, parent_host=None,
            parent_address=None, provider=None, model=None, effort=None, basis=None, usage_cache=None, dry_run=False,
            verbose=False, task=None, new_worker=True, resume=None, fast=False, keep_whole=None, access=None,
            account=None)

        def plan_stage(document, _):
            planned = allocator.plan(dict(self.task), self.usage, self.now, accounts=self.accounts)
            self.chosen.append(planned.get('selected_bundle') or {})
            return dict(planned, **registry.issue(planned, document['task'], self.now)), 0
        judge = planning_judge(plan_stage)
        self.enterContext(fake_owners(self))
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a', 'ROUTER_PARENT_AGENT_ID': ''}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'worker-prompts'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'roll-results'), \
                patch.object(flow, 'paseo_reachable', return_value=True), \
                patch.object(flow, 'host_call', host or self.host), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts):
            return roll.run(args, judge)

    def refuse_first(self, request):
        """Paseo refuses the model of the first create with INVALID_MODEL and starts anything else."""
        if request['operation'] == 'create':
            provider = request['request']['provider']
            self.creates.append(provider)
            self.refused = self.refused or provider
            if provider == self.refused:
                return dict(self.refusal)
            return {'ok': True, 'sent': True, 'agent': started(request), 'completion_notification': {'status': 'watching'}}
        return {'ok': True, 'agent': None, 'creation': None}

    def test_a_refused_model_is_not_chosen_by_the_next_roll_and_the_roll_says_why(self):
        import model_latch
        # The same roll relaunches on the next candidate (2026-11-10: the parent no longer rolls again).
        first, code = self.roll(self.refuse_first)
        self.assertEqual((first['status'], code), ('launched', 0))
        self.assertEqual(self.creates[0], self.refused)
        # The latch covers all efforts for the account and launch model, including when another harness
        # can still offer the same canonical model under a different launch identifier.
        def latch_key(bundle):
            return model_latch.key(bundle['account'], model_latch.launch_model(bundle))

        refused_key = latch_key(self.chosen[0])
        self.assertIn('INVALID_MODEL', first['attempts'][0])
        self.assertIn('switched to', first['attempts'][0])
        self.assertEqual(set(model_latch.active()), {refused_key})
        second, code = self.roll(self.refuse_first)
        self.assertEqual((second['status'], code), ('launched', 0))
        self.assertNotIn(refused_key, [latch_key(bundle) for bundle in self.chosen[1:]])
        self.assertEqual(len(self.creates), 3)
        self.assertNotIn(self.refused, self.creates[1:])
        self.assertTrue(any(w.startswith(f'{refused_key}: model launch failed: unavailable')
                            for w in second['warnings']), second)
        # The user's model checkboxes are untouched: the latch lives in its own file.
        self.assertFalse((self.root / 'accounts-override.json').exists())
        plan = allocator.plan(dict(self.task), self.usage, self.now, accounts=self.accounts)
        candidates = [c for c in plan['ranking'] if latch_key(c['bundle']) == refused_key]
        self.assertTrue(candidates)
        for candidate in candidates:
            self.assertTrue(any('next retry at' in e for e in candidate['excluded']), candidate)

    def test_public_only_promises_exclusion_for_an_active_latch(self):
        import model_latch
        row = dict(state='create_failed', failure_code='model_not_found', bundle=self.bundle)
        model_latch.record(self.bundle, row['failure_code'], at=self.now)
        self.assertIn('routing excludes', flow.public(row, self.now)['next_action'])
        with patch.dict(os.environ, ROUTER_MODEL_LATCH='off'):
            self.assertNotIn('routing excludes', flow.public(row, self.now)['next_action'])

    def test_a_failure_without_a_model_code_latches_nothing(self):
        import model_latch
        self.refusal.update(failure_code='PROVIDER_CRASHED')
        self.roll()
        self.refusal.pop('failure_code')
        self.roll()
        self.assertEqual(model_latch.active(), {})

    def test_a_worker_that_errors_after_create_is_relaunched_on_the_next_candidate(self):
        # The incident path: Paseo created the agent, it ran for a moment, then stopped in error with only text. Every
        # created worker errors here, so AgentCompass relaunches until no candidate is left and then says so.
        def host(request):
            if request['operation'] == 'create':
                self.creates.append(request['request']['provider'])
                return {'ok': True, 'sent': True, 'agent': None}
            row = registry.inspect(request['dispatch_id'])
            return {'ok': True, 'agent': started(row, 'error')}     # the bridge's snapshot carries no error text
        result, code = self.roll(host)
        self.assertEqual((result['status'], code), ('blocked', 2))
        self.assertEqual(result['cause'], 'no_candidate_left')
        self.assertIn('every startable candidate', result['next_action'])
        self.assertEqual(len(result['attempts']), len(self.creates))
        self.assertTrue(all('worker_error' in line for line in result['attempts']), result['attempts'])
        self.assertEqual(len(set(self.creates)), len(self.creates))   # each bundle once
        detail = json.loads(Path(result['details']).read_text(encoding='utf-8'))
        self.assertEqual((detail['cause'], detail['next_action']), (result['cause'], result['next_action']))
        import model_latch
        self.assertEqual(model_latch.active(), {})   # Error text is never read, so nothing is latched from it.

    def test_each_unlock_condition(self):
        import model_latch
        from datetime import datetime, timezone
        t0 = datetime(2026, 11, 9, 2, 46, tzinfo=timezone.utc)
        bundle = {'account': 'antigravity', 'provider': 'antigravity-resilient', 'model': 'gemini-4-argon',
                  'launch_model': 'gemini-4-argon-high'}
        entry = model_latch.record(bundle, 'INVALID_MODEL', at=t0, source='d1')
        self.assertEqual(entry['model'], 'gemini-4-argon-high')
        self.assertIsNone(model_latch.record(bundle, 'unknown', at=t0))
        latched = {'antigravity/gemini-4-argon-high'}
        # Retry time: data, the same period as an account latch.
        retry = t0 + timedelta(hours=model_latch.RETRY_HOURS)
        self.assertEqual(model_latch.RETRY_HOURS, model_latch.account_state.LATCH_RETRY_HOURS)
        self.assertEqual(set(model_latch.active(now=retry - timedelta(seconds=1), catalog={})), latched)
        self.assertEqual(model_latch.active(now=retry, catalog={}), {})
        self.assertIn(retry.isoformat(timespec='minutes'), model_latch.reason(bundle, model_latch.active(now=t0, catalog={})))
        # Discovery: only a probe made after the latch that lists the model.
        def catalog(checked, models):
            return {'providers': {'antigravity-resilient': {'ok': True, 'type': 'paseo_provider',
                                                            'checked_at': checked.timestamp(), 'models': models}}}
        listed = [{'id': 'gemini-4-argon-high'}]
        self.assertEqual(set(model_latch.active(now=t0, catalog=catalog(t0 - timedelta(minutes=1), listed))), latched)
        self.assertEqual(set(model_latch.active(now=t0, catalog=catalog(t0 + timedelta(minutes=1), []))), latched)
        self.assertEqual(model_latch.active(now=t0, catalog=catalog(t0 + timedelta(minutes=1), listed)), {})
        # A start: only one launched after the latch, on the same model.
        self.assertFalse(model_latch.clear('antigravity', 'gemini-4-argon-high', launched_at=(t0 - timedelta(seconds=1)).isoformat()))
        self.assertFalse(model_latch.clear('antigravity', 'gemini-4-argon-low', launched_at=(t0 + timedelta(seconds=1)).isoformat()))
        self.assertTrue(model_latch.clear('antigravity', 'gemini-4-argon-high', launched_at=(t0 + timedelta(seconds=1)).isoformat()))
        # By hand.
        model_latch.record(bundle, 'invalid_model', at=t0)
        self.assertTrue(model_latch.clear('antigravity', 'gemini-4-argon-high'))
        self.assertEqual(model_latch.active(now=t0, catalog={}), {})

    def test_hold_clear_of_a_model_ends_its_latch_and_the_exclusion_names_that_command(self):
        """Rule (provider_retry.clear_command): the command an exclusion names exists in the product. A model latched as
        unavailable says `agentcompass hold --clear ACCOUNT/MODEL`, and that clears it."""
        import contextlib
        import io
        import model_latch
        import provider_retry
        model_latch.record(self.bundle, 'invalid_model', at=self.now)
        name = model_latch.key(self.bundle['account'], model_latch.launch_model(self.bundle))
        self.assertIn(f'`{provider_retry.CLEAR_COMMAND} {name}`', model_latch.reason(self.bundle, model_latch.active(now=self.now)))
        with contextlib.redirect_stdout(io.StringIO()):
            provider_retry.main(['--clear', name])
        self.assertEqual(model_latch.active(now=self.now), {})

    def test_a_started_worker_on_the_latched_model_clears_it(self):
        import model_latch
        row = self.prepare(self.issue())
        registry.claim(row['request'], now=self.now)
        model_latch.record(self.bundle, 'INVALID_MODEL', at=self.now - timedelta(minutes=1))
        self.assertTrue(model_latch.active())
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        self.assertEqual(model_latch.active(), {})
        plan = allocator.plan(dict(self.task), self.usage, self.now, accounts=self.accounts)
        sonnet = next(c for c in plan['ranking'] if c['id'] == 'lab_sonnet55_high')
        self.assertFalse(any('next retry at' in e for e in sonnet['excluded']), sonnet['excluded'])


class ProviderRetryTests(unittest.TestCase):
    """2026-11-09: an opencode free-model worker sat `running` on "Provider retry (attempt 1): Free usage exceeded,
    subscribe to Go" while the account looked ready and the router kept choosing opencode; after opencode 2.x the same
    limit fails the turn at once. The bridge records either with the provider's message; the classifier, never code,
    decides what it blocks."""
    setUp_dispatch, snapshot = DispatchTests.setUp, DispatchTests.snapshot
    issue, prepare = DispatchTests.issue, DispatchTests.prepare
    # Provider failures that are not quotas: a confirmed used-up quota is a quota latch, not a hold (the last test here).
    MESSAGE = 'Provider overloaded: this model is temporarily unavailable'
    V2_MESSAGE = 'This account is not permitted to use these models right now.'
    # opencode 2.2.6 on LS, daemon log `handleStreamEvent: turn_failed`, 2026-11-09.
    FREE_LIMIT = ('Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, '
                  'or switch models.')

    def setUp(self):
        import provider_retry
        self.setUp_dispatch()
        # No good reading on file: a later good reading of the account would lift its hold, which these tests do not exercise.
        (self.root / 'usage.json').write_text(json.dumps({'providers': {}}))
        self.store = self.root / provider_retry.FILE
        env = patch.dict(os.environ, {'ROUTER_PROVIDER_RETRY': str(self.store), 'ROUTER_STATE_DIR': str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.scopes, self.asked = [], []
        self.real_classify = provider_retry.classify_scope

        def classify(account, provider, model, message, failure):
            self.asked.append((account, provider, model, message, failure))
            answer = self.scopes.pop(0) if self.scopes else 'unknown'     # a scope, or (scope, {flag: True})
            scope, flags = answer if isinstance(answer, tuple) else (answer, {})
            return scope, {'source': 'system_one', 'scorer_type': 'fake', **flags}
        classifier = patch.object(provider_retry, 'classify_scope', side_effect=classify)
        classifier.start()
        self.addCleanup(classifier.stop)
        self.other = dict(account_fleet.bundles(self.accounts)['lab_opus55_high'], bundle_id='lab_opus55_high')
        self.third = dict(account_fleet.bundles(self.accounts)['lab_fable51_high'], bundle_id='lab_fable51_high')

    def stuck(self, at, **changes):
        return {'reason': 'provider retry stuck', 'failure_code': 'provider_retry_stuck', 'provider_message': self.MESSAGE,
                'next': None, 'attempts': 5, 'retrying_since': (at - timedelta(minutes=5)).isoformat(),
                'at': at.isoformat(), 'partial_work': False, 'cancelled': True, **changes}

    def launched(self, task_id=None):
        task = {**self.task, 'task_id': task_id} if task_id else None
        row = self.prepare(self.issue(task=task), task=task)
        registry.claim(row['request'], now=self.now)
        return row

    def excluded(self, bundle_id):
        plan = allocator.plan(dict(self.task), self.usage, self.now, accounts=self.accounts)
        return plan, next(c for c in plan['ranking'] if c['id'] == bundle_id)['excluded']

    def test_unbound_snapshot_does_not_record_provider_failure(self):
        import provider_retry
        row = self.launched()
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        wrong = self.snapshot(row, id='a-different-agent', status='idle')
        with patch.object(provider_retry, 'record') as record:
            with self.assertRaisesRegex(registry.Refused, 'Host agent ID mismatch'):
                registry.observe(row['dispatch_id'], wrong, now=self.now, terminal=self.stuck(self.now))
        record.assert_not_called()

    def test_a_stuck_terminal_fails_the_dispatch_and_holds_the_model_with_the_provider_message(self):
        import provider_retry
        row = self.launched()
        self.assertEqual(registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)['state'], 'started')
        # The bridge cancelled the turn, so the host now says idle; the watcher's terminal says why.
        at = self.now + timedelta(seconds=20)
        done = registry.observe(row['dispatch_id'], self.snapshot(row, status='idle', attentionReason='finished'),
                                now=self.now + timedelta(seconds=30), terminal=self.stuck(at))
        self.assertEqual((done['state'], done['failure_code']), ('failed', 'provider_retry_stuck'))
        self.assertIn(flow.RETRY_STUCK_CLEAN, flow.public(done)['next_action'])
        self.assertEqual(self.asked, [('claude-lab', 'claude-lab', 'claude-sonnet-5-5', self.MESSAGE, 'provider_retry_stuck')])
        held = provider_retry.active(now=at)
        self.assertEqual(set(held), {'claude-lab/claude-sonnet-5-5'})   # unknown scope starts at the model
        self.assertEqual(held['claude-lab/claude-sonnet-5-5']['retry_at'], (at + timedelta(seconds=120)).isoformat())
        plan, excluded = self.excluded('lab_sonnet55_high')
        self.assertTrue(any(self.MESSAGE in e for e in excluded), excluded)
        self.assertNotIn(plan['choice'], ('lab_sonnet55_high', 'lab_sonnet55_medium'))
        self.assertTrue(any(w.startswith('claude-lab/claude-sonnet-5-5: provider failure hold') and self.MESSAGE in w
                            and 'next retry at' in w for w in plan['decision']['warnings']), plan['decision'])
        # Observing the same terminal again records nothing more.
        registry.observe(row['dispatch_id'], self.snapshot(row, status='idle'), now=self.now + timedelta(seconds=40),
                         terminal=self.stuck(at))
        self.assertEqual(len(self.asked), 1)

    def test_the_parent_is_told_about_partial_work_and_a_failed_stop(self):
        for detail, expected in (({'partial_work': True, 'cancelled': True}, flow.RETRY_STUCK_PARTIAL),
                                 ({'partial_work': False, 'cancelled': False}, flow.RETRY_STUCK_RUNNING),
                                 ({}, flow.RETRY_STUCK_PARTIAL)):   # an old receipt without the flags may have worked
            with self.subTest(detail=detail):
                row = {'state': 'failed', 'agent_id': 'a', 'failure_code': 'provider_retry_stuck',
                       'failure_detail': detail, 'dispatch_id': 'd', 'bundle': self.bundle}
                self.assertIn('part of the work' if expected != flow.RETRY_STUCK_RUNNING else 'cancel_agent',
                              flow.public(row)['next_action'])
                self.assertTrue(flow.public(row)['next_action'].endswith(expected))
        self.assertNotIn('roll this brief again and the router', flow.RETRY_STUCK_PARTIAL)

    def test_a_turn_that_failed_with_the_provider_message_is_classified_and_held_the_same_way(self):
        import provider_retry
        self.scopes = ['account']
        row = self.launched()
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        at = self.now + timedelta(seconds=15)
        terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                    'failure_code': 'provider_turn_failed', 'provider_message': self.V2_MESSAGE}
        done = registry.observe(row['dispatch_id'], self.snapshot(row, status='error'),
                                now=self.now + timedelta(seconds=20), terminal=terminal)
        self.assertEqual((done['state'], done['failure_code']), ('failed', 'provider_turn_failed'))
        self.assertEqual(flow.public(done)['next_action'], flow.TURN_FAILED_NEXT)
        self.assertEqual(self.asked[0][3:], (self.V2_MESSAGE, 'provider_turn_failed'))
        held = provider_retry.active(now=self.now + timedelta(seconds=20))
        self.assertEqual(list(held), ['claude-lab'])
        self.assertEqual((held['claude-lab']['failure_code'], held['claude-lab']['message']),
                         ('provider_turn_failed', self.V2_MESSAGE))
        _, excluded = self.excluded('lab_opus55_high')
        self.assertTrue(any('provider turn failed' in e and self.V2_MESSAGE in e for e in excluded), excluded)

    def test_a_turn_that_failed_on_a_used_up_quota_latches_the_windows_it_draws_and_holds_nothing(self):
        """A used-up quota (the classifier's `account` answer with `quota_exhausted`) is the exhaustion of the windows the
        model draws, recorded where exhausted windows are (quota_exhaustion), not a provider hold; with no reset in the
        sentence it is due at the latches' re-probe period (account_state.LATCH_RETRY_HOURS) from the observation."""
        import account_state
        import provider_retry
        import quota_exhaustion
        self.scopes = [('account', {'quota_exhausted': True})]
        row = self.launched()
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        at = self.now + timedelta(seconds=15)
        terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                    'failure_code': 'provider_turn_failed', 'provider_message': self.FREE_LIMIT}
        done = registry.observe(row['dispatch_id'], self.snapshot(row, status='error'),
                                now=self.now + timedelta(seconds=20), terminal=terminal)
        self.assertEqual((done['state'], done['failure_code']), ('failed', 'provider_turn_failed'))
        self.assertEqual(provider_retry.active(now=at), {})
        account = self.bundle['account']
        windows = set(registry.bundle_windows(self.bundle, self.accounts)) or {quota_exhaustion.ALL}
        self.assertEqual(quota_exhaustion.exhausted_windows(account, now=at, read_only=True), windows)
        due = at + timedelta(hours=account_state.LATCH_RETRY_HOURS)
        self.assertTrue(quota_exhaustion.exhausted_windows(account, now=due - timedelta(minutes=1), read_only=True))
        self.assertEqual(quota_exhaustion.exhausted_windows(account, now=due + timedelta(minutes=1), read_only=True), set())

    def test_a_used_up_quota_the_classifier_scoped_to_the_model_is_held_as_answered_and_latches_nothing(self):
        """Classifier authority (provider_retry docstring): the quota flag latches only on an `account` answer; a `model`
        answer holds the model, whatever its flags."""
        import provider_retry
        import quota_exhaustion
        self.scopes = [('model', {'quota_exhausted': True})]
        row = self.launched()
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        at = self.now + timedelta(seconds=15)
        terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                    'failure_code': 'provider_turn_failed', 'provider_message': self.FREE_LIMIT}
        registry.observe(row['dispatch_id'], self.snapshot(row, status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=20), terminal=terminal)
        self.assertEqual(self.asked[0][3], self.FREE_LIMIT)
        self.assertEqual(quota_exhaustion.exhausted_windows(self.bundle['account'], now=at, read_only=True), set())
        self.assertEqual(set(provider_retry.active(now=at)), {f"{self.bundle['account']}/{self.bundle['model']}"})

    def test_a_lapsed_subscription_the_classifier_scoped_to_the_account_latches_the_plan_not_a_hold(self):
        """Rule (provider_retry.record, audit F3): an `account` answer with `subscription_inactive` latches the account's
        plan (account_state) instead of a hold; the same flag on a `model` answer latches nothing."""
        import account_state
        import provider_retry
        terminal = {'failure_code': 'provider_turn_failed', 'provider_message': 'Your plan is no longer active',
                    'at': self.now.isoformat()}
        self.scopes = [('model', {'subscription_inactive': True}), ('account', {'subscription_inactive': True})]
        provider_retry.record(self.bundle, terminal, dispatch_id='d-model')
        self.assertEqual(account_state.latched(), {})
        self.assertIsNone(provider_retry.record(self.bundle, terminal, dispatch_id='d-lapse'))
        self.assertIn(self.bundle['account'], account_state.latched())
        self.assertNotIn(self.bundle['account'], provider_retry.active(now=self.now))

    def test_hold_clear_of_an_account_ends_its_holds_and_its_quota_and_plan_latches(self):
        """Rule (provider_retry.clear_command, audit F6): `agentcompass hold --clear ACCOUNT` is the one manual clear of
        all three: provider holds, the confirmed quota latch and the plan-inactive latch; every text names it."""
        import contextlib
        import io
        import account_state
        import provider_retry
        import quota_exhaustion
        account = self.bundle['account']
        self.scopes = ['model']
        provider_retry.record(self.bundle, {'failure_code': 'provider_turn_failed', 'provider_message': 'overloaded',
                                            'at': self.now.isoformat()}, dispatch_id='d-hold')
        quota_exhaustion.record(account, 'used up', at=self.now.isoformat())
        account_state.record_launch_error(account, code='subscription_inactive', at=self.now.isoformat())
        self.assertTrue(provider_retry.active(now=self.now) and quota_exhaustion.ends(account) and account_state.latched())
        with contextlib.redirect_stdout(io.StringIO()):
            provider_retry.main(['--clear', account])
        self.assertEqual(provider_retry.active(now=self.now), {})
        self.assertIsNone(quota_exhaustion.ends(account))
        self.assertEqual(account_state.latched(), {})
        self.assertIn(f'`{provider_retry.CLEAR_COMMAND} <account>`', account_state.latch_reason({'observed_at': self.now.isoformat()}))

    def test_an_error_the_classifier_reads_as_not_the_provider_holds_nothing(self):
        import provider_retry
        self.scopes = ['none']
        terminal = {'failure_code': 'provider_turn_failed', 'provider_message': 'ENOENT: no such file tests/x.py',
                    'at': self.now.isoformat()}
        self.assertIsNone(provider_retry.record(self.bundle, terminal, dispatch_id='d-none'))
        self.assertEqual(provider_retry.active(now=self.now), {})
        self.assertIsNone(provider_retry.record(self.bundle, terminal, dispatch_id='d-none'))   # read once
        self.assertEqual(len(self.asked), 1)

    def test_an_account_scope_holds_every_model_until_its_retry_time_or_a_named_model_there_completes(self):
        import provider_retry
        self.scopes = ['account']
        at = self.now - timedelta(minutes=1)
        entry = provider_retry.record(self.bundle, self.stuck(at), dispatch_id='d-stuck')
        self.assertEqual((entry['model'], entry['scope_source']), (None, 'classifier'))
        # Every hold ends by itself (owner, 2026-11-24): held until its retry time, free after it.
        due = provider_retry.due_at(entry)
        self.assertEqual(set(provider_retry.active(now=due - timedelta(seconds=1))), {'claude-lab'})
        self.assertEqual(provider_retry.active(now=due + timedelta(seconds=1)), {})
        self.assertIn(self.MESSAGE, provider_retry.reason(self.other, provider_retry.active(now=self.now)))
        _, excluded = self.excluded('lab_opus55_high')
        self.assertTrue(any('on this account' in e for e in excluded), excluded)
        with self.assertRaisesRegex(ValueError, 'provider failure hold'):
            self.launched('routed-task')   # routing's own pick is refused
        self.assertFalse(provider_retry.clear('claude-lab', 'claude-sonnet-5-5', include_account=True,
                                              launched_at=(at - timedelta(seconds=1)).isoformat()))   # launched before
        # A model the user names is the probe: prepare lets it through. Review 2 R1: Paseo shows a probe the parent
        # cancelled as idle/finished too, so only a turn the watcher saw end on the model's reply lifts the hold.
        for task_id, terminal, lifted in (('probe-unseen', None, False),            # no watcher terminal at all
                                          ('probe-cancelled', {'replied': False}, False),
                                          ('probe-replied', {'replied': True}, True)):
            with self.subTest(task_id=task_id):
                task = {**self.task, 'task_id': task_id}
                row = self.prepare(self.issue(task=task, constraint='user_override'), task=task)
                registry.claim(row['request'], now=self.now)
                registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
                self.assertTrue(provider_retry.active(now=self.now))   # running is no success: a stuck worker runs too
                seen = self.now + timedelta(seconds=30)
                done = registry.observe(row['dispatch_id'], self.snapshot(row, status='idle', attentionReason='finished'),
                                        now=seen, terminal=terminal and {
                                            'reason': 'finished', 'status': 'idle', 'attentionReason': 'finished',
                                            'at': seen.isoformat(), **terminal})
                self.assertEqual(done['state'], 'completed')
                self.assertEqual(provider_retry.active(now=self.now) == {}, lifted)

    def test_a_failed_turn_read_as_the_worker_or_the_task_input_is_the_worker_error_and_holds_nothing(self):
        # Review 2 R3/R5: not the provider's doing, so neither a hold nor provider wording.
        import provider_retry
        message = 'prompt is too long: 251234 tokens > 200000 maximum'
        for scope, code, expected in (('none', 'worker_turn_failed', flow.WORKER_TURN_FAILED_NEXT),
                                      ('task_input', 'task_input_rejected', flow.TASK_INPUT_NEXT)):
            with self.subTest(scope=scope):
                self.scopes = [scope]
                row = self.launched(f'task-{scope}')
                registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
                at = self.now + timedelta(seconds=15)
                terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                            'failure_code': 'provider_turn_failed', 'provider_message': message}
                done = registry.observe(row['dispatch_id'], self.snapshot(row, status='error'),
                                        now=self.now + timedelta(seconds=20), terminal=terminal)
                self.assertEqual((done['state'], done['failure_code']), ('failed', code))
                self.assertEqual(provider_retry.dispatch_scope(row['dispatch_id']), scope)
                next_action = flow.public(done)['next_action']
                # The worker's own words close the answer (the reason no other model is tried), never provider wording.
                self.assertEqual(next_action, expected + flow.WORKER_ERROR_TEXT.format(error=message))
                self.assertNotIn('Its provider ended the turn', next_action)
                self.assertNotIn('Provider error', next_action)
                self.assertEqual(provider_retry.active(now=at), {})
        self.assertIn('task_input', provider_retry.SCOPE_SCHEMA['properties']['scope']['enum'])
        self.assertIn('`task_input`', provider_retry.SCOPE_INSTRUCTIONS)

    def test_an_account_answer_on_antigravity_holds_only_the_quota_pool_of_the_failed_model(self):
        # 2026-11-09: Antigravity's Gemini and third-party models draw different windows; the record reads the installed
        # accounts itself to find the pool, and routing keeps the other pool.
        import provider_retry
        self.scopes = ['account']
        third = dict(account_fleet.bundles(self.accounts)['agy_opus55_high'], bundle_id='agy_opus55_high')
        entry = provider_retry.record(third, self.stuck(self.now), dispatch_id='d-agy')
        self.assertEqual(set(provider_retry.active(now=self.now)), {'antigravity#3p-5h+3p-weekly'})
        self.assertEqual(entry['pool']['windows'], {'3p-5h': [{'models_except': ['gemini']}],
                                                    '3p-weekly': [{'models_except': ['gemini']}]})
        _, excluded = self.excluded('agy_sonnet55_high')
        self.assertTrue(any('quota pool 3p-5h+3p-weekly' in e and self.MESSAGE in e for e in excluded), excluded)
        _, excluded = self.excluded('flash_high')
        self.assertFalse(any(e.startswith(provider_retry.EXCLUSION_PREFIX) for e in excluded), excluded)
        plan = allocator.plan(dict(self.task), self.usage, self.now, accounts=self.accounts)
        self.assertTrue(any(w.startswith('antigravity#3p-5h+3p-weekly: provider failure hold on this quota pool')
                            for w in plan['decision']['warnings']), plan['decision']['warnings'])

    def test_clearing_one_model_keeps_the_account_hold(self):
        # Review 2 R7: `hold --clear ACCOUNT/MODEL` is that model's hold only.
        import provider_retry
        self.scopes = ['account', 'model']
        provider_retry.record(self.other, self.stuck(self.now), dispatch_id='d-account')
        provider_retry.record(self.bundle, self.stuck(self.now), dispatch_id='d-model')
        self.assertEqual(set(provider_retry.active(now=self.now)), {'claude-lab', 'claude-lab/claude-sonnet-5-5'})
        self.assertTrue(provider_retry.clear_key('claude-lab/claude-sonnet-5-5'))
        self.assertEqual(set(provider_retry.active(now=self.now)), {'claude-lab'})
        self.assertFalse(provider_retry.clear_key('claude-lab/claude-opus-5-5'))   # the account hold is not that model's
        self.assertEqual(set(provider_retry.active(now=self.now)), {'claude-lab'})
        self.assertTrue(provider_retry.clear_key('claude-lab'))
        self.assertEqual(provider_retry.active(now=self.now), {})

    def test_the_clear_command_lifts_a_hold(self):
        import provider_retry
        self.scopes = ['account']
        provider_retry.record(self.bundle, self.stuck(self.now), dispatch_id='d-clear')
        self.assertFalse(provider_retry.clear_key('codex'))
        self.assertEqual(provider_retry.main(['--clear', 'claude-lab']), 0)
        self.assertEqual(provider_retry.active(now=self.now), {})

    def test_unknown_scope_widens_to_the_account_when_a_second_model_fails_the_same_way(self):
        import provider_retry
        at = self.now
        provider_retry.record(self.bundle, self.stuck(at), dispatch_id='d1')
        self.assertEqual(set(provider_retry.active(now=at)), {'claude-lab/claude-sonnet-5-5'})
        widened = provider_retry.record(self.other, self.stuck(at + timedelta(minutes=1)), dispatch_id='d2')
        self.assertEqual((widened['model'], widened['scope_source']), (None, 'widened'))
        self.assertEqual(widened['models'], ['claude-opus-5-5', 'claude-sonnet-5-5'])
        # Review 2 R2: two guesses are still guesses: a widened account hold backs off like a model hold.
        self.assertEqual(widened['retry_at'], (at + timedelta(minutes=1, seconds=120)).isoformat())
        self.assertFalse(provider_retry.account_scoped(widened))   # a widened guess keeps the short cap
        self.assertIn('next retry at', provider_retry.retry_text(widened))
        self.assertIn('claude-lab', provider_retry.active(now=at + timedelta(minutes=2)))
        self.assertNotIn('claude-lab', provider_retry.active(now=at + timedelta(days=1)))

    def test_a_transient_or_model_hold_never_widens_a_later_unknown_one(self):
        # Review F1: offline, opencode retries `fetch failed`; the classifier reads A as transient, then cannot be reached
        # for B (unknown). That must not become a permanent account hold.
        import provider_retry
        for first in ('transient', 'model'):
            with self.subTest(first=first):
                self.store.unlink(missing_ok=True)
                self.scopes = [first, 'unknown']
                provider_retry.record(self.bundle, self.stuck(self.now), dispatch_id=f'a-{first}')
                entry = provider_retry.record(self.other, self.stuck(self.now + timedelta(minutes=1)),
                                              dispatch_id=f'b-{first}')
                self.assertEqual((entry['model'], entry['scope_source']), ('claude-opus-5-5', 'unknown_default'))
                self.assertNotIn('claude-lab', provider_retry.active(now=self.now + timedelta(days=1)))

    def test_a_scope_the_classifier_names_is_not_widened(self):
        import provider_retry
        for second in ('model', 'transient'):
            with self.subTest(second=second):
                self.store.unlink(missing_ok=True)
                self.scopes = ['unknown', second]
                provider_retry.record(self.bundle, self.stuck(self.now), dispatch_id=f'a-{second}')
                entry = provider_retry.record(self.other, self.stuck(self.now), dispatch_id=f'b-{second}')
                self.assertEqual((entry['model'], entry['scope']), ('claude-opus-5-5', second))
                self.assertNotIn('claude-lab', provider_retry.active(now=self.now))

    def test_a_model_hold_backs_off_like_a_failing_usage_reading_and_the_provider_next_wins(self):
        import provider_retry
        import usage_core
        at, seen = self.now, []
        self.scopes = ['model'] * 5
        for index in range(5):
            entry = provider_retry.record(self.bundle, self.stuck(at), dispatch_id=f'd{index}')
            seconds = (provider_retry._time(entry['retry_at']) - at).total_seconds()
            seen.append(seconds)
            self.assertEqual(seconds, usage_core.failure_retry_seconds(index + 1, usage_core.IDLE_REFRESH_SECONDS))
            at = provider_retry._time(entry['retry_at'])
        self.assertEqual(seen, [120, 240, 480, 960, 1800])   # 2 min doubling, capped at the idle poll
        self.assertIsNone(provider_retry.record(self.bundle, self.stuck(at), dispatch_id='d0'))  # once per dispatch
        self.assertEqual(provider_retry.active(now=at + timedelta(seconds=1)), {})   # then the next roll re-probes it
        self.store.unlink()
        nxt = self.now + timedelta(hours=1)
        entry = provider_retry.record(self.bundle, self.stuck(self.now, next=nxt.isoformat()), dispatch_id='n1')
        self.assertEqual(entry['retry_at'], nxt.isoformat())

    def test_a_watcher_receipt_is_held_before_the_registry_observes_it(self):
        import provider_retry
        row = self.launched()
        folder = self.root / 'paseo-notifications'
        folder.mkdir()
        (folder / f"{row['dispatch_id']}.json").write_text(json.dumps({
            'dispatch_id': row['dispatch_id'], 'parent_id': 'parent-a', 'status': 'delivered',
            'terminal': self.stuck(self.now)}), encoding='utf-8')
        (folder / 'other.json').write_text(json.dumps({'dispatch_id': 'other', 'terminal': {'reason': 'finished'}}))
        written = provider_retry.ingest()
        self.assertEqual([(e['source'], e['message']) for e in written], [(row['dispatch_id'], self.MESSAGE)])
        self.assertEqual(provider_retry.ingest(), [])
        self.assertEqual(registry.inspect(row['dispatch_id'])['state'], 'launching')   # the registry decides its state

    def test_the_scope_comes_from_the_configured_classifier_and_a_silent_one_reads_as_unknown(self):
        import provider_retry
        import scorer_client
        import usage_reading
        asked = []   # the real classify_scope, with the classifier backend faked

        def run(scorer_type, instructions, text, schema, timeout, config, account=None, *, model=None):
            asked.append(text)
            return {'scope': 'account', 'reason': 'a free-usage quota shared by the free models',
                    'quota_exhausted': True, 'subscription_inactive': False, 'authentication_failed': False}, 'claude', 'haiku'
        with patch.object(scorer_client, 'scorer_accounts', return_value=['claude']), \
                patch.object(scorer_client, 'load_scorer_config', return_value={'scorer_type': 'claude_haiku_low'}), \
                patch.object(scorer_client, 'run_structured', side_effect=run):
            scope, meta = self.real_classify('opencode', 'opencode', 'glm-5.3-flash-free', self.V2_MESSAGE,
                                             'provider_turn_failed')
        self.assertEqual((scope, meta['source'], meta['quota_exhausted']), ('account', 'system_one', True))
        self.assertNotIn('subscription_inactive', meta)
        self.assertIn(self.V2_MESSAGE, asked[0])
        self.assertIn('provider_turn_failed', asked[0])
        with patch.object(scorer_client, 'scorer_accounts', return_value=['claude']), \
                patch.object(scorer_client, 'load_scorer_config', return_value={'scorer_type': 'claude_haiku_low'}), \
                patch.object(scorer_client, 'run_structured', return_value=({'scope': 'quota'}, 'claude', 'haiku')):
            self.assertEqual(self.real_classify('opencode', 'opencode', 'm', self.MESSAGE)[0], 'unknown')
        # An answer without its flags is no answer: unknown, with no flag (the degrade of every text question).
        with patch.object(scorer_client, 'scorer_accounts', return_value=['claude']),                 patch.object(scorer_client, 'load_scorer_config', return_value={'scorer_type': 'claude_haiku_low'}),                 patch.object(scorer_client, 'run_structured', return_value=({'scope': 'account', 'reason': 'r'}, 'claude', 'haiku')):
            scope, meta = self.real_classify('opencode', 'opencode', 'm', self.MESSAGE)
        self.assertEqual(scope, 'unknown')
        self.assertFalse(any(meta.get(flag) for flag in provider_retry.FLAGS))
        self.assertEqual(self.real_classify('opencode', 'opencode', 'm', None)[0], 'unknown')

    def test_late_watcher_terminal_after_live_error_observe_records_failure_once_and_replays_idempotently(self):
        """Rule: a bound live-observe error settlement without a watcher terminal admits one late failure receipt for
        the same launch (via finalize_dispatch, observe, or provider_retry.ingest), delegating latch/hold decisions to
        provider_retry's scope classification and keeping replays idempotent."""
        import provider_retry
        import quota_exhaustion
        notifications = self.root / 'paseo-notifications'
        notifications.mkdir(exist_ok=True)
        at = self.now + timedelta(seconds=15)
        terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                    'failure_code': 'provider_turn_failed', 'provider_message': self.FREE_LIMIT}

        # 1) Live-observe error without terminal, then late watcher receipt via finalize_dispatch -> quota latch once.
        self.scopes = [('account', {'quota_exhausted': True})]
        row = self.launched('late-finalize')
        registry.observe(row['dispatch_id'], self.snapshot(row), now=self.now)
        settled = registry.observe(row['dispatch_id'], self.snapshot(row, status='error', updatedAt=at.isoformat()),
                                   now=self.now + timedelta(seconds=16))
        self.assertEqual(settled['state'], 'failed')
        self.assertIsNone(settled.get('failure_code'))
        self.assertEqual(self.asked, [])
        (notifications / f"{row['dispatch_id']}.json").write_text(json.dumps({
            'dispatch_id': row['dispatch_id'], 'agent_id': settled['agent_id'],
            'bound_agent': {'id': settled['agent_id'], 'at': self.now.isoformat()},
            'terminal': terminal,
        }), encoding='utf-8')
        registry.finalize_dispatch(row['dispatch_id'], now=self.now + timedelta(seconds=20))
        self.assertEqual(len(self.asked), 1)
        windows = set(registry.bundle_windows(self.bundle, self.accounts)) or {quota_exhaustion.ALL}
        self.assertEqual(quota_exhaustion.exhausted_windows(self.bundle['account'], now=at, read_only=True), windows)
        self.assertEqual(provider_retry.active(now=at), {})
        # Replay across all three entry points must be idempotent.
        registry.finalize_dispatch(row['dispatch_id'], now=self.now + timedelta(seconds=25))
        registry.observe(row['dispatch_id'], self.snapshot(row, status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=26), terminal=terminal)
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(len(self.asked), 1)
        quota_exhaustion.clear(self.bundle['account'])

        # 2) Live-observe error without terminal, then late observe with terminal -> scope 'none' holds/latches nothing.
        self.scopes = ['none']
        row_none = self.launched('late-observe-none')
        registry.observe(row_none['dispatch_id'], self.snapshot(row_none, id='agent-none'), now=self.now)
        registry.observe(row_none['dispatch_id'],
                         self.snapshot(row_none, id='agent-none', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        registry.observe(row_none['dispatch_id'],
                         self.snapshot(row_none, id='agent-none', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=20), terminal=terminal)
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(provider_retry.active(now=at), {})
        self.assertEqual(quota_exhaustion.exhausted_windows(self.bundle['account'], now=at, read_only=True), set())
        registry.observe(row_none['dispatch_id'],
                         self.snapshot(row_none, id='agent-none', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=25), terminal=terminal)
        self.assertEqual(len(self.asked), 2)

        # 3) Live-observe error without terminal, then late provider_retry.ingest -> model hold once, replay empty.
        self.scopes = ['model']
        row_ingest = self.launched('late-ingest')
        registry.observe(row_ingest['dispatch_id'], self.snapshot(row_ingest, id='agent-ingest'), now=self.now)
        registry.observe(row_ingest['dispatch_id'],
                         self.snapshot(row_ingest, id='agent-ingest', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        (notifications / f"{row_ingest['dispatch_id']}.json").write_text(json.dumps({
            'dispatch_id': row_ingest['dispatch_id'], 'agent_id': 'agent-ingest',
            'bound_agent': {'id': 'agent-ingest', 'at': self.now.isoformat()},
            'terminal': {**terminal, 'provider_message': self.V2_MESSAGE},
        }), encoding='utf-8')
        written = provider_retry.ingest(notifications=notifications, accounts=self.accounts)
        self.assertEqual([entry['source'] for entry in written], [row_ingest['dispatch_id']])
        self.assertEqual(set(provider_retry.active(now=at)), {f"{self.bundle['account']}/{self.bundle['model']}"})
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(len(self.asked), 3)

    def test_late_watcher_terminal_is_refused_for_canceled_taken_over_wrong_agent_or_pre_launch(self):
        """Rule: late failure backfill never admits canceled dispatches, workers taken over by a new turn or later
        dispatch, mismatched agent IDs, or terminals predating launched_at."""
        import provider_retry
        notifications = self.root / 'paseo-notifications'
        notifications.mkdir(exist_ok=True)
        at = self.now + timedelta(seconds=15)
        terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                    'failure_code': 'provider_turn_failed', 'provider_message': self.V2_MESSAGE}

        def write_receipt(dispatch_id, agent_id, term=terminal):
            (notifications / f'{dispatch_id}.json').write_text(json.dumps({
                'dispatch_id': dispatch_id, 'agent_id': agent_id,
                'bound_agent': {'id': agent_id, 'at': self.now.isoformat()},
                'terminal': term,
            }), encoding='utf-8')

        # 1) Canceled dispatch.
        row_cancel = self.launched('late-canceled')
        registry.observe(row_cancel['dispatch_id'], self.snapshot(row_cancel, id='agent-cancel', status='closed'),
                         now=self.now + timedelta(seconds=5))
        write_receipt(row_cancel['dispatch_id'], 'agent-cancel')
        registry.observe(row_cancel['dispatch_id'], self.snapshot(row_cancel, id='agent-cancel', status='closed'),
                         now=self.now + timedelta(seconds=20), terminal=terminal)
        registry.finalize_dispatch(row_cancel['dispatch_id'], now=self.now + timedelta(seconds=21))
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(self.asked, [])

        # 2) Terminal predating launched_at.
        row_old = self.launched('late-prelaunch')
        registry.observe(row_old['dispatch_id'], self.snapshot(row_old, id='agent-old'), now=self.now)
        registry.observe(row_old['dispatch_id'],
                         self.snapshot(row_old, id='agent-old', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        stale = {**terminal, 'at': (self.now - timedelta(seconds=1)).isoformat()}
        write_receipt(row_old['dispatch_id'], 'agent-old', term=stale)
        registry.observe(row_old['dispatch_id'],
                         self.snapshot(row_old, id='agent-old', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=20), terminal=stale)
        registry.finalize_dispatch(row_old['dispatch_id'], now=self.now + timedelta(seconds=21))
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(self.asked, [])

        # 3) Wrong agent_id (both on live observe and on receipt file).
        row_agent = self.launched('late-wrong-agent')
        registry.observe(row_agent['dispatch_id'], self.snapshot(row_agent, id='agent-real'), now=self.now)
        registry.observe(row_agent['dispatch_id'],
                         self.snapshot(row_agent, id='agent-real', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        with self.assertRaisesRegex(registry.Refused, 'Host agent ID mismatch'):
            registry.observe(row_agent['dispatch_id'],
                             self.snapshot(row_agent, id='agent-other', status='error', updatedAt=at.isoformat()),
                             now=self.now + timedelta(seconds=20), terminal=terminal)
        write_receipt(row_agent['dispatch_id'], 'agent-other')
        registry.finalize_dispatch(row_agent['dispatch_id'], now=self.now + timedelta(seconds=21))
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(self.asked, [])

        # 4a) Taken over by a manual new turn (agent_resumed).
        row_resumed = self.launched('late-resumed')
        registry.observe(row_resumed['dispatch_id'], self.snapshot(row_resumed, id='agent-resumed'), now=self.now)
        registry.observe(row_resumed['dispatch_id'],
                         self.snapshot(row_resumed, id='agent-resumed', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        write_receipt(row_resumed['dispatch_id'], 'agent-resumed')
        # A running snapshot on the same agent is a new turn taking over the worker.
        registry.observe(row_resumed['dispatch_id'],
                         self.snapshot(row_resumed, id='agent-resumed', status='running',
                                       updatedAt=(self.now + timedelta(seconds=18)).isoformat()),
                         now=self.now + timedelta(seconds=20), terminal=terminal)
        registry.finalize_dispatch(row_resumed['dispatch_id'], now=self.now + timedelta(seconds=21))
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(self.asked, [])

        # 4b) Taken over by a later dispatch on the same agent_id.
        row_super = self.launched('late-superseded')
        registry.observe(row_super['dispatch_id'], self.snapshot(row_super, id='agent-super'), now=self.now)
        registry.observe(row_super['dispatch_id'],
                         self.snapshot(row_super, id='agent-super', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        next_task = {**self.task, 'task_id': 'late-superseded-next'}
        next_dec = self.issue(task=next_task)
        next_row = registry.prepare(next_dec['decision_id'], next_task, self.launch, self.usage,
                                    accounts=self.accounts, now=self.now + timedelta(seconds=18),
                                    resume_agent_id='agent-super')
        registry.claim(next_row['request'], now=self.now + timedelta(seconds=18))
        write_receipt(row_super['dispatch_id'], 'agent-super')
        registry.finalize_dispatch(row_super['dispatch_id'], now=self.now + timedelta(seconds=21))
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(self.asked, [])
        self.assertEqual(provider_retry.active(now=at), {})

    def test_has_later_dispatch_fails_closed_under_sqlite_lock_contention(self):
        """Rule: when the registry SQLite file is locked by an exclusive writer, has_later_dispatch must fail closed
        (True) rather than returning False and letting a superseded dispatch backfill a provider failure."""
        import sqlite3
        import provider_retry
        notifications = self.root / 'paseo-notifications'
        notifications.mkdir(exist_ok=True)
        at = self.now + timedelta(seconds=15)
        terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                    'failure_code': 'provider_turn_failed', 'provider_message': self.V2_MESSAGE}

        row_a = self.launched('lock-superseded')
        registry.observe(row_a['dispatch_id'], self.snapshot(row_a, id='agent-lock'), now=self.now)
        registry.observe(row_a['dispatch_id'],
                         self.snapshot(row_a, id='agent-lock', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        next_task = {**self.task, 'task_id': 'lock-superseded-next'}
        next_dec = self.issue(task=next_task)
        next_row = registry.prepare(next_dec['decision_id'], next_task, self.launch, self.usage,
                                    accounts=self.accounts, now=self.now + timedelta(seconds=18),
                                    resume_agent_id='agent-lock')
        registry.claim(next_row['request'], now=self.now + timedelta(seconds=18))
        settled_a = registry.inspect(row_a['dispatch_id'])
        (notifications / f"{row_a['dispatch_id']}.json").write_text(json.dumps({
            'dispatch_id': row_a['dispatch_id'], 'agent_id': 'agent-lock',
            'bound_agent': {'id': 'agent-lock', 'at': self.now.isoformat()},
            'terminal': terminal,
        }), encoding='utf-8')

        lock_conn = sqlite3.connect(registry.db_path(), isolation_level=None)
        try:
            lock_conn.execute('PRAGMA locking_mode=EXCLUSIVE')
            lock_conn.execute('BEGIN EXCLUSIVE')
            lock_conn.execute('SELECT 1 FROM dispatches LIMIT 1').fetchone()
            self.assertTrue(registry.has_later_dispatch(settled_a))
            with patch.object(registry, 'inspect', return_value=settled_a):
                self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
                self.assertIsNone(registry.classify_provider_failure(row_a['dispatch_id'], terminal))
        finally:
            if lock_conn.in_transaction:
                lock_conn.execute('ROLLBACK')
            lock_conn.close()
        self.assertEqual(self.asked, [])
        self.assertEqual(provider_retry.active(now=at), {})

    def test_resumed_at_blocks_late_terminal_when_no_pending_fallback_exists(self):
        """Rule: when a failed live-observe dispatch with no pending fallback is resumed by a new turn, its last failed
        event still carries HOST_ERROR_KIND, so resumed_at alone must block late failure backfill."""
        import provider_retry
        notifications = self.root / 'paseo-notifications'
        notifications.mkdir(exist_ok=True)
        at = self.now + timedelta(seconds=15)
        terminal = {'reason': 'error', 'status': 'error', 'attentionReason': 'error', 'at': at.isoformat(),
                    'failure_code': 'provider_turn_failed', 'provider_message': self.V2_MESSAGE}

        row = self.launched('resumed-no-pending-fallback')
        registry.observe(row['dispatch_id'], self.snapshot(row, id='agent-resumed-clean'), now=self.now)
        registry.observe(row['dispatch_id'],
                         self.snapshot(row, id='agent-resumed-clean', status='error', updatedAt=at.isoformat()),
                         now=self.now + timedelta(seconds=16))
        with registry.transaction() as conn:
            stored = registry.get(conn, 'dispatches', row['dispatch_id'])
            stored['fallback'] = {'state': 'final', 'outcome': {'result': 'exhausted', 'next_action': 'done'}}
            registry.save(conn, stored)
        registry.observe(row['dispatch_id'],
                         self.snapshot(row, id='agent-resumed-clean', status='running',
                                       updatedAt=(self.now + timedelta(seconds=18)).isoformat()),
                         now=self.now + timedelta(seconds=20))
        after_resume = registry.inspect(row['dispatch_id'])
        self.assertTrue(after_resume.get('resumed_at'))
        last_failed = next(e for e in reversed(after_resume['events']) if e.get('state') == 'failed')
        self.assertEqual(last_failed.get('kind'), registry.HOST_ERROR_KIND)
        (notifications / f"{row['dispatch_id']}.json").write_text(json.dumps({
            'dispatch_id': row['dispatch_id'], 'agent_id': 'agent-resumed-clean',
            'bound_agent': {'id': 'agent-resumed-clean', 'at': self.now.isoformat()},
            'terminal': terminal,
        }), encoding='utf-8')
        registry.finalize_dispatch(row['dispatch_id'], now=self.now + timedelta(seconds=21))
        self.assertEqual(provider_retry.ingest(notifications=notifications, accounts=self.accounts), [])
        self.assertEqual(self.asked, [])
        self.assertEqual(provider_retry.active(now=at), {})


class LiveModelCheckTests(unittest.TestCase):
    """2026-11-10: `roll` picked `argon_high` (`antigravity-resilient/gemini-4-argon-high`) when Antigravity offered only
    six starter models; Paseo rejected it at launch with `INVALID_MODEL`. Candidate providers' live model lists are read
    before ranking, cached briefly, and matched structurally by exact `id` and Paseo `aliases`."""
    setUp_dispatch, snapshot = DispatchTests.setUp, DispatchTests.snapshot
    issue, prepare = DispatchTests.issue, DispatchTests.prepare
    brief = RollTests.brief

    def setUp(self):
        import live_models
        import provider_retry
        self.setUp_dispatch()
        self.accounts['accounts']['antigravity']['plan'] = 'pro'     # a plan with a cited community capacity
        for bid, bundle in self.accounts['accounts']['antigravity']['bundles'].items():
            bundle['disabled'] = bundle.get('disabled', False) or bid.startswith('agy_opus')    # Argon is the creativity pick under test
        self.live_store = self.root / live_models.FILE
        self.retry_store = self.root / provider_retry.FILE
        self.latch_store = self.root / 'model-unavailable.json'
        env = patch.dict(os.environ, {
            'AGENTCOMPASS_LIVE_MODELS': str(self.live_store),
            'ROUTER_PROVIDER_RETRY': str(self.retry_store),
            'ROUTER_MODEL_LATCH': str(self.latch_store),
            'ROUTER_STATE_DIR': str(self.root),
        })
        env.start()
        self.addCleanup(env.stop)
        self.creates, self.choices, self.fetched_providers = [], [], []
        self.usage['accounts']['antigravity'] = {
            'status': 'fresh',
            'fetched_at': self.now.isoformat(),
            'windows': [
                {
                    'id': wid,
                    'used_pct': 100 - rem,
                    'remaining_pct_before_reset': rem,
                    'resets_at': (self.now + timedelta(hours=hours)).isoformat(),
                    'seconds_until_reset': hours * 3600,
                }
                for wid, rem, hours in [
                    ('gemini-5h', 90, 4.0),
                    ('gemini-weekly', 95, 120.0),
                    ('3p-5h', 90, 4.0),
                    ('3p-weekly', 95, 120.0),
                ]
            ],
        }
        # Task where `argon_high` wins when offered, and the next candidate wins in the same roll when excluded.
        self.creative_task = {
            'id': 'creative-task',
            'task_id': 'creative-task',
            'work_kind': 'creative_ideation',
            'difficulty': 'frontier',
            'expected_hours': 0.5,
            'needs': {'local_only': True},
            'profile': profile(work_kind='creative_ideation', primary_level=3,
                               access='read-only', local_only=True, expected_hours=0.5,
                               axis_demand={'creativity': 3, 'coding': 0, 'aesthetics': 0, 'tool_operation': 0}),
        }
        self.live_providers = {
            'antigravity-resilient': {
                'ok': True,
                'status': 'ready',
                'models': [
                    {'id': 'gemini-3.8-flash', 'thinkingOptionIds': ['low', 'medium', 'high'],
                     'aliases': ['gemini-3.8-flash-low', 'gemini-3.8-flash-medium', 'gemini-3.8-flash-high']},
                    {'id': 'claude-sonnet-4-6'},
                    {'id': 'claude-opus-4-6-thinking'},
                    {'id': 'gpt-oss-120b-medium'},
                ],
            },
            'claude-lab': {
                'ok': True,
                'status': 'ready',
                'models': [
                    {'id': 'claude-opus-5-5', 'aliases': ['claude-opus-5-5[1m]']},
                    {'id': 'claude-sonnet-5-5', 'aliases': ['claude-sonnet-5-5[1m]']},
                    {'id': 'claude-fable-5-1'},
                ],
            },
            'codex': {
                'ok': True,
                'status': 'ready',
                'models': [
                    {'id': 'gpt-6.1-sol'},
                    {'id': 'gpt-6-astra'},
                ],
            },
            'pi': {
                'ok': True,
                'status': 'ready',
                'models': [
                    {'id': 'openai-codex/gpt-6.1-sol'},
                    {'id': 'openai-codex/gpt-6-astra'},
                ],
            },
        }

    def fetch_live(self, providers, cwd=None, timeout=10):
        self.fetched_providers.append(list(providers))
        return {
            'ok': True,
            'fetched_at': self.now.isoformat(),
            'providers': {p: self.live_providers[p] for p in providers if p in self.live_providers},
        }

    def host(self, request):
        if request['operation'] == 'create':
            self.creates.append(request['request']['provider'])
            return {
                'ok': True,
                'sent': True,
                'agent': started(request),
                'completion_notification': {'status': 'watching', 'pid': 123},
            }
        return {'ok': True, 'agent': None, 'creation': None}

    def roll(self, host=None, task=None):
        import argparse
        import roll
        active_task = dict(task or self.creative_task)
        brief = self.root / 'task.md'
        brief.write_bytes(self.brief.encode('utf-8'))
        args = argparse.Namespace(
            brief=brief, file=[], apply_to=None, local_only=None, hours=0.5, title=None,
            workspace=None, task_id=f'live-task-{len(self.choices)}', wait=0, parent_id=None, parent_host=None,
            parent_address=None, provider=None, model=None, effort=None, basis=None, usage_cache=None, dry_run=False,
            verbose=False, task=None, new_worker=True, resume=None, fast=False, keep_whole=None, access=None,
            allow_concurrent=None, account=None,
        )

        def plan_stage(document, _):
            planned = allocator.plan(dict(active_task), self.usage, self.now, accounts=self.accounts)
            self.choices.append(planned['choice'])
            return dict(planned, **registry.issue(planned, document['task'], self.now)), 0

        judge = planning_judge(plan_stage)
        self.enterContext(fake_owners(self))
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a', 'ROUTER_PARENT_AGENT_ID': ''}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'worker-prompts'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'roll-results'), \
                patch.object(flow, 'paseo_reachable', return_value=True), \
                patch.object(flow, 'host_call', host or self.host), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts):
            return roll.run(args, judge)

    def test_a_named_route_on_an_account_out_of_automatic_routing_reads_its_live_list_and_only_then(self):
        # Rule (router-internals.md, Pins): "the provider no longer offers this model" is a fact and refuses a named route
        # on any account. An account out of automatic routing is not polled by a plan; its live list is read when a
        # named route or an explicit resume names it.
        import host_policy
        import live_models
        self.live_providers['claude-lab']['models'] = [m for m in self.live_providers['claude-lab']['models']
                                                       if m['id'] != 'claude-sonnet-5-5']
        for allowed in ([a for a in self.accounts['accounts'] if a != 'claude-lab'], list(self.accounts['accounts'])):
            live_models.invalidate()
            self.fetched_providers.clear()
            task = dict(self.task, task_id=f'named-{len(allowed)}')
            with patch.object(host_policy, 'load_policy', return_value={'allowed_accounts': allowed}), \
                    patch.object(live_models, 'fetch_from_paseo', side_effect=self.fetch_live):
                allocator.plan(dict(task), self.usage, self.now, accounts=self.accounts)
                polled = {p for batch in self.fetched_providers for p in batch}
                self.assertEqual('claude-lab' in polled, 'claude-lab' in allowed, self.fetched_providers)
                named = self.issue(task=task, stage='record', choice='constraint', constraint='user_override',
                                   basis='User named it')
                with self.assertRaisesRegex(registry.RouteFactRefused, 'provider no longer offers claude-sonnet-5-5'):
                    self.prepare(named, task=task)

    def test_a_named_route_on_an_unchecked_model_launches_and_reads_the_live_list_a_plan_does_not(self):
        # Amendment 2 (router-internals.md, Pins): the checkbox is a preference. A route the user named (user_override)
        # starts on an unchecked model; a plan decision on it is refused; and "the provider no longer offers this model"
        # still refuses the named route, from the named account's live list even when every bundle on it is unchecked.
        import live_models
        for bundle in self.accounts['accounts']['claude-lab']['bundles'].values():
            bundle['disabled'] = True
        for offered in (True, False):
            live_models.invalidate()
            self.fetched_providers.clear()
            if not offered:
                self.live_providers['claude-lab']['models'] = [
                    m for m in self.live_providers['claude-lab']['models'] if m['id'] != 'claude-sonnet-5-5']
            task = dict(self.task, task_id=f'unchecked-{offered}')
            with self.subTest(offered=offered), \
                    patch.object(live_models, 'fetch_from_paseo', side_effect=self.fetch_live):
                with self.assertRaisesRegex(registry.CapacityChanged, 'unchecked in model management'):
                    self.prepare(self.issue(task=task), task=task)
                named = self.issue(task=task, stage='record', choice='constraint', constraint='user_override',
                                   basis='User named it')
                if offered:
                    self.assertEqual(self.prepare(named, task=task)['bundle']['bundle_id'], 'lab_sonnet55_high')
                else:
                    with self.assertRaisesRegex(registry.RouteFactRefused, 'provider no longer offers claude-sonnet-5-5'):
                        self.prepare(named, task=task)
                self.assertIn('claude-lab', {p for batch in self.fetched_providers for p in batch})

    def test_a_bundle_missing_from_the_live_list_is_excluded_with_reason_and_the_next_one_launches_in_the_same_roll(self):
        import live_models
        # Without live filtering (when gemini-4-argon IS offered), argon_high wins a creativity-heavy task.
        full_providers = copy.deepcopy(self.live_providers)
        full_providers['antigravity-resilient']['models'].append({'id': 'gemini-4-argon'})
        with patch.object(live_models, 'fetch_from_paseo', side_effect=lambda provs, **kw: {
            'ok': True, 'fetched_at': self.now.isoformat(), 'providers': {p: full_providers[p] for p in provs}
        }):
            baseline = allocator.plan(dict(self.creative_task), self.usage, self.now, accounts=self.accounts)
        winner = baseline['choice']     # whichever bundle wins with the full list; the incident list must move off it
        self.assertNotIn(winner, (None, 'none'))
        live_models.invalidate()

        # Incident reproduction: antigravity-resilient offers only the 6 starter models (no gemini-4-argon).
        with patch.object(live_models, 'fetch_from_paseo', side_effect=self.fetch_live):
            result, code = self.roll()
            self.assertEqual((result['status'], code), ('launched', 0))
            self.assertNotEqual(self.choices[0], winner)
            self.assertEqual(len(self.creates), 1)
            self.assertNotEqual(self.creates[0], 'antigravity-resilient/gemini-4-argon')
            self.assertTrue(
                any('provider no longer offers gemini-4-argon' in w for w in result.get('warnings') or ()),
                result,
            )
            # Both plan and prepare inside the roll shared the 60s cache, so Paseo was queried only once.
            self.assertEqual(len(self.fetched_providers), 1)
            plan = allocator.plan(dict(self.creative_task), self.usage, self.now, accounts=self.accounts)
            self.assertEqual(len(self.fetched_providers), 1)
            argon_row = next(c for c in plan['ranking'] if c['id'] == 'argon_high')
            self.assertIn('provider no longer offers gemini-4-argon', argon_row['excluded'])
            flash_row = next(c for c in plan['ranking'] if c['id'] == 'flash_high')
            self.assertNotIn('provider no longer offers gemini-3.8-flash', flash_row['excluded'])
            # Past the 60s TTL, the cache refreshes.
            allocator.plan(dict(self.creative_task), self.usage,
                           self.now + timedelta(seconds=live_models.TTL_SECONDS + 1), accounts=self.accounts)
            self.assertEqual(len(self.fetched_providers), 2)

    def test_an_unreadable_live_list_does_not_exclude_and_surfaces_model_list_unavailable_plus_invalid_model_latch(self):
        import live_models
        import model_latch
        import provider_retry
        # 1. Paseo down / unreachable when reading models: do not exclude argon_high; surface "model list unavailable".
        with patch.object(live_models, 'fetch_from_paseo', return_value={'ok': False, 'error': 'host_connection_failed'}):
            plan = allocator.plan(dict(self.creative_task), self.usage, self.now, accounts=self.accounts)
            self.assertEqual(plan['choice'], 'argon_high')
            argon_row = next(c for c in plan['ranking'] if c['id'] == 'argon_high')
            self.assertEqual(argon_row['excluded'], [])
            self.assertTrue(
                any('model list unavailable' in w for w in plan['decision'].get('warnings') or ()),
                plan['decision'],
            )
        live_models.invalidate()

        # 2. Provider disabled in Paseo: do not exclude on live-model basis; surface "model list unavailable".
        disabled_providers = copy.deepcopy(self.live_providers)
        disabled_providers['antigravity-resilient'] = {
            'ok': False, 'status': 'disabled', 'error': 'provider_disabled', 'models': []
        }
        with patch.object(live_models, 'fetch_from_paseo', side_effect=lambda provs, **kw: {
            'ok': True, 'fetched_at': self.now.isoformat(), 'providers': {p: disabled_providers[p] for p in provs}
        }):
            plan2 = allocator.plan(dict(self.creative_task), self.usage, self.now, accounts=self.accounts)
            self.assertEqual(plan2['choice'], 'argon_high')
            self.assertTrue(
                any('antigravity (antigravity-resilient): model list unavailable (provider_disabled)' in w
                    for w in plan2['decision'].get('warnings') or ()),
                plan2['decision'],
            )
        live_models.invalidate()

        # 3. Fallback when the live list was unreadable and launch fails with INVALID_MODEL: one mechanism, the
        # existing model latch, holds only that model (no provider_retry hold) and gives one warning on the next roll.
        def reject_argon(request):
            if request['operation'] == 'create' and request['request']['provider'] == 'antigravity-resilient/gemini-4-argon':
                self.creates.append(request['request']['provider'])
                return {'ok': False, 'sent': False, 'error': 'host_creation_failed',
                        'failure_class': 'model_unavailable', 'failure_code': 'INVALID_MODEL'}
            return self.host(request)

        with patch.object(live_models, 'fetch_from_paseo', return_value={'ok': False, 'error': 'host_connection_failed'}):
            first, code1 = self.roll(host=reject_argon)
            # The same roll goes on to the next candidate (2026-11-10).
            self.assertEqual((first['status'], code1), ('launched', 0))
            self.assertEqual(self.creates[0], 'antigravity-resilient/gemini-4-argon')
            self.assertEqual(len(self.creates), 2)
            self.assertNotEqual(self.choices[1], 'argon_high')
            self.assertIn('INVALID_MODEL', first['attempts'][0])
            self.assertEqual(set(model_latch.active(now=self.now)), {'antigravity/gemini-4-argon'})
            self.assertEqual(provider_retry.active(now=self.now), {})
            # The refusal invalidated the cached list, so the relaunch's plan read it again.
            reread = json.loads(self.live_store.read_text(encoding='utf-8'))['providers']['antigravity-resilient']
            self.assertEqual(reread['error'], 'host_connection_failed')
        # The refused model is now also missing from the live list: still one warning line for it.
        with patch.object(live_models, 'fetch_from_paseo', side_effect=self.fetch_live):
            second, code2 = self.roll(host=reject_argon)
            self.assertEqual((second['status'], code2), ('launched', 0))
            self.assertNotEqual(self.choices[2], 'argon_high')
            plan = allocator.plan(dict(self.creative_task), self.usage, self.now, accounts=self.accounts)
            lines = [w for w in plan['decision'].get('warnings') or () if 'gemini-4-argon' in w]
            self.assertEqual(len(lines), 1, lines)

    def test_a_provider_paseo_does_not_know_gives_no_warning_and_no_exclusion(self):
        """llmproxy (LiteLLM, harness codex) is not a Paseo provider: the bridge answers `unknown_provider`."""
        import live_models
        providers = copy.deepcopy(self.live_providers)
        providers['antigravity-resilient'] = {'ok': False, 'status': 'unknown_provider', 'error': 'unknown_provider',
                                              'models': []}
        with patch.object(live_models, 'fetch_from_paseo', side_effect=lambda provs, **kw: {
                'ok': True, 'providers': {p: providers[p] for p in provs if p in providers}}):
            plan = allocator.plan(dict(self.creative_task), self.usage, self.now, accounts=self.accounts)
        self.assertEqual(plan['choice'], 'argon_high')
        self.assertFalse([w for w in plan['decision'].get('warnings') or () if 'model list' in w or 'no longer' in w])
        self.assertIsNone(live_models.unavailable_detail(providers['antigravity-resilient']))

    def test_cache_writes_merge_under_the_lock_and_respect_a_later_invalidation(self):
        """Review 2026-11-10: a refresh wrote its whole read-time snapshot back, losing a concurrent refresh of another
        provider and an invalidation made during its fetch."""
        import live_models
        entry = lambda mid: {'ok': True, 'models': [{'id': mid}]}
        live_models.load_or_refresh(['x'], fetch=lambda provs: {'ok': True, 'providers': {'x': entry('x1')}})

        def slow_a(provs):
            # While A fetches: B refreshes another provider, and x is invalidated.
            live_models.load_or_refresh(['b'], fetch=lambda p: {'ok': True, 'providers': {'b': entry('b1')}})
            live_models.invalidate('x')
            return {'ok': True, 'providers': {'a': entry('a1'), 'x': entry('x2')}}

        answer = live_models.load_or_refresh(['a', 'x'], force=True, fetch=slow_a)
        self.assertEqual(set(answer['providers']), {'a', 'x'})  # this call still answers with what it read
        stored = json.loads(self.live_store.read_text(encoding='utf-8'))['providers']
        self.assertEqual(set(stored), {'a', 'b'})  # b survives; x stays evicted until the next refresh
        live_models.load_or_refresh(['x'], fetch=lambda provs: {'ok': True, 'providers': {'x': entry('x3')}})
        stored = json.loads(self.live_store.read_text(encoding='utf-8'))['providers']
        self.assertEqual(stored['x']['models'], [{'id': 'x3'}])

    def test_an_invalidation_before_any_cache_file_still_beats_an_in_flight_refresh(self):
        """Review round 2: with no cache file yet, invalidate() returned early, so a refresh already fetching wrote the
        evicted list back."""
        import live_models
        entry = lambda mid: {'ok': True, 'models': [{'id': mid}]}
        self.assertFalse(self.live_store.exists())

        def slow(provs):
            live_models.invalidate()  # INVALID_MODEL arrives while this fetch is in flight
            return {'ok': True, 'providers': {'x': entry('x-old')}}

        live_models.load_or_refresh(['x'], force=True, fetch=slow)
        stored = json.loads(self.live_store.read_text(encoding='utf-8'))['providers']
        self.assertNotIn('x', stored)

    def test_a_bundle_the_user_disabled_gives_no_live_list_warning(self):
        """Review round 2: an unchecked bundle is `disabled: True` at runtime; a provider dropping its model must not
        warn on every plan."""
        import live_models
        accounts = copy.deepcopy(self.accounts)
        live_doc = {'providers': copy.deepcopy(self.live_providers)}
        self.assertTrue(any('gemini-4-argon' in w for w in live_models.warnings(live_doc, accounts)))
        accounts['accounts']['antigravity']['bundles']['argon_high']['disabled'] = True
        self.assertFalse(any('gemini-4-argon' in w for w in live_models.warnings(live_doc, accounts)))

    def test_structural_model_id_and_paseo_alias_matching(self):
        import live_models
        claude_entry = {
            'ok': True,
            'status': 'ready',
            'models': [
                {'id': 'claude-fable-5', 'aliases': ['claude-fable-5[1m]'], 'label': 'Fable 5'},
                {'id': 'claude-opus-5-5', 'aliases': ['claude-opus-5-5[1m]'], 'label': 'Opus 5.5'},
            ],
        }
        # Exact id match.
        self.assertTrue(live_models.offers_model('claude', 'claude-fable-5', claude_entry))
        self.assertTrue(live_models.offers_model('claude', 'claude/claude-fable-5', claude_entry))
        # Paseo alias match.
        self.assertTrue(live_models.offers_model('claude', 'claude-fable-5[1m]', claude_entry))
        self.assertTrue(live_models.offers_model('claude', 'claude/claude-fable-5[1m]', claude_entry))
        # Prefix normalization on provider-scoped model ids (e.g. opencode/deepseek-v4.1-flash-free).
        opencode_entry = {'ok': True, 'status': 'ready', 'models': [{'id': 'opencode/deepseek-v4.1-flash-free'}]}
        self.assertTrue(live_models.offers_model('opencode', 'opencode/deepseek-v4.1-flash-free', opencode_entry))
        self.assertTrue(live_models.offers_model('opencode', 'deepseek-v4.1-flash-free', opencode_entry))
        # No substring, prefix, or family-keyword matching: gemini-4-argon-high is not matched by gemini-4-argon-low.
        agy_entry = {'ok': True, 'status': 'ready', 'models': [{'id': 'gemini-4-argon-low'}, {'id': 'gemini-4-argon'}]}
        self.assertFalse(live_models.offers_model('antigravity-resilient', 'gemini-4-argon-high', agy_entry))
        self.assertFalse(live_models.offers_model('claude', 'claude-fable-5-1', claude_entry))



class ContinuationRollTests(unittest.TestCase):
    setUp = DispatchTests.setUp
    issue = DispatchTests.issue
    snapshot = DispatchTests.snapshot

    def _setup_paseo_env(self, force_bundle=None):
        import allocator
        import roll
        operations = []
        active_labels = {}
        active_model = self.bundle['model']
        created_seq = 0

        def host(request):
            nonlocal created_seq, active_model
            op = request['operation']
            if op == 'workspace_agents':
                return {'ok': True, 'placeable': True, 'agents': []}
            operations.append((op, request.get('agent_id')))
            if op in ('create', 'resume'):
                active_labels.clear()
                active_labels.update(request['request']['labels'])
                _, _, req_model = str(request['request'].get('provider', '')).partition('/')
                if req_model:
                    active_model = req_model
                if op == 'create':
                    created_seq += 1
                aid = request.get('agent_id') or f'agent-ws{created_seq}'
                return {'ok': True, 'agent': dict(self.snapshot(
                    {'request': request['request']}, status='running', id=aid), model=active_model)}
            aid = request.get('agent_id') or f'agent-ws{created_seq}'
            return {'ok': True, 'agent': dict(self.snapshot(
                {'request': {'labels': dict(active_labels)}},
                status='idle', attentionReason='finished', id=aid), model=active_model)}

        def real_plan_stage(document, _):
            task = dict(document['task'])
            task.setdefault('work_kind', 'code_implementation')
            task.setdefault('difficulty', 'hard')
            planned = allocator.plan(task, self.usage, self.now, accounts=self.accounts)
            if force_bundle:
                bid, b = force_bundle
                planned = dict(planned, choice=bid, selected_bundle=dict(b, bundle_id=bid))
            res = dict(planned, stage='plan', _allocation_task=task)
            res.update(registry.issue(res, document['task'], self.now, allocation_task=task))
            return res, 0

        return operations, host, roll_judge(self, real_plan_stage), roll

    def test_same_workspace_idle_worker_resumes_and_other_workspace_does_not(self):
        import argparse
        import roll
        ws1 = self.root / 'ws1'
        ws2 = self.root / 'ws2'
        ws1.mkdir()
        ws2.mkdir()
        b1 = self.root / 'b1.md'
        b2 = self.root / 'b2.md'
        b3 = self.root / 'b3.md'
        b1.write_text('# Initial task in ws1\n', encoding='utf-8')
        b2.write_text('# Unrelated task in ws2\n', encoding='utf-8')
        b3.write_text('# Follow-up task in ws1\n', encoding='utf-8')
        operations, host, judge, _ = self._setup_paseo_env()
        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only=None, keep_whole=None,
                         hours=0.5, title=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=True, fast=False,
                         resume=None, new_worker=False)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(flow, 'host_call', host):
            res1, code1 = roll.run(argparse.Namespace(brief=b1, workspace=str(ws1), **base_args), judge)
            self.assertEqual((code1, res1['launched'], res1['worker']['agent_id']), (0, True, 'agent-ws1'))

            # Unrelated idle worker in ws1 is NOT auto-resumed when rolling in ws2
            operations.clear()
            res2, code2 = roll.run(argparse.Namespace(brief=b2, workspace=str(ws2), **base_args), judge)
            self.assertEqual((code2, res2['launched']), (0, True))
            self.assertEqual(operations[0][0], 'create')
            self.assertFalse(res2['worker'].get('resumed', False))

            # New brief in ws1 auto-resumes agent-ws1
            operations.clear()
            res3, code3 = roll.run(argparse.Namespace(brief=b3, workspace=str(ws1), **base_args), judge)
            self.assertEqual((code3, res3['launched']), (0, True))
            self.assertEqual(operations[0], ('resume', 'agent-ws1'))
            self.assertTrue(res3['worker'].get('resumed'))

    def test_gated_worker_is_never_resumed_and_explicit_resume_refuses_structured(self):
        import argparse
        import roll
        import turn_refusal
        ws1 = self.root / 'ws-gated'
        ws1.mkdir()
        b1 = self.root / 'g1.md'
        b2 = self.root / 'g2.md'
        b1.write_text('# First task\n', encoding='utf-8')
        b2.write_text('# Second task\n', encoding='utf-8')
        operations, host, judge, _ = self._setup_paseo_env()
        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only=None, keep_whole=None,
                         hours=0.5, title=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                         resume=None, new_worker=False)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(flow, 'host_call', host):
            roll.run(argparse.Namespace(brief=b1, workspace=str(ws1), **base_args), judge)
            operations.clear()
            with patch.object(turn_refusal, 'gate_refusal', return_value='account claude-lab is disabled'):
                # Explicit --resume on a gated worker returns structured blocked result (not ValueError)
                res_gated, code_gated = roll.run(
                    argparse.Namespace(brief=b2, workspace=str(ws1), **{**base_args, 'resume': 'agent-ws1'}), judge)
                self.assertEqual((code_gated, res_gated['status'], res_gated['cause']), (2, 'blocked', 'resume_worker_gated'))
                self.assertIn('cannot take a new turn', res_gated['next_action'])
                # Auto-match also skips gated workers
                self.assertIsNone(roll.match_reusable_worker(
                    argparse.Namespace(new_worker=False, resume=None, task_id=None, workspace=str(ws1)),
                    {'task_id': 't-other', 'brief_path': str(b2)}, '# Second', 'parent-a',
                    workers=[w for w in registry.reusable_workers('parent-a') if not roll._worker_gate_refusal(w)]))

            # Unknown --resume id returns structured blocked result (not ValueError)
            res_missing, code_missing = roll.run(
                argparse.Namespace(brief=b2, workspace=None, **{**base_args, 'resume': 'no-such-agent'}), judge)
            self.assertEqual((code_missing, res_missing['status'], res_missing['cause']),
                             (2, 'blocked', 'resume_worker_unavailable'))
            self.assertIn('no dispatch of this parent names it', res_missing['next_action'])

    def test_explicit_resume_on_bundle_mismatch_resumes_with_warning(self):
        import argparse
        import roll
        import route_judge
        self.accounts['accounts']['claude-lab']['bundles']['lab_opus55_high']['disabled'] = False
        b1 = self.root / 'm1.md'
        b1.write_text('# Follow-up on old worker\n', encoding='utf-8')
        operations, host, judge, _ = self._setup_paseo_env(force_bundle=('lab_sonnet55_high', self.bundle))
        old_worker = {
            'agent_id': 'agent-old-opus',
            'dispatch_id': 'd-old',
            'bundle_id': 'lab_opus55_high',
            'bundle': {'bundle_id': 'lab_opus55_high', 'provider': 'claude-lab', 'account': 'claude-lab',
                       'model': 'claude-opus-5-5', 'effort': 'high'},
            'chain_id': 'chain-old',
            'task_ids': ['t-old'],
            'brief_paths': [],
            'read_only_review': False,
            'session_state': {'context_tokens': 1000, 'compacted_tokens': 0},
            'worn': False,
        }
        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None,
                         hours=0.5, title=None, workspace=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                         resume='agent-old-opus', new_worker=False)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(registry, 'reusable_workers', return_value=[old_worker]), \
                patch.object(route_judge, '_compare_with_router',
                             side_effect=lambda result, *_: result.update(router_choice='lab_sonnet55_high', agrees=False)), \
                patch.object(flow, 'host_call', host):
            res, code = roll.run(argparse.Namespace(brief=b1, **base_args), judge)
        self.assertEqual((code, res['status']), (0, 'launched'), res)
        self.assertEqual(operations[0], ('resume', 'agent-old-opus'))
        self.assertTrue(res['worker'].get('resumed'))
        matching_warnings = [w for w in res.get('warnings', ()) if 'agent-old-opus' in w and 'lab_opus55_high' in w]
        self.assertEqual(len(matching_warnings), 1)
        recorded = registry.read_dispatches()[-1]
        self.assertEqual(recorded['bundle']['bundle_id'], 'lab_opus55_high')
        self.assertEqual(recorded['bundle']['model'], 'claude-opus-5-5')
        self.assertEqual(recorded['request']['labels']['router.bundle_id'], 'lab_opus55_high')

    def test_worker_gate_refusal_resolves_bundle_id_and_fails_closed(self):
        # An unresolvable worker fails closed. A model unchecked since the launch, or an account out of automatic
        # routing, is the user's switch: it is no fact of the worker (_worker_gate_refusal), and no resume reaches past
        # it but one on the route the user named.
        import argparse
        import host_policy
        import roll
        b1 = self.root / 'g1.md'
        b1.write_text('# Gate check on disabled worker\n', encoding='utf-8')
        _, host, judge, _ = self._setup_paseo_env(force_bundle=('lab_sonnet55_high', self.bundle))
        # `lab_opus55_high` is disabled in `self.accounts`, and `bundle` omits `bundle_id`.
        disabled_worker = {
            'agent_id': 'agent-disabled-opus',
            'dispatch_id': 'd-disabled',
            'bundle_id': 'lab_opus55_high',
            'bundle': {'provider': 'claude-lab', 'account': 'claude-lab', 'model': 'claude-opus-5-5', 'effort': 'high'},
            'chain_id': 'chain-old',
            'task_ids': ['t-old'],
            'brief_paths': [],
            'read_only_review': False,
            'session_state': {'context_tokens': 1000, 'compacted_tokens': 0},
            'worn': False,
        }
        self.assertIsNone(roll._worker_gate_refusal(disabled_worker, accounts=self.accounts))
        self.assertFalse(roll._auto_resumable(disabled_worker, None, accounts=self.accounts))
        self.assertIsNotNone(roll._worker_gate_refusal({'agent_id': 'agent-x', 'bundle': {}}, accounts=self.accounts))
        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None,
                         hours=0.5, title=None, workspace=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                         resume='agent-disabled-opus', new_worker=False)
        off_policy = {'allowed_accounts': [a for a in self.accounts['accounts'] if a != 'claude-lab']}

        named_route = dict(provider='claude-lab', account='claude-lab', model='claude-opus-5-5',
                           basis='user: carry on with that Opus worker')

        def resume(brief, accounts=None, named=True, **patches):
            args = dict(base_args, **(named_route if named else {}))
            with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                    patch.object(account_fleet, 'load_accounts', return_value=accounts or self.accounts), \
                    patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                    patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                    patch.object(registry, 'reusable_workers', return_value=[disabled_worker]), \
                    patch.object(host_policy, 'load_policy', return_value=off_policy), \
                    patch.object(flow, 'host_call', host), ExitStack() as stack:
                for target, name, value in patches.values():
                    stack.enter_context(patch.object(target, name, **value))
                return roll.run(argparse.Namespace(brief=brief, **args), judge)

        # Rule (dispatch-rules.md, the switches; owner, 2026-12-04): a route out of automatic routing takes no new
        # work, so --resume alone sends no turn to a worker on it; the user's naming of that route (the route flags
        # with --basis) does, on the worker's own bundle, whatever the automatic plan would choose.
        b0 = self.root / 'g0.md'
        b0.write_text('# Gate check, nobody named the route\n', encoding='utf-8')
        res, code = resume(b0, named=False)
        self.assertEqual((code, res['status'], res['cause']), (2, 'blocked', 'resume_worker_out_of_routing'), res)
        self.assertIn('--account claude-lab --model claude-opus-5-5 --basis', res['next_action'])
        self.assertEqual(registry.read_dispatches(), [])
        # The naming is a whole named route (named_route_refusal): a model and --basis alone do not name it.
        partly = argparse.Namespace(**{**base_args, 'model': 'claude-opus-5-5', 'basis': 'user: that worker'})
        with patch.object(host_policy, 'load_policy', return_value=off_policy):
            self.assertIn('--provider claude-lab', roll.resume_out_of_routing(partly, disabled_worker, self.accounts))
        res, code = resume(b1)
        self.assertEqual((code, res['status']), (0, 'launched'), res)
        self.assertTrue(res['worker'].get('resumed'), res)
        self.assertTrue(any("account claude-lab is out of automatic routing on this host" in w
                            and "the turn goes to worker 'agent-disabled-opus' because the user named its route (--basis)" in w
                            for w in res.get('warnings', ())), res)
        self.assertFalse(any('resumed' in w for w in res.get('warnings', ())), res)
        import decision_ledger
        row = decision_ledger.read_ledger()[-1]
        self.assertEqual((row['constraint'], row.get('outside_automatic_routing')),
                         ('explicit_resume', ['account', 'model']))
        self.assertEqual(registry.read_dispatches()[-1]['bundle']['bundle_id'], 'lab_opus55_high')

        # Facts still decide, each as a blocked result with its reason, never an uncaught exception.
        b2 = self.root / 'g2.md'
        b2.write_text('# Gate check, refusing window\n', encoding='utf-8')
        res, code = resume(b2, gate=(roll, '_worker_gate_refusal', {'return_value': 'quota window five_hour is unavailable'}))
        self.assertEqual((code, res['status'], res['cause']), (2, 'blocked', 'resume_worker_gated'), res)
        # The worker's quota gate reads the quota the turn is decided on: a fresh reading of its route comes first, so a
        # window the provider already reset is not refused on the cache's old meter (roll's explicit preflight).
        b2b = self.root / 'g2b.md'
        b2b.write_text('# Gate check, the reading comes before the gate\n', encoding='utf-8')
        order = []

        def gate(worker, usage_cache_path=None, accounts=None):
            order.append('gate')
            return None

        def reading(source, timeout=None):
            order.append(f'read:{source}')
            return {'source': source, 'read_at': 'now', 'seconds': 0.0, 'ok': True, 'reason': None}
        # The harness names its usage file (ROUTER_USAGE_CACHE), which no collection refreshes: this block stands for the
        # collector's own file, the one a fresh reading writes.
        with patch.object(decision_reading, 'refreshable', return_value=True), \
                patch.object(decision_reading, 'held_is_recent', return_value=False), \
                patch.object(decision_reading, 'read', side_effect=reading):
            resume(b2b, gate=(roll, '_worker_gate_refusal', {'side_effect': gate}))
        self.assertIn('gate', order, order)
        self.assertTrue(order[0].startswith('read:') and order.index(order[0]) < order.index('gate'), order)
        b3 = self.root / 'g3.md'
        b3.write_text('# Gate check, model the account no longer offers\n', encoding='utf-8')
        import live_models

        def live_list(accounts=None, allowed=None, named=(), now=None):
            # Paseo's live list of claude-lab without the worker's model, answered only when claude-lab is asked for.
            asked = 'claude-lab' in named or allowed is None or allowed('claude-lab')
            return {'providers': {'claude-lab': {'ok': True, 'models': [{'id': 'claude-sonnet-5-5'}]}} if asked else {}}
        res, code = resume(b3, live=(live_models, 'load_or_refresh', {'side_effect': live_list}))
        self.assertEqual((code, res['status'], res['cause']), (2, 'blocked', 'resume_worker_gated'), res)
        self.assertIn('provider no longer offers claude-opus-5-5', res['next_action'])
        gone = copy.deepcopy(self.accounts)
        del gone['accounts']['claude-lab']['bundles']['lab_opus55_high']
        b4 = self.root / 'g4.md'
        b4.write_text('# Gate check, bundle gone from the configuration\n', encoding='utf-8')
        res, code = resume(b4, accounts=gone)
        self.assertEqual((code, res['status']), (2, 'blocked'), res)
        self.assertIn(res['cause'], ('resume_worker_unavailable', 'resume_worker_gated'), res)
        # The refusal the review reproduced: prepare finds the decision no longer dispatchable (here: expired).
        b5 = self.root / 'g5.md'
        b5.write_text('# Gate check, decision expired before prepare\n', encoding='utf-8')
        res, code = resume(b5, ttl=(registry, 'DECISION_TTL', {'new': -1}))
        self.assertEqual((code, res['status'], res['cause']), (2, 'blocked', 'resume_worker_unavailable'), res)
        self.assertIn('Decision expired, deferred or requires a new route', res['next_action'])
        with patch.object(roll, '_worker_gate_refusal', return_value='quota window five_hour of claude-lab is unavailable'):
            self.assertFalse(roll._auto_resumable(disabled_worker, None, accounts=self.accounts))

    def test_roll_never_auto_resumes_a_worker_out_of_automatic_routing_or_on_an_unchecked_model(self):
        # Rule (router-internals.md, Continuation): resuming an idle worker without being told to is the router's choice,
        # so both preference switches apply at both call sites of roll (run: the worker a task continues; paseo: the
        # worker a launch resumes). The plan names the worker's bundle so only those call sites decide.
        # --resume names a worker, not a route: on a route out of automatic routing it sends no turn (owner, 2026-12-04)
        # unless the user named that route (the route flags with --basis).
        import argparse
        import host_policy
        import roll
        everyone = list(self.accounts['accounts'])
        off = [a for a in everyone if a != 'claude-lab']
        said = 'user: carry on with that worker'
        cases = (   # (worker bundle, allowed accounts, --resume, --basis, resumed? or the refusal)
            ('lab_sonnet55_high', everyone, None, None, True),       # control: nothing stands in the way
            ('lab_sonnet55_high', off, None, None, False),           # account out of automatic routing
            ('lab_opus55_high', everyone, None, None, False),        # model unchecked in model management (fixture)
            ('lab_sonnet55_high', off, 'agent-idle', None, 'resume_worker_out_of_routing'),
            ('lab_opus55_high', everyone, 'agent-idle', None, 'resume_worker_out_of_routing'),
            ('lab_sonnet55_high', off, 'agent-idle', said, True),
            ('lab_opus55_high', everyone, 'agent-idle', said, True),
        )
        prepared = []

        def asked(real):
            def prepare(decision_id, task, *a, **kw):
                if not prepared or prepared[-1]['decision_id'] != decision_id:
                    chain = task.get('chain') if isinstance(task.get('chain'), dict) else {}
                    prepared.append({'decision_id': decision_id, 'resume_agent_id': kw.get('resume_agent_id'),
                                     'chain_worker': (chain.get('worker') or {}).get('agent_id')})
                return real(decision_id, task, *a, **kw)
            return prepare

        for n, (bid, allowed, named, basis, resumed) in enumerate(cases):
            prepared.clear()
            with self.subTest(bundle=bid, off='claude-lab' not in allowed, resume=named, basis=basis):
                bundle = dict(account_fleet.bundles(self.accounts)[bid], bundle_id=bid)
                operations, host, _, _ = self._setup_paseo_env()

                def plan_stage(document, _, bid=bid, bundle=bundle):
                    # The plan names the worker's bundle and starts it, whatever the switches say.
                    task = dict(document['task'], work_kind='code_implementation', difficulty='hard')
                    res = {'stage': 'plan', 'choice': bid, 'selected_bundle': bundle, 'decision': {'action': 'start'},
                           '_allocation_task': task}
                    res.update(registry.issue(res, document['task'], self.now, allocation_task=task))
                    return res, 0
                judge = roll_judge(self, plan_stage)
                worker = {'agent_id': 'agent-idle', 'dispatch_id': f'd-idle-{n}', 'bundle_id': bid, 'bundle': bundle,
                          'chain_id': 'chain-idle', 'task_ids': [f't-idle-{n}'], 'brief_paths': [],
                          'read_only_review': False, 'session_state': {'context_tokens': 1000, 'compacted_tokens': 0},
                          'worn': False}
                brief = self.root / f'auto-{n}.md'
                brief.write_text(f'# Continue t-idle-{n}\n', encoding='utf-8')
                args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None, hours=0.5,
                            title=None, workspace=None, task_id=f't-idle-{n}', wait=0, parent_id=None,
                            parent_host=None, parent_address=None, provider=bundle['provider'] if basis else None,
                            account=bundle['account'] if basis else None, model=bundle['model'] if basis else None,
                            effort=None, basis=basis, usage_cache=None, dry_run=False, verbose=False, fast=False,
                            resume=named, new_worker=False)
                with fake_owners(self), patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                        patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                        patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                        patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                        patch.object(registry, 'reusable_workers', return_value=[worker]), \
                        patch.object(roll, '_worker_gate_refusal', return_value=None), \
                        patch.object(host_policy, 'load_policy', return_value={'allowed_accounts': allowed}), \
                        patch.object(registry, 'prepare', side_effect=asked(registry.prepare)), \
                        patch.object(flow, 'host_call', host):
                    res, code = roll.run(argparse.Namespace(brief=brief, **args), judge)
                if isinstance(resumed, str):    # refused before any decision: nothing was asked of prepare or the host
                    self.assertEqual((code, res['status'], res['cause'], prepared, operations), (2, 'blocked', resumed, [], []), res)
                    continue
                # What roll asked prepare for is the call sites' decision; prepare's own re-plan may refuse a route the
                # router excludes, so a refused launch afterwards is not what is tested here.
                first = prepared[-1] if prepared else None
                self.assertIsNotNone(first, res)
                self.assertEqual(first['resume_agent_id'] == 'agent-idle', resumed, first)
                self.assertEqual(first['chain_worker'] == 'agent-idle', resumed, first)
                if resumed:
                    self.assertEqual((code, res['status'], operations[0]), (0, 'launched', ('resume', 'agent-idle')), res)

    def test_a_named_worker_that_cannot_take_the_turn_is_never_replaced_and_an_automatic_resume_falls_back(self):
        # Rule (router-internals.md, Pins; dispatch_fallback `worker_named`): --resume names a worker, not a route. When
        # the host refuses the resume, the result is blocked with the host's reason and nothing is created, on any
        # account; an automatic resume the router chose keeps its fallback to a fresh create on the planned bundle.
        import argparse
        import host_policy
        import roll
        bundle = dict(self.bundle, bundle_id='lab_sonnet55_high')
        everyone = list(self.accounts['accounts'])
        for n, (named, allowed) in enumerate(((None, everyone), ('agent-idle', everyone),
                                             ('agent-idle', [a for a in everyone if a != 'claude-lab']))):
            for refusal in ('worker_not_found', 'worker_not_idle', 'worker_model_mismatch', 'worker_workspace_mismatch',
                            'host_resume_failed'):
                with self.subTest(resume=named, off='claude-lab' not in allowed, refusal=refusal):
                    operations, base_host, _, _ = self._setup_paseo_env()

                    def host(request, refusal=refusal):
                        if request['operation'] == 'resume':
                            operations.append(('resume', request.get('agent_id')))
                            # The bridge names what differs (worker vs requested) on a mismatch.
                            return {'ok': False, 'sent': False, 'error': refusal,
                                    **({'detail': {'worker': 'D:/work/main', 'requested': 'D:/work/feature'}}
                                       if refusal.endswith('_mismatch') else {})}
                        return base_host(request)

                    def plan_stage(document, _):
                        task = dict(document['task'], work_kind='code_implementation', difficulty='hard')
                        res = {'stage': 'plan', 'choice': 'lab_sonnet55_high', 'selected_bundle': bundle,
                               'decision': {'action': 'start'}, '_allocation_task': task}
                        res.update(registry.issue(res, document['task'], self.now, allocation_task=task))
                        return res, 0
                    task_id = f't-refused-{n}-{refusal}'
                    worker = {'agent_id': 'agent-idle', 'dispatch_id': f'd-{task_id}', 'bundle_id': 'lab_sonnet55_high',
                              'bundle': bundle, 'chain_id': 'chain-idle', 'task_ids': [task_id], 'brief_paths': [],
                              'read_only_review': False, 'worn': False,
                              'session_state': {'context_tokens': 1000, 'compacted_tokens': 0}}
                    brief = self.root / f'{task_id}.md'
                    brief.write_text(f'# Continue {task_id}\n', encoding='utf-8')
                    args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None, hours=0.5,
                                title=None, workspace=None, task_id=task_id, wait=0, parent_id=None, parent_host=None,
                                parent_address=None, provider=None, account=None, model=None, effort=None, basis=None,
                                usage_cache=None, dry_run=False, verbose=False, fast=False, resume=named,
                                new_worker=False)
                    if 'claude-lab' not in allowed:     # an account out of automatic routing: the user named its route
                        args.update(provider=bundle['provider'], account='claude-lab', model=bundle['model'],
                                    basis='user: carry on with that worker')
                    with fake_owners(self), patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                            patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                            patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                            patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                            patch.object(registry, 'reusable_workers', return_value=[worker]), \
                            patch.object(roll, '_worker_gate_refusal', return_value=None), \
                            patch.object(host_policy, 'load_policy', return_value={'allowed_accounts': allowed}), \
                            patch.object(flow, 'host_call', host):
                        res, code = roll.run(argparse.Namespace(brief=brief, **args), roll_judge(self, plan_stage))
                    self.assertEqual(operations[0], ('resume', 'agent-idle'), operations)
                    if named:
                        self.assertEqual(operations, [('resume', 'agent-idle')])       # nothing created in its place
                        if refusal == 'worker_workspace_mismatch':     # the precise reason: both directories
                            self.assertEqual((code, res['status'], res['cause']),
                                             (2, 'blocked', 'resume_workspace_mismatch'))
                            self.assertIn("works in D:/work/main, and --workspace names D:/work/feature",
                                          res['next_action'])
                        else:
                            self.assertEqual((code, res['status'], res['cause']),
                                             (2, 'blocked', 'resume_worker_unavailable'))
                            self.assertIn(refusal, res['next_action'])
                        if refusal == 'worker_model_mismatch':
                            self.assertIn('the worker has D:/work/main, this turn asked for D:/work/feature',
                                          res['next_action'])
                        self.assertNotIn('resumed', json.dumps(res.get('warnings', [])))
                        self.assertFalse((res.get('worker') or {}).get('resumed'))
                    else:
                        self.assertEqual(operations[1][0], 'create', operations)        # the planned bundle carries it
                        self.assertEqual((code, res['status']), (0, 'launched'), res)

    def test_a_named_worker_is_resumed_only_in_its_own_directory_and_nothing_starts_in_another(self):
        # Rule (roll-reference.md, --resume): a worker does not move. `--resume` with a --workspace other than the
        # worker's own directory is blocked at the entry, before any record or host call, naming both directories;
        # nothing is created. The
        # same --workspace as the worker's own resumes it.
        import argparse
        import decision_ledger
        import roll
        bundle = dict(self.bundle, bundle_id='lab_sonnet55_high')
        own, other = self.root / 'checkout', self.root / 'worktree'
        own.mkdir()
        other.mkdir()
        for n, workspace in enumerate((other, own)):
            with self.subTest(workspace=workspace.name):
                operations, base_host, _, _ = self._setup_paseo_env()

                def host(request):
                    if request['operation'] in ('resume', 'create'):
                        operations.append((request['operation'], request.get('agent_id')))
                    return base_host(request)

                def plan_stage(document, _):
                    task = dict(document['task'], work_kind='code_implementation', difficulty='hard')
                    res = {'stage': 'plan', 'choice': 'lab_sonnet55_high', 'selected_bundle': bundle,
                           'decision': {'action': 'start'}, '_allocation_task': task}
                    res.update(registry.issue(res, document['task'], self.now, allocation_task=task))
                    return res, 0
                task_id = f't-dir-{n}'
                worker = {'agent_id': 'agent-idle', 'dispatch_id': f'd-{task_id}', 'bundle_id': 'lab_sonnet55_high',
                          'bundle': bundle, 'chain_id': 'chain-idle', 'task_ids': [task_id], 'brief_paths': [],
                          'read_only_review': False, 'worn': False, 'cwd': str(own), 'workspace': None,
                          'session_state': {'context_tokens': 1000, 'compacted_tokens': 0}}
                brief = self.root / f'{task_id}.md'
                brief.write_text(f'# Continue {task_id}\n', encoding='utf-8')
                args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None, hours=0.5,
                            title=None, workspace=str(workspace), task_id=task_id, wait=0, parent_id=None,
                            parent_host=None, parent_address=None, provider=None, account=None, model=None,
                            effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                            resume='agent-idle', new_worker=False)
                with fake_owners(self), patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                        patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                        patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                        patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                        patch.object(registry, 'reusable_workers', return_value=[worker]), \
                        patch.object(roll, '_worker_gate_refusal', return_value=None), \
                        patch.object(flow, 'host_call', host):
                    rows_before = len(decision_ledger.read_ledger())
                    res, code = roll.run(argparse.Namespace(brief=brief, **args), roll_judge(self, plan_stage))
                if workspace == other:
                    self.assertEqual(len(decision_ledger.read_ledger()), rows_before)     # refused before any record
                    self.assertEqual([o for o in operations if o[0] in ('resume', 'create')], [])
                    self.assertEqual((code, res['status'], res['cause']), (2, 'blocked', 'resume_workspace_mismatch'))
                    self.assertIn(str(own).lower(), res['next_action'].lower())
                    self.assertIn(str(other).lower(), res['next_action'].lower())
                else:
                    self.assertEqual([o for o in operations if o[0] in ('resume', 'create')][0], ('resume', 'agent-idle'))
                    self.assertNotIn('create', [o[0] for o in operations])
                    self.assertEqual((res['status'], res['worker']['agent_id']), ('launched', 'agent-idle'), res)

    def test_resume_with_model_flags_naming_another_route_is_an_error_and_its_own_route_is_the_resume(self):
        # Rule (roll-reference.md, --resume): --resume names the worker and its route is the worker's own. Model flags
        # naming a different route contradict it: an error at the entry, before anything is recorded. Flags naming the
        # worker's own route add nothing: the turn is the explicit resume (one path, record_resume).
        import argparse
        import decision_ledger
        import roll
        bundle = dict(self.bundle, bundle_id='lab_sonnet55_high')
        # (provider, account, model, effort, fast, the flags the error names: only those given that name another
        # route; None when they all name the worker's own). Fast mode is part of the route.
        cases = (
            ('claude-lab', 'claude-lab', 'claude-opus-5-5', 'high', False, '--model'),
            ('claude-lab', 'claude-lab', 'claude-sonnet-5-5', 'medium', False, '--effort'),
            (None, None, 'claude-sonnet-5-5:medium', None, False, '--model'),
            ('codex', 'codex', 'gpt-6.1-sol', 'high', False, '--provider and --account and --model'),
            # --fast on a worker whose route has no fast mode (Claude) is read as absent (owner, 2026-11-24)
            (None, None, None, None, True, None),
            ('claude-lab', 'claude-lab', 'claude-sonnet-5-5', 'high', True, None),
            ('claude-lab', 'claude-lab', 'claude-opus-5-5', 'high', True, '--model'),
            ('claude-lab', 'claude-lab', 'claude-sonnet-5-5', 'high', False, None),
            (None, None, 'claude-sonnet-5-5:high', None, False, None),
            (None, None, 'claude-sonnet-5-5', None, False, None),
        )
        # --fast on a worker that runs fast names its own route: it adds nothing.
        own_fast = argparse.Namespace(provider=None, account=None, model=None, effort=None, fast=True)
        self.assertIsNone(roll.named_route_conflict(own_fast, dict(bundle, fast=True), self.accounts))
        for n, (provider, account, model, effort, fast, conflict) in enumerate(cases):
            with self.subTest(model=model, effort=effort, account=account):
                operations, host, judge, _ = self._setup_paseo_env()
                task_id = f't-flags-{n}'
                worker = {'agent_id': 'agent-idle', 'dispatch_id': f'd-{task_id}', 'bundle_id': 'lab_sonnet55_high',
                          'bundle': bundle, 'chain_id': 'chain-idle', 'task_ids': ['t-old'], 'brief_paths': [],
                          'read_only_review': False, 'worn': False,
                          'session_state': {'context_tokens': 1000, 'compacted_tokens': 0}}
                brief = self.root / f'{task_id}.md'
                brief.write_text(f'# Continue {task_id}\n', encoding='utf-8')
                args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None, hours=0.5,
                            title=None, workspace=None, task_id=task_id, wait=0, parent_id=None, parent_host=None,
                            parent_address=None, provider=provider, account=account, model=model, effort=effort,
                            basis='User: run it there', usage_cache=None, dry_run=False, verbose=False, fast=fast,
                            resume='agent-idle', new_worker=False)
                rows_before = len(decision_ledger.read_ledger())
                with fake_owners(self), patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                        patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                        patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                        patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                        patch.object(registry, 'reusable_workers', return_value=[worker]), \
                        patch.object(roll, '_worker_gate_refusal', return_value=None), \
                        patch.object(flow, 'host_call', host):
                    if conflict:
                        with self.assertRaisesRegex(ValueError, r"--resume names the worker and its route is the "
                                                                r"worker's own \(claude-lab/claude-sonnet-5-5:high\); drop "
                                                                + conflict + ', or roll'):
                            roll.run(argparse.Namespace(brief=brief, **args), judge)
                        self.assertEqual(len(decision_ledger.read_ledger()), rows_before)     # nothing recorded
                        self.assertEqual(operations, [])
                        continue
                    res, code = roll.run(argparse.Namespace(brief=brief, **args), judge)
                self.assertEqual((code, res['status'], operations[0]), (0, 'launched', ('resume', 'agent-idle')), res)
                self.assertEqual(decision_ledger.read_ledger()[-1]['constraint'], 'explicit_resume')

    def test_a_recorded_fast_route_without_a_fast_contract_launches_plain_or_names_the_way_on(self):
        # Rule (router-internals.md, --fast): a route that cannot run fast runs in its plain mode with the one note. A
        # stored decision recorded fast (before Claude's contract was withdrawn) launches a new worker plain, at the plain
        # spend. A worker started fast cannot: a resumed turn keeps its session's fast mode, so the resume names the way
        # on (caller_action roll_fresh_worker) instead of a flag the caller cannot change.
        import argparse
        import decision_ledger
        import fast_modes
        import roll
        plain_bundle = dict(self.bundle, bundle_id='lab_sonnet55_high')
        note = fast_modes.not_applied('claude-sonnet-5-5 has no verified fast mode on claude')
        rows = {}
        for fast in (False, True):
            task = dict(self.task, task_id=f't-stored-{fast}')
            with patch.object(fast_modes, 'supported', return_value=True):      # recorded while the contract held
                decision = registry.issue({'stage': 'record', 'choice': 'constraint', 'constraint': 'user_override',
                                           'basis': 'User asked', 'decision': {'action': 'start'},
                                           'selected_bundle': dict(plain_bundle, **({'fast': True} if fast else {}))},
                                          task, self.now)
            rows[fast] = registry.prepare(decision['decision_id'], task, self.launch, self.usage, accounts=self.accounts,
                                          now=self.now)
        self.assertFalse(rows[True]['bundle'].get('fast'))
        self.assertEqual(rows[True]['request']['settings']['features'], {'fast_mode': False})
        self.assertEqual(rows[True]['warnings'][:1], [note])
        self.assertEqual(rows[True]['expected_usd'], rows[False]['expected_usd'])

        operations, host, judge, _ = self._setup_paseo_env()
        worker = {'agent_id': 'agent-idle', 'dispatch_id': 'd-fast', 'bundle_id': 'lab_sonnet55_high',
                  'bundle': dict(plain_bundle, fast=True), 'chain_id': 'chain-idle', 'task_ids': ['t-old'],
                  'brief_paths': [], 'read_only_review': False, 'worn': False,
                  'session_state': {'context_tokens': 1000, 'compacted_tokens': 0}}
        brief = self.root / 't-resume-fast.md'
        brief.write_text('# Continue\n', encoding='utf-8')
        args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None, hours=0.5, title=None,
                    workspace=None, task_id='t-resume-fast', wait=0, parent_id=None, parent_host=None,
                    parent_address=None, provider=None, account=None, model=None, effort=None, basis=None,
                    usage_cache=None, dry_run=False, verbose=False, fast=False, resume='agent-idle', new_worker=False)
        rows_before = len(decision_ledger.read_ledger())
        with fake_owners(self), patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(registry, 'reusable_workers', return_value=[worker]), \
                patch.object(roll, '_worker_gate_refusal', return_value=None), \
                patch.object(flow, 'host_call', host):
            res, code = roll.run(argparse.Namespace(brief=brief, **args), judge)
        self.assertEqual((code, res['status'], res['cause']), (2, 'blocked', 'resume_worker_fast_mode'), res)
        self.assertIn('claude-sonnet-5-5 has no verified fast mode on claude', res['next_action'])
        self.assertEqual(json.loads(Path(res['details']).read_text(encoding='utf-8'))['caller_action'], 'roll_fresh_worker')
        self.assertEqual(operations, [])
        self.assertEqual(len(decision_ledger.read_ledger()), rows_before)

    def test_a_named_worker_that_fails_on_its_turn_is_not_relaunched_on_another_worker(self):
        # Rule (dispatch_fallback `worker_named`): a failure of the turn a named worker took is reported as it is; no
        # transient retry on a new worker and no switch to the next candidate.
        import dispatch_fallback
        task = dict(self.task, task_id='t-named-failed')
        decision = registry.issue({'stage': 'record', 'choice': 'constraint', 'constraint': 'explicit_resume',
                                   'basis': 'roll --resume agent-named', 'selected_bundle': self.bundle,
                                   'decision': {'action': 'start'}}, task, self.now)
        row = registry.prepare(decision['decision_id'], task, self.launch, self.usage, accounts=self.accounts,
                               now=self.now, resume_agent_id='agent-named',
                               resume_bundle=dict(self.bundle, bundle_id='lab_sonnet55_high'), explicit_resume=True)
        registry.claim(row['request'], now=self.now)
        registry.observe(row['dispatch_id'], self.snapshot(row, 'error', id='agent-named'), now=self.now)
        before = len(registry.read_dispatches())
        with patch.object(flow, 'reconcile', return_value=[]), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts):
            outcome = dispatch_fallback.handle(row['dispatch_id'], judge=type('Judge', (), {}))
        self.assertEqual((outcome['action'], outcome['result']), ('final', 'worker_named'), outcome)
        self.assertIn('does not start another worker', outcome['text'])
        self.assertEqual(len(registry.read_dispatches()), before)

    def test_explicit_resume_of_busy_worker_refuses_while_auto_match_falls_back(self):
        import argparse
        import roll
        b1 = self.root / 'c1.md'
        b2 = self.root / 'c2.md'
        b1.write_text('# First\n', encoding='utf-8')
        b2.write_text('# Concurrent resume\n', encoding='utf-8')
        operations, host, judge, _ = self._setup_paseo_env()
        # First create an active (prepared) dispatch holding `agent-busy`.
        busy_task = dict(self.task, task_id='t-busy-1')
        dec1 = self.issue(busy_task)
        registry.prepare(dec1['decision_id'], busy_task, self.launch, self.usage,
                         accounts=self.accounts, now=self.now, resume_agent_id='agent-busy')

        busy_worker = {
            'agent_id': 'agent-busy',
            'dispatch_id': 'd-old',
            'bundle_id': 'lab_sonnet55_high',
            'bundle': dict(self.bundle, bundle_id='lab_sonnet55_high'),
            'chain_id': 'chain-busy',
            'task_ids': ['t-old'],
            'brief_paths': [],
            'read_only_review': False,
            'session_state': {'context_tokens': 1000, 'compacted_tokens': 0},
            'worn': False,
        }
        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only='local', keep_whole=None,
                         hours=0.5, title=None, workspace=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                         resume='agent-busy', new_worker=False)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(registry, 'reusable_workers', return_value=[busy_worker]), \
                patch.object(flow, 'host_call', host):
            res, code = roll.run(argparse.Namespace(brief=b2, **base_args), judge)
        self.assertEqual((code, res['status'], res['cause']), (2, 'blocked', 'resume_worker_unavailable'))
        self.assertEqual(operations, [])

        # Automatic match (`explicit_resume=False`) still falls back to a fresh create when busy.
        auto_task = dict(self.task, task_id='t-auto-2')
        dec2 = self.issue(auto_task)
        auto_row = registry.prepare(dec2['decision_id'], auto_task, self.launch, self.usage,
                                    accounts=self.accounts, now=self.now, resume_agent_id='agent-busy',
                                    explicit_resume=False)
        self.assertEqual((auto_row['operation'], auto_row['agent_id']), ('create', None))

    def test_workspace_blocked_by_idle_same_parent_worker_names_resume_flag(self):
        import argparse
        import roll
        ws1 = self.root / 'ws-held'
        ws1.mkdir()
        b1 = self.root / 'w1.md'
        b2 = self.root / 'w2.md'
        b1.write_text('# First\n', encoding='utf-8')
        b2.write_text('# Second\n', encoding='utf-8')
        operations, base_host, judge, _ = self._setup_paseo_env()

        def host_with_ws(request):
            if request['operation'] == 'workspace_agents':
                agents = [{'id': 'agent-ws1', 'status': 'idle', 'dispatch_id': 'd-1'}] if operations else []
                return {'ok': True, 'placeable': True, 'agents': agents}
            return base_host(request)

        self.enterContext(fake_owners(self))
        base_args = dict(task=None, file=[], apply_to=None, local_only=None, keep_whole=None,
                         hours=0.5, title=None, task_id=None, wait=0, parent_id=None,
                         parent_host=None, parent_address=None, provider=None, account=None, model=None,
                         effort=None, basis=None, usage_cache=None, dry_run=False, verbose=False, fast=False,
                         resume=None, new_worker=False)
        with patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a'}), \
                patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'wp'), \
                patch.object(roll, 'RESULTS_DIR', self.root / 'rr'), \
                patch.object(flow, 'host_call', host_with_ws):
            res1, code1 = roll.run(argparse.Namespace(brief=b1, workspace=str(ws1), **base_args), judge)
            self.assertEqual((code1, res1['status']), (0, 'launched'))
            res2, code2 = roll.run(argparse.Namespace(brief=b2, workspace=str(ws1), **{**base_args, 'new_worker': True}), judge)
            self.assertEqual((code2, res2['status'], res2['cause']), (2, 'blocked', 'workspace_has_active_writer'))
            self.assertIn('--resume agent-ws1', res2['next_action'])

    def test_indexed_registry_skips_historical_full_scans_and_preserves_cadence_equivalence(self):
        from copy import deepcopy
        from datetime import timezone
        accounts_with_cadence = deepcopy(self.accounts)
        accounts_with_cadence['accounts']['codex'].setdefault('windows', {})['daily'] = {
            'window_seconds': 86400, 'cadence_launches': 50,
        }
        old_time = self.now - timedelta(days=10)
        recent_time = self.now - timedelta(hours=2)
        offset_tz = timezone(timedelta(hours=8))
        recent_offset = (self.now - timedelta(hours=1)).astimezone(offset_tz).isoformat()
        with registry.transaction(upkeep=True) as conn:
            idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertTrue({'idx_dispatches_state_hard', 'idx_dispatches_agent_id', 'idx_dispatches_launched_at',
                             'idx_dispatches_created_at', 'idx_dispatches_pending_gt',
                             'idx_dispatches_side_fx', 'idx_dispatches_fallback'}.issubset(idx_names), idx_names)
            for row in (
                {'dispatch_id': 'd-old-completed', 'decision_id': 'dec-old', 'state': 'completed',
                 'agent_id': 'a-old', 'created_at': registry.stamp(old_time), 'launched_at': registry.stamp(old_time),
                 'hard_until': registry.stamp(old_time + timedelta(hours=24)),
                 'bundle': {'account': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}},
                {'dispatch_id': 'd-recent', 'decision_id': 'dec-rec', 'state': 'completed',
                 'agent_id': 'a-rec', 'created_at': registry.stamp(recent_time), 'launched_at': registry.stamp(recent_time),
                 'hard_until': registry.stamp(recent_time + timedelta(hours=24)),
                 'bundle': {'account': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}},
                {'dispatch_id': 'd-offset', 'decision_id': 'dec-off', 'state': 'completed',
                 'agent_id': 'a-off', 'created_at': recent_offset, 'launched_at': recent_offset,
                 'hard_until': registry.stamp(recent_time + timedelta(hours=24)),
                 'bundle': {'account': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}},
                {'dispatch_id': 'd-notime', 'decision_id': 'dec-nt', 'state': 'completed',
                 'bundle': {'account': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}},
            ):
                registry.save(conn, row)
            # Every hot-path SQL helper uses indexes rather than a full table scan (`SCAN dispatches` without USING INDEX).
            floor = registry.stamp(self.now - timedelta(hours=24))
            hot_queries = (
                ("SELECT data FROM dispatches WHERE json_extract(data, '$.state') IN ('prepared','launching','launched','started')", ()),
                ("SELECT 1 FROM dispatches WHERE json_extract(data, '$.ground_truth_pending') IS NOT NULL LIMIT 1", ()),
                ("SELECT 1 FROM dispatches WHERE json_extract(data, '$.side_effects_due') IS NOT NULL LIMIT 1", ()),
                ("SELECT id, data FROM dispatches WHERE json_extract(data, '$.state') IN ('prepared','launching','launched','started') "
                 "UNION SELECT id, data FROM dispatches WHERE json_extract(data, '$.state') = 'expired' AND json_extract(data, '$.hard_until') > ? "
                 "UNION SELECT id, data FROM dispatches WHERE json_extract(data, '$.fallback') IS NOT NULL", (floor,)),
                ("SELECT id, data FROM dispatches WHERE json_extract(data, '$.launched_at') >= ? "
                 "UNION SELECT id, data FROM dispatches WHERE json_extract(data, '$.launched_at') IS NOT NULL AND json_extract(data, '$.launched_at') < '1970' "
                 "UNION SELECT id, data FROM dispatches WHERE json_extract(data, '$.launched_at') IS NULL AND json_extract(data, '$.created_at') >= ? "
                 "UNION SELECT id, data FROM dispatches WHERE json_extract(data, '$.launched_at') IS NULL AND json_extract(data, '$.created_at') < '1970' "
                 "UNION SELECT id, data FROM dispatches WHERE json_extract(data, '$.launched_at') IS NULL AND json_extract(data, '$.created_at') IS NULL",
                 (floor, floor)),
            )
            for sql, params in hot_queries:
                plan = [r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql, params)]
                bare_scans = [line for line in plan if 'SCAN dispatches' in line and 'USING' not in line]
                self.assertEqual(bare_scans, [], (sql, plan))
        # Under WAL mode, SQLite may create empty -wal/-shm sidecars when ?mode=ro opens the DB in a writable dir;
        # dry reads must leave the DB file byte-identical, create no other files, and write zero WAL frames.
        db_file = registry.db_path()
        db_dir = db_file.parent
        db_name = db_file.name
        before_bytes = db_file.read_bytes()
        before_files = {p.name for p in db_dir.iterdir()}
        expected = registry.launches(registry.read_dispatches(), accounts_with_cadence, self.now)
        actual = registry.launch_records(accounts_with_cadence, now=self.now)
        self.assertEqual(
            sorted(actual, key=lambda r: r['dispatch_id']),
            sorted(expected, key=lambda r: r['dispatch_id']),
        )
        self.assertEqual({r['dispatch_id'] for r in actual}, {'d-recent', 'd-offset', 'd-notime'})
        with patch.object(registry, '_later_dispatch_ids', wraps=registry._later_dispatch_ids) as spy:
            self.assertEqual(registry.reservations(now=self.now, read_only=True), [])
            spy.assert_not_called()
        self.assertEqual(db_file.read_bytes(), before_bytes)
        new_files = {p.name for p in db_dir.iterdir()} - before_files
        self.assertTrue(new_files.issubset({f'{db_name}-wal', f'{db_name}-shm'}), new_files)
        wal_file = db_dir / f'{db_name}-wal'
        if wal_file.exists():
            self.assertEqual(wal_file.stat().st_size, 0)


if __name__ == '__main__':
    unittest.main()


class DecisionRereadBindingTests(unittest.TestCase):
    """A roll whose route is decided again on a quota reading (roll.reread) launches the task it was given: the decision
    is bound to the reviewed task (the digest prepare checks), and the classified allocation task only scores it."""
    setUp = DispatchTests.setUp

    def test_a_reread_decision_is_bound_to_the_task_the_launch_prepares(self):
        # Rule (dispatch_registry.prepare): a decision's task digest is the digest of the task prepare is given. An
        # ordinary roll has no caller profile: the classifier adds one, and the reading taken for the decision is read
        # again and re-planned. The launch must still prepare the task the caller reviewed, and proceed.
        import argparse
        import decision_reading
        import roll
        import route_judge
        import scorer_client
        import usage_reading
        import usage_core
        task = {k: v for k, v in self.task.items() if k not in ('profile', 'expected_hours', 'work_kind', 'difficulty')}
        task = dict(task, hours_source='classifier_estimate')
        brief = self.root / 'task.md'
        brief.write_bytes(b'# Reread binding\n\nKeep only the current rules.\n')
        args = argparse.Namespace(brief=brief, file=[], apply_to=None, local_only=None, hours=None, title=None,
                                  workspace=None, task_id=task['task_id'], parent_id=None, parent_host=None,
                                  parent_address=None, provider=None, model=None, effort=None, basis=None,
                                  usage_cache=None, dry_run=False, verbose=True, fast=False, keep_whole=None,
                                  access=None, account=None, new_worker=True, resume=None, constraint=None,
                                  score=False, no_score=False, score_timeout=10, can_wait_hours=None, wait=0)
        # The quota transport: the cache's row is five minutes old until the forced read, which then answers fresh.
        read_now = {'done': False}
        stale = copy.deepcopy(self.usage)
        for row in stale['accounts'].values():
            row['status'], row['observation_age_seconds'] = 'stale', 300.0
        fresh = copy.deepcopy(self.usage)

        def snapshot(*_, **__):
            return fresh if read_now['done'] else stale

        def transport(source, timeout=None):
            read_now['done'] = True
            return {'source': source, 'read_at': self.now.isoformat(), 'seconds': 0.0, 'ok': True, 'reason': None}

        presented = {}
        real_prepare = registry.prepare

        def spy_prepare(decision_id, task_given, *more, **kwargs):
            presented['task'], presented['decision_id'] = task_given, decision_id
            return real_prepare(decision_id, task_given, *more, **kwargs)

        def receipt(dispatch_id, parent_id, **_):
            return {'dispatch_id': dispatch_id, 'state': 'launching'}

        self.enterContext(patch.object(account_fleet, 'load_accounts', return_value=self.accounts))
        self.enterContext(patch.object(scorer_client, 'score_task',
                                       return_value=(profile_for(self.task), {'source': 'system_one', 'model': 'fixture-scorer'})))
        self.enterContext(patch.object(usage_reading, 'usage_snapshot', side_effect=snapshot))
        self.enterContext(patch.object(decision_reading, 'refreshable', return_value=True))
        self.enterContext(patch.object(decision_reading, 'held_is_recent', return_value=False))
        self.enterContext(patch.object(decision_reading, 'read', side_effect=transport))
        self.enterContext(patch.object(registry, 'prepare', side_effect=spy_prepare))
        self.enterContext(patch.object(flow, 'launch', side_effect=receipt))
        self.enterContext(patch.object(flow, 'paseo_reachable', return_value=True))
        self.enterContext(patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'worker-prompts'))
        self.enterContext(patch.object(roll, 'RESULTS_DIR', self.root / 'roll-results'))
        self.enterContext(patch.dict(os.environ, {'PASEO_AGENT_ID': 'parent-a', 'ROUTER_PARENT_AGENT_ID': ''}))
        result, code = roll.run(args, route_judge)
        self.assertIn('task', presented, result)
        binding = registry.decision_record(presented['decision_id'])
        self.assertEqual(binding['task_hash'], registry.digest(presented['task']), result)
        self.assertTrue(read_now['done'], 'the forced read of the chosen route did not run')
        self.assertIn(result.get('status'), ('launched', 'pending'), result)
        self.assertTrue(any(r['decision_id'] == presented['decision_id'] for r in registry.read_dispatches()), result)


class PaseoDbRecordTests(unittest.TestCase):
    def setUp(self):
        self.root = temporary_root(self.addCleanup)
        self.paseo_home = self.root / '.paseo'
        self.paseo_home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.paseo_home / 'paseo.db'

    def _create_paseo_db(self, *, include_sessions=True):
        import sqlite3
        self.db_path.unlink(missing_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'CREATE TABLE agents ('
                'id TEXT PRIMARY KEY, provider TEXT NOT NULL, cwd TEXT NOT NULL, workspace_id TEXT, '
                'title TEXT, last_status TEXT NOT NULL, internal INTEGER NOT NULL DEFAULT 0, '
                'background INTEGER NOT NULL DEFAULT 0, owner_daemon_id TEXT, owner_execution_id TEXT, '
                'created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_activity_at TEXT, '
                'last_user_message_at TEXT, archived_at TEXT, record_json TEXT NOT NULL)'
            )
            if include_sessions:
                conn.execute(
                    'CREATE TABLE agent_provider_sessions ('
                    'agent_id TEXT NOT NULL, provider TEXT NOT NULL, session_id TEXT NOT NULL, '
                    'is_current INTEGER NOT NULL, is_session_id INTEGER NOT NULL, '
                    'PRIMARY KEY (agent_id, provider, session_id, is_current))'
                )
            conn.commit()
        finally:
            conn.close()

    def test_paseo_agent_record_reads_db_normalizes_status_and_backfills_session(self):
        import sqlite3
        self._create_paseo_db()
        doc = {
            'id': 'agent-db-1',
            'lastStatus': 'closed',
            'labels': {'router.parent_id': 'parent-a'},
            'persistence': {'metadata': {'k': 'v'}},
        }
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'INSERT INTO agents (id, provider, cwd, last_status, created_at, updated_at, last_user_message_at, archived_at, record_json) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ('agent-db-1', 'claude', 'D:/work', 'idle', '2027-01-01T00:00:00Z',
                 '2027-01-01T01:00:00Z', '2027-01-01T00:30:00Z', '2027-01-01T01:00:00Z', json.dumps(doc)),
            )
            conn.execute(
                'INSERT INTO agent_provider_sessions (agent_id, provider, session_id, is_current, is_session_id) '
                'VALUES (?, ?, ?, ?, ?)',
                ('agent-db-1', 'claude', 'native-only', 1, 0),
            )
            conn.execute(
                'INSERT INTO agent_provider_sessions (agent_id, provider, session_id, is_current, is_session_id) '
                'VALUES (?, ?, ?, ?, ?)',
                ('agent-db-1', 'claude', 'sess-preferred', 1, 1),
            )
            conn.commit()
        finally:
            conn.close()

        with patch.dict(os.environ, {'ROUTER_PASEO_AGENTS_DIR': ''}):
            got = registry.paseo_agent_record('agent-db-1', paseo_home=self.paseo_home)
        self.assertIsNotNone(got)
        self.assertEqual(got['status'], 'closed')
        self.assertEqual(got['updatedAt'], '2027-01-01T01:00:00Z')
        self.assertEqual(got['lastUserMessageAt'], '2027-01-01T00:30:00Z')
        self.assertEqual(got['archivedAt'], '2027-01-01T01:00:00Z')
        self.assertEqual(got['persistence'], {'metadata': {'k': 'v'}, 'provider': 'claude', 'sessionId': 'sess-preferred'})

    def test_paseo_agent_record_falls_back_on_corrupt_db_and_honors_agents_dir_override(self):
        legacy_dir = self.paseo_home / 'agents' / 'ws'
        legacy_dir.mkdir(parents=True)
        (legacy_dir / 'legacy-1.json').write_text(
            json.dumps({'id': 'legacy-1', 'status': 'idle', 'source': 'legacy'}), encoding='utf-8')
        # Corrupt paseo.db must not raise and must fall back to legacy JSON.
        self.db_path.write_bytes(b'not a sqlite database')
        with patch.dict(os.environ, {'ROUTER_PASEO_AGENTS_DIR': ''}):
            self.assertEqual(registry.paseo_agent_record('legacy-1', paseo_home=self.paseo_home)['source'], 'legacy')
            self.assertIsNone(registry.paseo_agent_record('missing-1', paseo_home=self.paseo_home))

        # ROUTER_PASEO_AGENTS_DIR bypasses paseo.db completely.
        self._create_paseo_db()
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'INSERT INTO agents (id, provider, cwd, last_status, created_at, updated_at, record_json) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('db-only', 'claude', 'D:/work', 'idle', '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z',
                 json.dumps({'id': 'db-only', 'lastStatus': 'idle'})),
            )
            conn.commit()
        finally:
            conn.close()
        override = self.root / 'override-agents'
        (override / 'ws').mkdir(parents=True)
        (override / 'ws' / 'override-1.json').write_text(
            json.dumps({'id': 'override-1', 'status': 'idle'}), encoding='utf-8')
        with patch.dict(os.environ, {'ROUTER_PASEO_AGENTS_DIR': str(override)}):
            self.assertIsNone(registry.paseo_agent_record('db-only', paseo_home=self.paseo_home))
            self.assertEqual(registry.paseo_agent_record('override-1', paseo_home=self.paseo_home)['id'], 'override-1')

    def test_paseo_agent_record_rejects_invalid_identifiers_before_glob_and_checks_id(self):
        legacy_dir = self.paseo_home / 'agents' / 'ws'
        legacy_dir.mkdir(parents=True)
        (legacy_dir / 'valid-1.json').write_text(
            json.dumps({'id': 'valid-1', 'status': 'idle'}), encoding='utf-8')
        (legacy_dir / 'mismatch.json').write_text(
            json.dumps({'id': 'other-agent', 'status': 'idle'}), encoding='utf-8')
        bad_ids = ('', '  ', 'valid-1 ', '.', '..', '*', 'a*b', 'a?b', 'a[1]', '../x', 'sub/id', 'sub\\id', 'bad\x00id', 'C:foo')
        with patch.dict(os.environ, {'ROUTER_PASEO_AGENTS_DIR': str(self.paseo_home / 'agents')}):
            with patch.object(Path, 'glob', side_effect=AssertionError('glob must not run for invalid agent_id')):
                for bad in bad_ids:
                    self.assertIsNone(registry.paseo_agent_record(bad, paseo_home=self.paseo_home), repr(bad))
            self.assertIsNone(registry.paseo_agent_record('mismatch', paseo_home=self.paseo_home))
            self.assertEqual(registry.paseo_agent_record('valid-1', paseo_home=self.paseo_home)['id'], 'valid-1')

    def test_prepare_explicit_write_access_clears_read_only_review_and_keeps_chain(self):
        harness = DispatchTests('tearDown')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        task = dict(
            harness.task,
            task_id='t-fix-findings',
            objective='Fix review findings',
            chain={'id': 'chain-fix-1', 'worker': {'agent_id': 'agent-writer', 'bundle': 'lab_sonnet55_high', 'read_only_review': False}},
            profile={
                'work_kind': 'code_audit', 'primary_level': 2, 'secondary_kind': 'none', 'secondary_level': 0,
                'needs_visual': False, 'needs_gui': False, 'needs_repo_files': False,
                'local_only': True, 'wants_fast': False, 'read_only_review': True, 'access': 'read-only',
                'multi_task': False, 'task_count': '1',
                'axis_demand': {'creativity': 1, 'coding': 2, 'aesthetics': 0, 'tool_operation': 0},
                'reason': 'misclassified as audit',
            },
        )
        decision = harness.issue(task)
        row = registry.prepare(
            decision['decision_id'], task, harness.launch, harness.usage,
            accounts=harness.accounts, now=harness.now, resume_agent_id='agent-writer', access='write',
        )
        self.assertFalse(row['read_only_review'])
        self.assertEqual(row['access'], 'write')
        self.assertEqual(row.get('chain_id'), 'chain-fix-1')


class SqliteWalCompactAndSlimTests(unittest.TestCase):
    setUp = DispatchTests.setUp
    issue = DispatchTests.issue
    prepare = DispatchTests.prepare
    snapshot = DispatchTests.snapshot

    def test_wal_busy_timeout_schema_cache_and_concurrent_writes_with_readers(self):
        import sqlite3
        with registry.transaction() as conn:
            mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
            sync_mode = conn.execute('PRAGMA synchronous').fetchone()[0]
            busy_ms = conn.execute('PRAGMA busy_timeout').fetchone()[0]
            registry.save(conn, {'dispatch_id': 'seed-0', 'decision_id': 'dec-0', 'state': 'completed',
                                 'hard_until': registry.stamp(self.now - timedelta(days=2)), 'usage': {'x': 'a' * 16384}})
        self.assertEqual(str(mode).lower(), 'wal')
        self.assertEqual(sync_mode, 1)  # NORMAL
        self.assertEqual(busy_ms, 30000)

        ident = registry._file_identity(registry.db_path())
        self.assertIn(ident, registry._SCHEMA_CACHE)

        ro = registry._read_only(registry.db_path(), timeout=2.5)
        try:
            self.assertEqual(ro.execute('PRAGMA busy_timeout').fetchone()[0], 2500)
        finally:
            ro.close()

        with patch.object(registry, '_ensure_schema', wraps=registry._ensure_schema) as ensure_spy:
            with registry.transaction() as conn:
                conn.execute("SELECT 1 FROM dispatches LIMIT 1").fetchone()
            ensure_spy.assert_not_called()

        # Concurrent multi-thread writers + readers + one child process writer must hit zero lock errors.
        scripts_dir = str(Path(__file__).resolve().parent)
        child_code = (
            "import sys, dispatch_registry as r\n"
            "with r.transaction() as c:\n"
            "    r.save(c, {'dispatch_id': 'proc-w-0', 'decision_id': 'dec-proc-0', 'state': 'completed'})\n"
        )
        child_env = {**os.environ, 'PYTHONPATH': scripts_dir, 'ROUTER_DISPATCH_DB': str(registry.db_path())}
        proc = subprocess.Popen([sys.executable, '-c', child_code], env=child_env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def write_batch(tid):
            for i in range(5):
                did = f'tw-{tid}-{i}'
                with registry.transaction() as conn:
                    registry.save(conn, {'dispatch_id': did, 'decision_id': f'dec-{did}', 'state': 'completed'})
            return 5

        def read_batch(_):
            last = 0
            for _ in range(15):
                conn = registry._read_only(registry.db_path(), timeout=5.0)
                try:
                    last = conn.execute('SELECT COUNT(*) FROM dispatches').fetchone()[0]
                finally:
                    conn.close()
            return last

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(write_batch, tid) for tid in range(4)] + [pool.submit(read_batch, rid) for rid in range(2)]
            for fut in futs:
                fut.result()
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, f'stdout={out!r} stderr={err!r}')

        ro = registry._read_only(registry.db_path(), timeout=5.0)
        try:
            total = ro.execute('SELECT COUNT(*) FROM dispatches').fetchone()[0]
        finally:
            ro.close()
        self.assertEqual(total, 22)  # seed-0 + 4*5 thread writes + 1 child-process write

        # Compaction with VACUUM invalidates the schema cache entry for this DB path before post-vacuum upkeep.
        with patch.object(registry, '_invalidate_schema_cache', wraps=registry._invalidate_schema_cache) as inv_spy:
            summary = registry.compact(now=self.now, vacuum=True)
        self.assertTrue(summary['vacuumed'])
        inv_spy.assert_called_once_with(registry.db_path())

    def test_plan_task_write_access_round_trip_through_prepare_and_independent_reviewers(self):
        import decision_ledger
        import roll
        import route_judge
        agents_dir = self.root / '.paseo' / 'agents' / 'workspace'
        agents_dir.mkdir(parents=True, exist_ok=True)
        audit_profile = {
            'work_kind': 'code_audit', 'primary_level': 2, 'secondary_kind': 'none', 'secondary_level': 0,
            'needs_visual': False, 'needs_gui': False, 'needs_repo_files': False,
            'local_only': True, 'wants_fast': False, 'read_only_review': True, 'access': 'read-only',
            'multi_task': False, 'task_count': '1',
            'axis_demand': {'creativity': 1, 'coding': 2, 'aesthetics': 0, 'tool_operation': 0},
            'reason': 'misclassified as audit',
        }
        fake_plan = {
            'stage': 'plan', 'choice': 'lab_sonnet55_high', 'selected_bundle': self.bundle,
            'decision': {'action': 'start'}, 'ranking': [], 'alerts': [],
        }
        seen_ids = []
        with patch.object(account_fleet, 'load_accounts', return_value=self.accounts), \
                patch.object(usage_reading, 'usage_snapshot', return_value=self.usage), \
                patch.object(route_judge, 'apply_readiness_gap', lambda *a, **kw: None), \
                patch.object(registry, 'ingest_followup_failures', lambda *a, **kw: None), \
                patch.object(decision_ledger, 'append_ledger', return_value=True):
            for idx, (agent_id, access_arg) in enumerate((('agent-w-explicit', 'write'), ('agent-w-none', None))):
                task = dict(
                    self.task,
                    task_id=f't-w1-{idx}',
                    objective='Fix review findings',
                    chain={'id': 'chain-w1', 'worker': {'agent_id': agent_id, 'bundle': 'lab_sonnet55_high',
                                                         'read_only_review': False}},
                    profile=dict(audit_profile),
                )
                args = SimpleNamespace(
                    stage='plan', dry_run=False, access='write', fast=False,
                    usage_cache=str(self.root / 'usage.json'), no_score=True, score=False,
                    keep_whole=None, score_timeout=5,
                )
                with patch.object(allocator, 'plan', side_effect=lambda *a, **kw: copy.deepcopy(fake_plan)):
                    result, code = route_judge.plan_task(task, args)
                self.assertEqual(code, 0, result)
                dec = registry.decision_record(result['decision_id'])
                self.assertIs(dec['allocation_task']['needs']['read_only_review'], False)
                row = registry.prepare(
                    result['decision_id'], task, self.launch, self.usage,
                    accounts=self.accounts, now=self.now, resume_agent_id=agent_id, access=access_arg,
                )
                self.assertFalse(row['read_only_review'])
                self.assertEqual(row['access'], 'write')
                self.assertEqual(row.get('chain_id'), 'chain-w1')
                registry.claim(row['request'], parent_id='parent-a', now=self.now)
                registry.observe(row['dispatch_id'], self.snapshot(row, id=agent_id, status='running'), now=self.now)
                registry.observe(row['dispatch_id'],
                                 self.snapshot(row, id=agent_id, status='idle', attentionReason='finished'),
                                 now=self.now + timedelta(seconds=10))
                (agents_dir / f'{agent_id}.json').write_text(
                    json.dumps({'id': agent_id, 'status': 'idle', 'labels': {'router.parent_id': 'parent-a'}}),
                    encoding='utf-8',
                )
                seen_ids.append(agent_id)

        # Genuine read-only reviewer (needs omits read_only_review, profile has code_audit + read_only_review=True).
        ro_task = dict(self.task, task_id='t-w1-ro', objective='Audit diff', profile=dict(audit_profile))
        ro_dec = self.issue(ro_task)
        ro_row = registry.prepare(
            ro_dec['decision_id'], ro_task, self.launch, self.usage,
            accounts=self.accounts, now=self.now, access=None,
        )
        self.assertTrue(ro_row['read_only_review'])
        registry.claim(ro_row['request'], parent_id='parent-a', now=self.now)
        registry.observe(ro_row['dispatch_id'], self.snapshot(ro_row, id='agent-ro', status='running'), now=self.now)
        registry.observe(ro_row['dispatch_id'],
                         self.snapshot(ro_row, id='agent-ro', status='idle', attentionReason='finished'),
                         now=self.now + timedelta(seconds=10))
        (agents_dir / 'agent-ro.json').write_text(
            json.dumps({'id': 'agent-ro', 'status': 'idle', 'labels': {'router.parent_id': 'parent-a'}}),
            encoding='utf-8',
        )

        workers = registry.reusable_workers('parent-a', now=self.now + timedelta(seconds=20))
        by_id = {w['agent_id']: w for w in workers}
        self.assertTrue(set(seen_ids + ['agent-ro']).issubset(by_id))
        for aid in seen_ids:
            self.assertFalse(by_id[aid]['read_only_review'])
        self.assertEqual([w['agent_id'] for w in roll.independent_reviewers(workers)], ['agent-ro'])

    def test_compact_slims_prunes_expires_external_is_idempotent_and_preserves_calibration_and_resume(self):
        import importlib.util
        import sqlite3
        old_created = registry.stamp(self.now - timedelta(days=40))
        old_valid = registry.stamp(self.now - timedelta(days=39))
        old_hard = registry.stamp(self.now - timedelta(days=35))
        mid_created = registry.stamp(self.now - timedelta(days=3))
        mid_valid = registry.stamp(self.now - timedelta(days=2))
        future_hard = registry.stamp(self.now + timedelta(hours=1))
        past_hard = registry.stamp(self.now - timedelta(minutes=5))

        with registry.transaction() as conn:
            # Old pruned decision whose constraint must be backfilled onto its settled dispatch.
            conn.execute('INSERT INTO decisions(id, data) VALUES (?, ?)', ('dec-old', json.dumps({
                'decision_id': 'dec-old', 'task_id': 't-old', 'parent_id': 'parent-a',
                'created_at': old_created, 'valid_until': old_valid, 'constraint': 'explicit_resume',
                'task': {'objective': 'x' * 24576}, 'allocation_task': {'pad': 'y' * 24576},
                'bundle': self.bundle,
            })))
            # Expired decision within retention window -> slimmed, preserving chain.worker.agent_id for calibration.
            conn.execute('INSERT INTO decisions(id, data) VALUES (?, ?)', ('dec-mid', json.dumps({
                'decision_id': 'dec-mid', 'task_id': 't-mid', 'parent_id': 'parent-a',
                'created_at': mid_created, 'valid_until': mid_valid, 'from_roll': True,
                'bound': True, 'dispatchable': True, 'bundle': self.bundle,
                'task': {'objective': 'm' * 24576},
                'allocation_task': {'chain': {'worker': {'agent_id': 'w-mid'}}, 'pad': 'n' * 24576},
            })))
            # Old decision referenced by an active dispatch -> protected.
            conn.execute('INSERT INTO decisions(id, data) VALUES (?, ?)', ('dec-active', json.dumps({
                'decision_id': 'dec-active', 'task_id': 't-active', 'parent_id': 'parent-a',
                'created_at': old_created, 'valid_until': old_valid, 'constraint': 'explicit_resume',
                'task': {'objective': 'keep-me'}, 'bundle': self.bundle,
            })))
            registry.save(conn, {
                'dispatch_id': 'd-old-term', 'decision_id': 'dec-old', 'state': 'completed',
                'created_at': old_created, 'hard_until': old_hard, 'bundle': self.bundle,
                'usage': {'big': 'u' * 24576}, 'fallback_prompt': 'p' * 8192,
                'request': {'title': 'Preserved title', 'initialPrompt': 'i' * 24576, 'cwd': 'D:/work'},
                'events': [{'state': 'completed', 'at': old_hard}],
                'ground_truth_recorded_at': old_hard,
            })
            registry.save(conn, {
                'dispatch_id': 'd-active', 'decision_id': 'dec-active', 'state': 'started',
                'created_at': old_created, 'lease_until': future_hard, 'hard_until': future_hard,
                'bundle': self.bundle, 'expected_usd': 1.0, 'usage': {'live': True}, 'events': [{'state': 'started'}],
            })
            registry.save(conn, {
                'dispatch_id': 'dot:ext-1', 'decision_id': 'dec-ext', 'state': registry.EXTERNAL_LAUNCHED,
                'dispatch_mode': 'dot', 'external_id': 'ext-1',
                'created_at': mid_created, 'hard_until': past_hard, 'bundle': self.bundle, 'events': [],
            })

        # held_records tolerates slimmed/missing 'usage' keys.
        held = registry.held_records([{
            'dispatch_id': 'h-no-usage', 'decision_id': 'dh', 'state': 'started',
            'created_at': registry.stamp(self.now), 'lease_until': future_hard,
            'bundle': self.bundle, 'expected_usd': 1.0,
        }], self.now)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]['usage'], {})

        # maybe_compact fast path skips compaction below min_bytes.
        with patch.object(registry, 'compact') as compact_spy:
            self.assertIsNone(registry.maybe_compact(now=self.now, min_bytes=100 * 1024 * 1024))
            compact_spy.assert_not_called()

        summary1 = registry.compact(now=self.now, decision_retention_days=30, vacuum=True)
        self.assertEqual(summary1['expired_external'], 1)
        self.assertEqual(summary1['slimmed_dispatches'], 1)
        self.assertEqual(summary1['slimmed_decisions'], 1)
        self.assertEqual(summary1['pruned_decisions'], 1)
        self.assertTrue(summary1['vacuumed'])
        self.assertLess(summary1['bytes_after'], summary1['bytes_before'])

        old_row = registry.inspect('d-old-term')
        self.assertNotIn('usage', old_row)
        self.assertNotIn('fallback_prompt', old_row)
        self.assertNotIn('initialPrompt', old_row['request'])
        self.assertEqual(old_row['request']['title'], 'Preserved title')
        self.assertEqual(old_row['ground_truth_recorded_at'], old_hard)
        self.assertEqual(old_row['constraint'], 'explicit_resume')
        with self.assertRaises(registry.Refused):
            registry.decision_record('dec-old')
        self.assertTrue(registry.named_resume(old_row))
        self.assertFalse(registry.named_resume({'decision_id': 'dec-old'}))

        mid_dec = registry.decision_record('dec-mid')
        self.assertIsNotNone(mid_dec)
        self.assertNotIn('task', mid_dec)
        self.assertEqual(mid_dec['allocation_task'], {'chain': {'worker': {'agent_id': 'w-mid'}}})

        self.assertIsNotNone(registry.decision_record('dec-active'))
        self.assertEqual(registry.inspect('dot:ext-1')['state'], 'expired')
        late = registry.complete_external('dot', 'ext-1', now=self.now + timedelta(minutes=2))
        self.assertEqual(late['state'], 'completed')

        # Second pass is completely idempotent.
        summary2 = registry.compact(now=self.now, decision_retention_days=30, vacuum=True)
        self.assertEqual(
            (summary2['slimmed_dispatches'], summary2['slimmed_decisions'],
             summary2['pruned_decisions'], summary2['expired_external'], summary2['vacuumed']),
            (0, 0, 0, 0, False),
        )

        # maybe_compact respects interval_seconds after recording last_compact_at.
        with patch.object(registry, 'compact') as compact_spy:
            self.assertIsNone(registry.maybe_compact(now=self.now + timedelta(seconds=60), min_bytes=1,
                                                     interval_seconds=86400))
            compact_spy.assert_not_called()

        # calibration_report still reads the compacted DB and preserves chain worker link.
        cal_path = Path(__file__).resolve().parents[3] / 'audit' / 'calibration_report.py'
        spec = importlib.util.spec_from_file_location('calibration_report', cal_path)
        cal = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cal)
        rows, decisions, skipped = cal.read_dispatches(registry.db_path())
        self.assertFalse(skipped)
        self.assertTrue(any(r['dispatch_id'] == 'd-old-term' for r in rows))
        self.assertEqual(decisions['dec-mid']['worker'], 'w-mid')

        # reconcile triggers maybe_compact best-effort ONLY when dispatch_id is None and carry_fallback is True.
        with patch.object(registry, 'maybe_compact', side_effect=sqlite3.OperationalError('locked')) as mc:
            flow.reconcile(dispatch_id='d-active', carry_fallback=True, now=self.now)
            flow.reconcile(dispatch_id=None, carry_fallback=False, now=self.now)
            self.assertEqual(mc.call_count, 0)
            flow.reconcile(dispatch_id=None, carry_fallback=True, now=self.now)
            self.assertEqual(mc.call_count, 1)

    def test_reconcile_and_start_cli_omit_usage_from_active_reservations_while_registry_keeps_it(self):
        row = self.prepare(self.issue())
        raw = registry.reservations(now=self.now)
        self.assertTrue(raw)
        self.assertTrue(all('usage' in rec for rec in raw))

        with patch.object(flow, 'reconcile', return_value=[]), \
                patch.object(flow, 'end_notices', side_effect=lambda ans: ans):
            for action, did in (('reconcile', None), ('start', row['dispatch_id'])):
                args = SimpleNamespace(stage='dispatch', dispatch_action=action, dispatch_id=did, carry_fallback=False)
                out = flow.cli(args)
                self.assertTrue(out['active_reservations'])
                for rec in out['active_reservations']:
                    self.assertNotIn('usage', rec)
                    self.assertEqual(rec['dispatch_id'], row['dispatch_id'])
                    self.assertIn('bundle', rec)
        self.assertTrue(all('usage' in rec for rec in registry.reservations(now=self.now)))

    def test_fallback_replay_after_slim_and_prune_expired_close_and_chain_root_protection(self):
        import dispatch_fallback as fb
        old_created = registry.stamp(self.now - timedelta(days=40))
        old_valid = registry.stamp(self.now - timedelta(days=39))
        old_hard = registry.stamp(self.now - timedelta(days=35))
        future_hard = registry.stamp(self.now + timedelta(hours=1))
        receipt = {
            'action': 'final', 'result': 'blocked', 'covered': True,
            'root_dispatch_id': 'd-final-root', 'attempts': [], 'lines': [], 'text': 'stored receipt',
        }
        with registry.transaction() as conn:
            # Finalized, slimmed root whose decision is pruned -> repeated handle()/abandon() return stored receipt.
            registry.save(conn, {
                'dispatch_id': 'd-final-root', 'decision_id': 'dec-final-pruned', 'state': 'failed',
                'parent_id': 'parent-a', 'created_at': old_created, 'hard_until': old_hard,
                'bundle': self.bundle, 'request': {'title': 'Done'}, 'events': [{'state': 'failed'}],
                'fallback': {'state': 'final', 'handled': {'d-final-root': receipt},
                             'outcome': {'result': 'blocked', 'next_action': 'stored receipt'}},
            })
            # Expired non-final failed root (slimmed, decision missing) -> closed without KeyError/Refused.
            registry.save(conn, {
                'dispatch_id': 'd-exp-root', 'decision_id': 'dec-exp-pruned', 'state': 'failed',
                'parent_id': 'parent-a', 'agent_id': 'agent-exp',
                'created_at': old_created, 'hard_until': old_hard, 'bundle': self.bundle,
                'request': {'title': 'Expired'}, 'events': [{'state': 'failed'}],
                'fallback': {'state': 'retrying', 'retry_of': 'd-exp-root',
                             'retry_at': old_hard, 'until': future_hard,
                             'handled': {'d-exp-root': {'action': 'scheduled', 'retry_at': old_hard}}},
            })
            # Expired completed row -> abandon() returns unchanged without Chain.of.
            registry.save(conn, {
                'dispatch_id': 'd-exp-done', 'decision_id': 'dec-exp-done-pruned', 'state': 'completed',
                'parent_id': 'parent-a', 'created_at': old_created, 'hard_until': old_hard,
                'bundle': self.bundle, 'request': {'title': 'Completed'}, 'events': [{'state': 'completed'}],
            })
            # Settled root whose child attempt is active -> compact() must protect root row AND root decision.
            conn.execute('INSERT INTO decisions(id, data) VALUES (?, ?)', ('dec-chain-root', json.dumps({
                'decision_id': 'dec-chain-root', 'task_id': 't-chain', 'parent_id': 'parent-a',
                'created_at': old_created, 'valid_until': old_valid,
                'task': {'objective': 'keep-chain-root'}, 'bundle': self.bundle,
            })))
            registry.save(conn, {
                'dispatch_id': 'd-chain-root', 'decision_id': 'dec-chain-root', 'state': 'failed',
                'parent_id': 'parent-a', 'created_at': old_created, 'hard_until': old_hard,
                'bundle': self.bundle, 'fallback_prompt': 'original prompt',
                'request': {'title': 'Chain root', 'initialPrompt': 'original prompt'},
                'events': [{'state': 'failed'}],
            })
            registry.save(conn, {
                'dispatch_id': 'd-chain-child', 'decision_id': 'dec-chain-child', 'attempt_of': 'd-chain-root',
                'state': 'started', 'parent_id': 'parent-a',
                'created_at': registry.stamp(self.now), 'lease_until': future_hard, 'hard_until': future_hard,
                'bundle': self.bundle, 'expected_usd': 1.0, 'events': [{'state': 'started'}],
            })

        with patch.object(fb.Chain, 'of', side_effect=AssertionError('Chain.of must not run')), \
                patch.object(fb, '_queue_final_fallback_notice'):
            self.assertEqual(fb.handle('d-final-root'), receipt)
            self.assertEqual(fb.abandon('d-final-root'), receipt)
            closed = fb.handle('d-exp-root')
            self.assertEqual((closed['action'], closed['result']), ('final', 'not_relaunched'))
            # Repeated call returns the exact stored closure receipt.
            self.assertEqual(fb.handle('d-exp-root'), closed)
            exp_after = registry.inspect('d-exp-root')
            self.assertNotIn('retry_at', exp_after['fallback'])
            self.assertNotIn('until', exp_after['fallback'])
            self.assertEqual(fb.abandon('d-exp-done')['action'], 'unchanged')

        registry.compact(now=self.now, decision_retention_days=30, vacuum=False)
        root_after = registry.inspect('d-chain-root')
        self.assertEqual(root_after['request']['initialPrompt'], 'original prompt')
        self.assertEqual(root_after['fallback_prompt'], 'original prompt')
        self.assertIsNotNone(registry.decision_record('dec-chain-root'))

    def test_rotated_away_worker_backfill_and_unlaunched_from_roll_tombstone(self):
        import importlib.util
        old_created = registry.stamp(self.now - timedelta(days=40))
        old_valid = registry.stamp(self.now - timedelta(days=39))
        old_hard = registry.stamp(self.now - timedelta(days=35))
        with registry.transaction() as conn:
            conn.execute('INSERT INTO decisions(id, data) VALUES (?, ?)', ('dec-rot', json.dumps({
                'decision_id': 'dec-rot', 'task_id': 't-rot', 'parent_id': 'parent-a',
                'created_at': old_created, 'valid_until': old_valid,
                'allocation_task': {'chain': {'worker': {'agent_id': 'w-rot'}}, 'pad': 'x' * 8192},
                'bundle': self.bundle,
            })))
            # Already-slimmed dispatch lacking chain_worker_agent_id.
            registry.save(conn, {
                'dispatch_id': 'd-rot', 'decision_id': 'dec-rot', 'state': 'completed',
                'created_at': old_created, 'hard_until': old_hard, 'bundle': self.bundle,
                'request': {'title': 'Rotated'}, 'events': [{'state': 'completed'}], 'constraint': None,
            })
            # Unlaunched >30d from_roll decision -> slimmed to minimal tombstone, kept in roll_decision_ids().
            conn.execute('INSERT INTO decisions(id, data) VALUES (?, ?)', ('dec-unlaunched-roll', json.dumps({
                'decision_id': 'dec-unlaunched-roll', 'task_id': 't-roll', 'parent_id': 'parent-a',
                'from_roll': True, 'created_at': old_created, 'valid_until': old_valid,
                'task': {'objective': 'r' * 16384}, 'allocation_task': {'pad': 'a' * 16384},
                'bundle': self.bundle,
            })))

        s1 = registry.compact(now=self.now, decision_retention_days=30, vacuum=True)
        self.assertEqual(s1['pruned_decisions'], 1)
        self.assertEqual(s1['slimmed_decisions'], 1)
        self.assertEqual(registry.inspect('d-rot')['chain_worker_agent_id'], 'w-rot')
        with self.assertRaises(registry.Refused):
            registry.decision_record('dec-rot')
        tombstone = registry.decision_record('dec-unlaunched-roll')
        self.assertEqual(tombstone, {
            'decision_id': 'dec-unlaunched-roll', 'from_roll': True,
            'created_at': old_created, 'valid_until': old_valid,
        })
        self.assertIn('dec-unlaunched-roll', registry.roll_decision_ids(registry.db_path()))

        s2 = registry.compact(now=self.now, decision_retention_days=30, vacuum=True)
        self.assertEqual(
            (s2['slimmed_dispatches'], s2['slimmed_decisions'], s2['pruned_decisions'], s2['vacuumed']),
            (0, 0, 0, False),
        )

        cal_path = Path(__file__).resolve().parents[3] / 'audit' / 'calibration_report.py'
        spec = importlib.util.spec_from_file_location('calibration_report_rot', cal_path)
        cal = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cal)
        rows, decisions, skipped = cal.read_dispatches(registry.db_path())
        self.assertFalse(skipped)
        self.assertNotIn('dec-rot', decisions)
        rot_row = {**next(r for r in rows if r['dispatch_id'] == 'd-rot'),
                   'decision_id': 'dec-rot-after', 'created_at': registry.stamp(self.now)}
        prev_row = {'dispatch_id': 'd-prev', 'agent_id': 'w-rot',
                    'created_at': registry.stamp(self.now - timedelta(hours=1))}
        away, unlinked = cal.rotated_away([prev_row, rot_row], decisions, {'dec-rot-after': {'action': 'rotate'}})
        self.assertEqual((away, unlinked), ({'d-prev'}, 0))

    def test_transaction_restores_wal_if_external_connection_switches_journal_mode(self):
        import sqlite3
        with registry.transaction() as conn:
            self.assertEqual(str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
        ext = sqlite3.connect(registry.db_path(), isolation_level=None)
        try:
            self.assertEqual(str(ext.execute('PRAGMA journal_mode=DELETE').fetchone()[0]).lower(), 'delete')
        finally:
            ext.close()
        with registry.transaction() as conn:
            self.assertEqual(str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')

    def test_compact_single_flight_lease_and_locked_vacuum_retry(self):
        import sqlite3
        with registry.transaction() as conn:
            registry.save(conn, {
                'dispatch_id': 'd-vac', 'decision_id': 'dec-vac', 'state': 'completed',
                'created_at': registry.stamp(self.now - timedelta(days=5)),
                'hard_until': registry.stamp(self.now - timedelta(days=4)),
                'bundle': self.bundle, 'usage': {'big': 'v' * 16384}, 'events': [],
            })
            registry._meta_set(conn, 'compact_lease_until', registry.stamp(self.now + timedelta(seconds=120)))

        # Active lease prevents maybe_compact from running.
        self.assertIsNone(registry.maybe_compact(now=self.now, min_bytes=1, interval_seconds=86400))

        # Expire lease; simulate locked VACUUM.
        with registry.transaction() as conn:
            registry._meta_set(conn, 'compact_lease_until', registry.stamp(self.now - timedelta(seconds=1)))

        real_connect = sqlite3.connect

        class LockedVacConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args):
                if sql.strip().upper() == 'VACUUM':
                    raise sqlite3.OperationalError('database is locked')
                return self._inner.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def fake_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            return LockedVacConn(conn) if kwargs.get('isolation_level') is None else conn

        with patch.object(registry.sqlite3, 'connect', side_effect=fake_connect):
            res = registry.maybe_compact(now=self.now, min_bytes=1, interval_seconds=86400)
        self.assertIsNotNone(res)
        self.assertFalse(res['vacuumed'])
        self.assertIn('locked', res['vacuum_error'])
        self.assertIn('checkpoint_busy', res)

        ro = registry._read_only(registry.db_path())
        try:
            meta = dict(ro.execute('SELECT key, value FROM meta').fetchall())
        finally:
            ro.close()
        self.assertNotIn('compact_lease_until', meta)
        self.assertEqual(meta['vacuum_pending'], '1')
        self.assertEqual(meta['vacuum_retry_after'], registry.stamp(self.now + timedelta(seconds=registry.VACUUM_RETRY_SECONDS)))

        # Before retry window elapses, maybe_compact stays skipped.
        self.assertIsNone(registry.maybe_compact(now=self.now + timedelta(seconds=60), min_bytes=1, interval_seconds=86400))
        # After retry window elapses (still well within 24h interval), VACUUM retries and clears pending state.
        retried = registry.maybe_compact(now=self.now + timedelta(seconds=registry.VACUUM_RETRY_SECONDS + 1),
                                         min_bytes=1, interval_seconds=86400)
        self.assertIsNotNone(retried)
        self.assertTrue(retried['vacuumed'])
        ro = registry._read_only(registry.db_path())
        try:
            meta_after = dict(ro.execute('SELECT key, value FROM meta').fetchall())
        finally:
            ro.close()
        self.assertEqual(meta_after['vacuum_pending'], '0')
        self.assertNotIn('vacuum_retry_after', meta_after)
        self.assertNotIn('compact_lease_until', meta_after)

    def test_prepare_refuses_slimmed_and_tombstoned_expired_decisions_and_keeps_settled_idempotent_read(self):
        expected = 'Decision expired, deferred or requires a new route; run plan or record again'
        t_slim = dict(self.task, task_id='t-slim-exp')
        t_tomb = dict(self.task, task_id='t-tomb-exp')
        t_done = dict(self.task, task_id='t-slim-done')
        t_other = dict(self.task, task_id='t-slim-other')
        plan_result = {'stage': 'plan', 'choice': 'lab_sonnet55_high', 'selected_bundle': self.bundle,
                       'decision': {'action': 'start'}}
        dec_slim = registry.issue(plan_result, t_slim, now=self.now - timedelta(days=2), from_roll=True)
        dec_tomb = registry.issue(plan_result, t_tomb, now=self.now - timedelta(days=40), from_roll=True)
        dec_done = registry.issue(plan_result, t_done, now=self.now - timedelta(days=2), from_roll=True)
        settled = registry.prepare(dec_done['decision_id'], t_done, self.launch, self.usage,
                                   accounts=self.accounts, now=self.now - timedelta(days=2))
        with registry.transaction() as conn:
            row = registry.get(conn, 'dispatches', settled['dispatch_id'])
            registry.event(row, 'completed', self.now - timedelta(days=2) + timedelta(minutes=5))
            row['hard_until'] = registry.stamp(self.now - timedelta(days=1))
            registry.save(conn, row)
        registry.compact(now=self.now, decision_retention_days=30, vacuum=False)
        self.assertNotIn('task_hash', registry.decision_record(dec_slim['decision_id']))
        tomb_doc = registry.decision_record(dec_tomb['decision_id'])
        self.assertNotIn('bound', tomb_doc)
        self.assertNotIn('task_hash', tomb_doc)
        for did, task in ((dec_slim['decision_id'], t_slim), (dec_tomb['decision_id'], t_tomb)):
            with self.assertRaises(registry.Refused) as ctx:
                registry.prepare(did, task, self.launch, self.usage, accounts=self.accounts, now=self.now)
            self.assertEqual(str(ctx.exception), expected)
        replayed = registry.prepare(dec_done['decision_id'], t_done, self.launch, self.usage,
                                    accounts=self.accounts, now=self.now)
        self.assertEqual(replayed['dispatch_id'], settled['dispatch_id'])
        with self.assertRaises(registry.Refused) as ctx:
            registry.prepare(dec_done['decision_id'], t_other, self.launch, self.usage,
                             accounts=self.accounts, now=self.now)
        self.assertEqual(str(ctx.exception), expected)

    def test_compact_keeps_pending_when_checkpoint_busy_and_retries_checkpoint_only(self):
        import sqlite3
        with registry.transaction() as conn:
            registry.save(conn, {
                'dispatch_id': 'd-cp-busy', 'decision_id': 'dec-cp-busy', 'state': 'completed',
                'created_at': registry.stamp(self.now - timedelta(days=5)),
                'hard_until': registry.stamp(self.now - timedelta(days=4)),
                'bundle': self.bundle, 'usage': {'big': 'v' * 32768}, 'events': [],
            })
        reader = sqlite3.connect(registry.db_path(), isolation_level=None)
        reader.execute('BEGIN')
        reader.execute('SELECT COUNT(*) FROM dispatches').fetchone()
        real_connect = sqlite3.connect

        class ShortBusyVacConn:
            def __init__(self, inner, forbid_vacuum=False):
                self._inner = inner
                self._forbid_vacuum = forbid_vacuum

            def execute(self, sql, *args):
                upper = sql.strip().upper()
                if upper.startswith('PRAGMA BUSY_TIMEOUT'):
                    return self._inner.execute('PRAGMA busy_timeout = 100')
                if self._forbid_vacuum and upper == 'VACUUM':
                    raise AssertionError('checkpoint-only retry must not run VACUUM')
                return self._inner.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        try:
            with patch.object(
                registry.sqlite3, 'connect',
                side_effect=lambda *a, **kw: ShortBusyVacConn(real_connect(*a, **kw))
                if kw.get('isolation_level') is None else real_connect(*a, **kw),
            ):
                res = registry.compact(now=self.now, vacuum=True)
        finally:
            reader.execute('ROLLBACK')
            reader.close()

        self.assertEqual(res['slimmed_dispatches'], 1)
        self.assertTrue(res['vacuumed'])
        self.assertTrue(res['checkpoint_busy'])
        ro = registry._read_only(registry.db_path())
        try:
            meta = dict(ro.execute('SELECT key, value FROM meta').fetchall())
        finally:
            ro.close()
        self.assertEqual(meta['vacuum_pending'], '1')
        self.assertEqual(meta['vacuum_checkpoint_only'], '1')
        self.assertEqual(meta['vacuum_retry_after'], registry.stamp(self.now + timedelta(seconds=registry.VACUUM_RETRY_SECONDS)))
        self.assertIsNone(registry.maybe_compact(now=self.now + timedelta(seconds=60), min_bytes=1, interval_seconds=86400))

        with patch.object(
            registry.sqlite3, 'connect',
            side_effect=lambda *a, **kw: ShortBusyVacConn(real_connect(*a, **kw), forbid_vacuum=True)
            if kw.get('isolation_level') is None else real_connect(*a, **kw),
        ):
            retried = registry.maybe_compact(
                now=self.now + timedelta(seconds=registry.VACUUM_RETRY_SECONDS + 1),
                min_bytes=1, interval_seconds=86400,
            )
        self.assertIsNotNone(retried)
        self.assertFalse(retried['vacuumed'])
        self.assertFalse(retried['checkpoint_busy'])
        ro = registry._read_only(registry.db_path())
        try:
            meta_after = dict(ro.execute('SELECT key, value FROM meta').fetchall())
        finally:
            ro.close()
        self.assertEqual(meta_after['vacuum_pending'], '0')
        self.assertNotIn('vacuum_retry_after', meta_after)
        self.assertNotIn('vacuum_checkpoint_only', meta_after)
        wal_path = registry.db_path().with_name(registry.db_path().name + '-wal')
        if wal_path.exists():
            self.assertEqual(wal_path.stat().st_size, 0)
