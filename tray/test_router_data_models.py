"""Model settings preferences use temporary files, never the user's host policy."""
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/agent-compass/scripts'))
import allocator
import account_fleet
import host_policy
import provider_inventory
import accounts_override
import router_data


def document():
    return {'scoring': {'safety_margin_pct': 5}, 'families': {'rows': []}, 'provider_names': {'defaults': {}, 'rows': {}},
            'accounts': {'codex': {'verified': False, 'bundles': {
                'sol_medium': {'model': 'gpt-6.1-sol', 'effort': 'medium'},
                'sol_high': {'model': 'gpt-6.1-sol', 'effort': 'high'},
                'pi_sol_high': {'model': 'gpt-6.1-sol', 'provider': 'pi', 'effort': 'high'},
                'experimental': {'model': 'other', 'disabled': True}}}}}


def test_omitted_disabled_never_removes_new_default():
    base = document()
    accounts_override.apply(base, {'schema_version': 2, 'accounts': {'codex': {'bundles': {'experimental': {'model': 'other'}}}}})
    assert base['accounts']['codex']['bundles']['experimental']['disabled'] is True
    accounts_override.apply(base, {'schema_version': 2, 'accounts': {'codex': {'bundles': {'experimental': {'disabled': False}}}}})
    assert base['accounts']['codex']['bundles']['experimental']['disabled'] is False


def settings(tmp_path, monkeypatch):
    reference = tmp_path / 'references'
    reference.mkdir()
    (reference / 'accounts.json').write_text(json.dumps(document()))
    state = tmp_path / 'state'
    state.mkdir()
    monkeypatch.setattr(account_fleet, 'REFERENCES', reference)
    monkeypatch.setenv('AGENTCOMPASS_ACCOUNTS_OVERRIDE', str(state / 'accounts-override.json'))
    monkeypatch.setenv('ROUTER_CAPACITY', str(state / 'capacity.json'))
    monkeypatch.setattr(provider_inventory, 'apply', lambda data, **_: None)
    monkeypatch.setattr(host_policy, 'sync_discovered', lambda data: {})
    monkeypatch.setattr(host_policy, 'load_policy', lambda: None)
    monkeypatch.setattr(host_policy, 'policy_path', lambda: (state / 'host-policy.json', False))
    monkeypatch.setattr(router_data, 'STATE_DIR', state)
    monkeypatch.setattr(router_data, 'modules', lambda: (allocator, mock.Mock()))
    return state / 'accounts-override.json'


def test_first_write_is_sparse_and_partial_model_toggle_is_harness_scoped(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    router_data._edit_preferences(lambda doc: accounts_override.set_bundle_choice(doc, 'codex', 'sol_high', True))
    assert json.loads(target.read_text()) == {'schema_version': accounts_override.SCHEMA_VERSION,
                                              'accounts': {'codex': {'bundles': {'sol_high': {'disabled': True}}}}}
    rows = router_data.harness_model_rows()
    codex = next(row for row in rows if row['harness'] == 'codex')
    assert codex['enabled'] is True  # verified=False must not uncheck user policy
    sol = next(model for model in codex['models'] if model['model'] == 'gpt-6.1-sol')
    assert sol['partial'] and not sol['enabled']
    assert router_data.toggle_harness_model('codex', 'codex', 'gpt-6.1-sol') is True
    assert router_data.toggle_harness_model('codex', 'codex', 'gpt-6.1-sol') is False
    live = account_fleet.load_accounts()['accounts']['codex']['bundles']
    assert live['sol_medium']['disabled'] and live['sol_high']['disabled']
    assert not live['pi_sol_high'].get('disabled')



def test_enabled_unverified_account_explains_exclusion(tmp_path, monkeypatch):
    settings(tmp_path, monkeypatch)
    row = next(row for row in router_data.harness_model_rows() if row['harness'] == 'codex')
    assert row['host_enabled'] and row['enabled']
    assert row['kind'] == 'warn'
    assert 'CLI' in row['badge'] and 'setup' in row['badge']


def test_unavailable_account_stays_visible_with_reason(tmp_path, monkeypatch):
    settings(tmp_path, monkeypatch)
    def discover(data, **_):
        data['_discovery'] = {'accounts': {'codex': {'family': 'codex', 'status': 'auth_failed', 'reason': 'expired login'}}}
    monkeypatch.setattr(provider_inventory, 'apply', discover)
    row = next(row for row in router_data.harness_model_rows() if row['account'] == 'codex')
    assert row['host_enabled'] and row['kind'] == 'warn'
    assert 'expired login' in row['badge']
    assert 'CLI' in row['badge']

def test_account_whose_bundles_all_show_under_another_account_gets_no_empty_row(tmp_path, monkeypatch):
    # A discovered Pi Google account's bundles prefer the `pi` account row (same family, provider `pi`):
    # the models show there, so the account itself must not also appear as an empty placeholder row.
    settings(tmp_path, monkeypatch)
    doc = {'scoring': {'safety_margin_pct': 5}, 'families': {'rows': []}, 'provider_names': {'defaults': {}, 'rows': {}},
           'accounts': {
               'pi': {'verified': True, 'bundles': {}},
               'pi-google-ai-ultra': {'verified': True, 'family': 'pi', 'bundles': {
                   'g_neon': {'model': 'gemini-4-neon', 'provider': 'pi', 'harness': 'pi'}}}}}
    (account_fleet.REFERENCES / 'accounts.json').write_text(json.dumps(doc))
    def discover(data, **_):
        data['_discovery'] = {'accounts': {
            'pi': {'family': 'pi', 'provider': 'pi', 'status': 'ready'},
            'pi-google-ai-ultra': {'family': 'pi', 'provider': 'pi', 'status': 'ready'}}}
    monkeypatch.setattr(provider_inventory, 'apply', discover)
    rows = router_data.harness_model_rows()
    assert not any(row['account'] == 'pi-google-ai-ultra' for row in rows)
    pi_row = next(row for row in rows if row['account'] == 'pi')
    assert any(model['model'] == 'gemini-4-neon' for model in pi_row['models'])


def test_pi_codex_models_stay_visible_when_the_codex_account_is_off(tmp_path, monkeypatch):
    # Pi signed in to ChatGPT shares the Codex quota: its bundles live in the codex spec and its own
    # spec is empty. Turning the native Codex account off must not hide them from the panel, because
    # they launch through Pi, whose own account is ready.
    settings(tmp_path, monkeypatch)
    def discover(data, **_):
        data['_discovery'] = {'accounts': {
            'codex': {'family': 'codex', 'provider': 'codex', 'status': 'disabled'},
            'pi': {'family': 'pi', 'provider': 'pi', 'status': 'ready', 'quota_account': 'codex'}}}
    monkeypatch.setattr(provider_inventory, 'apply', discover)
    rows = router_data.harness_model_rows()
    pi_row = next(row for row in rows if row['account'] == 'pi' and row['harness'] == 'pi')
    sol = next(model for model in pi_row['models'] if model['model'] == 'gpt-6.1-sol')
    assert sol['routed'] and sol['bundle_ids']


def test_an_override_of_an_old_shape_without_an_upgrade_step_is_refused(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    for bad in (
        {'schema_version': 1, 'accounts': {'codex': {'bundles': {'sol_high': {'disabled': True}}}}},
        {'schema_version': 2, 'accounts': {'codex': {'allowed_cwd': ['D:/work'], 'cwd_regex': 'game'}}},
    ):
        target.write_text(json.dumps(bad), encoding='utf-8')
        with pytest.raises(ValueError, match=r'accounts-override\.json'):
            account_fleet.load_accounts()


def test_a_string_disabled_in_an_earlier_releases_override_is_read_as_a_boolean(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    for old in (
        {'schema_version': 2, 'accounts': {'codex': {'bundles': {'sol_high': {'disabled': 'Legacy explanation'}}}}},
        {'schema_version': 2, 'harness_overrides': {'codex': {'pi': {'disabled': 'off'}}}},
    ):
        target.write_text(json.dumps(old), encoding='utf-8')
        before = target.read_bytes()
        account_fleet.load_accounts()
        assert target.read_bytes() == before


def test_harness_suspension_keeps_model_memory_and_other_harness(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    router_data.toggle_harness('pi', 'codex', False)
    live = account_fleet.load_accounts()['accounts']['codex']['bundles']
    assert live['pi_sol_high']['disabled']
    assert not live['sol_high'].get('disabled')
    row = next(row for row in router_data.harness_model_rows() if row['harness'] == 'pi')
    assert not row['enabled'] and row['models'][0]['enabled']
    router_data.toggle_harness('pi', 'codex', True)
    assert not account_fleet.load_accounts()['accounts']['codex']['bundles']['pi_sol_high'].get('disabled')
    assert 'bundles' not in json.loads(target.read_text()).get('accounts', {}).get('codex', {})


def discover_pi_on_second_login(data, **_):
    data['accounts']['pi'] = {'bundles': {}}
    data['accounts']['codex-2'] = {'bundles': {}}
    data['accounts']['pi-google-ai-ultra'] = {'bundles': {'google': {'provider': 'pi', 'model': 'gemini-4-neon'}}}
    data['_discovery'] = {'accounts': {
        'codex': {'family': 'codex', 'status': 'ready'},
        'codex-2': {'family': 'codex', 'status': 'ready'},
        'pi': {'family': 'pi', 'status': 'ready', 'quota_family': 'codex', 'quota_account': 'codex-2'},
        'pi-google-ai-ultra': {'family': 'pi', 'status': 'ready', 'quota_family': 'google-ai-ultra'}}}


def test_shared_pi_keeps_the_v0718_harness_choice_until_pi_has_its_own(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    # v0.7.18 grouped Pi bundles under their stored owner, even for a shared login.
    router_data.toggle_harness('pi', 'codex', False)
    before = target.read_bytes()
    assert json.loads(before)['harness_overrides'] == {'codex': {'pi': {'disabled': True}}}

    monkeypatch.setattr(provider_inventory, 'apply', discover_pi_on_second_login)

    def pi_enabled():
        row = next(r for r in router_data.harness_model_rows() if (r['account'], r['harness']) == ('pi', 'pi'))
        bundles = account_fleet.bundles(account_fleet.load_accounts(read_only=True))
        assert not bundles['sol_high'].get('disabled')
        return row['enabled'], not bundles['pi_sol_high'].get('disabled')

    assert pi_enabled() == (False, False)
    assert target.read_bytes() == before
    router_data.toggle_harness('pi', 'pi', True)
    assert pi_enabled() == (True, True)


def test_pi_matched_login_suspension_does_not_suspend_another_subscription(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    target.write_text(json.dumps({'schema_version': 2, 'harness_overrides': {'codex-2': {'pi': {'disabled': True}}}}))

    monkeypatch.setattr(provider_inventory, 'apply', discover_pi_on_second_login)
    bundles = account_fleet.bundles(account_fleet.load_accounts(read_only=True))
    assert bundles['pi_sol_high']['disabled']
    assert not bundles['google'].get('disabled')
    rows = {r['account']: r['enabled'] for r in router_data.harness_model_rows() if r['harness'] == 'pi'}
    assert rows == {'pi': False, 'pi-google-ai-ultra': True}


def test_enabling_one_harness_on_a_denied_account_keeps_its_siblings_off(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    monkeypatch.setattr(host_policy, 'account_allowed', lambda *args: False)
    with mock.patch.object(router_data, 'toggle_account_host') as account_toggle:
        router_data.toggle_harness('pi', 'codex', True)
    account_toggle.assert_called_once_with('codex')
    preferences = json.loads(target.read_text())['harness_overrides']['codex']
    assert preferences == {'codex': {'disabled': True}, 'pi': {'disabled': False}}


def test_backup_and_tuning_restore_preserves_choices(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    initial = {'schema_version': 2, 'accounts': {'codex': {'bundles': {'sol_medium': {'disabled': True}}}}}
    original = json.dumps(initial).encode()
    target.write_bytes(original)
    router_data.save_tuning({'safety_margin_pct': 7})
    assert any(path.read_bytes() == original for path in (target.parent / 'backups').iterdir())
    saved = json.loads(target.read_text())
    assert saved['schema_version'] == accounts_override.SCHEMA_VERSION and 'models' not in saved
    assert router_data.read_tuning()['safety_margin_pct'] == 7
    router_data.restore_tuning()
    assert router_data.read_tuning()['safety_margin_pct'] == 5
    assert json.loads(target.read_text())['accounts']['codex']['bundles']['sol_medium']['disabled']


def test_account_policy_toggle_does_not_set_unverified_account_ready(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    monkeypatch.setattr(router_data, 'host_policy_state', lambda: {
        'accounts': ['codex', 'dot'], 'allowed': {'codex', 'dot'}, 'path': tmp_path / 'policy.json', 'policy': None})
    with mock.patch.object(router_data, 'save_host_policy') as save:
        router_data.toggle_account_host('codex')
    assert save.call_args.args[0] == ['dot']
    assert not target.exists()


def test_only_discovered_ready_execution_profiles_with_bundles_are_shown(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    status = {'second': 'disabled'}
    def discover(data, **_):
        data['accounts']['codex-work'] = {'verified': False, 'bundles': {}}
        data['accounts']['codex']['bundles']['second_high'] = {'model': 'gpt-6.1-sol', 'provider': 'codex-work'}
        data['_discovery'] = {'accounts': {'codex': {'family': 'codex', 'status': 'ready'},
                                          'codex-work': {'family': 'codex', 'quota_account': 'codex', 'status': status['second']}}}
    monkeypatch.setattr(provider_inventory, 'apply', discover)
    monkeypatch.setattr(host_policy, 'load_policy', lambda: {
        'allowed_accounts': ['codex', 'codex-work', 'codex-team'], 'known_accounts': ['codex', 'codex-work', 'codex-team']})
    rows = {(row['account'], row['harness']): row for row in router_data.harness_model_rows()}
    assert ('codex-work', 'codex') not in rows and ('codex-work', 'pi') not in rows
    assert ('codex-team', 'codex') not in rows
    status['second'] = 'ready'
    rows = {(row['account'], row['harness']): row for row in router_data.harness_model_rows()}
    assert rows['codex-work', 'codex']['models'][0]['bundle_refs'] == [('codex', 'second_high')]
    assert 'second_high' not in rows['codex', 'codex']['models'][0]['bundle_ids']
    router_data.toggle_harness_model('codex-work', 'codex', 'gpt-6.1-sol', False)
    preferences = json.loads(target.read_text())
    assert preferences['accounts']['codex']['bundles']['second_high']['disabled']
    with mock.patch.object(router_data, 'toggle_account_host'):
        router_data.toggle_harness('codex', 'codex-work', False)
    live = account_fleet.load_accounts()['accounts']['codex']['bundles']
    assert live['second_high']['_harness_disabled']
    assert not live['sol_high'].get('disabled')


def test_discovered_model_checkbox_matches_routing_and_writes_only_the_boolean(tmp_path, monkeypatch):
    target = settings(tmp_path, monkeypatch)
    reference = account_fleet.REFERENCES / 'accounts.json'
    doc = json.loads(reference.read_text())
    doc['superseded'] = {'gpt-5.6-sol': {'by': 'gpt-6.1-sol', 'basis': 'test'}}
    reference.write_text(json.dumps(doc))
    inventory = {'accounts': {'codex': {'family': 'codex', 'status': 'ready',
                                        'models': ['gpt-6.1-sol', 'gpt-5.6-sol', 'gpt-9-new']}}}
    monkeypatch.setattr(provider_inventory, 'apply',
                        lambda data, **_: provider_inventory._apply_auto_bundles(data, inventory, False))

    def states():
        rows = router_data.harness_model_rows()
        tray = {m['model']: m['enabled'] for row in rows if (row['account'], row['harness']) == ('codex', 'codex')
                for m in row['models'] if m.get('routed', True)}
        live = account_fleet.bundles(account_fleet.load_accounts())
        routing = {b['model']: not b.get('disabled') for b in live.values() if b.get('auto') and b['harness'] == 'codex'}
        return tray, routing

    tray, routing = states()
    assert routing == {'gpt-5.6-sol': False, 'gpt-9-new': True}  # superseded unchecked, unknown new model checked
    assert {m: tray[m] for m in routing} == routing
    router_data.toggle_harness_model('codex', 'codex', 'gpt-5.6-sol', True)
    router_data.toggle_harness_model('codex', 'codex', 'gpt-9-new', False)
    tray, routing = states()
    assert routing == {'gpt-5.6-sol': True, 'gpt-9-new': False}
    assert {m: tray[m] for m in routing} == routing
    saved = json.loads(target.read_text())['accounts']['codex']['bundles']
    assert saved == {'auto:codex:codex:gpt-5.6-sol@high': {'disabled': False},
                     'auto:codex:codex:gpt-9-new@high': {'disabled': True}}


def test_family_shaped_discovered_model_keeps_its_own_checkbox(tmp_path, monkeypatch):
    """A family guess is its own checkbox. Unchecking it does not uncheck the series target.

    account_fleet.row_key keeps a family or unknown name; canonical folds it only for scoring.
    router-internals: a level the user unchecked belongs to that row's own model.
    """
    target = settings(tmp_path, monkeypatch)
    reference = account_fleet.REFERENCES / 'accounts.json'
    doc = json.loads(reference.read_text(encoding='utf-8'))
    doc['models'] = {'gpt-6-astra': {'api_family': 'codex'}}
    reference.write_text(json.dumps(doc), encoding='utf-8')
    inventory = {'accounts': {'codex': {'family': 'codex', 'status': 'ready', 'models': ['gpt-6-nova']}}}
    monkeypatch.setattr(provider_inventory, 'apply',
                        lambda data, **_: provider_inventory._apply_auto_bundles(data, inventory, False))

    def groups():
        rows = router_data.harness_model_rows()
        return {m['model']: m for row in rows if (row['account'], row['harness']) == ('codex', 'codex')
                for m in row['models'] if m.get('routed', True)}

    before = groups()
    assert 'gpt-6-nova' in before and before['gpt-6-nova']['enabled'] is True
    assert 'gpt-6-astra' not in before
    assert router_data.toggle_harness_model('codex', 'codex', 'gpt-6-nova', False) is False
    saved = json.loads(target.read_text(encoding='utf-8'))['accounts']['codex']['bundles']
    assert saved == {'auto:codex:codex:gpt-6-nova@high': {'disabled': True}}
    live = account_fleet.bundles(account_fleet.load_accounts())
    assert not live['sol_high'].get('disabled')
    assert groups()['gpt-6.1-sol']['enabled'] is True


def test_the_tray_moves_to_a_newer_reference_set_only_when_it_rebuilds_its_accounts_view(monkeypatch):
    """Rule (router-internals §5, one set per process): the tray retakes the reference set as a whole at one defined
    point, the rebuild of its accounts view, and at every such rebuild; a cached view keeps the set it was built on."""
    import public_data
    calls = []
    prints = iter([('a',), ('a',), ('a',), ('b',), ('b',)])
    monkeypatch.setattr(router_data, '_ACCOUNTS_CACHE', None)
    monkeypatch.setattr(router_data, '_accounts_fingerprint', lambda: next(prints))
    monkeypatch.setattr(public_data, 'retake', lambda *a, **k: calls.append('retake'))
    monkeypatch.setattr(account_fleet, 'load_accounts', lambda *a, **k: calls.append('load') or {'accounts': {}})
    router_data._cached_accounts()      # build: fingerprint before and after
    router_data._cached_accounts()      # same fingerprint within the cache time: no retake
    router_data._cached_accounts()      # the state changed: rebuild
    assert calls == ['retake', 'load', 'retake', 'load']


def test_accounts_never_publish_a_load_across_a_file_change_or_invalidation(monkeypatch):
    import public_data
    fingerprint = ['a']
    monkeypatch.setattr(router_data, '_ACCOUNTS_CACHE', None)
    monkeypatch.setattr(router_data, '_accounts_fingerprint', lambda: tuple(fingerprint))
    monkeypatch.setattr(public_data, 'retake', lambda: None)

    def load(*, read_only):
        if fingerprint[0] == 'a':
            fingerprint[0] = 'b'
            return {'version': 'before file change'}
        if not invalidated:
            router_data._invalidate_accounts_cache()  # no stamp change
            invalidated.append(True)
            return {'version': 'before invalidation'}
        return {'version': 'current'}

    invalidated = []
    monkeypatch.setattr(account_fleet, 'load_accounts', load)
    router_data._cached_accounts()
    router_data._cached_accounts()
    assert router_data._cached_accounts()['version'] == 'current'


def test_overlay_cannot_repopulate_a_cleared_score_cache(monkeypatch):
    import axis_scores
    base = {'accounts': {}}
    monkeypatch.setattr(router_data, '_cached_accounts', lambda: base)
    monkeypatch.setattr(router_data, '_accounts_fingerprint', lambda: ('stable',))
    monkeypatch.setattr(router_data, '_OVERLAID_ACCOUNTS_CACHE', None)
    calls = []

    def overlay(accounts):
        calls.append(1)
        if len(calls) == 1:
            router_data._invalidate_score_caches()
        return dict(accounts, version=len(calls))

    overlay.__module__ = 'axis_scores'
    monkeypatch.setattr(axis_scores, 'five_axis_overlay', overlay)
    router_data._cached_overlaid_accounts()
    assert router_data._cached_overlaid_accounts()['version'] == 2


def test_score_rows_belong_to_the_models_that_produced_them(monkeypatch):
    import public_data
    import score_overview
    current = ['old']
    monkeypatch.setattr(public_data, 'set_id', lambda *_: current[0])
    monkeypatch.setattr(router_data, '_PUBLIC_MODELS_CACHE', None)
    monkeypatch.setattr(score_overview, 'model_rows', lambda models, *_: [models['version']])

    def models():
        version = current[0]
        current[0] = 'new'
        return {}, {'version': version}

    monkeypatch.setattr(router_data, '_public_overlaid_models', models)
    router_data.score_overview(include_reference=False)
    assert router_data.score_overview(include_reference=False)['models'] == ['new']


def test_pool_reservations_respects_post_reset_cycle_observation(tmp_path, monkeypatch):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    import axis_scores
    import quota_economy
    import quota_pools
    import usage_reading

    now = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
    db = tmp_path / 'dispatch.sqlite3'
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE dispatches (data TEXT)')
    conn.execute('INSERT INTO dispatches VALUES (?)', (json.dumps({
        'dispatch_id': 'd-post-reset',
        'agent_id': 'a1b2c3d4-9999',
        'state': 'started',
        'created_at': now.isoformat(),
        'lease_until': (now + timedelta(hours=3)).isoformat(),
        'expected_hours': 2.0,
        'expected_usd': 20.0,
        'bundle': {'account': 'claude', 'bundle_id': 'opus55_high', 'model': 'claude-opus-5-5', 'draws': ['five_hour']},
        'request': {'title': 'post reset check'},
    }),))
    conn.commit()
    conn.close()

    overlaid = axis_scores.five_axis_overlay(account_fleet.load_accounts(account_fleet.reference_fleet_path()))
    spec = overlaid['accounts']['claude']
    wspec = spec['windows']['five_hour']
    cap_usd = quota_economy.capacity_usd(spec, 'five_hour')
    # Reset passed 4h ago (next whole 5h renewal is 1h ahead).
    past_reset = (now - timedelta(hours=4)).isoformat()
    base_win = usage_reading.window_state({'id': 'five_hour', 'used_pct': 80.0, 'resets_at': past_reset}, now)
    assert base_win['reset_time_passed'] is True
    rec = {
        'stage': 'dispatch', 'dispatch_id': 'd-post-reset', 'state': 'started',
        'at': now.isoformat(), 'lease_until': (now + timedelta(hours=3)).isoformat(),
        'expected_hours': 2.0, 'expected_usd': 20.0,
        'bundle': {'account': 'claude', 'bundle_id': 'opus55_high', 'model': 'claude-opus-5-5', 'draws': ['five_hour']},
    }

    # (a) Valid surface_down_at -> assumed renewal matches allocator's current-cycle reserve (half in cycle 0, half in cycle 1).
    usage_down = {'accounts': {'claude': {
        'status': 'stale', 'fetched_at': (now - timedelta(hours=1)).isoformat(),
        'surface_down_at': now.isoformat(), 'windows': [base_win],
    }}}
    obs_down = quota_pools.cycle_observation(wspec, base_win, usage_down['accounts']['claude'], now, read_failed_ok=True)
    st_down = quota_pools.window_state('five_hour', wspec, obs_down, spec, now, 24, account_stale=True)
    alloc_down = quota_pools.inflight_reservations('claude', spec, 'five_hour', wspec, st_down, cap_usd,
                                                   [rec], overlaid, overlaid.get('scoring') or {}, now)
    got_down = router_data.pool_reservations(db=db, accounts=overlaid, now=now, usage=usage_down)
    assert ('claude', 'five_hour') in got_down
    assert got_down[('claude', 'five_hour')]['usd'] == round(alloc_down[0], 2)

    # (b) No surface_down_at -> cycle_observation returns None -> conservative full current-cycle reserve is kept.
    usage_expired = {'accounts': {'claude': {
        'status': 'stale', 'fetched_at': (now - timedelta(hours=1)).isoformat(),
        'windows': [base_win],
    }}}
    assert quota_pools.cycle_observation(wspec, base_win, usage_expired['accounts']['claude'], now, read_failed_ok=True) is None
    st_none = quota_pools.window_state('five_hour', wspec, None, spec, now, 24, account_stale=True)
    alloc_none = quota_pools.inflight_reservations('claude', spec, 'five_hour', wspec, st_none, cap_usd,
                                                   [rec], overlaid, overlaid.get('scoring') or {}, now)
    got_expired = router_data.pool_reservations(db=db, accounts=overlaid, now=now, usage=usage_expired)
    assert ('claude', 'five_hour') in got_expired
    assert got_expired[('claude', 'five_hour')]['usd'] == round(alloc_none[0], 2)
    assert got_expired[('claude', 'five_hour')]['usd'] > got_down[('claude', 'five_hour')]['usd']


def test_menu_additions_read_only_does_not_publish_inventory(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    monkeypatch.setenv('ROUTER_STATE_DIR', str(state))
    monkeypatch.setenv('ROUTER_PROVIDER_HOME', str(tmp_path))
    monkeypatch.setattr(provider_inventory, 'discover', lambda **_: {'schema_version': 1, 'accounts': {}, 'launchers': {}})
    monkeypatch.setattr(provider_inventory, 'environment_rewrites_accounts', lambda home, environ=None: False)
    inventory_path = state / 'provider-inventory.json'
    assert not inventory_path.exists()
    router_data.menu_additions()
    assert not inventory_path.exists()

    sentinel = b'{"schema_version": 1, "sentinel": true}\n'
    inventory_path.write_bytes(sentinel)
    router_data.menu_additions()
    assert inventory_path.read_bytes() == sentinel


def test_ledger_cache_and_economy_key_invalidate_on_rotated_segment_change(tmp_path, monkeypatch):
    import decision_ledger
    import os
    state = tmp_path / 'state'
    state.mkdir()
    ledger = state / 'router-ledger.jsonl'
    rotated = decision_ledger.rotated_ledger_path(ledger)
    row = lambda cid, at: json.dumps({
        'at': at, 'stage': 'record', 'source': 'constraint_record', 'constraint': 'user_override',
        'choice': cid, 'bundle': {'provider': 'codex', 'account': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high'},
    }) + '\n'
    rotated.write_text(row('old-1', '2026-12-01T00:00:00+00:00'), encoding='utf-8')
    ledger.write_text(row('cur-1', '2026-12-01T00:01:00+00:00'), encoding='utf-8')
    monkeypatch.setattr(router_data, 'STATE_DIR', state)
    monkeypatch.setattr(decision_ledger, 'ledger_path', lambda: ledger)
    router_data._LEDGER_CACHE.clear()

    first, _ = router_data.recent_ledger_with_skipped(limit=10, path=ledger)
    assert [r['choice'] for r in first] == ['cur-1', 'old-1']
    stamp_before = router_data._ledger_stamp(ledger)

    # Modify rotated sibling while keeping active ledger untouched -> cache must invalidate.
    rotated.write_text(row('old-1', '2026-12-01T00:00:00+00:00') + row('old-2', '2026-12-01T00:00:30+00:00'), encoding='utf-8')
    os.utime(rotated, (rotated.stat().st_atime + 2, rotated.stat().st_mtime + 2))
    assert router_data._ledger_stamp(ledger) != stamp_before
    second, _ = router_data.recent_ledger_with_skipped(limit=10, path=ledger)
    assert [r['choice'] for r in second] == ['cur-1', 'old-2', 'old-1']

    # Delete rotated sibling -> cache must invalidate again.
    rotated.unlink()
    third, _ = router_data.recent_ledger_with_skipped(limit=10, path=ledger)
    assert [r['choice'] for r in third] == ['cur-1']

    # live_economy_windows also re-reads when rotated sibling appears/changes while active ledger is unchanged.
    monkeypatch.setattr(router_data, '_accounts_fingerprint', lambda: ('fp',))
    monkeypatch.setattr(router_data, '_cached_accounts', lambda: {'accounts': {}, 'scoring': {}})
    monkeypatch.setattr(router_data, '_readonly_reservation_records', lambda now: [])
    router_data._ECONOMY_CACHE = None
    with mock.patch.object(decision_ledger, 'read_ledger', return_value=[]) as read_spy, \
            mock.patch.object(router_data, 'modules', return_value=(allocator, mock.Mock())), \
            mock.patch.object(allocator, 'plan', side_effect=RuntimeError('stop-after-read')):
        router_data.live_economy_windows()
        assert read_spy.call_count == 1
        # Same rotated state -> cache hit only works when _ECONOMY_CACHE is populated; simulate cached entry.
        router_data._ECONOMY_CACHE = (
            (('fp',), router_data._ledger_stamp(ledger), router_data._dispatch_db_stamp(state / 'dispatch.sqlite3'),
             router_data._file_stamp(state / 'paseo-notifications')),
            router_data.time.monotonic(),
            [{'cached': True}],
        )
        assert router_data.live_economy_windows() == [{'cached': True}]
        assert read_spy.call_count == 1
        rotated.write_text(row('old-3', '2026-12-01T00:00:45+00:00'), encoding='utf-8')
        router_data.live_economy_windows()
        assert read_spy.call_count == 2
