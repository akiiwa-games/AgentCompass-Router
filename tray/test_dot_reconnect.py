import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dot_reconnect as dr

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
        # Written by a released version: the same address may carry a renewed token. One reconnect settles it.
        self.assertTrue(dr.due({"url": BASE}, BASE, NOW, MCP))

    def test_a_dot_paused_in_chatgpt_is_looked_at_again_on_the_short_wait_not_the_slow_one(self):
        paused = {"url": BASE, "mcp_fp": dr.dot_health.mcp_fingerprint(MCP), "wake_pending": True, "failed_at": NOW,
                  "tries": dr.MAX_TRIES, "last_error": "paused: paused"}
        self.assertTrue(dr.due(paused, BASE, NOW + dr.RETRY_SECONDS, MCP))

    def test_a_failure_on_an_older_address_does_not_hold_back_the_new_one(self):
        state = {"url": "https://old", "failed_url": "https://older", "failed_at": NOW, "tries": dr.MAX_TRIES}
        self.assertTrue(dr.due(state, BASE, NOW, MCP))


class TurnTests(unittest.TestCase):
    def log(self, directory, *events):
        path = Path(directory) / "launcher.jsonl"
        path.write_text("".join(json.dumps({"event": event}) + "\n" for event in events), encoding="utf-8")
        return path

    def test_a_turn_without_an_end_is_active(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(dr.turn_active(self.log(directory, "browser.turn_started", "browser.turn_ended", "browser.turn_started")))
            self.assertFalse(dr.turn_active(self.log(directory, "browser.turn_started", "browser.turn_ended")))
            self.assertFalse(dr.turn_active(self.log(directory, "other")))
            self.assertFalse(dr.turn_active(Path(directory) / "missing.jsonl"))


class ReconnectTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_path = Path(directory.name) / "dot-plugin.json"
        patches = [
            mock.patch.object(dr, "STATE", self.state_path),
            mock.patch.object(dr, "published", return_value=(BASE, MCP)),
            mock.patch.object(dr, "bridge_endpoint", return_value="http://127.0.0.1:1"),
            mock.patch.object(dr, "turn_active", return_value=False),
            mock.patch.object(dr.services, "dot_ready", return_value=True),
            mock.patch.object(dr.services, "tunnel_pids", return_value=[5]),
            mock.patch.object(dr.services, "chatgpt_ready", return_value=True),
            mock.patch.object(dr.services, "http_ok", return_value=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.calls = []

    def node(self, results):
        def run(endpoint, *arguments):
            self.calls.append(arguments)
            return results[arguments[0]]
        return mock.patch.object(dr, "run_node", side_effect=run)

    def test_empty_state_bootstraps_only_this_host_and_sends_one_wake(self):
        with self.node({"register": {"ok": True}, "wake": {"ok": True}}):
            self.assertIn("已自动更新", dr.reconnect(NOW))
        self.assertEqual([c[0] for c in self.calls], ["register", "wake"])
        self.assertEqual(dr.load_state()["host"], dr.HOST)

    def test_a_scratch_folder_that_cannot_be_removed_does_not_abort_the_reconnect(self):
        import os
        real_rmdir = os.rmdir
        refused = []

        def rmdir(path, *args, **kwargs):
            if Path(path).name.startswith("agentcompass-dot-") or Path(path).parent == Path(tempfile.gettempdir()):
                refused.append(path)
                raise OSError(145, "The directory is not empty", str(path))
            return real_rmdir(path, *args, **kwargs)

        try:
            with self.node({"register": {"ok": True}, "wake": {"ok": True}}), mock.patch("os.rmdir", side_effect=rmdir):
                self.assertIn("已自动更新", dr.reconnect(NOW))
        finally:
            for folder in refused:
                real_rmdir(folder)
        self.assertEqual(len(refused), 2)
        self.assertFalse(dr.load_state()["wake_pending"])

    def test_nothing_runs_while_a_prerequisite_is_missing(self):
        dr.save_state({"url": "https://old", "name": "old"})
        for target, value in (("turn_active", True), ("bridge_endpoint", None)):
            with mock.patch.object(dr, target, return_value=value), self.node({}):
                self.assertIsNone(dr.reconnect(NOW))
        for target, value in (("dot_ready", False), ("tunnel_pids", []), ("chatgpt_ready", False), ("http_ok", False)):
            with mock.patch.object(dr.services, target, return_value=value), self.node({}):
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
        self.assertEqual(len(state["old_names"]), 1)   # the plugin the failed attempt may have created is removed later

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

    def test_dead_plugins_stay_on_the_list_when_removing_them_fails(self):
        old = dr.BASE_NAME + " old"
        dr.save_state({"url": "https://old", "name": old})
        with self.node({"register": {"ok": True}, "wake": {"ok": True}, "remove": {"ok": False, "step": "x", "error": "y"}}):
            dr.reconnect(NOW)
        self.assertEqual(dr.load_state()["old_names"], [old])

    def test_wake_preserves_other_hosts_and_does_not_cancel_their_subscriptions(self):
        message = dr.wake_message(dr.BASE_NAME + " new")
        self.assertIn(dr.HOST, message)
        self.assertIn("保留所有其他主机的插件、队列订阅和任务", message)
        self.assertIn("只替换本主机", message)

    def test_reconnect_preserves_non_reconnect_fields_such_as_transfer_repo(self):
        # Rule (dot_reconnect._save_reconnect_state): updating tunnel/plugin state must never wipe unrelated keys
        # persisted in dot-plugin.json (such as a legacy transfer_repo setting).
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
        # Rule (dot_reconnect._read_state_strict, _save_reconnect_state): UTF-8 BOM JSON is read without losing
        # unknown keys; a corrupt state file is never overwritten; a concurrent update to a non-reconnect key during
        # register failure is not clobbered by the stale pre-call snapshot.
        self.state_path.write_bytes(
            b"\xef\xbb\xbf" + json.dumps({"url": "https://old", "name": "old", "transfer_repo": "owner/bom-repo"}).encode("utf-8")
        )
        self.assertEqual(dr.load_state()["transfer_repo"], "owner/bom-repo")

        def update_extra_during_register(endpoint, *arguments):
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
        # Rule (dot_reconnect.reconnect): if saving reconnect state fails (e.g. corrupt file guard), reconnect must not
        # remove old plugins or report success.
        old_name = f"{dr.BASE_NAME} 000000"
        dr.save_state({"url": "https://old", "mcp_fp": "old", "name": old_name})
        calls = []

        def corrupt_on_wake(endpoint, *arguments):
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
