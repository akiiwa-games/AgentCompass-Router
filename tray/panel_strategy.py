"""Routing preferences and reference information for the settings sidebar."""
from __future__ import annotations

from i18n import translate as _tr

import ui_theme as theme
from panel_scores import ScoreEditor
from panel_widgets import ScrollFrame, TITLE


STRATEGY_PAD = 14    # card padding on the strategy settings page


STRATEGY_FIELD = 10  # entry and spinbox text size there, matching the 10pt labels beside them


def matching_preset(tuning: dict, presets: dict) -> str | None:
    """The strategy preset the saved tuning equals, if any."""
    for name, preset in presets.items():
        try:
            if all(abs(float(tuning.get(k)) - float(v)) < 1e-6 for k, v in preset.items()):
                return name
        except (TypeError, ValueError):
            continue
    return None


class StrategyTab(ScoreEditor):
    def build_setting_strategy(self, frame):
        scroll = ScrollFrame(frame)
        self.strategy_scroll = scroll
        self.build_setting_tuning(scroll.body)
        self.reference_button = self.ttk.Button(scroll.body, style="Small.TButton",
                                                text=_tr("展开评分依据与额度说明"), command=self.toggle_reference)
        self.reference_button.pack(anchor="w", pady=(12, 0))
        self.reference_box = self.ttk.Frame(scroll.body)
        self._saved_tuning = getattr(self, "_saved_tuning", {})
        self.tuning_saving = False
        self._tuning_request = 0
        self.load_strategy(initial=True)

    def toggle_reference(self):
        box = self.reference_box
        if box.winfo_manager():
            box.pack_forget()
            self.reference_button.configure(text=_tr("展开评分依据与额度说明"))
            return
        if not box.winfo_children():
            self.build_categories(box)
        box.pack(fill="x")
        self.reference_button.configure(text=_tr("收起评分依据与额度说明"))
        self.load_reference()

    def load_reference(self):
        import score_overview
        self.run(lambda: self.data_module().score_overview(), lambda data: self.fill_categories(score_overview, data))

    def build_setting_tuning(self, frame):
        tk, ttk = self.tk, self.ttk
        from router_data import STRATEGY_PRESETS

        box = theme.card(frame, padding=STRATEGY_PAD, fill="x")
        ttk.Label(box, text=_tr("可调设置"), style="CardH2.TLabel").pack(anchor="w", pady=(0, 8))
        presets = ttk.Frame(box, style="Card.TFrame")
        presets.pack(fill="x")
        ttk.Label(presets, text=_tr("策略预设"), style="CardH3.TLabel").pack(side="left", padx=(0, 10))
        self.preset_buttons = {}
        for name in STRATEGY_PRESETS:
            button = ttk.Button(presets, text=_tr(name), style="Small.TButton",
                                command=lambda n=name: self.apply_strategy_preset(n))
            button.pack(side="left", padx=(0, 6))
            self.preset_buttons[name] = button
        tk.Frame(box, bg=theme.BORDER, height=1).pack(fill="x", pady=12)
        numbers = ttk.Frame(box, style="Card.TFrame")
        numbers.pack(fill="x")
        ttk.Label(numbers, text=_tr("额度与轮换参数"), style="CardH3.TLabel").grid(row=0, column=0, columnspan=2, sticky="w",
                                                                          pady=(0, 8))
        self.tuning_vars = getattr(self, "tuning_vars", {})
        for row, (key, label) in enumerate((("safety_margin_pct", _tr("周安全余量 %")), ("short_window_floor_pct", _tr("短窗底线 %")),
                                            ("rotate_after_carried_tokens", _tr("上下文轮换阈值"))), start=1):
            ttk.Label(numbers, text=label, style="Card.TLabel").grid(row=row, column=0, sticky="w", pady=4)
            var = self.tuning_vars.get(key) or tk.StringVar()
            ttk.Entry(numbers, textvariable=var, width=11, font=(self.mono, STRATEGY_FIELD)).grid(
                row=row, column=1, sticky="e", pady=4)
            self.tuning_vars[key] = var
        numbers.columnconfigure(0, weight=1)
        actions = ttk.Frame(box, style="Card.TFrame")
        actions.pack(fill="x", pady=(10, 0))
        self.strategy_reset = ttk.Button(actions, text=_tr("恢复默认参数"), style="Small.TButton", command=self.restore_tuning)
        self.strategy_reset.pack(side="left")
        self.strategy_save = ttk.Button(actions, text=_tr("保存可调设置"), style="SmallAccent.TButton",
                                        command=self.save_tuning)
        self.strategy_save.pack(side="right")

    def load_strategy(self, initial=False):
        self._tuning_request += 1
        request = self._tuning_request

        def apply(tuning):
            if request == self._tuning_request:
                self.tuning_loaded(tuning)

        read = self.prefill if initial else self.run
        read(lambda: self.data_module().read_tuning(), apply)
        if self.reference_box.winfo_manager():
            self.load_reference()

    def tuning_loaded(self, tuning):
        # Merge at delivery, not request time: the user may have typed while a read was pending.
        for key, var in self.tuning_vars.items():
            value = "" if tuning.get(key) is None else str(tuning[key])
            if var.get().strip() == self._saved_tuning.get(key, ""):
                var.set(value)
            self._saved_tuning[key] = value
        self.highlight_preset()

    def highlight_preset(self):
        from router_data import STRATEGY_PRESETS

        active = matching_preset({key: var.get() for key, var in self.tuning_vars.items()}, STRATEGY_PRESETS)
        for name, button in self.preset_buttons.items():
            button.configure(style="SmallAccent.TButton" if name == active else "Small.TButton")

    def apply_strategy_preset(self, name):
        from router_data import STRATEGY_PRESETS

        name = self.data_module().strategy_preset_key(name)
        preset = STRATEGY_PRESETS.get(name)
        if not preset:
            return
        for key, var in self.tuning_vars.items():
            var.set(str(preset[key]))
        self.highlight_preset()
        self.status.set(_tr("已载入预设「{0}」，保存后生效").format(_tr(name)))

    def save_tuning(self):
        values = {key: value for key, var in self.tuning_vars.items()
                  if (value := var.get().strip()) and value != self._saved_tuning.get(key)}
        self.write_tuning(lambda: self.data_module().save_tuning(values), values)

    def write_tuning(self, write, submitted):
        if self.tuning_saving:
            return
        self.tuning_saving = True
        for button in (self.strategy_save, self.strategy_reset):
            button.state(["disabled"])

        def work():
            try:
                return write()
            except Exception as exc:
                return exc

        def done(result):
            self.tuning_saving = False
            for button in (self.strategy_save, self.strategy_reset):
                button.state(["!disabled"])
            if isinstance(result, Exception):
                self.status.set(_tr("操作失败：{0}").format(result))
                return
            # Advance the baseline before taking another save; keep subsequent keystrokes.
            self._saved_tuning.update(submitted)
            self.status.set(result)
            self.load_strategy()

        self.run(work, done)

    def restore_tuning(self):
        from tkinter import messagebox

        if messagebox.askyesno(TITLE, _tr("恢复默认路由参数？"), parent=self.root):
            replaced = {key: var.get().strip() for key, var in self.tuning_vars.items()}
            self.write_tuning(self.data_module().restore_tuning, replaced)

    # ---------- the four categories and the models' scores ----------
    def build_categories(self, frame):
        import score_overview as so

        box = theme.card(frame, padding=STRATEGY_PAD, fill="x", pady=(12, 0))
        self.ttk.Label(box, text=_tr("能力类别与额度经济"), style="CardH2.TLabel").pack(anchor="w")
        self.categories_meta = self.ttk.Label(box, style="CardTiny.TLabel")
        self.categories_meta.pack(anchor="w", pady=(2, 8))
        self.attach_tooltip(self.categories_meta)
        self.categories_grid = self.ttk.Frame(box, style="Card.TFrame")
        self.categories_grid.pack(fill="x")
        economy_row = self.ttk.Frame(box, style="Card.TFrame")
        economy_row.pack(fill="x", pady=(10, 0))
        self.economy_jump = self.ttk.Button(economy_row, text=_tr("决策罗盘 →"), style="Tiny.TButton",
                                            command=self.open_quota_compass)
        self.economy_jump.pack(side="right", anchor="n", padx=(8, 0))
        self.economy_label = self.ttk.Label(economy_row, style="CardSub.TLabel", justify="left",
                                            wraplength=theme.px(560), text=so.economy_text(None))
        self.economy_label.pack(side="left", fill="x", expand=True)
        self.economy_label._tooltip_text = so.economy_tip(None)
        self.attach_tooltip(self.economy_label)

    def open_quota_compass(self):
        self.show("scoring")
        if hasattr(self, "show_list"):
            self.show_list("quota")

    def fill_categories(self, so, data):
        grid = getattr(self, "categories_grid", None)
        if grid is None:
            return
        for child in grid.winfo_children():
            child.destroy()
        raw_anchor = str(data.get("anchor") or "")
        anchor_name = self.data_module().model_label(raw_anchor) if raw_anchor else "—"
        self.categories_meta.configure(text=_tr("数据截至 {0} · 锚点 {1} · 面板 {2} 个模型").format(
            str(data.get("generated_at") or "—")[:10], anchor_name, data.get("panel_n") or "—"))
        self.categories_meta._tooltip_text = f"{anchor_name} ({raw_anchor})" if raw_anchor and anchor_name != raw_anchor else raw_anchor
        ttk = self.ttk
        for col, title in ((0, _tr("类别 / 子维度")), (2, _tr("数据日期")), (3, _tr("面板目标 (z)"))):
            head = ttk.Label(grid, text=title, style="CardTiny.TLabel")
            head.grid(row=0, column=col, sticky="w", padx=(10 if col else 0, 0), pady=(0, 4))
            if col == 3:
                head._tooltip_text = so.z_targets_note()
                self.attach_tooltip(head)
        row = 1
        for category in data.get("categories") or []:
            title = ttk.Label(grid, text=category["label"], style="CardH3.TLabel")
            title.grid(row=row, column=0, sticky="w", pady=(6 if row > 1 else 2, 2))
            title._tooltip_text = _tr("覆盖：{0}").format(so.coverage_text(category["coverage"]))
            self.attach_tooltip(title)
            continuity = category["continuity"]
            cont = ttk.Label(grid, style="CardSub.TLabel", text=_tr("连续性 {0}").format(
                f"{continuity:.3f}" if isinstance(continuity, (int, float)) else "—"))
            cont.grid(row=row, column=1, sticky="w", padx=(10, 0), pady=(6 if row > 1 else 2, 2))
            cont._tooltip_text = _tr("连续性（只读，由数据推导）：{0}").format(category["derivation"] or "—")
            self.attach_tooltip(cont)
            row += 1
            for facet in category["facets"]:
                name = ttk.Label(grid, text="  " + facet["label"], style="Card.TLabel")
                name.grid(row=row, column=0, columnspan=2, sticky="w")
                name._tooltip_text = _tr("公开榜单：{0}").format(", ".join(facet["boards"]) or "—")
                self.attach_tooltip(name)
                ttk.Label(grid, text=so.facet_dates_text(facet), style="CardTiny.TLabel").grid(
                    row=row, column=2, sticky="w", padx=(10, 0))
                targets = ttk.Label(grid, text=so.targets_text(facet), style="CardTiny.TLabel", font=(self.mono, 8))
                targets.grid(row=row, column=3, sticky="w", padx=(10, 0))
                targets._tooltip_text = so.targets_tip(facet)
                self.attach_tooltip(targets)
                row += 1
        grid.columnconfigure(1, weight=1)
        if hasattr(self, "economy_label"):
            windows = data.get("economy_windows") or []
            grid_n = data.get("demand_grid_n") or so.demand_grid_n()
            self.economy_label.configure(text=so.economy_text(windows, grid_n))
            self.economy_label._tooltip_text = so.economy_tip(windows, grid_n)
