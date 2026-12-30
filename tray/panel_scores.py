"""Local scores: a model browser and one draft per model, applied only on Save."""
from __future__ import annotations

import math

import i18n
from i18n import translate as _tr
import score_overview as so
from score_radar import ScoreRadar
import ui_theme as theme


def _level(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


class ScoreEditor:
    def build_setting_scores(self, parent):
        tk, ttk = self.tk, self.ttk
        frame = ttk.Frame(parent)
        frame.pack(fill='both', expand=True)
        self.score_rows = []
        self.score_drafts = getattr(self, 'score_drafts', {})
        self.score_model = getattr(self, 'score_model', None)
        self.score_saving = False
        self.score_request = 0
        self._filling_level = False
        frame.grid_propagate(False)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)
        browser = theme.card(frame, padding=12)
        browser.outer.grid(row=0, column=0, sticky='nsew', padx=(0, 10))
        browser.outer.pack_propagate(False)
        self.score_filter = tk.StringVar()
        self.score_local_only = tk.BooleanVar()
        head = ttk.Frame(browser, style='Card.TFrame')
        head.pack(fill='x', pady=(0, 8))
        self.score_count = ttk.Label(head, style='CardH3.TLabel', text=_tr('模型'))
        self.score_count.pack(side='left')
        self.score_retry = ttk.Button(head, text=_tr('重新读取'), style='Tiny.TButton', command=self.load_scores)
        ttk.Checkbutton(head, text=_tr('仅本机修改'), variable=self.score_local_only,
                        command=self.filter_scores).pack(side='right')
        search = ttk.Frame(browser, style='Card.TFrame')
        search.pack(fill='x', pady=(0, 10))
        ttk.Label(search, text=_tr('搜索'), style='CardSub.TLabel').pack(side='left', padx=(0, 6))
        self.score_search = ttk.Entry(search, textvariable=self.score_filter, width=12)
        self.score_search.pack(side='left', fill='x', expand=True)
        self.score_search.bind('<Escape>', lambda e: self.score_filter.set(''))
        self.score_search.bind('<Down>', lambda e: self.scores_table.focus_set())
        self.score_filter.trace_add('write', lambda *_: self.filter_scores())
        widths = (82, 54, 66, 56) if i18n.is_en() else (44,) * 4
        headings = (_tr('创意'), _tr('编码'), _tr('审美'), _tr('工具'))
        columns = [('model', _tr('模型'), 110, 'w')] + [
            (key, label, width, 'center') for (key, _), label, width in zip(so.CATEGORIES, headings, widths)]
        table_box, self.scores_table = self.tree(browser, columns, 10)
        table_box.pack(fill='both', expand=True)
        self.scores_table.column('model', stretch=True)
        self.scores_table.column('tool_operation', stretch=False)
        self.scores_table.bind('<Button-1>', self.select_score_cell)
        self.scores_table.bind('<<TreeviewSelect>>', lambda e: self.score_row_selected())
        self.attach_cell_tooltip(self.scores_table)
        self.score_empty = ttk.Label(table_box, text=_tr('未找到匹配的模型'), style='CardSub.TLabel')

        def resize(event):
            # At the minimum window width switch to a name list. The plot still shows all values.
            wide = event.width >= theme.px(870 if i18n.is_en() else 795)
            width = min(theme.px(490), int(event.width * (.48 if i18n.is_en() else .45)))
            browser.outer.configure(width=width if wide else theme.px(223))
            self.scores_table.configure(displaycolumns='#all' if wide else ('model',))
        frame.bind('<Configure>', resize)

        card = theme.card(frame, padding=(14, 12))
        card.outer.grid(row=0, column=1, sticky='nsew')
        card.outer.pack_propagate(False)
        title = ttk.Frame(card, style='Card.TFrame')
        title.pack(fill='x')
        self.score_badge = ttk.Label(title, style='CardSub.TLabel', foreground=theme.ACCENT)
        self.score_badge.pack(side='right')
        self.score_title = ttk.Label(title, style='CardH2.TLabel', width=1, text=_tr('正在读取模型…'))
        self.score_title.pack(side='left', fill='x', expand=True)
        self.attach_tooltip(self.score_title)
        hint = ttk.Label(card, style='CardSub.TLabel', text=_tr('拖动四个能力点，保存后仅在本机生效。'))
        hint.pack(anchor='w', pady=(3, 0))
        editor = ttk.Frame(card, style='Card.TFrame')
        editor.pack(side='bottom', fill='x')
        self.score_scale = ttk.Label(editor, style='CardTiny.TLabel', anchor='center')
        self.score_scale.pack(fill='x', pady=(0, 8))
        tk.Frame(editor, height=1, bg=theme.BORDER).pack(fill='x', pady=(0, 10))
        fields = ttk.Frame(editor, style='Card.TFrame')
        fields.pack(fill='x')
        self.manual_targets = {f'{label} · {facet}': target for key, label in so.CATEGORIES
                               for target, facet in so.targets_choices(key)}
        self.manual_target = ttk.Combobox(fields, state='readonly', width=12, values=list(self.manual_targets))
        self.manual_target.current(0)
        self.manual_target.pack(side='left', expand=True, fill='x')
        self.manual_target.bind('<<ComboboxSelected>>', lambda e: self.show_manual_current())
        self.manual_level = tk.StringVar()
        self.score_input = ttk.Spinbox(fields, from_=0, to=6, increment=.1, width=6,
                                       textvariable=self.manual_level, font=(self.mono, 10))
        self.score_input.pack(side='left', padx=(6, 0))
        self.score_input.bind('<Return>', lambda e: self.save_manual_score())
        self.manual_level.trace_add('write', lambda *_: self.edit_level())
        self.score_clear = ttk.Button(fields, text=_tr('清除此项'), style='Small.TButton', command=self.clear_manual_score)
        self.score_clear.pack(side='left', padx=(6, 0))
        self.manual_current = ttk.Label(editor, style='CardSub.TLabel', width=1, anchor='w')
        self.manual_current.pack(fill='x', pady=(6, 9))
        self.attach_tooltip(self.manual_current)
        actions = ttk.Frame(editor, style='Card.TFrame')
        actions.pack(fill='x')
        self.score_save = ttk.Button(actions, style='SmallAccent.TButton', text=_tr('保存评分'),
                                     command=self.save_manual_score)
        self.score_save.pack(side='right')
        self.score_cancel = ttk.Button(actions, style='Small.TButton', text=_tr('撤销修改'), command=self.discard_scores)
        self.score_cancel.pack(side='right', padx=6)
        self.score_note = ttk.Label(actions, style='CardTiny.TLabel', width=1)
        self.score_note.pack(side='left', fill='x', expand=True)
        self.score_radar = ScoreRadar(card, self.select_score_axis, self.drag_score)
        self.score_radar.pack(fill='both', expand=True)
        self.show_manual_current()
        self.load_scores()

    def drag_score(self, text):
        self.manual_level.set(text)
        if not text:  # Back at the starting point without a prior draft.
            self.show_manual_current()

    def load_scores(self, *, after_write=False):
        if self.score_saving and not after_write:
            return
        self.score_request += 1
        request = self.score_request
        def read():
            try:
                return self.data_module().score_overview(include_reference=False)
            except Exception as error:
                return error

        def apply(data):
            if request != self.score_request:
                return
            if isinstance(data, Exception):
                # A successful write may have invalidated every value in the previous snapshot.
                self.scores_loaded({})
                self.score_retry.pack(side='left', padx=4)
                self.score_empty.configure(text=_tr('评分读取失败'))
                self.status.set(_tr('读取失败：{0}').format(data))
            else:
                self.scores_loaded(data)
        self.run(read, apply)

    def scores_loaded(self, data):
        self.score_saving = False
        self.score_retry.pack_forget()
        self.score_empty.configure(text=_tr('未找到匹配的模型'))
        self.all_score_rows = (data or {}).get('models') or []
        self.filter_scores()

    def filter_scores(self):
        table = self.scores_table
        search = self.score_filter.get().strip().casefold()
        self.score_rows = [row for row in getattr(self, 'all_score_rows', ())
                           if search in so.model_tip(row).casefold() and (not self.score_local_only.get()
                           or row.get('local') or row['model'] in self.score_drafts)]
        self.score_count.configure(text=_tr('模型 · {0}').format(len(self.score_rows)))
        rows_sig = tuple(
            (row['model'], self.score_label(row), repr(row.get('local')),
             *(so.cell_text(row['cells'][key]) for key, _ in so.CATEGORIES))
            for row in self.score_rows
        )
        if rows_sig != getattr(table, '_rendered_sig', None):
            table.delete(*table.get_children())
            for index, row in enumerate(self.score_rows):
                table.insert('', 'end', iid=str(index), values=[self.score_label(row)] +
                             [so.cell_text(row['cells'][key]) for key, _ in so.CATEGORIES])
            table._rendered_sig = rows_sig
        selected = '0'
        for index, row in enumerate(self.score_rows):
            if row['model'] == self.score_model:
                selected = str(index)
                break
        if self.score_rows:
            self.score_empty.place_forget()
            table.selection_set(selected)
            table.focus(selected)
            table.see(selected)
        else:
            self.score_empty.place(relx=.5, rely=.4, anchor='center')
        self.score_row_selected()

    def select_score_cell(self, event):
        table = self.scores_table
        column = table.identify_column(event.x)
        if table.identify_row(event.y) and column in ('#2', '#3', '#4', '#5'):
            self.select_score_axis(so.CATEGORIES[int(column[1:]) - 2][0])

    def attach_cell_tooltip(self, table):
        """Hover text per cell: the model's real key, category level, source and evidence."""
        current = {"cell": None}
        show, hide = self.attach_tooltip(table, bind=False)

        def move(event):
            iid, column = table.identify_row(event.y), table.identify_column(event.x)
            if (iid, column) == current["cell"]:
                return
            hide()
            current["cell"] = (iid, column)
            rows, col_num = getattr(self, "score_rows", []), int(column.lstrip("#") or 0)
            if not iid or not iid.isdigit() or int(iid) >= len(rows):
                return
            row = rows[int(iid)]
            if col_num == 1:
                table._tooltip_text = so.model_tip(row)
                show(event)
                return
            index = col_num - 2
            if not 0 <= index < len(so.CATEGORIES):
                return
            key = so.CATEGORIES[index][0]
            table._tooltip_text = so.cell_tip(row["label"], key, row["cells"][key], model_key=row["model"])
            show(event)

        def leave(_event=None):
            current["cell"] = None
            hide()
        table.bind("<Motion>", move, add="+")
        table.bind("<Leave>", leave, add="+")
        table.bind("<Button-1>", leave, add="+")

    def score_label(self, row):
        return ('• ' if row['model'] in self.score_drafts else '') + row['label']

    def manual_selection(self):
        selected = self.scores_table.selection()
        row = self.score_rows[int(selected[0])] if selected else None
        return row, self.manual_targets.get(self.manual_target.get())

    def score_row_selected(self):
        row, _ = self.manual_selection()
        self.score_radar.drag = None
        if row:
            self.score_model = row['model']
        self.score_title.configure(text=row['label'] if row else _tr('请选择模型'))
        self.score_title._tooltip_text = so.model_tip(row) if row else ''
        self.show_manual_current()

    def select_score_axis(self, key):
        self.manual_target.set(next(label for label, target in self.manual_targets.items() if target == key))
        self.show_manual_current()

    def show_manual_current(self):
        row, target = self.manual_selection()
        draft = self.score_drafts.get(self.score_model, {})
        base = row.get('local', {}).get(target, so.prefill_level(row, target)) if row and target else None
        self._filling_level = True
        self.manual_level.set(draft.get(target, '' if base is None else str(base)) if row else '')
        self._filling_level = False
        if row and target:
            cell = row['cells'][target.split('.')[0]]
            self.manual_current._tooltip_text = so.editor_current_text(row, target) + '\n' + so.cell_tip(
                row['label'], target.split('.')[0], cell, row['model'])
            value = cell['facets'][target.partition('.')[2]] if '.' in target else cell
            self.manual_current.configure(text=_tr('当前 {0}（来源：{1}）').format(
                so.level_text(value['level']), so.source_label(value['status'])))
        else:
            self.manual_current.configure(text='')
            self.manual_current._tooltip_text = ''
        self.preview_scores()

    def edit_level(self):
        if self._filling_level or self.score_saving:
            return
        row, target = self.manual_selection()
        if not row or not target:
            return
        text = self.manual_level.get().strip()
        draft = self.score_drafts.setdefault(row['model'], {})
        local = row.get('local', {})
        if not text or (target in local and _level(text) == local[target]):
            draft.pop(target, None)
        else:
            draft[target] = text
        if not draft:
            self.score_drafts.pop(row['model'])
            if self.score_local_only.get() and not local:
                # Do not redirect continued typing to a different model.
                self.scores_table.focus_set()
                self.filter_scores()
                return
        self.scores_table.set(self.scores_table.selection()[0], 'model', self.score_label(row))
        self.scores_table._rendered_sig = None
        self.preview_scores()

    def preview_scores(self):
        row, target = self.manual_selection()
        editable = bool(row and target and not self.score_saving)
        draft = self.score_drafts.get(row['model'], {}) if row else {}
        invalid = any(_level(value) is None for value in draft.values())
        local = row.get('local', {}) if row else {}
        for widget, active in ((self.manual_target, editable), (self.score_input, editable),
                               (self.score_cancel, editable and draft), (self.score_save, editable and draft and not invalid),
                               (self.score_clear, editable and target in local and not draft)):
            widget.state(['!disabled' if active else 'disabled'])
        self.score_radar.enabled = editable
        self.score_badge.configure(text=_tr('未保存 · {0}').format(len(draft)) if draft else
                                   _tr('本机覆盖') if local else 'High' if row else '')
        self.score_note.configure(text=_tr('评分需为数字') if invalid else _tr('子维度优先') if row and any(
            '.' in key for key in (*draft, *local)) else _tr('拖动 0–4 · 可输入更高值') if row else '',
                                  foreground=theme.RED if invalid else theme.MUTED)
        levels = {key: _level(draft[key]) if key in draft else local.get(key, row['cells'][key]['level'])
                  for key, _ in so.CATEGORIES} if row else {}
        self.score_radar.display(levels, row.get('economy') if row else None, target.split('.')[0] if target else None, draft)
        price = row.get('usd_per_hour') if row else None
        economy = _tr('额度经济只读 · 按模型时薪计算')
        self.score_scale.configure(text=(economy if price is None else f'{economy}   ${price:g}/h') if row else '')

    def discard_scores(self):
        self.score_drafts.pop(self.score_model, None)
        self.scores_table._rendered_sig = None
        self.filter_scores()

    def save_manual_score(self):
        row, _ = self.manual_selection()
        if not row or self.score_saving:
            return
        changes = {key: _level(value) for key, value in self.score_drafts.get(row['model'], {}).items()}
        if not changes or None in changes.values():
            self.status.set(_tr('评分需为数字'))
            return
        self.write_scores(row['model'], changes)

    def clear_manual_score(self):
        row, target = self.manual_selection()
        if row and target and not self.score_saving and not self.score_drafts.get(row['model']):
            self.write_scores(row['model'], None, target)

    def write_scores(self, model, changes, clear=None):
        self.score_saving = True
        self.score_request += 1
        self.preview_scores()
        def work():
            try:
                data = self.data_module()
                return data.clear_manual_score(model, clear) if clear else data.save_model_scores(model, changes)
            except Exception as error:
                return error
        def done(result):
            if isinstance(result, Exception):
                self.score_saving = False
                self.status.set(_tr('操作失败：{0}').format(result))
            else:
                self.score_drafts.pop(model, None)
                self.status.set(result)
                # Keep the editor locked until it holds the newly committed levels.
                self.load_scores(after_write=True)
                if self.models:
                    self.load_scoring_models()
            self.preview_scores()
        self.run(work, done)
