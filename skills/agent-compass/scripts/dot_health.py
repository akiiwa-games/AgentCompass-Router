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
LOOPBACK = ('127.0.0.1', 'localhost', '::1')
# What to do about each reason, said where a named route to the account is refused.
NEXT = {
    CREDENTIAL_EXPIRED: 'open the AgentCompass tray: the updated build renews the caller key by itself',
    CREDENTIAL_REVOKED: 'restart Dot2API from the AgentCompass tray: the updated build issues a new caller key',
    CREDENTIAL_UNKNOWN: 'the caller key is not in the local Dot2API database: run the Dot2API setup again',
    PLUGIN_NOT_CONNECTED: 'the Dot was not given the current address: the tray gives it when the ChatGPT Web bridge is open',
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


def plugin_fault(home, state_dir, bridge_installed=True):
    """A reason when the address and MCP link connect.json publishes are not the ones the Dot was last given, else None.

    A record without a fingerprint was written before links were fingerprinted: it cannot show that the link is the
    current one, so it counts as not given. Without the ChatGPT Web bridge on this machine nothing here can give the
    link, and the fault is not listed."""
    connect = _json(Path(home) / '.dot2api/connect.json')
    base, mcp = connect.get('public_base_url'), connect.get('mcp_url')
    if not base or not mcp:
        return None
    state = _json(Path(state_dir) / 'dot-plugin.json')
    if not state or not bridge_installed:
        return None   # no record: connected by hand, not managed by the tray; no bridge: the tray cannot repair it
    if state.get('wake_pending') and str(state.get('last_error') or '').startswith('paused:'):
        return DOT_PAUSED   # the Dot is paused in ChatGPT; its account owner resumes it, and the next resent wake ends this
    if state.get('url') != base or state.get('wake_pending') or state.get('mcp_fp') != mcp_fingerprint(mcp):
        return PLUGIN_NOT_CONNECTED
    return None
