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

        # Section text lists mounted directories; when deferred (`planned`, no pushed `diff_files` yet),
        # it must not emit a guessed diff patch path that could mispoint to a same-named file or omitted patch.
        chosen['planned'] = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/job1', 'executable': []}
        sec = workspace_transfer.section(state, chosen, IMPORT_ABILITIES, writing=False)
        self.assertIn('`service/`', sec)
        self.assertIn('`service-2/`', sec)
        self.assertNotIn(transfer_repo.DIFF_PATCH_NAME, sec)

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

        # 4. Classifier write profile refused (never silently ignored), even with explicit --access read-only.
        fake_decision = {'choice': 'bundle_a', 'selected_bundle': {'provider': 'codex'},
                         'task_profile': {'access': 'write', 'local_only': False, 'needs_repo_files': True}}
        with mock.patch.object(roll, '_decide', return_value=(fake_decision, None)):
            res, code = roll._run(make_args(), route_judge)
        self.assertEqual(code, 1)
        self.assertEqual(res['error'], 'ref_workspace_requires_readonly')
        with mock.patch.object(roll, '_decide', return_value=(fake_decision, None)):
            res, code = roll._run(make_args(access='read-only'), route_judge)
        self.assertEqual(code, 1)
        self.assertEqual(res['error'], 'ref_workspace_requires_readonly')

        # 5. Primary --workspace must pass the exact same pure-Git, P4-ancestor, and valid-HEAD checks before scoring.
        empty_git = self.tmp / 'empty_git'
        empty_git.mkdir()
        _git(empty_git, 'init', '-q')
        for bad_primary in (non_git, p4_repo, empty_git):
            with mock.patch.object(roll, '_decide', side_effect=AssertionError('must reject before scoring')):
                res, code = roll._run(make_args(workspace=str(bad_primary), ref_workspace=[str(repo_b)]), route_judge)
            self.assertEqual(code, 1, bad_primary)
            self.assertEqual(res['error'], 'invalid_ref_workspace', bad_primary)
        with mock.patch.object(roll, '_decide', side_effect=AssertionError('must reject before scoring')):
            res, code = roll._run(make_args(workspace=str(repo_a), ref_workspace=[str(empty_git)]), route_judge)
        self.assertEqual(code, 1)
        self.assertEqual(res['error'], 'invalid_ref_workspace')
        # workspace_transfer.read() symmetrically rejects a no-HEAD primary repo with unreadable (even under defer=True).
        for defer in (False, True):
            st_no_head = workspace_transfer.read(str(empty_git), defer=defer, ref_workspaces=[str(repo_b)])
            self.assertIn('unreadable', st_no_head, defer)

    def test_in_memory_diff_prevents_pathspec_globbing_and_filters_deleted_workflows(self):
        repo = self.tmp / 'glob_repo'
        commit = _init_repo(repo, {
            'roll.py': 'orig_roll = 1\n',
            '[r]oll.py': 'glob_name = 1\n',
            '.github/workflows/ci.yml': 'name: CI\n',
            '.env': 'SECRET=1\n',
        })
        # Modify both [r]oll.py and roll.py, delete workflow and .env; if git diff pathspec were used on [r]oll.py,
        # git would match roll.py too. Here we hold roll.py back via held_back to verify [r]oll.py never pulls it in.
        (repo / '[r]oll.py').write_text('glob_name = 2\n', encoding='utf-8', newline='\n')
        (repo / 'roll.py').write_text('orig_roll = 2\n', encoding='utf-8', newline='\n')
        (repo / '.github/workflows/ci.yml').unlink()
        (repo / '.env').unlink()

        built = transfer_repo.snapshot(str(repo), commit, {'roll.py': 'held for test'}, 'import',
                                       bound=100_000, count=100, working_tree=True, include_diff=True)
        diff_blob = next(b for p, _, b in built['entries'] if p == transfer_repo.DIFF_PATCH_NAME)
        diff_text = built['extra_blobs'][diff_blob].decode('utf-8')
        self.assertIn('[r]oll.py', diff_text)
        self.assertIn('+glob_name = 2', diff_text)
        self.assertNotIn('orig_roll', diff_text)
        self.assertNotIn('name: CI', diff_text)
        self.assertNotIn('SECRET=1', diff_text)

    def test_working_tree_diff_skips_gitlink_old_mode_replaced_by_regular_file(self):
        repo = self.tmp / 'gitlink_repo'
        sub = self.tmp / 'sub_repo'
        sub_commit = _init_repo(sub, {'s.txt': 'sub\n'})
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, 'init', '-q')
        _git(repo, 'config', 'user.email', 'test@example.invalid')
        _git(repo, 'config', 'user.name', 'Test User')
        (repo / 'keep.py').write_text('k = 1\n', encoding='utf-8', newline='\n')
        _git(repo, 'add', 'keep.py')
        # Record a gitlink (mode 160000) whose commit OID is absent from `repo`'s object database.
        _git(repo, 'update-index', '--add', '--cacheinfo', f'160000,{sub_commit},submod')
        _git(repo, 'commit', '-q', '-m', 'init with gitlink')
        head = _git(repo, 'rev-parse', 'HEAD')
        # Replace the gitlink in the index/working tree with a regular file and edit keep.py.
        _git(repo, 'rm', '-q', '--cached', 'submod')
        (repo / 'submod').write_text('now a regular file\n', encoding='utf-8', newline='\n')
        (repo / 'keep.py').write_text('k = 2\n', encoding='utf-8', newline='\n')
        _git(repo, 'add', 'submod')

        built = transfer_repo.snapshot(str(repo), head, {}, 'import',
                                       bound=100_000, count=100, working_tree=True, include_diff=True)
        diff_blob = next(b for p, _, b in built['entries'] if p == transfer_repo.DIFF_PATCH_NAME)
        diff_text = built['extra_blobs'][diff_blob].decode('utf-8')
        self.assertIn('+k = 2', diff_text)
        self.assertNotIn('submod', diff_text)

    def test_multi_repo_manifest_and_deferred_push_align_on_workflows_and_clean_repos(self):
        repo_a = self.tmp / 'wf_a'
        repo_b = self.tmp / 'wf_b'
        commit_a = _init_repo(repo_a, {'a.py': '1\n', '.github/workflows/a.yml': 'on: push\n'})
        commit_b = _init_repo(repo_b, {'b.py': '2\n', '.gitattributes': '* text=auto\n'})

        # 1. Clean multi-repo manifest must carry mounted prefixes for both repos and exclude workflows/.gitattributes.
        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            clean_state = workspace_transfer.read(str(repo_a), ref_workspaces=[str(repo_b)])
        clean_chosen = {'mode': 'transfer', 'working_tree': False, 'form': 'import',
                        'planned': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/clean1', 'executable': []}}
        clean_manifest = workspace_transfer.manifest(clean_state, clean_chosen, IMPORT_ABILITIES, writing=False)
        self.assertEqual(set(clean_manifest['files']), {'wf_a/a.py', 'wf_b/b.py'})
        self.assertIn('wf_a/.github/workflows/a.yml', clean_manifest['left_out'])
        self.assertIn('wf_b/.gitattributes', clean_manifest['left_out'])

        # 2. Dirty multi-repo deferred working-tree manifest must match snapshot_multi digests exactly (no false drift).
        (repo_a / 'a.py').write_text('1_dirty\n', encoding='utf-8', newline='\n')
        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            dirty_state = workspace_transfer.read(str(repo_a), ref_workspaces=[str(repo_b)])
        dirty_chosen = {'mode': 'transfer', 'working_tree': True, 'form': 'import',
                        'planned': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/dirty1', 'executable': []}}
        dirty_manifest = workspace_transfer.manifest(dirty_state, dirty_chosen, IMPORT_ABILITIES, writing=False)
        repos = [
            {'alias': dirty_state['alias'], 'workspace': dirty_state['dir'], 'commit': commit_a,
             'held_back': dirty_state['held_back'], 'working_tree': True},
            {'alias': dirty_state['ref_repos'][0]['alias'], 'workspace': dirty_state['ref_repos'][0]['dir'],
             'commit': commit_b, 'held_back': dirty_state['ref_repos'][0]['held_back'], 'working_tree': True},
        ]
        built = transfer_repo.snapshot_multi(repos, 'import', bound=10_000_000, count=500,
                                             working_tree=True, include_diff=True)
        self.assertEqual(dirty_manifest['files'], built['digests'])

    def test_multi_repo_reserves_body_before_diffs_and_handles_patch_name_or_dir_collisions(self):
        # 1. Body budget reservation: dirty repo first must not crowd out second repo's body file.
        repo_a = self.tmp / 'order_a'
        repo_b = self.tmp / 'order_b'
        commit_a = _init_repo(repo_a, {'a.py': 'x = 1\n'})
        commit_b = _init_repo(repo_b, {'b.py': 'y = 2\n'})
        (repo_a / 'a.py').write_text('x = 100\n', encoding='utf-8', newline='\n')
        repos = [
            {'alias': 'order_a', 'workspace': str(repo_a), 'commit': commit_a, 'held_back': {}, 'working_tree': True},
            {'alias': 'order_b', 'workspace': str(repo_b), 'commit': commit_b, 'held_back': {}, 'working_tree': True},
        ]
        exact_body_bytes = len(b'x = 100\n') + len(b'y = 2\n')
        built = transfer_repo.snapshot_multi(repos, 'import', bound=exact_body_bytes, count=2,
                                             working_tree=True, include_diff=True)
        paths = {p for p, _, _ in built['entries']}
        self.assertEqual(paths, {'order_a/a.py', 'order_b/b.py'})
        self.assertNotIn('diff_files', built)
        self.assertIn(f'order_a/{transfer_repo.DIFF_PATCH_NAME}', built['left_out'])

        # 2. Existing directory named `.agentcompass-diff.patch/` must not break tree_id; patch renames to `-2.patch`.
        dir_repo = self.tmp / 'dir_collision'
        commit_d = _init_repo(dir_repo, {f'{transfer_repo.DIFF_PATCH_NAME}/keep.txt': 'dir\n', 'code.py': 'v = 1\n'})
        (dir_repo / 'code.py').write_text('v = 2\n', encoding='utf-8', newline='\n')
        built_d = transfer_repo.snapshot(str(dir_repo), commit_d, {}, 'import',
                                         bound=100_000, count=100, working_tree=True, include_diff=True)
        self.assertEqual(built_d.get('diff_files'), ['.agentcompass-diff-2.patch'])
        self.assertTrue(built_d['tree'])

        # 3. section() reports actual renamed diff path when pushed (archive), and omits hint when diff was omitted.
        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            d_state = workspace_transfer.read(str(dir_repo), probe=lambda _: False)
        archive_abilities = {**IMPORT_ABILITIES, 'transfer_repository': {
            **IMPORT_ABILITIES['transfer_repository'], 'form': 'archive', 'reads_by': 'GitHub raw', 'part_bytes': 100_000,
        }}
        sec_renamed = workspace_transfer.section(
            d_state, {'mode': 'transfer', 'working_tree': True, 'form': 'archive',
                      'pushed': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j', 'tree': built_d['tree'],
                                 'parts': [], 'diff_files': ['.agentcompass-diff-2.patch']}},
            archive_abilities, writing=False,
        )
        self.assertIn('.agentcompass-diff-2.patch', sec_renamed)
        sec_omitted = workspace_transfer.section(
            d_state, {'mode': 'transfer', 'working_tree': True, 'form': 'archive',
                      'pushed': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j', 'tree': built_d['tree'],
                                 'parts': [], 'diff_files': []}},
            archive_abilities, writing=False,
        )
        self.assertNotIn(transfer_repo.DIFF_PATCH_NAME, sec_omitted)
        self.assertNotIn('.agentcompass-diff-2.patch', sec_omitted)

        # 4. Unconfirmed deferred push (planned, no pushed diff_files) must never guess `.agentcompass-diff.patch`,
        # preventing a false pointer when a real file occupies that name or the patch is omitted.
        sec_planned = workspace_transfer.section(
            d_state, {'mode': 'transfer', 'working_tree': True, 'form': 'import',
                      'planned': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j', 'executable': []}},
            IMPORT_ABILITIES, writing=False,
        )
        self.assertNotIn(transfer_repo.DIFF_PATCH_NAME, sec_planned)

    def test_deferred_resolved_preserves_ref_repos_and_local_only_passes_ref_contract(self):
        repo_a = self.tmp / 'res_a'
        repo_b = self.tmp / 'res_b'
        _init_repo(repo_a, {'a.py': '1\n'})
        _init_repo(repo_b, {'b.py': '2\n'})
        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            state = workspace_transfer.read(str(repo_a), defer=True, ref_workspaces=[str(repo_b)])
            serialized = json.loads(json.dumps(workspace_transfer.facts(state, access='read-only')))
            workspace_transfer._DEFERRED.clear()
            rebuilt = workspace_transfer.resolved(serialized)
        self.assertEqual(rebuilt.get('ref_workspaces'), ['res_b'])
        self.assertEqual(rebuilt.get('ref_workspace_dirs'), [host_placement.canonical_dir(str(repo_b))])

        # Cross-process resolved(found) fallback also preserves base_ref, has_base_diff, extra_files, and held_back.
        _git(repo_a, 'branch', '-M', 'main')
        _git(repo_a, 'checkout', '-q', '-b', 'feat-res')
        (repo_a / 'a.py').write_text('1 -> 2\n', encoding='utf-8', newline='\n')
        _git(repo_a, 'add', '-A')
        _git(repo_a, 'commit', '-q', '-m', 'branch edit')
        ext_doc = self.tmp / 'guide.md'
        ext_doc.write_text('# Guide\n', encoding='utf-8', newline='\n')
        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            st_meta = workspace_transfer.read(str(repo_a), defer=True, base_ref='main', extra_files=[str(ext_doc)])
            ser_meta = json.loads(json.dumps(workspace_transfer.facts(st_meta, access='read-only')))
            ser_meta['extra_files_held_back'] = {'.env': 'named as a credential or key file'}
            workspace_transfer._DEFERRED.clear()
            rebuilt_meta = workspace_transfer.resolved(ser_meta)
        self.assertTrue(rebuilt_meta.get('has_base_diff'))
        self.assertEqual(rebuilt_meta.get('base_ref'), 'main')
        self.assertEqual(rebuilt_meta.get('extra_files'), 1)
        self.assertGreater(rebuilt_meta.get('extra_files_bytes', 0), 0)
        self.assertEqual(rebuilt_meta.get('extra_files_held_back'), {'.env': 'named as a credential or key file'})

        # Local worker prompt (including --local-only) receives --ref-workspace paths.
        prompt, _ = roll.prepare_worker_prompt('Inspect both repos', 'parent-1', host='cli',
                                               ref_workspaces=[str(repo_b)])
        self.assertIn('Reference repositories (read-only, from `--ref-workspace`)', prompt)
        self.assertIn(str(repo_b), prompt)

    def test_guidance_and_classifier_contracts(self):
        self.assertIn('--ref-workspace', host_rules.DEFAULT_SHARED)
        self.assertIn('--workspace', host_rules.DEFAULT_SHARED)
        self.assertIn('--ref-workspace', host_rules.DEFAULT_DAEMON_APPEND)
        self.assertGreaterEqual(scorer_client.SCORE_CACHE_VERSION, 17)
        self.assertIn('--ref-workspace', scorer_client.SCORER_PROMPT)
        self.assertIn('--ref-workspace', task_intake.LOCAL_ONLY_QUESTION)
        self.assertNotIn('another local repo', scorer_client.SCORER_PROMPT)
        self.assertNotIn('another local repository', task_intake.LOCAL_ONLY_QUESTION)
        q_local_only = scorer_client.profile_questions({})['local_only']['instructions']
        self.assertNotIn('another local repo', q_local_only)
        self.assertIn('multiple local Git repositories', q_local_only)

        cases_doc = json.loads((ROOT / 'skills/agent-compass/references/classifier-cases.json').read_text(encoding='utf-8'))
        counts = Counter(c['expected_profile']['work_kind'] for c in cases_doc['calibration_cases'])
        for kind, count in counts.items():
            self.assertLessEqual(count, 5, f'{kind} exceeded 5 calibration cases')
        multi_case = next((c for c in cases_doc['calibration_cases'] if c['id'] == 'code_audit_multi_repo_dirty_l2'), None)
        self.assertIsNotNone(multi_case)
        self.assertFalse(multi_case['expected_profile']['local_only'])
        self.assertEqual(multi_case['expected_profile']['access'], 'read-only')

    def test_clean_unpushed_branch_baseline_diff_auto_and_explicit_filters_secrets_and_respects_budget(self):
        # Rule (transfer_repo.resolve_base_commit, snapshot, write_plan/push_planned): clean unpushed branch carries
        # filtered baseline commit diff (.agentcompass-base-diff.patch) for both archive (Dot) and import (Gemini Task),
        # excludes secrets/binaries, omits diff when over budget, and rejects invalid --base-ref.
        repo = self.tmp / 'branch_repo'
        base_sha = _init_repo(repo, {'app.py': 'v = 1\n', '.env': 'TOKEN=old\n', 'img.bin': b'\x00\x01'})
        _git(repo, 'branch', '-M', 'main')
        _git(repo, 'checkout', '-q', '-b', 'feature/audit')
        (repo / 'app.py').write_text('v = 2\n', encoding='utf-8', newline='\n')
        (repo / '.env').write_text('TOKEN=new\n', encoding='utf-8', newline='\n')
        (repo / 'img.bin').write_bytes(b'\x00\x02\x03')
        _git(repo, 'add', '-A')
        _git(repo, 'commit', '-q', '-m', 'feature change')
        head_sha = _git(repo, 'rev-parse', 'HEAD')

        auto_info = transfer_repo.resolve_base_commit(str(repo), head_sha)
        self.assertEqual(auto_info['base_commit'], base_sha)
        self.assertTrue(auto_info['auto'])
        explicit_info = transfer_repo.resolve_base_commit(str(repo), head_sha, base_ref=base_sha[:8])
        self.assertEqual(explicit_info['base_commit'], base_sha)
        self.assertFalse(explicit_info['auto'])
        with self.assertRaises(ValueError):
            transfer_repo.resolve_base_commit(str(repo), head_sha, base_ref='nonexistent-ref-xyz')

        built_archive = transfer_repo.snapshot(
            str(repo), head_sha, {'.env': 'named as a credential or key file', 'img.bin': 'not text'},
            'archive', bound=100_000, count=50, working_tree=False, include_diff=True, base_commit=base_sha,
        )
        self.assertIn(transfer_repo.BASE_DIFF_PATCH_NAME, built_archive.get('diff_files') or [])
        patch_entry = next(e for e in built_archive['entries'] if e[0] == transfer_repo.BASE_DIFF_PATCH_NAME)
        patch_text = built_archive['extra_blobs'][patch_entry[2]].decode('utf-8')
        self.assertIn('-v = 1', patch_text)
        self.assertIn('+v = 2', patch_text)
        self.assertNotIn('TOKEN=', patch_text)
        self.assertNotIn('img.bin', patch_text)

        # Over-budget diff is omitted into left_out without blocking body files.
        tight = transfer_repo.snapshot(
            str(repo), head_sha, {'.env': 'named as a credential or key file', 'img.bin': 'not text'},
            'import', bound=len('v = 2\n') + 5, count=50, working_tree=False, include_diff=True, base_commit=base_sha,
        )
        self.assertNotIn(transfer_repo.BASE_DIFF_PATCH_NAME, [p for p, _, _ in tight['entries']])
        self.assertIn(transfer_repo.BASE_DIFF_PATCH_NAME, tight['left_out'])

        # Deferred import plan (Gemini Task) persists base_commit and pushes the base diff patch.
        plan_path = self.tmp / 'plan.json'
        transfer_repo.write_plan(
            plan_path, str(repo), head_sha, {'.env': 'secret', 'img.bin': 'not text'}, 'owner/dot-transfer',
            IMPORT_ABILITIES['transfer_repository'], 'jobbase1', working_tree=False, include_diff=True,
            base_commit=base_sha,
        )
        with mock.patch.object(transfer_repo, '_git_push', return_value='b' * 40), \
             mock.patch.object(transfer_repo, 'remove'), mock.patch.object(transfer_repo, 'sweep'):
            pushed = transfer_repo.push_planned(plan_path, run=self._private_gh)
        self.assertIn(transfer_repo.BASE_DIFF_PATCH_NAME, pushed.get('diff_files') or [])

    def test_pushed_commit_gets_no_baseline_from_an_unrelated_remote_branch(self):
        # Rule (transfer_repo.resolve_base_commit): the nearest-remote-ancestor fallback is only for a commit no
        # remote-tracking ref contains; a pushed commit gets no baseline (so a clean public repo stays on fetch),
        # while an unpushed commit still gets its upstream baseline.
        repo = self.tmp / 'pushed_repo'
        root_sha = _init_repo(repo, {'app.py': 'v = 1\n'})
        _git(repo, 'branch', '-M', 'main')
        _git(repo, 'checkout', '-q', '-b', 'old')
        (repo / 'old.py').write_text('o = 1\n', encoding='utf-8', newline='\n')
        _git(repo, 'add', '-A')
        _git(repo, 'commit', '-q', '-m', 'old branch')
        _git(repo, 'update-ref', 'refs/remotes/origin/old', _git(repo, 'rev-parse', 'HEAD'))
        _git(repo, 'checkout', '-q', 'main')
        _git(repo, 'branch', '-q', '-D', 'old')
        (repo / 'app.py').write_text('v = 2\n', encoding='utf-8', newline='\n')
        _git(repo, 'commit', '-q', '-am', 'pushed change')
        pushed_sha = _git(repo, 'rev-parse', 'HEAD')
        _git(repo, 'update-ref', 'refs/remotes/origin/main', pushed_sha)
        self.assertNotEqual(root_sha, pushed_sha)

        self.assertIsNone(transfer_repo.resolve_base_commit(str(repo), pushed_sha))

        (repo / 'app.py').write_text('v = 3\n', encoding='utf-8', newline='\n')
        _git(repo, 'commit', '-q', '-am', 'unpushed change')
        unpushed = transfer_repo.resolve_base_commit(str(repo), _git(repo, 'rev-parse', 'HEAD'))
        self.assertEqual(unpushed['base_commit'], pushed_sha)
        self.assertTrue(unpushed['auto'])

    def test_extra_file_labels_never_carry_a_user_name_and_keep_non_ascii_names(self):
        # Rule (workspace_transfer.extra_file_labels): a file in a home directory is labelled by its name alone (no
        # user name); a non-ASCII name keeps its stem and extension and still mounts into the snapshot.
        self.assertEqual(workspace_transfer.extra_file_labels(
            ['C:/Users/alice-realname/notes.md', '/home/bob/todo.md', str(Path.home() / 'plan.md')]),
            ['notes.md', 'todo.md', 'plan.md'])
        self.assertEqual(workspace_transfer.extra_file_labels(['D:/x/项目/审查清单.md', 'D:/x/docs/说明.md']),
                         ['项目/审查清单.md', 'docs/说明.md'])

        repo = self.tmp / 'ws_unicode'
        commit = _init_repo(repo, {'main.py': 'print(1)\n'})
        ext_dir = self.tmp / '项目'
        ext_dir.mkdir()
        doc = ext_dir / '审查清单.md'
        doc.write_text('# 清单\n', encoding='utf-8', newline='\n')
        extra = workspace_transfer.read_extra_files([str(doc)])['files']
        built = transfer_repo.snapshot(str(repo), commit, {}, 'archive', bound=100_000, count=50,
                                       working_tree=False, include_diff=True, extra_files=extra)
        self.assertIn('.agentcompass-extra/项目/审查清单.md', [p for p, _, _ in built['entries']])

    def test_readonly_workspace_with_extra_files_supports_dot_and_gemini_and_exposes_attached_labels(self):
        # Rule (workspace_transfer.read_extra_files, transfer, roll.build_task, roll.files_not_sent):
        # read-only --workspace + --file attaches external reference files under .agentcompass-extra/, keeps
        # needs.file_transfer unset (never excluding gemini-app), exposes non-sensitive labels under
        # needs.attached_files to the classifier, and warns transparently on local routes.
        repo = self.tmp / 'ws_extra'
        commit = _init_repo(repo, {'main.py': 'print(1)\n'})
        ext_dir = self.tmp / 'blast-radius'
        ext_dir.mkdir()
        skill_file = ext_dir / 'SKILL.md'
        skill_file.write_text('# Blast Radius Skill\nCheck callers.\n', encoding='utf-8', newline='\n')

        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            state = workspace_transfer.read(str(repo), probe=lambda _: False, extra_files=[str(skill_file)])
        found = workspace_transfer.facts(state, access='read-only')
        chosen = workspace_transfer.transfer(IMPORT_ABILITIES, found, writing=False)
        self.assertEqual(chosen['mode'], 'transfer')
        self.assertEqual(chosen['form'], 'import')

        built = transfer_repo.snapshot(
            str(repo), commit, {}, 'import', bound=100_000, count=50, working_tree=False,
            include_diff=True, extra_files=state['extra_files'],
        )
        self.assertEqual(built.get('extra_files'), ['.agentcompass-extra/blast-radius/SKILL.md'])
        self.assertIn('.agentcompass-extra/blast-radius/SKILL.md', [p for p, _, _ in built['entries']])

        manifest = workspace_transfer.manifest(state, chosen, IMPORT_ABILITIES, writing=False)
        self.assertFalse(manifest['apply'])
        self.assertIn('.agentcompass-extra/blast-radius/SKILL.md', manifest['left_out'])

        args = argparse.Namespace(hours=0.2, task_id='t-ext', brief=None, local_only=None, workspace=str(repo),
                                  access='read-only', file=[skill_file], apply_to=None, fast=False,
                                  can_wait_hours=None, base_ref=None, _validated_ref_workspaces=())
        task = roll.build_task(args, 'Review with skill', None)
        self.assertFalse(task['needs'].get('file_transfer'))
        self.assertEqual(task['needs'].get('attached_files'), ['blast-radius/SKILL.md'])
        classifier_fields = scorer_client.scorer_task_fields(task)
        self.assertEqual(classifier_fields['needs']['attached_files'], ['blast-radius/SKILL.md'])
        self.assertNotIn('workspace', classifier_fields['needs'])

        # Transparent warning on local route; no false warning on read-only gemini-app with workspace;
        # write gemini-app with --workspace + --file produces exactly one deduplicated warning.
        local_out = roll.files_not_sent({}, args, 'claude', remote=None)
        self.assertTrue(local_out.get('warnings'))
        gem_out = roll.files_not_sent({}, args, 'gemini-app', remote={'writing': False})
        self.assertFalse(gem_out.get('warnings'))
        gem_write_out = roll.files_not_sent({}, args, 'gemini-app', remote={'writing': True})
        self.assertEqual(len(gem_write_out.get('warnings') or []), 1)
        self.assertIn('read-only', gem_write_out['warnings'][0])

    def test_readonly_baseline_diff_not_bypassed_by_packet_or_fetch_and_warns_without_transfer_repo(self):
        # Rule (workspace_transfer.read, transfer, section, said): read-only tasks with a baseline diff (auto or
        # explicit --base-ref) route through transfer instead of being silently bypassed by packet (1A) or fetch (1B)
        # for both Dot (archive) and Gemini Task (import); when no transfer repo is available, fallback explicitly
        # states the baseline diff was NOT packaged instead of dropping it silently.
        repo = self.tmp / 'small_branch'
        _init_repo(repo, {'a.py': 'x = 1\n'})
        _git(repo, 'branch', '-M', 'main')
        _git(repo, 'checkout', '-q', '-b', 'feat')
        (repo / 'a.py').write_text('x = 2\n', encoding='utf-8', newline='\n')
        _git(repo, 'add', '-A')
        _git(repo, 'commit', '-q', '-m', 'feat change')

        dot_ab = {
            'runs_on': 'Linux', 'fetches_public_repository': True, 'receives_files': True, 'packet_bytes': 45_000,
            'returns_files': True,
            'transfer_repository': {'form': 'archive', 'reads_by': 'connector', 'files_bytes': 5_000_000, 'files_count': 1000},
        }
        gem_ab = {
            'runs_on': 'Linux', 'fetches_public_repository': True, 'receives_files': True, 'packet_bytes': 2285,
            'returns_files': True,
            'transfer_repository': {'form': 'import', 'reads_by': 'import', 'files_bytes': 5_000_000, 'files_count': 1000},
        }

        # 1A: small clean unpushed branch (bytes <= packet_bytes), both auto and explicit --base-ref.
        for base_arg in (None, 'main'):
            with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
                 mock.patch.object(transfer_repo, 'visibility', return_value='private'):
                st = workspace_transfer.read(str(repo), probe=lambda _: False, base_ref=base_arg)
            found = workspace_transfer.facts(st, access='read-only')
            self.assertTrue(found.get('has_base_diff'))
            self.assertEqual(workspace_transfer.transfer(dot_ab, found, writing=False)['mode'], 'transfer')
            self.assertEqual(workspace_transfer.transfer(gem_ab, found, writing=False)['mode'], 'transfer')
            # Write tasks do not force transfer solely for baseline diff.
            self.assertEqual(workspace_transfer.transfer(dot_ab, found, writing=True)['mode'], 'packet')

        # 1B: clean public fetchable branch with explicit --base-ref routes to transfer (resolve probes reach).
        _git(repo, 'remote', 'add', 'origin', 'https://github.com/example/repo.git')
        _git(repo, 'update-ref', 'refs/remotes/origin/feat', _git(repo, 'rev-parse', 'HEAD'))
        with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
             mock.patch.object(transfer_repo, 'visibility', return_value='private'):
            st_pub = workspace_transfer.read(str(repo), probe=lambda _: True, base_ref='main')
        self.assertTrue(st_pub.get('fetch'))
        self.assertTrue(st_pub.get('transfer'))
        found_pub = workspace_transfer.facts(st_pub, access='read-only')
        self.assertEqual(workspace_transfer.transfer(dot_ab, found_pub, writing=False)['mode'], 'transfer')
        self.assertEqual(workspace_transfer.transfer(gem_ab, found_pub, writing=False)['mode'], 'transfer')

        # Without a transfer repo, fallback to packet/fetch explicitly reports baseline diff was NOT packaged.
        with mock.patch.object(transfer_repo, 'configured', return_value=None):
            st_no_xfer = workspace_transfer.read(str(repo), probe=lambda _: False, base_ref='main')
        chosen_pkt = workspace_transfer.transfer(dot_ab, workspace_transfer.facts(st_no_xfer, access='read-only'), writing=False)
        self.assertEqual(chosen_pkt['mode'], 'packet')
        sec_pkt = workspace_transfer.section(st_no_xfer, chosen_pkt, dot_ab, writing=False)
        said_pkt = ' '.join(workspace_transfer.said(st_no_xfer, chosen_pkt, dot_ab, writing=False, label='dot'))
        self.assertIn('was NOT packaged', sec_pkt)
        self.assertIn('was NOT packaged', said_pkt)

    def test_extra_file_safety_gate_refuses_secret_binary_symlink_and_writeback(self):
        # Gate rule (workspace_transfer.read_extra_files, transfer, roll.build_task, transfer_repo.push):
        # credentials, binary files, and symlinks are held back and refuse remote transfer; --apply-to cannot combine
        # with --workspace; write transfer refuses extra_files.
        repo = self.tmp / 'ws_gate'
        commit = _init_repo(repo, {'a.py': 'x = 1\n'})
        secret_file = self.tmp / '.env'
        secret_file.write_text('API_KEY=secret\n', encoding='utf-8', newline='\n')
        bin_file = self.tmp / 'blob.dat'
        bin_file.write_bytes(b'\x00\x01\x02\xff')

        for bad in (secret_file, bin_file):
            with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
                 mock.patch.object(transfer_repo, 'visibility', return_value='private'):
                st = workspace_transfer.read(str(repo), probe=lambda _: False, extra_files=[str(bad)])
            res = workspace_transfer.transfer(IMPORT_ABILITIES, workspace_transfer.facts(st, access='read-only'), writing=False)
            self.assertIn('refused', res)

        # Symlink extra file is refused by both read_extra_files (-> transfer refusal) and _attach_extra_files.
        link_file = self.tmp / 'link.md'
        link_file.write_text('# Linked\n', encoding='utf-8', newline='\n')
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(p):
            return str(p) == str(link_file) or orig_is_symlink(p)

        with mock.patch.object(Path, 'is_symlink', _fake_is_symlink):
            with mock.patch.object(transfer_repo, 'configured', return_value='owner/dot-transfer'), \
                 mock.patch.object(transfer_repo, 'visibility', return_value='private'):
                st_link = workspace_transfer.read(str(repo), probe=lambda _: False, extra_files=[str(link_file)])
            self.assertTrue(any('symbolic link' in why for why in (st_link.get('extra_files_held_back') or {}).values()))
            res_link = workspace_transfer.transfer(IMPORT_ABILITIES, workspace_transfer.facts(st_link, access='read-only'), writing=False)
            self.assertIn('refused', res_link)
            with self.assertRaisesRegex(ValueError, 'symbolic link'):
                transfer_repo._attach_extra_files(
                    [{'mount': '.agentcompass-extra/link.md', 'path': str(link_file), 'bytes': 9}],
                    [], {}, {}, 100_000, 50,
                )

        # Push time re-checks the credential name of an extra file (read time may be stale).
        with self.assertRaisesRegex(ValueError, 'named as a credential or key file'):
            transfer_repo._attach_extra_files(
                [{'mount': '.agentcompass-extra/.env', 'path': str(secret_file), 'bytes': 15}], [], {}, {}, 100_000, 50,
            )

        # --apply-to + --workspace refused up front (the --file exists, so only this rule can refuse).
        note = self.tmp / 'note.md'
        note.write_text('# Note\n', encoding='utf-8', newline='\n')
        bad_args = argparse.Namespace(hours=0.2, task_id='t-bad', brief=None, local_only=None, workspace=str(repo),
                                      access=None, file=[note], apply_to=self.tmp, fast=False,
                                      can_wait_hours=None, base_ref=None, _validated_ref_workspaces=())
        with self.assertRaisesRegex(ValueError, '--apply-to cannot be combined with --workspace'):
            roll.build_task(bad_args, 'Edit files', None)

        # Write transfer push refuses extra_files (a plain text attachment, so only this rule can refuse), pushing nothing.
        with mock.patch.object(transfer_repo, '_git_push', return_value='b' * 40) as pushed, \
             mock.patch.object(transfer_repo, 'remove'), mock.patch.object(transfer_repo, 'sweep'):
            with self.assertRaisesRegex(ValueError, 'cannot be combined with write transfers'):
                transfer_repo.push(
                    str(repo), commit, {}, 'owner/dot-transfer', IMPORT_ABILITIES['transfer_repository'], 'jobw1',
                    returns=True, extra_files=[{'mount': '.agentcompass-extra/note.md', 'path': str(note), 'bytes': 7}],
                    run=self._private_gh,
                )
            pushed.assert_not_called()

    def test_classifier_boundary_and_dead_review_helpers_removed(self):
        # Rule (scorer_client, task_intake, classifier-cases.json, workspace_transfer):
        # classifier contract distinguishes attached_files vs unattached external docs, marks host-only local MCP tools
        # and multi-branch full history as local_only, and dead review_change/review_section helpers are removed.
        self.assertGreaterEqual(scorer_client.SCORE_CACHE_VERSION, 18)
        for text in (scorer_client.SCORER_PROMPT, task_intake.LOCAL_ONLY_QUESTION,
                     scorer_client.profile_questions({})['local_only']['instructions']):
            self.assertIn('needs.attached_files', text)
            self.assertIn('MCP', text)
        cases_doc = json.loads((ROOT / 'skills/agent-compass/references/classifier-cases.json').read_text(encoding='utf-8'))
        by_id = {c['id']: c for c in cases_doc['calibration_cases']}
        self.assertTrue(by_id['code_audit_unattached_skill_and_history_l2']['expected_profile']['local_only'])
        self.assertTrue(by_id['forensics_host_mcp_and_external_doc_l2']['expected_profile']['local_only'])
        self.assertFalse(by_id['code_audit_pr_diff_l2']['expected_profile']['local_only'])
        self.assertFalse(hasattr(workspace_transfer, 'review_change'))
        self.assertFalse(hasattr(workspace_transfer, 'review_section'))


if __name__ == '__main__':
    unittest.main()
