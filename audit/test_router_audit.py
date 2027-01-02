import datetime as dt
import unittest

import router_audit as audit

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 10, 8, 0, 0, tzinfo=UTC)


def row(minutes, stage="record", choice="x", reason="", bundle=None, usage=None, **extra):
    return {"at": T0 + dt.timedelta(minutes=minutes), "stage": stage, "choice": choice, "reason": reason,
            "bundle": bundle, "usage": usage or {}, "source": "explicit_resume", **extra}


class FakeRouter:
    @staticmethod
    def tightest_window(row, model=""):
        return None


def context(rows, **extra):
    base = {"rows": rows, "usage_now": {"accounts": {}}, "usage_reading": FakeRouter, "now_row": {"usage": {}},
            "heavy_by_day": {}, "heavy_detail": {}, "sessions": [], "dot": None, "ledger_rows": [row(0)], "peaks": {}}
    base.update(extra)
    return base


class ClassifyTests(unittest.TestCase):
    def test_constraint_record_and_specialist_routes_are_fixed(self):
        self.assertEqual(audit.classify({"source": "constraint_record", "constraint": "retained_owner"}),
                         "fixed:retained_owner")
        pro = {"provider": "chatgpt-web", "model": "gpt-6-pro"}
        self.assertEqual(audit.classify(row(0, bundle=pro)), "specialist:pro")
        self.assertEqual(audit.classify(row(0, specialty="pro", bundle={"provider": "codex", "model": "x"})), "specialist:pro")
        self.assertEqual(audit.classify(row(0, choice="deepseek_v4_pro_high",
                                            bundle={"provider": "opencode", "model": "deepseek-v4-pro"})), "open")
        self.assertEqual(audit.classify(row(0, bundle={"provider": "codex", "model": "gpt-6-astra"})), "specialist:astra")

    def test_instruction_fields_mark_a_fixed_route_and_free_text_reason_stays_open(self):
        codex = {"provider": "codex", "model": "gpt-6.1-sol"}
        self.assertEqual(audit.classify(row(0, action="resume", bundle=codex)), "fixed:instruction")
        self.assertEqual(audit.classify(row(0, chain="c1", bundle=codex)), "fixed:instruction")
        self.assertEqual(audit.classify(row(0, reason="Honors the explicit model requirement", bundle=codex)), "open")
        self.assertEqual(audit.classify(row(0, reason="Codex is nearly empty, so Opus is cheaper here",
                                           bundle={"provider": "claude", "model": "claude-opus-5-5"})), "open")


class DecisionPlumbingTests(unittest.TestCase):
    def test_sliding_window_counts_the_densest_burst(self):
        times = [T0 + dt.timedelta(hours=h) for h in (0, 1, 2, 3, 20, 21)]
        self.assertEqual(audit.sliding_max(times, 12), 4)


class QuotaSeriesTests(unittest.TestCase):
    def usage(self, minutes, used):
        stamp = (T0 + dt.timedelta(minutes=minutes)).isoformat()
        return {"codex": {"fetched_at": stamp, "windows": [{"id": "usage", "used_pct": used}]}}

    def test_series_restarts_after_a_reset(self):
        rows = [row(0, usage=self.usage(0, 60)), row(60, usage=self.usage(60, 90)),
                row(120, usage=self.usage(120, 2)), row(180, usage=self.usage(180, 10))]
        self.assertEqual([p[1] for p in audit.quota_series(rows)], [2, 10])

class FindingTests(unittest.TestCase):
    def keys(self, ctx):
        return {f["key"] for f in audit.build_findings(ctx)}

    def test_fixed_routes_dominating_decisions_are_reported_with_the_open_count(self):
        codex = {"provider": "codex", "account": "codex", "model": "gpt-6.1-sol"}
        rows = [row(i, action="resume", bundle=codex) for i in range(9)]
        rows.append(row(50, reason="Opus has headroom", bundle={"provider": "claude", "model": "claude-opus-5-5"}))
        found = {f["key"]: f for f in audit.build_findings(context(rows))}
        self.assertIn("fixed", found)
        self.assertIn("open 1", found["fixed"]["evidence"])

    def test_fixed_holds_over_plan_and_record_rows_where_override_does_not(self):
        """`fixed` is the share of plan/record decisions whose route was fixed (FIXED_SHARE); `override` counts only
        constraint records and needs PLAN_MIN_SAMPLES. A period of resumes or of few dispatches is reported by `fixed`."""
        codex = {"provider": "codex", "account": "codex", "model": "gpt-6.1-sol", "effort": "high"}
        plan = row(40, "plan", source="deterministic_allocator", bundle=codex, hours=1, origin="ledger")
        named = [row(i, "constraint", source="constraint_record", constraint="user_override", bundle=codex, origin="ledger")
                 for i in range(9)]
        for r in named:
            r["stage"] = "record"
        resumes = [row(20 + i, source="explicit_resume", constraint="explicit_resume", bundle=codex, origin="ledger")
                   for i in range(5)]
        both = self.keys(context(named + resumes[:3] + [plan]))
        self.assertTrue({"fixed", "override"} <= both, both)
        few = self.keys(context(resumes + [plan]))
        self.assertIn("fixed", few)
        self.assertNotIn("override", few)
        pro = {"provider": "chatgpt-web", "account": "chatgpt-web", "model": "gpt-6-pro"}
        specialist = [row(60 + i, source="explicit_resume", bundle=pro, origin="ledger") for i in range(5)]
        self.assertEqual({audit.classify(r) for r in specialist}, {"specialist:pro"})
        self.assertIn("fixed", self.keys(context(specialist + [plan])))

    def test_planned_dispatches_are_not_counted_as_pinned(self):
        self.assertEqual(audit.classify(row(0, source="deterministic_allocator")), "planned")
        planned = [row(i, "plan", source="deterministic_allocator", bundle={"account": "claude"}, hours=1) for i in range(12)]
        found = {f["key"]: f for f in audit.build_findings(context(planned))}
        self.assertNotIn("fixed", found)
        self.assertNotIn("override", found)
        self.assertIn("claude 12.0h", found["balance"]["evidence"])

    def test_overrides_above_one_percent_are_reported_with_what_the_router_would_have_done(self):
        planned = [row(i, "plan", source="deterministic_allocator", bundle={"account": "claude"}, hours=1) for i in range(10)]
        pinned = row(99, "record", "constraint", source="constraint_record", constraint="user_override", origin="ledger",
                     agrees=False, router_choice="flash_high", bundle={"account": "codex", "bundle_id": "sol_max"})
        found = {f["key"]: f for f in audit.build_findings(context(planned + [pinned]))}
        self.assertIn("override", found)
        self.assertIn("sol_max", found["override"]["evidence"])
        self.assertIn("flash_high", found["override"]["evidence"])

    def test_cliff_and_render_handle_unset_reset_and_use_usage_reading(self):
        class WindowReading:
            @staticmethod
            def tightest_window(account_row, model=""):
                return account_row.get("_window")

        usage_now = {"accounts": {
            "codex": {"status": "fresh", "fetched_at": "2026-10-08T00:00:00+00:00",
                      "_window": {"id": "usage", "remaining_pct_before_reset": 10.0, "seconds_until_reset": 72 * 3600}},
            "claude": {"status": "fresh", "fetched_at": "2026-10-08T00:00:00+00:00",
                       "_window": {"id": "seven_day", "remaining_pct_before_reset": 95.0, "seconds_until_reset": 5 * 86400}},
            "claude-2": {"status": "fresh", "fetched_at": "2026-10-08T00:00:00+00:00",
                         "_window": {"id": "five_hour", "remaining_pct_before_reset": 15.0, "seconds_until_reset": None}},
        }}
        ctx = context([], usage_now=usage_now, usage_reading=WindowReading, now=T0,
                      codex_days={}, claude_days={})
        findings = audit.build_findings(ctx)
        found = {f["key"]: f for f in findings}
        self.assertIn("cliff-codex", found)
        self.assertIn("claude(95% 余", found["cliff-codex"]["evidence"])
        self.assertNotIn("cliff-claude-2", found)
        ctx["findings"] = findings
        report = audit.render(ctx, days=7, detail_days=2, commentary="")
        self.assertIn("| claude-2 | fresh | five_hour | 15% | — |", report)

    def capacity(self, minutes_old=5):
        return {"v": 2, "generated_at": (T0 - dt.timedelta(minutes=minutes_old)).isoformat(),
                "worker_hours": {"codex": {"24h": 6.5, "7d": 40.0}}, "active_workers": {"codex": {"count": 2, "by_bundle": {}}}}

    def capacity_ctx(self, capacity):
        return context([], capacity=capacity, now=T0)

    def test_missing_or_stale_capacity_is_reported_and_a_fresh_one_is_not(self):
        found = {f["key"]: f for f in audit.build_findings(self.capacity_ctx(None))}
        self.assertEqual(found["capacity"]["level"], "warn")
        self.assertIn("没有产出", found["capacity"]["title"])
        found = {f["key"]: f for f in audit.build_findings(self.capacity_ctx(self.capacity(minutes_old=6 * 60)))}
        self.assertIn("过期", found["capacity"]["title"])
        self.assertNotIn("capacity", {f["key"] for f in audit.build_findings(self.capacity_ctx(self.capacity()))})

    def test_work_hours_are_listed_and_no_usage_fit_is_judged(self):
        found = {f["key"]: f for f in audit.build_findings(self.capacity_ctx(self.capacity()))}
        self.assertIn("codex 6.5h/24h", found["workhours"]["evidence"])
        self.assertIn("codex 2", found["workhours"]["evidence"])
        self.assertFalse({"uncalibrated", "burn-codex-usage"} & set(found))

    def test_flash_agent_counts_are_listed(self):
        ctx = context([], capacity=self.capacity(), now=T0,
                      agent_days={"2026-10-08": {"antigravity": {"agents": 4, "peak_hour_concurrency": 2.5}},
                                  "2026-10-09": {"antigravity": {"agents": 6, "peak_hour_concurrency": 3.0}, "codex": {"agents": 9, "peak_hour_concurrency": 4.0}}})
        found = {f["key"]: f for f in audit.build_findings(ctx)}
        evidence = found["flash-agents"]["evidence"]
        for part in ("10-08 4 个代理、峰值并发 2.5", "10-09 6 个代理、峰值并发 3.0"):
            self.assertIn(part, evidence)
        self.assertNotIn("codex 9", evidence)
        self.assertNotIn("flash-agents", {f["key"] for f in audit.build_findings(self.capacity_ctx(self.capacity()))})

    def test_loaders_tolerate_missing_and_foreign_files(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x.json"
            self.assertIsNone(audit.load_capacity(path))
            path.write_text("[1]", encoding="utf-8")
            self.assertIsNone(audit.load_capacity(path))

    def test_remote_trigger_routine_launches_are_counted_not_gated(self):
        import json
        import tempfile
        from pathlib import Path

        def call(minutes, action, call_id):
            return json.dumps({"timestamp": (T0 + dt.timedelta(minutes=minutes)).isoformat(), "message": {"content": [
                {"type": "tool_use", "id": call_id, "name": "RemoteTrigger", "input": {"action": action}}]}})

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "s.jsonl"
            path.write_text("\n".join([
                call(-60, "run", "old"),          # before the window
                call(1, "create", "a"), call(1, "create", "a"),   # the same call logged twice
                call(2, "run", "b"), call(3, "list", "c"), call(4, "get_run_log", "d"),
                "not json RemoteTrigger"]), encoding="utf-8")
            found = audit.scan_remote_triggers([str(path), str(Path(directory) / "missing.jsonl")], T0)
        self.assertEqual([r["action"] for r in found], ["create", "run"])
        finding = {f["key"]: f for f in audit.build_findings(context([], remote_triggers=found))}["remote_trigger"]
        self.assertEqual(finding["level"], "info")
        self.assertIn("create 1, run 1", finding["evidence"])
        self.assertNotIn("remote_trigger", self.keys(context([])))

    def test_pro_burst_and_bloated_long_session_are_reported(self):
        pro = {"provider": "chatgpt-web", "model": "gpt-6-pro"}
        rows = [row(i * 30, bundle=pro) for i in range(6)]
        session = {"name": "rollout-2026-10-03T19-58-05-0001", "model": "gpt-6.1-sol", "effort": "xhigh", "calls": 2000,
                   "input": 2000 * 150_000, "cached": 2000 * 140_000, "output": 2000 * 900, "total": 3e8,
                   "peak_ctx": 240_000}
        keys = self.keys(context(rows, sessions=[session]))
        self.assertTrue({"pro", "bloat"} <= keys)
        self.assertFalse(any(k.startswith("poll-") for k in keys))
        session["output"] = 2000 * 100
        self.assertTrue(any(k.startswith("poll-") for k in self.keys(context(rows, sessions=[session]))))

    def test_unrouted_subagent_spawns_are_reported_unless_preceded_by_route(self):
        spawn_time = T0 + dt.timedelta(days=5, minutes=10)
        spawns = [{"at": spawn_time, "kind": "paseo", "label": "paseo:codex/gpt-5.4-mini", "cwd": "/workspace/demo_project"}]
        found = {f["key"]: f for f in audit.build_findings(context([], spawns=spawns))}
        self.assertIn("unrouted", found)
        self.assertIn("paseo:codex/gpt-5.4-mini", found["unrouted"]["evidence"])

        routed = [row(5 * 1440 + 5, "plan", choice="sol_high", source="deterministic_allocator",
                      bundle={"provider": "codex", "account": "codex", "model": "gpt-6.1-sol"})]
        self.assertNotIn("unrouted", self.keys(context(routed, spawns=spawns)))

    def test_find_unrouted_spawns_matches_recorded_handovers_and_records_by_fact(self):
        """F5 & N2: post-hoc audit matches native sub-agent spawns against (1) one-use consumed `native_handover` rows
        (`launched_at` within seconds of spawn `at`, `claim_id` == `tool_use_id` when present, matching session and
        bundle model/effort, 1-to-1) and (2) standalone `record` rows within 15m matching session and route."""
        import json
        import tempfile
        from pathlib import Path

        codex_bundle = {"provider": "codex", "account": "codex", "model": "gpt-6.1-sol", "effort": "high"}
        claude_bundle = {"provider": "claude", "account": "claude", "model": "claude-sonnet-5-5", "effort": "high"}
        native_spawn_20m = [{
            "at": T0 + dt.timedelta(minutes=20, seconds=3),
            "kind": "codex-subagent",
            "label": "codex-subagent/gpt-6.1-sol/high",
            "cwd": "/workspace/demo",
            "session_id": "sess-A",
        }]
        plan_at_t0 = [row(0, "plan", choice="sol_high", source="deterministic_allocator",
                          decision_id="dec-native-1", bundle=codex_bundle)]
        # 1. Unconsumed native hand-over (`launched_at` absent) does not count as routed:
        unconsumed = [{"dispatch_id": "nh-1", "decision_id": "native:dec-native-1:aaaa1111",
                       "native_handover": True, "state": "prepared", "parent_id": "sess-A",
                       "session_ids": ["sess-A"], "bundle": codex_bundle}]
        self.assertEqual(
            len(audit.find_unrouted_spawns(native_spawn_20m, plan_at_t0,
                                           dispatches=unconsumed, roll_ids={"dec-native-1"})),
            1,
        )
        # 2. Claimed native hand-over at T0 + 20m authorizes sess-A's matching spawn at T0 + 20m + 3s (1-to-1):
        claimed = [dict(unconsumed[0], state="launched", claim_id="tu-a1",
                        launched_at=(T0 + dt.timedelta(minutes=20)).isoformat())]
        self.assertEqual(
            audit.find_unrouted_spawns(native_spawn_20m, plan_at_t0,
                                       dispatches=claimed, roll_ids={"dec-native-1"}),
            [],
        )
        # N2(a): session B spawning at +22m (or +20m+3s), a second spawn on the same one-use hand-over, or wrong model
        # are all reported unrouted:
        spawn_b_22m = [{
            "at": T0 + dt.timedelta(minutes=22),
            "kind": "codex-subagent",
            "label": "codex-subagent/gpt-6.1-sol/high",
            "cwd": "/workspace/demo",
            "session_id": "sess-B",
        }]
        self.assertEqual(len(audit.find_unrouted_spawns(spawn_b_22m, plan_at_t0, dispatches=claimed, roll_ids={"dec-native-1"})), 1)
        second_spawn_same_session = [
            native_spawn_20m[0],
            dict(native_spawn_20m[0], at=T0 + dt.timedelta(minutes=20, seconds=10)),
        ]
        self.assertEqual(len(audit.find_unrouted_spawns(second_spawn_same_session, plan_at_t0, dispatches=claimed, roll_ids={"dec-native-1"})), 1)
        wrong_model_on_handover = [dict(native_spawn_20m[0], label="codex-subagent/gpt-6-astra/high")]
        self.assertEqual(len(audit.find_unrouted_spawns(wrong_model_on_handover, plan_at_t0, dispatches=claimed, roll_ids={"dec-native-1"})), 1)

        # 3. Native spawn 2m after a `plan` row or a Paseo-launched `roll` (`record` in `roll_ids`) IS unrouted:
        native_spawn_2m = [{
            "at": T0 + dt.timedelta(minutes=2),
            "kind": "claude-subagent",
            "label": "claude-subagent/claude-sonnet-5-5",
            "cwd": "demo",
        }]
        paseo_roll_record = [row(0, "record", choice="constraint", source="constraint_record",
                                 constraint="user_override", decision_id="dec-paseo-pin", bundle=claude_bundle)]
        self.assertEqual(len(audit.find_unrouted_spawns(native_spawn_2m, plan_at_t0)), 1)
        self.assertEqual(
            len(audit.find_unrouted_spawns(native_spawn_2m, paseo_roll_record, roll_ids={"dec-paseo-pin"})),
            1,
        )
        # 4. Bare-shell standalone `record` row (no session_ids) matches same-route spawns; session-bound `record` of s1
        #    matches s1 only and rejects s2, session-less spawns, wrong models, `host_policy_violation`, `workflow`, and `explicit_resume`:
        standalone = [row(0, "record", choice="constraint", source="constraint_record",
                          constraint="hard_constraint", decision_id="dec-standalone", bundle=claude_bundle)]
        self.assertEqual(audit.find_unrouted_spawns(native_spawn_2m, standalone, roll_ids={"dec-paseo-pin"}), [])
        s1_record = [dict(standalone[0], session_ids=["s1"], parent_id="s1")]
        self.assertEqual(audit.find_unrouted_spawns([dict(native_spawn_2m[0], session_id="s1")], s1_record), [])
        self.assertEqual(len(audit.find_unrouted_spawns([dict(native_spawn_2m[0], session_id="s2")], s1_record)), 1)
        self.assertEqual(len(audit.find_unrouted_spawns(native_spawn_2m, s1_record)), 1)
        self.assertEqual(
            len(audit.find_unrouted_spawns([dict(native_spawn_2m[0], session_id="s1", label="claude-subagent/claude-opus-5-5")], s1_record)),
            1,
        )
        for rejected in (
            dict(standalone[0], host_policy_violation={"reason": "blocked"}),
            dict(standalone[0], trigger="workflow"),
            dict(standalone[0], constraint="explicit_resume"),
        ):
            self.assertEqual(len(audit.find_unrouted_spawns(native_spawn_2m, [rejected])), 1)

        # 5. `scan_subagent_spawns` extracts parent `sessionId` from Claude subagent JSONL so session mismatches are caught end-to-end:
        scan_base = max(T0, audit.ROUTER_RULE_SINCE)
        s1_scan_record = [row(0, "record", choice="constraint", source="constraint_record",
                              constraint="hard_constraint", decision_id="dec-s1-scan", bundle=claude_bundle,
                              at=scan_base.isoformat(), session_ids=["s1"], parent_id="s1")]
        with tempfile.TemporaryDirectory() as tmp:
            sub_file = Path(tmp) / "proj" / "s2" / "subagents" / "agent-1.jsonl"
            sub_file.parent.mkdir(parents=True)
            sub_file.write_text(json.dumps({
                "timestamp": (scan_base + dt.timedelta(minutes=5)).isoformat(),
                "sessionId": "s2",
                "message": {"model": "claude-sonnet-5-5"},
            }) + "\n", encoding="utf-8")
            scanned = audit.scan_subagent_spawns((), [str(sub_file)], (), scan_base)
        self.assertEqual(len(scanned), 1)
        self.assertEqual(scanned[0].get("session_id"), "s2")
        self.assertEqual(len(audit.find_unrouted_spawns(scanned, s1_scan_record)), 1)

        # 6. N11 & N12: `audit` has no `-resilient` suffix rule (delegates to `provider_inventory.bundle_family`), and
        #    built-in Claude tool agents (`web-fetch`, `statusline-setup`, `claude-code-guide`) are skipped via the
        #    gate's own `host_tool_agent` unless overridden by `.claude/agents/<name>.md` or `isBuiltIn: false`.
        self.assertNotIn("-resilient", Path(audit.__file__).read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            repo_plain = Path(tmp) / "plain-repo"
            repo_plain.mkdir()
            repo_custom = Path(tmp) / "custom-repo"
            (repo_custom / ".claude" / "agents").mkdir(parents=True)
            (repo_custom / ".claude" / "agents" / "web-fetch.md").write_text("---\nname: web-fetch\n---\nCustom\n", encoding="utf-8")
            sub_dir = Path(tmp) / "projects" / "slug" / "s-wf" / "subagents"
            sub_dir.mkdir(parents=True)
            builtin_files = []
            for idx, agent_name in enumerate(("web-fetch", "statusline-setup", "claude-code-guide")):
                jf = sub_dir / f"agent-b{idx}.jsonl"
                mf = sub_dir / f"agent-b{idx}.meta.json"
                jf.write_text(json.dumps({
                    "timestamp": (scan_base + dt.timedelta(minutes=6)).isoformat(),
                    "sessionId": "s-wf",
                    "cwd": str(repo_plain),
                    "message": {"model": "claude-haiku-5-5"},
                }) + "\n", encoding="utf-8")
                mf.write_text(json.dumps({"agentType": agent_name, "isBuiltIn": True, "toolUseId": f"tu-b{idx}"}), encoding="utf-8")
                builtin_files.append(str(jf))
            self.assertEqual(audit.scan_subagent_spawns((), builtin_files, (), scan_base), [])
            # Direct `find_unrouted_spawns` also skips built-in tool agents via the same single owner:
            direct_builtin = [{
                "at": scan_base + dt.timedelta(minutes=6),
                "kind": "claude-subagent",
                "label": "claude-subagent/claude-haiku-5-5",
                "cwd": str(repo_plain),
                "session_id": "s-wf",
                "agent_type": "web-fetch",
            }]
            self.assertEqual(audit.find_unrouted_spawns(direct_builtin, []), [])
            # Overridden by project `.claude/agents/web-fetch.md` OR `isBuiltIn: false` -> NOT skipped, flagged unrouted:
            overridden_jf = sub_dir / "agent-custom.jsonl"
            overridden_mf = sub_dir / "agent-custom.meta.json"
            overridden_jf.write_text(json.dumps({
                "timestamp": (scan_base + dt.timedelta(minutes=7)).isoformat(),
                "sessionId": "s-wf",
                "cwd": str(repo_custom),
                "message": {"model": "claude-haiku-5-5"},
            }) + "\n", encoding="utf-8")
            overridden_mf.write_text(json.dumps({"agentType": "web-fetch", "isBuiltIn": True}), encoding="utf-8")
            scanned_custom = audit.scan_subagent_spawns((), [str(overridden_jf)], (), scan_base)
            self.assertEqual(len(scanned_custom), 1)
            self.assertEqual(len(audit.find_unrouted_spawns(scanned_custom, [])), 1)
            explicit_non_builtin_jf = sub_dir / "agent-nonbuiltin.jsonl"
            explicit_non_builtin_mf = sub_dir / "agent-nonbuiltin.meta.json"
            explicit_non_builtin_jf.write_text(json.dumps({
                "timestamp": (scan_base + dt.timedelta(minutes=8)).isoformat(),
                "sessionId": "s-wf",
                "cwd": str(repo_plain),
                "message": {"model": "claude-haiku-5-5"},
            }) + "\n", encoding="utf-8")
            explicit_non_builtin_mf.write_text(json.dumps({"agentType": "web-fetch", "isBuiltIn": False}), encoding="utf-8")
            scanned_nb = audit.scan_subagent_spawns((), [str(explicit_non_builtin_jf)], (), scan_base)
            self.assertEqual(len(scanned_nb), 1)
            self.assertEqual(len(audit.find_unrouted_spawns(scanned_nb, [])), 1)

    def test_old_shape_ledger_rows_are_skipped_with_count_in_report(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "router-ledger.jsonl"
            old_row = {
                "at": (T0 + dt.timedelta(minutes=5)).isoformat(),
                "stage": "plan",
                "choice": "sol_high",
                "source": "deterministic_allocator",
                "profile": {
                    "axis_demand": {
                        "reasoning": 2,
                        "coding": 3,
                        "instruction": 2,
                        "vision": 0,
                        "agentic_tool": 1,
                        "speed": 1,
                    }
                },
            }
            current_row = {
                "at": (T0 + dt.timedelta(minutes=10)).isoformat(),
                "stage": "plan",
                "choice": "sol_high",
                "source": "deterministic_allocator",
                "profile": {
                    "work_kind": "code_implementation",
                    "primary_level": 3,
                    "secondary_kind": "live_loop",
                    "secondary_level": 1,
                    "access": "write",
                    "needs_visual": False,
                    "needs_gui": False,
                    "needs_repo_files": False,
                    "local_only": False,
                    "wants_fast": False,
                    "read_only_review": False,
                    "multi_task": False,
                    "task_count": "1",
                    "axis_demand": {
                        "creativity": 1,
                        "coding": 3,
                        "aesthetics": 0,
                        "tool_operation": 2,
                    },
                },
            }
            ledger.write_text(json.dumps(old_row) + "\n" + json.dumps(current_row) + "\n", encoding="utf-8")
            skipped: list[int] = []
            rows = audit.from_ledger(ledger, skipped=skipped)
        self.assertEqual(len(rows), 1)
        self.assertEqual(skipped, [1])
        ctx = context(
            rows,
            now=T0 + dt.timedelta(minutes=20),
            ledger_rows=rows,
            ledger_skipped=skipped[0],
            spawns=[],
            codex_days={},
            claude_days={},
            capacity=None,
            agent_days={},
        )
        ctx["findings"] = audit.build_findings(ctx)
        report = audit.render(ctx, days=7, detail_days=2, commentary="")
        self.assertIn("(已跳过旧格式 1 条)", report)

    def test_rows_of_the_removed_select_and_delegate_stages_are_skipped(self):
        """Derived state an older version wrote: neither a decision, nor a usage observation, nor an error."""
        import json
        import tempfile
        from pathlib import Path

        usage = {"codex": {"fetched_at": T0.isoformat(), "windows": [{"id": "usage", "used_pct": 70}]}}
        lines = [
            {"at": T0.isoformat(), "stage": "select", "choice": "sol_high", "source": "subscription_model_judgment",
             "judge": "gpt-6.1-sol", "bundle": {"account": "codex", "model": "gpt-6.1-sol"}, "usage": usage},
            {"at": T0.isoformat(), "stage": "delegate", "choice": "delegate", "source": "subscription_model_judgment",
             "judge": "claude-sonnet-5", "usage": usage},
            {"at": (T0 + dt.timedelta(minutes=1)).isoformat(), "stage": "plan", "choice": "sol_high",
             "source": "deterministic_allocator",
             "bundle": {"provider": "codex", "account": "codex", "model": "gpt-6.1-sol"}},
        ]
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "router-ledger.jsonl"
            ledger.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
            skipped: list[int] = []
            rows = audit.from_ledger(ledger, skipped=skipped)
        self.assertEqual([r["stage"] for r in rows], ["plan"])
        self.assertEqual(skipped, [0])                      # not counted as an old-shape row either
        self.assertEqual(audit.quota_series(rows), [])
        spawn = [{"at": T0 + dt.timedelta(minutes=2), "kind": "paseo", "label": "paseo:codex", "cwd": ""}]
        self.assertEqual(audit.find_unrouted_spawns(spawn, rows), [])
        self.assertEqual(len(audit.find_unrouted_spawns(spawn, [row(0, "select", "sol_high")])), 1)

    def test_from_ledger_reads_rotated_segments_chronologically_and_handles_missing(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "router-ledger.jsonl"
            rotated = Path(directory) / "router-ledger.1.jsonl"
            rotated.write_text(json.dumps({"at": T0.isoformat(), "stage": "plan", "choice": "old"}) + "\n", encoding="utf-8")
            ledger.write_text(
                json.dumps({"at": (T0 + dt.timedelta(minutes=1)).isoformat(), "stage": "plan", "choice": "new"}) + "\n",
                encoding="utf-8",
            )
            skipped: list[int] = []
            rows = audit.from_ledger(ledger, skipped=skipped)
            self.assertEqual([r["choice"] for r in rows], ["old", "new"])
            self.assertEqual(skipped, [0])
            self.assertEqual(audit.from_ledger(Path(directory) / "missing.jsonl"), [])

    def test_from_ledger_flags_unreadable_archive_and_retries_concurrent_rotation(self):
        import json
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock

        dl = audit.load_decision_ledger()
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "router-ledger.jsonl"
            rotated = Path(directory) / "router-ledger.1.jsonl"
            rotated.write_text(json.dumps({"at": T0.isoformat(), "stage": "plan", "choice": "A"}) + "\n", encoding="utf-8")
            ledger.write_text(
                json.dumps({"at": (T0 + dt.timedelta(minutes=1)).isoformat(), "stage": "plan", "choice": "B"}) + "\n",
                encoding="utf-8",
            )
            real_open = Path.open

            def lock_rotated(self_path, *args, **kwargs):
                if self_path == rotated:
                    raise PermissionError(13, "sharing violation")
                return real_open(self_path, *args, **kwargs)

            skipped: list[int] = []
            meta: dict = {}
            with mock.patch.object(Path, "open", lock_rotated), mock.patch.object(dl.time, "sleep"):
                rows = audit.from_ledger(ledger, skipped=skipped, meta=meta)
            self.assertEqual([r["choice"] for r in rows], ["B"])
            self.assertEqual(skipped, [None])
            self.assertFalse(meta["complete"])
            self.assertEqual(meta["incomplete_reason"], "unreadable_segment")
            self.assertEqual(meta["unreadable_segments"], [{"role": "rotated", "error": "PermissionError"}])
            ctx = context(rows, now=T0 + dt.timedelta(minutes=5), ledger_rows=rows, ledger_skipped=None,
                          ledger_meta=meta, codex_days={}, claude_days={})
            findings = audit.build_findings(ctx)
            self.assertIn("ledger-incomplete", {f["key"] for f in findings})
            ctx["findings"] = findings
            rendered = audit.render(ctx, days=7, detail_days=2, commentary="")
            self.assertIn("快照不完整: unreadable_segment", rendered)
            self.assertIn("router-ledger.1.jsonl + router-ledger.jsonl", rendered)

            state = {"rotated_read": False, "fired": False}

            def rotate_mid_read(self_path, *args, **kwargs):
                if self_path == rotated:
                    state["rotated_read"] = True
                elif self_path == ledger and state["rotated_read"] and not state["fired"]:
                    state["fired"] = True
                    os.replace(ledger, rotated)
                    ledger.write_text(
                        json.dumps({"at": (T0 + dt.timedelta(minutes=2)).isoformat(), "stage": "plan", "choice": "C"}) + "\n",
                        encoding="utf-8",
                    )
                return real_open(self_path, *args, **kwargs)

            ok_skipped: list[int] = []
            ok_meta: dict = {}
            with mock.patch.object(Path, "open", rotate_mid_read), mock.patch.object(dl.time, "sleep"):
                ok_rows = audit.from_ledger(ledger, skipped=ok_skipped, meta=ok_meta)
            self.assertTrue(state["fired"])
            self.assertEqual([r["choice"] for r in ok_rows], ["B", "C"])
            self.assertEqual(ok_skipped, [0])
            self.assertTrue(ok_meta["complete"])


if __name__ == "__main__":
    unittest.main()
