"""Daily router inspection. Read-only; spends no model tokens.

Reads every routing decision from the ledger, joins it with the
usage-float cache, Codex/Claude token logs and the dot2api task table, applies fixed rules, and writes a
Markdown report. Thresholds are the named constants below, not measured limits.

    python audit/router_audit.py [--days 7] [--detail-days 2] [--commentary FILE] [--no-write]
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import json
import math
import os
import re
import sqlite3
import sys
from pathlib import Path

# The audit runs from a checkout (it is not in the wheel); put the checkout root on the path so the package that owns
# the skill location, agentcompass/locations.py, imports the same way when run as `python audit/router_audit.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentcompass import locations

HOME = Path.home()
SKILL_SCRIPTS = locations.skill_root() / "agent-compass" / "scripts"
LEDGER = Path(os.environ.get("ROUTER_LEDGER", HOME / ".agent-compass" / "router-ledger.jsonl"))
DISPATCH_DB = Path(os.environ.get("ROUTER_DISPATCH_DB", HOME / ".agent-compass" / "dispatch.sqlite3"))
DOT_DB = HOME / ".dot2api" / "data" / "dot2api.sqlite3"
REPORT_DIR = Path(__file__).resolve().parent / "reports"
UTC = dt.timezone.utc

PLAN_SHARE = 0.99          # target share of worker dispatches chosen by `plan` rather than pinned by hand
PLAN_MIN_SAMPLES = 10      # dispatches needed before that share is judged
FIXED_SHARE = 0.80         # plan/record decisions whose route was fixed by instruction or by the specialist table
LOW_REMAINING_PCT = 20
HEAVY_SESSION_CALLS = 500  # calls in one local day for a session to count as heavy
HEAVY_SESSIONS_PER_DAY = 4
BLOAT_CONTEXT_TOKENS = 100_000
LONG_SESSION_CALLS = 1000
POLL_OUTPUT_PER_CALL = 300
PRO_BURST = 5              # Pro web dispatches inside PRO_WINDOW_HOURS
PRO_WINDOW_HOURS = 12
DECISION_STAGES = ("plan", "record")     # the stages whose row decides a route
LEDGER_STAGES = (*DECISION_STAGES, "split", "fallback", "override")
CAPACITY = Path(os.environ.get("ROUTER_CAPACITY", HOME / ".agent-compass" / "capacity.json"))
USAGE_STATS = Path(os.environ.get("ROUTER_USAGE_STATS", HOME / ".agent-compass" / "usage-stats.json"))
CAPACITY_STALE_HOURS = 2   # the tray service rewrites capacity.json every five minutes
UNROUTED_WINDOW_SECONDS = 15 * 60
ROUTER_RULE_SINCE = dt.datetime(2026, 10, 10, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))


def parse_ts(value):
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def local(ts: dt.datetime) -> dt.datetime:
    return ts.astimezone()


def load_usage_reading():
    if str(SKILL_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SKILL_SCRIPTS))
    import usage_reading
    return usage_reading


def load_decision_ledger():
    if str(SKILL_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SKILL_SCRIPTS))
    import decision_ledger
    return decision_ledger


def load_router_gate():
    setup_dir = Path(__file__).resolve().parent.parent / "setup"
    if str(setup_dir) not in sys.path:
        sys.path.insert(0, str(setup_dir))
    import router_gate_hook
    return router_gate_hook


def _is_builtin_tool_agent(agent_type: object, cwd: object = None, is_builtin: object = None) -> bool:
    """Single owner (`router_gate_hook.host_tool_agent`): skip Claude Code built-in tool agents unless overridden."""
    if is_builtin is False:
        return False
    name = _clean_token(agent_type)
    if not name:
        return False
    return load_router_gate().host_tool_agent("Agent", {"subagent_type": name}, cwd)


def load_audit_registry(path: Path | None = None) -> tuple[list[dict], set[str]]:
    """Read `(dispatches, roll_decision_ids)` read-only from `dispatch.sqlite3`; `([], set())` when absent or unreadable."""
    target = path or Path(os.environ.get("ROUTER_DISPATCH_DB") or DISPATCH_DB)
    if str(SKILL_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SKILL_SCRIPTS))
    import dispatch_registry
    try:
        return dispatch_registry.read_dispatches(target), dispatch_registry.roll_decision_ids(target)
    except (OSError, ValueError, sqlite3.Error):
        return [], set()


# ---------------------------------------------------------------- decisions

def usage_points(usage: dict) -> dict:
    points = {}
    for account, row in (usage.get("accounts") or {}).items():
        points[account] = {"fetched_at": row.get("fetched_at"), "status": row.get("status"),
                           "windows": [{"id": w.get("id"), "used_pct": w.get("used_pct"), "resets_at": w.get("resets_at")}
                                       for w in row.get("windows") or []]}
    return points


def from_ledger(path: Path, skipped: list[int] | None = None, *, meta: dict | None = None):
    rows = []
    dl = load_decision_ledger()
    snap = dl.read_two_segment_snapshot(path)
    snap_meta = {
        "present": snap["present"],
        "complete": snap["complete"],
        "retention_window": snap["retention_window"],
        "existing_roles": list(snap["existing_roles"]),
        "unreadable_segments": [
            {"role": s["role"], "error": s["error"]} for s in snap["unreadable_segments"]
        ],
        "incomplete_reason": snap["incomplete_reason"],
        "attempts": snap["attempts"],
        "skipped_old_shape": 0,
    }
    if isinstance(meta, dict):
        meta.update(snap_meta)
    if not snap["present"]:
        return rows
    if str(SKILL_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SKILL_SCRIPTS))
    import state_upgrade
    skipped_count = 0
    for seg in snap["segments"]:
        for line in dl.decode_segment_text(seg).splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or r.get("stage") not in LEDGER_STAGES:
                continue
            if state_upgrade.row_has_old_profile(r):
                skipped_count += 1
                continue
            at = parse_ts(r.get("at"))
            if at:
                rows.append({"at": at, "stage": r.get("stage"), "choice": r.get("choice"), "specialty": r.get("specialty"),
                             "decision_id": r.get("decision_id"), "trigger": r.get("trigger"),
                             "host_policy_violation": r.get("host_policy_violation"),
                             "source": r.get("source"), "constraint": r.get("constraint"), "bundle": r.get("bundle"), "reason": r.get("reason") or "",
                             "usage": r.get("usage") or {}, "alerts": r.get("alerts") or [], "origin": "ledger",
                             "duration_ms": r.get("duration_ms"),
                             "chain": r.get("chain"), "action": r.get("action"), "margin": r.get("margin"),
                             "hours": r.get("hours"), "agrees": r.get("agrees"), "router_choice": r.get("router_choice"),
                             "reason_category": r.get("reason_category"),
                             "objective": r.get("objective") or "", "task_count": r.get("task_count"),
                             "keep_whole": r.get("keep_whole")})
    snap_meta["skipped_old_shape"] = skipped_count
    if isinstance(meta, dict):
        meta["skipped_old_shape"] = skipped_count
    if isinstance(skipped, list):
        skipped.append(skipped_count if snap["complete"] else None)
    return rows


def classify(row: dict) -> str:
    """Why this decision landed where it did: planned, fixed by instruction, fixed by the specialist table, or open."""
    if row.get("source") == "deterministic_allocator":
        return "planned"
    if row.get("source") == "constraint_record":
        return f"fixed:{row.get('constraint')}"
    bundle = row.get("bundle") or {}
    model = str(bundle.get("model") or "")
    if bundle.get("provider") == "chatgpt-web" or row.get("specialty") == "pro":
        return "specialist:pro"
    if "astra" in model:
        return "specialist:astra"
    if row.get("constraint") or row.get("chain") or row.get("action") == "resume":
        return "fixed:instruction"
    return "open"


# ---------------------------------------------------------------- token logs

def scan_codex(files):
    sessions, per_day = {}, collections.defaultdict(collections.Counter)
    for path in files:
        name = os.path.basename(path)
        if name in sessions:
            continue
        model = effort = None
        calls = 0
        prev_total = None
        total = None
        first_ts = last_ts = None
        peak = 0
        calls_by_day = collections.Counter()
        meta = {}
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "token_count" not in line and "turn_context" not in line and '"session_meta"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                payload = obj.get("payload") or {}
                kind = obj.get("type")
                if kind == "session_meta":
                    meta = payload
                elif kind == "turn_context":
                    model = payload.get("model") or model
                    effort = payload.get("effort") or effort
                elif kind == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info") or {}
                    usage, step = info.get("total_token_usage"), info.get("last_token_usage")
                    ts = parse_ts(obj.get("timestamp"))
                    if not usage or not ts:
                        continue
                    first_ts = first_ts or ts
                    last_ts = ts
                    total = usage
                    if prev_total is None or usage["total_tokens"] >= prev_total:
                        day = local(ts).date().isoformat()
                        per_day[day][(model, effort)] += usage["total_tokens"] - (prev_total or 0)
                        prev_total = usage["total_tokens"]
                    if step:
                        calls += 1
                        calls_by_day[local(ts).date().isoformat()] += 1
                        peak = max(peak, step.get("input_tokens", 0))
        if total and calls:
            source = meta.get("source") if isinstance(meta.get("source"), dict) else {}
            sub_info = source.get("subagent") if "subagent" in source else None
            parent_sid = None
            if isinstance(sub_info, dict):
                ts_info = sub_info.get("thread_spawn") if isinstance(sub_info.get("thread_spawn"), dict) else {}
                parent_sid = (ts_info.get("parent_thread_id") or sub_info.get("parent_thread_id")
                              or sub_info.get("parent_id"))
            sessions[name] = {"name": name, "model": model, "effort": effort, "calls": calls, "total": total["total_tokens"],
                              "cached": total.get("cached_input_tokens", 0), "input": total.get("input_tokens", 0),
                              "output": total.get("output_tokens", 0), "reasoning": total.get("reasoning_output_tokens", 0),
                              "peak_ctx": peak, "first": first_ts, "last": last_ts, "calls_by_day": calls_by_day,
                              "cwd": meta.get("cwd") or "", "subagent": "subagent" in source,
                              **({"session_id": str(parent_sid)} if parent_sid else {})}
    return list(sessions.values()), per_day


def scan_claude(files, since_day: str):
    seen, rows = set(), collections.defaultdict(collections.Counter)
    for path in files:
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if '"usage"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                message = obj.get("message") or {}
                usage, ts = message.get("usage"), parse_ts(obj.get("timestamp"))
                key = message.get("id") or obj.get("uuid")
                if not usage or not ts or key in seen:
                    continue
                seen.add(key)
                day = local(ts).date().isoformat()
                if day < since_day:
                    continue
                bucket = rows[(day, message.get("model"))]
                bucket["calls"] += 1
                bucket["cache_read"] += usage.get("cache_read_input_tokens", 0)
                bucket["output"] += usage.get("output_tokens", 0)
    return rows


REMOTE_TRIGGER_LAUNCHES = ("create", "run")


def scan_remote_triggers(files, since_dt: dt.datetime) -> list[dict]:
    """Claude `RemoteTrigger` calls that create or run a claude.ai routine (each run is a cloud agent session).

    The spawn gate leaves them alone (a cloud routine draws no local window and the router cannot route it), so the
    audit only counts them. Reads tool names and the `action` argument, nothing else.
    """
    seen, found = set(), []
    for path in files:
        try:
            stream = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with stream:
            for line in stream:
                if '"RemoteTrigger"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                at = parse_ts(obj.get("timestamp"))
                content = (obj.get("message") or {}).get("content") if isinstance(obj.get("message"), dict) else None
                if not at or at < since_dt or not isinstance(content, list):
                    continue
                for block in content:
                    if not (isinstance(block, dict) and block.get("type") == "tool_use"
                            and block.get("name") == "RemoteTrigger" and block.get("id") not in seen):
                        continue
                    seen.add(block.get("id"))
                    action = (block.get("input") or {}).get("action")
                    if action in REMOTE_TRIGGER_LAUNCHES:
                        found.append({"at": at, "action": action})
    return found


def dot_summary():
    if not DOT_DB.is_file():
        return None
    connection = sqlite3.connect(f"file:{DOT_DB.as_posix()}?mode=ro", uri=True)
    try:
        tasks = connection.execute("SELECT idempotency_key, status, created FROM tasks").fetchall()
        audit = connection.execute("SELECT action, timestamp FROM audit ORDER BY seq").fetchall()
    finally:
        connection.close()
    real = [t for t in tasks if not str(t[0]).startswith("renew-")]
    return {"tasks": len(tasks), "non_renewal": len(real), "statuses": collections.Counter(t[1] for t in tasks),
            "first_created": min((t[2] for t in tasks), default=None), "audit_actions": collections.Counter(a[0] for a in audit)}


HANDOVER_LAUNCH_LAG_SECONDS = 60
PASEO_SPAWN_KINDS = ("paseo", "pi->paseo", None)


def scan_subagent_spawns(paseo_files, claude_subagent_files, codex_sessions, since_dt: dt.datetime, pi_files=()) -> list[dict]:
    """Collect child-agent spawn events across Paseo creations, Pi sessions, Claude subagents, and Codex subagents."""
    spawns = []
    cutoff = max(since_dt, ROUTER_RULE_SINCE)
    for path in paseo_files:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        snap = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {}
        agent = snap.get("agent") if isinstance(snap.get("agent"), dict) else data
        labels = agent.get("labels") if isinstance(agent.get("labels"), dict) else {}
        idem = str(snap.get("idempotencyKey") or data.get("idempotencyKey") or "")
        parent_id = data.get("parentAgentId") or agent.get("parentAgentId") or labels.get("router.parent_id")
        is_child = bool(parent_id or (idem and not idem.startswith("draft_msg_")))
        if not is_child:
            continue
        at = parse_ts(agent.get("createdAt") or agent.get("updatedAt") or data.get("createdAt"))
        if not at or at < cutoff:
            continue
        spawns.append({
            "at": at,
            "kind": "paseo",
            "label": f"paseo:{agent.get('provider') or '?'}/{agent.get('model') or '?'}",
            "cwd": agent.get("cwd") or "",
            **({"dispatch_id": str(labels["router.dispatch_id"])} if labels.get("router.dispatch_id") else {}),
            **({"session_id": str(parent_id)} if parent_id else {}),
        })
    for path in pi_files:
        pi_session_id = None
        try:
            with open(path, encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if '"session"' in line and pi_session_id is None:
                        try:
                            hdr = json.loads(line)
                            if hdr.get("type") == "session" and hdr.get("id"):
                                pi_session_id = str(hdr["id"])
                        except ValueError:
                            pass
                    if "create_agent" not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if obj.get("type") != "message":
                        continue
                    msg = obj.get("message") or {}
                    if msg.get("role") != "assistant":
                        continue
                    ts = parse_ts(obj.get("timestamp"))
                    if not ts or ts < cutoff:
                        continue
                    for part in msg.get("content") or []:
                        if not isinstance(part, dict) or part.get("type") != "toolCall":
                            continue
                        code = str((part.get("arguments") or {}).get("code") or "")
                        if "create_agent(" in code:
                            m_prov = re.search(r'provider\s*:\s*["\']([^"\']+)["\']', code)
                            m_mod = re.search(r'model\s*:\s*["\']([^"\']+)["\']', code)
                            m_disp = re.search(r'router\.dispatch_id["\']?\s*:\s*["\']([^"\']+)["\']', code)
                            spawns.append({
                                "at": ts,
                                "kind": "pi->paseo",
                                "label": f"pi->paseo:{m_prov.group(1) if m_prov else '?'}/{m_mod.group(1) if m_mod else '?'}",
                                "cwd": Path(path).parent.name,
                                **({"dispatch_id": m_disp.group(1)} if m_disp else {}),
                                **({"session_id": pi_session_id} if pi_session_id else {}),
                                **({"tool_use_id": str(part["id"])} if part.get("id") else {}),
                            })
        except OSError:
            continue
    for path in claude_subagent_files:
        first_ts, model, session_id, real_cwd, agent_type = None, None, None, None, None
        is_builtin, tool_use_id = None, None
        meta_path = Path(path).with_suffix(".meta.json")
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                meta = None
            if isinstance(meta, dict):
                agent_type = _clean_token(meta.get("agentType") or meta.get("subagent_type"))
                is_builtin = meta.get("isBuiltIn") if isinstance(meta.get("isBuiltIn"), bool) else None
                tool_use_id = _clean_token(meta.get("toolUseId"))
                model = _clean_token(meta.get("model"))
        try:
            with open(path, encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    ts = parse_ts(obj.get("timestamp"))
                    if ts and (first_ts is None or ts < first_ts):
                        first_ts = ts
                    if not session_id and isinstance(obj.get("sessionId"), str) and obj.get("sessionId"):
                        session_id = obj["sessionId"]
                    if not real_cwd and isinstance(obj.get("cwd"), str) and obj.get("cwd"):
                        real_cwd = obj["cwd"]
                    if not agent_type:
                        agent_type = _clean_token(obj.get("agentType") or obj.get("subagent_type") or obj.get("agent_type"))
                    msg = obj.get("message") or {}
                    if isinstance(msg, dict) and msg.get("model"):
                        model = msg.get("model")
                    if first_ts and model and session_id and real_cwd:
                        break
        except OSError:
            continue
        if first_ts and first_ts >= cutoff:
            if _is_builtin_tool_agent(agent_type, real_cwd or Path(path).parent, is_builtin):
                continue
            parent_dir = Path(path).parent.parent.name if Path(path).parent.name == "subagents" else ""
            spawns.append({
                "at": first_ts,
                "kind": "claude-subagent",
                "label": f"claude-subagent/{model or '?'}",
                "cwd": real_cwd or parent_dir,
                **({"session_id": session_id} if session_id else {}),
                **({"agent_type": agent_type} if agent_type else {}),
                **({"is_builtin": is_builtin} if isinstance(is_builtin, bool) else {}),
                **({"tool_use_id": tool_use_id} if tool_use_id else {}),
            })
    for s in codex_sessions:
        if s.get("subagent") and s.get("first") and s["first"] >= cutoff:
            spawns.append({
                "at": s["first"],
                "kind": "codex-subagent",
                "label": f"codex-subagent/{s.get('model') or '?'}/{s.get('effort') or '?'}",
                "cwd": s.get("cwd") or "",
                **({"session_id": str(s["session_id"])} if s.get("session_id") else {}),
            })
    return sorted(spawns, key=lambda x: x["at"])


def _clean_token(value: object) -> str | None:
    text = str(value or "").strip()
    return text if text and text != "?" else None


def _spawn_route_facts(spawn: dict) -> tuple[str | None, str | None, str | None]:
    """`(family_or_provider, model, effort)` recorded on a post-hoc spawn dict."""
    kind = spawn.get("kind")
    label = str(spawn.get("label") or "")
    if kind in PASEO_SPAWN_KINDS:
        after = label.partition(":")[2] if ":" in label else ""
        prov, _, mod = after.partition("/")
        return _clean_token(prov), _clean_token(mod), None
    if kind == "claude-subagent":
        _, _, mod = label.partition("/")
        return "claude", _clean_token(mod), None
    if kind == "codex-subagent":
        parts = label.split("/")
        mod = parts[1] if len(parts) > 1 else None
        eff = parts[2] if len(parts) > 2 else None
        return "codex", _clean_token(mod), _clean_token(eff)
    return _clean_token(kind), None, None


def _audit_model_key(model: str | None, accounts: dict | None) -> str | None:
    if not model:
        return None
    if isinstance(accounts, dict):
        try:
            import account_fleet
            return str(account_fleet.canonical(model, accounts)).lower()
        except Exception:
            pass
    return model.lower()


def _record_sessions(row: dict) -> set[str]:
    task = row.get("task") if isinstance(row.get("task"), dict) else {}
    sids = row.get("session_ids") if isinstance(row.get("session_ids"), list) else ()
    return {
        str(v) for v in (
            row.get("parent_id"), row.get("host_session_id"), task.get("host_session_id"), *sids,
        ) if isinstance(v, str) and v
    }


def _bundle_family(bundle: dict, accounts: dict | None) -> str | None:
    try:
        if str(SKILL_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SKILL_SCRIPTS))
        import provider_inventory
        return provider_inventory.bundle_family(bundle, accounts)
    except Exception:
        return _clean_token(bundle.get("provider") or bundle.get("account"))


def _native_route_matches(bundle: dict, sp_family: str | None, sp_model: str | None, sp_effort: str | None,
                          accounts: dict | None) -> bool:
    if not isinstance(bundle, dict):
        return False
    b_family = _bundle_family(bundle, accounts)
    if sp_family and b_family != sp_family:
        return False
    b_model = _clean_token(bundle.get("launch_model") or bundle.get("model"))
    if not sp_model or not b_model:
        return False
    if _audit_model_key(sp_model, accounts) != _audit_model_key(b_model, accounts):
        return False
    b_effort = _clean_token(bundle.get("effort"))
    if sp_effort and b_effort and sp_effort.lower() != b_effort.lower():
        return False
    return True


def find_unrouted_spawns(
    spawns: list[dict],
    rows: list[dict],
    window_seconds: int = UNROUTED_WINDOW_SECONDS,
    *,
    dispatches=(),
    roll_ids=(),
) -> list[dict]:
    """Post-hoc audit check: match recorded child-agent spawns against consumed dispatches (`claim_id`, `launched_at`,
    session, and bundle) and standalone `record` rows (route, session, and 15-minute window). Unlike the live PreToolUse
    gate, this reads completed log artifacts rather than live hook payloads."""
    dl = load_decision_ledger()
    carries_route, standalone_record_rows = dl.carries_route, dl.standalone_record_rows
    try:
        import account_fleet
        accounts = account_fleet.load_accounts(read_only=True)
    except Exception:
        accounts = None

    standalone = [r for r in standalone_record_rows(rows, roll_ids)
                  if not isinstance(r.get("host_policy_violation"), dict)]
    paseo_dispatches = [
        d for d in (dispatches or ())
        if isinstance(d, dict) and d.get("dispatch_mode", "paseo") == "paseo"
        and d.get("launched_at") and d.get("state") != "create_failed"
    ]
    claimed_handovers = [
        d for d in (dispatches or ())
        if isinstance(d, dict) and d.get("native_handover") is True
        and d.get("launched_at") and d.get("state") not in ("canceled", "create_failed")
    ]
    used_handovers: set[int] = set()
    used_paseo: set[int] = set()
    unrouted: list[dict] = []

    for sp in spawns:
        if (isinstance(sp, dict) and sp.get("kind") == "claude-subagent"
                and _is_builtin_tool_agent(sp.get("agent_type") or sp.get("subagent_type"),
                                           sp.get("cwd") or None, sp.get("is_builtin"))):
            continue
        t = parse_ts(sp.get("at")) if isinstance(sp, dict) else None
        if t is None:
            unrouted.append(sp)
            continue
        sp_family, sp_model, sp_effort = _spawn_route_facts(sp)
        sp_session = _clean_token(sp.get("session_id"))
        sp_tool_id = _clean_token(sp.get("tool_use_id"))
        sp_dispatch_id = _clean_token(sp.get("dispatch_id"))

        if sp.get("kind") in PASEO_SPAWN_KINDS:
            paseo_hit = next(
                (idx for idx, d in enumerate(paseo_dispatches)
                 if idx not in used_paseo
                 and (sp_dispatch_id == d.get("dispatch_id") if sp_dispatch_id else (
                     (ts := parse_ts(d.get("launched_at"))) is not None
                     and -60 <= (t - ts).total_seconds() <= window_seconds
                     and (not sp_family or _clean_token((d.get("bundle") or {}).get("provider")) in (None, sp_family))
                 ))),
                None,
            )
            if paseo_hit is not None:
                used_paseo.add(paseo_hit)
                continue
            if any(
                carries_route(r) and r.get("action") != "defer"
                and not isinstance(r.get("host_policy_violation"), dict)
                and (ts := parse_ts(r.get("at"))) is not None
                and -60 <= (t - ts).total_seconds() <= window_seconds
                and (not sp_family or _clean_token((r.get("bundle") or {}).get("provider")) == sp_family)
                for r in (rows or ())
            ):
                continue
            unrouted.append(sp)
            continue

        # Native spawn: 1) match a consumed one-use `native_handover` on `claim_id`, `launched_at` lag, session, and route.
        handover_hit = None
        for idx, d in enumerate(claimed_handovers):
            if idx in used_handovers:
                continue
            ts = parse_ts(d.get("launched_at"))
            if ts is None or not (-5 <= (t - ts).total_seconds() <= HANDOVER_LAUNCH_LAG_SECONDS):
                continue
            claim_id = _clean_token(d.get("claim_id"))
            if sp_tool_id and claim_id and claim_id.split(":")[0] != sp_tool_id:
                continue
            d_sessions = _record_sessions(d)
            if d_sessions and (not sp_session or sp_session not in d_sessions):
                continue
            if not _native_route_matches(d.get("bundle") or {}, sp_family, sp_model, sp_effort, accounts):
                continue
            handover_hit = idx
            break
        if handover_hit is not None:
            used_handovers.add(handover_hit)
            continue

        # Native spawn: 2) match a standalone `record` row of the same session and route within `window_seconds`.
        if any(
            (ts := parse_ts(r.get("at"))) is not None
            and -60 <= (t - ts).total_seconds() <= window_seconds
            and (not (r_sessions := _record_sessions(r)) or (bool(sp_session) and sp_session in r_sessions))
            and _native_route_matches(r.get("bundle") or {}, sp_family, sp_model, sp_effort, accounts)
            for r in standalone
        ):
            continue
        unrouted.append(sp)
    return unrouted


# ---------------------------------------------------------------- findings

def sliding_max(times, hours):
    best, left = 0, 0
    for right, moment in enumerate(times):
        while (moment - times[left]).total_seconds() > hours * 3600:
            left += 1
        best = max(best, right - left + 1)
    return best


def quota_series(rows, account="codex", window="usage"):
    """(time, used_pct) points of the latest stretch with no reset."""
    points = {}
    ids = (window, "seven_day") if account.startswith("codex") and window == "usage" else (window,)
    for row in rows:
        entry = (row.get("usage") or {}).get(account) or {}
        fetched = parse_ts(entry.get("fetched_at"))
        used = next((w["used_pct"] for w in entry.get("windows") or []
                     if w.get("id") in ids and isinstance(w.get("used_pct"), (int, float))), None)
        if used is not None and fetched:
            points[fetched] = used
    ordered = sorted(points.items())
    start = 0
    for i in range(1, len(ordered)):
        if ordered[i][1] < ordered[i - 1][1] - 10:   # usage fell: the window was reset
            start = i
    return ordered[start:]


def peak_used(rows):
    """Highest used_pct seen per (account, window) in the period, from structured usage only."""
    peaks = {}
    for row in rows:
        for account, entry in (row.get("usage") or {}).items():
            for w in entry.get("windows") or []:
                if isinstance(w.get("used_pct"), (int, float)):
                    wid = "usage" if account.startswith("codex") and w.get("id") == "seven_day" else w.get("id")
                    key = (account, wid)
                    peaks[key] = max(peaks.get(key, 0), w["used_pct"])
    return peaks


def load_capacity(path: Path = CAPACITY):
    """The tray capacity service's output, or None when it is missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_agent_days(path: Path = USAGE_STATS) -> dict:
    """{day: {account: {agents, peak_hour_concurrency}}} from the capacity service, or {} when absent."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    agents = data.get("agents") if isinstance(data, dict) else None
    return agents if isinstance(agents, dict) else {}


def capacity_findings(capacity, now: dt.datetime, agent_days: dict | None = None) -> list[tuple]:
    if capacity is None:
        return [("warn", "capacity", "托盘用量统计服务没有产出 capacity.json",
                 f"{CAPACITY} 不存在或无法解析;router 没有实时用量读数,其他工作的需求只能按直线进度估计。",
                 "确认托盘在运行,或手动运行 `python tray/capacity_stats.py --once`;失败日志在 ~/.agent-compass/capacity.log。")]
    out = []
    made = parse_ts(capacity.get("generated_at"))
    age = (now - made).total_seconds() / 3600 if made else None
    if age is None or age > CAPACITY_STALE_HOURS:
        out.append(("warn", "capacity", "用量统计已过期",
                    f"capacity.json 生成于 {capacity.get('generated_at')}(约 {'?' if age is None else f'{age:.0f}'} 小时前);服务应每 5 分钟刷新。",
                    "托盘可能没在运行或统计失败;router 忽略过期的用量读数,按直线进度估计需求,并在 assumptions 里提示。"))
    worked = capacity.get("worker_hours") or {}
    if worked:
        active = {a: v.get("count", 0) for a, v in (capacity.get("active_workers") or {}).items()}
        out.append(("info", "workhours", "各账户工时(日志统计,单位=活跃会话小时)",
                    "; ".join(f"{a} {v.get('24h', 0):.1f}h/24h、{v.get('7d', 0):.1f}h/7d" for a, v in sorted(worked.items()))
                    + (f"。当前在跑:{', '.join(f'{a} {n}' for a, n in sorted(active.items()))}。" if active else "。"),
                    "工时按相邻调用间隔(上限 10 分钟)累计;并行会话各自计时。"))
    recent = [(day, row["antigravity"]) for day, row in sorted((agent_days or {}).items()) if isinstance(row, dict) and "antigravity" in row][-3:]
    if recent:
        out.append(("info", "flash-agents", "Flash 代理数",
                    "近日:" + "; ".join(f"{day[5:]} {r['agents']} 个代理、峰值并发 {r['peak_hour_concurrency']}" for day, r in recent) + "。",
                    "代理小时来自 Antigravity CLI 对话库(每步时间戳,相邻间隔上限 10 分钟)。"))
    return out


def build_findings(ctx: dict) -> list[dict]:
    out = []

    def add(level, key, title, evidence, action):
        out.append({"level": level, "key": key, "title": title, "evidence": evidence, "action": action})

    rows, decisions = ctx["rows"], [r for r in ctx["rows"] if r["stage"] in DECISION_STAGES and r.get("choice") != "none"]
    kinds = collections.Counter(classify(r) for r in decisions)
    planned = [r for r in decisions if r.get("source") == "deterministic_allocator"]
    overrides = [r for r in decisions if r.get("source") == "constraint_record" and r.get("origin") == "ledger"]
    dispatches = len(planned) + len(overrides)
    if dispatches >= PLAN_MIN_SAMPLES and len(planned) / dispatches < PLAN_SHARE:
        off = [r for r in overrides if r.get("agrees") is False]
        add("warn", "override", f"router 选择只占 {len(planned) / dispatches:.0%},低于 {PLAN_SHARE:.0%} 目标",
            f"{len(planned)} 次 plan,{len(overrides)} 次人工钉死(其中 {len(off)} 次与 router 不一致)。"
            + ("不一致的原因分类:" + ", ".join(f"{k} {v}" for k, v in collections.Counter(
                r.get("reason_category") or "未分类" for r in off).most_common()) + "。" if off else "")
            + ("最近的不一致:" + "; ".join(f"{local(r['at']):%m-%d %H:%M} 钉死 {(r.get('bundle') or {}).get('bundle_id') or (r.get('bundle') or {}).get('model')}"
                                       f" vs router {r.get('router_choice')}" for r in off[-3:]) if off else ""),
            "逐条看 `override_cost`:router 排除的原因若站不住(类别分数/消耗/账户状态错了),改公开数据;若钉死合理,补进表而不是继续钉。")
    if planned:
        by_account = collections.defaultdict(float)
        for r in planned:
            by_account[(r.get("bundle") or {}).get("account") or "?"] += float(r.get("hours") or 0)
        waits = sum(1 for r in planned if r.get("action") == "defer")
        add("info", "balance", "plan 派发的预计工时按账户分布",
            "; ".join(f"{a} {h:.1f}h" for a, h in sorted(by_account.items(), key=lambda kv: -kv[1]))
            + f"。其中 {waits} 次没有启动,要等额度窗口重置后再 roll(action=defer)。",
            "对照各账户的额度窗口(plan 结果 `decision.system.quota_windows`):长期偏向某个本会短缺的账户,说明该窗口的容量或消耗估计需要核对(见 capacity 相关发现)。")
    fixed = sum(v for k, v in kinds.items() if k not in ("open", "planned"))
    if decisions and fixed / len(decisions) >= FIXED_SHARE:
        add("warn", "fixed", "绝大多数分配由指令/路由表钉死,不经 plan 权衡",
            f"{fixed}/{len(decisions)} 次决策的路由已固定({', '.join(f'{k} {v}' for k, v in kinds.most_common())});"
            f"由 plan 权衡的 {kinds.get('planned', 0)} 次,其余 open {kinds.get('open', 0)} 次。",
            "路由本该由 `plan` 综合类别适配/额度经济/连贯性来定;只有用户对本任务的明确指令才 `record --constraint user_override`。")
    now_usage = ctx["usage_now"]
    accounts = now_usage.get("accounts", {})
    for name, row in accounts.items():
        window = ctx["usage_reading"].tightest_window(row)
        reset_s = window.get("seconds_until_reset") if isinstance(window, dict) else None
        has_reset = isinstance(reset_s, (int, float)) and not isinstance(reset_s, bool) and math.isfinite(reset_s) and reset_s >= 0
        if window and window["remaining_pct_before_reset"] <= LOW_REMAINING_PCT and has_reset and reset_s > 48 * 3600:
            idle = [f"{a}({ctx['usage_reading'].tightest_window(r)['remaining_pct_before_reset']:.0f}% 余,近期峰值已用 "
                    f"{max([v for (acc, _), v in ctx['peaks'].items() if acc == a] or [0]):.0f}%)" for a, r in accounts.items()
                    if a != name and r.get("status") == "fresh" and ctx["usage_reading"].tightest_window(r)
                    and ctx["usage_reading"].tightest_window(r)["remaining_pct_before_reset"] >= 80]
            add("crit", f"cliff-{name}", f"{name} 额度见底且重置还很远",
                f"{name}/{window['id']} 仅剩 {window['remaining_pct_before_reset']:.0f}%,{reset_s / 86400:.1f} 天后重置。"
                + (f" 同期几乎闲置:{', '.join(idle)}。" if idle else ""),
                "余量取决于刚重置的时点 —— 峰值说明同样的负载也会烧光它们;换账户不创造容量,要降强度(并行度/档位/上下文)。被钉死的路由不会自己让位,需用户决定。")
    for name, row in accounts.items():
        if row.get("flag_conflict"):
            add("warn", f"stale-{name}", f"{name} 的用量观测已过期却标 stale=false",
                f"最后观测 {row['fetched_at']}(约 {row['observation_age_seconds'] / 86400:.0f} 天前)。",
                "路由按 fetched_at 判断因而没被误导,但该账户容量实际未知;确认它是否仍是可用订阅。")
    series = quota_series(rows + [ctx["now_row"]])
    if len(series) >= 2:
        (t0, u0), (t1, u1) = series[0], series[-1]
        hours = (t1 - t0).total_seconds() / 3600
        if hours >= 1 and u1 > u0:
            add("info", "burn", "codex 当前额度窗口的燃烧速度",
                f"{local(t0):%m-%d %H:%M} 已用 {u0:.0f}% → {local(t1):%m-%d %H:%M} 已用 {u1:.0f}%,{hours:.1f}h 内 {(u1 - u0) / hours:.1f}%/h"
                f"({len(series)} 个观测点)。",
                "判决里每次都写“其他账户需求未知”—— 路由没有累计视角;账本 + `exhaustion_before_reset` 告警补这一块。")
    heavy = {d: c for d, c in ctx["heavy_by_day"].items() if c >= HEAVY_SESSIONS_PER_DAY}
    if heavy:
        days = ", ".join(f"{d} ×{c}" for d, c in sorted(heavy.items()))
        worst = max(heavy, key=heavy.get)
        add("warn", "concurrent", "多个重型 Codex 会话同日并行消耗同一额度池",
            f"每日各 ≥{HEAVY_SESSION_CALLS} 次调用的会话数:{days}。峰值日 {worst}:{ctx['heavy_detail'][worst]}。",
            "单次路由判断看不到彼此;并行度与档位(xhigh/max)需要由调用方控制,路由只能靠烧速告警提示。")
    long_runs = [x for x in ctx["sessions"] if x["calls"] >= LONG_SESSION_CALLS]
    bloated = sorted((x for x in long_runs if x["input"] / x["calls"] >= BLOAT_CONTEXT_TOKENS), key=lambda x: -x["total"])
    if bloated:
        top = "; ".join(f"{x['name'][8:30]} {x['model']}/{x['effort']} {x['calls']}次×{x['input'] / x['calls'] / 1000:.0f}k"
                        for x in bloated[:4])
        add("warn", "bloat", f"{len(bloated)} 个长期保留会话每次调用重读 ≥{BLOAT_CONTEXT_TOKENS // 1000}k 上下文",
            f"{top}。缓存命中均 ≥94%(便宜但不免费),峰值上下文 ~{max(x['peak_ctx'] for x in bloated) / 1000:.0f}k,接近窗口上限。",
            "“复用持有者省交接成本”的判断没有计入这一项;达到阈值应轮换(新包交接)而不是继续保留。")
    for x in long_runs:
        if 0 < x["output"] / x["calls"] < POLL_OUTPUT_PER_CALL:
            add("warn", f"poll-{x['name'][8:24]}", "疑似轮询型工作占用模型会话",
                f"{x['name'][8:30]} {x['model']}/{x['effort']}:{x['calls']} 次调用平均仅输出 {x['output'] / x['calls']:.0f} tokens,"
                f"上下文 ~{x['input'] / x['calls'] / 1000:.0f}k/次(合计 {x['total'] / 1e6:.0f}M tokens)。",
                "监看类循环应由脚本/定时器承担,模型只在需要判读时短上下文介入。")
    pro_times = sorted(r["at"] for r in decisions if classify(r) == "specialist:pro")
    if sliding_max(pro_times, PRO_WINDOW_HOURS) >= PRO_BURST:
        add("info", "pro", f"Pro 顾问节奏:{PRO_WINDOW_HOURS}h 内最多 {sliding_max(pro_times, PRO_WINDOW_HOURS)} 次",
            f"窗口内累计 {len(pro_times)} 次 Pro 派发。Pro 网页用量不进入用量快照,路由无法衡量其成本。",
            "账本现记录每次 Pro 派发并在 ≥5 次/12h 时给 `advisor_cadence` 提示;采纳率仍需人工评估。")
    dot = ctx["dot"]
    if dot is not None and dot["non_renewal"] <= 1:
        add("info", "dot", "Dot 路由尚无真实派发",
            f"dot2api 任务表共 {dot['tasks']} 条,非续期 {dot['non_renewal']} 条(均为接通测试);服务与隧道持续运行,每日需续订阅。",
            "闭环判据很窄属预期;用 `record --constraint dot_closed_loop` 记录后才能统计真实使用。")
    flash = sum(1 for r in rows if str((r.get("bundle") or {}).get("model") or "").startswith("gemini"))
    if flash == 0:
        add("info", "flash", "Gemini Flash 的简单任务分流尚无派发记录",
            "规则于 2026-10-09 生效:Flash 不是首选编码者,只因额度很大承接 `routine` 的编码+工具调用任务,`hard` 及以上不进入;账本/会话中暂无 gemini 派发;Paseo 无 antigravity 代理。", "样本不足,明日复查。")
    if "capacity" in ctx:
        for finding in capacity_findings(ctx["capacity"], ctx["now"], ctx.get("agent_days")):
            add(*finding)
    unrouted = find_unrouted_spawns(
        ctx.get("spawns") or [], rows,
        dispatches=ctx.get("dispatches") or (), roll_ids=ctx.get("roll_ids") or (),
    )
    if unrouted:
        samples = "; ".join(f"{local(u['at']):%m-%d %H:%M} {u['label']}" for u in unrouted[-5:])
        add("warn", "unrouted", f"检测到 {len(unrouted)} 次未过 router 的子 agent 启动",
            f"无已消费的 roll 派发记录或启动前 15 分钟内的有效独立授权记录。最近样本:{samples}。",
            "检查对应宿主是否已挂载 PreToolUse router_gate_hook.py 与全局 AGENTS.md/CLAUDE.md/GEMINI.md。")
    remote = ctx.get("remote_triggers") or []
    if remote:
        counts = collections.Counter(r["action"] for r in remote)
        add("info", "remote_trigger", f"RemoteTrigger 启动云端 routine {len(remote)} 次(不经派工门禁)",
            ", ".join(f"{action} {counts[action]}" for action in REMOTE_TRIGGER_LAUNCHES if counts[action])
            + f";最近一次 {local(max(r['at'] for r in remote)):%m-%d %H:%M}。",
            "云端 routine 不占本机额度窗口、router 也无法选路,按用户决定不纳入门禁;仅在此计数,数量异常时与用户核对。")
    ledger_meta = ctx.get("ledger_meta") or {}
    if ledger_meta.get("present") and ledger_meta.get("complete") is False:
        parts = ", ".join(f"{s['role']} ({s['error']})" for s in ledger_meta.get("unreadable_segments") or ())
        reason = ledger_meta.get("incomplete_reason") or "incomplete"
        detail = f"{reason}: {parts}" if parts else reason
        add("warn", "ledger-incomplete", "账本双分片快照不完整",
            f"读取 router-ledger.1.jsonl 与 router-ledger.jsonl 时出现 {detail}；仅覆盖保留的 2 个分片，更早轮转已覆盖。",
            "排查分片权限或等待写入轮转完成后重新巡检；不完整快照不代表零遗漏。")
    if not ctx["ledger_rows"]:
        add("info", "ledger", "账本里没有记录", "统计期内账本没有任何决策行,分配汇总为空。", "之后每次路由自动写账本。")
    order = {"crit": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda f: order[f["level"]])


# ---------------------------------------------------------------- report

def fmt_pct(value):
    return "—" if value is None else f"{value:.0f}%"


def render(ctx: dict, days: int, detail_days: int, commentary: str) -> str:
    rows, usage_reading = ctx["rows"], ctx["usage_reading"]
    now = ctx["now"]
    lines = [f"# Router 每日巡检 — {local(now):%Y-%m-%d %H:%M}(本地时间)", ""]
    if commentary:
        lines += [commentary.strip(), ""]
    lines += ["## 1. 发现(规则判定)", ""]
    labels = {"crit": "严重", "warn": "注意", "info": "信息"}
    for f in ctx["findings"]:
        lines += [f"- **[{labels[f['level']]}] {f['title']}** — {f['evidence']}  ", f"  → {f['action']}"]
    lines += ["", "## 2. 分配汇总(按本地日)", "",
              "| 日期 | 拆分 | 决策 | plan | 钉死 | Pro 顾问 | open |", "|---|---|---|---|---|---|---|"]
    by_day = collections.defaultdict(list)
    for r in rows:
        by_day[local(r["at"]).date().isoformat()].append(r)
    for day in sorted(by_day):
        items = by_day[day]
        sel = [r for r in items if r["stage"] in DECISION_STAGES and r.get("choice") != "none"]
        kinds = collections.Counter(classify(r) for r in sel)
        lines.append(f"| {day} | {sum(1 for r in items if r['stage'] == 'split')} | {len(sel)} | {kinds.get('planned', 0)} | "
                     f"{sum(v for k, v in kinds.items() if k.startswith('fixed'))} | {kinds.get('specialist:pro', 0)} | "
                     f"{kinds.get('open', 0)} |")
    cutoff = now - dt.timedelta(days=detail_days)
    splits = [r for r in rows if r["at"] >= cutoff and (r["stage"] == "split" or r.get("keep_whole"))]
    if splits:
        # Kept-whole reasons are where the parent disagreed with the classifier's split: read them to recalibrate.
        lines += ["", f"### 拆分与整派(最近 {detail_days} 天)", "", "| 时间 | 结果 | 任务数 | 任务 / 整派理由 |", "|---|---|---|---|"]
        for r in sorted(splits, key=lambda r: r["at"]):
            text = r["keep_whole"] if r.get("keep_whole") else r["objective"]
            lines.append(f"| {local(r['at']):%m-%d %H:%M} | {'整派' if r.get('keep_whole') else '拆分'} | "
                         f"{r.get('task_count') or '-'} | {' '.join(str(text).split())[:120].replace('|', '/')} |")
    lines += ["", f"## 3. 逐次分配(最近 {detail_days} 天)", "",
              "| 时间 | 阶段 | 分配 | 分类 | 账户用量(调用时) | 理由 |", "|---|---|---|---|---|---|"]
    for r in rows:
        if r["at"] < cutoff or r["stage"] not in DECISION_STAGES:
            continue
        bundle = r.get("bundle") or {}
        label = f"{bundle.get('account') or '-'}/{bundle.get('model') or '-'}/{bundle.get('effort') or '-'}"
        entry = (r.get("usage") or {}).get(bundle.get("account")) or {}
        windows = [w for w in entry.get("windows") or [] if isinstance(w.get("used_pct"), (int, float))]
        used = "; ".join(f"{w['id']} 余{100 - w['used_pct']:.0f}%" for w in windows[:2]) or "—"
        reason = (r.get("reason") or "").replace("|", "/").replace("\n", " ")[:70]
        lines.append(f"| {local(r['at']):%m-%d %H:%M} | {r['stage']} | {label} | {classify(r)} | {used} | {reason} |")
    lines += ["", "## 4. 当前用量快照", "", "| 账户 | 状态 | 最紧窗口 | 余量 | 重置 | 观测时间 |", "|---|---|---|---|---|---|"]
    for name, row in sorted(ctx["usage_now"].get("accounts", {}).items()):
        window = usage_reading.tightest_window(row)
        flag = " ⚠标志冲突" if row.get("flag_conflict") else ""
        reset_s = window.get("seconds_until_reset") if isinstance(window, dict) else None
        reset_days = (f"{reset_s / 86400:.1f}d"
                      if isinstance(reset_s, (int, float)) and not isinstance(reset_s, bool) and math.isfinite(reset_s) and reset_s >= 0
                      else "—")
        lines.append(f"| {name} | {row.get('status')}{flag} | {(window or {}).get('id', '—')} | "
                     f"{fmt_pct((window or {}).get('remaining_pct_before_reset'))} | "
                     f"{reset_days} | {(row.get('fetched_at') or '—')[:16]} |")
    series = quota_series(rows + [ctx["now_row"]])
    if series:
        lines += ["", "### codex 额度曲线(同一重置窗口内)", "",
                  "| 观测时间 | 已用 |", "|---|---|"]
        step = max(1, len(series) // 16)
        picked = series[::step] + ([series[-1]] if (len(series) - 1) % step else [])
        for t, used in picked:
            lines.append(f"| {local(t):%m-%d %H:%M} | {used:.0f}% |")
    lines += ["", f"## 5. Codex 实际消耗(rollout 日志,近 {days} 天,token 含缓存读取)", "",
              "| 日期 | 合计(M) | 构成(M) |", "|---|---|---|"]
    for day in sorted(ctx["codex_days"]):
        parts = ctx["codex_days"][day]
        lines.append(f"| {day} | {sum(parts.values()) / 1e6:.0f} | " + ", ".join(
            f"{m}/{e} {v / 1e6:.0f}" for (m, e), v in parts.most_common(4)) + " |")
    lines += ["", "| 会话 | 模型/档位 | 调用数 | 均上下文(k) | 缓存% | 输出(M) | 合计(M) | 起止 | 类型 |", "|---|---|---|---|---|---|---|---|---|"]
    for s in sorted(ctx["sessions"], key=lambda s: -s["total"])[:10]:
        lines.append(f"| {s['name'][8:30]} | {s['model']}/{s['effort']} | {s['calls']} | {s['input'] / s['calls'] / 1000:.0f} | "
                     f"{100 * s['cached'] / max(s['input'], 1):.0f} | {s['output'] / 1e6:.2f} | {s['total'] / 1e6:.0f} | "
                     f"{local(s['first']):%m-%d %H:%M}→{local(s['last']):%m-%d %H:%M} | {'子代理' if s['subagent'] else '主会话'} |")
    lines += ["", f"## 6. Claude 实际消耗(近 {days} 天)", "", "| 日期 | 模型 | 调用 | 输出(k) | 缓存读(M) |", "|---|---|---|---|---|"]
    for (day, model), v in sorted(ctx["claude_days"].items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        if v["calls"] >= 10:
            lines.append(f"| {day} | {model} | {v['calls']} | {v['output'] / 1e3:.0f} | {v['cache_read'] / 1e6:.0f} |")
    dot = ctx["dot"]
    lines += ["", "## 7. Dot / 数据来源与局限", ""]
    if dot:
        lines.append(f"- dot2api:任务 {dot['tasks']} 条(非续期 {dot['non_renewal']}),状态 {dict(dot['statuses'])},审计动作 {dict(dot['audit_actions'])}。")
    skipped_val = ctx.get("ledger_skipped")
    skipped_note = f"(已跳过旧格式 {skipped_val} 条)" if isinstance(skipped_val, int) and skipped_val > 0 else ""
    ledger_meta = ctx.get("ledger_meta") or {}
    if ledger_meta.get("present") and ledger_meta.get("complete") is False:
        parts = ", ".join(f"{s['role']} ({s['error']})" for s in ledger_meta.get("unreadable_segments") or ())
        reason = ledger_meta.get("incomplete_reason") or "incomplete"
        incomplete_note = f"(快照不完整: {reason}" + (f", 不可读分片: {parts}" if parts else "") + ")"
    else:
        incomplete_note = ""
    lines += [f"- 决策来源:账本 {len(ctx['ledger_rows'])} 条{skipped_note}{incomplete_note}(仅覆盖保留的 2 个分片 router-ledger.1.jsonl + router-ledger.jsonl,更早轮转已覆盖),统计期内 {len(rows)} 条。",
              "- token 数含缓存读取,不等于额度消耗;额度只能看用量快照的百分比。Pro 网页用量与 Dot 的 ChatGPT 轮次不在任何快照里。",
              "- 本报告判定“规则是否触发”,不判定研究成果好坏;价值是否合理需结合上面的证据由人判断。", ""]
    return "\n".join(lines)


def log_roots() -> dict[str, list[str]]:
    """Session-log roots of every discovered Claude/Codex account, plus capacity-sources.json entries."""
    codex_home = Path(os.environ.get("CODEX_HOME") or HOME / ".codex").expanduser()
    claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").expanduser()
    roots = {"codex": [codex_home / "sessions", codex_home / "archived_sessions"], "claude": [claude_home / "projects"]}
    try:
        if str(SKILL_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SKILL_SCRIPTS))
        import provider_inventory
        accounts = provider_inventory.discover().get("accounts") or {}
    except Exception:
        accounts = {}
    for row in accounts.values():
        home = Path(row["home"]) if isinstance(row, dict) and row.get("home") else None
        if home and row.get("family") == "codex":
            roots["codex"] += [home / "sessions", home / "archived_sessions"]
        elif home and row.get("family") == "claude":
            roots["claude"].append(home / "projects")
    state = Path(os.environ.get("ROUTER_STATE_DIR") or HOME / ".agent-compass")
    try:
        extra = json.loads((state / "capacity-sources.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        extra = {}
    for spec in (extra.values() if isinstance(extra, dict) else ()):
        if isinstance(spec, dict) and spec.get("kind") in roots and isinstance(spec.get("roots"), list):
            roots[spec["kind"]] += [Path(r) for r in spec["roots"]]
    # A session file is read once even when two accounts resolve to the same home.
    return {kind: list(dict.fromkeys(str(Path(r).resolve()) for r in paths)) for kind, paths in roots.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--detail-days", type=int, default=2)
    parser.add_argument("--commentary", type=Path)
    parser.add_argument("--out", type=Path, default=REPORT_DIR)
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args()
    usage_reading = load_usage_reading()
    now = dt.datetime.now(UTC)
    since_dt = now - dt.timedelta(days=args.days)
    since = since_dt.timestamp()
    pick = lambda pattern: [f for f in glob.glob(str(HOME / pattern), recursive=True) if os.path.getmtime(f) >= since]
    under = lambda roots, pattern: list(dict.fromkeys(
        f for root in roots for f in glob.glob(str(Path(root) / pattern), recursive=True) if os.path.getmtime(f) >= since))
    homes = log_roots()
    codex_files = under(homes["codex"], "**/*.jsonl")
    claude_subagent_files = under(homes["claude"], "*/*/subagents/*.jsonl")
    claude_files = under(homes["claude"], "*/*.jsonl") + claude_subagent_files
    pi_files = pick(".pi/agent/sessions/**/*.jsonl")
    paseo_files = pick(".paseo/creations/*.json")
    skipped_ledger: list[int] = []
    ledger_meta: dict = {}
    ledger_rows = from_ledger(LEDGER, skipped=skipped_ledger, meta=ledger_meta)
    rows = sorted((r for r in ledger_rows if r["at"] >= since_dt), key=lambda r: r["at"])
    sessions, codex_days = scan_codex(codex_files)
    spawns = scan_subagent_spawns(paseo_files, claude_subagent_files, sessions, since_dt, pi_files=pi_files)
    since_day = local(since_dt).date().isoformat()
    heavy_by_day, heavy_detail = collections.Counter(), collections.defaultdict(list)
    for s in sessions:
        for day, n in s["calls_by_day"].items():
            if n >= HEAVY_SESSION_CALLS:
                heavy_by_day[day] += 1
                heavy_detail[day].append(f"{s['model']}/{s['effort']}×{n}")
    usage_now = usage_reading.usage_snapshot()
    now_row = {"usage": usage_points(usage_now)}
    dispatches, roll_ids = load_audit_registry()
    ctx = {"now": now, "rows": rows, "ledger_rows": ledger_rows,
           "ledger_skipped": skipped_ledger[0] if skipped_ledger else 0,
           "ledger_meta": ledger_meta,
           "dispatches": dispatches, "roll_ids": roll_ids,
           "usage_reading": usage_reading,
           "usage_now": usage_now, "now_row": now_row, "sessions": sessions, "spawns": spawns,
           "codex_days": {d: v for d, v in codex_days.items() if d >= since_day}, "claude_days": scan_claude(claude_files, since_day),
           "peaks": peak_used(rows), "heavy_by_day": heavy_by_day, "heavy_detail": {d: ", ".join(v[:6]) for d, v in heavy_detail.items()}, "dot": dot_summary(),
           "capacity": load_capacity(), "agent_days": load_agent_days(),
           "remote_triggers": scan_remote_triggers(claude_files, since_dt)}
    ctx["findings"] = build_findings(ctx)
    commentary = args.commentary.read_text(encoding="utf-8") if args.commentary else ""
    report = render(ctx, args.days, args.detail_days, commentary)
    if not args.no_write:
        args.out.mkdir(parents=True, exist_ok=True)
        path = args.out / f"{local(now):%Y-%m-%d}.md"
        path.write_text(report, encoding="utf-8")
        print(f"report: {path}")
    print(report if args.no_write else "\n".join(l for l in report.splitlines() if l.startswith("- **")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
