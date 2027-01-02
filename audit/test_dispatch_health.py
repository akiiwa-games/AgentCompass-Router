import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dispatch_health as health
import router_audit

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 3, 2, 0, tzinfo=UTC)


def _init_db(path: Path, dispatches: list[dict]) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE dispatches (dispatch_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        conn.execute("CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        for idx, row in enumerate(dispatches):
            conn.execute("INSERT INTO dispatches VALUES (?, ?)", (row.get("dispatch_id", f"d{idx}"), json.dumps(row)))
        conn.commit()
    finally:
        conn.close()


class DispatchHealthTests(unittest.TestCase):
    def test_separates_non_paseo_fallback_from_real_failures_and_flags_both_dimensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            recent = (NOW - dt.timedelta(hours=1)).isoformat()
            old_open = (NOW - dt.timedelta(hours=4)).isoformat()
            _init_db(state / "dispatch.sqlite3", [
                # 5 completed dispatches whose actual active time is 0.1h vs 0.5h expected (ratio=0.20 < 0.5)
                *[
                    {
                        "dispatch_id": f"d-ok-{i}", "decision_id": f"dec-ok-{i}", "state": "completed",
                        "created_at": recent, "launched_at": recent, "completed_at": recent,
                        "profile": {"work_kind": "code_implementation", "expected_hours": 0.5},
                        "bundle": {"account": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
                        "active_seconds": 360,
                        "ground_truth_recorded_at": recent,
                        "events": [{"state": "completed"}],
                    }
                    for i in range(5)
                ],
                # Non-Paseo fallback pair: failed pre-check + expired CLI claim
                {
                    "dispatch_id": "d-fallback-paseo", "decision_id": "dec-1", "state": "failed",
                    "created_at": recent,
                    "events": [{"state": "failed", "reason": "host_rejected_before_create:parent_agent_not_found"}],
                },
                {
                    "dispatch_id": "d-fallback-cli", "decision_id": "cli:dec-1:abcd1234", "dispatch_mode": "cli",
                    "state": "expired", "created_at": recent, "launched_at": recent,
                    "events": [{"state": "expired", "reason": "lease_elapsed_without_fresh_host_observation"}],
                },
                # The same pair as v0.7.12 writes it: the pre-check canceled, the CLI claim completed by its process
                {
                    "dispatch_id": "d-superseded-paseo", "decision_id": "dec-4", "state": "canceled",
                    "created_at": recent,
                    "events": [{"state": "canceled", "reason": "fallback_to_cli:parent_agent_not_found"}],
                },
                {
                    "dispatch_id": "d-superseded-cli", "decision_id": "cli:dec-4:abcd1234", "dispatch_mode": "cli",
                    "state": "completed", "created_at": recent, "launched_at": recent,
                    "events": [{"state": "completed", "reason": "cli_process_exited"}],
                },
                # A refusal for an unknown parent that no CLI worker took over: nothing was launched
                {
                    "dispatch_id": "d-refused", "decision_id": "dec-5", "state": "failed",
                    "created_at": recent,
                    "events": [{"state": "failed", "reason": "host_rejected_before_create:parent_agent_not_found"}],
                },
                # Genuine worker failure (with private free-form detail that must never leak)
                {
                    "dispatch_id": "d-real-fail", "decision_id": "dec-2", "state": "failed",
                    "created_at": recent,
                    "events": [{
                        "state": "failed",
                        "reason": "worker_turn_failed:provider_500",
                        "detail": "PRIVATE_EVENT_SECRET_SHOULD_NOT_LEAK",
                    }],
                },
                # Stuck open dispatch (>2h)
                {
                    "dispatch_id": "d-stuck", "decision_id": "dec-3", "state": "started",
                    "created_at": old_open,
                    "events": [{"state": "started"}],
                },
                # Open past 2h, but no roll has followed its lease lapse: it waits for the sweep, not stuck.
                {
                    "dispatch_id": "d-unswept", "decision_id": "dec-9", "state": "started",
                    "created_at": old_open, "lease_until": (NOW + dt.timedelta(minutes=1)).isoformat(),
                    "events": [{"state": "started"}],
                },
            ])

            # 8 plans + 3 constraint_record overrides (plan share = 73% < 99%), plus slow p90 latency
            ledger_rows = []
            for i in range(8):
                ledger_rows.append({
                    "at": recent, "stage": "plan", "source": "deterministic_allocator",
                    "choice": "sol62_medium", "action": "resume" if i == 0 else ("switch" if i == 1 else "start"),
                    "duration_ms": 45000 if i >= 6 else 5000, "scorer_ms": 2000,
                    "profile": {"work_kind": "code_audit"},
                })
            for i in range(3):
                ledger_rows.append({
                    "at": recent, "stage": "record", "source": "constraint_record",
                    "choice": "constraint", "constraint": "user_override",
                    "agrees": False, "duration_ms": 3000,
                })
            ledger_rows.append({
                "at": recent, "stage": "record", "source": "explicit_resume",
                "choice": "sol62_medium", "constraint": "explicit_resume",
                "duration_ms": 1500,
            })
            (state / "router-ledger.jsonl").write_text(
                "\n".join(json.dumps(r) for r in ledger_rows) + "\n", encoding="utf-8"
            )

            # Usage collection log with a 45-min gap
            t1 = (NOW - dt.timedelta(minutes=60)).isoformat()
            t2 = (NOW - dt.timedelta(minutes=15)).isoformat()
            (state / "usage-collect.log").write_text(
                json.dumps({"observed_at": t1}) + "\n" + json.dumps({"observed_at": t2}) + "\n",
                encoding="utf-8",
            )

            # Recent tray error traceback with private text on last line
            local_ts = (NOW - dt.timedelta(minutes=10)).astimezone().strftime("%Y-%m-%d %H:%M:%S")
            (state / "tray-errors.log").write_text(
                f"[{local_ts}]\nTraceback (most recent call last):\n  File \"x.py\", line 1\n"
                "OSError: [WinError 448] PRIVATE_TRAY_SECRET_SHOULD_NOT_LEAK\n",
                encoding="utf-8",
            )

            before_snapshot = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
            with tempfile.TemporaryDirectory() as fake_home:
                empty_roots = {"codex": [], "claude": []}
                with mock.patch.object(router_audit, "HOME", Path(fake_home)), \
                     mock.patch.object(router_audit, "log_roots", return_value=empty_roots):
                    data = health.build_health(state, days=7, now=NOW, check_spawns=True)
            after_snapshot = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
            self.assertEqual(before_snapshot, after_snapshot)

            disp = data["reliability"]["dispatches"]
            # Rule: a refused pre-check is fall-back noise only when a CLI worker took the brief over (both shapes);
            # one nothing followed is a real failure.
            self.assertEqual(disp["parent_agent_not_found_failed"], 2)
            self.assertEqual(disp["cli_fallback_expired"], 1)
            self.assertEqual(disp["real_failed_total"], 2)
            # The alert names who rolled the failures: one looping parent reads differently from many.
            self.assertEqual(sum(disp["real_failed_by_parent"].values()), disp["real_failed_total"])
            self.assertEqual(disp["stuck_open_count"], 1)

            cont = data["design_fidelity"]["ledger"]["continuation"]
            self.assertEqual(cont["start"], 6)
            self.assertEqual(cont["resume"], 1)
            self.assertEqual(cont["switch"], 1)
            self.assertEqual(cont["explicit_resume"], 1)

            keys = {f["key"] for f in data["findings"]}
            self.assertTrue({
                "real_dispatch_failures",
                "stuck_open_dispatches",
                "non_paseo_fallback_noise",
                "slow_roll_latency",
                "usage_collect_gaps",
                "tray_error_tracebacks",
                "low_plan_share",
                "calibration_hours_drift",
            }.issubset(keys), keys)

            dumped = json.dumps(data, ensure_ascii=False)
            md = health.render_markdown(data)
            self.assertNotIn("PRIVATE_EVENT_SECRET_SHOULD_NOT_LEAK", dumped)
            self.assertNotIn("PRIVATE_TRAY_SECRET_SHOULD_NOT_LEAK", dumped)
            self.assertIn("OSError[WinError 448]", dumped)
            self.assertIn("维度 1：设计目的还原度", md)
            self.assertIn("维度 2：BUG 与可靠性巡检", md)
            self.assertIn("真实派发失败 vs 非 Paseo 降级预检失败", md)
            self.assertIn("租约过期（宿主接手 / CLI 降级 / 其他） | 0 / 1 / 0", md)

    def test_a_failure_the_router_relaunched_to_completion_is_counted_and_is_no_alert(self):
        # Rule: a failed dispatch whose relaunch completed cost a retry, not the work; one whose relaunch failed, or
        # that nothing followed, is a real failure.
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            recent = (NOW - dt.timedelta(hours=1)).isoformat()

            def failed(name, follow=None):
                handled = {name: {"action": "relaunched", "dispatch_id": follow}} if follow else {}
                return {"dispatch_id": name, "decision_id": f"dec-{name}", "state": "failed", "created_at": recent,
                        "failure_code": "provider_turn_failed", "fallback": {"handled": handled} if handled else {},
                        "events": [{"state": "failed"}]}

            _init_db(state / "dispatch.sqlite3", [
                failed("d-saved", "d-saved-next"),
                {"dispatch_id": "d-saved-next", "decision_id": "dec-d-saved", "state": "completed", "created_at": recent,
                 "events": [{"state": "completed"}]},
                failed("d-lost", "d-lost-next"),
                failed("d-lost-next"),
            ])
            disp = health.analyze_dispatches(state / "dispatch.sqlite3", NOW - dt.timedelta(days=7), NOW)
            self.assertEqual(disp["recovered_by_relaunch"], 1)
            self.assertEqual(disp["real_failed_total"], 2)
            self.assertEqual(disp["real_failed_last_day"], 2)

    def test_remote_blocked_needs_input_is_counted_apart_and_raises_no_crit(self):
        # Rule: a remote worker's BLOCKED / needs_input (`*_blocked_needs_input`) is an expected outcome,
        # counted apart and never a `crit` real dispatch failure; `*_apply_failed` stays a real failure.
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            recent = (NOW - dt.timedelta(hours=1)).isoformat()

            def failed(name, reason):
                return {"dispatch_id": name, "decision_id": f"dec-{name}", "state": "failed", "created_at": recent,
                        "dispatch_mode": "dot", "events": [{"state": "failed", "reason": reason}]}

            _init_db(state / "dispatch.sqlite3", [
                failed("d-dot", "dot_blocked_needs_input"),
                failed("d-gem", "gemini_task_blocked_needs_input"),
            ])
            disp = health.analyze_dispatches(state / "dispatch.sqlite3", NOW - dt.timedelta(days=7), NOW)
            self.assertEqual(disp["blocked_needs_input"], 2)
            self.assertEqual(disp["real_failed_total"], 0)
            data = {"reliability": {"dispatches": disp, "usage_collection": {"gap_count": 0},
                                    "tray_errors": {"total_blocks": 0}},
                    "design_fidelity": {"ledger": {}, "calibration": {}, "unrouted_spawns": {}}}
            findings = health.build_findings(data)
            keys = {f["key"]: f["level"] for f in findings}
            self.assertNotIn("real_dispatch_failures", keys)
            self.assertEqual(keys["blocked_needs_input"], "info")
            blocked = next(f for f in findings if f["key"] == "blocked_needs_input")
            self.assertEqual(blocked["title"], "2 次远端派发返回 BLOCKED / needs_input")

            _init_db(state / "dispatch2.sqlite3", [failed("d-apply", "dot_apply_failed")])
            disp2 = health.analyze_dispatches(state / "dispatch2.sqlite3", NOW - dt.timedelta(days=7), NOW)
            self.assertEqual(disp2["real_failed_total"], 1)

    def test_native_handover_expiry_is_separate_from_abnormal_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            recent = (NOW - dt.timedelta(hours=1)).isoformat()
            db = Path(tmp) / "dispatch.sqlite3"
            rows = [
                {"dispatch_id": name, "state": state, "created_at": recent,
                 "native_handover": native, "dispatch_mode": "paseo"}
                for name, state, native in (("native", "expired", True),
                                            ("abnormal", "expired", False),
                                            ("finished", "completed", True))
            ]
            _init_db(db, rows)
            disp = health.analyze_dispatches(db, NOW - dt.timedelta(days=7), NOW)
            self.assertEqual(disp["native_handover_expired"], 1)
            self.assertEqual(disp["abnormal_expired"], 1)
            self.assertEqual(disp["by_state"]["expired"], 2)

    def test_handles_missing_dispatches_table_unreadable_cache_and_rejects_out_in_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            conn = sqlite3.connect(state / "dispatch.sqlite3")
            conn.close()
            (state / "usage-cache.json").write_text("{not-json", encoding="utf-8")

            data = health.build_health(state, days=7, now=NOW, check_spawns=False)
            keys = {f["key"] for f in data["findings"]}
            self.assertIn("dispatch_db_unreadable", keys)
            self.assertIn("usage_cache_issues", keys)

            with self.assertRaises(SystemExit) as ctx:
                health.main(["--state-dir", str(state), "--out", str(state / "nested"), "--skip-spawns"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertFalse((state / "nested").exists())

    def test_analyze_ledger_reads_rotated_segments_chronologically(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            recent = (NOW - dt.timedelta(hours=1)).isoformat()
            (state / "router-ledger.1.jsonl").write_text(
                json.dumps({"at": recent, "stage": "plan", "source": "deterministic_allocator", "choice": "a"}) + "\n{bad\n",
                encoding="utf-8",
            )
            (state / "router-ledger.jsonl").write_text(
                json.dumps({"at": recent, "stage": "record", "source": "constraint_record", "choice": "b"}) + "\n",
                encoding="utf-8",
            )
            got = health.analyze_ledger(state / "router-ledger.jsonl", NOW - dt.timedelta(days=1))
            self.assertTrue(got["present"])
            self.assertEqual((got["total_in_window"], got["skipped_lines"]), (2, 1))
            self.assertEqual((got["planned_count"], got["override_count"]), (1, 1))
            self.assertEqual(health.analyze_ledger(state / "missing.jsonl", NOW - dt.timedelta(days=1)),
                             {"present": False, "total_in_window": 0})

    def test_analyze_ledger_flags_unreadable_archive_and_retries_rotation(self):
        import os

        dl = router_audit.load_decision_ledger()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            rotated = state / "router-ledger.1.jsonl"
            active = state / "router-ledger.jsonl"
            t = (NOW - dt.timedelta(hours=1)).isoformat()
            rotated.write_text(json.dumps({"at": t, "stage": "plan", "source": "deterministic_allocator", "choice": "A"}) + "\n", encoding="utf-8")
            active.write_text(json.dumps({"at": t, "stage": "plan", "source": "deterministic_allocator", "choice": "B"}) + "\n", encoding="utf-8")
            real_open = Path.open

            def lock_rotated(self_path, *args, **kwargs):
                if self_path == rotated:
                    raise PermissionError(13, "sharing violation")
                return real_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", lock_rotated), mock.patch.object(dl.time, "sleep"):
                partial = health.analyze_ledger(active, NOW - dt.timedelta(days=1))
            self.assertTrue(partial["present"])
            self.assertFalse(partial["complete"])
            self.assertEqual(partial["incomplete_reason"], "unreadable_segment")
            self.assertEqual(partial["unreadable_segments"], [{"role": "rotated", "error": "PermissionError"}])
            self.assertIsNone(partial["skipped_lines"])
            self.assertEqual(partial["total_in_window"], 1)
            data = {
                "reliability": {"dispatches": {}, "usage_collection": {"gap_count": 0}, "tray_errors": {"total_blocks": 0}},
                "design_fidelity": {"ledger": partial, "calibration": {}, "unrouted_spawns": {}},
            }
            self.assertIn("ledger_incomplete", {f["key"] for f in health.build_findings(data)})

            flag = {"rotated_read": False, "fired": False}

            def rotate_mid_read(self_path, *args, **kwargs):
                if self_path == rotated:
                    flag["rotated_read"] = True
                elif self_path == active and flag["rotated_read"] and not flag["fired"]:
                    flag["fired"] = True
                    os.replace(active, rotated)
                    active.write_text(json.dumps({"at": t, "stage": "plan", "source": "deterministic_allocator", "choice": "C"}) + "\n", encoding="utf-8")
                return real_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", rotate_mid_read), mock.patch.object(dl.time, "sleep"):
                coherent = health.analyze_ledger(active, NOW - dt.timedelta(days=1))
            self.assertTrue(flag["fired"])
            self.assertTrue(coherent["complete"])
            self.assertEqual((coherent["total_in_window"], coherent["skipped_lines"]), (2, 0))

    def test_analyze_usage_collection_reads_rotated_log_in_order_and_discloses_unreadable_archive(self):
        dl = router_audit.load_decision_ledger()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            rotated = state / "usage-collect.log.1"
            active = state / "usage-collect.log"
            since = NOW - dt.timedelta(days=1)
            # 5 fresh entries in .1, ending 45 min before the newer active entry -> 5+1=6 collections, 1 cross-boundary gap.
            old_ts = [NOW - dt.timedelta(minutes=m) for m in (120, 115, 110, 105, 60)]
            rotated.write_text("".join(json.dumps({"observed_at": t.isoformat()}) + "\n" for t in old_ts), encoding="utf-8")
            got_missing_active = health.analyze_usage_collection(state, since, gap_minutes=20)
            self.assertTrue(got_missing_active["present"])
            self.assertTrue(got_missing_active["complete"])
            self.assertEqual(got_missing_active["collections_in_window"], 5)
            self.assertEqual(got_missing_active["gap_count"], 1)

            active.write_text(json.dumps({"observed_at": (NOW - dt.timedelta(minutes=15)).isoformat()}) + "\n", encoding="utf-8")
            got_both = health.analyze_usage_collection(state, since, gap_minutes=20)
            self.assertTrue(got_both["complete"])
            self.assertEqual(got_both["collections_in_window"], 6)
            self.assertEqual(got_both["gap_count"], 2)

            real_open = Path.open

            def lock_rotated(self_path, *args, **kwargs):
                if self_path == rotated:
                    raise PermissionError(13, "sharing violation")
                return real_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", lock_rotated), mock.patch.object(dl.time, "sleep"):
                partial = health.analyze_usage_collection(state, since, gap_minutes=20)
            self.assertTrue(partial["present"])
            self.assertFalse(partial["complete"])
            self.assertEqual(partial["incomplete_reason"], "unreadable_segment")
            self.assertEqual(partial["unreadable_segments"], [{"role": "rotated", "error": "PermissionError"}])
            self.assertEqual(partial["collections_in_window"], 1)
            data = {
                "reliability": {"dispatches": {}, "usage_collection": partial, "tray_errors": {"total_blocks": 0}},
                "design_fidelity": {"ledger": {}, "calibration": {}, "unrouted_spawns": {}},
            }
            self.assertIn("usage_log_incomplete", {f["key"] for f in health.build_findings(data)})


if __name__ == "__main__":
    unittest.main()
