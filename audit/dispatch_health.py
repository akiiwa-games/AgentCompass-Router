"""Dual-dimension local dispatch health patrol. Read-only; spends no model tokens.

Inspects local AgentCompass telemetry in `--state-dir` (default `~/.agent-compass`) across two dimensions:
1. Design-intent fidelity: plan share vs manual overrides, split / keep-whole cadence, continuation vs rotation,
   calibration hours ratios (via `audit/calibration_report.py`), and unrouted subagent spawns (via `audit/router_audit.py`).
2. Bugs, faults & reliability: dispatch failures separated into non-Paseo `parent_agent_not_found` fallback pairs vs
   genuine failures, stuck open dispatches, ledger latency (`duration_ms` vs `scorer_ms`), `dispatch.sqlite3` size,
   `usage-collect.log` collection gaps, `usage-cache.json` stale / failing accounts, and recent tray error tracebacks.

    python -X utf8 audit/dispatch_health.py [--days 7] [--state-dir DIR] [--out DIR] [--skip-spawns] [--no-write]

Read-only over `--state-dir`: writes only `report.md` and `report.json` under `--out` (unless `--no-write`).
Outputs hold counts, latencies, normalized error classes and ratios — never task text, prompts, or credentials.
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

AUDIT_DIR = Path(__file__).resolve().parent
REPO_ROOT = AUDIT_DIR.parent
for _p in (str(REPO_ROOT), str(AUDIT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import calibration_report
import router_audit

UTC = dt.timezone.utc
DEFAULT_DAYS = 7
DEFAULT_GAP_MINUTES = 20
STUCK_OPEN_HOURS = 2.0
SLOW_P90_MS = 30_000
LARGE_DB_MB = 15.0
PLAN_SHARE_TARGET = router_audit.PLAN_SHARE
PLAN_MIN_SAMPLES = router_audit.PLAN_MIN_SAMPLES
HOURS_LOW_RATIO = 0.5
HOURS_HIGH_RATIO = 2.0
OPEN_STATES = calibration_report.OPEN_STATES
TRAY_LOG_NAMES = ("tray-errors.log", "tray-bootstrap-error.log", "router-window.log")
_TS_BLOCK_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})[^\]]*\]")
_CODE_FULL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,79}$")
_CODE_PREFIX_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_.-]*(?:[:_][A-Za-z0-9_.:-]+)+)\b")
_EXCEPTION_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit|Interrupt))\b"
    r"(?::.*?(?:\[(WinError \d+|Errno \d+)\]))?"
)


def parse_ts(value) -> dt.datetime | None:
    return calibration_report.parse_ts(value)


def code_token(value: object, default: str = "unclassified") -> str:
    """Return a structured error/status code token only, never arbitrary free-form text."""
    text = str(value or "").strip()
    if not text:
        return default
    if _CODE_FULL_RE.match(text):
        return text.rstrip(":.-") or default
    m = _CODE_PREFIX_RE.match(text)
    if m:
        return m.group(1).rstrip(":.-")[:80] or default
    return default


def exception_signature(line: str) -> str:
    """Extract only the Python exception class (plus numeric WinError/Errno if present)."""
    m = _EXCEPTION_RE.match(line.strip())
    if not m:
        return "unclassified_traceback"
    exc_name, code = m.group(1), m.group(2)
    return f"{exc_name}[{code}]" if code else exc_name


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * pct)))
    return round(float(ordered[index]), 1)


def _last_event_reason(row: dict) -> str:
    events = row.get("events") or []
    last = events[-1] if events and isinstance(events[-1], dict) else {}
    raw = last.get("reason") or row.get("failure_code")
    return code_token(raw, default="unclassified_failure")


def _relaunch_completed(row: dict, states: dict) -> bool:
    """The router relaunched this failed dispatch and the relaunch completed: the work was done, by another route."""
    handled = (row.get("fallback") or {}).get("handled") or {}
    return any(isinstance(entry, dict) and entry.get("action") == "relaunched"
               and states.get(entry.get("dispatch_id")) == "completed" for entry in handled.values())


def analyze_dispatches(db_path: Path, since: dt.datetime, now: dt.datetime) -> dict:
    if not db_path.is_file():
        return {"present": False, "db_size_mb": 0.0, "total_in_window": 0}
    size_mb = round(db_path.stat().st_size / (1024 * 1024), 2)
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return {"present": True, "db_size_mb": size_mb, "total_in_window": 0, "error": type(exc).__name__}
    try:
        raw_rows = [r[0] for r in conn.execute("SELECT data FROM dispatches")]
    except sqlite3.Error as exc:
        return {"present": True, "db_size_mb": size_mb, "total_in_window": 0, "error": type(exc).__name__}
    finally:
        conn.close()

    rows: list[tuple[dt.datetime, dict]] = []
    skipped = 0
    for raw in raw_rows:
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not isinstance(obj, dict):
            skipped += 1
            continue
        ts = parse_ts(obj.get("created_at") or obj.get("launched_at") or obj.get("updated_at"))
        if ts and ts >= since:
            rows.append((ts, obj))

    by_state = collections.Counter(r.get("state") or "unknown" for _, r in rows)
    by_mode = collections.Counter(r.get("dispatch_mode") or "paseo" for _, r in rows)
    parent_not_found_decs: set[str] = set()
    real_failures: collections.Counter[str] = collections.Counter()
    failing_parents: collections.Counter[str] = collections.Counter()
    # A failure the router relaunched to a completed dispatch cost a retry, not the work: counted, never an alert.
    states = {r.get("dispatch_id"): r.get("state") for _, r in rows}
    recovered = 0
    blocked_needs_input = 0
    failed_last_day = 0
    fallback_failures = 0
    stuck_open = 0

    # A pre-check refused for an unknown parent is fall-back noise only when a CLI worker took the brief over: the
    # registry cancels that row (`fallback_to_cli:`, since v0.7.12), and an earlier version left it `failed` beside a
    # `cli` row of the same decision. A refusal no CLI row follows launched nothing: a real failure.
    cli_decisions = {calibration_report._base_decision_id(r.get("decision_id"))
                     for _, r in rows if r.get("dispatch_mode") == "cli"}
    # The registry closes a row whose lease lapsed when the next roll sweeps it (`dispatch_registry.expire`). A row
    # no roll has followed since its lease lapsed is waiting for that sweep, not stuck.
    newest_roll = max((ts for ts, _ in rows), default=None)
    for ts, r in rows:
        state = r.get("state")
        reason = _last_event_reason(r)
        base_id = calibration_report._base_decision_id(r.get("decision_id"))
        if state == "canceled" and reason.startswith("fallback_to_cli:"):
            fallback_failures += 1
            parent_not_found_decs.add(base_id)
        elif state in ("failed", "create_failed"):
            if "parent_agent_not_found" in reason and base_id in cli_decisions:
                fallback_failures += 1
                parent_not_found_decs.add(base_id)
            elif _relaunch_completed(r, states):
                recovered += 1
            elif reason.endswith("_blocked_needs_input"):
                # A remote worker that declared BLOCKED / needs_input (`dot_blocked_needs_input`,
                # `gemini_task_blocked_needs_input`) asked for input as told: an expected outcome, not a failure.
                blocked_needs_input += 1
            else:
                real_failures[reason] += 1
                failing_parents[str(r.get("parent_id") or "none")[:8]] += 1
                failed_last_day += ts >= now - dt.timedelta(days=1)
        elif state in OPEN_STATES:
            age_h = (now - ts).total_seconds() / 3600
            lease = parse_ts(r.get("lease_until"))
            if age_h >= STUCK_OPEN_HOURS and not (lease and newest_roll and newest_roll <= lease):
                stuck_open += 1

    expired_breakdown = collections.Counter()
    cli_fallback_expired = native_handover_expired = abnormal_expired = 0
    for _, r in rows:
        if r.get("state") == "expired":
            mode = r.get("dispatch_mode") or "paseo"
            base_id = calibration_report._base_decision_id(r.get("decision_id"))
            if r.get("native_handover") is True:
                native_handover_expired += 1
            elif mode == "cli" and base_id in parent_not_found_decs:
                cli_fallback_expired += 1
            else:
                abnormal_expired += 1
            expired_breakdown[mode] += 1

    return {
        "present": True,
        "db_size_mb": size_mb,
        "total_rows": len(raw_rows),
        "total_in_window": len(rows),
        "skipped_rows": skipped,
        "by_state": dict(by_state),
        "by_mode": dict(by_mode),
        "parent_agent_not_found_failed": fallback_failures,
        "cli_fallback_expired": cli_fallback_expired,
        "native_handover_expired": native_handover_expired,
        "abnormal_expired": abnormal_expired,
        "real_failed_total": sum(real_failures.values()),
        "real_failed_by_reason": dict(real_failures.most_common(10)),
        "real_failed_by_parent": dict(failing_parents.most_common(5)),
        "real_failed_last_day": failed_last_day,
        "recovered_by_relaunch": recovered,
        "blocked_needs_input": blocked_needs_input,
        "expired_by_mode": dict(expired_breakdown),
        "stuck_open_count": stuck_open,
    }


def _sanitize_unreadable_segments(items) -> list[dict]:
    return [{"role": s["role"], "error": s["error"]} for s in (items or ())]


def _format_incomplete_detail(block: dict) -> str:
    reason = block.get("incomplete_reason") or "incomplete"
    parts = ", ".join(f"{s['role']} ({s['error']})" for s in block.get("unreadable_segments") or ())
    return f"{reason}: {parts}" if parts else reason


def analyze_ledger(ledger_path: Path, since: dt.datetime) -> dict:
    dl = router_audit.load_decision_ledger()
    snap = dl.read_two_segment_snapshot(ledger_path)
    if not snap["present"]:
        return {"present": False, "total_in_window": 0}
    unreadable = _sanitize_unreadable_segments(snap["unreadable_segments"])
    rows: list[dict] = []
    skipped = 0
    for seg in snap["segments"]:
        for line in dl.decode_segment_text(seg).splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if not isinstance(obj, dict):
                skipped += 1
                continue
            ts = parse_ts(obj.get("at"))
            if ts and ts >= since:
                rows.append(obj)

    stages = collections.Counter(r.get("stage") or "unknown" for r in rows)
    constraints = collections.Counter(r.get("constraint") for r in rows if r.get("constraint"))
    decisions = [r for r in rows if r.get("stage") in router_audit.DECISION_STAGES and r.get("choice") != "none"]
    planned = [r for r in decisions if r.get("source") == "deterministic_allocator"]
    overrides = [r for r in decisions if r.get("source") == "constraint_record"]
    disagreements = sum(1 for r in overrides if r.get("agrees") is False)
    plan_denom = len(planned) + len(overrides)
    plan_share = round(len(planned) / plan_denom, 4) if plan_denom else None

    splits = sum(1 for r in rows if r.get("stage") == "split" or r.get("choice") == "split")
    keep_whole = sum(1 for r in rows if r.get("keep_whole") or r.get("keep_whole_reason"))
    scorer_unavail = sum(1 for r in rows if r.get("scorer") == "scorer_unavailable")

    continuation = collections.Counter()
    for r in rows:
        if r.get("stage") == "plan":
            action = r.get("action")
            if isinstance(action, str) and action.strip():
                continuation[code_token(action, default="other")] += 1
        elif r.get("stage") == "record" and (
            r.get("source") == "explicit_resume" or r.get("constraint") == "explicit_resume"
        ):
            continuation["explicit_resume"] += 1

    durations = [float(r["duration_ms"]) for r in rows
                 if isinstance(r.get("duration_ms"), (int, float)) and math.isfinite(r["duration_ms"])]
    scorer_ms = [float(r["scorer_ms"]) for r in rows
                 if isinstance(r.get("scorer_ms"), (int, float)) and math.isfinite(r["scorer_ms"])]
    work_kinds = collections.Counter(
        (r.get("profile") or {}).get("work_kind") for r in rows
        if isinstance(r.get("profile"), dict) and (r.get("profile") or {}).get("work_kind")
    )

    return {
        "present": True,
        "complete": snap["complete"],
        "retention_window": snap["retention_window"],
        "incomplete_reason": snap["incomplete_reason"],
        "unreadable_segments": unreadable,
        "total_in_window": len(rows),
        "skipped_lines": skipped if snap["complete"] else None,
        "by_stage": dict(stages),
        "by_constraint": dict(constraints),
        "planned_count": len(planned),
        "override_count": len(overrides),
        "override_disagreements": disagreements,
        "plan_share": plan_share,
        "split_count": splits,
        "keep_whole_count": keep_whole,
        "continuation": dict(continuation),
        "scorer_unavailable": scorer_unavail,
        "work_kinds": dict(work_kinds),
        "latency_ms": {
            "n": len(durations),
            "p50": percentile(durations, 0.50),
            "p90": percentile(durations, 0.90),
            "max": round(max(durations), 1) if durations else None,
        },
        "scorer_ms": {
            "n": len(scorer_ms),
            "p50": percentile(scorer_ms, 0.50),
            "p90": percentile(scorer_ms, 0.90),
            "max": round(max(scorer_ms), 1) if scorer_ms else None,
        },
    }


def analyze_usage_collection(state: Path, since: dt.datetime, gap_minutes: int) -> dict:
    log_path = state / "usage-collect.log"
    rotated_log = log_path.with_name(log_path.name + ".1")
    dl = router_audit.load_decision_ledger()
    snap = dl.read_two_segment_snapshot(log_path, rotated_path=rotated_log)
    gaps: list[dict] = []
    collections_count = 0
    unreadable_segments = _sanitize_unreadable_segments(snap["unreadable_segments"])
    if snap["present"] and snap["segments"]:
        prev_ts: dt.datetime | None = None
        for seg in snap["segments"]:
            for line in dl.decode_segment_text(seg).splitlines():
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                ts = parse_ts(obj.get("observed_at"))
                if not ts or ts < since:
                    continue
                collections_count += 1
                if prev_ts is not None:
                    gap_min = (ts - prev_ts).total_seconds() / 60.0
                    if gap_min > gap_minutes:
                        gaps.append({"from": prev_ts.isoformat(), "to": ts.isoformat(), "minutes": round(gap_min, 1)})
                prev_ts = ts

    cache_path = state / "usage-cache.json"
    cache_issues: list[dict] = []
    if cache_path.is_file():
        try:
            usage_reading = router_audit.load_usage_reading()
            snap_cache = usage_reading.usage_snapshot(cache_path)
            if snap_cache.get("read_ok") is False:
                cache_issues.append({"account": "_cache", "issue": "unreadable", "reason": "cache_unreadable"})
            for name, row in sorted((snap_cache.get("accounts") or {}).items()):
                if not isinstance(row, dict):
                    continue
                if row.get("flag_conflict"):
                    cache_issues.append({"account": name, "issue": "flag_conflict",
                                         "age_days": round((row.get("observation_age_seconds") or 0) / 86400, 1)})
                elif row.get("status") != "fresh":
                    issue = code_token(row.get("status"), default="not_fresh")
                    reason = code_token(row.get("reason") or row.get("status"), default=issue)
                    cache_issues.append({"account": name, "issue": issue, "reason": reason})
        except (OSError, ValueError) as exc:
            cache_issues.append({"account": "_cache", "issue": "unreadable", "reason": type(exc).__name__})

    return {
        "present": snap["present"],
        "complete": snap["complete"],
        "retention_window": snap["retention_window"],
        "incomplete_reason": snap["incomplete_reason"],
        "unreadable_segments": unreadable_segments,
        "collections_in_window": collections_count,
        "gap_threshold_minutes": gap_minutes,
        "gaps": gaps[-10:],
        "gap_count": len(gaps),
        "cache_issues": cache_issues,
    }


def analyze_tray_logs(state: Path, since: dt.datetime) -> dict:
    local_tz = dt.datetime.now().astimezone().tzinfo
    since_local = since.astimezone(local_tz)
    by_file: dict[str, dict] = {}
    total_blocks = 0
    for name in TRAY_LOG_NAMES:
        path = state / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        blocks = re.split(r"(?=^\[\d{4}-\d{2}-\d{2})", text, flags=re.M)
        counts: collections.Counter[str] = collections.Counter()
        matched = 0
        for block in blocks:
            m = _TS_BLOCK_RE.match(block)
            if not m:
                continue
            try:
                ts = dt.datetime.fromisoformat(m.group(1).replace(" ", "T")).replace(tzinfo=local_tz)
            except ValueError:
                continue
            if ts < since_local:
                continue
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            if len(lines) < 2:
                continue
            matched += 1
            counts[exception_signature(lines[-1])] += 1
        total_blocks += matched
        by_file[name] = {"count": matched, "top_errors": dict(counts.most_common(5))}
    return {"total_blocks": total_blocks, "by_file": by_file}


def analyze_calibration(state: Path, since: dt.datetime, until: dt.datetime) -> dict:
    db = state / "dispatch.sqlite3"
    ledger = state / "router-ledger.jsonl"
    if not db.is_file():
        return {"available": False, "error": "dispatch_db_missing"}
    try:
        pricing = calibration_report.accounts_pricing(state)
        report = calibration_report.build(db, ledger, since.date(), until.date(), pricing)
    except calibration_report.ReportError as exc:
        return {"available": False, "error": type(exc).__name__}

    hours_deviations = []
    by_kind = (report.get("hours") or {}).get("by_work_kind") or {}
    for kind, cell in sorted(by_kind.items()):
        r = cell.get("ratio_median")
        if not cell.get("small") and isinstance(r, (int, float)) and (r < HOURS_LOW_RATIO or r > HOURS_HIGH_RATIO):
            hours_deviations.append({
                "work_kind": kind,
                "n": cell["n"],
                "expected_hours": cell.get("expected_hours_median"),
                "actual_hours": cell.get("active_hours_median"),
                "ratio": r,
            })
    cov = report.get("coverage") or {}
    return {
        "available": True,
        "dispatches": cov.get("dispatches", 0),
        "completed": cov.get("completed", 0),
        "missing_active_time": cov.get("completed_without_active_time", 0),
        "ledger_without_dispatch": cov.get("ledger_decisions_without_dispatch", 0),
        "ledger_retention_window": cov.get("ledger_retention_window"),
        "ledger_complete": cov.get("ledger_complete", True),
        "ledger_incomplete_reason": cov.get("ledger_incomplete_reason"),
        "ledger_unreadable_segments": cov.get("ledger_unreadable_segments") or [],
        "hours_deviations": hours_deviations,
    }


def analyze_unrouted_spawns(state: Path, since: dt.datetime) -> dict:
    ledger = state / "router-ledger.jsonl"
    db = state / "dispatch.sqlite3"
    since_ts = since.timestamp()
    homes = router_audit.log_roots()
    under = lambda roots, pattern: list(dict.fromkeys(
        f for root in roots for f in glob.glob(str(Path(root) / pattern), recursive=True) if os.path.getmtime(f) >= since_ts
    ))
    codex_files = under(homes["codex"], "**/*.jsonl")
    claude_subagent_files = under(homes["claude"], "*/*/subagents/*.jsonl")
    pi_files = [f for f in glob.glob(str(router_audit.HOME / ".pi/agent/sessions/**/*.jsonl"), recursive=True)
                if os.path.getmtime(f) >= since_ts]
    paseo_files = [f for f in glob.glob(str(router_audit.HOME / ".paseo/creations/*.json"), recursive=True)
                   if os.path.getmtime(f) >= since_ts]
    ledger_meta: dict = {}
    rows = [r for r in router_audit.from_ledger(ledger, meta=ledger_meta) if r["at"] >= since]
    sessions, _ = router_audit.scan_codex(codex_files)
    spawns = router_audit.scan_subagent_spawns(paseo_files, claude_subagent_files, sessions, since, pi_files=pi_files)
    dispatches, roll_ids = router_audit.load_audit_registry(db)
    unrouted = router_audit.find_unrouted_spawns(spawns, rows, dispatches=dispatches, roll_ids=roll_ids)
    by_label = collections.Counter(u.get("label") or "unknown" for u in unrouted)
    return {
        "checked": True,
        "ledger_complete": ledger_meta.get("complete", True) if ledger_meta.get("present") else True,
        "ledger_incomplete_reason": ledger_meta.get("incomplete_reason"),
        "total_spawns": len(spawns),
        "unrouted_count": len(unrouted),
        "by_label": dict(by_label.most_common(10)),
    }


def build_findings(data: dict) -> list[dict]:
    out: list[dict] = []

    def add(level: str, dimension: str, key: str, title: str, evidence: str):
        out.append({"level": level, "dimension": dimension, "key": key, "title": title, "evidence": evidence})

    disp = data["reliability"]["dispatches"]
    led = data["design_fidelity"]["ledger"]
    cal = data["design_fidelity"]["calibration"]
    usage = data["reliability"]["usage_collection"]
    tray = data["reliability"]["tray_errors"]
    spawns = data["design_fidelity"]["unrouted_spawns"]

    if disp.get("error"):
        add("crit", "reliability", "dispatch_db_unreadable",
            f"dispatch.sqlite3 无法读取（{disp['error']}）",
            f"文件大小 {disp.get('db_size_mb', 0):.2f} MB。")

    if disp.get("real_failed_total", 0) > 0:
        top = "; ".join(f"{k} ×{v}" for k, v in list((disp.get("real_failed_by_reason") or {}).items())[:3])
        by_parent = "; ".join(f"{k} ×{v}" for k, v in (disp.get("real_failed_by_parent") or {}).items())
        add("crit", "reliability", "real_dispatch_failures",
            f"检测到 {disp['real_failed_total']} 次真实派发失败（已剔除由 CLI 接手的 parent_agent_not_found 降级）",
            f"{top}。按父会话：{by_parent}。近 24 小时新增 {disp.get('real_failed_last_day', 0)} 次。")

    if disp.get("recovered_by_relaunch", 0) > 0:
        add("info", "reliability", "failures_recovered_by_relaunch",
            f"{disp['recovered_by_relaunch']} 次首轮失败由 router 重派后完成",
            "未计入真实派发失败。")

    if disp.get("blocked_needs_input", 0) > 0:
        add("info", "reliability", "blocked_needs_input",
            f"{disp['blocked_needs_input']} 次远端派发返回 BLOCKED / needs_input",
            "按约定请求补充输入，未计入真实派发失败。")

    if disp.get("stuck_open_count", 0) > 0:
        add("warn", "reliability", "stuck_open_dispatches",
            f"存在 {disp['stuck_open_count']} 条超过 {STUCK_OPEN_HOURS:.0f}h 仍未终态的派发记录",
            f"状态分布：{disp.get('by_state')}")

    if disp.get("parent_agent_not_found_failed", 0) > 0:
        add("warn", "design_fidelity", "non_paseo_fallback_noise",
            f"非 Paseo 宿主触发 {disp['parent_agent_not_found_failed']} 次 parent_agent_not_found 预检失败并由 CLI 接手",
            f"其中 {disp.get('cli_fallback_expired', 0)} 次的 CLI 派发在租约后落为 expired（v0.7.12 起按进程结算为 completed）。")

    lat = led.get("latency_ms") or {}
    if isinstance(lat.get("p90"), (int, float)) and lat["p90"] >= SLOW_P90_MS:
        s_p50 = (led.get("scorer_ms") or {}).get("p50")
        add("warn", "reliability", "slow_roll_latency",
            f"roll 端到端耗时偏高（p90 {lat['p90'] / 1000:.1f}s，max {(lat.get('max') or 0) / 1000:.1f}s）",
            f"p50={lat.get('p50', 0) / 1000:.1f}s（分类器 p50={((s_p50 or 0) / 1000):.1f}s），"
            f"dispatch.sqlite3={disp.get('db_size_mb', 0):.1f} MB。")
    elif disp.get("db_size_mb", 0) >= LARGE_DB_MB:
        add("info", "reliability", "large_dispatch_db",
            f"dispatch.sqlite3 体积达 {disp['db_size_mb']:.1f} MB",
            f"总行数 {disp.get('total_rows', 0)}，建议关注全表扫描延迟。")

    if led.get("scorer_unavailable", 0) > 0:
        add("warn", "reliability", "scorer_unavailable",
            f"分类器不可用 {led['scorer_unavailable']} 次",
            f"统计期内共 {led.get('total_in_window', 0)} 条账本记录。")

    if led.get("present") and led.get("complete") is False:
        add("warn", "reliability", "ledger_incomplete",
            "账本双分片快照不完整",
            f"{_format_incomplete_detail(led)}；仅覆盖保留的 2 个分片（router-ledger.1.jsonl + router-ledger.jsonl），更早轮转已覆盖。")

    if usage.get("present") and usage.get("complete") is False:
        add("warn", "reliability", "usage_log_incomplete",
            "额度采集日志双分片快照不完整",
            f"{_format_incomplete_detail(usage)}；仅覆盖保留的 2 个分片（usage-collect.log.1 + usage-collect.log），更早轮转已覆盖。")

    if usage.get("gap_count", 0) > 0:
        worst = max(usage["gaps"], key=lambda g: g["minutes"])
        add("warn", "reliability", "usage_collect_gaps",
            f"额度采集出现 {usage['gap_count']} 次超过 {usage['gap_threshold_minutes']} 分钟空窗",
            f"最长空窗 {worst['minutes']} 分钟（{worst['from'][:16]} -> {worst['to'][:16]}）。")

    bad_cache = [c for c in usage.get("cache_issues") or [] if c.get("issue") in ("flag_conflict", "unreadable", "stale")]
    if bad_cache:
        summary = "; ".join(f"{c['account']}({c['issue']})" for c in bad_cache)
        add("warn", "reliability", "usage_cache_issues",
            f"用量快照存在 {len(bad_cache)} 个异常/过期账户", summary)

    if tray.get("total_blocks", 0) > 0:
        detail = "; ".join(f"{k}={v['count']}" for k, v in (tray.get("by_file") or {}).items() if v.get("count"))
        add("warn", "reliability", "tray_error_tracebacks",
            f"托盘日志记录 {tray['total_blocks']} 条异常栈", detail)

    plan_share = led.get("plan_share")
    plan_denom = led.get("planned_count", 0) + led.get("override_count", 0)
    if plan_share is not None and plan_denom >= PLAN_MIN_SAMPLES and plan_share < PLAN_SHARE_TARGET:
        add("warn", "design_fidelity", "low_plan_share",
            f"router 自主选路占比 {plan_share:.0%}，低于 {PLAN_SHARE_TARGET:.0%} 目标",
            f"plan {led['planned_count']} 次，人工钉死 {led['override_count']} 次（与 router 不一致 {led['override_disagreements']} 次）。")

    if cal.get("available") and cal.get("hours_deviations"):
        parts = [f"{d['work_kind']} x{d['ratio']:.2f} (n={d['n']})" for d in cal["hours_deviations"]]
        add("warn", "design_fidelity", "calibration_hours_drift",
            f"分类器工时估算在 {len(parts)} 类任务上偏离超过 2 倍", "; ".join(parts))

    if spawns.get("checked") and spawns.get("unrouted_count", 0) > 0:
        top = "; ".join(f"{k} ×{v}" for k, v in list((spawns.get("by_label") or {}).items())[:4])
        add("warn", "design_fidelity", "unrouted_spawns",
            f"检测到 {spawns['unrouted_count']} 次未过 router 的子 agent 启动", top)

    order = {"crit": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda f: (order[f["level"]], f["dimension"], f["key"]))


def build_health(
    state: Path,
    days: int = DEFAULT_DAYS,
    now: dt.datetime | None = None,
    gap_minutes: int = DEFAULT_GAP_MINUTES,
    check_spawns: bool = True,
) -> dict:
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    since = now - dt.timedelta(days=days)
    dispatches = analyze_dispatches(state / "dispatch.sqlite3", since, now)
    ledger = analyze_ledger(state / "router-ledger.jsonl", since)
    usage = analyze_usage_collection(state, since, gap_minutes)
    tray = analyze_tray_logs(state, since)
    calibration = analyze_calibration(state, since, now)
    spawns = analyze_unrouted_spawns(state, since) if check_spawns else {"checked": False, "unrouted_count": 0}
    data = {
        "generated_at": now.isoformat(),
        "window_days": days,
        "since": since.isoformat(),
        "until": now.isoformat(),
        "design_fidelity": {
            "ledger": ledger,
            "calibration": calibration,
            "unrouted_spawns": spawns,
        },
        "reliability": {
            "dispatches": dispatches,
            "usage_collection": usage,
            "tray_errors": tray,
        },
    }
    data["findings"] = build_findings(data)
    data["severity_counts"] = dict(collections.Counter(f["level"] for f in data["findings"]))
    return data


def render_markdown(data: dict) -> str:
    sev = data.get("severity_counts") or {}
    led = data["design_fidelity"]["ledger"]
    cal = data["design_fidelity"]["calibration"]
    spawns = data["design_fidelity"]["unrouted_spawns"]
    disp = data["reliability"]["dispatches"]
    usage = data["reliability"]["usage_collection"]
    tray = data["reliability"]["tray_errors"]
    lat = led.get("latency_ms") or {}
    slat = led.get("scorer_ms") or {}

    lines = [
        f"# AgentCompass 本机派发双维度巡检（近 {data['window_days']} 天）",
        "",
        f"- 生成时间：`{data['generated_at']}`",
        f"- 统计范围：`{data['since'][:16]}` 至 `{data['until'][:16]}`（UTC）",
        f"- 发现汇总：严重（crit）**{sev.get('crit', 0)}** / 注意（warn）**{sev.get('warn', 0)}** / 信息（info）**{sev.get('info', 0)}**",
        "",
        "## 一、分级发现",
        "",
    ]
    labels = {"crit": "严重", "warn": "注意", "info": "信息"}
    dim_labels = {"design_fidelity": "设计还原度", "reliability": "BUG/可靠性"}
    if not data["findings"]:
        lines.append("- 无异常发现。")
    else:
        for f in data["findings"]:
            lines.append(
                f"- **[{labels[f['level']]} · {dim_labels[f['dimension']]}] {f['title']}** — {f['evidence']}"
            )

    plan_share_text = f"{led['plan_share']:.1%}" if led.get("plan_share") is not None else "—"
    ledger_note = (
        f"（快照不完整：{_format_incomplete_detail(led)}）"
        if led.get("present") and led.get("complete") is False else ""
    )
    usage_note = (
        f"（快照不完整：{_format_incomplete_detail(usage)}）"
        if usage.get("present") and usage.get("complete") is False else ""
    )
    lines += [
        "",
        "## 二、维度 1：设计目的还原度",
        "",
        "| 指标 | 实测值 |",
        "|---|---|",
        f"| 账本决策（plan / 人工钉死） | {led.get('planned_count', 0)} / {led.get('override_count', 0)}（plan 占比 {plan_share_text}，分歧 {led.get('override_disagreements', 0)}）{ledger_note} |",
        f"| 拆分 / 整派（split / keep_whole） | {led.get('split_count', 0)} / {led.get('keep_whole_count', 0)} |",
        f"| 续用与轮换（start / resume / explicit / switch / rotate） | {led.get('continuation', {}).get('start', 0)} / {led.get('continuation', {}).get('resume', 0)} / {led.get('continuation', {}).get('explicit_resume', 0)} / {led.get('continuation', {}).get('switch', 0)} / {led.get('continuation', {}).get('rotate', 0)} |",
        f"| 未过 router 裸派子 agent | {spawns.get('unrouted_count', 0)} / {spawns.get('total_spawns', 0)}（{'已查' if spawns.get('checked') else '已跳过'}） |",
        f"| 校准工时偏离（>2x 或 <0.5x，n≥5） | {len(cal.get('hours_deviations') or []) if cal.get('available') else '不可用'} |",
        "",
        "## 三、维度 2：BUG 与可靠性巡检",
        "",
        "| 指标 | 实测值 |",
        "|---|---|",
        f"| 派发总数（窗口内） | {disp.get('total_in_window', 0)}（状态：{disp.get('by_state') or {}}） |",
        f"| 真实派发失败 vs 非 Paseo 降级预检失败 | {disp.get('real_failed_total', 0)} vs {disp.get('parent_agent_not_found_failed', 0)}（CLI 租约过期 {disp.get('cli_fallback_expired', 0)}） |",
        f"| 租约过期（宿主接手 / CLI 降级 / 其他） | {disp.get('native_handover_expired', 0)} / {disp.get('cli_fallback_expired', 0)} / {disp.get('abnormal_expired', 0)} |",
        f"| 滞留未终态（≥{STUCK_OPEN_HOURS:.0f}h） | {disp.get('stuck_open_count', 0)} |",
        f"| roll 耗时 p50 / p90 / max（分类器 p50） | {lat.get('p50') or '—'}ms / {lat.get('p90') or '—'}ms / {lat.get('max') or '—'}ms（{slat.get('p50') or '—'}ms） |",
        f"| dispatch.sqlite3 大小 | {disp.get('db_size_mb', 0):.2f} MB（总行数 {disp.get('total_rows', 0)}） |",
        f"| 额度采集空窗（>{usage['gap_threshold_minutes']}m） | {usage['gap_count']} 次（窗口内共采集 {usage['collections_in_window']} 次）{usage_note} |",
        f"| 托盘日志异常栈 | {tray['total_blocks']} 条 |",
        "",
    ]
    return "\n".join(lines)


def summary_line(data: dict) -> str:
    sev = data.get("severity_counts") or {}
    disp = data["reliability"]["dispatches"]
    led = data["design_fidelity"]["ledger"]
    share = f"{led['plan_share']:.0%}" if led.get("plan_share") is not None else "n/a"
    return (
        f"crit={sev.get('crit', 0)} warn={sev.get('warn', 0)} info={sev.get('info', 0)} | "
        f"dispatches={disp.get('total_in_window', 0)} real_failed={disp.get('real_failed_total', 0)} "
        f"fallback_noise={disp.get('parent_agent_not_found_failed', 0)} | "
        f"plan_share={share} p90_ms={(led.get('latency_ms') or {}).get('p90')}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--gap-minutes", type=int, default=DEFAULT_GAP_MINUTES)
    parser.add_argument("--state-dir", type=Path,
                        default=Path(os.environ.get("ROUTER_STATE_DIR") or Path.home() / ".agent-compass"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--skip-spawns", action="store_true")
    parser.add_argument("--no-write", action="store_true")
    parser.add_argument("--json", action="store_true", help="Print full JSON to stdout.")
    args = parser.parse_args(argv)

    data = build_health(args.state_dir, days=args.days, gap_minutes=args.gap_minutes, check_spawns=not args.skip_spawns)
    md = render_markdown(data)
    if not args.no_write:
        stamp = dt.datetime.now().strftime("%Y-%m-%d")
        out_dir = args.out or (AUDIT_DIR / "reports" / f"health-{stamp}")
        state_resolved = args.state_dir.resolve()
        out_resolved = out_dir.resolve()
        if out_resolved == state_resolved or state_resolved in out_resolved.parents:
            parser.error("--out must not point inside --state-dir (state directory is read-only)")
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "report.md").write_text(md, encoding="utf-8", newline="\n")
        (out_dir / "report.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                                             encoding="utf-8", newline="\n")
        print(f"wrote {out_dir}")
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(summary_line(data))
        for f in data["findings"]:
            print(f"  [{f['level']}:{f['dimension']}] {f['title']} — {f['evidence']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
