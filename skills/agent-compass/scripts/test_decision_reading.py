"""roll decides on a quota reading taken for the decision (decision_reading, roll.DecisionReads/reread/_decide).

Routing tests assert rules, never which route wins: the fakes below return whatever route they are told to."""
import argparse
from datetime import datetime, timezone
from types import SimpleNamespace
import time
import types

import decision_reading
import roll


TASK = {'task_id': 't'}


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
    def fake(source, timeout=None):
        calls.append(source)
        return {'source': source, 'read_at': 'now', 'seconds': 0.1, 'ok': ok, 'reason': reason}
    monkeypatch.setattr(decision_reading, 'read', fake)


def _stale_source(monkeypatch):
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda *_, **__: False)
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

    def plan_task(task, args, unavailable, bound_task=None):
        plans.append(task)
        return _decision('d2', 'claude', 'claude-route'), 0

    decision = roll.reread(_decision('d1', 'claude', 'claude-route'), _args(), _judge(plan_task=plan_task), roll.DecisionReads(), TASK)
    assert calls == ['claude']
    assert plans == [{'task_id': 't1', 'decision': 'd1'}]
    assert decision['decision_id'] == 'd2'


def test_a_reread_keeps_the_routes_the_caller_excluded(monkeypatch):
    # Rule (roll.reread `excluded`): a relaunch's re-plan on a new reading keeps its chain's exclusions.
    _stale_source(monkeypatch)
    _stored(monkeypatch)
    _fake_reading(monkeypatch, [])
    seen = []

    def plan_task(task, args, unavailable, bound_task=None):
        seen.append(list(unavailable))
        return _decision('d2', 'codex', 'codex-route'), 0

    roll.reread(_decision('d1', 'claude', 'claude-route'), _args(), _judge(plan_task=plan_task), roll.DecisionReads(),
                TASK, {'dot', 'claude-a'})
    assert seen and seen[0] == ['claude-a', 'dot']


def test_refusing_reading_gives_another_decision_in_the_same_command(monkeypatch):
    # Rule: when the reading changes the route, the new route is the answer of this same roll, and the first is passed over.
    _stale_source(monkeypatch)
    _stored(monkeypatch)
    calls = []
    _fake_reading(monkeypatch, calls)
    reads = roll.DecisionReads()
    decision = roll.reread(_decision('d1', 'claude', 'claude-route'), _args(),
                            _judge(plan_task=lambda *_, **__: (_decision('d2', 'codex', 'codex-route'), 0)), reads, TASK)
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
    assert roll.reread(held, _args(), _judge(plan_task=plan_task), reads, TASK) is held
    assert len(reads.warnings) == 1 and 'failed' in reads.warnings[0]


def test_a_source_is_read_at_most_once_per_roll(monkeypatch):
    # Rule (bound): a source already read in this roll is not read again, even when the new decision stays on it.
    _stale_source(monkeypatch)
    _stored(monkeypatch)
    calls = []
    _fake_reading(monkeypatch, calls)
    decision = roll.reread(_decision('d1', 'claude', 'claude-route'), _args(),
                            _judge(plan_task=lambda *_, **__: (_decision('d2', 'claude', 'claude-route'), 0)), roll.DecisionReads(), TASK)
    assert calls == ['claude'] and decision['decision_id'] == 'd2'


def test_a_recent_held_reading_is_decided_on_without_a_read(monkeypatch):
    # Rule: a reading taken at most FRESH_SECONDS ago counts for the decision and is not read again.
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda *_, **__: True)
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'claude': {}}})
    calls = []
    _fake_reading(monkeypatch, calls)
    held = _decision('d1', 'claude', 'claude-route')
    assert roll.reread(held, _args(), _judge(), roll.DecisionReads(), TASK) is held
    assert calls == []


def test_unmetered_and_dry_run_routes_get_no_reading(monkeypatch):
    # Rule: an unmetered account and a dry run read nothing.
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda *_, **__: False)
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'dot': {'unmetered': True}}})
    reads = roll.DecisionReads()
    assert reads.due('dot', _args()) is None
    assert reads.due('claude', _args(dry_run=True)) is None


def test_a_named_route_is_read_before_its_one_decision(monkeypatch):
    # Rule: a route the user names is read before the one decision on it, and is not re-decided (no other route).
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda *_, **__: False)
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


def test_a_named_usage_cache_is_decided_on_as_it_stands(monkeypatch, tmp_path):
    # Rule: a --usage-cache file is not the collector's, so nothing refreshes it: a decision reads its rows as they are.
    named = tmp_path / 'named-usage.json'
    named.write_text('{}', encoding='utf-8')
    assert decision_reading.refreshable(str(named)) is False
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'claude': {}}})
    calls = []
    _fake_reading(monkeypatch, calls)
    assert roll.DecisionReads(str(named)).due('claude', _args()) is None
    assert calls == []


def test_a_roll_waits_at_most_its_reading_time_in_all(monkeypatch):
    # Rule (bound): however many sources a roll's decisions reach, its reads wait at most ROLL_READ_SECONDS in total.
    monkeypatch.setattr(decision_reading, 'ROLL_READ_SECONDS', 20)
    monkeypatch.setattr(roll.account_fleet, 'load_accounts', lambda **_: {'accounts': {'a': {}, 'b': {}, 'c': {}, 'd': {}}})
    monkeypatch.setattr(decision_reading, 'held_is_recent', lambda *_, **__: False)
    timeouts = []

    def slow(source, timeout=None):      # each answer takes 8 s, or the wait left when that is less
        timeouts.append(timeout)
        return {'source': source, 'read_at': 'now', 'seconds': min(8.0, timeout), 'ok': True, 'reason': None}

    monkeypatch.setattr(decision_reading, 'read', slow)
    reads = roll.DecisionReads()
    for account in 'abcd':
        source = reads.due(account, _args())
        if source:
            reads.read(source)
    assert timeouts == [20, 12, 4]          # the wait left, each time
    assert reads.waited == 20
    assert any('was not taken' in w for w in reads.warnings)


def test_a_read_counts_only_when_its_row_carries_this_reads_fetched_time(monkeypatch):
    # Rule: the answer's row decides: a row older than the read (a gateway's stale readAt) is a failed reading.
    item = SimpleNamespace(provider_id='codex', available=True, error=None, waiting=False, error_code=None, error_status=None)
    monkeypatch.setattr(decision_reading.usage_core, 'collect_local_usage', lambda providers, force: [item])
    monkeypatch.setattr(decision_reading, 'row_fetched',
                        lambda source, explicit=None: datetime(2020, 1, 1, tzinfo=timezone.utc))
    record = decision_reading.read('codex')
    assert record['ok'] is False and 'older than this read' in record['reason']
    monkeypatch.setattr(decision_reading, 'row_fetched', lambda source, explicit=None: datetime.now(timezone.utc))
    assert decision_reading.read('codex')['ok'] is True


def test_a_launch_checks_the_usage_its_decision_was_made_on(monkeypatch):
    # Rule: the launch checks the decision's own usage snapshot: a collection that finishes after the decision cannot
    # change the launch's answer, and the cache is not read a second time for it.
    def no_read(*_, **__):
        raise AssertionError('the launch re-reads the cache')
    monkeypatch.setattr(roll.usage_reading, 'usage_snapshot', no_read)
    snapshot = {'accounts': {'claude': {'status': 'fresh'}}}
    assert roll.decision_usage({'usage': snapshot}, _args()) is snapshot


def test_a_relaunch_is_decided_on_a_reading_taken_for_it(monkeypatch):
    # Rule: a relaunch (dispatch_fallback's replan) is decided by roll.reread, as a roll's launch is, on the chain's reads.
    import types
    import dispatch_fallback
    chain = dispatch_fallback.Chain.__new__(dispatch_fallback.Chain)
    chain.task, chain.attempts, chain.root, chain.reads = {'task_id': 't'}, [], {'dispatch_id': 'root'}, None
    chain.judge = types.SimpleNamespace(plan_task=lambda task, args, unavailable=None, bound_task=None: (
        {'decision_id': 'd1', 'choice': 'claude-route', 'selected_bundle': {'account': 'claude', 'bundle_id': 'claude-route'}}, 0))
    seen = []

    def fake_reread(decision, args, judge, reads, bound_task, excluded=()):
        seen.append(decision['decision_id'])
        assert reads is chain.reads and reads is not None
        assert bound_task is chain.task       # the task the relaunch prepares, not the classified one
        return dict(decision, decision_id='d2')
    monkeypatch.setattr(roll, 'reread', fake_reread)
    monkeypatch.setattr(roll, 'can_launch_via_paseo', lambda provider: True)
    assert chain.replan()['decision_id'] == 'd2'
    assert seen == ['d1']


def test_failed_reading_surfaces_provider_error_code(monkeypatch):
    # Rule: decision_reading reports the provider's machine-readable error_code rather than opaque 'provider error'.
    item = SimpleNamespace(provider_id='antigravity', available=False, error='更新失败',
                           waiting=False, error_code='cli_timeout', error_status=None)
    monkeypatch.setattr(decision_reading.usage_core, 'collect_local_usage', lambda providers, force: [item])
    record = decision_reading.read('antigravity')
    assert record['ok'] is False and record['reason'] == 'cli_timeout'
