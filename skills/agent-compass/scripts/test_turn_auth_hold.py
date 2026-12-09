"""Inference authentication is an account fact, independent of usage and naming."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import account_fleet
import account_state
import dispatch_fallback
import dispatch_registry
import decision_ledger
import provider_retry
import provider_inventory
import route_judge
import turn_refusal

NOW = datetime(2026, 12, 8, 14, tzinfo=timezone.utc)
ACCOUNT = 'fixture-account'
BUNDLE = {'account': ACCOUNT, 'provider': ACCOUNT, 'model': 'first-model'}
AUTH = ('account', {'authentication_failed': True})
PLACE = 'Configured Partner'
MESSAGE = ('[System Error] API Error: 502 Claude Code could not authenticate this account; sign in again in magpie. '
           'This is a server-side issue, usually temporary.')


@pytest.fixture(autouse=True)
def hold_store(tmp_path, monkeypatch):
    monkeypatch.setenv('ROUTER_PROVIDER_RETRY', str(tmp_path / provider_retry.FILE))


@pytest.fixture(autouse=True)
def discovered_provider(monkeypatch):
    monkeypatch.setattr(provider_inventory, 'discover', lambda: {
        'accounts': {ACCOUNT: {'family': PLACE}}, 'saved': []})


def record(message='opaque refusal', dispatch_id='dispatch-one', at=NOW, answer=AUTH, code='provider_turn_failed'):
    return provider_retry.record(BUNDLE, {'failure_code': code, 'provider_message': message},
                                 dispatch_id=dispatch_id, at=at, accounts={},
                                 classify=lambda *_: answer)


def test_terminal_auth_error_holds_the_account_not_its_models_or_siblings():
    row = {'bundle': BUNDLE, 'launched_at': (NOW - timedelta(seconds=1)).isoformat(), 'state': 'started',
           'agent_id': 'worker', 'dispatch_id': 'dispatch-one'}
    terminal = {'failure_code': 'provider_turn_failed', 'at': NOW.isoformat(), 'provider_message': MESSAGE}
    with patch.object(dispatch_registry, 'inspect', return_value=row), \
            patch.object(provider_retry, 'classify_scope', return_value=AUTH) as classifier:
        assert dispatch_registry.classify_provider_failure(row['dispatch_id'], terminal) == 'account'
        classifier.assert_called_once_with(ACCOUNT, ACCOUNT, 'first-model', MESSAGE, 'provider_turn_failed')
    holds = provider_retry.active(now=NOW)
    other_model = dict(BUNDLE, model='second-model')
    assert f'sign in again in {PLACE}' in provider_retry.reason(other_model, holds)
    assert provider_retry.reason(dict(other_model, account='other-login'), holds) is None
    assert provider_retry.record(BUNDLE, terminal, dispatch_id='dispatch-one', at=NOW + timedelta(minutes=1)) is None
    assert record('API Error: 502 upstream timed out', dispatch_id='different', answer=('transient', {}))['scope'] == 'transient'
    failed = dict(row, state='failed', failure_code='provider_turn_failed')
    assert f'sign in again in {PLACE}' in dispatch_fallback.failure_of(failed)['detail']
    with patch.object(decision_ledger, 'LEDGER_WRITES', False), \
            patch.object(provider_retry, 'active', return_value=holds), \
            patch.object(account_fleet, 'load_accounts', return_value={'_discovery': {}}):
        result, _, _ = route_judge._stage_result(route_judge.build_parser().parse_args(['providers']))
    assert f'sign in again in {PLACE}' in result['inference_authentication_holds'][ACCOUNT]


def test_auth_hold_expires_at_the_existing_account_retry_time_without_a_clear():
    record()
    due = NOW + timedelta(hours=account_state.LATCH_RETRY_HOURS)
    assert provider_retry.reason(BUNDLE, provider_retry.active(now=due - timedelta(microseconds=1)))
    assert not provider_retry.clear(ACCOUNT)
    assert provider_retry.reason(BUNDLE, provider_retry.active(now=due)) is None


def test_fresh_usage_alone_does_not_lift_an_auth_hold():
    record()
    newer = NOW + timedelta(minutes=1)
    assert not provider_retry.lift_after_reading(ACCOUNT, last_good=newer.isoformat())
    assert provider_retry.reason(BUNDLE, provider_retry.active(now=newer))


def test_a_named_route_and_new_turn_still_get_the_auth_fact():
    record()
    now = NOW + timedelta(seconds=1)
    fleet = account_fleet.load_accounts(account_fleet.reference_fleet_path(), read_only=True)
    fleet['accounts'][ACCOUNT] = {}
    refusal = dispatch_registry.launch_fact_refusal(
        BUNDLE, fleet, {}, now, user_named=True, records=lambda: ())
    assert isinstance(refusal, dispatch_registry.RouteFactRefused)
    assert f'sign in again in {PLACE}' in refusal.cause
    exclusions = [provider_retry.reason(BUNDLE, provider_retry.active(now=now))]
    assert dispatch_registry.plan_row_holds({'excluded': exclusions}, named=True) == (exclusions, [])
    with patch.object(dispatch_registry, 'read_dispatches', return_value=[]), \
            patch.object(turn_refusal, 'worker_row', return_value={'dispatch_id': 'dispatch-one', 'bundle': BUNDLE}):
        assert f'sign in again in {PLACE}' in turn_refusal.worker_refusal('worker', now=now)
        assert f'sign in again in {PLACE}' in turn_refusal.gate_refusal(
            'worker', now=now, bundle=BUNDLE, dispatch_id='dispatch-one', accounts={})


def test_auth_words_without_classifier_flag_hold_nothing():
    assert record(MESSAGE, answer=('none', {})) is None
    assert not provider_retry.active(now=NOW)


def test_sign_in_uses_the_configured_host_without_url_credentials(tmp_path, monkeypatch):
    import json
    settings = tmp_path / 'accounts-override.json'
    settings.write_text(json.dumps({'schema_version': 2, 'accounts': {ACCOUNT: {
        'endpoint': 'https://user:secret@login.example.test/private?token=secret'}}}), encoding='utf-8')
    monkeypatch.setenv('AGENTCOMPASS_ACCOUNTS_OVERRIDE', str(settings))
    entry = record()
    assert entry['sign_in_at'] == 'login.example.test'
    assert entry['message'] is None


def test_auth_flag_requires_account_scope_and_a_terminal_turn():
    assert record(answer=('none', {'authentication_failed': True})) is None
    entry = record(dispatch_id='retry', code='provider_retry_stuck')
    assert not entry.get('sign_in_at')


def test_receipt_sweep_preserves_settled_cause_and_recovers_owed_auth_effect(tmp_path):
    import json
    terminal = {'reason': 'error', 'at': NOW.isoformat(), 'failure_code': 'provider_turn_failed',
                'provider_message': MESSAGE}
    conflict = {'state': 'failed', 'failure_code': 'task_input_rejected', 'bundle': BUNDLE,
                'launched_at': (NOW - timedelta(seconds=1)).isoformat()}
    good = dict(conflict, failure_code='provider_turn_failed', side_effects_due=['provider_failure_record'])
    folder = tmp_path / 'receipts'
    folder.mkdir()
    for dispatch_id in ('unrelated', 'owed'):
        (folder / (dispatch_id + '.json')).write_text(json.dumps({'dispatch_id': dispatch_id, 'terminal': terminal}))
    with patch.object(dispatch_registry, 'inspect', side_effect=lambda d, _: conflict if d == 'unrelated' else good), \
            patch.object(provider_retry, 'classify_scope', return_value=AUTH) as classifier:
        assert [entry['source'] for entry in provider_retry.ingest(notifications=folder, accounts={})] == ['owed']
        assert provider_retry.ingest(notifications=folder, accounts={}) == []
        classifier.assert_called_once()
    assert provider_retry.dispatch_scope('unrelated') is None


def test_continuation_and_notice_keep_auth_independent_of_context():
    import worker_sessions
    row = {'state': 'started', 'dispatch_id': 'dispatch-one', 'agent_id': 'worker', 'bundle': BUNDLE,
           'launched_at': (NOW - timedelta(seconds=1)).isoformat()}
    terminal = {'reason': 'error', 'at': NOW.isoformat(), 'failure_code': 'provider_turn_failed',
                'provider_message': MESSAGE}
    with patch.object(dispatch_registry, 'read_dispatches', return_value=[row]), \
            patch.object(dispatch_registry, 'inspect', return_value=row), \
            patch.object(provider_retry, 'classify_scope', return_value=AUTH) as classifier, \
            patch.object(dispatch_registry, 'watcher_receipt', return_value={'terminal': terminal}), \
            patch.object(worker_sessions, 'rotation_threshold', return_value=2000000):
        # Settlement and the notice verdict are separate: the latter can only read already-classified facts.
        for state, expected in (
            ({'telemetry_status': 'unknown', 'telemetry_reason': 'session_log_unavailable'}, 'unknown'),
            ({'compacted_tokens': 1500000, 'context_tokens': 1000000}, 'rotate'),
        ):
            with patch.object(worker_sessions, 'session_state', return_value=state):
                # One-argument callers (roll, CLI) must also surface an already-recorded hold.
                with patch.object(provider_retry, 'active', return_value={
                        ACCOUNT: {'account': ACCOUNT, 'sign_in_at': PLACE, 'retry_at': '2026-12-08T20:00:00Z'}}):
                    verdict = worker_sessions.continuation_verdict('worker')
                assert verdict.startswith(f'Continuation: {expected}')
                assert f'sign in again in {PLACE}' in verdict
                dispatch_registry.classify_provider_failure('dispatch-one', terminal)
                notice_verdict = worker_sessions.continuation_verdict('worker', 'dispatch-one')
                assert notice_verdict.startswith(f'Continuation: {expected}')
                assert f'sign in again in {PLACE}' in notice_verdict
        classifier.assert_called_once()


def test_notice_cli_preserves_telemetry_verdict_when_registry_is_busy(capsys):
    import runpy
    import sqlite3
    import sys
    import worker_sessions
    with patch.object(provider_retry, 'dispatch_scope', return_value=None), \
            patch.object(dispatch_registry, 'read_dispatches', side_effect=sqlite3.OperationalError('locked')), \
            patch.object(sys, 'argv', ['worker_sessions.py', 'worker', 'dispatch-one']):
        # Run the actual CLI. The real telemetry can be absent here; it still must emit its own verdict.
        runpy.run_path(worker_sessions.__file__, run_name='__main__')
    line = capsys.readouterr().out
    assert line.startswith('Continuation: unknown (')
    assert 'verdict_unavailable' not in line


@pytest.mark.parametrize(('inventory', 'place'), [
    ({'accounts': {ACCOUNT: {'provider': 'gateway-alias', 'family': 'claude'}}}, 'claude'),
    ({'accounts': {}}, None),
])
def test_sign_in_place_is_not_a_route_alias(inventory, place):
    with patch.object(provider_inventory, 'discover', return_value=inventory):
        hold = record()
        cue = provider_retry.auth_receipt('dispatch-one')
    assert hold.get('sign_in_at') == place
    assert 'gateway-alias' not in cue
    assert ('sign in again in claude' if place else 'sign in to the configured account again') in cue
    assert provider_retry.reason(BUNDLE, provider_retry.active(now=NOW)).startswith(provider_retry.AUTH_PREFIX)


def test_an_owed_failure_record_runs_on_the_row_after_it_settled(tmp_path):
    # Rule (dispatch_registry._finish_pending_side_effects): a record the transition to failed owed is made though the
    # settled row now reads `failed` with no code of its own; only the receipt's failure of this launch is checked.
    terminal = {'reason': 'error', 'at': NOW.isoformat(), 'failure_code': 'provider_turn_failed',
                'provider_message': MESSAGE}
    row = {'dispatch_id': 'owed', 'state': 'failed', 'bundle': BUNDLE, 'side_effects_due': ['provider_failure_record'],
           'launched_at': (NOW - timedelta(seconds=1)).isoformat(), 'events': [{'state': 'failed', 'reason': ''}]}
    db = tmp_path / 'dispatch.sqlite3'
    db.write_bytes(b'')
    with patch.object(dispatch_registry, '_read_only'), \
            patch.object(dispatch_registry, '_pending_side_effect_rows', return_value=[row]), \
            patch.object(dispatch_registry, 'watcher_receipt', return_value={'terminal': terminal}), \
            patch.object(dispatch_registry, 'transaction'), \
            patch.object(dispatch_registry, 'get', return_value=dict(row)), \
            patch.object(dispatch_registry, 'save'), \
            patch.object(provider_retry, 'record') as recorded:
        dispatch_registry._finish_pending_side_effects(db, NOW)
    recorded.assert_called_once()
