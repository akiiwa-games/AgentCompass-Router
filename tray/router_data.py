"""Data for the main panel: router decisions, quota, workers, policy and settings. No tkinter here.

Normal page reads use the router's modules and local files. Explicit background model refreshes
query configured providers through model_catalog; they never launch work or create routing bundles.
"""
from __future__ import annotations

from i18n import translate as _tr, LocalizedSequence

import codecs
import copy
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import plugins
import router_priority
import i18n
import display_names
from display_names import model_label  # noqa: F401

STATE_DIR = Path(os.environ.get("ROUTER_STATE_DIR") or Path.home() / ".agent-compass").expanduser()


def save_ui_language(lang: str) -> str:
    return i18n.set_language(lang)


def strategy_preset_key(name: str) -> str:
    """Accept either display language without changing the persisted Chinese preset keys."""
    return next((key for key in _strategy_presets() if name in (key, i18n.english(key))), name)


# Cards are ordered and named by product family; account names come only from config and discovery.
FAMILY_ORDER = ("claude", "codex", "antigravity", "gemini-app", "opencode", "dot", "pi", "grok", "grok-bot", "omp", "dsh")
FAMILY_LABELS = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity", "gemini-app": "Gemini App", "opencode": "OC",
                 "dot": "Dot", "pi": "Pi", "grok": "Grok", "grok-bot": "Grok Bot",
                 "llmproxy": "LLM Proxy", "omp": "Oh My Pi", "dsh": "DeepSeek Harness"}
# Families whose quota the usage collector reads.
USAGE_FAMILIES = ("claude", "codex", "pi", "antigravity", "grok", "gemini-app")


def account_family(name: str, row: dict | None = None) -> str:
    family = (row or {}).get("family")
    if family:
        return family
    return next((f for f in FAMILY_LABELS if name == f or name.startswith(f + "-")), name)


def account_label(name: str | None, family: str | None = None) -> str:
    """A configured label wins; otherwise the family name plus the account suffix (claude-work -> Claude Work).

    A gateway's subscription vendor (`<gateway>/<vendor>`) is labelled by its vendor: it is an account of its own under a
    gateway whose name it shares the first half of."""
    if not name:
        return "—"
    if name in FAMILY_LABELS:
        return FAMILY_LABELS[name]
    if "/" in str(name):
        vendor = str(name).rsplit("/", 1)[-1]
        return FAMILY_LABELS.get(vendor) or vendor.replace("-", " ").title()
    family = family or account_family(name)
    if family in FAMILY_LABELS and name.startswith(family + "-"):
        return f"{FAMILY_LABELS[family]} {name[len(family) + 1:].replace('-', ' ').title()}"
    return str(name).replace("-", " ").title()


def card_order(names, inventory_rows: dict) -> list[str]:
    """Family order, the family's primary account first, then discovery/config order."""
    names = list(dict.fromkeys(names))
    rank = {family: index for index, family in enumerate(FAMILY_ORDER)}

    def key(item):
        index, name = item
        family = account_family(name, inventory_rows.get(name))
        return (rank.get(family, len(rank)), name != family, index)
    return [name for _, name in sorted(enumerate(names), key=key)]
PRESETS = (
    ("跨模块架构重构", "重构支付服务的插件架构与后台菜单，跨多个模块保持一致，需要全局严密的设计", 4.0, False, False),
    ("单模块缺陷修复", "修复 app/upload_queue.py 里上传队列停止时的竞态 bug 并补单测", 1.0, True, False),
    ("前端界面实现", "按设计稿实现 React 前端组件与样式，像素级还原", 2.0, False, True),
    ("开放式方案调研", "调研并提出三种创新的多代理调度方案，比较优劣并给出建议", 2.0, False, False),
    ("回测研究包", "运行因子回测，计算样本外夏普并整理研究报告", 3.0, False, False),
)
PRESETS = LocalizedSequence(PRESETS)


def _tuning_defaults() -> dict[str, int]:
    """The public tuning of the reference set the tray holds (public_data.document via worker_sessions), read when asked,
    so it moves with the set at the tray's defined point (_cached_accounts) instead of freezing at import."""
    scripts = Path(__file__).resolve().parents[1] / "skills" / "agent-compass" / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    import worker_sessions
    scoring = worker_sessions.shipped_scoring()
    return {
        "safety_margin_pct": int(scoring["safety_margin_pct"]),
        "short_window_floor_pct": int(scoring["short_window_floor_pct"]),
        "rotate_after_carried_tokens": worker_sessions.rotation_threshold(scoring),
    }


def _strategy_presets() -> dict[str, dict]:
    defaults = _tuning_defaults()
    return {
        "均衡": dict(defaults),
        "省额度": {"safety_margin_pct": 12, "short_window_floor_pct": 20, "rotate_after_carried_tokens": 3000000},
        "重置前蹬完": {
            "safety_margin_pct": 3,
            "short_window_floor_pct": 8,
            "rotate_after_carried_tokens": defaults["rotate_after_carried_tokens"],
        },
    }


def __getattr__(name):
    """TUNING_DEFAULTS and STRATEGY_PRESETS, from the reference set held now (PEP 562)."""
    if name == "TUNING_DEFAULTS":
        return _tuning_defaults()
    if name == "STRATEGY_PRESETS":
        return _strategy_presets()
    raise AttributeError(name)


TUNING_LIMITS = {"safety_margin_pct": (0, 50), "short_window_floor_pct": (0, 50),
                 "rotate_after_carried_tokens": (100000, 10000000)}


def modules():
    """(allocator, route_judge) from the installed agent-compass skill."""
    return router_priority.modules()


def _accounts_override_path() -> Path:
    """Single owner of `accounts-override.json` (`account_fleet.accounts_override_path`), while keeping tests that
    patch only `router_data.STATE_DIR` (without `AGENTCOMPASS_ACCOUNTS_OVERRIDE`) isolated."""
    if os.environ.get("AGENTCOMPASS_ACCOUNTS_OVERRIDE"):
        modules()
        import account_fleet
        return account_fleet.accounts_override_path()
    default_state = Path(os.environ.get("ROUTER_STATE_DIR") or Path.home() / ".agent-compass").expanduser()
    if STATE_DIR != default_state:
        return STATE_DIR / "accounts-override.json"
    modules()
    import account_fleet
    return account_fleet.accounts_override_path()


def _user_scores_path() -> Path:
    """Single owner of `user-scores.json` (`user_scores.local_scores_path`), while keeping tests that
    patch only `router_data.STATE_DIR` (without `ROUTER_USER_SCORES`) isolated."""
    modules()
    import user_scores
    if os.environ.get(user_scores.ENV_VAR):
        return user_scores.local_scores_path()
    default_state = Path(os.environ.get("ROUTER_STATE_DIR") or Path.home() / ".agent-compass").expanduser()
    if STATE_DIR != default_state:
        return STATE_DIR / user_scores.FILE_NAME
    return user_scores.local_scores_path()


_ACCOUNTS_CACHE_LOCK = threading.RLock()
_ACCOUNTS_COMPUTE_LOCK = threading.Lock()
_CACHE_GENERATION = 0  # also fences in-flight reads when an explicit invalidation changes no file
_ACCOUNTS_CACHE: tuple[tuple, float, dict] | None = None
_OVERLAID_ACCOUNTS_CACHE: tuple[tuple, float, float | None, dict, dict] | None = None
_ACCOUNT_CARDS_CACHE: tuple[tuple, float, list[dict]] | None = None
_HARNESS_MODEL_ROWS_CACHE: tuple[tuple, float, list[dict]] | None = None
_LEDGER_CACHE: dict[tuple, tuple[tuple, list[dict], int]] = {}
_PUBLIC_MODELS_CACHE: tuple[tuple, dict, dict, dict] | None = None
_ECONOMY_CACHE: tuple[tuple, float, list[dict]] | None = None
_LIVE_DISPATCH_CACHE: dict[str, tuple[tuple, list[dict]]] = {}


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _ledger_stamp(path: Path) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    import decision_ledger
    return (_file_stamp(path), _file_stamp(decision_ledger.rotated_ledger_path(path)))


def _path_stamp(path: Path | None) -> tuple[str, tuple[int, int] | None] | None:
    if path is None:
        return None
    return (os.path.normcase(str(path.resolve(strict=False))), _file_stamp(path))


def _dispatch_db_stamp(path: Path) -> tuple | None:
    try:
        st = path.stat()
        wal = path.with_name(path.name + "-wal")
        wal_st = wal.stat() if wal.is_file() else None
        return (st.st_mtime_ns, st.st_size, wal_st.st_mtime_ns if wal_st else 0, wal_st.st_size if wal_st else 0)
    except OSError:
        return None


def _invalidate_score_caches() -> None:
    global _CACHE_GENERATION, _OVERLAID_ACCOUNTS_CACHE, _PUBLIC_MODELS_CACHE, _ECONOMY_CACHE
    with _ACCOUNTS_CACHE_LOCK:
        _CACHE_GENERATION += 1
        _OVERLAID_ACCOUNTS_CACHE = None
        _PUBLIC_MODELS_CACHE = None
        _ECONOMY_CACHE = None


def _invalidate_accounts_cache() -> None:
    global _ACCOUNTS_CACHE, _ACCOUNT_CARDS_CACHE, _HARNESS_MODEL_ROWS_CACHE
    with _ACCOUNTS_CACHE_LOCK:
        _ACCOUNTS_CACHE = None
        _ACCOUNT_CARDS_CACHE = None
        _HARNESS_MODEL_ROWS_CACHE = None
        _invalidate_score_caches()


def _accounts_fingerprint() -> tuple | None:
    modules()
    import account_fleet
    import host_policy
    import live_models
    import model_latch
    import provider_retry
    if hasattr(getattr(account_fleet, "load_accounts", None), "_mock_name"):
        return None
    if getattr(account_fleet.load_accounts, "__module__", "") != "account_fleet":
        return None
    if hasattr(getattr(host_policy, "load_policy", None), "_mock_name"):
        return None
    try:
        import provider_inventory
        for fn_name in ("apply", "current", "discover"):
            fn = getattr(provider_inventory, fn_name, None)
            if hasattr(fn, "_mock_name") or getattr(fn, "__module__", "") != "provider_inventory":
                return None
    except Exception:
        return None
    refs = getattr(account_fleet, "REFERENCES", None)
    if not isinstance(refs, Path):
        return None
    home = Path.home()
    paseo_home = Path(os.environ.get("PASEO_HOME") or home / ".paseo")
    retry_file = provider_retry.store_path() if os.environ.get("ROUTER_PROVIDER_RETRY") else STATE_DIR / provider_retry.FILE
    live_file = live_models.store_path(base_dir=STATE_DIR)
    latch_file = model_latch.store_path() if os.environ.get("ROUTER_MODEL_LATCH") else STATE_DIR / model_latch.FILE
    files = (
        refs / "accounts.json",
        _reference_state(),
        _accounts_override_path(),
        STATE_DIR / "host-policy.json",
        STATE_DIR / "plugins.json",
        STATE_DIR / "model-catalog.json",
        STATE_DIR / "usage-cache.json",
        STATE_DIR / "usage-collector.json",
        STATE_DIR / "quota-exhaustion.json",
        STATE_DIR / "plan-inactive.json",
        STATE_DIR / "venice-usage.json",
        STATE_DIR / "antigravity-plan.json",
        STATE_DIR / "auto-bundles-seen.json",
        retry_file,
        live_file,
        latch_file,
        home / ".dot2api" / "connect.json",
        home / ".claude" / ".credentials.json",
        home / ".codex" / "auth.json",
        home / ".pi" / "agent" / "auth.json",
        paseo_home / "config.json",
    )
    stamps = []
    for path in files:
        try:
            st = path.stat()
            stamps.append((os.path.normcase(str(path.resolve(strict=False))), st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append((os.path.normcase(str(path.resolve(strict=False))), None, None))
    return (
        str(STATE_DIR),
        os.environ.get("ROUTER_HOST_POLICY"),
        os.environ.get("AGENTCOMPASS_LIVE_MODELS"),
        os.environ.get("ROUTER_MODEL_LATCH"),
        os.environ.get("ROUTER_PROVIDER_RETRY"),
        *stamps,
    )


def _cached_accounts() -> dict:
    global _ACCOUNTS_CACHE
    modules()
    import account_fleet
    import public_data
    fp = _accounts_fingerprint()
    if fp is None:
        public_data.retake()
        return public_data.with_fallback(account_fleet.load_accounts, read_only=True)
    now = time.monotonic()
    with _ACCOUNTS_CACHE_LOCK:
        cached = _ACCOUNTS_CACHE
        if cached is not None and cached[0] == fp and now - cached[1] < 60.0:
            return cached[2]
    with _ACCOUNTS_COMPUTE_LOCK:
        now = time.monotonic()
        with _ACCOUNTS_CACHE_LOCK:
            cached = _ACCOUNTS_CACHE
            if cached is not None and cached[0] == fp and now - cached[1] < 60.0:
                return cached[2]
            generation = _CACHE_GENERATION
        public_data.retake()  # the tray's defined point: it moves to a newer reference set only here, as a whole
        accounts = public_data.with_fallback(account_fleet.load_accounts, read_only=True)
        if fp == _accounts_fingerprint():
            with _ACCOUNTS_CACHE_LOCK:
                if generation == _CACHE_GENERATION:
                    _ACCOUNTS_CACHE = (fp, time.monotonic(), accounts)
        return accounts


def _cached_overlaid_accounts() -> dict:
    global _OVERLAID_ACCOUNTS_CACHE
    modules()
    import axis_scores
    generation = _CACHE_GENERATION
    fp = _accounts_fingerprint()
    accounts = _cached_accounts()
    overlay_fn = getattr(axis_scores, "five_axis_overlay", None)
    if not callable(overlay_fn):
        return accounts
    can_cache = (
        fp is not None
        and not hasattr(overlay_fn, "_mock_name")
        and getattr(overlay_fn, "__module__", "") == "axis_scores"
    )
    if not can_cache:
        try:
            overlaid = overlay_fn(accounts)
            return overlaid if isinstance(overlaid, dict) else accounts
        except Exception:
            return accounts

    def overlay_key(fingerprint):
        oc_db = axis_scores.opencode_db_path()
        return (id(accounts), fingerprint, _path_stamp(_user_scores_path()),
                _path_stamp(oc_db), _path_stamp(Path(str(oc_db) + "-wal")))

    key = overlay_key(fp)
    now_mono = time.monotonic()
    now_wall = time.time()
    with _ACCOUNTS_CACHE_LOCK:
        cached = _OVERLAID_ACCOUNTS_CACHE
        if (
            cached is not None
            and cached[0] == key
            and (now_mono - cached[1]) < 15.0
            and (cached[2] is None or now_wall < cached[2])
        ):
            return cached[4]
    try:
        overlaid = overlay_fn(copy.deepcopy(accounts))
        result = overlaid if isinstance(overlaid, dict) else accounts
    except Exception:
        return accounts
    next_reset_epoch: float | None = None
    for spec in (result.get("accounts") or {}).values():
        if not isinstance(spec, dict):
            continue
        period = spec.get("local_period")
        ts = period.get("resets_at") if isinstance(period, dict) else None
        if not isinstance(ts, str) or not ts:
            continue
        try:
            epoch = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if next_reset_epoch is None or epoch < next_reset_epoch:
            next_reset_epoch = epoch
    if key == overlay_key(_accounts_fingerprint()):
        with _ACCOUNTS_CACHE_LOCK:
            if generation == _CACHE_GENERATION:
                _OVERLAID_ACCOUNTS_CACHE = (key, time.monotonic(), next_reset_epoch, accounts, result)
    return result


def _readonly_reservation_records(now: datetime) -> list[dict]:
    import dispatch_flow
    import dispatch_registry

    fn = getattr(dispatch_flow, "reservation_records", None)
    if hasattr(fn, "_mock_name") or getattr(fn, "__module__", "") != "dispatch_flow":
        return dispatch_flow.reservation_records(read_only=True)
    try:
        return dispatch_registry.reservations(now=now, read_only=True)
    except Exception:
        return []


def _load_capabilities(accounts: dict | None = None) -> dict:
    import account_fleet
    if accounts is not None:
        try:
            return account_fleet.load_capabilities(accounts=accounts)
        except TypeError:
            pass
    return account_fleet.load_capabilities()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------- decisions ----------

UNREPLAYABLE_NOTE = "旧记录缺字段，无法重放"


class UnreplayableProfile(ValueError):
    """A recorded profile the classifier's current answer cannot be rebuilt from: it is neither validated nor reclassified."""


def profile_invalid(profile) -> bool:
    """True when a profile fails the classifier's current schema (a missing or invalid field of any kind)."""
    modules()
    import task_intake
    try:
        task_intake.validate_profile(profile)
        return False
    except ValueError:
        return True


def snapshot_result(row):
    """Single schema boundary: an allocator-shaped `decision_snapshot` (or flat plan).

    Returns None for legacy records, never invents missing ranking or components.
    A snapshot may wrap task metadata in `task`; ranking/bundle fields retain the
    allocator's shape. Backend aliases are intentionally limited to `snapshot`.
    """
    snapshot = row.get("decision_snapshot", row.get("snapshot"))
    if snapshot is None and isinstance(row.get("ranking"), list):
        snapshot = row
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("ranking"), list):
        return None
    metadata = {k: row[k] for k in ("objective", "work_kind", "kind", "profile", "at") if k in row}
    return {**metadata, **snapshot, "theatre_source": "snapshot"}


def unreplayable(row: dict) -> bool:
    return snapshot_result(row) is None and profile_invalid(row.get("profile"))


NAMED_ROUTE_NOTE = "点名路由「{0}」，未经评分；路由原选 {1}"


def named_route(row: dict) -> bool:
    """A route the caller named (a ledger `record` row of a constraint, `agentcompass record`): a decision too, made
    without the router's ranking, so it is listed but has nothing to replay."""
    return (row.get("stage") == "record" and row.get("source") == "constraint_record" and bool(row.get("constraint"))
            and isinstance(row.get("bundle"), dict))


def recent_ledger_with_skipped(limit: int = 30, path: Path | None = None) -> tuple[list[dict], int]:
    """The latest valid plan decisions and named routes (newest first) and the count of skipped older-shape rows."""
    modules()
    import decision_ledger
    import state_upgrade
    actual_path = path or decision_ledger.ledger_path()
    read_fn = getattr(decision_ledger, "read_ledger", None)
    use_cache = not hasattr(read_fn, "_mock_name") and getattr(read_fn, "__module__", "") == "decision_ledger"
    stamp = _ledger_stamp(actual_path) if use_cache else None
    cache_key = (os.path.normcase(os.path.abspath(str(actual_path))), limit)
    if use_cache and stamp is not None:
        cached = _LEDGER_CACHE.get(cache_key)
        if cached is not None and cached[0] == stamp:
            return list(cached[1]), cached[2]

    def parse(rows):
        valid = []
        skipped = 0
        for r in rows:
            if not isinstance(r, dict):
                continue
            if named_route(r):
                valid.append(r)
                continue
            if r.get("stage") != "plan" or not (r.get("choice") or snapshot_result(r) is not None):
                continue
            if state_upgrade.row_has_old_profile(r) or unreplayable(r):
                skipped += 1
            else:
                valid.append(r)
        return valid, skipped

    rows = decision_ledger.read_ledger(path) if path is not None else decision_ledger.read_ledger()
    valid, skipped = parse(rows)
    result = list(reversed(valid[-limit:]))
    if use_cache and stamp is not None:
        _LEDGER_CACHE[cache_key] = (stamp, list(result), skipped)
    return result, skipped


def ledger_summary(row: dict) -> dict:
    at = row.get("at") or ""
    try:
        local = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        local = at[:16]
    objective = " ".join(str(row.get("objective") or row.get("task_id") or "").split())
    if objective.startswith("#"):
        objective = objective.lstrip("# ")
    if named_route(row):
        return {"at": local, "objective": objective[:48], "kind": row.get("kind") or "—",
                "choice": row["bundle"].get("bundle_id") or "—", "kind_label": _tr("点名"),
                "choice_label": display_names.candidate_label(row["bundle"]), "margin": None, "unreplayable": False}
    stale = unreplayable(row)
    return {"at": local, "objective": (f"{_tr(UNREPLAYABLE_NOTE)} · {objective}" if stale else objective)[:48],
            "kind": row.get("kind") or "—", "choice": row.get("choice") or "—",
            "kind_label": display_names.kind_label(row.get("kind")),
            "choice_label": display_names.choice_label(row) if row.get("choice") else "—",
            "margin": row.get("margin"), "unreplayable": stale}


def build_task(objective: str, hours: float, local_only: bool = False, needs_visual: bool = False,
               work_kind: str | None = None, difficulty: str | None = None, profile: dict | None = None,
               local_only_reason: str | None = None) -> dict:
    modules()
    import task_intake
    needs = {}
    if needs_visual:
        needs["visual"] = True
    if local_only:
        needs["local_only"] = True
        needs["local_only_reason"] = local_only_reason or _tr("主面板干跑：模拟需要本机资源的任务")
    task = {"objective": objective or "", "expected_hours": float(hours), "needs": needs}
    if work_kind:
        task["work_kind"] = work_kind
    if difficulty:
        task["difficulty"] = difficulty
    if profile is not None:
        if profile_invalid(profile):
            raise UnreplayableProfile(_tr(UNREPLAYABLE_NOTE))
        task["profile"] = task_intake.validate_profile(profile)
    return task


def plan_task(task: dict) -> dict:
    """allocator.plan for a task, with the same Dot reachability rule as route_judge; never writes the ledger."""
    allocator, router = modules()
    import decision_ledger
    import task_intake
    import usage_reading
    now = now_utc()
    usage = usage_reading.usage_snapshot(None, None, now)
    records = decision_ledger.read_ledger()
    try:
        import dispatch_registry

        accounts_for_rec = _cached_accounts()
        records = (records + _readonly_reservation_records(now)
                   + dispatch_registry.launch_records(accounts_for_rec, now))
    except Exception:
        pass
    accounts = _cached_accounts()
    capabilities = _load_capabilities(accounts)
    policy = accounts["scoring"]
    kind = task_intake.task_kind(task, capabilities)
    unavailable = []
    if task_intake.dot_may_take(
        kind, task.get("needs") or {}, capabilities,
        task.get("profile") if isinstance(task.get("profile"), dict) else None,
        accounts=accounts,
    ) and router.dot_unreachable():
        unavailable.append("dot_text")
    result = allocator.plan(task, usage, now, unavailable, records, accounts=accounts)
    import ledger_snapshot
    # Keep the original task title/profile available to the visual replay; the quota page reads the same block a ledger
    # snapshot records.
    return ledger_snapshot.with_quota_line({**result, "task": task})


def simulate(objective: str, hours: float, local_only: bool = False, needs_visual: bool = False,
             live_scorer: bool = True) -> dict:
    """Plan a typed task. Profiles it with the configured System-One scorer; when the classifier is unavailable,
    returns blocked / scorer_unavailable rather than guessing from keywords."""
    modules()
    import scorer_client
    import task_intake
    accounts = _cached_accounts()
    capabilities = _load_capabilities(accounts)
    policy = accounts["scoring"]
    task = build_task(objective, hours, local_only, needs_visual)
    profile, scorer = scorer_client.score_task(task, capabilities, use_model=bool(live_scorer))
    if profile is None:
        return {
            "stage": "plan",
            "status": "blocked",
            "choice": "none",
            "error": "scorer_unavailable",
            "ranking": [],
            "task": task,
            "scorer": scorer,
        }
    task["profile"] = profile
    if scorer.get("source") == "system_one":
        task["work_kind"] = task_intake.profile_kind(profile)
        task["difficulty"] = task_intake.profile_difficulty(profile, policy)
    return {**plan_task(task), "scorer": scorer}


def replay(row: dict) -> dict:
    """Use an immutable candidate snapshot when present; a row without one replans from its recorded profile. A named
    route has no ranking: its note says what was named and what the router would have chosen."""
    if named_route(row):
        return {"choice": None, "ranking": [], "theatre_source": "unreplayable",
                "replay_note": _tr(NAMED_ROUTE_NOTE).format(row.get("basis") or row.get("constraint"),
                                                            row.get("router_choice") or "—")}
    snapshot = snapshot_result(row)
    if snapshot is not None:
        if "quota_line" not in snapshot:
            try:
                modules()
                import ledger_snapshot
                snapshot = ledger_snapshot.with_quota_line(snapshot)
            except (router_priority.RouterMissing, ImportError):
                pass        # without the router the snapshot replays as recorded
        return with_usage_readings(snapshot, row.get("at"))
    profile = row.get("profile")
    if profile_invalid(profile):
        return {"choice": None, "ranking": [], "theatre_source": "unreplayable", "replay_note": _tr(UNREPLAYABLE_NOTE)}
    task = build_task(row.get("objective") or "", float(row.get("hours") or 1.0), bool(row.get("local_only")),
                      bool((profile or {}).get("needs_visual")), row.get("kind"), row.get("difficulty"),
                      profile, row.get("local_only_reason"))
    return {**plan_task(task), "theatre_source": "recomputed"}


_READINGS = {"stamp": None, "state": None}


def usage_readings_state():
    """The usage collector's recorded readings (capacity-state.json), read-only and cached until the file changes."""
    import capacity_stats
    path = capacity_stats.STATE_FILE
    stamp = (str(path), path.stat().st_mtime_ns, path.stat().st_size)
    if _READINGS["stamp"] != stamp:
        _READINGS.update(stamp=stamp, state=capacity_stats.load_state())
    return capacity_stats, _READINGS["state"]


def with_usage_readings(result: dict, decided_at) -> dict:
    """Display only: give a snapshot's quota-line windows the usage readings recorded inside their period.

    A window takes part when it names the collector's `account` and `window_id` and carries no `samples` of its
    own. The readings come from the usage collector; the router's economics never read them (they use the
    current period's consumption only). The snapshot itself is not changed: a copy is returned.
    """
    block = result.get("quota_line") if isinstance(result, dict) else None
    windows = block.get("windows") if isinstance(block, dict) else None
    try:
        at = datetime.fromisoformat(str(decided_at).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return result
    number = lambda value: isinstance(value, (int, float)) and not isinstance(value, bool)
    wanted = {key: window for key, window in (windows.items() if isinstance(windows, dict) else ())
              if isinstance(window, dict) and "samples" not in window and window.get("account") and window.get("window_id")
              and all(number(window.get(field)) for field in ("reset_in_hours", "elapsed_hours", "capacity_usd"))}
    if not wanted:
        return result
    try:
        import quota_line
        stats, state = usage_readings_state()
        filled = {}
        for key, window in wanted.items():
            series = stats.account_series(state, str(window["account"])).get(str(window["window_id"]))
            samples = quota_line.period_samples(series, at + window["reset_in_hours"] * 3600, at,
                                                window["elapsed_hours"], window["capacity_usd"])
            if samples:
                filled[key] = {**window, "samples": samples}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return result
    return {**result, "quota_line": {**block, "windows": {**windows, **filled}}} if filled else result


def candidate_rows(result: dict) -> list[dict]:
    """Score breakdown for every candidate: eligible ones ranked first, then the hard-gate exclusions."""
    rows = []
    for c in result.get("ranking") or []:
        comp = c.get("components") or {}
        bundle = c.get("bundle") or {}
        rows.append({
            "id": c.get("id"), "model": bundle.get("model"), "account": bundle.get("account"),
            "effort": bundle.get("effort"), "fast": bool(bundle.get("fast")), "score": c.get("score"), "fit": comp.get("fit"),
            "opportunity_cost": comp.get("opportunity_cost"), "boost": comp.get("boost") or 0,
            "excluded": list(c.get("excluded") or []), "components": comp,
            "headroom": c.get("five_axis_headroom") or {}})
    return rows


def decision_pair(result: dict, first: str | None = None, second: str | None = None) -> list[dict]:
    """Winner and runner-up (best candidate of another model) unless two ids are picked."""
    eligible = [r for r in candidate_rows(result) if not r["excluded"] and r["score"] is not None]
    by_id = {r["id"]: r for r in eligible}
    winner = by_id.get(first) or by_id.get(result.get("choice")) or (eligible[0] if eligible else None)
    if winner is None:
        return []
    rival = by_id.get(second) if second and second != winner["id"] else None
    if rival is None:
        rival = next((r for r in eligible if r is not winner and r["model"] != winner["model"]), None)
    return [r for r in (winner, rival) if r is not None]


def decision_series(pair: list[dict]) -> tuple[list[dict], list[dict]]:
    import radar_chart

    series = [{"label": f"{display_names.candidate_label(r)} · {r['score']:.3f}", "values": radar_chart.score_dimensions(r["components"]),
               "estimated": _estimated_axes(r)} for r in pair]
    raw = [radar_chart.score_raw(r["components"], r.get("headroom")) for r in pair]
    return series, raw


def _estimated_axes(candidate: dict) -> dict:
    """{axis: provenance} for a decision candidate's categories with type scores estimated through the tier."""
    note = "; ".join(n for n in candidate.get("notes") or [] if "estimated through the tier" in str(n))
    return {axis: note for axis in candidate.get("estimated_axes") or []}


def _public_overlaid_models() -> tuple[dict, dict]:
    """(overlaid_public_accounts, models_table), cached by reference set id and user-scores.json stamp."""
    global _PUBLIC_MODELS_CACHE
    modules()
    import account_fleet
    import axis_scores
    import public_data
    load_fn = getattr(account_fleet, "load_accounts", None)
    overlay_fn = getattr(axis_scores, "five_axis_overlay", None)
    can_cache = (
        not hasattr(load_fn, "_mock_name")
        and getattr(load_fn, "__module__", "") == "account_fleet"
        and not hasattr(overlay_fn, "_mock_name")
        and getattr(overlay_fn, "__module__", "") == "axis_scores"
    )

    def models_key():
        return str(STATE_DIR), public_data.set_id(account_fleet.REFERENCES), _path_stamp(_user_scores_path())

    generation = _CACHE_GENERATION
    if can_cache:
        key = models_key()
        cached = _PUBLIC_MODELS_CACHE
        if cached is not None and cached[0] == key:
            return cached[1], cached[2]
    accounts = axis_scores.five_axis_overlay(account_fleet.load_accounts(document=_public_accounts()))
    models = account_fleet.models_table(accounts)
    if can_cache and key == models_key():
        with _ACCOUNTS_CACHE_LOCK:
            if generation == _CACHE_GENERATION:
                _PUBLIC_MODELS_CACHE = (key, accounts, models, {})
    return accounts, models


def model_table() -> dict:
    """The router's model rows with their category scores (`five_axis`), tier and cited usd per hour (absent when unpriced)."""
    return _public_overlaid_models()[1]


def dna_series(models: dict, first: str, second: str | None) -> tuple[list[dict], list[dict]]:
    import radar_chart

    picked = [m for m in (first, second) if m and m in models]
    prices = [float(row["usd_per_hour"]) for row in models.values() if row.get("usd_per_hour") is not None]
    ceiling = max(prices, default=None)
    series = [{"label": model_label(m), "values": radar_chart.dna_dimensions(models[m], ceiling),
               "estimated": radar_chart.dna_estimated(models[m])} for m in picked]
    raw = [radar_chart.dna_raw(models[m]) for m in picked]
    return series, raw


def live_economy_windows() -> list[dict]:
    """Current live priced window economy numbers (`FiveAxisEconomy.report()` at 1h), read-only."""
    global _ECONOMY_CACHE
    try:
        allocator, _ = modules()
        import decision_ledger
        import dispatch_registry
        import usage_reading

        def economy_key():
            fp = _accounts_fingerprint()
            if fp is None:
                return None
            return (fp, _ledger_stamp(decision_ledger.ledger_path()), _dispatch_db_stamp(STATE_DIR / "dispatch.sqlite3"),
                    _file_stamp(STATE_DIR / "paseo-notifications"))

        generation = _CACHE_GENERATION
        cache_key = economy_key()
        cached = _ECONOMY_CACHE
        if cache_key is not None and cached is not None and cached[0] == cache_key and time.monotonic() - cached[1] < 15.0:
            return list(cached[2])
        now = now_utc()
        usage = usage_reading.usage_snapshot(None, None, now)
        records = decision_ledger.read_ledger()
        accounts = _cached_accounts()
        try:
            records = (records + _readonly_reservation_records(now)
                       + dispatch_registry.launch_records(accounts, now))
        except Exception:
            pass
        probe = {
            "objective": "economy overview",
            "expected_hours": 1.0,
            "needs": {},
            "profile": {
                "work_kind": "code_implementation",
                "primary_level": 1,
                "secondary_kind": "none",
                "secondary_level": 0,
                "needs_visual": False,
                "needs_gui": False,
                "needs_repo_files": False,
                "local_only": False,
                "wants_fast": False,
                "read_only_review": False,
                "access": "write",
                "expected_hours": 1.0,
                "multi_task": False,
                "task_count": "1",
                "axis_demand": {"creativity": 0, "coding": 0, "aesthetics": 0, "tool_operation": 0},
            },
        }
        result = allocator.plan(probe, usage, now, records=records, accounts=accounts)
        windows = (((result.get("decision") or {}).get("system") or {}).get("quota_windows"))
        out = [w for w in windows if isinstance(w, dict)] if isinstance(windows, list) else []
        if cache_key is not None and cache_key == economy_key():
            with _ACCOUNTS_CACHE_LOCK:
                if generation == _CACHE_GENERATION:
                    _ECONOMY_CACHE = (cache_key, time.monotonic(), list(out))
        return out
    except Exception:
        return []


def score_overview(*, include_reference: bool = True) -> dict:
    """The scoring page's data: the four categories (facets, boards, data dates, panel targets, coverage, continuity) and
    every model's category scores, read the way the router reads them (local manual scores included)."""
    modules()
    import axis_scores
    import score_overview as overview
    accounts, models = _public_overlaid_models()
    meta = accounts.get("_five_axis") or {}
    targets = meta.get("targets") or {}
    # Derived views live on the exact models entry, never on a stamp taken after loading it.
    # Replacing or clearing that entry also detaches any in-flight writers to its views.
    cached = _PUBLIC_MODELS_CACHE
    views = cached[3] if cached is not None and cached[1] is accounts and cached[2] is models else {}
    language = i18n.get_language()
    if (language, 'rows') in views:
        rows = list(views[language, 'rows'])
    else:
        rows = overview.model_rows(models, targets, model_label)
        if language == i18n.get_language():
            views[language, 'rows'] = list(rows)
    if not include_reference:
        # Dragging and saving scores need no live quota or dispatch history.
        return {"models": rows}
    if (language, 'categories') in views:
        categories = copy.deepcopy(views[language, 'categories'])
    else:
        data = axis_scores.load_five_axis(axis_scores.five_axis_config(accounts.get("scoring")).get("path"))
        categories = overview.category_overview(data, models)
        if language == i18n.get_language():
            views[language, 'categories'] = copy.deepcopy(categories)
    return {"generated_at": meta.get("generated_at"), "anchor": meta.get("anchor"), "panel_n": meta.get("panel_n"),
            "demand_grid_n": overview.demand_grid_n(), "economy_windows": live_economy_windows(),
            "targets": targets, "categories": categories,
            "models": rows}


def _writable_score_row(model):
    modules()
    import user_scores
    accounts = _cached_accounts()
    key = user_scores.score_key_for_row(model, accounts)
    if key is None:
        # The row's own id is a name its maker moved and no declared name reaches the row.
        raise ValueError(_tr("{0} 没有可写评分的名字：这个名字现在指 {1}").format(
            model, user_scores.resolve_model_key(model, accounts)))
    return key, accounts


def save_model_scores(model: str, levels: dict) -> str:
    if len(levels) == 1:
        target, level = next(iter(levels.items()))
        return set_manual_score(model, target, level)
    key, accounts = _writable_score_row(model)
    import user_scores
    user_scores.set_local_scores(key, levels, accounts=accounts)
    _invalidate_score_caches()
    return _tr("已为 {0} 保存 {1} 项本机评分").format(model_label(model), len(levels))


def set_manual_score(model: str, target: str, level: float) -> str:
    key, accounts = _writable_score_row(model)
    import user_scores
    result = user_scores.set_score(key, target, level, accounts=accounts)
    _invalidate_score_caches()
    return _tr("已为 {0} 的 {1} 写入本机评分 {2}").format(result["model"], result["target"], result["entry"]["level"])


def clear_manual_score(model: str, target: str) -> str:
    """Clear a local manual score, through the same writer as `agentcompass score clear` (never the public file)."""
    model, accounts = _writable_score_row(model)
    import user_scores
    result = user_scores.clear_score(model, target, accounts=accounts)
    _invalidate_score_caches()
    if "." not in target and result["removed"] == 0:
        local = user_scores.list_scores(model, scope="local").get("local") or {}
        remaining = sorted({k for entries in local.values() if isinstance(entries, dict)
                            for k in entries if k.startswith(f"{target}.")})
        if remaining:
            return _tr("未设置整个类别的本机评分（已清除 0 条）；子维度本机评分仍保留：{0}").format(", ".join(remaining))
    return _tr("已清除 {0} 条本机评分").format(result["removed"])


# ---------- quota and workers ----------

def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def account_badge(name: str, inventory_row: dict | None, plugin_config: dict, policy) -> tuple[str, str]:
    """(text, colour kind) of an account's status."""
    modules()
    import host_policy
    row = inventory_row or {}
    plugin_id = {"dot": "dot2api"}.get(name)
    plugin_entry = (plugin_config or {}).get(plugin_id) if plugin_id and isinstance(plugin_config, dict) else None
    if isinstance(plugin_entry, dict) and plugin_entry.get("enabled") is False:
        return _tr("托管服务已关闭"), "idle"
    if row.get("reason") == "plugin_disabled_in_agentcompass":
        if isinstance(plugin_entry, dict) and plugin_entry.get("enabled") is True:
            return _tr("已启用，等待刷新"), "idle"
        return _tr("托管服务已关闭"), "idle"
    if not host_policy.account_allowed(policy, name):
        if row.get('billing') in ('metered', 'unknown'):
            return _tr('仅手动使用'), 'idle'
        return _tr("不参与自动派发"), "idle"
    status = row.get("status")
    if status == 'quota_exhausted':
        return _tr('额度已耗尽，等待刷新恢复'), 'warn'
    if status == 'plan_inactive':
        reason = str(row.get('reason') or status)
        retry_at = row.get('plan_inactive_retry_at')
        if retry_at and 'auto-retry at' not in reason:
            reason = f'{reason} (auto-retry at {retry_at})'
        return _tr('套餐失效，已排除派发：{0}').format(reason), 'warn'
    if status == 'auth_failed':
        return _tr('登录被拒绝，已排除派发：{0}').format(row.get('reason') or status), 'warn'
    if status == 'surface_failing':
        return _tr('网页端不可用，已排除派发：{0}').format(row.get('reason') or status), 'warn'
    if status == 'agy_account_flapping':
        return _tr('账号来回切换，已排除派发：{0}（关闭仍登录另一个 Google 账号的 agy 会话，再用目标账号登录一次）').format(row.get('reason') or status), 'warn'
    if status == 'usage_failing':
        last = read_time_text(row.get('last_success_at'))
        text = _tr('读数失败，已排除派发：{0}（上次成功 {1}）') if row.get('usage_excluded') else _tr('读数失败：{0}（上次成功 {1}）')
        return text.format(row.get('reason') or status, last), 'warn'
    if status == "ready":
        return _tr("就绪"), "ok"
    if status is None:
        return _tr("未发现"), "idle"
    return _tr('已暂停：{0}').format(f"{row.get('reason') or status}"), "warn"



def login_recovery() -> str:
    return _tr('请在提供方自己的 CLI 或应用中重新登录，再刷新额度')


def account_exclusion_recovery(row: dict | None) -> str | None:
    """The short next step of an account-level health exclusion, shown beside its badge."""
    status = (row or {}).get('status')
    if status == 'auth_failed':
        return _tr('请重新登录 CLI 并刷新额度')
    if status == 'plan_inactive':
        return _tr('请检查订阅状态并刷新额度')
    if status in ('usage_failing', 'quota_exhausted'):
        return _tr('请刷新额度并检查提供方状态')
    return None


def account_exclusion_hover(row: dict | None) -> str:
    """Where the fix of an account-level exclusion is made, when the short next step does not say: hover text."""
    status = (row or {}).get('status')
    if status == 'auth_failed':
        return login_recovery()
    if status == 'usage_failing':
        return _tr('请检查提供方状态；若登录已失效，请在提供方自己的 CLI 或应用中重新登录')
    return ""

def read_time_text(value) -> str:
    """A reading's time in local time; '从未' when there has been no good reading."""
    moment = _iso_datetime(value)
    return moment.astimezone().strftime('%m-%d %H:%M') if moment else _tr('从未')


def metered_spent_text(usage_row: dict) -> str:
    """Spent-first dollar label for a metered USD reading. Empty for any other account."""
    if not isinstance(usage_row, dict) or usage_row.get("backend_kind") != "metered_usd":
        return ""
    details = usage_row.get("usage_details") if isinstance(usage_row.get("usage_details"), dict) else {}
    if details.get("query") == "no_permission":
        return ""
    spent = details.get("spent_usd")
    if isinstance(spent, (int, float)) and not isinstance(spent, bool):
        import usage_core
        spent_text = usage_core.format_usd_amount(float(spent))
        budget = details.get("budget_usd")
        if isinstance(budget, (int, float)) and not isinstance(budget, bool) and budget > 0:
            return _tr("已用 {0} / {1}").format(spent_text, usage_core.format_usd_amount(float(budget)))
        return _tr("已用 {0}").format(spent_text)
    summary = usage_row.get("summary")
    return summary if isinstance(summary, str) else ""


def metered_usage_hover(usage_row: dict) -> str:
    """Hover for a metered USD miss. A spend number has no extra hover."""
    if not isinstance(usage_row, dict):
        return ""
    details = usage_row.get("usage_details") if isinstance(usage_row.get("usage_details"), dict) else {}
    if usage_row.get("backend_kind") != "metered_usd" and details.get("kind") != "metered_usd":
        return ""
    if details.get("query") == "no_permission":
        return _tr("无查询权限")
    if details.get("query") == "failed":
        reason = details.get("read_error")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
    return ""


def countdown(seconds) -> str:
    if not isinstance(seconds, (int, float)):
        return "—"
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return _tr('{0}天{1}小时').format(f'{days}', f'{hours}')
    if hours:
        return _tr('{0}小时{1}分').format(f'{hours}', f'{minutes:02d}')
    return _tr('{0}分').format(f'{minutes}')


def _iso_datetime(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def pool_member_rows(members, now: datetime) -> list[dict]:
    """A Magpie pool's accounts as the hover reads them: per window what is left and when it resets.

    A reading taken before a reset that has since passed counts as refilled (left 100%), as the pooled bar does."""
    rows = []
    for member in members if isinstance(members, list) else ():
        if not isinstance(member, dict):
            continue
        read = _iso_datetime(member.get("read_at"))
        windows = {}
        for wid, window in (member.get("windows") or {}).items() if isinstance(member.get("windows"), dict) else ():
            if not isinstance(window, dict) or not isinstance(window.get("used_pct"), (int, float)):
                continue
            reset = _iso_datetime(window.get("resets_at"))
            refilled = bool(read and reset and read < reset <= now)
            used = 0.0 if refilled else max(0.0, min(100.0, float(window["used_pct"])))
            windows[wid] = {"used_pct": used, "refilled": refilled,
                            "reset_seconds": (reset - now).total_seconds() if reset and reset > now else None}
        rows.append({"label": member.get("label") or "—", "plan": member.get("plan"),
                     "counted": member.get("counted", True) is not False,
                     "age_seconds": (now - read).total_seconds() if read else None, "windows": windows})
    return rows


def pool_next_refill_seconds(rows: list[dict], wid: str) -> float | None:
    """Seconds until a pool window's soonest counted member resets, regardless of how much it spent."""
    counted = [w for r in rows if r["counted"] and isinstance(w := r["windows"].get(wid), dict)]
    pending = [w["reset_seconds"] for w in counted if w["reset_seconds"] is not None]
    return min(pending) if len(counted) > 1 and pending else None


def signed_out(row: dict | None) -> bool:
    """A Claude/Codex slot whose login discovery can check but found none (installed CLI, template entry)."""
    if not isinstance(row, dict) or row.get("family") not in ("claude", "codex"):
        return False
    return not (row.get("identity") or row.get("credential_key"))


def capacity_price_error() -> str | None:
    """The named price error of the last usage-statistics pass (capacity.json `price_error`), or None."""
    return _read_json(STATE_DIR / "capacity.json").get("price_error")


def account_cards() -> list[dict]:
    global _ACCOUNT_CARDS_CACHE
    modules()
    import account_fleet
    import account_state
    import axis_scores
    import host_policy
    import quota_economy
    import quota_pools
    import provider_inventory
    import usage_reading

    generation = _CACHE_GENERATION
    try:
        policy = host_policy.load_policy()
    except Exception:
        policy = None
    config = plugins.load()
    load_fn = getattr(account_fleet, "load_accounts", None)
    snap_fn = getattr(usage_reading, "usage_snapshot", None)
    pol_fn = getattr(host_policy, "load_policy", None)
    plug_fn = getattr(plugins, "load", None)
    can_cache = (
        not hasattr(load_fn, "_mock_name") and getattr(load_fn, "__module__", "") == "account_fleet"
        and not hasattr(snap_fn, "_mock_name") and getattr(snap_fn, "__module__", "") == "usage_reading"
        and not hasattr(pol_fn, "_mock_name") and getattr(pol_fn, "__module__", "") == "host_policy"
        and not hasattr(plug_fn, "_mock_name") and getattr(plug_fn, "__module__", "") == "plugins"
    )

    def card_inputs():
        fp = _accounts_fingerprint()
        if fp is None:
            return None
        return (fp, _file_stamp(STATE_DIR / "capacity.json"), _file_stamp(STATE_DIR / "venice-usage.json"),
                _file_stamp(STATE_DIR / "rate-limits.json"), _dispatch_db_stamp(STATE_DIR / "dispatch.sqlite3"),
                repr(policy), repr(config), i18n.get_language())

    cards_key = card_inputs() if can_cache else None
    cached_cards = _ACCOUNT_CARDS_CACHE
    if (cards_key is not None and cached_cards is not None and cached_cards[0] == cards_key
            and time.monotonic() - cached_cards[1] < 1.5):
        return copy.deepcopy(cached_cards[2])

    now = now_utc()
    accounts = _cached_overlaid_accounts()
    inventory = accounts.get("_discovery") if isinstance(accounts.get("_discovery"), dict) else provider_inventory.current(read_only=True)
    sources = provider_inventory.quota_sources(accounts)
    if getattr(usage_reading.usage_snapshot, "__module__", "") == "usage_reading" and not hasattr(usage_reading.usage_snapshot, "_mock_name"):
        usage = usage_reading.usage_snapshot(None, None, now, quota_sources=sources, inventory=inventory)
    else:
        usage = usage_reading.usage_snapshot(None, None, now)
    # A free allowance's current period, read from local spend, is its window's reading as in a plan.
    usage = axis_scores.with_local_readings(usage, accounts, now)
    capacity = _read_json(STATE_DIR / "capacity.json")
    observed = capacity.get("observed") or {}
    import venice_usage
    api_usage = _read_json(STATE_DIR / 'venice-usage.json')
    cards = []
    inv_accounts = inventory.get("accounts") or {}
    acc_table = accounts.get("accounts") or {}
    # An account drawing on another's quota (fleet `quota_sources`) shows as that pool's one card;
    # accounts out of automatic routing (`allowed_accounts`) mark the card rather than hiding its usage.
    members: dict[str, list[str]] = {}
    for member, source in sources.items():
        members.setdefault(source, []).append(member)

    def pool_allowed(name):
        return any(host_policy.account_allowed(policy, n) for n in (name, *members.get(name, ())))
    ordered = card_order([*inv_accounts.keys(), *acc_table.keys()], inv_accounts)
    names = [
        n for n in ordered
        if n in acc_table and n not in sources
        and not signed_out(inv_accounts.get(n)) and not (
            (inv_accounts.get(n) or {}).get("quota_account") not in (None, n)
            and not (acc_table.get(n) or {}).get("bundles")
        )
    ]
    reservations = pool_reservations(accounts=accounts, now=now, usage=usage)
    retry_holds = provider_retry_holds()
    live_doc = live_model_state(accounts)
    try:
        priority = router_priority.targets(accounts)
    except Exception:
        priority = []
    for name in names:
        spec = acc_table.get(name) or {}
        row = inv_accounts.get(name)
        usage_row = (usage.get("accounts") or {}).get(name) or {}
        metered_usd = usage_row.get("backend_kind") == "metered_usd" or spec.get("backend_kind") == "metered_usd"
        usage_details = usage_row.get("usage_details") if isinstance(usage_row.get("usage_details"), dict) else {}
        no_permission = metered_usd and usage_details.get("query") == "no_permission"
        if (
            isinstance(row, dict)
            and row.get("status") == "ready"
            and usage_row.get("available") is False
            and not no_permission
        ):
            row = {
                **row,
                "status": "usage_failing",
                "reason": usage_row.get("error") or row.get("reason") or _tr("额度接口暂不可用"),
                "last_success_at": row.get("last_success_at") or usage_row.get("fetched_at"),
            }
        # Quota visibility belongs to the pool; mark blocked only when every pool member is excluded from dispatch.
        text, kind = account_badge(name, row, config, None if pool_allowed(name) else policy)
        held = retry_hold_text(retry_holds, name)
        if held and kind != "idle":   # an idle badge already says why the account takes no work
            text, kind = (held if kind == "ok" else f"{text}；{held}"), "warn"
        else:
            held = None
        live_note = live_model_hold_text(live_doc, name, spec)
        if live_note and kind != "idle":
            text, kind = (live_note if kind == "ok" else f"{text}；{live_note}"), "warn"
        status = (row or {}).get("status")
        reading_failed = status in ("usage_failing", "plan_inactive", "auth_failed") or bool((row or {}).get("usage_read_failed"))
        windows = []
        latched = set((row or {}).get("exhausted_windows") or ())  # Only these windows are latched out.
        member_rows = pool_member_rows(usage_row.get("pool_members"), now)
        spent_text = "" if no_permission else (metered_spent_text(usage_row) if metered_usd else "")
        usage_hover = metered_usage_hover(usage_row) if metered_usd else ""
        assumed = []    # windows routing prices on an assumed renewal (quota_pools.renewed_after_reset)
        for window in usage_row.get("windows") or []:
            wid = window.get("id")
            c_wid = quota_pools.canonical_window_id(spec, wid)
            wspec = (spec.get("windows") or {}).get(c_wid) or {}
            hours = wspec.get("hours")
            reset_passed = window.get("reset_time_passed") is True
            is_latched = status == 'quota_exhausted' or wid in latched or c_wid in latched
            cap = quota_economy.capacity_usd(spec, c_wid) if spec else None
            remaining = window.get("remaining_pct_before_reset")
            if reset_passed:
                # The reading predates the reset: the window refilled, pending a new reading.
                remaining = None  # A passed reset is not a fresh quota observation.
            elif remaining is None:
                remaining = window.get("observed_remaining_pct")
            if is_latched:
                remaining = 0.0  # Explicit upstream exhaustion outranks an older positive cache.
            elif cap is not None and (
                quota_pools.cycle_observation(wspec, window, usage_row, now, read_failed_ok=True) or {}
            ).get("assumed_renewal") is True:
                assumed.append(wid)
            acct_obs = observed.get(name) or {}
            rates = acct_obs.get(wid) or acct_obs.get(c_wid) or {}
            res = reservations.get((name, wid)) or reservations.get((name, c_wid)) or {}
            # A pool counts down to its soonest counted member's reset; each account's own reset is on the hover.
            refill = None if reset_passed else pool_next_refill_seconds(member_rows, wid)
            windows.append({
                "id": wid, "hours": None if metered_usd else hours, "remaining_pct": remaining,
                "used_pct": window.get("used_pct"),
                "accounts": window.get("accounts") or 1,
                "remaining_usd": None if metered_usd else (round(cap * remaining / 100, 1) if cap and remaining is not None else None),
                "reserved_pct": res.get("pct", 0.0), "reserved_usd": res.get("usd", 0.0),
                "reserved_workers": list(res.get("workers") or ()),
                "rate_3h": rates.get("pct_per_hour_3h"), "rate_24h": rates.get("pct_per_hour_24h"),
                "reset_in": "" if metered_usd else (_tr("已重置") if reset_passed else countdown(
                    refill if refill is not None else window.get("seconds_until_reset"))),
                **({"metered_usd": True, "spent_text": spent_text} if metered_usd else {}),
                "stale": reset_passed or usage_row.get("status") != "fresh" or reading_failed})
        if spec.get("capacity_unpublished"):
            # A free allowance the vendor sizes nowhere: its capacity is the larger of this machine's observation and the
            # shipped measurement (both lower bounds), either alone, else unknown (axis_scores.free_allowance_period); a latch shows as the window at 0 until its
            # end. The details are hover text, not card prose.
            usage_hover = _tr("供应商未公布额度上限：上限取本机最近一次限额报错前的花费与出厂实测值中较大的一个（两者都是下界）；两者都没有时不参与自动路由，点名可用")
            if spec.get("local_spend_unreadable"):
                # The store its spend is read from failed: the reading is a lower bound and the pool still routes on it.
                usage_hover += "\n" + _tr("本机 opencode.db 无法读取（{0}）：本期消耗按下界计，仍参与路由").format(spec["local_spend_unreadable"])
            reset_at = quota_pools.parse_time((row or {}).get("exhausted_resets_at"))
            for wid in sorted(latched - {w["id"] for w in windows}):
                windows.append({
                    "id": wid, "hours": None, "remaining_pct": 0.0, "used_pct": 100.0, "accounts": 1,
                    "remaining_usd": None, "reserved_pct": 0.0, "reserved_usd": 0.0, "reserved_workers": [],
                    "rate_3h": None, "rate_24h": None,
                    "reset_in": countdown((reset_at - now).total_seconds() if reset_at else None),
                    # The latch's end is the reset the provider stated, else the time it is re-probed (never a reset).
                    "reset_stated": bool((row or {}).get("exhausted_reset_stated")),
                    "stale": False})
        if assumed:
            # The card shows no number for these windows; routing counts them as renewed. Said on hover only.
            usage_hover = "\n".join(filter(None, [usage_hover, _tr(
                "{0}：已过重置时间，用量页面的浏览器没在运行，路由按已重置估算（不是读数；最近一次读数 {1}）").format(
                    "、".join(assumed), read_time_text(usage_row.get("fetched_at")))]))
        bundle_pills = []
        for bid, bspec in (spec.get("bundles") or {}).items():
            b_prov = bspec.get("provider")
            if b_prov == "pi" and name != "pi":
                continue
            if b_prov and b_prov not in (name, "antigravity-resilient") and bspec.get("discovery_unavailable"):
                continue
            m_label = model_label(bspec.get("model") or bid)
            eff = bspec.get("effort")
            b_label = f"{m_label}·{eff}" if eff and eff not in ("high", "default") else m_label
            bundle_pills.append({"id": bid, "label": b_label, "enabled": not bool(bspec.get("disabled"))})
        fetched_at = usage_row.get("fetched_at") or (row or {}).get("last_success_at")
        usage_status = (
            'quota_exhausted' if status == 'quota_exhausted'
            else 'stale' if reading_failed and usage_row.get("status") == "fresh"
            else usage_row.get("status")
        )
        free_unknown = bool(spec.get("capacity_unknown") and spec.get("five_axis_free_pool"))
        plan_unknown_reason = (
            str(spec["plan_unknown_reason"]).strip()
            if isinstance(spec.get("plan_unknown_reason"), str) and spec["plan_unknown_reason"].strip()
            else str(spec["plan_unknown"]).strip()
            if not spec.get("plan_priced_as") and isinstance(spec.get("plan_unknown"), str) and spec["plan_unknown"].strip()
            else None
        )
        plan_mode_b = bool(spec.get("capacity_unknown") and plan_unknown_reason and not free_unknown)
        raw_local = spec.get("local_spend_usd")
        local_spend = (raw_local if isinstance(raw_local, dict)
                       else {"used_usd": float(raw_local), "tokens": int(spec.get("local_spend_tokens") or 0),
                             "source": spec.get("local_spend_source") or "opencode.db"}
                       if isinstance(raw_local, (int, float)) and not isinstance(raw_local, bool) else None)
        # No tier was read (the reading failed or reported none), or a tier was read that no plan template sizes.
        plan_gap_text = (_tr("套餐无额度数据，不参与自动路由：{0}") if account_state.plan_reported((row or {}).get("plan"))
                         else _tr("套餐读取失败，不参与自动路由：{0}")).format(plan_unknown_reason)
        if free_unknown and kind == "ok":
            text, kind = _tr("额度上限未知（不参与自动路由）"), "warn"
        elif plan_mode_b and kind != "idle":
            text, kind = (plan_gap_text if kind == "ok" else f"{text}；{plan_gap_text}"), "warn"
        free_note = (
            _tr("额度上限未知，不参与自动路由；本地累计消耗下界 U ≥ ${0:.2f}（{1:,} tokens，{2}）").format(
                float(local_spend["used_usd"]), int(local_spend.get("tokens") or 0), local_spend.get("source") or "opencode.db")
            if free_unknown and local_spend and local_spend.get("used_usd") is not None else
            _tr("额度上限未知，不参与自动路由")
            if free_unknown else
            plan_gap_text if plan_mode_b else None
        )
        credits_details = usage_row.get("usage_details") if isinstance(usage_row.get("usage_details"), dict) else None
        credits_note = None
        if credits_details and credits_details.get("kind") == "codex_credits" and credits_details.get("has_credits"):
            if usage_reading.extra_credits_available(usage_row):
                bal = usage_reading.extra_credits_balance_text(usage_row)
                credits_note = (
                    _tr("额外额度：无限（订阅耗尽时可点名/兜底）")
                    if bal == "unlimited"
                    else _tr("额外额度：{0} credits（订阅耗尽时可点名/兜底）").format(bal or "?")
                )
            elif (usage_row.get("available") is False or usage_row.get("stale") is True
                  or usage_row.get("status") not in (None, "fresh")):
                credits_note = _tr("额外额度读数已陈旧或不可用（路由不放行）")
            else:
                credits_note = _tr("额外额度不可用（已达上限或余额为 0）")
        cards.append({"account": name, "label": spec.get("label") or account_label(name, account_family(name, row)),
                      "badge": text, "kind": kind,
                      "status": status, "status_reason": (row or {}).get("reason"), "retry_hold": bool(held),
                      "retry_clearable": bool(held) and retry_clearable(retry_holds, name),
                      "retry_clear_pool": retry_clear_pool(retry_holds, name) if held else None,
                      "last_success_at": (row or {}).get("last_success_at"),
                      "fetched_at": fetched_at,
                      # When the reading this card shows was taken, if it is a good one: the collector's, else the
                      # Venice balance's. A refresh mark on the card ends at a later one (panel_quota).
                      "read_ok_at": fetched_at if usage_status == "fresh" else
                          api_usage.get("fetched_at") if name in ('omp', 'dsh') and api_usage.get("available") else None,
                      "plan": (row or {}).get("plan") or spec.get("plan"),
                      "usage_status": usage_status,
                      "usage_age_seconds": usage_row.get("observation_age_seconds"),
                      "pool_members": member_rows,
                      **({"capacity_unknown": True} if spec.get("capacity_unknown") else {}),
                      **({"plan_unknown_reason": plan_unknown_reason} if plan_mode_b else {}),
                      **({"local_spend_usd": local_spend} if local_spend else {}),
                      "usage_note": venice_usage.note(api_usage) if name in ('omp', 'dsh') else
                          free_note if free_note is not None else
                          credits_note if credits_note is not None else
                          None if no_permission else
                          spent_text if metered_usd and not windows else
                          _tr("API 余额未提供，非无限额度") if spec.get('billing') == 'metered' and not windows else None,
                      "usage_hover": usage_hover,
                      "login_recovery": login_recovery() if status == "auth_failed" else None,
                      "windows": windows, "bundles": bundle_pills,
                      "host_enabled": bool(pool_allowed(name)),
                      "verified": bool(spec.get("verified", True)),
                      "refreshable": name in ('omp', 'dsh') or bool(usage_providers([name], accounts)),
                      "priority_targets": [(t["account"], t["model"], t["label"]) for t in priority if t["account"] == name]})
    if cards_key is not None and cards_key == card_inputs():
        with _ACCOUNTS_CACHE_LOCK:
            if generation == _CACHE_GENERATION:
                _ACCOUNT_CARDS_CACHE = (cards_key, time.monotonic(), copy.deepcopy(cards))
    return cards


def pool_reservations(db: Path | None = None, accounts: dict | None = None,
                      now: datetime | None = None, usage: dict | None = None) -> dict[tuple[str, str], dict]:
    """Read-only current-cycle in-flight reservations from the same split as allocation."""
    modules()
    import quota_economy
    import quota_pools
    import usage_reading
    now = now or now_utc()
    accounts = accounts or _cached_accounts()
    scoring = accounts.get("scoring") or {}
    acc_table = accounts.get("accounts") or {}
    rows = _live_dispatch_rows(db or STATE_DIR / "dispatch.sqlite3")
    records = []
    seen = set()
    for r in rows:
        did = r.get("dispatch_id")
        if not did or did in seen or r.get("state") not in LIVE_DISPATCH:
            continue
        expiry = quota_pools.parse_time(r.get("lease_until"))
        if expiry is None or expiry <= now:
            continue
        seen.add(did)
        bundle = dict(r.get("bundle") or {})
        if not bundle.get("bundle_id") and bundle.get("id"):
            bundle["bundle_id"] = bundle["id"]
        records.append({
            "stage": "dispatch",
            "dispatch_id": did,
            "state": r.get("state"),
            "at": r.get("created_at"),
            "lease_until": r.get("lease_until"),
            "choice": bundle.get("bundle_id") or bundle.get("id"),
            "bundle": bundle,
            "expected_usd": r.get("expected_usd"),
            "expected_hours": r.get("expected_hours"),
            "agent_id": r.get("agent_id"),
            "title": (r.get("request") or {}).get("title") or r.get("task_id") or "",
        })
    result: dict[tuple[str, str], dict] = {}
    if not records:
        return result
    usage = usage if usage is not None else usage_reading.usage_snapshot(None, None, now)
    for account, spec in acc_table.items():
        if not isinstance(spec, dict):
            continue
        for wid, wspec in (spec.get("windows") or {}).items():
            if not isinstance(wspec, dict):
                continue
            c_wid = quota_pools.canonical_window_id(spec, wid)
            cap_usd = quota_economy.capacity_usd(spec, c_wid)
            if not cap_usd or cap_usd <= 0:
                continue
            pool_workers = []
            total_usd = 0.0
            usage_row = (usage.get("accounts") or {}).get(account) or {}
            observed = next((w for w in quota_pools.turn_windows(spec, usage_row.get("windows", []))
                             if quota_pools.canonical_window_id(spec, w.get("id")) == c_wid), None)
            observed = quota_pools.cycle_observation(wspec, observed, usage_row, now, read_failed_ok=True)
            account_stale = usage_row.get("status") == "stale" or usage_row.get("stale") is True
            state = quota_pools.window_state(c_wid, wspec, observed, spec, now, scoring.get("short_window_hours", 24),
                                             account_stale=account_stale)
            by_dispatch = {}
            quota_pools.inflight_reservations(account, spec, c_wid, wspec, state, cap_usd, records,
                                              accounts, scoring, now, dispatch_reserves=by_dispatch)
            for rec in records:
                bundle = rec["bundle"]
                usd = by_dispatch.get(rec["dispatch_id"], {}).get(0, 0.0)
                if usd > 0:
                    total_usd += usd
                    pct = round(100.0 * usd / cap_usd, 2)
                    short_id = (rec.get("agent_id") or rec.get("dispatch_id") or "")[:8]
                    b_name = bundle.get("bundle_id") or bundle.get("id") or model_label(bundle.get("model") or "—")
                    pool_workers.append({
                        "dispatch_id": rec["dispatch_id"],
                        "agent_id": short_id,
                        "bundle": b_name,
                        "usd": round(usd, 2),
                        "pct": pct,
                        "title": rec.get("title") or "",
                    })
            if total_usd > 0:
                entry = {
                    "pct": round(100.0 * total_usd / cap_usd, 2),
                    "usd": round(total_usd, 2),
                    "workers": pool_workers,
                }
                result[(account, wid)] = entry
                result[(account, c_wid)] = entry
    return result


def usage_providers(names, accounts: dict | None = None) -> list[str]:
    """Collector provider IDs for these accounts: a pooled account reads its source, by discovered family."""
    modules()   # installs the skill scripts path before provider_inventory is imported
    import host_policy
    import provider_inventory
    if accounts is None:
        accounts = _cached_accounts()
    rows = ((accounts.get("_discovery") or {}).get("accounts") or {})
    sources = provider_inventory.quota_sources(accounts)
    result = []
    for name in names:
        source = sources.get(name, name)
        row = rows.get(source) or {}
        if row.get("family") in USAGE_FAMILIES or row.get("backend_kind") == "metered_usd":
            result.append(source)
    result = list(dict.fromkeys(result))
    try:
        policy = host_policy.load_policy()
    except Exception:
        policy = None
    if isinstance(policy, dict) and "usage_providers" in policy:
        allowed = {sources.get(n, n) for n in host_policy.usage_providers(policy, [*names, *result])}
        result = [p for p in result if p in allowed]
    return result


def collect_usage_now(providers: list[str]):
    """Read these accounts now with the router's own collector (usage_core); Usage Float is not involved."""
    modules()   # installs the skill scripts path
    import usage_core
    return usage_core.fetch_all(providers, force=True)


def refresh_plan_tiers(names=None) -> None:
    """Read again, now, the plan tier that is otherwise looked up on an interval (Antigravity's, `antigravity_plan`):
    a refresh the user asks for does not wait for the interval. `names` limits it to those accounts."""
    modules()   # installs the skill scripts path
    rows = (_cached_accounts().get("_discovery") or {}).get("accounts") or {}
    if any(row.get("family") == "antigravity" for name, row in rows.items() if names is None or name in names):
        import antigravity_plan
        antigravity_plan.refresh(STATE_DIR)


def refresh_usage(accounts: list[str] | None = None, timeout: float = 130) -> str:
    """Re-read the requested accounts; return the summary for command-line callers."""
    return refresh_usage_result(accounts)[0]


def refresh_usage_result(accounts: list[str] | None = None) -> tuple[str, dict[str, dict]]:
    """Re-read usage; return a summary and, by quota source, what a read that gave no new reading leaves on its card:
    `failed` (a read was tried and did not succeed; false when the collector is waiting), `state` (the card's short
    state) and `hover` (the collector's reason when it states one, and the next step).

    A settled answer is neither: a key without query permission is what its card already says. An error that is not
    a provider's answer is raised, not turned into a failed read."""
    if accounts is None:
        accounts = [c["account"] for c in account_cards() if c.get("refreshable")]
    providers = usage_providers(accounts)
    api_accounts = [name for name in accounts if name in ('omp', 'dsh')]
    if not providers and not api_accounts:
        return _tr("该账号没有可刷新的额度来源"), {}
    left = {}
    read_failure = _tr('无法读取额度，请检查提供方状态')

    def failed(reason, step):
        return {"failed": True, "state": _tr('刷新失败'), "hover": f"{reason}\n{step}" if reason else step}
    if api_accounts:
        import venice_usage
        api_result = venice_usage.refresh(STATE_DIR) or {}
        if not api_result.get('available'):
            left.update(dict.fromkeys(api_accounts, failed(venice_usage.note(api_result), read_failure)))
    if providers:
        refresh_plan_tiers({*accounts, *providers})
        import account_state
        import usage_core
        for item in collect_usage_now(providers):
            if item.provider_id not in providers or not item.error:
                continue
            if item.waiting:
                left[item.provider_id] = {"failed": False, "state": item.error, "hover": item.error}
                continue
            # A rejection describes this read, not the launch credential's identity. Discovery owns auth_failed.
            rejected = (not account_state.error_means_inactive(item.error_code, item.error_status)
                        and account_state.usage_refused_credentials(
                            {"error_status": item.error_status, "error_code": item.error_code}))
            left[item.provider_id] = failed(usage_core.stated_reason(item), login_recovery() if rejected else read_failure)
    unread = [name for name, mark in left.items() if mark["failed"]]
    if unread:
        return _tr('刷新额度失败：{0}').format("、".join(account_label(name) for name in unread)), left
    read = [name for name in providers if name not in left]
    if read:
        return _tr('已刷新额度：{0}').format("、".join(account_label(name) for name in read)), left
    if left:
        return " · ".join(f"{account_label(name)} {mark['state']}" for name, mark in left.items()), left
    return _tr('已刷新 Venice API 余额'), left


LIVE_DISPATCH = ("prepared", "launching", "launched", "started")
RECENT_WORKER_SECONDS = 6 * 3600
AGENT_SCAN_SECONDS = 3 * 86400
_WORKER_SESSION_CACHE: dict[str, tuple[tuple, float, dict]] = {}
_DISPATCH_ROWS_CACHE: dict[str, tuple[tuple, list[dict]]] = {}


def _dispatch_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    key = str(path)
    stamp = _dispatch_db_stamp(path)
    if stamp is not None:
        cached = _DISPATCH_ROWS_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = [json.loads(data) for (data,) in connection.execute("SELECT data FROM dispatches")]
    except (sqlite3.Error, ValueError):
        return []
    finally:
        connection.close()
    if stamp is not None:
        _DISPATCH_ROWS_CACHE[key] = (stamp, rows)
    return rows


_ORIG_DISPATCH_ROWS = _dispatch_rows


def _live_dispatch_rows(path: Path) -> list[dict]:
    if _dispatch_rows is not _ORIG_DISPATCH_ROWS or hasattr(_dispatch_rows, "_mock_name"):
        return [r for r in _dispatch_rows(path) if r.get("state") in LIVE_DISPATCH]
    if not path.is_file():
        return []
    key = str(path)
    stamp = _dispatch_db_stamp(path)
    if stamp is not None:
        cached = _LIVE_DISPATCH_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        placeholders = ",".join("?" for _ in LIVE_DISPATCH)
        rows = [
            json.loads(data)
            for (data,) in connection.execute(
                f"SELECT data FROM dispatches WHERE json_extract(data, '$.state') IN ({placeholders})",
                LIVE_DISPATCH,
            )
        ]
    except (sqlite3.Error, ValueError):
        return []
    finally:
        connection.close()
    if stamp is not None:
        _LIVE_DISPATCH_CACHE[key] = (stamp, rows)
    return rows


def _dispatch_rows_for_agents(path: Path, agent_ids) -> dict[str, dict]:
    wanted = list(dict.fromkeys(aid for aid in agent_ids if aid))
    if not wanted or not path.is_file():
        return {}
    if _dispatch_rows is not _ORIG_DISPATCH_ROWS or hasattr(_dispatch_rows, "_mock_name"):
        wanted_set = set(wanted)
        return {row["agent_id"]: row for row in _dispatch_rows(path) if row.get("agent_id") in wanted_set}
    found: dict[str, dict] = {}
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for (data,) in connection.execute(
                f"SELECT data FROM dispatches WHERE json_extract(data, '$.agent_id') IN ({placeholders})",
                chunk,
            ):
                row = json.loads(data)
                aid = row.get("agent_id")
                if aid:
                    found[aid] = row
    except (sqlite3.Error, ValueError):
        return found
    finally:
        connection.close()
    return found


def _paseo_agents(agents_dir: Path) -> list[dict]:
    """Unarchived Paseo agent records touched in the last three days (older files are skipped by mtime)."""
    cutoff = time.time() - AGENT_SCAN_SECONDS
    docs = []
    try:
        with os.scandir(agents_dir) as top_entries:
            ws_dirs = [entry.path for entry in top_entries if entry.is_dir()]
    except OSError:
        return []
    for ws_dir in ws_dirs:
        try:
            with os.scandir(ws_dir) as entries:
                for entry in entries:
                    if not entry.name.endswith(".json") or not entry.is_file():
                        continue
                    if entry.stat().st_mtime < cutoff:
                        continue
                    doc = _read_json(Path(entry.path))
                    if doc.get("id") and not doc.get("archivedAt"):
                        docs.append(doc)
        except OSError:
            continue
    return docs


def rotation_limit(accounts: dict | None = None) -> int:
    """Configured historical-context rotation threshold (`scoring.rotate_after_carried_tokens`)."""
    modules()
    import account_fleet
    import worker_sessions
    if accounts is None:
        if (hasattr(getattr(account_fleet, "load_accounts", None), "_mock_name")
                or getattr(account_fleet.load_accounts, "__module__", "") != "account_fleet"):
            accounts = account_fleet.load_accounts()
        else:
            accounts = read_tuning()
    return worker_sessions.rotation_threshold(accounts)


def workers(db: Path | None = None, paseo_home: Path | None = None) -> list[dict]:
    """Live workers with their historical (uncompressed) context against the configured rotation limit.

    A dispatch row stays 'completed' after its first turn even when the worker is resumed, so the live Paseo agent
    records are read too: running / initializing agents, and dispatched workers active in the last six hours."""
    modules()
    import quota_pools
    import worker_sessions
    target_db = db or STATE_DIR / "dispatch.sqlite3"
    rows = _live_dispatch_rows(target_db)
    accounts = _cached_accounts()
    limit = rotation_limit(accounts)
    now = now_utc()
    by_agent = {row["agent_id"]: row for row in rows if row.get("agent_id")}
    live = {}
    for row in rows:
        if row.get("state") not in LIVE_DISPATCH:
            continue
        hard = quota_pools.parse_time(row.get("hard_until"))
        if hard is not None and hard <= now:
            continue
        live[row.get("agent_id") or row.get("dispatch_id") or id(row)] = (row, {})
    if db is None or paseo_home is not None:
        home = paseo_home or Path(os.environ.get("PASEO_HOME") or Path.home() / ".paseo")
        paseo_docs = _paseo_agents(home / "agents")
        missing_ids = [doc["id"] for doc in paseo_docs if doc.get("id") and doc["id"] not in by_agent]
        if missing_ids:
            by_agent.update(_dispatch_rows_for_agents(target_db, missing_ids))
        for doc in paseo_docs:
            agent, status = doc["id"], doc.get("lastStatus")
            dispatched = (doc.get("labels") or {}).get("router.dispatch_id") or agent in by_agent
            seen = quota_pools.parse_time(doc.get("lastActivityAt") or doc.get("updatedAt"))
            recent = seen is not None and (now - seen).total_seconds() <= RECENT_WORKER_SECONDS
            if status in ("running", "initializing") or (dispatched and recent and status != "closed"):
                live[agent] = (live.get(agent, (by_agent.get(agent) or {}, None))[0], doc)
    result = []
    for key, (row, doc) in live.items():
        agent = row.get("agent_id") or doc.get("id")
        status, dispatch_state = doc.get("lastStatus"), row.get("state")
        if status == "running" or dispatch_state == "started":
            state_text = _tr("运行中")
        elif status == "initializing" or dispatch_state in ("prepared", "launching", "launched"):
            state_text = _tr("启动中")
        else:
            state_text = _tr("近期待命")
        labels = doc.get("labels") or {}
        bundle = row.get("bundle") or {}
        model = bundle.get("model") or (doc.get("config") or {}).get("model") or (doc.get("runtimeInfo") or {}).get("model")
        owner = labels.get("router.account") or bundle.get("account") or doc.get("provider") or ""
        bundle_text = (labels.get("router.bundle_id") or bundle.get("bundle_id") or bundle.get("id")
                       or f"{account_label(owner)} · {model_label(model or '—')}")
        label = display_names.candidate_label({"model": bundle.get("model"), "effort": bundle.get("effort"), "id": bundle_text})
        title = (doc.get("title") or (row.get("request") or {}).get("title") or row.get("task_id") or "")[:60]
        if not agent:
            session = {}
        elif db is None and paseo_home is None:
            stamp = (doc.get("updatedAt"), doc.get("lastActivityAt"), status, dispatch_state)
            cached = _WORKER_SESSION_CACHE.get(agent)
            mono_now = time.monotonic()
            ttl = 2.0 if status in ("running", "initializing") or dispatch_state in LIVE_DISPATCH else 120.0
            if cached and cached[0] == stamp and mono_now - cached[1] < ttl:
                session = dict(cached[2])
            else:
                session = worker_sessions.session_state(agent)
                _WORKER_SESSION_CACHE[agent] = (stamp, mono_now, dict(session))
        else:
            session = worker_sessions.session_state(agent)
        result.append({"agent_id": agent, "title": title, "bundle": bundle_text, "label": label, "model": model, "state": state_text,
                       "started": doc.get("lastActivityAt") or doc.get("updatedAt") or row.get("started_at"),
                       "compacted_tokens": session.get("compacted_tokens"),
                       "context_tokens": session.get("context_tokens"),
                       "historical_tokens": worker_sessions.worker_historical_tokens(session), "limit": limit,
                       "telemetry": session.get("telemetry_status") or ("ok" if session else "unknown")})
    result.sort(key=lambda r: r["started"] or "", reverse=True)
    result.sort(key=lambda r: r["state"] == _tr("近期待命"))
    return result


# ---------- policy ----------

def overrides(now: datetime | None = None) -> list[dict]:
    modules()
    import quota_overrides
    import usage_reading
    now = now or now_utc()
    document = router_priority.read_document(quota_overrides.overrides_path())
    active_rows = [row for row in document["overrides"] if router_priority.active(row, now)]
    if not active_rows:
        return []
    accounts = _cached_accounts()
    usage = usage_reading.usage_snapshot(now=now)
    rows = []
    for row in active_rows:
        if quota_overrides.override_reset_landed(row, usage, accounts, now) or quota_overrides.override_depleted(row, usage, accounts):
            continue
        rows.append({"id": row["id"], "revision": router_priority.revision(row), "account": row.get("account"),
                     "model": row.get("model"), "boost": row.get("boost"),
                     "until": router_priority.stamp(quota_overrides.expected_reset_time(row) or row.get("until")),
                     "stop_on_reset": bool(row.get("stop_on_reset")), "intent": row.get("intent") or "",
                     **router_priority.countdown(row, now),
                     "label": f"{account_label(row.get('account'))}"
                              + (f" / {router_priority.model_label(row['model'], accounts, row.get('account'))}" if row.get("model") else "")})
    return rows


def menu_additions() -> list[dict]:
    """What the quick-priority menu can still take: every model `router_priority.menu_choices` offers that the menu
    does not show yet, as {account, model, text} in fleet order. Each is a model `change_priority_menu` accepts."""
    modules()
    import account_fleet
    load_fn = getattr(account_fleet, "load_accounts", None)
    if not hasattr(load_fn, "_mock_name") and getattr(load_fn, "__module__", "") == "account_fleet":
        accounts = _cached_accounts()
    else:
        accounts = account_fleet.load_accounts(read_only=True)
    shown = {(t["account"], t["model"]) for t in router_priority.targets(accounts)}
    return [{"account": t["account"], "model": t["model"],
             "text": f"{account_label(t['account'])} / {router_priority.model_label(t['model'], accounts, t['account'])}"}
            for t in router_priority.menu_choices(accounts) if (t["account"], t["model"]) not in shown]


def change_priority_menu(add: tuple[str, str] | None = None, remove: tuple[str, str] | None = None) -> str:
    """Add or remove one (account, model) of the user's quick-priority menu (`priority_targets` of
    accounts-override.json; the tray menu and the panel's one-click buttons show it). The first change starts from the
    entries shown now, so the menu the user edits is the one they see. After that the user's list is edited entry by
    entry: one that shows nothing now (its account or model is switched off) and an entry's own label stay."""
    modules()
    import account_fleet
    accounts = account_fleet.load_accounts()
    entries = [(t["account"], t["model"]) for t in router_priority.targets(accounts)]

    def shows(entry) -> tuple[str, str] | None:
        found = router_priority.targets(accounts, [entry]) if isinstance(entry, dict) else []
        return (found[0]["account"], found[0]["model"]) if found else None
    if add is not None:
        account, model = add
        found = router_priority.targets(accounts, [{"account": account, "model": model}]) if model else []
        if not found:
            return _tr("不能加入快捷菜单：需要一个具体模型，且账号参与自动派发、模型已勾选、有按天或更长的额度窗口")
        pair = (found[0]["account"], found[0]["model"])
        if pair in entries:
            return _tr("快捷菜单里已有 {0}").format(found[0]["label"])
        message = _tr("已加入快捷菜单：{0}").format(found[0]["label"])

        def change(kept: list) -> list:
            return [*kept, {"account": pair[0], "model": pair[1]}]
    elif remove is not None and tuple(remove) in entries:
        message = _tr("已从快捷菜单移除")

        def change(kept: list) -> list:
            return [entry for entry in kept if shows(entry) != tuple(remove)]
    else:
        return _tr("快捷菜单没有变化")

    def shown_now() -> list:
        """What the first change starts from: the shipped entries that show now, as shipped (an entry's label stays)."""
        kept, pairs = [], []
        for entry in accounts.get("priority_targets") or ():
            pair = shows(entry)
            if pair is not None and pair not in pairs:
                pairs.append(pair)
                kept.append(dict(entry))
        return kept

    def write(document: dict) -> None:
        stored = document.get("priority_targets")
        document["priority_targets"] = change(list(stored) if isinstance(stored, list) else shown_now())
    _edit_preferences(write)
    return message


def host_policy_state() -> dict:
    """{'path', 'explicit', 'allowed': set or None (all), 'accounts': [names], 'error'}."""
    modules()
    import host_policy
    path, explicit = host_policy.policy_path()
    accounts = _cached_accounts()
    names = list(accounts["accounts"])
    try:
        policy = host_policy.load_policy()
        error = None
    except Exception as exc:
        policy, error = None, str(exc)
    names = list(dict.fromkeys([*names, *((policy or {}).get("known_accounts") or []),
                               *((policy or {}).get("allowed_accounts") or [])]))
    if policy is None:
        allowed = None
    elif "allowed_accounts" in policy:
        allowed = set(policy["allowed_accounts"])
    else:
        allowed = {n for n in names if host_policy.account_allowed(policy, n)}
    return {"path": path, "explicit": explicit, "allowed": allowed,
            "policy": policy, "accounts": names, "error": error}


def save_host_policy(allowed: list[str], all_accounts: list[str], path: Path | None = None,
                     existing: dict | None = None) -> str:
    """Write allowed_accounts atomically; every account allowed and nothing else set means no file (the default)."""
    modules()
    import host_policy
    import override_store
    target = path or host_policy.policy_path()[0]
    with override_store.locked(target):
        current = json.loads(target.read_text(encoding='utf-8-sig')) if target.exists() else (existing or {})
        if 'known_accounts' in current:
            # A known omission is a manual disable. Keep it even while the account is absent.
            if not allowed:
                raise ValueError(_tr('至少保留一个账号'))
            baseline = set((existing if existing is not None else current).get('allowed_accounts', []))
            requested = set(allowed)
            changed = [a for a in all_accounts if (a in baseline) != (a in requested)]
            # Apply only the user's changes to the latest policy. Merely displaying
            # an unready account is not a deny; a concurrent admission is not undone.
            selected = [a for a in current['allowed_accounts'] if a not in changed or a in requested]
            selected += [a for a in changed if a in requested]
            updated = {**current, 'allowed_accounts': list(dict.fromkeys(selected)),
                       'known_accounts': list(dict.fromkeys([*current.get('known_accounts', []), *changed]))}
            _backup(target, 'host-policy')
            override_store.write(target, updated)
            _invalidate_accounts_cache()
            return _tr('已保存本机准入：{0} 个账号').format(len(updated['allowed_accounts']))
        extra = {k: v for k, v in (existing or {}).items() if k in ("judges", "usage_providers")}
        if set(allowed) >= set(all_accounts) and not extra:
            if target.exists():
                _backup(target, "host-policy")
                target.unlink()
            _invalidate_accounts_cache()
            return _tr("已恢复默认：本机允许全部账号")
        if not allowed:
            raise ValueError(_tr("至少保留一个账号"))
        _backup(target, "host-policy")
        _atomic_json(target, {"allowed_accounts": [a for a in all_accounts if a in allowed], **extra})
        _invalidate_accounts_cache()
        return _tr('已保存本机准入：{0} 个账号').format(f'{len(allowed)}')


def _public_accounts() -> dict:
    """The public accounts.json of the reference set the tray holds (public_data.document)."""
    modules()
    import account_fleet
    import public_data
    return public_data.document(account_fleet.REFERENCES / "accounts.json")


def _reference_state() -> Path:
    """The channel's state file: a newly accepted set changes it, which makes the tray retake (_cached_accounts)."""
    modules()
    import public_data
    return public_data.cache_dir() / "state.json"


def _user_accounts_path(create: bool = False) -> Path:
    user_file = _accounts_override_path()
    if create:
        modules()  # Install the router scripts path before importing the shared transaction helper.
        import accounts_override
        import override_store
        with override_store.locked(user_file):
            if user_file.is_file():
                accounts_override.load_override(user_file)
            else:
                _atomic_json(user_file, {"schema_version": 2})
        return user_file
    if user_file.is_file():
        modules()
        import accounts_override
        accounts_override.load_override(user_file)
    return user_file


def read_tuning(path: Path | None = None) -> dict:
    document = json.loads(path.read_text(encoding="utf-8-sig")) if path is not None else _public_accounts()
    if path is None:
        modules()
        import accounts_override
        override = accounts_override.load_override(_accounts_override_path())
        if override is not None:
            document = accounts_override.merge(document, override)
    scoring = document.get("scoring") or {}
    return {key: scoring.get(key) for key in _tuning_defaults()}


def validate_tuning(values: dict) -> dict:
    defaults = _tuning_defaults()
    clean = {}
    for key, value in values.items():
        if key not in defaults:
            raise ValueError(_tr('未知参数 {0}').format(f'{key}'))
        low, high = TUNING_LIMITS[key]
        number = float(value)
        if not low <= number <= high:
            raise ValueError(_tr('{0} 需在 {1} ~ {2} 之间').format(f'{key}', f'{low}', f'{high}'))
        clean[key] = int(number) if isinstance(defaults[key], int) else round(number, 4)
    return clean


def _object_span(text: str, key: str, start: int = 0, end: int | None = None) -> tuple[int, int]:
    """(open brace, close brace + 1) of the object value of the first "key": { ... } between start and end."""
    end = len(text) if end is None else end
    at = text.find(f'"{key}": {{', start, end)
    if at < 0:
        raise ValueError(_tr('accounts.json 中未找到 {0}').format(f'{key}'))
    opening = text.index("{", at)
    depth, index, quoted = 0, opening, False
    while index < end:
        char = text[index]
        if quoted:
            if char == "\\":
                index += 1
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return opening, index + 1
        index += 1
    raise ValueError(_tr('accounts.json 中 {0} 不完整').format(f'{key}'))


def _replace_number(text: str, key: str, value, start: int, end: int) -> str:
    """Replace the number of "key": <number> at the object's own level (depth 1) within [start, end)."""
    import re

    pattern = re.compile(r'"%s":\s*-?[0-9.eE+-]+' % re.escape(key))
    depth = 0
    for match in pattern.finditer(text, start, end):
        depth = text.count("{", start, match.start()) - text.count("}", start, match.start())
        if depth == 1:
            literal = json.dumps(value)
            return text[:match.start()] + f'"{key}": {literal}' + text[match.end():]
    raise ValueError(_tr('accounts.json 中未找到 {0}').format(f'{key}'))


def save_tuning(values: dict | str, path: Path | None = None) -> str:
    """Change only the named scoring thresholds in accounts-override.json (or path), in place, after a backup."""
    if isinstance(values, str):
        values = _strategy_presets()[strategy_preset_key(values)]
    if path is None:
        clean = validate_tuning(values)
        current = read_tuning()
        changed = [key for key, value in clean.items() if current.get(key) != value]
        if not changed:
            return _tr("参数未变化")
        def change(doc):
            scoring = doc.setdefault("scoring", {})
            for key in changed:
                scoring[key] = clean[key]
        _edit_preferences(change)
        return _tr('已保存 {0} 项路由参数（已备份原文件）').format(len(changed))
    target = path or _user_accounts_path(create=True)
    clean = validate_tuning(values)
    raw = target.read_bytes()
    bom = raw.startswith(codecs.BOM_UTF8)
    text = raw.decode("utf-8-sig")  # bytes, not text mode: keep the file's own line endings
    expected = json.loads(text)
    scoring = expected["scoring"]
    changed = [key for key, value in clean.items() if scoring.get(key) != value]
    if not changed:
        return _tr("参数未变化")
    for key in changed:
        start, end = _object_span(text, "scoring")
        scoring[key] = clean[key]
        text = _replace_number(text, key, clean[key], start, end)
    if json.loads(text) != expected:
        raise ValueError(_tr("accounts.json 定位修改后内容不符，未保存"))
    _backup(target, "accounts-json")
    modules()
    import accounts_override
    normalized = accounts_override.normalize(json.loads(text))
    if normalized != expected:
        _atomic_json(target, normalized)
    else:
        temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        temporary.write_bytes((codecs.BOM_UTF8 if bom else b"") + text.encode("utf-8"))
        temporary.replace(target)
    return _tr('已保存 {0} 项路由参数（已备份原文件）').format(f'{len(changed)}')


def restore_tuning(path: Path | None = None) -> str:
    if path is None:
        user_file = _accounts_override_path()
        if user_file.is_file():
            _edit_preferences(lambda doc: doc.pop("scoring", None))
            return _tr("已恢复默认路由参数")
        return _tr("参数未变化")
    return save_tuning(_tuning_defaults(), path)


def _backup(path: Path, tag: str) -> Path | None:
    if not path.exists():
        return None
    folder = STATE_DIR / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{tag}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}{path.suffix}"
    shutil.copy2(path, target)
    return target


def _atomic_json(path: Path, value: dict, indent: int | None = 2) -> None:
    modules()  # Make the shared settings normalizer importable.
    import accounts_override
    value = accounts_override.normalize(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")
    temporary.replace(path)
    _invalidate_accounts_cache()


def _edit_preferences(change) -> None:
    target = _user_accounts_path(create=True)
    import override_store
    with override_store.locked(target):
        import accounts_override
        document = accounts_override.load_override(target)  # an earlier release's file, carried into the current shape
        change(document)
        _backup(target, "accounts-json")
        _atomic_json(target, document)


HARNESS_ORDER = ("claude", "codex", "pi", "antigravity-resilient", "opencode", "grok", "dot", "grok-bot")
HARNESS_LABELS = {"claude": "Claude Code", "codex": "Codex CLI", "pi": "Pi", "antigravity-resilient": "Antigravity",
                  "opencode": "OC", "grok": "Grok CLI", "dot": "Dot",
                  "grok-bot": "Grok Bot CLI"}


def _catalog_ids(provider, models):
    """Index provider-qualified spellings. An advertised ID takes precedence over another model's alias."""
    import live_models
    aliases, exact = {}, {}
    for model in models:
        raw = model.get("id") if isinstance(model, dict) else model
        if not isinstance(raw, str):
            continue
        for index, item in ((aliases, model), (exact, raw)):
            for spelling in live_models.offered_model_ids(provider, {"ok": True, "models": [item]}):
                index[provider, spelling] = raw
    return {**aliases, **exact}


def harness_model_rows() -> list[dict]:
    """A compact row for each (harness, account), with effort bundles grouped by row_key.

    `canonical` folds a family guess onto its series target for scoring. The checkbox is the
    row's own model (`account_fleet.row_key`): unchecking one effort of a discovered family
    name must not remove the target model. See router-internals, "Model names, efforts and pins".
    """
    global _HARNESS_MODEL_ROWS_CACHE
    modules()
    import account_fleet
    import accounts_override
    import host_policy
    import live_models
    import model_catalog
    import model_latch
    import provider_inventory
    import provider_retry

    generation = _CACHE_GENERATION
    fp = _accounts_fingerprint()
    accounts = _cached_accounts()
    can_cache = (
        fp is not None
        and not any(
            hasattr(fn, "_mock_name")
            for fn in (
                host_policy.load_policy,
                accounts_override.load_override,
                model_catalog.read,
                provider_retry_holds,
                live_model_state,
                live_models.enabled,
                live_models.read_cached,
                model_latch.active,
                provider_retry.active,
                decorate_model_rows,
            )
        )
    )

    def model_inputs(fingerprint):
        latch_enabled = bool(model_latch.enabled())
        latch_file = (model_latch.store_path() if os.environ.get("ROUTER_MODEL_LATCH") else STATE_DIR / model_latch.FILE) if latch_enabled else None
        retry_enabled = bool(provider_retry.enabled())
        retry_file = (provider_retry.store_path() if os.environ.get("ROUTER_PROVIDER_RETRY") else STATE_DIR / provider_retry.FILE) if retry_enabled else None
        live_enabled = bool(live_models.enabled())
        live_file = live_models.store_path(base_dir=STATE_DIR) if live_enabled else None
        live_resolved = (not live_enabled) or not any(
            p not in (live_models.read_cached(base_dir=STATE_DIR).get("providers") or {})
            for p in live_models.candidate_providers(accounts)
        )
        if live_resolved:
            return (
                id(accounts),
                fingerprint,
                os.environ.get("ROUTER_HOST_POLICY"),
                _path_stamp(STATE_DIR / "model-catalog.json"),
                _path_stamp(_accounts_override_path()),
                _path_stamp(STATE_DIR / "host-policy.json"),
                latch_enabled,
                _path_stamp(latch_file),
                retry_enabled,
                _path_stamp(retry_file),
                live_enabled,
                live_models.ttl_seconds(),
                _path_stamp(live_file),
                i18n.get_language(),
            )
        return None

    cache_key = model_inputs(fp) if can_cache else None
    if cache_key is not None:
        cached = _HARNESS_MODEL_ROWS_CACHE
        if cached is not None and cached[0] == cache_key and (time.monotonic() - cached[1]) < 15.0:
            return copy.deepcopy(cached[2])

    policy = host_policy.load_policy()
    preferences = accounts_override.load_override(_accounts_override_path()) or {}
    harnesses = accounts_override.HarnessPreferences(preferences, accounts)
    inventory = (accounts.get("_discovery") or {}).get("accounts") or {}
    table = accounts.get("accounts") or {}
    groups = {}
    for owner, spec in table.items():
        for bid, bundle in (spec.get("bundles") or {}).items():
            account = harnesses.account(bundle, owner)
            if inventory and not provider_inventory.account_state.dispatchable(inventory.get(account)):
                # A sibling harness launches through its own provider account (Pi on the Codex quota):
                # when that account can take work, its bundles stay visible under it even while the
                # quota account is off. Routing itself is unchanged.
                sibling = bundle.get("provider") or owner
                if sibling == account or not provider_inventory.account_state.dispatchable(inventory.get(sibling)):
                    continue
                account = sibling
            provider = bundle.get("provider") or owner
            launcher = ((accounts.get("_discovery") or {}).get("launchers") or {}).get(provider)
            if launcher and launcher.get("status") != "ready":
                continue
            harness = accounts_override.harness(bundle, owner, bid, account_fleet.bundle_harness)
            model = account_fleet.row_key(bundle.get("model") or bid, accounts)
            groups.setdefault((account, harness), {}).setdefault(model, []).append((owner, bid, bundle))
    rows = []
    catalog = model_catalog.read(STATE_DIR / "model-catalog.json")
    retry_holds = provider_retry_holds()
    live_doc = live_model_state(accounts)
    providers = dict(catalog.get("providers") or {})
    for provider, live in (live_doc.get("providers") or {}).items():
        cached = providers.get(provider) or {}
        fetched = _iso_datetime(live.get("fetched_at"))
        if cached.get("type") not in (None, "paseo_provider") or live_models.is_unknown_provider(live):
            continue
        if not cached or fetched and fetched.timestamp() >= (cached.get("attempted_at") or cached.get("checked_at") or 0):
            entry = {**cached, **live, "type": "paseo_provider"}
            if live.get("ok") and fetched:
                entry["checked_at"] = fetched.timestamp()
            providers[provider] = entry
        elif live.get("ok") and cached.get("ok"):
            # Older tray caches omitted aliases. Only recover them for IDs still in the latest listing.
            aliases = {m["id"]: m["aliases"] for m in live.get("models", []) if isinstance(m, dict) and "aliases" in m}
            providers[provider] = {**cached, "models": [
                {**m, "aliases": aliases[m["id"]]} if isinstance(m, dict) and "aliases" not in m and m.get("id") in aliases else m
                for m in cached.get("models", [])]}
    advertised_ids = {}
    for provider, entry in providers.items():
        if not entry.get("ok") or entry.get("type") == "static":
            continue
        advertised_ids.update(_catalog_ids(provider, entry.get("models") or ()))
    catalog = {**catalog, "providers": providers}
    latches = model_latch.active(path=None if os.environ.get("ROUTER_MODEL_LATCH") else STATE_DIR / model_latch.FILE,
                                 catalog=catalog)
    for (account, harness), models in groups.items():
        if not any(not bundle.get("discovery_unavailable") for entries in models.values() for _, _, bundle in entries):
            continue
        spec = table.get(account) or {}
        host_enabled = bool(host_policy.account_allowed(policy, account))
        badge, kind = account_badge(account, inventory.get(account), {}, policy)
        if host_enabled and spec.get("verified") is False and kind != "warn":
            badge, kind = _tr("无法确认账号可启动，已排除派发；请登录 CLI 并刷新额度，或重新运行 setup 确认登录"), "warn"
        recovery = account_exclusion_recovery(inventory.get(account))
        if host_enabled and kind == "warn" and recovery:
            badge = f"{badge}；{recovery}"
        badge_hover = account_exclusion_hover(inventory.get(account)) if host_enabled and kind == "warn" else ""
        row = {"account": account, "account_label": account_label(account), "harness": harness,
               "harness_label": HARNESS_LABELS.get(harness, harness), "plan": spec.get("plan"),
               "host_enabled": host_enabled, "enabled": host_enabled and (account, harness) not in harnesses.disabled,
               "verified": bool(spec.get("verified", False)), "badge": badge, "badge_hover": badge_hover, "kind": kind,
               "models": []}
        account_preferences = (preferences.get("accounts") or {}).get(account) or {}
        row["cwd_regex"] = account_preferences.get("cwd_regex", spec.get("cwd_regex")) or ""
        row["cwd_pattern"] = row["cwd_regex"]
        row["providers"] = list(dict.fromkeys(bundle.get("provider") or owner for entries in models.values()
                                              for owner, _, bundle in entries)) or [harness if harness == "pi" else account]
        failed_launches = 0
        current = {}
        offered_groups = {}
        for model, bundles in models.items():
            for owner, bid, bundle in bundles:
                provider = live_models.bundle_provider(bundle, owner)
                entry = providers.get(provider) or {}
                name = live_models.launch_model(bundle)
                raw = advertised_ids.get((provider, name))
                if bundle.get("availability") == "expired" or (
                        name and entry.get("ok") and entry.get("type") != "static" and raw is None):
                    continue
                key = model
                if raw:
                    base = account_fleet.row_key(raw, accounts)
                    key = offered_groups.setdefault((provider, raw), base if base in models else model)
                current.setdefault(key, []).append((owner, bid, bundle))
        for model, bundles in current.items():
            flags = [not bool(b.get("_model_disabled", b.get("disabled"))) for _, _, b in bundles]
            group = {"model": model, "model_label": model_label(model), "enabled": all(flags),
                     "partial": any(flags) and not all(flags), "bundle_ids": [bid for _, bid, _ in bundles],
                     "bundle_refs": [(owner, bid) for owner, bid, _ in bundles],
                     "choice_ids": sorted({sid for _, _, b in bundles for sid in b.get("_choice_ids") or ()})}
            group.update(_model_group_tags([b for _, _, b in bundles], flags))
            launch_error = launch_unavailable_text(latches, account, bundles)
            if launch_error:
                failed_launches += 1
            unavailable = launch_error or retry_model_text(retry_holds, account, bundles)
            if unavailable:
                group["launch_unavailable"] = unavailable
            row["models"].append(group)
        account_hold = retry_holds.get(account)
        pool_holds = {k: v for k, v in retry_holds.items() if v.get("account") == account and retry_hold_pool(v)}
        unavail_provs = [
            live_models.unavailable_detail(providers.get(p))
            for p in row["providers"]
        ]
        unavail_provs = [d for d in unavail_provs if d]
        if account_hold:
            note = retry_hold_text({account: account_hold}, account)
        elif pool_holds:
            note = retry_hold_text(pool_holds, account)
        elif failed_launches:
            note = _tr("{0} 个模型启动失败，已排除派发").format(failed_launches)
        elif unavail_provs:
            note = _tr("模型列表暂不可用（{0}）").format(unavail_provs[0])
        else:
            note = None
        # Account cards append a hold onto an existing warning and leave an idle badge alone.
        # An unverified account is already warn (launch evidence); that must not hide a model failure or a hold.
        if note and kind != "idle":
            row["badge"] = note if kind == "ok" else f"{row['badge']}；{note}"
            row["kind"] = "warn"
        rows.append(row)
    present = {row['account'] for row in rows}
    for account, spec in table.items():
        inv = inventory.get(account) or {}
        if account in present or inv.get('status') not in provider_inventory.account_state.LISTED_STATES:
            continue
        owns = [b for b in (spec.get('bundles') or {}).values() if isinstance(b, dict)]
        if owns and all(harnesses.account(b, account) != account for b in owns):
            continue  # every bundle already shows under its preference account's row; an empty row would only duplicate it
        family = inv.get('family') or account
        host_enabled = bool(host_policy.account_allowed(policy, account))
        badge, kind = account_badge(account, inv, {}, policy)
        if host_enabled and spec.get('verified') is False and kind != 'warn':
            badge, kind = _tr("无法确认账号可启动，已排除派发；请登录 CLI 并刷新额度，或重新运行 setup 确认登录"), 'warn'
        elif kind == 'ok':
            badge, kind = _tr('没有可派发的模型；请在“模型管理”中刷新并检查选择'), 'warn'
        recovery = account_exclusion_recovery(inv)
        if host_enabled and kind == 'warn' and recovery:
            badge = f'{badge}；{recovery}'
        badge_hover = account_exclusion_hover(inv) if host_enabled and kind == 'warn' else ""
        rows.append({'account': account, 'account_label': account_label(account), 'harness': family,
            'harness_label': HARNESS_LABELS.get(family, family), 'plan': spec.get('plan'),
            'host_enabled': host_enabled, 'enabled': host_enabled, 'verified': bool(spec.get('verified', True)),
            'badge': badge, 'badge_hover': badge_hover, 'kind': kind, 'models': [], 'providers': [account],
            'cwd_regex': '', 'cwd_pattern': ''})
    order = {name: index for index, name in enumerate(HARNESS_ORDER)}
    rows = sorted(rows, key=lambda row: (order.get(row["harness"], len(order)), row["account"]))
    decorated = decorate_model_rows(rows, accounts, catalog)
    if cache_key is not None and cache_key == model_inputs(_accounts_fingerprint()):
        with _ACCOUNTS_CACHE_LOCK:
            if generation == _CACHE_GENERATION:
                _HARNESS_MODEL_ROWS_CACHE = (cache_key, time.monotonic(), copy.deepcopy(decorated))
    return decorated


def launch_unavailable_text(latches: dict, account: str, bundles: list) -> str | None:
    """The model list's note for a model a launch reported as not existing; None when no bundle of it is latched.
    The latch lives in its own state file, never in the user's model settings."""
    import model_latch
    for owner, _, bundle in bundles:
        entry = (model_latch.entry_for({**bundle, "account": owner}, latches)
                 or model_latch.entry_for({**bundle, "account": account}, latches))
        if entry:
            retry = model_latch.retry_at(entry)
            return _tr("模型启动失败：不可用，下次重试 {0}").format(read_time_text(retry.isoformat() if retry else None))
    return None


def provider_retry_holds() -> dict:
    """Accounts and models held out of dispatch because their provider kept retrying without progress."""
    import provider_retry
    holds = provider_retry
    found = holds.active(path=None if os.environ.get("ROUTER_PROVIDER_RETRY") else STATE_DIR / holds.FILE)
    return found if isinstance(found, dict) else {}


_LIVE_REFRESH_LOCK = threading.Lock()
_LIVE_REFRESH: dict = {"thread": None}


def live_model_state(accounts: dict | None = None) -> dict:
    """Live Paseo provider model lists as roll/plan cached them. Never calls the bridge: this runs on the Tk thread
    (model page prefill) and a hung Paseo would freeze the window. A stale or missing reading starts one background
    refresh; its answer shows on the next redraw."""
    import live_models as live_mod
    if not isinstance(getattr(live_mod, "FILE", None), str) or not live_mod.enabled():
        return {"providers": {}}
    cached = live_mod.read_cached(base_dir=STATE_DIR, allow_stale=True)
    if not isinstance(cached, dict):
        return {"providers": {}}
    if isinstance(accounts, dict):
        fresh = live_mod.read_cached(base_dir=STATE_DIR).get("providers") or {}
        if any(p not in fresh for p in live_mod.candidate_providers(accounts)):
            _refresh_live_models_in_background(live_mod, accounts)
    return cached


def _refresh_live_models_in_background(live_mod, accounts: dict) -> threading.Thread | None:
    """At most one refresh at a time, on a daemon thread; a failed read is cached too, so this runs once per TTL."""
    with _LIVE_REFRESH_LOCK:
        running = _LIVE_REFRESH["thread"]
        if running is not None and running.is_alive():
            return None

        def work():
            try:
                live_mod.load_or_refresh(accounts=accounts, base_dir=STATE_DIR)
            except Exception:
                pass

        thread = threading.Thread(target=work, name="live-model-refresh", daemon=True)
        _LIVE_REFRESH["thread"] = thread
        thread.start()
        return thread


def _resolve_live_models_module():
    try:
        import live_models
        return live_models
    except Exception:
        return None


def live_model_hold_text(live_doc: dict, account: str, spec: dict) -> str | None:
    """Account card note when the provider model list could not be read."""
    if not isinstance(live_doc, dict) or not isinstance(spec, dict):
        return None
    providers = live_doc.get("providers")
    if not isinstance(providers, dict) or not providers:
        return None
    live_mod = _resolve_live_models_module()
    if live_mod is None:
        return None
    unavail_details: list[str] = []
    for bid, bspec in (spec.get("bundles") or {}).items():
        if not isinstance(bspec, dict) or bspec.get("disabled") or bspec.get("discovery_unavailable"):
            continue
        b_prov = bspec.get("provider") or account
        if b_prov == "pi" and account != "pi":
            continue
        if not live_mod.is_paseo_bundle(bspec, account, spec):
            continue
        entry = providers.get(b_prov)
        if not isinstance(entry, dict):
            continue
        if entry.get("ok") is False:
            detail = live_mod.unavailable_detail(entry)  # None for a provider Paseo does not know
            if detail and detail not in unavail_details:
                unavail_details.append(detail)
    notes: list[str] = []
    for detail in unavail_details:
        notes.append(_tr("模型列表暂不可用（{0}）").format(detail))
    return "；".join(notes) or None


def _retry_what(entry: dict) -> str:
    return _tr("提供方报错") if entry.get("failure_code") == "provider_turn_failed" else _tr("提供方持续重试")


def retry_hold_pool(entry: dict) -> str | None:
    """The quota pool an account-level hold covers (provider_retry.hold_pool), or None for the whole account."""
    pool = entry.get("pool") if entry.get("model") is None else None
    return pool["id"] if isinstance(pool, dict) and isinstance(pool.get("id"), str) and pool["id"] else None


def retry_clear_pool(holds: dict, account: str) -> str | None:
    """The pool the card's clear link clears: the first held pool, one at a time, unless the whole account is held."""
    entries = [v for v in holds.values() if v.get("account") == account]
    if any(v.get("model") is None and not retry_hold_pool(v) for v in entries):
        return None
    return min((p for p in map(retry_hold_pool, entries) if p), default=None)


def _retry_due(entry: dict) -> str:
    """When a provider-failure hold ends by itself (provider_retry.due_at), as read-time text."""
    import provider_retry
    due = provider_retry.due_at(entry)
    return read_time_text(due.isoformat() if due else None)


def retry_hold_text(holds: dict, account: str) -> str | None:
    """The account list's note for an account (or a quota pool or model of it) held for a provider failure: the
    provider's own message and when the router tries again (every hold ends by itself; the card's clear button is a
    shortcut). None when nothing of the account is held."""
    notes = []
    for entry in sorted((v for v in holds.values() if v.get("account") == account),
                        key=lambda v: (v.get("model") is not None, retry_hold_pool(v) is not None,
                                       retry_hold_pool(v) or v.get("model") or "")):
        message = entry.get("message") or _tr("无提供方消息")
        pool = retry_hold_pool(entry)
        if "sign_in_at" in entry:
            # An inference authentication hold ends by time only (provider_retry.clear leaves it): no clear link.
            place = entry.get("sign_in_at")
            notes.append((_tr("推理登录失效，整个账号已排除派发：请在 {0} 重新登录（{1} 自动恢复）").format(place, _retry_due(entry))
                          if place else _tr("推理登录失效，整个账号已排除派发：请重新登录该账号（{0} 自动恢复）").format(
                              _retry_due(entry))))
        elif pool:
            notes.append(_tr("{0}，额度池 {1} 已排除派发：{2}（下次重试 {3}，或点卡片上的“清除 {1}”）").format(
                _retry_what(entry), pool, message, _retry_due(entry)))
        elif entry.get("model") is None:
            notes.append(_tr("{0}，整个账号已排除派发：{1}（下次重试 {2}，或点卡片上的“清除”）").format(
                _retry_what(entry), message, _retry_due(entry)))
        else:
            notes.append(_tr("{0} {1}，已排除派发：{2}（下次重试 {3}）").format(
                model_label(entry["model"]), _retry_what(entry), message, _retry_due(entry)))
    return "；".join(notes) or None


def retry_clearable(holds: dict, account: str) -> bool:
    """Whether the card's clear link can drop something: a hold of the account other than an authentication hold."""
    return any(v.get("account") == account and "sign_in_at" not in v for v in holds.values())


def clear_retry_holds(account: str, pool: str | None = None) -> bool:
    """The account card's clear button: drop every provider-failure hold of the account (its own and its models'), or
    with `pool` that quota pool's hold and its models' only."""
    modules()
    import provider_retry
    holds = provider_retry
    return holds.clear(account, path=None if os.environ.get("ROUTER_PROVIDER_RETRY") else STATE_DIR / holds.FILE,
                       **({"pool": pool} if pool else {}))


def retry_model_text(holds: dict, account: str, bundles: list) -> str | None:
    """The model list's note for a model held for a provider failure: its own hold or its quota pool's (a hold of the
    whole account badges the row instead)."""
    import provider_retry
    retry = provider_retry
    for owner, _, bundle in bundles:
        for name in (owner, account):
            entry = retry.entry_for({**bundle, "account": name}, {k: v for k, v in holds.items() if k != name})
            if not entry:
                continue
            pool = retry_hold_pool(entry)
            if pool:
                return _tr("额度池 {0} {1}，已排除派发，{2}").format(
                    pool, _retry_what(entry), _tr("下次重试 {0}").format(_retry_due(entry)))
            return _tr("{0}，已排除派发，下次重试 {1}").format(_retry_what(entry), _retry_due(entry))
    return None


def _model_group_tags(bundles: list[dict], flags: list[bool]) -> dict:
    """Dropdown markers for one model group: default score, estimated price, unverified pairing, stale discovery."""
    tags = []
    if any(b.get("auto") and b.get("score_source", "calibrated") != "calibrated" for b in bundles):
        tags.append("默认分")
    if any(b.get("cost_estimated") for b in bundles):
        tags.append("估价")
    if any(b.get("compatibility") == "unverified" for b in bundles):
        tags.append("未验证")
    stale = bool(bundles) and all(b.get("auto") and b.get("availability") in ("stale", "expired") for b in bundles)
    efforts = [(b.get("effort") or "default", flag) for b, flag in zip(bundles, flags)]
    return {"tags": tags, "auto": any(b.get("auto") for b in bundles), "auto_stale": stale,
            "efforts_on": [e for e, on in efforts if on], "efforts_off": [e for e, on in efforts if not on]}


def decorate_model_rows(rows: list[dict], accounts: dict, catalog: dict) -> list[dict]:
    """Union configured bundles with advertised models, without creating launchable bundles."""
    modules()
    import account_fleet
    import auto_bundles
    import live_models
    inventory = (accounts.get("_discovery") or {}).get("accounts") or {}
    def canonical(raw, served=()):
        # An endpoint's advertised name reads that endpoint's declaration, as auto_bundles.derive reads it.
        resolved = account_fleet.canonical(raw, accounts, served)
        return re.sub(r"-(low|medium|high|xhigh|max|minimal|default|standard|extended)$", "", resolved)
    cat_labels = display_names.catalog_labels()
    for row in rows:
        row['models'] = [group for group in row['models'] if group.get('routed', True)]
        detected, launch_names, known_providers = {}, {}, set()
        exact_catalog = row.get('harness') in ('omp', 'dsh')
        checked, failures = [], []
        for provider in row.get("providers", []):
            entry = (catalog.get("providers") or {}).get(provider)
            advertised = (inventory.get(provider) or {}).get("models")
            if entry is not None:
                models = entry.get("models", []) if entry.get("ok") and entry.get("type") != "static" else []
                if entry.get("ok") and entry.get("type") != "static" and isinstance(entry.get("models"), list):
                    known_providers.add(provider)
                if entry.get("checked_at"):
                    checked.append(entry["checked_at"])
                failures.append(entry.get("ok") is False)
            else:
                models = advertised if isinstance(advertised, list) else []
                if isinstance(advertised, list):
                    known_providers.add(provider)
            ids = _catalog_ids(provider, models)
            for model in models:
                raw = model.get("id") if isinstance(model, dict) else model
                if not isinstance(raw, str):
                    continue
                served = auto_bundles.endpoint_providers(entry, provider, row.get("account"), accounts)
                key = raw if exact_catalog else canonical(raw, served)
                label = (model.get("label") or model.get("model") or raw) if isinstance(model, dict) else raw
                label = re.sub(r"\s*\((Low|Medium|High|XHigh|Max)\)$", "", label, flags=re.I)
                detected[key] = cat_labels.get(key, label)
                for spelling in live_models.offered_model_ids(provider, {"ok": True, "models": [model]}):
                    if ids.get((provider, spelling)) == raw:
                        launch_names[provider, spelling] = key
        row["models_checked_at"] = max(checked, default=None)
        row["models_probe_failed"] = any(failures)
        visible = []
        consumed = set()
        models_map = accounts.get("models") or {}
        for group in row["models"]:
            key = group["model"] if group["model"] in models_map else canonical(group["model"])
            matched = next((item for item in detected if (item == key or (exact_catalog and canonical(item) == key)) and item not in consumed), None)
            refs = group.get("bundle_refs") or []
            owners = set()
            for owner, bid in refs:
                bundle = ((accounts.get("accounts") or {}).get(owner, {}).get("bundles") or {}).get(bid, {})
                provider = bundle.get("provider") or owner
                owners.add(provider)
                if matched is None:
                    matched = launch_names.get((provider, live_models.launch_model(bundle)))
            owners = owners or set(row.get("providers", []))
            if matched is not None:
                consumed.add(matched)
            elif owners and owners <= known_providers:
                continue
            visible.append(group)
            group["routed"] = True
            group["availability"] = ("detected" if matched is not None else
                                     "missing" if group.get("auto_stale") else "unknown")
        row["models"] = visible
        # Discovery is a catalog, not an instruction to enable paid routing.
        for key, label in detected.items():
            if key not in consumed:
                row['models'].append({'model': key, 'model_label': label, 'enabled': False,
                    'partial': False, 'bundle_ids': [], 'bundle_refs': [], 'tags': ['仅目录'],
                    'auto': False, 'auto_stale': False, 'efforts_on': [], 'efforts_off': [],
                    'routed': False, 'availability': 'detected'})
        if known_providers and row.get("kind") == "ok" and not any(group["routed"] for group in row["models"]):
            row["badge"], row["kind"] = _tr("当前目录没有已配置的模型"), "warn"
    return rows


def catalog_input_fingerprint() -> tuple:
    paseo_cfg = Path(os.environ.get("PASEO_HOME") or Path.home() / ".paseo") / "config.json"
    return (
        os.environ.get("ROUTER_HOST_POLICY"),
        _path_stamp(_accounts_override_path()),
        _path_stamp(STATE_DIR / "host-policy.json"),
        _path_stamp(STATE_DIR / "plugins.json"),
        _path_stamp(paseo_cfg),
        (STATE_DIR / "model-catalog.json").is_file(),
    )


def refresh_model_catalog(force=False) -> list[dict]:
    """Background-only provider queries; the normal row read uses local cache alone."""
    import model_catalog
    if force:
        refresh_plan_tiers()
    rows = harness_model_rows()
    providers = list(dict.fromkeys(provider for row in rows for provider in row.get("providers", [])))
    model_catalog.refresh(providers, STATE_DIR / "model-catalog.json", definitions=model_probe_definitions(rows), force=force)
    _persist_auto_seen()
    return harness_model_rows()


def _persist_auto_seen() -> None:
    """Record when each auto bundle's model was last advertised, so stale/expired survives cache failures."""
    try:
        modules()
        import auto_bundles
        derived = (_cached_accounts().get("_auto_bundles") or {}).get("seen")
        if isinstance(derived, dict) and derived:
            auto_bundles.write_seen(STATE_DIR / "auto-bundles-seen.json", derived, now=time.time())
    except Exception:
        pass


def model_probe_definitions(rows: list[dict]) -> dict:
    """Private in-memory connection settings; these never enter row data or the model cache."""
    modules()
    import accounts_override
    document = accounts_override.load_override(_accounts_override_path()) or {}
    accounts = document.get("accounts") if isinstance(document.get("accounts"), dict) else {}
    overrides = {name: spec for name, spec in accounts.items() if isinstance(spec, dict)}
    baseline = (_public_accounts().get("accounts") or {})
    paseo = _read_json(Path(os.environ.get("PASEO_HOME") or Path.home() / ".paseo") / "config.json")
    provider_settings = (paseo.get("agents") or {}).get("providers") or {}
    definitions = {}
    for row in rows:
        for provider in row.get("providers", []):
            provider_definition = provider_settings.get(provider) or {}
            provider_definition = provider_definition if isinstance(provider_definition, dict) else {}
            private_fields = {key: provider_definition[key] for key in
                              ("model_probe", "endpoint", "base_url", "api_key_env", "api_key") if key in provider_definition}
            definitions[provider] = {"harness": row["harness"], **baseline.get(provider, {}), **private_fields, **overrides.get(provider, {}),
                                     "configured_models": [{"id": model["model"], "label": model["model_label"]}
                                                           for model in row["models"] if model.get("routed", True)]}
    return definitions


def set_harness_models(account: str, harness: str, action: str) -> str:
    if action not in ("all", "invert", "clear"):
        raise ValueError("Unknown model selection action")
    row = next((row for row in harness_model_rows() if (row["account"], row["harness"]) == (account, harness)), None)
    if row is None:
        raise ValueError("Unknown harness/account")
    import accounts_override
    def change(document):
        for group in row["models"]:
            if not group.get("routed", True):
                continue
            enabled = action == "all" or (action == "invert" and not group["enabled"])
            for owner, bid in group["bundle_refs"]:
                accounts_override.set_bundle_choice(document, owner, bid, not enabled, group.get("choice_ids", ()))
    _edit_preferences(change)
    return _tr("模型选择已保存")


def read_account_cwd(account: str) -> str:
    modules()
    import accounts_override
    override_doc = accounts_override.load_override(_accounts_override_path()) or {}
    saved = ((override_doc.get("accounts") or {}).get(account) or {})
    if "cwd_regex" in saved:
        return saved["cwd_regex"] or ""
    fp = _accounts_fingerprint()
    with _ACCOUNTS_CACHE_LOCK:
        cached = _ACCOUNTS_CACHE
    if fp is not None and cached is not None and cached[0] == fp:
        spec = (cached[2].get("accounts") or {}).get(account) or {}
    else:
        spec = (_public_accounts().get("accounts") or {}).get(account) or {}
    return spec.get("cwd_regex") or ""


def preview_account_cwd(pattern: str, directories: list[str]) -> list[tuple[str, bool]]:
    modules()
    import cwd_policy
    value = cwd_policy.validate(pattern)
    return [(directory, cwd_policy.matches(value, directory)) for directory in directories]


def save_account_cwd(account: str, pattern: str) -> str:
    modules()
    import cwd_policy
    value = cwd_policy.validate(pattern)
    def change(document):
        spec = document.setdefault("accounts", {}).setdefault(account, {})
        spec["cwd_regex"] = value
    _edit_preferences(change)
    return _tr("账号目录限制已保存")


def toggle_harness_model(account: str, harness: str, model: str, enabled: bool | None = None) -> bool:
    row = next((row for row in harness_model_rows() if (row["account"], row["harness"]) == (account, harness)), None)
    group = next((group for group in (row or {}).get("models", []) if group["model"] == model), None)
    if group is None or not group.get("routed", True):
        raise ValueError(f"Unknown harness/model: {account}/{harness}/{model}")
    enable = not group["enabled"] if enabled is None else bool(enabled)
    import accounts_override
    def change(document):
        for owner, bid in group.get("bundle_refs", [(account, bid) for bid in group["bundle_ids"]]):
            accounts_override.set_bundle_choice(document, owner, bid, not enable, group.get("choice_ids", ()))
    _edit_preferences(change)
    return enable


def toggle_harness(harness: str, account: str, enabled: bool) -> str:
    """Suspend a harness row while remembering every model checkbox."""
    rows = [row for row in harness_model_rows() if row["account"] == account]
    if not any(row["harness"] == harness for row in rows):
        raise ValueError(f"Unknown harness/account: {harness}/{account}")
    def change(document):
        preferences = document.setdefault("harness_overrides", {}).setdefault(account, {})
        if enabled and not rows[0]["host_enabled"]:
            # Enabling a row must not incidentally activate its siblings when
            # the shared billing account was previously denied by host policy.
            for row in rows:
                if row["harness"] != harness:
                    preferences.setdefault(row["harness"], {})["disabled"] = True
        preferences.setdefault(harness, {})["disabled"] = not enabled
    _edit_preferences(change)
    if len(rows) == 1 or (enabled and not rows[0]["host_enabled"]):
        if rows[0]["host_enabled"] != enabled:
            toggle_account_host(account)
    return f"{HARNESS_LABELS.get(harness, harness)} · {account_label(account)} · {_tr('启用') if enabled else _tr('停用')}"


def toggle_account_host(account: str) -> str:
    """Toggle only user policy; discovery/readiness is not a user preference."""
    state = host_policy_state()
    all_accounts = state["accounts"]
    allowed = set(all_accounts if state["allowed"] is None else state["allowed"])
    currently_on = account in allowed
    if currently_on:
        allowed.discard(account)
        return save_host_policy(sorted(allowed), all_accounts, state["path"], state["policy"])
    allowed.add(account)
    return save_host_policy(sorted(allowed), all_accounts, state["path"], state["policy"])


# ---------- System-One scorer ----------

# (type id, display label, needs an API key, takes base_url/model, hint); ids match scorer_client.SCORER_TYPES.
SCORER_TYPES = (
    ("jev", "TypeSafe · Jev (System One API)", True, True, "TypeSafe API Key；也可设环境变量 TYPESAFE_API_KEY / JEV_API_KEY"),
    ("claude_haiku_low", "Claude · Haiku 5.5（默认）", False, False, "本机 claude CLI 订阅，无需 Key"),
    ("codex_terra_low", "Codex · GPT-6.1 Terra Low", False, False, "本机 codex CLI 订阅，无需 Key"),
    ("agy_flash_low", "Antigravity · Gemini Low", False, False, "本机 agy CLI，无需 Key"),
    ("opencode_go_flash", "OpenCode Go · DeepSeek V4.1 Flash", False, False, "本机 OpenCode Go 订阅，无需 Key"),
    ("gemini_decision", "Google · Gemini Decision 1 (Decisions API)", True, True,
     "Gemini API Key；也可设环境变量 GEMINI_API_KEY（按输入 token 计费）"),
    ("openai_decision", "OpenAI · GPT-6 Luna (Decisions API)", True, True,
     "OpenAI API Key；也可设环境变量 OPENAI_API_KEY（按输入 token 计费）"),
    ("openai_compatible", "自定义 OpenAI 兼容接口", True, True, "填写接口地址、模型名与 API Key（/v1/chat/completions；推理模型可选 none 关闭推理）"),
)
SCORER_TYPES = LocalizedSequence(SCORER_TYPES)
SCORER_REASONING_EFFORTS = LocalizedSequence((("", "不传（模型默认）"), ("none", "none（关闭推理）"),
    ("minimal", "minimal（极简推理）"), ("low", "low（低）"), ("medium", "medium（中）"), ("high", "high（高）")))
SCORER_LABELS = {row[0]: row[1] for row in SCORER_TYPES.rows}
SCORER_SHORT = {"jev": "Jev", "claude_haiku_low": "Haiku", "codex_terra_low": "Terra",
                "agy_flash_low": "Gemini Low", "opencode_go_flash": "DeepSeek Flash",
                "gemini_decision": "Gemini Decision", "openai_decision": "OpenAI Decision", "openai_compatible": "自定义接口"}


def _scorer_file_key(scorer_type: str, path: Path | None) -> str:
    """The key stored in the file for this API scorer (never shown; only compared with its masked placeholder)."""
    import scorer_client
    fields = scorer_client.SCORER_API_FIELDS.get(scorer_type)
    if not fields:
        return ""
    raw = scorer_client._read_scorer_file(path or scorer_client.scorer_config_path())
    value = raw.get(fields[0])
    return value.strip() if isinstance(value, str) else ""


def read_scorer_config(path: Path | None = None) -> dict:
    """The saved scorer choice for the settings card. Keys are masked; key_source says file / env:<NAME> / None."""
    modules()
    import scorer_client
    config = scorer_client.load_scorer_config(path)
    view = scorer_client.scorer_status(config, path)
    fields = {}
    for scorer_type in scorer_client.SCORER_API_FIELDS:
        entry = view[scorer_type]
        source = entry["key_source"]
        stored = _scorer_file_key(scorer_type, path)
        hint = (_tr('已保存 Key（{0}）').format(f"{entry['api_key']}") if source == "file"
                else _tr('使用环境变量 {0}').format(f'{source[4:]}') if source else _tr("尚未配置 API Key"))
        fields[scorer_type] = {"api_key_masked": scorer_client.mask_secret(stored), "key_source": source, "key_hint": hint,
                               "env_key": bool(source and source.startswith("env:")),
                               "base_url": entry["base_url"], "model": entry["model"]}
    fields["openai_compatible"]["reasoning_effort"] = view["openai_compatible"].get("reasoning_effort", "")
    return {"scorer_type": config["scorer_type"], "label": _tr(SCORER_LABELS.get(config["scorer_type"], config["scorer_type"])),
            "fallback_to_agy": config.get("fallback_to_agy", True), "path": view["config_path"],
            "type_from_env": view.get("type_from_env"), "config_error": view.get("config_error"), "fields": fields}


def _key_update(scorer_type: str, api_key: str | None, path: Path | None) -> str | None:
    """None keeps the stored key (field untouched or still showing its masked placeholder), '' clears, else the new key."""
    if api_key is None:
        return None
    import scorer_client
    clean = api_key.strip()
    stored = _scorer_file_key(scorer_type, path)
    if stored and clean == scorer_client.mask_secret(stored):
        return None
    return clean


def save_scorer_config(scorer_type: str, api_key: str | None = None, base_url: str = "", model: str = "",
                       path: Path | None = None, reasoning_effort: str | None = None) -> str:
    """Validate and atomically write ~/.agent-compass/scorer-config.json. api_key: None or the masked placeholder keeps
    the saved key, '' clears it. Empty base_url/model fall back to the scorer's defaults (Jev, Gemini Decision, OpenAI
    Decision) or are required (custom)."""
    modules()
    import scorer_client
    if scorer_type not in SCORER_LABELS:
        raise ValueError(_tr('未知小模型类型 {0}').format(f'{scorer_type}'))
    if scorer_type in scorer_client.SCORER_API_DEFAULTS:
        default_url, default_model, _ = scorer_client.SCORER_API_DEFAULTS[scorer_type]
        url, name = (base_url or "").strip(), (model or "").strip()
        if scorer_type == "openai_compatible" and not (url and name):
            raise ValueError(_tr("自定义接口需要填写接口地址和模型名"))
        scorer_client.save_scorer_config(scorer_type, _key_update(scorer_type, api_key, path),
                                         "" if url.rstrip("/") == default_url.rstrip("/") else url,
                                         "" if name == default_model else name, path=path,
                                         reasoning_effort=reasoning_effort)
    else:
        scorer_client.save_scorer_config(scorer_type, path=path, reasoning_effort=reasoning_effort)
    return _tr('已保存路由分类小模型：{0}').format(_tr(SCORER_LABELS[scorer_type]))


def test_scorer_config(scorer_type: str | None = None, api_key: str | None = None, base_url: str | None = None,
                       model: str | None = None, objective: str | None = None, reasoning_effort: str | None = None) -> str:
    """Score one sample task with the saved config, overlaid with any unsaved form values; no agy fallback, so a
    failure names the chosen scorer's own problem."""
    modules()
    import scorer_client
    config = scorer_client.load_scorer_config()
    chosen = scorer_type or config["scorer_type"]
    if chosen not in SCORER_LABELS:
        raise ValueError(_tr('未知小模型类型 {0}').format(f'{chosen}'))
    config = {**config, "scorer_type": chosen, "fallback_to_agy": False}
    fields = scorer_client.SCORER_API_FIELDS.get(chosen)
    if fields:
        key = _key_update(chosen, api_key, None)
        if key is not None:
            config[fields[0]] = key
            if chosen == "jev":
                config.pop("api_key", None)
        for field, value in ((fields[1], base_url), (fields[2], model)):
            if value is not None and value.strip():
                config[field] = value.strip()
    if reasoning_effort is not None:
        if reasoning_effort not in scorer_client.SCORER_REASONING_EFFORTS or (reasoning_effort and chosen != "openai_compatible"):
            raise ValueError("invalid reasoning_effort for scorer")
        config["reasoning_effort"] = reasoning_effort
    result = scorer_client.scorer_test(config, objective)
    label, meta, profile = _tr(SCORER_SHORT.get(chosen, chosen)), result["scorer"], result["task_profile"]
    if result["ok"]:
        sec = profile.get("secondary_kind", "none")
        dims = f"L{profile['primary_level']}" + (f" + {sec} L{profile['secondary_level']}" if sec != "none" else "")
        return _tr('测试成功（{0} · {1}ms）：{2} · {3}').format(f'{label}', f"{result['latency_ms']}", f"{result['derived_kind']}", f'{dims}')
    why = meta.get("fallback_detail") or meta.get("fallback_reason") or _tr("未知原因")
    return _tr('测试失败（{0} · {1}ms）：{2}；路由时将回退').format(f'{label}', f"{result['latency_ms']}", f'{why}')


# ---------- plugins ----------

def dot_details() -> dict:
    connect = _read_json(Path.home() / ".dot2api" / "connect.json")
    import transfer_repo
    repo, source = transfer_repo.configured_source(base=STATE_DIR)
    return {
        "tunnel_url": connect.get("public_base_url") or "",
        "transfer_repo": repo or "",
        "transfer_repo_source": source,
    }


def save_dot_repo(repo: str) -> str:
    import transfer_repo
    clean = transfer_repo.save_configured(repo, base=STATE_DIR)
    return _tr('已保存私有中转仓库：{0}').format(f"{clean or _tr('（已清空）')}")


def subscription_text() -> str:
    try:
        import services

        expires = services._subscription_expires()
    except Exception:
        return _tr("订阅状态未知")
    if expires is None:
        return _tr("未发现有效订阅")
    remaining = expires - time.time()
    return _tr("订阅已失效") if remaining <= 0 else _tr('订阅剩余 {0}').format(f'{countdown(remaining)}')
