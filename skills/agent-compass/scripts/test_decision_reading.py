"""roll decides on a quota reading taken for the decision (decision_reading, roll.DecisionReads/_reread/_decide).

Routing tests assert rules, never which route wins: the fakes below return whatever route they are told to."""
import argparse
import time
import types

import decision_reading
import roll


def _judge(plan_task=None, plan_stage=None, classify=None):
    def unused(*_, **__):
        raise AssertionError('not expected in this test')
    return types.SimpleNamespace(plan_task=plan_task or unused, plan_stage=plan_stage or unused,
                                 classify_pinned=classify or unused, record_constraint=unused, record_resume=unused)


def _decision(decision_id, account, bundle_id):
    return {'decision_id': decision_id, 'choice': bundle_id, 'selected_bundle': {'account': account, 'bundle_id': bundle_id},
            'decision': {'action': 'launch'}}


def _args(**more):
    return argparse.Namespace(**{'dry_run': False, 'usage_cache': None, 'score_timeout': None, 'keep_whole': None, **more})


def _fake_reading(monkeypatch, calls, *, ok=True, reason=None):
    def fake(source):
        calls.append(source)
        return {'source': source, 'read_at': 'now', 'seconds': 0.1, 'ok': ok, 'reason': reason}
    monkeypatch.setattr(decision_reading, 'read', fake)


def _stale_source(monkeypatch):
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda source: False)
    monkeypatch.setattr(decision_reading, 'quota_source', lambda account: account)
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'claude': {}, 'codex': {}}})


def _stored(monkeypatch):
    monkeypatch.setattr(roll.registry, 'decision_record',
                        lambda decision_id, path=None: {'allocation_task': {'task_id': 't1', 'decision': decision_id}})


def test_chosen_route_is_read_and_decided_again_on_the_reading(monkeypatch):
    # Rule: an automatic route whose quota reading is not recent is read once, and the same plan runs again on it.
    _stale_source(monkeypatch)
    _stored(monkeypatch)
    calls, plans = [], []
    _fake_reading(monkeypatch, calls)

    def plan_task(task, args, unavailable):
        plans.append(task)
        return _decision('d2', 'claude', 'claude-route'), 0

    decision = roll._reread(_decision('d1', 'claude', 'claude-route'), _args(), _judge(plan_task=plan_task), roll.DecisionReads())
    assert calls == ['claude']
    assert plans == [{'task_id': 't1', 'decision': 'd1'}]
    assert decision['decision_id'] == 'd2'


def test_refusing_reading_gives_another_decision_in_the_same_command(monkeypatch):
    # Rule: when the reading changes the route, the new route is the answer of this same roll, and the first is passed over.
    _stale_source(monkeypatch)
    _stored(monkeypatch)
    calls = []
    _fake_reading(monkeypatch, calls)
    reads = roll.DecisionReads()
    decision = roll._reread(_decision('d1', 'claude', 'claude-route'), _args(),
                            _judge(plan_task=lambda *_: (_decision('d2', 'codex', 'codex-route'), 0)), reads)
    assert decision['selected_bundle']['bundle_id'] == 'codex-route'
    assert reads.public('codex-route')['passed_over'] == 'claude-route'


def test_failed_reading_launches_on_the_held_decision_with_one_warning(monkeypatch):
    # Rule: a reading that fails refuses nothing: the decision stays, and the caller is warned.
    _stale_source(monkeypatch)
    _stored(monkeypatch)
    calls = []
    _fake_reading(monkeypatch, calls, ok=False, reason='no answer within 20 s')
    reads = roll.DecisionReads()

    def plan_task(*_):
        raise AssertionError('a failed reading must not re-plan')

    held = _decision('d1', 'claude', 'claude-route')
    assert roll._reread(held, _args(), _judge(plan_task=plan_task), reads) is held
    assert len(reads.warnings) == 1 and 'failed' in reads.warnings[0]


def test_a_source_is_read_at_most_once_per_roll(monkeypatch):
    # Rule (bound): a source already read in this roll is not read again, even when the new decision stays on it.
    _stale_source(monkeypatch)
    _stored(monkeypatch)
    calls = []
    _fake_reading(monkeypatch, calls)
    decision = roll._reread(_decision('d1', 'claude', 'claude-route'), _args(),
                            _judge(plan_task=lambda *_: (_decision('d2', 'claude', 'claude-route'), 0)), roll.DecisionReads())
    assert calls == ['claude'] and decision['decision_id'] == 'd2'


def test_a_recent_held_reading_is_decided_on_without_a_read(monkeypatch):
    # Rule: a reading taken at most FRESH_SECONDS ago counts for the decision and is not read again.
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda source: True)
    monkeypatch.setattr(decision_reading, 'quota_source', lambda account: account)
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'claude': {}}})
    calls = []
    _fake_reading(monkeypatch, calls)
    held = _decision('d1', 'claude', 'claude-route')
    assert roll._reread(held, _args(), _judge(), roll.DecisionReads()) is held
    assert calls == []


def test_unmetered_and_dry_run_routes_get_no_reading(monkeypatch):
    # Rule: an unmetered account and a dry run read nothing.
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda source: False)
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'dot': {'unmetered': True}}})
    reads = roll.DecisionReads()
    assert reads.due('dot', _args()) is None
    assert reads.due('claude', _args(dry_run=True)) is None


def test_a_named_route_is_read_before_its_one_decision(monkeypatch):
    # Rule: a route the user names is read before the one decision on it, and is not re-decided (no other route).
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda source: False)
    monkeypatch.setattr(decision_reading, 'quota_source', lambda account: account)
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'codex': {}}})
    order = []
    _fake_reading(monkeypatch, order)
    monkeypatch.setattr(roll, 'named_route_given', lambda args: ['account'])
    monkeypatch.setattr(roll, 'named_route_refusal', lambda args, require=False: None)

    def classify(task, args):
        order.append('classify')
        return {'result': _decision('d1', 'codex', 'codex-route')}

    decision, refused = roll._decide(_args(account='codex', constraint=None), _judge(classify=classify), {'task_id': 't'},
                                     None, None, roll.DecisionReads())
    assert order == ['codex', 'classify']
    assert refused is None and decision['decision_id'] == 'd1'


def test_a_reading_that_gets_no_answer_in_time_fails(monkeypatch):
    # Rule (bound): one reading waits at most READ_TIMEOUT_SECONDS; a collection still running then is a failed reading.
    def slow(providers, force):
        time.sleep(2)
        return []
    monkeypatch.setattr(decision_reading.usage_core, 'collect_local_usage', slow)
    monkeypatch.setattr(decision_reading, 'READ_TIMEOUT_SECONDS', 0.2)
    record = decision_reading.read('claude')
    assert record['ok'] is False and 'no answer' in record['reason']
