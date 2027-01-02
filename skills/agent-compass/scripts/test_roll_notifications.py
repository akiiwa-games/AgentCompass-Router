"""Notification ownership and caller guidance, with no live workers."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

import roll
import subscription_cli
import turn_refusal
import worker_sessions

from router_test_support import isolated_router_state


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup)


class VerdictRunsAsTheCommand(unittest.TestCase):
    """Rule (`agentcompass.cli.runner_command`): `agentcompass continuation-verdict <id>` runs this file with `python -I`,
    which leaves the script's directory off the path, so the file finds its sibling modules itself. Without that every
    notification of a non-frozen install read `Continuation: unknown (verdict_unavailable)`."""

    def test_the_script_answers_a_verdict_under_isolated_mode(self):
        import subprocess
        import sys
        done = subprocess.run([sys.executable, '-I', '-X', 'utf8', worker_sessions.__file__, 'no-such-worker'],
                              capture_output=True, text=True, encoding='utf-8', timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        self.assertTrue(done.stdout.startswith('Continuation: '), done.stdout[:200])


class RollNotificationTests(unittest.TestCase):
    def setUp(self):
        # The account side of the verdict is test_turn_refusal.py's; here the carried context alone decides.
        patcher = patch.object(turn_refusal, 'worker_refusal', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_continuation_uses_carried_sum_and_threshold(self):
        with patch.object(worker_sessions, 'rotation_threshold', return_value=2000000):
            for context, expected in ((999999, 'same worker'), (1000000, 'rotate')):
                with self.subTest(context=context), patch.object(worker_sessions, 'session_state', return_value={
                    'compacted_tokens': 1000000, 'context_tokens': context,
                    'historical_context_tokens': 1, 'contextWindowUsedTokens': 99999999}):
                    self.assertIn(expected, worker_sessions.continuation_verdict('worker'))
            with patch.object(worker_sessions, 'session_state', return_value={
                    'compacted_tokens': 765142, 'context_tokens': 78253}):
                self.assertIn('carried 843,395', worker_sessions.continuation_verdict('worker'))

    def test_unreadable_carried_context_is_unknown(self):
        with patch.object(worker_sessions, 'session_state', return_value={
                'telemetry_status': 'unknown', 'telemetry_reason': 'missing_log',
                'contextWindowUsedTokens': 100, 'contextWindowMaxTokens': 200}):
            result = worker_sessions.continuation_verdict('worker')
        self.assertIn('Continuation: unknown (missing_log)', result)
        self.assertNotIn('Continuation: same worker', result)
        self.assertNotIn('Continuation: rotate', result)

    def test_compact_includes_worker_verdict(self):
        result = {'worker': {'agent_id': 'worker'}, 'continuation': 'Continuation: unknown (missing_log)'}
        self.assertEqual(roll.compact(result, 'launched', None)['continuation'], result['continuation'])

    def test_paseo_only_promises_registered_notifications(self):
        args = SimpleNamespace(title='test', workspace=None, wait=0)
        decision = {'decision_id': 'decision', 'selected_bundle': {'provider': 'codex'}}
        for status, expected in (
            ('watching', 'will be sent'), ('delivered', 'has been delivered'),
            ('stopped', 'must collect'), ('delivery_failed', 'must collect'),
            (None, 'must collect'),
        ):
            with self.subTest(status=status):
                receipt = {'state': 'started', 'agent_id': 'observed-worker', 'observed_at': '2026-11-01T00:00:00Z'}
                if status:
                    receipt['completion_notification'] = {'status': status}
                with patch.object(roll.dispatch_flow, 'reconcile'), \
                        patch.object(roll.registry, 'prepare', return_value={'dispatch_id': 'dispatch'}), \
                        patch.object(roll.dispatch_flow, 'launch', return_value=receipt):
                    result, code = roll.paseo(args, {}, decision, {}, 'fixture', 'parent', {})
                self.assertEqual(code, 0)
                self.assertIn(expected, result['next'])
                self.assertEqual(result['worker'].get('completion_notification'), receipt.get('completion_notification'))

    def test_watched_launched_next_action_forbids_shell_polling_and_tells_parent_to_end_turn(self):
        watching_result = {
            'dispatch_mode': 'paseo',
            'worker': {'agent_id': 'worker', 'completion_notification': {'status': 'watching'}},
        }
        watching_compact = roll.compact(watching_result, 'launched', None)
        self.assertIn('end your turn', watching_compact['next_action'])
        self.assertIn('do not sleep or poll', watching_compact['next_action'])

        delivered_result = {
            'dispatch_mode': 'paseo',
            'worker': {'agent_id': 'worker', 'completion_notification': {'status': 'delivered'}},
        }
        delivered_compact = roll.compact(delivered_result, 'launched', None)
        self.assertIn('has been delivered', delivered_compact['next_action'])
        self.assertIn('read that notification instead of waiting or polling', delivered_compact['next_action'])
        self.assertNotIn('end your turn', delivered_compact['next_action'])

    def test_fallback_result_relaunched_covers_watching_delivered_and_unconfirmed(self):
        decision = {'decision_id': 'decision', 'selected_bundle': {'provider': 'codex'}}
        bundle = {'provider': 'claude', 'account': 'claude-a', 'model': 'claude-opus-4-6', 'effort': 'medium'}
        for status, expected in (
            ('watching', 'end your turn to wait for it'),
            ('delivered', 'has been delivered'),
            ('stopped', 'No completion notification is confirmed'),
            (None, 'No completion notification is confirmed'),
        ):
            with self.subTest(status=status):
                receipt = {'dispatch_id': 'd2', 'state': 'started', 'agent_id': 'w2',
                           'observed_at': '2026-11-01T00:00:00Z'}
                if status is not None:
                    receipt['completion_notification'] = {'status': status}
                outcome = {'action': 'relaunched', 'dispatch_id': 'd2', 'lines': ['attempt 1'], 'receipt': receipt}
                with patch.object(roll.registry, 'inspect', return_value={**receipt, 'bundle': bundle}), \
                        patch.object(roll.dispatch_flow, 'public_chain', return_value=dict(receipt)):
                    result, code = roll.fallback_result({}, outcome, decision, 'parent', SimpleNamespace())
                self.assertEqual(code, 0)
                self.assertIn(expected, result['next'])
                if status == 'delivered':
                    self.assertIn('read that notification instead of waiting or polling', result['next'])
                    self.assertNotIn('end your turn', result['next'])

    def test_unwatched_compact_launched_branches_do_not_tell_parent_to_end_turn(self):
        cases = (
            ('paseo-stopped', {'dispatch_mode': 'paseo', 'worker': {'agent_id': 'w1',
                               'completion_notification': {'status': 'stopped'},
                               'continuation_argv': ['agentcompass', 'launch', '--dispatch-id', 'd1']}}),
            ('paseo-delivery-failed', {'dispatch_mode': 'paseo', 'worker': {'agent_id': 'w1',
                                       'completion_notification': {'status': 'delivery_failed'},
                                       'continuation_argv': ['agentcompass', 'launch', '--dispatch-id', 'd1']}}),
            ('paseo-none', {'dispatch_mode': 'paseo', 'worker': {'agent_id': 'w1',
                            'continuation_argv': ['agentcompass', 'launch', '--dispatch-id', 'd1']}}),
            ('dot', {'dispatch_mode': 'dot', 'continuation_argv': ['agentcompass', 'dot', 'status', 'job-1'],
                     'worker': {}}),
            ('grok-bot', {'dispatch_mode': 'grok-bot',
                          'continuation_argv': ['agentcompass', 'grok-bot', 'status', 'job-1'], 'worker': {}}),
            ('herdr', {'dispatch_mode': 'herdr',
                       'next': 'Herdr started child c1; run next_argv to read its output.',
                       'next_argv': ['agentcompass', 'herdr', 'status', 'c1'], 'worker': {}}),
        )
        for label, result in cases:
            with self.subTest(label=label):
                compact = roll.compact(result, 'launched', None)
                self.assertNotIn('end your turn', compact['next_action'])
                self.assertNotIn('arrives as a notification', compact['next_action'])
                self.assertNotIn('wait for it', compact['next_action'])

    def test_claim_or_notifier_without_observed_worker_is_pending_with_public_continuation(self):
        args=SimpleNamespace(title='test',workspace=None,wait=0)
        decision={'decision_id':'decision','selected_bundle':{'provider':'codex'}}
        for state in ('launching','expired'):
            receipt={'state':state,'launched_at':'2026-11-01T00:00:00Z',
                     'completion_notification':{'status':'watching'}}
            with patch.object(roll.dispatch_flow,'reconcile'), \
                 patch.object(roll.registry,'prepare',return_value={'dispatch_id':'same-dispatch'}), \
                 patch.object(roll.dispatch_flow,'launch',return_value=receipt):
                result,code=roll.paseo(args,{},decision,{},'fixture','parent',{})
            self.assertIsNone(result['launched'])
            self.assertEqual(code,0)
            status=roll.status_of(result,code)
            self.assertEqual(status,'pending')
            compact=roll.compact(result,status,'receipt.json')
            self.assertEqual(compact['next_argv'][-6:],['--dispatch-id','same-dispatch','--parent-id','parent','--watch-seconds','120'])
            self.assertNotIn('scripts',' '.join(compact['next_argv']))
            self.assertNotIn('Worker launched',compact['next_action'])

    def test_cli_background_reply_explicitly_belongs_to_caller(self):
        with tempfile.TemporaryDirectory() as folder:
            process = Mock(pid=1234)
            args = SimpleNamespace(wait=0)
            with patch.object(subscription_cli, 'subscription_env', return_value={}),                     patch.object(roll, 'CLI_RUNS_DIR', Path(folder)), \
                    patch.object(roll, 'provider_definition', return_value=('codex', {})), \
                    patch.object(roll, 'cli_command', return_value=['fake-codex']), \
                    patch.object(roll.shutil, 'which', return_value='fake-codex'), \
                    patch.object(roll.subprocess, 'Popen', return_value=process):
                result, code = roll.cli(args, {'parent_id': 'parent', 'parent_host': 'native',
                    'parent_address': 'inbox'}, {'provider': 'codex', 'model': 'fixture'}, 'fixture')
            self.assertEqual(code, 0)
            self.assertIn('No automatic completion notification', result['next'])
            self.assertIn('read worker.output and worker.stderr', result['next'])
            self.assertIn('1234', result['next'])


class WorkerSessionsPaseoDbTests(unittest.TestCase):
    def _init_db(self, db_path):
        import sqlite3
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute('CREATE TABLE agents (id TEXT PRIMARY KEY, record_json TEXT NOT NULL)')
            conn.execute(
                'CREATE TABLE agent_provider_sessions ('
                'agent_id TEXT NOT NULL, provider TEXT NOT NULL, session_id TEXT NOT NULL, '
                'is_current INTEGER NOT NULL, is_session_id INTEGER NOT NULL, '
                'PRIMARY KEY (agent_id, provider, session_id, is_current))'
            )
            conn.commit()
        finally:
            conn.close()

    def test_session_log_reads_claude_and_antigravity_from_paseo_db_without_negative_cache(self):
        import json
        import sqlite3
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            db_path = home / '.paseo' / 'paseo.db'
            self._init_db(db_path)

            # Negative lookup must not be cached across later inserts.
            self.assertIsNone(worker_sessions.session_log('claude-late', home=home))
            self.assertIsNone(worker_sessions.session_log('../escape', home=home))

            claude_log = home / '.claude' / 'projects' / 'proj' / 'sess-c1.jsonl'
            claude_log.parent.mkdir(parents=True, exist_ok=True)
            claude_log.write_text('{}\n', encoding='utf-8')

            ag_conv = 'conv-ag-123'
            ag_log = home / '.gemini' / 'antigravity-cli' / 'brain' / ag_conv / '.system_generated' / 'logs' / 'transcript.jsonl'
            ag_log.parent.mkdir(parents=True, exist_ok=True)
            ag_log.write_text('{}\n', encoding='utf-8')
            plugin_sid = 'plugin:' + json.dumps({'version': 1, 'data': {'sessionId': ag_conv, 'conversationId': ag_conv}})

            conn = sqlite3.connect(db_path)
            try:
                # Claude agent gets sessionId from agent_provider_sessions fallback.
                conn.execute(
                    'INSERT INTO agents (id, record_json) VALUES (?, ?)',
                    ('claude-late', json.dumps({'id': 'claude-late', 'persistence': {'provider': 'claude'}})),
                )
                conn.execute(
                    'INSERT INTO agent_provider_sessions (agent_id, provider, session_id, is_current, is_session_id) '
                    'VALUES (?, ?, ?, ?, ?)',
                    ('claude-late', 'claude', 'sess-c1', 1, 1),
                )
                conn.execute(
                    'INSERT INTO agents (id, record_json) VALUES (?, ?)',
                    ('ag-1', json.dumps({'id': 'ag-1', 'persistence': {'provider': 'antigravity-resilient', 'sessionId': plugin_sid}})),
                )
                conn.commit()
            finally:
                conn.close()

            self.assertEqual(worker_sessions.session_log('claude-late', home=home), ('claude', claude_log))
            self.assertEqual(worker_sessions.session_log('ag-1', home=home), ('antigravity-resilient', ag_log))

            # Fallback to <home>/paseo.db when .paseo/paseo.db is absent.
            flat_home = home / 'flat'
            self._init_db(flat_home / 'paseo.db')
            flat_log = flat_home / '.claude' / 'projects' / 'p' / 'sess-flat.jsonl'
            flat_log.parent.mkdir(parents=True, exist_ok=True)
            flat_log.write_text('{}\n', encoding='utf-8')
            conn = sqlite3.connect(flat_home / 'paseo.db')
            try:
                conn.execute(
                    'INSERT INTO agents (id, record_json) VALUES (?, ?)',
                    ('flat-1', json.dumps({'id': 'flat-1', 'persistence': {'provider': 'claude', 'sessionId': 'sess-flat'}})),
                )
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(worker_sessions.session_log('flat-1', home=flat_home), ('claude', flat_log))

            # Corrupt DB falls back cleanly to legacy agents/*/*.json.
            corrupt_home = home / 'corrupt'
            (corrupt_home / '.paseo').mkdir(parents=True, exist_ok=True)
            (corrupt_home / '.paseo' / 'paseo.db').write_bytes(b'corrupt')
            legacy_rec = corrupt_home / '.paseo' / 'agents' / 'ws' / 'leg-1.json'
            legacy_rec.parent.mkdir(parents=True, exist_ok=True)
            legacy_rec.write_text(json.dumps({'persistence': {'provider': 'claude', 'sessionId': 'sess-leg'}}), encoding='utf-8')
            legacy_log = corrupt_home / '.claude' / 'projects' / 'p' / 'sess-leg.jsonl'
            legacy_log.parent.mkdir(parents=True, exist_ok=True)
            legacy_log.write_text('{}\n', encoding='utf-8')
            self.assertEqual(worker_sessions.session_log('leg-1', home=corrupt_home), ('claude', legacy_log))

    def test_session_log_and_state_honor_separate_paseo_home_and_keep_provider_home_independent(self):
        import json
        import os
        import sqlite3
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            provider_home = base / 'provider-home'
            daemon_home = base / 'custom-paseo'
            self._init_db(daemon_home / 'paseo.db')
            claude_log = provider_home / '.claude' / 'projects' / 'proj' / 'sess-sep.jsonl'
            claude_log.parent.mkdir(parents=True, exist_ok=True)
            claude_log.write_text(
                json.dumps({'type': 'assistant', 'message': {'usage': {'input_tokens': 456}}}) + '\n',
                encoding='utf-8',
            )
            conn = sqlite3.connect(daemon_home / 'paseo.db')
            try:
                conn.execute(
                    'INSERT INTO agents (id, record_json) VALUES (?, ?)',
                    ('sep-1', json.dumps({'id': 'sep-1', 'persistence': {'provider': 'claude', 'sessionId': 'sess-sep'}})),
                )
                conn.commit()
            finally:
                conn.close()

            with patch.dict(os.environ, {'PASEO_HOME': str(daemon_home), 'ROUTER_PASEO_AGENTS_DIR': ''}):
                self.assertEqual(worker_sessions.session_log('sep-1', home=provider_home), ('claude', claude_log))
                state = worker_sessions.session_state('sep-1', home=provider_home)
                self.assertEqual(state['context_tokens'], 456)

            with patch.dict(os.environ, {'PASEO_HOME': '', 'ROUTER_PASEO_AGENTS_DIR': ''}):
                self.assertIsNone(worker_sessions.session_log('sep-1', home=provider_home))
                self.assertEqual(
                    worker_sessions.session_log('sep-1', home=provider_home, paseo_home=daemon_home),
                    ('claude', claude_log),
                )


if __name__ == '__main__':
    unittest.main()
