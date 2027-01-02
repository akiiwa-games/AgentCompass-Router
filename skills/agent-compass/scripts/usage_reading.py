"""Read the collector's usage cache into the routing usage snapshot, and the windows of a reading that bind a model."""
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import time

import account_state
import env_vars
import provider_inventory
import usage_cache
import window_scope


USAGE_CACHE_ENV = 'ROUTER_USAGE_CACHE'
METERED_NAMES_ENV = 'ROUTER_METERED_NAMES'
MAX_AGE_SECONDS = 900
FLAG_CONFLICT_SECONDS = 24 * 3600   # collector says stale=false but the observation is this old
DEFAULT_METERED_ACCOUNTS = ()    # metered/proxy accounts are discovered dynamically via billing='metered' or ROUTER_METERED_NAMES
_STDLIB_TIME_TIME = time.time
_CLAUDE_FILE_HITS_CACHE: dict[str, tuple[tuple[int, int], list[tuple]]] = {}
_CLAUDE_FILE_HITS_CACHE_MAX = 64
_CLAUDE_PROJ_SCAN_CACHE: dict[str, tuple[float, list[tuple]]] = {}
_CLAUDE_PROJ_SCAN_TTL = 3.0


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def finite_number(value, low=0, high=100):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and low <= value <= high)


SESSION_LIMIT_RE = re.compile(
    r'hit your (?:session )?limit\s*[·•-]\s*resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(UTC\)',
    re.I,
)


def parse_session_limit_reset(text, hit_at):
    match = SESSION_LIMIT_RE.search(text or '')
    if not match or hit_at is None:
        return None
    hour = int(match.group(1)) % 12
    if match.group(3).lower() == 'pm':
        hour += 12
    minute = int(match.group(2) or 0)
    reset = hit_at.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if reset <= hit_at:
        reset += timedelta(days=1)
    if (reset - hit_at).total_seconds() > 6 * 3600:
        reset -= timedelta(days=1)
    return reset if reset > hit_at else None


def _usage_home(source_path):
    env_home = os.environ.get('ROUTER_PROVIDER_HOME')
    if not source_path:
        return Path(env_home).expanduser() if env_home else None
    path = Path(source_path).resolve()
    if path == usage_cache.canonical_path().resolve():   # the state dir may sit anywhere (ROUTER_STATE_DIR)
        return Path(env_home).expanduser() if env_home else Path.home()
    return usage_cache.home_of(path)


def claude_session_limit(account, home_dir, now, inventory=None):
    """Detect an active 5h session-limit 429 from local Claude session logs or persisted rate-limits.json."""
    if not home_dir:
        return None
    inventory = provider_inventory.discover(home=home_dir) if inventory is None else inventory
    discovered = (inventory.get('accounts') or {}).get(account) or {}
    if discovered.get('family') != 'claude' or not discovered.get('home'):
        return None
    try:
        is_real_home = home_dir.resolve() == Path.home().resolve()
    except OSError:
        is_real_home = False
    state_dir = (Path(os.environ.get('ROUTER_STATE_DIR')).expanduser()
                 if is_real_home and os.environ.get('ROUTER_STATE_DIR')
                 else home_dir / '.agent-compass')
    store_path = state_dir / 'rate-limits.json'
    persisted = {}
    if store_path.is_file():
        try:
            loaded = json.loads(store_path.read_text(encoding='utf-8-sig'))
            if isinstance(loaded, dict):
                persisted = loaded
        except (OSError, ValueError):
            persisted = {}
    latest_hit = None
    rec = persisted.get(account)
    if isinstance(rec, dict):
        hit_ts = timestamp(rec.get('hit_at'))
        reset_ts = timestamp(rec.get('resets_at'))
        if hit_ts and reset_ts and hit_ts <= now < reset_ts and (now - hit_ts).total_seconds() <= 5 * 3600:
            latest_hit = (hit_ts, reset_ts)
    proj_dir = Path(discovered['home']) / 'projects'
    if proj_dir.is_dir():
        proj_key = str(proj_dir)
        is_live = (
            time.time is _STDLIB_TIME_TIME
            and not hasattr(time.time, '_mock_name')
            and abs(now.timestamp() - time.time()) <= 60
        )
        raw_hits: list[tuple] | None = None
        mono_now = time.monotonic()
        if is_live:
            cached_scan = _CLAUDE_PROJ_SCAN_CACHE.get(proj_key)
            if cached_scan is not None and mono_now - cached_scan[0] < _CLAUDE_PROJ_SCAN_TTL:
                raw_hits = cached_scan[1]
        if raw_hits is None:
            cutoff = min(now.timestamp(), time.time()) - 5 * 3600
            try:
                candidates = []
                with os.scandir(proj_dir) as top:
                    for d in top:
                        try:
                            if not d.is_dir(follow_symlinks=True):
                                continue
                            with os.scandir(d.path) as sub:
                                for entry in sub:
                                    if not entry.name.endswith('.jsonl'):
                                        continue
                                    try:
                                        if not entry.is_file(follow_symlinks=True):
                                            continue
                                        st = entry.stat(follow_symlinks=True)
                                    except OSError:
                                        continue
                                    if st.st_mtime >= cutoff:
                                        candidates.append((st.st_mtime, st.st_mtime_ns, st.st_size, entry.path))
                        except OSError:
                            continue
                candidates.sort(key=lambda x: x[0], reverse=True)
            except OSError:
                candidates = []
            raw_hits = []
            for _, mtime_ns, size, path_str in candidates[:5]:
                stamp = (mtime_ns, size)
                cached_file = _CLAUDE_FILE_HITS_CACHE.get(path_str)
                if cached_file is not None and cached_file[0] == stamp:
                    file_hits = cached_file[1]
                else:
                    file_hits = []
                    try:
                        with open(path_str, 'rb') as handle:
                            if size > 32768:
                                handle.seek(size - 32768)
                            chunk = handle.read().decode('utf-8', errors='ignore')
                    except OSError:
                        continue
                    for line in chunk.splitlines():
                        if 'limit' not in line:
                            continue
                        try:
                            entry = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(entry, dict):
                            continue
                        ts = timestamp(entry.get('timestamp'))
                        if ts is None:
                            continue
                        reset = parse_session_limit_reset(json.dumps(entry, ensure_ascii=False), ts)
                        if reset:
                            file_hits.append((ts, reset))
                    if len(_CLAUDE_FILE_HITS_CACHE) >= _CLAUDE_FILE_HITS_CACHE_MAX:
                        _CLAUDE_FILE_HITS_CACHE.pop(next(iter(_CLAUDE_FILE_HITS_CACHE)))
                    _CLAUDE_FILE_HITS_CACHE[path_str] = (stamp, file_hits)
                raw_hits.extend(file_hits)
            if is_live:
                _CLAUDE_PROJ_SCAN_CACHE[proj_key] = (mono_now, raw_hits)
        for ts, reset in raw_hits:
            if ts > now + timedelta(seconds=60):
                continue
            if reset and ts <= now < reset and (now - ts).total_seconds() <= 5 * 3600:
                if latest_hit is None or ts > latest_hit[0]:
                    latest_hit = (ts, reset)
    if latest_hit:
        hit_ts, reset_ts = latest_hit
        active = {k: v for k, v in persisted.items()
                  if isinstance(v, dict) and (r := timestamp(v.get('resets_at'))) is not None and r > now}
        new_entry = {'window': 'five_hour', 'used_pct': 100.0,
                     'hit_at': hit_ts.isoformat(), 'resets_at': reset_ts.isoformat()}
        if active.get(account) != new_entry:
            active[account] = new_entry
            try:
                state_dir.mkdir(parents=True, exist_ok=True)
                store_path.write_text(json.dumps(active, indent=2), encoding='utf-8')
            except OSError:
                pass
        return {'window': 'five_hour', 'used_pct': 100.0, 'hit_at': hit_ts, 'resets_at': reset_ts}
    return None


def pooled_reading(window_id, members, models=None):
    """One pooled window reading built from its members' own readings (each `window_state` of one account's window),
    by these rules: what is left is the sum over the members whose share is read, in percent of one account (two fresh
    accounts are 200%; a member with no reset yet adds what it shows left; a member not read, or whose reset has passed
    since its reading, adds nothing; None when none is read); the used share shown is the mean of the
    read ones; the reset is the next partial refill, the soonest reset still ahead of a member that has
    spent some (else the soonest one ahead); the reset has passed only when every member's has. The members travel with it, so
    routing prices and gates each on its own window (quota_pools.window_state). None for no member."""
    if not members:
        return None
    left = [m['observed_remaining_pct'] for m in members if m['observed_remaining_pct'] is not None]
    # A member whose window reports no reset yet (an idle account) counts with what it shows left, as one account's
    # such window is read (quota_pools.window_state: no remaining-before-reset -> the observed remaining).
    before = [b for m in members if (b := m['remaining_pct_before_reset'] if m['remaining_pct_before_reset'] is not None
                                     else m['observed_remaining_pct'] if m['reset_time_passed'] is None else None)
              is not None]
    used = [m['used_pct'] for m in members if m['used_pct'] is not None]
    active = [m for m in members if m['reset_time_passed'] is False]
    spent = [m for m in active if (m['used_pct'] or 0) > 0]
    soonest = min(spent or active, key=lambda m: timestamp(m['resets_at'])) if active else None
    passed = [m['reset_time_passed'] for m in members]
    return {
        'id': window_id,
        'used_pct': sum(used) / len(used) if used else None,
        'resets_at': soonest['resets_at'] if soonest else None,
        'seconds_until_reset': soonest['seconds_until_reset'] if soonest else None,
        'reset_time_passed': True if all(p is True for p in passed) else (False if soonest else None),
        'observed_remaining_pct': sum(left) if left else None,
        'remaining_pct_before_reset': sum(before) if before else None,
        'accounts': len(members),
        'members': list(members),
        **({'models': models} if models else {}),
    }


def window_state(window, now, observation_current=True):
    if isinstance(window.get('members'), list):
        # A pool: each counted account's own window is read as one account's, then pooled (pooled_reading).
        members = [{**window_state({'id': window.get('id'), 'used_pct': m.get('used_pct'), 'resets_at': m.get('resets_at')},
                                   now, observation_current),
                    'label': m.get('label'), 'position': n}
                   for n, m in enumerate(window['members'], 1) if isinstance(m, dict)]
        models = window_state({'id': window.get('id'), 'models': window.get('models')}, now).get('models')
        pooled = pooled_reading(window.get('id') if isinstance(window.get('id'), str) else None, members, models)
        if pooled is not None:
            return {**pooled, **({'rate_limited': True} if window.get('rate_limited') is True and pooled['reset_time_passed'] is False else {})}
    reset = timestamp(window.get('resets_at'))
    used = window.get('used_pct')
    # Providers (e.g. Magpie/Claude at 5h session limit) can report >100% utilization
    # (such as 101.0%); clamp finite values >100 to 100.0 instead of dropping to None.
    used = (100.0 if used > 100 else used) if finite_number(used, low=0, high=float('inf')) else None
    passed = reset <= now if reset else None
    # A pooled window without its members' own windows is a reading of an earlier version (the cache is derived state):
    # it is not read (refetched by the collector), never priced as one merged window.
    count = window.get('accounts')
    if isinstance(count, int) and not isinstance(count, bool) and count > 1:
        used = None
    left = 100 - used if used is not None else None
    return {
        'id': window.get('id') if isinstance(window.get('id'), str) else None,
        'used_pct': used,
        'resets_at': reset.isoformat() if reset else None,
        'seconds_until_reset': max(0, (reset - now).total_seconds()) if reset else None,
        'reset_time_passed': passed,
        'observed_remaining_pct': left,
        'remaining_pct_before_reset': left if passed is False and observation_current else None,
        **({'rate_limited': True} if window.get('rate_limited') is True and passed is False else {}),
        **({'models': window['models']} if isinstance(window.get('models'), list) and window['models']
           and all(isinstance(model, str) and model for model in window['models']) else {}),
    }


def cache_paths(explicit=None):
    """Files the usage reading may come from: one named file (--usage-cache or ROUTER_USAGE_CACHE), else the
    collector's canonical cache (see usage_cache.py)."""
    return usage_cache.read_paths(explicit, environ={**os.environ, USAGE_CACHE_ENV: env_vars.user_env(USAGE_CACHE_ENV) or ''})


def _metered_usd_details(details):
    """Spent and budget dollars from a collector row. None when this is not that reading.

    A permission or other miss carries no spend number. Routing still sees no window.
    """
    if not isinstance(details, dict) or details.get('kind') != 'metered_usd':
        return None
    spent = details.get('spent_usd')
    if isinstance(spent, bool) or not isinstance(spent, (int, float)):
        query = details.get('query')
        if query == 'no_permission':
            return {'kind': 'metered_usd', 'query': 'no_permission'}
        read_error = details.get('read_error')
        if query == 'failed' and isinstance(read_error, str) and read_error.strip():
            return {'kind': 'metered_usd', 'query': 'failed', 'read_error': read_error.strip()}
        return None
    budget = details.get('budget_usd')
    budget_usd = float(budget) if isinstance(budget, (int, float)) and not isinstance(budget, bool) else None
    return {'kind': 'metered_usd', 'spent_usd': float(spent), 'budget_usd': budget_usd}


def _codex_credits_details(details):
    """Sanitized Codex/Pi extra-credit status from a collector row, or None."""
    if not isinstance(details, dict) or details.get('kind') != 'codex_credits':
        return None
    raw_balance = details.get('balance')
    balance = None
    if isinstance(raw_balance, (int, float)) and not isinstance(raw_balance, bool) and math.isfinite(raw_balance):
        balance = float(raw_balance)
    elif isinstance(raw_balance, str) and raw_balance.strip():
        try:
            parsed = float(raw_balance.strip())
            balance = parsed if math.isfinite(parsed) else None
        except ValueError:
            balance = None
    return {
        'kind': 'codex_credits',
        'has_credits': details.get('has_credits') is True,
        'unlimited': details.get('unlimited') is True,
        'overage_limit_reached': details.get('overage_limit_reached') is True,
        'balance': balance,
        'spend_control_reached': details.get('spend_control_reached') is True,
    }


def extra_credits_available(usage_row):
    """True when a subscription account's fresh, available reading reports spendable extra credits."""
    if not isinstance(usage_row, dict):
        return False
    if usage_row.get('available') is False or usage_row.get('stale') is True:
        return False
    if 'status' in usage_row and usage_row.get('status') != 'fresh':
        return False
    details = _codex_credits_details(usage_row.get('usage_details'))
    if details is None:
        return False
    if not details['has_credits'] or details['overage_limit_reached'] or details['spend_control_reached']:
        return False
    if details['unlimited']:
        return True
    balance = details.get('balance')
    return isinstance(balance, (int, float)) and math.isfinite(balance) and balance > 0


def extra_credits_balance_text(usage_row):
    """Human-readable remaining extra credits text ('unlimited' or formatted credit count), or None."""
    details = _codex_credits_details((usage_row or {}).get('usage_details'))
    if details is None or not details['has_credits']:
        return None
    if details['unlimited']:
        return 'unlimited'
    balance = details.get('balance')
    if isinstance(balance, (int, float)) and math.isfinite(balance):
        return f'{balance:,.1f}' if abs(balance) >= 10 else f'{balance:.2f}'.rstrip('0').rstrip('.')
    return None


def extra_credits_warning(account, usage_row, wid=None, remaining_pct=None):
    """Warning text when dispatching on an exhausted or low subscription window backed by available extra credits."""
    balance = extra_credits_balance_text(usage_row) or 'available'
    win_part = f' {wid}' if wid else ''
    bal_part = 'unlimited credits' if balance == 'unlimited' else f'balance: {balance} credits'
    if isinstance(remaining_pct, (int, float)) and remaining_pct > 0:
        return (f'{account}{win_part} subscription window is low ({remaining_pct:.0f}% left); '
                f'dispatching on extra credits ({bal_part})')
    return (f'{account}{win_part} subscription window is exhausted (0% left); '
            f'dispatching on extra credits ({bal_part})')


def fleet_snapshot(fleet, path, names, now):
    """Include discovered quota owners before filtering the cache by execution account."""
    usage = usage_snapshot(path, names, now, quota_sources=provider_inventory.quota_sources(fleet),
                           inventory=fleet.get('_discovery') or {})
    return provider_inventory.merge_usage(usage, fleet, now, names)


def usage_snapshot(path=None, accounts=None, now=None, max_age_seconds=MAX_AGE_SECONDS, quota_sources=None, inventory=None):
    """Read the real collector cache; project an allowlist, never credentials or reset grants."""
    now = now or datetime.now(timezone.utc)
    attempts = []
    providers = polls = source = None
    for candidate in cache_paths(path):
        try:
            document = usage_cache.read_document(candidate)
            providers = document['providers']
            polls = document.get('poll') if isinstance(document.get('poll'), dict) else {}
            source = str(Path(candidate).resolve())
            break
        except (OSError, ValueError, UnicodeError):
            attempts.append({'path': str(candidate), 'status': 'unreadable_or_invalid'})
    if providers is None:
        return {'status': 'unknown', 'read_ok': False, 'read_at': now.isoformat(),
                'cache_path': None, 'attempts': attempts, 'accounts': {},
                'reason': 'No readable provider usage cache; locate the collector snapshot.'}
    requested = set(providers) if accounts is None else set(accounts)
    # Accounts the fleet document pools onto another account read that account's row.
    if quota_sources is None:
        import account_fleet
        quota_sources = account_fleet.configured_quota_sources()
    sources = quota_sources
    requested |= {sources[name] for name in requested if name in sources}
    home_dir = _usage_home(source)
    if inventory is None:
        default_home = Path(os.environ.get('ROUTER_PROVIDER_HOME') or Path.home())
        inventory = provider_inventory.discover(home=None if home_dir == default_home else home_dir)
    result = {}
    for account in sorted(requested):
        source_account = sources.get(account, account)
        row = providers.get(source_account)
        if not isinstance(row, dict):
            result[account] = {'status': 'unknown', 'reason': 'account_missing', 'windows': []}
            continue
        fetched = timestamp(row.get('fetched_at'))
        age = (now - fetched).total_seconds() if fetched else None
        allowed = usage_cache.poll_max_age(polls.get(source_account), now, max_age_seconds)
        current = (age is not None and 0 <= age <= allowed
                   and row.get('stale') is not True and row.get('available') is not False)
        raw_windows = row.get('windows')
        windows = [window_state(w, now, current) for w in
                   (raw_windows if isinstance(raw_windows, list) else []) if isinstance(w, dict)]
        limit = claude_session_limit(account, home_dir, now, inventory)
        rate_limited_until = None
        if limit is not None:
            fresh_recovered = (
                current and fetched is not None and fetched > limit['hit_at'] + timedelta(seconds=30)
                and any(w.get('id') in ('five_hour', '5h') and w.get('used_pct') is not None and w['used_pct'] < 100
                        for w in windows)
            )
            if not fresh_recovered:
                rate_limited_until = limit['resets_at'].isoformat()
                limit_win = window_state({
                    'id': 'five_hour',
                    'used_pct': 100.0,
                    'resets_at': rate_limited_until,
                    'rate_limited': True,
                }, now, observation_current=True)
                replaced = False
                for idx, w in enumerate(windows):
                    if w.get('id') in ('five_hour', '5h'):
                        windows[idx] = limit_win
                        replaced = True
                        break
                if not replaced:
                    windows.append(limit_win)
        metered_usd = row.get('backend_kind') == 'metered_usd'
        # A dollar balance has no reset, so remaining_pct_before_reset stays unset.
        # The reading is still current when the used share or the spent summary is known.
        balance_known = metered_usd and (
            any(w.get('observed_remaining_pct') is not None for w in windows)
            or isinstance(row.get('summary'), str)
        )
        usable = any(w['remaining_pct_before_reset'] is not None for w in windows) or balance_known
        details_out = (_metered_usd_details(row.get('usage_details'))
                       or _codex_credits_details(row.get('usage_details')))
        metered_no_permission = (
            metered_usd
            and isinstance(details_out, dict)
            and details_out.get('kind') == 'metered_usd'
            and details_out.get('query') == 'no_permission'
            and row.get('available') is False
            and row.get('stale') is False
            and age is not None and 0 <= age <= allowed
        )
        result[account] = {
            **({'quota_source': source_account} if source_account != account else {}),
            'status': ('no_permission' if metered_no_permission
                       else 'fresh' if current and usable
                       else 'stale' if fetched else 'unknown'),
            'fetched_at': fetched.isoformat() if fetched else None,
            'observation_age_seconds': age,
            **({'max_age_seconds': allowed} if allowed != max_age_seconds else {}),
            'available': row.get('available') if isinstance(row.get('available'), bool) else None,
            'stale': row.get('stale') if isinstance(row.get('stale'), bool) else None,
            # The collector can keep reporting stale=false for an account it stopped refreshing.
            'flag_conflict': bool(age is not None and age > FLAG_CONFLICT_SECONDS
                                  and row.get('stale') is False),
            'windows': windows,
            # The surface the reading needs was found not running after it (account_state.surface_down): a reading
            # that failed for any other reason never carries this (its row has an error or is unavailable).
            **({'surface_down_at': down} if (down := account_state.surface_down(row, now)) else {}),
            'subscription_expires_at': None,
            **({'rate_limited_until': rate_limited_until} if rate_limited_until else {}),
            **({'billing': row['billing']} if isinstance(row.get('billing'), str) else {}),
            **({'backend_kind': row['backend_kind']} if isinstance(row.get('backend_kind'), str) else {}),
            **({'summary': row['summary']} if metered_usd and isinstance(row.get('summary'), str) else {}),
            **({'usage_details': details_out} if details_out else {}),
            # A Magpie pool's per-account readings, for display only (hover detail); routing uses the windows.
            **({'pool_members': details['members']} if isinstance(details := row.get('usage_details'), dict)
               and details.get('kind') == 'magpie_pool' and isinstance(details.get('members'), list) else {}),
        }
    return {
        'status': 'cached_observations', 'read_ok': True, 'read_at': now.isoformat(),
        'cache_path': source, 'attempts': attempts, 'max_age_seconds': max_age_seconds,
        'accounts': result,
        'missing_accounts': [k for k, v in result.items() if v.get('reason') == 'account_missing'],
        'interpretation': 'Freshness uses each fetched_at, collector flags and reset time. '
            'Historical usage is readable but not current capacity. A reset is not subscription expiry. '
            'Unknown or stale telemetry is not zero, unlimited quota or subscription unavailability. '
            'Provider percentages are not equal tokens. A window binds only the models its declared scope names.',
    }


def metered_names():
    """Pay-per-use accounts are a last resort, so they are never suggested as spare capacity."""
    configured = {s.strip().lower() for s in (env_vars.user_env(METERED_NAMES_ENV) or '').split(',') if s.strip()}
    return configured | set(DEFAULT_METERED_ACCOUNTS)


def window_spec(account_spec, window_id):
    """The account spec's windows.<id> for a reading's window id (provider aliases resolved), or {}."""
    windows = (account_spec or {}).get('windows') if isinstance(account_spec, dict) else None
    if not isinstance(windows, dict) or not window_id:
        return {}
    import quota_pools
    spec = windows.get(quota_pools.canonical_window_id(account_spec, window_id))
    return spec if isinstance(spec, dict) else {}


def binding_windows(row, model='', account_spec=None):
    """The reading's windows that bind this model, by their data-declared scope (window_scope)."""
    return [w for w in row.get('windows') or []
            if window_scope.binds(model, w, window_spec(account_spec, w.get('id')))]


def applicable_windows(row, model='', account_spec=None):
    """Current windows that bind this model: binding_windows with a remaining percentage before reset."""
    return [w for w in binding_windows(row, model, account_spec) if w.get('remaining_pct_before_reset') is not None]


def tightest_window(row, model='', account_spec=None):
    return min(applicable_windows(row, model, account_spec), key=lambda w: w['remaining_pct_before_reset'], default=None)
