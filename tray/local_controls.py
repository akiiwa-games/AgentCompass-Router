"""Local menu IPC. UI processes consume commands on their own event loop.

Only menu labels, checks and opaque action IDs cross this boundary. Requests and
receipts stay in the user's AgentCompass state directory; no network listener.
"""
from __future__ import annotations

from i18n import translate as _tr

import hashlib
import json
import os
from pathlib import Path
import time
import uuid

import psutil

DIRECTORY = Path.home() / ".agent-compass" / "controls"


def _event_names(directory: Path) -> tuple[str, str]:
    digest = hashlib.sha1(os.path.normcase(os.path.abspath(str(directory))).encode("utf-8")).hexdigest()[:12]
    return f"Local\\AgentCompassCtrl_{digest}_Req", f"Local\\AgentCompassCtrl_{digest}_Resp"


def _kernel32():
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.restype = kernel.OpenEventW.restype = ctypes.c_void_p
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.GetCurrentProcess.argtypes = []
    kernel.DuplicateHandle.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint32,
    ]
    kernel.DuplicateHandle.restype = ctypes.c_int
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    return kernel


def duplicate_event_handle(handle):
    if not handle or os.name != "nt":
        return None
    try:
        import ctypes

        kernel = _kernel32()
        proc = kernel.GetCurrentProcess()
        dup = ctypes.c_void_p()
        if kernel.DuplicateHandle(proc, handle, proc, ctypes.byref(dup), 0, False, 2):  # DUPLICATE_SAME_ACCESS
            return dup.value
    except Exception:
        return None
    return None


def _create_event(name: str):
    if os.name != "nt":
        return None
    try:
        return _kernel32().CreateEventW(None, False, False, name)
    except Exception:
        return None


def _signal_event(name: str) -> None:
    if os.name != "nt":
        return
    try:
        kernel = _kernel32()
        handle = kernel.OpenEventW(0x0002, False, name)  # EVENT_MODIFY_STATE
        if handle:
            try:
                kernel.SetEvent(handle)
            finally:
                kernel.CloseHandle(handle)
    except Exception:
        pass


def _close_event(handle) -> None:
    if handle and os.name == "nt":
        try:
            _kernel32().CloseHandle(handle)
        except Exception:
            pass


def component_directory(component: str) -> Path:
    if component != "usage-float":
        raise ValueError("Unknown tray component")
    return DIRECTORY / component


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.005)
    finally:
        temporary.unlink(missing_ok=True)


def read_snapshot(component: str) -> dict | None:
    try:
        path = component_directory(component) / "menu.json"
        if path.stat().st_size > 256 * 1024:
            return None
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        process = psutil.Process(snapshot["pid"])
        if not process.is_running() or process.create_time() > snapshot["started"]:
            return None
        return snapshot
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return None


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def send_action(component: str, action: str, timeout: float = 10) -> str:
    snapshot = read_snapshot(component)
    if snapshot is None:
        raise RuntimeError(_tr('{0} 界面未运行').format(f'{component}'))
    directory = component_directory(component)
    req_name, resp_name = _event_names(directory)
    resp_event = _create_event(resp_name)
    request = directory / f"{uuid.uuid4().hex}.request.json"
    response = request.with_name(request.name.replace(".request.", ".response."))
    deadline = time.monotonic() + timeout
    try:
        write_json(request, {"instance": snapshot["instance"], "action": action,
                             "expires": time.time() + timeout})
        if os.name == "nt" and action in ("show", "settings") and isinstance(snapshot.get("pid"), int):
            try:
                import ctypes

                ctypes.windll.user32.AllowSetForegroundWindow(int(snapshot["pid"]))
            except Exception:
                pass
        _signal_event(req_name)
        kernel = _kernel32() if resp_event else None
        while time.monotonic() < deadline:
            try:
                result = json.loads(response.read_text(encoding="utf-8"))
                if not result.get("ok"):
                    raise RuntimeError(result.get("error") or _tr("操作失败"))
                return result.get("message") or _tr("操作完成")
            except FileNotFoundError:
                remaining_ms = max(1, min(50, int((deadline - time.monotonic()) * 1000)))
                if kernel is not None and resp_event:
                    kernel.WaitForSingleObject(resp_event, remaining_ms)
                else:
                    time.sleep(0.01)
        raise TimeoutError(_tr('{0} 未响应，请重新打开界面').format(f'{component}'))
    finally:
        _close_event(resp_event)
        _safe_unlink(request)
        _safe_unlink(response)


class ControlServer:
    def __init__(self, component: str):
        self.directory = component_directory(component)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.instance = uuid.uuid4().hex
        self.started = time.time()
        self.actions = {}
        self.key = None
        self._req_name, self._resp_name = _event_names(self.directory)
        self._req_event = _create_event(self._req_name)
        self._closed = False

    def publish(self, items: list[dict], actions: dict) -> None:
        self.actions = actions
        key = json.dumps(items, ensure_ascii=False, sort_keys=True)
        path = self.directory / "menu.json"
        if key == self.key and path.is_file():
            return
        write_json(path, {"pid": os.getpid(), "started": self.started,
                   "instance": self.instance, "items": items})
        self.key = key

    def poll(self) -> None:
        for request in list(self.directory.glob("*.request.json"))[:20]:
            response = request.with_name(request.name.replace(".request.", ".response."))
            try:
                body = json.loads(request.read_text(encoding="utf-8"))
                if body.get("expires", 0) < time.time():
                    continue
                if body.get("instance") != self.instance:
                    raise RuntimeError(_tr("界面已重启，请重试"))
                action = self.actions.get(body.get("action"))
                if action is None:
                    raise RuntimeError(_tr("该操作当前不可用"))
                message = action()
                write_json(response, {"ok": True, "message": message if isinstance(message, str) else _tr("操作完成")})
                _safe_unlink(request)
                _signal_event(self._resp_name)
            except Exception as error:
                write_json(response, {"ok": False, "error": str(error)})
                _safe_unlink(request)
                _signal_event(self._resp_name)
            finally:
                _safe_unlink(request)

    def close(self) -> None:
        self._closed = True
        handle = getattr(self, "_req_event", None)
        self._req_event = None
        if handle and os.name == "nt":
            try:
                _kernel32().SetEvent(handle)
            except Exception:
                pass
        _close_event(handle)
        path = self.directory / "menu.json"
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("instance") == self.instance:
                path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
