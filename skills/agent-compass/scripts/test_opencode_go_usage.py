"""OpenCode Go usage comes from the Console meters (dollar limits) with the Zen usage API as the
key fallback; credentials are read, never logged, and a foreign Console credential is refused."""
import unittest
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


if __name__ == '__main__':
    unittest.main()
