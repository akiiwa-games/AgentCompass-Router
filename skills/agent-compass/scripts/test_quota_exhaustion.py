from datetime import datetime, timedelta, timezone
import quota_exhaustion as q

# A latch observed an hour ago: inside the latches' re-probe period (quota_exhaustion.due_at).
RECENT = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
BEFORE = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()


def test_a_quota_the_caller_classified_latches_and_its_text_is_not_kept(tmp_path):
    # The classifier decided it is a used-up quota (provider_retry.record); no word of the text is read here for that.
    path = tmp_path / 'quota.json'
    assert q.record('account', 'secret-canary: whatever the words', at=RECENT, path=path)
    assert q.stopping('account', path=path) == {q.ALL}    # no window known: the whole account
    assert 'canary' not in path.read_text()
    assert q.stopping('another', path=path) == set()


def test_old_or_failed_quota_cannot_release_but_fresh_positive_can(tmp_path):
    path = tmp_path / 'quota.json'
    q.record('account', 'quota_exceeded', at=RECENT, path=path)
    usage = {'available': True, 'fetched_at': BEFORE, 'windows': [{'id': 'usage', 'used_pct': 30}]}
    assert q.stopping('account', usage, path=path) == {q.ALL}    # a reading older than the latch releases nothing
    usage['fetched_at'] = datetime.now(timezone.utc).isoformat()
    usage['stale'] = True
    assert q.stopping('account', usage, path=path) == {q.ALL}
    usage['stale'] = False
    usage['windows'][0]['used_pct'] = 100
    assert q.stopping('account', usage, path=path, windows=['usage']) == {'usage'}    # narrowed to the window it shows used up
    usage['windows'][0]['used_pct'] = 10
    assert q.stopping('account', usage, path=path, windows=['usage']) == set()
    assert q.stopping('account', path=path, windows=['usage']) == set()


def test_manual_clear_does_not_replay_an_old_failure(tmp_path):
    path = tmp_path / 'quota.json'
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    q.record('account', 'quota exhausted', at=old, path=path)
    q.clear('account', path=path)
    assert not q.record('account', 'quota exhausted', at=old, path=path)
    assert q.stopping('account', path=path) == set()


def test_only_the_exhausted_window_latches_and_a_fresh_reading_releases_it(tmp_path):
    path = tmp_path / 'quota.json'
    assert q.record('agy', 'Individual quota reached', windows=['3p-5h', '3p-weekly'],
                    at=RECENT, path=path)
    gemini, claude = ['gemini-5h', 'gemini-weekly'], ['3p-5h', '3p-weekly']
    assert q.stopping('agy', path=path) == set() and q.stopping('agy', path=path, windows=gemini) == set()
    assert q.stopping('agy', path=path, windows=claude) == set(claude)    # only the recorded windows a launch draws
    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    reading = {'available': True, 'fetched_at': datetime.now(timezone.utc).isoformat(), 'windows': [
        {'id': 'gemini-weekly', 'used_pct': 95}, {'id': '3p-weekly', 'used_pct': 100, 'resets_at': future},
        {'id': '3p-5h', 'used_pct': 33}]}
    # The fresh reading narrows the latch to the window it shows exhausted.
    assert q.exhausted_windows('agy', reading, path=path) == {'3p-weekly'}
    assert q.stopping('agy', reading, path=path, windows=['3p-weekly']) == {'3p-weekly'}
    assert q.stopping('agy', reading, path=path, windows=['3p-5h']) == set()
    reading['windows'][1]['used_pct'] = 10
    reading['fetched_at'] = datetime.now(timezone.utc).isoformat()
    assert q.exhausted_windows('agy', reading, path=path) == set()
    assert q.stopping('agy', path=path, windows=claude) == set()


def test_a_pool_reading_in_which_no_member_can_take_a_turn_releases_no_latch(tmp_path):
    # Each pooled window is under 100% used, but each member is stopped by one of its own windows
    # (quota_pools.pool_stopped): nothing of that room can be used, so the latch stays.
    path = tmp_path / 'quota.json'
    q.record('pool', 'weekly limit', windows=['five_hour', 'seven_day'], at=RECENT, path=path)
    soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    def pooled(wid, *used):
        return {'id': wid, 'used_pct': sum(used) / len(used), 'resets_at': soon, 'accounts': len(used),
                'members': [{'label': f'member-{n}', 'used_pct': u, 'resets_at': soon} for n, u in enumerate(used, 1)]}
    reading = {'available': True, 'fetched_at': datetime.now(timezone.utc).isoformat(),
               'windows': [pooled('seven_day', 25, 100), pooled('five_hour', 100, 29)]}
    assert q.exhausted_windows('pool', reading, path=path) == {'five_hour', 'seven_day'}
    reading['windows'] = [pooled('seven_day', 25, 100), pooled('five_hour', 60, 29)]      # member 1 can take a turn
    assert q.exhausted_windows('pool', reading, path=path) == set()


def test_magpie_pool_usage_does_not_clear_a_confirmed_latch_before_reset(tmp_path):
    path = tmp_path / 'quota.json'
    at = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    reset = at + timedelta(hours=2)
    q.record('pool', '', windows=['five_hour'], at=at.isoformat(), path=path, resets_at=reset)
    read_at = at + timedelta(minutes=1)
    reading = {'available': True, 'fetched_at': read_at.isoformat(),
               'usage_details': {'kind': 'magpie_pool'},
               'windows': [{'id': 'five_hour', 'used_pct': 51, 'accounts': 2,
                            'members': [{'label': 'A', 'used_pct': 2}, {'label': 'B', 'used_pct': 100}]}]}
    # A's quota is not evidence the gateway can route a turn to A.
    assert q.exhausted_windows('pool', reading, path=path, now=read_at) == {'five_hour'}
    assert q.exhausted_windows('pool', reading, path=path, now=reset) == set()


def test_account_wide_latch_narrows_to_exhausted_windows_and_reset_releases(tmp_path):
    path = tmp_path / 'quota.json'
    q.record('agy', 'quota exhausted', at=RECENT, path=path)
    assert q.stopping('agy', path=path, windows=['gemini-5h']) == {q.ALL}
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    reading = {'available': True, 'fetched_at': datetime.now(timezone.utc).isoformat(), 'windows': [
        {'id': 'gemini-5h', 'used_pct': 1}, {'id': '3p-weekly', 'used_pct': 100}, {'id': '3p-5h', 'used_pct': 100,
                                                                                 'resets_at': past}]}
    assert q.exhausted_windows('agy', reading, path=path) == {'3p-weekly'}
    # The reading's own reset time having passed releases that window; a reset date alone, with no reading, never does.
    assert q.stopping('agy', path=path, windows=['gemini-5h', '3p-5h']) == set()


def test_zero_remaining_blocks_even_without_a_configured_floor_or_reset():
    import quota_pools
    now = datetime.now(timezone.utc)
    row = {'status': 'fresh', 'fetched_at': now.isoformat()}
    assert quota_pools.below_launch_floor({}, {'remaining_pct_before_reset': 0}, row, now)
    assert not quota_pools.below_launch_floor({}, {'remaining_pct_before_reset': 20}, row, now)
    assert not quota_pools.below_launch_floor({}, {}, row, now)


def test_routing_excludes_only_bundles_drawing_a_latched_window():
    import allocator
    import account_fleet
    accounts = account_fleet.load_accounts(account_fleet.REFERENCES / 'accounts.json')
    accounts['accounts']['antigravity']['verified'] = True
    accounts['_discovery'] = {'accounts': {'antigravity': {
        'family': 'antigravity', 'status': 'ready', 'exhausted_windows': ['3p-weekly']}}}
    decision = allocator.plan({'objective': 'Reply with exactly OK', 'hours': 0.1}, {}, accounts=accounts,
                              overrides=[], host_policy_config=None)
    rows = {row['id']: row for row in decision['ranking']}
    latched = '3p-weekly: quota confirmed exhausted'
    assert latched in rows['agy_opus55_high']['excluded']
    assert not any('replan' in e for row in rows.values() for e in row['excluded'])
    assert latched not in rows['argon_high']['excluded']
    assert latched not in rows['flash_high']['excluded']


def test_a_latch_with_no_reading_ends_by_itself_at_the_latches_period(tmp_path):
    # No latch waits for a person (owner, 2026-11-24): with no reading and no clear, it is due after the latches'
    # re-probe period (account_state.LATCH_RETRY_HOURS), counted from the observation.
    import account_state
    path = tmp_path / 'quota.json'
    at = datetime(2026, 11, 24, 8, 0, tzinfo=timezone.utc)
    assert q.record('acme', 'quota exhausted', windows=['allowance'], at=at.isoformat(), path=path)
    due = at + timedelta(hours=account_state.LATCH_RETRY_HOURS)
    before, after = due - timedelta(seconds=1), due + timedelta(seconds=1)
    assert q.stopping('acme', path=path, windows=['allowance'], now=before, read_only=True) == {'allowance'}
    assert q.stopping('acme', path=path, windows=['allowance'], now=after, read_only=True) == set()
    assert q.stopping('acme', path=path, windows=['allowance'], now=before) == {'allowance'}   # read_only or not
    assert q.stopping('acme', path=path, windows=['allowance'], now=after) == set()


def test_a_store_that_is_not_this_modules_document_reads_as_empty(tmp_path):
    """Rule (quota_exhaustion._read): the store is derived state, so a file cut short or of another shape reads as no
    latch (the next turn that meets the limit observes it again) and stops no plan."""
    path = tmp_path / 'quota.json'
    for text in ('{', '[]', 'null', '{"accounts": []}'):
        path.write_text(text, encoding='utf-8')
        assert q.stopping('account', path=path) == set(), text
    assert q.record('account', 'Individual quota reached', at=RECENT, path=path)
    assert q.stopping('account', path=path) == {q.ALL}


def test_a_stored_decision_draws_the_windows_its_plan_row_draws(tmp_path, monkeypatch):
    """Rule (dispatch_registry.issue): the bundle a decision stores is the catalog row as a plan reads it. A free pool's
    allowance is declared by the overlay after its auto bundles were derived, and the stored bundle is what the latch,
    the in-flight reservation and the launch facts read: a latched allowance stops the stored bundle's launch."""
    import account_fleet
    import axis_scores
    import dispatch_registry
    import host_policy
    import provider_inventory
    import quota_pools
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    reset_at = (now + timedelta(hours=6)).isoformat()
    store = tmp_path / 'quota-exhaustion.json'
    monkeypatch.setattr(q, 'store_path', lambda: store)
    q.record('opencode', "You've used today's free messages. They reset at 18:00 UTC.", windows=['allowance'],
             at=now.isoformat(), source='test', path=store, resets_at=reset_at)
    discovery = {'schema_version': 2, 'launchers': {'opencode': {'status': 'ready', 'family': 'opencode'}},
                 'accounts': {'opencode': {'provider': 'opencode', 'family': 'opencode', 'status': 'ready', 'plan': 'free',
                                           'models': ['opencode/mimo-v2.6-flash-free'], 'exhausted_windows': ['allowance'],
                                           'exhausted_resets_at': reset_at, 'exhausted_reset_stated': True}}}
    monkeypatch.setattr(provider_inventory, 'current', lambda *a, **kw: discovery)
    monkeypatch.setattr(host_policy, 'load_policy', lambda *a, **kw: {'allowed_accounts': ['opencode']})
    overlaid = axis_scores.five_axis_overlay(account_fleet.load_accounts(read_only=True), read_local_state=False, now=now)
    bid, row = next((k, b) for k, b in overlaid['accounts']['opencode']['bundles'].items() if k.startswith('auto:'))
    assert row['draws'], row
    task = {'parent_agent_id': 'parent', 'task_id': 'task', 'objective': 'x', 'hours': 0.5}
    issued = dispatch_registry.issue(
        {'stage': 'plan', 'choice': bid, 'decision': {'action': 'start'},
         'selected_bundle': {**row, 'id': bid, 'bundle_id': bid, 'expected_usd': 0.25}},
        task, now=now, path=tmp_path / 'dispatch.sqlite3')
    stored = dispatch_registry.decision_record(issued['decision_id'], path=tmp_path / 'dispatch.sqlite3')['bundle']
    assert stored['draws'] == row['draws']
    assert quota_pools.launch_blockers(stored, overlaid, {'accounts': {}}, now)

