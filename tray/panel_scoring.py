"""The decision compass page: radar and decision theatre, the recent decisions, and the routing result of the chosen one.

A mixin of router_window.Panel; methods run on the panel instance.
"""
from __future__ import annotations

import i18n
from i18n import translate as _tr, tr

import radar_chart
import decision_theatre
import decision_summary
import quota_line
import display_names
import ui_theme as theme
from panel_widgets import clip, fmt, freeze_redraw
import panel_widgets


AUTO_REPLAY_ROWS = 5  # newest ledger rows tried for the opening decision; legacy rows replan, so keep it small


def verdict_summary(result: dict, pair: list[dict]) -> tuple[list[tuple[str, str]], str]:
    """(label, value) rows for the compact verdict grid under the radar, and the full router reason for its tooltip.

    Values come from the plan's structured fields; the long reason only fills the quota row when no capacity is recorded.
    """
    decision = (result or {}).get("decision") or {}
    reason = " ".join(str(decision.get("reason") or "").split())
    if not pair:
        if (result or {}).get("status") == "blocked" or (result or {}).get("error") == "scorer_unavailable":
            scorer = (result or {}).get("scorer") or {}
            detail = scorer.get("fallback_detail") or scorer.get("fallback_reason") or (result or {}).get("error") or "scorer_unavailable"
            return [("", _tr("未完成评分：小模型分类器不可用（{0}）").format(detail))], ""
        return [("", reason or _tr("没有可用候选"))], ""
    first = pair[0]
    # A pair picked by hand, or a decision that recorded no winner, does not make its first candidate the winner.
    rows = [(_tr("胜出") if first["id"] == result.get("choice") else _tr("候选"), f"{decision_summary.candidate_label(first)}  {fmt(first['score'])}")]
    if len(pair) > 1:
        second = pair[1]
        lead = (first.get("score") or 0.0) - (second.get("score") or 0.0)
        gap = (_tr("并列") if abs(lead) < 0.00005 else _tr("领先 {0}").format(fmt(lead, 4)) if lead > 0
               else _tr("低 {0}").format(fmt(abs(lead), 4)))
        rows.append((_tr("次选"), f"{decision_summary.candidate_label(second)}  {fmt(second['score'])} · {gap}"))
    rows.append((_tr("任务"), decision_summary.task_label(result)))
    candidate = next((c for c in (result or {}).get("ranking") or [] if c.get("id") == first["id"]), {})
    capacity = candidate.get("capacity") if isinstance(candidate.get("capacity"), dict) else {}
    pct = candidate.get("expected_pct", capacity.get("step_pct"))
    cost = (first.get("components") or {}).get("opportunity_cost", capacity.get("opportunity_cost"))
    if capacity.get("window"):
        parts = [_tr("{0} 剩 {1}%").format(capacity["window"], fmt(capacity.get("remaining"), 0))]
        if isinstance(pct, (int, float)):
            parts.append(_tr("本单 ~{0}%").format(fmt(pct, 1)))
        if isinstance(cost, (int, float)):
            parts.append(_tr("机会成本 {0}").format(fmt(cost, 3)))
        rows.append((_tr("额度"), " · ".join(parts)))
    elif reason:
        rows.append((_tr("额度"), clip(reason.split(";", 1)[0], 72)))
    return rows, reason


def pair_ids(pair: list[dict]) -> str:
    """Raw candidate ids of the verdict pair, kept for the tooltip and the plain-text mirror."""
    return "ID  " + " · ".join(str(r.get("id")) for r in pair) if pair else ""


def scorer_failure(result: dict) -> str | None:
    """Why the classifier left the task unscored, or None when it was scored."""
    if result.get("status") != "blocked" and result.get("error") != "scorer_unavailable":
        return None
    scorer = result.get("scorer") or {}
    return str(scorer.get("fallback_detail") or scorer.get("fallback_reason") or result.get("error") or "scorer_unavailable")


def eligible_row(row: dict) -> bool:
    return not row["excluded"] and row["score"] is not None


def recorded_winner(result: dict, rows: list[dict]) -> dict | None:
    """The eligible candidate the decision names as its choice, or None when it names none of them."""
    return next((r for r in rows if eligible_row(r) and r["id"] == result.get("choice")), None)


def score_gap(value: float, sign: bool = False) -> str:
    """A score difference at three digits; a smaller one keeps a fourth, so it never reads as zero."""
    return fmt(value, 3 if abs(value) >= 0.0005 else 4, sign)


def quota_parts(result: dict, candidate: dict) -> list[str]:
    """The winner's binding window with what is left of it, this task's share and its quota cost, as far as recorded."""
    capacity, economy, line = (candidate.get(k) if isinstance(candidate.get(k), dict) else {}
                               for k in ("capacity", "economy", "quota_line"))
    block = result.get("quota_line") if isinstance(result.get("quota_line"), dict) else {}
    windows = block.get("windows") if isinstance(block.get("windows"), dict) else {}
    recorded = windows.get(line.get("window"))
    recorded = recorded if isinstance(recorded, dict) else {}
    window = capacity.get("window") or recorded.get("label") or economy.get("binding_window") or line.get("window")
    remaining, total, used = capacity.get("remaining"), recorded.get("capacity_usd"), recorded.get("used_usd")
    if remaining is None and all(isinstance(v, (int, float)) for v in (total, used)) and total > 0:
        remaining = max(0.0, 100 * (1 - used / total))
    parts = []
    if window:
        parts.append(_tr("{0} 剩 {1}%").format(window, fmt(remaining, 0)) if isinstance(remaining, (int, float)) else str(window))
    else:
        reason = " ".join(str((result.get("decision") or {}).get("reason") or "").split())
        if reason:
            parts.append(clip(reason.split(";", 1)[0], 72))
    pct = candidate.get("expected_pct", capacity.get("step_pct"))
    if isinstance(pct, (int, float)):
        parts.append(_tr("本单 ~{0}%").format(fmt(pct, 1)))
    cost = (candidate.get("components") or {}).get("opportunity_cost", capacity.get("opportunity_cost"))
    if isinstance(cost, (int, float)):
        parts.append(_tr("成本 {0}").format(fmt(cost)))
    return parts


def result_overview(result: dict, pair: list[dict], ledger_row: dict | None = None) -> dict:
    """What the routing-result card says about a decision: badge, headline, score, task, one detail line, the hover text
    and the candidate counts. `pair` is the router's own winner and runner-up; `ledger_row` names a row without a ranking."""
    from router_data import candidate_rows, named_route

    result, row = result or {}, ledger_row or {}
    decision = result.get("decision") or {}
    rows = candidate_rows(result)
    eligible = sum(eligible_row(r) for r in rows)
    omitted = result.get("ranking_omitted") or {}
    reason = " ".join(str(decision.get("reason") or "").split())
    failure = scorer_failure(result)
    first = recorded_winner(result, rows)
    recomputed = result.get("theatre_source") == "recomputed"
    out = {"score_text": "", "headline": "—",
           "task_meta": decision_summary.task_label(result) + (" · " + _tr("重算") if recomputed else "") if result else "",
           "eligible_count": eligible, "blocked_count": len(rows) - eligible,
           "omitted_eligible": omitted.get("eligible") or 0, "omitted_excluded": omitted.get("excluded") or 0}
    lines = []
    if not result:
        out.update(badge_text=_tr("待选择"), badge_kind="idle", detail=_tr("暂无路由决策记录"))
    elif result.get("theatre_source") == "unreplayable":
        named = named_route(row)
        out.update(badge_text=_tr("点名") if named else _tr("无法重放"), badge_kind="info" if named else "warn",
                   detail=result["replay_note"])
        if named:
            out.update(headline=display_names.candidate_label(row["bundle"]), task_meta=_tr("点名"))
        else:
            out.update(headline=display_names.choice_label(row), task_meta=decision_summary.task_label({"task": row}) if row else "")
        lines.append(out["detail"])
    elif failure is not None:
        out.update(badge_text=_tr("未完成评分"), badge_kind="error", headline=_tr("小模型分类器不可用"), detail=failure)
        lines.append(failure)
    elif not pair:
        out.update(badge_text=_tr("无可用候选"), badge_kind="error", detail=reason or _tr("没有可用候选"))
        if out["blocked_count"]:
            out["headline"] = _tr("已拦截 {0}").format(out["blocked_count"])
        lines.append(out["detail"])
    elif first is None:
        out.update(badge_text=_tr("未记录胜出"), badge_kind="warn", detail=reason or _tr("仅有候选评分，未记录胜出项"))
        lines.append(out["detail"])
    else:
        candidate = next((c for c in result.get("ranking") or [] if c.get("id") == first["id"]), {})
        parts = quota_parts(result, candidate)
        if first.get("boost"):
            parts.append(_tr("加成 {0}").format(fmt(first["boost"], 2, True)))
        if decision.get("start_after_hours"):
            parts.append(_tr("延迟 {0}h").format(f"{decision['start_after_hours']:g}"))
        if decision.get("warnings"):
            parts.append(_tr("{0} 项提醒").format(len(decision["warnings"])))
        out.update(badge_text=_tr("胜出"), badge_kind="ok", headline=decision_summary.candidate_label(first),
                   score_text=fmt(first["score"]), detail=" · ".join(parts))
        if len(pair) > 1:
            lead = first["score"] - pair[1]["score"]
            if abs(lead) < 0.00005:
                out["score_text"] += " · " + _tr("并列")
            elif lead > 0:  # a named or continued winner may score below the runner-up
                out["score_text"] += " · " + _tr("领先次选 {0}").format(score_gap(lead))
        verdict, _ = verdict_summary(result, pair)
        lines += [f"{label}  {value}" if label else value for label, value in verdict] + [pair_ids(pair), reason]
    objective = next((text for text in (source.get("objective") for source in (
        row, result.get("task") or {}, decision.get("task") or {}, result)) if text), "")
    better = decision.get("better_if_waiting")
    objective_line = " ".join(str(objective).split())
    lines = [objective_line, *lines, *(str(w) for w in decision.get("warnings") or ()),
             str(decision.get("fast_reason") or ""),
             _tr("等待 {0}h 后更优：{1}").format(better.get("hours"), better.get("bundle")) if isinstance(better, dict) else ""]
    out["tooltip"] = "\n".join(line for line in lines if line)
    return out


class ScoringPage:
    # ---------- page 1: decision compass ----------
    def build_scoring(self, page):
        tk, ttk = self.tk, self.ttk
        self.header(page, _tr("决策罗盘"), ((_tr("刷新"), self.load_ledger, "SmallAccent.TButton"),))
        # One chart: decision components when available, otherwise the model catalog.
        self._reading_models = False
        self.mode = tk.StringVar(value="score")
        body = ttk.Frame(page)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1, uniform="split")
        body.columnconfigure(1, weight=1, uniform="split")
        body.rowconfigure(0, weight=1)

        radar_card = theme.card(body, padding=(10, 8))
        radar_card.outer.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left_head = ttk.Frame(radar_card, style="Card.TFrame")
        left_head.pack(fill="x", pady=(0, 4))
        self.radar_title = ttk.Label(left_head, text=radar_chart.axis_title(), style="CardH3.TLabel")
        self.radar_title.pack(side="left")
        self.theatre_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(left_head, text=_tr("动画"), variable=self.theatre_enabled,
                        command=self.toggle_theatre).pack(side="right")
        replay = self.replay_button = ttk.Button(left_head, text="↻", style="Tiny.TButton", width=3,
                            command=self.replay_theatre)
        replay.pack(side="right", padx=(0, 5))
        replay._tooltip_text = _tr("重播 · 点击画面或按 Esc 跳过")
        self.attach_tooltip(replay)
        # render_radar() packs the static radar's parts and replay_theatre() the film; neither keeps the other's.
        self.radar_meta = ttk.Frame(radar_card, style="Card.TFrame")
        self.radar_source = ttk.Label(self.radar_meta, style="CardTiny.TLabel")
        self.radar_source.pack(anchor="w", pady=(0, 6))
        picks = self.radar_picks = ttk.Frame(self.radar_meta, style="Card.TFrame")
        picks.pack(fill="x")
        tk.Label(picks, text="●", bg=theme.CARD, fg=theme.ACCENT, font=(theme.FONT, 10)).pack(side="left")
        self.pick_a = ttk.Combobox(picks, state="readonly", width=17)
        self.pick_a.pack(side="left", padx=(3, 10))
        tk.Label(picks, text="◌", bg=theme.CARD, fg=theme.CYAN, font=(theme.FONT, 10, "bold")).pack(side="left")
        self.pick_b = ttk.Combobox(picks, state="readonly", width=17)
        self.pick_b.pack(side="left", padx=(3, 0))
        self.pick_a.bind("<<ComboboxSelected>>", lambda e: self.render_radar())
        self.pick_b.bind("<<ComboboxSelected>>", lambda e: self.render_radar())
        self.verdict = tk.StringVar(value="")  # plain-text mirror of the verdict grid
        # Label/value rows instead of one dense paragraph; the full router reason is the grid's hover tooltip.
        self.verdict_box = ttk.Frame(radar_card, style="Card.TFrame")
        self.verdict_box.columnconfigure(1, weight=1)
        self.verdict_box.bind("<Configure>", lambda e: self.wrap_verdict(e.width))
        self._verdict_width = None
        self.radar = radar_chart.RadarChartCanvas(radar_card, size=theme.px(300), bg=theme.CARD)
        self.theatre = decision_theatre.DecisionTheatre(radar_card)

        # A fixed split: the decisions above, the routing result of the chosen one below. The column keeps its half of the
        # window whatever its text asks for.
        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_propagate(False)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=36, uniform="right_split")
        right.rowconfigure(1, weight=64, uniform="right_split")
        self.build_tasks_card(right)
        self.build_result_card(right)
        self.set_mode("score")
        self.load_scoring_models()
        self.load_ledger()
        if self.plan_result:
            self.plan_loaded(self.plan_result, ledger_row=getattr(self, "_applied_ledger_row", None))
        else:
            self.show_overview()

    def build_tasks_card(self, right):
        ttk = self.ttk
        tasks_card = theme.card(right, padding=(10, 8))
        tasks_card.outer.grid(row=0, column=0, sticky="nsew")
        head = ttk.Frame(tasks_card, style="Card.TFrame")
        head.pack(fill="x", pady=(0, 6))
        ttk.Label(head, text=_tr("最近决策"), style="CardH3.TLabel").pack(side="left")
        self.ledger_count_label = ttk.Label(head, style="CardTiny.TLabel")
        self.ledger_count_label.pack(side="right")
        tasks_body = ttk.Frame(tasks_card, style="Card.TFrame")
        tasks_body.pack_propagate(False)
        tasks_body.pack(fill="both", expand=True)
        self.ledger_frame, self.ledger_table = self.tree(tasks_body, (
            ("at", _tr("时间"), 90, "w"), ("kind", _tr("类型"), 100 if i18n.is_en() else 68, "w"),
            ("choice", _tr("胜出"), 130 if i18n.is_en() else 124, "w"), ("task", _tr("任务"), 96, "w")), 5)
        self.fit_columns(self.ledger_table, "task", 64, give=("kind", "choice"))
        self.ledger_frame.pack(fill="both", expand=True)
        self.ledger_table.bind("<<TreeviewSelect>>", lambda e: self.replay_selected())
        self.attach_row_tooltip(self.ledger_table, self.ledger_row_tip)

    def build_result_card(self, right):
        tk, ttk = self.tk, self.ttk
        result_card = theme.card(right, padding=(10, 8))
        result_card.outer.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        head = ttk.Frame(result_card, style="Card.TFrame")
        head.pack(fill="x", pady=(0, 6))
        ttk.Label(head, text=_tr("路由结果"), style="CardH3.TLabel").pack(side="left")
        self.result_task_meta = ttk.Label(head, style="CardTiny.TLabel")
        self.result_task_meta.pack(side="right")

        soft = "#F8FAFC"
        box = tk.Frame(result_card, bg=soft, highlightthickness=1, highlightbackground=theme.BORDER, padx=8, pady=5)
        box.pack(fill="x")
        line = tk.Frame(box, bg=soft)
        line.pack(fill="x")
        self.result_badge = theme.pill(line, "", "idle")
        self.result_badge.pack(side="left")
        self.result_score = tk.Label(line, bg=soft, fg=theme.ACCENT, font=(theme.FONT, 9, "bold"))
        self.result_score.pack(side="right")
        self.result_headline = tk.Label(line, bg=soft, fg=theme.INK, font=(theme.FONT, 10, "bold"), anchor="w",
                                        justify="left")
        self.result_headline.pack(side="left", fill="x", expand=True, padx=(6, 6))
        self.result_detail = tk.Label(box, bg=soft, fg=theme.MUTED, font=(theme.FONT, 9), anchor="w", justify="left")
        self.result_detail.pack(fill="x", pady=(3, 0))
        for label in (self.result_headline, self.result_detail):  # wrapped to the real width, so nothing is clipped
            label.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(1, e.width - theme.px(4))))
        self.result_tip_widgets = (box, line, self.result_badge, self.result_score, self.result_headline, self.result_detail)
        for widget in self.result_tip_widgets:
            self.attach_tooltip(widget)

        bar = ttk.Frame(result_card, style="Card.TFrame")
        bar.pack(fill="x", pady=(8, 6))
        self.list_switch = theme.Segmented(bar, (("breakdown", _tr("候选")), ("blocked", _tr("已拦截")),
                                                 ("quota", _tr("额度恢复线"))), self.show_list)
        self.list_switch.frame.pack(side="left")
        self.result_omitted = ttk.Label(bar, style="CardTiny.TLabel")
        stack = ttk.Frame(result_card, style="Card.TFrame")
        self.list_stack = stack
        stack.pack_propagate(False)
        stack.pack(fill="both", expand=True)
        self.breakdown_frame, self.breakdown = self.tree(stack, (
            ("id", _tr("候选"), 156, "w"), ("score", _tr("总分"), 48, "e"), ("fit", _tr("契合"), 44, "e"),
            ("opp", _tr("成本"), 48, "e"), ("delta", _tr("差值"), 60, "e")), 6)
        self.fit_columns(self.breakdown, "id", 84)
        self.breakdown.column("delta", minwidth=theme.px(52))
        self.breakdown.bind("<<TreeviewSelect>>", lambda e: self.pick_from_breakdown())
        self.attach_row_tooltip(self.breakdown, self.breakdown_row_tip)
        self.blocked_frame, self.blocked_table = self.tree(stack, (
            ("id", _tr("候选"), 132 if i18n.is_en() else 124, "w"), ("reason", _tr("拦截原因"), 220, "w")), 6)
        self.fit_columns(self.blocked_table, "reason", 110)
        self.blocked_table.column("id", minwidth=theme.px(84))
        self.blocked_table.bind("<<TreeviewSelect>>", lambda e: self.pick_from_blocked())
        self.attach_row_tooltip(self.blocked_table, self.blocked_row_tip)
        # The quota-line view of the same decision; it fills in on the film's clock while the film plays.
        self.quota_frame = ttk.Frame(stack, style="Card.TFrame")
        self.quota_line = quota_line.QuotaLineCanvas(self.quota_frame)
        self.quota_line.canvas.pack(fill="both", expand=True)
        self.attach_quota_tooltip(self.quota_line, _tr(
            "每个小图是一个额度窗口：从左到右是本周期（右端是重置），从下到上是额度。浅色直线是额度线：按订阅的节奏应该用到哪里。"
            "粗线是实际用量：绿色表示未超前，红色表示已超前。两者都参与计价。"
            "点线是在重置前把剩余额度用完所需的节奏。高亮的窗口是本次任务用的。点击画面重播。"))
        self.theatre.on_frame = self.quota_line.follow
        self.show_list("breakdown")

    @staticmethod
    def fit_columns(table, flexible, minwidth, give=()):
        """Fit the columns to the table's real width: `flexible` takes what is left, down to `minwidth`; only when that is
        not enough do the `give` columns shrink, in order. Every other column keeps its own width."""
        widths = {column: table.column(column, "width") for column in table["columns"]}
        for column in widths:
            table.column(column, stretch=column == flexible)
        floor, least = theme.px(minwidth), theme.px(60)
        table.column(flexible, minwidth=floor)

        def fit(event):
            spare = event.width - theme.px(3) - floor - sum(w for column, w in widths.items() if column != flexible)
            for column in give:
                cut = min(max(0, -spare), widths[column] - least)
                table.column(column, width=widths[column] - cut)
                spare += cut
            table.column(flexible, width=floor + max(0, spare))
        table.bind("<Configure>", fit, add="+")

    def show_list(self, which):
        self.list_switch.set(which)
        with freeze_redraw(getattr(self, "list_stack", None)):
            for name, frame in (("breakdown", self.breakdown_frame), ("blocked", self.blocked_frame),
                                ("quota", self.quota_frame)):
                if name == which:
                    frame.pack(fill="both", expand=True)
                else:
                    frame.pack_forget()

    def set_mode(self, mode):
        self.mode.set(mode)
        if mode == "dna" and not self.models:
            self.load_scoring_models()
        self.fill_pickers()
        self.render_radar()

    def load_scoring_models(self):
        if getattr(self, "_reading_models", False):
            return
        self._reading_models = True
        def work():
            try:
                return self.data_module().model_table()
            except Exception as exc:
                panel_widgets.log_error(exc)
                return None
        def done(models):
            self._reading_models = False
            if models:
                self.models_loaded(models)
        self.run(work, done)

    def models_loaded(self, models):
        self.models = models or {}
        if "scoring" in self.built and (self.mode.get() == "dna" or not self.plan_result):
            self.set_mode("dna")

    def fill_pickers(self):
        self.pick_ids = {}
        if self.mode.get() == "dna":
            catalog = display_names.catalog_labels()
            for m in self.models:
                label = catalog.get(m, m)
                self.pick_ids[m if label in self.pick_ids else label] = m
            labels = list(self.pick_ids)
            defaults = list(self.pick_ids.values())[:2]
        else:
            rows = [r for r in self.data_module().candidate_rows(self.plan_result or {}) if not r["excluded"]]
            labels = display_names.unique_labels(rows, self.data_module().account_label)
            self.pick_ids = dict(zip(labels, (r["id"] for r in rows)))
            pair = self.data_module().decision_pair(self.plan_result or {})
            defaults = [r["id"] for r in pair]
        self.pick_a.configure(values=labels)
        self.pick_b.configure(values=[_tr("（自动：次选模型）")] + labels if self.mode.get() == "score" else labels)
        for picker, wanted in ((self.pick_a, defaults[0] if defaults else None),
                               (self.pick_b, defaults[1] if len(defaults) > 1 else None)):
            match = next((label for label in labels if wanted and self.pick_ids.get(label, label) == wanted), "")
            picker.set(match)
        if self.mode.get() == "score" and not self.pick_b.get():
            self.pick_b.set(_tr("（自动：次选模型）"))

    def picked(self, picker):
        value = picker.get()
        if not value or value == _tr("（自动：次选模型）"):
            return None
        return getattr(self, "pick_ids", {}).get(value, value)

    def render_radar(self):
        if hasattr(self, "theatre"):
            self.theatre.stop()
            self.theatre.canvas.pack_forget()
            self.radar_meta.pack(fill="x")
            self.verdict_box.pack(side="bottom", fill="x", pady=(4, 0))
            self.radar.pack(fill="both", expand=True, pady=(6, 0))
        data = self.data_module()
        self.radar_title.configure(text=radar_chart.axis_title(self.mode.get()))
        self.radar_source.configure(text=_tr("模型能力 · 静态价格经济性") if self.mode.get() == "dna"
                                    else _tr("决策候选 · 本次额度成本"))
        if self.mode.get() == "dna":
            if not self.models:
                self.radar.show((), [])
                return
            series, raw = data.dna_series(self.models, self.picked(self.pick_a), self.picked(self.pick_b))
            self.radar.show(radar_chart.DNA_AXES, series, raw)
            self.show_verdict([("", " vs ".join(s["label"] for s in series))])
            return
        if not self.plan_result:
            self.radar.show((), [])
            self.show_verdict([])
            return
        pair = data.decision_pair(self.plan_result, self.picked(self.pick_a), self.picked(self.pick_b))
        series, raw = data.decision_series(pair)
        self.radar.show(radar_chart.SCORE_AXES, series, raw)
        self.show_verdict(*verdict_summary(self.plan_result, pair))

    def verdict_text(self):
        """The verdict as plain text (label: value per line), as the grid shows it for the router's own pair."""
        pair = self.data_module().decision_pair(self.plan_result or {})
        rows, _ = verdict_summary(self.plan_result or {}, pair)
        lines = [f"{label}  {value}" if label else value for label, value in rows]
        return "\n".join(lines + ([pair_ids(pair)] if pair else []))

    def show_verdict(self, rows, reason: str = ""):
        box = self.verdict_box
        for child in box.winfo_children():
            child.destroy()
        self._verdict_values, self._verdict_keys = [], []
        self.verdict.set("\n".join(f"{label}  {value}" if label else value for label, value in rows))
        if self.mode.get() == "score" and self.plan_result:
            pair = self.data_module().decision_pair(self.plan_result, self.picked(self.pick_a), self.picked(self.pick_b))
            if pair:
                self.verdict.set(self.verdict.get() + "\n" + pair_ids(pair))
                self.verdict_strip = decision_summary.SummaryCanvas(box, decision_summary.summary_model(self.plan_result,pair))
                canvas = self.verdict_strip.canvas
                canvas.grid(row=0,column=0,columnspan=2,sticky="ew")
                box.columnconfigure(0,weight=1)
                box.columnconfigure(1,weight=0)
                canvas._tooltip_text = self.verdict.get() + ("\n"+reason if reason else "")
                self.attach_tooltip(canvas)
                return
        box.columnconfigure(0,weight=0)
        box.columnconfigure(1,weight=1)
        for index, (label, value) in enumerate(rows):
            widgets = []
            if label:
                hint = label + (" ⓘ" if reason and index == len(rows) - 1 else "")
                key = self.ttk.Label(box, text=hint, style="CardSub.TLabel")
                key.grid(row=index, column=0, sticky="nw", padx=(0, theme.px(10)), pady=1)
                widgets.append(key)
                self._verdict_keys.append(key)
            text = self.ttk.Label(box, text=value, style="Card.TLabel", font=(theme.FONT, 9), foreground=theme.INK,
                                  justify="left", anchor="w")
            text.grid(row=index, column=1 if label else 0, columnspan=1 if label else 2, sticky="w", pady=1)
            widgets.append(text)
            self._verdict_values.append((text, bool(label)))
            if reason:
                for widget in widgets:
                    widget._tooltip_text = reason
                    self.attach_tooltip(widget)
        self.verdict.set("\n".join(f"{label}  {value}" if label else value for label, value in rows))
        self._verdict_width = None
        self.wrap_verdict(box.winfo_width())

    def wrap_verdict(self, width):
        """Wrap each value to the grid's real width so nothing is clipped at any window size or language."""
        if width <= 1 or width == self._verdict_width:
            return
        self._verdict_width = width
        key_width = max((w.winfo_reqwidth() for w in getattr(self, "_verdict_keys", [])), default=0) + theme.px(10)
        for label, keyed in getattr(self, "_verdict_values", []):
            label.configure(wraplength=max(theme.px(120), width - (key_width if keyed else 0) - theme.px(4)))

    def show_overview(self):
        """The routing-result card for the loaded decision, or its empty state."""
        result = self.plan_result or {}
        view = result_overview(result, self.data_module().decision_pair(result), getattr(self, "_applied_ledger_row", None))
        self.replay_button.configure(state="normal" if self.has_film() else "disabled")
        theme.set_pill(self.result_badge, view["badge_text"], view["badge_kind"])
        self.result_headline.configure(text=view["headline"])
        self.result_score.configure(text=view["score_text"])
        self.result_task_meta.configure(text=view["task_meta"])
        self.result_detail.configure(text=view["detail"])
        for widget in self.result_tip_widgets:
            widget._tooltip_text = view["tooltip"]
        self.list_switch.set_label("breakdown", _tr("候选 {0}").format(view["eligible_count"]) if result else _tr("候选"))
        self.list_switch.set_label("blocked", _tr("已拦截 {0}").format(view["blocked_count"]) if result else _tr("已拦截"))
        omitted = view["omitted_eligible"] + view["omitted_excluded"]
        if omitted > 0:
            self.result_omitted.configure(text=_tr("另略 {0} 条").format(omitted))
            self.result_omitted.pack(side="right")
        else:
            self.result_omitted.pack_forget()

    def replay_selected(self):
        if getattr(self, "_suppress_next_select", False):
            self._suppress_next_select = False
            return
        # Only the latest request may land: a new selection, no selection, or any other load drops the ones in flight.
        self._replay_request = request = getattr(self, "_replay_request", 0) + 1
        selected = self.ledger_table.selection()
        if not selected:
            return
        row = self.ledger_rows[int(selected[0])]
        self.run(lambda: self.data_module().replay(row),
                 lambda result: self.plan_loaded(result, ledger_row=row) if self._replay_request == request else None,
                 tr("正在读取台账中保存的该次决策…", "Loading this decision from the ledger…"))

    def plan_loaded(self, result, ledger_row=None):
        """Show a decision; `ledger_row` is the recent-decisions row it was replayed from, None for any other result."""
        self._replay_request = getattr(self, "_replay_request", 0) + 1
        self.plan_result, self._applied_ledger_row = result or {}, ledger_row
        # The quota view keeps a record it cannot read to itself: the rest of the decision always loads.
        self.quota_line.show(self.plan_result)
        if self.quota_line.error is not None:
            panel_widgets.log_error(self.quota_line.error)
        data = self.data_module()
        rows = data.candidate_rows(self.plan_result)
        self.breakdown_rows = rows
        self.breakdown_labels = display_names.unique_labels(rows, data.account_label)
        self.fill_candidates()
        self.show_overview()
        if self.mode.get() != "score":
            self.set_mode("score")
        else:
            self.fill_pickers()
            self.render_radar()
        if self.plan_result.get("theatre_source") == "unreplayable":
            self.show_verdict([("", self.plan_result["replay_note"])])  # no ranking: neither a radar nor a film
            self.status.set(self.plan_result["replay_note"])
            return
        first = recorded_winner(self.plan_result, rows)
        scorer = self.plan_result.get("scorer") or {}
        failure = scorer_failure(self.plan_result)
        if failure is not None:
            message = _tr('未完成评分：小模型分类器不可用（{0}）').format(failure)
        else:
            message = (_tr('评分完成：{0} 个候选，未记录胜出').format(len(rows)) if first is None else
                       _tr('评分完成：{0} 个候选，胜出 {1}').format(len(rows), self.breakdown_labels[rows.index(first)]))
            if self.plan_result.get("theatre_source") == "recomputed":
                message += tr("（按当前额度重算）", " (recomputed with current quota)")
            if scorer:
                source = scorer.get("source")
                message += (_tr('（小模型 {0} · {1}ms）').format(f"{scorer.get('model')}", f"{scorer.get('duration_ms')}") if source == "system_one"
                            else _tr('（小模型不可用：{0}，请主会话自主选择）').format(f"{scorer.get('fallback_detail') or scorer.get('fallback_reason')}"))
        self.status.set(message)
        self.replay_theatre()

    def fill_candidates(self):
        """The eligible candidates with their distance to the winner, and the blocked ones with why; a row's id in either
        table is its index in breakdown_rows."""
        self.breakdown.delete(*self.breakdown.get_children())
        self.blocked_table.delete(*self.blocked_table.get_children())
        first = recorded_winner(self.plan_result, self.breakdown_rows)
        for index, (label, row) in enumerate(zip(self.breakdown_labels, self.breakdown_rows)):
            if not eligible_row(row):
                self.blocked_table.insert("", "end", iid=str(index), tags=("muted",),
                                          values=(label, "；".join(row["excluded"]) or "—"))
                continue
            gap = None if first is None else row["score"] - first["score"]
            delta = ("—" if gap is None else _tr("胜出") if row is first else _tr("并列") if abs(gap) < 0.00005
                     else score_gap(gap, True))
            self.breakdown.insert("", "end", iid=str(index), tags=("win",) if row is first else (),
                                  values=(label, fmt(row["score"]), fmt(row["fit"], 2), fmt(row["opportunity_cost"], 3),
                                          delta + (" ↑" if row["boost"] > 0 else "")))

    def has_film(self):
        """False for no decision and for a record without a ranking: there is nothing to play."""
        return bool(self.plan_result) and self.plan_result.get("theatre_source") != "unreplayable"

    def replay_theatre(self):
        if not self.has_film() or not hasattr(self, "theatre"):
            return
        self.radar.canvas.pack_forget()
        self.radar_meta.pack_forget()
        self.verdict_box.pack_forget()
        self.theatre.canvas.pack(fill="both", expand=True, pady=(6, 0))
        self.theatre.canvas.update_idletasks()
        self.theatre.play(self.plan_result, self.theatre_enabled.get())

    def toggle_theatre(self):
        if not self.theatre_enabled.get():
            self.theatre.skip()

    def pick_from_breakdown(self):
        selected = self.breakdown.selection()
        if not selected or not selected[0].isdigit():
            return
        row = self.breakdown_rows[int(selected[0])]
        # An eligible row becomes the comparison series against the primary; the winner's row goes back to the runner-up.
        if row["id"] == self.plan_result.get("choice"):
            self.pick_b.set(_tr("（自动：次选模型）"))
            self.render_radar()
            return
        label = next((label for label, bundle in self.pick_ids.items() if bundle == row["id"]), None)
        if label and row["id"] != self.picked(self.pick_a):
            self.pick_b.set(label)
            self.render_radar()

    def pick_from_blocked(self):
        selected = self.blocked_table.selection()
        if selected:
            label, reasons = self.blocked_table.item(selected[0], "values")
            self.status.set(_tr('{0} 被拦截：{1}').format(label, reasons))

    def load_ledger(self):
        self._ledger_request = request = getattr(self, "_ledger_request", 0) + 1
        self.run(lambda: self.data_module().recent_ledger_with_skipped(30),
                 lambda payload: self.ledger_loaded(payload) if self._ledger_request == request else None)

    def ledger_loaded(self, payload):
        if isinstance(payload, tuple) and len(payload) == 2:
            rows, skipped = payload
        else:
            rows, skipped = payload, 0
        self.ledger_rows = rows or []
        if skipped:
            self.status.set(_tr("已跳过 {0} 条旧格式台账记录").format(skipped))
        self.ledger_count_label.configure(text=_tr("{0} 条").format(len(self.ledger_rows)) if self.ledger_rows else _tr("暂无记录"))
        self.ledger_table.delete(*self.ledger_table.get_children())
        for index, row in enumerate(self.ledger_rows):
            s = self.data_module().ledger_summary(row)
            self.ledger_table.insert("", "end", iid=str(index),
                                     values=(s["at"], s["kind_label"], s["choice_label"], s["objective"]))
        # Open on the latest real decision so the radar is never empty on first sight.
        if self.ledger_rows and not self.plan_result and not self.auto_replayed:
            snapshot = self.ledger_rows
            request = getattr(self, "_replay_request", 0)

            def selected(found):
                if (request == getattr(self, "_replay_request", 0) and self.ledger_rows is snapshot
                        and not self.auto_replayed and not self.plan_result and not self.ledger_table.selection()):
                    self.auto_replayed = True
                    self.auto_selected(found)
            self.run(lambda: self.latest_decision(snapshot), selected)

    def latest_decision(self, rows):
        """The newest ledger row whose replay names a winner; a None result has no film to play."""
        for index, row in enumerate(rows[:AUTO_REPLAY_ROWS]):
            try:
                result = self.data_module().replay(row)
            except Exception as exc:
                panel_widgets.log_error(exc)
                continue
            if result and result.get("choice"):
                return index, result
        return None

    def auto_selected(self, found):
        if found is None:
            return
        index, result = found
        self._suppress_next_select = True
        self.ledger_table.selection_set(str(index))
        self.ledger_table.see(str(index))
        self.plan_loaded(result, ledger_row=self.ledger_rows[index])

    def ledger_row_tip(self, iid):
        rows = getattr(self, "ledger_rows", ())
        if not iid.isdigit() or int(iid) >= len(rows):
            return ""
        row = rows[int(iid)]
        summary = self.data_module().ledger_summary(row)
        objective = " ".join(str(row.get("objective") or row.get("task_id") or "").split())
        return "\n".join(line for line in (objective, f"{summary['kind']} · {summary['choice']}") if line)

    def candidate_tip(self, iid):
        """(row, "id · account") of a candidate in either table; (None, "") for no row."""
        rows = getattr(self, "breakdown_rows", ())
        if not iid.isdigit() or int(iid) >= len(rows):
            return None, ""
        row = rows[int(iid)]
        return row, " · ".join(str(v) for v in (row["id"], row.get("account")) if v)

    def breakdown_row_tip(self, iid):
        row, tip = self.candidate_tip(iid)
        if row is None:
            return ""
        candidate = next((c for c in self.plan_result.get("ranking") or [] if c.get("id") == row["id"]), {})
        window, usd, extra = (candidate.get("economy") or {}).get("binding_window"), candidate.get("expected_usd"), []
        window = (candidate.get("capacity") or {}).get("window") or window or (candidate.get("quota_line") or {}).get("window")
        if row["boost"]:
            extra.append(_tr("加成 {0}").format(fmt(row["boost"], 2, True)))
        if window:
            extra.append(str(window))
        if isinstance(usd, (int, float)):
            extra.append(f"${usd:.2f}")
        return "\n".join(line for line in (tip, " · ".join(extra)) if line)

    def blocked_row_tip(self, iid):
        row, tip = self.candidate_tip(iid)
        return "\n".join([tip, *row["excluded"]]) if row is not None else ""

    def attach_quota_tooltip(self, view, legend):
        """Hover text for the quota-line view: the mark under the pointer in words, else how to read the picture."""
        canvas, current = view.canvas, {"text": None}
        show, hide = self.attach_tooltip(canvas, bind=False)

        def move(event):
            text = view.tip_at(event.x, event.y) or legend
            if text == current["text"]:
                return
            hide()
            current["text"] = canvas._tooltip_text = text
            show(event)

        def leave(_event=None):
            current["text"] = None
            hide()

        def replay(_event=None):
            leave()
            self.replay_theatre()
        canvas.bind("<Motion>", move, add="+")
        canvas.bind("<Leave>", leave, add="+")
        canvas.bind("<Button-1>", replay, add="+")
