import copy
import json
import os
import pickle
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import plugins
import runtime_paths
import services



def setUpModule():
    # start_all / restart_services / update_all read plugins.json; never the real one.
    global _plugins_isolation
    directory = tempfile.TemporaryDirectory()
    _plugins_isolation = (directory, mock.patch.object(plugins, "PATH", Path(directory.name) / "plugins.json"))
    _plugins_isolation[1].start()


def tearDownModule():
    _plugins_isolation[1].stop()
    _plugins_isolation[0].cleanup()

class HiddenProcessTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "checks the fallback without Windows StartupInfo")
    def test_posix_child_has_no_windows_creation_options(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(services.subprocess, "Popen") as popen:
            services.hidden_popen(["helper"], {}, Path(folder), Path(folder) / "log")
        self.assertNotIn("startupinfo", popen.call_args.kwargs)
        self.assertNotIn("creationflags", popen.call_args.kwargs)


class PublishTests(unittest.TestCase):
    def test_publish_rewrites_mcp_url_without_logging_token(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "connect.json"
            path.write_text(
                json.dumps({"dot_token": "secret-token", "public_base_url": "", "mcp_url": ""}),
                encoding="utf-8",
            )
            with mock.patch.object(services, "LOG_DIR", Path(directory)):
                changed = services.publish_tunnel("https://example.trycloudflare.com")
            saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(changed)
        self.assertEqual(saved["public_base_url"], "https://example.trycloudflare.com")
        self.assertEqual(saved["mcp_url"], "https://example.trycloudflare.com/mcp/secret-token")

    def test_same_url_is_not_a_change(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "connect.json"
            url = "https://example.trycloudflare.com"
            path.write_text(
                json.dumps({"dot_token": "secret-token", "public_base_url": url, "mcp_url": f"{url}/mcp/secret-token"}),
                encoding="utf-8",
            )
            with mock.patch.object(services, "LOG_DIR", Path(directory)):
                changed = services.publish_tunnel(url)
        self.assertFalse(changed)


class RenewalTests(unittest.TestCase):
    def test_renewal_waits_until_the_last_two_hours(self):
        self.assertIsNone(services.renewal_decision(23 * 3600, None, False, False))

    def test_renewal_submits_one_task_before_expiry(self):
        self.assertEqual(services.renewal_decision(3600, None, False, False), "submit")
        self.assertIsNone(services.renewal_decision(3600, "queued", False, False))
        self.assertIsNone(services.renewal_decision(3600, "running", False, False))

    def test_renewal_reports_a_miss_once(self):
        self.assertEqual(services.renewal_decision(None, None, False, False), "missing")
        self.assertEqual(services.renewal_decision(0, None, False, False), "missing")
        self.assertIsNone(services.renewal_decision(None, None, True, False))

    def test_finished_renewal_without_extension_reports_once(self):
        self.assertEqual(services.renewal_decision(3600, "completed", False, False), "stuck")
        self.assertIsNone(services.renewal_decision(3600, "completed", False, True))

    def test_subscription_expires_returns_max_active_row(self):
        import sqlite3
        import time
        now = time.time()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory)
            (log / "data").mkdir()
            db = log / "data" / "dot2api.sqlite3"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE subscriptions (queue TEXT, name TEXT, active INTEGER, expires REAL)")
            conn.executemany(
                "INSERT INTO subscriptions VALUES (?,?,?,?)",
                [
                    ("dot", "task.available", 1, now - 1000),
                    ("dot", "task.available", 1, now + 5000),
                ],
            )
            conn.commit()
            conn.close()
            with mock.patch.object(services, "LOG_DIR", log):
                self.assertEqual(services._subscription_expires(), now + 5000)

    def test_maintain_subscription_suppresses_manual_reminders_only_when_auto_wake_managed(self):
        import time
        now = time.time()
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            renew_state = state_dir / "renewal.json"
            with mock.patch.object(services, "STATE_DIR", state_dir), \
                    mock.patch.object(services, "RENEW_STATE", renew_state), \
                    mock.patch.object(services, "_subscription_expires", return_value=now - 10), \
                    mock.patch.object(services, "_renew_status", return_value=None), \
                    mock.patch.object(services, "_dot_auto_wake_managed", return_value=True):
                self.assertIsNone(services.maintain_subscription())
            # Unmanaged keeps manual reminder
            with mock.patch.object(services, "STATE_DIR", state_dir), \
                    mock.patch.object(services, "RENEW_STATE", renew_state), \
                    mock.patch.object(services, "_subscription_expires", return_value=now - 10), \
                    mock.patch.object(services, "_renew_status", return_value=None), \
                    mock.patch.object(services, "_dot_auto_wake_managed", return_value=False):
                self.assertIn("ChatGPT", services.maintain_subscription() or "")
            # Managed still submits lightweight renewal in the last 2 hours
            with mock.patch.object(services, "STATE_DIR", state_dir), \
                    mock.patch.object(services, "RENEW_STATE", renew_state), \
                    mock.patch.object(services, "_subscription_expires", return_value=now + 3600), \
                    mock.patch.object(services, "_renew_status", return_value=None), \
                    mock.patch.object(services, "_dot_auto_wake_managed", return_value=True), \
                    mock.patch.object(services, "_submit_renewal") as submit:
                self.assertIn("续订", services.maintain_subscription() or "")
                submit.assert_called_once()

    def test_expired_subscription_reminds_once_when_auto_wake_ineligible_and_resets_after_renewal(self):
        import time
        import dot_browser
        import dot_reconnect as dr

        now = time.time()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log_dir = root / "dot2api"
            log_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            state_path = state_dir / "dot-plugin.json"
            renew_state = state_dir / "renewal.json"
            dr.clear_probe_cooldown()
            self.addCleanup(dr.clear_probe_cooldown)

            with mock.patch.object(services, "LOG_DIR", log_dir), \
                    mock.patch.object(services, "STATE_DIR", state_dir), \
                    mock.patch.object(services, "RENEW_STATE", renew_state), \
                    mock.patch.object(services, "_subscription_expires", return_value=now - 10), \
                    mock.patch.object(services, "_renew_status", return_value=None), \
                    mock.patch.object(dr, "STATE", state_path), \
                    mock.patch.object(dot_browser, "running", return_value=False), \
                    mock.patch.object(dot_browser, "profile_initialized", return_value=False):
                # Missing connect.json and uninitialized browser -> reminder sent once, deduplicated
                self.assertFalse(dr.auto_wake_eligible(now))
                self.assertIn("ChatGPT", services.maintain_subscription() or "")
                self.assertIsNone(services.maintain_subscription())

                # Reset after subscription renewed beyond RENEW_WINDOW
                with mock.patch.object(services, "_subscription_expires", return_value=now + services.RENEW_WINDOW + 60):
                    self.assertIsNone(services.maintain_subscription())
                self.assertEqual(json.loads(renew_state.read_text(encoding="utf-8")), {})

                # Configured connect.json + initialized profile, but paused -> ineligible -> reminds once
                (log_dir / "connect.json").write_text(
                    json.dumps({"public_base_url": "https://t.example", "mcp_url": "https://t.example/mcp/tok"}),
                    encoding="utf-8",
                )
                state_path.write_text(json.dumps({"auto_wake_error": "paused: paused"}), encoding="utf-8")
                with mock.patch.object(dot_browser, "profile_initialized", return_value=True):
                    self.assertFalse(dr.auto_wake_eligible(now))
                    self.assertIn("ChatGPT", services.maintain_subscription() or "")
                    self.assertIsNone(services.maintain_subscription())

                    # Probe cooldown also marks auto-wake ineligible
                    state_path.write_text(json.dumps({"auto_wake_error": None}), encoding="utf-8")
                    self.assertTrue(dr.auto_wake_eligible(now))
                    dr._set_probe_cooldown("not_signed_in", now)
                    self.assertFalse(dr.auto_wake_eligible(now))
                    dr.clear_probe_cooldown()
                    self.assertTrue(dr.auto_wake_eligible(now))


def process(pid, name, command, parent=None):
    return SimpleNamespace(pid=pid, info={"name": name, "cmdline": command}, parent=lambda: parent, name=lambda: name,
                           cmdline=lambda: command or [], is_running=lambda: True)


class ListenerTests(unittest.TestCase):
    @staticmethod
    def connection(port, status="LISTEN", pid=7, ip="127.0.0.1"):
        return SimpleNamespace(status=status, pid=pid, laddr=SimpleNamespace(ip=ip, port=port))

    def test_the_listening_loopback_socket_on_the_port_is_found(self):
        connections = [self.connection(8788, status="ESTABLISHED", pid=1), self.connection(8789, pid=2),
                       self.connection(8788, pid=3, ip="192.0.2.5"), self.connection(8788, pid=4)]
        with mock.patch.object(services.psutil, "net_connections", return_value=connections):
            self.assertEqual(services.listener_pid(8788), 4)
            self.assertIsNone(services.listener_pid(9999))

    def test_a_refused_listing_is_no_listener(self):
        with mock.patch.object(services.psutil, "net_connections", side_effect=services.psutil.AccessDenied()):
            self.assertIsNone(services.listener_pid(8788))


class TunnelTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(services, _tunnel_processes=None, _tunnel_checked=0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_cloudflared_tunnelling_the_dot_port_counts(self):
        listing = [process(1, "cloudflared.exe", ["cloudflared.exe", "tunnel", "--url", "http://127.0.0.1:8788"]),
                   process(2, "cloudflared.exe", ["cloudflared.exe", "tunnel", "--url", "http://127.0.0.1:9000"]),
                   process(3, "cloudflared.exe", ["cloudflared.exe", "tunnel", "--url", "http://127.0.0.1:87880"]),
                   process(4, "cloudflared.exe", None)]
        with mock.patch.object(services, "named_processes", return_value=listing):
            self.assertEqual(services.tunnel_pids(), [1])

    def test_live_cached_tunnel_needs_no_scan_or_command_line_read(self):
        tunnel = mock.Mock(pid=5)
        tunnel.cmdline.return_value = ["cloudflared.exe", "tunnel", "--url", "http://127.0.0.1:8788"]
        tunnel.is_running.return_value = True
        with mock.patch.object(services, "named_processes", return_value=[tunnel]) as scan:
            self.assertEqual(services.tunnel_pids(), [5])
            self.assertEqual(services.tunnel_pids(), [5])
        scan.assert_called_once_with("cloudflared.exe")
        tunnel.cmdline.assert_called_once()

    def test_exited_or_reused_pid_is_replaced_immediately(self):
        old = mock.Mock(pid=5)
        old.is_running.return_value = False
        services._tunnel_processes = [old]
        new = process(6, "cloudflared.exe", ["cloudflared.exe", "tunnel", "--url", "http://127.0.0.1:8788"])
        with mock.patch.object(services, "named_processes", return_value=[new]):
            self.assertEqual(services.tunnel_pids(), [6])

    def test_missing_tunnel_is_rechecked_after_retry_interval(self):
        with mock.patch.object(services, "named_processes", return_value=[]) as scan, \
                mock.patch.object(services.time, "monotonic", return_value=100):
            self.assertEqual(services.tunnel_pids(), [])
            self.assertEqual(services.tunnel_pids(), [])
            scan.assert_called_once()
            with mock.patch.object(services.time, "monotonic", return_value=111):
                self.assertEqual(services.tunnel_pids(), [])
        self.assertEqual(scan.call_count, 2)

    def test_refresh_and_reconnect_share_one_discovery(self):
        entered, release = threading.Event(), threading.Event()
        tunnel = process(7, "cloudflared.exe", ["cloudflared.exe", "tunnel", "--url", "http://127.0.0.1:8788"])
        def discover(name):
            entered.set()
            if not release.wait(2):
                raise TimeoutError("test discovery was not released")
            return [tunnel]
        results = []
        workers = [threading.Thread(target=lambda: results.append(services.tunnel_pids())) for _ in range(2)]
        with mock.patch.object(services, "named_processes", side_effect=discover) as scan:
            try:
                workers[0].start()
                self.assertTrue(entered.wait(2))
                workers[1].start()
            finally:
                release.set()
                for worker in workers:
                    if worker.ident is not None:
                        worker.join(3)
            self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(results, [[7], [7]])
        scan.assert_called_once()

    def test_new_tunnel_is_cached_even_when_negative_cache_is_fresh(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(services, "LOG_DIR", Path(directory)), \
                mock.patch.object(services, "dot_ready", return_value=True), \
                mock.patch.object(services, "named_processes", return_value=[]) as scan, \
                mock.patch.object(services, "cloudflared_path", return_value=Path("cloudflared.exe")), \
                mock.patch.object(services, "hidden_popen", return_value=mock.Mock(pid=8)) as popen, \
                mock.patch.object(services.psutil, "Process", return_value=process(8, "cloudflared.exe", [])):
            self.assertIn("已启动隧道", services.start_dot2api())
            self.assertIn("隧道已在运行", services.start_dot2api())
        scan.assert_called_once()
        popen.assert_called_once()


class NamedProcessTests(unittest.TestCase):
    def test_only_filtered_pids_are_inspected_and_races_are_skipped(self):
        output = '\x22cloudflared.exe\x22,\x2212\x22,\x22Console\x22\n\x22cloudflared.exe\x22,\x2213\x22\n\x22other.exe\x22,\x2214\x22\n'
        candidate = process(12, "cloudflared.exe", [])
        with mock.patch.object(services.subprocess, "run", return_value=SimpleNamespace(stdout=output)) as run, \
                mock.patch.object(services.psutil, "Process", side_effect=[candidate, services.psutil.NoSuchProcess(13)]) as lookup:
            self.assertEqual(services.named_processes("cloudflared.exe"), [candidate])
        self.assertEqual(lookup.call_args_list, [mock.call(12), mock.call(13)])
        self.assertIn("IMAGENAME eq cloudflared.exe", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 10)

    def test_empty_listing_does_not_inspect_processes(self):
        with mock.patch.object(services.subprocess, "run", return_value=SimpleNamespace(stdout="INFO: no matching tasks\n")), \
                mock.patch.object(services.psutil, "Process") as lookup:
            self.assertEqual(services.named_processes("cloudflared.exe"), [])
        lookup.assert_not_called()

    def test_reused_pid_with_different_name_is_ignored(self):
        with mock.patch.object(services.subprocess, "run", return_value=SimpleNamespace(stdout='\x22cloudflared.exe\x22,\x2212\x22\n')), \
                mock.patch.object(services.psutil, "Process", return_value=process(12, "other.exe", [])):
            self.assertEqual(services.named_processes("cloudflared.exe"), [])

class CompositeActionTests(unittest.TestCase):
    def test_restart_keeps_the_tunnel_and_restarts_in_order(self):
        calls = []
        with mock.patch.object(services, "stop_dot2api", side_effect=lambda tunnel=True: calls.append(("stop_dot", tunnel)) or "a"), \
                mock.patch.object(services, "start_dot2api", side_effect=lambda: calls.append(("start_dot",)) or "c"), \
                mock.patch.object(services.time, "sleep"):
            self.assertEqual(services.restart_services(), "a；c")
        self.assertEqual(calls, [("stop_dot", False), ("start_dot",)])


class EasyTierLoginTests(unittest.TestCase):
    def start_all(self, easytier_result):
        with mock.patch.object(services, "start_dot2api", return_value="a"), \
                mock.patch.object(services, "USAGE_FLOAT_SCRIPT", Path("missing-usage-float.py")), \
                mock.patch.object(services.easytier, "start_if_stopped", return_value=easytier_result) as start:
            return services.start_all(), start

    def test_login_start_includes_a_stopped_easytier(self):
        message, start = self.start_all("已启动 EasyTier")
        self.assertIn("已启动 EasyTier", message)
        start.assert_called_once_with()

    def test_restart_services_leaves_easytier_alone(self):
        with mock.patch.object(services, "stop_dot2api", return_value="a"), \
                mock.patch.object(services, "start_dot2api", return_value="c"), \
                mock.patch.object(services.time, "sleep"), \
                mock.patch.object(services.easytier, "stop") as stop, mock.patch.object(services.easytier, "restart") as restart:
            services.restart_services()
        stop.assert_not_called()
        restart.assert_not_called()



class UsageCollectTickTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(services._usage_collect.update, proc=None, started=None)
        services._usage_collect.update(proc=None, started=None)

    def child(self, running):
        proc = mock.Mock(pid=4343)
        proc.poll.return_value = None if running else 0
        return proc

    def test_first_tick_starts_the_routers_own_collector_pass_at_low_priority(self):
        with mock.patch.object(services, "hidden_popen", return_value=self.child(True)) as popen:
            self.assertTrue(services.usage_collect_tick())
        args, _env, _cwd, log, flags = popen.call_args.args
        self.assertEqual(args[1:], [str(services.USAGE_COLLECT_SCRIPT)])
        self.assertEqual((log.name, flags), ("usage-collect.log", services.BELOW_NORMAL_PRIORITY_CLASS))
        self.assertTrue(services.USAGE_COLLECT_SCRIPT.is_file())

    def test_the_frozen_tray_runs_it_through_its_own_executable(self):
        with mock.patch.object(services.component_launch, "frozen", return_value=True), \
                mock.patch.object(services.sys, "executable", "C:/Apps/AgentCompass.exe"), \
                mock.patch.object(services, "hidden_popen", return_value=self.child(True)) as popen:
            self.assertTrue(services.usage_collect_tick())
        self.assertEqual(popen.call_args.args[0], ["C:/Apps/AgentCompass.exe", "--run-component", "usage_collect"])

    def test_a_running_pass_is_not_doubled_and_the_next_waits_for_the_interval(self):
        with mock.patch.object(services, "hidden_popen", return_value=self.child(True)) as popen:
            services.usage_collect_tick()
            self.assertFalse(services.usage_collect_tick(force=True))
        self.assertEqual(popen.call_count, 1)
        with mock.patch.object(services, "hidden_popen", return_value=self.child(False)) as popen:
            services._usage_collect.update(proc=None, started=None)
            self.assertTrue(services.usage_collect_tick())
            self.assertFalse(services.usage_collect_tick())
            services._usage_collect["started"] -= services.USAGE_COLLECT_INTERVAL + 1
            self.assertTrue(services.usage_collect_tick())
        self.assertEqual(popen.call_count, 2)

    def test_stop_kills_only_a_running_pass(self):
        with mock.patch.object(services, "kill_pid") as kill:
            services._usage_collect["proc"] = self.child(False)
            services.stop_usage_collect()
            kill.assert_not_called()
            services._usage_collect["proc"] = self.child(True)
            services.stop_usage_collect()
            kill.assert_called_once_with(4343)


class CapacityTickTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(services._capacity.update, proc=None, started=None)
        services._capacity.update(proc=None, started=None)

    def child(self, running):
        proc = mock.Mock(pid=4242)
        proc.poll.return_value = None if running else 0
        return proc

    def test_first_tick_starts_a_low_priority_pass(self):
        with mock.patch.object(services, "hidden_popen", return_value=self.child(True)) as popen:
            self.assertTrue(services.capacity_tick())
        args, _env, _cwd, log, flags = popen.call_args.args
        self.assertEqual(args[1:], [str(services.CAPACITY_SCRIPT), "--once", "--quiet"])
        self.assertEqual(log.name, "capacity.log")
        self.assertEqual(flags, services.BELOW_NORMAL_PRIORITY_CLASS)

    def test_the_frozen_tray_runs_the_statistics_pass_through_its_own_executable(self):
        with mock.patch.object(services.component_launch, "frozen", return_value=True), \
                mock.patch.object(services.sys, "executable", "C:/Apps/AgentCompass.exe"), \
                mock.patch.object(services, "hidden_popen", return_value=self.child(True)) as popen:
            self.assertTrue(services.capacity_tick())
        self.assertEqual(popen.call_args.args[0],
                         ["C:/Apps/AgentCompass.exe", "--run-component", "capacity_stats", "--once", "--quiet"])

    def test_a_running_pass_is_not_doubled(self):
        with mock.patch.object(services, "hidden_popen", return_value=self.child(True)) as popen:
            services.capacity_tick()
            self.assertFalse(services.capacity_tick(force=True))
        self.assertEqual(popen.call_count, 1)

    def test_next_pass_waits_for_the_interval_unless_forced(self):
        with mock.patch.object(services, "hidden_popen", return_value=self.child(False)) as popen:
            self.assertTrue(services.capacity_tick())
            self.assertFalse(services.capacity_tick())
            self.assertTrue(services.capacity_tick(force=True))
            services._capacity["started"] -= services.CAPACITY_INTERVAL + 1
            self.assertTrue(services.capacity_tick())
        self.assertEqual(popen.call_count, 3)

    def test_stop_kills_only_a_running_pass(self):
        with mock.patch.object(services, "kill_pid") as kill:
            services.stop_capacity()
            services._capacity["proc"] = self.child(False)
            services.stop_capacity()
            kill.assert_not_called()
            services._capacity["proc"] = self.child(True)
            services.stop_capacity()
            kill.assert_called_once_with(4242)


class ToolMissingDegradesTests(unittest.TestCase):
    def test_missing_uv_does_not_start_dot2api(self):
        missing = runtime_paths.ToolMissing("uv", "Dot2API", "Install uv.", "AGENTCOMPASS_UV")
        with mock.patch.object(services, "dot_ready", return_value=False), \
                mock.patch.object(services, "uv_path", side_effect=missing), \
                mock.patch.object(services, "hidden_popen") as popen:
            message = services.start_dot2api()
        self.assertIn("uv", message)
        self.assertIn("Install uv", message)
        popen.assert_not_called()

    def test_missing_cloudflared_still_starts_the_local_server(self):
        missing = runtime_paths.ToolMissing(
            "cloudflared", "the Dot2API public quick tunnel", "Install cloudflared.", "AGENTCOMPASS_CLOUDFLARED"
        )
        with mock.patch.object(services, "dot_ready", return_value=False), \
                mock.patch.object(services, "tunnel_pids", return_value=[]), \
                mock.patch.object(services, "uv_path", return_value=Path("uv.exe")), \
                mock.patch.object(services, "cloudflared_path", side_effect=missing), \
                mock.patch.object(services, "_launch_dot_server", return_value="") as launch:
            message = services.start_dot2api()
        self.assertIn("已启动 Dot2API", message)
        self.assertIn("cloudflared", message)
        launch.assert_called_once()


class DotStartIsHonestTests(unittest.TestCase):
    """A start that did not produce a listening service is reported as a failure, never as "started"."""

    def start(self, launches, repaired=True):
        with mock.patch.object(services, "dot_ready", return_value=False), \
                mock.patch.object(services, "tunnel_pids", return_value=[1]), \
                mock.patch.object(services, "uv_path", return_value=Path("uv.exe")), \
                mock.patch.object(services, "_launch_dot_server", side_effect=launches) as launch, \
                mock.patch.object(services, "repair_dot2api_environment", return_value=repaired) as repair:
            message = services.start_dot2api()
        return message, launch.call_count, repair.call_count

    def test_a_service_that_dies_at_start_is_reported_with_its_last_line_and_shown_by_the_label(self):
        message, launches, repairs = self.start(["ValueError: bad port"])
        self.assertNotIn("已启动", message)
        self.assertIn("ValueError: bad port", message)
        self.assertEqual((launches, repairs), (1, 0))
        with mock.patch.object(services, "dot_ready", return_value=False):
            self.assertIn("ValueError: bad port", services.dot_label())

    def test_a_dangling_package_link_is_reinstalled_once_and_the_start_retried(self):
        message, launches, repairs = self.start(["ModuleNotFoundError: No module named 'dot2api'", ""])
        self.assertIn("已启动 Dot2API", message)
        self.assertEqual((launches, repairs), (2, 1))
        self.assertEqual(services._dot_start_failure, "")


class DotStatusClassTests(unittest.TestCase):
    """The colour of a status comes from its state: a Dot out of dispatch is never a stopped service's grey."""

    def test_a_dot_out_of_dispatch_is_not_the_grey_of_a_stopped_one_in_either_language(self):
        import dot_health
        import i18n
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(i18n, "settings_path", return_value=Path(directory) / "ui-settings.json"), \
                mock.patch.object(services, "_dot_start_failure", ""):
            self.addCleanup(setattr, i18n, "_cache_key", None)
            kinds = {}
            for language in ("zh", "en"):
                i18n.set_language(language)
                with mock.patch.object(services, "dot_ready", return_value=False):
                    self.assertEqual(services.dot_label().kind, "stopped")
                    with mock.patch.object(services, "_dot_start_failure", "exit 1"):
                        found = [services.dot_label().kind]
                for fault in services.DOT_FAULT_LABELS:
                    with mock.patch.object(services, "dot_ready", return_value=True), \
                            mock.patch.object(dot_health, "credential_fault", return_value=fault):
                        found.append(services.dot_label().kind)
                kinds[language] = found
        self.assertEqual(kinds["zh"], kinds["en"])
        self.assertLessEqual(set(kinds["zh"]), {"warn", "error"})


class DotTokenRenewalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.log = Path(self.directory.name)
        (self.log / "data").mkdir()
        (self.log / "data" / "dot2api.sqlite3").write_bytes(b"")
        (self.log / "client.json").write_text(json.dumps({"base_url": "http://127.0.0.1:1", "api_key": "old-api"}))
        (self.log / "connect.json").write_text(json.dumps(
            {"dot_token": "old-dot", "public_base_url": "https://t.example", "mcp_url": "https://t.example/mcp/old-dot"}))
        for patch in (mock.patch.object(services, "LOG_DIR", self.log),
                      mock.patch.dict(services._token_renewal_failures, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def renew(self, rows, issued, now=1000.0):
        with mock.patch("dot_health.token_row", side_effect=lambda database, key: rows[key]), \
                mock.patch.object(services, "_dot_cli", side_effect=issued):
            return services.renew_dot_tokens(now=now)

    def test_an_expired_caller_token_is_replaced_and_the_dot_token_with_its_link_only_when_it_is_due(self):
        week = services.TOKEN_RENEW_WINDOW
        message = self.renew({"old-api": (900.0, False), "old-dot": (1000.0 + 2 * week, False)}, ["new-api"])
        self.assertIsNotNone(message)
        self.assertEqual(json.loads((self.log / "client.json").read_text())["api_key"], "new-api")
        connect = json.loads((self.log / "connect.json").read_text())
        self.assertEqual((connect["dot_token"], connect["mcp_url"]), ("old-dot", "https://t.example/mcp/old-dot"))
        self.renew({"new-api": (1000.0 + 2 * week, False), "old-dot": (1000.0 + week - 1, False)}, ["new-dot"])
        connect = json.loads((self.log / "connect.json").read_text())
        self.assertEqual((connect["dot_token"], connect["mcp_url"]), ("new-dot", "https://t.example/mcp/new-dot"))

    def test_tokens_with_time_left_are_not_touched(self):
        week = services.TOKEN_RENEW_WINDOW
        self.assertIsNone(self.renew({"old-api": (1000.0 + 2 * week, False), "old-dot": (1000.0 + 2 * week, False)}, []))

    def test_a_key_that_names_a_remote_service_is_left_alone(self):
        (self.log / "client.json").write_text(json.dumps({"base_url": "https://dot.example", "api_key": "remote-key"}))
        week = services.TOKEN_RENEW_WINDOW
        self.renew({"remote-key": (1.0, False), "old-dot": (1000.0 + 2 * week, False)}, [])
        self.assertEqual(json.loads((self.log / "client.json").read_text())["api_key"], "remote-key")

    def test_a_caller_token_that_was_issued_is_saved_even_when_the_dot_token_cannot_be_issued(self):
        issued = ["new-api", RuntimeError("database is locked")]
        message = self.renew({"old-api": (1.0, False), "old-dot": (1.0, False)}, issued)
        self.assertIn("续期失败", message)
        self.assertEqual(json.loads((self.log / "client.json").read_text())["api_key"], "new-api")

    def test_a_caller_token_that_cannot_be_issued_never_costs_the_dot_token_and_is_said_again_each_day(self):
        def issue(command, option, principal):
            if principal == "api":
                raise RuntimeError("database is locked")
            return "new-dot"

        later = 1000.0 + 2 * services.TOKEN_RENEW_WINDOW
        rows = {"old-api": (1.0, False), "old-dot": (1.0, False), "new-dot": (later, False)}
        self.assertIn("database is locked", self.renew(rows, issue))
        self.assertEqual(json.loads((self.log / "connect.json").read_text())["dot_token"], "new-dot")
        repeat = 1000.0 + services.TOKEN_FAILURE_REPEAT
        self.assertIsNone(self.renew(rows, issue, now=repeat - 1))
        self.assertIn("database is locked", self.renew(rows, issue, now=repeat))


    def test_one_renewed_and_one_failed_are_both_said_by_name(self):
        later = 1000.0 + 2 * services.TOKEN_RENEW_WINDOW
        message = self.renew({"old-api": (1.0, False), "old-dot": (1.0, False), "new-api": (later, False)},
                             ["new-api", RuntimeError("database is locked")])
        self.assertIn("已续期：调用方令牌", message)
        self.assertIn("续期失败：Dot 令牌：database is locked", message)
        for value in ("old-api", "new-api", "old-dot"):
            self.assertNotIn(value, message)

    def test_the_error_of_a_failed_token_command_never_comes_from_its_output(self):
        done = SimpleNamespace(returncode=1, stdout="secret-token\n", stderr="")
        with mock.patch.object(services, "uv_path", return_value=Path("uv.exe")), \
                mock.patch.object(services, "run_hidden", return_value=done), \
                self.assertRaises(RuntimeError) as raised:
            services._dot_cli("token-issue", "--principal", "api")
        self.assertEqual(str(raised.exception), "exit 1")


class DotServerLaunchTests(unittest.TestCase):
    def test_a_start_that_times_out_reports_only_what_this_start_logged_and_stops_what_it_started(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory)
            (log / "serve.log").write_text("ModuleNotFoundError: from an earlier run\n")
            server = mock.Mock(pid=4321, poll=mock.Mock(return_value=None))
            with mock.patch.object(services, "LOG_DIR", log), mock.patch.object(services, "uv_path", return_value=Path("uv.exe")), \
                    mock.patch.object(services, "dot_env", return_value={}), mock.patch.object(services, "hidden_popen", return_value=server), \
                    mock.patch.object(services, "dot_ready", return_value=False), mock.patch.object(services, "START_WAIT_SECONDS", 0), \
                    mock.patch.object(services, "kill_pid") as kill:
                failure = services._launch_dot_server()
        self.assertNotIn("earlier run", failure)
        kill.assert_called_once_with(4321)


class TunnelRepairTests(unittest.TestCase):
    """A wedged tunnel is replaced; a machine that cannot reach its own address, or is offline, is not a wedged tunnel."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        log = Path(directory.name)
        (log / "connect.json").write_text(json.dumps({"public_base_url": "https://t.example"}))
        for patch in (mock.patch.object(services, "LOG_DIR", log), mock.patch.object(services, "dot_ready", return_value=True),
                      mock.patch.object(services, "time", mock.Mock(sleep=lambda seconds: None, monotonic=lambda: 0))):
            patch.start()
            self.addCleanup(patch.stop)
        services._tunnel_down_since = services._tunnel_rebuilt_at = None
        services._tunnel_rebuilds = 0

    def repair(self, now, answers=False, log="failing", online=True, pids=(7,)):
        with mock.patch.object(services, "tunnel_pids", return_value=list(pids)), \
                mock.patch.object(services, "http_ok", return_value=answers), \
                mock.patch.object(services, "tunnel_log_state", return_value=log), \
                mock.patch.object(services, "internet_reachable", return_value=online), \
                mock.patch.object(services, "kill_pid") as kill, \
                mock.patch.object(services, "start_tunnel", return_value="已启动隧道") as start, \
                mock.patch.object(services, "capture_tunnel_url", return_value="https://new.example"):
            return services.repair_tunnel(now), kill.call_count, start.call_count

    def stuck(self, now=100.0):
        self.repair(now)
        return now + services.TUNNEL_STUCK_SECONDS

    def test_a_tunnel_failing_in_its_own_log_while_this_machine_is_online_is_replaced_after_five_minutes(self):
        self.assertEqual(self.repair(100.0), (None, 0, 0))
        self.assertEqual(self.repair(100.0 + services.TUNNEL_STUCK_SECONDS - 1), (None, 0, 0))
        message, killed, started = self.repair(100.0 + services.TUNNEL_STUCK_SECONDS)
        self.assertEqual((killed, started), (1, 1))
        self.assertIn("已重建", message)

    def test_a_healthy_tunnel_or_an_offline_machine_is_never_replaced(self):
        later = self.stuck()
        self.assertEqual(self.repair(later, log="registered"), (None, 0, 0))
        self.assertEqual(self.repair(later, log="unknown"), (None, 0, 0))
        self.assertEqual(self.repair(later, online=False), (None, 0, 0))

    def test_a_replacement_that_did_not_bring_the_address_back_is_repeated_at_half_the_rate(self):
        later = self.stuck()
        self.assertEqual(self.repair(later)[1:], (1, 1))
        wait = services.TUNNEL_STUCK_SECONDS
        self.repair(later + 1)                       # starts the next five minutes of silence
        self.assertEqual(self.repair(later + 1 + wait), (None, 0, 0))   # twice the wait has not passed
        self.assertEqual(self.repair(later + 2 * wait)[1:], (1, 1))
        self.repair(later + 2 * wait + 1)
        self.assertEqual(self.repair(later + 3 * wait + 1), (None, 0, 0))   # and four times the wait for the third

    def test_a_tunnel_process_that_has_exited_is_started_again_but_not_at_a_fixed_rate(self):
        message, killed, started = self.repair(100.0, pids=())
        self.assertEqual((killed, started), (0, 1))
        self.assertIn("已退出", message)
        self.assertEqual(self.repair(101.0, pids=()), (None, 0, 0))
        self.assertEqual(self.repair(100.0 + 2 * services.TUNNEL_STUCK_SECONDS, pids=())[1:], (0, 1))


class UsageCollectLogRotationTests(unittest.TestCase):
    def test_usage_collect_tick_rotates_log_over_limit_and_keeps_dispatch_notice_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            log_path = state / "usage-collect.log"
            log_path.write_bytes(b"x" * (services.USAGE_COLLECT_LOG_MAX_BYTES + 1))
            notice_log = state / "dispatch-notice.log"
            notice_log.write_bytes(b"y" * (services.DISPATCH_NOTICE_LOG_MAX_BYTES + 1))
            small_log = state / "small.log"
            small_log.write_bytes(b"z" * services.USAGE_COLLECT_LOG_MAX_BYTES)
            with mock.patch.object(services, "STATE_DIR", state), \
                    mock.patch.dict(services._usage_collect, {"proc": None, "started": None}), \
                    mock.patch.object(services.component_launch, "command", return_value=["python", "usage_collect.py"]), \
                    mock.patch.object(services, "hidden_popen", return_value=mock.Mock(poll=lambda: 0)):
                self.assertTrue(services.usage_collect_tick(force=True))
            services._bound_dispatch_notice_log(notice_log)
            services._bound_log_file(small_log, services.USAGE_COLLECT_LOG_MAX_BYTES)
            self.assertFalse(log_path.exists())
            self.assertEqual((state / "usage-collect.log.1").stat().st_size, services.USAGE_COLLECT_LOG_MAX_BYTES + 1)
            self.assertFalse(notice_log.exists())
            self.assertEqual((state / "dispatch-notice.log.1").stat().st_size, services.DISPATCH_NOTICE_LOG_MAX_BYTES + 1)
            self.assertTrue(small_log.exists())


if __name__ == "__main__":
    unittest.main()
