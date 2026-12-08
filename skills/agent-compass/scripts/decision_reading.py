"""The quota reading a real `roll` launch is decided on.

A launch reads the quota source of the route it chose, once, before that route is launched: a route the user named or
a worker the caller resumed is read before its one decision; an automatically chosen route is read where the plan
chose it, and the same plan runs again on that reading (roll._reread). This module owns what is read and how:

- one forced collection of one source (`usage_core.collect_local_usage(force=True)`, the collector's own code path,
  which honours the Claude 429 back-off), waited for at most READ_TIMEOUT_SECONDS;
- a reading the cache holds at most FRESH_SECONDS old counts for a decision and is not read again (this also lets the
  briefs of one `roll --brief ...` command share the reading the first one took);
- a reading that fails, times out or is held by another collector refuses nothing: the decision keeps the reading it
  held, and the caller gets one warning that says so.

No window, no browser and no credential is opened here: the collector's own readers run, with CREATE_NO_WINDOW set by
them, and tokens are read by usage_core only.
"""
import threading
import time

import account_fleet
import usage_cache
import usage_core
import usage_reading

FRESH_SECONDS = 120
# Measured on the development machine (one forced collection, warm): claude 1.2 s, claude-2 2.1 s, codex 0.8 s,
# antigravity 8.6 s. The wait is bounded at this many seconds per source; a read that is still running then is failed.
READ_TIMEOUT_SECONDS = 20


def quota_source(account):
    """The account whose cache row carries the quota the route draws on (a pooled account reads its source's row)."""
    return account_fleet.configured_quota_sources().get(account, account)


def reads_quota(account, accounts):
    """An account declared `unmetered` or `unlimited` (Dot, ChatGPT Web) has no quota window to read."""
    spec = ((accounts or {}).get('accounts') or {}).get(account) or {}
    return bool(account) and not (spec.get('unmetered') or spec.get('unlimited'))


def held_age_seconds(source, now=None):
    """Seconds since the cache's reading of `source` was taken, or None when the cache holds none."""
    for candidate in usage_reading.cache_paths(None):
        try:
            providers = usage_cache.read_document(candidate)['providers']
        except (OSError, ValueError, UnicodeError):
            continue
        fetched = usage_reading.timestamp((providers.get(source) or {}).get('fetched_at'))
        return None if fetched is None else (now or time.time()) - fetched.timestamp()
    return None


def held_is_recent(source):
    """True when the reading held for `source` is recent enough to decide on: taken now, or a moment ago by this command."""
    age = held_age_seconds(source)
    return age is not None and 0 <= age <= FRESH_SECONDS


def read(source):
    """One forced collection of `source`. Returns {'source', 'ok', 'read_at', 'seconds', 'reason'}: `ok` only for a
    reading the collector took now (not a held one, not an error); `reason` names what failed, class names only."""
    started = time.time()
    box = {}

    def collect():
        try:
            box['items'] = usage_core.collect_local_usage([source], force=True)
        except Exception as exc:  # noqa: BLE001 - a failed reading refuses nothing; only its class is kept
            box['error'] = type(exc).__name__

    worker = threading.Thread(target=collect, daemon=True)
    worker.start()
    worker.join(READ_TIMEOUT_SECONDS)
    seconds = round(time.time() - started, 2)
    record = {'source': source, 'read_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(started)), 'seconds': seconds}
    if worker.is_alive():
        return {**record, 'ok': False, 'reason': f'no answer within {READ_TIMEOUT_SECONDS} s'}
    if 'error' in box:
        return {**record, 'ok': False, 'reason': box['error']}
    items = [item for item in box.get('items') or () if getattr(item, 'provider_id', None) == source]
    taken = [item for item in items if item.available and not item.error and not item.waiting]
    if not taken:
        reason = next((str(item.error_code or (f'HTTP {item.error_status}' if item.error_status else None)
                           or ('another collector holds it' if item.waiting else 'provider error'))
                       for item in items), 'not collected')
        return {**record, 'ok': False, 'reason': str(reason)[:120]}
    return {**record, 'ok': True, 'reason': None}


def warning(record):
    """The one warning a failed reading leaves on the caller's result."""
    return (f"The quota reading of {record['source']} failed ({record['reason']}); the launch is decided on the reading "
            'already held, which is not treated as exhausted.')


