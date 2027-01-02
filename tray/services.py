"""Start and stop Dot2API and the tray-managed local services without a console window."""

from __future__ import annotations

from i18n import Status, translate as _tr

import csv
from datetime import datetime, timedelta, timezone
import importlib
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import psutil
import easytier
import gateways
import local_controls
import component_launch
import plugins
import runtime_paths

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))
_SKILL_SCRIPTS = ROOT / "skills" / "agent-compass" / "scripts"
if str(_SKILL_SCRIPTS) not in sys.path:
    sys.path.append(str(_SKILL_SCRIPTS))
DOT_ROOT = plugins.plugin_root("dot2api")
USAGE_FLOAT_ROOT = plugins.plugin_root("usage-float")
USAGE_FLOAT_SCRIPT = USAGE_FLOAT_ROOT / "usage_float.py"
_component_lock = threading.Lock()
_component_children = {}
UPDATING_COMPONENTS = set()
STATE_DIR = Path.home() / ".agent-compass"
LOG_DIR = Path.home() / ".dot2api"
TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def safe_cwd(cwd: Path | str | None = None) -> Path:
    """Return a working directory that never sits inside ``<install_root>/app``."""
    default_dir = Path(sys.executable).resolve().parent if component_launch.frozen() else ROOT
    try:
        target = Path(cwd or default_dir).resolve()
    except OSError:
        target = default_dir
    for parent in (target, *target.parents):
        if parent.name.lower() in ("current", "previous") and parent.parent.name.lower() == "app":
            inst_root = parent.parent.parent
            return inst_root if inst_root.is_dir() else Path.home()
        if parent.name.lower() == "app" and (parent.parent / "runtime-info.json").is_file():
            return parent.parent
    return target if target.is_dir() else default_dir


def hidden_popen(args: list[str], env: dict[str, str], cwd: Path, log_path: Path, extra_flags: int = 0) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    options = {}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        exe_name = Path(args[0]).name.lower() if args else ""
        if "--hidden" in args or "--quit" in args or not exe_name.startswith(("electron", "pythonw", "agentcompass")):
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = 0
        options.update(startupinfo=startup, creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | extra_flags)
    with open(log_path, "ab", buffering=0) as log:
        return subprocess.Popen(
            args,
            cwd=str(safe_cwd(cwd)),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            **options,
        )


def run_hidden(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        text=True,
        errors="replace",
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
        check=False,
    )


_STDLIB_PSUTIL_NET_CONNECTIONS = psutil.net_connections
_WIN32_PROCESS_SNAPSHOT_CACHE: tuple[float, dict[str, list[int]]] | None = None
_WIN32_PROCESS_SNAPSHOT_TTL = 1.5


def _tcp_listener_pid(port: int) -> tuple[bool, int | None]:
    """Query IPv4 TCP listeners via GetExtendedTcpTable for a PID bound to 127.0.0.1 or 0.0.0.0."""
    if os.name != "nt":
        return False, None
    try:
        import ctypes
        from ctypes import wintypes

        iphlpapi = ctypes.windll.iphlpapi
        TCP_TABLE_OWNER_PID_LISTENER = 3
        AF_INET = 2
        size = wintypes.DWORD(0)
        ret = iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0)
        if ret not in (0, 122) or size.value < 4:
            return False, None
        for _ in range(3):
            buf = (ctypes.c_ubyte * max(size.value, 64))()
            size.value = len(buf)
            ret = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0)
            if ret == 0:
                break
            if ret != 122:
                return False, None
        else:
            return False, None
        count = ctypes.c_uint32.from_buffer_copy(bytes(buf[:4])).value
        raw = bytes(buf)
        target_nbo = socket.htons(port)
        stride = 24
        for idx in range(count):
            off = 4 + idx * stride
            if off + stride > len(raw):
                break
            local_addr = int.from_bytes(raw[off + 4:off + 8], "little")
            local_port = int.from_bytes(raw[off + 8:off + 10], "little")
            pid = int.from_bytes(raw[off + 20:off + 24], "little")
            if pid and local_port == target_nbo and local_addr in (0, 0x0100007F):
                return True, pid
        return True, None
    except Exception:
        return False, None


def listener_pid(port: int) -> int | None:
    """The process listening on a local TCP port, if any."""
    if (
        os.name == "nt"
        and psutil.net_connections is _STDLIB_PSUTIL_NET_CONNECTIONS
        and not hasattr(psutil.net_connections, "_mock_name")
    ):
        ok, pid = _tcp_listener_pid(port)
        if ok:
            return pid
    try:
        connections = psutil.net_connections(kind="tcp")
    except psutil.Error:
        return None
    for connection in connections:
        if (connection.status == psutil.CONN_LISTEN and connection.pid and connection.laddr
                and connection.laddr.port == port and connection.laddr.ip in ("127.0.0.1", "0.0.0.0")):
            return connection.pid
    return None


_STDLIB_URLOPEN = urllib.request.urlopen
_STDLIB_SUBPROCESS_RUN = subprocess.run


def _loopback_url_port(url: str) -> int | None:
    match = re.match(r"^http://(?:127\.0\.0\.1|localhost):(\d+)(?:/|$|\?)", str(url or ""), re.I)
    if not match:
        return None
    port = int(match.group(1))
    return port if 0 < port <= 65535 else None


def _tcp_table_has_listener(iphlpapi, family: int, port: int) -> bool:
    import ctypes
    from ctypes import wintypes

    TCP_TABLE_OWNER_PID_LISTENER = 3
    size = wintypes.DWORD(0)
    ret = iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0)
    if ret not in (0, 122) or size.value < 4:  # ERROR_INSUFFICIENT_BUFFER = 122
        return True
    for _ in range(3):
        buf = (ctypes.c_ubyte * max(size.value, 64))()
        size.value = len(buf)
        ret = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0)
        if ret == 0:
            break
        if ret != 122:
            return True
    else:
        return True
    count = ctypes.c_uint32.from_buffer_copy(bytes(buf[:4])).value
    raw = bytes(buf)
    target_nbo = socket.htons(port)
    if family == 2:  # AF_INET: MIB_TCPROW_OWNER_PID (6 * 4 = 24 bytes)
        stride = 24
        for idx in range(count):
            off = 4 + idx * stride
            if off + stride > len(raw):
                break
            local_addr = int.from_bytes(raw[off + 4:off + 8], "little")
            local_port = int.from_bytes(raw[off + 8:off + 10], "little")
            if local_port == target_nbo and (local_addr == 0 or (local_addr & 0xFF) == 127):
                return True
        return False
    if family == 23:  # AF_INET6: MIB_TCP6ROW_OWNER_PID (56 bytes)
        stride = 56
        v6_any = b"\x00" * 16
        v6_lo = b"\x00" * 15 + b"\x01"
        for idx in range(count):
            off = 4 + idx * stride
            if off + stride > len(raw):
                break
            local_addr = raw[off:off + 16]
            local_port = int.from_bytes(raw[off + 20:off + 22], "little")
            if local_port == target_nbo and local_addr in (v6_any, v6_lo):
                return True
        return False
    return True


def loopback_port_listening(port: int) -> bool:
    """Fast Win32 TCP listener table check to avoid ~2s loopback SYN timeouts on closed ports."""
    if os.name != "nt":
        return True
    try:
        import ctypes

        iphlpapi = ctypes.windll.iphlpapi
        if _tcp_table_has_listener(iphlpapi, 2, port):
            return True
        return _tcp_table_has_listener(iphlpapi, 23, port)
    except Exception:
        return True


def win32_pids_by_name(image_name: str) -> list[int] | None:
    """Enumerate PIDs matching ``image_name`` (case-insensitive) via CreateToolhelp32Snapshot."""
    global _WIN32_PROCESS_SNAPSHOT_CACHE
    if os.name != "nt":
        return None
    now_mono = time.monotonic()
    cached = _WIN32_PROCESS_SNAPSHOT_CACHE
    if cached is not None and now_mono - cached[0] < _WIN32_PROCESS_SNAPSHOT_TTL:
        return list(cached[1].get(image_name.lower(), ()))
    try:
        import ctypes
        from ctypes import wintypes

        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel.Process32FirstW.restype = wintypes.BOOL
        kernel.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel.Process32NextW.restype = wintypes.BOOL
        kernel.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]

        snap = kernel.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        invalid = ctypes.c_void_p(-1).value
        if not snap or snap == invalid:
            return None
        table: dict[str, list[int]] = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = kernel.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                name = str(entry.szExeFile or "").lower()
                if name:
                    table.setdefault(name, []).append(int(entry.th32ProcessID))
                ok = kernel.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel.CloseHandle(ctypes.c_void_p(snap))
        _WIN32_PROCESS_SNAPSHOT_CACHE = (now_mono, table)
        return list(table.get(image_name.lower(), ()))
    except Exception:
        return None


def http_ok(url: str, timeout: float = 3) -> bool:
    if (
        urllib.request.urlopen is _STDLIB_URLOPEN
        and not hasattr(urllib.request.urlopen, "_mock_name")
        and (port := _loopback_url_port(url)) is not None
        and not loopback_port_listening(port)
    ):
        return False
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def http_json(url: str, timeout: float = 3) -> dict | None:
    if (
        urllib.request.urlopen is _STDLIB_URLOPEN
        and not hasattr(urllib.request.urlopen, "_mock_name")
        and (port := _loopback_url_port(url)) is not None
        and not loopback_port_listening(port)
    ):
        return None
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            data = json.loads(response.read())
    except (OSError, urllib.error.URLError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def kill_pid(pid: int) -> None:
    run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"])


def dot_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DOT2API_DATA_DIR": str(LOG_DIR / "data"),
            "DOT2API_HOST": "127.0.0.1",
            "DOT2API_PORT": str(dot_port()),
            "DOT2API_CAPABILITY_URLS": "1",
            "DOT2API_DOH": "1",
            "DOT2API_QUEUE": "dot",
            "DOT2API_COMPLETION_TIMEOUT": "900",
            "DOT2API_TASK_TTL": "7200",
        }
    )
    uv_dir = str(uv_path().parent)
    env["PATH"] = uv_dir + os.pathsep + env.get("PATH", "")
    return env


def dot_port() -> int:
    from agentcompass import ports
    return ports.get("dot2api")


def uv_path() -> Path:
    return runtime_paths.uv_path()


def cloudflared_path() -> Path:
    return runtime_paths.cloudflared_path()


def dot_ready() -> bool:
    return http_ok(f"http://127.0.0.1:{dot_port()}/readyz")


def named_processes(name: str) -> list[psutil.Process]:
    """Filter in Windows before inspecting candidates; never read every process's command line."""
    pids: list[int] | None = None
    if (
        os.name == "nt"
        and subprocess.run is _STDLIB_SUBPROCESS_RUN
        and not hasattr(subprocess.run, "_mock_name")
    ):
        pids = win32_pids_by_name(name)
    if pids is None:
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace", check=True, timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        pids = [
            int(row[1])
            for row in csv.reader(io.StringIO(result.stdout))
            if len(row) >= 2 and row[0].lower() == name.lower() and row[1].isdigit()
        ]
    found = []
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            # The PID may have exited or been reused since the snapshot was taken.
            if proc.name().lower() == name.lower():
                found.append(proc)
        except psutil.Error:
            continue
    return found


_tunnel_lock = threading.Lock()
_tunnel_processes: list[psutil.Process] | None = None
_tunnel_checked = 0.0
TUNNEL_RETRY_SECONDS = 10


def tunnel_pids() -> list[int]:
    """Reuse known tunnel processes until they exit; share discovery across worker threads."""
    global _tunnel_processes, _tunnel_checked
    with _tunnel_lock:
        alive = []
        for proc in _tunnel_processes or []:
            try:
                # Process.is_running also checks creation time, protecting against PID reuse.
                if proc.is_running():
                    alive.append(proc)
            except psutil.Error:
                pass
        if alive:
            _tunnel_processes = alive
            return [proc.pid for proc in alive]
        if _tunnel_processes == [] and time.monotonic() - _tunnel_checked < TUNNEL_RETRY_SECONDS:
            return []
        found = []
        for proc in named_processes("cloudflared.exe"):
            try:
                arguments = proc.cmdline()
                dot_urls = {f"http://127.0.0.1:{dot_port()}", f"http://localhost:{dot_port()}"}
                if ("tunnel" in arguments and any(
                        arguments[index + 1] in dot_urls
                        for index, part in enumerate(arguments[:-1]) if part == "--url")):
                    found.append(proc)
            except psutil.Error:
                continue
        _tunnel_processes = found
        _tunnel_checked = time.monotonic()
        return [proc.pid for proc in found]


START_WAIT_SECONDS = 20
_dot_start_failure = ""


def _serve_failure(since: int = 0) -> str:
    """The last line serve.log gained after byte `since`: what this start's service said. The log is never truncated."""
    try:
        with (LOG_DIR / "serve.log").open("rb") as stream:
            stream.seek(since)
            lines = [line.strip() for line in stream.read().decode("utf-8", errors="replace").splitlines() if line.strip()]
    except OSError:
        return ""
    return lines[-1][:200] if lines else ""


def _launch_dot_server() -> str:
    """Start the service and wait until it answers or exits; "" when it answers, else why it did not."""
    log = LOG_DIR / "serve.log"
    since = log.stat().st_size if log.is_file() else 0
    server = hidden_popen(
        [str(uv_path()), "run", "--no-sync", "dot2api", "--data-dir", str(LOG_DIR / "data"), "serve"],
        dot_env(),
        DOT_ROOT,
        log,
    )
    deadline = time.monotonic() + START_WAIT_SECONDS
    while time.monotonic() < deadline:
        if dot_ready():
            return ""
        if server.poll() is not None:
            return _serve_failure(since) or f"exit {server.returncode}"
        time.sleep(0.5)
    # Started by this call and not answering: it is not left running beside the next start.
    kill_pid(server.pid)
    return _serve_failure(since) or _tr("{0} 秒内没有响应").format(START_WAIT_SECONDS)


def repair_dot2api_environment() -> bool:
    """Reinstall the dot2api package into the plugin's own environment. A folder rename leaves its editable link dangling."""
    done = run_hidden([str(uv_path()), "sync", "--reinstall-package", "dot2api", "--directory", str(DOT_ROOT)])
    return done.returncode == 0


def start_dot2api() -> str:
    """Start the service and the tunnel. The result says what happened: "started" only when the service answers."""
    global _dot_start_failure
    messages = []
    if dot_ready():
        messages.append(_tr("Dot2API 已在运行"))
        _dot_start_failure = ""
    else:
        try:
            uv_path()
        except runtime_paths.ToolMissing as error:
            return str(error)
        failure = _launch_dot_server()
        if failure and "No module named 'dot2api'" in failure and repair_dot2api_environment():
            failure = _launch_dot_server()
        _dot_start_failure = failure
        if failure:
            return _tr("Dot2API 启动失败：{0}").format(failure)
        messages.append(_tr("已启动 Dot2API"))
    messages.append(start_tunnel())
    return "；".join(messages)


def start_tunnel() -> str:
    """Start the quick tunnel to the service unless one runs; what happened, as one sentence."""
    global _tunnel_processes
    if tunnel_pids():
        return _tr("隧道已在运行")
    try:
        cloudflared = cloudflared_path()
    except runtime_paths.ToolMissing as error:
        return str(error)
    log = LOG_DIR / "tunnel.log"
    log.write_bytes(b"")
    tunnel = hidden_popen(
        [
            str(cloudflared),
            "tunnel",
            "--url",
            f"http://127.0.0.1:{dot_port()}",
            "--protocol",
            "http2",
            "--no-autoupdate",
        ],
        os.environ.copy(),
        ROOT,
        log,
    )
    with _tunnel_lock:
        _tunnel_processes = [psutil.Process(tunnel.pid)]
    return _tr("已启动隧道")


TUNNEL_STUCK_SECONDS = 5 * 60
TUNNEL_BACKOFF_MAX_SECONDS = 6 * 60 * 60
TUNNEL_LOG_FRESH_SECONDS = 120
_tunnel_down_since: float | None = None
_tunnel_rebuilt_at: float | None = None
_tunnel_rebuilds = 0


def tunnel_log_state() -> str:
    """What the tray's own tunnel says about itself: "registered" (its last word is a connection), "failing" (its last
    word is an error and the log is still moving) or "unknown"."""
    path = LOG_DIR / "tunnel.log"
    try:
        age = time.time() - path.stat().st_mtime
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 20000))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return "unknown"
    for line in reversed(lines):
        if "Registered tunnel connection" in line:
            return "registered"
        if " ERR " in line or "Retrying connection" in line:
            return "failing" if age < TUNNEL_LOG_FRESH_SECONDS else "unknown"
    return "unknown"


def internet_reachable() -> bool:
    """Whether this machine can open a connection to Cloudflare at all."""
    try:
        socket.create_connection(("api.trycloudflare.com", 443), timeout=5).close()
    except OSError:
        return False
    return True


def _rebuild_allowed(now: float) -> bool:
    """A replacement that did not bring the address back is repeated at half the rate each time, up to six hours."""
    if _tunnel_rebuilt_at is None:
        return True
    return now - _tunnel_rebuilt_at >= min(TUNNEL_STUCK_SECONDS * 2 ** _tunnel_rebuilds, TUNNEL_BACKOFF_MAX_SECONDS)


def _rebuild_tunnel(now: float, said: str) -> str:
    global _tunnel_down_since, _tunnel_rebuilt_at, _tunnel_rebuilds, _tunnel_processes
    _tunnel_down_since = None
    _tunnel_rebuilt_at = now
    _tunnel_rebuilds += 1
    for pid in tunnel_pids():     # the tunnels to this service's port, as stop_dot2api finds them
        kill_pid(pid)
    time.sleep(1)
    with _tunnel_lock:
        _tunnel_processes = None
    started = start_tunnel()
    return _tr(said) if capture_tunnel_url() else _tr("{0}；重建后没有拿到新地址：{1}").format(_tr(said), started)


def repair_tunnel(now: float | None = None) -> str | None:
    """Keep a tunnel to the service: start one when none runs, replace one that is wedged.

    A quick tunnel can lose its edge connection and stay up, retrying for days; its address then answers no one. That is
    told from "this machine cannot reach its own address" (a DNS filter, a proxy, no network) by two facts: the
    tunnel's own log says it is failing, and this machine can open a connection to Cloudflare. Without both, nothing is
    replaced. Each replacement that does not bring the address back waits twice as long as the one before. A new
    tunnel has a new address, which dot_reconnect gives to the Dot."""
    global _tunnel_down_since, _tunnel_rebuilds
    now = time.monotonic() if now is None else now
    if not dot_ready():
        _tunnel_down_since = None
        return None
    if not tunnel_pids():
        return _rebuild_tunnel(now, "Dot2API 隧道进程已退出，已重新启动") if _rebuild_allowed(now) else None
    try:
        base = json.loads((LOG_DIR / "connect.json").read_text(encoding="utf-8")).get("public_base_url")
    except (OSError, ValueError):
        base = None
    if not base:
        return None
    if http_ok(f"{base}/readyz", timeout=10):
        _tunnel_down_since = None
        _tunnel_rebuilds = 0
        return None
    if _tunnel_down_since is None:
        _tunnel_down_since = now
    if now - _tunnel_down_since < TUNNEL_STUCK_SECONDS:
        return None
    if tunnel_log_state() != "failing" or not internet_reachable() or not _rebuild_allowed(now):
        return None
    return _rebuild_tunnel(now, "Dot2API 隧道无响应，已重建")


def stop_dot2api(tunnel: bool = True) -> str:
    """Stop the server and, unless told to keep it, the tunnel (a new tunnel gets a new public address)."""
    pid = listener_pid(dot_port())
    if pid:
        kill_pid(pid)
    if tunnel:
        for tunnel_pid in tunnel_pids():
            kill_pid(tunnel_pid)
    return _tr("已停止 Dot2API") if tunnel else _tr("已停止 Dot2API 服务（隧道保留）")


def publish_tunnel(url: str) -> bool:
    path = LOG_DIR / "connect.json"
    if not path.is_file():
        return False
    data = json.loads(path.read_text(encoding="utf-8"))
    token = data.get("dot_token", "")
    if not token or data.get("public_base_url") == url:
        data["public_base_url"] = url
        if token and not data.get("mcp_url"):
            data["mcp_url"] = f"{url}/mcp/{token}"
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return False
    data["public_base_url"] = url
    data["mcp_url"] = f"{url}/mcp/{token}"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def capture_tunnel_url(timeout: float = 30) -> str:
    log = LOG_DIR / "tunnel.log"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.is_file():
            found = TUNNEL_URL.findall(log.read_text(encoding="utf-8", errors="replace"))
            if found:
                publish_tunnel(found[-1])
                return found[-1]
        time.sleep(1)
    return ""


def muse_ready() -> bool:
    return gateways.muse_ready(http_ok)


def start_muse2api() -> str:
    if muse_ready():
        return _tr("Muse2API 已在运行")
    if not gateways.muse_built():
        return _tr("Muse2API 还没有安装依赖，先在面板里检查更新")
    gateways.MUSE_HOME.mkdir(parents=True, exist_ok=True)
    hidden_popen(gateways.muse_command(), gateways.muse_env(), gateways.MUSE_HOME, gateways.MUSE_LOG)
    return _tr("已启动 Muse2API")


def stop_muse2api() -> str:
    pid = listener_pid(gateways.MUSE_PORT)
    if not pid:
        return _tr("Muse2API 未在运行")
    kill_pid(pid)    # /T also ends the headless Chrome the browser driver started
    return _tr("已停止 Muse2API")


def muse_label() -> Status:
    if "muse2api" in UPDATING_COMPONENTS:
        return Status(_tr("更新中"), "warn")
    if not gateways.muse_built():
        return Status(_tr("未安装"), "idle")
    if muse_ready():
        return Status(_tr("运行中"), "ok")
    if listener_pid(gateways.MUSE_PORT) is not None:
        return Status(_tr("启动中"), "warn")
    return Status(_tr("已停止"), "stopped")


# A fault takes the Dot out of dispatch: "error" needs the user's repair, "warn" ends by the tray or one click.
DOT_FAULT_LABELS = {
    "dot_credential_expired": ("凭据已过期，等待自动续期", "warn"),
    "dot_credential_revoked": ("凭据已被撤销", "error"),
    "dot_credential_unknown": ("凭据不在数据库中", "error"),
    "dot_plugin_not_connected": ("Dot 未连接到当前地址", "warn"),
    "dot_paused_in_chatgpt": ("Dot 在 ChatGPT 中已暂停", "warn"),
}


def dot_label() -> Status:
    if not dot_ready():
        if _dot_start_failure:
            return Status(_tr("启动失败：{0}").format(_dot_start_failure), "error")
        return Status(_tr("已停止"), "stopped")
    import dot_health
    fault = dot_health.credential_fault(Path.home(), os.environ) or dot_health.plugin_fault(
        Path.home(), STATE_DIR)
    if fault:
        text, kind = DOT_FAULT_LABELS[fault]
        return Status(_tr(text), kind)
    if not tunnel_pids():
        return Status(_tr("服务已开，隧道未开"), "warn")
    if _tunnel_down_since is not None:
        return Status(_tr("隧道无响应，将自动重建"), "warn")
    return Status(_tr("运行中"), "ok")


def node_path() -> Path:
    return runtime_paths.node_path()


def usage_float_label() -> Status:
    try:
        directory = Path(os.environ.get("ROUTER_STATE_DIR") or STATE_DIR)
        status = json.loads((directory / "mpv-provision-status.json").read_text(encoding="utf-8"))
        if status.get("status") in ("warning", "interrupted"):
            return Status(status["message"], "warn")
    except (OSError, ValueError, KeyError):
        pass
    if local_controls.read_snapshot("usage-float"):
        return Status(_tr("运行中"), "ok")
    child = _component_children.get("usage-float")
    if child and child.poll() is None:
        return Status(_tr("启动中"), "warn")
    return Status(_tr("已停止"), "stopped")


def stop_component_ui(component: str, timeout: float = 15) -> str:
    snapshot = local_controls.read_snapshot(component)
    if not snapshot:
        return _tr('{0} 界面未运行').format(f'{component}')
    process = psutil.Process(snapshot["pid"])
    local_controls.send_action(component, "quit")
    deadline = time.monotonic() + timeout
    while process.is_running() and time.monotonic() < deadline:
        time.sleep(0.05)
    if process.is_running():
        raise TimeoutError(_tr('{0} 界面尚未退出，保持当前版本').format(f'{component}'))
    return _tr('已关闭 {0} 界面').format(f'{component}')


def start_usage_float() -> str:
    if not USAGE_FLOAT_SCRIPT.is_file():
        return _tr("Usage Float 未安装")
    with _component_lock:
        child = _component_children.get("usage-float")
        if local_controls.read_snapshot("usage-float") or (child and child.poll() is None):
            return _tr("Usage Float 已在运行")
        env = os.environ.copy()
        env["AGENTCOMPASS_HOSTED"] = "1"
        _component_children["usage-float"] = hidden_popen(
            component_launch.command(ROOT / "tray" / "usage_float_host.py"), env, USAGE_FLOAT_ROOT,
            STATE_DIR / "usage-float.log")
    return _tr("已启动 Usage Float")


def component_action(component: str, action: str) -> str:
    if component in UPDATING_COMPONENTS:
        return _tr('{0} 更新中，请稍后操作').format(f'{component}')
    if local_controls.read_snapshot(component) is None:
        if component == "usage-float":
            if not USAGE_FLOAT_SCRIPT.is_file():
                plugin_start("usage-float")
            else:
                start_usage_float()
            if not USAGE_FLOAT_SCRIPT.is_file():
                return _tr("Usage Float 未安装")
        else:
            raise ValueError("Unknown component")
    deadline = time.monotonic() + 20
    while local_controls.read_snapshot(component) is None:
        if time.monotonic() >= deadline:
            raise TimeoutError(_tr('{0} 界面未就绪，详见日志').format(f'{component}'))
        time.sleep(0.1)
    return local_controls.send_action(component, action)


def start_all(config: dict | None = None) -> str:
    """Login start: each plugin when enabled and set to start with the tray."""
    config = config or plugins.load()
    messages = []
    if plugins.autostarts("dot2api", config):
        messages.append(start_dot2api())
    if plugins.autostarts("muse2api", config):
        messages.append(start_muse2api())
    if plugins.autostarts("usage-float", config) and USAGE_FLOAT_SCRIPT.is_file():
        messages.append(start_usage_float())
    if plugins.autostarts("easytier", config):
        started = easytier.start_if_stopped()
        if started:
            messages.append(started)
    return "；".join(messages) if messages else _tr("核心服务已就绪")


def restart_services(config: dict | None = None) -> str:
    """Restart the enabled bridges but keep the tunnel: a new tunnel means a new public address."""
    config = config or plugins.load()
    dot = plugins.enabled("dot2api", config)
    muse = plugins.enabled("muse2api", config)
    messages = []
    if dot:
        messages.append(stop_dot2api(tunnel=False))
    if muse:
        messages.append(stop_muse2api())
    time.sleep(1)
    if dot:
        messages.append(start_dot2api())
    if muse:
        messages.append(start_muse2api())
    return "；".join(messages) if messages else _tr("没有需要重启的服务")


def refresh_plugin_roots() -> None:
    """Refresh module-level root paths after a plugin is cloned into ~/.agent-compass/plugins/."""
    global DOT_ROOT, USAGE_FLOAT_ROOT, USAGE_FLOAT_SCRIPT
    DOT_ROOT = plugins.plugin_root("dot2api")
    USAGE_FLOAT_ROOT = plugins.plugin_root("usage-float")
    USAGE_FLOAT_SCRIPT = USAGE_FLOAT_ROOT / "usage_float.py"


# Start / stop per plugin, used by the main panel.
def plugin_start(plugin_id: str) -> str:
    if plugin_id not in plugins.BY_ID:
        raise ValueError(f"unknown plugin {plugin_id}")
    spec = plugins.BY_ID[plugin_id]
    root = plugins.plugin_root(plugin_id)
    install_message = ""
    if spec.repo and not (root / ".git").exists():
        import updates

        install_message = updates.ensure_plugin(plugin_id)
        refresh_plugin_roots()
    elif plugin_id in gateways.IDS and not gateways.built(plugin_id):
        import updates

        updates.prepare_gateway(plugin_id)    # cloned earlier but the build did not finish
    if plugin_id == "dot2api":
        return start_dot2api()
    if plugin_id == "muse2api":
        return start_muse2api()
    if plugin_id == "easytier":
        return easytier.start()
    if plugin_id == "usage-float":
        message = start_usage_float()
        return message + ("；" + install_message if install_message else "")
    raise ValueError(f"unknown plugin {plugin_id}")


def plugin_stop(plugin_id: str) -> str:
    if plugin_id == "dot2api":
        return stop_dot2api()
    if plugin_id == "muse2api":
        return stop_muse2api()
    if plugin_id == "easytier":
        return easytier.stop()
    if plugin_id == "usage-float":
        return stop_component_ui(plugin_id)
    raise ValueError(f"unknown plugin {plugin_id}")


def plugin_label(plugin_id: str) -> Status:
    if plugin_id == 'grok-bot':
        import grok_bot_cli
        reading = grok_bot_cli.snapshot()
        return Status(reading['label'], reading['kind'])
    return {"dot2api": dot_label, "muse2api": muse_label,
            "easytier": lambda: easytier.label(easytier.snapshot()), "usage-float": usage_float_label}[plugin_id]()


RENEW_WINDOW = 2 * 60 * 60
RENEW_STATE = STATE_DIR / "renewal.json"


def renewal_decision(
    remaining: int | None,
    task_status: str | None,
    told_missing: bool,
    told_stuck: bool,
) -> str | None:
    """Decide whether the tray should wake the Dot to renew, or tell the user."""
    if remaining is None or remaining <= 0:
        return None if told_missing else "missing"
    if remaining > RENEW_WINDOW or task_status in ("queued", "running"):
        return None
    if task_status in ("completed", "failed", "cancelled", "expired"):
        return None if told_stuck else "stuck"
    return "submit"


def _subscription_expires() -> float | None:
    import dot_health
    return dot_health.subscription_expires(database=LOG_DIR / "data" / "dot2api.sqlite3")


def _dot_auto_wake_managed() -> bool:
    import dot_reconnect
    return dot_reconnect.auto_wake_eligible()


def _renew_status(expires: float) -> str | None:
    database = LOG_DIR / "data" / "dot2api.sqlite3"
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT status FROM tasks WHERE idempotency_key=? ORDER BY created DESC LIMIT 1",
            (f"renew-{int(expires)}",),
        ).fetchone()
    finally:
        connection.close()
    return None if row is None else str(row[0])


def _renew_state() -> dict:
    if not RENEW_STATE.is_file():
        return {}
    try:
        data = json.loads(RENEW_STATE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _save_renew_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    RENEW_STATE.write_text(json.dumps(state), encoding="utf-8")


def _submit_renewal(expires: float) -> None:
    client = json.loads((LOG_DIR / "client.json").read_text(encoding="utf-8"))
    text = (
        "这是订阅续期。先再次订阅队列 dot 的 task.available，回调方式和上次相同。"
        "然后完成这条任务，result 为 {\"content\":\"续期已提交\"}。不要做其他事。"
    )
    body = json.dumps(
        {
            "queue": "dot",
            "instructions": text,
            "payload": {"messages": [{"role": "user", "content": text}], "marker": "dot-subscription-renew"},
            "idempotency_key": f"renew-{int(expires)}",
            "ttl_seconds": 3600,
        }
    ).encode()
    request = urllib.request.Request(
        str(client["base_url"]).rstrip("/") + "/v1/tasks",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {client['api_key']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()


TOKEN_RENEW_WINDOW = 7 * 24 * 60 * 60
TOKEN_FAILURE_REPEAT = 24 * 60 * 60
_token_renewal_failures: dict[str, tuple[str, float]] = {}    # principal -> (failure, when the user was told)


def _dot_cli(*arguments: str) -> str:
    done = run_hidden([str(uv_path()), "run", "--directory", str(DOT_ROOT), "--no-sync", "dot2api",
                      "--data-dir", str(LOG_DIR / "data"), *arguments])
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()    # never stdout: token-issue prints the token there
        raise RuntimeError(lines[-1][:200] if lines else f"exit {done.returncode}")
    return done.stdout.strip()


def _write_json(path: Path, data: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def renew_dot_tokens(now: float | None = None) -> str | None:
    """Issue a new caller token and a new Dot token when theirs end within a week or have ended; None when nothing was due.

    The caller token goes to client.json, only when that file names this machine's service (a remote service's key is
    not in this database). The Dot token goes to connect.json with its MCP link, which the reconnect (dot_reconnect)
    then gives to the Dot. Each token is issued and saved on its own, so one that cannot be issued never costs the
    other. The message names each token renewed or failed; a failure that lasts is said again every day. The old tokens run to their own end. Tokens are written by the files that own them and never
    printed or logged."""
    import dot_health
    now = time.time() if now is None else now
    database = LOG_DIR / "data" / "dot2api.sqlite3"
    client_path, connect_path = LOG_DIR / "client.json", LOG_DIR / "connect.json"
    if not (database.is_file() and client_path.is_file() and connect_path.is_file()):
        return None
    renewed, to_tell = [], []
    for principal, name, path, field in (("api", "调用方令牌", client_path, "api_key"),
                                         ("dot", "Dot 令牌", connect_path, "dot_token")):
        try:
            holder = json.loads(path.read_text(encoding="utf-8"))
            if principal != "api" or dot_health.is_local_service(holder.get("base_url")):
                row = dot_health.token_row(database, str(holder.get(field) or ""))
                if row is None or row[1] or row[0] - now < TOKEN_RENEW_WINDOW:
                    holder[field] = _dot_cli("token-issue", "--principal", principal)
                    if field == "dot_token" and holder.get("public_base_url"):
                        holder["mcp_url"] = f"{holder['public_base_url']}/mcp/{holder[field]}"
                    _write_json(path, holder)
                    renewed.append(_tr(name))
        except Exception as error:    # whatever stops one token must not stop the other
            failure = str(error)[:200]
            told, told_at = _token_renewal_failures.get(principal, ("", 0.0))
            if failure != told or now - told_at >= TOKEN_FAILURE_REPEAT:
                _token_renewal_failures[principal] = (failure, now)
                to_tell.append((_tr(name), failure))
        else:
            _token_renewal_failures.pop(principal, None)
    said = [_tr("Dot2API 已续期：{0}").format(_tr("、").join(renewed))] if renewed else []
    if to_tell:    # shortened so that both names fit in one notification
        said.append(_tr("Dot2API 凭据续期失败：{0}").format(
            "；".join(_tr("{0}：{1}").format(name, failure[:160 // len(to_tell)]) for name, failure in to_tell)))
    return "；".join(said) or None


def maintain_subscription() -> str | None:
    """Renew through the normal task queue during the last two hours, or say when that cannot work."""
    expires = _subscription_expires()
    remaining = None if expires is None else int(expires - time.time())
    status = None if expires is None else _renew_status(expires)
    state = _renew_state()
    if remaining is not None and remaining > RENEW_WINDOW:
        if state:
            _save_renew_state({})
        return None
    action = renewal_decision(
        remaining,
        status,
        bool(state.get("told_missing")),
        state.get("told_stuck") == (int(expires) if expires is not None else None),
    )
    if action == "missing":
        if _dot_auto_wake_managed():
            return None
        state["told_missing"] = True
        _save_renew_state(state)
        return _tr("Dot 订阅已失效。打开 ChatGPT，让 Dot 再订阅一次队列 dot 的 task.available。")
    if action == "stuck":
        if _dot_auto_wake_managed():
            return None
        state["told_stuck"] = int(expires)
        _save_renew_state(state)
        return _tr("续期任务没有延长订阅。打开 ChatGPT，让 Dot 再订阅一次。")
    if action == "submit":
        _submit_renewal(expires)
        return _tr("已请 Dot 续订。它会在队列里收到这条任务。")
    return None


# Capacity statistics: worker-hours and burn rates from the session logs, for the router's allocator.
CAPACITY_SCRIPT = ROOT / "tray" / "capacity_stats.py"
CAPACITY_INTERVAL = 300
_capacity: dict = {"proc": None, "started": None}


def capacity_tick(force: bool = False) -> bool:
    """Start one statistics pass in a low-priority child unless one is running or the last was under 5 minutes ago."""
    proc = _capacity["proc"]
    if proc is not None and proc.poll() is None:
        return False
    started = _capacity["started"]
    if not force and started is not None and time.monotonic() - started < CAPACITY_INTERVAL:
        return False
    _capacity["started"] = time.monotonic()
    child_cwd = Path(sys.executable).resolve().parent if component_launch.frozen() else ROOT
    _capacity["proc"] = hidden_popen(
        component_launch.command(CAPACITY_SCRIPT, "--once", "--quiet", windowed=False),
        os.environ.copy(),
        child_cwd,
        STATE_DIR / "capacity.log",
        BELOW_NORMAL_PRIORITY_CLASS,
    )
    return True


def stop_capacity() -> None:
    proc = _capacity["proc"]
    if proc is not None and proc.poll() is None:
        kill_pid(proc.pid)


# Usage collection: the router's own quota collector (skill script usage_collector.py), independent of Usage Float.
USAGE_COLLECT_SCRIPT = ROOT / "tray" / "usage_collect.py"
USAGE_COLLECT_INTERVAL = 300
USAGE_COLLECT_LOG_MAX_BYTES = 1_000_000
_usage_collect: dict = {"proc": None, "started": None}


def usage_collect_tick(force: bool = False) -> bool:
    """Start one collection pass in a low-priority child unless one is running or the last was under 5 minutes ago."""
    proc = _usage_collect["proc"]
    if proc is not None and proc.poll() is None:
        return False
    started = _usage_collect["started"]
    if not force and started is not None and time.monotonic() - started < USAGE_COLLECT_INTERVAL:
        return False
    _usage_collect["started"] = time.monotonic()
    child_cwd = Path(sys.executable).resolve().parent if component_launch.frozen() else ROOT
    log_path = STATE_DIR / "usage-collect.log"
    _bound_log_file(log_path, USAGE_COLLECT_LOG_MAX_BYTES)
    _usage_collect["proc"] = hidden_popen(
        component_launch.command(USAGE_COLLECT_SCRIPT, windowed=False),
        os.environ.copy(),
        child_cwd,
        log_path,
        BELOW_NORMAL_PRIORITY_CLASS,
    )
    return True


def stop_usage_collect() -> None:
    proc = _usage_collect["proc"]
    if proc is not None and proc.poll() is None:
        kill_pid(proc.pid)


# Dispatch notice recovery: restarts killed Paseo watchers (e.g. Antigravity's Windows job object) and sends due end notices.
DISPATCH_NOTICE_INTERVAL = 30
DISPATCH_NOTICE_MAX_INTERVAL = 600
DISPATCH_NOTICE_LOG_MAX_BYTES = 1_000_000
PASEO_REACHABLE_TIMEOUT = 0.2
_DISPATCH_NOTICE_ACTIVE = ("launching", "launched", "started")
_WATCHER_DONE_STATUSES = frozenset(
    {
        "delivered",
        "parent_unavailable",
        "delivery_failed",
        "creation_failed",
        "relaunched",
        "canceled",
        "resumed",
        "continued",
        "undelivered",
    }
)
_dispatch_notice: dict = {
    "proc": None,
    "started": None,
    "last_reasons": None,
    "interval": DISPATCH_NOTICE_INTERVAL,
    "doubled": False,
    "evaluated_reasons": None,
}
_verified_dispatch_index_dbs: dict[Path, tuple[int, int, int]] = {}


def ensure_dispatch_indexes(db: Path | None = None) -> None:
    """Install missing partial indexes on an existing dispatch registry once per file identity."""
    target = Path(db) if db is not None else _dispatch_db_path()
    try:
        st = target.stat()
    except OSError:
        return
    if not target.is_file():
        return
    key = target.resolve()
    sig = (st.st_ino, st.st_ctime_ns, st.st_size)
    if _verified_dispatch_index_dbs.get(key) == sig:
        return
    try:
        _router("dispatch_registry").ensure_indexes(path=target, timeout=1.0)
        post = target.stat()
        _verified_dispatch_index_dbs[key] = (post.st_ino, post.st_ctime_ns, post.st_size)
    except (sqlite3.Error, OSError, ValueError):
        pass


def _reset_dispatch_notice_backoff() -> None:
    _dispatch_notice.update(
        last_reasons=None,
        interval=DISPATCH_NOTICE_INTERVAL,
        doubled=False,
    )


def _dispatch_state_dir() -> Path:
    return Path(os.environ["ROUTER_STATE_DIR"]) if os.environ.get("ROUTER_STATE_DIR") else STATE_DIR


def _dispatch_db_path() -> Path:
    return Path(os.environ["ROUTER_DISPATCH_DB"]) if os.environ.get("ROUTER_DISPATCH_DB") else _dispatch_state_dir() / "dispatch.sqlite3"


def _parse_iso(stamp: object) -> datetime | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def _router(name: str):
    """A router module, imported on first use: every tray helper imports this module and only the notice gate reads the router."""
    return importlib.import_module(name)


def _in_create_send_window(row: dict | None, now: datetime) -> bool:
    if not isinstance(row, dict) or row.get("state") != "launching" or row.get("observed_at"):
        return False
    launched_at = _parse_iso(row.get("launched_at"))
    return launched_at is not None and now < launched_at + timedelta(seconds=_router("dispatch_registry").CREATE_SEND_WINDOW)


def _sqlite_locked(exc: sqlite3.Error) -> bool:
    name = getattr(exc, "sqlite_errorname", "") or ""
    if name in ("SQLITE_BUSY", "SQLITE_LOCKED") or name.startswith(("SQLITE_BUSY_", "SQLITE_LOCKED_")):
        return True
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


def _safe_dispatch_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and value[0].isalnum()
        and all(ch.isalnum() or ch in "-_" for ch in value)
    )


def _is_bridge_watcher_cmdline(cmdline: list[str], dispatch_id: str | None = None) -> bool:
    for idx, arg in enumerate(cmdline):
        if arg != "--watch":
            continue
        if not any(Path(prev).name == "paseo_dispatch_bridge.mjs" for prev in cmdline[:idx]):
            continue
        if dispatch_id is not None:
            return idx + 1 < len(cmdline) and cmdline[idx + 1] == dispatch_id
        return True
    return False


def _watcher_process_alive(pid: object, dispatch_id: str) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        cmdline = proc.cmdline()
    except (psutil.Error, OSError, ValueError):
        return False
    return _is_bridge_watcher_cmdline(cmdline, dispatch_id)


def _readable_receipt(dispatch_id: object, state_dir: Path, *, parent_id: object = None) -> dict | None:
    """Readable watcher receipt dict of `dispatch_id` (and matching `parent_id` when given), or None."""
    if not _safe_dispatch_id(dispatch_id):
        return None
    receipt_path = state_dir / "paseo-notifications" / f"{dispatch_id}.json"
    try:
        record = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("dispatch_id") != dispatch_id:
        return None
    rec_parent = record.get("parent_id")
    if not isinstance(rec_parent, str) or not rec_parent:
        return None
    if isinstance(parent_id, str) and parent_id and rec_parent != parent_id:
        return None
    return record


def _watcher_live(dispatch_id: object, state_dir: Path) -> bool:
    """True when `--watch <id>` has a readable active receipt and its watcher process is running."""
    record = _readable_receipt(dispatch_id, state_dir)
    if record is None or record.get("status") in _WATCHER_DONE_STATUSES:
        return False
    if (state_dir / "paseo-notifications" / f"{dispatch_id}.json.creation-failed").exists():
        return False
    return _watcher_process_alive(record.get("pid"), str(dispatch_id))


def _watcher_restartable(dispatch_id: object, state_dir: Path) -> bool:
    """True only where `observe` -> `ensureNotification` in `paseo_dispatch_bridge.mjs` would restart `--watch <id>`."""
    record = _readable_receipt(dispatch_id, state_dir)
    if record is None:
        return False
    if record.get("status") in _WATCHER_DONE_STATUSES:
        return False
    if (state_dir / "paseo-notifications" / f"{dispatch_id}.json.creation-failed").exists():
        return False
    return not _watcher_process_alive(record.get("pid"), str(dispatch_id))


def _missing_unconfirmed_receipt(row: dict, dispatch_id: object, state_dir: Path) -> bool:
    """True for a launched create or resume not yet observed bound whose receipt file was never written on disk."""
    if not _safe_dispatch_id(dispatch_id) or row.get("observed_at"):
        return False
    parent_id = row.get("parent_id")
    if not isinstance(parent_id, str) or not parent_id.strip() or parent_id == "top-level":
        return False
    if row.get("agent_id") and row.get("operation") != "resume":
        return False
    return not (state_dir / "paseo-notifications" / f"{dispatch_id}.json").exists()


def _receipt_proves_ending(row: dict, dispatch_id: object, state_dir: Path) -> bool:
    """True when `row` is not a parent follow-up and its readable receipt already proves an ending to the registry."""
    dispatch_registry = _router("dispatch_registry")
    if dispatch_registry.followed_up(row):
        return False
    record = _readable_receipt(dispatch_id, state_dir)
    if record is None:
        return False
    return dispatch_registry.state_from_receipt(row, record)[0] is not None


def _local_dispatch_notice_reasons(now: datetime | None = None) -> frozenset[tuple[str, str]]:
    """Dispatches and reasons for which a reconcile pass can change something now, before probing the local daemon."""
    db = _dispatch_db_path()
    if not db.is_file():
        return frozenset()
    dispatch_registry = _router("dispatch_registry")
    current = now or dispatch_registry.utcnow()
    try:
        stored = dispatch_registry.notice_gate_rows(path=db, timeout=0.5, now=current)
    except sqlite3.Error as exc:
        return frozenset({("*", "sqlite_locked")}) if _sqlite_locked(exc) else frozenset()
    except (OSError, ValueError):
        return frozenset()

    state_dir = _dispatch_state_dir()
    by_id = {
        r["dispatch_id"]: r
        for r in stored
        if isinstance(r, dict) and isinstance(r.get("dispatch_id"), str)
    }
    reasons: set[tuple[str, str]] = set()
    for row in stored:
        if not isinstance(row, dict) or row.get("dispatch_mode", "paseo") != "paseo":
            continue
        state = row.get("state")
        dispatch_id = row.get("dispatch_id")
        fb = row.get("fallback") if isinstance(row.get("fallback"), dict) else {}
        if _safe_dispatch_id(dispatch_id):
            if dispatch_registry.claim_stopped(row, current):
                reasons.add((str(dispatch_id), "stopped_fallback"))
            elif (
                dispatch_registry.takeover_allowed(row, current)
                and fb.get("state") == "retrying"
                and _safe_dispatch_id(fb.get("retry_of"))
                and not dispatch_registry.later(fb.get("retry_at"), current)
                and not _watcher_live(fb["retry_of"], state_dir)
                and (not _watcher_restartable(fb["retry_of"], state_dir) or not dispatch_registry.fallback_guard(row, current))
            ):
                reasons.add((str(dispatch_id), "due_retry"))
            elif dispatch_registry.fallback_expired(row, current):
                reasons.add((str(dispatch_id), "expired_fallback"))
        if state in _DISPATCH_NOTICE_ACTIVE:
            if not row.get("launched_at") or _in_create_send_window(row, current):
                continue
            if _watcher_restartable(dispatch_id, state_dir):
                reasons.add((str(dispatch_id), f"watcher:{state}"))
            elif _receipt_proves_ending(row, dispatch_id, state_dir):
                reasons.add((str(dispatch_id), "settle_receipt"))
            elif _missing_unconfirmed_receipt(row, dispatch_id, state_dir):
                reasons.add((str(dispatch_id), "missing_receipt"))
        elif state == "expired" and row.get("launched_at") and dispatch_registry.later(row.get("hard_until"), current):
            if _watcher_restartable(dispatch_id, state_dir):
                reasons.add((str(dispatch_id), "watcher:expired"))
            elif _receipt_proves_ending(row, dispatch_id, state_dir):
                reasons.add((str(dispatch_id), "settle_receipt"))
            elif _missing_unconfirmed_receipt(row, dispatch_id, state_dir):
                reasons.add((str(dispatch_id), "missing_receipt"))
        elif (
            state == "create_failed"
            and _safe_dispatch_id(dispatch_id)
            and dispatch_registry.takeover_allowed(row, current)
            and isinstance(row.get("parent_id"), str)
            and row["parent_id"].strip()
            and row["parent_id"] != "top-level"
            and row.get("end_notice") is None
            and not fb
            and any(
                isinstance(ev, dict) and ev.get("reason") in ("host_never_admitted_create", "host_never_bound_resume")
                for ev in (row.get("events") or ())
            )
            and not (state_dir / "paseo-notifications" / f"{dispatch_id}.json").exists()
        ):
            reasons.add((str(dispatch_id), "unnotified_deadline_failure"))
        elif dispatch_registry.fallback_guard(row, current):
            if not _safe_dispatch_id(dispatch_id):
                continue
            try:
                watch_id = dispatch_registry.current_attempt(dispatch_id, path=db)
            except sqlite3.Error as exc:
                if _sqlite_locked(exc):
                    reasons.add(("*", "sqlite_locked"))
                continue
            except (OSError, ValueError):
                continue
            cur = by_id.get(watch_id)
            if isinstance(cur, dict) and cur.get("launched_at"):
                if _in_create_send_window(cur, current):
                    continue
                cur_state = cur.get("state")
                if cur_state in _DISPATCH_NOTICE_ACTIVE or (
                    cur_state == "expired" and dispatch_registry.later(cur.get("hard_until"), current)
                ):
                    if _watcher_restartable(watch_id, state_dir):
                        reasons.add((str(watch_id), f"watcher:{cur_state}"))
                elif cur_state == "failed" and cur.get("agent_id") and _watcher_restartable(watch_id, state_dir):
                    reasons.add((str(watch_id), "chain_watcher"))
            else:
                for cand in stored:
                    if (
                        isinstance(cand, dict)
                        and dispatch_registry.chain_root(cand) == dispatch_id
                        and cand.get("state") == "failed"
                        and cand.get("launched_at")
                        and cand.get("agent_id")
                        and _watcher_restartable(cand.get("dispatch_id"), state_dir)
                    ):
                        reasons.add((str(cand["dispatch_id"]), "chain_watcher"))

    try:
        needs = dispatch_registry.needs_reader(path=db, timeout=0.5, now=current)
    except sqlite3.Error as exc:
        if _sqlite_locked(exc):
            reasons.add(("*", "sqlite_locked"))
        return frozenset(reasons)
    except (OSError, ValueError):
        return frozenset(reasons)

    if needs["needed"]:
        for did in needs["observe"]:
            if _watcher_restartable(did, state_dir):
                reasons.add((str(did), "awaiting_fallback"))
        if needs["due"] and _router("dispatch_flow").paseo_configured():
            for did in needs["due"]:
                parent_id = (by_id.get(did) or {}).get("parent_id")
                if _readable_receipt(did, state_dir, parent_id=parent_id) is not None:
                    reasons.add((str(did), "due_notice"))

    return frozenset(reasons)


def dispatch_notice_reasons(now: datetime | None = None) -> frozenset[tuple[str, str]]:
    """Dispatches and reasons for which a reconcile pass can make progress right now."""
    local = _local_dispatch_notice_reasons(now=now)
    if not local:
        return frozenset()
    if not _router("dispatch_flow").paseo_reachable(timeout=PASEO_REACHABLE_TIMEOUT):
        return frozenset()
    return local


def dispatch_notice_needed(now: datetime | None = None) -> bool:
    """True only when a reconcile pass can change something now and the local Paseo daemon answers."""
    reasons = dispatch_notice_reasons(now=now)
    _dispatch_notice["evaluated_reasons"] = reasons
    if not reasons:
        _reset_dispatch_notice_backoff()
        return False
    return True


def dispatch_reconcile_command() -> list[str] | None:
    """argv for `agentcompass dispatch --dispatch-action reconcile --carry-fallback` using the console CLI, never the windowed tray or `route_judge.py`."""
    tail = ["dispatch", "--dispatch-action", "reconcile", "--carry-fallback"]
    if component_launch.frozen():
        cli = Path(sys.executable).resolve().parent / "cli" / ("agentcompass.exe" if os.name == "nt" else "agentcompass")
        if cli.is_file():
            return [str(cli), *tail]
        found = shutil.which("agentcompass")
        return [found, *tail] if found else None
    scripts = component_launch.skill_scripts()
    if scripts is None:
        return None
    try:
        scripts = scripts.resolve()
    except OSError:
        pass
    python = Path(sys.executable)
    if os.name == "nt" and python.name.lower() == "pythonw.exe":
        console = python.with_name("python.exe")
        if console.is_file():
            python = console
    checkout_pkg = scripts.parents[2] / "agentcompass" if len(scripts.parents) > 2 else None
    if checkout_pkg is not None and (checkout_pkg / "__main__.py").is_file() and (scripts.parents[2] / "pyproject.toml").is_file():
        return [str(python), "-X", "utf8", str(checkout_pkg), *tail]
    installed_pkg = scripts.parents[3] if len(scripts.parents) > 3 else None
    if installed_pkg is not None and installed_pkg.name == "agentcompass" and (installed_pkg / "__main__.py").is_file():
        return [str(python), "-X", "utf8", str(installed_pkg), *tail]
    root_pkg = ROOT / "agentcompass"
    if (root_pkg / "__main__.py").is_file() and (ROOT / "pyproject.toml").is_file():
        return [str(python), "-X", "utf8", str(root_pkg), *tail]
    found = shutil.which("agentcompass")
    return [found, *tail] if found else None


def _bound_log_file(log_path: Path, max_bytes: int) -> None:
    try:
        if log_path.stat().st_size > max_bytes:
            os.replace(log_path, log_path.with_name(log_path.name + ".1"))
    except OSError:
        pass


def _bound_dispatch_notice_log(log_path: Path) -> None:
    _bound_log_file(log_path, DISPATCH_NOTICE_LOG_MAX_BYTES)


def dispatch_notice_tick(force: bool = False) -> bool:
    """Run one low-priority reconcile pass only when a pass can change something now."""
    proc = _dispatch_notice["proc"]
    if proc is not None and proc.poll() is None:
        return False
    started = _dispatch_notice["started"]
    if started is None:
        _reset_dispatch_notice_backoff()
    now_mono = time.monotonic()
    if not force and started is not None and now_mono - started < DISPATCH_NOTICE_INTERVAL:
        return False
    ensure_dispatch_indexes()
    _dispatch_notice["evaluated_reasons"] = None
    if not dispatch_notice_needed():
        _reset_dispatch_notice_backoff()
        return False
    reasons = _dispatch_notice["evaluated_reasons"] or frozenset({("*", "needed")})
    last_reasons = _dispatch_notice["last_reasons"]
    if last_reasons is not None:
        if reasons == last_reasons:
            if not _dispatch_notice["doubled"]:
                _dispatch_notice["interval"] = min(
                    _dispatch_notice["interval"] * 2,
                    DISPATCH_NOTICE_MAX_INTERVAL,
                )
                _dispatch_notice["doubled"] = True
            if not force and started is not None and now_mono - started < _dispatch_notice["interval"]:
                return False
        else:
            _dispatch_notice["interval"] = DISPATCH_NOTICE_INTERVAL
            _dispatch_notice["doubled"] = False
    _dispatch_notice["started"] = now_mono
    cmd = dispatch_reconcile_command()
    if cmd is None:
        return False
    state_dir = _dispatch_state_dir()
    env = os.environ.copy()
    default_state = Path.home() / ".agent-compass"
    if state_dir != default_state:
        env.setdefault("ROUTER_STATE_DIR", str(state_dir))
        env.setdefault("ROUTER_DISPATCH_DB", str(_dispatch_db_path()))
    child_cwd = Path(sys.executable).resolve().parent if component_launch.frozen() else ROOT
    log_path = state_dir / "dispatch-notice.log"
    _bound_dispatch_notice_log(log_path)
    try:
        _dispatch_notice["proc"] = hidden_popen(
            cmd,
            env,
            child_cwd,
            log_path,
            BELOW_NORMAL_PRIORITY_CLASS,
        )
    except OSError:
        _dispatch_notice["proc"] = None
        return False
    _dispatch_notice["last_reasons"] = reasons
    _dispatch_notice["doubled"] = False
    return True


def _non_watcher_descendants(pid: int) -> list[psutil.Process]:
    to_stop: list[psutil.Process] = []
    try:
        queue = list(psutil.Process(pid).children(recursive=False))
    except psutil.Error:
        return to_stop
    while queue:
        child = queue.pop(0)
        try:
            cmdline = child.cmdline()
        except psutil.Error:
            continue
        if _is_bridge_watcher_cmdline(cmdline):
            continue
        to_stop.append(child)
        try:
            queue.extend(child.children(recursive=False))
        except psutil.Error:
            continue
    return to_stop


def stop_dispatch_notice() -> None:
    """Stop an in-flight reconcile pass and its non-watcher bridge children while preserving `--watch` processes."""
    proc = _dispatch_notice["proc"]
    _dispatch_notice["proc"] = None
    if proc is None or proc.poll() is not None:
        return
    children = _non_watcher_descendants(proc.pid) if isinstance(proc, subprocess.Popen) else []
    for child in reversed(children):
        try:
            if child.is_running():
                child.terminate()
        except psutil.Error:
            pass
    try:
        proc.terminate()
    except OSError:
        pass
    if children:
        _gone, alive = psutil.wait_procs(children, timeout=3.0)
        for child in reversed(alive):
            try:
                child.kill()
            except psutil.Error:
                pass
    if isinstance(proc, subprocess.Popen):
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except OSError:
                pass
