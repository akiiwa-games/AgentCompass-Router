import contextlib
import io
import json
import unittest
from unittest import mock

import run_dot_task as runner


class ParseTests(unittest.TestCase):
    def test_sse_collects_one_content_delta_and_ignores_keepalive(self):
        chunk = {
            "id": "task_1",
            "choices": [{"delta": {"content": "researched"}, "finish_reason": None}],
        }
        payload = f": keepalive\n\ndata: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
        reply, task_id, error = runner.parse_sse(payload)
        self.assertEqual(reply, "researched")
        self.assertEqual(task_id, "task_1")
        self.assertIsNone(error)

    def test_sse_error_keeps_task_id(self):
        payload = b'data: {"error": {"message": "later", "task_id": "task_9"}}\n\n'
        reply, task_id, error = runner.parse_sse(payload)
        self.assertEqual(reply, "")
        self.assertEqual(task_id, "task_9")
        self.assertEqual(error, "later")

    def test_reply_text_prefers_content(self):
        self.assertEqual(runner.reply_text({"content": "done", "text": "other"}), "done")
        self.assertEqual(runner.reply_text("plain"), "plain")

    def test_describe_shows_attempts_and_ages_and_survives_missing_fields(self):
        task = {"status": "running", "attempts": 2, "max_attempts": 3, "created_at": "1970-01-01T00:16:40Z", "updated_at": "1970-01-01T00:18:20Z"}
        self.assertEqual(runner.describe(task, now=1500.0), "status=running attempts=2/3 age=500s idle=400s")
        self.assertEqual(runner.describe({"status": "failed"}, now=5.0), "status=failed attempts=None/None")


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.saved = runner.task_view
        self.addCleanup(lambda: setattr(runner, "task_view", self.saved))

    def run_wait(self, task, deadline=10**12):
        runner.task_view = lambda config, task_id: task
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, message = runner.wait_task({}, "task_x", deadline)
        return code, message, err.getvalue()

    def test_a_failed_task_reports_its_id_attempts_and_message_and_exits_1(self):
        code, message, err = self.run_wait({"status": "failed", "error": "lease lost", "attempts": 2, "max_attempts": 3})
        self.assertEqual((code, message), (1, "lease lost"))
        self.assertIn("task_id=task_x", err)
        self.assertIn("FAILED status=failed attempts=2/3", err)

    def test_a_task_still_open_at_the_deadline_exits_3_with_its_id(self):
        code, _, err = self.run_wait({"status": "running", "attempts": 1, "max_attempts": 3}, deadline=0)
        self.assertEqual(code, 3)
        self.assertIn("task_id=task_x", err)
        self.assertIn("OPEN status=running", err)

    def test_a_rate_limited_read_is_an_open_task_not_a_failed_one(self):
        # Rule (run_dot_task.ReadLimited): HTTP 429 on reading a task says nothing about the task; the read is retried
        # within the wait and, past it, the task is reported open (exit 3), never failed.
        reads = iter([runner.ReadLimited(runner.READ_LIMITED), {"status": "completed", "result": {"content": "done"}}])

        def view(config, task_id):
            item = next(reads)
            if isinstance(item, Exception):
                raise item
            return item
        runner.task_view = view
        with mock.patch.object(runner.time, "sleep"):
            self.assertEqual(runner.wait_task({}, "task_x", 10**12), (0, "done"))

        def limited(config, task_id):
            raise runner.ReadLimited(runner.READ_LIMITED)
        runner.task_view = limited
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.wait_task({}, "task_x", 0)[0], 3)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.status_command({}, "task_x"), 3)

    def test_status_command_exit_codes_follow_the_runner_convention(self):
        for state, expected in (("completed", 0), ("running", 3), ("failed", 1)):
            runner.task_view = lambda config, task_id, state=state: {"status": state, "error": "boom"}
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runner.status_command({}, "task_x"), expected)

    def test_a_failed_or_collected_transfer_task_removes_its_branch_and_an_open_one_does_not(self):
        # Rule (status_command, _transfer_collected): the transfer repository branch roll pushed for a task is removed
        # when the task is seen failed or its result is collected; a task still open keeps it.
        import tempfile
        from pathlib import Path

        runner._registry()
        import transfer_repo

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"root": tmp, "apply": False, "files": {}, "transfer": {
                "repo": "owner/dot-transfer", "branch": "agentcompass/j"}}), encoding="utf-8")
            for state, removed in (("running", 0), ("failed", 1), ("completed", 1)):
                runner.task_view = lambda config, task_id, state=state: {"status": state, "result": {"content": "ok"}}
                quiet = contextlib.ExitStack()
                quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
                quiet.enter_context(contextlib.redirect_stderr(io.StringIO()))
                with quiet, mock.patch.object(transfer_repo, "collected") as collected:
                    runner.status_command({}, "task_x", apply_manifest=manifest)
                self.assertEqual(collected.call_count, removed, state)

    def test_a_transfer_reply_that_does_not_report_its_tree_is_not_taken(self):
        # Rule (apply_workspace_reply): the result of a transfer is taken only from a reply that reports the git tree
        # the manifest names; without it nothing is written and the collection fails.
        import hashlib
        import tempfile
        from pathlib import Path

        tree = "e" * 40
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "new.py"
            block = (f"=== FILE: new.py sha256={hashlib.sha256(b'x = 1\n').hexdigest()} ===\nx = 1\n"
                     "=== END FILE ===\n")
            for apply, reply, expected in ((True, "done\n" + block, 1), (False, "done\n", 1),
                                           (False, f"{tree}\ndone\n", 0)):
                manifest = Path(tmp) / "manifest.json"
                manifest.write_text(json.dumps({"root": tmp, "apply": apply, "files": {}, "mode": "transfer",
                                                "commit": "f" * 40, "transfer": {"form": "archive", "tree": tree}}),
                                    encoding="utf-8")
                output = Path(tmp) / "report.md"
                output.write_bytes(b"previous")
                with contextlib.redirect_stderr(io.StringIO()), \
                        mock.patch.object(runner, "_atomic_write_output", wraps=runner._atomic_write_output) as write:
                    rc = runner.handle_completed_reply(reply, output=output, apply_manifest=manifest)
                self.assertEqual(rc, expected, (apply, reply))
                self.assertEqual(write.call_count, 0 if expected else 1)
                self.assertEqual(output.read_text(encoding="utf-8"), "previous" if expected else reply)
                self.assertEqual((Path(tmp) / "reply.md").read_text(encoding="utf-8"), reply)
            self.assertFalse(target.exists())

    def test_invalid_transfer_tree_is_a_delivery_failure_not_a_substring_or_type_error(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(runner, "_transfer_collected"):
            manifest = Path(tmp) / "manifest.json"
            for tree in ("a", "z" * 40, 123):
                with self.subTest(tree=tree), mock.patch.object(runner, "_atomic_write_output") as write, \
                        mock.patch.object(runner, "_record_failed_dispatch") as failed:
                    manifest.write_text(json.dumps({"root": tmp, "apply": False, "files": {},
                                                    "transfer": {"form": "archive", "tree": tree}}), encoding="utf-8")
                    runner.task_view = lambda *_: {"status": "completed", "result": "a report " + "z" * 40}
                    notices = []
                    rc = runner.status_command({}, "task_x", apply_manifest=manifest, output=Path(tmp) / "report.md",
                                               notify_parent="parent", send=lambda p: notices.append(p["text"]) or {"sent": True})
                    self.assertEqual(rc, runner.EXIT_FAILED)
                    write.assert_not_called()
                    failed.assert_called_once_with("task_x", "dot_apply_failed")
                    self.assertIn("status=apply_failed", notices[0].splitlines()[0])

    def test_readonly_blocked_needs_input_reports_blocked_status_without_writing_output_or_relaxing_tree_gate(self):
        # Rule (apply_workspace_reply, _accept_reply, _settle_completed_delivery): a read-only (`apply: False`)
        # remote reply whose first non-empty line explicitly declares `BLOCKED / needs_input` is settled as
        # `blocked_needs_input` (never `apply_failed` / `dot_apply_failed`) with the blocked reason in the parent
        # notice, without writing `--output` and while cleaning up the transfer branch. Prose-only mentions,
        # mismatched `TRANSFER TREE`, and invalid manifest trees remain strict `apply_failed`.
        import tempfile
        from pathlib import Path

        tree = "e" * 40
        blocked_reply = "**BLOCKED / needs_input**\n\nMissing baseline diff and out-of-repo skill file.\n"
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            output = Path(tmp) / "report.md"
            result_file = Path(tmp) / "watch-result.json"
            manifest.write_text(json.dumps({
                "root": tmp, "apply": False, "files": {}, "mode": "transfer", "commit": "f" * 40,
                "transfer": {"form": "archive", "tree": tree, "repo": "owner/dot-transfer", "branch": "agentcompass/j"},
            }), encoding="utf-8", newline="\n")
            output.write_bytes(b"previous")
            runner.task_view = lambda *_: {"status": "completed", "result": {"content": blocked_reply}}
            notices = []
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.object(runner, "_atomic_write_output") as write, \
                    mock.patch.object(runner, "_record_failed_dispatch") as failed, \
                    mock.patch.object(runner, "_transfer_collected") as cleaned:
                rc = runner.status_command(
                    {}, "task_blocked", apply_manifest=manifest, output=output,
                    notify_parent="parent", notify_title="Read-only audit", notify_result=result_file,
                    send=lambda p: notices.append(p["text"]) or {"sent": True},
                )
            self.assertEqual(rc, runner.EXIT_FAILED)
            write.assert_not_called()
            self.assertEqual(output.read_bytes(), b"previous")
            self.assertEqual((Path(tmp) / "reply.md").read_text(encoding="utf-8"), blocked_reply)
            cleaned.assert_called_once_with(manifest, completed=True)
            failed.assert_called_once_with("task_blocked", "dot_blocked_needs_input")
            self.assertIn("status=blocked_needs_input", notices[0].splitlines()[0])
            self.assertIn("Missing baseline diff and out-of-repo skill file.", notices[0])
            saved_result = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_result["status"], "blocked_needs_input")
            self.assertEqual(saved_result["delivery_status"], "blocked_needs_input")
            self.assertIs(saved_result["recoverable"], False)
            self.assertIs(saved_result["writes"], False)

            # Hard security boundaries: all of these must remain strict `apply_failed` / `dot_apply_failed`.
            strict_cases = [
                ("prose_mention_only", False, "archive", tree, "Review summary:\nThis doc mentions BLOCKED / needs_input.\n"),
                ("import_wrong_tree", False, "import", tree, f"BLOCKED / needs_input\nTRANSFER TREE {'a' * 40}\n"),
                ("import_upper_wrong_tree", False, "import", tree, f"BLOCKED / needs_input\nTRANSFER TREE {'A' * 40}\n"),
                ("write_import_wrong_tree", True, "import", tree, f"BLOCKED / needs_input\nTRANSFER TREE {'a' * 40}\n"),
                ("write_import_upper_wrong_tree", True, "import", tree, f"BLOCKED / needs_input\nTRANSFER TREE {'A' * 40}\n"),
                ("archive_write_wrong_tree_line2", True, "archive", tree, f"BLOCKED / needs_input\ntree {'a' * 40}\n"),
                ("archive_write_expected_and_wrong_tree", True, "archive", tree, f"BLOCKED / needs_input\ntree {tree}\ntree {'a' * 40}\n"),
                ("archive_ro_upper_wrong_tree_line2", False, "archive", tree, f"BLOCKED / needs_input\ntree {'A' * 40}\n"),
                ("import_wrong_archive_tree_line2", False, "import", tree, f"BLOCKED / needs_input\ntree {'a' * 40}\n"),
                ("invalid_manifest_tree", False, "archive", "not-a-tree", blocked_reply),
            ]
            for label, apply_flag, form, m_tree, reply_body in strict_cases:
                with self.subTest(case=label):
                    manifest.write_text(json.dumps({
                        "root": tmp, "apply": apply_flag, "files": {}, "mode": "transfer", "commit": "f" * 40,
                        "transfer": {"form": form, "tree": m_tree},
                    }), encoding="utf-8", newline="\n")
                    runner.task_view = lambda *_, body=reply_body: {"status": "completed", "result": {"content": body}}
                    strict_notices = []
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                            mock.patch.object(runner, "_atomic_write_output") as write, \
                            mock.patch.object(runner, "_record_failed_dispatch") as failed, \
                            mock.patch.object(runner, "_transfer_collected"):
                        rc = runner.status_command(
                            {}, f"task_{label}", apply_manifest=manifest, output=output,
                            notify_parent="parent", send=lambda p: strict_notices.append(p["text"]) or {"sent": True},
                        )
                    self.assertEqual(rc, runner.EXIT_FAILED)
                    write.assert_not_called()
                    failed.assert_called_once_with(f"task_{label}", "dot_apply_failed")
                    self.assertIn("status=apply_failed", strict_notices[0].splitlines()[0])
                    self.assertNotIn("continuation_argv", strict_notices[0])

    def test_write_refusal_with_patch_metadata_never_collects_and_preserves_reason(self):
        from pathlib import Path
        import tempfile

        tree = "e" * 40
        reply = (f"BLOCKED / needs_input：#587 已在独立快照完成改动和测试。需要授权。\n"
                 f"tree {tree}\nRESULT TREE {'a' * 40}\n"
                 f"FILE change.patch 9190 {'b' * 64} parts=1 gzip=yes\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            root.mkdir()
            target = root / "original.py"
            target.write_bytes(b"original")
            manifest = Path(tmp) / "manifest.json"
            result_file = Path(tmp) / "watch.json"
            manifest.write_text(json.dumps({
                "root": str(root), "apply": True, "files": {}, "commit": "f" * 40,
                "transfer": {"form": "archive", "tree": tree, "repo": "owner/dot-transfer",
                             "returns": {"branch": "dot-returns", "path": "returns/j"}},
            }), encoding="utf-8")
            notices = []
            holder = mock.Mock(hold_external_workspace=mock.Mock(return_value=None))
            with mock.patch.object(runner, "_registry", return_value=(holder, Path(tmp) / "db")) as registry, \
                    mock.patch.object(runner.return_change, "collect", side_effect=runner.return_change.NotFetched("not uploaded")) as collect, \
                    mock.patch.object(runner.unpack_files, "apply") as apply, \
                    mock.patch.object(runner, "_record_failed_dispatch") as failed, \
                    mock.patch.object(runner, "_transfer_collected"), \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = runner._settle_completed_delivery(
                    "task_blocked", reply, apply_manifest=manifest, notify_parent="parent",
                    notify_result=result_file, send=lambda p: notices.append(p["text"]) or {"sent": True})
                self.assertEqual(rc, runner.EXIT_FAILED)
                registry.assert_not_called()
                collect.assert_not_called()
                apply.assert_not_called()
                failed.assert_called_once_with("task_blocked", "dot_blocked_needs_input")
            self.assertEqual(list(root.iterdir()), [target])
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual((Path(tmp) / "reply.md").read_text(encoding="utf-8"), reply)
            saved = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["delivery_status"], "blocked_needs_input")
            self.assertIs(saved["writes"], True)
            self.assertIs(saved["recoverable"], False)
            self.assertIn("BLOCKED / needs_input：#587", notices[0])
            self.assertIn("--local-only", notices[0])
            self.assertNotIn("continuation_argv", notices[0])

    def test_write_collection_recoverable_only_for_transient_failures(self):
        from pathlib import Path
        import sqlite3
        import tempfile

        tree = "c" * 40
        reply = f"Completed.\nThe report mentions BLOCKED / needs_input.\ntree {tree}\n"
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            result_file = Path(tmp) / "watch.json"
            manifest.write_text(json.dumps({
                "root": tmp, "apply": True, "files": {},
                "transfer": {"tree": tree, "returns": {"branch": "dot-returns"}},
            }), encoding="utf-8")
            class Busy(Exception):
                holders = [{"state": "running", "dispatch_id": "writer"}]

            def _win_perm(msg: str, code: int) -> PermissionError:
                err = PermissionError(13, msg)
                err.winerror = code
                return err

            for exc, hold_error, expected in (
                    (None, None, False),
                    (runner.return_change.NotFetched("not yet fetched"), None, True),
                    (runner.return_change.Refused("invalid change"), None, False),
                    (runner.subprocess.TimeoutExpired(["git"], 120), None, True),
                    (runner.subprocess.SubprocessError("git failed"), None, False),
                    (OSError(runner.errno.EBUSY, "device busy"), None, True),
                    (_win_perm("access denied", 5), None, False),
                    (OSError(runner.errno.EACCES, "non-transient"), None, False),
                    (None, Busy(), True),
                    (None, sqlite3.OperationalError("database is locked"), True),
                    (None, sqlite3.OperationalError("database table is locked"), True),
                    (None, sqlite3.OperationalError("database table is locked: dispatches"), True),
                    (None, sqlite3.OperationalError("attempt to write a readonly database"), False),
                    (None, _win_perm("sharing violation", 32), True),
                    (None, _win_perm("lock violation", 33), True),
                    (None, _win_perm("access denied", 5), False),
                    (None, PermissionError("registry access denied"), False),
                    (None, ValueError("invalid registry"), False)):
                with self.subTest(exc=exc, hold_error=hold_error):
                    holder = mock.Mock()
                    holder.hold_external_workspace.side_effect = hold_error
                    holder.hold_external_workspace.return_value = None
                    notices = []
                    with mock.patch.object(runner, "_registry", return_value=(holder, Path(tmp) / "db")), \
                            mock.patch.object(runner.return_change, "collect", side_effect=exc,
                                              return_value=[("one.py", "same")]) as collect, \
                            mock.patch.object(runner, "_record_failed_dispatch"), \
                            mock.patch.object(runner, "_record_completed_dispatch"), \
                            mock.patch.object(runner, "_transfer_collected"), \
                            contextlib.redirect_stderr(io.StringIO()):
                        rc = runner._settle_completed_delivery(
                            "task_x", reply, apply_manifest=manifest, notify_parent="parent",
                            notify_result=result_file, send=lambda p: notices.append(p["text"]) or {"sent": True})
                    self.assertEqual(collect.call_count, 0 if hold_error else 1)
                    self.assertEqual(rc, runner.EXIT_FAILED if exc or hold_error else runner.EXIT_OK)
                    saved = json.loads(result_file.read_text(encoding="utf-8"))
                    self.assertEqual(saved["delivery_status"], "apply_failed" if exc or hold_error else "completed")
                    self.assertIs(saved["recoverable"], expected)
                    self.assertEqual("continuation_argv" in notices[0], expected)
                    self.assertIs(saved["writes"], True)

    def test_output_write_failed_after_successful_collection_is_not_recoverable(self):
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            result_file = Path(tmp) / "watch.json"
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"root": tmp, "apply": False, "files": {}}), encoding="utf-8")
            with mock.patch.object(runner, "_atomic_write_output", side_effect=ValueError("invalid output")), \
                    mock.patch.object(runner, "_record_failed_dispatch") as failed, \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = runner._settle_completed_delivery(
                    "task_x", "done", apply_manifest=manifest, output=Path(tmp) / "result.md", notify_parent="parent",
                    notify_result=result_file, send=lambda p: {"sent": True})
            self.assertEqual(rc, runner.EXIT_FAILED)
            failed.assert_called_once_with("task_x", "dot_output_write_failed")
            self.assertIs(json.loads(result_file.read_text(encoding="utf-8"))["recoverable"], False)

    def test_blocked_needs_input_is_a_standalone_declaration_not_a_heading_that_mentions_it(self):
        # Rule (is_blocked_needs_input_reply): only a first line that is `BLOCKED / needs_input` closed by end of line
        # or punctuation is a refusal, after any leading standalone tree line; a report whose heading merely starts
        # with it, carrying the right tree, is taken as completed.
        import tempfile
        from pathlib import Path

        tree = "c" * 40
        cases = [
            ("archive", f"# BLOCKED / needs_input classification review\n\nNo defects found.\ntree {tree}\n", "completed"),
            ("archive", f"Done.\ntree {tree}\n\ngit cat-file -p HEAD:\ntree {'a' * 40}\n", "completed"),
            ("import", f"TRANSFER TREE {tree}\n\ngit cat-file -p HEAD:\ntree {'a' * 40}\n", "completed"),
            ("import", f"## BLOCKED / needs_input 分类审查报告\n\nTRANSFER TREE {tree}\nFindings: none.\n", "completed"),
            ("archive", f"tree {tree}\n\nBLOCKED / needs_input\nNeed the design doc.\n", "blocked_needs_input"),
            ("import", f"TRANSFER TREE {tree}\n\nBLOCKED / needs_input: need the design doc.\n", "blocked_needs_input"),
            ("archive", "BLOCKED / needs_input (缺少设计文档)\n", "blocked_needs_input"),
            ("archive", "BLOCKED / needs_input（缺少设计文档）\n", "blocked_needs_input"),
            ("archive", "BLOCKED / needs_input，缺少设计文档\n", "blocked_needs_input"),
            ("archive", "BLOCKED / needs_input、缺少设计文档\n", "blocked_needs_input"),
        ]
        # A leading tree line naming another tree is not work on the pushed files: refused, never blocked.
        wrong = "d" * 40
        for form in ("archive", "import"):
            for lead in (f"TRANSFER TREE {wrong}", f"tree {wrong}"):
                cases.append((form, f"{lead}\n\nBLOCKED / needs_input\nNeed the design doc.\n", "apply_failed"))
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            for form, body, expected in cases:
                with self.subTest(form=form, body=body.splitlines()[0], expected=expected):
                    manifest.write_text(json.dumps({"root": tmp, "apply": False, "files": {}, "mode": "transfer",
                                                    "commit": "f" * 40, "transfer": {"form": form, "tree": tree}}),
                                        encoding="utf-8", newline="\n")
                    outcome = {}
                    with contextlib.redirect_stderr(io.StringIO()):
                        rc = runner.apply_workspace_reply(body, manifest, outcome=outcome)
                    if expected == "completed":
                        self.assertEqual(rc, runner.EXIT_OK)
                        self.assertNotEqual(outcome.get("delivery_status"), "blocked_needs_input")
                    elif expected == "apply_failed":
                        self.assertEqual(rc, runner.EXIT_FAILED)
                        self.assertEqual(outcome.get("delivery_status"), "apply_failed")
                    else:
                        self.assertEqual(rc, runner.EXIT_FAILED)
                        self.assertEqual(outcome.get("delivery_status"), "blocked_needs_input")

    def test_foreground_run_does_not_register_a_rejected_reply_as_completed(self):
        # A remote success with a refused manifest is a local delivery failure, just as for `status`.
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(runner, "wait_task", return_value=(0, "unverified")), \
                mock.patch.object(runner, "_record_completed_dispatch") as completed, \
                mock.patch.object(runner, "_record_failed_dispatch") as failed, \
                mock.patch.object(runner, "_atomic_write_output") as write:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"mode": "transfer", "root": tmp, "apply": False, "files": {}}),
                                encoding="utf-8")  # no record of the pushed tree
            self.assertEqual(runner.run_task({}, "", None, "task_x", 1, output=Path(tmp) / "report.md",
                                             apply_manifest=manifest), 1)
        write.assert_not_called()
        completed.assert_not_called()
        failed.assert_called_once_with("task_x", "dot_apply_failed")

    def test_a_returned_change_not_yet_read_stays_for_the_next_collection_and_ends_once_read(self):
        # Rule (apply_workspace_reply, _transfer_collected): work with a return branch is collected by return_change;
        # when the change cannot be read now nothing is written and what the runner wrote stays; once read, it ends.
        import tempfile
        from pathlib import Path

        runner._registry()
        import transfer_repo

        tree = "e" * 40
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"root": tmp, "apply": True, "files": {}, "commit": "f" * 40, "transfer": {
                "repo": "owner/dot-transfer", "branch": "agentcompass/j", "tree": tree, "entries": [],
                "returns": {"branch": "dot-returns", "path": "returns/j", "binary": True}}}), encoding="utf-8")
            holder = mock.Mock(hold_external_workspace=mock.Mock(return_value=None))
            unread = runner.return_change.NotFetched("gh could not read it")
            with mock.patch.object(runner, "_registry", return_value=(holder, Path(tmp) / "db")), \
                    mock.patch.object(runner.return_change, "collect", side_effect=unread), \
                    contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertEqual(runner.apply_workspace_reply(f"RESULT TREE {tree}\n", manifest), 1)
            self.assertIn("nothing was written", said.getvalue())
            for marked, kept in ((False, True), (True, False)):
                if marked:
                    (Path(tmp) / runner.return_change.READ_MARK).write_text("read\n", encoding="utf-8")
                with mock.patch.object(transfer_repo, "collected") as collected:
                    runner._transfer_collected(manifest, completed=True)
                self.assertEqual(collected.call_args.kwargs["keep_returns"], kept)

    def test_submit_and_apply_to_pack_files_and_apply_returned_blocks(self):
        import hashlib
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src = ws / "hello.py"
            src.write_text("print('old')\n", encoding="utf-8")

            prompt = runner.augment_prompt_with_files(
                "Update hello.py",
                files=[str(src)],
                base_dir=ws,
                expect_files=True,
            )
            self.assertIn("=== FILE: hello.py sha256=", prompt)
            self.assertIn("## File Return Format", prompt)

            new_body = "print('new')\n"
            sha = hashlib.sha256(new_body.encode("utf-8")).hexdigest()
            reply = f"Done.\n=== FILE: hello.py sha256={sha} ===\n{new_body}=== END FILE ===\n"

            saved_req = runner.request
            self.addCleanup(lambda: setattr(runner, "request", saved_req))
            runner.request = lambda cfg, method, path, body, timeout: (
                201,
                json.dumps({"task": {"id": "task_fast_1", "status": "queued"}}).encode("utf-8"),
            )
            runner.task_view = lambda cfg, tid: {"status": "completed", "result": {"content": reply}}

            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = runner.run_task(
                    {"base_url": "http://127.0.0.1:8765", "api_key": "k", "queue": "dot", "task_ttl": 7200, "completion_timeout": 900},
                    prompt,
                    None,
                    None,
                    60.0,
                    apply_to=ws,
                )
            self.assertEqual(code, 0)
            self.assertIn("task_id=task_fast_1", err.getvalue())
            self.assertIn("applied hello.py: ok", err.getvalue())
            self.assertEqual(src.read_text(encoding="utf-8"), new_body)



class ServiceStateSentenceTests(unittest.TestCase):
    """A caller reads one plain sentence for "not running" and "credential rejected", never a traceback."""

    def run_main(self, error):
        def refuse(*args, **kwargs):
            raise error
        config = {"base_url": "http://127.0.0.1:1", "api_key": "k", "queue": "dot", "completion_timeout": 9, "task_ttl": 9}
        err = io.StringIO()
        with mock.patch.object(runner.urllib.request, "urlopen", refuse), mock.patch.object(runner, "load_config", return_value=config),                 mock.patch.object(runner.sys, "argv", ["run_dot_task.py", "run", "--prompt", "hi"]), contextlib.redirect_stderr(err):
            code = runner.main()
        return code, err.getvalue()

    def test_a_refused_connection_says_the_service_is_not_running(self):
        code, text = self.run_main(runner.urllib.error.URLError(ConnectionRefusedError(10061, "refused")))
        self.assertEqual(code, runner.EXIT_USAGE)
        self.assertIn("not running", text)
        self.assertNotIn("Traceback", text)

    def test_a_401_says_the_credential_was_rejected(self):
        error = runner.urllib.error.HTTPError("http://127.0.0.1:1", 401, "no", {}, io.BytesIO(b"{}"))
        code, text = self.run_main(error)
        self.assertEqual(code, runner.EXIT_USAGE)
        self.assertIn("rejected the credential", text)

    def test_status_notifies_parent_and_writes_result_when_load_config_fails(self):
        import sys
        import tempfile

        compass_scripts = str(runner.Path(__file__).resolve().parents[2] / "agent-compass" / "scripts")
        if compass_scripts not in sys.path:
            sys.path.insert(0, compass_scripts)
        import dispatch_flow

        for label, exc in (
            ("dot_unavailable", runner.DotUnavailable("missing caller key")),
            ("runtime_error", RuntimeError("corrupt dot2api config")),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                result_file = runner.Path(td) / "watch-result.json"
                notices = []

                def fake_host_call(payload):
                    notices.append(payload)
                    return {"sent": True}

                args = runner.argparse.Namespace(
                    command="status",
                    task_id="task_init_fail",
                    wait=60.0,
                    output=None,
                    unpack_to=None,
                    apply_to=None,
                    apply_manifest=None,
                    notify_parent="parent_1",
                    notify_title="Init Fail Task",
                    notify_result=str(result_file),
                )
                err = io.StringIO()
                with (
                    mock.patch.object(runner, "load_config", side_effect=exc),
                    mock.patch.object(dispatch_flow, "host_call", side_effect=fake_host_call),
                    contextlib.redirect_stderr(err),
                ):
                    code = runner.dispatch(args)

                self.assertEqual(code, runner.EXIT_USAGE)
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0]["operation"], "send_notice")
                self.assertEqual(notices[0]["parent_id"], "parent_1")
                self.assertIn("watcher_error", notices[0]["text"])
                self.assertTrue(result_file.exists())
                saved = json.loads(result_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["status"], "watcher_error")
                self.assertTrue(saved.get("recoverable"))
                self.assertTrue((saved.get("notice") or {}).get("sent"))

if __name__ == "__main__":
    unittest.main()


def test_foreground_transfer_cleanup_only_on_terminal_delivery():
    # Both the wait API and the SSE fallback settle through the same delivery
    # owner; an open task must retain its input and return branches.
    cfg = {"completion_timeout": 60}
    manifest = "fixture-manifest.json"
    ok = b'data: {"id":"task_x","choices":[{"delta":{"content":"answer"}}]}\n\ndata: [DONE]\n\n'
    failed = b'data: {"error":{"message":"terminal","task_id":"task_x"}}\n\n'
    cases = (
        ("wait-completed", "task_x", (runner.EXIT_OK, "answer"), (201, "task_x", b""), (200, ok), runner.EXIT_OK, True),
        ("wait-failed", "task_x", (runner.EXIT_FAILED, "failed"), (201, "task_x", b""), (200, ok), runner.EXIT_FAILED, False),
        ("wait-pending", "task_x", (runner.EXIT_PENDING, "open"), (201, "task_x", b""), (200, ok), runner.EXIT_PENDING, None),
        ("sse-completed", None, (runner.EXIT_OK, "answer"), (404, None, b""), (200, ok), runner.EXIT_OK, True),
        ("sse-failed", None, (runner.EXIT_FAILED, "failed"), (404, None, b""), (200, failed), runner.EXIT_FAILED, False),
        ("http-failed", None, (runner.EXIT_FAILED, "failed"), (400, None, b'{}'), (400, b'{}'), runner.EXIT_FAILED, False),
        ("http-open", None, (runner.EXIT_PENDING, "open"), (504, None, b'{"error":{"task_id":"task_x"}}'), (504, b'{}'), runner.EXIT_PENDING, None),
    )
    for label, task_id, waited, submitted, response, expected, terminal in cases:
        with mock.patch.object(runner, "wait_task", return_value=waited), \
                mock.patch.object(runner, "submit_task_api", return_value=submitted), \
                mock.patch.object(runner, "request", return_value=response), \
                mock.patch.object(runner, "_accept_reply", return_value=(runner.EXIT_OK, "completed", {})), \
                mock.patch.object(runner, "_transfer_collected") as collected:
            assert runner.run_task(cfg, "brief", None, task_id, 1, apply_manifest=manifest) == expected, label
            if terminal is None:
                collected.assert_not_called()
            elif terminal:
                collected.assert_called_once_with(manifest, completed=True)
            else:
                collected.assert_called_once_with(manifest)


def test_wait_task_triggers_local_auto_wake_only_when_tray_absent_and_plugin_enabled():
    import sqlite3
    import tempfile
    from pathlib import Path

    now = 1_800_000_000.0
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        (home / ".dot2api/data").mkdir(parents=True)
        db = home / ".dot2api/data/dot2api.sqlite3"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE tasks (queue TEXT, status TEXT, available_at REAL, expires REAL, "
            "attempts INTEGER, max_attempts INTEGER, lease_until REAL, idempotency_key TEXT, created REAL)"
        )
        conn.execute("CREATE TABLE subscriptions (queue TEXT, name TEXT, active INTEGER, expires REAL)")
        conn.execute("CREATE TABLE audit (principal TEXT, timestamp REAL)")
        conn.execute("INSERT INTO subscriptions VALUES (?,?,?,?)", ("dot", "task.available", 1, now + 3600))
        conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                     ("dot", "queued", now - 300, now + 3600, 0, 3, None, "k1", now - 300))
        conn.commit()
        conn.close()

        # Remote service -> never triggers
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(runner, "_tray_running", return_value=False), \
                mock.patch.object(runner.subprocess, "Popen") as popen:
            assert runner._maybe_trigger_local_auto_wake({"base_url": "https://dot.example"}, now=now) is None
            popen.assert_not_called()

        # Tray running -> never triggers
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(runner, "_tray_running", return_value=True), \
                mock.patch.object(runner.subprocess, "Popen") as popen:
            assert runner._maybe_trigger_local_auto_wake({"base_url": "http://127.0.0.1:8788"}, now=now) is None
            popen.assert_not_called()

        # Plugin explicitly disabled -> never triggers
        (home / ".agent-compass").mkdir()
        (home / ".agent-compass/plugins.json").write_text(
            json.dumps({"plugins": {"dot2api": {"enabled": False}}}), encoding="utf-8"
        )
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(runner, "_tray_running", return_value=False), \
                mock.patch.object(runner.subprocess, "Popen") as popen:
            assert runner._maybe_trigger_local_auto_wake({"base_url": "http://127.0.0.1:8788"}, now=now) is None
            popen.assert_not_called()

        # Local + tray absent + plugin enabled + stalled -> spawns detached auto-wake via wait_task
        (home / ".agent-compass/plugins.json").write_text(
            json.dumps({"plugins": {"dot2api": {"enabled": True}}}), encoding="utf-8"
        )
        views = iter([{"status": "queued"}, {"status": "completed", "result": {"content": "ok"}}])
        fake_proc = mock.Mock()
        fake_proc.poll.return_value = None
        err = io.StringIO()
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(runner, "task_view", side_effect=lambda *_: next(views)), \
                mock.patch.object(runner, "_tray_running", return_value=False), \
                mock.patch.object(runner, "_auto_wake_command", return_value=["py", "dot_reconnect.py"]), \
                mock.patch.object(runner.time, "time", return_value=now), \
                mock.patch.object(runner.time, "sleep"), \
                mock.patch.object(runner.subprocess, "Popen", return_value=fake_proc) as popen, \
                contextlib.redirect_stderr(err):
            assert runner.wait_task({"base_url": "http://127.0.0.1:8788"}, "task_1", 10**12) == (0, "ok")
            popen.assert_called_once()
            assert "auto_wake triggered (queue_stalled)" in err.getvalue()


def test_auto_wake_skips_other_loopback_port_and_foreign_token():
    import hashlib
    import os
    import sqlite3
    import tempfile
    from pathlib import Path

    now = 1_800_000_000.0
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        (home / ".dot2api/data").mkdir(parents=True)
        (home / ".dot2api/client.json").write_text(
            json.dumps({"base_url": "http://127.0.0.1:8788", "api_key": "valid-key"}),
            encoding="utf-8",
        )
        db = home / ".dot2api/data/dot2api.sqlite3"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE tokens (hash TEXT PRIMARY KEY, principal TEXT, expires REAL, revoked INTEGER)")
        conn.execute(
            "INSERT INTO tokens VALUES (?,?,?,?)",
            (hashlib.sha256(b"valid-key").hexdigest(), "api", now + 3600, 0),
        )
        conn.execute(
            "CREATE TABLE tasks (queue TEXT, status TEXT, available_at REAL, expires REAL, "
            "attempts INTEGER, max_attempts INTEGER, lease_until REAL, idempotency_key TEXT, created REAL)"
        )
        conn.execute("CREATE TABLE subscriptions (queue TEXT, name TEXT, active INTEGER, expires REAL)")
        conn.execute("CREATE TABLE audit (principal TEXT, timestamp REAL)")
        conn.execute("INSERT INTO subscriptions VALUES (?,?,?,?)", ("dot", "task.available", 1, now + 3600))
        conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                     ("dot", "queued", now - 300, now + 3600, 0, 3, None, "k1", now - 300))
        conn.commit()
        conn.close()

        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(runner, "_tray_running", return_value=False), \
                mock.patch.object(runner, "_auto_wake_command", return_value=["py", "dot_reconnect.py"]), \
                mock.patch.object(runner.subprocess, "Popen") as popen:
            # Different loopback port must NOT trigger local auto-wake.
            assert runner._maybe_trigger_local_auto_wake({"base_url": "http://127.0.0.1:9999"}, now=now) is None
            # Matching port with token absent from local DB must NOT trigger local auto-wake.
            assert runner._maybe_trigger_local_auto_wake(
                {"base_url": "http://127.0.0.1:8788", "api_key": "foreign-key"}, now=now
            ) is None
            popen.assert_not_called()

            # Matching port + valid local token spawns detached.
            runner._maybe_trigger_local_auto_wake(
                {"base_url": "http://127.0.0.1:8788", "api_key": "valid-key"}, now=now
            )
            popen.assert_called_once()
            kwargs = popen.call_args.kwargs
            if os.name == "nt":
                assert kwargs["creationflags"] == (0x08000000 | 0x00000200)
            else:
                assert kwargs["start_new_session"] is True
