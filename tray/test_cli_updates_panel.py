"""Settings pages, through real Tk controls and mocked installers."""
import gc
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import pytest

pytestmark = pytest.mark.slow

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tk_test_support import require_tk, import_theatre_without_user_diagnostics
tk = require_tk()
from tk_test_support import require_pillow
require_pillow()
import_theatre_without_user_diagnostics()
import cli_updates
import i18n
import plugins
import router_data
import router_window
import panel_widgets
import tk_test_support


def row(harness='codex', account='codex', enabled=True, partial=False):
    return {'account': account, 'account_label': router_data.account_label(account), 'harness': harness,
            'harness_label': router_data.HARNESS_LABELS.get(harness, harness), 'enabled': enabled,
            'host_enabled': enabled, 'verified': False, 'badge': '未发现', 'kind': 'idle',
            'models': [{'model': 'gpt-6.1-sol', 'model_label': 'Sol 6.1', 'enabled': not partial,
                        'partial': partial, 'bundle_ids': ['sol_high', 'sol_medium']}]}


CLI_ROWS = [{'id': 'codex', 'path': 'codex.cmd', 'source': 'npm', 'version': '0.165',
             'status': 'outdated', 'providers': ['codex']}]
RESULT = {'summary': 'CLI：已更新 1 · 已是最新 0 · 未确认 0 · 失败 0', 'updated': ['codex'], 'failed': []}


class PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared_root = tk_test_support.shared_tk_root()

    @classmethod
    def tearDownClass(cls):
        tk_test_support.reset_tk_root(cls.shared_root)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        for patcher in (
            mock.patch.object(router_data, 'STATE_DIR', self.directory),
            mock.patch.object(cli_updates, 'state_dir', return_value=self.directory),
            mock.patch.object(cli_updates, 'snapshot', return_value=CLI_ROWS),
            mock.patch.object(router_data, 'harness_model_rows', return_value=[row(), row('pi')]),
            mock.patch.object(router_data, 'refresh_model_catalog', return_value=[row(), row('pi')]),
            mock.patch.object(router_data, 'overrides', return_value=[]),
            mock.patch.object(router_data, 'menu_additions', return_value=[]),
            mock.patch.object(router_window.theme, 'set_window_icon'),
            mock.patch.object(panel_widgets, 'log_error'),
            mock.patch.object(plugins, 'load', return_value=plugins.defaults()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        i18n.set_language('zh')
        self.root = self.shared_root
        self.root.withdraw()
        self.addCleanup(tk_test_support.reset_tk_root, self.root, self)

    def open(self, real_worker=False):
        patcher = mock.patch.object(router_window.Panel, 'prefill')
        patcher.start()
        self.addCleanup(patcher.stop)
        if not real_worker:
            patcher = mock.patch.object(router_window.Panel, 'run')
            patcher.start()
            self.addCleanup(patcher.stop)
        panel = router_window.Panel(self.root, 'policy')
        self.addCleanup(lambda: self.root.after_cancel(panel._poll_id))
        self.panel = panel
        return panel

    def test_legacy_links_open_the_destination_from_another_page(self):
        panel = self.open()
        self.assertEqual(panel.current, 'models')  # --page policy
        for key in ('accounts', 'boost', 'cli', 'tuning', 'dna'):
            panel.show('quota')
            panel.show_setting(key)
            self.assertEqual(panel.current, 'strategy' if key in ('tuning', 'dna') else 'models')
        panel.show('policy')
        self.assertEqual(panel.current, 'models')

    def test_home_shows_cli_summary_and_daily_toggle_without_installing_on_entry(self):
        with mock.patch.object(cli_updates, 'update_all') as installer:
            panel = self.open()
            panel.cli_loaded(CLI_ROWS)
            self.assertEqual(panel.cli_status.get(), 'CLI：1 已安装 · 1 可更新')
            self.assertEqual(panel.cli_auto_check.cget('text'), '自动更新（每天）')
            panel.show_setting('system')
            panel.show_setting('models')
            installer.assert_not_called()

    def test_english_home_and_language_switch_preserve_the_selected_page(self):
        panel = self.open()
        panel.change_language('en')
        self.assertEqual(panel.nav['models'][2].cget('text'), 'Manage Models')
        self.assertEqual(panel.nav['models'][0].cget('bg'), router_window.theme.ACCENT)
        self.assertEqual(panel.cli_auto_check.cget('text'), 'Auto-update daily')
        panel.cli_loaded(CLI_ROWS)
        self.assertEqual(panel.cli_status.get(), 'CLIs: 1 installed · 1 updates')
        self.assertEqual(panel.current, 'models')

    def test_catalog_refresh_discards_late_snapshots_and_reads_concurrent_settings(self):
        panel = self.open()
        refresh_done = panel.run.call_args.args[1]
        panel.read_model_rows()
        stale_done = panel.run.call_args.args[1]
        refresh_done([row()])
        latest_done = panel.run.call_args.args[1]
        with mock.patch.object(panel, 'models_rows_loaded') as draw:
            stale_done([row(enabled=False)])
            draw.assert_not_called()
            latest_done([row()])
            draw.assert_called_once_with([row()])

    def test_warning_renders_its_status_and_reason_once(self):
        panel = self.open()
        warning = dict(row(), badge="已排除派发：额度已耗尽", kind="warn")
        panel.models_rows_loaded([warning])
        widgets = panel.model_widgets[0]
        self.assertEqual(widgets["pill"].cget("text").strip(), "已排除派发")
        self.assertEqual(widgets["reason"].cget("text"), "额度已耗尽")
        status = "2 个模型启动失败，已排除派发"
        panel.models_rows_loaded([dict(warning, badge=status)])
        self.assertEqual(widgets["pill"].cget("text").strip(), status)
        self.assertEqual(widgets["reason"].winfo_manager(), "")

    def test_harness_and_account_rows_keep_model_partial_state_and_readiness_separate(self):
        panel = self.open()
        panel.models_rows_loaded([row(partial=True), row('pi', enabled=False), row(account='codex-work')])
        self.assertEqual(len(panel.model_widgets), 3)
        first = panel.model_widgets[0]
        self.assertTrue(first['chip_labels'][0].cget('text').startswith('◐ '))
        self.assertTrue(first['on'].get())  # verified=False is not the checkbox value
        panel.model_widgets[1]['dropdown'].invoke()
        self.assertTrue(panel.model_menu_items[0][2].instate(['disabled']))
        self.assertEqual(first['version'].cget('text'), '')
        panel.cli_loaded(CLI_ROWS)
        self.assertEqual(first['version'].cget('text'), 'v0.165')
        with mock.patch.object(router_data, 'toggle_harness_model', return_value=True) as toggle:
            first['dropdown'].invoke()
            panel.run.reset_mock()
            item = panel.model_menu_items[0][2]
            if hasattr(item, 'invoke'):
                item.invoke()
            else:
                panel.model_menu.update_idletasks()
                item.event_generate('<Button-1>')
            panel.run.call_args.args[0]()
            toggle.assert_called_once_with('codex', 'codex', 'gpt-6.1-sol', True)

    def test_harness_toggle_does_not_call_the_old_account_or_bundle_toggle(self):
        panel = self.open()
        panel.models_rows_loaded([row('pi')])
        with mock.patch.object(router_data, 'toggle_harness') as toggle:
            panel.run.reset_mock()
            panel.model_widgets[0]['check'].invoke()
            panel.run.call_args.args[0]()
            toggle.assert_called_once_with('pi', 'codex', False)

    def test_update_button_is_deduplicated_and_runs_the_batch_off_the_ui_thread(self):
        panel = self.open()
        panel.run.reset_mock()
        with mock.patch.object(cli_updates, 'update_all', return_value=RESULT) as installer:
            panel.cli_update_button.invoke()
            panel.cli_update_button.invoke()
            self.assertEqual(panel.run.call_count, 1)
            self.assertTrue(panel.cli_update_button.instate(['disabled']))
            work, done = panel.run.call_args.args[:2]
            self.assertTrue(panel.run.call_args.kwargs['long'])
            self.assertEqual(work(), RESULT)
            installer.assert_called_once()
            done(RESULT)
            self.assertFalse(panel.cli_update_button.instate(['disabled']))
            self.assertEqual(panel.cli_status.get(), RESULT['summary'])

    def test_failed_batch_restores_the_update_button_and_reports_failure(self):
        panel = self.open()
        panel.run.reset_mock()
        with mock.patch.object(cli_updates, 'update_all', side_effect=OSError('offline')):
            panel.update_all_cli()
            work, done = panel.run.call_args.args[:2]
            done(work())
        self.assertFalse(panel.cli_update_button.instate(['disabled']))
        self.assertIn('offline', panel.cli_status.get())

    def test_unverified_and_failed_results_do_not_turn_green_after_snapshot_refresh(self):
        panel = self.open()
        for language in ('zh', 'en'):
            i18n.set_language(language)
            for outcome in ('unverified', 'failed'):
                with self.subTest(language=language, outcome=outcome):
                    result = {'summary': 'opaque summary', 'updated': [], 'current': [], 'unverified': [], 'failed': []}
                    result[outcome] = ['agy']
                    with mock.patch.object(cli_updates, 'update_all', return_value=result):
                        panel.run.reset_mock()
                        panel.update_all_cli()
                        work, done = panel.run.call_args.args[:2]
                        done(work())
                        before = panel.cli_pill.cget('text')
                        self.assertEqual(panel.cli_pill.cget('bg'), router_window.theme.STATUS_COLORS['warn'][1])
                        # Completion launches a snapshot read; even an older cached row cannot erase its warning.
                        fresh = panel.run.call_args.args[1]
                        fresh([{**CLI_ROWS[0], 'status': 'current'}])
                        self.assertEqual(panel.cli_pill.cget('text'), before)
                        self.assertEqual(panel.cli_status.get(), result['summary'])
            # A later independent snapshot also preserves a persisted unverified outcome.
            panel.cli_loaded([{**CLI_ROWS[0], 'status': 'unverified'}])
            self.assertEqual(panel.cli_pill.cget('bg'), router_window.theme.STATUS_COLORS['warn'][1])

    def test_daily_checkbox_persists_the_actual_selected_value(self):
        panel = self.open()
        panel.run.reset_mock()
        with mock.patch.object(cli_updates, 'set_auto_update', return_value=True) as save:
            panel.cli_auto_check.invoke()
            work, done = panel.run.call_args.args[:2]
            done(work())
            save.assert_called_once_with(True)
            self.assertEqual(panel.status.get(), '已开启每日 CLI 自动更新')

    def test_strategy_has_one_save_and_presets_only_load_the_form(self):
        panel = self.open()
        panel.show_setting('strategy')
        panel.tuning_loaded(router_data.TUNING_DEFAULTS)
        self.assertEqual(panel.strategy_save.cget('text'), '保存可调设置')
        # Save button lives inside the settings card in the scroll body, not as a page-wide footer under Manual Score.
        ancestors = []
        parent = panel.strategy_save.nametowidget(panel.strategy_save.winfo_parent())
        while parent is not None and parent != self.root:
            ancestors.append(parent)
            name = parent.winfo_parent()
            parent = parent.nametowidget(name) if name else None
        self.assertIn(panel.strategy_scroll.body, ancestors)
        with mock.patch.object(router_data, 'save_tuning') as save:
            panel.preset_buttons['省额度'].invoke()
            save.assert_not_called()
            self.assertEqual(float(panel.tuning_vars['safety_margin_pct'].get()), 12)
        panel.run.reset_mock()
        with mock.patch.object(router_data, 'save_tuning', return_value='saved') as save:
            panel.strategy_save.invoke()
            work, done = panel.run.call_args.args[:2]
            done(work())
            self.assertEqual(save.call_args.args[0]['safety_margin_pct'], '12')
            self.assertEqual(panel.status.get(), 'saved')

    def test_strategy_refresh_merges_drafts_and_saves_only_edited_fields(self):
        panel = self.open()
        panel.show_setting('strategy')
        margin, floor = 'safety_margin_pct', 'short_window_floor_pct'
        old = {**router_data.TUNING_DEFAULTS, margin: 5, floor: 8}
        panel.tuning_loaded(old)
        panel.load_strategy()
        late = panel.run.call_args.args[1]
        panel.load_strategy()
        panel.tuning_vars[floor].set('16')
        panel.run.call_args.args[1]({**old, margin: 12})
        late(old)
        self.assertEqual(panel.tuning_vars[margin].get(), '12')
        self.assertEqual(panel.tuning_vars[floor].get(), '16')
        with mock.patch.object(router_data, 'save_tuning', return_value='saved') as save:
            panel.save_tuning()
            work, done = panel.run.call_args.args[:2]
            panel.tuning_vars[floor].set('17')
            done(work())
            save.assert_called_once_with({floor: '16'})
            panel.run.call_args.args[1]({**old, margin: 13, floor: 16})
            self.assertEqual(panel.tuning_vars[floor].get(), '17')
            self.assertEqual(panel.tuning_vars[margin].get(), '13')

    def test_system_refresh_preserves_only_edited_fields_and_their_provider(self):
        panel = self.open()
        panel.show_setting('system')

        def refresh(repo, model, url, provider='jev'):
            config = {'scorer_type': provider, 'fields': {'jev': {'model': model, 'base_url': url}}}
            panel.load_system()
            fields_done = panel.run.call_args_list[-2].args[1]
            fields_done(({'transfer_repo': repo}, config))

        refresh('org/one', 'first', 'https://one.example')
        panel.dot_repo_var.set('org/draft')
        panel.scorer_model_var.set('draft')
        refresh('org/two', 'second', 'https://two.example', 'codex_terra_low')
        self.assertEqual(panel.dot_repo_var.get(), 'org/draft')
        self.assertEqual(panel.selected_scorer()[0], 'jev')
        self.assertEqual(panel.scorer_model_var.get(), 'draft')
        self.assertEqual(panel.scorer_url_var.get(), 'https://two.example')
        panel.save_dot_repo()
        panel.run.call_args.args[1]('saved')
        refresh('org/three', 'third', 'https://three.example')
        self.assertEqual(panel.dot_repo_var.get(), 'org/three')
        panel.save_scorer()
        panel.scorer_url_var.set('https://draft.example')
        panel.run.call_args.args[1](('saved', {'scorer_type': 'jev', 'fields': {'jev': {'model': 'draft'}}}))
        refresh('org/four', 'fourth', 'https://four.example')
        self.assertEqual(panel.scorer_model_var.get(), 'fourth')
        self.assertEqual(panel.scorer_url_var.get(), 'https://draft.example')

    def test_reasoning_effort_control_and_draft(self):
        panel = self.open()
        panel.show('system')
        config = {'scorer_type': 'openai_compatible', 'fields': {'openai_compatible': {'reasoning_effort': 'none'}}}
        panel.scorer_loaded(config)
        self.assertEqual(str(panel.scorer_effort_box.cget('state')), 'readonly')
        panel.scorer_effort_var.set(panel.scorer_effort_label('low'))
        panel.scorer_loaded({**config, 'fields': {'openai_compatible': {'reasoning_effort': 'minimal'}}})
        self.assertEqual(panel.scorer_form()[4], 'low')
        panel.scorer_type_box.set(next(row[1] for row in panel.scorer_types if row[0] == 'openai_decision'))
        panel.scorer_type_changed()
        self.assertEqual(str(panel.scorer_effort_box.cget('state')), 'disabled')
        self.assertIsNone(panel.scorer_form()[4])

    def test_key_draft_stays_with_its_endpoint_on_refresh(self):
        panel = self.open()
        panel.show('system')
        def config(site):
            return {'scorer_type': 'openai_compatible',
                    'fields': {'openai_compatible': {'base_url': site, 'model': 'sample'}}}
        panel.scorer_loaded(config('https://one.invalid'))
        panel.scorer_key_var.set('unsaved')
        panel.scorer_loaded(config('https://two.invalid'))
        self.assertEqual(panel.scorer_form()[1:3], ('unsaved', 'https://one.invalid'))

    def test_strategy_write_serializes_the_next_save_against_the_new_baseline(self):
        panel = self.open()
        panel.show('strategy')
        key = 'safety_margin_pct'
        panel.tuning_loaded({key: 5})
        panel.tuning_vars[key].set('12')
        panel.strategy_save.invoke()
        done = panel.run.call_args.args[1]
        panel.tuning_vars[key].set('5')
        self.assertTrue(panel.strategy_save.instate(['disabled']))
        done('saved')
        panel.run.call_args.args[1]({key: 12})
        with mock.patch.object(router_data, 'save_tuning') as save:
            panel.strategy_save.invoke()
            panel.run.call_args.args[0]()
            save.assert_called_once_with({key: '5'})

    def test_language_switch_waits_for_score_readback(self):
        panel = self.open()
        panel.show('scores')
        panel.score_saving = True
        panel.show('system')
        panel.change_language('en')
        self.assertEqual(i18n.get_language(), 'zh')
        self.assertTrue(panel.score_saving)

    def test_failed_score_readback_requires_reload_before_editing(self):
        panel = self.open()
        panel.show('scores')
        panel.scores_loaded(router_data.score_overview(include_reference=False))
        panel.score_saving = True
        panel.load_scores(after_write=True)
        panel.run.call_args.args[1](OSError('read failed'))
        self.assertTrue(panel.score_input.instate(['disabled']))
        panel.score_retry.invoke()
        work, done = panel.run.call_args.args[:2]
        done(work())
        self.assertTrue(panel.score_input.instate(['!disabled']))

    def test_strategy_scores_headers_tooltips_and_manual_editor_round_trip(self):
        import user_scores

        local_scores = self.directory / 'user-scores.json'
        with mock.patch.dict('os.environ', {user_scores.ENV_VAR: str(local_scores)}), \
                mock.patch.object(router_data, 'live_economy_windows', return_value=[
                    {'label': 'claude/weekly', 'used_usd': 80.0, 'capacity_usd': 400.0,
                     'recovery_line_usd': 150.0, 'need_probability': 0.35, 'health_factor': 0.35}]):
            panel = self.open()
            panel.show_setting('strategy')
            panel.toggle_reference()
            data = router_data.score_overview()
            panel.run.call_args.args[1](data)
            panel.show_setting('scores')
            panel.scores_loaded(data)

            # Column headers and z-target tooltip in categories_grid.
            headers = [w.cget('text') for w in panel.categories_grid.grid_slaves(row=0)]
            self.assertEqual(set(headers), {'类别 / 子维度', '数据日期', '面板目标 (z)'})
            z_header = next(w for w in panel.categories_grid.grid_slaves(row=0) if w.cget('text') == '面板目标 (z)')
            self.assertIn('面板标准分 z', z_header._tooltip_text)
            self.assertIn('claude/weekly', panel.economy_label.cget('text'))
            self.assertIn('D × P', panel.economy_label._tooltip_text)

            # Table cells carry plain levels only (no ✎ ◆ ~ markers).
            for iid in panel.scores_table.get_children():
                vals = panel.scores_table.item(iid, 'values')[1:]
                for v in vals:
                    self.assertFalse(any(mark in v for mark in ('✎', '◆', '~')), v)

            # Multi-facet categories keep the aggregate separate from a personal entry.
            panel.score_filter.set('gpt-6.1-sol')
            self.assertIn('gpt-6.1-sol', panel.score_title._tooltip_text)
            panel.manual_target.set('编码能力 · 整个类别')
            panel.show_manual_current()
            self.assertEqual(panel.manual_level.get(), '')
            self.assertIn('类别等级按路由器的类别目标换算', panel.manual_current._tooltip_text)
            self.assertIn('来源：', panel.manual_current.cget('text'))

            # Saving whole-category tool_operation = 3.0 round-trips and prefills 3.0 (not 2.0).
            panel.manual_target.set('工具操作 · 整个类别')
            panel.show_manual_current()
            panel.manual_level.set('3.0')
            panel.run.reset_mock()
            panel.save_manual_score()
            work, done = panel.run.call_args.args[:2]
            done(work())
            panel.scores_loaded(router_data.score_overview())
            self.assertTrue(all(not panel.scores_table.item(iid, 'tags')
                                for iid in panel.scores_table.get_children()))
            panel.manual_target.set('工具操作 · 整个类别')
            panel.show_manual_current()
            self.assertEqual(panel.manual_level.get(), '3.0')

            # Clearing whole-category coding when only coding.faithfulness is set reports remaining facet override.
            router_data.set_manual_score('gpt-6.1-sol', 'coding.faithfulness', 1.6)
            panel.scores_loaded(router_data.score_overview())
            panel.manual_target.set('编码能力 · 整个类别')
            panel.show_manual_current()
            panel.run.reset_mock()
            panel.clear_manual_score()
            work, done = panel.run.call_args.args[:2]
            done(work())
            self.assertIn('coding.faithfulness', panel.status.get())

            # Jump button opens Decision Compass on the quota-line tab.
            panel.open_quota_compass()
            self.assertEqual(panel.current, 'scoring')
            self.assertEqual(panel.list_switch.value, 'quota')

    def test_radar_drags_are_per_model_drafts_until_one_local_save(self):
        import json
        from types import SimpleNamespace
        import radar_chart
        import user_scores

        path = self.directory / 'user-scores.json'
        with mock.patch.dict('os.environ', {user_scores.ENV_VAR: str(path)}), \
                mock.patch.object(router_data, 'live_economy_windows', side_effect=AssertionError('unexpected quota read')):
            panel = self.open()
            panel.show_setting('scores')
            work, done = panel.run.call_args.args[:2]
            done(work())
            panel.score_filter.set('gpt-6.3-astra')
            radar = panel.score_radar
            # Ordinary test windows are withdrawn. Supply the canvas geometry, not synthetic scores.
            with mock.patch.object(radar, 'winfo_width', return_value=410), \
                    mock.patch.object(radar, 'winfo_height', return_value=340):
                radar.draw()
                self.assertNotIn('economy', radar.handles)
                # Returning to the handle must cancel even a non-rounded initial rating.
                original = radar.levels['coding']
                x, y = radar.handles['coding']
                start = SimpleNamespace(x=round(x), y=round(y))
                radar.press(start)
                radar.motion(SimpleNamespace(x=radar.cx, y=radar.cy))
                radar.release(start)
                self.assertEqual(radar.levels['coding'], original)
                self.assertFalse(panel.score_drafts)
                for key, value in [('creativity', 1.4), ('coding', 2.5)]:
                    x, y = radar.handles[key]
                    radar.press(SimpleNamespace(x=x, y=y))
                    x, y = radar_chart.point(radar.cx, radar.cy, radar.radius * value / 4, radar.axes.index(key), 5)
                    radar.release(SimpleNamespace(x=x, y=y))
                    self.assertEqual(radar.levels[key], value)
            self.assertFalse(path.exists())
            panel.score_filter.set('gpt-6.1-sol')
            self.assertTrue(panel.score_save.instate(['disabled']))
            panel.score_filter.set('gpt-6.3-astra')
            panel.score_save.invoke()
            work, done = panel.run.call_args.args[:2]
            done(work())
            saved = json.loads(path.read_text(encoding='utf-8'))['scores']
            self.assertEqual(set(saved), {'gpt-6.3-astra'})
            self.assertEqual({k: v['level'] for k, v in saved['gpt-6.3-astra'].items()},
                             {'creativity': 1.4, 'coding': 2.5})
            self.assertTrue(panel.score_input.instate(['disabled']))
            work, done = panel.run.call_args.args[:2]
            done(work())
            self.assertEqual(radar.levels['creativity'], 1.4)
            panel.manual_level.set('3.75')
            panel.score_cancel.invoke()
            self.assertEqual(radar.levels['coding'], 2.5)

    def test_latest_cli_read_wins_over_a_slower_read(self):
        panel = self.open()
        panel.run.reset_mock()
        panel.load_cli()
        old = panel.run.call_args.args[1]
        panel.load_cli()
        new = panel.run.call_args.args[1]
        new([])
        old(CLI_ROWS)
        self.assertEqual(panel.cli_inventory, [])

    def test_update_completion_discards_a_snapshot_started_before_the_update(self):
        panel = self.open()
        panel.load_cli()
        old = panel.run.call_args.args[1]
        with mock.patch.object(cli_updates, 'update_all', return_value=RESULT):
            panel.update_all_cli()
            work, done = panel.run.call_args.args[:2]
            done(work())
            fresh = panel.run.call_args.args[1]
            latest = [{**CLI_ROWS[0], 'version': '9.9.9', 'status': 'current'}]
            fresh(latest)
            old(CLI_ROWS)
        self.assertEqual(panel.cli_inventory, latest)
        self.assertEqual(panel.cli_status.get(), RESULT['summary'])

    def test_chip_layout_uses_available_width_and_reuses_widgets(self):
        panel = self.open()
        sample = row()
        sample['models'] = [{**sample['models'][0], 'model': f'model-{i}', 'model_label': f'Selected model {i}'} for i in range(8)]
        panel.models_rows_loaded([sample])
        widgets = panel.model_widgets[0]
        labels = list(widgets['chip_labels'])
        with mock.patch.object(widgets['chips'], 'winfo_width', return_value=1500):
            panel.layout_selected_chips(widgets)
            wide = widgets['visible_chips']
        with mock.patch.object(widgets['chips'], 'winfo_width', return_value=300):
            panel.layout_selected_chips(widgets)
            narrow = widgets['visible_chips']
        self.assertGreater(wide, narrow)
        self.assertEqual(labels, widgets['chip_labels'])
        positions = [label.place_info() for label in labels[:narrow]]
        positions += [widgets['overflow'].place_info(), widgets['dropdown'].place_info()]
        self.assertEqual(int(positions[-1]['y']), int(positions[-2]['y']))
        self.assertLess(int(positions[-1]['x']) - int(positions[-2]['x']), 100)
        widgets['overflow'].invoke()
        self.assertEqual(panel.model_menu_key, ('codex', 'codex'))

    def test_dropdown_is_anchored_below_the_inline_edit_entry(self):
        panel = self.open()
        panel.models_rows_loaded([row()])
        edit = panel.model_widgets[0]['dropdown']
        with mock.patch.object(edit, 'winfo_rootx', return_value=100), \
             mock.patch.object(edit, 'winfo_rooty', return_value=80), \
             mock.patch.object(edit, 'winfo_height', return_value=25), \
             mock.patch.object(self.root, 'winfo_width', return_value=2000), \
             mock.patch.object(self.root, 'winfo_rootx', return_value=0), \
             mock.patch.object(self.root, 'winfo_screenheight', return_value=3000):
            edit.invoke()
        panel.model_menu.update_idletasks()
        self.assertTrue(panel.model_menu.geometry().endswith('+100+105'), panel.model_menu.geometry())

    def test_dropdown_bulk_actions_and_tagged_entries(self):
        panel = self.open()
        sample = row()
        sample['models'].append({'model': 'new-model', 'model_label': 'New Model', 'enabled': False, 'partial': False,
                                 'routed': True, 'tags': ['默认分', '估价'], 'availability': 'detected',
                                 'bundle_ids': ['new_high']})
        sample['models'][0]['availability'] = 'missing'
        panel.models_rows_loaded([sample])
        panel.model_widgets[0]['dropdown'].invoke()
        self.assertIn('未检测到', panel.model_menu_items[0][2].cget('text'))
        self.assertIn('默认分 · 估价', panel.model_menu_items[1][2].cget('text'))
        self.assertFalse(panel.model_menu_items[1][2].instate(['disabled']))
        with mock.patch.object(router_data, 'set_harness_models') as save:
            for action in ('all', 'invert', 'clear'):
                panel.run.reset_mock()
                panel.model_menu_actions[action].invoke()
                panel.run.call_args.args[0]()
            self.assertEqual([call.args for call in save.call_args_list],
                             [('codex', 'codex', 'all'), ('codex', 'codex', 'invert'), ('codex', 'codex', 'clear')])
        with mock.patch.object(panel, 'fill_model_menu') as rebuild, mock.patch.object(panel, 'fill_selected_models') as layout:
            panel.models_rows_loaded([sample])
            rebuild.assert_not_called()
            layout.assert_not_called()
        sample['models'][0]['enabled'] = False
        panel.models_rows_loaded([sample])
        self.assertEqual(panel.model_widgets[0]['chip_labels'][0].cget('text'), '未选模型')

    def test_account_directory_editor_validates_and_saves_one_account_rule(self):
        panel = self.open()
        panel.models_rows_loaded([row(), row('pi')])
        with mock.patch.object(router_data, 'read_account_cwd', return_value='^D:/projects(/|$)'):
            panel.model_widgets[0]['cwd'].invoke()
        self.assertIn('✓ D:/projects/example', panel.cwd_preview.get())
        panel.cwd_pattern.set('[')
        self.assertTrue(panel.cwd_save_button.instate(['disabled']))
        panel.cwd_pattern.set('^D:/work(/|$)')
        self.assertFalse(panel.cwd_save_button.instate(['disabled']))
        with mock.patch.object(router_data, 'save_account_cwd', return_value='saved') as save:
            panel.run.reset_mock()
            panel.cwd_save_button.invoke()
            work, done = panel.run.call_args.args[:2]
            done(work())
            save.assert_called_once_with('codex', '^D:/work(/|$)')

    def test_manual_model_refresh_bypasses_the_cache(self):
        panel = self.open()
        panel._catalog_refreshing = False
        panel.model_refresh_button.state(['!disabled'])
        with mock.patch.object(router_data, 'refresh_model_catalog', return_value=[row()]) as refresh:
            panel.run.reset_mock()
            panel.model_refresh_button.invoke()
            work, done = panel.run.call_args.args[:2]
            done(work())
            refresh.assert_called_once_with(force=True)

    def test_a_slower_batch_refresh_cannot_overwrite_a_newer_page(self):
        panel = self.open()
        panel.run.reset_mock()
        with mock.patch.object(cli_updates, 'update_all', return_value=RESULT):
            panel.update_all_cli()
            update_work, update_done = panel.run.call_args.args[:2]
            self.assertEqual(update_work(), RESULT)
            panel.run.reset_mock()
            update_done(RESULT)
            batch_apply = panel.run.call_args.args[1]
        newer = [{**CLI_ROWS[0], 'version': '9.9.9', 'status': 'current'}]
        panel.load_cli()
        fresh = panel.run.call_args.args[1]
        fresh(newer)
        batch_apply([{**CLI_ROWS[0], 'version': '0.1.0', 'status': 'outdated'}])
        self.assertEqual(panel.cli_inventory, newer)
        self.assertNotEqual(panel.cli_status.get(), RESULT['summary'])

    def test_real_worker_keeps_ui_responsive_and_delivers_progress(self):
        panel = self.open(real_worker=True)
        for _ in range(60):
            self.root.update()
            if panel.busy_jobs == 0:
                break
            time.sleep(.01)
        self.assertEqual(panel.busy_jobs, 0)
        gate = threading.Event()
        def install(progress):
            progress('checking fixture')
            gate.wait(10)
            return RESULT
        with mock.patch.object(cli_updates, 'update_all', side_effect=install):
            started = time.monotonic()
            panel.cli_update_button.invoke()
            self.assertLess(time.monotonic() - started, 1)
            self.root.update()
            gate.set()
            deadline = time.monotonic() + 10
            while panel.busy_jobs and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
        for thread in panel.long_jobs:
            thread.join(5)
        self.assertEqual(panel.busy_jobs, 0)
        self.assertEqual(panel.cli_status.get(), RESULT['summary'])

    def test_unified_toolbar_controls_and_partial_unchecked_summary(self):
        import update_status

        panel = self.open()
        self.assertEqual(panel.cli_update_button.cget('text'), '检查更新')
        self.assertEqual(panel.cli_progress_button.cget('text'), '更新进度')
        self.assertEqual(panel.cli_log_button.cget('text'), '更新日志')
        self.assertEqual(panel.model_refresh_button.cget('text'), '刷新模型')
        panel.cli_loaded([
            {'id': 'codex', 'path': 'codex.cmd', 'source': 'npm', 'version': '0.165', 'status': 'current', 'can_update': True, 'providers': ['codex']},
            {'id': 'claude', 'path': 'claude.exe', 'source': 'native', 'version': '2.1.0', 'status': 'unchecked', 'can_update': True, 'providers': ['claude']},
        ])
        self.assertEqual(panel.cli_status.get(), 'CLI：2 已安装 · 0 可更新')
        panel.show('plugins')
        self.assertEqual(panel.plugins_update_button.cget('text'), '检查更新')
        self.assertEqual(panel.plugins_progress_button.cget('text'), '更新进度')
        self.assertEqual(panel.plugins_log_button.cget('text'), '更新日志')
        with mock.patch.object(update_status, 'open_window') as open_win, \
                mock.patch.object(cli_updates, 'update_all', return_value=RESULT):
            panel.show('policy')
            panel.update_all_cli()
            open_win.assert_called_once()


if __name__ == '__main__':
    unittest.main()
