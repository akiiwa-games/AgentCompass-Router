"""Rule tests for multi-repo read-only packaging (--ref-workspace), read-only working-tree diff patch
(.agentcompass-diff.patch), Git subdirectory normalization, and local_only guidance/classifier contracts."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / 'setup'))

import host_placement  # noqa: E402
import host_rules  # noqa: E402
import roll  # noqa: E402
import route_judge  # noqa: E402
import scorer_client  # noqa: E402
import task_intake  # noqa: E402
import transfer_repo  # noqa: E402
import workspace_transfer  # noqa: E402


def _git(cwd, *args):
    proc = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(path, files):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, 'init', '-q')
    _git(path, 'config', 'user.email', 'test@example.invalid')
    _git(path, 'config', 'user.name', 'Test User')
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding='utf-8', newline='\n')
    _git(path, 'add', '-A')
    _git(path, 'commit', '-q', '-m', 'init')
    return _git(path, 'rev-parse', 'HEAD')


IMPORT_ABILITIES = {
    'runs_on': 'Linux container',
    'fetches_public_repository': False,
    'receives_files': True,
    'returns_files': True,
    'packet_bytes': 128,
    'packet_bytes_reason': 'test bound',
    'transfer_repository': {
        'form': 'import',
        'reads_by': 'GitHub import',
        'files_bytes': 10_000_000,
        'files_bytes_reason': 'test limit',
        'files_count': 500,
        'files_count_reason': 'test count',
    },
}


class MultiRepoAndDiffTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='ac-multi-repo-')
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _private_gh(self, *args, **kwargs):
        if args[:1] == ('api',) and '--jq' in args:
            return 0, 'private\n', ''
        return 0, '', ''

    def test_mount_aliases_prevent_basename_collisions(self):
        a = self.tmp / 'a' / 'app'
        b = self.tmp / 'b' / 'App'
        c = self.tmp / 'c' / 'lib'
        aliases = transfer_repo.mount_aliases([str(a), str(b), str(c)])
        self.assertEqual(len(aliases), 3)
        self.assertEqual(len({x.lower() for x in aliases}), 3)
        self.assertEqual(aliases[0], 'app')
        self.assertEqual(aliases[1], 'App-2')
        self.assertEqual(aliases[2], 'lib')

    def test_multi_repo_readonly_snapshot_mounts_both_repos_with_diffs_and_filters_secrets(self):
        repo_a = self.tmp / 'first' / 'service'
        repo_b = self.tmp / 'second' / 'service'  # intentional basename collision
        commit_a = _init_repo(repo_a, {'app.py': 'x = 1\n', '.env': 'SECRET=1\n'})
        commit_b = _init_repo(repo_b, {'client.py': 'y = 1\n', 'bin.dat': b'\x00\x01\x02'})
        # Local uncommitted edits in both repos + sensitive edit in repo_a
        (repo_a / 'app.py').write_text('x = 2\n', encoding='utf-8', newline='\n')
        (repo_a / '.env').write_text('SECRET=CHANGED\n', encoding='utf-8', newline='\n')
        (repo_b / 'client.py').write_text('y = 2\n', encoding='utf-8', newline='\n')

        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            state = workspace_transfer.read(str(repo_a), ref_workspaces=[str(repo_b)])
        self.assertNotIn('unreadable', state)
        self.assertEqual(state['alias'], 'service')
        self.assertEqual(len(state['ref_repos']), 1)
        self.assertEqual(state['ref_repos'][0]['alias'], 'service-2')

        found = workspace_transfer.facts(state, access='read-only')
        chosen = workspace_transfer.transfer(IMPORT_ABILITIES, found, writing=False)
        self.assertEqual(chosen['mode'], 'transfer')
        self.assertTrue(chosen['working_tree'])

        # Write task MUST be refused for multi-repo.
        refused_write = workspace_transfer.transfer(IMPORT_ABILITIES, found, writing=True)
        self.assertIn('refused', refused_write)

        # Build joint snapshot and verify mounted paths, diff patches, and secret/binary exclusion.
        repos = [
            {'alias': state['alias'], 'workspace': state['dir'], 'commit': commit_a,
             'held_back': state['held_back'], 'working_tree': True},
            {'alias': state['ref_repos'][0]['alias'], 'workspace': state['ref_repos'][0]['dir'],
             'commit': commit_b, 'held_back': state['ref_repos'][0]['held_back'], 'working_tree': True},
        ]
        built = transfer_repo.snapshot_multi(repos, 'import', bound=10_000_000, count=500,
                                             working_tree=True, include_diff=True)
        paths = {p for p, _, _ in built['entries']}
        self.assertIn('service/app.py', paths)
        self.assertIn('service-2/client.py', paths)
        self.assertIn(f'service/{transfer_repo.DIFF_PATCH_NAME}', paths)
        self.assertIn(f'service-2/{transfer_repo.DIFF_PATCH_NAME}', paths)
        # Sensitive and binary files never enter snapshot or diff.
        self.assertNotIn('service/.env', paths)
        self.assertNotIn('service-2/bin.dat', paths)
        for blob in built['extra_blobs'].values():
            self.assertNotIn(b'SECRET=CHANGED', blob)
        # Diff patch is excluded from `digests` so expected_digests drift check stays exact.
        self.assertNotIn(f'service/{transfer_repo.DIFF_PATCH_NAME}', built['digests'])
        self.assertIn('service/app.py', built['digests'])

        # Section text tells the remote reviewer about mounted directories and diff patches.
        chosen['planned'] = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/job1', 'executable': []}
        sec = workspace_transfer.section(state, chosen, IMPORT_ABILITIES, writing=False)
        self.assertIn('`service/`', sec)
        self.assertIn('`service-2/`', sec)
        self.assertIn(f'service/{transfer_repo.DIFF_PATCH_NAME}', sec)

    def test_readonly_working_tree_diff_respects_bound_and_excludes_secrets(self):
        repo = self.tmp / 'single'
        commit = _init_repo(repo, {'main.py': 'a = 1\n', '.env': 'TOKEN=1\n'})
        (repo / 'main.py').write_text('a = 2\n', encoding='utf-8', newline='\n')
        (repo / '.env').write_text('TOKEN=LEAK\n', encoding='utf-8', newline='\n')
        (repo / 'untracked.txt').write_text('UNTRACKED_SECRET\n', encoding='utf-8', newline='\n')

        state = workspace_transfer.read(str(repo), probe=lambda _: False, reach=lambda *a, **k: None)
        built = transfer_repo.snapshot(str(repo), commit, state['held_back'], 'import',
                                       bound=100_000, count=100, working_tree=True, include_diff=True)
        paths = {p for p, _, _ in built['entries']}
        self.assertIn(transfer_repo.DIFF_PATCH_NAME, paths)
        diff_blob = next(b for p, _, b in built['entries'] if p == transfer_repo.DIFF_PATCH_NAME)
        diff_text = built['extra_blobs'][diff_blob].decode('utf-8')
        self.assertIn('-a = 1', diff_text)
        self.assertIn('+a = 2', diff_text)
        self.assertNotIn('TOKEN=LEAK', diff_text)
        self.assertNotIn('UNTRACKED_SECRET', diff_text)

        # Tight byte bound omits diff patch rather than exceeding bound.
        tight = transfer_repo.snapshot(str(repo), commit, state['held_back'], 'import',
                                       bound=len(b'a = 2\n'), count=100, working_tree=True, include_diff=True)
        tight_paths = {p for p, _, _ in tight['entries']}
        self.assertNotIn(transfer_repo.DIFF_PATCH_NAME, tight_paths)
        self.assertLessEqual(tight['bytes'], len(b'a = 2\n'))

    def test_git_subdirectory_normalizes_for_readonly_and_refuses_write_or_p4(self):
        repo = self.tmp / 'monorepo'
        _init_repo(repo, {'pkg/mod.py': 'v = 1\n', 'README.md': 'hi\n'})
        subdir = repo / 'pkg'

        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            state = workspace_transfer.read(str(subdir), probe=lambda _: False)
        self.assertNotIn('unreadable', state)
        self.assertEqual(state['focus_subdir'], 'pkg')
        self.assertEqual(state['dir'], host_placement.canonical_dir(str(repo)))

        found = workspace_transfer.facts(state, access='read-only')
        chosen_ro = workspace_transfer.transfer(IMPORT_ABILITIES, found, writing=False)
        self.assertEqual(chosen_ro['mode'], 'transfer')
        chosen_ro['planned'] = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/job2', 'executable': []}
        sec = workspace_transfer.section(state, chosen_ro, IMPORT_ABILITIES, writing=False)
        self.assertIn('`pkg/`', sec)

        # Write transfer on a subdirectory MUST still be refused.
        chosen_w = workspace_transfer.transfer(IMPORT_ABILITIES, found, writing=True)
        self.assertIn('refused', chosen_w)

        # Read-only inference from Git subdirectory works and normalizes to repo root.
        args = argparse.Namespace(stage='roll', _from_roll=True, access=None)
        profile = {'access': 'read-only', 'local_only': False, 'needs_repo_files': True}
        updated_task, updated_needs, inferred = route_judge._infer_readonly_git_workspace(
            {'cwd': str(subdir)}, {}, profile, args
        )
        self.assertEqual(inferred, host_placement.canonical_dir(str(repo)))
        self.assertEqual(updated_needs['workspace']['focus_subdir'], 'pkg')

        # P4 marker excludes subdirectory normalization & inference.
        (repo / '.p4config').write_text('P4CLIENT=test\n', encoding='utf-8', newline='\n')
        p4_state = workspace_transfer.read(str(subdir), probe=lambda _: False)
        self.assertIn('unreadable', p4_state)
        _, _, inferred_p4 = route_judge._infer_readonly_git_workspace(
            {'cwd': str(subdir)}, {}, profile, argparse.Namespace(stage='roll', _from_roll=True, access=None)
        )
        self.assertIsNone(inferred_p4)

    def test_roll_rejects_ref_workspace_on_write_non_git_and_p4(self):
        repo_a = self.tmp / 'repo_a'
        repo_b = self.tmp / 'repo_b'
        non_git = self.tmp / 'plain_dir'
        p4_repo = self.tmp / 'p4_repo'
        _init_repo(repo_a, {'a.py': '1\n'})
        _init_repo(repo_b, {'b.py': '2\n'})
        non_git.mkdir()
        _init_repo(p4_repo, {'c.py': '3\n'})
        (p4_repo / '.p4config').write_text('P4CLIENT=x\n', encoding='utf-8', newline='\n')

        def make_args(**overrides):
            base = dict(
                task='Review both repos', brief=None, workspace=str(repo_a), ref_workspace=[str(repo_b)],
                access=None, output=None, local_only=None, keep_whole=None, hours=None, can_wait_hours=None,
                fast=False, verbose=False, title=None, task_id=None, resume=None, new_worker=False,
                no_second_opinion=False, score=False, no_score=False, score_timeout=5, usage_cache=None,
                dry_run=True, parent_id=None, parent_host=None, parent_address=None, parent_model=None,
                file=[], apply_to=None, provider=None, account=None, model=None, effort=None, basis=None,
                reason_category=None, specialty=None, trigger=None, accounts=None,
            )
            base.update(overrides)
            return argparse.Namespace(**base)

        # 1. Explicit --access write refused.
        res, code = roll._run(make_args(access='write'), route_judge)
        self.assertEqual(code, 1)
        self.assertEqual(res['error'], 'ref_workspace_requires_readonly')

        # 2. Non-Git --ref-workspace refused.
        res, code = roll._run(make_args(ref_workspace=[str(non_git)]), route_judge)
        self.assertEqual(code, 1)
        self.assertEqual(res['error'], 'invalid_ref_workspace')

        # 3. Perforce --ref-workspace refused.
        res, code = roll._run(make_args(ref_workspace=[str(p4_repo)]), route_judge)
        self.assertEqual(code, 1)
        self.assertEqual(res['error'], 'invalid_ref_workspace')

        # 4. Classifier write profile refused (never silently ignored).
        fake_decision = {'choice': 'bundle_a', 'selected_bundle': {'provider': 'codex'},
                         'task_profile': {'access': 'write', 'local_only': False, 'needs_repo_files': True}}
        with mock.patch.object(roll, '_decide', return_value=(fake_decision, None)):
            res, code = roll._run(make_args(), route_judge)
        self.assertEqual(code, 1)
        self.assertEqual(res['error'], 'ref_workspace_requires_readonly')

    def test_guidance_and_classifier_contracts(self):
        self.assertIn('--ref-workspace', host_rules.DEFAULT_SHARED)
        self.assertIn('--workspace', host_rules.DEFAULT_SHARED)
        self.assertIn('--ref-workspace', host_rules.DEFAULT_DAEMON_APPEND)
        self.assertGreaterEqual(scorer_client.SCORE_CACHE_VERSION, 16)
        self.assertIn('--ref-workspace', scorer_client.SCORER_PROMPT)
        self.assertIn('--ref-workspace', task_intake.LOCAL_ONLY_QUESTION)
        self.assertNotIn('another local repo', scorer_client.SCORER_PROMPT)
        self.assertNotIn('another local repository', task_intake.LOCAL_ONLY_QUESTION)

        cases_doc = json.loads((ROOT / 'skills/agent-compass/references/classifier-cases.json').read_text(encoding='utf-8'))
        counts = Counter(c['expected_profile']['work_kind'] for c in cases_doc['calibration_cases'])
        for kind, count in counts.items():
            self.assertLessEqual(count, 5, f'{kind} exceeded 5 calibration cases')
        multi_case = next((c for c in cases_doc['calibration_cases'] if c['id'] == 'code_audit_multi_repo_dirty_l2'), None)
        self.assertIsNotNone(multi_case)
        self.assertFalse(multi_case['expected_profile']['local_only'])
        self.assertEqual(multi_case['expected_profile']['access'], 'read-only')


if __name__ == '__main__':
    unittest.main()
