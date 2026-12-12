"""Later Paseo turns use the first-turn provider recording path, with a separate turn identity."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import dispatch_flow
import dispatch_registry as registry
import provider_retry
import quota_exhaustion

NOW = datetime(2026, 12, 8, 14, 36, tzinfo=timezone.utc)
DISPATCH = 'first-dispatch'
WORKER = 'existing-worker'
ACCOUNT = 'test-login'
MODEL = 'known-model'


def setup_dispatch(monkeypatch, tmp_path):
    monkeypatch.setenv('ROUTER_DISPATCH_DB', str(tmp_path / 'dispatch.sqlite3'))
    monkeypatch.setenv('ROUTER_PROVIDER_RETRY', str(tmp_path / provider_retry.FILE))
    monkeypatch.setenv('ROUTER_STATE_DIR', str(tmp_path))
    first = {'dispatch_id': DISPATCH, 'decision_id': 'first-decision', 'parent_id': 'parent',
             'agent_id': WORKER, 'state': 'completed', 'launched_at': registry.stamp(NOW - timedelta(hours=2)),
             'released_at': registry.stamp(NOW - timedelta(hours=1)),
             'bundle': {'account': ACCOUNT, 'provider': 'test-provider', 'model': MODEL}}
    with registry.transaction() as db:
        registry.save(db, first)
    return first


def failure(at=NOW, code='provider_turn_failed', text="You've hit your 5-hour limit · resets 4:50pm (UTC)"):
    return {'agent_id': WORKER, 'turn_at': registry.stamp(at), 'terminal': {
        'reason': 'error', 'failure_code': code, 'at': registry.stamp(at + timedelta(seconds=1)),
        'provider_message': text}}


def test_later_turn_uses_provider_scope_and_latches_the_window_from_durable_handoff(monkeypatch, tmp_path):
    setup_dispatch(monkeypatch, tmp_path)
    end = failure()
    inbox = tmp_path / 'paseo-followup-failures'
    inbox.mkdir()
    handoff = inbox / 'receipt.json'
    handoff.write_text(json.dumps(dict(end, dispatch_id=DISPATCH)), encoding='utf-8')
    with patch.object(registry, 'record_followup_failure', side_effect=OSError('busy')):
        assert registry.ingest_followup_failures() == 0
        assert handoff.exists()
    with patch.object(registry, 'quota_latch', return_value=registry.QuotaLatch(None, ['five_hour'])), \
            patch.object(provider_retry, 'classify_scope', return_value=('account', {'quota_exhausted': True})) as judge:
        assert registry.ingest_followup_failures() == 1
        assert not handoff.exists()
        judge.assert_called_once_with(ACCOUNT, 'test-provider', MODEL, end['terminal']['provider_message'], 'provider_turn_failed')
    row = registry.inspect(DISPATCH)
    assert row['state'] == 'completed' and row['released_at'] == registry.stamp(NOW - timedelta(hours=1))
    assert row['followup_failures'][0]['scope'] == 'account'
    assert dispatch_flow.public(row)['followup_failures'] == row['followup_failures']
    assert 'provider_message' not in row['followup_failures'][0]
    latch = json.loads(quota_exhaustion.store_path().read_text())['accounts'][ACCOUNT]
    assert latch['windows'] == ['five_hour']
    assert latch['resets_at'] == '2026-12-08T16:50:00+00:00'


def test_a_receipt_without_a_dispatch_binding_cannot_deplete_the_current_login(monkeypatch, tmp_path):
    setup_dispatch(monkeypatch, tmp_path)
    with patch.object(registry, 'quota_latch', return_value=registry.QuotaLatch('current-login', ['usage'])), \
            patch.object(provider_retry, 'classify_scope', return_value=('account', {'quota_exhausted': True})):
        assert registry.record_followup_failure(DISPATCH, failure())
    assert quota_exhaustion.ends('current-login') is None
    assert not provider_retry.active(now=NOW + timedelta(seconds=2))


def test_success_stale_or_unbound_turns_have_no_provider_effect(monkeypatch, tmp_path):
    setup_dispatch(monkeypatch, tmp_path)
    with patch.object(provider_retry, 'classify_scope', side_effect=AssertionError('not a bound later failure')):
        assert registry.record_followup_failure(DISPATCH, failure(code='success')) is False
        assert registry.record_followup_failure(DISPATCH, failure(NOW - timedelta(hours=1))) is False
        assert registry.record_followup_failure(DISPATCH, dict(failure(), agent_id='other-worker')) is False
        assert registry.record_followup_failure('unknown', failure()) is False
    assert 'followup_failures' not in registry.inspect(DISPATCH)


def test_duplicate_failure_is_not_reclassified_and_another_turn_has_its_own_hold(monkeypatch, tmp_path):
    setup_dispatch(monkeypatch, tmp_path)
    with patch.object(provider_retry, 'classify_scope', return_value=('transient', {})) as judge:
        assert registry.record_followup_failure(DISPATCH, failure())
        assert not registry.record_followup_failure(DISPATCH, failure())
        assert judge.call_count == 1
        assert registry.record_followup_failure(DISPATCH, failure(NOW + timedelta(minutes=8)))
        assert judge.call_count == 2
    recent = registry.inspect(DISPATCH)['followup_failures']
    assert len({r['turn_at'] for r in recent}) == 2
    assert provider_retry.reason({'account': ACCOUNT, 'model': MODEL},
                                 provider_retry.active(now=NOW + timedelta(minutes=8)))
