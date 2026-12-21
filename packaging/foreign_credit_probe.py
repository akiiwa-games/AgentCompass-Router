"""Read one exhausted subscription from the fixture through the installed collector, then exercise its consumers."""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
from pathlib import Path
import sys

scripts, tray, feature = sys.argv[1:]
sys.path[:0] = [scripts, tray]

import account_fleet  # noqa: E402
import usage_core  # noqa: E402
import usage_reading  # noqa: E402


def gates(now, usage):
    import allocator
    import candidate_eval
    import demo_plan
    import quota_pools
    import turn_refusal

    # Keep only two subscription options. Pi is a separate launcher for the same exhausted reading.
    fleet = copy.deepcopy(account_fleet.fleet_document())
    codex = {'provider': 'codex', 'harness': 'codex', 'account': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
    claude = {'provider': 'claude', 'harness': 'claude', 'account': 'claude', 'model': 'claude-sonnet-4-6', 'effort': 'high'}
    fleet['accounts'] = {
        name: {'plan': plan, 'verified': True, 'billing': 'subscription', 'windows': {wid: {'hours': 168}},
               'capacity_usd': {wid: 100}, 'bundles': {name + '-probe': bundle}}
        for name, plan, wid, bundle in [('codex', 'pro', 'usage', codex), ('claude', 'max5', 'seven_day', claude)]}
    task = demo_plan.sample_document()['task']

    def admission(with_alternative, named=False):
        accounts = copy.deepcopy(fleet)
        if not with_alternative:
            del accounts['accounts']['claude']
        route = {'user_named_bundle': 'codex-probe', 'pinned_bundle': 'codex-probe'} if named else {}
        plan = allocator.plan(task, usage, now=now, accounts=accounts, route=route, read_local_state=False)
        if with_alternative and not named:
            alternative = next(r for r in plan['ranking'] if r['id'] == 'claude-probe')
            if alternative['excluded']:
                raise ValueError(f"ordinary subscription fixture unavailable: {alternative['excluded']}")
        row = next(r for r in plan['ranking'] if r['id'] == 'codex-probe')
        return row.get('excluded') or [], plan['decision']

    excluded, _ = admission(True)
    fallback, decision = admission(False)
    named, direct = admission(True, named=True)
    results = {
        'automatic credit use is deferred while a subscription has room': candidate_eval.EXTRA_CREDITS_LAST_RESORT in excluded,
        'credit fallback is eligible and flagged without another subscription': not fallback and decision['task'].get('metered_fallback'),
        'a named launch can use credits directly with a warning': not named and any('extra credits' in w for w in direct.get('warnings', [])),
    }
    fleet['accounts']['pi'] = dict(fleet['accounts']['codex'], quota_source='codex', bundles={})
    stopped = usage_core.load_usage_cache()
    stopped['providers']['codex']['usage_details']['spend_control_reached'] = True
    limited = usage_core.CACHE_PATH.with_name('limited.json')
    limited.write_text(json.dumps(stopped), encoding='utf-8')
    for name in ('codex', 'pi'):
        bundle = dict(codex, account=name, provider=name, harness=name)
        row = usage['accounts'][name]
        results[f'{name}: launch and renewal accept the shared credits'] = (
            not quota_pools.launch_blockers(bundle, fleet, usage, now)
            and turn_refusal.window_refusal(name, fleet, now, usage_core.CACHE_PATH, [], [bundle]) is None)
        results[f'{name}: stale credits and a confirmed latch each block launch'] = bool(
            quota_pools.launch_blockers(bundle, fleet, {'accounts': {name: dict(row, status='stale', stale=True)}}, now)
            and quota_pools.launch_blockers(bundle, fleet, usage, now, latched={'usage'}))
        results[f'{name}: spend control stops renewal on the same empty window'] = (
            turn_refusal.window_refusal(name, fleet, now, limited, [], [bundle]) is not None)
    return results


def probe():
    usage_core.fetch_codex_usage(usage_core.CODEX_ACCOUNT_BY_ID['codex'])
    now = dt.datetime.now(dt.timezone.utc)
    usage = usage_reading.usage_snapshot(accounts=['codex', 'pi'], now=now, quota_sources={'pi': 'codex'}, inventory={})
    readings = usage['accounts']
    if not all(usage_reading.extra_credits_available(r) and r['windows'][0]['remaining_pct_before_reset'] == 0
               for r in (readings['codex'], readings['pi'])):
        raise ValueError('the installed collector did not expose the zero window and spendable credits to both launchers')
    if feature == 'F03':
        import scorer_client
        fleet = account_fleet.load_accounts()
        return {'classifier skips the exhausted subscription even with credits':
                scorer_client._exhausted('codex', fleet, readings, 'gpt-6.1-terra', now, {})}
    if feature == 'F08':
        import router_data
        card = next(c for c in router_data.account_cards() if c['account'] == 'codex')
        return {'tray shows credits separately without refilling the window':
                card['windows'][0]['remaining_pct'] == 0 and '32.5' in (card.get('usage_note') or '')}
    # Only the declared long window is present on the alternative subscription.
    week = {'id': 'seven_day', 'used_pct': 10, 'resets_at': (now + dt.timedelta(days=5)).isoformat()}
    readings['claude'] = {'status': 'fresh', 'available': True, 'fetched_at': now.isoformat(),
                          'windows': [usage_reading.window_state(week, now)]}
    return gates(now, usage)


if __name__ == '__main__':
    if not os.environ.get('AC_SANDBOX_PROXY') or not usage_core.CACHE_PATH.resolve().is_relative_to(Path.cwd()):
        raise SystemExit('Run inside foreign_machine_check.py only')
    print(json.dumps(probe()))
