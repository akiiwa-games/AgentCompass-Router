"""Every plan decision is written to the ledger with the ranking and component scores it was made with."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import allocator
import account_fleet
import ledger_snapshot
import route_judge as router
import decision_ledger
from router_test_support import isolated_router_state, profile


class DecisionLedgerTests(unittest.TestCase):
    def setUp(self):
        isolated_router_state(self.addCleanup)
        self.now = datetime.now(timezone.utc)
        scorer_env = patch.dict(os.environ, {'ROUTER_DISABLE_LIVE_SCORER': '1'})
        scorer_env.start()
        self.addCleanup(scorer_env.stop)
        self.addCleanup(setattr, decision_ledger, 'LEDGER_WRITES', True)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.ledger = Path(self.directory.name) / 'ledger.jsonl'
        patcher = patch.object(decision_ledger, 'ledger_path', return_value=self.ledger)
        patcher.start()
        self.addCleanup(patcher.stop)
        window = lambda wid, used, hours: {'id': wid, 'used_pct': used, 'resets_at': (self.now + timedelta(hours=hours)).isoformat()}
        row = lambda *windows: {'fetched_at': self.now.isoformat(), 'available': True, 'stale': False, 'windows': list(windows)}
        self.cache = Path(self.directory.name) / 'usage-cache.json'
        self.cache.write_text(json.dumps({'providers': {
            'claude': row(window('five_hour', 10, 3), window('seven_day', 40, 100), window('weekly_fable', 0, 100)),
            'codex': row(window('usage', 40, 100)),
            'antigravity': row(window('gemini-5h', 10, 3), window('gemini-weekly', 20, 100))}}), encoding='utf-8')
        self.task = Path(self.directory.name) / 'task.json'
        self.task.write_text(json.dumps({'task': {
            'objective': 'Fix the pagination bug', 'work_kind': 'code_implementation', 'expected_hours': 1,
            'needs': {'local_only': True},
            'profile': profile(primary_level=3, local_only=True, expected_hours=1.0, reason='private reasoning')}}), encoding='utf-8')

    def run_plan(self, *extra):
        argv = ['route_judge.py', 'plan', '--input', str(self.task), '--usage-cache', str(self.cache), *extra]
        with patch('sys.argv', argv), patch('builtins.print') as shown:
            code = router.main()
        return code, json.loads(shown.call_args.args[0])

    def plan_rows(self):
        return [row for row in decision_ledger.read_ledger() if row.get('stage') == 'plan']

    def test_plan_line_carries_ranking_components_and_scoring_system(self):
        code, result = self.run_plan()
        self.assertEqual(code, 0)
        [line] = self.plan_rows()
        snapshot = line['decision_snapshot']
        self.assertEqual(snapshot['choice'], result['choice'])
        self.assertEqual(snapshot['v'], 1)
        ranking = snapshot['ranking']
        self.assertEqual(ranking[0]['id'], result['choice'])
        self.assertEqual(snapshot['ranking_total'], len(result['ranking']))
        self.assertEqual(snapshot['ranking_eligible'], sum(1 for c in result['ranking'] if not c['excluded']))
        live_eligible = [c for c in result['ranking'] if not c['excluded']]
        recorded_eligible = [row for row in ranking if not row['excluded']]
        self.assertEqual(len(recorded_eligible), min(len(live_eligible), ledger_snapshot.SNAPSHOT_FULL + ledger_snapshot.SNAPSHOT_COMPACT))
        for row, live in zip(recorded_eligible, live_eligible):
            self.assertEqual((row['id'], row['score']), (live['id'], round(live['score'], 4)))
        full = recorded_eligible[:ledger_snapshot.SNAPSHOT_FULL]
        # Full rows hold every component, the binding window and the money numbers the comparison table reads.
        winner, live = ranking[0], result['ranking'][0]
        self.assertEqual(winner['components'], {k: (round(v, 4) if isinstance(v, float) else v) for k, v in live['components'].items()})
        self.assertEqual(winner['capacity']['window'], live['capacity']['window'])
        self.assertEqual((winner['expected_pct'], winner['expected_usd']), (round(live['expected_pct'], 4), round(live['expected_usd'], 4)))
        self.assertEqual(winner['action'], live['action'])
        self.assertTrue({'creativity', 'coding', 'aesthetics', 'tool_operation'} <= set(winner['components']))
        self.assertTrue(all('capacity' in row or row['expected_pct'] is None for row in full if 'expected_pct' in row))
        # Blocked candidates keep their reasons; the scoring system and the task demand are recorded with the decision.
        blocked = [row for row in ranking if row['excluded']]
        self.assertTrue(blocked)
        self.assertTrue(all(row['score'] is None or row['excluded'] for row in blocked))
        decision = snapshot['decision']
        self.assertEqual(decision['system']['weights'], result['decision']['system']['weights'])
        self.assertEqual(decision['task']['axis_demand'], result['decision']['task']['axis_demand'])
        self.assertEqual(decision['action'], result['decision']['action'])
        self.assertNotIn('reason', decision['task']['profile'])                 # the classifier's free text is not copied
        self.assertNotIn('private reasoning', json.dumps(snapshot))

    def test_snapshot_is_bounded_so_the_ledger_stays_cheap_to_tail(self):
        _, result = self.run_plan()
        [line] = self.plan_rows()
        text = json.dumps(line)
        # The cap is the row limits (SNAPSHOT_FULL + SNAPSHOT_COMPACT eligible rows, SNAPSHOT_EXCLUDED blocked ones), not a byte
        # size tuned to one fixture: the recorded line is smaller than the whole ranking it was cut from, which the fleet's
        # size and the data's notes decide.
        ranking = line['decision_snapshot']['ranking']
        self.assertGreater(line['decision_snapshot']['ranking_total'], len(ranking), 'the fixture must exceed the row limits')
        self.assertLess(len(json.dumps(ranking)), len(json.dumps(result['ranking'])))
        eligible = [row for row in ranking if not row['excluded']]
        self.assertLessEqual(len(eligible), ledger_snapshot.SNAPSHOT_FULL + ledger_snapshot.SNAPSHOT_COMPACT)
        self.assertLessEqual(len(ranking) - len(eligible), ledger_snapshot.SNAPSHOT_EXCLUDED)
        omitted = line['decision_snapshot']['ranking_omitted']
        self.assertEqual(len(ranking) + omitted['eligible'] + omitted['excluded'], line['decision_snapshot']['ranking_total'])
        compact = eligible[ledger_snapshot.SNAPSHOT_FULL:]
        self.assertTrue(all('capacity' not in row and 'notes' not in row for row in compact))
        self.assertTrue(all({'fit', 'opportunity_cost'} <= set(row['components']) for row in compact))

    def test_dry_run_and_non_ranking_stages_write_no_snapshot(self):
        before = len(decision_ledger.read_ledger())
        self.run_plan('--dry-run')
        self.assertEqual(len(decision_ledger.read_ledger()), before)
        self.assertIsNone(decision_ledger.decision_snapshot({'stage': 'record'}))
        self.assertIsNone(ledger_snapshot.decision_snapshot({'stage': 'record'}))

    def test_snapshot_survives_a_later_change_of_configuration_and_quota(self):
        self.run_plan()
        [before] = self.plan_rows()
        accounts = account_fleet.load_accounts()
        accounts['accounts']['codex']['verified'] = False             # the fleet is reconfigured afterwards
        later = allocator.plan({'work_kind': 'code_implementation', 'needs': {'local_only': True}, 'profile': profile(local_only=True)},
                               {'read_ok': True, 'accounts': {}}, self.now + timedelta(days=3), accounts=accounts, overrides=[])
        self.assertNotEqual(later['choice'], before['choice'])
        [after] = self.plan_rows()
        self.assertEqual(after, before)

    def test_tail_read_keeps_a_ledger_over_the_cap_usable(self):
        small = 4096
        with patch.object(decision_ledger, 'LEDGER_TAIL_BYTES', small):
            lines = [json.dumps({'v': 1, 'stage': 'plan', 'choice': f'bundle{i}', 'pad': 'x' * 200}) for i in range(100)]
            self.ledger.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            rows = decision_ledger.read_ledger()
        self.assertTrue(rows)
        self.assertLess(len(rows), 100)
        self.assertEqual(rows[-1]['choice'], 'bundle99')
        self.assertTrue(all(row['choice'].startswith('bundle') for row in rows))     # the cut first line is dropped, not parsed

    def test_ledger_rotates_at_max_bytes_reads_across_boundary_and_survives_replace_oserror(self):
        rotated = decision_ledger.rotated_ledger_path(self.ledger)
        with patch.object(decision_ledger, 'LEDGER_MAX_BYTES', 256):
            for i in range(6):
                self.assertTrue(decision_ledger.append_ledger({'v': 1, 'stage': 'plan', 'choice': f'c{i}', 'pad': 'x' * 60}))
        self.assertTrue(rotated.exists())
        self.assertTrue(self.ledger.exists())
        all_rows = decision_ledger.read_ledger(limit=10)
        self.assertEqual([r['choice'] for r in all_rows], [f'c{i}' for i in range(6)])
        # `limit` returns only the newest records across the rotated boundary in chronological order.
        newest_two = decision_ledger.read_ledger(limit=2)
        self.assertEqual([r['choice'] for r in newest_two], ['c4', 'c5'])
        # Tight LEDGER_TAIL_BYTES across active + rotated still returns chronological tail without partial-line errors.
        with patch.object(decision_ledger, 'LEDGER_TAIL_BYTES', 320):
            capped = decision_ledger.read_ledger(limit=10)
        self.assertTrue(capped)
        self.assertEqual(capped[-1]['choice'], 'c5')
        self.assertTrue(all(r['choice'] in {f'c{i}' for i in range(6)} for r in capped))
        # Transient Windows sharing violation during rotation must never drop the appended entry.
        with patch.object(decision_ledger, 'LEDGER_MAX_BYTES', 1), \
                patch.object(decision_ledger.os, 'replace', side_effect=PermissionError(13, 'sharing violation')):
            self.assertTrue(decision_ledger.append_ledger({'v': 1, 'stage': 'plan', 'choice': 'kept-on-winerror'}))
        self.assertEqual(decision_ledger.read_ledger(limit=1)[-1]['choice'], 'kept-on-winerror')

    def test_ledger_tail_boundary_keeps_complete_line_and_historical_readers_stream_segments(self):
        import plan_state_residue
        import route_simulation

        # Exact byte boundary preceded by '\n' keeps the full first line; offset mid-line drops only the fragment.
        first = json.dumps({'v': 1, 'stage': 'plan', 'choice': 'first'}) + '\n'
        second = json.dumps({'v': 1, 'stage': 'plan', 'choice': 'second'}) + '\n'
        self.ledger.write_bytes((first + second).encode('utf-8'))
        with patch.object(decision_ledger, 'LEDGER_TAIL_BYTES', len(second.encode('utf-8'))):
            self.assertEqual([r['choice'] for r in decision_ledger.read_ledger(limit=10)], ['second'])
        with patch.object(decision_ledger, 'LEDGER_TAIL_BYTES', len(second.encode('utf-8')) - 1):
            self.assertEqual(decision_ledger.read_ledger(limit=10), [])

        # Real append_ledger rotation feeds both route_simulation and plan_state_residue across segments.
        self.ledger.unlink(missing_ok=True)
        pooled = {'codex': {'windows': [{'id': 'usage', 'accounts': 2, 'used_pct': 10}]}}
        with patch.object(decision_ledger, 'LEDGER_MAX_BYTES', 350):
            for idx in range(4):
                self.assertTrue(decision_ledger.append_ledger({
                    'v': 1, 'at': f'2026-12-01T00:0{idx}:00+00:00', 'stage': 'plan',
                    'choice': f'p{idx}', 'decision_snapshot': {'task': {'objective': f'o{idx}'}},
                    'usage': pooled,
                }))
        segs = decision_ledger.ledger_segments(self.ledger)
        self.assertEqual(len(segs), 2)
        self.assertEqual([r['choice'] for r in route_simulation.ledger_records(self.ledger)], ['p0', 'p1', 'p2', 'p3'])
        self.assertEqual([r['choice'] for r in route_simulation.ledger_records(self.ledger, last=2)], ['p2', 'p3'])
        with self.assertRaises(FileNotFoundError):
            route_simulation.ledger_records(self.ledger.with_name('missing.jsonl'))

        findings = plan_state_residue.ledger_findings(self.ledger, {'codex'})
        self.assertEqual(len(findings), 1)
        self.assertIn('4 rows', findings[0]['detail'])
        self.assertEqual(plan_state_residue.ledger_findings(self.ledger.with_name('missing.jsonl'), {'codex'}), [])

    def test_two_segment_snapshot_flags_unreadable_archive_and_retries_concurrent_rotation(self):
        import plan_state_residue

        rotated = decision_ledger.rotated_ledger_path(self.ledger)
        pad = 'x' * 220
        pooled = {'codex': {'windows': [{'id': 'usage', 'accounts': 2, 'used_pct': 10}]}}
        row_for = lambda label: {
            'v': 1, 'at': '2026-12-01T00:00:00+00:00', 'stage': 'plan',
            'choice': label, 'pad': pad, 'usage': pooled,
        }
        with patch.object(decision_ledger, 'LEDGER_MAX_BYTES', 200):
            self.assertTrue(decision_ledger.append_ledger(row_for('A')))
            self.assertTrue(decision_ledger.append_ledger(row_for('B')))
        self.assertTrue(rotated.exists())
        self.assertTrue(self.ledger.exists())

        real_open = Path.open

        def lock_rotated(self_path, *args, **kwargs):
            if self_path == rotated:
                raise PermissionError(13, 'sharing violation')
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, 'open', lock_rotated), patch.object(decision_ledger.time, 'sleep'):
            snap = decision_ledger.read_two_segment_snapshot(self.ledger)
            residue_meta = {}
            findings = plan_state_residue.ledger_findings(self.ledger, {'codex'}, meta=residue_meta)
        self.assertTrue(snap['present'])
        self.assertFalse(snap['complete'])
        self.assertEqual(snap['retention_window'], 'two_segment')
        self.assertEqual(snap['incomplete_reason'], 'unreadable_segment')
        self.assertEqual([(s['role'], s['error']) for s in snap['unreadable_segments']], [('rotated', 'PermissionError')])
        self.assertEqual([json.loads(line)['choice'] for seg in snap['segments']
                          for line in decision_ledger.decode_segment_text(seg).splitlines() if line.strip()], ['B'])
        self.assertFalse(residue_meta['complete'])
        self.assertIn('ledger_incomplete', {f['kind'] for f in findings})

        # Deterministic rotation right after `rotated` is read and before `active` is opened must retry
        # and return the coherent post-rotation pair ['B', 'C'], never torn ['A', 'C'] missing 'B'.
        state = {'rotated_read': False, 'fired': False}

        def rotate_mid_read(self_path, *args, **kwargs):
            if self_path == rotated:
                state['rotated_read'] = True
            elif self_path == self.ledger and state['rotated_read'] and not state['fired']:
                state['fired'] = True
                with patch.object(Path, 'open', real_open), patch.object(decision_ledger, 'LEDGER_MAX_BYTES', 200):
                    self.assertTrue(decision_ledger.append_ledger(row_for('C')))
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, 'open', rotate_mid_read), patch.object(decision_ledger.time, 'sleep'):
            coherent = decision_ledger.read_two_segment_snapshot(self.ledger)
        self.assertTrue(state['fired'])
        self.assertTrue(coherent['complete'])
        self.assertGreaterEqual(coherent['attempts'], 2)
        choices = [json.loads(line)['choice'] for seg in coherent['segments']
                   for line in decision_ledger.decode_segment_text(seg).splitlines() if line.strip()]
        self.assertEqual(choices, ['B', 'C'])

        # Persistent instability across every attempt returns no torn rows and flags `unstable_generation`.
        counter = {'n': 0}

        def rotate_every_time(self_path, *args, **kwargs):
            if self_path == self.ledger:
                counter['n'] += 1
                with patch.object(Path, 'open', real_open), patch.object(decision_ledger, 'LEDGER_MAX_BYTES', 200):
                    self.assertTrue(decision_ledger.append_ledger(row_for(f'U{counter["n"]}')))
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, 'open', rotate_every_time), patch.object(decision_ledger.time, 'sleep'):
            unstable = decision_ledger.read_two_segment_snapshot(self.ledger, attempts=3)
        self.assertTrue(unstable['present'])
        self.assertFalse(unstable['complete'])
        self.assertEqual(unstable['incomplete_reason'], 'unstable_generation')
        self.assertEqual(unstable['segments'], [])


if __name__ == '__main__':
    unittest.main()
