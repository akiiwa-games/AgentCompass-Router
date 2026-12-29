"""Candidate evaluation: one bundle against one task, its gates, exclusions (rule B) and breakdown."""


from datetime import datetime
import math

import cwd_policy
import fast_modes
import host_herdr
import host_policy
import launch_failures
import live_models
import model_latch
import provider_retry
import user_scores
import accounts_override
import auto_bundles
import account_fleet
import axis_scores
import quota_economy
import quota_exhaustion
import quota_overrides
import quota_pools
import task_intake
import transfer_repo
import usage_reading
import worker_sessions
import workspace_transfer
from model_resolution import model_pin_problem, split_model_effort


NEEDS_REPO_FILES_UNSENT = ("the classifier judged this work needs the repository's files (its profile) and the roll names no "
                           "--workspace: this worker runs remotely and would get the brief without the files")
METERED_LAST_RESORT = 'metered access is a last resort'
EXTRA_CREDITS_LAST_RESORT = 'subscription quota exhausted; extra credits available (last resort)'
QUOTA_READING_UNAVAILABLE = 'quota reading unavailable (no current observation of any window of this account, so its spend cannot be priced)'
# Round 15 (owner): every quota account has a weekly (long reset-period) window; one without is a surfaced data error, never
# a 5-hour-only account whose spend goes unpriced.
QUOTA_LONG_UNREAD = ('weekly quota reading unavailable (the account has a long reset-period window but no current or last-good '
                     'observation of it, only its 5-hour window is read, so its spend cannot be priced)')
QUOTA_NO_LONG_WINDOW = ('no weekly quota window (neither the account configuration nor the public capacity data gives this '
                        'account a long reset-period window, so its spend cannot be priced)')
QUOTA_DATA_ERRORS = (QUOTA_READING_UNAVAILABLE, QUOTA_LONG_UNREAD, QUOTA_NO_LONG_WINDOW)
# The two exclusions that are the user's routing preferences rather than facts. A route the user names lifts
# OUT_OF_AUTOMATIC_ROUTING (host policy governs only what the router chooses by itself); an explicit resume reaches
# prepare on such a route only when the user named it (roll.resume_out_of_routing), and prepare lifts both for it.
OUT_OF_AUTOMATIC_ROUTING = 'excluded by host policy'
UNCHECKED = 'unchecked in model management'
# The user's local settings that exclude a candidate, by kind (`local_settings`): host policy's allowed_accounts, the
# model-management checkbox, and the account's cwd_regex. Only the first two are lifted by a route the user names
# (route_judge.record_constraint refuses a named route outside cwd_regex).
LIFTED_BY_NAMING = ('allowed_accounts', 'checkbox')
# A declared dispatch cadence (quota_pools.cadence_window_state) is a pace of automatic routing, counted from this
# machine's launches, not a fact of the account: at its limit automatic routing defers on the window CADENCE until
# enough dispatches leave the window for one seat.
CADENCE = 'cadence'
# What only automatic routing is held to. A route the user names, and an explicit resume, reach past each:
# dispatch_registry.prepare lifts these exclusions by value and does not wait for these windows (router-internals.md,
# Pins). The account and model switches are lifted earlier too, for a named bundle (evaluate_bundle `user_named`).
AUTOMATIC_ROUTING_EXCLUSIONS = (OUT_OF_AUTOMATIC_ROUTING, UNCHECKED, EXTRA_CREDITS_LAST_RESORT)
AUTOMATIC_ROUTING_WAITS = (CADENCE,)
FAST_WAIT_REFUSAL = 'this candidate must wait for a window reset, and fast mode is offered only to one that can start now'
NAMED_MODEL = 'explicit model constraint'
NAMED_EFFORT = 'explicit effort constraint'
WORKER_CHOICE = (NAMED_MODEL, NAMED_EFFORT)


def said_exclusions(candidate):
    """What a caller reads for each exclusion of `candidate`: the two routing preferences in their owner's words
    (`host_policy.outside_routing`, `unchecked_routing`), naming the account or model and the setting, and that it is
    the user's own setting on this machine; every other exclusion as written. `excluded` keeps the two constants:
    `dispatch_registry.prepare` lifts them by value. A row `disabled` other than by the user's checkbox (`unchecked_by`)
    says its own fact: off by default in the shipped data (`auto_bundles.off_by_default`), or not seen by discovery,
    which its discovery exclusion already says."""
    bundle = candidate.get('bundle') or {}
    account, model = bundle.get('account'), bundle.get('model')
    said = {OUT_OF_AUTOMATIC_ROUTING: f'{host_policy.outside_routing(account)}: {host_policy.NOT_CHOSEN}',
            UNCHECKED: {'default': auto_bundles.off_by_default(account, model), 'discovery': None}.get(
                candidate.get('unchecked_by'), f'{host_policy.unchecked_routing(account, model)}: {host_policy.NOT_CHOSEN}')}
    return [said.get(reason, reason) for reason in candidate.get('excluded') or () if said.get(reason, reason) is not None]


def local_settings(candidate):
    """The kinds of the user's local settings that exclude `candidate` when they are all that excludes it, else None."""
    kinds = candidate.get('local_settings') or []
    return kinds if kinds and len(kinds) == len(candidate.get('excluded') or ()) else None


def renewed_horizon(renewed, req_hours, amount=None):
    """Hours of the work before the renewed window's next reset, counted from the renewal: the window's length for one
    account; for a pool each member's time to its own next reset weighted by its share of the work `amount`
    (quota_pools.hours_before; equal to the length when the members are in step)."""
    at = float(renewed['deferred_hours'])
    return quota_pools.hours_before(renewed, lambda s: min(float(req_hours), max(0.0, float(s.get('natural_reset_hours', s['reset_hours'])) - at)),
                                    amount)


def refill_note(renewed):
    """For a pool, which members the wait renews (by position): its next partial refill; '' for one account."""
    if not renewed.get('members'):
        return ''
    back = [str(m['position']) for m in renewed['members'] if m.get('deferred_hours') == renewed['deferred_hours']]
    return f"; the pool's next partial refill (member {', '.join(back)} of {len(renewed['members'])} renews)"


def binding_wait(available_at, waiting_on, hours, window, waits):
    """`(available_at, waiting_on)` once `window` also holds the candidate back for `hours`: a candidate held by several
    windows can start when the last of them returns, so the later reset sets the wait and its window is the one named.
    `waits` (window -> hours) keeps every window that holds it back, for what reaches past some of them."""
    waits[window] = hours
    return (hours, window) if hours >= (available_at or 0) else (available_at, waiting_on)


def renewal_capacity_refusal(wid, wspec, state, spec, policy, now, unit, context_burn, econ_hours, econ_chain_hours,
                             coupling, work_hours=None, start_offset_hours=0.0):
    """Why `wid`'s full renewed capacity cannot cover `work_hours` (default: the full post-reset task/chain demand)
    plus the window's safety margin, as `{'text', 'need_pct', 'full', 'margin_pct'}`, or None when it fits (or when
    `work_hours <= 0` enters no renewed period)."""
    if unit is None or (work_hours is not None and work_hours <= 0):
        return None
    full = state.get('full', 100.0)
    if state.get('short'):
        w_len = float(wspec.get('hours') or 0) or econ_hours
        hours_needed = econ_hours if work_hours is None else work_hours
        need_pct = min(hours_needed, w_len) * unit * context_burn
        margin_pct = quota_pools.short_window_limits(spec, wid, policy, now)[2]
        text = f'{wid} full capacity ({full:.0f}%) is short of the ~{need_pct:.1f}% the work needs plus {margin_pct}% margin'
    else:
        w_len = wspec.get('hours')
        if w_len is None:
            return None
        req_hours = econ_chain_hours if coupling == 'high' else econ_hours
        hours_needed = req_hours if work_hours is None else work_hours
        need_pct = min(hours_needed, float(w_len)) * unit * context_burn
        margin_pct = policy['safety_margin_pct']
        text = (f'{wid} full capacity ({full:.0f}%) is short of the ~{need_pct:.1f}% '
                f'the work needs per period plus {margin_pct}% margin')
    # Price/gate each future cycle's actual segment against commitments already held there.
    future = state.get('future_reserved_pct') or {}
    if future and w_len and math.isfinite(float(w_len)):
        period = float(w_len)
        # A pooled total is not enough if the gateway's modeled split assigns a draw
        # to one member whose own renewed cycle is already committed. Use that member's
        # reset, not the next aggregate reset. The aggregate margin rule below stays unchanged.
        if state.get('members') and work_hours is not None:
            req = econ_hours if state.get('short') or coupling != 'high' else econ_chain_hours
            draw = req * unit * context_burn
            start = start_offset_hours
            for member, share in quota_pools.shares(state, draw):
                if share <= 0:
                    continue
                first_reset = (start + period if member.get('unstarted')
                               else member.get('natural_reset_hours', member['reset_hours']))
                for cycle, reserved in (member.get('future_reserved_pct') or {}).items():
                    lo = first_reset + (cycle - 1) * period
                    overlap = max(0.0, min(start + req, lo + period) - max(start, lo))
                    if not overlap:
                        continue
                    need = overlap * unit * context_burn * share
                    available = max(0.0, member.get('full', 100.0) - reserved)
                    if need > available:
                        return {'text': f'{wid} member renewed capacity ({available:.1f}% after in-flight commitments) '
                                        f'is short of the ~{need:.1f}% modeled draw',
                                'need_pct': need, 'full': available, 'margin_pct': 0.0}
        reset = state.get('natural_reset_hours', state['reset_hours'])
        offset = max(0.0, start_offset_hours - reset)
        first_cycle = 1 + int(offset // period)
        start_in_cycle = offset % period
        remaining = hours_needed
        for cycle in range(first_cycle, first_cycle + math.ceil((remaining + start_in_cycle) / period)):
            segment = min(remaining, period - start_in_cycle)
            if segment <= 0:
                break
            segment_need = segment * unit * context_burn
            available = max(0.0, full - future.get(cycle, 0.0))
            if available - segment_need < margin_pct:
                return {'text': f'{wid} renewed capacity ({available:.1f}% after in-flight commitments) '
                                f'is short of the ~{segment_need:.1f}% the work needs plus {margin_pct}% margin',
                        'need_pct': segment_need, 'full': available, 'margin_pct': margin_pct}
            remaining -= segment
            start_in_cycle = 0.0
    if full - need_pct >= margin_pct:
        return None
    return {'text': text, 'need_pct': need_pct, 'full': full, 'margin_pct': margin_pct}


def full_capacity_warning(account, model, shortfalls):
    """The one warning a route the user named launches with past the full-capacity rule (`renewal_capacity_refusal`),
    in the rule's own numbers: each short window's estimate against its full capacity."""
    parts = ', '.join(f"about {s['need_pct']:.0f}% of {wid}'s full capacity" for wid, s in shortfalls.items())
    return (f'{account}/{model}: the work is estimated at {parts}, so it may stop at the limit before it finishes; '
            'launched because the user named it')


def fast_estimate_warning(account, model, price, shortfalls):
    """The one warning a route the user named with --fast launches fast with when only the fast mode's consumption
    estimate holds it (owner, 2026-11-24): each window's estimated fast use against what is left or its full capacity."""
    parts = ', '.join(f"about {s['need']:.0f}% of {wid} against {s['against']} (with its {s['margin']:g}% margin)"
                      for wid, s in shortfalls.items())
    return (f"{account}/{model}: fast mode ({price:g}x burn) is estimated to use {parts}; this is the router's "
            'estimate, so the run may stop at the limit before it finishes; launched fast because the user named it '
            'with --fast')


def local_estimate_warning(account, model, wid, remaining, need_pct, margin_pct):
    """The one warning a route the user named launches with on a free allowance that only the local spend estimate
    holds (`with_local_readings`): the estimate is not the vendor's reading, so it refuses nothing the user named; the
    vendor's limit error (a latch) or a vendor reading at 0 does."""
    what = ('reads as used up' if remaining <= 0 else
            f'reads {remaining:.0f}% left, short of the ~{need_pct:.1f}% the work needs plus a {margin_pct:g}% margin,')
    return (f"{account}/{model}: {wid} {what} by the local estimate (this machine's spend at list price, not the "
            "vendor's reading), so it may stop at the vendor's limit; launched because the user named it")


def transfer_unreadable_note(account, model, seen):
    return (f"{account}/{model}: this account was seen unable to read the private transfer repository the work "
            f"reaches it through ({seen['why']}); launched because the user named it, and the run finds out")


def named_unreadable_warning(bundle, accounts, workspace=None, profile=None, *, without_workspace=False):
    """The warning `evaluate_bundle` writes when a named account passes an unreadable transfer-repository record:
    evaluated on `workspace` when one was read, or for standalone `record` (which reads no `--workspace`) when the
    model declares `transfer_repository` and the account is marked unreadable on the configured repository."""
    model = account_fleet.canonical(bundle.get('model'), accounts)
    info = account_fleet.model_spec(accounts, model)
    if info.get('excluded_when') != 'local_only':
        return None
    if isinstance(workspace, dict):
        chosen = workspace_transfer.transfer(info.get('workspace_access'), workspace,
                                             workspace_transfer.writes(workspace, profile))
        if chosen.get('mode') != 'transfer':
            return None
    elif not without_workspace or not (info.get('workspace_access') or {}).get('transfer_repository'):
        return None
    seen = transfer_repo.unreadable(bundle['account'], transfer_repo.configured())
    return transfer_unreadable_note(bundle['account'], model, seen) if seen else None


def pin_matched_ids(task, ctx):
    """Bundle ids in `ctx['bundles']` named by `task`'s model/bundle constraint over `account_fleet.pin_pool` (every bundle
    existing on the addressed accounts, before any filter of preference, availability, discovery state, modality or effort,
    which `evaluate_bundle` applies to the named bundles only)."""
    accounts = ctx['accounts']
    cb = task.get('constraint_bundle')
    pool = account_fleet.pin_pool(accounts, bundle_id=cb, source=(ctx.get('bundles') or {}).values())
    if cb and not task.get('constraint_raw_model'):
        return {(b.get('id') or b.get('bundle_id')) for b in pool if (b.get('id') or b.get('bundle_id')) == cb}
    pin = task.get('constraint_raw_model') or task.get('constraint_model')
    if not pin:
        return set()
    return {(b.get('id') or b.get('bundle_id')) for b in account_fleet.pin_matching_bundles(pin, pool, accounts)}


def model_pin_matches(task, bundle, accounts, pool=None):
    """Does the task's named model (or bundle id) name this bundle in `pool`? Reads `account_fleet.pin_matching_bundles`."""
    cb = task.get('constraint_bundle')
    if cb:
        bid = (bundle or {}).get('id') or (bundle or {}).get('bundle_id')
        if bid != cb:
            return False
        if not task.get('constraint_raw_model'):
            return True
    pin = task.get('constraint_raw_model') or task.get('constraint_model')
    if not pin:
        return False
    if pool is None and isinstance(accounts, dict) and isinstance(accounts.get('accounts'), dict):
        pool = account_fleet.pin_pool(accounts, bundle_id=cb, extra=(bundle,))
    return account_fleet.pin_names_bundle(pin, bundle, accounts, pool=pool)


def exact_pin(task, bundle, accounts, pool=None):
    """The user named this bundle, or its model and effort: it keeps that effort and is only warned about when slow."""
    bid = (bundle or {}).get('id')
    if bid and bid in (task.get('pinned_bundle'), task.get('constraint_bundle')):
        return True
    if bid and not task.get('constraint_bundle') and (task.get('constraint_raw_model') or task.get('constraint_model')) == bid:
        return True
    return bool(task.get('constraint_effort')) and model_pin_matches(task, bundle, accounts, pool=pool)


def has_fixed_effort(bundle, accounts):
    """`model:effort` and `model-effort` launch ids run at that level only."""
    if (bundle or {}).get('effort_fixed'):
        return True
    launch_id = str((bundle or {}).get('launch_model') or (bundle or {}).get('model') or '')
    known = accounts if isinstance(accounts, dict) and 'models' in accounts else {'models': {}}
    return split_model_effort(launch_id)[1] is not None or auto_bundles.split_effort(launch_id, known)[1] is not None


def named_effort_bundles(task, ctx):
    """Rows for the effort the user's pin names on a model the account has no row at that level for, so the score decides
    among them exactly as it does among written rows. The launch contract is what offers a level; each row is the
    model's own carrier with a distinct id, so it never passes for the carrier itself."""
    effort = task.get('constraint_effort')
    if not effort or task.get('constraint_bundle'):
        return {}
    accounts, groups = ctx['accounts'], {}
    pin = task.get('constraint_raw_model') or task.get('constraint_model')
    full_pool = account_fleet.pin_pool(accounts, source=ctx['bundles'].values())
    source = account_fleet.pin_matching_bundles(pin, full_pool, accounts) if pin else full_pool
    known = accounts.get('models') or {}
    for bundle in source:
        model = account_fleet.row_key(bundle['model'], accounts)
        group_key = model if model in known else (account_fleet.advertised_model(bundle).lower() or model)
        groups.setdefault((bundle['account'], bundle.get('harness'), group_key, model), []).append(bundle)
    found = {}
    for (_, _, _, model), rows in groups.items():
        written = {str(quota_economy.scoring_effort(r, account_fleet.model_spec(accounts, r['model'])) or '').lower() for r in rows}
        enabled = [r for r in rows if (not r.get('disabled') or r.get('disabled_by_default'))
                   and not r.get('discovery_unavailable') and not has_fixed_effort(r, accounts)]
        carriers = enabled or [r for r in rows if not has_fixed_effort(r, accounts)]
        # Each level goes to the first row that offers it, so the answer does not depend on the order of the rows.
        for carrier in carriers:
            allowed = account_fleet.dispatch_allowed_efforts(carrier, accounts, model)
            levels = [effort]
            if (effort not in allowed) if allowed is not None else not task.get('constraint_model'):
                levels = []
            for level in levels:
                if level in written or (isinstance(carrier.get('efforts'), list) and level not in carrier['efforts']):
                    continue
                written.add(level)
                row_id = f"{carrier['id']}@{level}"
                found[row_id] = {**{k: v for k, v in carrier.items()}, 'id': row_id, 'effort': level,
                                 'pin_carrier': carrier['id']}
    return found


def cooling_reason(bundle, entries, accounts, now=None):
    """launch_failures.reason for this row or any entry recorded under another spelling of its model: one model has one
    cooldown, and a family guess is its own model."""
    if not entries:
        return None
    account = bundle.get('account')
    subscription = quota_exhaustion.subscription(account, (accounts.get('_discovery') or {}).get('accounts') or {})
    found = launch_failures.reason(bundle, entries, now=now, subscription=subscription)
    if found:
        return found
    own = account_fleet.row_key(bundle.get('model') or '', accounts)
    for prefix in launch_failures.model_prefixes(account, subscription):
        for entry in entries:
            if entry.startswith(prefix) and account_fleet.row_key(entry[len(prefix):], accounts) == own:
                alias = {**bundle, 'model': entry[len(prefix):]}
                if reason := launch_failures.reason(alias, entries, now=now, subscription=subscription):
                    return reason
    return None


def evaluate_bundle(bundle, task, ctx):
    policy, accounts = ctx['policy'], ctx['accounts']
    spec = accounts['accounts'][bundle['account']]
    # Tables read by the name's own resolution: `model` is its key, for the matching that follows.
    model = account_fleet.canonical(bundle['model'], accounts)
    info = account_fleet.model_spec(accounts, bundle['model'])
    kind = task['kind']
    base_hours = task['hours']
    base_chain_hours = task['chain_hours']
    result = {'id': bundle['id'], 'bundle': {k: bundle.get(k) for k in ('provider', 'harness', 'account', 'model', 'effort', 'modeId', 'launch_model', 'draws', 'pin_carrier')
                                              if bundle.get(k) is not None},
              'excluded': [], 'notes': [], 'components': {}, 'score': None}
    five = ctx['five_axis']
    now = ctx['now']

    # Economy pool mode (round 16, owner policy: a window's price must not depend on the current task's flags): the pool is
    # what an account can run at all, evaluated with the task's flags neutralised (`rank` builds that task). It keeps the
    # account-level exclusions (host policy, checkbox, discovery, holds, unverified, data errors, weekly window) and drops
    # the ones that belong to the task: local-only, outbound, file transfer, image input, a named constraint, the demanded
    # categories, whether the remaining capacity fits THIS task, and the 5-hour windows.
    pool = bool(task.get('_economy_pool'))

    def exclude(reason):
        result['excluded'].append(reason)

    setting_reasons = []

    def setting_exclude(kind, reason):
        """An exclusion by one of the user's local settings (LIFTED_BY_NAMING, cwd_regex)."""
        exclude(reason)
        setting_reasons.append(reason)
        result.setdefault('local_settings', []).append(kind)

    def task_exclude(reason):
        """An exclusion that belongs to the current task, not to the account: the ranking keeps it, the pool does not."""
        if not pool:
            result['excluded'].append(reason)

    def short_exclude(reason):
        """An exclusion by a 5-hour window alone: the work cannot start now, but the account still has its long windows, so
        the economy (which prices only long windows) keeps this candidate as a substitute and in its own ladder."""
        if pool:
            return
        result['excluded'].append(reason)
        result.setdefault('_five_short_reasons', []).append(reason)

    execution_account = accounts_override.preference_account(bundle, bundle['account'], accounts)
    cwd_spec = accounts['accounts'].get(execution_account) or spec
    # A resumed worker whose directory could not be read (roll.build_task) is matched against no directory.
    if not task.get('cwd_unread') and not account_fleet.account_cwd_allowed(cwd_spec, task.get('cwd')):
        setting_exclude('cwd_regex', cwd_policy.refusal(execution_account, cwd_spec['cwd_regex'], task.get('cwd')))

    # The bundle a recorded user_override or an explicit resume launches is the user's naming, which the two routing
    # preferences do not govern. Only dispatch_registry.prepare passes it, as a route field from the decision's own
    # constraint (task_intake.ROUTE_FIELDS); a caller's task cannot. Left in, the preferences kept it out of the
    # economy, so a named fast route had no fast variant to launch.
    user_named = bool(task.get('user_named_bundle')) and task['user_named_bundle'] == bundle['id']
    matched_ids = None
    if not pool and (task.get('constraint_model') or task.get('constraint_bundle')):
        matched_ids = ctx.get('_pin_matched_ids')
        if matched_ids is None:
            matched_ids = pin_matched_ids(task, {**ctx, 'bundles': ctx.get('bundles') or {bundle['id']: bundle}})
    pin_hit = bool(matched_ids is not None and bundle['id'] in matched_ids)
    exact_hit = (
        bool(bundle.get('id') and bundle['id'] in (task.get('pinned_bundle'), task.get('constraint_bundle')))
        or bool(bundle.get('id') and not task.get('constraint_bundle')
                and (task.get('constraint_raw_model') or task.get('constraint_model')) == bundle['id'])
        or (bool(task.get('constraint_effort')) and pin_hit)
    )
    if not user_named and not host_policy.account_allowed(ctx['host_policy'], bundle['account']):
        setting_exclude('allowed_accounts', OUT_OF_AUTOMATIC_ROUTING)
    # Off by default (superseded in public data) is not the user's checkbox: naming the model still reaches it.
    if (not user_named and bundle.get('disabled')
            and not (bundle.get('disabled_by_default') and (exact_hit or pin_hit))):
        # `excluded` holds UNCHECKED for all three (dispatch_registry.prepare lifts it by value); only the user's
        # checkbox is the user's setting.
        if bundle.get('discovery_unavailable') or bundle.get('disabled_by_default'):
            exclude(UNCHECKED)
            result['unchecked_by'] = 'discovery' if bundle.get('discovery_unavailable') else 'default'
        else:
            setting_exclude('checkbox', UNCHECKED)
    if bundle.get('discovery_unavailable'):
        exclude(bundle['discovery_unavailable'] if isinstance(bundle['discovery_unavailable'], str)
                else 'model not detected by discovery for 7+ days')
    if bundle['id'] in ctx['unavailable']:
        exclude('marked unavailable by the parent')
    cooling = cooling_reason(bundle, ctx.get('launch_failures'), accounts)
    if cooling:
        exclude(cooling)
    latched_model = model_latch.reason(bundle, ctx.get('model_latches'))
    if latched_model:
        exclude(latched_model)
    retrying = provider_retry.reason(bundle, ctx.get('provider_retries'))
    if retrying:
        exclude(retrying)
    unoffered = live_models.reason(bundle, ctx.get('live_models'), bundle['account'], spec)
    if unoffered:
        exclude(unoffered)
    # Only subscription accounts join automatic routing. A checked metered (API) bundle is a last resort:
    # explicit selection, task.metered_ok, or plan()'s fallback pass when no subscription can take the work.
    # Unknown billing stays explicit selection only.
    billing = accounts_override.manual_only_billing(bundle['account'], accounts)
    if billing and not task['metered_ok'] and not (billing == 'metered' and task.get('metered_fallback')):
        if (not pin_hit and task.get('pinned_bundle') != bundle['id']
                and not any(o.get('account') == bundle['account'] for o in ctx['overrides'])):
            exclude(METERED_LAST_RESORT if billing == 'metered'
                    else f'{billing} billing: explicit selection only')
    if not spec.get('verified', True):
        exclude('account not verified as launchable')
    if info.get('advisor_only') and (
        kind not in info.get('advisor_for', ())
        or (task.get('profile') or {}).get('access') == 'write'
    ):
        exclude('advisor only; cannot execute')
    account_out = bool(result['excluded'])      # out by the host, the checkbox, a hold or billing: not by this task
    workspace = task.get('workspace')
    deferred_workspace = False

    def check_workspace():
        # Work on a workspace of this machine reaches a runner on a computer of its own only as its declared abilities
        # and what git says of the workspace allow (workspace_transfer.transfer); never by the runner's name.
        chosen = workspace_transfer.transfer(info.get('workspace_access'), workspace,
                                             workspace_transfer.writes(workspace, task.get('profile')))
        if chosen.get('refused'):
            task_exclude(chosen['refused'])
        elif chosen.get('mode') == 'transfer' and (seen := transfer_repo.unreadable(bundle['account'],
                                                                                     transfer_repo.configured())):
            # A local observation of this account and the configured repository, found by trying
            # (transfer_repo.mark_unreadable): it ends by its time, or when a run of the account is seen reading that
            # repository after it. Aged, not a fact of now: an account the user names passes it and its run finds out.
            until = datetime.fromtimestamp(seen['until']).astimezone().isoformat(timespec='minutes')
            said = (f"this account was seen unable to read the private transfer repository the work reaches it through "
                    f"({seen['why']})")
            if user_named or bundle['id'] in (task.get('pinned_bundle'), task.get('constraint_bundle')):
                note = transfer_unreadable_note(bundle['account'], model, seen)
                result['unreadable_warning'] = note
                result['notes'].append(note)
            else:
                task_exclude(f"the work reaches this worker through the private transfer repository, and {said}; "
                             f"it is tried for such work again after {until}")

    if info.get('excluded_when') == 'local_only' and task['local_only']:
        by = task_intake.LOCAL_ONLY_BY.get(task.get('local_only_by'), "the caller marked this work local-only (needs.local_only)")
        task_exclude(f'{by}: it must run on this machine (in-place edits, local tools, secrets or live accounts), and this '
                     'worker runs remotely')
    elif info.get('excluded_when') == 'local_only' and workspace:
        deferred_workspace = workspace_transfer.deferred(workspace)
        if not deferred_workspace:
            check_workspace()
    elif info.get('excluded_when') == 'local_only' and task.get('needs_repo_files') and not task.get('file_transfer'):
        # The classifier's other fact (task_intake.NEEDS_REPO_FILES_QUESTION): the repository's files reach a runner on
        # a computer of its own only with a named --workspace (above) or as files the parent sends (--file).
        task_exclude(NEEDS_REPO_FILES_UNSENT)
    if info.get('excluded_when') == 'local_only' and task.get('outbound_ok') is False:
        task_exclude('the parent disallowed outbound work; this worker runs remotely')
    # Harness input limits apply to every bundle on the harness, manual or auto (HARNESS_CAPABILITIES).
    harness = bundle.get('harness') or account_fleet.bundle_harness(bundle, bundle.get('account'), bundle.get('id'))
    if task.get('parent_host') == 'herdr' and (herdr_cannot := host_herdr.cannot_run(bundle)):
        task_exclude(herdr_cannot)
    if (info.get('text_only') or not account_fleet.harness_transfers_files(harness)) and task.get('file_transfer'):
        task_exclude('this text-only runner cannot transfer or apply local files' if info.get('text_only')
                     else 'this runner cannot transfer or apply local files')
    if task['needs_visual'] and not account_fleet.harness_accepts_visual(harness, model):
        task_exclude(f'{harness} cannot accept image attachments for {model}, so it cannot take visual or GUI work')
    if (task['constraint_model'] or task.get('constraint_bundle')) and not pin_hit:
        task_exclude(NAMED_MODEL)
    if task.get('constraint_effort') and str(quota_economy.scoring_effort(bundle, info) or '').lower() != task['constraint_effort']:
        task_exclude(NAMED_EFFORT)
    # Rule B: a demanded category with no data at all, no cited usd on a metered account, or unknown image_input modality
    # when the task demands image input (needs_visual, or tool_operation 3), leaves automatic routing; naming the model (--model, or its
    # bundle) still dispatches it, with the data error as a warning and its cost unpriced.
    state = info.get('five_axis') or {'missing': list(axis_scores.FIVE_AXES), 'usd_status': 'missing'}
    billed = not (spec.get('unmetered') or spec.get('unlimited'))
    named = not pool and (pin_hit or task.get('pinned_bundle') == bundle['id'])
    img_info = state.get('image_input') or {'status': 'missing'}
    # The task reads images when the classifier says so (needs_visual, which task intake also sets for needs_gui) or when
    # it demands tool_operation 3: a model that takes no image input cannot do either.
    needs_image_input = (task['needs_visual']
                         or task['five_axis_demand'].get('tool_operation', 0) >= axis_scores.IMAGE_INPUT_LEVEL) and not pool
    eff = quota_economy.scoring_effort(bundle, info)
    values = axis_scores.five_axis_values(state, eff)
    if needs_image_input and img_info.get('status') == 'no':
        exclude(f"model does not accept image input ({img_info.get('source') or 'public data'})")

    def _missing_targets(axis, level):
        if level < five['demanded_level']:
            return []
        if axis in axis_scores.LEVEL_FACETS:
            selected = axis_scores.LEVEL_FACETS[axis].get(level) or ()
            if not selected:
                return []
            return [f'{axis_scores.FACET_CATEGORY[f]}.{f}' for f in selected
                    if (values.get(axis) or {}).get(f) is None]
        if values.get(axis) is not None:
            return []
        cat_cell = (state.get('categories') or {}).get(axis) or {}
        facets = cat_cell.get('facets') if isinstance(cat_cell, dict) else None
        req = user_scores.CATEGORY_FACETS.get(axis) or ()
        if isinstance(facets, dict) and len(req) > 1:
            miss_f = [f'{axis}.{f}' for f in req if axis_scores._at_effort(facets.get(f), eff) is None]
            if miss_f and len(miss_f) < len(req):
                return miss_f
        return [axis]

    blind, missing_targets = [], []
    if not pool:
        for a, w in task['five_axis_demand'].items():
            miss = _missing_targets(a, w)
            if miss:
                blind.append(a)
                missing_targets.extend(miss)
    if blind:
        first_target = missing_targets[0]
        cats_map = state.get('categories') or {}
        has_high = any(
            axis_scores._facet_at_effort(cats_map, *t.split('.', 1), 'high') is not None if '.' in t
            else ((cats_map.get(t) or {}).get('value') is not None)
            for t in missing_targets
        )
        eff_note = f' at effort {eff}' if eff and has_high else ''
        blind_msg = (
            f'no trusted data for the demanded category {", ".join(blind)} on {model}{eff_note} '
            f'(missing {", ".join(missing_targets)}; fill with `agentcompass score set {model} {first_target} <level>` '
            f'or in the tray Manual Scores panel)'
        )
    else:
        blind_msg = None
    if blind_msg and not pool:
        result['_five_blind_msg'] = blind_msg
    errors = (
        ([blind_msg] if blind_msg else [])
        + (['usd_per_hour has no cited source on a metered account'] if billed and state.get('usd_status') != 'ok' else [])
        + (['image_input modality has no cited source'] if needs_image_input and img_info.get('status') not in ('yes', 'no') else [])
    )
    for error in errors:
        if named:
            unpriced = ' (its cost is not priced)' if error.startswith('usd_per_hour') else ''
            result['notes'].append(f'data error: {error}; dispatched because it was named{unpriced}')
            result.setdefault('data_errors', []).append(error)
        else:
            exclude(f'data error: {error} (out of automatic routing; name the model to dispatch it)')
    # What the overlay applied, read at the effort this candidate is scored with (user_scores owns the text).
    manual_applied = user_scores.applied_scores(state, axis_scores.reading_effort(state, eff))
    if manual_applied:
        result['notes'].append(user_scores.applied_note(manual_applied, axis_scores.reading_effort(state, eff)))
        result['manual_scores'] = manual_applied
    estimated = state.get('estimates') or {}
    if estimated:
        result['notes'].append('facets estimated (same-series sibling or the fit on the tier; no board of their own): '
                               + ', '.join(sorted(estimated)))
        result['estimated_axes'] = sorted({name.split('.')[0] for name in estimated})
    # One basis for the time a task takes, its spend and the window it needs (`duration_at`): Time/Task at this effort. Where
    # the data has none, the candidate leaves automatic routing; a named dispatch carries the task's own hours estimate
    # unscaled and the data error, and nothing stands in for the model's pace.
    dur_mult, dur_basis = quota_economy.duration_at(info, eff)
    if dur_mult is None:
        error = (f'no Time/Task for {model} at {eff or "its single configuration"} (Artificial Analysis, arena.ai Agent on '
                 f'its scale, or a same-series effort conversion)')
        if named:
            result['notes'].append(f'data error: {error}; dispatched because it was named, hours are the task\'s own estimate')
            result.setdefault('data_errors', []).append(error)
        else:
            exclude(f'data error: {error} (out of automatic routing at this effort; name the model to dispatch it)')
    hours = base_hours if dur_mult is None else base_hours * dur_mult
    chain_hours = base_chain_hours if dur_mult is None else base_chain_hours * dur_mult
    result['components']['duration_source'] = (dur_basis or {}).get('method') or 'unknown'
    if dur_mult is not None:
        result['notes'].append(f'time at {eff or "its single configuration"}: {hours:.2f}h from '
                               f'{(dur_basis or {}).get("method")} ({(dur_basis or {}).get("source") or "series"})')
    expires = quota_pools.parse_time(spec.get('expires_at'))
    if expires is not None and (expires - now).total_seconds() < hours * 3600:
        task_exclude('subscription ends before the work would finish')

    worker = task['worker']
    worker_bundle = worker.get('bundle') if worker else None
    worker_is_fast = bool(worker and (worker.get('fast') or (isinstance(worker_bundle, str) and worker_bundle.endswith(fast_modes.ID_SUFFIX))))
    worker_base = (worker_bundle[:-len(fast_modes.ID_SUFFIX)]
                   if isinstance(worker_bundle, str) and worker_bundle.endswith(fast_modes.ID_SUFFIX)
                   else worker_bundle)
    same_worker_base = (
        bool(worker)
        and worker_base == bundle['id']
        and not (task.get('read_only_review') and worker.get('read_only_review') is False)
    )
    resumes = same_worker_base and not worker_is_fast
    worn = worker_sessions.worker_worn(worker, policy)
    context_extra = 0.0
    if resumes:
        carried = worker_sessions.worker_historical_tokens(worker)
        if not worn:
            limit = worker_sessions.rotation_threshold(policy)
            context_extra = policy['context_burn_extra_at_250k'] * quota_pools.clamp(carried / limit, 0, 1)
        if worker.get('telemetry_status') == 'partial':
            result['notes'].append('session telemetry partial; carried tokens are a lower bound')
        if worker.get('compacted_tokens') is None and worker.get('compactions') is None and worker.get('historical_context_tokens') is None:
            result['notes'].append('compaction history unknown (give chain.worker.agent_id); resuming')
        elif worn:
            result['notes'].append(f"the worker has carried {carried / 1e6:.1f}M historical tokens of context over "
                                   f"{worker.get('compactions', '?')} compactions; rotate with a handoff packet")
    context_burn = 1 + context_extra
    # `usd_per_hour` is the model's dollars per hour of its own work (a rate), so the spend is usd/h x the hours this
    # candidate takes at its effort, and the window's quota rate carries no second effort factor.
    econ_hours, econ_chain_hours = hours, chain_hours
    step_usd = quota_economy.bundle_task_usd(spec, model, econ_hours, info, context_burn)
    chain_usd = quota_economy.bundle_task_usd(spec, model, econ_chain_hours, info, context_burn)
    available_at = None
    waiting_on = None               # the window whose reset sets available_at
    waits = {}                      # every window that holds the candidate back (binding_wait)
    wait_reasons = {}               # window -> why it holds the candidate back, with its state (what a refusal at launch says)
    five_window_states = {}
    orig_window_states = {}
    long_applicable = False         # the bundle draws at least one long reset-period window (read or not)
    if spec.get('unlimited'):
        result['notes'].append('unlimited usage')
    acct_overrides = [o for o in ctx.get('overrides', ()) if o['account'] == bundle['account']]
    acct_pool = (account_fleet.pin_pool(accounts, account=bundle['account'],
                                        source=(ctx.get('bundles') or {}).values(), extra=(bundle,))
                 if acct_overrides else None)
    def _override_matches(o):
        if not o.get('model'):
            return True
        if model_pin_problem(o['model']) is not None:
            return False
        return account_fleet.pin_names_bundle(o['model'], bundle, accounts, pool=acct_pool)

    boost = sum(float(o.get('boost') or 0) for o in acct_overrides
                if _override_matches(o)
                and (quota_overrides.expected_reset_time(o) is None or quota_overrides.expected_reset_time(o) <= now))
    for intent in acct_overrides:
        if intent.get('expected_reset_at') and _override_matches(intent):
            result['notes'].append(f"expected reset {intent['expected_reset_at']}: {intent['reset_expectation_status']}; capacity requires a fresh observation")
    if boost:
        result['components']['boost'] = round(boost, 3)
        result['notes'].append(f'temporary boost {boost:+.2f} from a user override')
    # An account declared `unmetered` or `unlimited` (such as Dot) has no subscription quota window to relieve: it
    # is first among equal net scores and waits (`candidate_ranking.five_axis_order`).
    result['unmetered'] = bool(spec.get('unmetered') or spec.get('unlimited'))
    # The full-capacity rule does not refuse a route the user named in this request (`user_override`: prepare sets
    # `pinned_bundle` for it only; a project rule and an explicit resume do not): it launches with one warning in the
    # rule's numbers. Facts (a window at 0 or latched, below its launch floor) still hold it as they hold any route.
    override_named = not pool and task.get('pinned_bundle') == bundle['id']
    past_full = {}      # window -> the rule's estimate this named route launches past
    estimate_warning = None     # a named route a free allowance's local estimate alone would hold (local_estimate_warning)
    extra_credits_warning = None
    full_short = {}     # window -> the rule's estimate, refused or launched past (structured, for readers and tests)
    if not spec.get('unmetered'):
        def exclude_if_renewal_short(wid_k, wspec_k, st_k, unit_k, work_hours=None, start_offset_hours=0.0):
            refusal = renewal_capacity_refusal(
                wid_k, wspec_k, st_k, spec, policy, now, unit_k, context_burn, econ_hours, econ_chain_hours,
                task['coupling'], work_hours=work_hours, start_offset_hours=start_offset_hours,
            )
            if refusal is None:
                return False
            full_short.setdefault(wid_k, {k: refusal[k] for k in ('text', 'need_pct', 'full', 'margin_pct')})
            if override_named:
                past_full.setdefault(wid_k, refusal)
                return False
            (short_exclude if st_k.get('short') else task_exclude)(refusal['text'])
            return True

        def launches_past_full(wid_k, wspec_k, st_k, unit_k):
            """No renewal would hold this named route's work either, so it starts now rather than wait for one."""
            if not override_named:
                return False
            exclude_if_renewal_short(wid_k, wspec_k, st_k, unit_k)
            return wid_k in past_full

        acct_usage = ctx['usage'].get('accounts', {}).get(bundle['account']) or {}
        acct_stale = acct_usage.get('status') == 'stale' or acct_usage.get('stale') is True
        extra_credits_ok = usage_reading.extra_credits_available(acct_usage)
        allow_extra_credits = bool(extra_credits_ok and (
            user_named or pin_hit or task.get('pinned_bundle') == bundle['id']
            or task.get('metered_fallback') or task.get('metered_ok')
        ))
        latched = quota_pools.latched_windows(accounts, bundle['account'])
        latched_reset = quota_pools.latched_reset(accounts, bundle['account'])
        latched_long = False        # a long window at 0 until its latch ends: read, waited on, not unread
        capacity_unpriced = False   # a window with no capacity on this plan: its own data error, not an unread quota
        named = not pool and (pin_hit or task.get('pinned_bundle') == bundle['id'])
        for wid, wspec, observed in quota_pools.applicable_windows(spec, model, acct_usage, bundle, accounts):
            result.setdefault('_five_axis_windows', []).append(wid)
            is_short = quota_pools.window_is_short(wspec, policy)
            long_applicable = long_applicable or not is_short
            observed = quota_pools.cycle_observation(wspec, observed, acct_usage, now, read_failed_ok=True)
            if observed and observed.get('passed_members'):
                left_out = observed['passed_members']
                result['notes'].append(
                    f"{wid}: pool member {', '.join(map(str, left_out['positions']))} of {left_out['of']} is left out "
                    'until it is read again (its reset has passed since the reading); the pool is priced on the others')
            if observed and observed.get('renewed_members'):
                renewed = observed['renewed_members']
                result['notes'].append(
                    f"{wid}: pool member {', '.join(map(str, renewed['positions']))} of {renewed['of']} is counted as "
                    'renewed, an assumption (its reset has passed since the reading and its surface is not running), not '
                    'a reading')
            if wid in latched and latched_reset is not None and latched_reset > now:
                # 0 left until the latch ends by itself (the reset the provider's error stated, else its re-probe
                # time): a quota wait like any window used up with a known reset (the merged quota-wait rule).
                result['_five_long_wait'] = True
                latched_long = latched_long or not is_short
                # A wait the router offers is a promise: at its end the work passes every gate that can be evaluated
                # now. The full-capacity rule reads the window's full capacity, not its reading, so a latched window
                # is held to it as a window used up with an observed reset is: work no renewal can hold is excluded
                # now with the rule's numbers (a route the user named keeps its wait and launches past the estimate).
                if exclude_if_renewal_short(wid, wspec, quota_pools.window_state(
                        wid, wspec, observed, spec, now, policy['short_window_hours'], account_stale=acct_stale),
                        quota_economy.unit_rate(spec, wid, model, info)):
                    continue
                if not pool:
                    wait = (latched_reset - now).total_seconds() / 3600
                    available_at, waiting_on = binding_wait(available_at, waiting_on, wait, wid, waits)
                    wait_reasons[wid] = quota_pools.latched_wait_text(accounts, bundle['account'], wid)
                    result['notes'].append(wait_reasons[wid])
                continue
            if wid in latched:
                (short_exclude if is_short else exclude)(quota_pools.window_refusal(wid, wspec, observed, acct_usage, now, latched))
            floor_refusal = None if wid in latched else quota_pools.window_refusal(wid, wspec, observed, acct_usage, now)
            below_floor = floor_refusal is not None
            expected = quota_overrides.window_reset_expectation(
                ctx.get('overrides', ()), bundle['account'], model, wid, spec, accounts, now,
                bundle=bundle, pool=acct_pool,
            )
            state = quota_pools.window_state(wid, wspec, observed, spec, now, policy['short_window_hours'],
                                 account_stale=acct_stale, expected_reset_at=expected)
            unit = quota_economy.unit_rate(spec, wid, model, info)
            cap_usd_w = quota_economy.capacity_usd(spec, wid)
            if override_named and state['stale']:
                # A stale reading is not "used up" (dispatch_registry.check_launch_quota: only fresh, active-window
                # observations hard-block), so it holds no route the user named: the record and the re-check before
                # launch let the same route through, which launches with the "quota not observed" warning.
                if cap_usd_w is not None and unit is not None:
                    exclude_if_renewal_short(wid, wspec, state, unit)
                continue
            if cap_usd_w is None:
                if floor_refusal:
                    (short_exclude if is_short else exclude)(floor_refusal)
                    continue
                if state['known'] and state['remaining'] <= policy['safety_margin_pct']:
                    if extra_credits_ok and (observed or {}).get('rate_limited') is not True:
                        capacity_unpriced = True
                        if allow_extra_credits:
                            extra_credits_warning = extra_credits_warning or usage_reading.extra_credits_warning(
                                bundle['account'], acct_usage, wid, remaining_pct=state['remaining'])
                            continue
                        if not pool:
                            exclude(EXTRA_CREDITS_LAST_RESORT)
                            continue
                    exclude(f'{wid} has {state["remaining"]:.0f}% left, inside the {policy["safety_margin_pct"]}% reserve '
                            '(capacity unknown, so the need cannot be priced)')
                    continue
                err = f'{wid} capacity_unknown (quota unknown, spend unpriced)'
                plan_suffix = f"; plan unknown ({spec['plan_unknown_reason']})" if spec.get('plan_unknown_reason') else ''
                if named:
                    local_u = spec.get('local_spend_usd')
                    local_note = f'; local opencode.db lower-bound spend ~${local_u:.2f}' if isinstance(local_u, (int, float)) and local_u > 0 else ''
                    result['notes'].append(f'data error: {err}; dispatched because it was named{plan_suffix}{local_note}')
                    result.setdefault('data_errors', []).append(f'{err}{plan_suffix}')
                else:
                    exclude(f'data error: {err}{plan_suffix} (out of automatic routing; name the model to dispatch it)')
                capacity_unpriced = True
                continue
            if not state['known']:
                if floor_refusal:
                    (short_exclude if state['short'] else exclude)(floor_refusal)
                if state['short']:
                    if exclude_if_renewal_short(wid, wspec, state, unit):
                        pass
                    elif (observed and (reset_dt := quota_pools.parse_time(observed.get('resets_at'))) is not None
                          and reset_dt > now and observed.get('reset_time_passed') is not True):
                        wait = (reset_dt - now).total_seconds() / 3600
                        short_exclude(f'{wid} has an active reset in {wait:.1f}h with unknown remaining percentage')
                continue
            state, reserved_usd, reserved_pct = quota_pools.reserve_inflight(
                bundle['account'], spec, wid, wspec, state, ctx.get('records'), accounts, policy, now)
            orig_window_states[wid] = state
            if reserved_usd > 0:
                result['notes'].append(f'{wid}: -${reserved_usd:.2f} (-{reserved_pct:.1f}%) reserved by in-flight {bundle["account"]} dispatch')
            launch_floor = (float(wspec['launch_min_remaining_pct'])
                            if isinstance(wspec.get('launch_min_remaining_pct'), (int, float)) else None)
            if state['short']:
                w_len = float(wspec.get('hours') or 0) or econ_hours
                h_before = quota_pools.hours_before(state, lambda s: min(econ_hours, w_len) if (
                    (tau := s.get('natural_reset_hours', s.get('reset_hours', w_len))) is None or tau == float('inf') or s.get('unstarted'))
                    else min(econ_hours, max(0.0, float(tau))), None if unit is None else econ_hours * unit * context_burn)
                step = None if unit is None else h_before * unit * context_burn
                _, floor_pct, margin_pct = quota_pools.short_window_limits(spec, wid, policy, now)
                eff_floor = max(floor_pct, launch_floor) if launch_floor is not None else floor_pct
                empty = below_floor or state['remaining'] <= eff_floor
                if ((empty or (step is not None and state['remaining'] - step < margin_pct))
                        and override_named and spec.get('five_axis_free_pool') and (observed or {}).get('local_estimate')):
                    # A free allowance only the local spend reads as held (as on a long window below).
                    estimate_warning = local_estimate_warning(bundle['account'], model, wid, state['remaining'],
                                                              step or 0.0, margin_pct)
                elif empty or (step is not None and state['remaining'] - step < margin_pct
                               and not launches_past_full(wid, wspec, state, unit)):
                    if extra_credits_ok and (observed or {}).get('rate_limited') is not True:
                        if allow_extra_credits:
                            extra_credits_warning = extra_credits_warning or usage_reading.extra_credits_warning(
                                bundle['account'], acct_usage, wid, remaining_pct=state['remaining'])
                            five_window_states[wid] = (wspec, state, cap_usd_w, unit)
                            continue
                        if not pool:
                            exclude(EXTRA_CREDITS_LAST_RESORT)
                            continue
                    wait = state['reset_hours']
                    what = 'is empty' if empty else f'has {state["remaining"]:.0f}%, short of the ~{step:.1f}% the work needs,'
                    full = state.get('full', 100.0)
                    if launch_floor is not None and full <= launch_floor:
                        short_exclude(floor_refusal or f'{wid}: launch floor ({launch_floor:g}%) reaches full capacity ({full:.0f}%)')
                    elif exclude_if_renewal_short(wid, wspec, state, unit):
                        pass
                    elif (not state.get('unstarted') and not state['stale'] and 0 < wait < float('inf')
                          and wait >= state.get('natural_reset_hours', wait)
                          and expires is not None and (expires - now).total_seconds() < (wait + hours) * 3600):
                        task_exclude('subscription ends before the work would finish')
                    elif not pool and (renewed := quota_pools.after_reset(
                            state, w_len, holds=lambda r: r['remaining'] > eff_floor and (
                                step is None or r['remaining'] - min(econ_hours, w_len) * unit * context_burn >= margin_pct)
                            )) is not None:
                        # A pool's wait is its next partial refill that holds the work (quota_pools.after_reset).
                        wait = renewed['deferred_hours']
                        available_at, waiting_on = binding_wait(available_at, waiting_on, wait, wid, waits)
                        result['notes'].append(f'{wid} {what} for {wait:.1f}h; start after its reset' + refill_note(renewed))
                        wait_reasons[wid] = result['notes'][-1]
                        five_window_states[wid] = (wspec, renewed, cap_usd_w, unit)
                    elif not pool:
                        short_exclude(floor_refusal or f'{wid} {what} for {state.get("natural_reset_hours", wait):.1f}h')
                    continue
                if exclude_if_renewal_short(wid, wspec, state, unit, work_hours=econ_hours - h_before):
                    continue
                five_window_states[wid] = (wspec, state, cap_usd_w, unit)
                continue
            if unit is None:
                if floor_refusal:
                    exclude(floor_refusal)
                continue
            w_len = wspec.get('hours')
            req_hours = econ_chain_hours if task['coupling'] == 'high' else econ_hours
            h_before = quota_pools.hours_before(state, lambda s: req_hours if (
                (tau := s.get('natural_reset_hours', s.get('reset_hours'))) is None or tau == float('inf') or w_len is None)
                else min(req_hours, max(0.0, float(tau))), req_hours * unit * context_burn)
            need = h_before * unit * context_burn
            held_on_long = (below_floor
                            or (launch_floor is not None and state['remaining'] <= launch_floor)
                            or state['remaining'] - need < policy['safety_margin_pct'])
            if pool and (below_floor or (launch_floor is not None and state['remaining'] <= launch_floor)):
                result['_five_long_wait'] = True
            elif (held_on_long and override_named and spec.get('five_axis_free_pool')
                  and (observed or {}).get('local_estimate')):
                # A free allowance only the local spend reads as held is not a fact for a route the user named: it
                # launches with one warning (owner, 2026-11-24). Automatic routing keeps waiting or excluding on it.
                estimate_warning = local_estimate_warning(bundle['account'], model, wid, state['remaining'], need,
                                                          policy['safety_margin_pct'])
            elif not pool and held_on_long:
                if extra_credits_ok and (observed or {}).get('rate_limited') is not True:
                    if allow_extra_credits:
                        extra_credits_warning = extra_credits_warning or usage_reading.extra_credits_warning(
                            bundle['account'], acct_usage, wid, remaining_pct=state['remaining'])
                    else:
                        exclude(EXTRA_CREDITS_LAST_RESORT)
                else:
                    wait = state['reset_hours']
                    full = state.get('full', 100.0)
                    if wait == float('inf'):
                        task_exclude(floor_refusal or (
                            f'{wid} has {state["remaining"]:.0f}% left; the work needs ~{need:.1f}% plus a {policy["safety_margin_pct"]}% margin '
                            '(starter allowance does not reset)'))
                    elif launch_floor is not None and full <= launch_floor:
                        task_exclude(floor_refusal or f'{wid}: launch floor ({launch_floor:g}%) reaches full capacity ({full:.0f}%)')
                    elif exclude_if_renewal_short(wid, wspec, state, unit):
                        pass
                    elif (not below_floor and not (launch_floor is not None and state['remaining'] <= launch_floor)
                          and launches_past_full(wid, wspec, state, unit)):
                        pass
                    elif (not state.get('unstarted') and not state['stale'] and 0 < wait < float('inf')
                          and wait >= state.get('natural_reset_hours', wait)
                          and expires is not None and (expires - now).total_seconds() < (wait + hours) * 3600):
                        task_exclude('subscription ends before the work would finish')
                    elif w_len is not None and (renewed := quota_pools.after_reset(
                            state, w_len, holds=lambda r: (r['remaining'] - renewed_horizon(r, req_hours, req_hours * unit * context_burn) * unit * context_burn
                                                           >= policy['safety_margin_pct']))) is not None:
                        wait_reasons[wid] = (f'{wid} has {state["remaining"]:.0f}% left; the work needs ~{need:.1f}% plus a '
                                             f'{policy["safety_margin_pct"]}% margin; it renews in {renewed["deferred_hours"]:.1f}h')
                        state = renewed
                        available_at, waiting_on = binding_wait(available_at, waiting_on, renewed['deferred_hours'], wid,
                                                                waits)
                        result['_five_long_wait'] = True        # a long window must renew first: no absorber of other work now
                        h_before = renewed_horizon(renewed, req_hours, req_hours * unit * context_burn)
                        need = h_before * unit * context_burn
                        result['notes'].append(f'{wid} renews in {renewed["deferred_hours"]:.1f}h; start then '
                                               + (refill_note(renewed).lstrip('; ') if renewed.get('members')
                                                  else '(assumes a full renewal)'))
                    else:
                        task_exclude(floor_refusal or (
                            f'{wid} has {state["remaining"]:.0f}% left; the work needs ~{need:.1f}% plus a {policy["safety_margin_pct"]}% margin '
                            f"and it resets in {state.get('natural_reset_hours', state['reset_hours']) / 24:.1f} days"))
            elif not pool and exclude_if_renewal_short(wid, wspec, state, unit, work_hours=req_hours - h_before):
                pass
            five_window_states[wid] = (wspec, state, cap_usd_w, unit)
            cap_ev = ((spec.get('capacity_source') or {}).get(wid) or {}).get('evidence')
            if cap_ev:
                result['notes'].append(f'{wid} capacity: {cap_ev}')
                result['components'].setdefault('capacity_evidence', {})[wid] = cap_ev
            if state['stale'] and 'capacity from a stale observation' not in result['notes']:
                result['notes'].append('capacity from a stale observation')
            if acct_usage.get('status') != 'fresh' and acct_usage.get('fetched_at') and not result['components'].get('reading_at'):
                # Priced from the last successful reading of this reset period (owner decision of round 13b): labelled
                # with its read time so plan, roll and the tray say how old the quota figure is.
                result['components']['reading_at'] = acct_usage['fetched_at']
                if acct_usage.get('surface_down_at'):
                    result['components']['surface_down_at'] = acct_usage['surface_down_at']
                    result['notes'].append(f"{wid}: priced from the reading taken at {acct_usage['fetched_at']}, a window "
                                           f"past its reset assumed renewed (its surface was not running at "
                                           f"{acct_usage['surface_down_at']})")
                else:
                    result['notes'].append(f"{wid}: priced from the reading taken at {acct_usage['fetched_at']} "
                                           f"(the latest read did not succeed; it is the last good reading of this reset period)")
        if spec.get('capacity_unknown') and not result.get('_five_axis_windows'):
            err = 'capacity_unknown (quota unknown, spend unpriced)'
            plan_suffix = f"; plan unknown ({spec['plan_unknown_reason']})" if spec.get('plan_unknown_reason') else ''
            if named:
                local_u = spec.get('local_spend_usd')
                local_note = f'; local opencode.db lower-bound spend ~${local_u:.2f}' if isinstance(local_u, (int, float)) and local_u > 0 else ''
                result['notes'].append(f'data error: {err}; dispatched because it was named{plan_suffix}{local_note}')
                result.setdefault('data_errors', []).append(f'{err}{plan_suffix}')
            else:
                exclude(f'data error: {err}{plan_suffix} (out of automatic routing; name the model to dispatch it)')
        if quota_pools.metered_usd_uncapped(spec):
            pass  # no budget: not a window, not excluded for exhaustion, still a metered last resort
        elif (not spec.get('unlimited') and not account_out and not result.get('data_errors') and not latched_long
                and not capacity_unpriced
                and not any(not st.get('short') for _, st, _, _ in five_window_states.values())):
            # A long reset-period window or not at all for automatic routing (round 15): a candidate with no long
            # window in its state leaves automatic routing as a surfaced data error, even though its 5-hour window
            # now prices (its pace still rewards or penalises it wherever it is evaluated; it does not qualify an
            # account on its own). Three causes, three messages: nothing of the account can be read (round 13); the
            # weekly window is declared but not read while the 5-hour window is; no weekly window exists at all.
            if not result.get('_five_axis_windows') or not long_applicable:
                err = QUOTA_NO_LONG_WINDOW if not long_applicable else QUOTA_READING_UNAVAILABLE
            elif five_window_states:
                err = QUOTA_LONG_UNREAD
            else:
                err = QUOTA_READING_UNAVAILABLE
            if named:
                result['notes'].append(f'data error: {err}; dispatched because it was named')
                result.setdefault('data_errors', []).append(err)
            else:
                exclude(f'data error: {err} (out of automatic routing; name the model to dispatch it)')
        result['_five_window_states'] = five_window_states
        result['_five_observed_states'] = orig_window_states
        result['_five_window_spend'] = step_usd  # price before display rounding, as for fast variants
        result['_five_econ_hours'] = econ_hours
        result['_five_chain_hours'] = econ_chain_hours
        result['_five_context_burn'] = context_burn
        if not five_window_states and not result['excluded'] and not result.get('data_errors') and not latched_long:
            result['notes'].append('no current capacity observation; unknown is not exhausted')
    # A declared dispatch cadence holds every account to it. It is priced only where it is the account's whole quota (an
    # unmetered account); beside quota windows it is a gate, and those windows price the task as they do without it.
    cad_got = quota_pools.cadence_window_state(bundle['account'], spec, ctx.get('records'), now)
    if cad_got is not None:
        wspec, state, cap_count = cad_got
        orig_window_states[CADENCE] = state
        need_pct = 100.0 / cap_count
        if not pool and not user_named and state['remaining'] + 1e-9 < need_pct:
            wait = state['reset_hours']
            if expires is not None and (expires - now).total_seconds() < (wait + hours) * 3600:
                task_exclude('subscription ends before the work would finish')
            else:
                renewed = quota_pools.after_reset(state, wspec['hours'])
                if renewed is not None:
                    state = renewed
                    available_at, waiting_on = binding_wait(available_at, waiting_on, renewed['deferred_hours'], CADENCE,
                                                           waits)
                    result['_five_long_wait'] = True
                    result['notes'].append(
                        f'cadence frees {renewed["remaining"] * cap_count / 100.0:g} of {cap_count:g} dispatches in '
                        f'{renewed["deferred_hours"]:.1f}h; start then'
                    )
                    wait_reasons[CADENCE] = result['notes'][-1]
        if spec.get('unmetered') and not spec.get('unlimited'):
            result.setdefault('_five_axis_windows', []).append('cadence')
            five_window_states['cadence'] = (wspec, state, cap_count, None)
            result['_five_window_states'] = five_window_states
            result['_five_observed_states'] = orig_window_states
            result['_five_window_spend'] = 1.0
            result['_five_cadence_instant'] = True
            result['_five_econ_hours'] = econ_hours
            result['_five_chain_hours'] = econ_chain_hours
            result['_five_context_burn'] = context_burn
    if not pool and available_at:
        def exclude_subscription_expiry():
            if 'subscription ends before the work would finish' not in result['excluded']:
                task_exclude('subscription ends before the work would finish')

        if expires is not None and (expires - now).total_seconds() < (available_at + hours) * 3600:
            exclude_subscription_expiry()
        for wid, (wspec, st, cap_usd_w, unit) in list(five_window_states.items()):
            if wid == 'cadence':
                continue
            w_len = wspec.get('hours')
            if st.get('deferred_hours') is not None:
                if st['deferred_hours'] < available_at and w_len is not None and wid in orig_window_states:
                    reanchored = quota_pools.after_reset(orig_window_states[wid], w_len, start_hours=available_at)
                    if reanchored is None:
                        exclude_subscription_expiry()
                    else:
                        five_window_states[wid] = (wspec, reanchored, cap_usd_w, unit)
                continue
            orig_reset = st.get('natural_reset_hours', st.get('reset_hours'))
            if w_len is None or orig_reset is None or orig_reset == float('inf'):
                continue
            if orig_reset <= available_at:
                if st.get('stale') or st.get('unstarted'):
                    continue
                renewed_other = quota_pools.after_reset(st, float(w_len), start_hours=available_at)
                if renewed_other is None:
                    exclude_subscription_expiry()
                    continue
                if exclude_if_renewal_short(wid, wspec, st, unit, start_offset_hours=available_at):
                    continue
                if not st.get('short') and unit is not None:
                    result['notes'].append(f'{wid} also renews before the {available_at:.1f}h wait ends '
                                           f'(in {orig_reset:.1f}h; priced on a full renewal)')
                five_window_states[wid] = (wspec, renewed_other, cap_usd_w, unit)
            else:
                if st.get('short'):
                    w_l = float(w_len or 0) or econ_hours
                    h_bef = quota_pools.hours_before(st, lambda s: min(econ_hours, w_l) if s.get('unstarted')
                                                     else min(econ_hours, max(0.0, s.get('natural_reset_hours', s['reset_hours']) - available_at)),
                                                     None if unit is None else econ_hours * unit * context_burn)
                    if exclude_if_renewal_short(wid, wspec, st, unit, work_hours=econ_hours - h_bef,
                                                 start_offset_hours=available_at):
                        continue
                elif unit is not None:
                    req_hours = econ_chain_hours if task['coupling'] == 'high' else econ_hours
                    h_bef = quota_pools.hours_before(st, lambda s: min(req_hours, max(0.0, s.get('natural_reset_hours', s['reset_hours']) - available_at)),
                                                     req_hours * unit * context_burn)
                    if exclude_if_renewal_short(wid, wspec, st, unit, work_hours=req_hours - h_bef,
                                                 start_offset_hours=available_at):
                        continue
                five_window_states[wid] = (wspec, {**st, 'start_offset_hours': available_at}, cap_usd_w, unit)
        # Re-anchoring can move work onto a cycle with another live reservation. Check the
        # actual availability at that start, not the allowance's nominal full capacity.
        for wid, (wspec, st, _, unit) in five_window_states.items():
            if wid == 'cadence' or unit is None or st.get('deferred_hours') is None:
                continue
            req = econ_hours if st['short'] or task['coupling'] != 'high' else econ_chain_hours
            period = wspec.get('hours')
            if period is None:
                continue
            if st['short']:
                before = quota_pools.hours_before(
                    st, lambda s: min(req, float(period)) if s.get('unstarted')
                    else min(req, float(period), max(0.0, s.get('natural_reset_hours', s['reset_hours']) - available_at)),
                    req * unit * context_burn)
            else:
                before = quota_pools.hours_before(
                    st, lambda s: min(req, float(period), max(0.0, s.get('natural_reset_hours', s['reset_hours']) - available_at)),
                    req * unit * context_burn)
            need = before * unit * context_burn
            margin = quota_pools.short_window_limits(spec, wid, policy, now)[2] if st['short'] else policy['safety_margin_pct']
            if st['remaining'] - need < margin:
                refusal = {'text': f'{wid} renewed availability after in-flight reservations cannot hold the work',
                           'need_pct': need, 'full': st['remaining'], 'margin_pct': margin}
                full_short.setdefault(wid, refusal)
                if override_named:
                    past_full.setdefault(wid, refusal)
                else:
                    (short_exclude if st['short'] else task_exclude)(refusal['text'])
            else:
                exclude_if_renewal_short(wid, wspec, st, unit, work_hours=req - before,
                                         start_offset_hours=available_at)
    if full_short:
        result['full_capacity_short'] = full_short
    if past_full:
        result['capacity_warning'] = full_capacity_warning(bundle['account'], model, past_full)
        result['notes'].append(result['capacity_warning'])
    if estimate_warning:
        result['estimate_warning'] = estimate_warning
        result['notes'].append(estimate_warning)
    if extra_credits_warning:
        result['extra_credits_warning'] = extra_credits_warning
        result['notes'].append(extra_credits_warning)
    if ((pool or (not task.get('disable_fast') and available_at is None))
            and not result['excluded'] and not result.get('_five_long_wait')
            and (not extra_credits_warning or (override_named and bool(task.get('force_fast'))))):
        fast_info = ((info.get('five_axis') or {}).get('fast_mode')) or {}
        if fast_info.get('status') == 'ok' and fast_modes.supported(harness, model, info):
            f_price = float(fast_info.get('price_multiplier') or 2.0)
            f_speed = float(fast_info.get('speed_multiplier') or 1.0)
            f_econ_h = econ_hours / f_speed if f_speed > 0 else econ_hours
            f_chain_h = econ_chain_hours / f_speed if f_speed > 0 else econ_chain_hours
            f_hours = hours / f_speed if f_speed > 0 else hours
            f_step_usd = step_usd * f_price
            f_chain_usd = chain_usd * f_price
            # No window to check (a metered account without a budget, an unlimited one): fast is offered only to a
            # route that names it, which is that route whatever prices it.
            fast_ok = bool(five_window_states) or bool(named and task.get('force_fast'))
            # A route the user named with --fast is held only by facts (a window at its launch floor, an unpriced
            # window); the fast burn estimate past what is left or past the full capacity launches it with a warning.
            named_fast = override_named and bool(task.get('force_fast'))
            fast_short = {}
            for wid, (wspec, st, cap_usd_w, unit) in five_window_states.items():
                if pool and st.get('short'):
                    continue
                if unit is None:
                    fast_ok = False
                    break
                if pool:
                    continue        # the pool asks what the account can run, not whether it fits the remaining capacity now
                f_unit = unit * f_price * f_speed * context_burn     # per fast hour; x f_econ_h is price x the normal spend
                w_len = wspec.get('hours')
                full = st.get('full', 100.0)
                if st['short']:
                    w_l = float(w_len or 0) or f_econ_h
                    h_bef = quota_pools.hours_before(st, lambda s: min(f_econ_h, w_l) if (
                        (tau := s.get('natural_reset_hours', s.get('reset_hours'))) is None or tau == float('inf') or s.get('unstarted'))
                        else min(f_econ_h, max(0.0, float(tau) - max(s.get('deferred_hours', 0), s.get('start_offset_hours', 0)))), f_econ_h * f_unit)
                    f_step = h_bef * f_unit
                    f_per = min(max(0.0, f_econ_h - h_bef), w_l) * f_unit
                    _, fl_pct, mg_pct = quota_pools.short_window_limits(spec, wid, policy, now)
                    if st['remaining'] <= fl_pct and not (named_fast and extra_credits_ok):
                        fast_ok = False
                        break
                    future_refusal = renewal_capacity_refusal(wid, wspec, st, spec, policy, now,
                                                               f_unit, 1.0, f_econ_h, f_chain_h, task['coupling'],
                                                               work_hours=f_econ_h - h_bef, start_offset_hours=available_at or 0.0)
                    if st['remaining'] - f_step < mg_pct or future_refusal:
                        if not named_fast:
                            fast_ok = False
                            break
                        fast_short[wid] = ({'need': f_step, 'against': f"the {st['remaining']:.0f}% left", 'margin': mg_pct}
                                           if st['remaining'] - f_step < mg_pct else
                                           {'need': f_per, 'against': f'its full capacity ({full:.0f}%)', 'margin': mg_pct})
                else:
                    req_h = f_chain_h if task['coupling'] == 'high' else f_econ_h
                    h_bef = quota_pools.hours_before(st, lambda s: req_h if (
                        (tau := s.get('natural_reset_hours', s.get('reset_hours'))) is None or tau == float('inf') or w_len is None)
                        else min(req_h, max(0.0, float(tau) - max(s.get('deferred_hours', 0), s.get('start_offset_hours', 0)))), req_h * f_unit)
                    f_need = h_bef * f_unit
                    margin = policy['safety_margin_pct']
                    if st['remaining'] - f_need < margin:
                        if not named_fast:
                            fast_ok = False
                            break
                        fast_short[wid] = {'need': f_need, 'against': f"the {st['remaining']:.0f}% left", 'margin': margin}
                    elif w_len is not None and req_h > h_bef:
                        f_rem = min(req_h - h_bef, float(w_len)) * f_unit
                        if renewal_capacity_refusal(wid, wspec, st, spec, policy, now, f_unit, 1.0,
                                                    f_econ_h, f_chain_h, task['coupling'], work_hours=req_h - h_bef):
                            if not named_fast:
                                fast_ok = False
                                break
                            fast_short[wid] = {'need': f_rem, 'against': f'its full capacity ({full:.0f}%)', 'margin': margin}
            if task.get('force_fast') and not fast_ok:
                exclude(f'fast mode ({f_price:g}x burn) exceeds remaining window safety margin')
            elif not fast_ok:
                result['fast_not_offered'] = f'fast mode ({f_price:g}x burn) exceeds the remaining window safety margin'
            elif fast_ok:
                if fast_short:
                    result['fast_estimate_warning'] = fast_estimate_warning(bundle['account'], model, f_price, fast_short)
                    result['notes'].append(result['fast_estimate_warning'])
                result['_five_fast_candidate'] = {
                    'price_multiplier': f_price, 'speed_multiplier': f_speed,
                    'econ_hours': f_econ_h, 'chain_hours': f_chain_h, 'hours': f_hours,
                    'step_usd': f_step_usd, 'chain_usd': f_chain_usd, 'source': fast_info.get('source'),
                }
        elif task.get('force_fast') and not fast_modes.supported(harness, model, info):
            # Whether the harness can launch this model fast is a fact (fast_modes), the same answer `record` gives.
            exclude(fast_modes.refusal(harness, model, info))
        elif not fast_modes.supported(harness, model, info):
            result['fast_not_offered'] = fast_modes.refusal(harness, model, info)
        elif not task.get('force_fast'):
            result['fast_not_offered'] = fast_modes.price_gap(model, info)
        elif task.get('force_fast'):
            err = fast_modes.price_gap(model, info)
            if named:
                # The contract exists and only a price datum is missing: a named fast route launches, like any other
                # unpriced named route, reserved at the plain mode's spend (the fast burn is not published).
                result['notes'].append(f'data error: {err}; dispatched because it was named, its fast-mode cost is not '
                                       "priced (reserved at the plain mode's spend)")
                result.setdefault('data_errors', []).append(err)
                result['_five_fast_candidate'] = {
                    'price_multiplier': None, 'speed_multiplier': None, 'unpriced': True,
                    'econ_hours': econ_hours, 'chain_hours': econ_chain_hours, 'hours': hours,
                    'step_usd': step_usd, 'chain_usd': chain_usd, 'source': None,
                }
            else:
                result['notes'].append(f'data error: {err}; fast mode not enabled')
                result.setdefault('data_errors', []).append(err)
    elif not pool and not result['excluded'] and not task.get('disable_fast') and task.get('force_fast'):
        # Forced fast mode requires a verified fast contract and an immediate start; a candidate held for a window reset
        # cannot run fast now and never falls back to a plain non-fast candidate.
        if not fast_modes.supported(harness, model, info):
            exclude(fast_modes.refusal(harness, model, info))
        else:
            exclude(FAST_WAIT_REFUSAL)
    # The probe is asked only when its answer can show: the candidate is open, or held only by reasons a reader sets
    # aside (the worker choice or the user's local settings: local_settings, roll.none_next).
    if deferred_workspace and all(r in WORKER_CHOICE or r in setting_reasons for r in result['excluded']):
        check_workspace()
    if not result['excluded'] and not result.get('_five_fast_candidate') and 'fast_not_offered' not in result:
        result['fast_not_offered'] = ('fast mode is switched off for this task' if task.get('disable_fast') else
                                      FAST_WAIT_REFUSAL if available_at is not None else None)
    result['capacity'] = None           # the economy sets the priced window (apply_five_axis_economy)
    result['expected_hours'] = round(hours, 2)
    result['duration_hours'] = round(hours, 4)
    if dur_mult is not None:
        result['components']['duration_multiplier'] = round(dur_mult, 4)
    result['expected_pct'] = result['chain_pct'] = None
    result['expected_usd'] = None if billing == 'unknown' else round(step_usd, 2)
    result['chain_usd'] = None if billing == 'unknown' else round(chain_usd, 2)
    result['available_in_hours'] = available_at
    result['waiting_on'] = waiting_on if available_at else None
    if waits:
        result['waits'] = waits     # what dispatch_registry.prepare reaches past for a named route (AUTOMATIC_ROUTING_WAITS)
    if wait_reasons:
        result['wait_reasons'] = wait_reasons   # each wait in words: what a refusal at launch says (dispatch_registry.hold_cause)
    action = 'start'
    if worker:
        if worn:
            action = 'rotate'
        else:
            action = 'resume' if resumes else 'switch'
    result['action'] = action
    # Quality is the continuous fit of the category scores at this effort to the demand, and nothing else (the effort's
    # extra burn is priced in its usd and its gain in the categories' effort shift). The economy decides.
    fit, axis_rows = axis_scores.five_axis_fit(values, task['five_axis_demand'], task['five_axis_targets'])
    result['_five_values'] = values         # the economy re-reads this candidate's scores at its effort over the demand grid
    # The candidate's four category scores at this effort: what the radar and the explanation show (`aesthetics` and
    # `tool_operation`: the weaker of their facets that have a value).
    shown = {}
    for a in axis_scores.FIVE_AXES:
        if a in axis_scores.LEVEL_FACETS:
            present = [z for z in (values.get(a) or {}).values() if z is not None]
            shown[a] = min(present) if present else None
        else:
            shown[a] = values.get(a)
    result['components'].update({a: None if v is None else round(v, 4) for a, v in shown.items()})
    result['components'].update({f'share_{a}': v for a, v in
                                 axis_scores.five_axis_shares(values, ctx['accounts']['_five_axis']['targets']).items()})
    result['components'].update(five_axis_level=round(axis_scores.five_axis_level(axis_rows), 4),
                                five_axis_shortfall=round(sum(r['demand'] * r['shortfall'] for r in axis_rows.values())
                                                          / max(1, sum(r['demand'] for r in axis_rows.values())), 4))
    result['five_axis_demand'] = task['five_axis_demand']
    result['five_axis_fit'] = axis_rows
    headroom = axis_scores.five_axis_headroom(axis_rows, ctx['accounts']['_five_axis']['targets'])
    if headroom:
        result['five_axis_headroom'] = headroom        # level-3 credit above the anchor, for the decision radar's hover
    usd_rate = 0.0 if spec.get('unlimited') or spec.get('unmetered') or billing == 'unknown' else quota_economy.model_usd_per_hour(model, info)       # dollars per hour of this candidate's own work; effort is in its duration
    result['five_axis_price'] = {'usd_per_hour': round(usd_rate, 4)}
    result['components'].update({'fit': round(fit, 3), 'continuity': 0.0})
    if action == 'resume' and task['coupling'] in ('medium', 'high'):
        # a related task (--resume or an auto-matched continuation of the same chain) continues its worker: one demand level's worth
        result['components']['continuity'] = task['five_axis_continuity']
    return result
