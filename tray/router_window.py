"""AgentCompass main panel: decision compass, quota and live workers, routing settings, tray-hosted services.

Runs as its own pythonw process, like the network and update windows, so the tray thread never waits on it.
The tray starts that process hidden (prewarm) so its pages are built before the first open; closing the window
only hides it, and open_window() shows it again. All reads and actions run on worker threads.
This module holds the process plumbing and the window shell; the panel_* mixins build its pages.
"""
from __future__ import annotations

from i18n import translate as _tr, LocalizedSequence, tr

import ctypes
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import component_launch
import page_stack
import ui_theme as theme
import i18n
from panel_scoring import ScoringPage
from panel_quota import QuotaPage
from panel_policy import PolicyPage, SETTINGS, SETTING_ALIASES
from panel_models import ModelsTab
from panel_strategy import StrategyTab
from panel_system import SystemTab
from panel_plugins import PluginsPage
from panel_widgets import TITLE, freeze_redraw
import panel_widgets

_process = None
SHOW_EVENT = "Local\\AgentCompassWindowShow"  # created by the window process; open_window() sets it to show it
OFFSCREEN_PARK_POS = (-32000, -32000)
OFFSCREEN_THRESHOLD = -12000
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
PAGE_GROUPS = (
    ("运行概览", {"scoring": ("决策罗盘", "◎"), "quota": ("额度监控", "▤"), "plugins": ("托盘托管", "▦")}),
    ("设置", SETTINGS),
)
PAGES = LocalizedSequence((key, label, glyph) for _, group in PAGE_GROUPS for key, (label, glyph) in group.items())


def _kernel32():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.restype = kernel.CreateEventW.restype = kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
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
    return kernel


def _duplicate_handle(handle):
    if not handle or os.name != "nt":
        return None
    try:
        kernel = _kernel32()
        proc = kernel.GetCurrentProcess()
        dup = ctypes.c_void_p()
        if kernel.DuplicateHandle(proc, handle, proc, ctypes.byref(dup), 0, False, 2):  # DUPLICATE_SAME_ACCESS
            return dup.value
    except Exception:
        return None
    return None


def _top_hwnd(root) -> int:
    try:
        frame = int(root.wm_frame(), 16)
        if frame:
            return frame
    except Exception:
        pass
    try:
        return int(root.winfo_id())
    except Exception:
        return 0


def _set_parked_exstyle(hwnd: int, parked: bool) -> None:
    if not hwnd or os.name != "nt":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        set_long.restype = ctypes.c_ssize_t
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        ex = int(get_long(hwnd, _GWL_EXSTYLE))
        if parked:
            updated = (ex | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE) & ~(_WS_EX_APPWINDOW | _WS_EX_LAYERED)
        else:
            updated = (ex & ~(_WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE | _WS_EX_LAYERED)) | _WS_EX_APPWINDOW
        if updated != ex or (not parked and (ex & _WS_EX_LAYERED)):
            set_long(hwnd, _GWL_EXSTYLE, updated)
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
    except Exception:
        pass


def _clamp_to_visible_monitor(root, x: int, y: int) -> tuple[int, int]:
    if os.name != "nt" or hasattr(root.winfo_screenwidth, "_mock_name"):
        return int(x), int(y)
    try:
        from ctypes import wintypes

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        pt = wintypes.POINT(int(x) + 80, int(y) + 40)
        hmon = user32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
        if not hmon:
            return int(x), int(y)
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return int(x), int(y)
        rc = info.rcWork
        w = max(1, int(root.winfo_width() or 0))
        h = max(1, int(root.winfo_height() or 0))
        max_x = max(rc.left, rc.right - w)
        max_y = max(rc.top, rc.bottom - h)
        return max(rc.left, min(int(x), max_x)), max(rc.top, min(int(y), max_y))
    except Exception:
        return int(x), int(y)


def _present_on_top(root) -> None:
    """Bring a Tk window in front of other apps without calling ctypes ShowWindow on its root HWND."""
    if os.name != "nt" or hasattr(root.lift, "_mock_name") or hasattr(root.deiconify, "_mock_name"):
        return
    try:
        if root.state() == "iconic":
            root.deiconify()
        root.update_idletasks()
        root.attributes("-topmost", True)
        root.update_idletasks()
        root.attributes("-topmost", False)
        hwnd = _top_hwnd(root)
        if hwnd:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _is_parked_hwnd(hwnd: int) -> bool:
    return (
        bool(win32gui.GetWindowLong(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW)
        and not win32gui.IsIconic(hwnd)
        and win32gui.GetWindowRect(hwnd)[0] <= OFFSCREEN_THRESHOLD
    )


def warm_window_running() -> bool:
    kernel = _kernel32()
    handle = kernel.OpenEventW(0x00100000, False, SHOW_EVENT)  # SYNCHRONIZE
    if handle:
        kernel.CloseHandle(handle)
    return bool(handle)


def signal_warm_window() -> bool:
    """Ask the running window process to show itself; False when there is none."""
    kernel = _kernel32()
    handle = kernel.OpenEventW(0x0002, False, SHOW_EVENT)  # EVENT_MODIFY_STATE
    if not handle:
        return False
    try:
        ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY: let it come to the front
        return bool(kernel.SetEvent(handle))
    finally:
        kernel.CloseHandle(handle)


def _start(*args: str) -> None:
    global _process
    if _process is not None and _process.poll() is None:
        return
    _process = subprocess.Popen(component_launch.command(__file__, *args, "--parent", str(os.getpid())),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                close_fds=True, creationflags=0x08000000)


def open_window(page: str | None = None) -> None:
    """Show the panel: the warm process if one runs, else start it; never blocks the caller."""
    import win32con
    import win32gui

    if signal_warm_window():
        return
    # A panel from before the warm window has no show event.
    window = win32gui.FindWindow("TkTopLevel", TITLE)
    if window and win32gui.IsWindowVisible(window) and not _is_parked_hwnd(window):
        win32gui.ShowWindow(window, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(window)
        except Exception:
            win32gui.FlashWindow(window, True)
        return
    _start(*(["--page", page] if page else []))


def prewarm() -> None:
    """Start the panel hidden so its pages are built before the first open; the tray calls this once."""
    if not warm_window_running():
        _start("--hidden")


class Panel(ScoringPage, QuotaPage, PolicyPage, ModelsTab, StrategyTab, SystemTab, PluginsPage):
    def __init__(self, root, page: str = "scoring"):
        import tkinter as tk
        from tkinter import ttk

        self.tk, self.ttk = tk, ttk
        self.root = root
        self.results = queue.Queue()
        self.busy_jobs = 0
        self.closing = False
        self.long_jobs: list[threading.Thread] = []
        theme.apply(root, TITLE, "1120x680" if i18n.is_en() else "1020x660", (880, 560))
        self.mono = theme.mono_font(root)
        self.status = tk.StringVar(value=_tr("就绪"))
        self.plan_result = None
        self.ledger_rows = []
        self.breakdown_rows = []
        self.models = {}
        self.data = None
        self.auto_replayed = False
        self._generation = 0
        self._cards_cache = None
        self._startup_version = None
        self._version_checked_at = 0.0
        self._version_superseded = False
        self._superseded_notified = False
        self._show_signaled = False
        self._offscreen_parking = False
        self._parked_hidden = False
        self._parked_pos = None
        self._parked_dialogs = []
        root.bind("<<PanelResult>>", lambda e: self.drain_results())
        root.bind("<<PanelShow>>", lambda e: self._consume_show_signal())
        root.bind("<<PrevWindow>>", self.tab_back)
        root.bind("<Button-1>", lambda e: self.close_model_menu(), add="+")
        with freeze_redraw(self.root):
            self.build_shell(page)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._poll_id = root.after(80, self.poll)
        self.prebuild = False  # start_prebuild(), once the window is on screen

    def build_shell(self, page):
        tk, ttk, root = self.tk, self.ttk, self.root

        shell = tk.Frame(root, bg=theme.BG)
        self.shell = shell
        shell.pack(fill="both", expand=True)
        self.build_sidebar(shell)
        main = tk.Frame(shell, bg=theme.BG)
        main.pack(side="left", fill="both", expand=True)
        footer = tk.Frame(main, bg=theme.CARD, highlightthickness=1, highlightbackground=theme.BORDER)
        footer.pack(side="bottom", fill="x")
        tk.Label(footer, textvariable=self.status, bg=theme.CARD, fg=theme.MUTED, font=(theme.FONT, 9),
                 anchor="w").pack(side="left", padx=12, pady=3)
        self.content = ttk.Frame(main, padding=(18, 14, 18, 12))
        self.content.pack(fill="both", expand=True)
        self.content.pack_propagate(False)
        self.page_stack = page_stack.PageStack(self.content)
        self.pages = {}
        for key, _, _ in PAGES:
            self.pages[key] = ttk.Frame(self.content)  # stacked by page_stack on first show or by prebuild_next()
        self.built = set()
        self.stale = set()
        self.prebuild_finished = False
        self._prebuild_not_before = 0.0
        self.show(page if page in self.pages or page in SETTING_ALIASES else "scoring")

    def change_language(self, lang):
        """Rebuild display widgets; preserve worker ownership and discard stale UI callbacks."""
        if getattr(self, "score_saving", False) or getattr(self, "tuning_saving", False):
            if "system" in self.built:
                self.language_box.set("English" if i18n.is_en() else "简体中文")
            self.status.set(_tr("正在保存，请完成后再切换语言"))
            return
        lang = self.data_module().save_ui_language(lang)
        self.close_model_menu()
        if hasattr(self, "_cancel_catalog_defer_timer"):
            self._cancel_catalog_defer_timer()
        cwd_dialog = getattr(self, "cwd_dialog", None)
        if cwd_dialog is not None and cwd_dialog.winfo_exists():
            cwd_dialog.destroy()
        page = self.current
        dialog = getattr(self, "boost_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.destroy()
        self._parked_dialogs = []
        self._generation += 1
        with freeze_redraw(self.root):
            self.shell.destroy()
            # These caches refer to destroyed widgets, not the underlying account/model data.
            for name in ("quota_shape", "account_shape", "_cards_cache", "_rendered_workers_snapshot",
                         "_rendered_quota_cards_snapshot", "_rendered_cli_rows", "_rendered_boost",
                         "model_shape", "model_widgets", "model_inventory"):
                self.__dict__.pop(name, None)
            self._dna_redraw_pending = False
            self.build_shell(page)
        if self.prebuild:
            self.schedule_prebuild()
        self.status.set(tr("已切换界面语言为简体中文", "Language switched to English"))

    # ---------- plumbing ----------

    def run(self, work, done=None, message: str | None = None, long: bool = False):
        """Run work() on a thread; done(result) runs on the UI thread. Errors land in the status bar."""
        if self.closing:
            return
        if message:
            self.status.set(message)
        self.busy_jobs += 1
        generation = self._generation

        def runner():
            try:
                self.results.put((generation, done, work(), None))
            except Exception as exc:
                panel_widgets.log_error(exc)
                self.results.put((generation, done, None, exc))
            try:
                if not self.closing:
                    self.root.event_generate("<<PanelResult>>", when="tail")
            except Exception:
                pass
        thread = threading.Thread(target=runner, daemon=not long)
        if long:
            self.long_jobs.append(thread)
        thread.start()

    def drain_results(self):
        if self.closing:
            return
        try:
            while True:
                generation, done, value, error = self.results.get_nowait()
                self.busy_jobs -= 1
                self.trim_due = True  # a fill touches memory; give it back once the hidden window is idle
                if generation != self._generation:
                    continue
                if error is not None:
                    self.status.set(_tr('操作失败：{0}').format(f'{error}'))
                    continue
                try:
                    if done:
                        done(value)
                    elif isinstance(value, str) and value:
                        self.status.set(value)
                except Exception as exc:
                    panel_widgets.log_error(exc)
                    self.status.set(_tr('界面更新失败：{0}').format(f'{exc}'))
                if not self.prebuild_finished and not self.busy_jobs:
                    self._prebuild_not_before = time.monotonic() + self.PREBUILD_DELAY_MS / 1000
        except queue.Empty:
            pass
        if self.hidden() and self.busy_jobs == 0 and getattr(self, "_offscreen_parking", False):
            try:
                self.root.update_idletasks()
            except Exception:
                pass

    def _read_disk_version(self) -> str:
        try:
            import updates

            return str(updates.local_version() or "")
        except Exception:
            return ""

    def version_superseded(self) -> bool:
        if getattr(self, "_version_superseded", False):
            return True
        if getattr(self, "_startup_version", None) is None:
            self._startup_version = self._read_disk_version()
            self._version_checked_at = time.monotonic()
            return False
        now = time.monotonic()
        if now - getattr(self, "_version_checked_at", 0.0) < 2.0:
            return False
        self._version_checked_at = now
        startup_ver = getattr(self, "_startup_version", "")
        if not startup_ver or startup_ver == "0.0.0":
            return False
        cur_ver = self._read_disk_version()
        if cur_ver and cur_ver != "0.0.0" and cur_ver != startup_ver:
            self._version_superseded = True
            return True
        return False

    def _release_show_event(self) -> None:
        self._show_waiter_stop = True
        handle = getattr(self, "show_event", None)
        self.show_event = None
        if handle:
            try:
                kernel = _kernel32()
                kernel.SetEvent(handle)
                kernel.CloseHandle(handle)
            except Exception:
                pass
        self.resident = False

    def poll(self):
        if self.closing:
            self._release_show_event()
            if not any(t.is_alive() for t in self.long_jobs):
                import updates
                updates.abandon_usage_float_mpv()
                os._exit(0)
            self._poll_id = self.root.after(30, self.poll)
            return
        self.drain_results()
        if getattr(self, "_show_signaled", False) or self.show_requested():
            self._show_signaled = False
            self.reveal()
        hidden = self.hidden()
        parent_ok = self.parent_alive()
        if not parent_ok:
            self._version_checked_at = 0.0
        superseded = self.version_superseded()
        if not parent_ok or superseded:
            self._release_show_event()
        if hidden and (not parent_ok or superseded) and not any(t.is_alive() for t in self.long_jobs):
            import updates
            updates.abandon_usage_float_mpv()
            os._exit(0)  # the tray that kept this window warm is gone or code package was upgraded
        if not hidden and superseded and not getattr(self, "_superseded_notified", False):
            self._superseded_notified = True
            self.status.set(_tr("AgentCompass 已更新到新版本，关闭后重新打开即为新版"))
            try:
                self.root.title(f"{TITLE} ({_tr('旧版本')})")
            except Exception:
                pass
        if hidden and self.trim_due and not self.busy_jobs and not (self.prebuild and not self.prebuild_finished):
            self.trim_due = False
            self.trim_memory()
        if not hidden and getattr(self, '_boost_refreshed', None) is not None \
                and time.monotonic() - self._boost_refreshed >= 60:
            self.load_boost()
        if not hidden and self.current == "quota" and not self.busy_jobs \
                and getattr(self, "_quota_refreshed", None) is not None \
                and time.monotonic() - self._quota_refreshed >= 15:
            self.load_quota(True)
        self._poll_id = self.root.after(100 if hidden else 30, self.poll)

    # ---------- warm window ----------

    resident = False  # closing hides the window; the process stays for the next open
    trim_due = False  # hidden and touched since the last trim
    prebuild_finished = False
    show_event = None
    parent_handle = None

    def _consume_show_signal(self) -> None:
        if getattr(self, "_show_signaled", False) and not self.closing:
            self._show_signaled = False
            self.reveal()

    def stay_resident(self, event, parent_pid: int) -> None:
        """Keep this process after the window closes while the tray `parent_pid` runs; `event` asks it to show."""
        self.show_event = event
        self._show_waiter_stop = False
        if parent_pid:
            self.parent_handle = _kernel32().OpenProcess(0x00100000, False, parent_pid)  # SYNCHRONIZE
        self.resident = bool(self.show_event and self.parent_handle)
        if (
            self.resident
            and os.name == "nt"
            and isinstance(event, int)
            and event > 0
            and type(self.root).__module__.startswith("tkinter")
            and not hasattr(self.root, "_mock_name")
        ):
            wait_handle = _duplicate_handle(event)
            if wait_handle:
                def _wait_show():
                    kernel = _kernel32()
                    try:
                        while not self.closing and not getattr(self, "_show_waiter_stop", False):
                            try:
                                res = kernel.WaitForSingleObject(wait_handle, 250)
                            except Exception:
                                break
                            if res == 0 and not self.closing and not getattr(self, "_show_waiter_stop", False):
                                self._show_signaled = True
                                try:
                                    self.root.event_generate("<<PanelShow>>", when="tail")
                                except Exception:
                                    break
                    finally:
                        try:
                            kernel.CloseHandle(wait_handle)
                        except Exception:
                            pass

                threading.Thread(target=_wait_show, daemon=True, name="panel-show-waiter").start()

    def show_requested(self) -> bool:
        return bool(self.show_event) and _kernel32().WaitForSingleObject(self.show_event, 0) == 0

    def parent_alive(self) -> bool:
        return not self.parent_handle or _kernel32().WaitForSingleObject(self.parent_handle, 0) != 0

    def _use_offscreen_parking(self) -> bool:
        return (
            bool(getattr(self, "_offscreen_parking", False))
            and os.name == "nt"
            and not hasattr(self.root.deiconify, "_mock_name")
            and not hasattr(self.root.withdraw, "_mock_name")
        )

    def enable_offscreen_parking(self, *, initially_hidden: bool) -> None:
        """Keep the resident root mapped offscreen at full size so open/hide never pays deiconify child remapping."""
        w = theme.px(1120 if i18n.is_en() else 1020)
        h = theme.px(680 if i18n.is_en() else 660)
        x = max(0, (self.root.winfo_screenwidth() - w) // 2)
        y = max(24, (self.root.winfo_screenheight() - h) // 2 - 20)
        self._offscreen_parking = True
        self._parked_pos = (x, y)
        if initially_hidden:
            self._parked_hidden = True
            self.root.geometry(f"{w}x{h}+{OFFSCREEN_PARK_POS[0]}+{OFFSCREEN_PARK_POS[1]}")
            self.root.deiconify()
            self.root.update_idletasks()
            _set_parked_exstyle(_top_hwnd(self.root), True)
            page = self.pages[self.current]
            page._page_hidden = True
            page_stack.notify(page, False)
        else:
            self._parked_hidden = False
            self.root.geometry(f"{w}x{h}+{x}+{y}")
            self.root.deiconify()

    def hidden(self) -> bool:
        return bool(getattr(self, "_parked_hidden", False)) or self.root.state() == "withdrawn"

    def hide(self):
        """Withdraw or park the window offscreen keeping its built pages; the next open is instant."""
        self.close_model_menu()
        if hasattr(self, "hide_quota_tip"):
            self.hide_quota_tip()
        if self._use_offscreen_parking():
            if not self._parked_hidden:
                try:
                    rx, ry = self.root.winfo_x(), self.root.winfo_y()
                    if rx > OFFSCREEN_THRESHOLD and ry > OFFSCREEN_THRESHOLD:
                        self._parked_pos = (rx, ry)
                except Exception:
                    pass
                parked_dialogs = []
                for attr in ("cwd_dialog", "boost_dialog"):
                    dlg = getattr(self, attr, None)
                    try:
                        if dlg is not None and dlg.winfo_exists() and dlg.state() != "withdrawn":
                            dlg.withdraw()
                            parked_dialogs.append(attr)
                    except Exception:
                        pass
                self._parked_dialogs = parked_dialogs
            self._parked_hidden = True
            _set_parked_exstyle(_top_hwnd(self.root), True)
            self.root.geometry(f"+{OFFSCREEN_PARK_POS[0]}+{OFFSCREEN_PARK_POS[1]}")
            try:
                self.root.update_idletasks()
            except Exception:
                pass
        else:
            self.root.withdraw()
        page = self.pages[self.current]
        page._page_hidden = True  # Tk still counts a withdrawn/parked window's widgets as mapped
        page_stack.notify(page, False)
        self.stale.update(self.built)
        self.trim_due = True

    def reveal(self):
        """Show the window again: bring the window to the front immediately, then read the page on screen afresh."""
        was_hidden = self.hidden()
        self.stale.update(self.built)
        self.stale.discard(self.current)
        if was_hidden:
            if self._use_offscreen_parking():
                px_x, px_y = _clamp_to_visible_monitor(self.root, *(getattr(self, "_parked_pos", None) or (120, 80)))
                _set_parked_exstyle(_top_hwnd(self.root), False)
                self.root.geometry(f"+{px_x}+{px_y}")
                self.root.update_idletasks()
                self._parked_hidden = False
                for attr in getattr(self, "_parked_dialogs", ()):
                    dlg = getattr(self, attr, None)
                    try:
                        if dlg is not None and dlg.winfo_exists():
                            dlg.deiconify()
                            dlg.lift()
                    except Exception:
                        pass
                self._parked_dialogs = []
            else:
                self.root.deiconify()
            page = self.pages[self.current]
            page._page_hidden = False
            page_stack.notify(page, True)
        elif self.root.state() == "iconic":
            self.root.deiconify()
        _present_on_top(self.root)
        self.root.lift()
        self.root.focus_force()
        self.refresh_page(self.current)

    def refresh_page(self, key):
        if key == "scores" and self.score_saving:
            return  # Only the pending write's readback may unlock the editor.
        if key == "quota":
            self._cards_cache = None
        if key in SETTINGS:
            getattr(self, f"load_{key}")()
        else:
            {"scoring": self.load_ledger, "quota": self.load_quota, "plugins": self.load_plugins}[key]()

    def trim_memory(self):
        """While hidden, run a light generation-0 collection without evicting hot Tk/Python pages via EmptyWorkingSet."""
        if not self.hidden() or sys.platform != "win32":
            return
        import gc

        gc.collect(0)

    def close(self):
        if self.resident and self.parent_alive() and not self.version_superseded():
            self.hide()
            return
        self.closing = True
        if hasattr(self, "_cancel_catalog_defer_timer"):
            self._cancel_catalog_defer_timer()
        self._release_show_event()
        if getattr(self, "_poll_id", None) is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except Exception:
                pass
            self._poll_id = None
        try:
            self.root.withdraw()
            self.root.update_idletasks()
        except Exception:
            pass
        # An update owns child installers; keep the process until it finishes, without the window.
        if not any(t.is_alive() for t in self.long_jobs):
            import updates
            updates.abandon_usage_float_mpv()
            os._exit(0)
        self.drain_results()
        self._poll_id = self.root.after(30, self.poll)

    def data_module(self):
        if self.data is None:
            import router_data

            self.data = router_data
        return self.data

    def cached_account_cards(self, force: bool = False):
        cached = getattr(self, "_cards_cache", None)
        now = time.monotonic()
        if not force and cached is not None and now - cached[0] < 1.5:
            return cached[1]
        data = self.data_module()
        if force and hasattr(data, "_invalidate_accounts_cache"):
            data._invalidate_accounts_cache()
        cards = data.account_cards()
        if cards and any("reserved_pct" not in w for c in cards for w in c.get("windows") or ()):
            res_fn = getattr(data, "pool_reservations", None)
            reservations = res_fn() if callable(res_fn) else {}
            for c in cards:
                acct = c.get("account")
                for w in c.get("windows") or ():
                    res = reservations.get((acct, w.get("id"))) or {}
                    w.setdefault("reserved_pct", res.get("pct", 0.0))
                    w.setdefault("reserved_usd", res.get("usd", 0.0))
                    w.setdefault("reserved_workers", list(res.get("workers") or ()))
        return cards

    def prefill(self, work, done):
        """Fill the page on screen before it shows, so it never shows empty first.

        A page built underneath reads on a thread instead: it isn't visible, and its reads (account files, CLI
        probes, process scans) took up to a second, which froze the page in front during the idle prebuild."""
        if self.prebuilding:
            self.run(work, done)
            return
        try:
            value = work()
        except Exception as exc:
            panel_widgets.log_error(exc)
            self.status.set(_tr('读取失败：{0}').format(f'{exc}'))
            return
        done(value)

    def say(self, then=None):
        """A done() callback that shows the message and optionally runs then()."""
        def done(message):
            text = message or _tr("完成")
            self.status.set(text)
            if then:
                self._keep_status_once = text
                try:
                    then()
                finally:
                    self._keep_status_once = None
        return done

    # ---------- shell ----------

    def build_sidebar(self, shell):
        tk = self.tk
        k = theme.px
        side = tk.Frame(shell, bg=theme.INK, width=k(198 if i18n.is_en() else 168))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        brand = tk.Frame(side, bg=theme.INK)
        brand.pack(fill="x", padx=(k(12), k(4)), pady=(k(16), k(6)))
        logo = tk.Canvas(brand, width=k(26), height=k(26), bg=theme.INK, highlightthickness=0)
        logo.pack(side="left")
        try:
            from PIL import ImageTk

            # The same compass as the tray icon, anti-aliased by PIL (Tk canvas shapes are not on Windows).
            logo.image = ImageTk.PhotoImage(theme.compass_image(k(26), tile=False), master=self.root)
            logo.create_image(0, 0, anchor="nw", image=logo.image)
        except Exception as exc:
            panel_widgets.log_error(exc)
        tk.Label(brand, text="AgentCompass", bg=theme.INK, fg="#FFFFFF",
                 font=(theme.FONT, 11, "bold")).pack(side="left", padx=(k(7), 0))
        self.nav = {}
        groups = {next(iter(group)): _tr(title) for title, group in PAGE_GROUPS}
        for key, label, glyph in PAGES:
            if key in groups:
                heading = tk.Label(side, text=groups[key], bg=theme.INK, fg=theme.FAINT, font=(theme.FONT, 9, "bold"))
                heading.pack(anchor="w", padx=k(18), pady=(k(16), k(4)))
            # Glyphs differ in advance width, so each sits centred in a fixed cell and every label starts at one x.
            row = tk.Frame(side, bg=theme.INK, cursor="hand2", highlightthickness=k(1),
                           highlightbackground=theme.INK, highlightcolor=theme.ACCENT_SOFT)
            row.pack(fill="x", padx=k(8), pady=k(1))
            row.columnconfigure(0, minsize=k(30))
            icon = tk.Label(row, text=glyph, anchor="center", bg=theme.INK, fg="#CBD5E1", font=(theme.FONT, 10),
                            pady=7, cursor="hand2")
            icon.grid(row=0, column=0, sticky="ew", padx=(6, 0))
            text = tk.Label(row, text=label, anchor="w", bg=theme.INK, fg="#CBD5E1", font=(theme.FONT, 10),
                            pady=7, cursor="hand2")
            text.grid(row=0, column=1, sticky="w", padx=(6, 0))
            row.bind("<Up>", lambda e, k=key: self.step_nav(k, -1))
            row.bind("<Down>", lambda e, k=key: self.step_nav(k, 1))
            row.bind("<<NextWindow>>", self.tab_into_page)
            for sequence in ("<Return>", "<space>"):
                row.bind(sequence, lambda e, k=key: self.activate_nav(k))
            for widget in (row, icon, text):
                widget.bind("<Button-1>", lambda e, k=key: self.activate_nav(k))
                widget.bind("<Enter>", lambda e, k=key: self.hover_nav(k, e))
                widget.bind("<Leave>", lambda e, k=key: self.hover_nav(k, e))
            self.nav[key] = (row, icon, text)
        self.current = None

    def activate_nav(self, key):
        self.nav[key][0].focus_set()
        self.show(key)

    def step_nav(self, key, delta):
        keys = list(self.nav)
        self.activate_nav(keys[(keys.index(key) + delta) % len(keys)])

    # Tk's focus traversal still sees covered pages. The raised page is last in stacking order.
    def tab_into_page(self, event):
        target = self.pages[self.current].tk_focusNext()
        self.root.tk.call("tk::TabToWindow", target)
        return "break"

    def tab_back(self, event):
        if not page_stack.shown(event.widget.tk_focusPrev()):
            self.nav[self.current][0].focus_set()
            return "break"

    def paint_nav(self, key, bg, fg, bold=False):
        row, icon, text = self.nav[key]
        row.configure(bg=bg, highlightbackground=bg, takefocus=key == self.current)
        icon.configure(bg=bg, fg=fg)
        text.configure(bg=bg, fg=fg, font=(theme.FONT, 10, "bold" if bold else "normal"))

    def hover_nav(self, key, event):
        if key == self.current:
            return
        # Moving between the row and its labels sends Leave/Enter pairs; judge by what is under the pointer.
        try:
            under = self.root.winfo_containing(event.x_root, event.y_root)
        except KeyError:  # a Tk-internal window such as a combobox list
            under = None
        inside = under is not None and under in self.nav[key]
        self.paint_nav(key, "#1E293B" if inside else theme.INK, "#CBD5E1")

    def build_page(self, key):
        page = self.pages[key]
        self.built.add(key)
        if key in SETTINGS:
            self.build_setting(key, page)
        else:
            getattr(self, f"build_{key}")(page)

    def show(self, key):
        """Raise one page over the others; only a first visit may have to build it."""
        key = SETTING_ALIASES.get(key, key)
        if key == self.current:
            return
        self.close_model_menu()
        already_built = key in self.built
        prev = self.current
        self.current = key
        if prev is None:
            for name in self.nav:
                active = name == key
                self.paint_nav(name, theme.ACCENT if active else theme.INK, "#FFFFFF" if active else "#CBD5E1", active)
        else:
            if prev in self.nav:
                self.paint_nav(prev, theme.INK, "#CBD5E1", False)
            self.paint_nav(key, theme.ACCENT, "#FFFFFF", True)
        if not already_built:
            self.build_page(key)
        was_stale = already_built and key in self.stale
        self.stale.discard(key)
        self.page_stack.show(self.pages[key])
        if already_built:
            if key == "plugins":
                self.load_plugins()
            elif was_stale or key == "quota":
                self.refresh_page(key)
            elif key == "models":
                if time.monotonic() - getattr(self, "_models_loaded_at", 0.0) >= 5.0:
                    self.read_model_rows()
                    self.load_boost()
        self._prebuild_not_before = time.monotonic() + self.PREBUILD_DELAY_MS / 1000

    PREBUILD_DELAY_MS = 120  # after the opening page has drawn and its first reads are in
    PREBUILD_GAP_MS = 35  # between pages, so clicks and redraws get through
    prebuilding = False  # inside prebuild_next(): the page being built is covered

    def start_prebuild(self):
        self.prebuild = True
        self.schedule_prebuild()

    def schedule_prebuild(self, delay: int = PREBUILD_DELAY_MS):
        generation = self._generation

        def ready():
            if generation != self._generation or self.closing:
                return
            # A timer that came due during a switch runs *before* Tk's idle paint. Don't let
            # the next page's layout and native window creation jump the visible page's fill.
            if not self.hidden():
                # Tk layout can itself outlast the grace period. The high word is what is
                # still queued, not just what arrived since the previous GetQueueStatus.
                paint = 0x0020  # QS_PAINT
                pending = sys.platform == 'win32' and ctypes.windll.user32.GetQueueStatus(paint) & (paint << 16)
                if pending or self.busy_jobs or time.monotonic() < self._prebuild_not_before:
                    self.schedule_prebuild()
                    return
            self.prebuild_next()

        self.root.after(delay, ready)

    def prebuild_next(self):
        """Build one page not opened yet under the current one, so its first visit is only a raise.

        Creating a native window costs about a millisecond where global window hooks are installed, so a page
        built on its first click froze the window for 0.5-1 s; built ahead, one page per idle slot, it doesn't."""
        self.prebuilding = True
        try:
            key = next((key for key in self.pages if key not in self.built), None)
            if key is None:
                self.prebuild_finished = True
                self.trim_due = True  # a warm window built everything before anyone opened it
                return
            self.build_page(key)
            self.stale.add(key)  # read this page alone when it is first opened
            self.page_stack.prepare(self.pages[key])
        except Exception as exc:
            panel_widgets.log_error(exc)
            return
        finally:
            self.prebuilding = False
        self.schedule_prebuild(self.PREBUILD_GAP_MS)

    def header(self, parent, title, actions=()):
        ttk = self.ttk
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(0, 10))
        ttk.Label(bar, text=title, style="Page.TLabel").pack(side="left")
        for label, command, style in reversed(actions):
            ttk.Button(bar, text=label, command=command, style=style or "Small.TButton").pack(side="right", padx=(6, 0))
        return bar

    def tree(self, parent, columns, height=8):
        ttk = self.ttk
        frame = ttk.Frame(parent, style="Card.TFrame")
        table = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", height=height,
                             selectmode="browse", style="Slim.Treeview")
        for key, title, width, anchor in columns:
            table.heading(key, text=title, anchor=anchor)
            table.column(key, width=theme.px(width), minwidth=theme.px(36), anchor=anchor,
                         stretch=key == columns[-1][0] or width > 180)
        bar = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")  # first: a table asking for more than there is must not push it out
        table.pack(side="left", fill="both", expand=True)
        table.tag_configure("muted", foreground=theme.FAINT)
        table.tag_configure("win", foreground=theme.ACCENT)
        table.tag_configure("warn", foreground="#B45309")
        table.tag_configure("danger", foreground=theme.RED)
        return frame, table

    def divider(self, parent, **grid):
        line = self.tk.Frame(parent, bg=theme.BORDER, height=1)
        line.grid(sticky="ew", **grid)
        return line

    def attach_row_tooltip(self, table, text_for):
        """Hover text per Treeview row (raw ids for auditing); text_for(iid) returns '' for none."""
        current = {"iid": None}
        show, hide = self.attach_tooltip(table, bind=False)

        def move(event):
            iid = table.identify_row(event.y)
            if iid == current["iid"]:
                return
            hide()
            current["iid"] = iid
            table._tooltip_text = text_for(iid) if iid else ""
            if table._tooltip_text:
                show(event)

        def leave(_event=None):
            current["iid"] = None
            hide()
        table.bind("<Motion>", move, add="+")
        table.bind("<Leave>", leave, add="+")
        table.bind("<Button-1>", leave, add="+")

    def attach_tooltip(self, widget, bind=True):
        def hide(_event=None):
            tip = getattr(widget, "_tooltip_window", None)
            widget._tooltip_window = None
            if tip is None:
                return
            try:
                tip.destroy()
            except self.tk.TclError:
                pass  # the application is closing and took the window with it
        # A hover text lives no longer than its widget. A list rebuilt or a menu closed under the pointer destroys
        # the widget without a <Leave>, and the text (a topmost window of the root) would stay on screen for good.
        widget.bind("<Destroy>", hide, add="+")
        def show(event):
            hide()
            if not getattr(widget, "_tooltip_text", ""):
                return
            tip = widget._tooltip_window = self.tk.Toplevel(self.root)
            tip.overrideredirect(True)
            tip.attributes("-topmost", True)
            tip.geometry(f"+{event.x_root + 12}+{event.y_root + 18}")
            self.ttk.Label(tip, text=getattr(widget, "_tooltip_text", ""), padding=6,
                           wraplength=theme.px(480), style="CardTiny.TLabel").pack()
        if not bind:
            return show, hide
        widget.bind("<Enter>", show, add="+")
        widget.bind("<Leave>", hide)
        widget.bind("<Button-1>", hide, add="+")

    def _post_ui_progress(self, generation: int, callback, message: str):
        self.busy_jobs += 1
        self.results.put((generation, callback, message, None))
        try:
            self.root.event_generate("<<PanelResult>>", when="tail")
        except Exception:
            pass

    def _open_update_window_if_interactive(self):
        import update_status
        try:
            if hasattr(update_status.open_window, "_mock_name") or not self.hidden():
                update_status.open_window()
        except Exception as exc:
            panel_widgets.log_error(exc)


def main() -> None:
    import tkinter as tk

    hidden = "--hidden" in sys.argv
    parent = int(sys.argv[sys.argv.index("--parent") + 1]) if "--parent" in sys.argv[:-1] else 0
    kernel = _kernel32()
    ctypes.set_last_error(0)
    event = kernel.CreateEventW(None, False, False, SHOW_EVENT)  # auto-reset
    if event and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: another window process serves opens
        if not hidden:
            kernel.SetEvent(event)
        return
    theme.identify_process()
    theme.dpi_aware()
    page = sys.argv[sys.argv.index("--page") + 1] if "--page" in sys.argv[:-1] else "scoring"
    root = tk.Tk()
    root.withdraw()
    try:
        panel = Panel(root, page)
        panel.stay_resident(event, parent)
        if os.name == "nt":
            panel.enable_offscreen_parking(initially_hidden=hidden)
        else:
            root.update_idletasks()
            if not hidden:
                root.deiconify()
        panel.start_prebuild()
    except Exception as exc:
        panel_widgets.log_error(exc)
        raise
    root.mainloop()


if __name__ == "__main__":
    main()