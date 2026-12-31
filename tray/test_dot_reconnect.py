import json
import os
import tempfile
import time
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
            runs = [0]

            def fake_popen(*args, **kwargs):
                is_up[0] = True
                runs[0] += 1
                return next(launched)

            def fake_cdp_close(cdp):
                is_up[0] = False
                return True

            with mock.patch.object(dot_browser, "chrome_executable", return_value=chrome), \
                    mock.patch.object(dot_browser, "running", side_effect=lambda cdp=None: is_up[0]), \
                    mock.patch.object(dot_browser, "_browser_id", side_effect=lambda cdp: f"run-{runs[0]}" if is_up[0] else ""), \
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
            mode="background", pid=2020, proc=fake_proc, browser_id="run-1",
        )
        dot_browser._ACTIVE[17993] = inst
        with mock.patch.object(dot_browser, "_browser_id", side_effect=lambda cdp: "run-1" if is_up[0] else ""), \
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
        with mock.patch.object(dot_browser, "_browser_id", return_value=""), \
                mock.patch.object(dot_browser, "_terminate_process") as term_mock:
            closed = dot_browser.close("http://127.0.0.1:17994", wait=0.1, owner=inst)
        self.assertTrue(closed)
        term_mock.assert_called_once_with(fake_proc, 3030)
        self.assertNotIn(17994, dot_browser._ACTIVE)

    def test_a_browser_on_the_port_that_is_not_the_recorded_one_is_never_used_claimed_or_closed(self):
        # Rule (dot_browser._is_live): only the browser run recorded at launch is ours; whatever else answers is left alone.
        exited = mock.Mock(pid=4040)
        exited.poll.return_value = 0
        for recorded in (True, False):
            with self.subTest(recorded=recorded), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(dot_browser, "running", return_value=True), \
                    mock.patch.object(dot_browser, "_browser_id", return_value="someone-else"), \
                    mock.patch.object(dot_browser, "_open_tab") as open_tab, \
                    mock.patch.object(dot_browser, "_cdp_close_via_node") as cdp_close, \
                    mock.patch.object(dot_browser, "_terminate_process") as terminate:
                profile, cdp = Path(directory) / "p", "http://127.0.0.1:17995"
                owner = dot_browser.BrowserInstance(token="gone", port=17995, endpoint=cdp, mode="background", pid=4040,
                                                    proc=exited, profile=profile, browser_id="run-1")
                for use in (lambda: dot_browser.ensure_running(cdp_port=17995, profile=profile),
                            lambda: dot_browser.open_login(cdp_port=17995, profile=profile),
                            lambda: self.assertFalse(dot_browser.close(cdp, owner=owner, profile=profile))):
                    dot_browser._ACTIVE.clear()
                    doc = {}
                    if recorded:
                        dot_browser._set_instance(doc, owner)
                    dot_browser._save_state(profile, doc)
                    try:
                        use()
                    except RuntimeError as exc:
                        self.assertIn("17995", str(exc))
                self.assertFalse(dot_browser.login_window_open(17995, profile))
                for touched in (open_tab, cdp_close, terminate):
                    touched.assert_not_called()

    def test_sign_in_reports_a_background_window_that_did_not_close_and_opens_nothing(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(dot_browser, "running", return_value=True), \
                mock.patch.object(dot_browser, "_browser_id", return_value="run-1"), \
                mock.patch.object(dot_browser, "close", return_value=False), \
                mock.patch.object(dot_browser.subprocess, "Popen", side_effect=AssertionError("started")):
            dot_browser._ACTIVE[17996] = dot_browser.BrowserInstance(
                token="bg", port=17996, endpoint="http://127.0.0.1:17996", mode="background", browser_id="run-1")
            with self.assertRaises(RuntimeError):
                dot_browser.open_login(cdp_port=17996, profile=Path(directory) / "p")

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


class AutoWakeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state_path = self.root / "dot-plugin.json"
        self.log_dir = self.root / "dot2api"
        (self.log_dir / "data").mkdir(parents=True)
        self.db_path = self.log_dir / "data" / "dot2api.sqlite3"
        dr.clear_probe_cooldown()
        self.addCleanup(dr.clear_probe_cooldown)
        patches = [
            mock.patch.object(dr, "STATE", self.state_path),
            mock.patch.object(dr, "published", return_value=(BASE, MCP)),
            mock.patch.object(dr.dot_browser, "running", return_value=True),
            mock.patch.object(dr.dot_browser, "profile_initialized", return_value=True),
            mock.patch.object(dr.dot_browser, "login_window_open", return_value=False),
            mock.patch.object(dr.dot_browser, "ensure_running", return_value=("http://127.0.0.1:17852", None)),
            mock.patch.object(dr.dot_browser, "close", return_value=True),
            mock.patch.object(dr.services, "LOG_DIR", self.log_dir),
            mock.patch.object(dr.services, "dot_ready", return_value=True),
            mock.patch.object(dr.services, "tunnel_pids", return_value=[5]),
            mock.patch.object(dr.services, "http_ok", return_value=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

    def _base_state(self, **extra):
        return {
            "host": dr.HOST,
            "url": BASE,
            "mcp_fp": dr.dot_health.mcp_fingerprint(MCP),
            "name": dr.BASE_NAME + " cur",
            "at": NOW - 600,
            "old_names": [],
            "wake_pending": False,
            **extra,
        }

    def _seed_db(self, *, queued_at=None, sub_exp=NOW + 7200, dot_act=None):
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.execute('DROP TABLE IF EXISTS tasks')
        conn.execute('DROP TABLE IF EXISTS subscriptions')
        conn.execute('DROP TABLE IF EXISTS audit')
        conn.execute(
            'CREATE TABLE tasks (queue TEXT, status TEXT, available_at REAL, expires REAL, '
            'attempts INTEGER, max_attempts INTEGER, lease_until REAL, idempotency_key TEXT, created REAL)'
        )
        conn.execute('CREATE TABLE subscriptions (queue TEXT, name TEXT, active INTEGER, expires REAL)')
        conn.execute('CREATE TABLE audit (principal TEXT, timestamp REAL)')
        if sub_exp is not None:
            conn.execute('INSERT INTO subscriptions VALUES (?,?,?,?)', ('dot', 'task.available', 1, sub_exp))
        if queued_at is not None:
            conn.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)',
                         ('dot', 'queued', queued_at, NOW + 7200, 0, 3, None, 'k1', queued_at))
        if dot_act is not None:
            conn.execute('INSERT INTO audit VALUES (?,?)', ('dot', dot_act))
        conn.commit()
        conn.close()

    def _node(self, results):
        def run(endpoint, *arguments):
            if arguments[0] == "probe":
                return {"ok": True, "chatgpt": True, "signedIn": True}
            self.calls.append(arguments)
            return results[arguments[0]]
        return mock.patch.object(dr, "run_node", side_effect=run)

    def test_stalled_queue_wakes_only_preserves_extras_and_respects_grace_cooldown_and_max_tries(self):
        self._seed_db(queued_at=NOW - 400)
        dr.save_state(self._base_state(at=NOW - 60, transfer_repo="owner/repo"))
        # Within RECONNECT_WAKE_GRACE_SECONDS -> blocked
        with self._node({"wake": {"ok": True}}):
            res = dr.reconnect_detailed(NOW, manual=False)
        self.assertEqual(res["reason"], "auto_wake_backoff")
        self.assertEqual(self.calls, [])

        # Past grace period -> wake only (no register/remove), preserve transfer_repo
        dr.save_state(self._base_state(transfer_repo="owner/repo"))
        with self._node({"wake": {"ok": True}}):
            res = dr.reconnect_detailed(NOW, manual=False)
        self.assertEqual(res["status"], "woken")
        self.assertEqual(res["wake_reason"], "queue_stalled")
        self.assertEqual([c[0] for c in self.calls], ["wake"])
        saved = dr.load_state()
        self.assertEqual(saved["transfer_repo"], "owner/repo")
        self.assertEqual(saved["auto_wake_tries"], 1)
        self.assertEqual(saved["auto_wake_reason"], "queue_stalled")

        # Cooldown after unrecovered first try
        self.assertFalse(dr.auto_wake_due(saved, "queue_stalled", {"last_dot_activity": 0.0}, NOW + dr.AUTO_WAKE_COOLDOWN_SECONDS - 1))
        self.assertTrue(dr.auto_wake_due(saved, "queue_stalled", {"last_dot_activity": 0.0}, NOW + dr.AUTO_WAKE_COOLDOWN_SECONDS))
        # Recovered activity uses shorter AUTO_WAKE_MIN_GAP_SECONDS
        self.assertFalse(dr.auto_wake_due(saved, "queue_stalled", {"last_dot_activity": NOW + 1}, NOW + dr.AUTO_WAKE_MIN_GAP_SECONDS - 1))
        self.assertTrue(dr.auto_wake_due(saved, "queue_stalled", {"last_dot_activity": NOW + 1}, NOW + dr.AUTO_WAKE_MIN_GAP_SECONDS))
        # After MAX_TRIES unrecovered -> SLOW_RETRY_SECONDS
        exhausted = {**saved, "auto_wake_tries": dr.AUTO_WAKE_MAX_TRIES}
        self.assertFalse(dr.auto_wake_due(exhausted, "queue_stalled", {"last_dot_activity": 0.0}, NOW + dr.RETRY_SECONDS))
        self.assertTrue(dr.auto_wake_due(exhausted, "queue_stalled", {"last_dot_activity": 0.0}, NOW + dr.SLOW_RETRY_SECONDS))

        # Recovery clears auto_wake_tries and error
        self._seed_db(queued_at=None, sub_exp=NOW + 7200)
        res = dr.reconnect_detailed(NOW + 10, manual=False)
        self.assertEqual(res["status"], "up_to_date")
        self.assertEqual(dr.load_state()["auto_wake_tries"], 0)
        self.assertIsNone(dr.load_state()["auto_wake_error"])

    def test_cleanup_backoff_does_not_block_urgent_stalled_auto_wake(self):
        self._seed_db(queued_at=NOW - 400)
        dr.save_state(self._base_state(old_names=[dr.BASE_NAME + " stale"], failed_at=NOW, tries=1))
        with self._node({"wake": {"ok": True}}):
            res = dr.reconnect_detailed(NOW, manual=False)
        self.assertEqual(res["status"], "woken")
        self.assertEqual([c[0] for c in self.calls], ["wake"])

    def test_manual_wake_bypasses_backoff_and_healthy_or_missing_db_stays_up_to_date(self):
        dr.save_state(self._base_state(auto_wake_at=NOW - 10, auto_wake_tries=2))
        # Missing DB -> up_to_date
        self.assertEqual(dr.reconnect_detailed(NOW, manual=True)["status"], "up_to_date")
        # Stalled DB -> manual bypasses backoff
        self._seed_db(queued_at=NOW - 400)
        with self._node({"wake": {"ok": True}}):
            res = dr.reconnect_detailed(NOW, manual=True)
        self.assertEqual(res["status"], "woken")
        self.assertEqual([c[0] for c in self.calls], ["wake"])

    def test_auto_wake_paused_sets_dot_paused_uses_short_retry_and_clears_on_activity(self):
        self._seed_db(queued_at=NOW - 400)
        dr.save_state(self._base_state())
        with self._node({"wake": {"ok": False, "step": "paused", "error": "paused"}}):
            res = dr.reconnect_detailed(NOW, manual=False)
        self.assertEqual(res["status"], "failed")
        saved = dr.load_state()
        self.assertEqual(saved["auto_wake_error"], "paused: paused")
        (self.root / ".dot2api").mkdir(exist_ok=True)
        (self.root / ".dot2api/connect.json").write_text(json.dumps({"public_base_url": BASE, "mcp_url": MCP}))
        self.assertEqual(dr.dot_health.plugin_fault(self.root, self.state_path.parent), dr.dot_health.DOT_PAUSED)
        # Paused retries on RETRY_SECONDS even at MAX_TRIES
        exhausted = {**saved, "auto_wake_tries": dr.AUTO_WAKE_MAX_TRIES}
        self.assertFalse(dr.auto_wake_due(exhausted, "queue_stalled", {"last_dot_activity": 0.0}, NOW + dr.RETRY_SECONDS - 1))
        self.assertTrue(dr.auto_wake_due(exhausted, "queue_stalled", {"last_dot_activity": 0.0}, NOW + dr.RETRY_SECONDS))
        # Activity newer than auto_wake_at clears stale paused state
        self._seed_db(queued_at=None, sub_exp=NOW + 7200, dot_act=NOW + 50)
        res = dr.reconnect_detailed(NOW + 60, manual=False)
        self.assertEqual(res["status"], "up_to_date")
        self.assertIsNone(dr.load_state()["auto_wake_error"])
        self.assertEqual(dr.load_state()["auto_wake_tries"], 0)

    def test_save_state_failure_blocks_duplicate_wake_and_never_reports_woken(self):
        # Pre-send save failure: no wake sent, never reports woken, repeat 1s later also sends nothing.
        self._seed_db(queued_at=NOW - 400)
        dr.save_state(self._base_state(auto_wake_error="paused: paused"))
        with mock.patch.object(dr, "save_state", side_effect=OSError("disk full")), \
                self._node({"wake": {"ok": True}}):
            first = dr.reconnect_detailed(NOW, manual=False)
            second = dr.reconnect_detailed(NOW + 1, manual=False)
        self.assertEqual(first["status"], "failed")
        self.assertEqual(second["status"], "failed")
        self.assertEqual(self.calls, [])
        # Existing paused error was not silently wiped.
        self.assertEqual(dr.load_state()["auto_wake_error"], "paused: paused")

        # Post-send save failure: does not report woken, and pre-send timestamp enforces cooldown 1s later.
        real_save = dr.save_state
        save_calls = [0]

        def fail_second_save(state):
            save_calls[0] += 1
            if save_calls[0] == 2:
                raise OSError("disk full")
            return real_save(state)

        with mock.patch.object(dr, "save_state", side_effect=fail_second_save), \
                self._node({"wake": {"ok": True}}):
            sent = dr.reconnect_detailed(NOW, manual=False)
            again = dr.reconnect_detailed(NOW + 1, manual=False)
        self.assertEqual(sent["status"], "failed")
        self.assertEqual(again["status"], "blocked")
        self.assertEqual(again["reason"], "auto_wake_backoff")
        self.assertEqual([c[0] for c in self.calls], ["wake"])
        self.assertEqual(dr.load_state()["auto_wake_at"], NOW)
        self.assertEqual(dr.load_state()["auto_wake_error"], "paused: paused")


class CrossProcessDotTests(unittest.TestCase):
    """Real two-subprocess tests for tray (app.pyw) <-> panel (router_window.py) coordination."""

    def _run_py(self, code: str, env: dict[str, str], timeout: float = 20.0) -> dict:
        import subprocess
        import sys
        done = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", code],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )
        self.assertEqual(done.returncode, 0, f"subprocess failed:\nSTDOUT:\n{done.stdout}\nSTDERR:\n{done.stderr}")
        lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
        self.assertTrue(lines, f"no JSON output:\n{done.stdout}\n{done.stderr}")
        return json.loads(lines[-1])

    def _base_env(self, root: Path) -> dict[str, str]:
        env = dict(os.environ)
        env["AGENTCOMPASS_DOT_BROWSER_PROFILE"] = str(root / "dot-browser" / "chrome-profile")
        tray_dir = str(Path(__file__).resolve().parent)
        scripts_dir = str(Path(__file__).resolve().parents[1] / "skills" / "agent-compass" / "scripts")
        repo_dir = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = os.pathsep.join([tray_dir, scripts_dir, repo_dir, env.get("PYTHONPATH", "")])
        return env

    def test_two_processes_login_takeover_protects_visible_window_and_clears_cooldown_on_close(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = self._base_env(root)
            port_file = root / "fake-cdp.json"
            port_file.write_text(json.dumps({"running": False, "launches": [], "closes": 0}), encoding="utf-8")
            state_file = root / "dot-plugin.json"
            state_file.write_text(json.dumps({"url": "https://old", "name": "old"}), encoding="utf-8")
            fake_chrome = root / "chrome.exe"
            fake_chrome.write_text("", encoding="utf-8")

            # Helper snippet shared by both Tray and Panel subprocesses: simulates a shared CDP port on disk.
            preamble = f"""
import json, os, time
from pathlib import Path
from unittest import mock
import dot_browser, dot_reconnect as dr

PORT = 17961
PORT_FILE = Path({str(port_file)!r})
STATE_FILE = Path({str(state_file)!r})
FAKE_CHROME = Path({str(fake_chrome)!r})

def read_port():
    return json.loads(PORT_FILE.read_text(encoding="utf-8"))

def write_port(doc):
    PORT_FILE.write_text(json.dumps(doc), encoding="utf-8")

def fake_running(cdp=None):
    return bool(read_port()["running"])

def fake_browser_id(cdp):
    doc = read_port()
    return f"run-{{len(doc['launches'])}}" if doc["running"] else ""

def fake_popen(argv, **kwargs):
    doc = read_port()
    doc["running"] = True
    doc["launches"].append("background" if "--window-position=-32000,-32000" in argv else "login")
    write_port(doc)
    proc = mock.Mock(pid=os.getpid() + 10000)
    proc.poll.return_value = None
    return proc

def fake_cdp_close(cdp):
    doc = read_port()
    doc["running"] = False
    doc["closes"] += 1
    write_port(doc)
    return True
"""
            # Step 1: Tray process enters probe_cooldown (not_signed_in), then starts background Chrome and waits
            # while Panel process clicks "登录 ChatGPT" mid-flight.
            tray_ready = root / "tray-ready.flag"
            panel_done = root / "panel-done.flag"
            tray_code = preamble + f"""
READY = Path({str(tray_ready)!r})
PANEL_DONE = Path({str(panel_done)!r})
with mock.patch.object(dot_browser, "port", return_value=PORT), \\
     mock.patch.object(dot_browser, "chrome_executable", return_value=FAKE_CHROME), \\
     mock.patch.object(dot_browser, "running", side_effect=fake_running), \\
     mock.patch.object(dot_browser, "_browser_id", side_effect=fake_browser_id), \\
     mock.patch.object(dot_browser, "_open_tab", return_value=True), \\
     mock.patch.object(dot_browser, "_has_chatgpt_tab", return_value=True), \\
     mock.patch.object(dot_browser.subprocess, "Popen", side_effect=fake_popen), \\
     mock.patch.object(dot_browser, "_cdp_close_via_node", side_effect=fake_cdp_close), \\
     mock.patch.object(dr, "STATE", STATE_FILE), \\
     mock.patch.object(dr, "published", return_value=({BASE!r}, {MCP!r})), \\
     mock.patch.object(dr.services, "dot_ready", return_value=True), \\
     mock.patch.object(dr.services, "tunnel_pids", return_value=[1]), \\
     mock.patch.object(dr.services, "http_ok", return_value=True), \\
     mock.patch.object(dot_browser, "profile_initialized", return_value=True):
    # First, Tray hits not_signed_in -> enters probe_cooldown
    with mock.patch.object(dr, "run_node", return_value={{"ok": True, "chatgpt": True, "signedIn": False}}):
        first = dr.reconnect_detailed({NOW!r}, manual=False)
    # Verify cooldown is active before login
    in_cooldown = dr.reconnect_detailed({NOW + 30!r}, manual=False)

    # Now simulate Tray starting background Chrome (e.g. after cooldown expired) and Panel taking over mid-flight
    cdp, bg_owner = dot_browser.ensure_running(background=True, cdp_port=PORT)
    READY.write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 15
    while not PANEL_DONE.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    # Tray's finally block tries to close with its stale bg_owner -> MUST refuse and keep visible login window open!
    stale_close = dot_browser.close(cdp, owner=bg_owner)
    still_open_after_stale_close = dot_browser.login_window_open(PORT)
    # While login window is open, Tray tick MUST return blocked(login_window_open) without probing or registering
    probe_calls = []
    with mock.patch.object(dr, "run_node", side_effect=lambda *a: probe_calls.append(a) or {{"ok": True, "signedIn": True}}):
        during_login = dr.reconnect_detailed({NOW + 60!r}, manual=False)

    # Simulate user closing the Chrome login window directly (X button, no Python close())
    doc = read_port()
    doc["running"] = False
    write_port(doc)
    # Re-seed cooldown from before login_window closed to prove closing the window itself clears cooldown
    dr._set_probe_cooldown("not_signed_in", {NOW + 60!r})
    # Wait: _set_probe_cooldown captured login_token BEFORE login_window_open() noticed the closed window!
    # Next Tray tick detects closed login window -> bumps login_activity -> clears cooldown -> reconnects!
    with mock.patch.object(dr, "run_node", side_effect=lambda ep, *a: {{"ok": True, "chatgpt": True, "signedIn": True}}):
        after_close = dr.reconnect_detailed({NOW + 120!r}, manual=False)
    print(json.dumps({{
        "first": first["reason"],
        "in_cooldown": in_cooldown["reason"],
        "stale_close": stale_close,
        "still_open_after_stale_close": still_open_after_stale_close,
        "during_login": during_login["reason"],
        "probe_calls_during_login": len(probe_calls),
        "after_close": after_close["status"],
    }}))
"""
            panel_code = preamble + f"""
with mock.patch.object(dot_browser, "port", return_value=PORT), \\
     mock.patch.object(dot_browser, "chrome_executable", return_value=FAKE_CHROME), \\
     mock.patch.object(dot_browser, "running", side_effect=fake_running), \\
     mock.patch.object(dot_browser, "_browser_id", side_effect=fake_browser_id), \\
     mock.patch.object(dot_browser, "_open_tab", return_value=True), \\
     mock.patch.object(dot_browser, "_has_chatgpt_tab", return_value=True), \\
     mock.patch.object(dot_browser.subprocess, "Popen", side_effect=fake_popen), \\
     mock.patch.object(dot_browser, "_cdp_close_via_node", side_effect=fake_cdp_close):
    msg = dot_browser.open_login(cdp_port=PORT)
    print(json.dumps({{"msg": msg, "port_state": read_port()}}))
"""
            tray_proc = subprocess.Popen(
                [sys.executable, "-X", "utf8", "-c", tray_code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                deadline = time.monotonic() + 15
                while not tray_ready.exists() and time.monotonic() < deadline:
                    if tray_proc.poll() is not None:
                        self.fail(f"tray exited early: {tray_proc.stderr.read()}")
                    time.sleep(0.05)
                self.assertTrue(tray_ready.exists(), "tray did not reach ready barrier")
                panel_out = self._run_py(panel_code, env)
                panel_done.write_text("1", encoding="utf-8")
                stdout, stderr = tray_proc.communicate(timeout=20)
            finally:
                if tray_proc.poll() is None:
                    tray_proc.kill()
                    tray_proc.wait(timeout=5)
            self.assertEqual(tray_proc.returncode, 0, f"tray failed:\n{stdout}\n{stderr}")
            tray_out = json.loads([line for line in stdout.splitlines() if line.startswith("{")][-1])

            # Panel must have closed Tray's background Chrome and launched a visible login Chrome
            self.assertEqual(panel_out["port_state"]["launches"][-2:], ["background", "login"])
            self.assertGreaterEqual(panel_out["port_state"]["closes"], 1)
            # Tray assertions across all scenarios
            self.assertEqual(tray_out["first"], "not_signed_in")
            self.assertEqual(tray_out["in_cooldown"], "probe_cooldown")
            self.assertFalse(tray_out["stale_close"])
            self.assertTrue(tray_out["still_open_after_stale_close"])
            self.assertEqual(tray_out["during_login"], "login_window_open")
            self.assertEqual(tray_out["probe_calls_during_login"], 0)
            self.assertEqual(tray_out["after_close"], "updated")

    def test_two_processes_reconnect_mutex_blocks_concurrent_manual_and_recovers_after_crash(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = self._base_env(root)
            state_file = root / "dot-plugin.json"
            locked_flag = root / "locked.flag"

            holder_code = f"""
import time
from pathlib import Path
from unittest import mock
import dot_reconnect as dr
dr.STATE = Path({str(state_file)!r})
assert dr.RECONNECTING.acquire(blocking=False)
Path({str(locked_flag)!r}).write_text("1", encoding="utf-8")
time.sleep(30)
"""
            contender_code = f"""
import json
from pathlib import Path
import dot_reconnect as dr
dr.STATE = Path({str(state_file)!r})
res = dr.reconnect_detailed({NOW!r}, manual=True)
print(json.dumps(res))
"""
            recover_code = f"""
import json
from pathlib import Path
import dot_reconnect as dr
dr.STATE = Path({str(state_file)!r})
acquired = dr.RECONNECTING.acquire(blocking=False)
if acquired:
    dr.RECONNECTING.release()
print(json.dumps({{"acquired": acquired}}))
"""
            holder = subprocess.Popen(
                [sys.executable, "-X", "utf8", "-c", holder_code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                deadline = time.monotonic() + 10
                while not locked_flag.exists() and time.monotonic() < deadline:
                    if holder.poll() is not None:
                        self.fail(f"holder exited early: {holder.stderr.read()}")
                    time.sleep(0.05)
                self.assertTrue(locked_flag.exists())
                # Process B (Panel) attempts manual reconnect while Process A (Tray) holds RECONNECTING
                contender = self._run_py(contender_code, env)
                self.assertEqual(contender["status"], "blocked")
                self.assertEqual(contender["reason"], "already_reconnecting")
            finally:
                # Crash Process A abruptly (no release!)
                holder.kill()
                holder.wait(timeout=5)
            # Process C must immediately acquire RECONNECTING after Process A crashed
            recovered = self._run_py(recover_code, env)
            self.assertTrue(recovered["acquired"])


if __name__ == "__main__":
    unittest.main()
