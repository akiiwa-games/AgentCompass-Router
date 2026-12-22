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

import gateways
import owned_process
import runtime_paths
from agentcompass import ports
from i18n import translate as _tr

CREATE_NO_WINDOW = 0x08000000
CHATGPT_URL = "https://chatgpt.com/"
SCRIPT = Path(__file__).resolve().parent / "dot_plugin.mjs"
_LOCK = threading.RLock()


class LoginWindowActiveError(RuntimeError):
    """Raised when background reconnect is blocked by an open visible login window."""


@dataclass
class BrowserInstance:
    """Ownership record for a Chrome instance launched (or claimed for login) on a CDP port."""

    token: str
    port: int
    endpoint: str
    mode: str  # "background" | "login"
    pid: int | None = None
    proc: subprocess.Popen | None = None


_ACTIVE: dict[int, BrowserInstance] = {}
_LOGIN_ACTIVITY_SEQ = 0


def _login_marker_path(profile: Path | None = None) -> Path:
    target = profile_dir() if profile is None else Path(profile)
    return target.parent / ".dot-login-activity"


def _mark_login_activity(profile: Path | None = None) -> None:
    """Record a login window open/close event both in-process and on disk for cross-process tray watchers."""
    global _LOGIN_ACTIVITY_SEQ
    with _LOCK:
        _LOGIN_ACTIVITY_SEQ += 1
        marker = _login_marker_path(profile)
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(f"{time.time_ns()}\n", encoding="utf-8", newline="\n")
        except OSError:
            pass


def login_activity_token(profile: Path | None = None) -> tuple[int, str]:
    """Opaque token that changes whenever the user opens or closes the dedicated login window."""
    marker = _login_marker_path(profile)
    disk = ""
    try:
        if marker.is_file():
            disk = marker.read_text(encoding="utf-8").strip()
    except OSError:
        disk = ""
    return (_LOGIN_ACTIVITY_SEQ, disk)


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


def _get(url: str, timeout: float = 3.0) -> dict | list | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read())
    except (OSError, urllib.error.URLError, ValueError):
        return None


def running(cdp: str | None = None) -> bool:
    base = endpoint() if cdp is None else cdp
    return isinstance(_get(f"{base}/json/version"), dict)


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


def login_window_open(cdp_port: int | None = None) -> bool:
    """True while a user-initiated visible login window is active on the dedicated port."""
    with _LOCK:
        target_port = port() if cdp_port is None else int(cdp_port)
        current = _ACTIVE.get(target_port)
        if current is None or current.mode != "login":
            return False
        if not running(current.endpoint):
            _ACTIVE.pop(target_port, None)
            _mark_login_activity()
            return False
        return True


def close(cdp: str | None = None, wait: float = 5.0, *, owner: BrowserInstance | None = None) -> bool:
    """Close the dedicated Chrome via CDP Browser.close (Node), falling back to terminating our owned process.

    When ``owner`` is supplied, only closes if that exact instance still owns the port; if a visible
    login window has since replaced a background instance, refuses to touch it and returns ``False``.
    """
    with _LOCK:
        base = endpoint() if cdp is None else cdp
        target_port = _port_from_endpoint(base)
        current = _ACTIVE.get(target_port)
        if owner is not None and (current is None or current.token != owner.token):
            return False
        if not running(base):
            target = owner if owner is not None else current
            terminated = False
            if target is not None and target.proc is not None and target.proc.poll() is None:
                _terminate_process(target.proc, target.pid)
                terminated = True
            if current is not None and (owner is None or current.token == owner.token):
                was_login = current.mode == "login"
                _ACTIVE.pop(target_port, None)
                if was_login:
                    _mark_login_activity()
            return terminated

        if _cdp_close_via_node(base):
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and running(base):
                time.sleep(0.2)

        if running(base):
            target = owner if owner is not None else current
            if target is not None and (target.proc is not None or target.pid is not None):
                _terminate_process(target.proc, target.pid)
                deadline = time.monotonic() + min(wait, 3.0)
                while time.monotonic() < deadline and running(base):
                    time.sleep(0.2)

        closed = not running(base)
        if closed and current is not None and (owner is None or current.token == owner.token):
            was_login = current.mode == "login"
            _ACTIVE.pop(target_port, None)
            if was_login:
                _mark_login_activity()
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
    ``FileNotFoundError`` if Chrome is missing, or ``RuntimeError`` (after terminating the launched
    Chrome process) if the debugging port does not respond in time.
    """
    with _LOCK:
        target_port = port() if cdp_port is None else int(cdp_port)
        cdp = endpoint(target_port)
        if background and not allow_login_reuse and login_window_open(target_port):
            raise LoginWindowActiveError(_tr("Dot 登录窗口正在打开中，请先完成登录并关闭窗口后再重连"))
        if running(cdp):
            if url.startswith("https://chatgpt.com") and not _has_chatgpt_tab(cdp):
                _open_tab(cdp, url)
            return cdp, None
        _ACTIVE.pop(target_port, None)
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
        while not running(cdp):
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
        )
        _ACTIVE[target_port] = instance
        return cdp, instance


def open_login(url: str = CHATGPT_URL, *, cdp_port: int | None = None, profile: Path | None = None) -> str:
    """Open a visible Chrome window on the dedicated Dot profile so the user can sign in to ChatGPT once."""
    with _LOCK:
        target_port = port() if cdp_port is None else int(cdp_port)
        cdp = endpoint(target_port)
        current = _ACTIVE.get(target_port)
        if running(cdp):
            if current is not None and current.mode == "background":
                close(cdp, owner=current)
            else:
                if current is None:
                    _ACTIVE[target_port] = BrowserInstance(
                        token=uuid.uuid4().hex,
                        port=target_port,
                        endpoint=cdp,
                        mode="login",
                    )
                _mark_login_activity(profile)
                _open_tab(cdp, url)
                return _tr("已在 Dot 专用浏览器打开 ChatGPT 页面（登录后请关闭窗口以便自动重连）")
        else:
            _ACTIVE.pop(target_port, None)
        ensure_running(url, background=False, cdp_port=target_port, profile=profile)
        _mark_login_activity(profile)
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
