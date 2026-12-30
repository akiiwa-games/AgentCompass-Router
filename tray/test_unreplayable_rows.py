"""A ledger row whose profile the classifier's current schema rejects (an older row without the split answer or the category demand) cannot be replayed honestly."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/agent-compass/scripts"))
import router_data
from router_test_support import isolated_router_state

OLD = {"reasoning_depth": 4, "code_complexity": 3,
       "needs_visual": False, "needs_gui": False, "needs_repo_files": False, "local_only": True, "interaction_style": "engineering",
       "work_kind": "debug_review"}
CURRENT = {
    "work_kind": "code_implementation", "primary_level": 3, "secondary_kind": "none", "secondary_level": 0,
    "access": "write", "needs_repo_files": False, "local_only": True, "needs_visual": False, "wants_fast": False,
    "expected_hours": 1.0, "task_count": "1",
}
MISSING_FLAGS = {k: v for k, v in CURRENT.items() if k != "wants_fast"}
MISSING_DEMAND = dict(CURRENT, axis_demand={"divergence": 1, "coding": 3, "aesthetics": 0, "tool_operation": 0})


def row_of(profile, objective="fix the flaky lock in worker pool"):
    return {"stage": "plan", "at": "2026-10-01T00:00:00+00:00", "objective": objective, "hours": 1.0, "kind": "code_implementation",
            "difficulty": "frontier", "choice": "opus55_xhigh", "profile": profile}


class UnreplayableRowTests(unittest.TestCase):
    def setUp(self):
        isolated_router_state(self.addCleanup)
        # router_priority finds the skill under CODEX_HOME; this checkout's layout is the same.
        home = mock.patch.dict(os.environ, {"CODEX_HOME": str(Path(__file__).resolve().parents[1])})
        home.start()
        self.addCleanup(home.stop)

    def test_no_keyword_inference_and_no_invented_answer(self):
        allocator, _ = router_data.modules()
        for profile in (
            OLD,
            MISSING_FLAGS,
            MISSING_DEMAND,
            dict(OLD, multi_task=False),
            dict(OLD, task_count="1"),
            dict(OLD, multi_task="yes", task_count="2"),
        ):
            with self.subTest(profile=profile), \
                    mock.patch.object(allocator, "infer_task_profile", create=True) as infer, \
                    mock.patch.object(allocator, "plan") as plan:
                result = router_data.replay(row_of(profile))
                infer.assert_not_called()
                plan.assert_not_called()
                self.assertEqual(result["theatre_source"], "unreplayable")
                self.assertEqual(result["replay_note"], router_data.UNREPLAYABLE_NOTE)
                self.assertFalse(result.get("choice"))
                self.assertEqual(result["ranking"], [])

    def test_the_row_is_marked_in_the_ledger_list(self):
        self.assertIn(router_data.UNREPLAYABLE_NOTE, router_data.ledger_summary(row_of(OLD))["objective"])
        self.assertTrue(router_data.ledger_summary(row_of(OLD))["unreplayable"])
        self.assertTrue(router_data.ledger_summary(row_of(MISSING_FLAGS))["unreplayable"])
        self.assertTrue(router_data.ledger_summary(row_of(MISSING_DEMAND))["unreplayable"])
        self.assertFalse(router_data.ledger_summary(row_of(CURRENT))["unreplayable"])

    def test_a_named_route_is_listed_with_its_note_and_nothing_to_replay(self):
        # Rule: a route the caller named (a ledger `record` row of a constraint) is a decision the list shows, by the
        # bundle named; it has no ranking, so its replay is the note of what was named and what the router chose.
        named = {"stage": "record", "source": "constraint_record", "at": "2026-10-02T00:00:00+00:00",
                 "objective": "review the change", "constraint": "user_override", "basis": "use agy",
                 "router_choice": "opus55_medium", "choice": "constraint",
                 "bundle": {"bundle_id": "carbon_medium", "account": "antigravity", "model": "gemini-4-carbon",
                            "effort": "medium"}}
        ledger = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ledger.jsonl"
        ledger.write_text("".join(json.dumps(r) + "\n" for r in (row_of(CURRENT), named)), encoding="utf-8")
        rows, skipped = router_data.recent_ledger_with_skipped(path=ledger)
        self.assertEqual(([r["stage"] for r in rows], skipped), (["record", "plan"], 0))
        self.assertEqual(router_data.ledger_summary(named)["choice"], "carbon_medium")
        result = router_data.replay(named)
        self.assertEqual((result["theatre_source"], result["ranking"]), ("unreplayable", []))
        self.assertIn("opus55_medium", result["replay_note"])

    def test_no_choice_snapshots_are_listed_and_replayed_without_a_winner(self):
        import panel_scoring
        candidate = {'id': 'a', 'score': .5, 'bundle': {'model': 'alpha'}}
        undecided = {'stage': 'plan', 'choice': None, 'decision_snapshot': {'ranking': [candidate]},
                     'bundle': candidate['bundle']}
        blocked = {'stage': 'plan', 'choice': None, 'ranking': [], 'status': 'blocked', 'error': 'scorer_unavailable'}
        ledger = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'ledger.jsonl'
        ledger.write_text(''.join(json.dumps(r) + '\n' for r in (undecided, blocked)), encoding='utf-8')
        rows, skipped = router_data.recent_ledger_with_skipped(path=ledger)
        self.assertEqual((rows, skipped), ([blocked, undecided], 0))
        for row, badge in zip(rows, ('未完成评分', '未记录胜出')):
            self.assertEqual(router_data.ledger_summary(row)['choice_label'], '—')
            result = router_data.replay(row)
            self.assertEqual(result['theatre_source'], 'snapshot')
            view = panel_scoring.result_overview(result, router_data.decision_pair(result), row)
            self.assertEqual((view['badge_text'], view['score_text']), (panel_scoring._tr(badge), ''))

    def test_build_task_refuses_rather_than_reclassifies(self):
        allocator, _ = router_data.modules()
        for old_profile in (OLD, MISSING_FLAGS, MISSING_DEMAND):
            with self.subTest(profile=old_profile), \
                    mock.patch.object(allocator, "infer_task_profile", create=True) as infer, \
                    self.assertRaises(router_data.UnreplayableProfile):
                router_data.build_task("open the GUI and click the button", 1.0, profile=old_profile)
            infer.assert_not_called()

    def test_a_row_that_answered_still_replays(self):
        allocator, _ = router_data.modules()
        with mock.patch.object(router_data, "plan_task", side_effect=lambda task: {"choice": "x", "task": task}) as plan, \
                mock.patch.object(allocator, "infer_task_profile", create=True) as infer:
            result = router_data.replay(row_of(CURRENT))
        infer.assert_not_called()
        plan.assert_called_once()
        self.assertEqual(result["theatre_source"], "recomputed")
        self.assertEqual(result["task"]["profile"]["primary_level"], 3)

    def test_a_row_with_a_saved_snapshot_is_shown_as_saved(self):
        with mock.patch.object(router_data, "snapshot_result", return_value={"choice": "saved", "theatre_source": "snapshot"}):
            self.assertEqual(router_data.replay(row_of(OLD))["choice"], "saved")
            self.assertFalse(router_data.ledger_summary(row_of(OLD))["unreplayable"])

    @pytest.mark.slow
    def test_the_panel_says_so_and_plays_nothing(self):
        import tk_test_support
        tk_test_support.require_pillow()
        import router_window
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, "run"), mock.patch.object(router_window.Panel, "prefill"), \
                mock.patch.object(router_window.theme, "set_window_icon"):
            panel = router_window.Panel(root, "scoring")
        with mock.patch.object(panel.theatre, "play") as play:
            panel.plan_loaded(router_data.replay(row_of(OLD)))
        play.assert_not_called()
        self.assertEqual(panel.status.get(), router_data.UNREPLAYABLE_NOTE)
        self.assertEqual(panel.breakdown.get_children(), ())


class TrayRouterSourceTests(unittest.TestCase):
    def test_the_suite_runs_this_checkout_not_the_installed_router(self):
        """The whole suite imported route_judge from ~/.codex, which hid a failing fixture from every full run."""
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(os.environ.get("CODEX_HOME"), str(root))
        allocator, route_judge = router_data.modules()
        for module in (allocator, route_judge):
            self.assertTrue(Path(module.__file__).resolve().is_relative_to(root), module.__file__)


if __name__ == "__main__":
    unittest.main()
