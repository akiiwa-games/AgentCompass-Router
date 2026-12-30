"""What a quota refresh the user asked for leaves on the cards, with an offline collector."""
from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock
from unittest.mock import Mock

import pytest

import i18n
import panel_quota
import panel_widgets
import router_data
from usage_core import ProviderUsage, UsageWindow

LOGIN = '请在提供方自己的 CLI 或应用中重新登录，再刷新额度'
UNREAD = '无法读取额度，请检查提供方状态'
REAL_USAGE_PROVIDERS = router_data.usage_providers


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(i18n, 'get_language', lambda: 'zh')
    monkeypatch.setattr(router_data, 'usage_providers', list)
    monkeypatch.setattr(router_data, 'refresh_plan_tiers', Mock())
    monkeypatch.setattr(router_data, 'account_label', str)


def page_of(cards, data=router_data):
    """A quota page with mock widgets: one metered card and one small card per card of that kind."""
    page = panel_quota.QuotaPage()
    page.closing = False
    page.data_module = lambda: data
    page._rendered_quota_cards = cards
    page._quota_refresh_pending, page._quota_refresh_left = set(), {}
    page.run, page.status, page.load_quota, page.hide_quota_tip = Mock(), Mock(), Mock(), Mock()
    page.quota_cards = [{'refresh_state': Mock(), 'windows': [(Mock(), Mock(), Mock(), Mock())]}
                        for card in cards if card['windows']]
    page.quota_unmetered_cards = [{'detail': Mock(), 'windows': []} for card in cards if not card['windows']]
    return page


def finish(page):
    work, done, _ = page.run.call_args.args
    done(work())


def test_refresh_failed_is_a_read_that_was_tried_not_a_settled_answer_or_a_wait(monkeypatch):
    monkeypatch.setattr(router_data, 'collect_usage_now', Mock(return_value=[
        ProviderUsage('denied', 'Denied', available=True, stale=True, error='更新失败', error_status=403),
        ProviderUsage('lapsed', 'Lapsed', error='更新失败', error_status=403, error_code='plan_expired'),
        ProviderUsage('down', 'Down', available=False, error='/key/info 返回 500', error_status=500),
        ProviderUsage('cooling', 'Cooling', stale=True, error='限流退避中', waiting=True),
        ProviderUsage('no-permission', 'Key', available=False, usage_details={'kind': 'metered_usd', 'query': 'no_permission'}),
        ProviderUsage('read', 'Read'),
    ]))
    summary, left = router_data.refresh_usage_result(['denied', 'lapsed', 'down', 'cooling', 'no-permission', 'read'])

    assert set(left) == {'denied', 'lapsed', 'down', 'cooling'}           # the settled answer and the reading leave nothing
    assert left['cooling'] == {'failed': False, 'state': '限流退避中', 'hover': '限流退避中'}   # the collector's own word
    assert all(left[name]['failed'] and left[name]['state'] == '刷新失败' for name in ('denied', 'lapsed', 'down'))
    # The next step is the login only for a refused credential; a lapsed plan takes precedence. The collector's
    # reason, when it states one, is beside it.
    assert left['denied']['hover'] == LOGIN and left['lapsed']['hover'] == UNREAD
    assert left['down']['hover'] == f'/key/info 返回 500\n{UNREAD}'
    assert 'cooling' not in summary and 'no-permission' not in summary and 'down' in summary


def test_an_error_that_is_no_provider_answer_is_logged_and_marks_no_card(monkeypatch):
    collect = Mock()
    monkeypatch.setattr(router_data, 'collect_usage_now', collect)
    monkeypatch.setattr(router_data, 'refresh_plan_tiers', Mock(side_effect=NameError('tier')))
    cards = [{'account': 'work', 'label': 'Work', 'refreshable': True, 'windows': [{'id': 'weekly', 'remaining_pct': 68.0}]}]
    page = page_of(cards)
    with mock.patch.object(panel_widgets, 'log_error') as logged:
        page.refresh_usage()
        finish(page)
    collect.assert_not_called()                 # the plan-tier lookup failed first: no usage read ran
    logged.assert_called_once()
    assert page._quota_refresh_left == {} and page._quota_refresh_pending == set()
    assert page.quota_cards[0]['refresh_state'].call_args.args[0] == ''
    assert page.status.set.call_args.args[0] == '操作失败：tier'
    page.load_quota.assert_not_called()


def test_what_a_refresh_left_shows_on_its_card_until_a_later_good_reading(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    cards = [
        {'account': 'work', 'label': 'Work', 'kind': 'ok', 'status': 'ready', 'usage_status': 'fresh', 'fetched_at': old,
         'read_ok_at': old, 'refreshable': True, 'windows': [{'id': 'weekly', 'remaining_pct': 68.0}]},
        {'account': 'omp', 'label': 'OMP', 'kind': 'ok', 'status': 'ready', 'badge': '就绪', 'refreshable': True,
         'usage_note': 'Venice 余额读取失败或未刷新 (HTTP 401)', 'windows': []},
        {'account': 'other', 'label': 'Other', 'kind': 'ok', 'status': 'ready', 'badge': '就绪', 'refreshable': True,
         'usage_note': 'USD 3', 'windows': []},
    ]
    import venice_usage
    monkeypatch.setattr(venice_usage, 'refresh', lambda state: {'available': False, 'http_status': 401})
    monkeypatch.setattr(router_data, 'collect_usage_now', Mock(return_value=[
        ProviderUsage('work', 'Work', stale=True, error='登录凭据需由 Work 更新', error_status=401,
                      windows=[UsageWindow('weekly', 'Weekly', 32.0)]),
        ProviderUsage('other', 'Other')]))
    page = page_of(cards)
    work, omp, other = page.quota_cards[0], *page.quota_unmetered_cards
    state, (_, share, bar, _) = work['refresh_state'], work['windows'][0]

    page.refresh_usage(['work', 'omp'])
    assert state.call_args.args[0] == '刷新中…' and omp['detail'].configure.call_args.kwargs['text'].startswith('刷新中…')
    assert other['detail'].configure.call_args.kwargs['text'] == '就绪 · USD 3'      # only the cards asked
    finish(page)
    assert state.call_args.args[0] == '刷新失败' and share.configure.call_args.kwargs['text'] == '68%'
    assert bar.set_segments.call_args.kwargs['stale']
    # The hover carries the collector's reason beside the next step; a small card keeps its note beside the state.
    assert work['tooltip_text'].endswith(f'登录凭据需由 Work 更新\n{LOGIN}')
    assert omp['tooltip_text'].endswith(f'Venice 余额读取失败或未刷新 (HTTP 401)\n{UNREAD}')
    assert omp['detail'].configure.call_args.kwargs['text'] == '刷新失败 · Venice 余额读取失败或未刷新 (HTTP 401)'

    page.fill_quota_cards(cards)                # the same cache again is not a later reading
    assert state.call_args.args[0] == '刷新失败'
    now = datetime.now(timezone.utc).isoformat()
    cards[0].update(read_ok_at=now)
    cards[1].update(read_ok_at=now, usage_note='USD 12')
    page.fill_quota_cards(cards)                # a later good reading ends it, on a small card as on any other
    assert state.call_args.args[0] == '' and LOGIN not in work['tooltip_text']
    assert omp['detail'].configure.call_args.kwargs['text'] == '就绪 · USD 12'


def test_the_header_refresh_before_the_first_cards_reads_every_refreshable_account():
    data = Mock()
    data.refresh_usage_result.return_value = ('', {})
    page = page_of([], data)
    page.refresh_usage()
    finish(page)
    data.refresh_usage_result.assert_called_once_with(None)
    page.load_quota.assert_called_once_with(True)


def test_the_visible_next_step_of_an_exclusion_stays_short_and_the_longer_one_is_hover_text():
    for status in ('auth_failed', 'usage_failing'):
        visible, hover = (f({'status': status}) for f in (router_data.account_exclusion_recovery,
                                                          router_data.account_exclusion_hover))
        assert len(visible) < len(hover) and '提供方自己的 CLI 或应用' in hover and '自己的' not in visible


def test_a_gemini_app_card_is_refreshable_and_a_stopped_bridge_answers_waiting(monkeypatch):
    # Rule (router_data.USAGE_FAMILIES, usage_core.fetch_gemini_app_usage): a Gemini app card is refreshable from the
    # tray; its read stays `usage --if-running` (no browser started), so a stopped bridge answers `waiting` with why
    # (never "refreshed" and never "refresh failed") while keeping the cached reading and `surface_down_at` routable.
    import account_state
    import gemini_task
    import usage_core

    monkeypatch.setattr(router_data, 'usage_providers', REAL_USAGE_PROVIDERS)
    monkeypatch.setattr(router_data, 'refresh_plan_tiers', Mock())
    accounts = {
        'accounts': {'gemini-app-a': {'provider': 'gemini-app', 'windows': {'current': {'hours': 5}}, 'bundles': {}}},
        '_discovery': {'accounts': {'gemini-app-a': {'family': 'gemini-app', 'status': 'ready'}}},
    }
    monkeypatch.setattr(router_data, '_cached_accounts', lambda: accounts)
    assert router_data.usage_providers(['gemini-app-a'], accounts) == ['gemini-app-a']

    read_at = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    usage_core.put_gemini_app_reading('gemini-app-a', {
        'status': 'ok', 'plan': 'ULTRA', 'read_at': read_at,
        'windows': {'current-usage': {'percent_used': 15, 'resets_at': None}},
    })
    monkeypatch.setattr(gemini_task, 'missing', lambda *a, **k: None)
    read_calls = []
    monkeypatch.setattr(gemini_task, 'read_usage', lambda acct, *a, **k: read_calls.append(acct) or {'status': 'bridge_stopped'})

    summary, left = router_data.refresh_usage_result(['gemini-app-a'])
    assert read_calls == ['gemini-app-a']
    assert 'gemini-app-a' in left
    assert left['gemini-app-a']['failed'] is False
    assert '浏览器' in left['gemini-app-a']['state']
    assert '已刷新' not in summary and '失败' not in summary
    cached_row = usage_core.load_usage_cache()['providers']['gemini-app-a']
    assert account_state.SURFACE_DOWN in cached_row
    assert account_state.reading(cached_row, datetime.now(timezone.utc))[0] is None


class RefreshKeepsCardHeights(unittest.TestCase):
    def test_a_refresh_state_changes_no_card_height(self):
        import router_window
        import tk_test_support

        stamp = datetime.now(timezone.utc).isoformat()
        window = {'id': 'seven_day', 'hours': 168, 'remaining_pct': 55.0, 'reserved_pct': 0.0, 'reset_in': '4小时10分'}
        cards = [
            {'account': name, 'label': label, 'badge': badge, 'kind': kind, 'status': status, 'plan': 'pro',
             'usage_status': 'fresh', 'fetched_at': at, 'refreshable': True, 'windows': [dict(window)]}
            for name, label, badge, kind, status, at in (
                ('plain', 'Claude', '就绪', 'ok', 'ready', stamp),
                ('unread', 'Grok', '就绪', 'ok', 'ready', None),                       # no reading stamp to take the place of
                ('failing', 'Codex', '读数失败', 'warn', 'usage_failing', stamp),      # the stamp is under a state title
                ('long', 'An account with a long name', '就绪', 'ok', 'ready', stamp))]
        root = tk_test_support.shared_tk_root(self)
        root.geometry('+-3000+-3000')
        root.deiconify()
        with mock.patch.object(router_window.Panel, 'run'), \
                mock.patch.object(router_window.Panel, 'cached_account_cards', return_value=cards), \
                mock.patch.object(router_window.theme, 'set_window_icon'), \
                mock.patch.object(panel_widgets, 'log_error') as errors:
            panel = router_window.Panel(root, 'quota')
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            root.update()

            def heights():
                root.update()
                return [widgets['outer'].winfo_height() for widgets in panel.quota_cards]

            def placed(widgets):
                found, stack = [], [widgets['outer']]
                while stack:
                    widget = stack.pop()
                    stack.extend(widget.winfo_children())
                    if widget.winfo_manager() == 'place':
                        found.append(widget.cget('text'))
                return found
            before = heights()
            panel._quota_refresh_pending = {card['account'] for card in cards}
            panel.fill_quota_cards(cards)
            self.assertEqual(heights(), before)
            self.assertEqual(placed(panel.quota_cards[0]), ['刷新中…'])
            panel._quota_refresh_pending = set()
            panel._quota_refresh_left = {card['account']: (0.0, {'failed': True, 'state': '刷新失败', 'hover': UNREAD})
                                         for card in cards}
            panel.fill_quota_cards(cards)
            self.assertEqual(heights(), before)
            self.assertEqual(placed(panel.quota_cards[0]), ['刷新失败'])
            # A state too long for its place stays in the hover text and off the card.
            panel._quota_refresh_left['plain'] = (0.0, {'failed': False, 'state': '等待' * 40, 'hover': '等待' * 40})
            panel.fill_quota_cards(cards)
            self.assertEqual(heights(), before)
            self.assertEqual(placed(panel.quota_cards[0]), [])
            errors.assert_not_called()

    def test_unchanged_cards_still_update_capacity_price_error_warning(self):
        import router_window
        import tk_test_support

        stamp = datetime.now(timezone.utc).isoformat()
        window = {'id': 'seven_day', 'hours': 168, 'remaining_pct': 55.0, 'reserved_pct': 0.0, 'reset_in': '4小时10分'}
        cards = [{'account': 'plain', 'label': 'Claude', 'badge': '就绪', 'kind': 'ok', 'status': 'ready',
                  'plan': 'pro', 'usage_status': 'fresh', 'fetched_at': stamp, 'refreshable': True, 'windows': [window]}]
        root = tk_test_support.shared_tk_root(self)
        root.geometry('+-3000+-3000')
        root.deiconify()
        err = {'msg': None}
        with mock.patch.object(router_window.Panel, 'run'), \
                mock.patch.object(router_window.Panel, 'cached_account_cards', return_value=cards), \
                mock.patch.object(router_window.theme, 'set_window_icon'), \
                mock.patch.object(panel_widgets, 'log_error'):
            panel = router_window.Panel(root, 'quota')
            self.addCleanup(lambda: root.after_cancel(panel._poll_id))
            panel._quota_refresh_pending = set()
            panel._quota_refresh_left = {}
            with mock.patch.object(panel.data_module(), 'capacity_price_error', side_effect=lambda: err['msg']), \
                    mock.patch.object(panel, 'fill_quota_cards', wraps=panel.fill_quota_cards) as fill:
                panel.quota_cards_loaded(cards)
                self.assertEqual(fill.call_count, 0)
                self.assertNotIn('⚠', panel.quota_updated.cget('text'))
                err['msg'] = 'missing rate'
                panel.quota_cards_loaded(cards)
                self.assertEqual(fill.call_count, 0)
                self.assertIn('⚠', panel.quota_updated.cget('text'))
                self.assertEqual(panel.quota_updated._tooltip_text, 'missing rate')
                err['msg'] = None
                panel.quota_cards_loaded(cards)
                self.assertEqual(fill.call_count, 0)
                self.assertNotIn('⚠', panel.quota_updated.cget('text'))
                self.assertEqual(panel.quota_updated._tooltip_text, '')
