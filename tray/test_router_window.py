import contextlib
import json
import math
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/agent-compass/scripts'))

import allocator
import account_fleet
import axis_scores
import decision_ledger
import env_vars
import host_policy
import ledger_snapshot
import provider_inventory
import quota_economy
import quota_pools
import scorer_client
import task_intake
import usage_reading
import worker_sessions
from tk_test_support import desktop_test, require_tk, import_theatre_without_user_diagnostics
require_tk()
from tk_test_support import require_pillow
require_pillow()
decision_theatre = import_theatre_without_user_diagnostics()
from datetime import timedelta
import radar_chart
import router_data
from router_test_support import profile

CATALOG_JSON = Path(__file__).resolve().parents[1] / "skills" / "agent-compass" / "references" / "accounts.json"


class ScoreDimensionTests(unittest.TestCase):
    def test_four_categories_and_the_economy_axis(self):
        values = radar_chart.score_dimensions({"share_creativity": 0.3, "share_coding": 0.7, "share_aesthetics": 0.0,
                                               "share_tool_operation": 0.2, "opportunity_cost": 0.2, "boost": 0.05})
        self.assertEqual((values["creativity"], values["coding"], values["aesthetics"],
                          values["tool_operation"]), (0.3, 0.7, 0.0, 0.2))
        self.assertAlmostEqual(values["economy"], 1.0 - 0.2 + 0.05)

    def test_everything_is_clamped_and_a_missing_category_is_zero(self):
        self.assertEqual(radar_chart.score_dimensions({})["economy"], 1.0)
        self.assertEqual(radar_chart.score_dimensions({})["creativity"], 0.0)
        self.assertEqual(radar_chart.score_dimensions({"opportunity_cost": 2})["economy"], 0)
        self.assertEqual(radar_chart.score_dimensions({"boost": 2})["economy"], 1)
        self.assertEqual(radar_chart.clamp(float("nan")), 0.0)
        self.assertEqual(radar_chart.clamp("x"), 0.0)

    def test_raw_terms_for_the_hover_text(self):
        raw = radar_chart.score_raw({"tool_operation": -0.5, "share_tool_operation": 0.8,
                                     "opportunity_cost": 0.08, "boost": 0.35, "fit": 1.0})
        self.assertEqual(raw["tool_operation"], {"tool_operation": -0.5, "share_tool_operation": 0.8})
        self.assertEqual(raw["creativity"], {})
        self.assertEqual(raw["economy"], {"opportunity_cost": 0.08, "boost": 0.35})
        # a level-3 category also names its credit above the anchor and the ceiling; the spoke value is untouched
        components = {"creativity": 0.3, "share_creativity": 1.0}
        headroom = {"creativity": {"above_anchor": 0.3, "ceiling": 0.5, "model": "best-model"}}
        raw3 = radar_chart.score_raw(components, headroom)
        self.assertEqual(raw3["creativity"]["above_anchor"], "+0.300")
        self.assertEqual(raw3["creativity"]["ceiling"], "+0.500 (best-model)")
        self.assertEqual(radar_chart.score_dimensions(components)["creativity"], 1.0)


class DnaDimensionTests(unittest.TestCase):
    def test_model_table_carries_cited_prices_only_and_the_economy_is_relative_to_the_dearest(self):
        from types import SimpleNamespace
        models = {'priced': {'usd_per_hour': 15}, 'free': {'usd_per_hour': 0}, 'dear': {'usd_per_hour': 30}, 'unpriced': {}}
        fake = SimpleNamespace(REFERENCES=Path('unused'), load_accounts=lambda *_, **__: {'models': models},
                               five_axis_overlay=lambda accounts: accounts,
                               models_table=lambda accounts: accounts['models'])
        with tempfile.TemporaryDirectory() as directory,                 mock.patch.object(router_data, 'modules', return_value=(fake, None)),                 mock.patch.object(account_fleet, 'REFERENCES', fake.REFERENCES),                 mock.patch.object(account_fleet, 'load_accounts', fake.load_accounts),                 mock.patch.object(account_fleet, 'models_table', fake.models_table),                 mock.patch.object(axis_scores, 'five_axis_overlay', fake.five_axis_overlay),                 mock.patch.object(router_data, 'STATE_DIR', Path(directory)), \
                mock.patch.object(router_data, '_public_accounts', return_value={'models': models}):
            table = router_data.model_table()
            series, _ = router_data.dna_series(table, 'priced', 'unpriced')
        self.assertNotIn('usd_per_hour', table['unpriced'])
        self.assertEqual([s['values']['economy'] for s in series], [.5, 0])
        self.assertEqual([radar_chart.dna_dimensions(table[name], 30)['economy'] for name in models], [.5, 1, 0, 0])

    def test_model_dna_from_category_shares_and_price(self):
        info = {"five_axis": {"scores": {"creativity": -1.2, "coding": -0.1, "aesthetics": -0.3, "tool_operation": -1.0},
                              "shares": {"creativity": 0.62, "coding": 0.98, "aesthetics": 0.92, "tool_operation": 0.55},
                              "tier": {"value": 3.2}}, "usd_per_hour": 15}
        self.assertEqual(radar_chart.dna_dimensions(info, 30), {
            "creativity": 0.62, "coding": 0.98, "aesthetics": 0.92, "tool_operation": 0.55, "economy": .5})
        raw = radar_chart.dna_raw(info)
        self.assertEqual(raw["tool_operation"], {"tool_operation": -1.0, "share_tool_operation": .55, "tier": 3.2})
        self.assertEqual(raw["economy"], {"usd_per_hour": 15})

    def test_a_model_without_data_has_zero_everywhere_never_a_neutral_default(self):
        self.assertEqual(set(radar_chart.dna_dimensions({}, 30).values()), {0.0})
        self.assertEqual(radar_chart.dna_dimensions({"usd_per_hour": 15}, None)["economy"], 0.0)

    def test_estimated_categories_carry_their_provenance(self):
        estimates = {"creativity.creative_writing": {"method": "sibling_shift", "base_model": "claude-opus-5-5",
                                                     "base_value": 0.0, "shift": -0.2, "tier": 4.1, "base_tier": 4.6},
                     "tool_operation.image_recognition": {"method": "tier_fit", "tier": 3.0, "r": 0.8, "n": 20}}
        notes = radar_chart.dna_estimated({"five_axis": {"estimates": estimates}})
        self.assertEqual(set(notes), {"creativity", "tool_operation"})
        self.assertIn("claude-opus-5-5", notes["creativity"])
        self.assertTrue(all(x in notes["tool_operation"] for x in ("3", "0.8", "20")))
        self.assertEqual(radar_chart.dna_estimated({"five_axis": {"estimates": {}}}), {})

    def test_an_estimate_note_is_read_from_the_cells_own_fields_and_never_prints_none(self):
        """Rule (radar_chart.estimate_text): each method is described from the fields its own cell records; a between cell
        names its planner, implementer and share; a field a cell lacks is left out, so no note over the shipped estimates
        prints None."""
        between = {"method": "between", "share": 0.25, "at_effort": "high", "planner": {"model": "plan-x", "value": 0.1},
                   "implementer": {"model": "impl-y", "value": -1.0}}
        note = radar_chart.estimate_note({"coding.faithfulness": between}, "coding")
        self.assertTrue(all(x in note for x in ("plan-x", "impl-y", "0.25")), note)
        for est in ({"method": "tier_fit", "tier": 3.0}, {"method": "sibling_shift", "base_model": "b"}, {"method": "x"}, {}):
            self.assertNotIn("None", radar_chart.estimate_text(est), est)
        rows = json.loads((account_fleet.REFERENCES / "five-axis-scores.json").read_text(encoding="utf-8-sig"))["models"]
        estimates = [cell["estimate"] for r in rows.values() for ax in r["axes"].values()
                     for cell in (ax.get("facets") or {}).values() if cell.get("estimate")]
        self.assertTrue(estimates)
        for est in estimates:
            self.assertNotIn("None", radar_chart.estimate_text(est), est.get("method"))

    def test_axis_keys_are_the_four_categories_and_the_economy(self):
        expected = ["creativity", "coding", "aesthetics", "tool_operation", "economy"]
        self.assertEqual([key for key, _, _ in radar_chart.SCORE_AXES], expected)
        self.assertEqual([key for key, _, _ in radar_chart.DNA_AXES], expected)
        for result in (radar_chart.score_dimensions({}), radar_chart.score_raw({}),
                       radar_chart.dna_dimensions({}), radar_chart.dna_raw({})):
            self.assertEqual(list(result), expected)

    def test_real_model_table_values_stay_in_range(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(router_data, 'STATE_DIR', Path(directory)):
            models = router_data.model_table()
        self.assertTrue(models)
        ceiling = max((m["usd_per_hour"] for m in models.values() if m.get("usd_per_hour") is not None), default=None)
        for name, info in models.items():
            for value in radar_chart.dna_dimensions(info, ceiling).values():
                self.assertTrue(0 <= value <= 1, name)
        self.assertTrue(any(radar_chart.dna_dimensions(info, ceiling)["creativity"] > 0 for info in models.values()))


@pytest.mark.slow
class GeometryTests(unittest.TestCase):
    def test_first_axis_points_up_and_axes_go_clockwise(self):
        x, y = radar_chart.point(100, 100, 50, 0, 5)
        self.assertAlmostEqual((x, y), (100, 50))
        x1, _ = radar_chart.point(100, 100, 50, 1, 5)
        self.assertGreater(x1, 100)

    def test_ring_is_a_regular_pentagon(self):
        points = radar_chart.ring(0, 0, 10)
        sides = [math.dist(points[i], points[(i + 1) % 5]) for i in range(5)]
        self.assertTrue(all(abs(side - sides[0]) < 1e-9 for side in sides))
        self.assertAlmostEqual(sides[0], 2 * 10 * math.sin(math.pi / 5))

    def test_polygon_scales_each_vertex_by_its_clamped_value(self):
        points = radar_chart.polygon([1.0, 0.5, 0.0, 2.0, -1], 0, 0, 100)
        distances = [math.hypot(x, y) for x, y in points]
        for got, want in zip(distances, (100, 50, 0, 100, 0)):
            self.assertAlmostEqual(got, want)

    def test_canvas_labels_and_value_pills_fit_inside_bounds_in_zh_and_en(self):
        import i18n
        import tk_test_support
        import ui_theme

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        chart = radar_chart.RadarChartCanvas(root, size=ui_theme.px(195))
        self.addCleanup(chart.canvas.destroy)
        series = [{"label": "DeepSeek Flash · Adjusted", "values": {k: 0.55 for k, _, _ in radar_chart.DNA_AXES}},
                  {"label": "Saved", "values": {k: 0.45 for k, _, _ in radar_chart.DNA_AXES}}]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(router_data, "STATE_DIR", Path(directory)):
            for lang in ("zh", "en"):
                i18n.set_language(lang)
                chart.show(radar_chart.DNA_AXES, series)
                x0, y0, x1, y1 = chart.canvas.bbox("all")
                self.assertGreaterEqual(x0, 0, lang)
                self.assertGreaterEqual(y0, 0, lang)
                self.assertLessEqual(x1, int(chart.canvas["width"]), lang)
                self.assertLessEqual(y1, int(chart.canvas["height"]), lang)


def candidate(cid, model, score, excluded=(), **components):
    return {"id": cid, "bundle": {"model": model, "account": "a", "effort": "high"}, "score": score,
            "excluded": list(excluded), "components": {"fit": 0.8, "creativity": 0.0, "coding": 0.0, "aesthetics": 0.0,
                                                       "tool_operation": 0.0, "share_creativity": 0.8, "share_coding": 0.7,
                                                       "share_aesthetics": 0.6, "share_tool_operation": 0.5,
                                                       "opportunity_cost": 0.01, **components}}


PLAN = {"choice": "opus", "decision": {"margin": 0.05},
        "ranking": [candidate("opus", "claude-opus-5-5", 0.5, boost=0.2), candidate("opus_x", "claude-opus-5-5", 0.48),
                    candidate("sol", "gpt-6.1-sol", 0.45, boost=0.1),
                    candidate("flash", "gemini-3.8-flash-high", None, excluded=["below ability floor"])]}


class ResultOverviewTests(unittest.TestCase):
    """panel_scoring.result_overview: what the routing-result card says for each kind of decision."""

    def overview(self, result, ledger_row=None):
        import panel_scoring
        return panel_scoring.result_overview(result, router_data.decision_pair(result), ledger_row)

    def test_a_decision_names_its_winner_lead_window_and_what_changed_the_price_or_the_start(self):
        first = {**PLAN["ranking"][0], "capacity": {"window": "week", "remaining": 62.4}, "expected_pct": 3.21}
        result = {**PLAN, "theatre_source": "recomputed", "task": {"objective": "fix\n the  lock"},
                  "decision": {"reason": "full reason; and more", "start_after_hours": 1.5, "warnings": ["w1", "w2"],
                               "fast_reason": "fast pays", "better_if_waiting": {"bundle": "sol", "hours": 2}},
                  "ranking": [first, *PLAN["ranking"][1:]], "ranking_omitted": {"eligible": 2, "excluded": 12}}
        view = self.overview(result)
        self.assertEqual((view["badge_text"], view["badge_kind"], view["score_text"]), ("胜出", "ok", "0.500 · 领先次选 0.050"))
        self.assertEqual(view["detail"], "week 剩 62% · 本单 ~3.2% · 成本 0.010 · 加成 +0.20 · 延迟 1.5h · 2 项提醒")
        self.assertTrue(view["task_meta"].endswith(" · 重算"))
        self.assertEqual([view[k] for k in ("eligible_count", "blocked_count", "omitted_eligible", "omitted_excluded")], [3, 1, 2, 12])
        lines = view["tooltip"].splitlines()
        self.assertEqual(lines[0], "fix the lock")
        for line in ("ID  opus · sol", "full reason; and more", "w1", "w2", "fast pays", "等待 2h 后更优：sol"):
            self.assertIn(line, lines)

    def test_a_missing_capacity_window_is_read_from_the_quota_line_then_the_reason(self):
        first = {**PLAN["ranking"][0], "quota_line": {"window": "claude-a"}}
        result = {**PLAN, "ranking": [first, *PLAN["ranking"][1:]],
                  "quota_line": {"windows": {"claude-a": {"label": "Claude A", "capacity_usd": 400, "used_usd": 240}}}}
        self.assertTrue(self.overview(result)["detail"].startswith("Claude A 剩 40% · "))
        first["quota_line"] = None
        first["economy"] = {"binding_window": "week"}
        self.assertTrue(self.overview(result)["detail"].startswith("week · "))
        self.assertTrue(self.overview({**PLAN, "decision": {"reason": "opus scored; rest"}})["detail"].startswith("opus scored · "))

    def test_the_score_says_tied_or_leading_and_never_a_negative_lead(self):
        def score(own, rival=None):
            ranking = [candidate("a", "claude-opus-5-5", own)] + ([candidate("b", "gpt-6.1-sol", rival)] if rival is not None else [])
            return self.overview({"choice": "a", "ranking": ranking})["score_text"]
        self.assertEqual([score(.5, .5), score(.5), score(.5, .6), score(.5, .4998)],
                         ["0.500 · 并列", "0.500", "0.500", "0.500 · 领先次选 0.0002"])

    def test_a_winner_scored_below_the_runner_up_is_behind_it(self):
        import i18n
        import panel_scoring
        result = {"choice": "a", "ranking": [candidate("a", "m1", .5), candidate("b", "m2", .6)]}
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(router_data, "STATE_DIR", directory):
            for lang, wanted, wrong in (("zh", "低 0.1000", "领先"), ("en", "behind 0.1000", "lead")):
                i18n.set_language(lang)
                rows, _ = panel_scoring.verdict_summary(result, router_data.decision_pair(result))
                self.assertTrue(rows[1][1].endswith(wanted), rows[1])
                tooltip = self.overview(result)["tooltip"]
                self.assertIn(wanted, tooltip)
                self.assertNotIn(wrong, tooltip)

    def test_a_record_without_a_ranking_shows_its_note_and_a_named_route_its_bundle(self):
        named = {"stage": "record", "source": "constraint_record", "constraint": "user_override", "choice": "constraint",
                 "objective": "review the change", "bundle": {"bundle_id": "x", "model": "unlisted-model", "effort": "medium"}}
        view = self.overview(router_data.replay(named), named)
        self.assertEqual((view["badge_text"], view["badge_kind"], view["task_meta"]), ("点名", "info", "点名"))
        self.assertEqual(view["headline"], "unlisted-model · 中")
        self.assertIn("user_override", view["detail"])
        self.assertTrue(view["tooltip"].startswith("review the change"))
        stale = {"choice": None, "ranking": [], "theatre_source": "unreplayable", "replay_note": "no profile"}
        view = self.overview(stale, {"choice": "old_bundle"})
        self.assertEqual([view[k] for k in ("badge_text", "badge_kind", "headline", "detail")], ["无法重放", "warn", "old_bundle", "no profile"])

    def test_an_unscored_an_unroutable_and_an_empty_decision_say_so(self):
        view = self.overview({"status": "blocked", "error": "scorer_unavailable", "choice": "none", "ranking": [],
                              "scorer": {"fallback_detail": "timed out"}})
        self.assertEqual((view["badge_text"], view["badge_kind"], view["detail"]), ("未完成评分", "error", "timed out"))
        view = self.overview({"choice": "none", "ranking": PLAN["ranking"][3:], "decision": {"reason": "No eligible bundle."}})
        self.assertEqual((view["badge_text"], view["badge_kind"], view["detail"], view["blocked_count"]),
                         ("无可用候选", "error", "No eligible bundle.", 1))
        self.assertEqual(self.overview({"choice": "none", "ranking": []})["detail"], "没有可用候选")
        view = self.overview({})
        self.assertEqual((view["badge_text"], view["badge_kind"], view["detail"], view["tooltip"]), ("待选择", "idle", "暂无路由决策记录", ""))


@pytest.mark.slow
class DecisionBindingTests(unittest.TestCase):
    def test_theatre_and_static_strip_integrate_without_showing_a_window(self):
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.Panel, 'prefill'), \
                mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'scoring')
            panel.plan_loaded(PLAN)
            self.assertEqual(panel.theatre.scene.winner.id,'opus')
            self.assertTrue(panel.verdict_strip.canvas.grid_info())
            # The film has the card to itself; the pickers and the pair's legend belong to the static radar.
            self.assertEqual((panel.verdict_box.winfo_manager(), panel.radar_meta.winfo_manager()), ("", ""))
            self.assertIn('Opus 5.5',panel.verdict.get())
            panel.theatre_enabled.set(False)
            panel.toggle_theatre()
            self.assertEqual(panel.theatre.elapsed,decision_theatre.DURATION)
            panel.render_radar()
            self.assertTrue(panel.radar.canvas.pack_info())
            self.assertEqual((panel.verdict_box.winfo_manager(), panel.radar_meta.winfo_manager()), ("pack", "pack"))
            self.assertEqual(panel.theatre.canvas.winfo_manager(), "")

    def test_a_quota_record_the_view_cannot_read_does_not_stop_the_decision_from_loading(self):
        import router_window
        import panel_scoring
        import panel_widgets
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        window = {"label": "Claude", "capacity_usd": "n/a", "used_usd": "?", "elapsed_hours": 166, "reset_in_hours": 2}
        ranking = [{**row, "quota_line": {"window": "claude", "hours": "two", "spend_usd": "?"}} for row in PLAN["ranking"][:3]]
        loaded = lambda panel: (panel.theatre.scene.winner.id, bool(panel.breakdown_rows), 'Opus 5.5' in panel.verdict.get())
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.Panel, 'prefill'), \
                mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'scoring')
            # Fields of another type are read one by one: the window is left out and nothing is raised.
            with mock.patch.object(panel_widgets, "log_error") as logged:
                panel.plan_loaded({**PLAN, "ranking": ranking, "quota_line": {"windows": {"claude": window}}})
            logged.assert_not_called()
            self.assertEqual((panel.quota_line.data["windows"], panel.quota_line.data["dropped"]), ([], ["claude"]))
            self.assertEqual(loaded(panel), ('opus', True, True))
            # Whatever else goes wrong inside the quota view stays there: it is logged, and the film, the
            # candidates and the verdict of the decision load as usual.
            panel.breakdown_rows = []
            with mock.patch.object(panel_scoring.quota_line, "model", side_effect=ValueError("boom")), \
                    mock.patch.object(panel_widgets, "log_error") as logged:
                panel.plan_loaded({**PLAN, "quota_line": {"windows": {"claude": {**window, "used_usd": 240}}}})
            logged.assert_called_once()
            self.assertIsInstance(panel.quota_line.error, ValueError)
            self.assertIsNone(panel.quota_line.data)
            self.assertEqual(loaded(panel), ('opus', True, True))
            panel.plan_loaded(PLAN)
            self.assertIsNone(panel.quota_line.error)

    def test_quota_line_tab_shows_the_loaded_decision_and_follows_the_film(self):
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        window = {"label": "Claude", "capacity_usd": 400, "used_usd": 240, "elapsed_hours": 166, "reset_in_hours": 2}
        ranking = [{**row, "quota_line": {"window": "claude", "hours": 2, "spend_usd": 40, "over_line_usd": 0}}
                   for row in PLAN["ranking"][:3]]
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.Panel, 'prefill'),                 mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'scoring')
            panel.plan_loaded(PLAN)
            # A decision recorded without quota-line fields shows the empty state, never invented numbers.
            self.assertIsNone(panel.quota_line.data)
            self.assertEqual(panel.theatre.on_frame, panel.quota_line.follow)
            panel.show_list("quota")
            self.assertTrue(panel.quota_frame.pack_info())
            self.assertEqual(panel.list_switch.value, "quota")
            # The three views take turns in the result card; the recent decisions stay visible above it.
            frames = {"breakdown": panel.breakdown_frame, "blocked": panel.blocked_frame, "quota": panel.quota_frame}
            for shown_view in ("breakdown", "blocked", "quota"):
                panel.show_list(shown_view)
                self.assertTrue(panel.ledger_frame.pack_info())
                self.assertEqual([name for name, frame in frames.items() if frame.winfo_manager()], [shown_view])
            for removed in ("simulate_button", "objective", "preset"):
                self.assertFalse(hasattr(panel, removed), removed)
            panel.plan_loaded({**PLAN, "ranking": ranking, "quota_line": {"windows": {"claude": window}}})
            self.assertEqual([item["key"] for item in panel.quota_line.data["windows"]], ["claude"])
            self.assertEqual(panel.quota_line.data["winner"]["window"], "claude")
            # The film's clock reaches the view on every frame it draws, and stopping the film settles it.
            panel.theatre.elapsed = 3.0
            panel.theatre.draw()
            self.assertEqual(panel.quota_line.story, decision_theatre.story_time(3.0))
            panel.render_radar()
            self.assertEqual(panel.quota_line.story, decision_theatre.DURATION)
            # Hover: the mark under the pointer in words, else how to read the picture. A click replays.
            for sequence in ("<Motion>", "<Leave>", "<Button-1>"):
                self.assertTrue(panel.quota_line.canvas.bind(sequence))
            bound, tips = {}, iter(["", "Claude: $240", "Claude: $240", ""])
            view = SimpleNamespace(canvas=SimpleNamespace(bind=lambda sequence, handler, add=None: bound.update({sequence: handler})),
                                   tip_at=lambda x, y: next(tips))
            shown = []
            with mock.patch.object(panel, "attach_tooltip", return_value=(lambda event: shown.append(view.canvas._tooltip_text),
                                                                          lambda: shown.append(None))):
                panel.attach_quota_tooltip(view, "legend")
            for _ in range(4):
                bound["<Motion>"](SimpleNamespace(x=5, y=5, x_root=5, y_root=5))
            # Shown again only when the text under the pointer changes.
            self.assertEqual([text for text in shown if text], ["legend", "Claude: $240", "legend"])
            with mock.patch.object(panel, "replay_theatre") as replay:
                bound["<Button-1>"](None)
                replay.assert_called_once_with()

    def test_result_card_follows_the_loaded_decision(self):
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.Panel, 'prefill'), \
                mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'scoring')
            tab = lambda name: panel.list_switch.buttons[name].cget("text")
            self.assertEqual((panel.result_detail.cget("text"), tab("breakdown"), tab("blocked")),
                             ("暂无路由决策记录", "候选", "已拦截"))
            panel.plan_loaded({**PLAN, "ranking_omitted": {"eligible": 2, "excluded": 12}})
            self.assertEqual((tab("breakdown"), tab("blocked"), panel.result_omitted.cget("text")), ("候选 3", "已拦截 1", "另略 14 条"))
            self.assertTrue(panel.result_omitted.winfo_manager())
            # The gap column: the winner, then each score minus the winner's; an arrow marks a boost.
            self.assertEqual([panel.breakdown.item(i, "values")[4] for i in panel.breakdown.get_children()],
                             ["胜出 ↑", "-0.020", "-0.050 ↑"])
            # An eligible row becomes the comparison; the winner's row goes back to the automatic runner-up.
            panel.breakdown.selection_set("1")
            panel.pick_from_breakdown()
            self.assertEqual(panel.picked(panel.pick_b), "opus_x")
            panel.breakdown.selection_set("0")
            panel.pick_from_breakdown()
            self.assertIsNone(panel.picked(panel.pick_b))
            panel.blocked_table.selection_set("3")
            panel.pick_from_blocked()
            self.assertIn("below ability floor", panel.status.get())
            self.assertEqual(panel.blocked_row_tip("3"), "flash · a\nbelow ability floor")
            # A decision without a ranking leaves nothing of the one before it.
            panel.plan_loaded({"choice": None, "ranking": [], "theatre_source": "unreplayable", "replay_note": "no profile"})
            self.assertEqual((panel.breakdown.get_children(), panel.blocked_table.get_children()), ((), ()))
            self.assertEqual((tab("breakdown"), tab("blocked"), panel.result_omitted.winfo_manager()), ("候选 0", "已拦截 0", ""))
            self.assertEqual((panel.result_detail.cget("text"), panel.verdict.get()), ("no profile", "no profile"))
            self.assertEqual(panel.theatre.canvas.winfo_manager(), "")

    @contextlib.contextmanager
    def compass(self):
        """A Decision Compass page whose background jobs are held; yields the panel and the mocked `run`."""
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, 'prefill'), mock.patch.object(router_window.theme, 'set_window_icon'), \
                mock.patch.object(router_window.Panel, 'run') as submit:
            yield router_window.Panel(root, 'scoring'), submit

    def test_deselecting_cancels_the_initial_auto_replay_too(self):
        with self.compass() as (panel, submit):
            panel.ledger_loaded([dict(PLAN, objective='first'), dict(PLAN, objective='second')])
            work, finish = submit.call_args.args
            auto = work()
            self.assertIsNotNone(auto)
            panel.ledger_table.selection_set('1')
            panel.replay_selected()
            panel.ledger_table.selection_set(())
            panel.replay_selected()
            finish(auto)
            self.assertFalse(panel.ledger_table.selection())
            self.assertFalse(panel.plan_result)

    def test_only_the_latest_replay_lands_and_brings_its_own_row(self):
        with self.compass() as (panel, submit):
            rows = panel.ledger_rows = [{"objective": "a  long\nobjective"}, {"objective": "second"}]
            for index in range(2):
                panel.ledger_table.insert("", "end", iid=str(index))
            self.assertEqual(panel.ledger_row_tip("0"), "a long objective\n— · —")

            def pick(*iids):
                panel.ledger_table.selection_set(iids)
                submit.reset_mock()
                panel.replay_selected()
                return submit.call_args.args[1] if submit.called else None
            named = {"choice": None, "ranking": [], "theatre_source": "unreplayable", "replay_note": "stale"}
            # A, B, then A again: the newest answer lands first and neither older one replaces it, not even A's own.
            finish = [pick("0"), pick("1"), pick("0")]
            self.assertIsNone(getattr(panel, "_applied_ledger_row", None))   # nothing is applied before it arrives
            finish[2](PLAN)
            finish[1](named)
            finish[0](named)
            self.assertIs(panel.plan_result, PLAN)
            self.assertIs(panel._applied_ledger_row, rows[0])
            self.assertTrue(panel.result_badge._tooltip_text.startswith("a long objective\n"))
            # No selection, or a result loaded directly, drops the replay in flight.
            pending = pick("1")
            pick()
            pending(named)
            self.assertIs(panel.plan_result, PLAN)
            pending = pick("1")
            panel.plan_loaded(PLAN)
            pending(named)
            self.assertIs(panel.plan_result, PLAN)
            # That direct result has no row, so nothing of the earlier one is shown with it.
            self.assertIsNone(panel._applied_ledger_row)
            self.assertNotIn("objective", panel.result_badge._tooltip_text)

    def test_a_named_route_plays_nothing_and_keeps_its_note_through_a_language_change(self):
        named = {"stage": "record", "source": "constraint_record", "constraint": "user_override", "choice": "constraint",
                 "objective": "review", "bundle": {"bundle_id": "x", "model": "unlisted-model", "effort": "medium"}}
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(router_data, "STATE_DIR", directory), self.compass() as (panel, _):
            self.assertEqual(str(panel.replay_button["state"]), "disabled")
            panel.plan_loaded(PLAN)
            self.assertEqual(str(panel.replay_button["state"]), "normal")
            canvas = panel.quota_line.canvas
            canvas.winfo_id()    # a window that was never shown exists, and takes events, only once its id is asked for

            def click():
                canvas.event_generate("<Button-1>", x=5, y=5)
            with mock.patch.object(panel.theatre, "play") as play:
                click()
            play.assert_called_once()    # the click reaches the page, so its silence below means something
            panel.plan_loaded(router_data.replay(named), ledger_row=named)
            self.assertEqual(str(panel.replay_button["state"]), "disabled")
            with mock.patch.object(panel.theatre, "play") as play:
                panel.replay_theatre()
                click()
            play.assert_not_called()
            self.assertEqual((panel.verdict_box.winfo_manager(), panel.theatre.canvas.winfo_manager()), ("pack", ""))
            self.assertIn("user_override", panel.verdict.get())
            panel.change_language("en")
            self.assertIs(panel._applied_ledger_row, named)
            self.assertEqual((panel.result_badge.cget("text").strip(), panel.result_headline.cget("text")),
                             ("Named", "unlisted-model · Medium"))

    def test_candidates_without_a_recorded_winner_are_not_given_one(self):
        with self.compass() as (panel, _):
            for choice in (None, "none", "not_listed", "flash"):    # flash is listed, but blocked
                panel.plan_loaded({**PLAN, "choice": choice, "decision": {}})
                self.assertEqual(panel.result_badge.cget("text").strip(), "未记录胜出")
                self.assertEqual((panel.result_headline.cget("text"), panel.result_score.cget("text"), panel.result_detail.cget("text")),
                                 ("—", "", "仅有候选评分，未记录胜出项"))
                self.assertEqual(panel.list_switch.buttons["breakdown"].cget("text"), "候选 3")
                items = [panel.breakdown.item(i) for i in panel.breakdown.get_children()]
                self.assertEqual([item["values"][4] for item in items], ["— ↑", "—", "— ↑"])
                self.assertFalse(any("win" in item["tags"] for item in items))
                self.assertEqual(panel.status.get(), "评分完成：4 个候选，未记录胜出")
                for text in (panel.result_badge._tooltip_text, panel.verdict.get()):
                    self.assertFalse([line for line in text.splitlines() if line.startswith("胜出")])

    def test_static_radar_shows_the_pair_s_values_and_nothing_about_the_task(self):
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        fit = {"creativity": {"demand": 1, "score": -.7, "target": -3.1}, "coding": {"demand": 3, "score": 0.0, "target": 0.0}}
        ranking = [{**row, "five_axis_fit": fit} if row["id"] == "opus" else row for row in PLAN["ranking"]]
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.Panel, 'prefill'), \
                mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'scoring')
            panel.plan_loaded({**PLAN, "ranking": ranking})
            with mock.patch.object(panel.radar, "show") as show:
                panel.render_radar()
            # The axes, the two series and their raw values for the hover text: no need, no cost.
            (axes, series, raw), keywords = show.call_args
            self.assertEqual(keywords, {})
            self.assertEqual(len(series), 2)
            self.assertFalse(hasattr(panel.radar, "need") or hasattr(panel.radar, "cost_axis"))

    def test_model_table_arriving_after_a_decision_fills_an_open_dna_picker(self):
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'scoring')
            panel.plan_loaded(PLAN)
            panel.set_mode('dna')
            panel.models_loaded({'sample': {}})
            self.assertIn('sample', panel.pick_a.cget('values'))

    def test_opening_decision_skips_a_newest_row_that_replays_to_none(self):
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.Panel, 'prefill'), \
                mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'scoring')
        none = {"choice": None, "ranking": PLAN["ranking"]}
        rows = [{"id": "empty"}, {"id": "real"}]
        summary = {"at": "t", "kind_label": "k", "choice_label": "c", "objective": "o"}
        with mock.patch.object(router_data, 'replay', side_effect=lambda row: none if row["id"] == "empty" else PLAN), \
                mock.patch.object(router_data, 'ledger_summary', return_value=summary):
            with mock.patch.object(panel, 'run') as submit:
                panel.ledger_loaded(rows)
            work, done = submit.call_args.args
            self.assertFalse(panel.ledger_table.selection())
            done(work())
        self.assertEqual(panel.ledger_table.selection(), ("1",))
        self.assertIs(panel.plan_result, PLAN)
        self.assertEqual(panel.theatre.scene.winner.id, 'opus')
        self.assertTrue(panel._suppress_next_select)

    def test_breakdown_rows_carry_fit_economy_boost_and_hard_gate_reasons(self):
        rows = {r["id"]: r for r in router_data.candidate_rows(PLAN)}
        self.assertEqual(rows["opus"]["boost"], 0.2)
        self.assertEqual(rows["sol"]["boost"], 0.1)
        self.assertEqual(rows["sol"]["opportunity_cost"], 0.01)
        self.assertNotIn("penalty", rows["sol"])
        self.assertEqual(rows["flash"]["excluded"], ["below ability floor"])

    def test_default_pair_is_winner_and_best_other_model(self):
        pair = router_data.decision_pair(PLAN)
        self.assertEqual([r["id"] for r in pair], ["opus", "sol"])
        series, raw = router_data.decision_series(pair)
        self.assertEqual(series[0]["label"], f"Opus 5.5 · {router_data.display_names.effort_text('high')} · 0.500")
        self.assertEqual(set(series[0]["values"]), {key for key, _, _ in radar_chart.SCORE_AXES})
        self.assertEqual(raw[1]["economy"]["boost"], 0.1)

    def test_a_picked_pair_wins_and_excluded_candidates_cannot_be_picked(self):
        self.assertEqual([r["id"] for r in router_data.decision_pair(PLAN, "sol", "opus_x")], ["sol", "opus_x"])
        self.assertEqual([r["id"] for r in router_data.decision_pair(PLAN, "flash")], ["opus", "sol"])
        self.assertEqual(router_data.decision_pair({"ranking": []}), [])

    def test_dna_series_for_two_models(self):
        models = {"a": {"five_axis": {"shares": {"creativity": 1}}, "usd_per_hour": 0}, "b": {}}
        series, raw = router_data.dna_series(models, "a", "b")
        self.assertEqual([s["label"] for s in series], ["a", "b"])
        self.assertEqual(series[0]["values"]["creativity"], 1.0)
        self.assertEqual(len(router_data.dna_series(models, "a", "missing")[0]), 1)

    def test_dry_run_binds_the_profile_and_never_writes_the_ledger(self):
        fake = mock.Mock()
        fake.load_accounts.return_value = {"scoring": {}}
        fake.dot_may_take.return_value = True
        fake.plan.return_value = PLAN
        router = mock.Mock()
        router.dot_unreachable.return_value = "refused"
        with mock.patch.object(router_data, "modules", return_value=(fake, router)),                 mock.patch.object(scorer_client, "score_task",
                                  return_value=({"primary_level": 2}, {"source": "system_one", "model": "jev-latest"})),                 mock.patch.object(decision_ledger, "read_ledger", return_value=[]),                 mock.patch.object(decision_ledger, "append_ledger") as append_ledger, \
                mock.patch.object(account_fleet, "load_accounts", fake.load_accounts), \
                mock.patch.object(account_fleet, "load_capabilities", fake.load_capabilities), \
                mock.patch.object(task_intake, "task_kind", fake.task_kind), \
                mock.patch.object(task_intake, "dot_may_take", fake.dot_may_take), \
                mock.patch.object(task_intake, "profile_kind", fake.profile_kind), \
                mock.patch.object(task_intake, "profile_difficulty", fake.profile_difficulty):
            result = router_data.simulate("修复竞态", 1.5, local_only=True, needs_visual=False)
        self.assertEqual({k: v for k, v in result.items() if k not in ("task", "scorer")}, PLAN)
        self.assertEqual(result["task"]["objective"], "修复竞态")
        self.assertNotIn("task", PLAN)  # adding replay metadata must not mutate allocator output
        task = fake.plan.call_args.args[0]
        self.assertEqual(task["expected_hours"], 1.5)
        self.assertTrue(task["needs"]["local_only"])
        self.assertTrue(task["needs"]["local_only_reason"])
        self.assertEqual(task["profile"], {"primary_level": 2})
        self.assertEqual(fake.plan.call_args.args[3], ["dot_text"])
        fake.infer_task_profile.assert_not_called()
        append_ledger.assert_not_called()

    def test_replay_reuses_the_recorded_profile_when_valid(self):
        fake = mock.Mock()
        fake.validate_profile.side_effect = lambda p: p
        with mock.patch.object(router_data, "modules", return_value=(fake, mock.Mock())), \
                mock.patch.object(task_intake, "validate_profile", fake.validate_profile), \
                mock.patch.object(router_data, "plan_task", side_effect=lambda task: task):
            task = router_data.replay({"kind": "code_audit", "difficulty": "hard", "hours": 2.0,
                                       "profile": {"primary_level": 3}, "objective": "x"})
        self.assertEqual(task["work_kind"], "code_audit")
        self.assertEqual(task["profile"], {"primary_level": 3})
        fake.infer_task_profile.assert_not_called()

    def test_ledger_summary(self):
        summary = router_data.ledger_summary({"at": "2026-10-26T08:02:08+00:00", "objective": "# Title\n\nbody",
                                              "kind": "live_loop", "choice": "dot_text", "margin": 0.2,
                                              "profile": profile()})
        self.assertEqual(summary["objective"], "Title body")
        self.assertEqual(summary["choice"], "dot_text")

    def test_verdict_summary_is_structured_rows_with_the_reason_kept_for_the_tooltip(self):
        import i18n
        import panel_scoring

        reason = "opus (start) scored 0.5; claude-weekly: 40% left; value/cost exchange 0.012 score per displaced USD"
        plan = {**PLAN, "decision": {"margin": 0.05, "reason": reason,
                                     "task": {"kind": "code_audit", "difficulty": "hard", "hours": 4.0}}}
        plan["ranking"] = [dict(plan["ranking"][0], expected_pct=3.456,
                                capacity={"window": "claude-weekly", "remaining": 40, "step_pct": 3.456}),
                           *plan["ranking"][1:]]
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.object(router_data, "STATE_DIR", Path(directory.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        i18n.set_language("zh")
        rows, tooltip = panel_scoring.verdict_summary(plan, router_data.decision_pair(plan))
        self.assertEqual(rows, [("胜出", "Opus 5.5 · 高  0.500"), ("次选", "Sol 6.1 · 高  0.450 · 领先 0.0500"),
                                ("任务", "代码审查 · 困难 · 4h"),
                                ("额度", "claude-weekly 剩 40% · 本单 ~3.5% · 机会成本 0.010")])
        self.assertEqual(tooltip, reason)
        i18n.set_language("en")
        rows, _ = panel_scoring.verdict_summary(plan, router_data.decision_pair(plan))
        self.assertEqual(rows[1], ("Runner-up", "Sol 6.1 · High  0.450 · lead 0.0500"))
        self.assertEqual(rows[2], ("Task", "Code audit · Hard · 4h"))
        self.assertEqual(rows[3][1], "claude-weekly 40% left · this task ~3.5% · opportunity cost 0.010")

    def test_verdict_summary_marks_ties_and_falls_back_to_a_short_reason(self):
        import i18n
        import panel_scoring

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.object(router_data, "STATE_DIR", Path(directory.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        i18n.set_language("en")
        plan = {"choice": "a", "decision": {"reason": "a (start) scored 0.3; free usage window", "task": {}},
                "ranking": [candidate("a", "m1", 0.3), candidate("b", "m2", 0.3)]}
        rows, _ = panel_scoring.verdict_summary(plan, router_data.decision_pair(plan))
        self.assertEqual(rows[1], ("Runner-up", "m2 · High  0.300 · tied"))
        self.assertEqual(rows[2], ("Task", "— · — · —"))
        self.assertEqual(rows[3], ("Quota", "a (start) scored 0.3"))
        self.assertEqual(panel_scoring.verdict_summary({"decision": {}}, []), ([("", "No eligible candidates")], ""))


class AccountCardTests(unittest.TestCase):
    def cards(self, window, *, pool_members=None, now=None):
        fake = mock.Mock()
        fake.load_accounts.return_value = {"accounts": {"claude-lab": {"windows": {
            "five_hour": {"hours": 5}, "seven_day": {"hours": 168}}}}}
        fake.canonical_window_id.side_effect = lambda spec, wid: wid
        fake.capacity_usd.return_value = None
        fake.host_policy.load_policy.return_value = None
        account_usage = {"status": "fresh", "windows": [window]}
        if pool_members is not None:
            account_usage["pool_members"] = pool_members
        usage = {"accounts": {"claude-lab": account_usage}}
        inventory = mock.Mock()
        inventory.current.return_value = {"accounts": {}}
        inventory.quota_sources.return_value = {}
        patches = [
            mock.patch.object(router_data, "modules", return_value=(fake, mock.Mock())),
            mock.patch.object(usage_reading, "usage_snapshot", return_value=usage),
            mock.patch.object(account_fleet, "load_accounts", fake.load_accounts),
            mock.patch.object(axis_scores, "five_axis_overlay", fake.five_axis_overlay),
            mock.patch.object(host_policy, "load_policy", fake.host_policy.load_policy),
            mock.patch.object(host_policy, "account_allowed", fake.host_policy.account_allowed),
            mock.patch.object(quota_pools, "canonical_window_id", fake.canonical_window_id),
            mock.patch.object(quota_economy, "capacity_usd", fake.capacity_usd),
            mock.patch.dict(sys.modules, {"provider_inventory": inventory}),
            mock.patch.object(router_data.plugins, "load", return_value={}),
            mock.patch.object(router_data, "account_badge", return_value=("", "")),
        ]
        if now is not None:
            patches.append(mock.patch.object(router_data, "now_utc", return_value=now))
        with tempfile.TemporaryDirectory() as directory:
            patches.append(mock.patch.object(router_data, "STATE_DIR", Path(directory)))
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                return router_data.account_cards()[0]["windows"][0]

    def test_a_window_past_its_reset_waits_for_a_new_reading(self):
        window = self.cards({"id": "five_hour", "used_pct": 100, "reset_time_passed": True,
                             "seconds_until_reset": 0, "observed_remaining_pct": 0,
                             "remaining_pct_before_reset": None})
        self.assertEqual((window["remaining_pct"], window["reset_in"], window["stale"]), (None, "已重置", True))

    def test_a_current_window_keeps_its_reading(self):
        window = self.cards({"id": "five_hour", "used_pct": 90, "reset_time_passed": False,
                             "seconds_until_reset": 3600, "observed_remaining_pct": 10,
                             "remaining_pct_before_reset": 10})
        self.assertEqual(window["remaining_pct"], 10)
        self.assertFalse(window["stale"])
        self.assertNotEqual(window["reset_in"], "已重置")

    def test_pool_card_shows_soonest_counted_member_reset_regardless_of_spend(self):
        now = router_data.datetime(2026, 12, 3, 8, 0, tzinfo=router_data.timezone.utc)
        at = lambda hours: (now + timedelta(hours=hours)).isoformat()
        # Even when the high-spend member resets later (routing's pooled_reading reports 72h),
        # the tray card displays the earliest counted member's reset (24h).
        window = self.cards(
            {"id": "seven_day", "used_pct": 40.0, "accounts": 2, "reset_time_passed": False,
             "seconds_until_reset": 72 * 3600, "observed_remaining_pct": 120.0,
             "remaining_pct_before_reset": 120.0},
            pool_members=[
                {"label": "a***@proton.me", "read_at": at(-0.1), "windows": {
                    "seven_day": {"used_pct": 0.0, "resets_at": at(24)}}},
                {"label": "k***@gmail.com", "read_at": at(-0.1), "windows": {
                    "seven_day": {"used_pct": 80.0, "resets_at": at(72)}}},
                {"label": "c***@qq.com", "read_at": at(-0.1), "counted": False, "windows": {
                    "seven_day": {"used_pct": 90.0, "resets_at": at(2)}}},
            ],
            now=now,
        )
        self.assertEqual(window["reset_in"], router_data.countdown(24 * 3600))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.accounts = self.dir / 'fixture-accounts.json'
        shutil.copy(account_fleet.reference_fleet_path(), self.accounts)
        patcher = mock.patch.object(router_data, "STATE_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        policy = self.dir / "host-policy-fixture.json"
        names = list(json.loads(self.accounts.read_text(encoding="utf-8-sig"))["accounts"])
        policy.write_text(json.dumps({"allowed_accounts": names}), encoding="utf-8")
        environment = mock.patch.dict("os.environ", {
            "AGENTCOMPASS_ACCOUNTS_OVERRIDE": str(self.dir / "accounts-override.json"),
            "ROUTER_HOST_POLICY": str(policy),
            "ROUTER_ACCOUNTS_FILE": str(self.accounts),
            "ROUTER_STATE_DIR": str(self.dir),
            "ROUTER_CAPACITY": str(self.dir / 'capacity.json'),
        })
        environment.start()
        self.addCleanup(environment.stop)
        for patcher in (
            mock.patch.object(router_data, 'modules', return_value=(allocator, mock.Mock())),
            mock.patch.object(provider_inventory, 'apply', return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_tuning_is_changed_in_place_backed_up_and_restored_byte_for_byte(self):
        target = self.dir / "accounts.json"
        # Restore writes the shipped defaults, so start from the shipped file for a byte-for-byte round trip.
        shutil.copy(worker_sessions.SHIPPED_ACCOUNTS, target)
        original = target.read_bytes()
        message = router_data.save_tuning({"safety_margin_pct": 7, "short_window_floor_pct": 12}, target)
        self.assertIn("2", message)
        changed = target.read_bytes().splitlines()
        self.assertEqual(sum(a != b for a, b in zip(original.splitlines(), changed)), 2)
        self.assertEqual(router_data.read_tuning(target)["short_window_floor_pct"], 12)
        self.assertEqual(len(list((self.dir / "backups").iterdir())), 1)
        self.assertEqual(router_data.save_tuning({"safety_margin_pct": 7}, target), "参数未变化")
        router_data.restore_tuning(target)
        self.assertEqual(target.read_bytes(), original)

    def test_tuning_rejects_out_of_range_and_unknown_keys(self):
        with self.assertRaises(ValueError):
            router_data.validate_tuning({"safety_margin_pct": 80})
        with self.assertRaises(ValueError):
            router_data.validate_tuning({"no_such_parameter": 0.6})
        with self.assertRaises(ValueError):
            router_data.validate_tuning({"bogus": 1})
        self.assertEqual(router_data.validate_tuning({"rotate_after_carried_tokens": "1500000"}),
                         {"rotate_after_carried_tokens": 1500000})

    def test_host_policy_writes_a_subset_and_removes_the_file_when_everything_is_allowed(self):
        allocator, _ = router_data.modules()
        with mock.patch.object(router_data, "modules", return_value=(allocator, mock.Mock())):
            path = self.dir / "host-policy.json"
            router_data.save_host_policy(["codex", "claude"], ["claude", "codex", "dot"], path)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"allowed_accounts": ["claude", "codex"]})
            router_data.save_host_policy(["claude", "codex", "dot"], ["claude", "codex", "dot"], path)
            self.assertFalse(path.exists())
            router_data.save_host_policy(["claude", "codex", "dot"], ["claude", "codex", "dot"], path,
                                         {"allowed_accounts": ["claude"], "judges": ["codex"]})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["judges"], ["codex"])
            with self.assertRaises(ValueError):
                router_data.save_host_policy([], ["claude"], path)

    def test_auto_discovery_policy_preserves_manual_disable_and_concurrent_new_accounts(self):
        path = self.dir / 'host-policy.json'
        original = {'allowed_accounts': ['codex', 'grok-bot'],
                    'known_accounts': ['codex', 'grok-bot', 'removed-slot'], 'judges': ['codex']}
        # The panel opened before a separate discovery refresh admitted codex-work.
        current = {**original, 'allowed_accounts': [*original['allowed_accounts'], 'codex-work'],
                   'known_accounts': [*original['known_accounts'], 'codex-work']}
        path.write_text(json.dumps(current))
        # Even a dialog opened before migration must retain the on-disk marker.
        router_data.save_host_policy(['codex'], ['codex', 'grok-bot', 'codex-work'], path,
                                     {'allowed_accounts': original['allowed_accounts']})
        saved = json.loads(path.read_text())
        self.assertEqual(saved['allowed_accounts'], ['codex', 'codex-work'])
        self.assertIn('grok-bot', saved['known_accounts'])
        self.assertIn('removed-slot', saved['known_accounts'])
        self.assertEqual(saved['judges'], ['codex'])
        # Selecting every currently shown account must not delete this bounded policy.
        router_data.save_host_policy(['codex', 'grok-bot', 'codex-work'],
                                     ['codex', 'grok-bot', 'codex-work'], path, saved)
        self.assertTrue(path.exists())
        self.assertIn('removed-slot', json.loads(path.read_text())['known_accounts'])

    def test_unrelated_setting_change_does_not_deny_unready_newcomer(self):
        allocator, _ = router_data.modules()
        path = self.dir / 'host-policy.json'
        account_file = self.dir / 'accounts.json'
        account_file.write_text('{"accounts": {}}')
        roster = ['codex', 'grok', 'codex-new', 'claude-lab']

        def change(allowed, account, mode):
            existing = json.loads(path.read_text())
            if mode == 'dialog':
                router_data.save_host_policy(allowed, roster, path, existing)
            else:
                state = {'accounts': roster, 'allowed': set(existing['allowed_accounts']),
                         'path': path, 'policy': existing}
                with mock.patch.object(router_data, 'host_policy_state', return_value=state), \
                     mock.patch.object(router_data, '_user_accounts_path', return_value=account_file):
                    router_data.toggle_account_host(account)

        for mode in ('dialog', 'toggle'):
            with self.subTest(mode=mode), \
                 mock.patch.object(host_policy, 'policy_path', return_value=(path, False)):
                path.write_text(json.dumps({'allowed_accounts': ['codex', 'grok'],
                                            'known_accounts': ['codex', 'grok', 'claude-lab']}))
                change(['codex'], 'grok', mode)
                saved = json.loads(path.read_text())
                self.assertNotIn('codex-new', saved['known_accounts'])
                ready = {'_discovery': {'accounts': {'codex-new': {'status': 'ready'}}},
                         'accounts': {'codex-new': {'verified': True, 'billing': 'subscription',
                                                   'bundles': {'worker': {'provider': 'codex-new'}}}}}
                self.assertEqual(host_policy.sync_discovered(ready)['added'], ['codex-new'])
                change(['codex'], 'codex-new', mode)
                self.assertEqual(host_policy.sync_discovered(ready)['added'], [])
                saved = json.loads(path.read_text())
                self.assertEqual(saved['allowed_accounts'], ['codex'])
                self.assertIn('codex-new', saved['known_accounts'])
                self.assertIn('claude-lab', saved['known_accounts'])

    def test_usage_refresh_asks_the_collector_for_named_accounts_only(self):
        from usage_core import ProviderUsage

        accounts = {'accounts': {}, '_discovery': {'accounts': {
            'team-main': {'family': 'claude'}, 'team-backup': {'family': 'claude'}, 'dot': {'family': 'dot'}}}}
        with mock.patch.object(account_fleet, 'load_accounts', return_value=accounts), \
                mock.patch.object(router_data, "collect_usage_now",
                                  side_effect=lambda names: [ProviderUsage(n, n) for n in names]) as collect:
            self.assertIn("Team Main", router_data.refresh_usage(["team-main", "dot"]))
            collect.assert_called_once_with(["team-main"])
            collect.reset_mock()
            self.assertIn("Team Backup", router_data.refresh_usage(["team-backup", "dot"]))
            collect.assert_called_once_with(["team-backup"])
            self.assertEqual(router_data.refresh_usage(["dot"]), "该账号没有可刷新的额度来源")

    def test_a_refresh_the_user_asks_for_reads_the_antigravity_tier_now(self):
        # 2026-12-07: after the plan became Ultra, the quota and model refresh buttons left the account "Free" until
        # the 12-hour tier lookup came due. Rule: a refresh the user asks for reads the tier at once.
        import antigravity_plan
        accounts = {'accounts': {}, '_discovery': {'accounts': {
            'antigravity': {'family': 'antigravity'}, 'team-main': {'family': 'claude'}}}}
        with mock.patch.object(account_fleet, 'load_accounts', return_value=accounts),                 mock.patch.object(router_data, "collect_usage_now"),                 mock.patch.object(router_data, "harness_model_rows", return_value=[]),                 mock.patch.object(router_data, "_persist_auto_seen"),                 mock.patch('model_catalog.refresh'),                 mock.patch.object(antigravity_plan, 'refresh') as tier:
            router_data.refresh_usage(["team-main"])
            tier.assert_not_called()
            router_data.refresh_usage(["antigravity"])
            self.assertEqual(tier.call_count, 1)
            router_data.refresh_model_catalog()
            self.assertEqual(tier.call_count, 1)
            router_data.refresh_model_catalog(force=True)
            self.assertEqual(tier.call_count, 2)

    def test_countdown(self):
        self.assertEqual(router_data.countdown(90061), "1天1小时")
        self.assertEqual(router_data.countdown(3660), "1小时01分")
        self.assertEqual(router_data.countdown(None), "—")

    def test_save_dot_repo_writes_transfer_repo_json_without_touching_dot_plugin_json(self):
        dot_plugin = router_data.STATE_DIR / "dot-plugin.json"
        dot_plugin.parent.mkdir(parents=True, exist_ok=True)
        dot_plugin.write_text('{"url": "https://keep"}\n', encoding="utf-8")
        msg = router_data.save_dot_repo("owner/dot-transfer")
        self.assertIn("owner/dot-transfer", msg)
        self.assertEqual(router_data.dot_details()["transfer_repo"], "owner/dot-transfer")
        self.assertEqual(
            json.loads((router_data.STATE_DIR / "transfer-repo.json").read_text(encoding="utf-8"))["transfer_repo"],
            "owner/dot-transfer",
        )
        self.assertEqual(json.loads(dot_plugin.read_text(encoding="utf-8")), {"url": "https://keep"})


class WorkerDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.fake = mock.Mock()
        self.fake.load_accounts.return_value = {"scoring": {"rotate_after_carried_tokens": 2000000}}
        self.fake.parse_time.side_effect = lambda v: (
            router_data.datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None)
        self.fake.session_state.side_effect = lambda agent: {"compacted_tokens": 1000, "context_tokens": 500}
        self.fake.worker_historical_tokens.side_effect = lambda s: s["compacted_tokens"] + s["context_tokens"]
        for patcher in (mock.patch.object(account_fleet, "load_accounts", self.fake.load_accounts),
                        mock.patch.object(quota_pools, "parse_time", self.fake.parse_time),
                        mock.patch.object(worker_sessions, "session_state", self.fake.session_state),
                        mock.patch.object(worker_sessions, "worker_historical_tokens", self.fake.worker_historical_tokens)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def iso(self, seconds_ago):
        return (router_data.now_utc() - timedelta(seconds=seconds_ago)).isoformat()

    def dispatch_db(self, rows):
        import sqlite3

        path = self.dir / "dispatch.sqlite3"
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE dispatches (data TEXT)")
        connection.executemany("INSERT INTO dispatches VALUES (?)", [(json.dumps(r),) for r in rows])
        connection.commit()
        connection.close()
        return path

    def agent(self, agent_id, status, seconds_ago, **extra):
        folder = self.dir / "paseo" / "agents" / "ws"
        folder.mkdir(parents=True, exist_ok=True)
        doc = {"id": agent_id, "provider": "claude", "lastStatus": status, "title": f"task {agent_id}",
               "updatedAt": self.iso(seconds_ago), "lastActivityAt": self.iso(seconds_ago),
               "config": {"model": "claude-opus-5-5"}, **extra}
        (folder / f"{agent_id}.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_active_dispatch_rows_and_live_paseo_agents_are_both_listed(self):
        future = (router_data.now_utc() + timedelta(hours=5)).isoformat()
        db = self.dispatch_db([
            {"agent_id": "a-started", "state": "started", "hard_until": future, "started_at": self.iso(60),
             "bundle": {"bundle_id": "opus55_high", "model": "claude-opus-5-5"}, "request": {"title": "from db"}},
            {"agent_id": "b-resumed", "state": "completed", "bundle": {"bundle_id": "sonnet55_high"}},
            {"agent_id": "c-done", "state": "completed"},
            {"agent_id": "d-expired", "state": "started", "hard_until": self.iso(10)}])
        self.agent("b-resumed", "running", 30)                       # completed dispatch, resumed by a prompt
        self.agent("c-done", "idle", 2 * 3600)                       # dispatched, idle within six hours
        self.agent("e-session", "initializing", 5)                   # a session the router never dispatched
        self.agent("f-old", "idle", 9 * 3600, labels={"router.dispatch_id": "f"})
        self.agent("g-archived", "running", 5, archivedAt=self.iso(1))
        self.agent("h-closed", "closed", 60, labels={"router.dispatch_id": "h"})
        with mock.patch.object(router_data, "modules", return_value=(self.fake, mock.Mock())):
            rows = router_data.workers(db, self.dir / "paseo")
        by_id = {r["agent_id"]: r for r in rows}
        self.assertEqual(set(by_id), {"a-started", "b-resumed", "c-done", "e-session"})
        self.assertEqual(by_id["a-started"]["state"], "运行中")
        self.assertEqual(by_id["a-started"]["title"], "from db")
        self.assertEqual(by_id["b-resumed"]["state"], "运行中")
        self.assertEqual(by_id["b-resumed"]["bundle"], "sonnet55_high")
        self.assertEqual(by_id["c-done"]["state"], "近期待命")
        self.assertEqual(by_id["e-session"]["state"], "启动中")
        self.assertEqual(by_id["e-session"]["bundle"], "Claude · Opus 5.5")
        self.assertEqual(by_id["e-session"]["historical_tokens"], 1500)
        self.assertEqual(rows[-1]["agent_id"], "c-done")

    def test_an_explicit_dispatch_db_alone_skips_the_paseo_scan(self):
        db = self.dispatch_db([{"agent_id": "x", "state": "launched"}])
        with mock.patch.object(router_data, "modules", return_value=(self.fake, mock.Mock())), \
                mock.patch.object(router_data, "_paseo_agents", side_effect=AssertionError("scanned")):
            rows = router_data.workers(db)
        self.assertEqual([(r["agent_id"], r["state"]) for r in rows], [("x", "启动中")])


@pytest.mark.slow
class LanguageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        patcher = mock.patch.object(router_data, "STATE_DIR", self.directory)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_invalid_and_external_settings(self):
        import i18n

        path = self.directory / "ui-settings.json"
        self.assertEqual(i18n.get_language(), "zh")
        self.assertFalse(path.exists())
        for value in ('{"language":"xx"}', '[]', '{broken'):
            path.write_text(value, encoding="utf-8")
            self.assertEqual(i18n.get_language(), "zh")
        self.assertEqual(router_data.save_ui_language("en"), "en")
        self.assertEqual(json.loads(path.read_text()), {"language": "en"})
        # Cached lookups do not re-read JSON; an external atomic replacement is noticed.
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("unexpected JSON read")):
            self.assertEqual(i18n.get_language(), "en")
        replacement = self.directory / "replacement.json"
        replacement.write_text('{"language":"zh"}', encoding="utf-8")
        replacement.replace(path)
        self.assertEqual(i18n.get_language(), "zh")
        self.assertEqual(router_data.save_ui_language("invalid"), "zh")
        self.assertEqual(list(self.directory.glob("*.tmp")), [])
        with tempfile.TemporaryDirectory() as other, mock.patch.object(router_data, "STATE_DIR", Path(other)):
            self.assertEqual(i18n.get_language(), "zh")

    def test_dynamic_labels_presets_badges_and_statuses(self):
        import i18n
        import router_window
        import panel_widgets
        import easytier
        import network_status
        import plugins
        import services

        i18n.set_language("en")
        self.assertEqual([p[1] for p in router_window.PAGES],
                         ["Decision Compass", "Quota Monitor", "Hosted Services", "Manage Models",
                          "Local Scores", "Routing Policy", "System Settings"])
        self.assertEqual(radar_chart.DNA_AXES[0][1], "Creativity")
        self.assertEqual([a[1] for a in radar_chart.DNA_AXES[:4]],
                         ["Creativity", "Coding", "Aesthetics", "Tool Operation"])
        self.assertEqual(radar_chart.axis_title(), "Capabilities & Quota")
        self.assertIn("Creativity", radar_chart.SCORE_AXES[0][2])
        self.assertNotIn("divergence", radar_chart.SCORE_AXES[0][2].lower())
        self.assertNotIn("divergence", radar_chart.DNA_AXES[0][2].lower())
        for axes in (radar_chart.SCORE_AXES, radar_chart.DNA_AXES):
            for _, label, formula in axes:
                self.assertFalse(any('\u4e00' <= char <= '\u9fff' for char in label + formula))
        self.assertEqual(router_data.PRESETS[0][0], "Cross-module architecture refactor")
        self.assertEqual(router_data.strategy_preset_key("Save Quota"), "省额度")
        self.assertIn("省额度", router_data.STRATEGY_PRESETS)
        self.assertEqual(router_data.countdown(3600), "1h 00m")
        self.assertEqual(panel_widgets.short_badge("Paused: disabled"), "Paused")
        self.assertEqual(panel_widgets.short_badge("Out of auto routing"), "Out of auto routing")
        self.assertEqual(easytier.label({"state": easytier.RUNNING, "peers": [{"cost": "p2p"}, {"cost": "p2p"}]}),
                         "Running (2 peers)")
        self.assertEqual(network_status.peer_values({"cost": "Local"})[2], "Local")
        self.assertEqual(plugins.PLUGINS[0].description, "Desktop quota floating window")
        with mock.patch.object(services, "dot_ready", return_value=False):
            self.assertEqual(services.dot_label(), "Stopped")
        i18n.set_language("zh")
        self.assertEqual(router_window.PAGES[0][1], "决策罗盘")
        self.assertEqual(radar_chart.DNA_AXES[0][1], "创意")
        self.assertIn("创意", radar_chart.SCORE_AXES[0][2])
        self.assertNotIn("divergence", radar_chart.SCORE_AXES[0][2].lower())
        self.assertEqual(plugins.PLUGINS[0].description, "桌面额度悬浮窗")

    def test_panel_switch_rebuilds_navigation_and_current_settings(self):
        import router_window
        import panel_widgets
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        # No service probes, network calls or workers are needed to test real Tk labels.
        with mock.patch.object(router_window.Panel, "run"), \
                mock.patch.object(router_window.theme, "set_window_icon"), \
                mock.patch.object(panel_widgets, "log_error") as errors:
            panel = router_window.Panel(root, "policy")
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            panel.show_setting("system")
            self.assertEqual(panel.nav["scoring"][2].cget("text"), "决策罗盘")
            panel.language_box.set("English")
            panel.language_box.event_generate("<<ComboboxSelected>>")
            root.update_idletasks()
            self.assertEqual(json.loads((self.directory / "ui-settings.json").read_text()), {"language": "en"})
            self.assertEqual([panel.nav[key][2].cget("text") for key, _, _ in router_window.PAGES],
                             [label for _, label, _ in router_window.PAGES])
            self.assertEqual(panel.current, "system")
            side = panel.nav["system"][0].master
            self.assertEqual([w.cget("text") for w in side.winfo_children() if isinstance(w, panel.tk.Label)],
                             ["Overview", "Settings"])
            # Ask Tk for the natural size (including group gaps) without mapping a desktop window.
            side.pack_propagate(True)
            root.update_idletasks()
            self.assertLessEqual(side.winfo_reqheight(), root.minsize()[1])
            self.assertLessEqual(side.winfo_reqwidth(), int(side.cget("width")))
            self.assertEqual(panel.status.get(), "Language switched to English")
            self.assertIn("Custom OpenAI-compatible endpoint", panel.scorer_type_box.cget("values"))
            panel.change_language("zh")
            root.update_idletasks()
            self.assertEqual(panel.nav["models"][2].cget("text"), "模型管理")
            self.assertEqual(panel.language_box.get(), "简体中文")
            self.assertEqual(panel.status.get(), "已切换界面语言为简体中文")
            # A result from the previous widget generation must not touch destroyed controls.
            stale = mock.Mock()
            panel.busy_jobs = 1
            panel.results.put((panel._generation - 1, stale, "old result", None))
            root.after_cancel(panel._poll_id)
            panel.poll()
            stale.assert_not_called()
            self.assertEqual(panel.busy_jobs, 0)
            errors.assert_not_called()

    def test_english_pages_build_and_radar_redraws_after_switch(self):
        import i18n
        import router_window
        import panel_plugins
        import panel_widgets
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        i18n.set_language("en")
        with mock.patch.object(router_window.Panel, "run"), \
                mock.patch.object(router_window.Panel, "prefill"), \
                mock.patch.object(router_window.theme, "set_window_icon"), \
                mock.patch.object(panel_plugins.plugins, "load", return_value=panel_plugins.plugins.defaults()), \
                mock.patch.object(panel_widgets, "log_error") as errors:
            panel = router_window.Panel(root)
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            panel.models_loaded({'claude-opus-5-5': {'usd_per_hour': 15}, 'gemini-4-argon-high': {}})
            self.assertEqual(panel.mode.get(), 'dna')
            self.assertEqual(len(panel.radar.series), 2)
            self.assertIn('Static price', panel.radar_source.cget('text'))
            panel.plan_loaded(PLAN)
            self.assertEqual(panel.mode.get(), 'score')
            self.assertIn('Quota costs', panel.radar_source.cget('text'))
            # A later catalog refresh must not overwrite the active decision.
            panel.models_loaded(panel.models)
            self.assertEqual(panel.radar.series[0]['label'], 'Opus 5.5 · High · 0.500')
            # Short names in the candidates table and pickers; two identical Opus bundles keep their raw ids.
            labels = [panel.breakdown.item(i, 'values')[0] for i in panel.breakdown.get_children()]
            self.assertEqual(labels, ['opus', 'opus_x', 'Sol 6.1 · High'])
            blocked = [list(panel.blocked_table.item(i, 'values')) for i in panel.blocked_table.get_children()]
            self.assertEqual(blocked, [['Flash 3.8 · High', 'below ability floor']])
            self.assertIn('Sol 6.1 · High', panel.pick_a.cget('values'))
            self.assertEqual(panel.breakdown_row_tip('2'), 'sol · a\nboost +0.10')

            def shown_texts(widget):
                texts = [str(widget.cget('text'))] if 'text' in widget.keys() else []
                if widget.winfo_class() == 'Treeview':
                    texts += [widget.heading(column, 'text') for column in widget['columns']]
                return texts + [text for child in widget.winfo_children() for text in shown_texts(child)]
            texts = shown_texts(panel.pages['scoring'])
            self.assertIn('Routing Result', texts)
            self.assertIn('Blocked 1', texts)
            self.assertEqual([text for text in texts if any('\u4e00' <= char <= '\u9fff' for char in text)], [])
            self.assertNotIn('ledger', panel.status.get())
            self.assertEqual(panel.radar.axes[0][1], "Creativity")
            self.assertEqual(panel.radar_title.cget("text"), "Capabilities & Quota")
            self.assertFalse(hasattr(panel, "mode_switch"))
            for page in ("quota", "plugins"):
                panel.show(page)
            for setting in router_window.SETTINGS:
                panel.show_setting(setting)
                if setting == "strategy":
                    self.assertEqual(set(panel.tuning_vars),
                                     {"safety_margin_pct", "short_window_floor_pct", "rotate_after_carried_tokens"})
            panel.show("scoring")
            panel.change_language("zh")
            panel.render_radar()
            self.assertEqual(panel.radar.axes[0][1], "创意")
            self.assertEqual(panel.radar_title.cget("text"), "能力与额度五维")
            root.update_idletasks()
            errors.assert_not_called()


    def test_page_switches_cover_pages_and_idle_prebuild_builds_the_rest_underneath(self):
        import router_window
        import panel_plugins
        import panel_widgets
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, "run"),                 mock.patch.object(router_window.Panel, "prefill"),                 mock.patch.object(router_window.theme, "set_window_icon"),                 mock.patch.object(panel_plugins.plugins, "load", return_value=panel_plugins.plugins.defaults()),                 mock.patch.object(panel_widgets, "log_error") as errors:
            panel = router_window.Panel(root)
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            self.assertEqual(panel.built, {"scoring"})
            self.assertFalse(panel.prebuild)  # only main() starts it, once the window is on screen
            with mock.patch.object(panel, "schedule_prebuild") as again:
                for _ in range(10):
                    panel.prebuild_next()
            # One page per idle slot, each laid out under the page on screen; then it stops.
            self.assertEqual(panel.built, {key for key, _, _ in router_window.PAGES})
            self.assertEqual(again.call_count, len(panel.pages) - 1)
            self.assertTrue(panel.prebuild_finished)
            self.assertEqual(panel.current, "scoring")
            self.assertTrue(all(panel.pages[key]._page_hidden for key in panel.built - {"scoring"}))
            panel.show("quota")
            panel.show("scoring")
            # Covered, not unmapped: coming back never re-places and re-shows every native window of the page.
            self.assertEqual(panel.pages["quota"].winfo_manager(), "place")
            self.assertTrue(panel.pages["quota"]._page_hidden)
            with mock.patch.object(panel, "load_scores") as scores, mock.patch.object(panel, "load_strategy") as strategy:
                panel.show_setting("scores")
                self.assertIs(panel.page_stack.current, panel.pages["scores"])
                scores.assert_called_once_with()
                strategy.assert_not_called()
                with mock.patch.object(panel.nav["strategy"][0], "focus_set") as focus:
                    panel.step_nav("scores", 1)
                focus.assert_called_once_with()
                self.assertEqual(panel.current, "strategy")
                self.assertEqual([key for key, (row, _, _) in panel.nav.items() if int(row.cget("takefocus"))],
                                 ["strategy"])
                self.assertTrue(panel.pages["scores"]._page_hidden)
                strategy.assert_called_once_with()
                with mock.patch.object(root, "deiconify"), mock.patch.object(root, "lift"), mock.patch.object(root, "focus_force"):
                    panel.hide()
                    panel.reveal()
                # Refresh only the visible editor. A covered editor reads on its next visit.
                self.assertEqual(strategy.call_count, 2)
                scores.assert_called_once_with()
                panel.show_setting("scores")
                self.assertEqual(scores.call_count, 2)
                panel.score_saving = True
                panel.refresh_page("scores")
                self.assertEqual(scores.call_count, 2)  # the write owns its readback and unlock
            errors.assert_not_called()

    def test_a_page_built_underneath_reads_its_data_off_the_ui_thread(self):
        # A covered page can't show empty, so its reads (account files, CLI probes, process scans) must not stall
        # the page on screen; the page in front still fills before it shows.
        import router_window
        import panel_plugins
        import panel_widgets
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, "run") as run, \
                mock.patch.object(router_window.theme, "set_window_icon"), \
                mock.patch.object(panel_plugins.plugins, "load", return_value=panel_plugins.plugins.defaults()), \
                mock.patch.object(panel_widgets, "log_error"):
            with mock.patch.object(router_window.Panel, "prefill"):
                panel = router_window.Panel(root)
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            run.reset_mock()
            with mock.patch.object(panel, "cached_account_cards") as read, \
                    mock.patch.object(panel, "schedule_prebuild"), mock.patch.object(router_data, "workers", return_value=[]):
                panel.prebuild_next()
                self.assertIn("quota", panel.built)
                read.assert_not_called()
                for job in run.call_args_list:
                    job.args[0]()
                read.assert_called_once()
            filled = []
            panel.prefill(lambda: "rows", filled.append)
            self.assertEqual(filled, ["rows"])

    def test_late_prebuild_cannot_roll_back_the_first_quota_visit(self):
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, 'run') as run, mock.patch.object(router_window.Panel, 'prefill'), \
                mock.patch.object(router_window.Panel, 'schedule_prebuild'), mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root)
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            panel.prebuild_next()
            late = run.call_args.args[1]
            panel.show('quota')
            fresh = run.call_args.args[1]
            card = {'account': 'a', 'label': 'A', 'badge': 'ready', 'kind': 'ok', 'plan': 'free', 'windows': []}
            fresh(([card], [], 2000))
            late(([], [], 1000))
            self.assertEqual(panel._rendered_quota_cards, [card])
            self.assertEqual(panel.cached_account_cards(), [card])
            self.assertEqual(panel._rendered_workers_snapshot, (2000, []))


@pytest.mark.slow
class SwitchTests(unittest.TestCase):
    def setUp(self):
        import router_window
        import tk_test_support

        self.root = tk_test_support.shared_tk_root(self)
        self.run_job = self.enterContext(mock.patch.object(router_window.Panel, 'run'))
        self.panel = router_window.Panel(self.root)
        self.addCleanup(self.root.after_cancel, self.panel._poll_id)
        self.run_job.reset_mock()

    @desktop_test
    @unittest.skipUnless(sys.platform == 'win32', 'Win32 child surfaces')
    def test_switch_keeps_native_surfaces_and_falls_back_when_layering_fails(self):
        import ctypes
        user32 = ctypes.windll.user32
        self.root.deiconify()
        self.root.update()
        self.panel.show('scores')
        self.panel.show('scoring')
        for key, opacity in [('scores', 0), ('scoring', 255)]:
            hwnd = self.panel.pages[key].winfo_id()
            value = ctypes.c_ubyte()
            self.assertTrue(user32.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(value), None))
            self.assertEqual(value.value, opacity)
            self.assertTrue(user32.IsWindowVisible(hwnd))
        with mock.patch.object(user32, 'SetLayeredWindowAttributes', return_value=0):
            self.panel.show('scores')
            self.assertFalse(user32.IsWindowVisible(self.panel.pages['scoring'].winfo_id()))
            self.assertTrue(user32.IsWindowVisible(self.panel.pages['scores'].winfo_id()))

    def test_live_quota_switch_enqueues_one_read_instead_of_blocking_on_prefill(self):
        with mock.patch.object(self.panel, 'prefill') as prefill:
            self.panel.show('quota')
        prefill.assert_not_called()
        self.run_job.assert_called_once()

    def test_prebuild_yields_to_a_visible_fill_but_not_a_parked_one(self):
        p = self.panel
        p.busy_jobs = 1
        with mock.patch.object(self.root, 'after') as timer, mock.patch.object(p, 'prebuild_next') as build, \
                mock.patch.object(p, 'hidden', side_effect=[False, True]):
            p.schedule_prebuild()
            timer.call_args.args[1]()
            build.assert_not_called()
            self.assertEqual(timer.call_count, 2)
            timer.call_args.args[1]()
            build.assert_called_once()

    @unittest.skipUnless(sys.platform == 'win32', 'Win32 message queue')
    def test_prebuild_waits_for_queued_native_paint_after_tk_layout(self):
        import ctypes
        p = self.panel
        p._prebuild_not_before = 0
        with mock.patch.object(self.root, 'after') as timer, mock.patch.object(p, 'prebuild_next') as build, \
                mock.patch.object(p, 'hidden', return_value=False), \
                mock.patch.object(ctypes.windll.user32, 'GetQueueStatus', side_effect=[0x00200000, 0]):
            p.schedule_prebuild()
            timer.call_args.args[1]()
            build.assert_not_called()
            timer.call_args.args[1]()
            build.assert_called_once()

    def test_new_quota_cards_are_filled_before_the_first_layout_flush(self):
        p = self.panel
        p.show('quota')
        card = {'account': 'a', 'label': 'A', 'badge': 'ready', 'kind': 'ok', 'plan': 'free', 'windows': []}

        @contextlib.contextmanager
        def freeze(body):
            yield
            if body is p.quota_body:
                fill.assert_called_once_with([card])

        with mock.patch('panel_quota.freeze_redraw', freeze), mock.patch.object(p, 'fill_quota_cards') as fill:
            p.quota_cards_loaded([card])

    def test_priority_strip_skips_editor_choices_and_cannot_clear_a_new_editor(self):
        p = self.panel
        with mock.patch.object(router_data, 'overrides', return_value=[]), \
                mock.patch.object(router_data, 'menu_additions', return_value=[]) as choices, \
                mock.patch.object(p, 'boost_loaded') as apply:
            p.load_boost()
            read, done = self.run_job.call_args.args
            strip = read()
            choices.assert_not_called()
            p.boost_dialog = mock.Mock()
            p.load_boost()
            done(strip)
            apply.assert_not_called()
            read, done = self.run_job.call_args.args
            done(read())
            choices.assert_called_once_with()
            apply.assert_called_once()

    def test_score_rows_do_not_translate_the_same_headings_per_model(self):
        import i18n
        import score_overview as so
        self.panel.show('scores')
        with mock.patch.object(i18n, 'get_language', return_value='zh') as language:
            def fill(count):
                language.reset_mock()
                rows = so.model_rows({str(i): {'five_axis': {}} for i in range(count)}, {})
                self.panel.scores_loaded({'models': rows})
                return language.call_count
            self.assertEqual(fill(1), fill(10))

    def test_covered_radar_waits_for_the_next_show_to_render(self):
        chart = self.panel.radar
        with mock.patch.object(chart.canvas, 'winfo_ismapped', return_value=True), \
                mock.patch.object(chart, 'draw', wraps=chart.draw) as draw:
            self.panel.pages['scoring']._page_hidden = True
            chart.show((), [])
            draw.assert_not_called()
            self.panel.pages['scoring']._page_hidden = False
            chart.page_shown()
            draw.assert_called_once()

    def test_finished_film_keeps_its_photo_on_return(self):
        film = self.panel.theatre
        film.play(PLAN, animate=False)
        film.skip()
        film.page_hidden()
        with mock.patch.object(film, 'start') as start:
            film.page_shown()
            start.assert_not_called()


@pytest.mark.slow
class WindowHelperTests(unittest.TestCase):
    def test_settings_have_direct_page_keys(self):
        import router_window

        self.assertEqual([p[0] for p in router_window.PAGES],
                         ["scoring", "quota", "plugins", "models", "scores", "strategy", "system"])

    def test_matching_preset_marks_the_saved_strategy(self):
        import panel_strategy

        presets = router_data.STRATEGY_PRESETS
        self.assertEqual(panel_strategy.matching_preset(dict(presets["省额度"]), presets), "省额度")
        self.assertIsNone(panel_strategy.matching_preset({**presets["省额度"], "safety_margin_pct": 13}, presets))
        self.assertIsNone(panel_strategy.matching_preset({}, presets))

    def test_badges_and_long_text_are_shortened(self):
        import panel_widgets

        self.assertEqual(panel_widgets.short_badge("已暂停：disabled"), "已暂停")
        self.assertEqual(panel_widgets.clip("abcdef", 4), "abc…")
        self.assertEqual(panel_widgets.clip(None), "—")

    @desktop_test
    def test_filled_scroll_frame_keeps_the_table_rows_visible(self):
        """Tall content above the worker table scrolls instead of squeezing the table to its headings."""
        import tkinter as tk
        from tkinter import ttk
        import panel_widgets
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.geometry("+-3000+-3000")  # mapped (heights are real) but off screen
        root.deiconify()
        holder = tk.Frame(root, width=400, height=300)
        holder.pack_propagate(False)
        holder.pack()
        scroll = panel_widgets.ScrollFrame(holder, fill=True)
        cards = tk.Frame(scroll.body, height=250)
        cards.pack(fill="x")
        cards.bind("<Configure>", scroll.fit, add="+")
        table = ttk.Treeview(scroll.body, columns=("a",), show="headings", height=4)
        table.pack(fill="both", expand=True)
        for row in range(6):
            table.insert("", "end", values=(row,))
        root.update()
        self.assertEqual(table.winfo_height(), table.winfo_reqheight())
        self.assertGreater(scroll.body.winfo_height(), scroll.canvas.winfo_height())

        before = scroll.canvas.yview()
        scroll.wheel(mock.Mock(widget=table, delta=-120))
        self.assertEqual(scroll.canvas.yview(), before)
        scroll.wheel(mock.Mock(widget=scroll.canvas, delta=-120))
        self.assertNotEqual(scroll.canvas.yview(), before)

        cards.configure(height=20)  # short content: the table stretches to the visible height
        root.update()
        self.assertEqual(scroll.body.winfo_height(), scroll.canvas.winfo_height())
        self.assertGreater(table.winfo_height(), table.winfo_reqheight())

    def test_plain_scroll_frame_keeps_its_natural_height(self):
        import tkinter as tk
        import panel_widgets
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        scroll = panel_widgets.ScrollFrame(root)
        tk.Frame(scroll.body, height=40).pack()
        root.update()
        self.assertEqual(scroll.canvas.itemcget(scroll.window, "height"), "0")

    def test_quota_columns_and_masonry_placements(self):
        import panel_quota

        self.assertEqual(panel_quota.quota_columns(650, count=10, step=200, hysteresis=8), 3)
        self.assertEqual(panel_quota.quota_columns(820, count=10, step=200, hysteresis=8), 4)
        self.assertEqual(panel_quota.quota_columns(1060, count=10, step=200, hysteresis=8), 5)
        # Hysteresis prevents column oscillation around the boundary (e.g. 800px between 3 and 4 cols).
        self.assertEqual(panel_quota.quota_columns(795, count=10, current=4, step=200, hysteresis=8), 4)
        self.assertEqual(panel_quota.quota_columns(805, count=10, current=3, step=200, hysteresis=8), 3)

        cards = [
            {"account": "claude", "windows": [{"id": "w1"}, {"id": "w2"}, {"id": "w3"}]},
            {"account": "claude-lab", "windows": [{"id": "w1"}, {"id": "w2"}]},
            {"account": "codex", "windows": [{"id": "w1"}]},
            {"account": "antigravity", "windows": [{"id": "w1"}, {"id": "w2"}, {"id": "w3"}, {"id": "w4"}]},
            {"account": "opencode", "windows": []},
            {"account": "grok", "windows": [{"id": "w1"}]},
        ]
        placements = panel_quota.quota_card_placements(cards, 4)
        # First 4 metered cards occupy top of cols 0..3; 5th metered card (grok) goes under shortest col (codex, col 2).
        self.assertEqual([placements[i][:2] for i in range(4)], [(0, 0), (0, 1), (0, 2), (0, 3)])
        self.assertEqual(placements[5], (5, 2, 5))
        # Unmetered opencode follows metered cards into the shortest remaining column (claude-lab, col 1).
        self.assertEqual(placements[4], (7, 1, 3))

    def test_pool_hover_is_one_row_per_account_with_its_own_reset(self):
        import router_data
        import panel_quota

        week, five = {"id": "seven_day", "hours": 168}, {"id": "five_hour", "hours": 5}
        pool = {"account": "claude-2", "windows": [dict(week, accounts=2), dict(five, accounts=2)]}
        pool["windows"][0].update(remaining_pct=150, reset_in="5天7小时")
        pool["windows"][1].update(remaining_pct=None, reset_in="已重置")
        pool.update(label="Claude 2", plan="pro ×2", kind="ok", usage_status="fresh", pool_members=[
            {"label": "k***@gmail.com", "windows": {"seven_day": {"used_pct": 59}, "five_hour": {"used_pct": 5}}},
            {"label": "a***@proton.me", "windows": {"seven_day": {"used_pct": 0}}, "counted": False}])
        # Usage Float's hover: the table alone (the card shows the pooled windows); exceptions follow it.
        self.assertEqual(panel_quota.quota_tooltip_text(pool).splitlines(), [
            "      7d    5h", "k***  41%   95%", "a***  100% (不计入)"])
        pool["windows"][0]["reserved_pct"] = 12
        pool.update(kind="warn", badge="额度紧张")
        self.assertEqual(panel_quota.quota_tooltip_text(pool).splitlines()[3:], ["[额度紧张]", "7d×2 在途 12%"])

        # A pool counts down to its soonest counted member's reset; the hover table gives each account's own reset.
        now = router_data.datetime(2026, 11, 6, 12, 0, tzinfo=router_data.timezone.utc)
        at = lambda hours: (now + timedelta(hours=hours)).isoformat()
        rows = router_data.pool_member_rows([
            {"label": "k***@gmail.com", "read_at": at(-0.1), "windows": {
                "seven_day": {"used_pct": 80, "resets_at": at(2)}, "five_hour": {"used_pct": 40, "resets_at": at(-0.05)}}},
            {"label": "k***@pm.me", "read_at": at(-3), "windows": {
                "seven_day": {"used_pct": 30, "resets_at": at(100)}, "five_hour": {"used_pct": 2, "resets_at": at(1)}}},
            {"label": "a***@qq.com", "read_at": at(-0.1), "counted": False, "windows": {
                "seven_day": {"used_pct": 90, "resets_at": at(0.5)}}}], now)
        self.assertEqual(rows[0]["windows"]["five_hour"], {"used_pct": 0.0, "refilled": True, "reset_seconds": None})
        self.assertEqual(router_data.pool_next_refill_seconds(rows, "seven_day"), 7200)
        self.assertEqual(router_data.pool_next_refill_seconds(rows, "five_hour"), 3600)
        self.assertEqual(panel_quota.pool_member_lines(rows), [  # same initials: the domains tell them apart
            "                7d        5h",
            "k***@gmail.com  20% 2h    100%",
            "k***@pm.me      70% 4d4h  98% 1h 3小时前读",
            "a***@qq.com     10% 30m (不计入)"])

    def test_pool_next_refill_seconds_picks_soonest_counted_member_across_spend_and_missing_resets(self):
        import router_data

        now = router_data.datetime(2026, 12, 3, 8, 0, tzinfo=router_data.timezone.utc)
        at = lambda hours: (now + timedelta(hours=hours)).isoformat()
        cases = [
            ("all_zero", [
                {"label": "a", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 0.0, "resets_at": at(99)}}},
                {"label": "b", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 0.0, "resets_at": at(151)}}},
            ], 99 * 3600),
            ("two_pct_vs_zero_pct", [
                {"label": "a", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 2.0, "resets_at": at(99)}}},
                {"label": "b", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 0.0, "resets_at": at(151)}}},
            ], 99 * 3600),
            ("high_spend_resets_later_than_zero_pct", [
                {"label": "a", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 0.0, "resets_at": at(24)}}},
                {"label": "b", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 80.0, "resets_at": at(120)}}},
            ], 24 * 3600),
            ("uncounted_and_invalid_resets_ignored", [
                {"label": "a", "read_at": at(-0.1), "counted": False, "windows": {"seven_day": {"used_pct": 50.0, "resets_at": at(1)}}},
                {"label": "b", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 0.0, "resets_at": None}}},
                {"label": "c", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 0.0, "resets_at": "not-a-date"}}},
                {"label": "d", "read_at": at(-2), "windows": {"seven_day": {"used_pct": 20.0, "resets_at": at(-1)}}},
                {"label": "e", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 1.0, "resets_at": at(36)}}},
            ], 36 * 3600),
            ("no_future_resets", [
                {"label": "a", "read_at": at(-0.1), "windows": {"seven_day": {"used_pct": 0.0, "resets_at": None}}},
                {"label": "b", "read_at": at(-2), "windows": {"seven_day": {"used_pct": 10.0, "resets_at": at(-1)}}},
            ], None),
        ]
        for label, members, expected in cases:
            with self.subTest(case=label):
                rows = router_data.pool_member_rows(members, now)
                self.assertEqual(router_data.pool_next_refill_seconds(rows, "seven_day"), expected)


    @pytest.mark.slow
    @desktop_test
    def test_quota_page_regrids_without_rebuilding_and_keeps_worker_table_visible(self):
        import sqlite3
        import router_window
        import panel_quota
        import panel_widgets
        import tk_test_support

        self.assertEqual(panel_quota.short_countdown("2天1小时"), "2d 1h")
        self.assertEqual(panel_quota.short_countdown("3小时05分"), "3h 5m")
        self.assertEqual(panel_quota.short_window_name({"id": "seven_day", "hours": 168}), "7d")
        self.assertEqual(panel_quota.short_window_name({"id": "five_hour", "hours": 5}), "5h")
        self.assertEqual(panel_quota.short_window_name({"id": "gemini-weekly", "hours": 168}), "gemini 7d")
        name = panel_quota.card_window_name
        week, five, fable = {"id": "seven_day", "hours": 168}, {"id": "five_hour", "hours": 5}, {"id": "weekly_fable", "hours": 168}
        ultra = {"account": "claude", "windows": [fable, week]}
        self.assertEqual([name(ultra, w) for w in ultra["windows"]], ["fable 7d", ""])  # week-only, like Codex
        pro = {"account": "claude", "windows": [week, five]}
        self.assertEqual([name(pro, w) for w in pro["windows"]], ["7d", "5h"])
        pool = {"account": "claude-2", "windows": [dict(week, accounts=2), dict(five, accounts=2)]}
        self.assertEqual([name(pool, w) for w in pool["windows"]], ["7d×2", "5h×2"])
        agy = {"account": "antigravity", "windows": [{"id": "gemini-weekly", "hours": 168}]}
        self.assertEqual(name(agy, agy["windows"][0]), "gemini 7d")

        # Verify pool_reservations aggregates active dispatch leases per (account, window_id).
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "dispatch.sqlite3"
            future = (router_data.now_utc() + timedelta(hours=2)).isoformat()
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE dispatches (data TEXT)")
            conn.execute("INSERT INTO dispatches VALUES (?)", (json.dumps({
                "dispatch_id": "d-12345678",
                "agent_id": "a1b2c3d4-9999",
                "state": "started",
                "lease_until": future,
                "expected_usd": 20.0,
                "bundle": {"account": "claude", "bundle_id": "opus55_high", "model": "claude-opus-5-5"},
                "request": {"title": "in-flight task"},
            }),))
            conn.commit()
            conn.close()
            # The repo definition, not this host's accounts: other hosts may lack a claude account.
            import axis_scores
            overlaid = axis_scores.five_axis_overlay(account_fleet.load_accounts(account_fleet.reference_fleet_path()))
            res = router_data.pool_reservations(db=db, accounts=overlaid, usage={})
            self.assertIn(("claude", "seven_day"), res)
            self.assertGreater(res[("claude", "seven_day")]["pct"], 0.0)
            claude_spec = overlaid["accounts"]["claude"]
            expected_usd = round(20.0 * quota_economy.window_weight(
                claude_spec, "seven_day", quota_economy.weight_model(claude_spec, "claude-opus-5-5", overlaid)), 2)
            self.assertEqual(res[("claude", "seven_day")]["usd"], expected_usd)
            self.assertEqual(res[("claude", "seven_day")]["workers"][0]["agent_id"], "a1b2c3d4")

        sample_cards = [
            {"account": "claude", "label": "Claude", "badge": "就绪", "kind": "ok", "plan": "max20",
             "usage_status": "fresh", "windows": [
                 {"id": "seven_day", "hours": 168, "remaining_pct": 80.0, "remaining_usd": 500.0,
                  "reserved_pct": 12.5, "reserved_usd": 78.0,
                  "reserved_workers": [{"dispatch_id": "d1", "agent_id": "a1b2c3d4", "bundle": "opus55_high",
                                        "usd": 78.0, "pct": 12.5, "title": "task 1"}],
                  "rate_3h": 1.2, "rate_24h": None, "reset_in": "2天1小时", "stale": False},
                 {"id": "five_hour", "hours": 5, "remaining_pct": 30.0, "remaining_usd": 50.0,
                  "reserved_pct": 0.0, "reserved_usd": 0.0, "reserved_workers": [],
                  "rate_3h": None, "rate_24h": None, "reset_in": "3小时10分", "stale": False},
             ]},
            {"account": "codex", "label": "Codex", "badge": "就绪", "kind": "ok", "plan": "pro",
             "usage_status": "fresh", "windows": [
                 {"id": "usage", "hours": 168, "remaining_pct": 90.0, "remaining_usd": 300.0,
                  "reserved_pct": 0.0, "reserved_usd": 0.0, "reserved_workers": [],
                  "rate_3h": None, "rate_24h": None, "reset_in": "5天2小时", "stale": False},
             ]},
            {"account": "opencode", "label": "OpenCode", "badge": "就绪", "kind": "ok", "plan": "free",
             "usage_status": None, "windows": []},
            {"account": "grok", "label": "Grok", "badge": "就绪", "kind": "ok", "plan": "subscription",
             "usage_status": "stale", "windows": [
                 {"id": "credits", "hours": 168, "remaining_pct": 10.0, "remaining_usd": 20.0,
                  "reserved_pct": 0.0, "reserved_usd": 0.0, "reserved_workers": [],
                  "rate_3h": 0.5, "rate_24h": None, "reset_in": "1天2小时", "stale": True},
             ]},
            {"account": "claude-lab", "label": "Claude 2", "badge": "就绪", "kind": "ok", "plan": "max5",
             "usage_status": "fresh", "windows": [
                 {"id": "seven_day", "hours": 168, "remaining_pct": 55.0, "remaining_usd": 120.0,
                  "reserved_pct": 0.0, "reserved_usd": 0.0, "reserved_workers": [],
                  "rate_3h": None, "rate_24h": None, "reset_in": "4小时10分", "stale": False},
             ]},
        ]
        root = tk_test_support.shared_tk_root(self)
        root.geometry("+-3000+-3000")
        root.deiconify()
        with mock.patch.object(router_window.Panel, "run"), \
                mock.patch.object(router_window.Panel, "cached_account_cards", return_value=sample_cards), \
                mock.patch.object(router_window.theme, "set_window_icon"), \
                mock.patch.object(panel_widgets, "log_error") as errors:
            panel = router_window.Panel(root, "quota")
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            root.update()
            # 4 metered accounts become 4 account cards; unmetered opencode is in the compact bottom strip.
            self.assertEqual(len(panel.quota_cards), 4)
            self.assertEqual(len(panel.quota_unmetered_cards), 1)
            outers_before = [w["outer"] for w in panel.quota_cards]
            # Short 1-window cards (Codex) are top-aligned (sticky='new'), not stretched to taller multi-window cards (Claude).
            self.assertLess(panel.quota_cards[1]["outer"].winfo_height(),
                            panel.quota_cards[0]["outer"].winfo_height())
            self.assertEqual(panel.quota_cards[0]["name"].cget("text"), "Claude")
            w0_name, w0_share, w0_bar, w0_detail = panel.quota_cards[0]["windows"][0]
            w1_name, w1_share, w1_bar, w1_detail = panel.quota_cards[0]["windows"][1]
            self.assertEqual((w0_name.cget("text"), w0_detail.cget("text"), w0_share.cget("text")), ("7d", "2d 1h", "80%"))
            self.assertEqual((w1_name.cget("text"), w1_detail.cget("text"), w1_share.cget("text")), ("5h", "3h 10m", "30%"))
            self.assertEqual((w0_bar.value, w1_bar.value), (80.0, 30.0))
            self.assertEqual((w0_bar.colour, w1_bar.colour), ("Green", "Amber"))
            self.assertEqual(panel.quota_cards[2]["windows"][0][0].cget("text"), "")
            for c in panel.quota_cards:
                self.assertGreaterEqual(c["name"].winfo_width(), c["name"].winfo_reqwidth())
            # Segmented bar splits 100% into used (20%), reserved (12.5%), and free remaining (67.5%).
            self.assertEqual(w0_bar.segments, {"used_pct": 20.0, "reserved_pct": 12.5, "remaining_pct": 67.5})
            # Hover tooltip shows plan, remaining %, countdown, and in-flight reservation %.
            self.assertIn("max20", panel.quota_cards[0]["tooltip_text"])
            self.assertIn("7d 80% · 2d 1h · 在途 12%", panel.quota_cards[0]["tooltip_text"])
            self.assertIn("5h 30% · 3h 10m", panel.quota_cards[0]["tooltip_text"])
            self.assertEqual(panel.quota_unmetered_cards[0]["name"].cget("text"), "OpenCode")
            # Worker table is visible without scrolling and shows at least 4 rows of height.
            self.assertGreaterEqual(panel.worker_table.winfo_height(), panel.worker_table.winfo_reqheight())
            # Refreshing with identical shape updates text in-place without destroying widgets.
            updated = [{**c, "plan": "updated"} if i == 0 else c for i, c in enumerate(sample_cards)]
            panel.quota_cards_loaded(updated)
            self.assertEqual([w["outer"] for w in panel.quota_cards], outers_before)
            self.assertIn("updated", panel.quota_cards[0]["tooltip_text"])
            # Resizing the window changes column count via <Configure> and re-grids without recreating widgets.
            root.geometry(f"{router_window.theme.px(880)}x{router_window.theme.px(560)}+-3000+-3000")
            root.update()
            self.assertEqual(panel.quota_cols, 3)
            self.assertEqual([w["outer"] for w in panel.quota_cards], outers_before)
            errors.assert_not_called()

    @pytest.mark.slow
    def test_quota_bar_and_card_show_remaining_percentage_and_thresholds(self):
        import tkinter as tk
        import router_window
        import panel_quota
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        holder = tk.Frame(root)
        bar = panel_quota.QuotaBar(tk, holder)
        bar.set_segments(80.0, reserved_pct=12.5, colour="Green", stale=False)
        self.assertEqual(bar.value, 80.0)
        self.assertEqual(bar["value"], 80.0)
        self.assertEqual(bar.segments, {"used_pct": 20.0, "reserved_pct": 12.5, "remaining_pct": 67.5})
        rem_items = bar.canvas.find_withtag("seg_remaining")
        self.assertEqual(len(rem_items), 1)
        self.assertEqual(len(bar.canvas.find_withtag("seg_used")), 0)
        coords = bar.canvas.coords(rem_items[0])
        track_coords = bar.canvas.coords(bar.canvas.find_withtag("usage_track")[0])
        self.assertAlmostEqual(coords[2] / track_coords[2], 0.80, places=2)

        # Verify colour thresholds follow remaining percentage (<=10% Red, <=30% Amber, >30% Green)
        for rem, expected_colour, expected_fg in (
            (80.0, "Green", router_window.theme.GREEN),
            (30.0, "Amber", router_window.theme.AMBER),
            (10.0, "Red", router_window.theme.RED),
        ):
            w_name = tk.Label(holder)
            w_share = tk.Label(holder)
            w_detail = tk.Label(holder)
            w_bar = panel_quota.QuotaBar(tk, holder)
            widgets = {"windows": [(w_name, w_share, w_bar, w_detail)], "refreshable": False}
            card = {
                "account": "claude",
                "label": "Claude",
                "kind": "ok",
                "usage_status": "fresh",
                "windows": [{"id": "seven_day", "hours": 168, "remaining_pct": rem, "reset_in": "2天1小时", "stale": False}],
            }
            panel_quota.QuotaPage.fill_quota_card(widgets, card)
            self.assertEqual(w_share.cget("text"), f"{rem:.0f}%")
            self.assertEqual(w_share.cget("fg"), expected_fg)
            self.assertEqual(w_bar.value, rem)
            self.assertEqual(w_bar.colour, expected_colour)

    @pytest.mark.slow
    def test_quota_page_reentering_after_data_update_shows_fresh_readings_and_marks_failed_accounts(self):
        import router_window
        import panel_plugins
        import panel_widgets
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        t1 = "2026-11-08T01:00:00+00:00"
        t2 = "2026-11-08T05:30:00+00:00"
        t3 = "2026-11-08T06:15:00+00:00"
        t_fail_last = "2026-11-07T02:00:00+00:00"

        def make_cards(claude_rem, claude_at, codex_failing=False):
            cards = [{
                "account": "claude",
                "label": "Claude",
                "badge": "就绪",
                "kind": "ok",
                "status": "ready",
                "plan": "max20",
                "fetched_at": claude_at,
                "usage_status": "fresh",
                "usage_age_seconds": 60,
                "refreshable": True,
                "windows": [{
                    "id": "seven_day",
                    "hours": 168,
                    "remaining_pct": claude_rem,
                    "reserved_pct": 0.0,
                    "reset_in": "2天1小时",
                    "stale": False,
                }],
            }]
            if codex_failing:
                cards.append({
                    "account": "codex",
                    "label": "Codex",
                    "badge": f"读数失败：read_failed（上次成功 {router_data.read_time_text(t_fail_last)}）",
                    "kind": "warn",
                    "status": "usage_failing",
                    "status_reason": "read_failed",
                    "last_success_at": t_fail_last,
                    "fetched_at": t_fail_last,
                    "plan": "pro",
                    "usage_status": "stale",
                    "usage_age_seconds": 86400,
                    "refreshable": True,
                    "windows": [{
                        "id": "usage",
                        "hours": 168,
                        "remaining_pct": 75.0,
                        "reserved_pct": 0.0,
                        "reset_in": "4天2小时",
                        "stale": True,
                    }],
                })
            else:
                cards.append({
                    "account": "codex",
                    "label": "Codex",
                    "badge": "就绪",
                    "kind": "ok",
                    "status": "ready",
                    "plan": "pro",
                    "fetched_at": claude_at,
                    "usage_status": "fresh",
                    "usage_age_seconds": 60,
                    "refreshable": True,
                    "windows": [{
                        "id": "usage",
                        "hours": 168,
                        "remaining_pct": 75.0,
                        "reserved_pct": 0.0,
                        "reset_in": "4天2小时",
                        "stale": False,
                    }],
                })
            return cards

        current_cards = [make_cards(85.0, t1)]

        def sync_run(work, done=None, status=None, long=False):
            if status:
                panel.status.set(status)
            res = work()
            if done:
                done(res)

        with mock.patch.object(router_data, "account_cards", side_effect=lambda: current_cards[0]), \
                mock.patch.object(router_data, "workers", return_value=[]), \
                mock.patch.object(router_data, "collect_usage_now") as http_collect, \
                mock.patch.object(router_window.theme, "set_window_icon"), \
                mock.patch.object(panel_plugins.plugins, "load", return_value=panel_plugins.plugins.defaults()), \
                mock.patch.object(panel_widgets, "log_error") as errors:
            with mock.patch.object(router_window.Panel, "run"), mock.patch.object(router_window.Panel, "prefill"):
                panel = router_window.Panel(root, "scoring")
            self.addCleanup(lambda: panel._poll_id and root.after_cancel(panel._poll_id))

            with mock.patch.object(panel, "run", side_effect=sync_run), \
                    mock.patch.object(panel, "schedule_prebuild"):
                # Prebuild builds "quota" in the background with initial snapshot (85% at t1).
                panel.prebuild_next()
                self.assertIn("quota", panel.built)
                self.assertIn("quota", panel.stale)
                self.assertEqual(panel.quota_cards[0]["windows"][0][1].cget("text"), "85%")
                self.assertEqual(panel.quota_cards[0]["windows"][0][2].value, 85.0)

                # Collector updates cache to 42% at t2 while window is on "scoring"; first visit to "quota" must refresh.
                current_cards[0] = make_cards(42.0, t2, codex_failing=True)
                panel.show("quota")
                self.assertEqual(panel.quota_cards[0]["windows"][0][1].cget("text"), "42%")
                self.assertEqual(panel.quota_cards[0]["windows"][0][2].value, 42.0)
                self.assertIn(router_data.read_time_text(t2), panel.quota_updated.cget("text"))
                self.assertEqual(panel.quota_cards[0]["read_at"].cget("text"), router_data.read_time_text(t2))

                # Failing account is explicitly flagged and its old reading is marked stale, never fresh.
                codex_card = panel.quota_cards[1]
                self.assertEqual(codex_card["name"].cget("text"), "Codex · 读数失败")
                self.assertEqual(int(panel.quota_cards[0]["read_at"].grid_info()["row"]), 0)
                self.assertEqual(int(codex_card["read_at"].grid_info()["row"]), 1)
                self.assertIn(router_data.read_time_text(t_fail_last), codex_card["read_at"].cget("text"))
                self.assertIn("旧读数", codex_card["read_at"].cget("text"))
                self.assertTrue(codex_card["windows"][0][2].stale)
                self.assertEqual(codex_card["windows"][0][1].cget("fg"), "#64748B")

                # Switch away to "scoring", collector updates cache to 18% at t3, then switch back to "quota".
                panel.show("scoring")
                current_cards[0] = make_cards(18.0, t3, codex_failing=True)
                panel.show("quota")
                self.assertEqual(panel.quota_cards[0]["windows"][0][1].cget("text"), "18%")
                self.assertEqual(panel.quota_cards[0]["windows"][0][2].value, 18.0)
                self.assertEqual(panel.quota_cards[0]["windows"][0][2].colour, "Amber")
                self.assertIn(router_data.read_time_text(t3), panel.quota_updated.cget("text"))
                self.assertEqual(panel.quota_cards[0]["read_at"].cget("text"), router_data.read_time_text(t3))
                http_collect.assert_not_called()
            errors.assert_not_called()


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "agent-compass" / "scripts"
SECRET = "test-key-0000000000000000"


class ScorerConfigTests(unittest.TestCase):
    """The settings card's System-One scorer config: read (masked), save (placeholder keeps the key), test, simulate."""

    def setUp(self):
        if str(SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SCRIPTS))
        import allocator
        import route_judge

        self.allocator = allocator
        self.temp = tempfile.TemporaryDirectory(prefix="tray-scorer-test-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "scorer-config.json"
        for patcher in (mock.patch.object(router_data, "modules", return_value=(allocator, route_judge)),
                        mock.patch.dict(route_judge.os.environ, {"ROUTER_SCORER_CONFIG": str(self.path),
                                                                 "ROUTER_SCORER_TYPE": "",
                                                                 "ROUTER_SCORE_CACHE": "off"}),
                        mock.patch.object(env_vars, "user_env", return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_types_match_the_scorer_client(self):
        self.assertEqual([row[0] for row in router_data.SCORER_TYPES], list(scorer_client.SCORER_TYPES))
        self.assertEqual([row[0] for row in router_data.SCORER_TYPES[:4]], ["jev", "claude_haiku_low", "codex_terra_low", "agy_flash_low"])
        self.assertEqual({row[0] for row in router_data.SCORER_TYPES if row[2]}, set(scorer_client.SCORER_API_FIELDS))
        self.assertNotIn("Low", router_data.SCORER_LABELS["claude_haiku_low"])
        self.assertNotIn("Low", scorer_client.SCORER_TYPES["claude_haiku_low"]["label"])

    def test_read_and_save_keep_masked_keys(self):
        config = router_data.read_scorer_config()
        self.assertEqual((config["scorer_type"], config["fields"]["jev"]["base_url"], config["fields"]["jev"]["model"],
                          config["fields"]["jev"]["key_hint"]), ("claude_haiku_low", "https://api.typesafe.ai", "jev-latest", "尚未配置 API Key"))
        self.assertIn("Jev", router_data.save_scorer_config("jev", SECRET, "https://api.typesafe.ai", "jev-latest"))
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(stored, {"scorer_type": "jev", "jev_api_key": SECRET})
        config = router_data.read_scorer_config()
        masked = config["fields"]["jev"]["api_key_masked"]
        self.assertEqual((config["scorer_type"], masked, config["fields"]["jev"]["key_source"]), ("jev", "test…0000", "file"))
        self.assertNotIn(SECRET, json.dumps(config, ensure_ascii=False))
        # Saving the untouched placeholder (or None) keeps the key; a new value replaces it; '' clears it
        router_data.save_scorer_config("jev", masked, "", "")
        router_data.save_scorer_config("jev", None, "https://jev.example.com", "jev-2")
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual((stored["jev_api_key"], stored["jev_base_url"], stored["jev_model"]), (SECRET, "https://jev.example.com", "jev-2"))
        router_data.save_scorer_config("jev", "ts-new-key-99998888", "https://api.typesafe.ai", "jev-latest")
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual((stored["jev_api_key"], "jev_base_url" in stored), ("ts-new-key-99998888", False))
        router_data.save_scorer_config("openai_compatible", "sk-custom-1234567890", "https://llm.example.com/v1", "qwen3-4b")
        router_data.save_scorer_config("claude_haiku_low")
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual((stored["scorer_type"], stored["jev_api_key"], stored["api_key"], stored["model"]),
                         ("claude_haiku_low", "ts-new-key-99998888", "sk-custom-1234567890", "qwen3-4b"))
        router_data.save_scorer_config("jev", "", "", "")
        self.assertNotIn("jev_api_key", json.loads(self.path.read_text(encoding="utf-8")))
        with self.assertRaises(ValueError):
            router_data.save_scorer_config("openai_compatible", "k", "", "")
        with self.assertRaises(ValueError):
            router_data.save_scorer_config("heuristic")
        with self.assertRaises(ValueError):
            router_data.save_scorer_config("nope")
        with mock.patch.object(env_vars, "user_env", side_effect=lambda n: "env-key-123456789" if n == "TYPESAFE_API_KEY" else None):
            field = router_data.read_scorer_config()["fields"]["jev"]
        self.assertEqual((field["env_key"], field["key_hint"], field["api_key_masked"]), (True, "使用环境变量 TYPESAFE_API_KEY", ""))

    def test_openai_decision_and_compatible_effort_config(self):
        router_data.save_scorer_config("jev", "test-jev-key")
        router_data.save_scorer_config("openai_decision", SECRET, "https://api.openai.com", "gpt-6-luna")
        config = router_data.read_scorer_config()
        self.assertEqual(config["fields"]["openai_decision"]["model"], "gpt-6-luna")
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["openai_api_key"], SECRET)
        self.assertEqual(raw["jev_api_key"], "test-jev-key")
        self.assertNotIn("openai_base_url", raw)
        self.assertNotIn("openai_model", raw)
        router_data.save_scorer_config("openai_decision", None, "https://api.openai.com/", "gpt-6-luna")
        raw_slash = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("openai_base_url", raw_slash)
        router_data.save_scorer_config("openai_decision", "")
        with mock.patch.object(scorer_client, "post_json", side_effect=AssertionError("no call without a key")):
            self.assertIn("OPENAI_API_KEY", router_data.test_scorer_config())
        router_data.save_scorer_config("openai_compatible", "test-custom-key", "https://example.invalid", "reasoner",
                                       reasoning_effort="none")
        self.assertEqual(router_data.read_scorer_config()["fields"]["openai_compatible"]["reasoning_effort"], "none")
        with mock.patch.object(scorer_client, "scorer_test", return_value={"ok": False, "scorer": {}, "task_profile": None, "latency_ms": 0}) as score:
            router_data.test_scorer_config("openai_compatible", reasoning_effort="minimal")
            self.assertEqual(score.call_args.args[0]["reasoning_effort"], "minimal")
            self.assertFalse(score.call_args.args[0]["fallback_to_agy"])
        router_data.save_scorer_config("openai_compatible", None, "https://example.invalid", "reasoner", reasoning_effort="")
        self.assertEqual(router_data.read_scorer_config()["fields"]["openai_compatible"]["reasoning_effort"], "")

    def test_gemini_decision_key_is_saved_apart_and_defaults_are_not_stored(self):
        url, model, _ = scorer_client.SCORER_API_DEFAULTS["gemini_decision"]
        router_data.save_scorer_config("jev", "ts-key-1111122222")
        router_data.save_scorer_config("gemini_decision", SECRET, url, model)
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(stored, {"scorer_type": "gemini_decision", "jev_api_key": "ts-key-1111122222", "gemini_api_key": SECRET})
        field = router_data.read_scorer_config()["fields"]["gemini_decision"]
        self.assertEqual((field["api_key_masked"], field["key_source"], field["base_url"], field["model"]),
                         (scorer_client.mask_secret(SECRET), "file", url, model))
        router_data.save_scorer_config("gemini_decision", field["api_key_masked"], "", "")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["gemini_api_key"], SECRET)
        router_data.save_scorer_config("gemini_decision", "")
        with mock.patch.object(scorer_client, "post_json", side_effect=AssertionError("no call without a key")), \
                mock.patch.object(scorer_client, "scorer_prefix", side_effect=AssertionError("no agy fallback in a test")):
            message = router_data.test_scorer_config()
        self.assertTrue(message.startswith("测试失败（Gemini Decision"), message)
        self.assertIn("GEMINI_API_KEY", message)

    def test_test_scorer_reports_success_and_clear_failures(self):
        router_data.save_scorer_config("jev", SECRET)
        response = {"model": "jev-latest", "answers": {
            "work_kind": {"choice": "code_implementation"}, "primary_level": {"score": 1.2},
            "secondary_kind": {"choice": "none"}, "secondary_level": {"score": 0.0},
            "needs_visual": {"noul": 0.02}, "needs_repo_files": {"noul": 0.8}, "local_only": {"noul": 0.9}, "wants_fast": {"noul": 0.05},
            "access": {"choice": "write"}, "task_count": {"choice": "1"}}}
        seen = []
        with mock.patch.object(scorer_client, "post_json", side_effect=lambda url, body, key, timeout: seen.append(key) or response):
            message = router_data.test_scorer_config()
            router_data.test_scorer_config("jev", "unsaved-key-000011112222")
        self.assertRegex(message, r"^测试成功（Jev · \d+ms）：code_implementation · L2$")
        self.assertEqual(seen, [SECRET, "unsaved-key-000011112222"])
        router_data.save_scorer_config("jev", "")
        with mock.patch.object(scorer_client, "post_json", side_effect=AssertionError("no call without a key")), \
                mock.patch.object(scorer_client, "scorer_prefix", side_effect=AssertionError("no agy fallback in a test")):
            message = router_data.test_scorer_config()
        self.assertTrue(message.startswith("测试失败（Jev"), message)
        self.assertIn("TypeSafe API key not configured", message)

    @pytest.mark.slow
    def test_simulate_can_profile_with_the_live_scorer(self):
        with mock.patch.object(router_data, "plan_task", side_effect=AssertionError("should not plan without scorer")):
            no_model = router_data.simulate("修复解析器的 bug", 1.0, live_scorer=False)
        self.assertEqual((no_model["status"], no_model["choice"], no_model["error"]), ("blocked", "none", "scorer_unavailable"))
        profile = {
            "work_kind": "code_audit", "primary_level": 3, "secondary_kind": "none", "secondary_level": 0,
            "access": "read-only", "needs_visual": True, "needs_gui": False, "needs_repo_files": False, "local_only": True,
            "wants_fast": False, "read_only_review": True, "multi_task": False, "task_count": "1",
        }
        with mock.patch.object(router_data, "plan_task", side_effect=lambda task: {"task": task}), \
                mock.patch.object(scorer_client, "score_task", return_value=(profile, {"source": "system_one", "model": "m"})):
            live = router_data.simulate("修复解析器的 bug", 1.0, live_scorer=True)
        self.assertEqual((live["task"]["work_kind"], live["task"]["difficulty"], live["scorer"]["model"]),
                         ("code_audit", "coupled", "m"))
        self.assertEqual(live["task"]["needs"], {})
        self.assertEqual(task_intake.resolve_modality_needs(live["task"]["needs"], live["task"]["profile"], {}),
                         {"visual": True, "local_only": True})
        with mock.patch.object(router_data, "plan_task", side_effect=AssertionError("should not plan when scorer unavailable")), \
                mock.patch.object(scorer_client, "score_task", return_value=(None, {"source": "scorer_unavailable", "fallback_detail": "timed out"})):
            unavail = router_data.simulate("修复解析器的 bug", 1.0, live_scorer=True)
        self.assertEqual((unavail["status"], unavail["choice"], unavail["error"]), ("blocked", "none", "scorer_unavailable"))
        import router_window
        import tk_test_support
        root = tk_test_support.shared_tk_root(self)
        with mock.patch.object(router_window.Panel, "run"), mock.patch.object(router_window.Panel, "prefill"), \
                mock.patch.object(router_window.theme, "set_window_icon"):
            panel = router_window.Panel(root, "scoring")
            panel.plan_loaded(unavail)
            self.assertIn("未完成评分：小模型分类器不可用（timed out）", panel.status.get())
            self.assertNotIn("胜出 none", panel.status.get())


@pytest.mark.slow
class ResetEditorTests(unittest.TestCase):
    def test_the_editor_offers_what_can_be_added_adds_it_with_one_button_and_answers_in_its_window(self):
        import router_window
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        with mock.patch.object(router_window.Panel, 'run'), mock.patch.object(router_window.Panel, 'prefill'), \
                mock.patch.object(router_window.theme, 'set_window_icon'):
            panel = router_window.Panel(root, 'policy')
            panel.open_boost_editor()
            # The list is what `menu_additions` hands over, each a model; the first is chosen.
            panel.boost_loaded(([], [{'account': 'codex', 'model': 'gpt-6-astra', 'text': 'Codex / Astra'},
                                     {'account': 'codex', 'model': 'gpt-6.1-sol', 'text': 'Codex / Sol'}]))
            self.assertEqual((tuple(panel.boost_target.cget('values')), panel.boost_target.get()),
                             (('Codex / Astra', 'Codex / Sol'), 'Codex / Astra'))

            def texts_of(widget, kind):
                found = [widget] if widget.winfo_class() == kind else []
                return found + [item for child in widget.winfo_children() for item in texts_of(child, kind)]
            # One button adds, and the answer of an action is shown in this window.
            buttons = [b.cget('text') for b in texts_of(panel.boost_dialog, 'TButton')]
            self.assertEqual(buttons, ['加入快捷菜单', '取消所选规则'])
            self.assertIn(str(panel.status), [str(label.cget('textvariable')) for label in texts_of(panel.boost_dialog, 'TLabel')])
            panel.add_menu_target()
            with mock.patch.object(router_data, 'change_priority_menu', return_value='已加入快捷菜单：Astra') as change:
                answer = panel.run.call_args.args[0]()
            change.assert_called_once_with(add=('codex', 'gpt-6-astra'), remove=None)
            panel.run.call_args.args[1](answer)
            self.assertEqual(panel.status.get(), '已加入快捷菜单：Astra')
            # What is offered follows the menu: the added one is gone and the choice moves on.
            panel.boost_loaded(([], [{'account': 'codex', 'model': 'gpt-6.1-sol', 'text': 'Codex / Sol'}]))
            self.assertEqual(panel.boost_target.get(), 'Codex / Sol')
            panel.boost_loaded(([], [{'account': 'codex', 'model': 'gpt-6-astra', 'text': 'Codex / Astra'}]))
            panel.add_menu_target()
            frame = next(item[0] for item in panel.priority_frames if item[4])
            fill = next(call.args[1] for call in panel.run.call_args_list
                        if call.args[1].__qualname__.endswith('fill_priority_buttons.<locals>.done')
                        and frame in (call.args[1].__closure__ and [c.cell_contents for c in call.args[1].__closure__] or []))
            fill([{'account': 'codex', 'model': 'gpt-6-astra', 'label': 'Astra'}])
            texts = [child.cget('text') for child in frame.winfo_children()]
            self.assertEqual(texts, ['Astra', '×'])
            # The entry's button opens the expected reset times; the chosen one is what the priority is set with.
            import tkinter
            import router_priority
            with mock.patch.object(panel, 'enable_priority') as enable, mock.patch.object(tkinter.Menu, 'tk_popup'), \
                    mock.patch.object(tkinter.Menu, 'add_command') as offered:
                frame.winfo_children()[0].invoke()
                self.assertEqual(len(offered.call_args_list), len(router_priority.DURATIONS))
                offered.call_args_list[1].kwargs['command']()
            enable.assert_called_once_with('codex', 'gpt-6-astra', router_priority.DURATIONS[1])
            frame.winfo_children()[1].invoke()
            with mock.patch.object(router_data, 'change_priority_menu') as change:
                panel.run.call_args.args[0]()
            change.assert_called_once_with(add=None, remove=('codex', 'gpt-6-astra'))

    def test_open_boost_editor_loads_boost_async_once_without_prefill(self):
        import router_window
        import tk_test_support

        root = tk_test_support.shared_tk_root(self)
        with (
            mock.patch.object(router_window.Panel, 'run') as run_job,
            mock.patch.object(router_window.Panel, 'prefill') as prefill,
            mock.patch.object(router_window.theme, 'set_window_icon'),
            mock.patch.object(router_data, 'overrides', return_value=[]) as overrides,
            mock.patch.object(router_data, 'menu_additions', return_value=[]) as additions,
        ):
            panel = router_window.Panel(root, 'policy')
            run_job.reset_mock()
            prefill.reset_mock()
            overrides.reset_mock()
            additions.reset_mock()

            panel.open_boost_editor()

            prefill.assert_not_called()
            overrides.assert_not_called()
            additions.assert_not_called()
            boost_jobs = [
                call.args[0] for call in run_job.call_args_list
                if call.args[0].__qualname__.endswith('load_boost.<locals>.<lambda>')
            ]
            self.assertEqual(len(boost_jobs), 1)
            self.assertEqual(boost_jobs[0](), ([], []))
            overrides.assert_called_once_with()
            additions.assert_called_once_with()


@pytest.mark.slow
class SystemVersionCardTests(unittest.TestCase):
    def test_system_settings_shows_version_mismatch_update_available_and_one_click_update(self):
        import router_window
        import tk_test_support
        import updates

        root = tk_test_support.shared_tk_root(self)
        root.withdraw()
        with mock.patch.object(router_window.Panel, "run"), mock.patch.object(router_window.Panel, "prefill"), \
                mock.patch.object(router_window.theme, "set_window_icon"):
            panel = router_window.Panel(root, "policy")
            panel.show_setting("system")
            self.assertIn("AgentCompass", panel.ac_version_var.get())
            panel.ac_version_loaded({
                "ok": True,
                "tray_version": "0.3.8",
                "shape": "git",
                "display_version": "AgentCompass 0.3.8 · 命令行 0.3.5（版本不一致）",
                "version_mismatch": True,
                "update_available": True,
                "update_label": "可更新到 v0.3.9",
                "status_line": "可更新到 v0.3.9",
                "installs": {"separate_routers": [{"installer": "uv", "version": "0.3.5", "root": "C:/uv/site-packages"}]},
            })
            self.assertEqual(panel.ac_version_var.get(), "AgentCompass 0.3.8 · 命令行 0.3.5（版本不一致）")
            self.assertEqual(panel.ac_version_pill.cget("text").strip(), "可更新到 v0.3.9")
            self.assertIn("Router (uv 0.3.5)", panel.ac_version_detail_var.get())

            # Clicking "更新 AgentCompass" dispatches updates.update_agentcompass
            panel.update_agentcompass_now()
            work, done = panel.run.call_args.args[0], panel.run.call_args.args[1]
            with mock.patch.object(updates, "update_agentcompass", return_value="已完成更新") as upd, \
                    mock.patch.object(updates, "version_status", return_value={
                        "ok": True,
                        "tray_version": "0.3.9",
                        "shape": "git",
                        "display_version": "AgentCompass 0.3.9",
                        "version_mismatch": False,
                        "update_available": False,
                        "status_line": "已是最新版本（v0.3.9）",
                        "installs": {"separate_routers": []},
                    }):
                res = work()
                done(res)
            upd.assert_called_once()
            self.assertEqual(panel.ac_version_var.get(), "AgentCompass 0.3.9")
            self.assertEqual(panel.ac_version_pill.cget("text").strip(), "已是最新")


class RotationThresholdEndToEndTests(unittest.TestCase):
    def test_presets_and_labels_follow_configured_threshold_and_surface_missing_key(self):
        import i18n
        import panel_quota

        shipped = json.loads(CATALOG_JSON.read_text(encoding="utf-8-sig"))["scoring"]["rotate_after_carried_tokens"]
        self.assertEqual(router_data.TUNING_DEFAULTS["rotate_after_carried_tokens"], shipped)
        self.assertEqual(router_data.STRATEGY_PRESETS["均衡"]["rotate_after_carried_tokens"], shipped)
        self.assertEqual(router_data.STRATEGY_PRESETS["重置前蹬完"]["rotate_after_carried_tokens"], shipped)

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with mock.patch.object(router_data, "STATE_DIR", state):
                i18n.set_language("zh")
                self.assertEqual(panel_quota.worker_cap_heading(750_000), "占 750k 上限")
                self.assertEqual(panel_quota.worker_cap_heading(1_500_000), "占 1.5M 上限")
                self.assertEqual(panel_quota.worker_cap_heading(2_000_000), "占 2M 上限")
                i18n.set_language("en")
                self.assertEqual(panel_quota.worker_cap_heading(750_000), "% of 750k cap")
                self.assertEqual(panel_quota.worker_cap_heading(1_500_000), "% of 1.5M cap")
                self.assertEqual(panel_quota.worker_cap_heading(2_000_000), "% of 2M cap")

            bad = state / "accounts.json"
            doc = json.loads(CATALOG_JSON.read_text(encoding="utf-8-sig"))
            doc["scoring"].pop("rotate_after_carried_tokens", None)
            bad.write_text(json.dumps(doc), encoding="utf-8")
            with mock.patch.object(router_data, "_public_accounts", return_value=json.loads(bad.read_text(encoding="utf-8"))), \
                    mock.patch.object(router_data, "STATE_DIR", state):
                with self.assertRaises(KeyError):
                    router_data.rotation_limit()

    def test_non_default_threshold_flows_through_gate_allocator_registry_and_tray_heading(self):
        import copy
        import importlib.util
        from datetime import datetime, timedelta, timezone
        import dispatch_registry as registry
        import i18n
        import panel_widgets
        import router_window
        import tk_test_support
        from router_test_support import usage_windows

        gate_path = Path(__file__).resolve().parents[1] / "setup" / "router_gate_hook.py"
        spec = importlib.util.spec_from_file_location("test_gate_hook_e2e", gate_path)
        gate_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate_mod)

        threshold = 750_000
        now = datetime(2026, 10, 9, 3, 0, tzinfo=timezone.utc)
        base_accounts = account_fleet.load_accounts(account_fleet.reference_fleet_path())
        caps = account_fleet.load_capabilities(accounts=base_accounts)

        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            state_dir = root_dir / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            override_file = state_dir / "accounts-override.json"
            override_file.write_text(
                json.dumps({"schema_version": 2, "scoring": {"rotate_after_carried_tokens": threshold}}),
                encoding="utf-8",
            )
            paseo_home = root_dir / ".paseo"
            ws_dir = paseo_home / "agents" / "ws"
            ws_dir.mkdir(parents=True, exist_ok=True)
            wid = "77777777-4444-4444-8888-111111111111"
            (ws_dir / f"{wid}.json").write_text(
                json.dumps({
                    "id": wid,
                    "provider": "codex",
                    "status": "idle",
                    "lastStatus": "idle",
                    "title": "threshold e2e worker",
                    "updatedAt": router_data.now_utc().isoformat(),
                    "lastActivityAt": router_data.now_utc().isoformat(),
                    "labels": {"router.parent_id": "parent-e2e"},
                    "config": {"model": "gpt-6.1-sol"},
                }),
                encoding="utf-8",
            )
            db = state_dir / "dispatch.sqlite3"
            future = (router_data.now_utc() + timedelta(hours=2)).isoformat()
            row_doc = {
                "dispatch_id": "disp-e2e",
                "decision_id": "dec-e2e",
                "state": "completed",
                "agent_id": wid,
                "parent_id": "parent-e2e",
                "hard_until": future,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "bundle": {"bundle_id": "sol_xhigh", "account": "codex", "provider": "codex", "model": "gpt-6.1-sol"},
                "task": {"task_id": "t-e2e"},
                "request": {"title": "threshold e2e worker"},
            }
            with registry.transaction(db) as conn:
                registry.save(conn, row_doc)

            real_load_accounts = account_fleet.load_accounts

            def custom_load_accounts(path=None, *, read_only=False):
                if path is not None:
                    return real_load_accounts(path, read_only=read_only)
                merged = copy.deepcopy(base_accounts)
                override_doc = json.loads(override_file.read_text(encoding="utf-8"))
                merged["scoring"].update(override_doc["scoring"])
                return merged

            usage = usage_windows(now, {
                "claude": [("five_hour", 90, 3), ("seven_day", 60, 100), ("weekly_fable", 100, 100)],
                "claude-lab": [("five_hour", 90, 3), ("seven_day", 60, 100), ("weekly_fable", 100, 100)],
                "codex": [("usage", 80, 100)],
                "antigravity": [("gemini-5h", 90, 3), ("gemini-weekly", 60, 100), ("3p-5h", 90, 3), ("3p-weekly", 60, 100)],
            })
            task_template = {
                "work_kind": "code_implementation",
                "difficulty": "coupled",
                "expected_hours": 1,
                "needs": {"local_only": True},
                "profile": profile(local_only=True),
            }

            router_data._invalidate_accounts_cache()
            with mock.patch.object(router_data, "STATE_DIR", state_dir), \
                    mock.patch.object(account_fleet, "load_accounts", side_effect=custom_load_accounts):
                # 1. Gate hook + 2. Allocator + 3. Dispatch registry at 700k (< 750k) vs 800k (>= 750k)
                under_state = {"compactions": 1, "compacted_tokens": 600_000, "context_tokens": 100_000, "historical_context_tokens": 700_000}
                over_state = {"compactions": 1, "compacted_tokens": 700_000, "context_tokens": 100_000, "historical_context_tokens": 800_000}

                with mock.patch.object(worker_sessions, "session_state", return_value=under_state):
                    self.assertIsNone(
                        gate_mod.check_worker_compaction_limit(wid, paseo_agents_dir=paseo_home / "agents", home=root_dir, identities={"parent-e2e"})
                    )
                    plan_under = allocator.plan(
                        dict(task_template, chain={"id": "c-e2e", "coupling": "high", "total_hours": 3,
                                                   "worker": {"bundle": "sol_xhigh", "context_tokens": 100_000, "compacted_tokens": 600_000, "compactions": 1}}),
                        usage, now=now, accounts=custom_load_accounts(), capabilities=caps,
                    )
                    self.assertEqual(plan_under["decision"]["action"], "resume")
                    reusable_under = registry.reusable_workers("parent-e2e", now=now + timedelta(minutes=1), path=db, paseo_home=paseo_home)
                    self.assertEqual([w["worn"] for w in reusable_under], [False])
                    tray_workers = router_data.workers(db=db, paseo_home=paseo_home)
                    self.assertEqual(tray_workers[0]["limit"], 750_000)

                with mock.patch.object(worker_sessions, "session_state", return_value=over_state):
                    reason = gate_mod.check_worker_compaction_limit(wid, paseo_agents_dir=paseo_home / "agents", home=root_dir, identities={"parent-e2e"})
                    self.assertIsNotNone(reason)
                    self.assertIn("historical_context_tokens=800,000/750,000", reason)
                    self.assertIn("rotate_after_carried_tokens=750,000", reason)
                    plan_over = allocator.plan(
                        dict(task_template, chain={"id": "c-e2e", "coupling": "high", "total_hours": 3,
                                                   "worker": {"bundle": "sol_xhigh", "context_tokens": 100_000, "compacted_tokens": 700_000, "compactions": 1}}),
                        usage, now=now, accounts=custom_load_accounts(), capabilities=caps,
                    )
                    self.assertEqual(plan_over["decision"]["action"], "rotate")
                    reusable_over = registry.reusable_workers("parent-e2e", now=now + timedelta(minutes=1), path=db, paseo_home=paseo_home)
                    self.assertEqual([w["worn"] for w in reusable_over], [True])

                # 4. Live Tray Panel worker table heading shows configured cap in zh and en
                tk_root = tk_test_support.shared_tk_root(self)
                tk_root.withdraw()
                i18n.set_language("zh")
                with mock.patch.object(router_window.Panel, "run"), \
                        mock.patch.object(router_window.Panel, "prefill"), \
                        mock.patch.object(router_window.Panel, "cached_account_cards", return_value=[]), \
                        mock.patch.object(router_window.theme, "set_window_icon"), \
                        mock.patch.object(panel_widgets, "log_error"):
                    panel = router_window.Panel(tk_root, "quota")
                    self.addCleanup(lambda: tk_root.after_cancel(panel._poll_id) if getattr(panel, "_poll_id", None) else None)
                    self.assertEqual(panel.worker_table.heading("bar", "text"), "占 750k 上限")
                    override_file.write_text(
                        json.dumps({"schema_version": 2, "scoring": {"rotate_after_carried_tokens": 1_500_000}}),
                        encoding="utf-8",
                    )
                    router_data._invalidate_accounts_cache()
                    i18n.set_language("en")
                    panel.quota_loaded(([], []))
                    self.assertEqual(panel.worker_table.heading("bar", "text"), "% of 1.5M cap")


class TooltipLifetimeTests(unittest.TestCase):
    """A hover text lives no longer than its widget (router_window.Panel.attach_tooltip)."""

    def setUp(self):
        import tkinter as tk
        from tkinter import ttk
        import router_window
        import tk_test_support
        self.tk = tk
        self.root = tk_test_support.shared_tk_root(self)
        self.root.withdraw()
        owner = SimpleNamespace(tk=tk, ttk=ttk, root=self.root)
        self.attach = lambda widget, **kw: router_window.Panel.attach_tooltip(owner, widget, **kw)
        self.holder = tk.Frame(self.root)
        self.addCleanup(self.holder.destroy)
        self.pointer = SimpleNamespace(x_root=10, y_root=10)

    def hovered(self, parent):
        label = self.tk.Label(parent, text="model")
        label._tooltip_text = "hover"
        show, hide = self.attach(label, bind=False)
        show(self.pointer)
        tip = label._tooltip_window
        self.assertTrue(tip.winfo_exists())
        return label, tip, hide

    def test_a_widget_destroyed_under_the_pointer_takes_its_hover_text_with_it(self):
        # A rebuilt list destroys the row without a <Leave>; the text is a topmost window of the root, not of the row.
        label, tip, _ = self.hovered(self.holder)
        label.destroy()
        self.assertFalse(tip.winfo_exists())

    def test_a_closed_container_takes_the_hover_texts_of_its_rows_with_it(self):
        menu = self.tk.Frame(self.holder)
        _, tip, _ = self.hovered(menu)
        menu.destroy()
        self.assertFalse(tip.winfo_exists())

    def test_leaving_hides_the_text_and_a_second_show_leaves_one_window(self):
        label, first, hide = self.hovered(self.holder)
        hide()
        self.assertFalse(first.winfo_exists())
        self.assertIsNone(label._tooltip_window)
        hide()   # nothing shown: nothing to do


if __name__ == "__main__":
    unittest.main()
