"""User-initiated quota refreshes, with an offline collector and mock widgets."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import i18n
import panel_quota
import router_data
from usage_core import ProviderUsage, UsageWindow


def test_manual_failure_is_visible_on_that_card_until_a_good_reading(monkeypatch):
    monkeypatch.setattr(i18n, 'get_language', lambda: 'zh')
    old = datetime.now(timezone.utc) - timedelta(days=1)
    cards = [
        {'account': 'work', 'label': 'Work', 'kind': 'warn', 'status': 'usage_failing',
         'badge': '读数失败：上游拒绝', 'usage_status': 'stale', 'fetched_at': old.isoformat(),
         'refreshable': True, 'windows': [{'id': 'weekly', 'remaining_pct': 68.0}]},
        {'account': 'other', 'label': 'Other', 'kind': 'ok', 'status': 'ready',
         'refreshable': True, 'windows': []},
    ]
    collect = Mock(return_value=[
        ProviderUsage('work', 'Work', available=True, stale=True, error='refused',
                      error_status=401, windows=[UsageWindow('weekly', 'Weekly', 32.0)]),
        ProviderUsage('other', 'Other')
    ])
    monkeypatch.setattr(router_data, 'usage_providers', list)
    monkeypatch.setattr(router_data, 'refresh_plan_tiers', Mock())
    monkeypatch.setattr(router_data, 'collect_usage_now', collect)
    page = panel_quota.QuotaPage()
    page.closing = False
    page.data_module = lambda: router_data
    page._rendered_quota_cards = cards
    page._quota_refresh_pending = set()
    page._quota_refresh_failed = {}
    page.run = Mock()
    page.status = Mock()
    page.load_quota = Mock()
    page.hide_quota_tip = Mock()
    read_at, share, bar, other_detail = Mock(), Mock(), Mock(), Mock()
    read_at.winfo_manager.return_value = 'grid'
    card_widgets = {'read_at': read_at, 'windows': [(Mock(), share, bar, Mock())]}
    page.quota_cards = [card_widgets]
    page.quota_unmetered_cards = [{'detail': other_detail}]
    page.fill_quota_cards(cards)
    assert read_at.configure.call_args.kwargs['text'].startswith('旧读数')
    assert '重新登录' not in card_widgets['tooltip_text']

    page.refresh_usage()
    assert read_at.configure.call_args.kwargs['text'] == '刷新中…'
    assert other_detail.configure.call_args.kwargs['text'] == '刷新中…'
    work, done, _ = page.run.call_args.args
    done(work())
    collect.assert_called_once_with(['work', 'other'])
    assert read_at.configure.call_args.kwargs['text'] == '刷新失败'
    assert share.configure.call_args.kwargs['text'] == '68%'
    assert bar.set_segments.call_args.kwargs['stale']
    assert router_data.login_recovery() in card_widgets['tooltip_text']
    assert other_detail.configure.call_args.kwargs['text'] != '刷新失败'
    page.load_quota.assert_called_once_with(True)

    # A passive redraw of the same cache is not evidence that the refresh succeeded.
    page.fill_quota_cards(cards)
    assert read_at.configure.call_args.kwargs['text'] == '刷新失败'
    cards[0].update(status='ready', kind='ok', badge='就绪', usage_status='fresh',
                    fetched_at=datetime.now(timezone.utc).isoformat())
    page.fill_quota_cards(cards)
    assert read_at.configure.call_args.kwargs['text'] != '刷新失败'
    assert '重新登录' not in card_widgets['tooltip_text']


def test_recovery_uses_explicit_credential_refusal_not_provider_name_or_a_plan_lapse(monkeypatch):
    monkeypatch.setattr(i18n, 'get_language', lambda: 'en')
    readings = [
        ProviderUsage('one', 'One', error='denied', error_status=403),
        ProviderUsage('two', 'Two', error='denied', error_status=403, error_code='plan_expired'),
        ProviderUsage('three', 'Three', error='network error'),
    ]
    monkeypatch.setattr(router_data, 'usage_providers', list)
    monkeypatch.setattr(router_data, 'refresh_plan_tiers', Mock())
    monkeypatch.setattr(router_data, 'collect_usage_now', Mock(return_value=readings))
    summary, failed = router_data.refresh_usage_result(['one', 'two', 'three'])

    assert summary.startswith('Quota refresh failed')
    login = "Sign in again in the provider’s own CLI or app, then refresh quota."
    assert failed['one'] == login
    assert failed['two'] == failed['three'] == 'Could not read quota. Check the provider status.'
    assert router_data.account_exclusion_recovery({'status': 'auth_failed'}) == login
