"""Quota economy: task-adjusted pressure on the same demand step as continuity."""

import math

import axis_scores
import fast_modes
import provider_inventory
import quota_pools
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


def health_factor(time_left, room):
    """Squared pressure for a clock (actual or task-adjusted) and remaining quota, both dimensionless."""
    return (time_left / (time_left + room)) ** 2 if room > 0 else 1.0


def five_axis_pace_cost(rec, spend_usd, task_hours, step_sd, *, reference_spend, start_offset_hours=0.0,
                        share=1.0):
    """Scale each segment's clock by sqrt(S/S0) before computing pressure (d-798d68faa6).
    Only the physical draw uses `share`. The unscaled clock still drives health and pace diagnostics."""
    if reference_spend <= 0:
        raise ValueError('Quota pricing requires a positive reference spend.')
    spend = max(0.0, spend_usd)
    draw = spend * share
    hours = max(0.0, task_hours)
    period = rec['period_hours']
    used = min(1.0, rec['used_usd'] / rec['capacity_usd'])
    delay = 0.0 if rec['unstarted'] else max(0.0, start_offset_hours)
    # Non-resetting balances have no expiry discount. A rolling seat consumes one count instantly.
    left = min(period, max(0.0, rec['reset_hours'] - delay)) if period else None
    time_left = left / period if period else 1.0
    room = 1 - used
    first = 1.0
    slack = 1 - time_left - used
    before = draw
    if period and hours > left:
        # Uniform burn splits S and S0 in the same proportion; every later segment starts fresh.
        first = left / hours
        before = draw * first
        tail = (hours - left) % period or period
        end_used = draw * (tail / hours) / rec['capacity_usd']
        end_elapsed = tail / period
    else:
        end_used = used + draw / rec['capacity_usd']
        end_elapsed = 1 - time_left + hours / period if period else 0.0

    def pressure(scale):
        return (first * health_factor(time_left * scale, room)
                + (1 - first) * health_factor(scale, 1.0))

    ratio = spend / reference_spend
    effective = pressure(math.sqrt(ratio)) if spend else 0.0
    cost = step_sd * effective
    if spend:
        price = cost / spend
    elif first and not room and step_sd:
        price = None  # exhausted: a positive task pays for lost capacity, so Q/S has no finite limit
    else:
        # Limit of Q/S at zero draw, averaged over the same current and fresh segments.
        slope = (time_left / room) ** 2 if room else 0.0
        price = step_sd * (first * slope + (1 - first)) / reference_spend
    return {
        'health_factor': pressure(1.0), 'spend_ratio': ratio, 'effective_pressure': effective,
        'cost': cost, 'quota_price': price,
        'pace_slack': slack, 'over_start': max(0.0, -slack),
        'over_end': max(0.0, min(1.0, end_used) - end_elapsed),
        'spend_before': before, 'spend_after': draw - before,
    }


# The 63 non-zero mixes of the three thinking categories (used by `route_simulation.py` grid sweeps; not used in pricing).
FIVE_AXIS_DEMAND_GRID = tuple(
    {'creativity': d1, 'coding': d2, 'aesthetics': d3, 'tool_operation': 0}
    for d1 in range(4) for d2 in range(4) for d3 in range(4) if (d1 or d2 or d3)
)


class FiveAxisEconomy:
    """A window's own health and the cost of one standard task, independent of the competing routes."""

    def __init__(self, pool, accounts, policy, task, extra=()):
        self.step_sd = task['five_axis_continuity']
        self.reference_spend = task['hours'] * accounts['_five_axis']['anchor_usd_per_hour']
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

    def member_records(self, wkey, st, cap, spend):
        """Health has a fixed population, not a spend-dependent denominator. A depleted but
        counted member still reflects lost capacity; its draw can be zero. Held members stay out."""
        if not st.get('members'):
            rec = five_axis_window_recovery(st, cap)
            return [] if rec is None else [(st, rec, 1.0)]
        known = [m for m in st['members'] if m.get('known')]
        serving = [m for m in known if not m.get('held')] or known
        shares = {id(m): share for m, share in quota_pools.shares(st, 100.0 * spend / cap)}
        return [(m, five_axis_window_recovery(m, cap), shares.get(id(m), 0.0)) for m in serving]

    def price_window(self, wid, recs, spend, hours, offset=0.0):
        """Average each member's task-adjusted pressure, not the clocks or physical draw shares."""
        reference = 1.0 if wid == 'cadence' else self.reference_spend
        terms = [five_axis_pace_cost(rec, spend, hours, self.step_sd, reference_spend=reference,
                                     start_offset_hours=max(offset, m.get('start_offset_hours', 0.0)), share=share)
                 for m, rec, share in recs]

        def mean(key):
            return math.fsum(t[key] for t in terms) / len(terms)

        effective = mean('effective_pressure')
        cost = self.step_sd * effective
        price = None if any(t['quota_price'] is None for t in terms) else mean('quota_price')
        row = dict(cost=cost, opportunity_cost=cost, step_sd=self.step_sd,
                   reference_spend=reference, health_factor=mean('health_factor'),
                   spend_ratio=terms[0]['spend_ratio'], effective_pressure=effective,
                   quota_price=price, pace_slack=mean('pace_slack'),
                   need_start=mean('over_start'), need_end=mean('over_end'),
                   spend_before_reset=math.fsum(t['spend_before'] for t in terms),
                   spend_after_reset=math.fsum(t['spend_after'] for t in terms))
        return row, terms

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
            # Window-level quote at zero draw, before any candidate's duration or reset split.
            quote, raw = self.price_window(wkey[1], recs, 0.0, 0.0)
            terms = [{'need_probability': t['over_start'], 'quota_price': t['quota_price'],
                      'health_factor': t['health_factor']} for t in raw]
            agg = pool_record(st, cap, recs)
            period = agg['period_hours']
            out.append({
                'label': f'{wkey[0]}/{wkey[1]}', 'quota_source': wkey[0], 'window': wkey[1],
                'capacity_usd': round(agg['capacity_usd'], 2), 'used_usd': round(agg['used_usd'], 2),
                'recovery_line_usd': round(agg['line_now_usd'], 2),
                'period_hours': None if period is None else round(period, 2),
                'elapsed_hours': None if period is None else round(period - agg['reset_hours'], 2),
                'reset_in_hours': None if agg['reset_hours'] == float('inf') else round(agg['reset_hours'], 2),
                'need_probability': round(quote['need_start'], 4),
                'health_factor': round(quote['health_factor'], 6),
                'quota_price': None if quote['quota_price'] is None else round(quote['quota_price'], 6),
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
            **{k: None if v is None else round(v, 6 if k in ('quota_price', 'cost') else 4) for k, v in terms.items()}}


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
    """Charge the largest window cost once. Fast variants are priced separately at their real burn;
    a forced fast replaces the base. Return the per-window quotes for the quota-line view."""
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
                'expected_quota_usd': spend, 'chain_quota_usd': round(chain_usd, 2), 'after_usd': round(rem_usd - spend, 2),
                'used_usd': round(rec['used_usd'], 2), 'line_now_usd': round(rec['line_now_usd'], 2),
                'period_hours': None if period is None else round(period, 2),
                'elapsed_hours': None if period is None else round(period - reset_h, 2),
                'reset_hours': None if reset_h == float('inf') else reset_h,
                'end_hours': None if end_h == float('inf') else end_h, 'expires_first': end_h < reset_h,
                'stale': st['stale'], 'priced': False, 'cost': 0.0, 'opportunity_cost': 0.0, 'pace_slack': 0.0,
                **({k: st[k] for k in ('natural_reset_hours', 'expected_reset_at') if k in st}),
            }
            if spend > 0:
                terms, gots = econ.price_window(wid, recs, spend, econ_h, st.get('start_offset_hours', 0.0))
                row.update(priced=True, **terms)
                if st.get('members'):
                    row['members'] = [member_view(m, m_rec, {'quota_price': g['quota_price'], 'need_start': g['over_start'],
                                                             'health_factor': g['health_factor'],
                                                             'effective_pressure': g['effective_pressure'],
                                                             'cost': g['cost'] / len(gots), 'spend_quota_usd': spend * share})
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
                                           'elapsed_hours', 'cost', 'quota_price', 'step_sd', 'reference_spend',
                                           'health_factor', 'spend_ratio', 'effective_pressure', 'need_start',
                                           'need_end', 'spend_before_reset', 'spend_after_reset')}
                        | {'spend_usd': r['expected_quota_usd'], 'spend_unit': 'dispatch' if r['window'] == 'cadence' else 'quota_equivalent_usd',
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
        chain_usd = step_usd if cad_instant else float(c.get('chain_usd') or step_usd)
        fast_cand = c.get('_five_fast_candidate')
        if fast_cand and task.get('force_fast'):
            five_axis_make_fast(c, fast_cand, 'user_override')
            if task.get('worker') and not worker_sessions.worker_worn(task['worker'], policy):
                wb = task['worker'].get('bundle')
                w_ok = not (task.get('read_only_review') and task['worker'].get('read_only_review') is False)
                f_resumes = w_ok and (wb == c['id'] or (wb == c.get('base_id') and bool(task['worker'].get('fast'))))
                c['action'] = 'resume' if f_resumes else 'switch'
                c['components']['continuity'] = (
                    task['five_axis_continuity'] if f_resumes and task['coupling'] in ('medium', 'high') else 0.0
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
                    task['five_axis_continuity'] if f_resumes and task['coupling'] in ('medium', 'high') else 0.0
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
