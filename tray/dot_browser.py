"""Dedicated Chrome + CDP lifecycle for Dot automatic plugin reconnection.

Dot reconnects to ChatGPT through a dedicated persistent Chrome profile on its own loopback debugging port,
independent of the user's daily browser and with no Electron bridge or cookie migration.

- Background reconnect (`ensure_running(background=True)`) starts Chrome off-screen on the dedicated profile
  and ensures a `https://chatgpt.com` tab exists so `dot_plugin.mjs` can drive it over CDP.
- One-time sign-in (`open_login()`) launches (or raises) a visible Chrome window on the same profile so the
  user can sign in to ChatGPT once; subsequent reconnects reuse that persistent profile unattended.
- Shutdown uses `dot_plugin.mjs close` over Node's built-in WebSocket (zero third-party Python dependencies),
  with process-tree termination fallback for instances we launched.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))
_SKILL_SCRIPTS = ROOT / "skills" / "agent-compass" / "scripts"
if str(_SKILL_SCRIPTS) not in sys.path:
    sys.path.append(str(_SKILL_SCRIPTS))

import gateways
import override_store
import owned_process
import runtime_paths
from agentcompass import ports
from i18n import translate as _tr

CREATE_NO_WINDOW = 0x08000000
CHATGPT_URL = "https://chatgpt.com/"
SCRIPT = Path(__file__).resolve().parent / "dot_plugin.mjs"
_LOCK = threading.RLock()


class CrossProcessRLock:
    """Thread- and process-safe re-entrant lock backed by an OS byte-range file lock.

    The OS kernel releases the lock automatically if the holding process exits or crashes.
    """

    def __init__(self, path_fn) -> None:
        self._path_fn = path_fn
        self._guard = threading.Lock()
        self._owner_tid: int | None = None
        self._depth = 0
        self._handle = None

    def acquire(self, blocking: bool = True, timeout: float = -1.0) -> bool:
        tid = threading.get_ident()
        deadline = None if (not blocking or timeout < 0) else (time.monotonic() + timeout)
        while True:
            with self._guard:
                if self._depth > 0:
                    if self._owner_tid == tid:
                        self._depth += 1
                        return True
                else:
                    lock_path = Path(self._path_fn())
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    handle = open(lock_path, "a+b")
                    try:
                        handle.seek(0)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        handle.close()
                        handle = None
                    if handle is not None:
                        self._owner_tid = tid
                        self._depth = 1
                        self._handle = handle
                        return True
            if not blocking:
                return False
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def release(self) -> None:
        tid = threading.get_ident()
        with self._guard:
            if self._depth <= 0 or self._owner_tid != tid:
                raise RuntimeError("cannot release un-acquired lock")
            self._depth -= 1
            if self._depth > 0:
                return
            handle = self._handle
            self._handle = None
            self._owner_tid = None
            if handle is not None:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                finally:
                    try:
                        handle.close()
                    except OSError:
                        pass

    def __enter__(self):
        if not self.acquire(blocking=True, timeout=30.0):
            raise TimeoutError("Timed out acquiring cross-process lock")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


class LoginWindowActiveError(RuntimeError):
    """Raised when background reconnect is blocked by an open visible login window."""


@dataclass
class BrowserInstance:
    """Ownership record for a Chrome instance launched on a CDP port."""

    token: str
    port: int
    endpoint: str
    mode: str  # "background" | "login"
    pid: int | None = None
    proc: subprocess.Popen | None = None
    profile: Path | None = None
    browser_id: str = ""


_ACTIVE: dict[int, BrowserInstance] = {}
_STATE_LOCKS: dict[Path, CrossProcessRLock] = {}
_LOGIN_ACTIVITY_SEQ = 0


def _state_path(profile: Path | None = None) -> Path:
    target = profile_dir() if profile is None else Path(profile)
    return target.parent / "dot-browser-state.json"


def _state_lock(profile: Path | None = None) -> CrossProcessRLock:
    lock_path = _state_path(profile).with_suffix(".lock")
    with _LOCK:
        lock = _STATE_LOCKS.get(lock_path)
        if lock is None:
            lock = CrossProcessRLock(lambda p=lock_path: p)
            _STATE_LOCKS[lock_path] = lock
        return lock


def _load_state(profile: Path | None = None) -> dict:
    path = _state_path(profile)
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                instances = data.get("instances")
                activity = data.get("login_activity")
                return {
                    "instances": dict(instances) if isinstance(instances, dict) else {},
                    "login_activity": int(activity) if isinstance(activity, int) else 0,
                }
    except (OSError, ValueError):
        pass
    return {"instances": {}, "login_activity": 0}


def _save_state(profile: Path | None, doc: dict) -> None:
    path = _state_path(profile)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        override_store.write(path, doc)
    except OSError:
        pass


def _get_instance(doc: dict, target_port: int, profile: Path | None = None) -> BrowserInstance | None:
    raw = doc.get("instances", {}).get(str(target_port))
    local = _ACTIVE.get(target_port)
    if isinstance(raw, dict) and raw.get("token"):
        proc = local.proc if (local is not None and local.token == raw["token"]) else None
        return BrowserInstance(
            token=str(raw["token"]),
            port=int(raw.get("port", target_port)),
            endpoint=str(raw.get("endpoint") or endpoint(target_port)),
            mode=str(raw.get("mode") or "background"),
            pid=raw.get("pid"),
            proc=proc,
            profile=Path(profile) if profile is not None else (local.profile if local is not None else None),
            browser_id=str(raw.get("browser_id") or ""),
        )
    return local


def _set_instance(doc: dict, inst: BrowserInstance) -> None:
    doc.setdefault("instances", {})[str(inst.port)] = {
        "token": inst.token,
        "port": inst.port,
        "endpoint": inst.endpoint,
        "mode": inst.mode,
        "pid": inst.pid,
        "browser_id": inst.browser_id,
        "owner_pid": os.getpid(),
    }
    _ACTIVE[inst.port] = inst


def _pop_instance(doc: dict, target_port: int) -> None:
    doc.setdefault("instances", {}).pop(str(target_port), None)
    _ACTIVE.pop(target_port, None)


def _bump_login_activity(doc: dict) -> None:
    global _LOGIN_ACTIVITY_SEQ
    _LOGIN_ACTIVITY_SEQ += 1
    doc["login_activity"] = int(doc.get("login_activity", 0)) + 1


def _mark_login_activity(profile: Path | None = None) -> None:
    """Record a login window open/close event both in-process and in shared state for cross-process watchers."""
    with _state_lock(profile):
        doc = _load_state(profile)
        _bump_login_activity(doc)
        _save_state(profile, doc)


def login_activity_token(profile: Path | None = None) -> tuple[int, int]:
    """Opaque token that changes whenever any process opens or observes closing of the dedicated login window."""
    doc = _load_state(profile)
    return (_LOGIN_ACTIVITY_SEQ, int(doc.get("login_activity", 0)))


def port() -> int:
    return ports.get("dot_browser")


def endpoint(cdp_port: int | None = None) -> str:
    return f"http://127.0.0.1:{port() if cdp_port is None else int(cdp_port)}"


def _port_from_endpoint(cdp: str) -> int:
    parsed = urllib.parse.urlparse(cdp)
    return parsed.port if parsed.port is not None else port()


def profile_dir() -> Path:
    configured = (os.environ.get("AGENTCOMPASS_DOT_BROWSER_PROFILE") or "").strip()
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "AgentCompass Dot Browser" / "chrome-profile"


def chrome_executable() -> Path | None:
    try:
        path = gateways.chrome_path()
    except runtime_paths.ToolMissing:
        return None
    return path if path.is_file() else None


def profile_initialized(profile: Path | None = None) -> bool:
    """True once the dedicated Chrome profile has been created and holds browser state."""
    root = profile_dir() if profile is None else Path(profile)
    return (root / "Default").is_dir() or (root / "Local State").is_file()


_STDLIB_URLOPEN = urllib.request.urlopen


def _get(url: str, timeout: float = 3.0) -> dict | list | None:
    if (
        urllib.request.urlopen is _STDLIB_URLOPEN
        and not hasattr(urllib.request.urlopen, "_mock_name")
    ):
        import services

        port_num = services._loopback_url_port(url)
        if port_num is not None and not services.loopback_port_listening(port_num):
            return None
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read())
    except (OSError, urllib.error.URLError, ValueError):
        return None


def running(cdp: str | None = None) -> bool:
    base = endpoint() if cdp is None else cdp
    return isinstance(_get(f"{base}/json/version"), dict)


def _browser_id(cdp: str) -> str:
    """The id Chrome gives one browser run (the last part of its browser debug socket), or "" when nothing answers."""
    info = _get(f"{cdp}/json/version")
    socket_url = info.get("webSocketDebuggerUrl") if isinstance(info, dict) else None
    return str(socket_url or "").rpartition("/")[2]


def _is_live(inst: BrowserInstance | None) -> bool:
    """True when the browser that answers on the port is the recorded one, not another program that took the port."""
    return inst is not None and bool(inst.browser_id) and _browser_id(inst.endpoint) == inst.browser_id


def _port_taken(cdp: str) -> RuntimeError:
    return RuntimeError(_tr("端口 {0} 已被其他程序占用，无法使用 Dot 专用浏览器").format(_port_from_endpoint(cdp)))


def pages(cdp: str | None = None) -> list[dict]:
    base = endpoint() if cdp is None else cdp
    data = _get(f"{base}/json/list")
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _open_tab(cdp: str, url: str) -> bool:
    encoded = urllib.parse.quote(url, safe=":/?&=%#")
    for method in ("PUT", "GET"):
        try:
            request = urllib.request.Request(f"{cdp}/json/new?{encoded}", method=method)
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read()
            return True
        except (OSError, urllib.error.URLError):
            continue
    return False


def _has_chatgpt_tab(cdp: str) -> bool:
    return any(
        p.get("type") == "page" and str(p.get("url") or "").startswith("https://chatgpt.com")
        for p in pages(cdp)
    )


def _terminate_process(proc: subprocess.Popen | None, pid: int | None = None) -> None:
    """Force-terminate a Chrome process we started, including its process tree on Windows."""
    target_pid = proc.pid if (proc is not None and getattr(proc, "pid", None)) else pid
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass
    if os.name == "nt" and target_pid:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(target_pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


def _cdp_close_via_node(cdp: str) -> bool:
    """Send CDP Browser.close through Node's built-in WebSocket via `dot_plugin.mjs close`."""
    try:
        node = str(runtime_paths.node_path())
        argv, env = owned_process.direct([node, str(SCRIPT), cdp, "close"])
        done = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            check=False,
        )
    except (runtime_paths.ToolMissing, owned_process.OwnedProcessError, subprocess.TimeoutExpired, OSError):
        return False
    lines = [line for line in (done.stdout or "").splitlines() if line.startswith("{")]
    if not lines:
        return False
    try:
        return bool(json.loads(lines[-1]).get("ok"))
    except ValueError:
        return False


def login_window_open(cdp_port: int | None = None, profile: Path | None = None) -> bool:
    """True while a user-initiated visible login window is active on the dedicated port (cross-process)."""
    with _state_lock(profile):
        target_port = port() if cdp_port is None else int(cdp_port)
        doc = _load_state(profile)
        current = _get_instance(doc, target_port, profile=profile)
        if current is None or current.mode != "login":
            return False
        if not _is_live(current):
            _pop_instance(doc, target_port)
            _bump_login_activity(doc)
            _save_state(profile, doc)
            return False
        return True


def close(
    cdp: str | None = None,
    wait: float = 5.0,
    *,
    owner: BrowserInstance | None = None,
    profile: Path | None = None,
) -> bool:
    """Close the dedicated Chrome via CDP Browser.close (Node), falling back to terminating our owned process.

    When ``owner`` is supplied, only closes if that exact instance still owns the port in shared state;
    if a visible login window in this or another process has since replaced a background instance,
    refuses to touch it and returns ``False``. A browser on the port that is not the recorded one is never closed.
    """
    target_profile = profile if profile is not None else (owner.profile if owner is not None else None)
    with _state_lock(target_profile):
        base = endpoint() if cdp is None else cdp
        target_port = _port_from_endpoint(base)
        doc = _load_state(target_profile)
        current = _get_instance(doc, target_port, profile=target_profile)
        if owner is not None and (current is None or current.token != owner.token):
            return False
        if not _is_live(current):
            target = owner if owner is not None else current
            terminated = False
            if target is not None and target.proc is not None and target.proc.poll() is None:
                _terminate_process(target.proc, target.pid)
                terminated = True
            if current is not None and (owner is None or current.token == owner.token):
                was_login = current.mode == "login"
                _pop_instance(doc, target_port)
                if was_login:
                    _bump_login_activity(doc)
                _save_state(target_profile, doc)
            return terminated

        if _cdp_close_via_node(base):
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and _is_live(current):
                time.sleep(0.2)

        if _is_live(current):
            target = owner if owner is not None else current
            if target is not None and (target.proc is not None or target.pid is not None):
                _terminate_process(target.proc, target.pid)
                deadline = time.monotonic() + min(wait, 3.0)
                while time.monotonic() < deadline and _is_live(current):
                    time.sleep(0.2)

        closed = not _is_live(current)
        if closed and current is not None and (owner is None or current.token == owner.token):
            was_login = current.mode == "login"
            _pop_instance(doc, target_port)
            if was_login:
                _bump_login_activity(doc)
            _save_state(target_profile, doc)
        return closed


def _launch_args(chrome: Path, cdp_port: int, profile: Path, url: str, *, background: bool) -> list[str]:
    argv = [
        str(chrome),
        f"--remote-debugging-port={cdp_port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if background:
        argv.extend(["--window-position=-32000,-32000", "--window-size=1280,900"])
    argv.append(url)
    return argv


def ensure_running(
    url: str = CHATGPT_URL,
    *,
    background: bool = True,
    timeout: float = 20.0,
    cdp_port: int | None = None,
    profile: Path | None = None,
    allow_login_reuse: bool = False,
) -> tuple[str, BrowserInstance | None]:
    """Ensure the dedicated Chrome + CDP is up with a ChatGPT tab.

    Returns ``(cdp_endpoint, owner)`` where ``owner`` is a ``BrowserInstance`` when this call
    started Chrome and ``None`` when an existing session was reused. Raises ``LoginWindowActiveError``
    if ``background=True`` and a visible login window is active (unless ``allow_login_reuse=True``),
    ``FileNotFoundError`` if Chrome is missing, or ``RuntimeError`` if another program holds the port or
    (after terminating the launched Chrome process) if the debugging port does not respond in time.
    """
    with _state_lock(profile):
        target_port = port() if cdp_port is None else int(cdp_port)
        cdp = endpoint(target_port)
        if background and not allow_login_reuse and login_window_open(target_port, profile=profile):
            raise LoginWindowActiveError(_tr("Dot 登录窗口正在打开中，请先完成登录并关闭窗口后再重连"))
        doc = _load_state(profile)
        prev = _get_instance(doc, target_port, profile=profile)
        if running(cdp):
            if not _is_live(prev):
                raise _port_taken(cdp)
            if url.startswith("https://chatgpt.com") and not _has_chatgpt_tab(cdp):
                _open_tab(cdp, url)
            return cdp, None
        if prev is not None:
            _pop_instance(doc, target_port)
            if prev.mode == "login":
                _bump_login_activity(doc)
            _save_state(profile, doc)
        chrome = chrome_executable()
        if chrome is None:
            raise FileNotFoundError(_tr("找不到 Chrome，无法启动 Dot 专用浏览器"))
        target_profile = profile_dir() if profile is None else Path(profile)
        target_profile.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            _launch_args(chrome, target_port, target_profile, url, background=background),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            close_fds=True,
        )
        deadline = time.monotonic() + timeout
        while not (browser_id := _browser_id(cdp)):
            if time.monotonic() >= deadline:
                _terminate_process(proc, proc.pid)
                raise RuntimeError(_tr("Dot 专用浏览器没有启动（调试端口无响应）"))
            time.sleep(0.3)
        instance = BrowserInstance(
            token=uuid.uuid4().hex,
            port=target_port,
            endpoint=cdp,
            mode="background" if background else "login",
            pid=proc.pid,
            proc=proc,
            profile=target_profile,
            browser_id=browser_id,
        )
        doc = _load_state(profile)
        _set_instance(doc, instance)
        _save_state(profile, doc)
        return cdp, instance


def open_login(url: str = CHATGPT_URL, *, cdp_port: int | None = None, profile: Path | None = None) -> str:
    """Open a visible Chrome window on the dedicated Dot profile so the user can sign in to ChatGPT once."""
    with _state_lock(profile):
        target_port = port() if cdp_port is None else int(cdp_port)
        cdp = endpoint(target_port)
        doc = _load_state(profile)
        current = _get_instance(doc, target_port, profile=profile)
        if running(cdp):
            if not _is_live(current):
                raise _port_taken(cdp)
            if current.mode == "background":
                if not close(cdp, owner=current, profile=profile):
                    raise RuntimeError(_tr("Dot 专用浏览器的后台窗口没能关闭，请稍后再点“登录 ChatGPT”"))
            else:
                _bump_login_activity(doc)
                _save_state(profile, doc)
                _open_tab(cdp, url)
                return _tr("已在 Dot 专用浏览器打开 ChatGPT 页面（登录后请关闭窗口以便自动重连）")
        elif current is not None:
            _pop_instance(doc, target_port)
            _save_state(profile, doc)
        ensure_running(url, background=False, cdp_port=target_port, profile=profile)
        doc = _load_state(profile)
        _bump_login_activity(doc)
        _save_state(profile, doc)
        return _tr("已打开 Dot 专用浏览器，请在里面登录 ChatGPT，登录后请关闭窗口以便自动重连")


def status(cdp_port: int | None = None, profile: Path | None = None, *, probe_running: bool = True) -> dict:
    """Read-only status summary for tray UI and diagnostics.

    Pass ``probe_running=False`` on the UI thread to avoid a synchronous loopback port probe.
    """
    target_port = port() if cdp_port is None else int(cdp_port)
    cdp = endpoint(target_port)
    chrome = chrome_executable()
    target_profile = profile_dir() if profile is None else Path(profile)
    return {
        "chrome_found": chrome is not None,
        "chrome_path": str(chrome) if chrome is not None else "",
        "profile_dir": str(target_profile),
        "profile_ready": profile_initialized(target_profile),
        "running": running(cdp) if probe_running else False,
        "endpoint": cdp,
    }
