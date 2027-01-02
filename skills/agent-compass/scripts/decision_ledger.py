"""The router ledger: where it lives, reading and appending decision records, and the capacity alerts written with them."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time

import dispatch_registry
import env_vars
import override_store
import public_data
import scorer_client
import usage_reading
from worker_context import own_session_ids


LEDGER_ENV = 'ROUTER_LEDGER'
LEDGER_MAX_BYTES = 64 * 1024 * 1024
ALERT_REMAINING_PCT = 20      # warn when the account carrying the work is at or below this
IDLE_REMAINING_PCT = 80       # informational: another account that is mostly unused
BURN_LOOKBACK_SECONDS = 24 * 3600
BURN_MIN_SPAN_SECONDS = 1800


def ledger_path():
    configured = env_vars.user_env(LEDGER_ENV)
    if configured:
        return Path(os.path.expandvars(configured)).expanduser()
    return Path.home() / '.agent-compass' / 'router-ledger.jsonl'


def rotated_ledger_path(path=None):
    p = Path(path or ledger_path())
    return p.with_name(f'{p.stem}.1{p.suffix}')


def ledger_segments(path=None):
    """Existing ledger files in chronological order: rotated `<stem>.1<suffix>` first, then active `path`."""
    active = Path(path or ledger_path())
    rotated = rotated_ledger_path(active)
    return [p for p in (rotated, active) if p.is_file()]


LEDGER_WRITES = True    # `plan --dry-run` turns this off so a trial run leaves no decision on record


LAUNCH_STAGES = ('plan', 'record')
ROUTE_BUNDLE_FIELDS = ('provider', 'account', 'model')
BASIS_LIMIT = 400      # characters of a record's --basis a row keeps; `record` refuses a longer quote instead of cutting it


def has_route_bundle(row):
    """True when `row` carries a `bundle` dict naming non-empty `provider`, `account`, and `model`."""
    if not isinstance(row, dict):
        return False
    bundle = row.get('bundle')
    return isinstance(bundle, dict) and all(
        isinstance(bundle.get(k), str) and bool(bundle[k].strip()) for k in ROUTE_BUNDLE_FIELDS
    )


def carries_route(row):
    """A ledger row carries a route only as a plan/record row whose bundle names what to launch."""
    return isinstance(row, dict) and row.get('stage') in LAUNCH_STAGES and has_route_bundle(row)


def standalone_record_rows(rows, roll_ids=()):
    """Standalone `record` rows carrying a route bundle (excluding `workflow`, `explicit_resume`, and `roll`-owned decisions)."""
    owned = set(roll_ids or ())
    return [
        r for r in (rows or ())
        if carries_route(r)
        and r.get('stage') == 'record'
        and r.get('trigger') != 'workflow'
        and r.get('constraint') != 'explicit_resume'
        and not (r.get('decision_id') and r['decision_id'] in owned)
    ]


# The constraints of a row the user named: a named route (`record`/`roll`) and an explicit `--resume`.
NAMED_CONSTRAINTS = ('user_override', 'explicit_resume')


def automatic_routing_marker(entry):
    """`outside_automatic_routing` of a ledger row: what only automatic routing is held to that its launch reaches past,
    in a fixed order: the switches in effect now (`host_policy.automatic_routing_exclusions`: `account`, `model`) and
    `cadence` on a row the user named (NAMED_CONSTRAINTS) whose own answer carries the advisor_cadence alert `finalize`
    computed for it (launched at or over the limit), never from a second reading. Only a row that carries a launch has
    one: a plan/record row with a chosen bundle that its writer did not refuse (`host_policy_violation`)."""
    bundle = entry.get('bundle')
    if (entry.get('stage') not in LAUNCH_STAGES or entry.get('choice') in (None, 'none', 'split')
            or entry.get('host_policy_violation') or not isinstance(bundle, dict) or not bundle.get('account')):
        return None
    import account_fleet
    import host_policy
    marks = host_policy.automatic_routing_exclusions(bundle, account_fleet.load_accounts(), host_policy.load_policy())
    if entry.get('constraint') in NAMED_CONSTRAINTS and 'advisor_cadence' in (entry.get('alerts') or ()):
        marks.append('cadence')
    return marks or None


def append_ledger(entry):
    """Append one decision record. Auditing must never break routing, so failures are swallowed, except a data error of
    a fetched reference set while marking, which comes before the row and so re-runs the stage on the shipped set
    (public_data.with_fallback). Every row is marked here (`automatic_routing_marker`), so no writer can leave the
    marker out or set it by hand."""
    if not LEDGER_WRITES:
        return False
    entry = {k: v for k, v in entry.items() if k != 'outside_automatic_routing'}
    try:
        marker = automatic_routing_marker(entry)
    except Exception as exc:   # noqa: BLE001 - an unreadable fleet or policy leaves the row unmarked, never unwritten
        if public_data.is_data_error(exc) and public_data.held()['source'] == 'fetched':
            raise   # a reader failing on a fetched set, before the row: the stage runs again on the shipped set
        marker = None
    if marker:
        entry['outside_automatic_routing'] = marker
    try:
        line = json.dumps(entry, ensure_ascii=False, allow_nan=False) + '\n'
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with override_store.locked(path, timeout=5.0):
            if path.exists() and path.stat().st_size >= LEDGER_MAX_BYTES:
                try:
                    os.replace(path, rotated_ledger_path(path))
                except OSError:
                    pass
            with path.open('a', encoding='utf-8', newline='\n') as stream:
                stream.write(line)
        public_data.effect('ledger row')        # a re-run would write a second row: never re-run after this
        return True
    except (OSError, ValueError, TypeError):
        return False


LEDGER_TAIL_BYTES = 8 * 1024 * 1024    # plan lines carry a decision snapshot; only the newest part of a big file is read
SEGMENT_READ_ATTEMPTS = 5
SEGMENT_RETRY_DELAY_S = 0.02


def _file_identity(stat_result):
    if stat_result is None:
        return None
    return (
        getattr(stat_result, 'st_dev', None),
        getattr(stat_result, 'st_ino', None),
        getattr(stat_result, 'st_size', None),
        getattr(stat_result, 'st_mtime_ns', None),
    )


def _stat_or_none(path):
    """Return `(stat_result, None)` when present, `(None, None)` when missing, or `(None, exc)` on read error."""
    try:
        return path.stat(), None
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, exc


def _read_segment_bytes(path, max_bytes=None):
    """Read `(raw, fd_before_id, fd_after_id, offset, prev_byte, err)` from one segment file."""
    try:
        with path.open('rb') as stream:
            before_id = _file_identity(os.fstat(stream.fileno()))
            size = before_id[2] if before_id is not None and isinstance(before_id[2], int) else None
            if max_bytes is not None and size is not None and size > max_bytes:
                if max_bytes <= 0:
                    after_id = _file_identity(os.fstat(stream.fileno()))
                    return b'', before_id, after_id, size, b'\n', None
                offset = size - max_bytes
                stream.seek(offset - 1)
                prev_byte = stream.read(1)
                raw = stream.read(max_bytes)
            else:
                offset = 0
                prev_byte = b'\n'
                raw = stream.read()
            after_id = _file_identity(os.fstat(stream.fileno()))
    except FileNotFoundError:
        return None, None, None, 0, b'\n', None
    except OSError as exc:
        return None, None, None, 0, b'\n', exc
    return raw, before_id, after_id, offset, prev_byte, None


def decode_segment_text(segment):
    """Decode one segment dict from `read_two_segment_snapshot`, dropping a partial leading line when sliced."""
    raw = segment.get('raw') or b''
    offset = segment.get('offset') or 0
    prev_byte = segment.get('prev_byte', b'\n')
    text = raw.decode('utf-8-sig' if offset == 0 else 'utf-8', errors='replace')
    if offset > 0 and prev_byte != b'\n':
        text = text.partition('\n')[2]       # the first line is cut mid-record
    return text


def read_two_segment_snapshot(path=None, *, rotated_path=None, max_bytes=None,
                              attempts=SEGMENT_READ_ATTEMPTS, retry_delay=SEGMENT_RETRY_DELAY_S,
                              sleep=None):
    """Read `(rotated, active)` as one generation-checked snapshot in chronological order.

    Compares pre-open path stat, in-handle `fstat` before/after reading, and post-read path stat
    (`st_dev`, `st_ino`, `st_size`, `st_mtime_ns`) across the segment pair and retries up to
    `attempts` times on live rotation or transient `OSError`. Returns explicit metadata naming
    `retention_window='two_segment'` (rotations beyond the single archive overwrite older rows),
    `complete`, `unreadable_segments`, and `incomplete_reason` (`None`, `'missing_all'`,
    `'unreadable_segment'`, or `'unstable_generation'`). On exhausted generation instability,
    returns `segments=[]` so callers never receive a torn cross-generation mix.
    """
    active = Path(path or ledger_path())
    rotated = Path(rotated_path) if rotated_path is not None else rotated_ledger_path(active)
    wait = sleep if sleep is not None else time.sleep
    tries = max(1, int(attempts))
    budget = None if max_bytes is None else max(0, int(max_bytes))

    for attempt_index in range(tries):
        before_act, act_stat_err = _stat_or_none(active)
        before_act_id = _file_identity(before_act)
        act_size = before_act.st_size if before_act is not None else 0
        need_rotated = budget is None or (budget - act_size > 0)
        if need_rotated:
            before_rot, rot_stat_err = _stat_or_none(rotated)
            before_rot_id = _file_identity(before_rot)
        else:
            before_rot, rot_stat_err, before_rot_id = None, None, None

        if (before_act is None and act_stat_err is None
                and before_rot is None and rot_stat_err is None):
            after_act, after_act_err = _stat_or_none(active)
            after_rot, after_rot_err = _stat_or_none(rotated)
            if (after_act is None and after_act_err is None
                    and after_rot is None and after_rot_err is None):
                return {
                    'present': False,
                    'complete': False,
                    'retention_window': 'two_segment',
                    'segments': [],
                    'existing_roles': (),
                    'unreadable_segments': [],
                    'incomplete_reason': 'missing_all',
                    'attempts': attempt_index + 1,
                    'truncated_by_budget': False,
                }
            if attempt_index + 1 < tries and retry_delay > 0:
                wait(retry_delay)
            continue

        unreadable = []
        had_mismatch = False
        active_seg = None
        rotated_seg = None
        truncated = False

        if need_rotated:
            remaining = None if budget is None else max(0, budget - act_size)
            if rot_stat_err is not None:
                unreadable.append({'role': 'rotated', 'path': str(rotated), 'error': type(rot_stat_err).__name__})
            elif before_rot is not None:
                raw, fd_before, fd_after, offset, prev_byte, read_err = _read_segment_bytes(rotated, remaining)
                if read_err is not None:
                    unreadable.append({'role': 'rotated', 'path': str(rotated), 'error': type(read_err).__name__})
                elif fd_before is None:
                    had_mismatch = True
                else:
                    if fd_before != fd_after or fd_before != before_rot_id:
                        had_mismatch = True
                    if offset > 0:
                        truncated = True
                    rotated_seg = {
                        'role': 'rotated',
                        'path': rotated,
                        'raw': raw,
                        'offset': offset,
                        'prev_byte': prev_byte,
                        'size': fd_after[2] if fd_after is not None else len(raw),
                    }

        if act_stat_err is not None:
            unreadable.append({'role': 'active', 'path': str(active), 'error': type(act_stat_err).__name__})
        elif before_act is not None:
            raw, fd_before, fd_after, offset, prev_byte, read_err = _read_segment_bytes(active, budget)
            if read_err is not None:
                unreadable.append({'role': 'active', 'path': str(active), 'error': type(read_err).__name__})
            elif fd_before is None:
                had_mismatch = True
            else:
                if fd_before != fd_after or fd_before != before_act_id:
                    had_mismatch = True
                if offset > 0:
                    truncated = True
                active_seg = {
                    'role': 'active',
                    'path': active,
                    'raw': raw,
                    'offset': offset,
                    'prev_byte': prev_byte,
                    'size': fd_after[2] if fd_after is not None else len(raw),
                }

        after_act, after_act_err = _stat_or_none(active)
        if after_act_err is not None:
            if not any(item['role'] == 'active' for item in unreadable):
                unreadable.append({'role': 'active', 'path': str(active), 'error': type(after_act_err).__name__})
        elif _file_identity(after_act) != before_act_id:
            had_mismatch = True

        if need_rotated:
            after_rot, after_rot_err = _stat_or_none(rotated)
            if after_rot_err is not None:
                if not any(item['role'] == 'rotated' for item in unreadable):
                    unreadable.append({'role': 'rotated', 'path': str(rotated), 'error': type(after_rot_err).__name__})
            elif _file_identity(after_rot) != before_rot_id:
                had_mismatch = True

        segments = [seg for seg in (rotated_seg, active_seg) if seg is not None]
        existing_roles = tuple(
            role for role, st, err in (
                ('rotated', before_rot, rot_stat_err),
                ('active', before_act, act_stat_err),
            )
            if st is not None or err is not None
        )
        if not had_mismatch and not unreadable:
            return {
                'present': True,
                'complete': True,
                'retention_window': 'two_segment',
                'segments': segments,
                'existing_roles': existing_roles,
                'unreadable_segments': [],
                'incomplete_reason': None,
                'attempts': attempt_index + 1,
                'truncated_by_budget': truncated,
            }
        if attempt_index + 1 < tries:
            if retry_delay > 0:
                wait(retry_delay)
            continue
        reason = 'unstable_generation' if had_mismatch else 'unreadable_segment'
        return {
            'present': True,
            'complete': False,
            'retention_window': 'two_segment',
            'segments': [] if had_mismatch else segments,
            'existing_roles': existing_roles,
            'unreadable_segments': unreadable,
            'incomplete_reason': reason,
            'attempts': attempt_index + 1,
            'truncated_by_budget': truncated,
        }


def read_ledger(path=None, limit=500):
    snap = read_two_segment_snapshot(path, max_bytes=LEDGER_TAIL_BYTES)
    if not snap['present'] or not snap['segments']:
        return []
    bounded = isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
    lines = []
    for seg in snap['segments']:
        lines.extend(decode_segment_text(seg).splitlines())
    if bounded:
        lines = lines[-limit:]
    records = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            records.append(row)
    return records


def usage_digest(usage):
    """Per-account observation times and window usage, enough to compute a burn rate later. A pooled window keeps its
    account count and each member's own window (used share and reset, by position: no label), so a replay prices and
    gates it member by member as routing did (quota_pools.pool_row)."""
    digest = {}
    for name, row in (usage.get('accounts') or {}).items():
        windows = []
        for w in row.get('windows') or []:
            item = {'id': w.get('id'), 'used_pct': w.get('used_pct'), 'resets_at': w.get('resets_at')}
            if isinstance(w.get('accounts'), int) and not isinstance(w.get('accounts'), bool) and w['accounts'] > 1:
                item['accounts'] = w['accounts']
            if isinstance(w.get('members'), list):
                item['members'] = [{'used_pct': m.get('used_pct'), 'resets_at': m.get('resets_at')}
                                   for m in w['members'] if isinstance(m, dict)]
            windows.append(item)
        digest[name] = {'status': row.get('status'), 'fetched_at': row.get('fetched_at'), 'windows': windows}
    return digest


def burn_projection(account, window, records, now, current_fetched=None):
    """Observed %/hour of one window across ledger snapshots that share its reset time."""
    points = {}
    if current_fetched is not None and usage_reading.finite_number(window.get('used_pct')):
        points[current_fetched] = window['used_pct']
    for record in records:
        row = (record.get('usage') or {}).get(account) or {}
        fetched = usage_reading.timestamp(row.get('fetched_at'))
        if fetched is None or not 0 <= (now - fetched).total_seconds() <= BURN_LOOKBACK_SECONDS:
            continue
        for item in row.get('windows') or []:
            if (isinstance(item, dict) and item.get('id') == window.get('id')
                    and item.get('resets_at') == window.get('resets_at')
                    and usage_reading.finite_number(item.get('used_pct'))):
                points[fetched] = item['used_pct']
    if len(points) < 2:
        return None
    first, last = min(points), max(points)
    span = (last - first).total_seconds()
    rise = points[last] - points[first]
    if span < BURN_MIN_SPAN_SECONDS or rise <= 0:
        return None
    rate = rise / (span / 3600)
    return {'pct_per_hour': round(rate, 2), 'span_hours': round(span / 3600, 2),
            'hours_to_exhaustion': round((100 - points[last]) / rate, 2)}


def _reset_days(window):
    """Days until a window's reset, or None when no reset timer has started (e.g. an idle pooled window)."""
    seconds = window.get('seconds_until_reset')
    return seconds / 86400 if usage_reading.finite_number(seconds, low=0, high=float('inf')) else None


def _idle_window_text(window):
    days = _reset_days(window)
    base = f'{window["id"]} {window["remaining_pct_before_reset"]:.0f}%'
    return f'{base} ({days:.1f}d)' if days is not None else base


def capacity_alerts(usage, carrying, records, now, model='', account_specs=None):
    """Deterministic warnings for the account(s) that will carry work. They never block dispatch."""
    alerts = []
    accounts = usage.get('accounts') or {}
    account_specs = account_specs if isinstance(account_specs, dict) else {}
    for name in carrying:
        row = accounts.get(name)
        if not isinstance(row, dict) or row.get('reason') == 'account_missing':
            alerts.append({'code': 'telemetry_missing', 'severity': 'info', 'account': name,
                           'message': f'{name}: no usage observation; unknown is not exhausted.'})
            continue
        if row.get('flag_conflict'):
            alerts.append({'code': 'stale_flag_conflict', 'severity': 'warn', 'account': name,
                           'message': f'{name}: collector reports stale=false but the observation is '
                                      f'{row["observation_age_seconds"] / 86400:.1f} days old.'})
        window = usage_reading.tightest_window(row, model, account_specs.get(name))
        if window is None:
            if not row.get('flag_conflict'):
                alerts.append({'code': 'telemetry_not_current', 'severity': 'info', 'account': name,
                               'message': f'{name}: no current window observation.'})
            continue
        remaining = window['remaining_pct_before_reset']
        days = _reset_days(window)
        if remaining <= ALERT_REMAINING_PCT:
            reset_note = f', resets in {days:.1f} days.' if days is not None else '.'
            alerts.append({'code': 'low_remaining', 'severity': 'warn', 'account': name,
                           'window': window['id'],
                           'message': f'{name}/{window["id"]}: {remaining:.0f}% left{reset_note}'})
        burn = (burn_projection(name, window, records, now, usage_reading.timestamp(row.get('fetched_at')))
                if days is not None else None)
        if burn and burn['hours_to_exhaustion'] * 3600 < window['seconds_until_reset']:
            alerts.append({'code': 'exhaustion_before_reset', 'severity': 'warn', 'account': name,
                           'window': window['id'], 'burn': burn,
                           'message': f'{name}/{window["id"]}: burning {burn["pct_per_hour"]}%/h over '
                                      f'{burn["span_hours"]}h; empty in ~{burn["hours_to_exhaustion"]}h but '
                                      f'resets in {days:.1f} days.'})
    if any(a['code'] in ('low_remaining', 'exhaustion_before_reset') for a in alerts):
        metered = usage_reading.metered_names()
        for name, row in accounts.items():
            is_metered = (
                name.lower() in metered
                or row.get('billing') == 'metered'
                or any(w.get('id') == 'spend' for w in row.get('windows') or [])
            )
            window = (usage_reading.tightest_window(row) if name not in carrying and not is_metered
                      and row.get('status') == 'fresh' else None)
            if window and window['remaining_pct_before_reset'] >= IDLE_REMAINING_PCT:
                shown = ', '.join(_idle_window_text(w) for w in usage_reading.applicable_windows(row))
                alerts.append({'code': 'idle_alternative', 'severity': 'info', 'account': name,
                               'message': f'{name}: {shown} left. Informational: percentages '
                                          'are not token-equivalent across providers; ask before relaxing a pin.'})
    return alerts


def cadence_records(account, spec, now):
    """The rows an account's dispatch cadence is counted from: the ledger and the registry's launches."""
    return read_ledger() + dispatch_registry.launch_records({'accounts': {account: spec}}, now)


def account_cadence_alert(records, now, account, spec):
    """Optional account-declared dispatch cadence, at its limit: the same count and wait the plan's cadence window
    reads (quota_pools.cadence_window_state). No implied quota knowledge. Its sentence is also the one warning of a
    named route that reaches past the cadence (route_judge.automatic_routing_texts)."""
    import quota_pools
    limits = quota_pools.cadence_limits(spec)
    if limits is None:
        return None
    seconds, limit = limits
    count = len(quota_pools.cadence_dispatches(account, records, now, seconds))
    if count < limit:
        return None
    _, state, _ = quota_pools.cadence_window_state(account, spec, records, now)
    return {'code': 'advisor_cadence', 'severity': 'info', 'account': account,
            'message': f"{account}: {count} of {limit:g} dispatches in the {seconds / 3600:g}h cadence window, a pace "
                       "declared for automatic routing and counted from this machine's launches (it does not measure "
                       f"remaining quota); a seat frees in {state['reset_hours']:.1f}h"}


def decision_snapshot(result, task=None):
    """The ranking and component scores this decision was made with, for the ledger. Replays read it as written."""
    if not isinstance(result.get('ranking'), list):
        return None
    import ledger_snapshot
    try:
        return ledger_snapshot.decision_snapshot(result, task=task)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def finalize(result, started, task=None, records=None, now=None):
    """Attach capacity alerts and write the ledger record. Returns the result unchanged otherwise. `records` and `now`
    are the reading the caller already made (route_judge.cadence_reading), so its alerts are the ones it said."""
    now = now or datetime.now(timezone.utc)
    usage = result.get('usage') or {}
    alerts = list(result.get('alerts') or [])
    bundle = result.get('selected_bundle') or {}
    if bundle.get('account'):
        import account_fleet
        try:
            spec = account_fleet.load_accounts().get('accounts', {}).get(bundle['account']) or {}
        except (OSError, ValueError):
            spec = {}
        if records is None:
            records = cadence_records(bundle['account'], spec, now)
        alerts += capacity_alerts(usage, [bundle['account']], records, now, bundle.get('model', ''),
                                  {bundle['account']: spec})
        cadence = account_cadence_alert(records, now, bundle['account'], spec)
        alerts += [cadence] if cadence else []
    decision = result.get('decision') or {}
    result['alerts'] = alerts
    task = task if isinstance(task, dict) else {}
    allocation_task = result.pop('_allocation_task', task)
    needs_row = allocation_task.get('needs') if isinstance(allocation_task.get('needs'), dict) else {}
    unavailable_row = result.pop('_unavailable', None)
    objective = task.get('objective')
    chain = task.get('chain') if isinstance(task.get('chain'), dict) else {}
    hours_val = (decision.get('task') or {}).get('hours') or task.get('expected_hours')
    diff_val = (decision.get('task') or {}).get('difficulty') or task.get('difficulty')
    expected_usd = result.get('expected_usd') if isinstance(result.get('expected_usd'), (int, float)) else bundle.get('expected_usd')
    if expected_usd is not None and isinstance(bundle, dict) and bundle:
        bundle.setdefault('expected_usd', expected_usd)
        result.setdefault('expected_usd', expected_usd)
    listed_rows = result.pop('_listed_rows', None)
    route = result.pop('_route', None)
    from_roll = bool(result.pop('_from_roll', False))
    if LEDGER_WRITES and result.get('stage') in LAUNCH_STAGES:
        result.update(dispatch_registry.issue(result, task, now, allocation_task=allocation_task, listed_rows=listed_rows,
                                              route=route, from_roll=from_roll))
    append_ledger({
        'v': 1, 'at': now.isoformat(), 'stage': result.get('stage'), 'source': result.get('source'),
        'choice': result.get('choice'), 'specialty': result.get('specialty'),
        **({'task_id': task['task_id']} if task.get('task_id') else {}),
        **({'request_hash': task.get('request_hash') or task_request_hash(task)} if isinstance(task, dict) else {}),
        **{k: result[k] for k in ('decision_id', 'task_id', 'parent_id', 'task_hash', 'bound') if k in result},
        **({'host_session_id': task['host_session_id']} if task.get('host_session_id') else {}),
        # Who wrote the row (parent_id is only the parent link): the spawn gate binds Workflow and schedule
        # authorization to these, so a plan or record made in one session never authorizes another.
        **({'session_ids': ids} if (ids := own_session_ids()) else {}),
        'constraint': result.get('constraint'), 'basis': (result.get('basis') or '')[:BASIS_LIMIT] or None,
        **({'trigger': result['trigger']} if result.get('trigger') else {}),
        **({'reason_category': result['reason_category']} if result.get('reason_category') else {}),
        **({'host_policy_violation': result['host_policy_violation']} if 'host_policy_violation' in result else {}),
        'bundle': {k: bundle.get(k) for k in ('provider', 'account', 'model', 'effort', 'bundle_id', 'expected_usd', 'fast')
                   if bundle.get(k) is not None} if bundle else None,
        'chain': chain.get('id'), 'action': decision.get('action'), 'margin': decision.get('margin'),
        'hours': hours_val,
        'expected_usd': expected_usd,
        'kind': (decision.get('task') or {}).get('kind') or task.get('work_kind'),
        'difficulty': diff_val,
        **({'difficulty_source': (decision.get('task') or {})['difficulty_source']}
           if (decision.get('task') or {}).get('difficulty_source') else {}),
        **({'scorer': result['scorer'].get('source'),
            **({'scorer_type': result['scorer']['scorer_type']} if result['scorer'].get('scorer_type') else {}),
            **({'scorer_ms': result['scorer']['duration_ms']} if result['scorer'].get('duration_ms') is not None else {})}
           if isinstance(result.get('scorer'), dict) else {}),
        **({'profile': {k: v for k, v in decision['task']['profile'].items() if k != 'reason'}}
           if isinstance((decision.get('task') or {}).get('profile'), dict) else {}),
        'local_only': bool(needs_row.get('local_only')) or None,
        **({'local_only_reason': str(needs_row.get('local_only_reason'))[:200]} if needs_row.get('local_only_reason') else {}),
        **({'unavailable': list(unavailable_row)} if unavailable_row else {}),
        'router_choice': result.get('router_choice'), 'agrees': result.get('agrees'),
        **({'classifier_skipped': result['classifier_skipped']} if 'classifier_skipped' in result else {}),
        **({'data_errors': list(result['data_errors'])} if result.get('data_errors') else {}),
        **({'keep_whole': kept['reason'], 'task_count': kept.get('task_count')}
           if (kept := next((a for a in alerts if a.get('code') == 'kept_whole'), None)) else {}),
        'objective': objective[:200] if isinstance(objective, str) else None,
        'reason': (result.get('reason') or decision.get('reason') or result.get('error') or '')[:600] or None,
        'duration_ms': int((time.monotonic() - started) * 1000),
        'usage': usage_digest(usage), 'alerts': [a['code'] for a in alerts],
        **({'decision_snapshot': snapshot} if (snapshot := decision_snapshot(result, allocation_task)) else {})})
    return result


def task_request_hash(task):
    if not isinstance(task, dict):
        return ''
    existing = task.get('request_hash') or task.get('task_hash')
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    payload = {k: v for k, v in scorer_client.scorer_task_fields(task).items() if k in ('objective', 'context', 'environment')}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()[:24] if payload else ''
