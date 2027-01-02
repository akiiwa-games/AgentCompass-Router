"""Worker session reads: the Paseo agent record, its harness session log, and the context it has used."""

import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # run as a script under -I, which leaves its directory off the path

import antigravity_telemetry
import provider_inventory


_AGENT_RECORD_CACHE = {}
_SESSION_LOG_CACHE = {}
_SESSION_STATE_CACHE = {}


def _literal_agent_id(agent_id):
    return (
        isinstance(agent_id, str)
        and bool(agent_id)
        and agent_id == agent_id.strip()
        and agent_id not in ('.', '..')
        and not any(c in agent_id for c in '*?[]/\\\x00')
        and Path(agent_id).name == agent_id
    )


def _paseo_db_persistence(root, agent_id, *, exact=False):
    if exact:
        paseo_db = root / 'paseo.db'
    else:
        paseo_db = root / '.paseo' / 'paseo.db'
        if not paseo_db.is_file() and (root / 'paseo.db').is_file():
            paseo_db = root / 'paseo.db'
    if not paseo_db.is_file():
        return None
    connection = None
    try:
        connection = sqlite3.connect(paseo_db.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.5)
        row = connection.execute('SELECT record_json FROM agents WHERE id = ?', (agent_id,)).fetchone()
        if not row:
            return None
        doc = json.loads(row[0])
        persistence = doc.get('persistence') if isinstance(doc, dict) else None
        if not isinstance(persistence, dict) or not (
            isinstance(persistence.get('sessionId'), str) and persistence['sessionId'].strip()
        ):
            try:
                srow = connection.execute(
                    'SELECT provider, session_id FROM agent_provider_sessions '
                    'WHERE agent_id = ? AND is_current = 1 ORDER BY is_session_id DESC LIMIT 1',
                    (agent_id,),
                ).fetchone()
            except sqlite3.Error:
                srow = None
            if srow and isinstance(srow[1], str) and srow[1].strip():
                merged = dict(persistence) if isinstance(persistence, dict) else {}
                if srow[0]:
                    merged['provider'] = srow[0]
                merged['sessionId'] = srow[1]
                persistence = merged
        return persistence if isinstance(persistence, dict) else None
    except (sqlite3.Error, OSError, ValueError):
        return None
    finally:
        if connection is not None:
            connection.close()


def session_log(agent_id, home=None, paseo_home=None):
    """(provider, log path) of a Paseo agent's harness session, or None. Paseo keeps the harness session id in
    `$PASEO_HOME/paseo.db` (default `~/.paseo/paseo.db`, or legacy `agents/<workspace>/<agent id>.json`); Codex, Claude
    and Pi keep one log per session under the provider home."""
    explicit_home = Path(home) if home else None
    home = explicit_home or Path.home()
    if not _literal_agent_id(agent_id):
        return None
    agents_dir = os.environ.get('ROUTER_PASEO_AGENTS_DIR')
    persistence = None
    if agents_dir:
        agents_roots = [Path(agents_dir)]
    elif paseo_home is not None:
        paseo_root = Path(paseo_home)
        persistence = _paseo_db_persistence(paseo_root, agent_id, exact=True)
        agents_roots = [paseo_root / 'agents']
    elif explicit_home is not None:
        env_paseo = os.environ.get('PASEO_HOME')
        agents_roots = []
        if env_paseo:
            env_root = Path(env_paseo)
            persistence = _paseo_db_persistence(env_root, agent_id, exact=True)
            agents_roots.append(env_root / 'agents')
        if not persistence:
            persistence = _paseo_db_persistence(home, agent_id)
        agents_roots.append(home / '.paseo' / 'agents' if (home / '.paseo' / 'agents').is_dir() else home / 'agents')
    else:
        env_paseo = os.environ.get('PASEO_HOME')
        paseo_root = Path(env_paseo) if env_paseo else home / '.paseo'
        persistence = _paseo_db_persistence(paseo_root, agent_id, exact=bool(env_paseo))
        agents_roots = [paseo_root / 'agents']
        if not env_paseo and not (home / '.paseo' / 'agents').is_dir():
            agents_roots = [home / 'agents']
    if not persistence:
        for agents_root in agents_roots:
            rec_key = (str(agents_root), agent_id)
            record = _AGENT_RECORD_CACHE.get(rec_key)
            if record is not None and not record.is_file():
                record = None
            try:
                if record is None:
                    record = next(agents_root.glob(f'*/{agent_id}.json'), None)
                    if record is not None:
                        _AGENT_RECORD_CACHE[rec_key] = record
                if record is None:
                    continue
                doc = json.loads(record.read_text(encoding='utf-8'))
                if isinstance(doc, dict) and doc.get('id') in (None, agent_id):
                    candidate = doc.get('persistence') or {}
                    if candidate:
                        persistence = candidate
                        break
            except (OSError, ValueError):
                continue
    if not isinstance(persistence, dict):
        return None
    if persistence.get('provider') in ('antigravity', 'antigravity-resilient'):
        return antigravity_telemetry.transcript(persistence, home)
    provider, session = persistence.get('provider'), persistence.get('sessionId')
    if not provider or not session or any(c in str(session) for c in '*?[]/\\'):
        return None
    log_key = (str(home), provider, str(session))
    cached_log = _SESSION_LOG_CACHE.get(log_key)
    if cached_log is not None and cached_log[1].is_file():
        return cached_log
    if (explicit_home is None
            and not hasattr(provider_inventory.discover, '_mock_name')
            and not hasattr(provider_inventory.current, '_mock_name')):
        inventory = provider_inventory.current(read_only=True)
    else:
        inventory = provider_inventory.discover(home=explicit_home)
    row = (inventory.get('accounts') or {}).get(provider) or {}
    family = row.get('family') or provider_inventory.launcher_family(provider)
    root = Path(row['home']) if row.get('home') else home / ('.pi/agent' if family == 'pi' else '.' + str(family))
    patterns = {'codex': [f'sessions/**/rollout-*-{session}.jsonl', f'archived_sessions/rollout-*-{session}.jsonl'],
                'claude': [f'projects/*/{session}.jsonl'],
                'pi': [f'sessions/**/*{session}*.jsonl']}
    for pattern in patterns.get(family, []):
        found = next(root.glob(pattern), None)
        if found:
            _SESSION_LOG_CACHE[log_key] = (family, found)
            return family, found
    return None


def session_state(agent_id, home=None, paseo_home=None):
    """{'compactions', 'compacted_tokens', 'context_tokens', 'historical_context_tokens'} from the agent's session log.
    `compacted_tokens` sums the historical pre-compaction context each compaction replaced (Codex: the last positive reading
    before the event; Claude `preTokens` / `cumulativeDroppedTokens`; Pi `tokensBefore`); `context_tokens` is the latest
    active reading; `historical_context_tokens` is their uncompressed sum (`compacted_tokens + context_tokens`)."""
    located = session_log(agent_id, home, paseo_home=paseo_home)
    if not located:
        return {'telemetry_status': 'unknown', 'telemetry_reason': 'session_log_unavailable'}
    provider, path = located
    if provider in ('antigravity', 'antigravity-resilient'):
        return antigravity_telemetry.state(path)
    state_key = None
    try:
        st = path.stat()
        state_key = (provider, str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        state_key = None
    if state_key is not None and state_key in _SESSION_STATE_CACHE:
        return dict(_SESSION_STATE_CACHE[state_key])
    compactions, compacted, context = 0, 0, None
    try:
        with open(path, encoding='utf-8', errors='ignore') as handle:
            for line in handle:
                if provider == 'codex':
                    if '"type":"compacted"' in line:
                        compactions, compacted, context = compactions + 1, compacted + (context or 0), None
                    elif '"token_count"' in line and '"last_token_usage"' in line:
                        usage = ((json.loads(line).get('payload') or {}).get('info') or {}).get('last_token_usage') or {}
                        inp = usage.get('input_tokens')
                        if isinstance(inp, (int, float)) and not isinstance(inp, bool) and inp > 0:
                            context = int(inp)
                elif provider == 'claude':
                    if '"compact_boundary"' in line:
                        meta = json.loads(line).get('compactMetadata') or {}
                        before = meta.get('preTokens')
                        dropped = meta.get('cumulativeDroppedTokens')
                        post = meta.get('postTokens')
                        compactions += 1
                        compacted = max(compacted + (before or context or 0), dropped if isinstance(dropped, int) else 0)
                        context = post if isinstance(post, int) and post > 0 else None
                    elif '"assistant"' in line and '"usage"' in line:
                        usage = (json.loads(line).get('message') or {}).get('usage') or {}
                        cur = sum(usage.get(k) or 0 for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
                        if cur > 0:
                            context = cur
                elif '"type":"compaction"' in line:
                    before = json.loads(line).get('tokensBefore')
                    compactions, compacted, context = compactions + 1, compacted + (before or context or 0), None
                elif '"usage"' in line and '"assistant"' in line:
                    usage = (json.loads(line).get('message') or {}).get('usage') or {}
                    context = sum(usage.get(k) or 0 for k in ('input', 'cacheRead', 'cacheWrite')) or context
    except (OSError, ValueError):
        return {}
    result = {'compactions': compactions, 'compacted_tokens': compacted,
              'historical_context_tokens': compacted + (context or 0),
              **({'context_tokens': context} if context is not None else {})}
    if state_key is not None:
        _SESSION_STATE_CACHE[state_key] = dict(result)
    return result


def worker_historical_tokens(worker):
    """Total historical uncompressed context tokens (sum of pre-compaction contexts + current active context),
    never just the post-compaction compressed window."""
    if not isinstance(worker, dict):
        return 0
    compacted = worker.get('compacted_tokens') or 0
    current = worker.get('context_tokens') or 0
    hist = worker.get('historical_context_tokens') or 0
    return max(hist, compacted + current)


SHIPPED_ACCOUNTS = Path(__file__).resolve().parents[1] / 'references' / 'accounts.json'


def shipped_scoring(path=None):
    """`scoring` mapping of the public `accounts.json`: the file at ``path``, else that of the reference set this process
    holds (public_data.document), before the user's own overrides."""
    import public_data
    doc = json.loads(Path(path).read_text(encoding='utf-8-sig')) if path is not None else public_data.document(SHIPPED_ACCOUNTS)
    scoring = doc.get('scoring') if isinstance(doc, dict) else None
    if not isinstance(scoring, dict):
        raise KeyError(f'Missing scoring block in {source}')
    return scoring


def rotation_threshold(policy=None):
    """Configured historical-context rotation limit (`scoring.rotate_after_carried_tokens`)."""
    if policy is None:
        import account_fleet
        policy = account_fleet.load_accounts().get('scoring')
    elif isinstance(policy, dict) and 'scoring' in policy and 'rotate_after_carried_tokens' not in policy:
        policy = policy.get('scoring')
    if not isinstance(policy, dict) or policy.get('rotate_after_carried_tokens') is None:
        raise KeyError('Missing scoring.rotate_after_carried_tokens in accounts configuration')
    raw = policy['rotate_after_carried_tokens']
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        import public_data
        raise public_data.ReferenceDataError(f'scoring.rotate_after_carried_tokens must be a positive number, got {raw!r}')
    return int(raw)


def worker_worn(worker, policy):
    """True when the worker has reached `rotate_after_carried_tokens`
    measured by historical uncompressed context tokens (never compressed window size)."""
    limit = rotation_threshold(policy)
    if not isinstance(worker, dict):
        return False
    return worker_historical_tokens(worker) >= limit


def continuation_verdict(agent_id, dispatch_id=None):
    """Describe the continuation decision without using host window telemetry: rotate at the carried-context
    threshold, roll when a new turn to this worker's account or model would be refused now (`turn_refusal`), else
    same worker."""
    rule = 'A redo or correction of this worker\'s task goes back to it while the verdict says same worker.'
    try:
        state = session_state(agent_id)
        if not isinstance(state, dict):
            raise ValueError('session_state_unavailable')
        if state.get('telemetry_status') == 'unknown':
            raise ValueError(state.get('telemetry_reason') or 'session_state_unavailable')
        compacted, context = state.get('compacted_tokens'), state.get('context_tokens')
        if any(isinstance(n, bool) or not isinstance(n, (int, float)) or n < 0 for n in (compacted, context)):
            raise ValueError('carried_context_unavailable')
        carried, threshold = int(compacted + context), rotation_threshold()
        def size(n):
            return f'{n:,}'
        if carried >= threshold:
            verdict = f'Continuation: rotate — carried {size(carried)} ≥ {size(threshold)} rotate_after_carried_tokens; write a handoff brief and roll.'
        else:
            import turn_refusal
            try:
                refusal = turn_refusal.worker_refusal(agent_id)
            except Exception as exc:
                raise ValueError(f'turn_check_unavailable: {exc}') from exc
            if refusal:
                verdict = f'Continuation: roll — a new turn to this worker would be refused: {refusal}; do not send the follow-up to it, write the brief and roll.'
            else:
                verdict = f'Continuation: same worker (carried {size(carried)} of {size(threshold)} rotate_after_carried_tokens).'
    except Exception as exc:
        verdict = f'Continuation: unknown ({exc or "session_state_unavailable"}).'
    # Continue to report rotation or unknown telemetry as before; authentication is a separate fact.
    try:
        import turn_refusal
        auth = turn_refusal.worker_authentication(agent_id, dispatch_id)
    except Exception:
        auth = None
    if auth and auth not in verdict:
        verdict += '\nInference authentication: ' + auth + '.'
    return verdict + '\n' + rule


if __name__ == '__main__':
    agent_id = sys.argv[1] if len(sys.argv) > 1 else ''
    dispatch_id = sys.argv[2] if len(sys.argv) > 2 else None
    print(continuation_verdict(agent_id, dispatch_id))
