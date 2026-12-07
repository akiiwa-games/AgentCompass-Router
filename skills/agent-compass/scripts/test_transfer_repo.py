"""A commit no stranger can fetch reaches a runner through the user's private transfer repository (owner decision
d-77b59bec9b, 2026-12-07).

Rules, each stated once: without a configured transfer repository nothing changes; work is pushed only to a repository
seen to be private that is not the project's own remote; what is pushed never holds a file workspace_transfer holds back;
a runner takes the transfer only by the form and bound it declares; a push goes to a new agentcompass/ branch, and only a
branch this mechanism recorded is ever removed, when the result is collected or by its age.
"""
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import gzip
import tempfile
import unittest
from unittest.mock import patch

import reference_provenance
import transfer_repo as tr
import workspace_transfer as wt
from test_workspace_transfer import ABLE, SMALL, git, repository

REFERENCES = Path(__file__).resolve().parents[1] / 'references'


def private(*args):
    return (0, 'true\n', '') if args[:1] == ('api',) and '--jq' in args else (0, '', '')


class Configured(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        state = self.root / 'state'
        state.mkdir()
        patcher = patch.dict(os.environ, {'ROUTER_STATE_DIR': str(state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop('DOT_TRANSFER_REPO', None)

    def configure(self, repo='owner/dot-transfer'):
        (Path(os.environ['ROUTER_STATE_DIR']) / 'dot-plugin.json').write_text(json.dumps({'transfer_repo': repo}),
                                                                              encoding='utf-8')


class WithoutASettingNothingChanges(Configured):
    def test_no_transfer_repository_is_read_and_the_rule_answers_as_before(self):
        # Rule (transfer_repo.reach): no configured repository, no reading and no fact; the work stays where it stayed,
        # and only a runner that could read one is told why it is not used.
        ws = repository(self.root / 'ws', {'a.py': 'x = 1\n'})
        self.assertIsNone(tr.reach(ws, 'c' * 40, {}, run=lambda *a: self.fail('gh asked')))
        state = wt.read(ws, probe=lambda address: False)
        facts = wt.facts(state)
        self.assertIsNone(state['transfer'])
        self.assertFalse({'transfer', 'no_transfer'} & set(facts))
        big = dict(SMALL, bytes=10 ** 7)
        self.assertIn('no transfer repository is set', wt.transfer(dict(ABLE, transfer_repository=ARCHIVE), big, True)['refused'])
        self.assertNotIn('transfer repository', wt.transfer(ABLE, big, True)['refused'])


class OnlyAPrivateSeparateRepositoryCarriesWork(Configured):
    def test_a_public_unreadable_or_own_remote_repository_is_refused(self):
        # Rule (transfer_repo.reach): pushed only to a repository GitHub says is private, never to the project's remote.
        ws = repository(self.root / 'ws', {'a.py': 'x = 1\n'})
        commit = subprocess.run(['git', '-C', ws, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        self.configure()
        self.assertIn('is public', tr.reach(ws, commit, {}, run=lambda *a: (0, 'false\n', ''))['why'])
        self.assertIn('did not say', tr.reach(ws, commit, {}, run=lambda *a: (1, '', 'HTTP 404'))['why'])
        self.assertEqual(tr.reach(ws, commit, {}, run=private)['repo'], 'owner/dot-transfer')
        git(ws, 'remote', 'add', 'origin', 'git@github.com:owner/dot-transfer.git')
        self.assertIn('remote of this workspace', tr.reach(ws, commit, {}, run=private)['why'])


class HeldBackFilesAreNeverPushed(Configured):
    def test_a_tracked_credential_or_binary_file_stays_out_and_the_tree_id_is_that_of_what_is_pushed(self):
        # Decision of this change: a commit holding a file workspace_transfer holds back (here a tracked .env and a
        # binary) is still carried, without that file, which the runner is told is held back; the tree id it checks is
        # the tree of the files pushed, as git writes it.
        ws = repository(self.root / 'ws', {'a.py': 'x = 1\n', 'tool.sh': '#!/bin/sh\n', '.env': 'TOKEN=1\n',
                                           'img.bin': b'\0\1\2', 'docs/b.md': 'b\n'})
        git(ws, 'update-index', '--chmod=+x', 'tool.sh')
        git(ws, 'commit', '-q', '-m', 'exec')
        self.configure()
        state = wt.read(ws, probe=lambda address: False, reach=lambda w, c, held: tr.reach(w, c, held, run=private))
        carried = state['transfer']
        self.assertEqual(set(state['held_back']), {'.env', 'img.bin'})
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(carried['archive']))) as tar:
            names = {m.name: m.mode for m in tar.getmembers()}
        self.assertEqual(set(names), {'a.py', 'tool.sh', 'docs/b.md', '.gitignore'})
        self.assertEqual(names['tool.sh'], 0o755)
        self.assertNotIn('.env', {p for p, _, _ in carried['entries']})
        index = str(self.root / 'index')
        env = {**os.environ, 'GIT_INDEX_FILE': index}
        subprocess.run(['git', '-C', ws, 'read-tree', 'HEAD'], env=env, check=True)
        subprocess.run(['git', '-C', ws, 'rm', '-q', '--cached', '.env', 'img.bin'], env=env, check=True)
        written = subprocess.run(['git', '-C', ws, 'write-tree'], env=env, capture_output=True, text=True).stdout.strip()
        self.assertEqual(carried['tree'], written)


ARCHIVE = {'form': 'archive', 'reads_by': 'its connector', 'part_bytes': 3000, 'archive_bytes': 5000,
           'archive_bytes_reason': 'measured'}


class ARunnerTakesTheTransferByItsDeclaration(unittest.TestCase):
    def test_the_form_and_bound_it_declares_decide_and_the_reason_is_said(self):
        # Rule (workspace_transfer.transfer): the transfer repository is read only by a runner that declares how, an
        # archive only within its declared bound, local changes only within its packet.
        found = dict(SMALL, bytes=10 ** 7, transfer={'files': 3, 'text_bytes': 4000})
        self.assertEqual(wt.transfer(dict(ABLE, transfer_repository=ARCHIVE), found, True)['mode'], 'transfer')
        over = wt.transfer(dict(ABLE, transfer_repository=dict(ARCHIVE, archive_bytes=3999)), found, True)
        self.assertIn('more than this worker is declared to read', over['refused'])
        self.assertIn('declares no way to read the transfer repository', wt.transfer(ABLE, found, True)['refused'])
        reader = dict(ABLE, returns_files=False, transfer_repository={'form': 'branch', 'reads_by': 'its connector'})
        self.assertEqual(wt.transfer(reader, dict(found, transfer={'files': 3, 'text_bytes': 10 ** 9}), False)['form'],
                         'branch')
        self.assertIn('do not fit beside it', wt.transfer(dict(ABLE, transfer_repository=ARCHIVE),
                                                          dict(found, changed_bytes=10 ** 6), True)['refused'])
        self.assertIn('private', wt.transfer(dict(ABLE, transfer_repository=ARCHIVE),
                                             dict(SMALL, bytes=10 ** 7, no_transfer='not private'), True)['refused'])

    def test_a_branch_is_for_a_reader_that_returns_no_files_and_an_archive_for_a_runner_that_returns_them(self):
        # Rule (reference_provenance._transfer_reading): the declared form matches what the launcher builds.
        accounts = json.loads((REFERENCES / 'accounts.json').read_text(encoding='utf-8'))
        holder, declared = next((m, s['workspace_access']) for m, s in accounts['models'].items()
                                if isinstance(s, dict) and (s.get('workspace_access') or {}).get('returns_files'))

        def check(reads):
            reference_provenance.validate_accounts_provenance({**accounts, 'models': {**accounts['models'], holder: {
                **accounts['models'][holder], 'workspace_access': dict(declared, transfer_repository=reads)}}})

        check(ARCHIVE)
        for broken in ({'form': 'branch', 'reads_by': 'its connector'}, dict(ARCHIVE, archive_bytes=0),
                       {k: v for k, v in ARCHIVE.items() if k != 'archive_bytes_reason'}, dict(ARCHIVE, form='bundle')):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                check(broken)


class APushHasAnEnd(Configured):
    def test_a_push_makes_a_new_recorded_branch_and_only_recorded_branches_are_removed_when_collected_or_old(self):
        # Rule (transfer_repo.push / remove / sweep / collected): a new agentcompass/ branch per job, recorded; removal
        # only of a recorded agentcompass/ branch; collection removes its branch, age removes the rest.
        reached = {'repo': 'owner/dot-transfer', 'archive': b'x' * 100, 'tree': 'e' * 40, 'entries': [], 'objects': '.'}
        pushed, asked = [], []
        fake_git = lambda repo, branch, message, rows, blobs, objects: pushed.append((repo, branch, rows)) or 'f' * 40
        run = lambda *args: asked.append(args) or (0, '', '')       # noqa: E731
        first = tr.push(reached, ARCHIVE, 'job1', 'c' * 40, now=1000, run=run, git=fake_git)
        self.assertEqual(first['branch'], 'agentcompass/job1')
        self.assertEqual([p['name'] for p in first['parts']], ['part_001.b64.txt'])
        with self.assertRaises(ValueError):
            tr.push(reached, ARCHIVE, '../main', 'c' * 40, run=run, git=fake_git)
        self.assertFalse(tr.remove('owner/dot-transfer', 'main', run=run))
        self.assertFalse(tr.remove('owner/dot-transfer', 'agentcompass/other', run=run))
        self.assertEqual(asked, [])
        tr.push(reached, ARCHIVE, 'job2', 'c' * 40, now=1000 + tr.KEEP_SECONDS, run=run, git=fake_git)
        self.assertEqual(asked, [])         # job1 is exactly KEEP_SECONDS old: kept
        # Collecting job2 removes it, and the sweep that follows (at the real time) removes job1 by its age.
        tr.collected({'transfer': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/job2'}}, run=run)
        deleted = [a[-1] for a in asked if a[:3] == ('api', '-X', 'DELETE')]
        self.assertEqual(deleted, ['repos/owner/dot-transfer/git/refs/heads/agentcompass/job2',
                                   'repos/owner/dot-transfer/git/refs/heads/agentcompass/job1'])
        self.assertEqual(json.loads(tr.pushes_file().read_text(encoding='utf-8')), [])

    def test_the_manifest_lists_no_held_back_file_and_names_the_branch_to_remove(self):
        # Rule (workspace_transfer.manifest): a returned file may replace only a file the runner was shown.
        ws = repository(self.root / 'ws', {'a.py': 'x = 1\n', '.env': 'TOKEN=1\n'})
        state = wt.read(ws, probe=lambda address: False, reach=lambda w, c, held: {'repo': 'owner/dot-transfer',
                                                                                  'files': 2, 'text_bytes': 10})
        chosen = {'mode': 'transfer', 'overlay': False, 'form': 'archive',
                  'pushed': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j'}}
        made = wt.manifest(state, chosen, ABLE, True)
        self.assertEqual(set(made['files']), {'a.py', '.gitignore'})
        self.assertEqual(made['transfer'], {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j'})


if __name__ == '__main__':
    unittest.main()
