import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dot_browser
import dot_reconnect as dr
import runtime_paths

NOW = 1_800_000_000.0
BASE = "https://new-address.trycloudflare.com"
MCP = BASE + "/mcp/secret-token"


class DueTests(unittest.TestCase):
    def test_the_registered_address_and_link_need_nothing(self):
        self.assertFalse(dr.due({"url": BASE, "mcp_fp": dr.dot_health.mcp_fingerprint(MCP)}, BASE, NOW, MCP))

    def test_a_new_address_is_due(self):
        self.assertTrue(dr.due({"url": "https://old"}, BASE, NOW, MCP))

    def test_a_failed_address_waits_before_the_next_try_and_stops_after_the_last(self):
        failed = {"url": "https://old", "failed_url": BASE, "failed_at": NOW - 60, "tries": 1}
        self.assertFalse(dr.due(failed, BASE, NOW, MCP))
        self.assertTrue(dr.due(failed, BASE, NOW + dr.RETRY_SECONDS, MCP))
        self.assertFalse(dr.due({**failed, "tries": dr.MAX_TRIES}, BASE, NOW + dr.SLOW_RETRY_SECONDS - 120, MCP))

    def test_after_the_last_quick_try_attempts_go_on_slowly(self):
        failed = {"url": "https://old", "failed_url": BASE, "failed_at": NOW, "tries": dr.MAX_TRIES}
        self.assertTrue(dr.due(failed, BASE, NOW + dr.SLOW_RETRY_SECONDS, MCP))

    def test_a_renewed_dot_token_changes_the_link_and_makes_the_registered_address_due(self):
        state = {"url": BASE, "mcp_fp": dr.dot_health.mcp_fingerprint(MCP)}
        self.assertTrue(dr.due(state, BASE, NOW, BASE + "/mcp/renewed-token"))

    def test_a_record_without_a_fingerprint_does_not_show_the_link_was_given(self):
        self.assertTrue(dr.due({"url": BASE}, BASE, NOW, MCP))

    def test_a_dot_paused_in_chatgpt_is_looked_at_again_on_the_short_wait_not_the_slow_one(self):
        paused = {"url": BASE, "mcp_fp": dr.dot_health.mcp_fingerprint(MCP), "wake_pending": True, "failed_at": NOW,
                  "tries": dr.MAX_TRIES, "last_error": "paused: paused"}
        self.assertTrue(dr.due(paused, BASE, NOW + dr.RETRY_SECONDS, MCP))

    def test_a_failure_on_an_older_address_does_not_hold_back_the_new_one(self):
        state = {"url": "https://old", "failed_url": "https://older", "failed_at": NOW, "tries": dr.MAX_TRIES}
        self.assertTrue(dr.due(state, BASE, NOW, MCP))

    def test_pending_old_names_makes_same_address_due_for_cleanup_retry(self):
        old = dr.BASE_NAME + " stale1"
        state = {
            "url": BASE,
            "mcp_fp": dr.dot_health.mcp_fingerprint(MCP),
            "name": dr.BASE_NAME + " curr",
            "wake_pending": False,
            "old_names": [old],
            "failed_at": NOW,
            "tries": 1,
        }
        self.assertFalse(dr.due(state, BASE, NOW + 60, MCP))
        self.assertTrue(dr.due(state, BASE, NOW + dr.RETRY_SECONDS, MCP))


class NodeResolutionTests(unittest.TestCase):
    def test_run_node_uses_runtime_paths_node_path_instead_of_bare_which(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_node = Path(directory) / "node.exe"
            fake_node.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENTCOMPASS_NODE": str(fake_node)}), \
                    mock.patch.object(dr.owned_process, "direct", side_effect=lambda argv: (argv, {})), \
                    mock.patch.object(dr.subprocess, "run") as run_mock:
                run_mock.return_value = mock.Mock(stdout='{"ok": true, "installed": []}\n', stderr="")
                res = dr.run_node("http://127.0.0.1:17852", "list")
            self.assertTrue(res["ok"])
            self.assertEqual(Path(run_mock.call_args.args[0][0]), fake_node)

        with mock.patch.object(runtime_paths, "node_path", side_effect=runtime_paths.ToolMissing("node", "f", "i", "AGENTCOMPASS_NODE")):
            res = dr.run_node("http://127.0.0.1:17852", "list")
            self.assertFalse(res["ok"])
            self.assertEqual(res["step"], "node")


class DotBrowserUnitTests(unittest.TestCase):
    def setUp(self):
        dot_browser._ACTIVE.clear()
        self.addCleanup(dot_browser._ACTIVE.clear)

    def test_profile_dir_env_override_and_status(self):
        with tempfile.TemporaryDirectory() as directory:
            prof = Path(directory) / "dot-profile"
            with mock.patch.dict(os.environ, {"AGENTCOMPASS_DOT_BROWSER_PROFILE": str(prof)}), \
                    mock.patch.object(dot_browser, "running", return_value=False), \
                    mock.patch.object(dot_browser, "chrome_executable", return_value=Path(directory) / "chrome.exe"):
                st = dot_browser.status(cdp_port=17852)
                self.assertEqual(st["profile_dir"], str(prof))
                self.assertFalse(st["profile_ready"])
                self.assertFalse(st["running"])
                (prof / "Default").mkdir(parents=True)
                self.assertTrue(dot_browser.profile_initialized(prof))

    def test_status_probe_running_false_never_probes_loopback_port(self):
        with tempfile.TemporaryDirectory() as directory:
            prof = Path(directory) / "dot-profile"
            with mock.patch.object(dot_browser, "running", side_effect=AssertionError("must not probe port")), \
                    mock.patch.object(dot_browser, "chrome_executable", return_value=Path(directory) / "chrome.exe"):
                st = dot_browser.status(cdp_port=17852, profile=prof, probe_running=False)
        self.assertFalse(st["running"])
        self.assertTrue(st["chrome_found"])

    def test_ensure_running_timeout_terminates_launched_chrome(self):
        fake_proc = mock.Mock(pid=4242)
        fake_proc.poll.return_value = None
        with tempfile.TemporaryDirectory() as directory:
            chrome = Path(directory) / "chrome.exe"
            chrome.write_text("", encoding="utf-8")
            with mock.patch.object(dot_browser, "chrome_executable", return_value=chrome), \
                    mock.patch.object(dot_browser, "running", return_value=False), \
                    mock.patch.object(dot_browser.subprocess, "Popen", return_value=fake_proc), \
                    mock.patch.object(dot_browser, "_terminate_process") as term_mock:
                with self.assertRaises(RuntimeError):
                    dot_browser.ensure_running(background=True, timeout=0.0, cdp_port=17991, profile=Path(directory) / "p")
            term_mock.assert_called_once_with(fake_proc, 4242)
            self.assertNotIn(17991, dot_browser._ACTIVE)

    def test_close_respects_owner_and_never_closes_visible_login_window(self):
        fake_bg = mock.Mock(pid=1001)
        fake_login = mock.Mock(pid=1002)
        is_up = [False]
        with tempfile.TemporaryDirectory() as directory:
            chrome = Path(directory) / "chrome.exe"
            chrome.write_text("", encoding="utf-8")
            launched = iter([fake_bg, fake_login])

            def fake_popen(*args, **kwargs):
                is_up[0] = True
                return next(launched)

            def fake_cdp_close(cdp):
                is_up[0] = False
                return True

            with mock.patch.object(dot_browser, "chrome_executable", return_value=chrome), \
                    mock.patch.object(dot_browser, "running", side_effect=lambda cdp=None: is_up[0]), \
                    mock.patch.object(dot_browser, "_has_chatgpt_tab", return_value=True), \
                    mock.patch.object(dot_browser, "_open_tab", return_value=True) as open_tab, \
                    mock.patch.object(dot_browser.subprocess, "Popen", side_effect=fake_popen), \
                    mock.patch.object(dot_browser, "_cdp_close_via_node", side_effect=fake_cdp_close) as cdp_close:
                cdp, bg_owner = dot_browser.ensure_running(background=True, cdp_port=17992, profile=Path(directory) / "p")
                self.assertIsNotNone(bg_owner)
                # User clicks "登录 ChatGPT" while background reconnect is in flight:
                # background instance is closed and replaced by a visible login window.
                dot_browser.open_login(cdp_port=17992, profile=Path(directory) / "p")
                self.assertEqual(cdp_close.call_count, 1)
                self.assertTrue(dot_browser.login_window_open(17992))

                # Background reconnect's finally block tries to close using its stale bg_owner:
                # MUST refuse and leave the visible login window running!
                self.assertFalse(dot_browser.close(cdp, owner=bg_owner))
                self.assertEqual(cdp_close.call_count, 1)
                self.assertTrue(is_up[0])
                self.assertTrue(dot_browser.login_window_open(17992))

                # Second click on "登录 ChatGPT" while login window is already open:
                # MUST NOT close/reopen it, only open/reuse a tab.
                dot_browser.open_login(cdp_port=17992, profile=Path(directory) / "p")
                self.assertEqual(cdp_close.call_count, 1)
                open_tab.assert_called()

    def test_close_falls_back_to_terminate_when_node_cdp_close_fails(self):
        fake_proc = mock.Mock(pid=2020)
        is_up = [True]

        def kill_side_effect(proc, pid):
            is_up[0] = False

        inst = dot_browser.BrowserInstance(
            token="tok-1", port=17993, endpoint="http://127.0.0.1:17993",
            mode="background", pid=2020, proc=fake_proc,
        )
        dot_browser._ACTIVE[17993] = inst
        with mock.patch.object(dot_browser, "running", side_effect=lambda cdp=None: is_up[0]), \
                mock.patch.object(dot_browser, "_cdp_close_via_node", return_value=False), \
                mock.patch.object(dot_browser, "_terminate_process", side_effect=kill_side_effect) as term_mock:
            closed = dot_browser.close("http://127.0.0.1:17993", wait=0.1, owner=inst)
        self.assertTrue(closed)
        term_mock.assert_called_once_with(fake_proc, 2020)
        self.assertNotIn(17993, dot_browser._ACTIVE)


    def test_close_terminates_hung_owned_process_when_debug_port_is_unresponsive(self):
        fake_proc = mock.Mock(pid=3030)
        fake_proc.poll.return_value = None
        inst = dot_browser.BrowserInstance(
            token="tok-hung", port=17994, endpoint="http://127.0.0.1:17994",
            mode="background", pid=3030, proc=fake_proc,
        )
        dot_browser._ACTIVE[17994] = inst
        with mock.patch.object(dot_browser, "running", return_value=False), \
                mock.patch.object(dot_browser, "_terminate_process") as term_mock:
            closed = dot_browser.close("http://127.0.0.1:17994", wait=0.1, owner=inst)
        self.assertTrue(closed)
        term_mock.assert_called_once_with(fake_proc, 3030)
        self.assertNotIn(17994, dot_browser._ACTIVE)

    def test_probe_waits_for_delayed_page_and_classifies_non_200_or_timeout_as_probe_failure(self):
        script_url = dr.SCRIPT.resolve().as_uri()
        js = f"""
import {{ probe }} from {json.dumps(script_url)};
const out = {{}};

// 1. Delayed navigation: about:blank -> loading -> complete + 200 signedIn
let calls = 0;
const delayedPage = {{
  async evaluate(expr) {{
    if (expr.includes("/api/auth/session")) {{
      return {{ status: 200, text: JSON.stringify({{ user: {{ id: "u1" }} }}) }};
    }}
    calls++;
    if (calls === 1) return {{ url: "about:blank", title: "", readyState: "complete" }};
    if (calls === 2) return {{ url: "https://chatgpt.com/", title: "", readyState: "loading" }};
    return {{ url: "https://chatgpt.com/", title: "ChatGPT", readyState: "complete" }};
  }},
}};
out.delayed = await probe(delayedPage, "https://chatgpt.com", 5);
out.delayedCalls = calls;

// 2. Non-200 session response (even with valid JSON body) must throw probe_session, never return signedIn=false
const http503Page = {{
  async evaluate(expr) {{
    if (expr.includes("/api/auth/session")) {{
      return {{ status: 503, text: JSON.stringify({{ error: "service unavailable" }}) }};
    }}
    return {{ url: "https://chatgpt.com/", title: "ChatGPT", readyState: "complete" }};
  }},
}};
try {{
  await probe(http503Page, "https://chatgpt.com", 5);
  out.http503 = "unexpected_ok";
}} catch (err) {{
  out.http503 = {{ step: err.step, message: err.message }};
}}

// 3. Page stuck on about:blank past timeout must throw probe_timeout, never signedIn=false
const blankPage = {{
  async evaluate() {{
    return {{ url: "about:blank", title: "", readyState: "complete" }};
  }},
}};
try {{
  await probe(blankPage, "https://chatgpt.com", 0.5);
  out.blank = "unexpected_ok";
}} catch (err) {{
  out.blank = {{ step: err.step, message: err.message }};
}}
console.log(JSON.stringify(out));
"""
        node = str(runtime_paths.node_path())
        done = dr.subprocess.run(
            [node, "--input-type=module", "-e", js],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=True,
        )
        data = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertTrue(data["delayed"]["signedIn"])
        self.assertEqual(data["delayed"]["authStatus"], 200)
        self.assertGreaterEqual(data["delayedCalls"], 3)
        self.assertEqual(data["http503"]["step"], "probe_session")
        self.assertEqual(data["blank"]["step"], "probe_timeout")


class ReconnectTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_path = Path(directory.name) / "dot-plugin.json"
        self.profile_path = Path(directory.name) / "dot-browser" / "chrome-profile"
        dr.clear_probe_cooldown()
        dot_browser._ACTIVE.clear()
        self.addCleanup(dr.clear_probe_cooldown)
        self.addCleanup(dot_browser._ACTIVE.clear)
        patches = [
            mock.patch.object(dr, "STATE", self.state_path),
            mock.patch.object(dr, "published", return_value=(BASE, MCP)),
            mock.patch.object(dr.dot_browser, "profile_dir", return_value=self.profile_path),
            mock.patch.object(dr.dot_browser, "running", return_value=True),
            mock.patch.object(dr.dot_browser, "profile_initialized", return_value=True),
            mock.patch.object(dr.dot_browser, "login_window_open", return_value=False),
            mock.patch.object(dr.dot_browser, "ensure_running", return_value=("http://127.0.0.1:17852", None)),
            mock.patch.object(dr.dot_browser, "close", return_value=True),
            mock.patch.object(dr.services, "dot_ready", return_value=True),
            mock.patch.object(dr.services, "tunnel_pids", return_value=[5]),
            mock.patch.object(dr.services, "http_ok", return_value=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.calls = []

    def node(self, results):
        def run(endpoint, *arguments):
            if arguments[0] == "probe" and "probe" not in results:
                return {"ok": True, "chatgpt": True, "signedIn": True}
            self.calls.append(arguments)
            return results[arguments[0]]
        return mock.patch.object(dr, "run_node", side_effect=run)

    def test_empty_state_bootstraps_only_this_host_and_sends_one_wake(self):
        with self.node({"register": {"ok": True}, "wake": {"ok": True}}):
            self.assertIn("已自动更新", dr.reconnect(NOW))
        self.assertEqual([c[0] for c in self.calls], ["register", "wake"])
        self.assertEqual(dr.load_state()["host"], dr.HOST)

    def test_started_background_browser_is_closed_with_its_owner_after_reconnect(self):
        owner = dot_browser.BrowserInstance(token="bg-1", port=17852, endpoint="http://127.0.0.1:17852", mode="background")
        with mock.patch.object(dr.dot_browser, "ensure_running", return_value=("http://127.0.0.1:17852", owner)), \
                mock.patch.object(dr.dot_browser, "close") as close_mock, \
                self.node({"register": {"ok": True}, "wake": {"ok": True}}):
            dr.reconnect(NOW)
        close_mock.assert_called_once_with("http://127.0.0.1:17852", owner=owner)

    def test_login_window_open_blocks_background_reconnect_without_backoff_or_navigation(self):
        dr.save_state({"url": "https://old", "name": "old"})
        with mock.patch.object(dr.dot_browser, "login_window_open", return_value=True), \
                mock.patch.object(dr.dot_browser, "ensure_running", side_effect=AssertionError("must not hijack login")), \
                self.node({}):
            detail = dr.reconnect_detailed(NOW, manual=False)
        self.assertEqual(detail["status"], "blocked")
        self.assertEqual(detail["reason"], "login_window_open")
        self.assertNotIn("failed_at", dr.load_state())
        self.assertEqual(self.calls, [])

    def test_unsigned_in_profile_is_blocked_without_entering_retry_backoff(self):
        dr.save_state({"url": "https://old", "name": "old"})
        with self.node({"probe": {"ok": True, "chatgpt": True, "signedIn": False}}):
            detail = dr.reconnect_detailed(NOW, manual=False)
        self.assertEqual(detail["status"], "blocked")
        self.assertEqual(detail["reason"], "not_signed_in")
        self.assertEqual([c[0] for c in self.calls], ["probe"])
        self.assertNotIn("failed_at", dr.load_state())
        self.assertNotIn("tries", dr.load_state())

        # During probe cooldown, background reconnect MUST NOT launch Chrome.
        with mock.patch.object(dr.dot_browser, "ensure_running", side_effect=AssertionError("must not launch Chrome during cooldown")), \
                self.node({}):
            cooled = dr.reconnect_detailed(NOW + 60, manual=False)
        self.assertEqual(cooled["status"], "blocked")
        self.assertEqual(cooled["reason"], "probe_cooldown")
        self.assertEqual(cooled["cooldown_for"], "not_signed_in")

        # Manual reconnect ignores probe cooldown.
        self.calls.clear()
        with self.node({"probe": {"ok": True, "chatgpt": True, "signedIn": True},
                        "register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": True}}):
            manual_res = dr.reconnect_detailed(NOW + 60, manual=True)
        self.assertEqual(manual_res["status"], "updated")

    def test_probe_failure_cools_down_background_and_login_window_activity_clears_it(self):
        dr.save_state({"url": "https://old", "name": "old"})
        with self.node({"probe": {"ok": False, "step": "probe_timeout", "error": "timed out"}}):
            detail = dr.reconnect_detailed(NOW, manual=False)
        self.assertEqual(detail["status"], "blocked")
        self.assertEqual(detail["reason"], "browser_probe_failed")
        self.assertNotIn("failed_at", dr.load_state())
        self.assertNotIn("tries", dr.load_state())

        # Within cooldown window: background does not launch Chrome.
        with mock.patch.object(dr.dot_browser, "ensure_running", side_effect=AssertionError("must not launch Chrome during cooldown")), \
                self.node({}):
            cooled = dr.reconnect_detailed(NOW + 60, manual=False)
        self.assertEqual(cooled["status"], "blocked")
        self.assertEqual(cooled["reason"], "probe_cooldown")
        self.assertEqual(cooled["cooldown_for"], "browser_probe_failed")

        # Opening or closing the login window clears the cooldown immediately.
        dot_browser._mark_login_activity(self.profile_path)
        self.calls.clear()
        with self.node({"probe": {"ok": True, "chatgpt": True, "signedIn": True},
                        "register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": True}}):
            resumed = dr.reconnect_detailed(NOW + 60, manual=False)
        self.assertEqual(resumed["status"], "updated")

        # Cooldown also expires naturally after PROBE_FAILED_COOLDOWN_SECONDS.
        dr.save_state({"url": "https://old", "name": "old"})
        with self.node({"probe": {"ok": False, "step": "probe_session", "error": "HTTP 503"}}):
            dr.reconnect_detailed(NOW + 100, manual=False)
        self.calls.clear()
        with self.node({"probe": {"ok": True, "chatgpt": True, "signedIn": True},
                        "register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": True}}):
            after = dr.reconnect_detailed(NOW + 100 + dr.PROBE_FAILED_COOLDOWN_SECONDS, manual=False)
        self.assertEqual(after["status"], "updated")

    def test_manual_and_background_reconnect_share_mutex_lock(self):
        import threading
        entered = threading.Event()
        release = threading.Event()
        results = {}

        def slow_probe(endpoint, *arguments):
            entered.set()
            release.wait(timeout=5)
            return {"ok": True, "chatgpt": True, "signedIn": False}

        with mock.patch.object(dr, "run_node", side_effect=slow_probe):
            t = threading.Thread(target=lambda: results.__setitem__("bg", dr.reconnect_detailed(NOW, manual=False)))
            t.start()
            self.assertTrue(entered.wait(timeout=5))
            manual_res = dr.reconnect_detailed(NOW, manual=True)
            release.set()
            t.join(timeout=5)
        self.assertEqual(manual_res["status"], "blocked")
        self.assertEqual(manual_res["reason"], "already_reconnecting")
        self.assertIn("正在进行中", manual_res["message"])

    def test_manual_reconnect_distinguishes_blocked_preconditions_from_up_to_date(self):
        dr.save_state({"url": "https://old", "name": "old"})
        with mock.patch.object(dr.services, "dot_ready", return_value=False), self.node({}):
            self.assertIsNone(dr.reconnect(NOW))
            detail = dr.reconnect_detailed(NOW, manual=True)
            self.assertEqual(detail["status"], "blocked")
            self.assertNotIn("隧道地址未变化", dr.reconnect_manual(NOW))
        with mock.patch.object(dr.dot_browser, "running", return_value=False), \
                mock.patch.object(dr.dot_browser, "profile_initialized", return_value=False), self.node({}):
            detail = dr.reconnect_detailed(NOW, manual=True)
            self.assertEqual(detail["status"], "blocked")
            self.assertIn("登录 ChatGPT", detail["message"])
        dr.save_state({"url": BASE, "mcp_fp": dr.dot_health.mcp_fingerprint(MCP), "name": dr.BASE_NAME + " cur",
                       "wake_pending": False, "old_names": []})
        detail = dr.reconnect_detailed(NOW, manual=True)
        self.assertEqual(detail["status"], "up_to_date")
        self.assertEqual(dr.reconnect_manual(NOW), "隧道地址未变化，无需重连")
        self.assertEqual(self.calls, [])

    def test_nothing_runs_while_a_prerequisite_is_missing(self):
        dr.save_state({"url": "https://old", "name": "old"})
        for target, value in (("dot_ready", False), ("tunnel_pids", []), ("http_ok", False)):
            with mock.patch.object(dr.services, target, return_value=value), self.node({}):
                self.assertIsNone(dr.reconnect(NOW))
        with mock.patch.object(dr.dot_browser, "ensure_running", side_effect=FileNotFoundError("no chrome")), self.node({}):
            self.assertIsNone(dr.reconnect(NOW))
        self.assertEqual(self.calls, [])

    def test_a_new_address_adds_the_plugin_wakes_the_dot_and_removes_the_dead_plugins(self):
        old, older = dr.BASE_NAME + " old", dr.BASE_NAME + " older"
        dr.save_state({"url": "https://old", "name": old, "old_names": [older, "Dot OTHERHOST old", "本机 Dot"]})
        with self.node({"register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": True}}):
            message = dr.reconnect(NOW)
        self.assertEqual([call[0] for call in self.calls], ["register", "wake", "remove"])
        self.assertEqual(self.calls[2][1:], (old, older))
        self.assertIn("已自动更新", message)
        state = dr.load_state()
        self.assertEqual((state["url"], state["old_names"]), (BASE, []))
        self.assertTrue(state["name"].startswith(dr.BASE_NAME + " "))

    def test_the_secret_url_is_passed_in_a_file_not_on_the_command_line(self):
        dr.save_state({"url": "https://old", "name": "old"})
        with self.node({"register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": True}}):
            dr.reconnect(NOW)
        for call in self.calls:
            self.assertNotIn(MCP, " ".join(call))

    def test_a_refused_address_is_recorded_reported_once_and_retried_later(self):
        dr.save_state({"url": "https://old", "name": "old", "old_names": []})
        refused = {"register": {"ok": False, "step": "create", "error": "refused"}}
        with self.node(refused):
            self.assertIn("失败", dr.reconnect(NOW))
            self.assertIsNone(dr.reconnect(NOW + 10))
            second = dr.reconnect(NOW + dr.RETRY_SECONDS + 1)
        self.assertIsNone(second)
        state = dr.load_state()
        self.assertEqual((state["url"], state["failed_url"], state["tries"]), ("https://old", BASE, 2))
        self.assertEqual([call[0] for call in self.calls], ["register", "register"])
        self.assertEqual(len(state["old_names"]), 1)

    def test_a_failed_wake_is_reported_but_the_new_plugin_is_kept(self):
        dr.save_state({"url": "https://old", "name": "old"})
        with self.node({"register": {"ok": True}, "wake": {"ok": False, "step": "type", "error": "x"}, "remove": {"ok": True}}):
            message = dr.reconnect(NOW)
        self.assertIn("没能给 Dot 发消息", message)
        self.assertEqual(dr.load_state()["url"], BASE)
        self.assertTrue(dr.load_state()["wake_pending"])
        self.assertFalse(dr.due(dr.load_state(), BASE, NOW + 60, MCP))
        self.assertTrue(dr.due(dr.load_state(), BASE, NOW + dr.RETRY_SECONDS, MCP))
        self.assertNotIn("remove", [call[0] for call in self.calls])

    def test_a_renewed_link_is_registered_even_while_a_wake_is_pending(self):
        dr.save_state({"url": BASE, "mcp_fp": dr.dot_health.mcp_fingerprint(BASE + "/mcp/older-token"), "name": dr.BASE_NAME + " older",
                       "wake_pending": True, "failed_url": BASE, "failed_at": NOW - 99999, "tries": 1, "at": NOW})
        with self.node({"register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": True}}):
            dr.reconnect(NOW)
        self.assertEqual([call[0] for call in self.calls], ["register", "wake", "remove"])
        self.assertEqual(dr.load_state()["mcp_fp"], dr.dot_health.mcp_fingerprint(MCP))

    def test_a_pending_wake_is_sent_again_later_without_registering_the_plugin_twice(self):
        old = dr.BASE_NAME + " old"
        dr.save_state({"url": BASE, "mcp_fp": dr.dot_health.mcp_fingerprint(MCP), "name": dr.BASE_NAME + " new", "old_names": [old], "wake_pending": True,
                       "failed_url": BASE, "failed_at": NOW, "tries": 1, "at": NOW})
        with self.node({"wake": {"ok": True}, "remove": {"ok": True}}):
            dr.reconnect(NOW + dr.RETRY_SECONDS)
        self.assertEqual([call[0] for call in self.calls], ["wake", "remove"])
        self.assertFalse(dr.load_state()["wake_pending"])

    def test_a_dot_paused_in_chatgpt_is_named_and_read_as_that_by_the_router_side(self):
        dr.save_state({"url": "https://old", "name": "old"})
        with self.node({"register": {"ok": True}, "wake": {"ok": False, "step": "paused", "error": "x"}}):
            message = dr.reconnect(NOW)
        self.assertIn("暂停", message)
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".dot2api").mkdir()
            (Path(home) / ".dot2api/connect.json").write_text(json.dumps({"public_base_url": BASE, "mcp_url": MCP}))
            self.assertEqual(dr.dot_health.plugin_fault(home, dr.STATE.parent), dr.dot_health.DOT_PAUSED)

    def test_dead_plugins_stay_on_the_list_when_removing_them_fails_and_retry_on_next_due_cycle(self):
        old = dr.BASE_NAME + " old"
        dr.save_state({"url": "https://old", "name": old})
        with self.node({"register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": False, "step": "delete", "error": "y"}}):
            dr.reconnect(NOW)
        state = dr.load_state()
        self.assertEqual(state["old_names"], [old])
        self.assertFalse(state["wake_pending"])
        # Same URL/MCP: before retry backoff it is not due; after retry backoff it runs ONLY remove.
        self.assertFalse(dr.due(state, BASE, NOW + 60, MCP))
        self.assertTrue(dr.due(state, BASE, NOW + dr.RETRY_SECONDS, MCP))
        self.calls.clear()
        with self.node({"remove": {"ok": True}}):
            cleaned = dr.reconnect(NOW + dr.RETRY_SECONDS)
        self.assertEqual([call[0] for call in self.calls], ["remove"])
        self.assertEqual(self.calls[0][1:], (old,))
        self.assertIn("已清理", cleaned or "")
        self.assertEqual(dr.load_state()["old_names"], [])

    def test_wake_preserves_other_hosts_and_does_not_cancel_their_subscriptions(self):
        message = dr.wake_message(dr.BASE_NAME + " new")
        self.assertIn(dr.HOST, message)
        self.assertIn("保留所有其他主机的插件、队列订阅和任务", message)
        self.assertIn("只替换本主机", message)

    def test_reconnect_preserves_non_reconnect_fields_such_as_transfer_repo(self):
        old = dr.BASE_NAME + " old"
        extras = {"transfer_repo": "owner/dot-transfer", "custom_flag": True}
        dr.save_state({"url": "https://old", "name": old, **extras})
        with self.node({"register": {"ok": False, "step": "create", "error": "x"}}):
            dr.reconnect(NOW)
        state = dr.load_state()
        self.assertEqual(state.get("transfer_repo"), "owner/dot-transfer")
        self.assertIs(state.get("custom_flag"), True)
        with self.node({"register": {"ok": True}, "wake": {"ok": False, "step": "type", "error": "x"}}):
            dr.reconnect(NOW + dr.RETRY_SECONDS + 1)
        state = dr.load_state()
        self.assertEqual(state.get("transfer_repo"), "owner/dot-transfer")
        self.assertIs(state.get("custom_flag"), True)
        with self.node({"wake": {"ok": True}, "remove": {"ok": True}}):
            dr.reconnect(NOW + 2 * dr.RETRY_SECONDS + 2)
        state = dr.load_state()
        self.assertEqual(state["url"], BASE)
        self.assertEqual(state["old_names"], [])
        self.assertFalse(state["wake_pending"])
        self.assertEqual(state.get("transfer_repo"), "owner/dot-transfer")
        self.assertIs(state.get("custom_flag"), True)

    def test_bom_file_corrupt_file_and_concurrent_extra_field_update_are_safe(self):
        self.state_path.write_bytes(
            b"\xef\xbb\xbf" + json.dumps({"url": "https://old", "name": "old", "transfer_repo": "owner/bom-repo"}).encode("utf-8")
        )
        self.assertEqual(dr.load_state()["transfer_repo"], "owner/bom-repo")

        def update_extra_during_register(endpoint, *arguments):
            if arguments[0] == "probe":
                return {"ok": True, "chatgpt": True, "signedIn": True}
            self.state_path.write_text(
                json.dumps({"url": "https://old", "name": "old", "transfer_repo": "owner/newer-repo"}),
                encoding="utf-8",
            )
            return {"ok": False, "step": "create", "error": "x"}

        with mock.patch.object(dr, "run_node", side_effect=update_extra_during_register):
            dr.reconnect(NOW)
        self.assertEqual(dr.load_state().get("transfer_repo"), "owner/newer-repo")

        corrupt = "{not valid json"
        self.state_path.write_text(corrupt, encoding="utf-8")
        self.assertFalse(dr._save_reconnect_state({"url": BASE}))
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), corrupt)

    def test_state_save_failure_stops_cleanup_and_reports_failure(self):
        old_name = f"{dr.BASE_NAME} 000000"
        dr.save_state({"url": "https://old", "mcp_fp": "old", "name": old_name})
        calls = []

        def corrupt_on_wake(endpoint, *arguments):
            if arguments[0] == "probe":
                return {"ok": True, "chatgpt": True, "signedIn": True}
            calls.append(arguments[0])
            if arguments[0] == "wake":
                self.state_path.write_text("{corrupt", encoding="utf-8")
            return {"ok": True}

        with mock.patch.object(dr, "run_node", side_effect=corrupt_on_wake):
            note = dr.reconnect(NOW)
        self.assertEqual(calls, ["register", "wake"])
        self.assertIn("失败", note or "")
        self.assertNotIn("已自动更新", note or "")


if __name__ == "__main__":
    unittest.main()
