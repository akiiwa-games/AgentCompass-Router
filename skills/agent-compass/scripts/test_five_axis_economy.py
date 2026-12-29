"""Quota health, task burn and the rules that rank candidates."""
import copy
import math
from datetime import datetime, timedelta, timezone
import os
import tempfile
import unittest
from unittest.mock import patch

import allocator
import axis_scores
import provider_inventory
import candidate_eval
import task_intake
import candidate_ranking
import ledger_snapshot
import quota_economy
import quota_pools
import model_latch
import provider_retry
import route_simulation as sim
from router_test_support import CITED_FAST, cited_fast, isolated_router_state
from test_fleet_parity import shipped_template, snapshot


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, discovery=False, policy=False)


NOW = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
WEEK = 168.0
PROFILE = {'work_kind': 'code_implementation', 'primary_level': 2,
           'secondary_kind': 'none', 'secondary_level': 0, 'access': 'write',
           'needs_visual': False, 'needs_repo_files': False, 'local_only': True, 'wants_fast': False,
           'task_count': '1', 'expected_hours': 1.0}
MID, FRONTIER, CREATIVE = (2, 3, 2, 0), (2, 3, 3, 0), (3, 1, 0, 0)


def rec_of(capacity, used_frac, elapsed, reset_hours=None, period=WEEK):
    reset = (1 - elapsed) * period if reset_hours is None else reset_hours
    return quota_economy.five_axis_window_recovery(
        dict(known=True, remaining=100 * (1 - used_frac), hours=period, reset_hours=reset), capacity)


class Fleet:
    """Claude Max20 and Codex Pro on the shipped public data, each window on its own clock; the cheap Haiku and Luna lines
    are added as bundles so the ladders have the same three rungs the advisor's probe had. The Codex rows with a verified
    fast contract carry a synthetic cited fast-mode row (`cited_fast`: no shipped row cites its multipliers), so the
    fast variants are their own candidates."""

    def __init__(self):
        self.accounts = sim.fresh_accounts(shipped_template(), snapshot())

    def plan(self, claude_used, codex_used, ec=0.5, ex=0.5, axes=MID, hours=2.0, allowed=('claude', 'codex'), claude2=None,
             five_hour_used=0.05, mutate=None, codex_reading=True, claude_long=True, usage_hook=None, local_only=True, **task):
        acc = copy.deepcopy(self.accounts)
        cl, cx = acc['accounts']['claude']['bundles'], acc['accounts']['codex']['bundles']
        for key in [k for k in cx if k.startswith('pi_')]:
            cx.pop(key)
        cl['haiku55_high'] = {**cl['sonnet55_high'], 'model': 'claude-haiku-5-5'}
        cx['terra_high'] = {**cx['sol_high'], 'model': 'gpt-6.1-terra'}
        cx['luna_high'] = {**cx['sol_high'], 'model': 'gpt-6-luna'}
        if mutate:
            mutate(acc)
        usage = sim.snapshot(sim.synthetic_document(acc, NOW, sim.STATES['ample']), acc, NOW)

        def week(used, e):
            return {'remaining_pct_before_reset': 100.0 * (1 - used), 'seconds_until_reset': (1 - e) * WEEK * 3600}
        usage['accounts']['claude']['windows'] = [
            {'id': 'seven_day', **week(claude_used, ec)}, {'id': 'weekly_fable', **week(claude_used, ec)},
            {'id': 'five_hour', 'remaining_pct_before_reset': 100.0 * (1 - five_hour_used), 'seconds_until_reset': 5 * 3600}]
        if not claude_long:
            usage['accounts']['claude']['windows'] = usage['accounts']['claude']['windows'][2:]
        usage['accounts']['codex']['windows'] = [{'id': 'usage', **week(codex_used, ex)}] if codex_reading else []
        if claude2 is not None:
            used2, e2 = claude2
            usage['accounts']['claude-2']['windows'] = [
                {'id': 'seven_day', **week(used2, e2)},
                {'id': 'five_hour', 'remaining_pct_before_reset': 100.0 * (1 - five_hour_used), 'seconds_until_reset': 5 * 3600}]
        if 'codex' not in allowed:
            usage['accounts'].pop('codex', None)
        if usage_hook:
            usage_hook(usage)
        profile = {**PROFILE, 'axis_demand': dict(zip(axis_scores.FIVE_AXES, axes)), 'expected_hours': hours, 'local_only': local_only}
        pub = copy.deepcopy(axis_scores.user_scores.load_public())
        pub.setdefault('scores', {}).setdefault('claude-haiku-5-5', {})['coding.faithfulness'] = {
            'level': 1.0, 'as_of': '2026-11-11', 'kind': 'maintainer',
        }
        route = {k: task.pop(k) for k in task_intake.ROUTE_FIELDS if k in task}   # route fields, never task fields
        with patch.object(axis_scores.user_scores, 'load_public', return_value=pub), cited_fast():
            return allocator.plan({'objective': 't', 'hours': hours, 'profile': profile, **task}, usage, NOW, accounts=acc,
                                  overrides=[], records=[], host_policy_config={'allowed_accounts': list(allowed)},
                                  route=route)


def eligible(decision):
    return [c for c in decision['ranking'] if not c.get('excluded') and c.get('score') is not None]


def row(decision, bundle_id, fast=False):
    return next(c for c in eligible(decision) if (c.get('base_id') or c['id']) == bundle_id and bool(c['bundle'].get('fast')) == fast)


def price_of(decision, account):
    for w in (decision.get('decision') or {}).get('system', {}).get('quota_windows') or ():
        if w.get('quota_source') == account:
            return w['quota_price']
    return next(c['components']['quota_price'] for c in eligible(decision)
                if c['bundle']['account'] == account and not c.get('available_in_hours'))


def assert_ranking_follows_the_documented_order(decision):
    """The ranking is sorted by `candidate_ranking.five_axis_order` (N, wait, unmetered, completion time, USD, ...) and the choice is its
    first row: which candidate that is depends on the data and is not asserted."""
    rows = eligible(decision)
    order = [candidate_ranking.five_axis_order(c) for c in rows]
    assert order == sorted(order), [c['id'] for c in rows]
    assert decision['choice'] == rows[0]['id']


class PaceCostTests(unittest.TestCase):
    """Task-adjusted pressure, decision d-798d68faa6."""

    def test_healthy_window_still_prices_different_burn_and_uses_the_same_step_as_resume(self):
        plan = Fleet().plan(.2, .2, axes=MID, allowed=('codex',))
        plain, fast = row(plan, 'sol_high'), row(plan, 'sol_high', fast=True)
        self.assertGreater(plain['components']['opportunity_cost'], 0)
        self.assertGreater(fast['components']['opportunity_cost'], plain['components']['opportunity_cost'])
        data = axis_scores.load_five_axis()
        step = axis_scores.five_axis_continuity_value(plain['five_axis_demand'], data['anchor']['targets'])
        for c in (plain, fast):
            cap = c['capacity']
            self.assertGreater(cap['reference_spend'], 0)
            self.assertAlmostEqual(cap['reference_spend'], plain['capacity']['reference_spend'])
            self.assertAlmostEqual(cap['step_sd'], step)
            self.assertAlmostEqual(cap['cost'], step * cap['effective_pressure'])

    def test_task_scales_time_before_squaring_pressure(self):
        rec = rec_of(1000, .8, .5)
        spend, reference, step = 5., 20., .9
        got = quota_economy.five_axis_pace_cost(rec, spend, 1., step, reference_spend=reference)
        t = .5 * math.sqrt(spend / reference)
        self.assertAlmostEqual(got['cost'], step * t*t / ((.2 + t) * (.2 - spend / 1000 + t)))
        self.assertEqual(got['spend_ratio'], spend / reference)
        self.assertAlmostEqual(got['health_factor'], (.5 / (.2 + .5)) ** 2)

    def test_zero_draw_quotes_the_limit_or_no_price_for_an_empty_window(self):
        def quote(used, spend):
            return quota_economy.five_axis_pace_cost(rec_of(100, used, .5), spend, 1., .9, reference_spend=20.)
        self.assertAlmostEqual(quote(.8, 0)['quota_price'], .9 * (.5 / .2) ** 2 / 20.)
        self.assertEqual(quote(1, 0)['cost'], 0.)
        self.assertIsNone(quote(1, 0)['quota_price'])
        self.assertEqual(quote(1, 1)['cost'], .9)  # no low-spend ceiling at exhaustion

    def test_pressure_is_strictly_increasing_and_convex_in_used_share(self):
        p = [quota_economy.health_factor(.5, room) for room in (1., .75, .5, .25, 0.)]
        self.assertEqual(p[-1], 1)
        self.assertTrue(all(0 < a < b for a, b in zip(p, p[1:])))
        self.assertTrue(all(b - a < c - b for a, b, c in zip(p, p[1:], p[2:])))
        self.assertEqual(quota_economy.health_factor(0, .8), 0)
        self.assertLess(quota_economy.health_factor(.01, .8), quota_economy.health_factor(.5, .8))

    def test_zero_and_increasing_burn_on_both_sides_of_pace(self):
        for used in (.2, .8):
            rec = rec_of(1000, used, .5)
            costs = [quota_economy.five_axis_pace_cost(rec, s, 1., .9, reference_spend=20.)['cost']
                     for s in (0, 10, 20, 50)]
            self.assertEqual(costs[0], 0)
            self.assertTrue(all(a < b < .9 for a, b in zip(costs, costs[1:])))
            self.assertAlmostEqual(costs[2], .9 * .5**2 / ((.5 + 1 - used) * (.5 + 1 - used - .020)))

    def test_changing_the_unit_of_both_draw_and_reference_does_not_change_cost(self):
        def cost(unit):
            return quota_economy.five_axis_pace_cost(rec_of(100 * unit, .4, .3), 7 * unit, .5, 1.,
                                                    reference_spend=3 * unit)['cost']
        self.assertAlmostEqual(cost(1), cost(100))

    def test_reset_split_advances_to_fresh_health_without_charging_burn_twice(self):
        rec = rec_of(1000., .9, 0., reset_hours=2., period=5.)
        # One hour to reset after the delay, then two fresh windows and a tail.
        for h in (1., 2., 11., 12.):
            got = quota_economy.five_axis_pace_cost(rec, 120., h, 1., reference_spend=30., start_offset_hours=1.)
            self.assertAlmostEqual(got['spend_before'], 120. / h)
            self.assertAlmostEqual(got['spend_after'], 120. - 120. / h)
            scale = math.sqrt(120. / 30.)
            t = .2 * scale
            du0 = 120 / h / 1000
            first = ((.1 * t / (.1 + t) + du0 - .1) / du0 if du0 > .1 else
                     t*t / ((.1 + t) * (.1 - du0 + t)))
            full, tail = divmod(h - 1, 5)
            fresh = lambda length: scale**2 / ((1 + scale) * (1 - du0 * length + scale))
            self.assertAlmostEqual(got['cost'], (first + full * 5 * fresh(5) + tail * fresh(tail)) / h)

    def test_wait_does_not_age_a_clock_that_starts_on_first_use(self):
        rec = dict(rec_of(100., 0., 0., period=5.), unstarted=True)
        cost = quota_economy.five_axis_pace_cost(rec, 10., 1., 1., reference_spend=10., start_offset_hours=4.)
        self.assertEqual(cost['health_factor'], quota_economy.health_factor(1., 1.))
        self.assertEqual(cost['spend_after'], 0.)

    def test_step_scale_excludes_tool_operation_level_one_like_fit(self):
        import public_data
        from pathlib import Path
        targets = public_data.document(Path(__file__).resolve().parents[1] / "references" / "five-axis-scores.json")["anchor"]["targets"]
        coding_only = axis_scores.five_axis_continuity_value({"coding": 3}, targets)
        with_tool_l1 = axis_scores.five_axis_continuity_value({"coding": 3, "tool_operation": 1}, targets)
        self.assertAlmostEqual(with_tool_l1, coding_only, places=9)

    def test_one_step_bound_and_price_units(self):
        for candidate in eligible(Fleet().plan(.4, .7)):
            for window in candidate['economy']['windows']:
                self.assertLessEqual(window['cost'], window['step_sd'])
                self.assertAlmostEqual(window['cost'], window['spend_usd'] * window['quota_price'], places=5)


class FleetEconomyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fleet = Fleet()

    def test_a_wait_on_weekly_quota_shifts_the_five_hour_spend_split(self):
        def short_reset(usage):
            reading = next(w for w in usage['accounts']['claude']['windows'] if w['id'] == 'five_hour')
            reading['seconds_until_reset'] = 4 * 3600

        decision = self.fleet.plan(1.0, 0.0, ec=1 - 2 / WEEK, hours=4.0, allowed=('claude',), usage_hook=short_reset)
        candidate = row(decision, 'opus55_high')
        self.assertEqual(candidate['waiting_on'], 'seven_day')
        self.assertAlmostEqual(candidate['available_in_hours'], 2.0)
        priced = next(w for w in candidate['economy']['windows'] if w['window'] == 'five_hour')
        before = priced['spend_usd'] * (priced['reset_in_hours'] - candidate['available_in_hours']) / candidate['duration_hours']
        self.assertAlmostEqual(priced['spend_before_reset'], before, places=2)
        self.assertAlmostEqual(priced['spend_after_reset'], priced['spend_usd'] - before, places=2)

    def test_two_tight_windows_do_not_discount_each_other_to_zero(self):
        """Advisor test 1 (collapse): Claude 60% / Codex 90% at half time, then both 90%. Both windows price, the over-line
        Codex candidates pay, and the over-line Codex Sol is not chosen (round 11 chose it at cost 0)."""
        for used in ((0.6, 0.9), (0.9, 0.9)):
            d = self.fleet.plan(*used)
            self.assertGreater(price_of(d, 'claude'), 0.0, used)
            self.assertGreater(price_of(d, 'codex'), 0.0, used)
            for c in eligible(d):
                if c['bundle']['account'] == 'codex' and c['components']['fit'] > 0.55:
                    self.assertGreater(c['components']['opportunity_cost'], 0.0, c['id'])
        # Monotonicity (C rises with used share): raising Codex's used share with all else equal never lowers a
        # candidate's C and never raises an over-line candidate's rank. Asserted as a property, not as ids.
        self.assert_used_share_monotone(lambda used: self.fleet.plan(0.6, used), (0.6, 0.75, 0.9))

    def assert_used_share_monotone(self, plan_at, levels, account='codex'):
        """Raising `account`'s used share never lowers any current-period candidate's C, and an over-line candidate on that pool
        (need probability at the end of its run above one half: past the line) climbs past a candidate on another pool
        only when that candidate's C rose by more than its own: N = F + continuity + boost - C with F, continuity and
        boost unchanged. Candidates that no longer fit the current period wait for the next period's reset and are priced on that
        renewal (`available_in_hours > 0`), so current-period monotonicity compares start-now rows (`not available_in_hours`)."""
        prev = None
        for used in levels:
            d = plan_at(used)
            rows = [c for c in eligible(d) if not c.get('available_in_hours')]
            cost = {c['id']: c['components']['opportunity_cost'] for c in rows}
            pos = {c['id']: i for i, c in enumerate(rows)}
            mine = {c['id'] for c in rows if c['bundle']['account'] == account}
            over = {c['id'] for c in rows if c['id'] in mine and (c.get('economy') or {}).get('need_end_max', 0) > 0.0}
            if prev is not None:
                p_cost, p_pos, p_mine, p_over = prev
                for cid in cost.keys() & p_cost.keys():
                    self.assertGreaterEqual(cost[cid] + 1e-9, p_cost[cid], (cid, used))
                for x in p_over & pos.keys():
                    for y in (pos.keys() & p_pos.keys()) - mine - p_mine:
                        if p_pos[y] < p_pos[x] and pos[y] > pos[x]:
                            self.assertGreater(cost[y] - p_cost[y], cost[x] - p_cost[x], (x, 'climbed past', y, used))
            prev = (cost, pos, mine, over)
        self.assertTrue(prev[3], 'the fixture must put at least one candidate over the line')

    def test_a_windows_price_reads_its_own_accounts_quota_only(self):
        """Owner, 2026-12-08 (d-4941bdb69b): a window is priced on its own account's quota. Codex fixed at 90%, Claude
        swept from nearly empty to full: Codex's price is the same at every point, and the one it has with no Claude."""
        alone = price_of(self.fleet.plan(0.5, 0.9, allowed=('codex',)), 'codex')
        self.assertGreater(alone, 0.0)
        for used in (0.1, 0.5, 0.9, 1.0):
            self.assertEqual(price_of(self.fleet.plan(used, 0.9), 'codex'), alone, used)

    def test_identical_windows_get_the_same_positive_price(self):
        """Advisor test 3 (symmetry): claude and claude-2 on the same plan, same use, same clock."""
        def same_plan(acc):
            acc['accounts']['claude-2']['plan'] = acc['accounts']['claude']['plan']
            acc['accounts']['claude-2']['windows'] = copy.deepcopy(acc['accounts']['claude']['windows'])
            three = {k: v for k, v in acc['accounts']['claude']['bundles'].items()
                     if v['model'] in ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5') and v['effort'] == 'high'}
            acc['accounts']['claude']['bundles'] = three
            acc['accounts']['claude-2']['bundles'] = {f'claude-2__{k}': {**v, 'account': 'claude-2'} for k, v in three.items()}
        d = self.fleet.plan(0.9, 0.9, allowed=('claude', 'claude-2'), claude2=(0.9, 0.5), mutate=same_plan)
        one, two = price_of(d, 'claude'), price_of(d, 'claude-2')
        self.assertGreater(one, 0.0)
        self.assertAlmostEqual(one, two, places=9)

    def test_fast_twins_pay_for_burn_even_just_before_reset(self):
        d = self.fleet.plan(.5, .6, ex=1 - 2 / WEEK)
        plain, fast = row(d, 'sol_high'), row(d, 'sol_high', fast=True)
        self.assertEqual(plain['components']['fit'], fast['components']['fit'])
        self.assertGreater(fast['expected_usd'], plain['expected_usd'])
        self.assertLess(fast['duration_hours'], plain['duration_hours'])
        self.assertGreater(fast['capacity']['spend_ratio'], plain['capacity']['spend_ratio'])
        assert_ranking_follows_the_documented_order(d)

    def test_the_order_is_n_then_wait_then_speed_then_usd_with_no_earliest_reset_tiebreak(self):
        def cand(score, wait=0.0, reset=None, hours=1.0, usd=1.0, level=0.5, place=0):
            return {'score': score, 'available_in_hours': wait, 'expected_hours': hours, 'duration_hours': hours, 'expected_usd': usd,
                    'components': {'earliest_reset_hours': reset, 'five_axis_level': level, 'harness_place': place}}
        base = cand(0.5, reset=10.0)
        for better, worse in ((cand(0.5001, reset=99.0), base),
                              (cand(0.5, wait=0.0, reset=99.0), cand(0.5, wait=2.0, reset=1.0)),
                              (cand(0.5, reset=99.0, hours=0.5, usd=9.0), base),
                              (cand(0.5, reset=99.0, usd=0.5), base),
                              (cand(0.5, level=0.8), base),
                              (cand(0.5, place=0), cand(0.5, place=1))):
            self.assertLess(candidate_ranking.five_axis_order(better), candidate_ranking.five_axis_order(worse))
        lagging = cand(.5, hours=2.)
        lagging['components']['pace_slack'] = .2
        self.assertEqual(candidate_ranking.five_axis_deciding_key(lagging, base), 'pace_slack')
        self.assertLess(candidate_ranking.five_axis_order(lagging), candidate_ranking.five_axis_order(base))
        # R2-F4: earliest_reset_hours itself never separates two candidates.
        self.assertEqual(candidate_ranking.five_axis_order(cand(0.5, reset=1.0)), candidate_ranking.five_axis_order(cand(0.5, reset=99.0)))
        self.assertEqual(candidate_ranking.five_axis_order(base), candidate_ranking.five_axis_order(cand(0.5, reset=None)))
        self.assertEqual(candidate_ranking.five_axis_deciding_key(cand(0.5, reset=10.0, hours=0.5), base), 'completion_hours')
        self.assertNotIn('earliest_reset_hours', candidate_ranking.FIVE_AXIS_ORDER_KEYS)

    def test_fable_5_1_cannot_beat_opus_5_5(self):
        """Advisor test 8, without the speed rule: at equal fit Fable 5.1 trails Opus 5.5 on N, and in the creative task, where
        their fits are equal, nothing but N, the wait or speed could separate them."""
        d = self.fleet.plan(0.3, 0.5, axes=FRONTIER, hours=6.0)
        opus, fable = row(d, 'opus55_high'), row(d, 'fable51_high')
        self.assertGreaterEqual(opus['components']['fit'], fable['components']['fit'])
        self.assertGreater(opus['score'], fable['score'])
        ids = [c['id'] for c in eligible(d)]
        self.assertLess(ids.index('opus55_high'), ids.index('fable51_high'))
        creative = self.fleet.plan(0.3, 0.5, axes=(2, 1, 0, 0), hours=0.3)
        o, f = row(creative, 'opus55_high'), row(creative, 'fable51_high')
        self.assertAlmostEqual(o['components']['fit'], f['components']['fit'])
        ids = [c['id'] for c in eligible(creative) if not c['bundle'].get('fast')]
        self.assertLess(ids.index('opus55_high'), ids.index('fable51_high'))

    def test_a_pool_whose_reading_is_missing_is_no_substitute_and_is_named(self):
        """Advisor test 9: Codex's reading is gone. Its candidates leave automatic routing with a surfaced data error, and
        Claude's price is the one it has with no Codex at all."""
        d = self.fleet.plan(0.6, 0.9, codex_reading=False)
        gone = [c for c in d['ranking'] if c['bundle']['account'] == 'codex']
        self.assertTrue(gone)
        for c in gone:
            self.assertTrue(c['excluded'])
            self.assertIn(candidate_eval.QUOTA_READING_UNAVAILABLE, c['excluded'][0])
        self.assertTrue(any(candidate_eval.QUOTA_READING_UNAVAILABLE in w for w in d['decision']['warnings']))
        alone = self.fleet.plan(0.6, 0.9, allowed=('claude',))
        self.assertEqual(price_of(d, 'claude'), price_of(alone, 'claude'))
        self.assertEqual(d['choice'], alone['choice'])

    def test_a_five_hour_window_prices_on_its_own_pace_and_moves_only_its_account(self):
        """The 5-hour window prices like a long one, on its own clock: its tail is computed (period 5h reaches the
        need tail), its row is priced, and a fuller 5-hour window costs more — while the other account's scores are
        bit-identical (price independence across accounts)."""
        seen = []
        real = quota_economy.five_axis_pace_cost

        def spy(rec, *args, **kwargs):
            seen.append(rec.get('period_hours'))
            return real(rec, *args, **kwargs)
        with patch.object(quota_economy, 'five_axis_pace_cost', spy):
            relaxed = self.fleet.plan(0.6, 0.9, five_hour_used=0.05)
            squeezed = self.fleet.plan(0.6, 0.9, five_hour_used=0.7)
        self.assertIn(5.0, seen)
        def five_cost(d, bundle_id):
            row = next(c for c in eligible(d) if c['id'] == bundle_id)
            return next(w['cost'] for w in row['economy']['windows'] if w['window'] == 'five_hour')
        self.assertGreater(five_cost(squeezed, 'sonnet55_high'), five_cost(relaxed, 'sonnet55_high'))
        self.assertGreater(five_cost(relaxed, 'sonnet55_high'), 0.0)
        self.assertEqual([(c['id'], c['score']) for c in eligible(relaxed) if c['bundle']['account'] == 'codex'],
                         [(c['id'], c['score']) for c in eligible(squeezed) if c['bundle']['account'] == 'codex'])

    def test_a_window_that_never_resets_is_priced_on_use_alone_and_serialises(self):
        """A starter allowance (no reset) is a window whose clock never runs: the price depends on its use only and the
        plan stays valid JSON (no infinite hours leak into the ranking)."""
        import json

        def starter(acc):
            acc['accounts']['codex']['windows'] = {'usage': {'hours': None}}
        a = self.fleet.plan(0.6, 0.5, ex=0.1, mutate=starter)
        b = self.fleet.plan(0.6, 0.5, ex=0.9, mutate=starter)
        json.dumps(a['ranking'], allow_nan=False)
        json.dumps(ledger_snapshot.decision_snapshot(a), allow_nan=False)
        sol = row(a, 'sol_high')
        self.assertIsNone(sol['economy']['windows'][0]['reset_in_hours'])
        self.assertGreater(sol['components']['opportunity_cost'], 0.0)
        self.assertEqual(sol['components']['opportunity_cost'], row(b, 'sol_high')['components']['opportunity_cost'])

    def test_the_snapshot_carries_what_the_page_reads(self):
        d = self.fleet.plan(0.6, 0.9)
        snap = ledger_snapshot.decision_snapshot(d)
        rows = [r for r in snap['ranking'] if r.get('economy')]
        self.assertTrue(rows)
        top = rows[0]
        self.assertIn('decided_by', top['economy'])
        selected = next(r for r in rows if r['id'] == snap['choice'])
        cap = selected['capacity']
        self.assertIn(f"x P={cap['effective_pressure']:.4f} (relative spend r={cap['spend_ratio']:.4f};",
                      snap['decision']['reason'])
        window = top['economy']['windows'][0]
        for key in ('window', 'quota_source', 'capacity_usd', 'used_usd', 'elapsed_hours', 'reset_in_hours', 'spend_usd', 'cost',
                    'need_start', 'need_end', 'quota_price', 'health_factor', 'spend_ratio', 'effective_pressure',
                    'reference_spend', 'step_sd'):
            self.assertIn(key, window, key)
        blocks = snap['decision']['system']['quota_windows']
        self.assertEqual({b['window'] for b in blocks}, {'seven_day', 'weekly_fable', 'usage', 'five_hour'})
        for key in ('label', 'capacity_usd', 'used_usd', 'elapsed_hours', 'reset_in_hours', 'need_probability',
                    'quota_price'):
            self.assertIn(key, blocks[0], key)
        # the block carries the window's capacity as the plan's accounts declare it (community data by plan), not a copied number
        declared = axis_scores.five_axis_overlay(self.fleet.accounts, read_local_state=False)['accounts']['codex']['capacity_usd']['usage']
        self.assertEqual(next(b for b in blocks if b['window'] == 'usage')['capacity_usd'], declared)
        import json
        json.dumps(snap, allow_nan=False)


class PriceIndependenceTests(unittest.TestCase):
    """Owner decisions of round 14 and of 2026-12-08: a long window's price depends on the account's own long windows and
    on nothing else: not on another account, not on the current task's flags, and not on any 5-hour clock (the 5-hour
    window's own price does follow its clock)."""

    def setUp(self):
        self.fleet = Fleet()

    @staticmethod
    def metered(d):
        rows = {(c['id'], bool(c['bundle'].get('fast')), c['bundle']['account']): (c['components']['opportunity_cost'], c['score'])
                for c in d['ranking'] if not c.get('excluded') and c.get('score') is not None
                and c['bundle']['account'] in ('claude', 'codex')}
        windows = {w['label']: w['quota_price'] for w in d['decision']['system']['quota_windows']}
        return rows, windows

    def test_toggling_local_only_leaves_every_metered_price_bit_identical_and_dot_wins_when_its_fit_ties(self):
        """Dot is eligible only when the work may leave the machine, which says nothing about how scarce Claude's or Codex's
        weeks are. Every metered window's price and every metered candidate's cost
        is the same whether Dot is in the plan or not; and where its capped fit ties the best, its cost of about 0 wins."""
        kw = dict(allowed=('claude', 'codex', 'dot'), axes=(1, 1, 0, 0), hours=0.3)
        shut = self.fleet.plan(0.6, 0.9, local_only=True, **kw)
        open_ = self.fleet.plan(0.6, 0.9, local_only=False, **kw)
        self.assertFalse([c for c in eligible(shut) if c['bundle']['account'] == 'dot'])
        self.assertTrue([c for c in eligible(open_) if c['bundle']['account'] == 'dot'])
        self.assertEqual(self.metered(shut), self.metered(open_))
        dot = next(c for c in eligible(open_) if c['bundle']['account'] == 'dot')
        best_metered = max(c['components']['fit'] for c in eligible(open_) if c['bundle']['account'] != 'dot')
        self.assertAlmostEqual(dot['components']['fit'], best_metered)          # its capped fit ties the best
        self.assertEqual(dot['components']['opportunity_cost'], 0.0)
        self.assertEqual(open_['selected_bundle']['account'], 'dot')
        self.assertNotEqual(shut['selected_bundle']['account'], 'dot')
        # the same on a frontier task: the metered prices still do not move whether Dot may take the work or not
        hard_shut = self.fleet.plan(0.6, 0.9, local_only=True, allowed=('claude', 'codex', 'dot'), axes=FRONTIER, hours=6.0)
        hard_open = self.fleet.plan(0.6, 0.9, local_only=False, allowed=('claude', 'codex', 'dot'), axes=FRONTIER, hours=6.0)
        self.assertEqual(self.metered(hard_shut), self.metered(hard_open))

    def test_varying_only_a_substitutes_5h_usage_leaves_every_other_windows_price_identical(self):
        """Claude's week is 90% free while Codex's is on its line. Whether Claude's 5-hour
        window is empty, nearly full (the work would wait for it) or even closes Claude out for the task never changes what
        a dollar of Codex's week costs, nor Claude's own long-window prices; Claude's own 5-hour price does move."""
        runs = [self.fleet.plan(0.1, 0.5, five_hour_used=u, axes=FRONTIER, hours=2.0) for u in (0.0, 0.5, 0.9, 0.95, 0.995)]
        waits = [[c.get('available_in_hours') for c in eligible(d) if c['bundle']['account'] == 'claude'] for d in runs]
        self.assertTrue(any(any(w for w in ws) for ws in waits) or any(not ws for ws in waits), waits)   # 5h really did bite
        base = self.metered_prices(runs[0])
        for d in runs[1:]:
            self.assertEqual(self.metered_prices(d), base)
        five_prices = {(w['quota_price'], w['need_probability']) for d in runs
                       for w in d['decision']['system']['quota_windows'] if w['label'] == 'claude/five_hour'}
        self.assertGreater(len(five_prices), 1)   # the 5-hour price itself follows its own usage

    @staticmethod
    def metered_prices(d):
        out = {}
        for w in d['decision']['system']['quota_windows']:
            if w['window'] != 'five_hour':   # the 5-hour price follows its own clock by design; every long price must not move
                out[w['label']] = (w['quota_price'], w['need_probability'])
        codex = {c['id']: c['components']['opportunity_cost'] for c in eligible(d)
                 if c['bundle']['account'] == 'codex' and not c['bundle'].get('fast')}
        return out, codex


class FastVariantIdentityTests(unittest.TestCase):
    """Owner decision of round 14: a fast-mode variant is its own candidate with its own id (`<bundle id>+fast`), so a bundle
    id names exactly one variant. The launch identity (`selected_bundle.bundle_id`) stays the bundle's own id and the `fast`
    flag says how to launch it."""

    def setUp(self):
        self.fleet = Fleet()

    def plan(self, **task):
        # The variants have the same launch bundle but different spend and duration.
        return self.fleet.plan(0.5, 0.3, allowed=('codex',), ex=1 - 2 / WEEK, **task)

    def test_the_variants_have_distinct_ids_and_the_fast_one_launches_as_its_base_bundle(self):
        d = self.plan()
        by_id = {c['id']: c for c in eligible(d)}
        self.assertEqual(len(by_id), len(eligible(d)))
        pairs = [(c, by_id[c['base_id']]) for c in eligible(d)
                 if c['bundle'].get('fast') and c.get('base_id') in by_id]
        self.assertTrue(pairs)
        for f, b in pairs:
            self.assertEqual(f['id'], b['id'] + '+fast')
        fast = self.plan(pinned_bundle='sol_high+fast')
        self.assertEqual(fast['selected_bundle']['bundle_id'], 'sol_high')
        self.assertTrue(fast['selected_bundle']['fast'])

    def test_a_pinned_bundle_gets_exactly_that_variant(self):
        base = self.plan(pinned_bundle='sol_high')
        self.assertEqual(base['choice'], 'sol_high')
        self.assertFalse(base['selected_bundle'].get('fast'))
        base_row = next(c for c in base['ranking'] if c['id'] == 'sol_high')
        usd_per_hour = base_row['five_axis_price']['usd_per_hour']
        self.assertAlmostEqual(base['selected_bundle']['expected_usd'], base_row['duration_hours'] * usd_per_hour, places=1)   # hours x cited usd per hour
        price_mult = CITED_FAST['price_multiplier']
        fast = self.plan(pinned_bundle='sol_high+fast')
        self.assertEqual(fast['choice'], 'sol_high+fast')
        self.assertTrue(fast['selected_bundle']['fast'])
        self.assertEqual(fast['selected_bundle']['bundle_id'], 'sol_high')
        self.assertAlmostEqual(fast['selected_bundle']['expected_usd'], base['selected_bundle']['expected_usd'] * price_mult, places=1)
        forced = self.plan(pinned_bundle='sol_high', force_fast=True)       # --fast on a named bundle: that bundle, fast
        self.assertTrue(forced['selected_bundle']['fast'])
        self.assertEqual(forced['selected_bundle']['bundle_id'], 'sol_high')
        self.assertEqual(forced['choice'], 'sol_high+fast')

    def test_alternatives_keep_the_base_variant_and_the_table_shows_which_row_is_fast(self):
        import demo_plan

        d = self.plan(pinned_bundle='sol_high+fast')
        winner = d['choice']
        base_id = d['selected_bundle']['bundle_id']
        # A named fast route retains its distinct id and the table still identifies its base.
        ranked = [c['id'] for c in eligible(d) if c['id'] != winner]
        self.assertEqual(d['decision']['alternatives'], ranked[:3])
        self.assertEqual(len(set(ranked)), len(ranked))
        self.assertIn(base_id, ranked)
        table = demo_plan.format_table(d)
        rows = {line.split()[1]: line for line in table.splitlines() if line.split()[:1] and line.split()[0].isdigit()}
        self.assertIn(winner, rows)
        self.assertIn(base_id, rows)
        self.assertTrue(rows[winner].rstrip().endswith('winner'))
        self.assertTrue(rows[base_id].rstrip().endswith('eligible'))


class ReadFailureAndHoldTests(unittest.TestCase):
    """Owner decision of round 13b: a failed usage read (even a 429 from the usage endpoint) is a read failure, so the latest
    successful reading of the CURRENT reset period prices the account, labelled with its read time; with none the account
    goes to mode B. A provider hold (`provider_retry`, `model_latch`) is a quota/launch failure signal and always wins over a
    reading, stale or not."""

    def setUp(self):
        self.fleet = Fleet()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        env = {'ROUTER_PROVIDER_RETRY': os.path.join(self.dir.name, 'provider-retry.json'),
               'ROUTER_MODEL_LATCH': os.path.join(self.dir.name, 'model-unavailable.json')}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def dated(usage):
        """Real readings carry the reset instant of each window, which is how a reading is placed in its reset period."""
        for w in usage['accounts']['claude']['windows']:
            w['resets_at'] = (NOW + timedelta(seconds=w['seconds_until_reset'])).isoformat()

    @classmethod
    def failing(cls, read_at):
        def hook(usage):
            cls.dated(usage)
            usage['accounts']['claude'].update(status='stale', available=False, stale=True, fetched_at=read_at.isoformat(),
                                               error_status=429, error_code='rate_limit_error')
        return hook

    @staticmethod
    def bundle(name, model):
        return {'account': name, 'provider': name, 'model': model, 'launch_model': model}

    def test_a_429_from_the_usage_endpoint_prices_the_latest_reading_of_this_period_and_says_when_it_was_read(self):
        fresh = self.fleet.plan(0.6, 0.5, axes=FRONTIER, hours=6.0, usage_hook=self.dated)
        read_at = NOW - timedelta(hours=3)
        failed = self.fleet.plan(0.6, 0.5, axes=FRONTIER, hours=6.0, usage_hook=self.failing(read_at))
        claude = [c for c in eligible(failed) if c['bundle']['account'] == 'claude']
        self.assertTrue(claude)
        for c in claude:
            self.assertEqual(c['components']['reading_at'], read_at.isoformat())
            self.assertTrue(any('priced from the reading taken at ' + read_at.isoformat() in n for n in c['notes']))
        self.assertTrue(any(read_at.isoformat() in w and 'last good usage reading' in w
                            for w in failed['decision']['warnings']))
        # the same reading prices the same long windows the same: every long window's price and need is bit-identical
        # fresh vs stale, and Codex's scores do not move. (Claude's 5-hour price may move: a reading 3h old can be from
        # the previous 5-hour period, which has since renewed — its own clock, priced like any other window now.)
        def long_prices(d):
            return {w['label']: (w['quota_price'], w['need_probability'])
                    for w in d['decision']['system']['quota_windows'] if w['window'] != 'five_hour'}
        self.assertEqual(long_prices(fresh), long_prices(failed))
        codex_scores = lambda d: [(c['id'], c['score']) for c in eligible(d)
                                  if c['bundle']['account'] == 'codex' and not c['bundle'].get('fast')]
        self.assertEqual(codex_scores(fresh), codex_scores(failed))
        self.assertNotIn('reading_at', fresh['ranking'][0]['components'])
        snap = ledger_snapshot.decision_snapshot(failed)
        top_claude = next(r for r in snap['ranking'] if r.get('id') and 'reading_at' in (r.get('components') or {}))
        self.assertEqual(top_claude['components']['reading_at'], read_at.isoformat())

    def test_a_failed_read_with_no_reading_in_the_current_period_is_mode_b(self):
        """The only reading is from before this period's start (the week reset since): it describes another cycle, so the
        account leaves automatic routing with a surfaced data error and is no substitute for the others."""
        old = NOW - timedelta(hours=200)
        d = self.fleet.plan(0.6, 0.5, usage_hook=self.failing(old))
        gone = [c for c in d['ranking'] if c['bundle']['account'] == 'claude']
        self.assertTrue(gone)
        for c in gone:
            self.assertTrue(c['excluded'])
            self.assertIn(candidate_eval.QUOTA_READING_UNAVAILABLE, c['excluded'][0])
        self.assertTrue(any(candidate_eval.QUOTA_READING_UNAVAILABLE in w for w in d['decision']['warnings']))
        self.assertEqual(d['selected_bundle']['account'], 'codex')

    def test_a_provider_hold_on_a_model_wins_over_a_stale_reading_and_another_model_is_chosen_in_the_same_roll(self):
        hook = self.failing(NOW - timedelta(hours=3))
        free = self.fleet.plan(0.3, 0.9, axes=FRONTIER, hours=6.0, allowed=('claude',), usage_hook=hook)
        model = free['selected_bundle']['model']
        self.assertEqual(free['selected_bundle']['account'], 'claude')
        entry = provider_retry.record(
            self.bundle('claude', model),
            {'failure_code': 'provider_turn_failed', 'at': NOW.isoformat(), 'provider_message': 'model temporarily unavailable for this login'},
            dispatch_id='d-1', at=NOW, classify=lambda *a: ('model', {}), accounts=self.fleet.accounts)
        self.assertIsNotNone(entry)
        again = self.fleet.plan(0.3, 0.9, axes=FRONTIER, hours=6.0, allowed=('claude',), usage_hook=hook)
        held = [c for c in again['ranking'] if c['bundle']['model'] == model and c['bundle']['account'] == 'claude']
        self.assertTrue(held)
        for c in held:
            self.assertTrue(any(provider_retry.EXCLUSION_PREFIX in r for r in c['excluded']), c['excluded'])
        self.assertEqual([c for c in eligible(again) if c['bundle']['model'] == model], [])       # no fast twin either
        self.assertNotEqual(again['selected_bundle']['model'], model)
        self.assertEqual(again['selected_bundle']['account'], 'claude')
        self.assertTrue(any(w.startswith('claude/') for w in again['decision']['warnings']))

    def test_a_provider_hold_on_a_quota_pool_keeps_that_pool_out_even_though_its_stale_reading_shows_quota(self):
        """Claude's Fable windows form their own quota pool next to the seven-day one. A hold the classifier scoped to the
        account holds the pool of the failed model only; the stale reading, which still shows quota, does not undo it."""
        hook = self.failing(NOW - timedelta(hours=3))
        base = self.fleet.plan(0.3, 0.9, axes=FRONTIER, hours=6.0, allowed=('claude',), usage_hook=hook)
        fable = [c for c in eligible(base) if 'fable' in c['bundle']['model']]
        self.assertTrue(fable)
        pool = {'id': 'weekly_fable', 'models': sorted({c['bundle']['model'] for c in fable})}
        with patch.object(provider_retry, 'resolve_pool', return_value=pool):      # the pools come from structure (pool_of)
            entry = provider_retry.record(
                self.bundle('claude', fable[0]['bundle']['model']),
                {'failure_code': 'provider_turn_failed', 'at': NOW.isoformat(), 'provider_message': 'this plan may not use these models right now'},
                dispatch_id='d-2', at=NOW, classify=lambda *a: ('account', {}), accounts=self.fleet.accounts)
        self.assertIsNotNone(entry)
        self.assertEqual(entry['pool']['id'], 'weekly_fable')
        after = self.fleet.plan(0.3, 0.9, axes=FRONTIER, hours=6.0, allowed=('claude',), usage_hook=hook)
        held = [c for c in after['ranking'] if c['bundle']['account'] == 'claude' and any(provider_retry.EXCLUSION_PREFIX in r for r in c['excluded'])]
        self.assertTrue(held)
        self.assertTrue(all('fable' in c['bundle']['model'] for c in held))
        self.assertEqual([c for c in eligible(after) if 'fable' in c['bundle']['model']], [])
        self.assertTrue([c for c in eligible(after) if c['bundle']['account'] == 'claude'])      # the other pool still routes

    def test_an_invalid_model_latch_excludes_the_model_and_another_model_is_chosen_in_the_same_roll(self):
        free = self.fleet.plan(0.3, 0.9, axes=FRONTIER, hours=6.0, allowed=('claude',))
        model = free['selected_bundle']['model']
        self.assertIsNotNone(model_latch.record(self.bundle('claude', model), 'INVALID_MODEL', at=NOW))
        latched = self.fleet.plan(0.3, 0.9, axes=FRONTIER, hours=6.0, allowed=('claude',))
        self.assertNotEqual(latched['selected_bundle']['model'], model)
        self.assertEqual([c for c in eligible(latched) if c['bundle']['model'] == model], [])
        rows = [c for c in latched['ranking'] if c['bundle']['model'] == model and c['bundle']['account'] == 'claude']
        self.assertTrue(rows)
        for c in rows:
            self.assertTrue(any('model launch failed' in r for r in c['excluded']), c['excluded'])


class DurationKeyTests(unittest.TestCase):
    """One basis for the time a task takes (owner, 2026-11-10: Artificial Analysis Time/Task at the same effort): the hours
    that price the spend and the window are the hours the "faster" tie-break compares, per candidate effort."""

    @classmethod
    def setUpClass(cls):
        cls.fleet = Fleet()
        cls.data = axis_scores.load_five_axis()

    def record(self, model):
        return self.data['models'][model]['duration_multiplier']

    def info(self, model):
        dur = self.record(model)
        return {'five_axis': {'effort_readings': dict(self.data['effort_readings']),
                              'duration': {k: copy.deepcopy(dur[k]) for k in ('status', 'by_effort', 'basis_by_effort')}}}

    def minutes(self, model, effort):
        return self.record(model)['minutes_by_effort'][effort]

    def test_the_hours_follow_the_aa_time_at_the_candidates_effort(self):
        """A 0.3 h creative task with Dot available: Opus 5.5 is faster than Fable 5.1 at High on Artificial Analysis, and the
        hours that priced the spend are the hours the faster key compares."""
        d = self.fleet.plan(0.05, 0.5, ec=0.9, axes=CREATIVE, hours=0.3, allowed=('claude', 'codex', 'dot'))
        opus, fable = row(d, 'opus55_high'), row(d, 'fable51_high')
        for c in (opus, fable):
            self.assertEqual(c['components']['duration_source'], 'aa')
        self.assertLess(self.minutes('claude-opus-5-5', 'high'), self.minutes('claude-fable-5-1', 'high'))
        self.assertAlmostEqual(fable['duration_hours'] / opus['duration_hours'],
                               self.minutes('claude-fable-5-1', 'high') / self.minutes('claude-opus-5-5', 'high'), places=2)
        self.assertGreater(fable['expected_hours'], opus['expected_hours'])
        tied_opus, tied_fable = dict(opus), dict(fable)
        tied_fable['score'] = tied_opus['score']
        self.assertLess(candidate_ranking.five_axis_order(tied_opus), candidate_ranking.five_axis_order(tied_fable))
        self.assertEqual(candidate_ranking.five_axis_deciding_key(tied_opus, tied_fable), 'completion_hours')
        self.assertIn('time at high', ' '.join(opus['notes']))

    def test_the_spend_is_usd_per_hour_times_those_hours(self):
        d = self.fleet.plan(0.05, 0.5, ec=0.9, axes=CREATIVE, hours=6.0, allowed=('claude', 'codex'))
        for bundle_id, model in (('opus55_high', 'claude-opus-5-5'), ('sol_high', 'gpt-6.1-sol')):
            c = row(d, bundle_id)
            usd = self.data['models'][model]['usd_per_hour']['value']
            self.assertAlmostEqual(c['expected_usd'], c['duration_hours'] * usd, delta=0.01 + 0.005 * usd, msg=bundle_id)

    def test_every_effort_pair_follows_the_aa_time_at_that_effort_including_max(self):
        opus, fable = self.info('claude-opus-5-5'), self.info('claude-fable-5-1')
        seen = set()
        for effort in ('low', 'medium', 'high', 'xhigh', 'max'):
            m_opus, basis = quota_economy.duration_at(opus, effort)
            m_fable, _ = quota_economy.duration_at(fable, effort)
            self.assertEqual(basis['method'], 'aa', effort)
            aa_o, aa_f = self.minutes('claude-opus-5-5', effort), self.minutes('claude-fable-5-1', effort)
            self.assertEqual(m_opus < m_fable, aa_o < aa_f, effort)
            seen.add(aa_o < aa_f)
        self.assertEqual(seen, {True, False})        # Opus is faster at the lower efforts and slower at max (public data)

    def test_an_effort_with_no_time_has_none_and_no_other_efforts_time_stands_in(self):
        opus = self.info('claude-opus-5-5')
        del opus['five_axis']['duration']['by_effort']['xhigh']
        self.assertEqual(quota_economy.duration_at(opus, 'xhigh'), (None, None))
        self.assertEqual(quota_economy.duration_at(opus, 'high')[1]['method'], 'aa')
        self.assertEqual(quota_economy.duration_at(opus, None), quota_economy.duration_at(opus, 'high'))    # no effort: the single configuration
        self.assertEqual(quota_economy.duration_at({}, 'high'), (None, None))

    def test_an_effort_off_the_scale_reads_the_effort_the_data_declares(self):
        """Rule (axis_scores.reading_effort, accounts.json `effort_readings`): a launch at `default`, and a bundle that names
        no effort, read the stored values at the declared effort, for the time and for the scores alike."""
        opus = self.info('claude-opus-5-5')
        reads = self.data['effort_readings']['default']
        self.assertEqual(quota_economy.duration_at(opus, 'default'), quota_economy.duration_at(opus, reads))
        opus['five_axis']['effort_readings'] = {'default': 'medium'}
        self.assertEqual(quota_economy.duration_at(opus, 'default'), quota_economy.duration_at(opus, 'medium'))
        self.assertEqual(quota_economy.duration_at(opus, None), quota_economy.duration_at(opus, 'medium'))
        state = {'effort_readings': {'default': 'xhigh'},
                 'categories': copy.deepcopy(self.data['models']['claude-opus-5-5']['axes'])}
        self.assertEqual(axis_scores.five_axis_values(state, 'default'), axis_scores.five_axis_values(state, 'xhigh'))
        self.assertNotEqual(axis_scores.five_axis_values(state, 'default'), axis_scores.five_axis_values(state, 'low'))

    def test_a_fast_variant_shortens_the_candidates_hours_and_keeps_the_source(self):
        d = self.fleet.plan(0.5, 0.6, ex=1 - 2 / WEEK)
        base, fast = row(d, 'sol_high'), row(d, 'sol_high', fast=True)
        self.assertEqual(fast['components']['duration_source'], base['components']['duration_source'])
        self.assertLess(fast['duration_hours'], base['duration_hours'])

    def test_the_snapshot_row_names_the_duration_source(self):
        d = self.fleet.plan(0.05, 0.5, ec=0.9, axes=CREATIVE, hours=0.3, allowed=('claude', 'codex', 'dot'))
        snap = ledger_snapshot.decision_snapshot(d)
        top = next(r for r in snap['ranking'] if r.get('components'))
        self.assertIn('duration_source', top['components'])


def window_reports(decision):
    return {b['label']: b for b in decision['decision']['system']['quota_windows']}


class WeeklyWindowTests(unittest.TestCase):
    """Round 15 (owner: "every account should have a weekly quota"): a quota account whose weekly (long reset-period) window
    is missing or unread is a surfaced mode-B data error. It is not routable on the five-axis path. Round 16 (review R1): the error does not depend on the account's
    other exclusions, so a candidate held back only by its 5-hour window gets it too and never enters the economy."""

    @classmethod
    def setUpClass(cls):
        cls.fleet = Fleet()

    def plan(self, *args, hours=2.0, **kwargs):
        # Keep an explicitly expensive synthetic candidate to exercise simultaneous short-window and weekly exclusions
        # independently of public price changes (Fable 5.2's usd is a series conversion from Fable 5.1).
        data = copy.deepcopy(axis_scores.load_five_axis())
        data['models']['claude-fable-5-2']['usd_per_hour']['value'] = 100.0
        with patch.object(axis_scores, 'load_five_axis', return_value=data):
            return self.fleet.plan(*args, hours=hours, expected_hours=hours, **kwargs)

    def only_five_hour(self, acc):
        acc['accounts']['claude']['windows'] = {'five_hour': acc['accounts']['claude']['windows']['five_hour']}

    def claude_rows(self, d):
        return [c for c in d['ranking'] if c['bundle']['account'] == 'claude']

    def codex_price(self, d):
        return price_of(d, 'codex')

    def has_error(self, row, code):
        return any(code in r for r in row['excluded'])

    def held_by_five_hour(self, row):
        return any(r.startswith('five_hour ') for r in row['excluded'])

    def assert_every_row_has_one_of(self, d, codes):
        rows = self.claude_rows(d)
        self.assertTrue(rows)
        for c in rows:
            self.assertTrue(any(self.has_error(c, code) for code in codes), (c['id'], c['excluded']))
        return rows

    def test_a_weekly_window_that_is_not_read_while_the_5h_window_is_leaves_routing_and_is_no_outside_point(self):
        for hours in (2.0, 6.0):
            alone = self.plan(0.5, 0.5, allowed=('codex',), hours=hours)
            d = self.plan(0.5, 0.5, allowed=('claude', 'codex'), claude_long=False, hours=hours)    # only five_hour is read
            rows = self.assert_every_row_has_one_of(d, (candidate_eval.QUOTA_LONG_UNREAD, candidate_eval.QUOTA_READING_UNAVAILABLE))
            self.assertTrue(any(self.has_error(c, candidate_eval.QUOTA_LONG_UNREAD) for c in rows), hours)
            self.assertTrue(any(candidate_eval.QUOTA_LONG_UNREAD in w and 'claude' in w for w in d['decision']['warnings']))
            self.assertNotEqual(d['selected_bundle']['account'], 'claude')
            # claude is not Codex price source: Codex weekly price is the one it has with claude absent
            self.assertAlmostEqual(self.codex_price(d), self.codex_price(alone), places=12, msg=hours)

    def test_a_candidate_held_back_only_by_its_5h_window_still_gets_the_weekly_error_and_is_no_outside_point(self):
        """Review R1: with a 2 h (and a 6 h) task some Claude candidates cannot start on the 5-hour window alone. They used to
        skip the weekly data error (it required no other exclusion), entered the economy as `waiting` with no long window
        state, and became a slack-1.0 free outside point that cut Codex price by 10.6 %."""
        for hours in (2.0, 6.0):
            alone = self.plan(0.5, 0.5, allowed=('codex',), hours=hours)
            d = self.plan(0.5, 0.5, allowed=('claude', 'codex'), claude_long=False, hours=hours)
            held = [c for c in self.claude_rows(d) if self.held_by_five_hour(c)]
            self.assertTrue(held, hours)
            for c in held:
                self.assertTrue(any(self.has_error(c, code) for code in candidate_eval.QUOTA_DATA_ERRORS), (c['id'], c['excluded']))
            self.assertAlmostEqual(self.codex_price(d), self.codex_price(alone), places=12, msg=hours)
            # nothing of Claude is priced, and every window sees the same outside option as with Claude absent
            windows, windows_alone = d['decision']['system']['quota_windows'], alone['decision']['system']['quota_windows']
            self.assertFalse([w for w in windows if w['quota_source'] == 'claude'])
            self.assertEqual(windows, windows_alone)

    def test_an_account_with_no_weekly_window_declared_is_a_data_error_and_no_outside_point(self):
        for hours in (2.0, 6.0):
            alone = self.plan(0.5, 0.5, allowed=('codex',), hours=hours)
            d = self.plan(0.5, 0.5, allowed=('claude', 'codex'), mutate=self.only_five_hour, claude_long=False, hours=hours)
            self.assert_every_row_has_one_of(d, (candidate_eval.QUOTA_NO_LONG_WINDOW,))
            self.assertTrue([c for c in self.claude_rows(d) if self.held_by_five_hour(c)], hours)       # incl. the 5h-held ones
            warning = next(w for w in d['decision']['warnings'] if candidate_eval.QUOTA_NO_LONG_WINDOW in w)
            self.assertIn('claude', warning)
            self.assertAlmostEqual(self.codex_price(d), self.codex_price(alone), places=12, msg=hours)
        # naming the model dispatches it with the error surfaced, as for an unknown capacity
        named = self.plan(0.5, 0.5, allowed=('claude',), mutate=self.only_five_hour, claude_long=False, pinned_bundle='opus55_high')
        self.assertEqual(named['selected_bundle']['bundle_id'], 'opus55_high')
        self.assertTrue(any(candidate_eval.QUOTA_NO_LONG_WINDOW in n for n in next(c for c in named['ranking'] if c['id'] == 'opus55_high')['notes']))

    def test_a_bundle_that_draws_no_window_at_all_is_the_same_data_error(self):
        """The shape of a metered API account with no budget window (its auto bundles carry an explicit empty `draws`)."""
        def no_draws(acc):
            for b in acc['accounts']['claude']['bundles'].values():
                b['draws'] = []
        for hours in (2.0, 6.0):
            alone = self.plan(0.5, 0.5, allowed=('codex',), hours=hours)
            d = self.plan(0.5, 0.5, allowed=('claude', 'codex'), mutate=no_draws, hours=hours)
            self.assert_every_row_has_one_of(d, (candidate_eval.QUOTA_NO_LONG_WINDOW,))
            self.assertNotEqual(d['selected_bundle']['account'], 'claude')
            self.assertAlmostEqual(self.codex_price(d), self.codex_price(alone), places=12, msg=hours)

    def test_an_account_with_no_reading_at_all_is_the_reading_unavailable_error_incl_the_5h_held_candidates(self):
        def nothing_read(usage):
            usage['accounts']['claude']['windows'] = []
        for hours in (2.0, 6.0):
            alone = self.plan(0.5, 0.5, allowed=('codex',), hours=hours)
            d = self.plan(0.5, 0.5, allowed=('claude', 'codex'), usage_hook=nothing_read, hours=hours)
            self.assert_every_row_has_one_of(d, (candidate_eval.QUOTA_READING_UNAVAILABLE,))
            self.assertAlmostEqual(self.codex_price(d), self.codex_price(alone), places=12, msg=hours)
        # a candidate of an account that is read, held by the 5-hour clock, with no weekly state of its own
        d = self.plan(0.5, 0.5, allowed=('claude', 'codex'), claude_long=False)
        fable = next(c for c in d['ranking'] if c['id'] == 'fable52_high')
        self.assertTrue(self.held_by_five_hour(fable) and self.has_error(fable, candidate_eval.QUOTA_READING_UNAVAILABLE), fable['excluded'])

    def test_a_window_with_no_capacity_on_the_plan_is_its_own_error_and_not_an_unread_quota(self):
        """A window that is read but has no capacity on the account's plan is `capacity_unknown`; the reading exists, so the
        candidate is not also reported as an account whose quota cannot be read."""
        real = quota_economy.capacity_usd
        with patch.object(quota_economy, 'capacity_usd', lambda spec, wid: None if wid != 'usage' else real(spec, wid)):
            d = self.plan(0.5, 0.5, allowed=('claude', 'codex'))
        for c in self.assert_every_row_has_one_of(d, ('capacity_unknown',)):
            self.assertFalse(any(self.has_error(c, code) for code in candidate_eval.QUOTA_DATA_ERRORS), c['excluded'])
        self.assertFalse(any('claude' in w for w in d['decision'].get('warnings', [])))

    def test_the_economy_never_builds_an_entry_for_a_candidate_with_no_long_window_state(self):
        """Defence in depth: even if some path lets a stateless candidate through, the economy skips it."""
        overlaid = axis_scores.five_axis_overlay(copy.deepcopy(self.fleet.accounts))
        stateless = {'bundle': {'account': 'claude', 'id': 'x'}, 'components': {'fit': 0.9}, 'expected_usd': 5.0,
                     '_five_window_states': {},
                     '_five_values': {'creativity': 0.0, 'coding': 0.0,
                                      'aesthetics': {'design': 0.0, 'image_recognition': 0.0},
                                      'tool_operation': {'responsiveness': 0.0, 'image_recognition': 0.0}}}
        econ = quota_economy.FiveAxisEconomy([stateless], overlaid, {}, {'hours': 2.0, 'five_axis_continuity': 0.0})
        self.assertEqual(econ.entries, [])

    def test_a_weekly_window_that_is_read_keeps_the_account_in_routing(self):
        d = self.plan(0.5, 0.5, allowed=('claude', 'codex'))
        self.assertTrue([c for c in eligible(d) if c['bundle']['account'] == 'claude'])
        self.assertFalse([w for w in d['decision'].get('warnings') or [] if 'weekly quota' in w or 'no weekly' in w])

    def test_a_free_pools_auto_bundles_draw_the_allowance_that_the_overlay_declares(self):
        acc = copy.deepcopy(self.fleet.accounts)
        acc['accounts']['pool'] = {'plan': 'free', 'billing': 'subscription', 'free_allowance': True, 'verified': True,
                                   'bundles': {'auto:pool:opencode:x': {'provider': 'opencode', 'harness': 'opencode',
                                                                         'model': 'glm-5.3-flash-free', 'draws': [], 'auto': True},
                                               'named': {'provider': 'opencode', 'harness': 'opencode', 'model': 'glm-5.3-flash-free',
                                                         'draws': ['elsewhere']}}}
        # The free plan as declared, with no capacity measurement shipped beside it: no C (the shipped one is read in
        # test_free_pool_unpublished.py).
        acc['plan_templates'] = {'opencode': {'free': {k: v for k, v in
                                                       provider_inventory.shipped_plan_templates()['opencode']['free'].items()
                                                       if k != 'capacity_measured'}}}
        out = axis_scores.five_axis_overlay(acc)['accounts']['pool']
        self.assertEqual(list(out['windows']), ['allowance'])
        self.assertEqual(out['bundles']['auto:pool:opencode:x']['draws'], ['allowance'])
        self.assertEqual(out['bundles']['named']['draws'], ['elsewhere'])       # an explicit non-empty draw is left alone
        self.assertTrue(out['capacity_unknown'])                                 # and the unsourced capacity stays mode B


class SnapshotQuotaLineTests(unittest.TestCase):
    """Round 16 (review J1): the README quota page reads `snapshot.quota_line.windows` and `ranking[*].quota_line`; the allocator is
    their single writer and the existing `system.quota_windows` / `ranking[*].economy` stay."""

    @classmethod
    def setUpClass(cls):
        cls.fleet = Fleet()
        cls.d = cls.fleet.plan(0.5, 0.5, hours=2.0, expected_hours=2.0)
        cls.snap = ledger_snapshot.decision_snapshot(cls.d)

    def test_every_priced_window_is_written_once_keyed_by_its_label_with_the_fields_the_page_draws(self):
        windows = self.snap['quota_line']['windows']
        reports = {w['label']: w for w in self.d['decision']['system']['quota_windows']}
        self.assertEqual(set(windows), set(reports))
        self.assertGreaterEqual(len(windows), 3)
        for label, w in windows.items():
            r = reports[label]
            self.assertEqual(w['label'], label)
            for src, dst in (('capacity_usd', 'capacity_usd'), ('used_usd', 'used_usd'), ('elapsed_hours', 'elapsed_hours'),
                             ('reset_in_hours', 'reset_in_hours')):
                self.assertEqual(w[dst], r[src], (label, dst))
            self.assertEqual(w['account'], r['quota_source'])
            self.assertEqual(w['window_id'], r['window'])
            self.assertEqual(label, f"{w['account']}/{w['window_id']}")
            self.assertGreater(w['capacity_usd'], 0)
            self.assertAlmostEqual(w['elapsed_hours'] + w['reset_in_hours'], r['period_hours'], places=1)
        # the old readers keep their fields
        self.assertTrue(self.snap['decision']['system']['quota_windows'])
        self.assertTrue(all('economy' in c for c in self.snap['ranking'] if not c['excluded']))

    def test_the_chosen_candidates_row_names_its_binding_window_its_hours_and_its_spend_of_it(self):
        windows = self.snap['quota_line']['windows']
        rows = [c for c in self.snap['ranking'] if c['id'] == self.snap['choice']]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        line = row['quota_line']
        self.assertIn(line['window'], windows)
        priced = {f"{w['quota_source']}/{w['window']}": w for w in row['economy']['windows']}
        self.assertEqual(line['window'], f"{priced[line['window']]['quota_source']}/{row['economy']['binding_window']}")
        self.assertEqual(line['spend_usd'], priced[line['window']]['spend_usd'])
        self.assertEqual(line['hours'], row['expected_hours'])
        self.assertGreater(line['spend_usd'], 0)

    def test_every_eligible_row_that_prices_a_window_has_a_line_and_a_blocked_row_has_none(self):
        for c in self.snap['ranking']:
            if c['excluded']:
                self.assertNotIn('quota_line', c)
            elif c['economy']['binding_window']:
                self.assertIn(c['quota_line']['window'], self.snap['quota_line']['windows'])

    def test_the_block_is_plain_json_and_absent_when_nothing_was_priced(self):
        import json
        json.dumps(self.snap)
        self.assertIsNone(ledger_snapshot.snapshot_quota_line([]))
        self.assertIsNone(ledger_snapshot.candidate_quota_line({'economy': {'binding_window': None, 'windows': []}}))
        self.assertIsNone(ledger_snapshot.candidate_quota_line({}))

    def test_a_fresh_plan_or_a_snapshot_without_the_block_gets_the_same_block_derived(self):
        fresh = ledger_snapshot.with_quota_line(self.d)
        self.assertEqual(fresh['quota_line'], self.snap['quota_line'])
        chosen = next(c for c in fresh['ranking'] if c['id'] == self.d['choice'])
        snapped = next(c for c in self.snap['ranking'] if c['id'] == self.snap['choice'])
        self.assertEqual(chosen['quota_line'], snapped['quota_line'])
        bare = {**self.snap, 'ranking': [{k: v for k, v in c.items() if k != 'quota_line'} for c in self.snap['ranking']]}
        bare.pop('quota_line')
        derived = ledger_snapshot.with_quota_line(bare)
        self.assertEqual(derived['quota_line'], self.snap['quota_line'])
        self.assertEqual(next(c for c in derived['ranking'] if c['id'] == self.snap['choice'])['quota_line'],
                         snapped['quota_line'])
        self.assertIs(ledger_snapshot.with_quota_line(self.snap), self.snap)
        legacy = {'ranking': [], 'choice': None}
        self.assertIs(ledger_snapshot.with_quota_line(legacy), legacy)


class DurationUnknownTests(unittest.TestCase):
    """A bundle of a model the data has no time for at all (GPT-OSS 120B: no Artificial Analysis or arena listing and no
    same-series sibling) is out of automatic routing, and nothing stands in; a named dispatch still runs, on the task's own
    hours, with the data error on the row. A model whose efforts are only partly listed has the rest from a cited ratio."""

    @classmethod
    def setUpClass(cls):
        cls.fleet = Fleet()

    @staticmethod
    def grok_bundles(acc):
        cx = acc['accounts']['codex']['bundles']
        cx['oss_high'] = {**cx['sol_high'], 'model': 'gpt-oss-120b', 'effort': 'high'}
        cx['flash_low'] = {**cx['sol_high'], 'model': 'gemini-3.8-flash-high', 'effort': 'low'}
        cx['grok_max'] = {**cx['sol_high'], 'model': 'grok-4.7', 'effort': 'max'}

    @staticmethod
    def without_time(model):
        """The shipped data with `model` carrying no Time/Task at any effort (the shape of a model no board lists): GPT-OSS 120B
        has an Artificial Analysis time in the shipped data now, so the precondition of these tests is set here."""
        five = copy.deepcopy(axis_scores.load_five_axis())
        five['models'][model]['duration_multiplier'] = {
            'status': 'missing', 'anchor_minutes': five['models'][model]['duration_multiplier']['anchor_minutes'], 'by_effort': {},
            'minutes_by_effort': {}, 'basis_by_effort': {}, 'efforts_without_time': ['low', 'medium', 'high', 'xhigh', 'max']}
        return patch.object(axis_scores, 'load_five_axis', return_value=five)

    def test_automatic_routing_leaves_the_effort_with_no_time_and_keeps_the_effort_that_has_one(self):
        with self.without_time('gpt-oss-120b'):
            d = self.fleet.plan(0.5, 0.5, mutate=self.grok_bundles)
        ranking = {c['id']: c for c in d['ranking']}
        self.assertIn('no Time/Task for gpt-oss-120b at high', ' '.join(ranking['oss_high']['excluded']))
        self.assertIsNone(ranking['oss_high']['score'])
        self.assertNotIn('oss_high', [c['id'] for c in eligible(d)])
        # Gemini 3.8 Flash lists High/Medium on Artificial Analysis and no Low. Rule (five_axis.durations): an effort without a
        # Time/Task of its own routes on a cited effort ratio, a same-series sibling's when one measured both efforts, else the
        # fleet's. Which of the two applies depends on the shipped data, so the test accepts either estimate.
        self.assertIsNotNone(ranking['flash_low']['score'])
        self.assertIn(ranking['flash_low']['components']['duration_source'], ('series_effort', 'fleet_effort_ratio'))
        # Grok 4.7 also gets its Max duration from fleet_effort_ratio. Rule (R2-F5): Mode B excludes Max exactly when a demanded
        # value is missing at Max; since every facet is filled at every effort (owner 2026-11-18), that follows the data.
        self.assertEqual(ranking['grok_max']['components']['duration_source'], 'fleet_effort_ratio')
        facets = axis_scores.load_five_axis()['models']['grok-4.7']['axes']
        complete = all('max' in c['by_effort'] for ax in facets.values() for c in (ax.get('facets') or {}).values())
        self.assertEqual(ranking['grok_max']['score'] is None, not complete)

    def test_a_named_dispatch_keeps_the_bundle_with_the_tasks_own_hours_and_the_data_error(self):
        with self.without_time('gpt-oss-120b'):
            d = self.fleet.plan(0.5, 0.5, mutate=self.grok_bundles, pinned_bundle='oss_high', hours=2.0)
        self.assertEqual(d['choice'], 'oss_high')
        c = next(c for c in d['ranking'] if c['id'] == 'oss_high')
        self.assertEqual((c['excluded'], c['duration_hours'], c['expected_hours']), ([], 2.0, 2.0))
        self.assertTrue(any('no Time/Task for gpt-oss-120b at high' in n and 'dispatched because it was named' in n for n in c['notes']), c['notes'])


class LaunchBlockersTests(unittest.TestCase):
    """The capacities a window is priced on are the overlaid data's: raw accounts are overlaid per call, and a caller that
    overlays once gets the same answer; a purpose-limited channel or free starter allowance never blocks."""

    @classmethod
    def setUpClass(cls):
        cls.fleet = Fleet()

    def test_raw_and_overlaid_accounts_give_the_same_blockers(self):
        raw = copy.deepcopy(self.fleet.accounts)
        overlaid = axis_scores.five_axis_overlay(copy.deepcopy(raw))
        bundle = {'account': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high', 'bundle_id': 'sol_high'}
        for used in (0.1, 0.999):
            usage = {'accounts': {'codex': {'windows': [{'id': 'usage', 'remaining_pct_before_reset': 100.0 * (1 - used),
                                                          'seconds_until_reset': 3600}]}}}
            blockers = quota_pools.launch_blockers(bundle, overlaid, usage, NOW)
            self.assertEqual(quota_pools.launch_blockers(bundle, raw, usage, NOW), blockers, used)
            self.assertEqual(bool(blockers), used > 0.9, used)         # not vacuous: a used-up window blocks, a fresh one does not

    def test_an_unmetered_or_free_pool_account_never_blocks_a_launch(self):
        overlaid = axis_scores.five_axis_overlay(copy.deepcopy(self.fleet.accounts))
        for flag in ('unmetered', 'five_axis_free_pool'):
            accounts = copy.deepcopy(overlaid)
            accounts['accounts']['codex'][flag] = True
            usage = {'accounts': {'codex': {'windows': [{'id': 'usage', 'remaining_pct_before_reset': 0.0, 'seconds_until_reset': 3600}]}}}
            self.assertEqual(quota_pools.launch_blockers({'account': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high'}, accounts, usage, NOW), [], flag)


class CadenceWindowTests(unittest.TestCase):
    """Owner decision (2026-11-11): a declared rolling cadence window (e.g. 5 per 12h) is priced like any other quota
    window from the current-period used count and time left in the cadence period; an account without a cadence stays
    unmetered as-is."""

    CADENCE = {'limit': 5, 'window_seconds': 12 * 3600}

    @classmethod
    def setUpClass(cls):
        cls.accounts = sim.fresh_accounts(shipped_template(), snapshot())
        cls.five = copy.deepcopy(axis_scores.load_five_axis())

    def _plan(self, *, claude_plan='pro', codex_plan='plus', claude_used=0.15, codex_used=0.15,
              claude_reset_h=84.0, codex_reset_h=84.0, seats_used=0, cadence_reset_h=9.0,
              creativity=1, hours=0.3, local_only=False, records=None, cadence_on='dot'):
        acc = copy.deepcopy(self.accounts)
        if cadence_on:
            acc['accounts'][cadence_on]['cadence'] = copy.deepcopy(self.CADENCE)
            if cadence_on == 'dot':
                acc['accounts']['dot']['unmetered'] = True
                acc['accounts']['dot'].pop('unlimited', None)
        acc['accounts']['claude']['plan'] = claude_plan
        acc['accounts']['codex']['plan'] = codex_plan
        usage = sim.snapshot(sim.synthetic_document(acc, NOW, sim.STATES['ample']), acc, NOW)
        usage['accounts']['claude']['windows'] = [
            {'id': 'seven_day', 'remaining_pct_before_reset': 100.0 * (1.0 - claude_used), 'seconds_until_reset': claude_reset_h * 3600},
            {'id': 'five_hour', 'remaining_pct_before_reset': 95.0, 'seconds_until_reset': 5 * 3600},
        ]
        if claude_plan == 'max_20x':
            usage['accounts']['claude']['windows'].insert(
                1, {'id': 'weekly_fable', 'remaining_pct_before_reset': 100.0 * (1.0 - claude_used), 'seconds_until_reset': claude_reset_h * 3600}
            )
        usage['accounts']['codex']['windows'] = [
            {'id': 'usage', 'remaining_pct_before_reset': 100.0 * (1.0 - codex_used), 'seconds_until_reset': codex_reset_h * 3600},
        ]
        if records is None:
            # Finished dispatches the registry knows were launched (dispatch_registry.launch_record), the oldest leaving
            # the 12h window in cadence_reset_h.
            age_h = 12.0 - cadence_reset_h
            recs = [
                {'stage': 'launch', 'dispatch_id': f'cw-{i}', 'decision_id': f'cw-decision-{i}',
                 'bundle': {'account': 'dot', 'model': 'dot'},
                 'at': (NOW - timedelta(hours=age_h) + timedelta(minutes=5 * i)).isoformat()}
                for i in range(seats_used)
            ]
        else:
            recs = records
        profile = {
            'work_kind': 'creative_ideation', 'primary_level': creativity,
            'secondary_kind': 'none', 'secondary_level': 0, 'access': 'read-only',
            'axis_demand': {'creativity': creativity, 'coding': 0, 'aesthetics': 0, 'tool_operation': 0},
            'needs_visual': False, 'needs_repo_files': False, 'local_only': local_only,
            'wants_fast': False, 'task_count': '1',
            'expected_hours': hours,
        }
        with patch.object(axis_scores, 'load_five_axis', return_value=self.five):
            return allocator.plan(
                {'objective': 'research', 'hours': hours, 'profile': profile},
                usage, NOW, accounts=acc, overrides=[], records=recs,
                host_policy_config={'allowed_accounts': ['claude', 'codex', 'dot']},
            )

    def test_the_cadence_cost_rises_with_used_seats_and_never_gains_rank(self):
        # AGENTS.md: quota cost is non-decreasing in used share, here from 0 seats used to the last free one.
        costs = []
        for seats in range(5):
            d = self._plan(claude_plan='pro', codex_plan='plus', claude_used=0.35, codex_used=0.35,
                           seats_used=seats, cadence_reset_h=9.0, creativity=1, hours=0.3)
            cw = window_reports(d)['dot/cadence']
            self.assertEqual(cw['capacity_usd'], 5.0)
            self.assertEqual(cw['used_usd'], float(seats))
            dot_row = row(d, 'dot_text')
            self.assertEqual(dot_row['capacity']['spend_ratio'], 1)  # one seat vs one dispatch
            costs.append(dot_row['components']['opportunity_cost'])
        self.assertTrue(all(b > a for a, b in zip(costs, costs[1:])), costs)

        # Monotonicity in used seats: with all else equal, one more used seat never lowers dot_text's C and never
        # raises its rank. Asserted as a property, not as which bundle wins.
        for cl_plan, cx_plan, used in (('pro', 'plus', 0.10), ('pro', 'plus', 0.35), ('max_20x', 'pro', 0.10)):
            prev = None
            for seats in range(5):
                d = self._plan(claude_plan=cl_plan, codex_plan=cx_plan, claude_used=used, codex_used=used,
                               seats_used=seats, cadence_reset_h=9.0, creativity=1, hours=0.3)
                ids = [c['id'] for c in eligible(d)]
                dot_row = row(d, 'dot_text')
                now_ = (dot_row['components']['opportunity_cost'], ids.index('dot_text') if 'dot_text' in ids else len(ids))
                if prev is not None:
                    self.assertGreaterEqual(now_[0] + 1e-12, prev[0], (cl_plan, cx_plan, used, seats))
                    self.assertGreaterEqual(now_[1], prev[1], (cl_plan, cx_plan, used, seats))
                prev = now_

        # Without a declared cadence, Dot stays unmetered (no cadence window, zero opportunity cost).
        d_remote = self._plan(claude_plan='pro', codex_plan='plus', claude_used=0.35, codex_used=0.35,
                              seats_used=4, cadence_reset_h=9.0, creativity=1, hours=0.3, cadence_on=None)
        dot_row = row(d_remote, 'dot_text')
        self.assertEqual(dot_row['components']['opportunity_cost'], 0.0)
        self.assertNotIn('dot/cadence', window_reports(d_remote))

    def test_the_cadence_defers_at_its_limit_and_not_below(self):
        # accounts.json: at most `limit` dispatches per window. One seat left starts now; none left waits on `cadence` for
        # enough dispatches to leave the window, whatever the length of that wait.
        import candidate_eval
        for seats in range(7):
            d = self._plan(seats_used=seats, cadence_reset_h=9.0)
            dot_row = next(c for c in d['ranking'] if c['id'] == 'dot_text' and not c['bundle'].get('fast'))
            with self.subTest(seats=seats):
                self.assertEqual(dot_row['excluded'], [], dot_row['excluded'])
                self.assertEqual(dot_row['available_in_hours'] is not None, seats >= 5, dot_row)
                self.assertEqual(dot_row['waiting_on'], candidate_eval.CADENCE if seats >= 5 else None)
                self.assertEqual(any('cadence frees' in n for n in dot_row['notes']), seats >= 5, dot_row['notes'])

    def test_a_free_seat_of_a_rolling_limit_never_expires(self):
        # A rolling limit gives a seat back one window after its dispatch, whatever the others did: while a seat is free
        # the price does not depend on when the oldest dispatch leaves (no free seat is quota about to expire).
        for used in (0.10, 0.35):
            costs = {round(reset, 2): row(self._plan(claude_used=used, codex_used=used, seats_used=2,
                                                     cadence_reset_h=reset), 'dot_text')['components']['opportunity_cost']
                     for reset in (1 / 6, 6.0, 11.9)}
            with self.subTest(used=used):
                self.assertEqual(len(set(costs.values())), 1, costs)

    def test_a_full_cadence_waits_for_the_seats_that_leave_and_counts_only_those(self):
        # Five dispatches spread over the window: the account can start when the oldest leaves, and then one seat is free
        # (limit 5 less the 4 still inside), not the full allowance.
        recs = [{'stage': 'launch', 'dispatch_id': f'cw-{i}', 'decision_id': f'cw-decision-{i}',
                 'bundle': {'account': 'dot', 'model': 'dot'},
                 'at': (NOW - timedelta(hours=age)).isoformat()} for i, age in enumerate((11.5, 9.5, 7.5, 5.5, 3.5))]
        dot_row = next(c for c in self._plan(records=recs)['ranking'] if c['id'] == 'dot_text' and not c['bundle'].get('fast'))
        self.assertAlmostEqual(dot_row['available_in_hours'], 0.5)
        self.assertTrue(any('cadence frees 1 of 5 dispatches in 0.5h' in n for n in dot_row['notes']), dot_row['notes'])
        self.assertFalse(any('full renewal' in n for n in dot_row['notes']), dot_row['notes'])

    def test_an_account_with_quota_windows_is_held_to_its_cadence(self):
        # One rule for every account that declares a cadence: the plan defers on `cadence` at `limit`, and below it the
        # account's own quota windows are priced as they are without the cadence.
        def codex_rows(d):
            return {c['id']: c for c in d['ranking'] if c['bundle']['account'] == 'codex' and not c['bundle'].get('fast')}
        def recs(n):
            return [{'stage': 'launch', 'dispatch_id': f'cx-{i}', 'decision_id': f'cx-decision-{i}',
                     'bundle': {'account': 'codex', 'model': 'gpt-6.1-sol'},
                     'at': (NOW - timedelta(hours=1 + i)).isoformat()} for i in range(n)]
        plain = codex_rows(self._plan(records=recs(4), cadence_on=None))
        held = codex_rows(self._plan(records=recs(4), cadence_on='codex'))
        self.assertTrue(plain)
        for bid, c in plain.items():
            with self.subTest(bundle=bid):
                self.assertEqual((held[bid]['excluded'], held[bid].get('score'), held[bid]['components'].get('quota_price')),
                                 (c['excluded'], c.get('score'), c['components'].get('quota_price')))
        import candidate_eval
        full = codex_rows(self._plan(records=recs(5), cadence_on='codex'))
        for bid, c in full.items():
            with self.subTest(bundle=bid):
                self.assertEqual(c['excluded'], [])
                self.assertEqual(c['waiting_on'], candidate_eval.CADENCE)
                self.assertGreater(c['available_in_hours'], 0.0)
                self.assertIn(candidate_eval.CADENCE, c.get('waits') or {})

    def test_a_ranked_row_says_whether_its_route_draws_on_a_quota_window(self):
        """Key 3 of `candidate_ranking.five_axis_order` (owner decision d-e990011be6): at equal net score and wait a route
        whose account is declared `unmetered` or `unlimited` comes before any other. The fact it reads is that declaration,
        carried on every ranked row (a cadence the account carries is priced inside N and does not change the side); which
        row wins is the data's and is not asserted."""
        d = self._plan()
        rows = eligible(d)
        self.assertEqual({bool(c['unmetered']) for c in rows}, {True, False})         # not vacuous: both kinds are ranked
        for c in rows:
            spec = self.accounts['accounts'][c['bundle']['account']]
            self.assertEqual(c['unmetered'], bool(spec.get('unmetered') or spec.get('unlimited')), c['id'])
        assert_ranking_follows_the_documented_order(d)


if __name__ == '__main__':
    unittest.main()


def test_catalog_reference_static_canonical_median():
    import account_fleet
    rates = {'a': (2., 2.), 'b': (8., 1.), 'c': (30., 3.)}
    models = {k: {'usd_per_hour': usd, 'five_axis': {'duration': {'by_effort': {'high': dur}}}}
              for k, (usd, dur) in rates.items()}
    bundles = {k: {'id': k, 'account': 'acct', 'model': raw}
               for k, raw in [('a', 'a'), ('a2', 'alias-a'), ('a3', 'a'), ('b', 'b'), ('c', 'c')]}
    bundle_spec = {'windows': {'usage': {'hours': 5}}, 'verified': True}
    accounts = {'accounts': {'acct': bundle_spec}, 'models': models, '_five_axis': {'anchor_usd_per_hour': 10.}}
    with patch.object(account_fleet, 'bundles', return_value=bundles), \
            patch.object(account_fleet, 'canonical', side_effect=lambda m, _: 'a' if m == 'alias-a' else m), \
            patch.object(account_fleet, 'model_spec', side_effect=lambda a, m: models['a' if m == 'alias-a' else m]):
        e = quota_economy.FiveAxisEconomy([], accounts, {}, {'hours': 2, 'five_axis_continuity': 1})
        assert e.ref_rates[('acct', 'usage')] == 8.
        e.points.clear()
        assert e.ref_rates[('acct', 'usage')] == 8.
        rec = rec_of(100, .3, .3)
        before, _ = e.price_window(('acct','usage'), [({}, rec, 1.)], 6., .5)
        for row in models.values():
            row['usd_per_hour'] *= 3
        e2 = quota_economy.FiveAxisEconomy([], accounts, {}, {'hours': 2, 'five_axis_continuity': 1})
        assert e2.ref_rates[('acct', 'usage')] == 24.
        assert quota_economy.catalog_reference_rates(accounts, {'allowed_accounts': []})[('acct', 'usage')] == 24.
        scaled, _ = e2.price_window(('acct','usage'), [({}, rec_of(300,.3,.3),1.)], 18., .5)
        assert math.isclose(before['cost'], scaled['cost'], abs_tol=1e-15)
        bundle_spec['quota_weights'] = {m: {'usage': {'value': 2.}} for m in rates}
        e3 = quota_economy.FiveAxisEconomy([], accounts, {}, {'hours': 2, 'five_axis_continuity': 1})
        scaled_weight, _ = e3.price_window(('acct','usage'), [({}, rec_of(600,.3,.3),1.)], 36., .5)
        assert math.isclose(before['cost'], scaled_weight['cost'], abs_tol=1e-15)


def test_paired_short_point_and_standard_quote():
    rec = rec_of(14., 0., 0., period=5.)
    got = quota_economy.five_axis_pace_cost(rec, 2., .1, .7, reference_spend=4., burst_short=True)
    quote = quota_economy.five_axis_pace_cost(rec, 0., 0., .7, reference_spend=4., burst_short=True)
    assert got['health_factor'] == quote['health_factor'] == 0
    # At t=1 the point pressure is u², integrated over [0,du].
    assert math.isclose(got['cost'], .7 * (2 / 14)**2 / 3)
    assert quote['quota_price'] == 0
    plan = Fleet().plan(.2, .2, allowed=('claude',), five_hour_used=0.)
    report = next(w for w in plan['decision']['system']['quota_windows'] if w['window'] == 'five_hour')
    candidate = row(plan, 'sonnet55_high')
    short = next(w for w in candidate['economy']['windows'] if w['window'] == 'five_hour')
    assert report['health_factor'] == short['health_factor'] == 0.0


def test_depleted_member_zero_draw_continuity():
    for burst in (False, True):
        def p(room):
            return quota_economy.five_axis_pace_cost(rec_of(100, 1-room, .5), 5., 1., 1.,
                                                    reference_spend=5., share=0, burst_short=burst)['effective_pressure']
        assert p(0) == 1
        assert math.isclose(p(1e-9), p(0), abs_tol=1e-8)


def test_gl4_steep_curvature_integral():
    u0, du, e, s = .5, .00049, .5, 1000.
    n = 100000
    quadrature = math.fsum(quota_economy.p_unified_point(u0 + du*(i+.5)/n, e, s) for i in range(n))/n
    assert abs(quota_economy.p_unified_integral(u0,du,e,s,1.,1.) - quadrature) < 1e-8


def test_report_order_invariant_with_mixed_short_and_paired_points():
    short_st = {'known': True, 'short': True, 'remaining': 70.0, 'hours': 5.0, 'reset_hours': 5.0}
    long_st = {'known': True, 'short': False, 'remaining': 60.0, 'hours': 168.0, 'reset_hours': 84.0}
    standalone = {'qsrc': 'acct', 'states': {'five_hour': (short_st, 14.0)}, 'window_spend': {'five_hour': 1.0}, 'fit': 0.5}
    paired = {'qsrc': 'acct', 'states': {'five_hour': (short_st, 14.0), 'seven_day': (long_st, 785.0)},
              'window_spend': {'five_hour': 1.0, 'seven_day': 1.0}, 'fit': 0.5}

    def report_for(points):
        econ = object.__new__(quota_economy.FiveAxisEconomy)
        econ.step_sd = 1.0
        econ.base_hours = 1.0
        econ.anchor_rate = 40.0
        econ.ref_rates = {}
        econ.points = {('acct', 'five_hour'): points}
        return econ.report()

    assert report_for([standalone, paired]) == report_for([paired, standalone])


def test_observed_report_ignores_candidate_reset_predictions():
    original = quota_economy.FiveAxisEconomy.report
    compared = []
    def report(econ):
        normal = original(econ)
        for key, entries in econ.points.items():
            econ.points[key] = sorted(entries, key=lambda e: e['cand']['id'] != 'sonnet55_high')
        permuted = original(econ)
        compared.append((normal, permuted))
        return permuted

    run = allocator.plan
    override = {'account': 'claude', 'model': 'claude-sonnet-5-5', 'window': 'seven_day',
                'expected_reset_at': (NOW + timedelta(hours=1)).isoformat(),
                'until': (NOW + timedelta(hours=24)).isoformat()}
    with patch.object(allocator, 'plan', side_effect=lambda *a, **k: run(*a, **{**k, 'overrides': [override]})), \
            patch.object(quota_economy.FiveAxisEconomy, 'report', report):
        decision = Fleet().plan(.5, .2, allowed=('claude',), five_hour_used=0)
    assert compared and compared[-1][0] == compared[-1][1]
    weekly = next(w for w in compared[-1][1] if w['window'] == 'seven_day')
    assert weekly['reset_in_hours'] == 84
    assert row(decision, 'sonnet55_high')['components']['earliest_reset_hours'] == 1


def test_prediction_does_not_refill_or_split_current_spend():
    run = allocator.plan
    rule = {'account': 'claude', 'model': 'claude-sonnet-5-5', 'window': 'seven_day',
            'expected_reset_at': (NOW + timedelta(hours=.01)).isoformat(),
            'until': (NOW + timedelta(hours=24)).isoformat()}
    with patch.object(allocator, 'plan', side_effect=lambda *a, **k: run(*a, **{**k, 'overrides': [rule]})):
        low = Fleet().plan(.94, .2, allowed=('claude',), five_hour_used=0, hours=2)
        ample = Fleet().plan(.5, .2, allowed=('claude',), five_hour_used=0, hours=2)
    blocked = next(c for c in low['ranking'] if c['id'] == 'sonnet55_high')
    assert blocked['excluded'] and blocked.get('available_in_hours') is None
    w = next(w for w in row(ample, 'sonnet55_high')['economy']['windows'] if w['window'] == 'seven_day')
    assert w['reset_in_hours'] == .01
    assert w['spend_after_reset'] == 0 and math.isclose(w['spend_before_reset'], w['spend_usd'])


def test_unified_integral_relative_denominator_tail():
    # Midpoint reference is independent of the analytic primitive and GL4 switch.
    for u, du, e, s in ((.9995, .00049, 0., 1/18000),
                        (.5, .00049, .5, 1000.),
                        (.4, .24, .1, 1.000001)):
        n = 200000
        exact = math.fsum(quota_economy.p_unified_point(u + du*(i+.5)/n, e, s) for i in range(n))/n
        assert abs(quota_economy.p_unified_integral(u, du, e, s, 1., 1.) - exact) < 1e-8
