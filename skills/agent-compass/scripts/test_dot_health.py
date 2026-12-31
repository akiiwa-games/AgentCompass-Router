import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import dot_health

NOW = 1_800_000_000.0
KEY = 'caller-key'


class DotHealthTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        (self.home / '.dot2api/data').mkdir(parents=True)
        self.state = self.home / 'state'
        self.state.mkdir()

    def client(self, base='http://127.0.0.1:8788'):
        (self.home / '.dot2api/client.json').write_text(json.dumps({'base_url': base, 'api_key': KEY}))

    def token(self, expires, revoked=0):
        connection = sqlite3.connect(self.home / '.dot2api/data/dot2api.sqlite3')
        connection.execute('CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, principal TEXT, expires REAL, revoked INTEGER)')
        connection.execute('INSERT INTO tokens VALUES (?,?,?,?)', (hashlib.sha256(KEY.encode()).hexdigest(), 'api', expires, revoked))
        connection.commit()
        connection.close()

    def test_an_expired_or_revoked_key_is_a_fault_and_a_valid_one_is_not(self):
        self.client()
        self.token(NOW - 1)
        self.assertEqual(dot_health.credential_fault(self.home, now=NOW), dot_health.CREDENTIAL_EXPIRED)
        self.assertIsNone(dot_health.credential_fault(self.home, now=NOW - 2))
        (self.home / '.dot2api/data/dot2api.sqlite3').unlink()
        self.token(NOW + 99, revoked=1)
        self.assertEqual(dot_health.credential_fault(self.home, now=NOW), dot_health.CREDENTIAL_REVOKED)

    def test_a_remote_service_or_an_environment_key_is_not_judged_by_the_local_database(self):
        self.client('https://dot.example')
        self.token(NOW - 1)
        self.assertIsNone(dot_health.credential_fault(self.home, now=NOW))
        self.client()
        env = {'DOT2API_BASE_URL': 'https://x', 'DOT2API_API_KEY': 'k'}
        self.assertIsNone(dot_health.credential_fault(self.home, env, now=NOW))

    def test_the_plugin_fault_ends_when_the_state_matches_what_connect_json_publishes(self):
        connect = {'public_base_url': 'https://a.example', 'mcp_url': 'https://a.example/mcp/t'}
        (self.home / '.dot2api/connect.json').write_text(json.dumps(connect))
        self.assertIsNone(dot_health.plugin_fault(self.home, self.state))     # no record: connected by hand
        record = self.state / 'dot-plugin.json'
        record.write_text(json.dumps({'url': 'https://old.example'}))
        self.assertEqual(dot_health.plugin_fault(self.home, self.state), dot_health.PLUGIN_NOT_CONNECTED)
        record.write_text(json.dumps({'url': connect['public_base_url'], 'mcp_fp': dot_health.mcp_fingerprint('https://a.example/mcp/other')}))
        self.assertEqual(dot_health.plugin_fault(self.home, self.state), dot_health.PLUGIN_NOT_CONNECTED)
        record.write_text(json.dumps({'url': connect['public_base_url'], 'mcp_fp': dot_health.mcp_fingerprint(connect['mcp_url'])}))
        self.assertIsNone(dot_health.plugin_fault(self.home, self.state))

    def test_a_record_without_a_fingerprint_reports_fault_without_any_bridge(self):
        connect = {'public_base_url': 'https://a.example', 'mcp_url': 'https://a.example/mcp/t'}
        (self.home / '.dot2api/connect.json').write_text(json.dumps(connect))
        (self.state / 'dot-plugin.json').write_text(json.dumps({'url': connect['public_base_url']}))
        self.assertEqual(dot_health.plugin_fault(self.home, self.state), dot_health.PLUGIN_NOT_CONNECTED)

    def test_a_paused_dot_is_named_and_the_refusal_says_to_resume_it(self):
        connect = {'public_base_url': 'https://a.example', 'mcp_url': 'https://a.example/mcp/t'}
        (self.home / '.dot2api/connect.json').write_text(json.dumps(connect))
        (self.state / 'dot-plugin.json').write_text(json.dumps(
            {'url': connect['public_base_url'], 'wake_pending': True, 'last_error': 'paused: paused'}))
        self.assertEqual(dot_health.plugin_fault(self.home, self.state), dot_health.DOT_PAUSED)
        import provider_inventory
        reason = provider_inventory.unavailable_reason(
            {'accounts': {'dot': {'status': 'paused', 'reason': dot_health.DOT_PAUSED}}}, 'dot')
        self.assertIn('resume the Dot in ChatGPT', reason)

    def test_subscription_expires_returns_max_active_expiry_ignoring_old_rows(self):
        db = self.home / '.dot2api/data/dot2api.sqlite3'
        conn = sqlite3.connect(db)
        conn.execute('CREATE TABLE subscriptions (queue TEXT, name TEXT, active INTEGER, expires REAL)')
        conn.executemany(
            'INSERT INTO subscriptions VALUES (?,?,?,?)',
            [
                ('dot', 'task.available', 1, NOW - 86400),
                ('dot', 'task.available', 1, NOW + 7200),
                ('dot', 'task.available', 0, NOW + 99999),
            ],
        )
        conn.commit()
        conn.close()
        self.assertEqual(dot_health.subscription_expires(self.home), NOW + 7200)
        self.assertIsNone(dot_health.subscription_expires(database=self.home / 'missing.sqlite3'))

    def test_queue_activity_and_wake_reason_enforce_idle_and_subscription_rules(self):
        db = self.home / '.dot2api/data/dot2api.sqlite3'
        conn = sqlite3.connect(db)
        conn.execute(
            'CREATE TABLE tasks (queue TEXT, status TEXT, available_at REAL, expires REAL, '
            'attempts INTEGER, max_attempts INTEGER, lease_until REAL, idempotency_key TEXT, created REAL)'
        )
        conn.execute('CREATE TABLE subscriptions (queue TEXT, name TEXT, active INTEGER, expires REAL)')
        conn.execute('CREATE TABLE audit (principal TEXT, timestamp REAL)')
        conn.execute('INSERT INTO subscriptions VALUES (?,?,?,?)', ('dot', 'task.available', 1, NOW + 3600))
        # Ignored tasks: future available_at, expired, exhausted attempts
        conn.executemany(
            'INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)',
            [
                ('dot', 'queued', NOW + 60, NOW + 600, 0, 3, None, 'k-future', NOW),
                ('dot', 'queued', NOW - 600, NOW - 1, 0, 3, None, 'k-expired', NOW),
                ('dot', 'queued', NOW - 600, NOW + 600, 3, 3, None, 'k-exhausted', NOW),
            ],
        )
        conn.commit()
        conn.close()
        self.assertIsNone(dot_health.wake_reason(dot_health.queue_activity(db, now=NOW), NOW))

        conn = sqlite3.connect(db)
        # Claimable task stalled long enough -> queue_stalled
        conn.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)',
                     ('dot', 'queued', NOW - 300, NOW + 600, 0, 3, None, 'k-live', NOW))
        conn.commit()
        conn.close()
        self.assertEqual(dot_health.wake_reason(dot_health.queue_activity(db, now=NOW), NOW), 'queue_stalled')

        # Active running task suppresses queue_stalled
        conn = sqlite3.connect(db)
        conn.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)',
                     ('dot', 'running', NOW - 300, NOW + 600, 1, 3, NOW + 300, 'k-run', NOW))
        conn.commit()
        conn.close()
        self.assertIsNone(dot_health.wake_reason(dot_health.queue_activity(db, now=NOW), NOW))

        # Recent Dot audit activity resets idle_since
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM tasks WHERE status='running'")
        conn.execute('INSERT INTO audit VALUES (?,?)', ('dot', NOW - 60))
        conn.commit()
        conn.close()
        self.assertIsNone(dot_health.wake_reason(dot_health.queue_activity(db, now=NOW), NOW))

        # Expired subscription triggers subscription_expired; stuck renewal triggers renewal_stuck
        self.assertEqual(
            dot_health.wake_reason({'queued_count': 0, 'running_count': 0, 'subscription_expires': NOW - 1}, NOW),
            'subscription_expired',
        )
        self.assertEqual(
            dot_health.wake_reason(
                {'queued_count': 0, 'running_count': 0, 'subscription_expires': NOW + 600, 'renew_task_status': 'completed'},
                NOW,
            ),
            'renewal_stuck',
        )

    def test_auto_wake_error_paused_reports_dot_paused_even_when_connected(self):
        connect = {'public_base_url': 'https://a.example', 'mcp_url': 'https://a.example/mcp/t'}
        (self.home / '.dot2api/connect.json').write_text(json.dumps(connect))
        (self.state / 'dot-plugin.json').write_text(json.dumps({
            'url': connect['public_base_url'],
            'mcp_fp': dot_health.mcp_fingerprint(connect['mcp_url']),
            'wake_pending': False,
            'auto_wake_error': 'paused: paused',
        }))
        self.assertEqual(dot_health.plugin_fault(self.home, self.state), dot_health.DOT_PAUSED)
