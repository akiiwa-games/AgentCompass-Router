"""OpenCode Go usage comes from the Console meters (dollar limits) with the Zen usage API as the
key fallback; credentials are read, never logged, and a foreign Console credential is refused."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import usage_core as usage


CONSOLE = {'product': 'go', 'access': {'meters': {
    'fiveHour': {'limitMicroCents': '1200000000', 'usedMicroCents': '300000000',
                 'resetsAt': '2026-12-11T10:00:00+00:00'},
    'week': {'limitMicroCents': 6000000000, 'usedMicroCents': 600000000,
             'resetsAt': '2026-12-14T00:00:00+00:00'},
    'month': {'limitMicroCents': 10000000000, 'usedMicroCents': 0,
              'resetsAt': '2027-01-01T00:00:00+00:00'}}}}


def fake_http(payload, status=200):
    def respond(url, headers=None, timeout=15.0, **_kw):
        return status, payload, {}
    return respond


class OpenCodeGoUsageTests(unittest.TestCase):
    def console_creds(self):
        return {'opencode': {'type': 'console', 'access': 'tok', 'orgID': 'org_abc123', 'expires': 0},
                'go': None}

    def test_console_meters_become_windows_with_dollar_limits(self):
        with patch.object(usage, '_opencode_go_credentials', return_value=self.console_creds()), \
             patch.object(usage, 'http_json_response', fake_http(CONSOLE)):
            result = usage.fetch_opencode_go_usage()
        self.assertTrue(result.available)
        self.assertEqual((result.plan_label, result.billing), ('Go', 'subscription'))
        by_id = {w.id: w for w in result.windows}
        self.assertEqual(set(by_id), {'rolling', 'weekly', 'monthly'})
        self.assertEqual([by_id[wid].label for wid in ('rolling', 'weekly', 'monthly')], ['5h', '7d', '30d'])
        self.assertEqual(by_id['rolling'].used_pct, 25.0)
        self.assertEqual(by_id['weekly'].used_pct, 10.0)
        self.assertEqual(by_id['rolling'].resets_at, '2026-12-11T10:00:00+00:00')
        self.assertEqual(result.usage_details['limits_usd'], {'rolling': 12.0, 'weekly': 60.0, 'monthly': 100.0})

    def test_no_subscription_product_is_no_quota(self):
        with patch.object(usage, '_opencode_go_credentials', return_value=self.console_creds()), \
             patch.object(usage, 'http_json_response', fake_http({'product': None, 'access': None})):
            result = usage.fetch_opencode_go_usage()
        self.assertFalse(result.available)
        self.assertEqual(result.error_code, 'no_quota')

    def test_key_falls_back_to_the_zen_usage_percents(self):
        creds = {'opencode': None, 'go': {'type': 'key', 'key': 'k'}}
        zen = {'usage': {wid: {'percent': 40.0, 'resetsAt': '2026-12-11T10:00:00+00:00', 'status': 'ok'}
                         for wid in ('rolling', 'weekly', 'monthly')}}
        calls = []

        def respond(url, headers=None, timeout=15.0, **_kw):
            calls.append(url)
            return (500, {}, {}) if 'console' in url else (200, zen, {})

        with patch.object(usage, '_opencode_go_credentials', return_value=creds), \
             patch.object(usage, 'http_json_response', respond):
            result = usage.fetch_opencode_go_usage()
        self.assertTrue(result.available)
        self.assertEqual({w.id: w.used_pct for w in result.windows},
                         {'rolling': 40.0, 'weekly': 40.0, 'monthly': 40.0})
        self.assertNotIn('limits_usd', result.usage_details or {})

    def test_credential_validation_refuses_foreign_and_orgless_logins(self):
        self.assertIsNone(usage._opencode_go_credential(
            'opencode', {'type': 'oauth', 'access': 'a', 'expires': 1,
                         'metadata': {'server': 'https://example.invalid/console', 'orgID': 'org_x1'}}))
        self.assertIsNone(usage._opencode_go_credential(
            'opencode', {'type': 'oauth', 'access': 'a', 'expires': 1, 'metadata': {}}))
        self.assertIsNone(usage._opencode_go_credential(
            'opencode-go', {'type': 'oauth', 'access': 'a', 'expires': 1,
                            'metadata': {'orgID': 'org_x1'}}))
        cred = usage._opencode_go_credential(
            'opencode', {'type': 'oauth', 'access': 'a', 'expires': 9,
                         'metadata': {'server': 'https://console.opencode.ai', 'orgID': 'wrk_x1'}})
        self.assertEqual(cred, {'type': 'console', 'access': 'a', 'expires': 9, 'orgID': 'wrk_x1'})
        self.assertEqual(usage._opencode_go_credential('opencode-go', {'type': 'key', 'key': 'k'}),
                         {'type': 'key', 'key': 'k'})

    def test_no_db_fallback_detects_same_stamp_auth_replacement(self):
        import subscription_cli
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        auth = home / '.local' / 'share' / 'opencode' / 'auth.json'
        auth.parent.mkdir(parents=True)
        self.enterContext(patch.object(usage, 'HOME', home))
        self.enterContext(patch.dict(os.environ, {'OPENCODE_DB_PATH': '', 'XDG_DATA_HOME': ''}))
        self.enterContext(patch.object(subscription_cli, 'cli_prefix', side_effect=FileNotFoundError))
        self.enterContext(patch.object(usage, '_OPENCODE_GO_CRED_CACHE', None))
        auth.write_text('{"opencode-go":{"key":"A"}}', encoding='utf-8')
        stamp = auth.stat()
        self.assertEqual(usage._opencode_go_credentials()['go']['key'], 'A')
        auth.write_text('{"opencode-go":{"key":"B"}}', encoding='utf-8')
        os.utime(auth, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(usage._opencode_go_credentials()['go']['key'], 'B')

    def test_locked_db_fallback_expires_as_soon_as_the_lock_clears(self):
        import subscription_cli
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = home / 'opencode.db'
        self.enterContext(patch.object(usage, 'HOME', home))
        self.enterContext(patch.dict(os.environ, {'OPENCODE_DB_PATH': str(path), 'XDG_DATA_HOME': ''}))
        self.enterContext(patch.object(subscription_cli, 'cli_prefix', side_effect=FileNotFoundError))
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.execute('CREATE TABLE credential (integration_id TEXT, value TEXT, active INTEGER, time_updated INTEGER)')
        db.execute('INSERT INTO credential VALUES (?, ?, 1, 1)', ('opencode-go', '{"type":"key","key":"fixture"}'))
        db.commit()
        db.execute('BEGIN EXCLUSIVE')
        self.assertIsNone(usage._opencode_go_credentials()['go'])
        db.rollback()
        self.assertIsNotNone(usage._opencode_go_credentials()['go'])

    def test_sqlite_credential_read_matches_rules_and_invalidates_on_update(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db_dir = home / '.local' / 'share' / 'opencode'
            db_dir.mkdir(parents=True)
            db_path = db_dir / 'opencode.db'
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    'CREATE TABLE credential (integration_id TEXT, value TEXT, active INTEGER, time_updated INTEGER)'
                )
                rows = [
                    ('opencode', json.dumps({'type': 'oauth', 'access': 'bad', 'expires': 1,
                                             'metadata': {'server': 'https://example.invalid', 'orgID': 'org_1'}}), 1, 10),
                    ('opencode', json.dumps({'type': 'oauth', 'access': 'good', 'expires': 9,
                                             'metadata': {'server': 'https://console.opencode.ai', 'orgID': 'wrk_1'}}), 1, 5),
                    ('opencode-go', json.dumps({'type': 'key', 'key': 'k_old'}), 0, 20),
                ]
                conn.executemany('INSERT INTO credential VALUES (?, ?, ?, ?)', rows)
                conn.commit()
            finally:
                conn.close()

            with patch.object(usage, 'HOME', home), \
                 patch.object(usage, '_OPENCODE_GO_CRED_CACHE', None), \
                 patch.dict('os.environ', {'OPENCODE_DB_PATH': '', 'XDG_DATA_HOME': ''}, clear=False):
                first = usage._opencode_go_credentials()
                # Foreign active row is skipped; older valid active row is selected; inactive go row is ignored.
                self.assertEqual(first['opencode'], {'type': 'console', 'access': 'good', 'expires': 9, 'orgID': 'wrk_1'})
                self.assertIsNone(first['go'])

                stat = db_path.stat()
                conn = sqlite3.connect(db_path)
                try:
                    conn.execute(
                        'UPDATE credential SET active = 1, time_updated = 30 WHERE integration_id = ?',
                        ('opencode-go',),
                    )
                    conn.execute(
                        'UPDATE credential SET active = 0 WHERE integration_id = ? AND time_updated = 5',
                        ('opencode',),
                    )
                    conn.commit()
                finally:
                    conn.close()
                # A restore may preserve both size and mtime; SQLite still has the new selection.
                self.assertEqual(db_path.stat().st_size, stat.st_size)
                os.utime(db_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

                second = usage._opencode_go_credentials()
                self.assertIsNone(second['opencode'])
                self.assertEqual(second['go'], {'type': 'key', 'key': 'k_old'})

            # When opencode.db is absent, credential lookup must fall back to the CLI export rather than returning empty.
            missing_home = home / 'missing-db'
            missing_home.mkdir()
            exported = json.dumps([{
                'active': True,
                'integrationID': 'opencode-go',
                'value': {'type': 'key', 'key': 'k_exported'},
            }])
            import subscription_cli
            with patch.object(usage, 'HOME', missing_home), \
                 patch.object(usage, '_OPENCODE_GO_CRED_CACHE', None), \
                 patch.dict('os.environ', {'OPENCODE_DB_PATH': '', 'XDG_DATA_HOME': ''}, clear=False), \
                 patch.object(subscription_cli, 'cli_prefix', return_value=['opencode']), \
                 patch.object(subscription_cli, 'run_process', return_value=(0, exported, '')) as run_proc:
                fallback = usage._opencode_go_credentials()
                run_proc.assert_called_once()
                self.assertEqual(fallback['go'], {'type': 'key', 'key': 'k_exported'})


if __name__ == '__main__':
    unittest.main()
