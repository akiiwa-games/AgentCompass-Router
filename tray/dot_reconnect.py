"""Keep the Dot connected after the Dot2API tunnel address changes.

A cloudflared quick tunnel gets a new address on every start (and after every reboot), and ChatGPT cannot edit the
URL of a plugin. So when the published address is not the one the Dot was last given, this adds a plugin for the new
address in the dedicated Dot Chrome + CDP session, sends the Dot one message (it subscribes to the queue through the
plugin connected at that moment) and removes the plugins that point at dead addresses. The page work is in
`dot_plugin.mjs`; this decides when to run it and keeps the record in ~/.agent-compass/dot-plugin.json.
"""

from __future__ import annotations

from i18n import translate as _tr

import hashlib
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import dot_browser
import dot_health
import override_store
import owned_process
import runtime_paths
import services

SCRIPT = Path(__file__).resolve().parent / "dot_plugin.mjs"
STATE = services.STATE_DIR / "dot-plugin.json"
DESCRIPTION = "领取本机 route 队列里的文字任务，做完后把回复交回。"
HOST = socket.gethostname()
BASE_NAME = f"Dot {HOST}"
RETRY_SECONDS = 20 * 60
MAX_TRIES = 4
SLOW_RETRY_SECONDS = 6 * 60 * 60   # after MAX_TRIES the attempts go on, slowly: a failure never ends by itself otherwise
AUTO_WAKE_COOLDOWN_SECONDS = 10 * 60
AUTO_WAKE_MIN_GAP_SECONDS = 5 * 60
AUTO_WAKE_MAX_TRIES = 4
RECONNECT_WAKE_GRACE_SECONDS = 3 * 60
NOT_SIGNED_IN_COOLDOWN_SECONDS = 30 * 60
PROBE_FAILED_COOLDOWN_SECONDS = 10 * 60
RUN_SECONDS = 300
RECONNECTING = dot_browser.CrossProcessRLock(lambda: Path(STATE).with_suffix(".reconnect.lock"))
_PROBE_COOLDOWN: dict | None = None
_RECONNECT_KEYS = frozenset({
    "host", "url", "mcp_fp", "name", "at", "old_names", "wake_pending",
    "failed_url", "failed_at", "tries", "last_error",
    "auto_wake_at", "auto_wake_reason", "auto_wake_tries",
    "auto_wake_dot_activity", "auto_wake_sub_expires", "auto_wake_error",
})


def clear_probe_cooldown() -> None:
    """Clear the background probe cooldown (e.g. after sign-in or login-window activity)."""
    global _PROBE_COOLDOWN
    _PROBE_COOLDOWN = None


def _set_probe_cooldown(reason: str, now: float) -> None:
    global _PROBE_COOLDOWN
    wait = NOT_SIGNED_IN_COOLDOWN_SECONDS if reason == "not_signed_in" else PROBE_FAILED_COOLDOWN_SECONDS
    _PROBE_COOLDOWN = {
        "reason": reason,
        "until": now + wait,
        "login_token": dot_browser.login_activity_token(),
    }


def _active_probe_cooldown(now: float) -> str | None:
    """Return the active cooldown reason if background probe is still cooling down, else None."""
    global _PROBE_COOLDOWN
    entry = _PROBE_COOLDOWN
    if not entry:
        return None
    if dot_browser.login_activity_token() != entry.get("login_token"):
        _PROBE_COOLDOWN = None
        return None
    if now >= float(entry.get("until", 0)):
        _PROBE_COOLDOWN = None
        return None
    return str(entry.get("reason") or "probe_cooldown")


def _read_state_strict() -> tuple[dict | None, bool]:
    """Return `(state, writable)`. A missing file is `({}, True)`; an unreadable/corrupt file is `(None, False)`."""
    if not STATE.exists():
        return {}, True
    try:
        state = json.loads(STATE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None, False
    return (state, True) if isinstance(state, dict) else (None, False)


def load_state() -> dict:
    state, _ = _read_state_strict()
    return state if isinstance(state, dict) else {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=STATE.name + ".", suffix=".tmp", dir=STATE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, STATE)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _save_reconnect_state(fields: dict) -> bool:
    """Atomically update only `_RECONNECT_KEYS` under lock; never overwrite a corrupt file or drop unknown keys."""
    reconnect_only = {k: v for k, v in fields.items() if k in _RECONNECT_KEYS}
    try:
        with override_store.locked(STATE):
            existing, ok = _read_state_strict()
            if not ok or existing is None:
                return False
            preserved = {k: v for k, v in existing.items() if k not in _RECONNECT_KEYS}
            save_state({**preserved, **reconnect_only})
            return True
    except (OSError, TimeoutError):
        return False


def published() -> tuple[str, str] | None:
    """(public base address, MCP URL) from connect.json, or None when there is none yet."""
    try:
        data = json.loads((services.LOG_DIR / "connect.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    base, mcp = data.get("public_base_url"), data.get("mcp_url")
    return (base, mcp) if base and mcp else None


def wake_message(name: str) -> str:
    return (
        f"这是主机 {HOST} 的 Dot2API 连接设置。请使用刚连接的插件“{name}”。"
        f"只替换本主机“{BASE_NAME}”的旧插件连接；保留所有其他主机的插件、队列订阅和任务，不得取消或替换它们。\n\n"
        f"请立刻用“{name}”订阅这个插件的队列 dot 上的 task.available 事件，使用你自己的任务回调方式，"
        "然后立刻检查一次队列：有 queued 任务就按之前给你的说明领取、处理并回传结果。不要做其他事。"
    )


def auto_wake_message(name: str, reason: str) -> str:
    if reason == "queue_stalled":
        return (
            f"这是主机 {HOST} 的 Dot2API 自动唤醒。请使用插件“{name}”。"
            "保留所有其他主机的插件、队列订阅和任务，不得取消或替换它们。\n\n"
            f"请立刻使用“{name}”检查队列 dot，领取、处理并回传所有当前处于 queued 状态的任务直到队列清空，"
            "并重新核验/订阅队列 dot 上的 task.available 事件（沿用你自己的回调方式）。"
        )
    return (
        f"这是主机 {HOST} 的 Dot2API 自动唤醒。请使用插件“{name}”。"
        "保留所有其他主机的插件、队列订阅和任务，不得取消或替换它们。\n\n"
        f"请立刻使用“{name}”重新订阅队列 dot 上的 task.available 事件（沿用你自己的回调方式），"
        "然后立刻检查队列 dot，领取、处理并回传所有当前处于 queued 状态的任务。"
    )


def auto_wake_eligible(now: float | None = None) -> bool:
    """True when background auto-wake has every precondition needed to run (not blocked on setup, login, cooldown, or pause)."""
    now = time.time() if now is None else now
    if published() is None:
        return False
    state, readable = _read_state_strict()
    if not readable or state is None:
        return False
    if (str(state.get("auto_wake_error") or "").startswith("paused:")
            or (state.get("wake_pending") and str(state.get("last_error") or "").startswith("paused:"))):
        return False
    if _active_probe_cooldown(now) is not None:
        return False
    if not dot_browser.profile_initialized() and not dot_browser.running():
        return False
    return True


def _activity_after_wake(activity: dict | None) -> float:
    if activity is None:
        return 0.0
    return max(
        float(activity.get("last_dot_activity") or 0.0),
        float(activity.get("last_subscription_activity") or 0.0),
    )


def _auto_wake_recovered(state: dict, reason: str, activity: dict | None) -> bool:
    last_at = float(state.get("auto_wake_at") or 0.0)
    if last_at <= 0 or activity is None:
        return False
    dot_act = float(activity.get("last_dot_activity") or 0.0)
    if reason == "queue_stalled":
        return dot_act > last_at
    if reason == "paused_retry":
        return _activity_after_wake(activity) > last_at
    if reason in ("subscription_expired", "renewal_stuck"):
        sub_exp = float(activity.get("subscription_expires") or 0.0)
        prev_sub = float(state.get("auto_wake_sub_expires") or 0.0)
        return sub_exp > max(prev_sub, last_at) or _activity_after_wake(activity) > last_at
    return False


def auto_wake_due(state: dict, reason: str, activity: dict | None, now: float) -> bool:
    if reason != "paused_retry":
        reconnect_at = float(state.get("at") or 0.0)
        if reconnect_at > 0 and now - reconnect_at < RECONNECT_WAKE_GRACE_SECONDS:
            return False
    last_at = float(state.get("auto_wake_at") or 0.0)
    if last_at <= 0:
        return True
    if _auto_wake_recovered(state, reason, activity):
        return now - last_at >= AUTO_WAKE_MIN_GAP_SECONDS
    tries = int(state.get("auto_wake_tries") or 0)
    if str(state.get("auto_wake_error") or "").startswith("paused:"):
        wait = RETRY_SECONDS
    elif tries >= AUTO_WAKE_MAX_TRIES:
        wait = SLOW_RETRY_SECONDS
    elif tries <= 1:
        wait = AUTO_WAKE_COOLDOWN_SECONDS
    else:
        wait = RETRY_SECONDS
    return now - last_at >= wait


def run_node(endpoint: str, *arguments: str) -> dict:
    try:
        node = str(runtime_paths.node_path())
    except runtime_paths.ToolMissing as exc:
        return {"ok": False, "step": "node", "error": str(exc)}
    try:
        argv, env = owned_process.direct([node, str(SCRIPT), endpoint, *arguments])
    except owned_process.OwnedProcessError as exc:
        return {"ok": False, "step": "node", "error": str(exc)}
    try:
        done = subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8",
                              timeout=RUN_SECONDS, creationflags=services.CREATE_NO_WINDOW, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "step": "timeout", "error": f"no result within {RUN_SECONDS} s"}
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    if not lines:
        return {"ok": False, "step": "node", "error": (done.stderr or "no output").strip()[-300:]}
    return json.loads(lines[-1])


def _host_old_names(state: dict, current_name: str | None = None) -> list[str]:
    """Only this host's recorded old plugin names are eligible for retirement. Never scan account-wide names."""
    return list(dict.fromkeys(
        n for n in (state.get("old_names") or [])
        if isinstance(n, str) and n.startswith(BASE_NAME + " ") and n != current_name
    ))


def given(state: dict, base: str, mcp: str) -> bool:
    """True when the record says the Dot was given this address and this link. A record without a fingerprint was written
    before links were fingerprinted, so it cannot say the link is the current one."""
    return state.get("url") == base and state.get("mcp_fp") == dot_health.mcp_fingerprint(mcp)


def _retry_wait(state: dict) -> float:
    """A Dot paused in ChatGPT is watched on the short wait: the owner's resume is picked up within it."""
    if str(state.get("last_error") or "").startswith("paused:"):
        return RETRY_SECONDS
    return SLOW_RETRY_SECONDS if state.get("tries", 0) >= MAX_TRIES else RETRY_SECONDS


def due(state: dict, base: str, now: float, mcp: str) -> bool:
    if given(state, base, mcp):
        # The plugin is connected, but either wake is still pending or old plugin retirement failed earlier.
        # Both retry independently on the retry schedule without requiring a new tunnel URL.
        needs_follow_up = bool(state.get("wake_pending")) or bool(_host_old_names(state, state.get("name")))
        return needs_follow_up and now - state.get("failed_at", 0) >= _retry_wait(state)
    # A new address, or the same address with a renewed Dot token (the link the Dot holds carries the old one).
    return not (state.get("failed_url") == base and now - state.get("failed_at", 0) < _retry_wait(state))


def reconnect_detailed(now: float | None = None, *, manual: bool = False) -> dict:
    """One reconnect attempt returning ``{"status": ..., "message": str | None}``.

    Statuses:
      - ``up_to_date``: the published URL/MCP link is already given, woken and cleaned up.
      - ``blocked``: a precondition is missing or in retry backoff (never misreported as ``up_to_date``).
      - ``updated`` / ``cleaned``: plugin registration/wake or deferred old-plugin cleanup succeeded.
      - ``failed``: an action ran and failed (recorded for retry).
    """
    now = time.time() if now is None else now
    if not RECONNECTING.acquire(blocking=False):
        return {"status": "blocked", "reason": "already_reconnecting", "message": _tr("Dot 重连正在进行中，请稍候")}
    try:
        return _reconnect_locked(now=now, manual=manual)
    finally:
        RECONNECTING.release()


def _reconnect_locked(now: float, *, manual: bool) -> dict:
    if not services.dot_ready():
        return {"status": "blocked", "reason": "dot_not_ready", "message": _tr("Dot2API 服务未运行，无法重连")}
    if not services.tunnel_pids():
        return {"status": "blocked", "reason": "tunnel_not_running", "message": _tr("隧道未启动，无法重连")}
    address = published()
    if address is None:
        return {"status": "blocked", "reason": "no_published_url", "message": _tr("隧道地址尚未发布，稍后再试")}
    base, mcp = address
    state, readable = _read_state_strict()
    if not readable or state is None:
        return {"status": "blocked", "reason": "state_unreadable", "message": _tr("Dot 连接记录文件损坏，无法重连")}

    already_given = given(state, base, mcp)
    pending_old = _host_old_names(state, state.get("name")) if already_given else []
    resuming = already_given and bool(state.get("wake_pending"))
    auto_wake_ready = False
    cleanup_ready = False
    wake_need = None
    activity = None

    if already_given and not resuming:
        db = services.LOG_DIR / "data" / "dot2api.sqlite3"
        activity = dot_health.queue_activity(db, now=now)
        if (str(state.get("auto_wake_error") or "").startswith("paused:")
                and _activity_after_wake(activity) > float(state.get("auto_wake_at") or 0.0)):
            cleared = {
                **{k: v for k, v in state.items() if k in _RECONNECT_KEYS},
                "auto_wake_error": None,
                "auto_wake_tries": 0,
                "auto_wake_reason": None,
            }
            if _save_reconnect_state(cleared):
                state = {**state, "auto_wake_error": None, "auto_wake_tries": 0, "auto_wake_reason": None}
        wake_need = dot_health.wake_reason(activity, now)
        if wake_need is None and str(state.get("auto_wake_error") or "").startswith("paused:"):
            wake_need = "paused_retry"
        auto_wake_ready = bool(wake_need) and (manual or auto_wake_due(state, wake_need, activity, now))
        cleanup_ready = bool(pending_old) and (manual or due(state, base, now, mcp))
        if wake_need is None and not pending_old:
            if state.get("auto_wake_tries") or state.get("auto_wake_error"):
                _save_reconnect_state({
                    **{k: v for k, v in state.items() if k in _RECONNECT_KEYS},
                    "auto_wake_tries": 0,
                    "auto_wake_error": None,
                    "auto_wake_reason": None,
                })
            return {"status": "up_to_date", "reason": "already_current", "message": _tr("隧道地址未变化，无需重连")}
        if not auto_wake_ready and not cleanup_ready:
            if wake_need:
                return {
                    "status": "blocked",
                    "reason": "auto_wake_backoff",
                    "wake_reason": wake_need,
                    "message": _tr("Dot 自动唤醒冷却中，稍后重试"),
                }
            return {"status": "blocked", "reason": "retry_backoff", "message": _tr("正在等待退避重试，稍后自动重连")}
    elif not manual and not due(state, base, now, mcp):
        return {"status": "blocked", "reason": "retry_backoff", "message": _tr("正在等待退避重试，稍后自动重连")}

    if not manual and dot_browser.login_window_open():
        return {
            "status": "blocked",
            "reason": "login_window_open",
            "message": _tr("Dot 登录窗口正在打开中，请先完成登录并关闭窗口后再重连"),
        }
    if not manual:
        cooldown_for = _active_probe_cooldown(now)
        if cooldown_for is not None:
            return {
                "status": "blocked",
                "reason": "probe_cooldown",
                "cooldown_for": cooldown_for,
                "message": _tr("Dot 专用浏览器探测冷却中，请先登录或稍后再试"),
            }
    if not dot_browser.running() and not dot_browser.profile_initialized():
        return {
            "status": "blocked",
            "reason": "browser_not_signed_in",
            "message": _tr("Dot 专用浏览器尚未登录 ChatGPT，请先点“登录 ChatGPT”"),
        }
    if not services.http_ok(f"{base}/readyz", timeout=10):
        return {"status": "blocked", "reason": "tunnel_unreachable", "message": _tr("隧道公网地址暂不可达（/readyz 未通过），稍后重试")}

    try:
        endpoint, browser_owner = dot_browser.ensure_running(background=True, allow_login_reuse=manual)
    except dot_browser.LoginWindowActiveError as exc:
        return {"status": "blocked", "reason": "login_window_open", "message": str(exc)}
    except (FileNotFoundError, RuntimeError, OSError) as exc:
        return {"status": "blocked", "reason": "browser_unavailable", "message": str(exc)}

    try:
        probe = run_node(endpoint, "probe")
        if not probe.get("ok"):
            if not manual and dot_browser.login_window_open():
                return {
                    "status": "blocked",
                    "reason": "login_window_open",
                    "message": _tr("Dot 登录窗口正在打开中，请先完成登录并关闭窗口后再重连"),
                }
            if not manual:
                _set_probe_cooldown("browser_probe_failed", now)
            return {
                "status": "blocked",
                "reason": "browser_probe_failed",
                "message": _tr("Dot 专用浏览器暂不可用（{0}），请稍后重试").format(probe.get("step") or "probe"),
            }
        if not probe.get("signedIn"):
            if not manual and dot_browser.login_window_open():
                return {
                    "status": "blocked",
                    "reason": "login_window_open",
                    "message": _tr("Dot 登录窗口正在打开中，请先完成登录并关闭窗口后再重连"),
                }
            if not manual:
                _set_probe_cooldown("not_signed_in", now)
            return {
                "status": "blocked",
                "reason": "not_signed_in",
                "message": _tr("Dot 专用浏览器尚未登录 ChatGPT，请先点“登录 ChatGPT”"),
            }
        clear_probe_cooldown()
        if auto_wake_ready:
            assert wake_need is not None
            reconnect_prev = {k: v for k, v in state.items() if k in _RECONNECT_KEYS}
            dot_act = float((activity or {}).get("last_dot_activity") or 0.0)
            sub_exp = float((activity or {}).get("subscription_expires") or 0.0)
            recovered = _auto_wake_recovered(state, wake_need, activity)
            fail_tries = 1 if recovered else int(state.get("auto_wake_tries") or 0) + 1
            ok_tries = 1 if (recovered or wake_need == "paused_retry") else int(state.get("auto_wake_tries") or 0) + 1
            reserved = {
                **reconnect_prev,
                "auto_wake_at": now,
                "auto_wake_reason": wake_need,
                "auto_wake_tries": fail_tries,
                "auto_wake_dot_activity": dot_act,
                "auto_wake_sub_expires": sub_exp,
            }
            if not _save_reconnect_state(reserved):
                return {
                    "status": "failed",
                    "wake_reason": wake_need,
                    "message": _tr("Dot 自动唤醒状态保存失败，已取消发送"),
                }
            with tempfile.TemporaryDirectory(prefix="agentcompass-dot-", ignore_cleanup_errors=True) as directory:
                message_file = Path(directory) / "message.txt"
                message_file.write_text(auto_wake_message(state["name"], wake_need), encoding="utf-8")
                woke = run_node(endpoint, "wake", str(message_file))
            if woke.get("ok"):
                if not _save_reconnect_state({
                    **reserved,
                    "auto_wake_tries": ok_tries,
                    "auto_wake_error": None,
                }):
                    return {
                        "status": "failed",
                        "wake_reason": wake_need,
                        "message": _tr("Dot 自动唤醒已发送，但状态保存失败（已记录冷却）"),
                    }
                reason_msgs = {
                    "queue_stalled": _tr("Dot 队列停滞，已自动发送唤醒消息"),
                    "subscription_expired": _tr("Dot 订阅已失效，已自动发送续订唤醒消息"),
                    "renewal_stuck": _tr("Dot 续期卡住，已自动发送续订唤醒消息"),
                    "paused_retry": _tr("已重新检查并唤醒暂停中的 Dot"),
                }
                msg = reason_msgs.get(wake_need, _tr("已自动唤醒 Dot"))
                return {"status": "woken", "wake_reason": wake_need, "message": msg if (manual or ok_tries == 1) else None}
            paused = woke.get("step") == "paused"
            if not _save_reconnect_state({
                **reserved,
                "auto_wake_tries": fail_tries,
                "auto_wake_error": ("paused: " if paused else "wake: ") + str(woke.get("step")),
            }):
                return {
                    "status": "failed",
                    "wake_reason": wake_need,
                    "message": _tr("Dot 自动唤醒失败且状态保存失败（已记录冷却）"),
                }
            if paused:
                msg = _tr("Dot 在 ChatGPT 中已暂停：请在 Dot 页面点“继续运行 你的 dot”，之后自动重试唤醒")
            else:
                msg = _tr("Dot 自动唤醒发送失败（{0}），稍后重试").format(str(woke.get("step")))
            return {"status": "failed", "wake_reason": wake_need, "message": msg if (manual or fail_tries == 1) else None}
        if cleanup_ready:
            cleaned = run_node(endpoint, "remove", *pending_old)
            reconnect_prev = {k: v for k, v in state.items() if k in _RECONNECT_KEYS}
            if cleaned.get("ok"):
                updated = {**reconnect_prev, "old_names": []}
                for key in ("failed_url", "failed_at", "tries", "last_error"):
                    updated.pop(key, None)
                _save_reconnect_state(updated)
                return {"status": "cleaned", "message": _tr("已清理 {0} 个旧 Dot 插件").format(len(pending_old))}
            tries = state.get("tries", 0) + 1
            _save_reconnect_state({
                **reconnect_prev,
                "failed_url": base,
                "failed_at": now,
                "tries": tries,
                "last_error": f"remove: {cleaned.get('step')}: {cleaned.get('error')}",
            })
            msg = _tr("旧 Dot 插件清理失败（{0}），稍后重试").format(f"{cleaned.get('step')}")
            return {"status": "failed", "message": msg if (manual or tries == 1) else None}

        # One name per address and link, so a retry after a half-finished attempt finds the plugin it already added.
        name = state["name"] if resuming else f"{BASE_NAME} {hashlib.sha1(mcp.encode()).hexdigest()[:6]}"
        if not resuming:
            with tempfile.TemporaryDirectory(prefix="agentcompass-dot-", ignore_cleanup_errors=True) as directory:
                url_file = Path(directory) / "url.txt"
                url_file.write_text(mcp, encoding="utf-8")
                result = run_node(endpoint, "register", name, DESCRIPTION, str(url_file))
            if not result.get("ok"):
                tries = state.get("tries", 0) + 1 if state.get("failed_url") == base else 1
                # The plugin may exist although a later step failed: remember its name so the next success removes it.
                orphans = list(dict.fromkeys([*state.get("old_names", []), name]))
                reconnect_prev = {k: v for k, v in state.items() if k in _RECONNECT_KEYS}
                _save_reconnect_state({
                    **reconnect_prev, "failed_url": base, "failed_at": now, "tries": tries, "old_names": orphans,
                    "last_error": f"{result.get('step')}: {result.get('error')}",
                })
                msg = _tr('Dot 连接地址更新失败（{0}），稍后重试').format(f"{result.get('step')}")
                return {"status": "failed", "message": msg if (manual or tries == 1) else None}
        # Only this host's recorded names are eligible. Never scan account-wide names for deletion.
        previous = list(dict.fromkeys(
            n for n in [*([] if resuming else [state.get("name")]), *state.get("old_names", [])]
            if isinstance(n, str) and n.startswith(BASE_NAME + " ") and n != name
        ))
        current = {"host": HOST, "url": base, "mcp_fp": dot_health.mcp_fingerprint(mcp), "name": name,
                   "at": state["at"] if resuming else now, "old_names": previous, "wake_pending": True}
        if not _save_reconnect_state(current):
            return {"status": "failed", "message": _tr('Dot 连接地址更新失败（{0}），稍后重试').format('state')}
        with tempfile.TemporaryDirectory(prefix="agentcompass-dot-", ignore_cleanup_errors=True) as directory:
            message_file = Path(directory) / "message.txt"
            message_file.write_text(wake_message(name), encoding="utf-8")
            woke = run_node(endpoint, "wake", str(message_file))
        if not woke.get("ok"):
            paused = woke.get("step") == "paused"
            _save_reconnect_state({
                **current, "failed_url": base, "failed_at": now, "tries": state.get("tries", 0) + 1,
                "last_error": ("paused: " if paused else "wake did not complete; it is sent again later: ") + str(woke.get("step")),
            })
            if paused:
                msg = _tr("Dot 在 ChatGPT 中已暂停：请在 Dot 页面点“继续运行 你的 dot”，之后自动重发连接消息")
                return {"status": "failed", "message": msg if (manual or not resuming) else None}
            msg = _tr("Dot 本机插件已连接；但没能给 Dot 发消息，稍后自动重发；其他主机连接未更改")
            return {"status": "failed", "message": msg if (manual or not resuming) else None}
        current["wake_pending"] = False
        current["auto_wake_at"] = now
        current["auto_wake_reason"] = None
        current["auto_wake_tries"] = 0
        current["auto_wake_error"] = None
        if not _save_reconnect_state(current):
            return {"status": "failed", "message": _tr('Dot 连接地址更新失败（{0}），稍后重试').format('state')}
        cleaned = run_node(endpoint, "remove", *previous) if previous else {"ok": True, "removed": []}
        if cleaned.get("ok"):
            _save_reconnect_state({**current, "old_names": []})
        else:
            _save_reconnect_state({
                **current,
                "failed_url": base,
                "failed_at": now,
                "tries": 1,
                "last_error": f"remove: {cleaned.get('step')}: {cleaned.get('error')}",
            })
        return {"status": "updated", "message": _tr('Dot 连接已自动更新到新地址（插件“{0}”）').format(f'{name}')}
    finally:
        if browser_owner:
            dot_browser.close(endpoint, owner=browser_owner)


def reconnect(now: float | None = None) -> str | None:
    """Background watcher entry: returns a user notification string when an action ran, or None when idle/blocked."""
    result = reconnect_detailed(now=now, manual=False)
    if result["status"] in ("up_to_date", "blocked"):
        return None
    return result.get("message")


def reconnect_manual(now: float | None = None) -> str:
    """Panel button entry: always returns an explicit status message, distinguishing up-to-date from blocked."""
    result = reconnect_detailed(now=now, manual=True)
    return result.get("message") or _tr("Dot 重连已完成")


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Reconnect or auto-wake the local Dot plugin.")
    parser.add_argument("--manual", action="store_true", help="Ignore retry and auto-wake backoff.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print one JSON result line.")
    args = parser.parse_args(argv)
    result = reconnect_detailed(manual=args.manual)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False))
    elif result.get("message"):
        print(result["message"])
    return 1 if result.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
