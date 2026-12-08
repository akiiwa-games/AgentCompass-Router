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
import route_judge
import turn_refusal

NOW = datetime(2026, 12, 8, 14, tzinfo=timezone.utc)
ACCOUNT = 'fixture-account'
BUNDLE = {'account': ACCOUNT, 'provider': ACCOUNT, 'model': 'first-model'}
MESSAGE = ('[System Error] API Error: 502 Claude Code could not authenticate this account; sign in again in magpie. '
           'This is a server-side issue, usually temporary.')


@pytest.fixture(autouse=True)
def hold_store(tmp_path, monkeypatch):
    monkeypatch.setenv('ROUTER_PROVIDER_RETRY', str(tmp_path / provider_retry.FILE))


def record(message=MESSAGE, dispatch_id='dispatch-one', at=NOW):
    return provider_retry.record(BUNDLE, {'failure_code': 'provider_turn_failed', 'provider_message': message},
                                 dispatch_id=dispatch_id, at=at, accounts={},
                                 classify=lambda *_: ('transient', {}))


def test_terminal_auth_error_holds_the_account_not_its_models_or_siblings():
    row = {'bundle': BUNDLE, 'launched_at': (NOW - timedelta(seconds=1)).isoformat(), 'state': 'started',
           'agent_id': 'worker', 'dispatch_id': 'dispatch-one'}
    terminal = {'failure_code': 'provider_turn_failed', 'at': NOW.isoformat(), 'provider_message': MESSAGE}
    with patch.object(dispatch_registry, 'inspect', return_value=row), \
            patch.object(provider_retry, 'classify_scope', return_value=('transient', {})) as classifier:
        assert dispatch_registry.classify_provider_failure(row['dispatch_id'], terminal) == 'account'
        classifier.assert_not_called()
    holds = provider_retry.active(now=NOW)
    other_model = dict(BUNDLE, model='second-model')
    assert 'sign in again in Magpie' in provider_retry.reason(other_model, holds)
    assert provider_retry.reason(dict(other_model, account='other-login'), holds) is None
    assert provider_retry.record(BUNDLE, terminal, dispatch_id='dispatch-one', at=NOW + timedelta(minutes=1)) is None
    assert record('API Error: 502 upstream timed out', dispatch_id='different')['scope'] == 'transient'
    failed = dict(row, state='failed', failure_code='provider_turn_failed')
    assert 'sign in again in Magpie' in dispatch_fallback.failure_of(failed)['detail']
    with patch.object(decision_ledger, 'LEDGER_WRITES', False), \
            patch.object(provider_retry, 'active', return_value=holds), \
            patch.object(account_fleet, 'load_accounts', return_value={'_discovery': {}}):
        result, _, _ = route_judge._stage_result(route_judge.build_parser().parse_args(['providers']))
    assert 'sign in again in Magpie' in result['inference_authentication_holds'][ACCOUNT]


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
    assert 'sign in again in Magpie' in refusal.cause
    exclusions = [provider_retry.reason(BUNDLE, provider_retry.active(now=now))]
    assert dispatch_registry.plan_row_holds({'excluded': exclusions}, named=True) == (exclusions, [])
    with patch.object(dispatch_registry, 'read_dispatches', return_value=[]), \
            patch.object(turn_refusal, 'worker_row', return_value={'dispatch_id': 'dispatch-one', 'bundle': BUNDLE}):
        assert 'sign in again in Magpie' in turn_refusal.worker_refusal('worker', now=now)
        assert 'sign in again in Magpie' in turn_refusal.gate_refusal(
            'worker', now=now, bundle=BUNDLE, dispatch_id='dispatch-one', accounts={})
