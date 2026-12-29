"""A gateway account pool is priced and gated on each member's own quota window (owner 2026-11-24: "可以用自己的窗口计价，
magpie内部有自己的选择规则，当它是均衡吧"), never as one merged window with the mean usage and the latest reset.

The rules these tests assert (router-internals.md, Account pools):
  R1 each counted member is one subscription's window with its own used share and reset;
  R2 balanced: the work is split evenly over the serving members (known, quota left; all known ones when none has),
     an owner assumption and not a measurement;
  R3 the fixed population's mean task-adjusted pressure prices the work; actual draws still split by room;
  R4 gates read the members: the pool is exhausted only when every member is, its wait is the earliest member reset
     that restores capacity for the work, its full capacity the members' sum; members in step give today's figures;
  R5 what is not known is not capacity: an unread member, or one with no reset, adds nothing and takes no share.
No test pins a winner, a share or a price copied from output: each compares two computations a rule says are equal or
ordered."""
import copy
import math
from datetime import timedelta
import itertools
import json
import unittest
import unittest.mock

import ledger_snapshot
import quota_economy
import quota_pools
import usage_reading
import test_five_axis_economy as fleet_fixture
from router_test_support import isolated_router_state


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, discovery=False, policy=False)


NOW = fleet_fixture.NOW
SPEC = {'id': 'seven_day', 'hours': 168.0}
CAP = 1000.0
W = ('pool-account', 'seven_day')
STEP_SD = 1.0


def same_plan(acc):
    """claude-2 on claude's plan, windows and three bundles (as test_five_axis_economy's symmetry test)."""
    acc['accounts']['claude-2']['plan'] = acc['accounts']['claude']['plan']
    acc['accounts']['claude-2']['windows'] = copy.deepcopy(acc['accounts']['claude']['windows'])
    three = {k: v for k, v in acc['accounts']['claude']['bundles'].items()
             if v['model'] in ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5') and v['effort'] == 'high'}
    acc['accounts']['claude']['bundles'] = three
    acc['accounts']['claude-2']['bundles'] = {f'claude-2__{k}': {**v, 'account': 'claude-2'} for k, v in three.items()}


def plan_with(*windows):
    """allocator.plan on the shipped fleet with claude-2's windows read from these collector readings."""
    def hook(usage):
        usage['accounts']['claude-2']['windows'] = [usage_reading.window_state(w, NOW) for w in windows]
    return fleet_fixture.Fleet().plan(0.5, 0.5, allowed=('claude', 'claude-2'), mutate=same_plan, usage_hook=hook)


def at(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


def raw_pool(members, wid='seven_day'):
    """A collector reading of a pool: each member (used %, hours to its reset) under a neutral placeholder label."""
    return {'id': wid, 'used_pct': 0.0, 'resets_at': None, 'accounts': len(members),
            'members': [{'label': f'member-{n}', 'used_pct': used, 'resets_at': None if hours is None else at(hours)}
                        for n, (used, hours) in enumerate(members, 1)]}


def pool_state(members, spec=SPEC):
    return quota_pools.window_state(spec['id'], spec, usage_reading.window_state(raw_pool(members, spec['id']), NOW),
                                    {}, NOW, 24)


def single_state(used, hours, spec=SPEC):
    observed = usage_reading.window_state({'id': spec['id'], 'used_pct': used, 'resets_at': at(hours)}, NOW)
    return quota_pools.window_state(spec['id'], spec, observed, {}, NOW, 24)


def merged_state(used, hours, k):
    """The merged window of k members in step, as routing read it before 2026-11-24: one window holding k accounts'
    worth (full 100k), what is left k times one account's, the same reset."""
    one = single_state(used, hours)
    return {**one, 'full': 100.0 * k, 'remaining': one['remaining'] * k, 'target_remaining': one['target_remaining'] * k}


def economy(step_sd=STEP_SD):
    """Pace-based economy with a fixed one-level step scale."""
    econ = object.__new__(quota_economy.FiveAxisEconomy)
    econ.step_sd = step_sd
    econ.base_hours = 1.0
    econ.anchor_rate = 40.0
    econ.ref_rates = {}
    return econ


def term(state, spend=40.0, hours=2.0, econ=None):
    """Read the production aggregator, not a second implementation of it."""
    econ = econ or economy()
    recs = econ.member_records(W, state, CAP, spend)
    price, _ = econ.price_window(W, recs, spend, hours)
    return price['cost'], price['quota_price'], price['need_start']


GATE_FIELDS = ('known', 'full', 'remaining', 'target_remaining', 'reset_hours', 'end_hours', 'stale')


class MemberReadingTests(unittest.TestCase):
    def test_a_pooled_window_without_its_members_is_not_read(self):
        # Boundary (brief): an old cached reading without member windows is refetched or skipped, never migrated or
        # priced as one merged window.
        old = usage_reading.window_state({'id': 'seven_day', 'used_pct': 15.5, 'resets_at': at(146), 'accounts': 2}, NOW)
        self.assertIsNone(old['remaining_pct_before_reset'])
        self.assertIsNone(old['observed_remaining_pct'])
        self.assertFalse(quota_pools.window_state('seven_day', SPEC, old, {}, NOW, 24)['known'])

    def test_the_pooled_reading_sums_the_members_and_resets_at_the_next_partial_refill(self):
        # R1/R4: what is left is the members' sum; the reset is the soonest reset of a member that spent some.
        got = usage_reading.window_state(raw_pool([(0.0, 146.0), (31.0, 30.0)]), NOW)
        self.assertEqual(got['remaining_pct_before_reset'], 100 + 69)
        self.assertEqual(got['resets_at'], at(30.0))
        self.assertEqual([m['position'] for m in got['members']], [1, 2])


class PoolOfOneTests(unittest.TestCase):
    def test_a_pool_of_one_member_is_the_single_account(self):
        # R1: a pool of one is that one account's window, in every gate field and in its economic term.
        for used, hours in ((0.0, 160.0), (31.0, 30.0), (88.0, 100.0), (100.0, 12.0)):
            with self.subTest(used=used, hours=hours):
                one, alone = pool_state([(used, hours)]), single_state(used, hours)
                self.assertEqual({k: one[k] for k in GATE_FIELDS}, {k: alone[k] for k in GATE_FIELDS})
                for a, b in zip(term(one), term(alone)):
                    self.assertAlmostEqual(a, b, places=12)
                self.assertEqual(quota_pools.after_reset(one, 168.0)['remaining'],
                                 quota_pools.after_reset(alone, 168.0)['remaining'])

    def test_end_to_end_a_pool_of_one_prices_and_waits_as_the_single_account(self):
        # R1 through allocator.plan: the same account read as a one-member pool or as its own window.
        for used, hours in ((31.0, 30.0), (100.0, 40.0)):
            with self.subTest(used=used):
                alone = rows_of(plan_with({'id': 'seven_day', 'used_pct': used, 'resets_at': at(hours)}), 'claude-2')
                one = rows_of(plan_with(dict(raw_pool([(used, hours)]), accounts=1)), 'claude-2')
                self.assertTrue(any(not r[1] for r in alone))      # the account is in routing: not a vacuous equality
                self.assertEqual(one, alone)


def rows_of(decision, account):
    return [(c['id'], c.get('excluded'), c.get('available_in_hours'), c['components'].get('quota_price'),
             c['components'].get('need_probability'), round(c['components'].get('opportunity_cost') or 0.0, 12))
            for c in decision['ranking'] if c['bundle']['account'] == account]


class InStepTests(unittest.TestCase):
    CASES = ((20.0, 100.0, 2), (31.0, 30.0, 2), (0.0, 150.0, 3), (97.0, 40.0, 2), (100.0, 20.0, 3))

    def test_members_in_step_price_as_the_merged_window(self):
        # R3/R4: members in step (same used share, same reset) give the merged window's exact pace cost and over-pace share.
        for used, hours, k in self.CASES:
            with self.subTest(used=used, hours=hours, k=k):
                state = pool_state([(used, hours)] * k)
                cost, _, over = term(state)
                m_cost, _, m_over = term(merged_state(used, hours, k), econ=economy())
                self.assertAlmostEqual(cost, m_cost, places=9)
                self.assertAlmostEqual(over, m_over, places=9)

    def test_members_in_step_gate_as_the_merged_window(self):
        # R4: each gate gives today's figure for members in step: full capacity, what is left, reset, hours before the
        # reset, the renewal, the in-flight draw.
        for used, hours, k in self.CASES:
            with self.subTest(used=used, hours=hours, k=k):
                pool, merged = pool_state([(used, hours)] * k), merged_state(used, hours, k)
                self.assertEqual({f: pool[f] for f in GATE_FIELDS}, {f: merged[f] for f in GATE_FIELDS})
                horizon = lambda s: min(5.0, s['reset_hours'])
                self.assertEqual(quota_pools.hours_before(pool, horizon), quota_pools.hours_before(merged, horizon))
                renewed_pool, renewed_merged = quota_pools.after_reset(pool, 168.0), quota_pools.after_reset(merged, 168.0)
                self.assertEqual({f: renewed_pool[f] for f in ('remaining', 'deferred_hours', 'full')},
                                 {f: renewed_merged[f] for f in ('remaining', 'deferred_hours', 'full')})
                drawn = quota_pools._draw(pool, min(30.0, pool['remaining']), CAP)
                self.assertAlmostEqual(sum(m['remaining'] for m in drawn), merged['remaining'] - min(30.0, merged['remaining']))


class OrderTests(unittest.TestCase):
    def test_member_order_changes_nothing(self):
        # Invariance to input order (AGENTS.md routing-test rules): the pool's state and term do not depend on which
        # member the gateway lists first.
        members = [(0.0, 146.0), (31.0, 30.0), (64.0, 90.0)]
        base_state = pool_state(members)
        base = term(base_state)
        for order in itertools.permutations(members):
            with self.subTest(order=order):
                state = pool_state(list(order))
                self.assertEqual({f: state[f] for f in GATE_FIELDS}, {f: base_state[f] for f in GATE_FIELDS})
                for a, b in zip(term(state), base):
                    self.assertAlmostEqual(a, b, places=12)
                self.assertEqual(quota_pools.after_reset(state, 168.0)['deferred_hours'],
                                 quota_pools.after_reset(base_state, 168.0)['deferred_hours'])

    def test_end_to_end_member_order_changes_nothing(self):
        for members in ([(0.0, 146.0), (31.0, 30.0)], [(100.0, 146.0), (100.0, 30.0)]):
            with self.subTest(members=members):
                forward = rows_of(plan_with(raw_pool(members)), 'claude-2')
                self.assertTrue(any(not r[1] for r in forward))
                self.assertEqual(rows_of(plan_with(raw_pool(members[::-1])), 'claude-2'), forward)


class MonotoneTests(unittest.TestCase):
    def test_average_task_pressures_not_draw_shares_or_average_room(self):
        pool = pool_state([(100, 84), (50, 84)])
        # Only the second member draws, but both price the full task (r = 10/40).
        empty, serving = (term(single_state(used, 84), 10.)[0] for used in (100, 50))
        self.assertAlmostEqual(term(pool, 10.)[0], (empty + serving) / 2)
        self.assertIsNone(term(pool, 0.)[1])  # no finite zero-draw limit for the pool

    def test_spending_more_cannot_dilute_a_nearly_empty_members_cost(self):
        # 10 and 80 left per 100. The first member hits its limit; the second takes all extra work.
        pool = pool_state([(90, .6 * 168), (20, .6 * 168)])
        small, large = (term(pool, pct * CAP, hours=.25)[0] for pct in (.20, .30))
        self.assertGreater(large, small)

    SPEND = 40.0        # $40 of a $1000 window: an equal share is 2% of one account
    USED = [*range(0, 98, 2), 98, 98.5, 99, 99.5, 99.9, 99.99, 100]
    OTHERS = ((0.0, 146.0), (40.0, 60.0), (90.0, 30.0), (99.0, 100.0), (100.0, 146.0))

    def test_member_use_cannot_reduce_cost_even_past_the_equal_share_limit(self):
        for other in self.OTHERS:
            used = self.USED
            for hours in (10.0, 30.0, 146.0):
                with self.subTest(other=other, hours=hours):
                    costs = [term(pool_state([(u, hours), other]), self.SPEND)[0] for u in used]
                    for low, high in zip(costs, costs[1:]):
                        self.assertGreaterEqual(high, low - 1e-12)

    def test_a_member_at_100_percent_is_the_limit_of_one_near_it_and_takes_no_share(self):
        # Empty members take no work, but their lost capacity stays in the pool's pressure.
        for other in ((40.0, 60.0), (0.0, 146.0)):
            with self.subTest(other=other):
                full = term(pool_state([(100.0, 30.0), other]), self.SPEND)[0]
                gaps = [abs(term(pool_state([(100.0 - room, 30.0), other]), self.SPEND)[0] - full)
                        for room in (1e-3, 1e-5, 1e-7)]
                for wider, narrower in zip(gaps, gaps[1:]):
                    self.assertLess(narrower, wider / 10)
                self.assertLess(gaps[-1], max(1e-6, 0.01 * full))
                self.assertEqual([m['position'] for m, _ in quota_pools.shares(pool_state([(100.0, 30.0), other]), 4.0)],
                                 [2])

    def test_one_split_by_room_for_price_and_reservations(self):
        # Review round 2 (owner): one split rule, by room, read by the price and the in-flight draw alike. A member gets
        # an equal share, never above its room; what it cannot hold goes to the others.
        pool = pool_state([(99.0, 30.0), (40.0, 60.0), (70.0, 90.0)])
        split = dict((m['position'], share) for m, share in quota_pools.shares(pool, 12.0))
        self.assertAlmostEqual(split[1] * 12.0, 1.0)                    # its room, 1%
        self.assertAlmostEqual(split[2], split[3])                      # the rest in equal parts
        self.assertAlmostEqual(sum(split.values()), 1.0)
        drawn = {m['position']: m['observed_remaining'] - m['remaining']
                 for m in quota_pools._draw(pool, 12.0, CAP) if 'observed_remaining' in m}
        self.assertEqual({k: round(v, 9) for k, v in drawn.items()}, {k: round(s * 12.0, 9) for k, s in split.items()})
        recs = economy().member_records(W, pool, CAP, 120.0)          # $120 = 12% of one account
        self.assertEqual({m['position']: round(share, 9) for m, _, share in recs}, {k: round(s, 9) for k, s in split.items()})

    def test_unused_quota_nearer_its_reset_makes_the_term_no_larger(self):
        # At fixed remaining quota, less time to reset reduces pressure; r and the other member are unchanged.
        other = (55.0, 80.0)
        for used in (0.0, 20.0, 60.0):
            with self.subTest(used=used):
                costs = [term(pool_state([(used, hours), other]))[0] for hours in (160.0, 120.0, 80.0, 40.0, 10.0, 3.0)]
                for farther, nearer in zip(costs, costs[1:]):
                    self.assertLessEqual(nearer, farther + 1e-12)


class UnknownAndEmptyMemberTests(unittest.TestCase):
    def test_an_unread_member_or_one_with_no_reset_adds_no_capacity_and_takes_no_share(self):
        # R5: a member whose window is not known (no reading, no reset: as one account's such window is unknown) is
        # out: the pool is its known members.
        known = (31.0, 30.0)
        for unknown in ((None, 100.0), (50.0, None)):
            with self.subTest(unknown=unknown):
                pool, alone = pool_state([known, unknown]), single_state(*known)
                self.assertEqual({f: pool[f] for f in GATE_FIELDS}, {f: alone[f] for f in GATE_FIELDS})
                for a, b in zip(term(pool), term(alone)):
                    self.assertAlmostEqual(a, b, places=12)
        self.assertFalse(pool_state([(None, 100.0), (50.0, None)])['known'])

    def test_a_member_at_zero_takes_no_share(self):
        # R2: a member with nothing left serves none of the work; the others carry all of it.
        pool = pool_state([(100.0, 30.0), (40.0, 90.0)])
        recs = economy().member_records(W, pool, CAP, 40.0)
        self.assertEqual([share for _, _, share in recs], [0.0, 1.0])
        self.assertGreater(term(pool)[0], term(single_state(40.0, 90.0))[0])
        self.assertEqual([m['position'] for m, _ in quota_pools.shares(pool, 4.0)], [2])
        drawn = quota_pools._draw(pool, 20.0, CAP)
        self.assertEqual([m['remaining'] for m in drawn], [0.0, 40.0])

    def test_the_pool_is_exhausted_only_when_every_member_is(self):
        # R4: the reading-level exhaustion and launch-floor gates read the members' sum.
        row = {'status': 'fresh', 'fetched_at': NOW.isoformat()}
        for members, empty in (([(100.0, 30.0), (40.0, 90.0)], False), ([(100.0, 30.0), (100.0, 90.0)], True)):
            with self.subTest(members=members):
                observed = usage_reading.window_state(raw_pool(members), NOW)
                self.assertEqual(quota_pools.used_up_in_cycle(observed, NOW), empty)
                self.assertEqual(quota_pools.below_launch_floor(SPEC, observed, row, NOW), empty)
                self.assertEqual(pool_state(members)['remaining'] <= 0, empty)


class IdleMemberTests(unittest.TestCase):
    """R5 (brief): a member whose window reports no reset yet (an idle account) is treated exactly as one account's
    window with no reset is today: it counts with what it shows left, in every gate."""
    FIVE = {'id': 'five_hour', 'hours': 5.0, 'launch_min_remaining_pct': 25}

    def test_a_spent_member_beside_an_idle_one_passes_the_launch_gate_as_the_idle_account_does(self):
        row = {'status': 'fresh', 'fetched_at': NOW.isoformat()}
        idle = usage_reading.window_state({'id': 'five_hour', 'used_pct': 0.0, 'resets_at': None}, NOW)
        pool = usage_reading.window_state(raw_pool([(100.0, 2.0), (0.0, None)], 'five_hour'), NOW)
        self.assertEqual(quota_pools.below_launch_floor(self.FIVE, pool, row, NOW),
                         quota_pools.below_launch_floor(self.FIVE, idle, row, NOW))
        self.assertEqual(pool['remaining_pct_before_reset'], idle['observed_remaining_pct'])
        both = usage_reading.window_state(raw_pool([(0.0, None), (0.0, None)], 'five_hour'), NOW)
        self.assertEqual(both['remaining_pct_before_reset'], 2 * idle['observed_remaining_pct'])
        state = pool_state([(100.0, 2.0), (0.0, None)], self.FIVE)
        self.assertEqual(state['remaining'], quota_pools.window_state('five_hour', self.FIVE, idle, {}, NOW, 24)['remaining'])

    def test_end_to_end_a_pool_with_an_exhausted_and_an_idle_member_starts_as_the_idle_account(self):
        week = {'id': 'seven_day', 'used_pct': 20.0, 'resets_at': at(100.0)}
        def waits(five):
            rows = rows_of(plan_with(week, five), 'claude-2')
            self.assertTrue(rows)
            return {(r[2], any('five_hour' in e for e in r[1] or ())) for r in rows}
        idle = waits({'id': 'five_hour', 'used_pct': 0.0, 'resets_at': None})
        self.assertEqual(waits(raw_pool([(100.0, 2.0), (0.0, None)], 'five_hour')), idle)


class OutOfStepTests(unittest.TestCase):
    """Review N1: the rules that members in step cannot tell apart (first = mean = soonest = latest)."""

    def test_the_pools_reset_is_the_soonest_reset_of_a_member_that_spent_some(self):
        # R4: the pool's reset is its next partial refill, not the latest reset nor the first listed member's.
        for members, soonest in (([(0.0, 146.0), (31.0, 30.0), (10.0, 90.0)], 30.0),
                                 ([(50.0, 146.0), (0.0, 30.0), (10.0, 90.0)], 90.0),
                                 ([(0.0, 146.0), (0.0, 30.0)], 30.0)):
            with self.subTest(members=members):
                self.assertEqual(pool_state(members)['reset_hours'], soonest)

    def test_the_hours_before_reset_come_from_every_member_by_its_share(self):
        # R4/shares: each member's share of the work runs to its own reset, so the pool's hours before reset are the
        # members' horizons weighted by their shares (equal shares while every member has room).
        pool = pool_state([(0.0, 146.0), (31.0, 3.0), (10.0, 1.0)])
        horizon = lambda s: min(5.0, s['reset_hours'])
        split = quota_pools.shares(pool, 6.0)
        self.assertEqual(len(split), 3)
        self.assertAlmostEqual(quota_pools.hours_before(pool, horizon, 6.0),
                               sum(share * horizon(m) for m, share in split))
        self.assertAlmostEqual(quota_pools.hours_before(pool, horizon, 6.0), (5.0 + 3.0 + 1.0) / 3)


class PassedMemberTests(unittest.TestCase):
    def test_a_member_renewed_on_an_assumption_is_said_apart_and_not_left_out(self):
        # Rule (quota_pools.cycle_observation with renewed_after_reset): while the surface is recorded down, a member past
        # its reset is counted as renewed and named as an assumption, never also listed as left out.
        raw = raw_pool([(0.0, 146.0), (31.0, -1.0)])
        row = {'status': 'stale', 'fetched_at': NOW.isoformat(), 'surface_down_at': NOW.isoformat()}
        observed = quota_pools.cycle_observation(SPEC, usage_reading.window_state(raw, NOW), row, NOW)
        self.assertEqual(observed['renewed_members'], {'positions': [2], 'of': 2})
        self.assertNotIn('passed_members', observed)
        self.assertTrue(observed['assumed_renewal'])

    def test_a_member_whose_reset_passed_since_the_reading_is_left_out_and_said(self):
        # R5 and review N2: a member whose reset has passed since its reading is not read until it is read again (as
        # one account's such window); the pool is the others, and the candidate's notes say which member waits.
        raw = raw_pool([(0.0, 146.0), (31.0, -1.0)])
        row = {'status': 'fresh', 'fetched_at': NOW.isoformat()}
        observed = quota_pools.cycle_observation(SPEC, usage_reading.window_state(raw, NOW), row, NOW)
        self.assertEqual(observed['passed_members'], {'positions': [2], 'of': 2})
        alone = single_state(0.0, 146.0)
        state = quota_pools.window_state('seven_day', SPEC, observed, {}, NOW, 24)
        self.assertEqual({f: state[f] for f in GATE_FIELDS}, {f: alone[f] for f in GATE_FIELDS})
        d = plan_with(raw)
        notes = [n for c in d['ranking'] if c['bundle']['account'] == 'claude-2' for n in c.get('notes') or ()]
        self.assertTrue(any('pool member 2 of 2 is left out' in n for n in notes))
        self.assertFalse(any('left out' in n for c in plan_with(raw_pool([(0.0, 146.0), (31.0, 30.0)]))['ranking']
                             if c['bundle']['account'] == 'claude-2' for n in c.get('notes') or ()))


class WaitTests(unittest.TestCase):
    def test_the_wait_is_the_earliest_member_reset_that_restores_capacity_for_the_work(self):
        # R4: an exhausted pool renews member by member; its wait is the soonest reset that gives quota back, and with
        # the caller's test of the work, the first that holds it.
        pool = pool_state([(100.0, 146.0), (100.0, 30.0), (100.0, 70.0)])
        self.assertEqual(quota_pools.after_reset(pool, 168.0)['deferred_hours'], 30.0)
        two = quota_pools.after_reset(pool, 168.0, holds=lambda r: r['remaining'] >= 150.0)
        self.assertEqual((two['deferred_hours'], two['remaining']), (70.0, 200.0))
        # A member that spent nothing gives nothing back when it resets: it is no refill.
        spare = pool_state([(100.0, 146.0), (0.0, 30.0)])
        self.assertEqual(quota_pools.after_reset(spare, 168.0, holds=lambda r: r['remaining'] > 100.0)['deferred_hours'],
                         146.0)

    def test_end_to_end_the_exhausted_pool_waits_for_its_earliest_member_reset(self):
        d = plan_with(raw_pool([(100.0, 146.0), (100.0, 30.0)]))
        waits = {c.get('available_in_hours') for c in d['ranking']
                 if c['bundle']['account'] == 'claude-2' and not c.get('excluded')}
        self.assertEqual(waits, {30.0})


class TurnTests(unittest.TestCase):
    """Owner 2026-12-07: a pool member can take a turn only while every one of its own general windows has room; a
    member that cannot adds nothing to the pool's room in any window until the window that stops it resets
    (quota_pools.turn_holds, turn_windows). Members 1 and 2 are each stopped by a different window; member 3 is not."""
    FIVE = {'id': 'five_hour', 'hours': 5.0}
    WEEK = [(25.0, 100.0), (100.0, 1.0)]        # member 2's week is used up for 1h
    SHORT = [(100.0, 3.0), (29.0, 4.0)]         # member 1's 5 hours are used up for 3h
    ABLE = ((40.0, 90.0), (10.0, 2.0))          # member 3's week and 5 hours

    def states(self, week, five):
        spec = {'windows': {'seven_day': SPEC, 'five_hour': self.FIVE}}
        row = {'status': 'fresh', 'fetched_at': NOW.isoformat(), 'windows': [
            usage_reading.window_state(raw_pool(week), NOW), usage_reading.window_state(raw_pool(five, 'five_hour'), NOW)]}
        return {wid: quota_pools.window_state(wid, wspec, observed, spec, NOW, 24)
                for wid, wspec, observed in quota_pools.applicable_windows(
                    spec, '', row, bundle={'account': 'pool', 'draws': ['seven_day', 'five_hour']})}

    def test_a_member_stopped_by_one_window_adds_no_room_in_any_window(self):
        none = self.states(self.WEEK, self.SHORT)
        self.assertEqual({wid: st['remaining'] for wid, st in none.items()}, {'seven_day': 0.0, 'five_hour': 0.0})
        beside = self.states(self.WEEK + [self.ABLE[0]], self.SHORT + [self.ABLE[1]])
        self.assertEqual(beside['seven_day']['remaining'], single_state(*self.ABLE[0])['remaining'])
        self.assertEqual(beside['five_hour']['remaining'], single_state(*self.ABLE[1], spec=self.FIVE)['remaining'])
        # Only a general window whose reset is still ahead stops a member: not a model-scoped one, not a passed one.
        used_up = lambda **more: [usage_reading.window_state({**raw_pool([(100.0, 3.0), (100.0, -1.0)]), **more}, NOW)]
        self.assertEqual(set(quota_pools.turn_holds(None, used_up())), {1})
        self.assertEqual(quota_pools.turn_holds(None, used_up(models=['fable'])), {})

    def test_the_split_the_price_and_the_reservations_read_only_the_members_that_can_take_a_turn(self):
        week = self.states(self.WEEK + [self.ABLE[0]], self.SHORT + [self.ABLE[1]])['seven_day']
        for amount in (None, 4.0, 500.0):       # 500: beyond every member's room
            self.assertEqual([m['position'] for m, _ in quota_pools.shares(week, amount)], [3])
        for a, b in zip(term(week), term(single_state(*self.ABLE[0]))):
            self.assertAlmostEqual(a, b, places=12)
        drawn = quota_pools._draw(week, 20.0, CAP)
        self.assertEqual([m['remaining'] for m in drawn], [0.0, 0.0, week['members'][2]['remaining'] - 20.0])

    def test_a_pool_no_member_of_which_can_take_a_turn_waits_for_the_first_that_can(self):
        states = self.states(self.WEEK, self.SHORT)
        back = {wid: quota_pools.after_reset(st, st['hours']) for wid, st in states.items()}
        self.assertEqual({r['deferred_hours'] for r in back.values()}, {1.0})
        # Member 2 comes back with what its own 5 hours have left, member 1 stays held.
        self.assertEqual(back['five_hour']['remaining'], single_state(*self.SHORT[1], spec=self.FIVE)['remaining'])
        rows = rows_of(plan_with(raw_pool(self.WEEK), raw_pool(self.SHORT, 'five_hour')), 'claude-2')
        self.assertTrue(rows)
        self.assertEqual({wait for _, excluded, wait, *_ in rows if not excluded}, {1.0})


class ShownTests(unittest.TestCase):
    def test_zero_demand_overview_leaves_exhausted_member_and_pool_unquoted(self):
        # The tray probes with D=0. No remaining room is not a zero unit price.
        pool = pool_state([(100, 84), (50, 84)])
        econ = economy(step_sd=0.)
        econ.points = {W: [{'qsrc': W[0], 'states': {W[1]: (pool, CAP)}, 'window_spend': {W[1]: 0.}}]}
        window, = econ.report()
        self.assertIsNone(window['quota_price'])
        self.assertEqual([m['quota_price'] for m in window['members']], [None, 0.])
        self.assertEqual(term(pool, 10., econ=econ)[1], 0.)  # positive spend still quotes Q/S

    def test_the_capacity_rows_name_the_member_windows_by_position_and_carry_no_label(self):
        # Rule 6 (brief): the candidate's economy rows name the member windows; owner 2026-11-24: by position only, so
        # the decision snapshot written to the ledger carries no label (the usage reading keeps the masked label).
        d = plan_with(raw_pool([(0.0, 146.0), (31.0, 30.0)]))
        row = next(c for c in d['ranking'] if c['bundle']['account'] == 'claude-2' and not c.get('excluded'))
        members = row['economy']['windows'][0]['members']
        self.assertEqual([m['position'] for m in members], [1, 2])
        self.assertNotIn('member-', json.dumps(ledger_snapshot.decision_snapshot(d), default=str))
        self.assertAlmostEqual(sum(m['cost'] for m in members), row['economy']['windows'][0]['cost'], places=5)


if __name__ == '__main__':
    unittest.main()

def test_unstarted_rolling_clock_rules():
    spec = {'hours': 5., 'starts_on_first_use': True}
    for family in ('claude', 'antigravity'):
        for seconds in (17940, 17939, None):
            observed = {'remaining_pct_before_reset': 100, 'seconds_until_reset': seconds, 'resets_at': None}
            state = quota_pools.window_state('five_hour', spec, observed, {'family': family}, NOW, 24)
            expected = seconds is None or family == 'antigravity' and seconds == 17940
            assert bool(state.get('unstarted')) == expected
            pooled = quota_pools.pool_row({}, [state, state])
            assert bool(pooled.get('unstarted')) == expected


def test_inflight_split_renewed_capacity_and_legacy():
    import candidate_eval
    spec = {'windows': {'five_hour': {'hours': 5.}}, 'capacity_usd': {'five_hour': 14.}}
    wspec = spec['windows']['five_hour']
    accounts = {'accounts': {'acct': spec}}
    st = quota_pools.window_state('five_hour', wspec,
        {'remaining_pct_before_reset': 100, 'seconds_until_reset': 180}, {'family': 'claude'}, NOW, 24)
    rec = {'stage': 'dispatch', 'dispatch_id': 'one', 'state': 'started', 'lease_until': at(1),
           'at': NOW.isoformat(), 'bundle': {'account': 'acct', 'model': 'x', 'draws': ['five_hour']}, 'expected_usd': 14.4,
           'expected_hours': .1}
    import dispatch_registry
    stored = {**rec, 'created_at': rec['at'], 'usage': {},
              'bundle': {**rec['bundle'], 'bundle_id': 'bundle'}}
    surfaced = dispatch_registry.held_records([stored], NOW)[0]
    assert surfaced['expected_hours'] == rec['expected_hours']
    policy = {'small_short_safety_margin_pct': 0, 'safety_margin_pct': 0}
    got, reserved, _ = quota_pools.reserve_inflight('acct', spec,'five_hour',wspec,st,[surfaced],accounts,policy,NOW)
    assert math.isclose(reserved, 7.2)
    renewed = quota_pools.after_reset(got, 5)
    assert math.isclose(renewed['remaining'] * .14, 14.-7.2)
    refusal = candidate_eval.renewal_capacity_refusal('five_hour',wspec,got,spec,policy,NOW,
                                                       100*14.4/.1/14,1,.1,.1,'low',work_hours=.05)
    assert refusal is not None
    old = dict(rec); del old['expected_hours']
    _, legacy, _ = quota_pools.reserve_inflight('acct', spec,'five_hour',wspec,st,[old],accounts,policy,NOW)
    assert math.isclose(legacy, 14.4)

    # Two in-step members split the same reservation; asynchronously resetting members
    # retain the same physical share but reserve it in their respective cycles.
    second = {**st, 'reset_hours': .15, 'end_hours': .15}
    pooled = quota_pools.pool_row({}, [{**st, 'position': 1}, {**second, 'position': 2}])
    got, current, _ = quota_pools.reserve_inflight('acct',spec,'five_hour',wspec,pooled,[surfaced],accounts,policy,NOW)
    assert math.isclose(current, 3.6 + 7.2)
    assert math.isclose(got['members'][0]['future_reserved_pct'][1] * .14, 3.6)
    assert not got['members'][1].get('future_reserved_pct')

    # Nominal pooled capacity is ample, but the model sends the work to the member
    # with scarce current room and a heavily committed next cycle.
    st1 = {**st, 'position': 1, 'future_reserved_pct': {1: 90.}}
    st2 = {**second, 'position': 2, 'remaining': 0.}
    pooled = quota_pools.pool_row({'id':'five_hour','hours':5.,'short':True}, [st1,st2])
    pooled['future_reserved_pct'] = {1: 90.}
    assert candidate_eval.renewal_capacity_refusal('five_hour',wspec,pooled,spec,policy,NOW,
                                                  1000.,1.,.08,.08,'low',work_hours=.03) is not None

    # Override predictions are not observed cycle boundaries.
    predicted = {**st, 'reset_hours': .01, 'natural_reset_hours': .15}
    got, current, _ = quota_pools.reserve_inflight('acct',spec,'five_hour',wspec,predicted,[surfaced],accounts,policy,NOW)
    assert math.isclose(current, 14.4)
    assert not got.get('future_reserved_pct')


def test_deferred_renewal_availability_respects_override_named():
    import allocator
    import axis_scores
    import route_simulation as sim
    import test_fleet_parity
    from unittest.mock import patch

    acc = copy.deepcopy(sim.fresh_accounts(test_fleet_parity.shipped_template(), test_fleet_parity.snapshot()))
    cl = acc['accounts']['claude']
    overlaid = axis_scores.five_axis_overlay(acc)['accounts']['claude']
    five_cap = quota_economy.capacity_usd(overlaid, 'five_hour')
    # Pick a bundle on claude that draws both five_hour and seven_day.
    bid = next(k for k, v in cl['bundles'].items()
               if v.get('model') == 'claude-opus-5-5' and v.get('effort') == 'high')
    bundle = cl['bundles'][bid]
    w_model = quota_economy.weight_model(overlaid, bundle['model'], acc)
    w = quota_economy.window_weight(overlaid, 'five_hour', w_model)
    usage = sim.snapshot(sim.synthetic_document(acc, NOW, sim.STATES['ample']), acc, NOW)
    # Empty five_hour resets in 0.5h; empty seven_day resets in 6.0h, re-anchoring five_hour onto cycle 2.
    usage['accounts']['claude']['windows'] = [
        {'id': 'seven_day', 'remaining_pct_before_reset': 0.0, 'seconds_until_reset': 6.0 * 3600},
        {'id': 'five_hour', 'remaining_pct_before_reset': 0.0, 'seconds_until_reset': 0.5 * 3600},
    ]
    # Live reservation occupying ~95% of five_hour cycle 2 ([5.5h, 10.5h]), leaving cycle 1 open.
    rec = {'stage': 'dispatch', 'dispatch_id': 'future-c2', 'state': 'started',
           'at': at(6.0), 'lease_until': at(8.0), 'expected_hours': 1.0,
           'expected_usd': (five_cap * 0.95) / w,
           'bundle': {'account': 'claude', 'model': bundle['model'], 'draws': ['five_hour']}}
    profile = {**fleet_fixture.PROFILE, 'axis_demand': dict(zip(axis_scores.FIVE_AXES, fleet_fixture.MID)),
               'expected_hours': 2.0, 'local_only': True}
    pub = copy.deepcopy(axis_scores.user_scores.load_public())

    def run(route):
        with patch.object(axis_scores.user_scores, 'load_public', return_value=pub):
            return allocator.plan({'objective': 't', 'hours': 2.0, 'profile': profile}, usage, NOW,
                                  accounts=acc, overrides=[], records=[rec],
                                  host_policy_config={'allowed_accounts': ['claude']}, route=route)

    auto_row = next(c for c in run({})['ranking'] if c['id'] == bid)
    assert auto_row.get('excluded')
    assert any('renewed availability after in-flight reservations' in e for e in auto_row['excluded'])

    named_row = next(c for c in run({'pinned_bundle': bid, 'user_named_bundle': bid})['ranking'] if c['id'] == bid)
    assert not named_row.get('excluded')
    assert 'five_hour' in (named_row.get('full_capacity_short') or {})
    assert named_row.get('capacity_warning')


def test_pool_inflight_reservation_conserves_current_room_and_saturates():
    spec = {'windows': {'five_hour': {'hours': 5.0}}, 'capacity_usd': {'five_hour': 14.0}}
    wspec = spec['windows']['five_hour']
    accounts = {'accounts': {'acct': spec}}
    policy = {'small_short_safety_margin_pct': 0, 'safety_margin_pct': 0}

    def pooled_ab():
        a = quota_pools.window_state(
            'five_hour', wspec,
            {'remaining_pct_before_reset': 10.0, 'seconds_until_reset': 3600.0},
            {'family': 'claude'}, NOW, 24)
        b = quota_pools.window_state(
            'five_hour', wspec,
            {'remaining_pct_before_reset': 100.0, 'seconds_until_reset': 3600.0},
            {'family': 'claude'}, NOW, 24)
        return quota_pools.pool_row({'id': 'five_hour', 'hours': 5.0, 'short': True},
                                    [{**a, 'position': 1}, {**b, 'position': 2}])

    def hold(did, total_pct):
        return {'stage': 'dispatch', 'dispatch_id': did, 'state': 'started',
                'at': NOW.isoformat(), 'lease_until': at(3.0), 'expected_hours': 2.0,
                'expected_usd': 14.0 * total_pct / 100.0,
                'bundle': {'account': 'acct', 'model': 'x', 'draws': ['five_hour']}}

    # 150% over 2h across a 1h reset: 75% current (A=10, B=65), 75% cycle 1 (A=37.5, B=37.5).
    got, _, deducted_pct = quota_pools.reserve_inflight(
        'acct', spec, 'five_hour', wspec, pooled_ab(), [hold('r150', 150.0)], accounts, policy, NOW)
    assert math.isclose(deducted_pct, 75.0)
    assert math.isclose(got['remaining'], 35.0)
    assert math.isclose(got['future_reserved_pct'][1], 75.0)
    assert math.isclose(got['members'][0]['future_reserved_pct'][1], 37.5)
    assert math.isclose(got['members'][1]['future_reserved_pct'][1], 37.5)

    # Saturated 260% over 2h across a 1h reset: 130% current > 110% room; clamps to 0 with no leak into cycle 1.
    sat, _, sat_deducted = quota_pools.reserve_inflight(
        'acct', spec, 'five_hour', wspec, pooled_ab(), [hold('r260', 260.0)], accounts, policy, NOW)
    assert math.isclose(sat_deducted, 110.0)
    assert math.isclose(sat['remaining'], 0.0)
    assert math.isclose(sat['future_reserved_pct'][1], 130.0)
    assert math.isclose(sat['members'][0]['future_reserved_pct'][1], 65.0)
    assert math.isclose(sat['members'][1]['future_reserved_pct'][1], 65.0)


def test_pool_inflight_hold_below_floor_blocks_immediate_launch():
    import allocator
    import axis_scores
    import route_simulation as sim
    import test_fleet_parity
    from unittest.mock import patch

    acc = copy.deepcopy(sim.fresh_accounts(test_fleet_parity.shipped_template(), test_fleet_parity.snapshot()))
    same_plan(acc)
    overlaid = axis_scores.five_axis_overlay(acc)['accounts']['claude-2']
    five_cap = quota_economy.capacity_usd(overlaid, 'five_hour')
    bid, bundle = next((k, v) for k, v in acc['accounts']['claude-2']['bundles'].items()
                       if v.get('model') == 'claude-opus-5-5' and v.get('effort') == 'high')
    w = quota_economy.window_weight(
        overlaid, 'five_hour', quota_economy.weight_model(overlaid, bundle['model'], acc))
    usage = sim.snapshot(sim.synthetic_document(acc, NOW, sim.STATES['ample']), acc, NOW)
    usage['accounts']['claude-2']['windows'] = [
        usage_reading.window_state(raw_pool([(20.0, 100.0), (20.0, 100.0)], 'seven_day'), NOW),
        usage_reading.window_state(raw_pool([(90.0, 1.0), (0.0, 1.0)], 'five_hour'), NOW),
    ]
    # 210% over 2h across a 1h reset -> 105% current hold against 110% room -> 5% left (below short-window floor).
    rec = {'stage': 'dispatch', 'dispatch_id': 'pool-hold', 'state': 'started',
           'at': NOW.isoformat(), 'lease_until': at(3.0), 'expected_hours': 2.0,
           'expected_usd': (five_cap * 2.10) / w,
           'bundle': {'account': 'claude-2', 'model': bundle['model'], 'draws': ['five_hour']}}
    profile = {**fleet_fixture.PROFILE, 'axis_demand': dict(zip(axis_scores.FIVE_AXES, fleet_fixture.MID)),
               'expected_hours': 1.0, 'local_only': True}
    pub = copy.deepcopy(axis_scores.user_scores.load_public())
    with patch.object(axis_scores.user_scores, 'load_public', return_value=pub):
        decision = allocator.plan({'objective': 't', 'hours': 1.0, 'profile': profile}, usage, NOW,
                                  accounts=acc, overrides=[], records=[rec],
                                  host_policy_config={'allowed_accounts': ['claude-2']}, route={})
    c2_rows = [c for c in decision['ranking'] if c['bundle']['account'] == 'claude-2']
    assert c2_rows
    for row in c2_rows:
        assert row.get('excluded') or (row.get('available_in_hours') or 0.0) > 0.0, row['id']


def test_deferred_rolling_cycle_keeps_committed_boundaries():
    import allocator
    import axis_scores
    import route_simulation as sim
    from unittest.mock import patch

    acc = fleet_fixture.Fleet().accounts
    overlaid = axis_scores.five_axis_overlay(acc)
    spec = overlaid['accounts']['claude']
    cap = quota_economy.capacity_usd(spec, 'five_hour')
    bid = 'sonnet55_high'
    bundle = acc['accounts']['claude']['bundles'][bid]
    model = quota_economy.weight_model(spec, bundle['model'], acc)
    weight = quota_economy.window_weight(spec, 'five_hour', model)
    dur, _ = quota_economy.duration_at(overlaid['models'][bundle['model']], bundle['effort'])
    hours = 4.75 / dur
    profile = {**fleet_fixture.PROFILE, 'axis_demand': dict(zip(axis_scores.FIVE_AXES, fleet_fixture.MID)),
               'expected_hours': hours}
    records = [
        {'stage': 'dispatch', 'dispatch_id': f'future-{start}', 'state': 'started',
         'at': at(start), 'lease_until': at(12.), 'expected_hours': .5,
         'expected_usd': cap*pct/weight/100,
         'bundle': {'account': 'claude', 'model': bundle['model'], 'draws': ['five_hour']}}
        for start, pct in ((5.5, 5), (10.5, 99))]
    def run(start, named=False):
        usage = sim.snapshot(sim.synthetic_document(acc, NOW, sim.STATES['ample']), acc, NOW)
        usage['accounts']['claude']['windows'] = [
            {'id': 'five_hour', 'remaining_pct_before_reset': 0., 'seconds_until_reset': .5*3600},
            {'id': 'seven_day', 'remaining_pct_before_reset': 0., 'seconds_until_reset': start*3600},
        ]
        plan = allocator.plan({'objective': 't', 'hours': hours, 'profile': profile},
                              usage, NOW, accounts=copy.deepcopy(acc), overrides=[], records=records,
                              host_policy_config={'allowed_accounts': ['claude']},
                              route={'pinned_bundle': bid, 'user_named_bundle': bid} if named else {})
        return next(c for c in plan['ranking'] if c['id'] == bid)

    assert not run(5.5)['excluded']
    assert run(6.)['excluded']
    named = run(6., True)
    assert not named['excluded'] and 'five_hour' in named['full_capacity_short'] and named['capacity_warning']
    priced = next(w for w in named['economy']['windows'] if w['window'] == 'five_hour')
    assert math.isclose(priced['reset_in_hours'], 4.5)
    rate = quota_economy.unit_rate(spec, 'five_hour', model, overlaid['models'][bundle['model']]) * cap / 100
    assert math.isclose(priced['spend_before_reset'], rate * 4.5)
    assert math.isclose(priced['spend_after_reset'], priced['spend_usd'] - rate * 4.5)
    assert priced['spend_after_reset'] > 0
    assert run(10.5)['excluded']
