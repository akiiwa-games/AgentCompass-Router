"""Scorer availability rules. No live subscription or network calls."""
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from unittest.mock import patch
import urllib.request
from urllib.response import addinfourl

import pytest

import live_models
import quota_exhaustion
import scorer_client as scorer
import subscription_cli
import usage_reading


def test_exhausted_account_is_skipped_until_reset():
    now = datetime.now(timezone.utc)
    inventory = {'accounts': {'claude': {'family': 'claude', 'status': 'ready', 'home': 'fixture'}}}
    for hours in (5, 168):
        window = usage_reading.window_state({'id': 'five_hour' if hours == 5 else 'seven_day',
                                            'used_pct': 100, 'resets_at': (now + timedelta(hours=hours)).isoformat()}, now)
        with patch.object(usage_reading, 'usage_snapshot', return_value={'accounts': {'claude': {'windows': [window]}}}):
            assert scorer.scorer_accounts('claude_haiku_low', inventory) == []
            window.update(usage_reading.window_state(window, now + timedelta(hours=hours)))
            assert scorer.scorer_accounts('claude_haiku_low', inventory) == ['claude']


def test_changed_login_discards_previous_usage():
    inventory = {'accounts': {'claude': {'family': 'claude', 'home': 'fixture', 'status': 'ready',
                                         'usage_binding': 'changed'}}}
    old = {'windows': [{'id': 'five_hour', 'used_pct': 100, 'seconds_until_reset': 600}]}
    with patch.object(usage_reading, 'usage_snapshot', return_value={'accounts': {'claude': old}}):
        assert scorer.scorer_accounts('claude_haiku_low', inventory) == ['claude']


def test_declared_hold_survives_partial_snapshot_but_not_another_subscription(tmp_path):
    login = {'family': 'codex', 'status': 'ready', 'home': 'fixture', 'billing': 'subscription',
             'plan': 'plus', 'identity': 'one'}
    inventory = {'accounts': {'codex': login}}
    partial = {'windows': [{'id': 'five_hour', 'used_pct': 20, 'seconds_until_reset': 600}]}
    with patch.object(quota_exhaustion, 'store_path', return_value=tmp_path / 'holds.json'), \
            patch.object(usage_reading, 'usage_snapshot', return_value={'accounts': {'codex': partial}}):
        quota_exhaustion.record('codex:one', 'quota exhausted', windows=['usage'])
        assert scorer.scorer_accounts('codex_terra_low', inventory) == []
        login['identity'] = 'two'
        assert scorer.scorer_accounts('codex_terra_low', inventory) == ['codex']


def test_only_declared_windows_binding_the_scorer_block_without_a_snapshot(tmp_path):
    row = {'family': 'antigravity', 'status': 'ready', 'plan': 'ultra 20x'}
    inventory = {'accounts': {'antigravity': row}}
    with patch.object(quota_exhaustion, 'store_path', return_value=tmp_path / 'holds.json'), \
            patch.object(usage_reading, 'usage_snapshot', return_value={'accounts': {}}):
        quota_exhaustion.record('antigravity', 'quota exhausted', windows=['3p-weekly'])
        assert scorer.scorer_accounts('agy_flash_low', inventory) == ['antigravity']
        row['exhausted_windows'] = ['gemini-5h']
        assert scorer.scorer_accounts('agy_flash_low', inventory) == []


def test_jev_auth_request_never_follows_a_cross_origin_redirect():
    def respond(request):
        headers = Message()
        headers['Location'] = 'https://other.invalid/'
        response = addinfourl(BytesIO(b'{}'), headers, request.full_url, 302 if request.data else 200)
        response.msg = 'fixture'
        return response

    with patch.object(urllib.request.HTTPSHandler, 'https_open', side_effect=respond) as send:
        with pytest.raises(scorer.ScorerError, match='HTTP 302'):
            scorer.post_json('https://api.typesafe.ai/v1/systemone', {}, 'fixture', 5)
        assert send.call_count == 1


def test_jev_key_file_is_last_and_never_shown(tmp_path, monkeypatch):
    path = tmp_path / 'fixture'
    path.write_text('fixture-value\n', encoding='utf-8')
    monkeypatch.setenv('TYPESAFE_KEY_FILE', str(path))
    with patch.object(scorer.env_vars, 'user_env', return_value=None):
        assert scorer.scorer_api_settings('jev', {})[:2] == ('fixture-value', 'env:TYPESAFE_KEY_FILE')
        assert scorer.scorer_attempt_order({})[1][0] == 'jev'
        assert scorer.scorer_api_settings('jev', {'jev_api_key': 'saved'})[0] == 'saved'
        status = json.dumps(scorer.scorer_status({'scorer_type': 'jev'}, path=tmp_path / 'config'))
        assert 'fixture-value' not in status and 'TYPESAFE_KEY_FILE' in status
        path.unlink()
        assert 'jev' not in scorer.scorer_attempt_order({})[1]


def test_agy_uses_an_offered_low_model_and_ignores_third_party_exhaustion():
    listing = {'providers': {'antigravity-resilient': {'ok': True, 'models': ['gemini-4-neon-low']}}}
    inventory = {'accounts': {'antigravity': {'family': 'antigravity', 'status': 'ready', 'plan': 'ultra 20x'}}}
    reading = {'windows': [{'id': '3p-weekly', 'used_pct': 100, 'seconds_until_reset': 600}]}
    with patch.object(live_models, 'enabled', return_value=True), patch.object(live_models, 'read_cached', return_value=listing), \
            patch.object(usage_reading, 'usage_snapshot', return_value={'accounts': {'antigravity': reading}}):
        assert scorer.scorer_accounts('agy_flash_low', inventory) == ['antigravity']
        assert 'gemini-4-neon-low' in scorer.scorer_stream_command(['agy'], {})
        listing['providers']['antigravity-resilient']['models'] = ['gemini-4-neon-high']
        assert scorer.scorer_accounts('agy_flash_low', inventory) == []


def test_fresh_empty_listing_skips_agy():
    entry = {'ok': True, 'models': []}
    with patch.object(live_models, 'enabled', return_value=True), \
            patch.object(live_models, 'read_cached', return_value={'providers': {'antigravity-resilient': entry}}):
        assert scorer.scorer_model('agy_flash_low') is None
        entry['ok'] = False
        assert scorer.scorer_model('agy_flash_low') == scorer.AGY_LOW_MODELS[0]


def test_agy_model_is_pinned_from_cache_key_through_launch(monkeypatch):
    monkeypatch.delenv('ROUTER_DISABLE_LIVE_SCORER', raising=False)
    config = {'scorer_type': 'agy_flash_low', 'fallback_to_agy': False}
    inventory = {'accounts': {'antigravity': {'family': 'antigravity', 'status': 'ready'}}}
    model = 'gemini-4-neon-low'
    listing = {'providers': {'antigravity-resilient': {'ok': True, 'models': [model]}}}
    with patch.object(live_models, 'enabled', return_value=True), \
            patch.object(live_models, 'read_cached', side_effect=[listing] + [{'providers': {}}] * 4) as read, \
            patch.object(scorer.provider_inventory, 'current', return_value=inventory), \
            patch.object(scorer, 'score_cache_get', return_value=None), \
            patch.object(scorer, 'scorer_prefix', return_value=['agy']), \
            patch.object(subscription_cli, 'run_process', return_value=(1, '', 'timeout')) as cli:
        scorer.score_task({'objective': 'fixture'}, {}, scorer_config=config)
        assert model in cli.call_args.args[0]
        assert read.call_count == 1


def test_go_only_uses_the_allowed_subscription_and_reads_json_events(monkeypatch):
    model = 'opencode-go/deepseek-v4.1-flash'
    row = {'family': 'opencode', 'billing': 'subscription', 'status': 'ready', 'models': [model]}
    inventory = {'accounts': {'opencode-go': row, 'opencode': dict(row, billing='free')}}
    kind = 'opencode_go_flash'
    assert kind in scorer.scorer_attempt_order({})[1]
    assert scorer.scorer_accounts(kind, inventory, {'allowed_accounts': ['opencode']}) == []
    assert scorer.scorer_accounts(kind, inventory) == ['opencode-go']
    spent = {'windows': [{'id': 'weekly', 'used_pct': 100, 'seconds_until_reset': 600}]}
    with patch.object(usage_reading, 'usage_snapshot', return_value={'accounts': {'opencode-go': spent}}):
        assert scorer.scorer_accounts(kind, inventory) == []
    monkeypatch.delenv('ROUTER_DISABLE_LIVE_SCORER', raising=False)
    event = {'type': 'text', 'part': {'text': '{"result": "ok"}'}}
    with patch.object(subscription_cli, 'cli_prefix', return_value=['opencode']), \
            patch.object(subscription_cli, 'run_process', return_value=(0, json.dumps(event), '')) as cli:
        answer, provider, served = scorer.run_structured(kind, 'Return JSON', 'private input', {}, 5, {}, 'opencode-go')
        assert (answer, provider, served) == ({'result': 'ok'}, 'opencode', model)
        argv, _, prompt, _ = cli.call_args.args
        assert 'run' in argv and model in argv and 'private input' in prompt and 'private input' not in str(argv)
        assert cli.call_args.kwargs['account'] == 'opencode-go'
        settings = json.loads(cli.call_args.kwargs['extra_env']['OPENCODE_CONFIG_CONTENT'])
        assert settings['agent']['plan']['permission']['*'] == 'deny'


def test_scoped_cooldown_and_sanitized_errors(tmp_path, monkeypatch):
    monkeypatch.setenv('ROUTER_SCORE_CACHE', str(tmp_path / 'scores.json'))
    monkeypatch.delenv('ROUTER_DISABLE_LIVE_SCORER', raising=False)
    config = {'scorer_type': 'claude_haiku_low', 'fallback_to_agy': False}

    def ask():
        return scorer.classify_structured('test', 'input', {}, dict, scorer_config=config)[1]

    with patch.object(scorer, 'scorer_accounts', return_value=['claude', 'claude-2', 'claude-3']), \
            patch.object(subscription_cli, 'cli_prefix', return_value=['cli']), \
            patch.object(subscription_cli, 'run_process', side_effect=[
                TimeoutError('private'), (1, '', 'quota exhausted: private'), (1, '', 'invalid model selection: private'),
                (0, '{"structured_output": {"ok": true}}', '')]) as cli:
        meta = ask()
        assert [a['error_type'] for a in meta['attempts']] == ['timeout', 'quota_exhausted', 'invalid_model']
        assert 'private' not in json.dumps(meta)
        assert len(ask()['skipped']) == 3 and cli.call_count == 3
        with patch.object(scorer.time, 'time', return_value=scorer.time.time() + 3600):
            assert ask()['source'] == 'system_one'


def test_short_failure_never_shortens_a_longer_hold(tmp_path):
    path = tmp_path / 'holds'
    scorer._hold(path, 'account', 'invalid_model')
    initial = scorer._cooldowns(path)
    scorer._hold(path, 'account', 'timeout')
    assert scorer._cooldowns(path)['account'] == initial['account']


def test_hold_published_during_first_account_stops_second(tmp_path, monkeypatch):
    monkeypatch.setenv('ROUTER_SCORE_CACHE', str(tmp_path / 'scores.json'))
    config = {'scorer_type': 'claude_haiku_low', 'fallback_to_agy': False}

    def ask():
        return scorer.classify_structured('test', 'input', {}, dict, scorer_config=config)[1]

    def first(*args, **kwargs):
        with patch.object(scorer, 'scorer_accounts', return_value=['second']), \
                patch.object(scorer, 'run_structured', side_effect=TimeoutError):
            ask()
        raise TimeoutError

    with patch.object(scorer, 'scorer_accounts', return_value=['first', 'second']), \
            patch.object(scorer, 'run_structured', side_effect=first) as cli:
        meta = ask()
        assert cli.call_count == 1
        assert meta['skipped'][0]['account'] == 'second'


def test_cli_uses_error_channels_and_cools_malformed_responses(tmp_path, monkeypatch):
    monkeypatch.setenv('ROUTER_SCORE_CACHE', str(tmp_path / 'scores.json'))
    monkeypatch.delenv('ROUTER_DISABLE_LIVE_SCORER', raising=False)
    config = {'scorer_type': 'claude_haiku_low', 'fallback_to_agy': False}
    body = json.dumps({'type': 'text', 'text': 'invalid model selection'})
    error = json.dumps({'type': 'error', 'error': {'message': 'quota exhausted'}})
    with patch.object(scorer, 'scorer_accounts', return_value=['first', 'second', 'third']), \
            patch.object(subscription_cli, 'cli_prefix', return_value=['cli']), \
            patch.object(subscription_cli, 'run_process', side_effect=[
                (1, body, 'timeout'), (1, body + '\n' + error, ''), (0, 'not JSON', '')]) as cli:
        _, meta = scorer.classify_structured('test', 'input', {}, dict, scorer_config=config)
        assert [a['error_type'] for a in meta['attempts']] == ['timeout', 'quota_exhausted', 'invalid_response']
        _, retry = scorer.classify_structured('test', 'next', {}, dict, scorer_config=config)
        assert len(retry['skipped']) == 3 and cli.call_count == 3
