"""What this machine's own files say about whether the Dot can work now. Read-only, local, no network, no hold.

The Dot is usable when the caller's credential is accepted by the local dot2api service and the Dot's ChatGPT plugin
points at the address the service is published on. Each fault below is read from files the service and the tray
already write, so it ends when the file says the fact has ended; nobody clears it.

`credential_fault`   the caller's key in client.json is expired, revoked or unknown to the local dot2api database.
`plugin_fault`       the tray has not (yet) given the Dot the address and MCP link connect.json publishes now.
`mcp_fingerprint`    the short fingerprint of an MCP link, stored in place of the link: the link carries the Dot's token.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

CREDENTIAL_EXPIRED = 'dot_credential_expired'
CREDENTIAL_REVOKED = 'dot_credential_revoked'
CREDENTIAL_UNKNOWN = 'dot_credential_unknown'
PLUGIN_NOT_CONNECTED = 'dot_plugin_not_connected'
DOT_PAUSED = 'dot_paused_in_chatgpt'
STALL_WAIT_SECONDS = 180.0
RENEW_WINDOW_SECONDS = 2 * 60 * 60
DEFAULT_TENANT = 'default'
DEFAULT_PRINCIPAL = 'dot'
TASK_PROGRESS_ACTIONS = ('task.claimed', 'complete_task', 'task.released', 'task.heartbeat')
SUBSCRIPTION_ACTIONS = ('subscription.created',)
LOOPBACK = ('127.0.0.1', 'localhost', '::1')
# What to do about each reason, said where a named route to the account is refused.
NEXT = {
    CREDENTIAL_EXPIRED: 'open the AgentCompass tray: the updated build renews the caller key by itself',
    CREDENTIAL_REVOKED: 'restart Dot2API from the AgentCompass tray: the updated build issues a new caller key',
    CREDENTIAL_UNKNOWN: 'the caller key is not in the local Dot2API database: run the Dot2API setup again',
    PLUGIN_NOT_CONNECTED: 'the Dot was not given the current address: open the AgentCompass tray, sign in to ChatGPT in the Dot2API card if needed, and reconnect',
    DOT_PAUSED: 'resume the Dot in ChatGPT (继续运行 你的 dot); the tray then sends the connection message again',
}


def _json(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mcp_fingerprint(mcp_url):
    return hashlib.sha1(str(mcp_url).encode()).hexdigest()[:12]


def token_row(database, key):
    """(expires, revoked) of the stored token whose SHA-256 is that of `key`, or None. Only those two columns are read."""
    connection = sqlite3.connect(f'file:{Path(database).as_posix()}?mode=ro', uri=True, timeout=2)
    try:
        row = connection.execute('SELECT expires, revoked FROM tokens WHERE hash=?',
                                 (hashlib.sha256(key.encode()).hexdigest(),)).fetchone()
    finally:
        connection.close()
    return None if row is None else (float(row[0]), bool(row[1]))


def is_local_service(base_url):
    """True when `base_url` names the service running on this machine, whose database and tokens these files hold."""
    return isinstance(base_url, str) and (urlparse(base_url).hostname or '') in LOOPBACK


def credential_fault(home, environ=None, now=None):
    """A reason when client.json's key is no longer accepted by the local service, else None. A remote service is not read."""
    now = time.time() if now is None else now
    environ = environ or {}
    if str(environ.get('DOT2API_BASE_URL') or '').strip() and str(environ.get('DOT2API_API_KEY') or '').strip():
        return None   # the environment names the service and the key, not client.json
    client = _json(Path(home) / '.dot2api/client.json')
    key, base = client.get('api_key'), client.get('base_url')
    database = Path(home) / '.dot2api/data/dot2api.sqlite3'
    if not isinstance(key, str) or not key.strip() or not isinstance(base, str) or not database.is_file():
        return None
    if not is_local_service(base):
        return None
    try:
        row = token_row(database, key.strip())
    except sqlite3.Error:
        return None
    if row is None:
        return CREDENTIAL_UNKNOWN
    expires, revoked = row
    return CREDENTIAL_REVOKED if revoked else CREDENTIAL_EXPIRED if expires <= now else None


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = connection.execute(f'PRAGMA table_info({table})').fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[1]) for row in rows}


def _token_from_connect(connect: dict) -> str:
    token = connect.get('dot_token')
    if isinstance(token, str) and token.strip():
        return token.strip()
    mcp_url = connect.get('mcp_url')
    if isinstance(mcp_url, str) and '/mcp/' in mcp_url:
        tail = mcp_url.split('/mcp/', 1)[1].split('?', 1)[0].split('#', 1)[0].strip('/')
        if tail:
            return tail
    return ''


def _lookup_token_scope(connection: sqlite3.Connection, key: str) -> tuple[str, str] | None:
    if not key:
        return None
    token_cols = _table_columns(connection, 'tokens')
    principal_cols = _table_columns(connection, 'principals')
    if not {'hash', 'principal'}.issubset(token_cols) or not {'id', 'tenant'}.issubset(principal_cols):
        return None
    try:
        row = connection.execute(
            'SELECT p.tenant, p.id FROM tokens t JOIN principals p ON p.id = t.principal WHERE t.hash = ?',
            (hashlib.sha256(key.encode()).hexdigest(),),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return (str(row[0] or DEFAULT_TENANT), str(row[1] or DEFAULT_PRINCIPAL))


def _resolve_scope(
    connection: sqlite3.Connection,
    db: Path,
    *,
    home: Path | None = None,
    tenant: str | None = None,
    principal: str | None = None,
) -> tuple[str, str]:
    resolved_tenant = tenant
    resolved_principal = principal
    if resolved_tenant is None or resolved_principal is None:
        config_dir = Path(home) / '.dot2api' if home is not None else (db.parent.parent if db.parent.name == 'data' else None)
        found = None
        if config_dir is not None:
            dot_key = _token_from_connect(_json(config_dir / 'connect.json'))
            if dot_key:
                found = _lookup_token_scope(connection, dot_key)
            if found is None:
                api_key = _json(config_dir / 'client.json').get('api_key')
                if isinstance(api_key, str) and api_key.strip():
                    client_scope = _lookup_token_scope(connection, api_key.strip())
                    if client_scope is not None:
                        found = (client_scope[0], DEFAULT_PRINCIPAL)
        if resolved_tenant is None:
            resolved_tenant = found[0] if found is not None else DEFAULT_TENANT
        if resolved_principal is None:
            resolved_principal = found[1] if found is not None else DEFAULT_PRINCIPAL
    return resolved_tenant, resolved_principal


def _max_subscription_expires(
    connection: sqlite3.Connection,
    *,
    queue: str,
    tenant: str,
    principal: str,
    sub_cols: set[str] | None = None,
) -> float | None:
    cols = _table_columns(connection, 'subscriptions') if sub_cols is None else sub_cols
    clauses = ['queue=?', "name='task.available'", 'active=1']
    params: list = [queue]
    if 'tenant' in cols:
        clauses.append('tenant=?')
        params.append(tenant)
    if 'principal' in cols:
        clauses.append('principal=?')
        params.append(principal)
    row = connection.execute(
        f"SELECT MAX(expires) FROM subscriptions WHERE {' AND '.join(clauses)}",
        tuple(params),
    ).fetchone()
    return None if row is None or row[0] is None else float(row[0])


def subscription_expires(
    home=None,
    *,
    database=None,
    queue='dot',
    tenant: str | None = None,
    principal: str | None = None,
) -> float | None:
    """Latest active ``task.available`` subscription expiry timestamp in scope, or None when absent/unreadable."""
    if database is not None:
        db = Path(database)
    elif home is not None:
        db = Path(home) / '.dot2api/data/dot2api.sqlite3'
    else:
        return None
    if not db.is_file():
        return None
    connection = None
    try:
        connection = sqlite3.connect(f'file:{db.as_posix()}?mode=ro', uri=True, timeout=2)
        resolved_tenant, resolved_principal = _resolve_scope(
            connection, db, home=Path(home) if home is not None else None, tenant=tenant, principal=principal,
        )
        return _max_subscription_expires(
            connection, queue=queue, tenant=resolved_tenant, principal=resolved_principal,
        )
    except sqlite3.Error:
        return None
    finally:
        if connection is not None:
            connection.close()


def _audit_timestamps(
    connection: sqlite3.Connection,
    *,
    queue: str,
    tenant: str,
    principal: str,
    task_cols: set[str],
    sub_cols: set[str],
) -> tuple[float, float]:
    """Return ``(last_task_activity, last_subscription_activity)`` scoped to ``(tenant, principal, queue)``."""
    audit_cols = _table_columns(connection, 'audit')
    if not audit_cols:
        return 0.0, 0.0
    if {'action', 'resource', 'timestamp'}.issubset(audit_cols):
        last_task = 0.0
        if 'id' in task_cols and 'queue' in task_cols:
            placeholders = ','.join('?' for _ in TASK_PROGRESS_ACTIONS)
            clauses = ['t.queue=?', f'a.action IN ({placeholders})']
            params: list = [queue, *TASK_PROGRESS_ACTIONS]
            if 'tenant' in task_cols:
                clauses.append('t.tenant=?')
                params.append(tenant)
            if 'tenant' in audit_cols:
                clauses.append('a.tenant=?')
                params.append(tenant)
            if 'principal' in audit_cols:
                clauses.append('a.principal=?')
                params.append(principal)
            row = connection.execute(
                f"SELECT MAX(a.timestamp) FROM audit a JOIN tasks t ON t.id = a.resource WHERE {' AND '.join(clauses)}",
                tuple(params),
            ).fetchone()
            last_task = 0.0 if row is None or row[0] is None else float(row[0])

        last_sub = 0.0
        if 'id' in sub_cols and 'queue' in sub_cols:
            placeholders = ','.join('?' for _ in SUBSCRIPTION_ACTIONS)
            clauses = ['s.queue=?', f'a.action IN ({placeholders})']
            params = [queue, *SUBSCRIPTION_ACTIONS]
            if 'tenant' in sub_cols:
                clauses.append('s.tenant=?')
                params.append(tenant)
            if 'principal' in sub_cols:
                clauses.append('s.principal=?')
                params.append(principal)
            if 'tenant' in audit_cols:
                clauses.append('a.tenant=?')
                params.append(tenant)
            if 'principal' in audit_cols:
                clauses.append('a.principal=?')
                params.append(principal)
            row = connection.execute(
                f"SELECT MAX(a.timestamp) FROM audit a JOIN subscriptions s ON s.id = a.resource WHERE {' AND '.join(clauses)}",
                tuple(params),
            ).fetchone()
            last_sub = 0.0 if row is None or row[0] is None else float(row[0])
        return last_task, last_sub

    # Compatibility with minimal test fixtures whose audit table only stores (principal, timestamp).
    if 'timestamp' in audit_cols and 'principal' in audit_cols:
        clauses = ['principal=?']
        params = [principal]
        if 'tenant' in audit_cols:
            clauses.append('tenant=?')
            params.append(tenant)
        row = connection.execute(
            f"SELECT MAX(timestamp) FROM audit WHERE {' AND '.join(clauses)}",
            tuple(params),
        ).fetchone()
        ts = 0.0 if row is None or row[0] is None else float(row[0])
        return ts, ts
    return 0.0, 0.0


def queue_activity(
    database,
    now=None,
    *,
    queue='dot',
    home=None,
    tenant: str | None = None,
    principal: str | None = None,
) -> dict | None:
    """Read-only queue, subscription, renewal, and scoped Dot audit summary from ``dot2api.sqlite3``."""
    db = Path(database)
    if not db.is_file():
        return None
    now = time.time() if now is None else now
    connection = None
    try:
        connection = sqlite3.connect(f'file:{db.as_posix()}?mode=ro', uri=True, timeout=2)
        resolved_tenant, resolved_principal = _resolve_scope(
            connection, db, home=Path(home) if home is not None else None, tenant=tenant, principal=principal,
        )
        task_cols = _table_columns(connection, 'tasks')
        sub_cols = _table_columns(connection, 'subscriptions')

        queued_clauses = ['queue=?', "status='queued'", 'available_at <= ?', 'expires > ?', 'attempts < max_attempts']
        queued_params: list = [queue, now, now]
        running_clauses = ['queue=?', "status='running'", 'expires > ?', '(lease_until IS NULL OR lease_until > ?)']
        running_params: list = [queue, now, now]
        if 'tenant' in task_cols:
            queued_clauses.append('tenant=?')
            queued_params.append(resolved_tenant)
            running_clauses.append('tenant=?')
            running_params.append(resolved_tenant)

        queued_row = connection.execute(
            f"SELECT COUNT(*), MIN(available_at) FROM tasks WHERE {' AND '.join(queued_clauses)}",
            tuple(queued_params),
        ).fetchone()
        running_row = connection.execute(
            f"SELECT COUNT(*) FROM tasks WHERE {' AND '.join(running_clauses)}",
            tuple(running_params),
        ).fetchone()
        try:
            last_dot_activity, last_sub_activity = _audit_timestamps(
                connection,
                queue=queue,
                tenant=resolved_tenant,
                principal=resolved_principal,
                task_cols=task_cols,
                sub_cols=sub_cols,
            )
        except sqlite3.OperationalError:
            last_dot_activity, last_sub_activity = 0.0, 0.0
        sub_expires = _max_subscription_expires(
            connection, queue=queue, tenant=resolved_tenant, principal=resolved_principal, sub_cols=sub_cols,
        )
        renew_task_status = None
        if sub_expires is not None:
            renew_clauses = ['idempotency_key=?']
            renew_params: list = [f'renew-{int(sub_expires)}']
            if 'tenant' in task_cols:
                renew_clauses.append('tenant=?')
                renew_params.append(resolved_tenant)
            if 'queue' in task_cols:
                renew_clauses.append('queue=?')
                renew_params.append(queue)
            renew_row = connection.execute(
                f"SELECT status FROM tasks WHERE {' AND '.join(renew_clauses)} ORDER BY created DESC LIMIT 1",
                tuple(renew_params),
            ).fetchone()
            renew_task_status = None if renew_row is None or renew_row[0] is None else str(renew_row[0])
    except sqlite3.Error:
        return None
    finally:
        if connection is not None:
            connection.close()
    return {
        'queued_count': int(queued_row[0] or 0) if queued_row else 0,
        'oldest_available': None if not queued_row or queued_row[1] is None else float(queued_row[1]),
        'running_count': int(running_row[0] or 0) if running_row else 0,
        'last_dot_activity': last_dot_activity,
        'last_subscription_activity': last_sub_activity,
        'subscription_expires': sub_expires,
        'renew_task_status': renew_task_status,
        'tenant': resolved_tenant,
        'principal': resolved_principal,
    }


def wake_reason(
    activity: dict | None,
    now: float,
    *,
    stall_wait: float = STALL_WAIT_SECONDS,
    renew_window: float = RENEW_WINDOW_SECONDS,
) -> str | None:
    """Return why the local Dot should be woken now, or None when healthy or unreadable."""
    if activity is None:
        return None
    oldest = activity.get('oldest_available')
    if (
        int(activity.get('queued_count') or 0) > 0
        and int(activity.get('running_count') or 0) == 0
        and oldest is not None
    ):
        idle_since = max(float(oldest), float(activity.get('last_dot_activity') or 0.0))
        if now - idle_since >= stall_wait:
            return 'queue_stalled'
    sub_exp = activity.get('subscription_expires')
    if sub_exp is None or float(sub_exp) <= now:
        return 'subscription_expired'
    if (
        float(sub_exp) - now <= renew_window
        and activity.get('renew_task_status') in ('completed', 'failed', 'cancelled', 'expired')
    ):
        return 'renewal_stuck'
    return None


def plugin_fault(home, state_dir):
    """A reason when the address and MCP link connect.json publishes are not the ones the Dot was last given, else None.

    A record without a fingerprint was written before links were fingerprinted: it cannot show that the link is the
    current one, so it counts as not given."""
    connect = _json(Path(home) / '.dot2api/connect.json')
    base, mcp = connect.get('public_base_url'), connect.get('mcp_url')
    if not base or not mcp:
        return None
    state = _json(Path(state_dir) / 'dot-plugin.json')
    if not state:
        return None   # no record: connected by hand, not managed by the tray
    if ((state.get('wake_pending') and str(state.get('last_error') or '').startswith('paused:'))
            or str(state.get('auto_wake_error') or '').startswith('paused:')):
        return DOT_PAUSED   # the Dot is paused in ChatGPT; its account owner resumes it, and the next resent wake ends this
    if state.get('url') != base or state.get('wake_pending') or state.get('mcp_fp') != mcp_fingerprint(mcp):
        return PLUGIN_NOT_CONNECTED
    return None
