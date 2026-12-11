"""A gateway's other subscription vendors are accounts of their own: read, named, priced and given their own models."""
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import usage_magpie as magpie_usage
import usage_core as usage


def payload(read_at):
    return {'data': [
        {'provider': 'claude', 'kind': 'subscription', 'user': 'first@example.com', 'plan': 'pro', 'readAt': read_at,
         'windows': [{'name': '5 hours', 'used': 20, 'resetsAt': read_at},
                     {'name': '7 days', 'used': 40, 'resetsAt': read_at}]},
        {'provider': 'second-bridge', 'kind': 'subscription', 'user': 'second@example.com', 'plan': 'Credits',
         'readAt': read_at, 'windows': [
             {'name': 'Daily free allowance', 'used': 980, 'remaining': 20, 'resetsAt': read_at,
              'amount': 980, 'limit': 1000, 'unit': 'credits'},
             {'name': 'Credit balance', 'used': 0, 'remaining': 100, 'display': '2459 credits', 'unit': 'credits',
              'balance': 2459, 'spent': 1441, 'aside': True}]},
    ]}


class GatewayVendorReadingTests(unittest.TestCase):
    def setUp(self):
        self.source = magpie_usage.Source('https://192.0.2.1', 'gateway-key', '*', 'claude')
        self.now = datetime.now(timezone.utc).isoformat()

    def test_each_other_vendor_is_one_record_with_its_own_windows(self):
        records = magpie_usage.vendor_accounts(payload(self.now), self.source)
        self.assertEqual([r['vendor'] for r in records], ['second-bridge'])
        record = records[0]
        # The source's own vendor stays the pool (parse_quota), never one of these.
        self.assertEqual(record['user'], 'second@example.com')
        self.assertEqual([w['id'] for w in record['windows']], ['credits'])
        self.assertEqual(record['windows'][0]['used_pct'], 98.0)
        # The prepaid balance is a cushion beside the windows, not a window of its own.
        self.assertEqual(record['credits']['balance']['balance'], 2459.0)
        self.assertNotIn('balance', [w['id'] for w in record['windows']])

    def test_a_window_in_a_vendors_own_unit_is_never_read_as_a_time_window(self):
        record = magpie_usage.vendor_accounts(payload(self.now), self.source)[0]
        credit = record['windows'][0]['credit']
        self.assertEqual((credit['kind'], credit['limit'], credit['amount']), ('credits', 1000.0, 980.0))

    def test_an_unread_vendor_is_not_a_reading(self):
        data = payload(self.now)
        data['data'][1]['error'] = 'not read yet'
        self.assertEqual(magpie_usage.vendor_accounts(data, self.source), [])


class GatewayVendorAccountTests(unittest.TestCase):
    """The vendor account id, its credential, and its availability."""

    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        home = Path(self.folder.name)
        (home / 'settings.json').write_text(json.dumps({'env': {
            'ANTHROPIC_BASE_URL': 'https://192.0.2.1', 'ANTHROPIC_AUTH_TOKEN': 'gateway-key'}}), encoding='utf-8')
        (home / 'usage-float.json').write_text(json.dumps({'source': 'magpie', 'account': '*'}), encoding='utf-8')
        for name, value in [('CLAUDE_HOME_2', home), ('CACHE_PATH', home / 'cache.json')]:
            p = patch.object(usage, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_a_vendor_id_is_its_gateway_account_and_vendor(self):
        self.assertEqual(usage.vendor_of('claude-2/second-bridge'), ('claude-2', 'second-bridge'))
        # A served model name (`<vendor>/<model>`) is not an account id: its head is no gateway account.
        self.assertIsNone(usage.vendor_of('croli-bridge/claude-opus-5.5'))
        self.assertIsNone(usage.vendor_of('claude-2'))

    def test_a_vendor_credential_is_its_gateways_plus_the_vendor(self):
        key = usage.vendor_credential_key('claude-2/second-bridge')
        self.assertIsNotNone(key)
        self.assertNotEqual(key, usage.provider_credential_key('claude-2'))
        self.assertEqual(key, usage.vendor_credential_key('claude-2/second-bridge'))

    def test_a_gateway_request_publishes_its_vendors_and_they_leave_with_it(self):
        read_at = datetime.now(timezone.utc).isoformat()
        with patch.object(usage, 'http_json', return_value=(200, payload(read_at))), \
                patch.object(usage.magpie_usage, 'reread_targets', return_value=[]):
            usage.fetch_claude_usage(provider_id='claude-2')
        published = usage.discover_gateway_vendors()
        self.assertEqual(list(published), ['claude-2/second-bridge'])
        self.assertTrue(usage.provider_available('claude-2/second-bridge'))
        gone = {'data': [quota for quota in payload(read_at)['data'] if quota['provider'] == 'claude']}
        with patch.object(usage, 'http_json', return_value=(200, gone)), \
                patch.object(usage.magpie_usage, 'reread_targets', return_value=[]):
            usage.fetch_claude_usage(provider_id='claude-2')
        self.assertEqual(usage.discover_gateway_vendors(), {})


if __name__ == '__main__':
    unittest.main()


class GatewayVendorAccountOfFleetTests(unittest.TestCase):
    """The vendor account in the routing fleet: its own windows, its own capacity, its own models."""

    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.state = Path(self.folder.name)
        self.env = {'ROUTER_PROVIDER_HOME': str(self.state), 'ROUTER_STATE_DIR': str(self.state / '.agent-compass')}

    def write_override(self, document):
        target = self.state / '.agent-compass' / 'accounts-override.json'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({'schema_version': 2, **document}), encoding='utf-8')

    def discovery(self, gateway_models=('magpie/second-bridge/claude-opus-5-5', 'claude-opus-5-5')):
        now = datetime.now(timezone.utc).isoformat()
        return {'schema': 'agent-compass.providers.v2.local', 'generated_at': now, 'launchers': {},
                'sources': {}, 'saved': [], 'source_paths': {},
                'accounts': {
                    'claude-2': {'family': 'claude', 'provider': 'claude-2', 'status': 'ready',
                                 'billing': 'subscription', 'plan': 'pro', 'sources': ['native'],
                                 'models': list(gateway_models)},
                    'claude-2/second-bridge': {
                        'family': 'claude', 'provider': 'claude-2', 'status': 'ready', 'billing': 'subscription',
                        'plan': 'Credits', 'sources': ['gateway-vendor'], 'display_name': 'second-bridge',
                        'gateway_vendor': {'vendor': 'second-bridge', 'gateway': 'claude-2', 'read_at': now,
                                           'credits': {'credits': {'kind': 'credits', 'unit': 'credits',
                                                                   'limit': 1000.0, 'amount': 980.0}}}}}}

    def fleet(self, discovery):
        import account_fleet
        import provider_inventory
        document = account_fleet.reference_fleet_document()
        with patch.object(provider_inventory, 'current', return_value=discovery),                 patch.dict('os.environ', self.env):
            provider_inventory.apply(document)
        return document

    def test_a_vendor_is_priced_from_its_declared_credit_rate(self):
        unpriced = self.fleet(self.discovery())['accounts']['claude-2/second-bridge']
        self.assertEqual(unpriced['windows'], {'credits': {'hours': None}})
        self.assertNotIn('capacity_usd', unpriced)
        self.write_override({'accounts': {'claude-2/second-bridge': {'credit_usd': 0.01}}})
        priced = self.fleet(self.discovery())['accounts']['claude-2/second-bridge']
        self.assertEqual(priced['capacity_usd'], {'credits': 10.0})

    def test_a_vendors_models_belong_to_the_vendor_account(self):
        fleet = self.fleet(self.discovery())
        vendor = fleet['accounts']['claude-2/second-bridge']
        owned = [b for b in vendor.get('bundles', {}).values() if '/second-bridge/' in f"/{b['launch_model']}/"]
        self.assertTrue(owned, 'the vendor account has the models its launch names name it')
        for account, spec in fleet['accounts'].items():
            if account == 'claude-2/second-bridge':
                continue
            for bundle in (spec.get('bundles') or {}).values():
                self.assertNotIn('/second-bridge/', f"/{bundle.get('launch_model')}/")


if __name__ == '__main__':
    unittest.main()
