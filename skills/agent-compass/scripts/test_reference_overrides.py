"""Fixed reference rows and local edits, through the public-data reader."""
import json

import pytest

import account_fleet
import axis_scores
import public_data
import quota_economy
import quota_pools
import reference_provenance
import state_upgrade


def test_local_figures_win_after_retake_and_never_write_to_the_reference_set(tmp_path, monkeypatch):
    # A newer reference set changes its defaults, not the user's numeric edits.
    monkeypatch.setattr(state_upgrade, 'state_dir', lambda **_: tmp_path)
    local = tmp_path / 'reference-overrides.json'
    local.write_text(json.dumps({
        'models': {'gemini-4-carbon': {'usd_per_hour': 123, 'duration': {'high': 7}}},
        'capacity': {'antigravity': {'pro': {'gemini-weekly': 321}}},
    }))
    before = local.read_bytes()
    for revision in (1, 2):
        folder = tmp_path / str(revision)
        folder.mkdir()
        for name in public_data.FILES:
            source = account_fleet.REFERENCES / name
            (folder / name).write_bytes(source.read_bytes())
        scores = folder / 'five-axis-scores.json'
        data = json.loads(scores.read_text(encoding='utf-8'))
        data['models']['gemini-4-carbon']['usd_per_hour']['value'] = revision
        scores.write_text(json.dumps(data))
        with public_data.candidate(folder):
            document = account_fleet.fleet_document()
            spec = document['accounts']['antigravity']
            spec.update(family='antigravity', plan='pro', windows={'gemini-weekly': {'hours': 168}})
            active = axis_scores.five_axis_overlay(document)
            offline = axis_scores.five_axis_overlay(document, read_local_state=False)
            info = active['models']['gemini-4-carbon']
            assert info['usd_per_hour'] == 123
            assert quota_economy.duration_at(info, 'high') == (7.0, {'method': 'user'})
            assert active['accounts']['antigravity']['capacity_usd']['gemini-weekly'] == 321
            assert offline['models']['gemini-4-carbon']['usd_per_hour'] == revision
        assert local.read_bytes() == before


def test_fixed_figures_require_a_source_and_a_date():
    # Validate the declaration, not a reconstructed board output.
    row = {'capacity_usd': 10, 'sources': [{'kind': 'community', 'url': 'https://example.com/observations'}]}
    document = {'capacity': {'demo': {'pro': {'week': row}}}}
    with pytest.raises(ValueError, match=r'capacity\.demo\.pro\.week.*dated source'):
        reference_provenance.validate_fixed_figures(document)
    row['sources'][0]['as_of'] = '2026-12-08'
    reference_provenance.validate_fixed_figures(document)


def test_window_weight_counts_once_in_percent_and_live_reservation():
    from datetime import datetime, timedelta, timezone
    model, wid = 'model', 'week'
    spec = {'windows': {wid: {'hours': 168}}, 'capacity_usd': {wid: 100},
            'quota_weights': {model: {wid: {'value': 3}}}}
    accounts = {**account_fleet.fleet_document(), 'accounts': {'sample': spec}}
    info = {'usd_per_hour': 2}
    now = datetime.now(timezone.utc)
    amount = quota_economy.bundle_task_usd(spec, model, 2, info)
    assert amount == 4
    assert quota_economy.unit_rate(spec, wid, model, info) == 6
    records = [{'stage': 'dispatch', 'state': 'started', 'dispatch_id': 'one',
                'bundle': {'account': 'sample', 'model': model, 'draws': [wid]},
                'expected_usd': amount, 'lease_until': (now + timedelta(seconds=10)).isoformat()}]
    assert quota_pools.inflight_reserved_usd('sample', spec, wid, spec['windows'][wid],
                                             {}, 100, records, accounts, {}, now) == 12


def test_local_wildcard_supersedes_public_window_but_not_local_specific(tmp_path, monkeypatch):
    monkeypatch.setattr(state_upgrade, 'state_dir', lambda **_: tmp_path)
    local = tmp_path / 'reference-overrides.json'
    local.write_text(json.dumps({'quota_weights': {'antigravity': {'gemini-4-carbon': {'*': 2, 'gemini-5h': 4}}}}))
    document = account_fleet.fleet_document()
    document['accounts']['antigravity'].update(family='antigravity', plan='pro', windows={
        'gemini-weekly': {'hours': 168}, 'gemini-5h': {'hours': 5}})
    spec = axis_scores.five_axis_overlay(document)['accounts']['antigravity']
    assert quota_economy.window_weight(spec, 'gemini-weekly', 'gemini-4-carbon') == 2
    assert quota_economy.window_weight(spec, 'gemini-5h', 'gemini-4-carbon') == 4


def test_an_unknown_local_effort_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(state_upgrade, 'state_dir', lambda **_: tmp_path)
    (tmp_path / 'reference-overrides.json').write_text(json.dumps(
        {'models': {'gemini-4-carbon': {'duration': {'hihg': 123}}}}))
    with pytest.raises(ValueError, match=r'reference-overrides.json: unknown key models.gemini-4-carbon.duration.hihg'):
        axis_scores.five_axis_overlay(account_fleet.fleet_document())


def test_model_figures_cannot_borrow_the_baseline_after_the_value_changes():
    doc = axis_scores.load_five_axis()
    row = doc['models']['gemini-4-carbon']
    row['duration_multiplier']['by_effort']['high'] += 1
    with pytest.raises(ValueError, match=r'duration_multiplier.by_effort.high.*dated source'):
        reference_provenance.validate_fixed_figures(doc)
    doc = axis_scores.load_five_axis()
    del doc['fixed_baseline']
    doc['models']['gemini-4-carbon']['usd_per_hour'] = {'value': 987}
    with pytest.raises(ValueError, match=r'models\..*dated source'):
        reference_provenance.validate_fixed_figures(doc)


def test_weighted_figures_do_not_publish_to_the_unweighted_reader_channel():
    from pathlib import Path
    previous = account_fleet.REFERENCES.parents[2] / 'published' / '11'
    manifest = json.loads((previous / public_data.MANIFEST).read_bytes())
    assert public_data.check_set(previous, manifest)[0] == 'schema'
    assert public_data.config({'AGENTCOMPASS_PUBLIC_DATA': 'on'})['url'].endswith(f'/{public_data.SCHEMA_VERSION}/')
