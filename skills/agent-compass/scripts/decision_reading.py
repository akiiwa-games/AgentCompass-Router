"""The quota reading a real `roll` launch is decided on.

A launch reads the quota source of the route it chose, once, before that route is launched: a route the user named or
a worker the caller resumed is read before its one decision (and before the worker's gate, which reads the same cache);
an automatically chosen route is read where the plan chose it, and the same plan runs again on that reading
(roll._reread). This module owns what is read and how:

- one forced collection of one source (`usage_core.collect_local_usage(force=True)`, the collector's own code path,
  which honours the Claude 429 back-off), waited for at most `READ_TIMEOUT_SECONDS` and at most what is left of the
  roll's `ROLL_READ_SECONDS` (roll.DecisionReads keeps that count);
- a reading is taken only when the collector's own file is the file the decision reads (a named file, `--usage-cache`
  or ROUTER_USAGE_CACHE, cannot be written by the collector: its rows are decided on as they stand, by their own time);
- a reading counts when the answer's row carries the fetched time of this read: an answer older than the read (a
  gateway's stale readAt) is a failed reading, whatever the collector wrote;
- a reading at most FRESH_SECONDS old, held in the file the decision reads, counts and is not read again;
- a failed reading refuses nothing: the decision keeps the usage snapshot it was made on (the plan's `usage`, which the
  launch uses as well), and the caller gets one warning that says so.
"""
from pathlib import Path
import threading
import time

import account_fleet
import usage_cache
import usage_core
import usage_reading

FRESH_SECONDS = 120
# Measured on the development machine (one forced collection, warm): claude 1.2 s, claude-2 2.1 s, codex 0.8 s,
# antigravity 8.6 s. One source waits at most READ_TIMEOUT_SECONDS; a roll waits at most ROLL_READ_SECONDS in total.
READ_TIMEOUT_SECONDS = 20
ROLL_READ_SECONDS = 20


def quota_source(account):
    """The account whose cache row carries the quota the route draws on (a pooled account reads its source's row)."""
    return account_fleet.configured_quota_sources().get(account, account)


def reads_quota(account, accounts):
    """An account declared `unmetered` or `unlimited` (Dot, ChatGPT Web) has no quota window to read."""
    spec = ((accounts or {}).get('accounts') or {}).get(account) or {}
    return bool(account) and not (spec.get('unmetered') or spec.get('unlimited'))


def refreshable(explicit=None):
    """True when the decision's cache is the collector's own file, the only file a forced collection writes."""
    paths = usage_reading.cache_paths(explicit)
    return bool(paths) and Path(paths[0]).resolve() == usage_core.CACHE_PATH.resolve()


def row_fetched(source, explicit=None):
    """The fetched time of `source`'s row in the file the decision reads (usage_reading.usage_snapshot's own order), or None."""
    for candidate in usage_reading.cache_paths(explicit):
        try:
            providers = usage_cache.read_document(candidate)['providers']
        except (OSError, ValueError, UnicodeError):
            continue
        return usage_reading.timestamp((providers.get(source) or {}).get('fetched_at'))
    return None


def held_is_recent(source, explicit=None, now=None):
    """True when the row held for `source` is at most FRESH_SECONDS old: a decision may count it without a read."""
    fetched = row_fetched(source, explicit)
    if fetched is None:
        return False
    age = (now or time.time()) - fetched.timestamp()
    return 0 <= age <= FRESH_SECONDS


def read(source, timeout=None):
    """One forced collection of `source`, waited for at most `timeout` seconds. Returns {'source', 'read_at', 'seconds',
    'ok', 'reason'}: `ok` only when the collector answered now and the row it wrote carries this read's fetched time;
    `reason` names what failed (a class name, a provider's error code, or the time of an older answer)."""
    timeout = READ_TIMEOUT_SECONDS if timeout is None else timeout
    started = time.time()
    box = {}

    def collect():
        try:
            box['items'] = usage_core.collect_local_usage([source], force=True)
        except Exception as exc:  # noqa: BLE001 - a failed reading refuses nothing; only its class is kept
            box['error'] = type(exc).__name__

    worker = threading.Thread(target=collect, daemon=True)
    worker.start()
    worker.join(max(0.0, timeout))
    record = {'source': source, 'read_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(started)),
              'seconds': round(time.time() - started, 2)}
    if worker.is_alive():
        return {**record, 'ok': False, 'reason': f'no answer within {timeout:g} s'}
    if 'error' in box:
        return {**record, 'ok': False, 'reason': box['error']}
    items = [item for item in box.get('items') or () if getattr(item, 'provider_id', None) == source]
    taken = [item for item in items if item.available and not item.error and not item.waiting]
    if not taken:
        reason = next((str(item.error_code or (f'HTTP {item.error_status}' if item.error_status else None)
                           or ('another collector holds it' if item.waiting else 'provider error'))
                       for item in items), 'not collected')
        return {**record, 'ok': False, 'reason': reason}
    fetched = row_fetched(source)
    if fetched is None or fetched.timestamp() < started:
        when = fetched.isoformat() if fetched else 'unknown'
        return {**record, 'ok': False, 'reason': f'the answer is older than this read (its time {when})'}
    return {**record, 'ok': True, 'reason': None}


def warning(record):
    """The one warning a failed reading leaves on the caller's result."""
    return (f"The quota reading of {record['source']} failed ({record['reason']}); the decision stands on the usage "
            'snapshot it was made on, which the launch uses too.')
