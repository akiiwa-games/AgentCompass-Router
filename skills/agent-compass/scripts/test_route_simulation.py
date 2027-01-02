"""The routing simulation feeds usage through the allocator and accounts for every simulated task."""
from datetime import datetime, timedelta, timezone
import json
import unittest

import route_simulation as sim
from router_test_support import isolated_router_state
from test_fleet_parity import shipped_template, snapshot


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, discovery=False, policy=False)


NOW = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)


def window(usage, account, wid):
    return next(w for w in usage['accounts'][account]['windows'] if w['id'] == wid)


class UsageAwareSimulationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.accounts = sim.fresh_accounts(shipped_template(), snapshot())
        cls.policy = {'allowed_accounts': list(cls.accounts['accounts'])}

    def test_scarce_windows_reach_the_allocator_as_remaining_quota(self):
        usage = sim.snapshot(sim.synthetic_document(self.accounts, NOW, sim.STATES['claude scarce']), self.accounts, NOW)
        weekly = window(usage, 'claude', 'seven_day')
        self.assertAlmostEqual(weekly['remaining_pct_before_reset'], 100 - sim.SCARCE_USED)
        self.assertGreater(weekly['seconds_until_reset'], 0)
        self.assertAlmostEqual(window(usage, 'codex', 'usage')['remaining_pct_before_reset'], 100 - sim.AMPLE_USED)

    def test_simulation_counts_each_task_in_both_aggregations(self):
        tasks = sim.grid_tasks(self.accounts)[:2]
        for state in ('ample', 'claude scarce'):
            with self.subTest(state=state):
                usage = sim.usage_for(state, self.accounts, NOW)
                by_bundle, by_model, seen = sim.run_state(self.accounts, usage, NOW, tasks, self.policy)
                self.assertEqual(sum(by_bundle.values()), len(tasks))
                self.assertEqual(sum(by_model.values()), len(tasks))
                self.assertTrue(any(row['eligible'] for row in seen.values()))
                for row in seen.values():
                    self.assertEqual(len(row['gaps']), row['eligible'])

    def test_stale_readings_are_not_priced_as_scarce_or_ample(self):
        usage = sim.snapshot(sim.synthetic_document(self.accounts, NOW, 'stale'), self.accounts, NOW)
        weekly = window(usage, 'claude', 'seven_day')
        self.assertIsNone(weekly['remaining_pct_before_reset'])

    def test_ledger_usage_replays_through_the_same_pipeline(self):
        at = NOW - timedelta(days=2)
        compact = {'claude': {'status': 'ok', 'fetched_at': at.isoformat(),
                              'windows': [{'id': 'seven_day', 'used_pct': 72.0,
                                           'resets_at': (at + timedelta(days=3)).isoformat()}]}}
        usage = sim.snapshot(sim.ledger_document(compact), self.accounts, at)
        weekly = window(usage, 'claude', 'seven_day')
        self.assertAlmostEqual(weekly['remaining_pct_before_reset'], 28.0)
        self.assertAlmostEqual(weekly['seconds_until_reset'], 3 * 86400, delta=1)


    def test_a_pooled_window_keeps_its_members_through_the_ledger_and_an_old_pooled_record_is_skipped(self):
        # A replay reads a pool member by member as routing does (owner 2026-11-24); a record of a pooled window without
        # its members (older ledgers, marked pooled from the live cache) is not read, never priced as one merged window.
        import decision_ledger
        at = NOW - timedelta(days=2)
        members = [{'label': 'member-1', 'used_pct': 0.0, 'resets_at': (at + timedelta(days=5)).isoformat()},
                   {'label': 'member-2', 'used_pct': 30.0, 'resets_at': (at + timedelta(days=3)).isoformat()}]
        reading = {'id': 'seven_day', 'used_pct': 15.0, 'resets_at': members[0]['resets_at'], 'accounts': 2,
                   'members': members}
        digest = decision_ledger.usage_digest({'accounts': {'claude': {'status': 'ok', 'fetched_at': at.isoformat(),
                                                                   'windows': [reading]}}})
        kept = digest['claude']['windows'][0]
        self.assertEqual((kept['accounts'], [m['used_pct'] for m in kept['members']]), (2, [0.0, 30.0]))
        self.assertNotIn('label', json.dumps(kept))      # the ledger keeps positions, no label
        weekly = window(sim.snapshot(sim.ledger_document(digest), self.accounts, at), 'claude', 'seven_day')
        self.assertAlmostEqual(weekly['remaining_pct_before_reset'], 170.0)
        old = {'claude': {'status': 'ok', 'fetched_at': at.isoformat(),
                          'windows': [{k: reading[k] for k in ('id', 'used_pct', 'resets_at')}]}}
        weekly = window(sim.snapshot(sim.ledger_document(old, {'claude': {'seven_day': 2}}), self.accounts, at),
                        'claude', 'seven_day')
        self.assertIsNone(weekly['remaining_pct_before_reset'])

    def test_the_pool_account_set_reads_its_members_as_the_collector_writes_them(self):
        # Review F2: the simulated pool is written in the collector's shape (one member window per login), so each of
        # its windows reads the members' sum, `pools` times what the same account alone reads, in every state.
        pooled, pools = sim.accounts_for('fresh', 'magpie pool (3x claude pro)')
        alone, _ = sim.accounts_for('fresh', 'claude pro')
        for state in ('ample', 'claude scarce', '5h-only scarce', 'claude tight'):
            many, one = sim.usage_for(state, pooled, NOW, pools), sim.usage_for(state, alone, NOW)
            for wid in ('five_hour', 'seven_day'):
                with self.subTest(state=state, wid=wid):
                    w1 = window(one, 'claude', wid)
                    self.assertIsNotNone(w1['remaining_pct_before_reset'])
                    self.assertAlmostEqual(window(many, 'claude', wid)['remaining_pct_before_reset'],
                                           pools['claude'] * w1['remaining_pct_before_reset'])

    def test_old_shape_ledger_rows_are_skipped_with_a_warning_count(self):
        import json
        from pathlib import Path
        import tempfile
        from router_test_support import profile
        current_profile = profile(local_only=True, expected_hours=0.5)
        missing_required = {k: v for k, v in current_profile.items() if k != 'primary_level'}
        pre_four_category = {
            **current_profile,
            'realtime_loop': True,
            'axis_demand': {'divergence': 1, 'global_rigor': 2, 'module_precision': 3, 'vision_tools': 1},
        }
        base_row = {
            'stage': 'plan', 'at': NOW.isoformat(), 'choice': 'sol_high',
            'kind': 'code_implementation', 'difficulty': 'hard', 'hours': 1.0,
            'usage': {'accounts': {}},
        }
        warnings = []
        with tempfile.TemporaryDirectory() as d:
            ledger_file = Path(d) / 'ledger.jsonl'
            rows = [
                {**base_row, 'decision_snapshot': {'task': {'objective': 'missing primary_level', 'expected_hours': 1.0, 'profile': missing_required}}},
                {**base_row, 'decision_snapshot': {'task': {'objective': 'pre four category', 'expected_hours': 1.0, 'profile': pre_four_category}}},
                {**base_row, 'decision_snapshot': {'task': {'objective': 'current row', 'expected_hours': 1.0, 'profile': current_profile}}},
            ]
            ledger_file.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
            out = sim.replay(path=ledger_file, accounts=self.accounts, warnings=warnings)
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0].get('unreplayable', False))
        self.assertIsNotNone(out[0]['choice'])
        self.assertTrue(any('skipped 2 older-shape ledger row(s)' in w for w in warnings), warnings)

    def test_unreadable_rotated_segment_is_not_silently_omitted(self):
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        import decision_ledger
        from router_test_support import profile

        current_profile = profile(local_only=True, expected_hours=0.5)
        row = {
            'stage': 'plan', 'at': NOW.isoformat(), 'choice': 'sol_high',
            'kind': 'code_implementation', 'difficulty': 'hard', 'hours': 1.0,
            'usage': {},
            'decision_snapshot': {'task': {'objective': 'current', 'expected_hours': 1.0, 'profile': current_profile}},
        }
        with tempfile.TemporaryDirectory() as d:
            active = Path(d) / 'router-ledger.jsonl'
            rotated = Path(d) / 'router-ledger.1.jsonl'
            rotated.write_text(json.dumps(dict(row, choice='older')) + '\n', encoding='utf-8')
            active.write_text(json.dumps(row) + '\n', encoding='utf-8')
            real_open = Path.open

            def lock_rotated(self_path, *args, **kwargs):
                if self_path == rotated:
                    raise PermissionError(13, 'sharing violation')
                return real_open(self_path, *args, **kwargs)

            with patch.object(Path, 'open', lock_rotated), patch.object(decision_ledger.time, 'sleep'):
                with self.assertRaisesRegex(OSError, 'unreadable_segment'):
                    sim.ledger_records(active)
                with self.assertRaisesRegex(OSError, 'unreadable_segment'):
                    sim.replay(path=active, accounts=self.accounts, warnings=None)
                warnings = []
                out = sim.replay(path=active, accounts=self.accounts, warnings=warnings)
            self.assertEqual(len(out), 1)
            self.assertTrue(any('incomplete two-segment ledger snapshot' in w and 'unreadable_segment' in w
                                for w in warnings), warnings)


if __name__ == '__main__':
    unittest.main()
