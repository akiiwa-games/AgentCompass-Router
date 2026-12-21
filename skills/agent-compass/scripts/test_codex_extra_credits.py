"""Rules for Codex/Pi extra credits when subscription windows reach 0%."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[2]
for p in (str(SCRIPTS), str(ROOT / 'tray')):
    if p not in sys.path:
        sys.path.insert(0, p)

import account_fleet
import allocator
import candidate_eval
import quota_pools
import scorer_client
import turn_refusal
import usage_core
import usage_reading


NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
RESET = (NOW + timedelta(days=5)).isoformat()
FETCHED = (NOW - timedelta(minutes=2)).isoformat()


def _credits_details(*, has_credits=True, unlimited=False, overage=False, balance=48209.12, spend_reached=False):
    return {
        'kind': 'codex_credits',
        'has_credits': has_credits,
        'unlimited': unlimited,
        'overage_limit_reached': overage,
        'balance': balance,
        'spend_control_reached': spend_reached,
    }


def _codex_row(details=None, *, used_pct=100.0):
    rem = max(0.0, 100.0 - used_pct)
    return {
        'status': 'fresh',
        'fetched_at': FETCHED,
        'available': True,
        'stale': False,
        'windows': [{
            'id': 'usage',
            'used_pct': used_pct,
            'resets_at': RESET,
            'seconds_until_reset': 5 * 24 * 3600,
            'reset_time_passed': False,
            'observed_remaining_pct': rem,
            'remaining_pct_before_reset': rem,
        }],
        **({'usage_details': details} if details is not None else {}),
    }


def _fleet(*, with_claude=True):
    doc = copy.deepcopy(account_fleet.fleet_document())
    accounts = {
        'codex': {
            'plan': 'prolite',
            'billing': 'subscription',
            'verified': True,
            'windows': {'usage': {'hours': 168}},
            'capacity_usd': {'usage': 100.0},
            'bundles': {
                'codex-astra': {
                    'provider': 'codex',
                    'account': 'codex',
                    'model': 'gpt-6.3-astra',
                    'effort': 'medium',
                    'harness': 'codex',
                },
            },
        },
    }
    if with_claude:
        accounts['claude'] = {
            'plan': 'max5',
            'billing': 'subscription',
            'verified': True,
            'windows': {'seven_day': {'hours': 168}},
            'capacity_usd': {'seven_day': 100.0},
            'bundles': {
                'claude-sonnet': {
                    'provider': 'claude',
                    'account': 'claude',
                    'model': 'claude-sonnet-4-6',
                    'effort': 'medium',
                    'harness': 'claude',
                },
            },
        }
    doc['accounts'] = accounts
    return doc


def test_codex_and_pi_fetch_collect_sanitized_credits(monkeypatch, tmp_path):
    cache_path = tmp_path / 'usage-cache.json'
    # Restore the caller's paths (including any fixture overrides) even on a failed assertion.
    for name in ('HOME', 'CLAUDE_HOME', 'CLAUDE_HOME_2', 'CODEX_HOME', 'CODEX_HOME_2', 'GROK_HOME',
                 'STATE_DIR', 'CONFIG_PATH', 'CACHE_PATH', 'CLAUDE_CLI_PACKAGE_PATHS',
                 'CODEX_ACCOUNTS', 'CODEX_ACCOUNT_BY_ID'):
        monkeypatch.setattr(usage_core, name, getattr(usage_core, name))
    usage_core.configure_paths(cache_path=cache_path, home=tmp_path, state_dir=tmp_path)
    now_real = datetime.now(timezone.utc)
    payload = {
        'plan_type': 'prolite',
        'email': 'private@example.com',
        'account_id': 'acct-secret',
        'rate_limit': {
            'allowed': False,
            'limit_reached': True,
            'primary_window': {
                'used_percent': 100,
                'limit_window_seconds': 604800,
                'reset_at': int((now_real + timedelta(days=5)).timestamp()),
            },
        },
        'credits': {
            'has_credits': True,
            'unlimited': False,
            'overage_limit_reached': False,
            'balance': '48209.1295570000',
        },
        'spend_control': {'reached': False, 'individual_limit': None},
    }
    monkeypatch.setattr(usage_core, 'provider_credential_key', lambda pid: f'key-{pid}')
    monkeypatch.setattr(usage_core, 'codex_authorized_json', lambda url, home=None: (200, payload))
    acc = usage_core.CodexAccount('codex', 'codex', tmp_path / '.codex')
    res = usage_core.fetch_codex_usage(acc)
    assert res.windows[0].used_pct == 100.0
    assert res.usage_details == {
        'kind': 'codex_credits',
        'has_credits': True,
        'unlimited': False,
        'overage_limit_reached': False,
        'balance': 48209.129557,
        'spend_control_reached': False,
    }
    snap = usage_reading.usage_snapshot(
        path=cache_path,
        accounts=['codex', 'pi'],
        now=datetime.now(timezone.utc) + timedelta(seconds=1),
        quota_sources={'pi': 'codex'},
        inventory={'accounts': {}},
    )
    assert usage_reading.extra_credits_available(snap['accounts']['codex']) is True
    assert usage_reading.extra_credits_available(snap['accounts']['pi']) is True
    assert snap['accounts']['pi']['windows'][0]['used_pct'] == 100.0


def test_extra_credits_available_boundary_rules():
    assert usage_reading.extra_credits_available({'usage_details': _credits_details()}) is True
    assert usage_reading.extra_credits_available({'usage_details': _credits_details(unlimited=True, balance=0.0)}) is True
    assert usage_reading.extra_credits_available({'usage_details': _credits_details(has_credits=False)}) is False
    assert usage_reading.extra_credits_available({'usage_details': _credits_details(balance=0.0)}) is False
    assert usage_reading.extra_credits_available({'usage_details': _credits_details(overage=True)}) is False
    assert usage_reading.extra_credits_available({'usage_details': _credits_details(spend_reached=True)}) is False
    assert usage_reading.extra_credits_available({}) is False
    # Freshness/availability boundaries: stale or unavailable cached credits must not be admitted
    assert usage_reading.extra_credits_available({'status': 'fresh', 'available': True, 'stale': False, 'usage_details': _credits_details()}) is True
    assert usage_reading.extra_credits_available({'status': 'fresh', 'available': False, 'stale': False, 'usage_details': _credits_details()}) is False
    assert usage_reading.extra_credits_available({'status': 'fresh', 'available': True, 'stale': True, 'usage_details': _credits_details()}) is False
    assert usage_reading.extra_credits_available({'status': 'stale', 'available': True, 'stale': False, 'usage_details': _credits_details()}) is False
    assert usage_reading.extra_credits_available({'status': 'unknown', 'available': None, 'stale': None, 'usage_details': _credits_details()}) is False


def test_launch_blockers_and_resume_allow_credits_but_block_without_or_latched():
    fleet = _fleet(with_claude=False)
    bundle = fleet['accounts']['codex']['bundles']['codex-astra']
    usage_ok = {'accounts': {'codex': _codex_row(_credits_details())}}
    assert quota_pools.launch_blockers(bundle, fleet, usage_ok, NOW) == []
    # Confirmed exhaustion latch still hard-blocks even with credits
    assert quota_pools.launch_blockers(bundle, fleet, usage_ok, NOW, latched={'usage'}) != []
    # Without spendable credits: 0% window hard-blocks
    for bad in (
        None,
        _credits_details(balance=0.0),
        _credits_details(overage=True),
        _credits_details(spend_reached=True),
    ):
        usage_bad = {'accounts': {'codex': _codex_row(bad)}}
        assert quota_pools.launch_blockers(bundle, fleet, usage_bad, NOW) != []


def test_extra_credits_do_not_clear_an_active_short_window_with_unknown_remaining(monkeypatch):
    # Credits cover a known shortfall, not a missing reading, on both launch and continuation.
    fleet = _fleet(with_claude=False)
    spec = fleet['accounts']['codex']
    spec.update(plan='plus', windows={'five_hour': {'hours': 5}, 'usage': {'hours': 168}})
    bundle = spec['bundles']['codex-astra']
    row = _codex_row(_credits_details(), used_pct=5)
    row['windows'].append({'id': 'five_hour', 'resets_at': (NOW + timedelta(hours=1)).isoformat(),
                           'seconds_until_reset': 3600, 'reset_time_passed': False})
    usage = {'status': 'cached_observations', 'read_ok': True, 'accounts': {'codex': row}}
    task = dict(kind='coding', difficulty='hard', expected_hours=0.5, coupling='low', can_wait_hours=0)
    plan = allocator.plan(task, usage, now=NOW, accounts=fleet, read_local_state=False)
    monkeypatch.setattr(usage_reading, 'fleet_snapshot', lambda *args: usage)
    refusal = turn_refusal.window_refusal('codex', fleet, NOW, None, [], bundles=[bundle])
    assert refusal and refusal[1] == 'five_hour' and 'unknown remaining percentage' in refusal[2]
    assert refusal[2] in next(r for r in plan['ranking'] if r['id'] == 'codex-astra')['excluded']


def test_auto_routing_last_resort_named_pass_and_positive_room_unchanged():
    fleet = _fleet(with_claude=True)
    task = {
        'kind': 'coding',
        'difficulty': 'hard',
        'expected_hours': 0.5,
        'coupling': 'low',
        'can_wait_hours': 0,
    }
    claude_row = {
        'status': 'fresh',
        'fetched_at': FETCHED,
        'available': True,
        'stale': False,
        'windows': [{
            'id': 'seven_day',
            'used_pct': 20.0,
            'resets_at': RESET,
            'seconds_until_reset': 5 * 24 * 3600,
            'reset_time_passed': False,
            'observed_remaining_pct': 80.0,
            'remaining_pct_before_reset': 80.0,
        }],
    }
    usage_both = {'status': 'cached_observations', 'read_ok': True,
                  'accounts': {'codex': _codex_row(_credits_details()), 'claude': claude_row}}

    # Rule: when another subscription has room, 0%+credits stays excluded as last resort
    plan_with_sub = allocator.plan(task, usage_both, now=NOW, accounts=fleet, read_local_state=False)
    codex_row = next(r for r in plan_with_sub['ranking'] if r['id'] == 'codex-astra')
    assert candidate_eval.EXTRA_CREDITS_LAST_RESORT in codex_row['excluded']

    # Rule: when no subscription is eligible, 0%+credits is admitted as last resort with warning
    fleet_only = _fleet(with_claude=False)
    usage_only = {'status': 'cached_observations', 'read_ok': True,
                  'accounts': {'codex': _codex_row(_credits_details())}}
    plan_fallback = allocator.plan(task, usage_only, now=NOW, accounts=fleet_only, read_local_state=False)
    assert any(r['id'] == 'codex-astra' and not r['excluded'] for r in plan_fallback['ranking'])
    assert plan_fallback['decision'].get('task', {}).get('metered_fallback') is True
    assert any('extra credits' in w for w in plan_fallback['decision'].get('warnings', ()))

    # Rule: named dispatch passes directly even when another subscription is available, with warning
    plan_named = allocator.plan(
        task,
        usage_both,
        now=NOW,
        accounts=fleet,
        read_local_state=False,
        route={'user_named_bundle': 'codex-astra', 'pinned_bundle': 'codex-astra'},
    )
    assert any(r['id'] == 'codex-astra' and not r['excluded'] for r in plan_named['ranking'])
    assert any('extra credits' in w for w in plan_named['decision'].get('warnings', ()))

    # Rule: model constraint pin also passes directly with warning
    plan_pin = allocator.plan(
        {**task, 'constraints': {'model': 'gpt-6.3-astra'}},
        usage_both,
        now=NOW,
        accounts=fleet,
        read_local_state=False,
    )
    assert any(r['id'] == 'codex-astra' and not r['excluded'] for r in plan_pin['ranking'])
    assert any('extra credits' in w for w in plan_pin['decision'].get('warnings', ()))

    # Rule: when subscription window still has room (>0%), credits do not alter score or add warnings
    u_plain = {'status': 'cached_observations', 'read_ok': True, 'accounts': {'codex': _codex_row(None, used_pct=20.0)}}
    u_cred = {'status': 'cached_observations', 'read_ok': True,
              'accounts': {'codex': _codex_row(_credits_details(), used_pct=20.0)}}
    p1 = allocator.plan(task, u_plain, now=NOW, accounts=fleet_only, read_local_state=False)
    p2 = allocator.plan(task, u_cred, now=NOW, accounts=fleet_only, read_local_state=False)
    assert p1['ranking'][0]['score'] == p2['ranking'][0]['score']
    assert not any('extra credits' in w for w in p2['decision'].get('warnings', ()))


def test_scorer_client_still_skips_zero_pct_with_extra_credits():
    fleet = {
        **_fleet(with_claude=False),
        '_discovery': {'accounts': {'codex': {'family': 'codex', 'plan': 'prolite', 'billing': 'subscription'}}},
    }
    readings = {'codex': _codex_row(_credits_details())}
    assert scorer_client._exhausted('codex', fleet, readings, 'gpt-6.1-terra', NOW, {}) is True


def test_tray_card_shows_extra_credits_without_altering_window_pct(monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(ROOT))
    import router_data
    usage_snap = {
        'status': 'cached_observations',
        'read_ok': True,
        'accounts': {'codex': _codex_row(_credits_details(balance=48209.12))},
    }
    fleet = {
        **_fleet(with_claude=False),
        '_discovery': {'accounts': {'codex': {
            'family': 'codex', 'plan': 'prolite', 'billing': 'subscription',
            'state': 'ready', 'credential_key': 'cred-codex',
        }}},
    }
    monkeypatch.setattr(router_data, '_cached_accounts', lambda: fleet)
    monkeypatch.setattr(usage_reading, 'usage_snapshot', lambda *a, **kw: usage_snap)
    cards = router_data.account_cards()
    codex_card = next(c for c in cards if c['account'] == 'codex')
    assert codex_card['windows'][0]['remaining_pct'] == 0.0
    assert '48,209.1' in (codex_card.get('usage_note') or '')

    # Stale/unavailable reading must not advertise extra credits as usable for routing
    stale_row = {**_codex_row(_credits_details(balance=48209.12)), 'status': 'stale', 'available': False, 'stale': True}
    stale_snap = {'status': 'cached_observations', 'read_ok': True, 'accounts': {'codex': stale_row}}
    monkeypatch.setattr(usage_reading, 'usage_snapshot', lambda *a, **kw: stale_snap)
    stale_cards = router_data.account_cards()
    stale_card = next(c for c in stale_cards if c['account'] == 'codex')
    assert '48,209.1' not in (stale_card.get('usage_note') or '')
    assert '陈旧' in (stale_card.get('usage_note') or '') or '不可用' in (stale_card.get('usage_note') or '')


def test_low_remaining_within_safety_margin_matches_zero_monotonicity():
    """Rule: 0% < remaining <= safety_margin_pct (or short of task need) with spendable extra credits
    must not be less available than 0% (no waits on named dispatch, last-resort fallback on auto)."""
    fleet = _fleet(with_claude=False)
    # Include both a 5h short window and a 7d long window to exercise both branches
    fleet['accounts']['codex']['windows'] = {'five_hour': {'hours': 5}, 'usage': {'hours': 168}}
    fleet['accounts']['codex']['capacity_usd'] = {'five_hour': 20.0, 'usage': 100.0}
    task = {
        'kind': 'coding',
        'difficulty': 'hard',
        'expected_hours': 0.5,
        'coupling': 'low',
        'can_wait_hours': 0,
    }
    low_row = {
        'status': 'fresh',
        'fetched_at': FETCHED,
        'available': True,
        'stale': False,
        'windows': [
            {
                'id': 'five_hour',
                'used_pct': 97.0,
                'resets_at': (NOW + timedelta(hours=3)).isoformat(),
                'seconds_until_reset': 3 * 3600,
                'reset_time_passed': False,
                'observed_remaining_pct': 3.0,
                'remaining_pct_before_reset': 3.0,
            },
            {
                'id': 'usage',
                'used_pct': 97.0,
                'resets_at': RESET,
                'seconds_until_reset': 5 * 24 * 3600,
                'reset_time_passed': False,
                'observed_remaining_pct': 3.0,
                'remaining_pct_before_reset': 3.0,
            },
        ],
        'usage_details': _credits_details(),
    }
    usage = {'status': 'cached_observations', 'read_ok': True, 'accounts': {'codex': low_row}}

    # Named dispatch at 3% remaining passes immediately with no wait and carries extra_credits_warning
    plan_named = allocator.plan(
        task, usage, now=NOW, accounts=fleet, read_local_state=False,
        route={'user_named_bundle': 'codex-astra', 'pinned_bundle': 'codex-astra'},
    )
    row_named = next(r for r in plan_named['ranking'] if r['id'] == 'codex-astra')
    assert row_named['excluded'] == []
    assert row_named.get('available_at') is None
    assert not row_named.get('wait_hours')
    assert any('extra credits' in w and '3% left' in w for w in plan_named['decision'].get('warnings', ()))

    # Automatic routing with no other subscription admits via metered_fallback instead of deferring
    plan_auto = allocator.plan(task, usage, now=NOW, accounts=fleet, read_local_state=False)
    assert plan_auto['decision'].get('task', {}).get('metered_fallback') is True
    assert any('extra credits' in w for w in plan_auto['decision'].get('warnings', ()))


def test_named_force_fast_allowed_on_extra_credits_while_auto_skips_fast():
    """Rule: automatic routing does not auto-upgrade to +fast on extra credits,
    but an explicit user-named --fast dispatch is admitted (even at 0% on a short window)."""
    fleet = _fleet(with_claude=False)
    fleet['accounts']['codex']['windows'] = {'five_hour': {'hours': 5}, 'usage': {'hours': 168}}
    fleet['accounts']['codex']['capacity_usd'] = {'five_hour': 20.0, 'usage': 100.0}
    model_spec = fleet['models']['gpt-6.3-astra']
    model_spec['fast_capable'] = True
    model_spec['api_family'] = 'codex'
    model_spec.setdefault('five_axis', {})['fast_mode'] = {
        'status': 'ok',
        'price_multiplier': 2.0,
        'speed_multiplier': 1.5,
        'source': 'test',
    }
    zero_row = {
        'status': 'fresh',
        'fetched_at': FETCHED,
        'available': True,
        'stale': False,
        'windows': [
            {
                'id': 'five_hour',
                'used_pct': 100.0,
                'resets_at': (NOW + timedelta(hours=3)).isoformat(),
                'seconds_until_reset': 3 * 3600,
                'reset_time_passed': False,
                'observed_remaining_pct': 0.0,
                'remaining_pct_before_reset': 0.0,
            },
            {
                'id': 'usage',
                'used_pct': 100.0,
                'resets_at': RESET,
                'seconds_until_reset': 5 * 24 * 3600,
                'reset_time_passed': False,
                'observed_remaining_pct': 0.0,
                'remaining_pct_before_reset': 0.0,
            },
        ],
        'usage_details': _credits_details(),
    }
    usage = {'status': 'cached_observations', 'read_ok': True, 'accounts': {'codex': zero_row}}
    base_task = {
        'kind': 'coding',
        'difficulty': 'hard',
        'expected_hours': 0.5,
        'coupling': 'low',
        'can_wait_hours': 0,
    }

    # Automatic fallback on extra credits must NOT auto-offer a +fast variant
    plan_auto = allocator.plan(base_task, usage, now=NOW, accounts=fleet, read_local_state=False)
    assert any(not r['excluded'] for r in plan_auto['ranking'])
    assert not any((r.get('bundle') or {}).get('fast') for r in plan_auto['ranking'])

    # Explicit user-named --fast is admitted with fast=True and extra_credits_warning
    plan_fast = allocator.plan(
        base_task,
        usage,
        now=NOW,
        accounts=fleet,
        read_local_state=False,
        route={'user_named_bundle': 'codex-astra', 'pinned_bundle': 'codex-astra', 'force_fast': True},
    )
    fast_row = next(r for r in plan_fast['ranking'] if r['id'].startswith('codex-astra'))
    assert fast_row['excluded'] == []
    assert fast_row['id'] == 'codex-astra+fast'
    assert (fast_row.get('bundle') or {}).get('fast') is True
    assert any('extra credits' in w for w in plan_fast['decision'].get('warnings', ()))


def test_unknown_capacity_with_extra_credits_does_not_report_quota_reading_unavailable():
    """Rule: when cap_usd_w is None and extra credits admit a low/0% window, capacity_unpriced is set
    so the candidate is not misreported as QUOTA_READING_UNAVAILABLE."""
    fleet = _fleet(with_claude=False)
    fleet['accounts']['codex']['capacity_usd'] = {}
    task = {
        'kind': 'coding',
        'difficulty': 'hard',
        'expected_hours': 0.5,
        'coupling': 'low',
        'can_wait_hours': 0,
    }
    usage = {'status': 'cached_observations', 'read_ok': True,
             'accounts': {'codex': _codex_row(_credits_details(), used_pct=97.0)}}

    # Named dispatch: passes with extra_credits_warning, no QUOTA_READING_UNAVAILABLE data error
    plan_named = allocator.plan(
        task, usage, now=NOW, accounts=fleet, read_local_state=False,
        route={'user_named_bundle': 'codex-astra', 'pinned_bundle': 'codex-astra'},
    )
    row_named = next(r for r in plan_named['ranking'] if r['id'] == 'codex-astra')
    assert row_named['excluded'] == []
    assert candidate_eval.QUOTA_READING_UNAVAILABLE not in (row_named.get('data_errors') or [])
    assert any('extra credits' in w for w in plan_named['decision'].get('warnings', ()))

    # Automatic routing with another subscription: excluded only by EXTRA_CREDITS_LAST_RESORT
    fleet_both = _fleet(with_claude=True)
    fleet_both['accounts']['codex']['capacity_usd'] = {}
    claude_row = {
        'status': 'fresh', 'fetched_at': FETCHED, 'available': True, 'stale': False,
        'windows': [{'id': 'seven_day', 'used_pct': 20.0, 'resets_at': RESET,
                     'seconds_until_reset': 5 * 24 * 3600, 'reset_time_passed': False,
                     'observed_remaining_pct': 80.0, 'remaining_pct_before_reset': 80.0}],
    }
    usage_both = {'status': 'cached_observations', 'read_ok': True,
                  'accounts': {'codex': _codex_row(_credits_details(), used_pct=97.0), 'claude': claude_row}}
    plan_both = allocator.plan(task, usage_both, now=NOW, accounts=fleet_both, read_local_state=False)
    row_auto = next(r for r in plan_both['ranking'] if r['id'] == 'codex-astra')
    assert candidate_eval.EXTRA_CREDITS_LAST_RESORT in row_auto['excluded']
    assert not any(candidate_eval.QUOTA_READING_UNAVAILABLE in e for e in row_auto['excluded'])
