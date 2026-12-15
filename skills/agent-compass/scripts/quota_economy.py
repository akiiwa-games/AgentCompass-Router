"""Quota economy and pace pricing: usd rates, window recovery progress, and bounded pace cost."""

import fast_modes
import provider_inventory
import quota_pools
import axis_scores
import worker_sessions


def capacity_usd(spec, wid):
    """API-priced dollars one full window allows (the account's `capacity_usd`: community data by plan, or a metered
    account's own prepaid budget), or None when it is unknown."""
    value = (spec.get('capacity_usd') or {}).get(wid)
    return float(value) if value else None


def scoring_effort(bundle, info):
    """The effort a bundle is scored at: its own, else its model's `fixed_effort` (a harness that cannot set one runs
    at the upstream's fixed level; the launcher still passes no effort)."""
    return bundle.get('effort') or (info or {}).get('fixed_effort')


def weight_model(spec, model, accounts):
    """Resolve aliases only when the window's quota family declares weighted models."""
    if not spec.get('quota_weights') or not model or model in spec['quota_weights']:
        return model
    import account_fleet
    return account_fleet.canonical(model, accounts)


def window_weight(spec, wid, model):
    """Metered quota dollars per list-price dollar; absent declarations leave list-price spend unchanged."""
    row = (spec.get('quota_weights') or {}).get(model) or {}
    return (row.get(wid) or row.get('*') or {}).get('value', 1.0)


def unit_rate(spec, wid, model, info=None):
    """Percent of the window this bundle spends per worker-hour, or None when the window has no cited capacity: the hour's
    list-price dollars (the model's `usd_per_hour`, a rate, so effort is in the hours and not here) over the window's
    dollars (`capacity_usd`), after the window's declared per-model weight. A model with no cited usd is unpriced: 0.0, and rule B keeps it out of automatic routing on a
    metered account."""
    capacity, usd = capacity_usd(spec, wid), (info or {}).get('usd_per_hour')
    if capacity and usd:
        return 100 * usd * window_weight(spec, wid, model) / capacity
    return 0.0 if usd_unpriced(model, info) else None


def bundle_task_usd(spec, model, hours, info=None, context_burn=1.0):
    """Expected API-equivalent task budget in USD for `hours` active worker-hours (`hours * usd_per_hour * context_burn`)."""
    if spec.get('unlimited') or spec.get('unmetered'):
        return 0.0
    return hours * model_usd_per_hour(model, info) * context_burn


def duration_at(info, effort):
    """(multiplier, basis) of the time a task takes this model at `effort`, a multiple of the anchor's Artificial Analysis
    Time/Task at High: the data's `duration.by_effort` and the basis of that entry (a listing at the effort, a fitted arena
    listing, a series effort conversion or a declared same model). An effort off the scale, and a bundle that names no
    effort, read the effort the data declares (axis_scores.reading_effort). (None, None) when the data has no time at that
    effort: nothing stands in."""
    state = (info or {}).get('five_axis') or {}
    five = state.get('duration') or {}
    key = axis_scores.reading_effort(state, effort)
    mult = (five.get('by_effort') or {}).get(key)
    if isinstance(mult, (int, float)) and not isinstance(mult, bool) and mult > 0:
        return float(mult), (five.get('basis_by_effort') or {}).get(key) or {}
    return None, None


def usd_unpriced(model, info=None):
    """True when the model has no cited `usd_per_hour` (the data's value was removed, never defaulted). It prices at 0.0 and
    leaves automatic routing on a metered account."""
    return (info or {}).get('usd_per_hour') is None


def model_usd_per_hour(model, info=None):
    """List-price dollars of one active worker-hour at High (`usd_per_hour`). A model without one prices at 0 instead of a
    silent default: rule B keeps it out of automatic routing on a metered account, and a named dispatch carries a note
    that its cost is not priced."""
    usd = (info or {}).get('usd_per_hour')
    return 0.0 if usd is None else float(usd)


def five_axis_window_recovery(state, cap_usd):
    """One quota window on its own clock: capacity C, used U (in-flight leases included), elapsed fraction e of the
    period and the reset. `line_now_usd` = C * e is the recovery line: the pace at which the period's capacity just
    runs out at reset.

    Starter allowances and rolling cadence limits (`hours is None` or `inf`, `reset_hours` inf) never reset: the clock
    does not run, e = 0. Rolling windows that start their clock on first use (`state.get('unstarted')`) start at e = 0
    with U = 0. Nothing here reads a history: only the period's own readings."""
    if not cap_usd or cap_usd <= 0 or not state or not state.get('known'):
        return None
    full = float(state.get('full', 100.0) or 100.0)
    pool_cap = cap_usd * (full / 100.0)
    rem_pct = float(state.get('remaining', full))
    used_usd = max(0.0, (full - rem_pct) / 100.0 * cap_usd)
    hours = state.get('hours')
    reset_h = state.get('reset_hours')
    if hours is None or reset_h is None or hours == float('inf') or reset_h == float('inf') or float(hours) <= 0:
        return {'capacity_usd': pool_cap, 'used_usd': used_usd, 'elapsed_frac': 0.0, 'line_now_usd': 0.0,
                'period_hours': None, 'reset_hours': float('inf'), 'unstarted': False}
    L = float(hours)
    if state.get('unstarted') and used_usd <= 1e-9:
        return {'capacity_usd': pool_cap, 'used_usd': 0.0, 'elapsed_frac': 0.0, 'line_now_usd': 0.0,
                'period_hours': L, 'reset_hours': L, 'unstarted': True}
    tau = max(0.0, min(L, float(reset_h)))
    elapsed = (L - tau) / L
    return {'capacity_usd': pool_cap, 'used_usd': used_usd, 'elapsed_frac': elapsed, 'line_now_usd': pool_cap * elapsed,
            'period_hours': L, 'reset_hours': tau, 'unstarted': False}


def five_axis_pace_cost(rec, spend_usd, task_hours, step_sd, *, start_offset_hours=0.0):
    """Pace-based quota cost for one window record (owner decision d-c1524c5aa2):
    cost = over * step_sd, where `over = max(0, u_end - e_end)` is how far the window's used share `u_end` runs ahead
    of its recovery-line elapsed fraction `e_end` once this task's spend lands, and `step_sd` is one demand level
    (`t3 - t2` in panel SDs, `task['five_axis_continuity']`).

    At or below the recovery line (`u_end <= e_end`), cost is 0 and `pace_slack = e_start - u_start` measures how far
    behind pace the window sits (used as a tie-break so lagging windows are spent before they expire). Above the
    recovery line, `over` rises linearly in used share up to 1.0 (cost capped at one demand level `step_sd`).
    A task that crosses the window reset is split by time: the pre-reset segment ends at the reset (`e_end = 1.0`),
    and each subsequent period starts fresh (`U = 0, e = 0`), weighted by time share.

    Returns {'cost', 'over', 'over_start', 'over_end', 'pace_slack', 'quota_price', 'spend_before', 'spend_after'}."""
    cap = float(rec['capacity_usd'])
    used = max(0.0, float(rec['used_usd']))
    spend = max(0.0, float(spend_usd))
    step = max(0.0, float(step_sd or 0.0))
    raw_hours = max(0.0, float(task_hours or 0.0))
    hours = max(1e-9, raw_hours)
    period = rec.get('period_hours')
    tau = rec.get('reset_hours')
    unstarted = bool(rec.get('unstarted'))
    delay = 0.0 if unstarted else max(0.0, float(start_offset_hours or 0.0))
    tau_at_start = None if tau is None or tau == float('inf') else max(0.0, float(tau) - delay)
    if cap <= 0:
        return {'cost': 0.0, 'over': 0.0, 'over_start': 0.0, 'over_end': 0.0, 'pace_slack': 0.0,
                'quota_price': 0.0, 'spend_before': spend, 'spend_after': 0.0}

    if period is None or tau_at_start is None or period <= 0:
        e_start = 0.0
        e_end_now = 0.0
        crossing = False
        before, after = spend, 0.0
    else:
        e_start = 0.0 if unstarted else max(0.0, min(1.0, (period - tau_at_start) / period))
        crossing = raw_hours > 0 and tau_at_start < hours - 1e-12
        before = spend * (tau_at_start / hours) if crossing else spend
        after = spend - before
        run_now = tau_at_start if crossing else raw_hours
        e_end_now = min(1.0, e_start + run_now / period)

    u_start = min(1.0, used / cap)
    u_end_now = min(1.0, (used + before) / cap)
    over_start = max(0.0, u_start - e_start)
    over_now = max(0.0, u_end_now - e_end_now)
    # Window's current pace slack (before this candidate's own burn) so equal-N variants on the same window
    # (e.g. plain vs +fast under the recovery line) tie on pace_slack and fall through to completion_hours.
    pace_slack = e_start - u_start

    if crossing and after > 0 and period and period > 0:
        full_periods, tail_hours = divmod(hours - tau_at_start, period)
        full_spend = spend * (period / hours)
        tail_spend = spend * (tail_hours / hours)
        # In a full renewed period, elapsed reaches 1.0 at the period end, so u_full - 1.0 <= 0 unless spend exceeds cap.
        over_full = max(0.0, min(1.0, full_spend / cap) - 1.0)
        e_tail = min(1.0, tail_hours / period)
        u_tail = min(1.0, tail_spend / cap)
        over_tail = max(0.0, u_tail - e_tail)
        w_now = tau_at_start / hours
        w_full = (full_periods * period) / hours
        w_tail = tail_hours / hours
        over = w_now * over_now + w_full * over_full + w_tail * over_tail
        over_end = over_full if full_periods and tail_hours <= 1e-12 else over_tail
    else:
        over = over_now
        over_end = over_now

    cost = over * step
    quota_price = (step / cap) if (over > 0.0 and cap > 0.0) else 0.0
    return {
        'cost': cost,
        'over': over,
        'over_start': over_start,
        'over_end': over_end,
        'pace_slack': pace_slack,
        'quota_price': quota_price,
        'spend_before': before,
        'spend_after': after,
    }


# The 63 non-zero mixes of the three thinking categories (used by `route_simulation.py` grid sweeps; not used in pricing).
FIVE_AXIS_DEMAND_GRID = tuple(
    {'creativity': d1, 'coding': d2, 'aesthetics': d3, 'tool_operation': 0}
    for d1 in range(4) for d2 in range(4) for d3 in range(4) if (d1 or d2 or d3)
)


def five_axis_step_scale(demand, targets):
    """One demand level (t3 - t2) on the task's own demand-weighted `fit` scale, in panel standard deviations."""
    active = axis_scores.five_axis_targets(demand or {}, targets or {})
    num, den = 0.0, 0
    for axis, weight in (demand or {}).items():
        if not weight or weight <= 0 or axis not in active:
            continue
        gap = ((targets or {}).get(axis) or {}).get('continuity')
        if isinstance(gap, (int, float)) and gap > 0:
            num += weight * float(gap)
            den += weight
    return num / den if den else 0.0


class FiveAxisEconomy:
    """Pace-based quota economy for one plan (owner decision d-c1524c5aa2).

    Every window w = (quota source, window id) is priced solely on its own recovery clock and used share:
    `cost = max(0, u_end - e_end) * step_sd`, where `step_sd` is one demand level (`t3 - t2`, demand-weighted to match
    `five_axis_fit`). No other account's candidates, demand grid, value ladder, or arrival tail enters a window's cost."""

    def __init__(self, pool, accounts, policy, task, extra=()):
        targets = ((accounts or {}).get('_five_axis') or {}).get('targets') or {}
        demand = (task or {}).get('five_axis_demand') or {}
        self.step_sd = five_axis_step_scale(demand, targets) or max(0.0, float((task or {}).get('five_axis_continuity') or 0.0))
        self.entries = []
        self.points = {}
        for c in [*pool, *extra]:
            qsrc = provider_inventory.quota_source(c['bundle']['account'], accounts)
            states = {wid: (st, cap) for wid, (_, st, cap, _) in (c.get('_five_window_states') or {}).items()}
            if not states:
                continue
            w_spend = c.get('_five_window_spend')
            spend = float(w_spend) if w_spend is not None else float(c.get('expected_usd') or 0.0)
            hours = 0.0 if c.get('_five_cadence_instant') else float(c.get('_five_econ_hours') or c.get('expected_hours') or 0.0)
            spec = quota_pools.serving_spec(c['bundle']['account'], accounts)
            model = weight_model(spec, c['bundle']['model'], accounts)
            weighted = {wid: spend * window_weight(spec, wid, model) for wid in states}
            entry = {'window_spend': weighted, 'cand': c, 'qsrc': qsrc, 'startable': not c.get('_five_long_wait'),
                     'states': states, 'hours': hours, 'fit': float(c['components'].get('fit') or 0.0)}
            self.entries.append(entry)
        drawn = {}
        for e in self.entries:
            for wid in e['states']:
                drawn.setdefault((e['qsrc'], wid), []).append(e)
        for wkey, rows in drawn.items():
            self.points[wkey] = [e for e in rows if e['startable']] or rows

    def rec(self, entry, wid):
        st, cap = entry['states'][wid]
        return self.member_records((entry['qsrc'], wid), st, cap, entry['window_spend'][wid])

    def record(self, wkey, st, cap, share=1.0):
        """The window's recovery record (None when the window is unreadable)."""
        return five_axis_window_recovery(st, cap)

    def member_records(self, wkey, st, cap, spend):
        """[(state, record, share)] of the windows that serve `spend` of window `wkey`: the window itself (share 1), or
        for a pool (`members`, quota_pools.pool_row) each member on its own window with its share of that spend by the
        pool's balanced split (`quota_pools.shares`)."""
        if not st.get('members'):
            rec = self.record(wkey, st, cap)
            return [] if rec is None else [(st, rec, 1.0)]
        out = []
        for m, share in quota_pools.shares(st, 100.0 * spend / cap if cap else None):
            rec = self.record(wkey, m, cap, share)
            if rec is not None:
                out.append((m, rec, share))
        return out

    def window_cost(self, wkey, rec, spend, econ_hours, start_offset_hours=0.0):
        """Pace cost of `spend` on window record `rec`."""
        return five_axis_pace_cost(rec, spend, econ_hours, self.step_sd, start_offset_hours=start_offset_hours)

    def report(self):
        """One block per priced window for the plan's `system.quota_windows` (and the quota-line view): its state and
        current pace excess. Only windows some eligible candidate draws appear."""
        out = []
        for wkey in sorted(self.points):
            e = self.points[wkey][0]
            st, cap = e['states'][wkey[1]]
            recs = self.rec(e, wkey[1])
            if not recs:
                continue
            best = max((p['fit'] for p in self.points[wkey] if p['window_spend'][wkey[1]] > 0), default=0.0)
            terms = []
            for _, rec, _ in recs:
                c_usd = float(rec['capacity_usd'])
                u_frac = min(1.0, float(rec['used_usd']) / c_usd) if c_usd > 0 else 0.0
                over = max(0.0, u_frac - float(rec.get('elapsed_frac') or 0.0))
                qprice = (self.step_sd / c_usd) if (over > 0.0 and c_usd > 0.0) else 0.0
                terms.append({'need_probability': over, 'quota_price': qprice})
            agg = pool_record(st, cap, recs)
            period = agg['period_hours']
            out.append({
                'label': f'{wkey[0]}/{wkey[1]}', 'quota_source': wkey[0], 'window': wkey[1],
                'capacity_usd': round(agg['capacity_usd'], 2), 'used_usd': round(agg['used_usd'], 2),
                'recovery_line_usd': round(agg['line_now_usd'], 2),
                'period_hours': None if period is None else round(period, 2),
                'elapsed_hours': None if period is None else round(period - agg['reset_hours'], 2),
                'reset_in_hours': None if agg['reset_hours'] == float('inf') else round(agg['reset_hours'], 2),
                'need_probability': round(sum(t['need_probability'] * r[2] for t, r in zip(terms, recs)), 4),
                'quota_price': round(sum(t['quota_price'] * r[2] for t, r in zip(terms, recs)), 6),
                'best_fit': round(best, 4), 'candidates': len(self.points[wkey]),
                **({'members': [member_view(m, rec, t) for (m, rec, _), t in zip(recs, terms)]}
                   if st.get('members') else {}),
            })
        return out


def pool_record(st, cap, recs):
    """The window as one record for display: the record itself, or for a pool its members' summed capacity and use (every
    known member, so a member at 0 still shows as spent), the pool's own reset (the next partial refill) and period."""
    if not st.get('members'):
        return recs[0][1]
    known = [five_axis_window_recovery(m, cap) for m in st['members'] if m.get('known')]
    known = [r for r in known if r is not None]
    reset = st.get('reset_hours')
    hours = st.get('hours')
    period = None if hours is None or hours == float('inf') else float(hours)
    tau = float('inf') if reset is None or reset == float('inf') or period is None else max(0.0, min(period, float(reset)))
    return {'capacity_usd': sum(r['capacity_usd'] for r in known), 'used_usd': sum(r['used_usd'] for r in known),
            'line_now_usd': sum(r['line_now_usd'] for r in known), 'period_hours': period, 'reset_hours': tau,
            'unstarted': all(r['unstarted'] for r in known)}


def member_view(m, rec, terms):
    # Monetary terms here are denominated in quota-equivalent dollars.
    """One pool member's row in a capacity or report block, by its position alone (owner 2026-11-24: the decision
    snapshot written to the ledger keeps no label; the masked label stays on the usage reading the tray hover reads)."""
    return {'position': m.get('position'), 'capacity_usd': round(rec['capacity_usd'], 2),
            'used_usd': round(rec['used_usd'], 2),
            'reset_in_hours': None if rec['reset_hours'] == float('inf') else round(rec['reset_hours'], 2),
            **{k: round(v, 6 if k in ('quota_price', 'cost') else 4) for k, v in terms.items()}}


def five_axis_make_fast(c, fast_cand, reason):
    """Turn candidate `c` into its fast-mode variant at the vendor's burn and speed (a separate candidate, priced at its
    real spend; round 13). The variant gets its own id (`fast_modes.variant_id`) and remembers the bundle it launches as
    (`base_id`), so a pinned bundle and the alternatives name exactly one variant (round 14)."""
    c['base_id'] = c['id']
    c['id'] = fast_modes.variant_id(c['id'])
    c['bundle']['fast'] = True
    c['components']['fast'] = True
    if reason:
        c['components']['fast_reason'] = reason
    c['expected_hours'] = round(fast_cand['hours'], 2)
    c['duration_hours'] = round(fast_cand['hours'], 4)
    c['expected_usd'] = round(fast_cand['step_usd'], 2)
    c['chain_usd'] = round(fast_cand['chain_usd'], 2)
    if fast_cand.get('unpriced'):
        c['notes'].append("fast mode (its burn and speed are not published: reserved at the plain mode's spend and duration)")
    else:
        c['notes'].append(f"fast mode ({fast_cand['price_multiplier']:g}x burn, up to {fast_cand['speed_multiplier']:g}x "
                          f"output speed: the vendor's upper bound, applied to the whole duration)")


def apply_five_axis_economy(candidates, eligible, task, accounts, policy, pool=None):
    """Pace-based quota economy (owner decision d-c1524c5aa2):
    cost_i = max(0, u_end - e_end) * step_sd, N = F + continuity + boost - cost, where `u_end` is the window's used
    share after this task, `e_end` is the recovery line's elapsed fraction at task end, and `step_sd` is one demand
    level (`t3 - t2`). Every window (long and 5-hour alike) prices on its own clock. A multi-window candidate pays its
    most expensive window (never both); when all windows are at or below pace (cost == 0), `pace_slack` records the
    largest lagging margin `e_start - u_start` so ties favour spending windows furthest behind pace before reset.
    Fast-mode variants are separate candidates appended to `candidates` and `eligible` at their real spend (a forced fast
    replaces the base). Returns the per-window report for the plan's `system.quota_windows`."""
    econ = FiveAxisEconomy(eligible if pool is None else pool, accounts, policy, task)
    base_hours = max(1e-6, float(task['hours'] or 0.0))

    def eval_windows(c, w_states, own_qsrc, base_spend, base_chain_usd, econ_h):
        rows = []
        spec = quota_pools.serving_spec(c['bundle']['account'], accounts)
        model = weight_model(spec, c['bundle']['model'], accounts)
        for wid, (wspec, st, cap_usd_w, _) in w_states.items():
            weight = window_weight(spec, wid, model)
            spend, chain_usd = base_spend * weight, base_chain_usd * weight
            recs = econ.member_records((own_qsrc, wid), st, cap_usd_w, spend)
            rec = pool_record(st, cap_usd_w, recs) if recs else None
            if rec is None:
                continue
            rem = st['remaining']
            rem_usd = rem * cap_usd_w / 100.0
            step_pct = (100.0 * spend / cap_usd_w) if cap_usd_w > 0 else 0.0
            chain_pct = (100.0 * chain_usd / cap_usd_w) if cap_usd_w > 0 else 0.0
            reset_h = rec['reset_hours']
            end_h = st['end_hours']
            period = rec['period_hours']
            row = {
                'window': wid, 'quota_source': own_qsrc,
                'short': bool(st.get('short')),
                'unstarted': bool(rec.get('unstarted')),
                'remaining': rem, 'full': st['full'], 'after': rem - step_pct, 'step_pct': step_pct, 'chain_pct': chain_pct,
                'capacity_usd': round(cap_usd_w, 2), 'remaining_usd': round(rem_usd, 2),
                'reserved_usd': round(st.get('reserved_usd', 0.0), 2),
                'expected_quota_usd': round(spend, 2), 'chain_quota_usd': round(chain_usd, 2), 'after_usd': round(rem_usd - spend, 2),
                'used_usd': round(rec['used_usd'], 2), 'line_now_usd': round(rec['line_now_usd'], 2),
                'period_hours': None if period is None else round(period, 2),
                'elapsed_hours': None if period is None else round(period - reset_h, 2),
                'reset_hours': None if reset_h == float('inf') else reset_h,
                'end_hours': None if end_h == float('inf') else end_h, 'expires_first': end_h < reset_h,
                'stale': st['stale'], 'priced': False, 'cost': 0.0, 'opportunity_cost': 0.0, 'pace_slack': 0.0,
                **({k: st[k] for k in ('natural_reset_hours', 'expected_reset_at') if k in st}),
            }
            if spend > 0:
                gots = [econ.window_cost((own_qsrc, wid), m_rec, spend * share, econ_h,
                                         start_offset_hours=max(float(m.get('start_offset_hours') or 0.0),
                                                                float(st.get('start_offset_hours') or 0.0)))
                        for m, m_rec, share in recs]
                unit_cost = float((1.0 + sum(float(g['cost']) * r[2] for g, r in zip(gots, recs))) - 1.0)
                pace_slack = sum(float(g['pace_slack']) * r[2] for g, r in zip(gots, recs))
                row.update(priced=True, cost=unit_cost, opportunity_cost=unit_cost, pace_slack=pace_slack,
                           quota_price=round(sum(g['quota_price'] * r[2] for g, r in zip(gots, recs)), 6),
                           need_start=round(sum(g['over_start'] * r[2] for g, r in zip(gots, recs)), 4),
                           need_end=round(sum(g['over_end'] * r[2] for g, r in zip(gots, recs)), 4),
                           spend_before_reset=round(sum(g['spend_before'] for g in gots), 2),
                           spend_after_reset=round(sum(g['spend_after'] for g in gots), 2))
                if st.get('members'):
                    row['members'] = [member_view(m, m_rec, {'quota_price': g['quota_price'], 'need_start': g['over_start'],
                                                             'cost': g['cost'], 'spend_quota_usd': spend * share})
                                      for (m, m_rec, share), g in zip(recs, gots)]
            rows.append(row)
        if not rows:
            return None
        binding = max(rows, key=lambda r: (r['cost'], not r['short'], -r['after']))
        priced = [r for r in rows if r['priced']]
        if binding['cost'] > 0.0:
            candidate_slack = binding['pace_slack']
        else:
            candidate_slack = max((r['pace_slack'] for r in priced), default=0.0)
        return binding, {
            'windows': [{k: r[k] for k in ('quota_source', 'window', 'capacity_usd', 'used_usd', 'period_hours',
                                           'elapsed_hours', 'cost', 'quota_price', 'need_start',
                                           'need_end', 'spend_before_reset', 'spend_after_reset')}
                        | {'spend_usd': r['expected_quota_usd'], 'spend_unit': 'quota_equivalent_usd',
                           'reset_in_hours': None if r['reset_hours'] is None else round(r['reset_hours'], 2)}
                        | ({'members': r['members']} if 'members' in r else {})
                        for r in priced],
            'cost': binding['cost'], 'pace_slack': candidate_slack,
            'need_end_max': max((r['need_end'] for r in priced), default=0.0),
            'binding_window': binding['window'] if binding['priced'] else None,
        }

    def price(c, w_states, own_qsrc, spend, chain_usd, econ_h):
        got = eval_windows(c, w_states, own_qsrc, spend, chain_usd, econ_h)
        binding, summary = got if got else (None, {'windows': [], 'cost': 0.0, 'pace_slack': 0.0,
                                                   'need_end_max': 0.0, 'binding_window': None})
        if binding is not None:
            c['capacity'] = binding
            c['expected_pct'] = round(binding['step_pct'], 2)
            c['chain_pct'] = round(binding['chain_pct'], 2)
        cost = float(summary['cost'])
        c['economy'] = summary
        c['components']['opportunity_cost'] = cost
        c['components']['pace_slack'] = float(summary['pace_slack'])
        c['components']['quota_price'] = binding.get('quota_price', 0.0) if binding and binding['priced'] else 0.0
        c['components']['need_probability'] = binding.get('need_start', 0.0) if binding and binding['priced'] else 0.0
        c['components']['need_probability_end'] = summary['need_end_max']
        resets = [w['reset_in_hours'] for w in summary['windows'] if w['reset_in_hours'] is not None]
        c['components']['earliest_reset_hours'] = min(resets) if resets else None
        if isinstance(c.get('five_axis_price'), dict):
            c['five_axis_price'].update(cost=cost, quota_price=c['components']['quota_price'],
                                        need_probability=c['components']['need_probability'],
                                        need_probability_end=c['components']['need_probability_end'])

    variants = []
    for c in list(eligible):
        w_states = c.get('_five_window_states') or {}
        own_qsrc = provider_inventory.quota_source(c['bundle']['account'], accounts)
        w_spend_override = c.get('_five_window_spend')
        cad_instant = bool(c.get('_five_cadence_instant'))
        econ_h = 0.0 if cad_instant else float(c.get('_five_econ_hours') or base_hours)
        step_usd = float(w_spend_override) if w_spend_override is not None else float(c.get('expected_usd') or 0.0)
        chain_usd = float(w_spend_override) if w_spend_override is not None else float(c.get('chain_usd') or step_usd)
        fast_cand = c.get('_five_fast_candidate')
        if fast_cand and task.get('force_fast'):
            five_axis_make_fast(c, fast_cand, 'user_override')
            if task.get('worker') and not worker_sessions.worker_worn(task['worker'], policy):
                wb = task['worker'].get('bundle')
                w_ok = not (task.get('read_only_review') and task['worker'].get('read_only_review') is False)
                f_resumes = w_ok and (wb == c['id'] or (wb == c.get('base_id') and bool(task['worker'].get('fast'))))
                c['action'] = 'resume' if f_resumes else 'switch'
                c['components']['continuity'] = (
                    round(task['five_axis_continuity'], 4) if f_resumes and task['coupling'] in ('medium', 'high') else 0.0
                )
            price(c, w_states, own_qsrc, fast_cand['step_usd'], fast_cand['chain_usd'], fast_cand['econ_hours'])
            continue
        if fast_cand:
            twin = {**c, 'bundle': dict(c['bundle']), 'components': dict(c['components']), 'notes': list(c['notes']),
                    'excluded': list(c['excluded']),
                    'five_axis_price': dict(c['five_axis_price']) if isinstance(c.get('five_axis_price'), dict) else None}
            five_axis_make_fast(twin, fast_cand, 'net_score')
            if task.get('worker') and not worker_sessions.worker_worn(task['worker'], policy):
                wb = task['worker'].get('bundle')
                w_ok = not (task.get('read_only_review') and task['worker'].get('read_only_review') is False)
                f_resumes = w_ok and (wb == twin['id'] or (wb == twin.get('base_id') and bool(task['worker'].get('fast'))))
                twin['action'] = 'resume' if f_resumes else 'switch'
                twin['components']['continuity'] = (
                    round(task['five_axis_continuity'], 4) if f_resumes and task['coupling'] in ('medium', 'high') else 0.0
                )
            price(twin, w_states, own_qsrc, fast_cand['step_usd'], fast_cand['chain_usd'], fast_cand['econ_hours'])
            variants.append(twin)
        price(c, w_states, own_qsrc, step_usd, chain_usd, econ_h)
    candidates.extend(variants)
    eligible.extend(variants)
    report = econ.report()
    for c in candidates:
        for priv in ('_five_axis_windows', '_five_window_states', '_five_econ_hours', '_five_chain_hours',
                     '_five_context_burn', '_five_fast_candidate', '_five_values', '_five_short_reasons',
                     '_five_long_wait',
                     '_five_window_spend', '_five_cadence_instant', '_five_blind_msg'):
            c.pop(priv, None)
    return report
