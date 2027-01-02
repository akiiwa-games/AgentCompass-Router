"""The headless collector against the real collector core: only the provider HTTP transport is replaced."""
import io
import json
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import host_policy
import route_judge
import router_test_support as support
import state_upgrade
import usage_cache
import usage_collector as collector
import usage_core
import usage_reading
import venice_usage


class Response:
    def __init__(self, payload, status=200):
        self.status, self.headers, self._raw = status, {}, json.dumps(payload).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class CollectorBase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(usage_core.configure_paths)
        self.root = support.isolated_router_state(self.addCleanup, discovery=False, policy=False)
        patcher = patch.dict(usage_cache.os.environ)     # the fixture pins ROUTER_USAGE_CACHE; a real default install has none
        patcher.start()
        self.addCleanup(patcher.stop)
        usage_cache.os.environ.pop('ROUTER_USAGE_CACHE', None)
        self.home = self.root
        self.state = self.root / '.agent-compass'
        self.cache = self.state / 'usage-cache.json'
        self.profile = self.root / 'host-policy.json'
        self.requests = []
        self.codex_used = 25.0
        usage_core.configure_paths(self.cache, home=self.root, state_dir=self.state)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(collector, 'STATE', self.state))
        stack.enter_context(patch.object(venice_usage, 'key', return_value=None))
        stack.enter_context(patch.object(usage_core.urllib.request, 'urlopen', side_effect=self.transport))
        stack.enter_context(patch.object(host_policy, 'policy_path', return_value=(self.profile, False)))
        # No agy CLI, no Pi: only the credentials a test writes exist.
        stack.enter_context(patch.object(usage_core, 'find_antigravity_cli', return_value=None))

    def transport(self, request, timeout=None):
        url = request.full_url
        self.requests.append(url)
        now = datetime.now(timezone.utc)
        if 'chatgpt.com' in url:
            return Response({'plan_type': 'plus', 'rate_limit': {'primary_window': {
                'used_percent': self.codex_used, 'limit_window_seconds': 18000, 'reset_at': (now + timedelta(hours=3)).timestamp()}}})
        if 'api.anthropic.com/api/oauth/usage' in url:
            return Response({'five_hour': {'utilization': 10, 'resets_at': (now + timedelta(hours=2)).isoformat()}})
        raise AssertionError(f'unexpected request {url}')

    def sign_in(self, *names):
        for name in names:
            if name == 'codex':
                (self.root / '.codex').mkdir(exist_ok=True)
                (self.root / '.codex' / 'auth.json').write_text(json.dumps({'tokens': {'access_token': 'codex-token'}}))
            if name == 'claude':
                (self.root / '.claude').mkdir(exist_ok=True)
                (self.root / '.claude' / '.credentials.json').write_text(json.dumps({'claudeAiOauth': {'accessToken': 'claude-token'}}))

    def hosts(self):
        return sorted({url.split('/')[2] for url in self.requests})


class CollectorTests(CollectorBase):
    def test_the_collector_modules_do_not_import_the_optional_plugin(self):
        import ast
        import importlib
        forbidden = {'usage_float', 'usage_lock', 'magpie_usage', 'plugins'}
        for module in (usage_core, collector, usage_cache, venice_usage, sys.modules['usage_magpie']):
            tree = ast.parse(Path(module.__file__).read_text(encoding='utf-8'))
            imported = {alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
            imported |= {node.module.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
            self.assertEqual(imported & forbidden, set(), module.__name__)
        with patch.dict(sys.modules):
            for name in ('usage_float', 'usage_collector', 'usage_core', 'usage_cache', 'venice_usage', 'usage_magpie'):
                sys.modules.pop(name, None)
            importlib.import_module('usage_collector')
            self.assertNotIn('usage_float', sys.modules)

    def test_collects_every_signed_in_account_and_writes_the_canonical_cache(self):
        self.sign_in('codex', 'claude')
        result = collector.collect()
        self.assertEqual(result['collection_mode'], 'direct')
        self.assertEqual(result['cache_path'], str(self.cache))
        self.assertEqual(sorted(result['providers']), ['claude', 'codex'])
        self.assertEqual(result['not_detected'], ['grok', 'antigravity'])
        self.assertEqual(self.hosts(), ['api.anthropic.com', 'chatgpt.com'])
        document = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertEqual(document['providers']['codex']['windows'][0]['used_pct'], 25.0)
        self.assertTrue((self.state / 'usage-collector.json').is_file())
        self.assertFalse((self.root / '.usage-float').exists())

    def test_host_policy_subset_collects_only_the_allowed_providers(self):
        self.sign_in('codex', 'claude')
        self.profile.write_text(json.dumps({'allowed_accounts': ['codex', 'antigravity', 'dot', 'chatgpt-web'],
                                            'judges': ['codex'], 'usage_providers': ['codex', 'antigravity']}))
        result = collector.collect()
        self.assertEqual(result['requested_providers'], ['codex', 'antigravity'])
        self.assertEqual(sorted(result['providers']), ['codex'])
        self.assertEqual(self.hosts(), ['chatgpt.com'])        # claude is signed in but not allowed on this host

    def test_dispatch_excluded_accounts_still_collect_usage_unless_usage_providers_narrows(self):
        self.sign_in('codex', 'claude')
        # Excluding accounts from dispatch (`allowed_accounts`) keeps usage collection enabled for signed-in accounts.
        self.profile.write_text('{"allowed_accounts":[]}')
        result = collector.collect()
        self.assertEqual(sorted(result['providers']), ['claude', 'codex'])
        self.assertEqual(self.hosts(), ['api.anthropic.com', 'chatgpt.com'])

        # Only an explicit `usage_providers` list narrows usage collection.
        self.requests.clear()
        self.profile.write_text('{"allowed_accounts":["codex","claude"],"usage_providers":[]}')
        narrowed = collector.collect()
        self.assertEqual((narrowed['requested_providers'], narrowed['providers'], self.requests), ([], {}, []))

    def test_invalid_policy_fetches_nothing_and_raises(self):
        self.sign_in('codex')
        self.profile.write_text('{"allow_accounts":["codex"]}')
        with self.assertRaises(host_policy.HostPolicyError):
            collector.collect()
        self.assertEqual(self.requests, [])
        self.assertFalse(self.cache.exists())

    def test_an_account_without_credentials_is_reported_not_marked_stale(self):
        self.sign_in('codex')
        result = collector.collect()
        self.assertEqual(sorted(result['providers']), ['codex'])
        self.assertEqual(result['not_detected'], ['claude', 'grok', 'antigravity'])
        self.assertEqual(sorted(json.loads(self.cache.read_text())['providers']), ['codex'])

    def test_discovery_includes_named_claude_and_codex_homes(self):
        (self.root / '.claude-work').mkdir()
        (self.root / '.codex-lab').mkdir()
        self.assertEqual(collector.discovered_subscriptions(),
                         ['claude', 'claude-work', 'codex', 'codex-lab', 'grok', 'antigravity'])

    def test_a_pooled_account_collects_its_source_meter_when_only_it_is_listed_in_usage_providers(self):
        self.sign_in('codex')
        self.profile.write_text(json.dumps({'allowed_accounts': ['codex-alias'], 'usage_providers': ['codex-alias']}))
        with patch.object(collector.account_fleet, 'load_accounts', return_value={'quota_sources': {'codex-alias': 'codex'}}):
            result = collector.collect()
        self.assertEqual(result['requested_providers'], ['codex'])
        self.assertEqual(sorted(result['providers']), ['codex'])

    def test_second_pass_inside_the_poll_interval_does_not_ask_the_provider_again(self):
        self.sign_in('codex')
        collector.collect()
        first = len(self.requests)
        self.codex_used = 90.0
        collector.collect()
        self.assertEqual(len(self.requests), first)
        self.assertEqual(json.loads(self.cache.read_text())['providers']['codex']['windows'][0]['used_pct'], 25.0)

    def test_forced_refresh_reads_again_past_the_interval(self):
        self.sign_in('codex')
        collector.collect()
        self.codex_used = 90.0
        usage_core.fetch_all(['codex'], force=True)
        self.assertEqual(json.loads(self.cache.read_text())['providers']['codex']['windows'][0]['used_pct'], 90.0)

    def test_cli_force_flag_skips_poll_throttle_but_obeys_claude_429_backoff(self):
        self.sign_in('codex', 'claude')
        collector.collect()
        initial_claude_calls = sum(1 for u in self.requests if 'anthropic.com/api/oauth/usage' in u)
        self.assertEqual(initial_claude_calls, 1)
        self.codex_used = 88.0
        with redirect_stdout(io.StringIO()):
            self.assertEqual(collector.main(['--once', '--force']), 0)
        providers = json.loads(self.cache.read_text())['providers']
        self.assertEqual(providers['codex']['windows'][0]['used_pct'], 88.0)
        self.assertEqual(sum(1 for u in self.requests if 'anthropic.com/api/oauth/usage' in u), 2)

        # Put claude in 429 rate-limit backoff and verify `--once --force` still obeys it without hitting Claude API
        usage_core.set_claude_backoff(provider_id='claude')
        before_claude_calls = sum(1 for u in self.requests if 'anthropic.com/api/oauth/usage' in u)
        self.codex_used = 92.0
        with redirect_stdout(io.StringIO()):
            self.assertEqual(collector.main(['--once', '--force']), 0)
        after_claude_calls = sum(1 for u in self.requests if 'anthropic.com/api/oauth/usage' in u)
        self.assertEqual(after_claude_calls, before_claude_calls)
        providers_after = json.loads(self.cache.read_text())['providers']
        self.assertEqual(providers_after['codex']['windows'][0]['used_pct'], 92.0)
        self.assertIn('限流退避', providers_after['claude'].get('error') or '')

    def test_a_failing_provider_keeps_the_old_stamp_and_marks_the_row_stale(self):
        self.sign_in('codex')
        collector.collect()
        document = json.loads(self.cache.read_text())
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        document['providers']['codex']['fetched_at'] = old
        document.pop('attempts', None)
        self.cache.write_text(json.dumps(document))
        self.transport = lambda request, timeout=None: Response({'error': 'down'}, 500)
        with patch.object(usage_core.urllib.request, 'urlopen', side_effect=self.transport):
            collector.collect()
        row = json.loads(self.cache.read_text())['providers']['codex']
        self.assertEqual((row['fetched_at'], row['stale']), (old, True))

    def test_main_prints_one_receipt_and_logs_only_the_class_of_a_failure(self):
        self.sign_in('codex')
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(collector.main(['--once']), 0)
        self.assertEqual(sorted(json.loads(out.getvalue())['providers']), ['codex'])
        self.profile.write_text('{"nope": 1}')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(collector.main(['--once']), 1)
        self.assertIn('requires allowed_accounts', (self.state / 'usage-collector.log').read_text())
        with patch.object(collector, 'collect', side_effect=RuntimeError('secret remote text')), redirect_stdout(io.StringIO()):
            self.assertEqual(collector.main(['--once']), 1)
        self.assertNotIn('secret remote text', (self.state / 'usage-collector.log').read_text())

    def test_collect_prunes_unmanaged_legacy_keys_and_skips_when_targets_empty(self):
        self.sign_in('codex', 'claude')
        self.state.mkdir(parents=True, exist_ok=True)
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        self.cache.write_text(json.dumps({
            'providers': {
                'x': {'provider_id': 'x', 'available': True, 'stale': False, 'fetched_at': old, 'windows': []},
                'pi': {'provider_id': 'pi', 'available': True, 'stale': False, 'fetched_at': old, 'windows': []},
            },
            'attempts': {},
        }), encoding='utf-8')
        collector.collect()
        providers = json.loads(self.cache.read_text(encoding='utf-8'))['providers']
        self.assertEqual(sorted(providers), ['claude', 'codex'])

        providers['x'] = {'provider_id': 'x', 'available': True, 'stale': False, 'fetched_at': old, 'windows': []}
        self.cache.write_text(json.dumps({'providers': providers, 'attempts': {}}), encoding='utf-8')
        with patch.object(collector, 'resolve_targets', return_value=[]):
            collector.collect()
        providers_after = json.loads(self.cache.read_text(encoding='utf-8'))['providers']
        self.assertIn('x', providers_after)

    def test_collect_preserves_live_rows_when_discovery_fails_or_snapshot_is_empty(self):
        self.sign_in('codex', 'claude')
        self.state.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        vendor_id = 'claude-2/vendor-a'
        vendor_key = 'vendor-ck'
        seed = {
            'providers': {
                'gemini-app-main': {'provider_id': 'gemini-app-main', 'available': True, 'stale': False,
                                    'fetched_at': now, 'surface_down_at': now, 'windows': []},
                vendor_id: {'provider_id': vendor_id, 'available': True, 'stale': False,
                            'fetched_at': now, 'credential_key': vendor_key,
                            'usage_details': {'kind': 'magpie_vendor', 'gateway': 'claude-2', 'vendor': 'vendor-a'},
                            'windows': []},
                'usd-live': {'provider_id': 'usd-live', 'backend_kind': 'metered_usd', 'billing': 'metered',
                             'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
                'x': {'provider_id': 'x', 'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
            },
            'attempts': {},
        }
        self.cache.write_text(json.dumps(seed), encoding='utf-8')

        # 1. Transient gemini_task.list_accounts failure skips pruning and calls list_accounts only once.
        fake_task = SimpleNamespace(missing=lambda: None, list_accounts=None, is_account=lambda pid: pid.startswith('gemini-app-'))
        calls = []

        def failing_list():
            calls.append(1)
            raise OSError('bridge timeout')

        fake_task.list_accounts = failing_list
        with patch.object(usage_core, '_gemini_task', return_value=fake_task):
            collector.collect()
        self.assertEqual(len(calls), 1)
        providers = json.loads(self.cache.read_text(encoding='utf-8'))['providers']
        self.assertIn('gemini-app-main', providers)
        self.assertIn('x', providers)

        # 2. Malformed accounts-override.json (load_override raising ValueError) skips pruning; metered row survives.
        import accounts_override
        override_path = self.state / 'accounts-override.json'
        override_path.write_text('{bad', encoding='utf-8')
        with patch.dict('os.environ', {'AGENTCOMPASS_ACCOUNTS_OVERRIDE': str(override_path)}), \
             patch.object(accounts_override, 'load_override', side_effect=ValueError('malformed override')), \
             patch.object(collector.account_fleet, 'load_accounts', return_value={'accounts': {}}):
            collector.collect()
        providers = json.loads(self.cache.read_text(encoding='utf-8'))['providers']
        self.assertIn('usd-live', providers)
        self.assertIn('x', providers)

        # 3. Non-strict load_usage_cache returning empty for discover_gateway_vendors keeps live magpie_vendor row.
        real_load = usage_core.load_usage_cache

        def empty_non_strict(*, strict=False):
            return real_load(strict=True) if strict else {'providers': {}}

        with patch.object(usage_core, 'load_usage_cache', side_effect=empty_non_strict), \
             patch.object(usage_core, 'provider_credential_key',
                          side_effect=lambda pid: vendor_key if pid == vendor_id else None):
            collector.collect()
        providers = json.loads(self.cache.read_text(encoding='utf-8'))['providers']
        self.assertIn(vendor_id, providers)
        self.assertNotIn('x', providers)

    def test_collect_preserves_live_rows_when_paseo_or_pi_config_is_corrupt_or_locked(self):
        self.sign_in('codex', 'claude')
        self.state.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        paseo_config = self.root / '.paseo' / 'config.json'
        paseo_config.parent.mkdir(parents=True, exist_ok=True)
        pi_auth = self.root / '.pi' / 'agent' / 'auth.json'
        pi_auth.parent.mkdir(parents=True, exist_ok=True)

        def seed_cache():
            self.cache.write_text(json.dumps({
                'providers': {
                    'claude': {'provider_id': 'claude', 'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
                    'claude-2': {'provider_id': 'claude-2', 'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
                    'codex': {'provider_id': 'codex', 'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
                    'codex-2': {'provider_id': 'codex-2', 'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
                    'pi': {'provider_id': 'pi', 'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
                    'x': {'provider_id': 'x', 'available': True, 'stale': False, 'fetched_at': now, 'windows': []},
                },
                'display_snapshots': {
                    'claude-2': {'provider_id': 'claude-2', 'fetched_at': now, 'windows': []},
                    'codex-2': {'provider_id': 'codex-2', 'fetched_at': now, 'windows': []},
                    'pi': {'provider_id': 'pi', 'fetched_at': now, 'windows': []},
                },
                'attempts': {'claude-2': {'at': 1}, 'codex-2': {'at': 1}, 'pi': {'at': 1}},
                'poll': {'claude-2': {'seconds': 300, 'at': 1}, 'codex-2': {'seconds': 300, 'at': 1}, 'pi': {'seconds': 300, 'at': 1}},
            }), encoding='utf-8')

        # 1. Missing configs remain legitimately absent under strict mode.
        self.assertTrue(collector._discover_subscriptions(strict=True)[1])

        # 2. Corrupt paseo/config.json marks discovery incomplete and preserves live rows.
        seed_cache()
        paseo_config.write_text('{truncated', encoding='utf-8')
        _, complete = collector._discover_subscriptions(strict=True)
        self.assertFalse(complete)
        collector.collect()
        doc = json.loads(self.cache.read_text(encoding='utf-8'))
        for key in ('claude-2', 'codex-2', 'x'):
            self.assertIn(key, doc['providers'])
        for section in ('display_snapshots', 'attempts', 'poll'):
            for key in ('claude-2', 'codex-2'):
                self.assertIn(key, doc[section])

        # 3. PermissionError on paseo/config.json marks discovery incomplete and preserves live rows.
        seed_cache()
        paseo_config.write_text('{}', encoding='utf-8')
        real_read_text = Path.read_text

        def lock_paseo(path_self, *args, **kwargs):
            if path_self == paseo_config:
                raise PermissionError('sharing violation')
            return real_read_text(path_self, *args, **kwargs)

        with patch.object(Path, 'read_text', autospec=True, side_effect=lock_paseo):
            _, complete = collector._discover_subscriptions(strict=True)
            self.assertFalse(complete)
            collector.collect()
        doc = json.loads(self.cache.read_text(encoding='utf-8'))
        for key in ('claude-2', 'codex-2', 'x'):
            self.assertIn(key, doc['providers'])

        # 4. Unreadable ~/.pi/agent/auth.json marks discovery incomplete and preserves live pi row.
        seed_cache()
        pi_auth.write_text('{bad', encoding='utf-8')
        _, complete = collector._discover_subscriptions(strict=True)
        self.assertFalse(complete)
        collector.collect()
        doc = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertIn('pi', doc['providers'])
        self.assertIn('pi', doc['display_snapshots'])
        self.assertIn('pi', doc['attempts'])
        self.assertIn('pi', doc['poll'])
        self.assertIn('x', doc['providers'])


class CacheIsolationTests(CollectorBase):
    """The collector writes only the canonical cache and ignores ~/.usage-float/usage-cache.json."""

    def legacy_cache(self, **providers):
        path = self.root / '.usage-float' / 'usage-cache.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'providers': providers, 'attempts': {}}))
        return path

    def test_first_write_ignores_legacy_usage_float_cache_and_never_writes_it(self):
        self.sign_in('codex')
        fetched = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        legacy = self.legacy_cache(grok={'provider_id': 'grok', 'available': True, 'stale': False, 'fetched_at': fetched,
                                         'windows': [{'id': 'credits', 'label': 'c', 'used_pct': 5.0}]})
        before = legacy.read_bytes()
        collector.collect()
        providers = json.loads(self.cache.read_text())['providers']
        self.assertEqual(sorted(providers), ['codex'])
        self.assertEqual(legacy.read_bytes(), before)

    def test_a_corrupt_cache_is_set_aside_not_overwritten_and_not_blocking(self):
        self.sign_in('codex')
        self.state.mkdir(parents=True)
        self.cache.write_text('{not json')
        collector.collect()
        [aside] = self.state.glob('usage-cache.json.corrupt-*')
        self.assertEqual(aside.read_text(), '{not json')
        self.assertEqual(sorted(json.loads(self.cache.read_text())['providers']), ['codex'])

    def test_a_named_cache_is_used_without_seeding(self):
        self.sign_in('codex')
        self.legacy_cache(grok={'provider_id': 'grok', 'available': True, 'stale': False,
                                'fetched_at': datetime.now(timezone.utc).isoformat(), 'windows': []})
        named = self.root / 'named.json'
        with patch.object(usage_core, 'CACHE_PATH', named):
            collector.collect()
        self.assertEqual(sorted(json.loads(named.read_text())['providers']), ['codex'])
        self.assertFalse(self.cache.exists())


class HostedCollectorEntryTests(CollectorBase):
    """Tests for shared target resolution, cached reading freshness, config persistence, and reset endpoints."""

    def test_refresh_providers_shares_target_resolution_and_quota_sources_with_collect(self):
        self.sign_in('codex', 'claude')
        # Dispatch exclusion (`allowed_accounts`) never drops signed-in accounts from forced refresh or HUD selection.
        self.profile.write_text(json.dumps({'allowed_accounts': ['claude']}))
        with patch.object(collector.account_fleet, 'load_accounts', return_value={'quota_sources': {'codex-alias': 'codex'}}), \
                patch.object(collector.account_fleet, 'configured_quota_sources', return_value={'codex-alias': 'codex'}):
            self.assertEqual(collector.filter_permitted_items(['codex:7d', 'claude:5h']), ['codex:7d', 'claude:5h'])
            refreshed = collector.refresh_providers(['codex-alias', 'claude:5h'])
        self.assertEqual([p.provider_id for p in refreshed], ['codex', 'claude'])
        self.assertEqual(self.hosts(), ['api.anthropic.com', 'chatgpt.com'])

        # Explicit `usage_providers` narrows both HUD selection and forced refresh.
        self.requests.clear()
        self.profile.write_text(json.dumps({'allowed_accounts': ['claude'], 'usage_providers': ['codex-alias']}))
        with patch.object(collector.account_fleet, 'load_accounts', return_value={'quota_sources': {'codex-alias': 'codex'}}), \
                patch.object(collector.account_fleet, 'configured_quota_sources', return_value={'codex-alias': 'codex'}):
            self.assertEqual(collector.filter_permitted_items(['codex:7d', 'claude:5h']), ['codex:7d'])
            narrowed = collector.refresh_providers(['codex:7d', 'claude:5h'])
        self.assertEqual([p.provider_id for p in narrowed], ['codex'])
        self.assertEqual(self.hosts(), ['chatgpt.com'])

    def test_read_cached_usage_enforces_poll_max_age_bounds_and_clock_skew(self):
        self.sign_in('codex')
        now = datetime.now(timezone.utc)
        now_ts = now.timestamp()
        key = usage_core.provider_credential_key('codex')
        row = {
            'provider_id': 'codex',
            'display_name': 'codex',
            'available': True,
            'stale': False,
            'fetched_at': (now - timedelta(minutes=20)).isoformat(),
            'credential_key': key,
            'windows': [{'id': 'five_hour', 'label': '5h', 'used_pct': 15.0}],
        }
        self.state.mkdir(parents=True, exist_ok=True)
        # Recent idle cadence decision (1800s + 600s grace = 2400s): 20m old reading is still fresh.
        self.cache.write_text(json.dumps({
            'providers': {'codex': row},
            'poll': {'codex': {'seconds': 1800, 'at': now_ts - 60}},
        }), encoding='utf-8')
        [fresh] = usage_core.read_cached_usage(['codex:7d'], now=now_ts)
        self.assertFalse(fresh['stale'])

        # Expired poll decision ('at' older than REFRESH_SECONDS): falls back to REFRESH_SECONDS -> stale.
        self.cache.write_text(json.dumps({
            'providers': {'codex': row},
            'poll': {'codex': {'seconds': 1800, 'at': now_ts - 900}},
        }), encoding='utf-8')
        [stale_decision] = usage_core.read_cached_usage(['codex:7d'], now=now_ts)
        self.assertTrue(stale_decision['stale'])

        # Out-of-bounds poll seconds (> POLL_MAX_SECONDS): rejected -> stale.
        self.cache.write_text(json.dumps({
            'providers': {'codex': row},
            'poll': {'codex': {'seconds': 99999, 'at': now_ts - 10}},
        }), encoding='utf-8')
        [stale_bounds] = usage_core.read_cached_usage(['codex:7d'], now=now_ts)
        self.assertTrue(stale_bounds['stale'])

        # Future fetched_at (clock skew): marked stale rather than treated as fresh forever.
        future_row = dict(row, fetched_at=(now + timedelta(minutes=5)).isoformat())
        self.cache.write_text(json.dumps({
            'providers': {'codex': future_row},
            'poll': {'codex': {'seconds': 300, 'at': now_ts}},
        }), encoding='utf-8')
        [skewed] = usage_core.read_cached_usage(['codex:7d'], now=now_ts)
        self.assertTrue(skewed['stale'])

        # Fallback to display_snapshots when providers[pid] has no windows.
        self.cache.write_text(json.dumps({
            'providers': {'codex': {'provider_id': 'codex', 'credential_key': key, 'error': 'HTTP 502', 'windows': []}},
            'display_snapshots': {'codex': row},
        }), encoding='utf-8')
        [snap] = usage_core.read_cached_usage(['codex:7d'], now=now_ts)
        self.assertTrue(snap['stale'])
        self.assertEqual(snap['error'], 'HTTP 502')
        self.assertEqual(snap['windows'][0]['used_pct'], 15.0)

    def test_usage_config_keeps_language_and_strips_old_proxy_keys_on_write(self):
        self.state.mkdir(parents=True, exist_ok=True)
        usage_core.write_usage_config({'language': 'en', 'card_width': 999})
        saved = json.loads(usage_core.CONFIG_PATH.read_text(encoding='utf-8'))
        self.assertEqual(saved, {'language': 'en'})
        self.assertEqual(usage_core.read_usage_config()['language'], 'en')
        usage_core.write_usage_config({'llm_proxy_timezone': 'UTC-8'})
        kept = json.loads(usage_core.CONFIG_PATH.read_text(encoding='utf-8'))
        self.assertEqual(kept, {'language': 'en'})
        self.assertNotIn('llm_proxy_timezone', kept)
        usage_core.CONFIG_PATH.write_text(
            json.dumps({'language': 'zh', 'llm_proxy_budget_duration': '7d', 'litellm_proxies': {}}),
            encoding='utf-8',
        )
        raw = usage_core.CONFIG_PATH.read_text(encoding='utf-8')
        loaded = usage_core.read_usage_config()
        self.assertEqual(loaded['language'], 'zh')
        self.assertIn('llm_proxy_budget_duration', loaded)
        self.assertIn('litellm_proxies', loaded)
        self.assertEqual(usage_core.CONFIG_PATH.read_text(encoding='utf-8'), raw)
        issue = state_upgrade.check_usage_config(usage_core.CONFIG_PATH)
        self.assertIn('llm_proxy_budget_duration', issue)
        self.assertIn(state_upgrade.LEGACY_SETTINGS_REASON, issue)
        self.assertIn(state_upgrade.FIX_SETUP, issue)
        usage_core.write_usage_config({'language': 'zh'})
        cleaned = json.loads(usage_core.CONFIG_PATH.read_text(encoding='utf-8'))
        self.assertEqual(cleaned, {'language': 'zh'})

    def test_claude_session_reset_sets_and_obeys_429_backoff(self):
        self.sign_in('claude')
        calls = []

        def rate_limited(url, *, method='GET', body=None, timeout=20.0, home=None):
            calls.append((method, url))
            return 429, {'error': {'message': 'rate limited'}}

        with patch.object(usage_core, 'claude_authorized_json', side_effect=rate_limited):
            block, err = usage_core.fetch_claude_session_reset('claude')
            self.assertIsNone(block)
            self.assertIn('频繁', err or '')
            self.assertTrue(usage_core.claude_in_backoff('claude'))
            self.assertEqual(len(calls), 1)

            # While in backoff, neither 5h reset read nor claim may hit Anthropic again.
            block2, err2 = usage_core.fetch_claude_session_reset('claude')
            claim = usage_core.claim_claude_session_reset('claude')
            self.assertIsNone(block2)
            self.assertIn('退避', err2 or '')
            self.assertFalse(claim['ok'])
            self.assertIn('退避', claim['message'])
            self.assertEqual(len(calls), 1)


class EarlierShapeTests(CollectorBase):
    def test_a_plan_reads_the_row_of_an_earlier_shape_it_collects_as_current(self):
        home = self.root
        (home / '.claude').mkdir(parents=True, exist_ok=True)
        (home / '.claude' / 'settings.json').write_text(json.dumps({'env': {
            'ANTHROPIC_BASE_URL': 'https://example.com', 'ANTHROPIC_AUTH_TOKEN': 'test-key'}}), encoding='utf-8')
        (home / '.claude' / 'usage-float.json').write_text(json.dumps({'source': 'magpie'}), encoding='utf-8')

        def gateway(url, **kwargs):
            now = datetime.now(timezone.utc)
            return 200, {'data': [{'provider': 'claude', 'kind': 'subscription', 'user': name, 'plan': 'pro',
                                   'readAt': now.isoformat(), 'windows': [
                                       {'name': '7 days', 'used': 10, 'resetsAt': (now + timedelta(days=2)).isoformat()}]}
                                  for name in 'ab']}

        class Read(Exception):
            pass

        real = usage_reading.usage_snapshot

        def snapshot(path, accounts, now):
            raise Read(real(path, ['claude'], now))

        with patch.object(usage_core, 'http_json', side_effect=gateway):
            usage_core.collect_local_usage(['claude'])

            def as_earlier_version(cache):
                for window in cache['providers']['claude']['windows']:
                    del window['members']
            usage_core.update_usage_cache(as_earlier_version)
            with patch.object(usage_reading, 'usage_snapshot', side_effect=snapshot), self.assertRaises(Read) as read:
                route_judge.plan_task({}, SimpleNamespace(dry_run=False, usage_cache=None))
        row = read.exception.args[0]['accounts']['claude']
        self.assertEqual(row['status'], 'fresh')
        self.assertEqual(len(row['windows'][0]['members']), 2)


if __name__ == '__main__':
    unittest.main()
