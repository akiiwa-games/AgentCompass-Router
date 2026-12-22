"""Dedicated Chrome + CDP lifecycle for Dot automatic plugin reconnection.

Dot reconnects to ChatGPT through a dedicated persistent Chrome profile on its own loopback debugging port,
independent of the user's daily browser and with no Electron bridge or cookie migration.

- Background reconnect (`ensure_running(background=True)`) starts Chrome off-screen on the dedicated profile
  and ensures a `https://chatgpt.com` tab exists so `dot_plugin.mjs` can drive it over CDP.
- One-time sign-in (`open_login()`) launches (or raises) a visible Chrome window on the same profile so the
  user can sign in to ChatGPT once; subsequent reconnects reuse that persistent profile unattended.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

import gateways
import runtime_paths
from agentcompass import ports
from i18n import translate as _tr

CREATE_NO_WINDOW = 0x08000000
CHATGPT_URL = "https://chatgpt.com/"
_LOCK = threading.RLock()
_BACKGROUND_PIDS: set[int] = set()


def port() -> int:
    return ports.get("dot_browser")


def endpoint(cdp_port: int | None = None) -> str:
    return f"http://127.0.0.1:{port() if cdp_port is None else int(cdp_port)}"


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


def _cdp_command(cdp: str, method: str, params: dict | None = None) -> dict:
    from websockets.sync.client import connect

    version = _get(f"{cdp}/json/version")
    if not isinstance(version, dict) or not version.get("webSocketDebuggerUrl"):
        raise RuntimeError(_tr("Dot 浏览器未在运行"))
    with connect(version["webSocketDebuggerUrl"], max_size=None, open_timeout=5) as sock:
        sock.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            message = json.loads(sock.recv(timeout=10))
            if message.get("id") == 1:
                if "error" in message:
                    raise RuntimeError(f"CDP {method}: {message['error'].get('message')}")
                return message.get("result", {})


def close(cdp: str | None = None, wait: float = 5.0) -> bool:
    """Gracefully close the dedicated Chrome via CDP Browser.close."""
    base = endpoint() if cdp is None else cdp
    if not running(base):
        return False
    try:
        _cdp_command(base, "Browser.close")
    except Exception:
        return False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and running(base):
        time.sleep(0.2)
    return not running(base)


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
) -> tuple[str, bool]:
    """Ensure the dedicated Chrome + CDP is up with a ChatGPT tab.

    Returns ``(cdp_endpoint, started_by_us)``. Raises ``FileNotFoundError`` if Chrome is missing
    or ``RuntimeError`` if the debugging port does not respond in time.
    """
    with _LOCK:
        target_port = port() if cdp_port is None else int(cdp_port)
        cdp = endpoint(target_port)
        if running(cdp):
            if url.startswith("https://chatgpt.com") and not _has_chatgpt_tab(cdp):
                _open_tab(cdp, url)
            return cdp, False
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
        if background and proc.pid:
            _BACKGROUND_PIDS.add(proc.pid)
        deadline = time.monotonic() + timeout
        while not running(cdp):
            if time.monotonic() >= deadline:
                raise RuntimeError(_tr("Dot 专用浏览器没有启动（调试端口无响应）"))
            time.sleep(0.3)
        if url.startswith("https://chatgpt.com") and not _has_chatgpt_tab(cdp):
            _open_tab(cdp, url)
        return cdp, True


def open_login(url: str = CHATGPT_URL, *, cdp_port: int | None = None, profile: Path | None = None) -> str:
    """Open a visible Chrome window on the dedicated Dot profile so the user can sign in to ChatGPT once."""
    with _LOCK:
        target_port = port() if cdp_port is None else int(cdp_port)
        cdp = endpoint(target_port)
        if running(cdp):
            if _BACKGROUND_PIDS:
                close(cdp)
                _BACKGROUND_PIDS.clear()
            else:
                _open_tab(cdp, url)
                return _tr("已在 Dot 专用浏览器打开 ChatGPT 页面")
        ensure_running(url, background=False, cdp_port=target_port, profile=profile)
        return _tr("已打开 Dot 专用浏览器，请在里面登录 ChatGPT（登录一次后即可自动重连）")


def status(cdp_port: int | None = None, profile: Path | None = None) -> dict:
    """Read-only status summary for tray UI and diagnostics."""
    target_port = port() if cdp_port is None else int(cdp_port)
    cdp = endpoint(target_port)
    chrome = chrome_executable()
    target_profile = profile_dir() if profile is None else Path(profile)
    return {
        "chrome_found": chrome is not None,
        "chrome_path": str(chrome) if chrome is not None else "",
        "profile_dir": str(target_profile),
        "profile_ready": profile_initialized(target_profile),
        "running": running(cdp),
        "endpoint": cdp,
    }
