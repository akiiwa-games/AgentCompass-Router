"""The tray keeps one router window process warm and hidden, so opening the window is only a show."""
import os
import unittest
from unittest import mock

import pytest

import tk_test_support


class OpenWindowTests(unittest.TestCase):
    def setUp(self):
        import router_window

        self.rw = router_window
        patcher = mock.patch.object(router_window, "_process", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_opening_shows_the_warm_window_instead_of_starting_another(self):
        with mock.patch("win32gui.FindWindow", return_value=0), \
                mock.patch.object(self.rw, "signal_warm_window", return_value=True) as signal, \
                mock.patch.object(self.rw.subprocess, "Popen") as popen:
            self.rw.open_window()
        signal.assert_called_once_with()
        popen.assert_not_called()

    def test_opening_without_a_warm_window_starts_one_owned_by_the_caller(self):
        with mock.patch("win32gui.FindWindow", return_value=0), \
                mock.patch.object(self.rw, "signal_warm_window", return_value=False), \
                mock.patch.object(self.rw.subprocess, "Popen") as popen:
            self.rw.open_window()
        argv = popen.call_args.args[0]
        self.assertEqual(argv[argv.index("--parent") + 1], str(os.getpid()))
        self.assertNotIn("--hidden", argv)

    def test_a_hidden_window_is_not_restored_behind_tk_s_back(self):
        # FindWindow also finds the withdrawn warm window; showing it through Win32 would desync Tk's state.
        with mock.patch("win32gui.FindWindow", return_value=1234), \
                mock.patch("win32gui.IsWindowVisible", return_value=False), \
                mock.patch("win32gui.ShowWindow") as show, \
                mock.patch.object(self.rw, "signal_warm_window", return_value=True), \
                mock.patch.object(self.rw.subprocess, "Popen") as popen:
            self.rw.open_window()
        show.assert_not_called()
        popen.assert_not_called()

    def test_prewarm_starts_one_hidden_window(self):
        with mock.patch("win32gui.FindWindow", return_value=0), \
                mock.patch.object(self.rw, "warm_window_running", return_value=False), \
                mock.patch.object(self.rw.subprocess, "Popen") as popen:
            self.rw.prewarm()
        argv = popen.call_args.args[0]
        self.assertIn("--hidden", argv)
        self.assertEqual(argv[argv.index("--parent") + 1], str(os.getpid()))
        with mock.patch("win32gui.FindWindow", return_value=0), \
                mock.patch.object(self.rw, "warm_window_running", return_value=True), \
                mock.patch.object(self.rw.subprocess, "Popen") as popen:
            self.rw.prewarm()
        popen.assert_not_called()


@pytest.mark.slow
class ResidentPanelTests(unittest.TestCase):
    def make_panel(self):
        import router_window
        import panel_plugins
        import panel_widgets

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        patches = [mock.patch.object(router_window.Panel, "run"),
                   mock.patch.object(router_window.Panel, "prefill"),
                   mock.patch.object(router_window.theme, "set_window_icon"),
                   mock.patch.object(panel_plugins.plugins, "load", return_value=panel_plugins.plugins.defaults()),
                   mock.patch.object(panel_widgets, "log_error")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        panel = router_window.Panel(root)
        self.addCleanup(lambda: panel._poll_id and root.after_cancel(panel._poll_id))
        # Never put a window on the desktop from a test.
        for name in ("deiconify", "lift", "focus_force"):
            patcher = mock.patch.object(root, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        return router_window, root, panel

    def test_closing_a_resident_window_hides_it_and_showing_it_again_refreshes(self):
        rw, root, panel = self.make_panel()
        panel.resident = True
        with mock.patch.object(rw.os, "_exit") as exit_, mock.patch.object(panel, "trim_memory"):
            panel.close()
        exit_.assert_not_called()
        self.assertFalse(panel.closing)
        self.assertEqual(root.state(), "withdrawn")
        self.assertIn("scoring", panel.stale)
        with mock.patch.object(panel, "load_ledger") as reload:
            panel.reveal()
        reload.assert_called_once_with()
        root.deiconify.assert_called_once_with()
        self.assertNotIn("scoring", panel.stale)
        # Other pages read again when they are next raised, not all at once on show.
        panel.stale.add("quota")
        with mock.patch.object(panel, "load_quota") as quota:
            panel.show("quota")
        quota.assert_called_once_with()

    def test_closing_a_window_nobody_keeps_still_exits(self):
        rw, root, panel = self.make_panel()
        with mock.patch.object(rw.os, "_exit") as exit_:
            panel.close()
        exit_.assert_called_once_with(0)

    def test_a_hidden_window_exits_once_its_tray_is_gone(self):
        rw, root, panel = self.make_panel()
        panel.resident = True
        with mock.patch.object(panel, "trim_memory"):
            panel.hide()
        with mock.patch.object(panel, "parent_alive", return_value=False), \
                mock.patch.object(rw.os, "_exit") as exit_:
            panel.poll()
        exit_.assert_called_once_with(0)

    def test_a_hidden_window_gives_memory_back_whenever_it_goes_idle(self):
        rw, root, panel = self.make_panel()
        panel.resident = True
        panel.hide()
        with mock.patch.object(panel, "trim_memory") as trim:
            panel.busy_jobs = 1
            panel.poll()
            trim.assert_not_called()  # a read is still running
            panel.busy_jobs = 0
            panel.poll()
            panel.poll()
            self.assertEqual(trim.call_count, 1)
            # A late result fills a page and touches memory again.
            panel.busy_jobs = 1
            panel.results.put((panel._generation, None, "", None))
            panel.drain_results()
            panel.poll()
            self.assertEqual(trim.call_count, 2)

    def test_the_show_request_reveals_the_hidden_window(self):
        rw, root, panel = self.make_panel()
        panel.resident = True
        with mock.patch.object(panel, "trim_memory"):
            panel.hide()
        with mock.patch.object(panel, "show_requested", return_value=True), \
                mock.patch.object(panel, "reveal") as reveal:
            panel.poll()
        reveal.assert_called_once_with()

    def test_the_page_of_a_hidden_window_counts_as_not_shown(self):
        # Animations ask shown(); Tk still reports a withdrawn window's widgets as mapped.
        import page_stack

        rw, root, panel = self.make_panel()
        page = panel.pages["scoring"]
        inner = page.winfo_children()[0]
        panel.resident = True
        with mock.patch.object(panel, "trim_memory"), mock.patch.object(inner, "winfo_ismapped", return_value=True):
            panel.hide()
            self.assertTrue(page._page_hidden)
            self.assertFalse(page_stack.shown(inner))
            with mock.patch.object(panel, "load_ledger"):
                panel.reveal()
            self.assertFalse(page._page_hidden)
            self.assertTrue(page_stack.shown(inner))

    def test_show_event_wakes_panel_without_waiting_for_poll_timer(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        import threading
        import time

        rw, root, panel = self.make_panel()
        event = rw._kernel32().CreateEventW(None, False, False, None)
        self.assertTrue(event)

        def _cleanup_event():
            panel.closing = True
            panel.show_event = 0
            rw._kernel32().SetEvent(event)
            rw._kernel32().CloseHandle(event)

        self.addCleanup(_cleanup_event)
        panel.stay_resident(event, os.getpid())
        self.addCleanup(lambda: panel.parent_handle and rw._kernel32().CloseHandle(panel.parent_handle))
        with mock.patch.object(panel, "trim_memory"):
            panel.hide()
        if panel._poll_id:
            root.after_cancel(panel._poll_id)
            panel._poll_id = None
        woken = []
        t_signal = [0.0]
        fired = [False]

        def on_reveal():
            woken.append(time.perf_counter())
            fired[0] = True
            root.quit()

        def signaler():
            time.sleep(0.02)
            t_signal[0] = time.perf_counter()
            rw._kernel32().SetEvent(event)

        timeout_id = root.after(1000, root.quit)
        t = threading.Thread(target=signaler, daemon=True)
        try:
            with mock.patch.object(panel, "reveal", side_effect=on_reveal):
                t.start()
                root.mainloop()
        finally:
            t.join(1.0)
            if fired[0]:
                root.after_cancel(timeout_id)
        self.assertEqual(len(woken), 1)
        self.assertLess((woken[0] - t_signal[0]) * 1000, 50.0)


    def test_offscreen_parking_preserves_position_and_deploy_treats_it_as_hidden(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        import deploy

        rw, root, panel = self.make_panel()
        with mock.patch.object(root, "attributes") as attrs, \
                mock.patch.object(root, "geometry") as geom, \
                mock.patch.object(root, "deiconify") as deicon, \
                mock.patch.object(root, "state", return_value="normal"), \
                mock.patch.object(root, "lift"), \
                mock.patch.object(root, "focus_force"), \
                mock.patch.object(root, "winfo_screenwidth", return_value=1920), \
                mock.patch.object(root, "winfo_screenheight", return_value=1080), \
                mock.patch.object(rw, "_set_parked_exstyle") as set_ex, \
                mock.patch.object(rw, "_top_hwnd", return_value=0x1234), \
                mock.patch.object(rw, "_clamp_to_visible_monitor", side_effect=lambda _r, cx, cy: (cx, cy)), \
                mock.patch.object(panel, "refresh_page"):
            with mock.patch.object(panel, "_use_offscreen_parking", return_value=True):
                panel.enable_offscreen_parking(initially_hidden=True)
                self.assertTrue(panel.hidden())
                deicon.assert_called_once_with()
                self.assertIn(f"+{rw.OFFSCREEN_PARK_POS[0]}+{rw.OFFSCREEN_PARK_POS[1]}", geom.call_args.args[0])
                attrs.assert_not_called()
                set_ex.assert_called_with(0x1234, True)

                panel.reveal()
                self.assertFalse(panel.hidden())
                set_ex.assert_called_with(0x1234, False)
                attrs.assert_not_called()
                restored_pos = panel._parked_pos
                self.assertEqual(geom.call_args.args[0], f"+{restored_pos[0]}+{restored_pos[1]}")

                with mock.patch.object(root, "winfo_x", return_value=240), \
                        mock.patch.object(root, "winfo_y", return_value=180):
                    panel.hide()
                self.assertTrue(panel.hidden())
                self.assertEqual(panel._parked_pos, (240, 180))
                self.assertEqual(geom.call_args.args[0], f"+{rw.OFFSCREEN_PARK_POS[0]}+{rw.OFFSCREEN_PARK_POS[1]}")
                attrs.assert_not_called()

                panel.reveal()
                dlg = panel.cwd_dialog = panel.tk.Toplevel(root)
                panel.cwd_pattern = panel.tk.StringVar(value="D:/draft")
                dlg_state = {"value": "normal"}
                with mock.patch.object(dlg, "state", side_effect=lambda: dlg_state["value"]), \
                        mock.patch.object(dlg, "withdraw", side_effect=lambda: dlg_state.__setitem__("value", "withdrawn")), \
                        mock.patch.object(dlg, "deiconify", side_effect=lambda: dlg_state.__setitem__("value", "normal")), \
                        mock.patch.object(dlg, "lift") as dlg_lift:
                    with mock.patch.object(root, "winfo_x", return_value=240), \
                            mock.patch.object(root, "winfo_y", return_value=180):
                        panel.hide()
                    self.assertEqual(dlg_state["value"], "withdrawn")
                    panel.reveal()
                    self.assertEqual(dlg_state["value"], "normal")
                    dlg_lift.assert_called_once_with()
                    self.assertEqual(panel.cwd_pattern.get(), "D:/draft")
                dlg.destroy()

                deicon.reset_mock()
                with mock.patch.object(root, "state", return_value="iconic"):
                    panel.reveal()
                deicon.assert_called_once_with()

        # _set_parked_exstyle clears WS_EX_LAYERED and notifies Win32 via SWP_FRAMECHANGED.
        fake_user32 = mock.Mock()
        fake_user32.GetWindowLongPtrW.return_value = 0x000C0100  # APPWINDOW | LAYERED
        with mock.patch.object(rw.ctypes, "WinDLL", return_value=fake_user32):
            rw._set_parked_exstyle(0x1234, False)
        written_ex = fake_user32.SetWindowLongPtrW.call_args.args[2]
        self.assertEqual(written_ex & rw._WS_EX_LAYERED, 0)
        self.assertTrue(written_ex & rw._WS_EX_APPWINDOW)
        self.assertEqual(written_ex & rw._WS_EX_TOOLWINDOW, 0)
        self.assertEqual(fake_user32.SetWindowPos.call_args.args[6] & 0x0020, 0x0020)

        def check_enum(exstyle, iconic, rect):
            with mock.patch("win32gui.EnumWindows", side_effect=lambda cb, _p: cb(101, None)), \
                    mock.patch("win32process.GetWindowThreadProcessId", return_value=(1, 9999)), \
                    mock.patch("win32gui.IsWindowVisible", return_value=True), \
                    mock.patch("win32gui.GetClassName", return_value="TkTopLevel"), \
                    mock.patch("win32gui.GetWindowLong", return_value=exstyle), \
                    mock.patch("win32gui.IsIconic", return_value=iconic), \
                    mock.patch("win32gui.GetWindowRect", return_value=rect):
                return deploy._process_has_visible_window(9999)

        self.assertFalse(check_enum(0x00000080, False, (-32000, -32000, -30980, -31340)))
        self.assertFalse(check_enum(0x00000080, False, (-12800, -12800, -11800, -12100)))  # 250% DPI
        self.assertTrue(check_enum(0x00000080, False, (200, 200, 770, 510)))
        self.assertTrue(check_enum(0, True, (-32000, -32000, -30980, -31340)))

    def test_harness_rows_cache_honors_custom_live_models_env_and_models_tab_catalog_throttle(self):
        import json, time
        from pathlib import Path
        import router_data, live_models

        rw, root, panel = self.make_panel()
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            default_live = td_path / "paseo-live-models.json"
            custom_live = td_path / "custom-live.json"
            default_live.write_text(json.dumps({"providers": {}}), encoding="utf-8")
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            custom_live.write_text(json.dumps({"providers": {"codex": {"ok": False, "status": "unavailable", "error": "down", "fetched_at": now_iso, "models": []}}}), encoding="utf-8")
            import copy
            fake_accounts = copy.deepcopy(router_data._public_accounts())
            fake_accounts["accounts"] = {"codex": {"enabled": True, "verified": True, "bundles": {"codex/gpt": {"model": "gpt-6.1-sol", "provider": "codex", "enabled": True}}}}
            fake_accounts["_discovery"] = {"inventory": {"codex": {"status": "ready"}}, "launchers": {}}
            with mock.patch.object(router_data, "STATE_DIR", td_path), \
                    mock.patch.dict(os.environ, {"AGENTCOMPASS_LIVE_MODELS": str(custom_live)}, clear=False), \
                    mock.patch.object(router_data, "_cached_accounts", return_value=fake_accounts), \
                    mock.patch.object(router_data, "_accounts_fingerprint", return_value=("fp",)), \
                    mock.patch.object(router_data, "_refresh_live_models_in_background"):
                router_data._invalidate_accounts_cache()
                live_models._MEM_CACHE.clear()
                rows1 = router_data.harness_model_rows()
                self.assertEqual(len(rows1), 1)
                self.assertTrue(rows1[0].get("models_probe_failed"))
                custom_live.write_text(json.dumps({"providers": {"codex": {"ok": True, "status": "ready", "fetched_at": now_iso, "models": [{"id": "gpt-6.1-sol"}]}}}), encoding="utf-8")
                st = custom_live.stat()
                os.utime(custom_live, ns=(st.st_mtime_ns + 1_000_000_000, st.st_mtime_ns + 1_000_000_000))
                live_models._MEM_CACHE.clear()
                rows2 = router_data.harness_model_rows()
                self.assertFalse(rows2[0].get("models_probe_failed"))

        panel.show("models")
        self.addCleanup(panel._cancel_catalog_defer_timer)
        panel._catalog_checked_at = time.monotonic()
        panel._catalog_checked_fp = ("fp-1",)
        panel._catalog_refreshing = False
        panel._cancel_catalog_defer_timer()
        with mock.patch.object(panel, "_catalog_input_fp", return_value=("fp-1",)), \
                mock.patch.object(panel, "read_model_rows"), \
                mock.patch.object(panel, "load_cli"), \
                mock.patch.object(panel, "load_boost"), \
                mock.patch.object(panel, "refresh_model_availability") as refresh, \
                mock.patch.object(panel.cli_auto_check, "instate", return_value=False):
            panel.load_models(initial=False)
            refresh.assert_not_called()
            self.assertIsNotNone(getattr(panel, "_catalog_defer_timer", None))
        with mock.patch.object(panel, "_catalog_input_fp", return_value=("fp-2",)), \
                mock.patch.object(panel, "read_model_rows"), \
                mock.patch.object(panel, "load_cli"), \
                mock.patch.object(panel, "load_boost"), \
                mock.patch.object(panel, "refresh_model_availability") as refresh, \
                mock.patch.object(panel.cli_auto_check, "instate", return_value=False):
            panel.load_models(initial=False)
            refresh.assert_called_once_with()


    def test_prebuild_cli_and_version_callbacks_cannot_overwrite_live_results(self):
        import cli_updates, updates

        rw, root, panel = self.make_panel()
        panel.show("models")
        panel.show("system")
        jobs = []
        prefills = []
        with mock.patch.object(panel, "run", side_effect=lambda work, done=None, *a, **kw: jobs.append((work, done))), \
                mock.patch.object(panel, "prefill", side_effect=lambda work, done=None: prefills.append((work, done))), \
                mock.patch.object(panel, "read_model_rows"), \
                mock.patch.object(panel, "load_boost"), \
                mock.patch.object(panel.cli_auto_check, "instate", return_value=False), \
                mock.patch.object(cli_updates, "snapshot", side_effect=lambda probe=True: [{"id": "codex", "path": "codex.cmd", "source": "npm", "status": "outdated" if probe else "unchecked", "can_update": True}]):
            panel.prebuilding = True
            panel.load_models(initial=True)
            prebuild_cli_work, prebuild_cli_done = jobs[-1]
            stale_cli_rows = prebuild_cli_work()
            panel.prebuilding = False
            panel.load_cli()
            live_cli_work, live_cli_done = jobs[-1]
            live_cli_done(live_cli_work())
            self.assertEqual(panel.cli_inventory[0]["status"], "outdated")
            prebuild_cli_done(stale_cli_rows)
            self.assertEqual(panel.cli_inventory[0]["status"], "outdated")
            self.assertIn("1 可更新", panel.cli_status.get())

            panel.prebuilding = True
            panel.load_system(initial=True)
            prebuild_ver_done = jobs[-1][1]
            panel.prebuilding = False
            panel.load_system(initial=False)
            live_ver_done = jobs[-1][1]
            live_ver_done((True, {"ok": True, "tray_version": "0.7.29", "display_version": "AgentCompass 0.7.29", "update_available": True, "update_label": "v0.7.30", "status_line": "new"}))
            self.assertTrue(panel.ac_version_info["update_available"])
            prebuild_ver_done((False, {"ok": True, "tray_version": "0.7.29", "display_version": "AgentCompass 0.7.29", "update_available": False, "status_line": "cached"}))
            self.assertTrue(panel.ac_version_info["update_available"])
            self.assertTrue(panel.autostart_var.get())


if __name__ == "__main__":
    unittest.main()
