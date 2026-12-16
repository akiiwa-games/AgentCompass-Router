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
    usage_core.configure_paths(cache_path=cache_path, home=tmp_path, state_dir=tmp_path)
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
                'reset_at': int((NOW + timedelta(days=5)).timestamp()),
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
        now=NOW,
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
    assert plan_with_sub['choice'] != 'codex-astra'

    # Rule: when no subscription is eligible, 0%+credits is admitted as last resort with warning
    fleet_only = _fleet(with_claude=False)
    usage_only = {'status': 'cached_observations', 'read_ok': True,
                  'accounts': {'codex': _codex_row(_credits_details())}}
    plan_fallback = allocator.plan(task, usage_only, now=NOW, accounts=fleet_only, read_local_state=False)
    assert plan_fallback['choice'] == 'codex-astra'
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
    assert plan_named['choice'] == 'codex-astra'
    assert any('extra credits' in w for w in plan_named['decision'].get('warnings', ()))

    # Rule: model constraint pin also passes directly with warning
    plan_pin = allocator.plan(
        {**task, 'constraints': {'model': 'gpt-6.3-astra'}},
        usage_both,
        now=NOW,
        accounts=fleet,
        read_local_state=False,
    )
    assert plan_pin['choice'] == 'codex-astra'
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
