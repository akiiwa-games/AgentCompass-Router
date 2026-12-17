"""A commit no stranger can fetch reaches a runner through the user's private transfer repository (owner decision
d-77b59bec9b, 2026-12-07).

Rules, each stated once: without a configured transfer repository nothing changes; work is pushed only to a repository
seen to be private that is not the project's own remote; what is pushed never holds a file workspace_transfer holds back;
a runner takes the transfer only by the form and bound it declares; a push goes to a new agentcompass/ branch, and only a
branch this mechanism recorded is ever removed, when the result is collected or by its age.
"""
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import gzip
import tempfile
import unittest
from unittest.mock import patch

import reference_provenance
import roll
import transfer_repo as tr
import workspace_transfer as wt
from test_workspace_transfer import ABLE, SMALL, git, repository

REFERENCES = Path(__file__).resolve().parents[1] / 'references'


def private(*args):
    return (0, 'private\n', '') if args[:1] == ('api',) and '--jq' in args else (0, '', '')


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
        self.assertIn('is public', tr.reach(ws, commit, {}, run=lambda *a: (0, 'public\n', ''))['why'])
        self.assertIn('is internal', tr.reach(ws, commit, {}, run=lambda *a: (0, 'internal\n', ''))['why'])
        self.assertIn('did not say', tr.reach(ws, commit, {}, run=lambda *a: (1, '', 'HTTP 404'))['why'])
        self.assertEqual(tr.reach(ws, commit, {}, run=private)['repo'], 'owner/dot-transfer')
        git(ws, 'remote', 'add', 'origin', 'git@github.com:owner/dot-transfer.git')
        self.assertIn('remote of this workspace', tr.reach(ws, commit, {}, run=private)['why'])

    def test_the_own_remote_guard_holds_for_any_url_form_and_refuses_when_the_remotes_cannot_be_read(self):
        # Rule (transfer_repo.own_remote, permit): a remote of the same <owner>/<name> in any form (an ssh host alias,
        # ssh on port 443) is the project's own; remotes that cannot be read refuse the push.
        over_443 = 'ssh://git@' + 'ssh.github.com:443/owner/dot-transfer.git/'    # written in two parts: it is no e-mail address
        for url in ('git@github-work:Owner/Dot-Transfer.git', over_443):
            ws = repository(self.root / str(abs(hash(url))), {'a.py': 'x = 1\n'})
            git(ws, 'remote', 'add', 'origin', url)
            with self.subTest(url=url):
                self.assertIn('remote of this workspace', tr.permit(ws, 'owner/dot-transfer', run=private))
        plain = self.root / 'not-a-repository'
        plain.mkdir()
        self.assertIn('could not be read', tr.permit(str(plain), 'owner/dot-transfer', run=private))

    def test_routing_waits_for_the_visibility_read_only_as_long_as_its_probe_and_no_answer_excludes(self):
        # Rule (transfer_repo.reach, gh_routing): routing's gh call is bounded by workspace_transfer.PROBE_SECONDS, and
        # a gh that does not answer within it leaves the transfer out with that reason.
        ws = repository(self.root / 'ws', {'a.py': 'x = 1\n'})
        commit = subprocess.run(['git', '-C', ws, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        self.configure()
        waited, real = [], subprocess.run

        def hanging(command, **kw):
            if command[0] != 'gh':
                return real(command, **kw)
            waited.append(kw['timeout'])
            raise subprocess.TimeoutExpired(command, kw['timeout'])
        with patch.object(tr.shutil, 'which', return_value='gh'), patch.object(tr.subprocess, 'run', hanging):
            why = tr.reach(ws, commit, {})['why']
        self.assertEqual(waited, [wt.PROBE_SECONDS])
        self.assertIn(f'did not answer within {wt.PROBE_SECONDS} s', why)


    def test_the_push_asks_again_and_carries_the_transfer_identity_whatever_the_environment_says(self):
        # Rule (transfer_repo.push, _git_push): the permission is asked again at the push, and nothing is built or
        # pushed when it no longer holds; the pushed commit has no parent, the files' tree and the transfer identity, also
        # with GIT_AUTHOR_* / GIT_COMMITTER_* set and a git configuration that names an author and a committer (a local
        # bare repository stands for GitHub).
        ws = repository(self.root / 'ws', {'a.txt': 'a\n'})
        commit = subprocess.run(['git', '-C', ws, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        reads = {'form': 'branch', 'reads_by': 'its connector'}
        with patch.object(tr, 'snapshot', side_effect=AssertionError('built')), self.assertRaises(PermissionError):
            tr.push(ws, commit, {}, 'owner/dot-transfer', reads, 'j0', run=lambda *a: (0, 'public\n', ''))
        bare = self.root / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(bare)], check=True)
        stranger = {'GIT_AUTHOR_NAME': 'Someone', 'GIT_AUTHOR_EMAIL': 'someone@example.invalid',
                    'GIT_COMMITTER_NAME': 'Someone', 'GIT_COMMITTER_EMAIL': 'someone@example.invalid'}
        home = self.root / 'home'
        home.mkdir()
        (home / '.gitconfig').write_text('[user]\n\tname = Real Person\n\temail = real.person@example.invalid\n'
                                         '[author]\n\tname = Real Person\n\temail = real.person@example.invalid\n'
                                         '[committer]\n\temail = real.committer@example.invalid\n', encoding='utf-8')
        stranger.update(HOME=str(home), USERPROFILE=str(home))
        with patch.object(tr, 'remote_url', return_value=str(bare)), patch.dict(os.environ, stranger):
            pushed = tr.push(ws, commit, {}, 'owner/dot-transfer', reads, 'j1', run=private)
        shown = subprocess.run(['git', '--git-dir', str(bare), 'log', '-1', '--format=%an <%ae>|%cn <%ce>|%T|%P',
                                'agentcompass/j1'], capture_output=True, text=True).stdout.strip()
        self.assertEqual(shown, 'AgentCompass transfer <transfer@agentcompass.invalid>|'
                                f'AgentCompass transfer <transfer@agentcompass.invalid>|{pushed["tree"]}|')


class HeldBackFilesAreNeverPushed(Configured):
    def test_what_never_leaves_is_read_from_the_commit_whatever_the_working_tree_holds(self):
        # Rule (workspace_transfer.entry_held_back, transfer_repo.snapshot): a file the commit holds that is named as
        # credentials, is not text, or is a link stays out of both forms, also when it is deleted in the working tree;
        # the runner is told it is held back, and the tree id is that of the files pushed, as git writes it.
        ws = repository(self.root / 'ws', {'a.txt': 'a\n', 'keep.env': 'k\n', 'tool.sh': '#!/bin/sh\n', '.env': 'T=1\n',
                                           'server.pem': 'p\n', 'sub/id_rsa': 'r\n', 'img.bin': b'\0\1\2'})
        git(ws, 'update-index', '--chmod=+x', 'tool.sh')
        git(ws, 'commit', '-q', '-m', 'exec')
        for gone in ('.env', 'server.pem', 'sub/id_rsa', 'img.bin'):
            os.remove(Path(ws) / gone)
        state = wt.read(ws, probe=lambda address: False, reach=lambda *a: None)
        self.assertFalse({'.env', 'server.pem', 'sub/id_rsa', 'img.bin'} & set(state['held_back']))
        for form in ('archive', 'branch'):
            built = tr.snapshot(ws, state['commit'], state['held_back'], form)
            self.assertEqual({p for p, _, _ in built['entries']}, {'a.txt', 'keep.env', 'tool.sh', '.gitignore'}, form)
            self.assertEqual(set(built['left_out']), {'.env', 'server.pem', 'sub/id_rsa', 'img.bin'}, form)
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(built_archive(ws, state)))) as tar:
            names = {m.name: m.mode for m in tar.getmembers()}
        self.assertEqual(set(names), {'a.txt', 'keep.env', 'tool.sh', '.gitignore'})
        self.assertEqual(names['tool.sh'], 0o755)
        index = str(self.root / 'index')
        env = {**os.environ, 'GIT_INDEX_FILE': index}
        subprocess.run(['git', '-C', ws, 'read-tree', 'HEAD'], env=env, check=True)
        subprocess.run(['git', '-C', ws, 'rm', '-q', '--cached', '.env', 'server.pem', 'sub/id_rsa', 'img.bin'], env=env,
                       check=True)
        written = subprocess.run(['git', '-C', ws, 'write-tree'], env=env, capture_output=True, text=True).stdout.strip()
        self.assertEqual(built['tree'], written)

    def test_routing_reads_no_file_and_the_bound_applies_before_any_file_is_read(self):
        # Rule (transfer_repo.reach, snapshot): routing counts names, modes and sizes only; a launch over the declared
        # bound is refused before a blob is read.
        ws = repository(self.root / 'ws', {'a.txt': 'a' * 100, 'b.txt': 'b' * 50})
        self.configure()
        commit = subprocess.run(['git', '-C', ws, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        with patch.object(tr, '_blobs', side_effect=AssertionError('a blob was read')):
            reached = tr.reach(ws, commit, {}, run=private)
            gitignore = (Path(ws) / '.gitignore').stat().st_size
            self.assertEqual((reached['files'], reached['bytes']), (3, 150 + gitignore))
            with self.assertRaises(tr.TooLarge):
                tr.snapshot(ws, commit, {}, 'archive', bound=149)


def built_archive(ws, state):
    return tr.snapshot(ws, state['commit'], state['held_back'], 'archive')['archive']


ARCHIVE = {'form': 'archive', 'reads_by': 'its connector', 'part_bytes': 3000, 'files_bytes': 5000,
           'files_bytes_reason': 'measured'}
RETURNS = {'returns_branch': 'dot-returns', 'returns_part_lines': 2, 'returns_binary': True}


class NoWorkflowRunsInTheTransferRepository(Configured):
    def test_the_branch_form_leaves_out_github_actions_workflows_and_says_so(self):
        # Rule (transfer_repo.workflows): a workflow file at its path on a pushed branch would run in the transfer
        # repository and need the workflow scope, so the branch form leaves it out and the runner is told; inside the
        # archive form's parts nothing runs, so that form keeps it.
        ws = repository(self.root / 'w', {'a.py': 'x = 1\n', '.github/workflows/ci.yml': 'on: push\n'})
        commit = subprocess.run(['git', '-C', str(ws), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                                check=True).stdout.strip()
        branch = tr.snapshot(ws, commit, {}, 'branch')
        self.assertNotIn('.github/workflows/ci.yml', [e[0] for e in branch['entries']])
        self.assertIn('.github/workflows/ci.yml', branch['left_out'])
        archive = tr.snapshot(ws, commit, {}, 'archive')
        self.assertIn('.github/workflows/ci.yml', [e[0] for e in archive['entries']])
        self.configure()
        state = wt.read(ws, probe=lambda address: False, reach=lambda w, c, h: tr.reach(w, c, h, run=private))
        told = ' '.join(wt.not_seen(state, {'mode': 'transfer', 'form': 'branch'}))
        self.assertIn('.github/workflows/ci.yml', told)
        self.assertNotIn('ci.yml', ' '.join(wt.not_seen(state, {'mode': 'transfer', 'form': 'archive'})))


class ARunnerTakesTheTransferByItsDeclaration(unittest.TestCase):
    def test_the_form_and_bound_it_declares_decide_and_the_reason_is_said(self):
        # Rule (workspace_transfer.transfer): the transfer repository is read only by a runner that declares how, an
        # archive only within its declared bound, local changes only within its packet.
        found = dict(SMALL, bytes=10 ** 7, transfer={'files': 3, 'bytes': 4000})
        self.assertEqual(wt.transfer(dict(ABLE, transfer_repository=ARCHIVE), found, True)['mode'], 'transfer')
        over = wt.transfer(dict(ABLE, transfer_repository=dict(ARCHIVE, files_bytes=3999)), found, True)
        self.assertIn('more than this worker is declared to read', over['refused'])
        self.assertIn('declares no way to read the transfer repository', wt.transfer(ABLE, found, True)['refused'])
        reader = dict(ABLE, returns_files=False, transfer_repository={'form': 'branch', 'reads_by': 'its connector'})
        self.assertEqual(wt.transfer(reader, dict(found, transfer={'files': 3, 'bytes': 10 ** 9}), False)['form'],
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
        check(dict(ARCHIVE, **RETURNS))
        for broken in ({**ARCHIVE, **RETURNS, 'returns_branch': 'main'}, dict(ARCHIVE, returns_branch='dot-returns'),
                       {'form': 'branch', 'reads_by': 'its connector'}, dict(ARCHIVE, files_bytes=0),
                       {k: v for k, v in ARCHIVE.items() if k != 'files_bytes_reason'}, dict(ARCHIVE, form='bundle')):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                check(broken)


class WhatTheRunnerWritesBackEnds(Configured):
    def test_the_returned_change_ends_with_its_branch_once_read_and_nothing_else_of_the_return_branch_is_removed(self):
        # Rule (transfer_repo.remove / remove_returns): a push for work that returns through the return branch records
        # returns/<job>; removal deletes the files under that path only, keeps them while the change is not read, and
        # the record ends when the branch and that path are both gone.
        calls = []

        def run(*args):
            calls.append(args)
            if args[:2] == ('api', '-X'):
                return 0, '', ''
            listing = [{'path': 'returns/j1/change.patch.part001.b64.txt', 'type': 'file', 'sha': '1' * 40},
                       {'path': 'returns/j1/change.patch.part002.b64.txt', 'type': 'file', 'sha': '2' * 40},
                       {'path': 'returns/other/x.txt', 'type': 'file', 'sha': '3' * 40}]
            return 0, json.dumps(listing), ''

        record = self.pushed_with_returns(run)
        calls.clear()
        self.assertTrue(tr.remove('owner/dot-transfer', 'agentcompass/j1', run=run, keep_returns=True))
        self.assertTrue(record.exists())
        self.assertFalse([c for c in calls if 'contents' in ' '.join(c)])
        tr.remove('owner/dot-transfer', 'agentcompass/j1', run=run)
        deleted = [c[3] for c in calls if c[:2] == ('api', '-X') and 'contents' in c[3]]
        self.assertEqual(deleted, ['repos/owner/dot-transfer/contents/returns/j1/change.patch.part001.b64.txt',
                                   'repos/owner/dot-transfer/contents/returns/j1/change.patch.part002.b64.txt'])
        self.assertFalse(record.exists())

    def pushed_with_returns(self, run):
        built = {'archive': b'x' * 100, 'tree': 'e' * 40, 'entries': [['a.py', '100644', 'b' * 40]], 'objects': '.',
                 'files': 1, 'bytes': 100, 'left_out': {}}
        with patch.object(tr, 'snapshot', return_value=built), patch.object(tr, 'permit', return_value=None):
            pushed = tr.push('.', 'c' * 40, {}, 'owner/dot-transfer', dict(ARCHIVE, **RETURNS), 'j1', run=run,
                             git=lambda *a: 'f' * 40, returns=True)
        self.assertEqual(pushed['returns']['path'], 'returns/j1')
        return tr._record_path('owner/dot-transfer', 'agentcompass/j1')

    def test_a_damaged_record_still_ends_what_the_runner_wrote_whatever_its_names(self):
        # Rule (transfer_repo._record_path / _returns_of, _remove_under): the return place is read from the record's
        # file name, so a damaged record still removes returns/<job>/ and ends; a name the runner gave there, of any
        # characters, is encoded in the request, so its removal succeeds and the record ends.
        calls = []

        def run(*args):
            calls.append(args)
            if args[:2] == ('api', '-X'):
                return 0, '', ''
            return 0, json.dumps([{'path': 'returns/j1/a b#?%.txt', 'type': 'file', 'sha': '1' * 40}]), ''

        record = self.pushed_with_returns(run)
        record.write_text('{damaged', encoding='utf-8')
        self.assertTrue(tr.remove('owner/dot-transfer', 'agentcompass/j1', run=run))
        deleted = [c[3] for c in calls if c[:2] == ('api', '-X') and 'contents' in c[3]]
        self.assertEqual(deleted, ['repos/owner/dot-transfer/contents/returns/j1/a%20b%23%3F%25.txt'])
        self.assertFalse(record.exists())

    def test_nothing_on_main_is_ever_removed_as_a_returned_change(self):
        # Rule (transfer_repo.remove_returns): never main, where the deletion happens too: no request, nothing left to
        # wait for.
        self.assertTrue(tr.remove_returns('owner/dot-transfer', {'branch': 'main', 'path': 'returns/j1'},
                                          run=lambda *a: self.fail(f'asked {a}')))

    def test_a_missing_return_branch_is_found_before_anything_is_pushed_and_the_user_is_told_how_to_make_it(self):
        # Rule (transfer_repo.return_branch_missing, roll.push_transfer): before the push, a return branch that does
        # not exist stops the launch with what the user does; nothing is pushed, recorded or created.
        asked = []

        def run(*args):
            asked.append(args)
            return (1, '', 'gh: Branch not found (HTTP 404)') if 'branches' in ' '.join(args) else (0, '', '')

        with patch.object(tr, 'snapshot', side_effect=AssertionError('built')), \
                patch.object(tr, 'permit', return_value=None):
            with self.assertRaises(tr.NoReturnBranch) as caught:
                tr.push('.', 'c' * 40, {}, 'owner/dot-transfer', dict(ARCHIVE, **RETURNS), 'j1', run=run,
                        git=lambda *a: self.fail('pushed'), returns=True)
        self.assertIn('git/refs -f ref=refs/heads/dot-returns', str(caught.exception))
        self.assertEqual([a for a in asked if '-X' in a or '-f' in a], [])
        self.assertFalse(tr.pushes_dir().exists() and any(tr.pushes_dir().iterdir()))
        remote = {'state': {'dir': '.', 'commit': 'c' * 40, 'held_back': {}, 'transfer': {'repo': 'owner/dot-transfer'}},
                  'abilities': {'transfer_repository': dict(ARCHIVE, **RETURNS)}, 'writing': True}
        with patch.object(roll.transfer_repo, 'push', side_effect=tr.NoReturnBranch('why')), \
                patch.object(roll.public_data, 'effect'):
            said = roll.push_transfer({}, remote, 'dot')
        self.assertEqual(said['error'], 'return_branch_missing')

    def test_a_change_returning_by_the_return_branch_is_asked_for_there_and_not_as_file_blocks(self):
        # Rule (workspace_transfer.section / return_lines, roll.dot): work through the transfer repository that changes
        # the workspace, on a runner with a return branch, is told to write one patch there and to report the tree;
        # no file blocks are asked for; the manifest carries what its change is applied to.
        ws = repository(self.root / 'w', {'a.py': 'x = 1\n'})
        state = wt.read(ws, probe=lambda address: False, reach=lambda *a: {'repo': 'owner/dot-transfer', 'files': 2,
                                                                           'bytes': 10, 'left_out': {}, 'workflows': {}})
        reads = dict(ARCHIVE, **RETURNS)
        pushed = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j', 'commit': 'f' * 40, 'tree': 'e' * 40,
                  'form': 'archive', 'files': 2, 'bytes': 10, 'left_out': {}, 'parts': [],
                  'entries': [['a.py', '100644', 'b' * 40]], 'returns': tr.returns_place(reads, 'j')}
        remote = {'state': state, 'writing': True, 'label': 'a runner',
                  'abilities': dict(ABLE, returns_files=True, transfer_repository=reads),
                  'chosen': {'mode': 'transfer', 'overlay': False, 'form': 'archive'}}
        prompt = self.root / 'p.md'
        prompt.write_text('x\n', encoding='utf-8')
        ran = []
        args = argparse.Namespace(file=[], apply_to=None, title='t', brief=None)
        done = argparse.Namespace(stderr='task_id=task_1\n', returncode=0)
        with patch.object(roll.transfer_repo, 'push', return_value=pushed) as pushing, \
                patch.object(roll.subprocess, 'run', side_effect=lambda command, **kw: ran.append(command) or done), \
                patch.object(roll, 'WORKSPACE_TRANSFERS_DIR', self.root / 'wt'):
            result, _ = roll.dot(args, {}, prompt, decision={'decision_id': 'd-1'}, remote=remote)
        self.assertTrue(pushing.call_args.kwargs['returns'])
        told = prompt.read_text(encoding='utf-8')
        self.assertIn('RESULT TREE', told)
        self.assertIn('`returns/j/` on branch `dot-returns`', told)
        self.assertNotIn('--expect-files', ran[0])
        manifest = json.loads(Path(result['remote_workspace']['manifest']).read_text(encoding='utf-8'))
        self.assertEqual(manifest['transfer']['returns']['branch'], 'dot-returns')
        self.assertEqual(manifest['transfer']['entries'], pushed['entries'])


class APushHasAnEnd(Configured):
    def test_a_push_makes_a_new_recorded_branch_and_only_recorded_branches_are_removed_when_collected_or_old(self):
        # Rule (transfer_repo.push / remove / sweep / collected): a new agentcompass/ branch per job, recorded; removal
        # only of a recorded agentcompass/ branch; collection removes its branch, age removes the rest.
        built = {'archive': b'x' * 100, 'tree': 'e' * 40, 'entries': [], 'objects': '.', 'files': 1, 'bytes': 100,
                 'left_out': {}}

        def push(job, **kw):
            with patch.object(tr, 'snapshot', return_value=built), patch.object(tr, 'permit', return_value=None):
                return tr.push('.', 'c' * 40, {}, 'owner/dot-transfer', ARCHIVE, job, run=run, git=fake_git, **kw)

        pushed, asked = [], []
        fake_git = lambda repo, branch, message, rows, blobs, objects: pushed.append((repo, branch, rows)) or 'f' * 40
        run = lambda *args: asked.append(args) or (0, '', '')       # noqa: E731
        first = push('job1', now=1000)
        self.assertEqual(first['branch'], 'agentcompass/job1')
        self.assertEqual([p['name'] for p in first['parts']], ['part_001.b64.txt'])
        with self.assertRaises(ValueError):
            push('../main')
        self.assertFalse(tr.remove('owner/dot-transfer', 'main', run=run))
        self.assertFalse(tr.remove('owner/dot-transfer', 'agentcompass/other', run=run))
        self.assertEqual(asked, [])
        push('job2', now=1000 + tr.KEEP_SECONDS)
        self.assertEqual(asked, [])         # job1 is exactly KEEP_SECONDS old: kept
        # Collecting job2 removes it, and the sweep that follows (at the real time) removes job1 by its age.
        tr.collected({'transfer': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/job2'}}, run=run)
        deleted = [a[-1] for a in asked if a[:3] == ('api', '-X', 'DELETE')]
        self.assertEqual(deleted, ['repos/owner/dot-transfer/git/refs/heads/agentcompass/job2',
                                   'repos/owner/dot-transfer/git/refs/heads/agentcompass/job1'])
        self.assertEqual(list(tr.pushes_dir().glob('*.json')), [])

    def test_the_intent_is_recorded_before_the_push_and_ends_only_when_the_branch_is_gone(self):
        # Rule (transfer_repo.push / remove / _records): the record is written before the push, and without it nothing
        # is pushed; a refused push ends its record once the branch is answered gone (404 is gone); a damaged record is
        # still known by its file name and removed by its file's age.
        built = {'archive': b'x' * 100, 'tree': 'e' * 40, 'entries': [], 'objects': '.', 'files': 1, 'bytes': 100,
                 'left_out': {}}
        records = lambda: sorted(r.name for r in tr.pushes_dir().glob('*.json'))      # noqa: E731
        gone = lambda *args: (1, '', 'gh: Not Found (HTTP 404)')      # noqa: E731
        seen = []

        def refused(*args):
            seen.append(records())
            raise OSError('push rejected')

        with patch.object(tr, 'snapshot', return_value=built), patch.object(tr, 'permit', return_value=None), self.assertRaises(OSError):
            tr.push('.', 'c' * 40, {}, 'owner/dot-transfer', ARCHIVE, 'j1', run=gone, git=refused)
        self.assertEqual(seen, [['owner~dot-transfer~j1.json']])
        self.assertEqual(records(), [])
        tr.pushes_dir().rmdir()
        tr.pushes_dir().write_text('a file where the records go', encoding='utf-8')
        with patch.object(tr, 'snapshot', return_value=built), patch.object(tr, 'permit', return_value=None), self.assertRaises(OSError):
            tr.push('.', 'c' * 40, {}, 'owner/dot-transfer', ARCHIVE, 'j2', run=gone,
                    git=lambda *args: self.fail('pushed without a record'))
        tr.pushes_dir().unlink()
        tr.pushes_dir().mkdir()
        damaged = tr.pushes_dir() / 'owner~dot-transfer~old.json'
        damaged.write_text('{not json', encoding='utf-8')
        os.utime(damaged, (1000, 1000))
        self.assertEqual(tr.sweep(now=1001 + tr.KEEP_SECONDS, run=gone), ['agentcompass/old'])
        self.assertEqual(records(), [])

    def test_the_manifest_lists_no_held_back_file_and_names_the_branch_to_remove(self):
        # Rule (workspace_transfer.manifest): a returned file may replace only a file the runner was shown.
        ws = repository(self.root / 'ws', {'a.py': 'x = 1\n', '.env': 'TOKEN=1\n'})
        state = wt.read(ws, probe=lambda address: False, reach=lambda w, c, held: {'repo': 'owner/dot-transfer',
                                                                                  'files': 2, 'bytes': 10})
        chosen = {'mode': 'transfer', 'overlay': False, 'form': 'archive',
                  'pushed': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j', 'tree': 'e' * 40}}
        made = wt.manifest(state, chosen, ABLE, True)
        self.assertEqual(set(made['files']), {'a.py', '.gitignore'})
        self.assertEqual(made['transfer'], {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j',
                                             'tree': 'e' * 40})



class ABranchIsPushedOnlyForALaunchThatHappens(Configured):
    def remote(self, writing=True):
        ws = repository(self.root / f'ws{writing}', {'a.py': 'x = 1\n'})
        state = wt.read(ws, probe=lambda address: False, reach=lambda *a: {'repo': 'owner/dot-transfer', 'files': 2,
                                                                           'bytes': 10, 'left_out': {}, 'workflows': {}})
        return {'state': state, 'writing': writing, 'label': 'a runner',
                'abilities': dict(ABLE, returns_files=writing, transfer_repository=ARCHIVE if writing else
                                  {'form': 'branch', 'reads_by': 'its connector'}),
                'chosen': {'mode': 'transfer', 'overlay': False, 'form': 'archive' if writing else 'branch'}}

    def test_nothing_is_pushed_before_a_local_refusal_and_a_launch_that_does_not_happen_removes_its_branch(self):
        # Rule (roll.dot, roll.consult): the push follows the workspace claim, and every way out between the push and a
        # seen launch removes the branch; a consultation's push happens in its own command, so roll pushes nothing.
        args = argparse.Namespace(file=[], apply_to=None, title='t', brief=None)
        remote = self.remote()
        prompt = self.root / 'p.md'
        prompt.write_text('x\n', encoding='utf-8')
        busy = roll.registry.WorkspaceBusy(remote['state']['dir'], [])
        with patch.object(roll.registry, 'claim_external_workspace', side_effect=busy), \
                patch.object(roll.transfer_repo, 'push', side_effect=AssertionError('pushed')):
            blocked, _ = roll.dot(args, {}, prompt, decision={'decision_id': 'd-1'}, remote=remote)
        self.assertEqual(blocked['error'], 'workspace_has_active_writer')
        remote = dict(remote, chosen=dict(remote['chosen']))
        pushed = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j', 'commit': 'f' * 40, 'tree': 'e' * 40,
                  'form': 'archive', 'files': 2, 'bytes': 10, 'left_out': {}, 'parts': []}
        with patch.object(roll.registry, 'claim_external_workspace', return_value={'workspace': 'w'}), \
                patch.object(roll.registry, 'release_external_claim') as released, \
                patch.object(roll.transfer_repo, 'push', return_value=pushed), \
                patch.object(roll.transfer_repo, 'remove') as removed, \
                patch.object(roll.workspace_transfer, 'write_plan', side_effect=OSError('disk full')), \
                self.assertRaises(OSError):
            roll.dot(args, {}, prompt, decision={'decision_id': 'd-2'}, remote=remote)
        removed.assert_called_once_with('owner/dot-transfer', 'agentcompass/j')
        released.assert_called_once()
        reader = self.remote(writing=False)
        with patch.object(roll.transfer_repo, 'push', side_effect=AssertionError('pushed')), \
                patch.object(roll, 'WORKSPACE_TRANSFERS_DIR', self.root / 'wt'), \
                patch.object(roll.registry, 'consult_folder', return_value=self.root / 'answer'):
            out, _ = roll.consult(args, {}, prompt, remote=reader)
        argv = out['next_argv']
        plan = json.loads(Path(argv[argv.index('--transfer-plan') + 1]).read_text(encoding='utf-8'))
        self.assertIn(tr.BRANCH_PREFIX + plan['job'], prompt.read_text(encoding='utf-8'))
        # A dry run says what the launch would push, where and in which form, and pushes nothing (roll.dry_run_answer).
        dry = argparse.Namespace(_workspace_state=remote['state'], access='write')
        bundle = {'provider': 'dot', 'account': 'dot', 'model': 'dot'}
        declared = {'workspace_access': dict(ABLE, packet_bytes=1, returns_files=True, transfer_repository=ARCHIVE)}
        with patch.object(roll.transfer_repo, 'push', side_effect=AssertionError('pushed')), \
                patch.object(roll.account_fleet, 'model_spec', return_value=declared):
            shown = roll.dry_run_answer({}, dry, {'selected_bundle': bundle}, remote['state']['dir'])['remote_workspace']
        self.assertEqual((shown['mode'], shown['form'], shown['repo']), ('transfer', 'archive', 'owner/dot-transfer'))
        self.assertEqual(roll.compact({'remote_workspace': shown}, 'dry_run', None)['remote_workspace'], shown)
        # A surface whose launcher pushes nothing (host_placement.TRANSFER_REPOSITORY_SURFACES) takes no transfer.
        with patch.object(roll.host_placement, 'TRANSFER_REPOSITORY_SURFACES', ('chatgpt-web',)):
            self.assertFalse(roll.host_placement.place('dot', 'D:/work/repo', transfer={'mode': 'transfer'})['ok'])
            self.assertTrue(roll.host_placement.place('chatgpt-web', 'D:/work/repo', transfer={'mode': 'transfer'})['ok'])



IMPORT = {'form': 'import', 'reads_by': 'its app', 'files_bytes': 5000, 'files_bytes_reason': 'measured',
          'files_count': 3, 'files_count_reason': 'documented'}


class TheImportFormGivesTheRunnerTheFilesByteForByte(Configured):
    def test_the_import_form_leaves_out_gitattributes_and_workflows_and_says_so(self):
        # Rule (transfer_repo.form_left_out): GitHub builds the archive an import hands over by the branch's
        # .gitattributes (export-ignore, export-subst, line endings), and a workflow would run in the transfer repository,
        # so the import form pushes neither and the runner is told; the files it pushes reach the runner byte for byte.
        ws = repository(self.root / 'w', {'a.py': 'x = 1\n', 'sub/.gitattributes': '* export-ignore\n',
                                          '.github/workflows/ci.yml': 'on: push\n'})
        commit = subprocess.run(['git', '-C', str(ws), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                                check=True).stdout.strip()
        built = tr.snapshot(ws, commit, {}, 'import')
        self.assertEqual(sorted(e[0] for e in built['entries']), ['.gitignore', 'a.py'])
        self.assertEqual(set(built['left_out']), {'sub/.gitattributes', '.github/workflows/ci.yml'})
        self.assertIn('sub/.gitattributes', [e[0] for e in tr.snapshot(ws, commit, {}, 'branch')['entries']])
        self.configure()
        state = wt.read(ws, probe=lambda address: False, reach=lambda w, c, h: tr.reach(w, c, h, run=private))
        told = ' '.join(wt.not_seen(state, {'mode': 'transfer', 'form': 'import'}))
        self.assertIn('sub/.gitattributes', told)
        self.assertIn('ci.yml', told)


class AnImportIsTakenByItsDeclaration(unittest.TestCase):
    def test_an_import_is_taken_only_within_its_declared_bytes_and_files_and_the_reason_is_said(self):
        # Rule (workspace_transfer.transfer): the bound an import declares (files_bytes, files_count) keeps a larger
        # commit here, with the declared reason said.
        found = dict(SMALL, bytes=10 ** 7, transfer={'files': 3, 'bytes': 5000})
        self.assertEqual(wt.transfer(dict(ABLE, transfer_repository=IMPORT), found, True)['form'], 'import')
        for over, reason in (({'files': 3, 'bytes': 5001}, 'measured'), ({'files': 4, 'bytes': 10}, 'documented')):
            refused = wt.transfer(dict(ABLE, transfer_repository=IMPORT), dict(found, transfer=over), True)['refused']
            self.assertIn('more than this worker is declared to read', refused)
            self.assertIn(reason, refused)

    def test_an_import_declares_its_byte_bound_and_any_file_bound_with_their_reasons(self):
        # Rule (reference_provenance._transfer_reading): form import names its bounds with a reason each.
        accounts = json.loads((REFERENCES / 'accounts.json').read_text(encoding='utf-8'))
        holder, declared = next((m, s['workspace_access']) for m, s in accounts['models'].items()
                                if isinstance(s, dict) and (s.get('workspace_access') or {}).get('returns_files'))

        def check(reads):
            reference_provenance.validate_accounts_provenance({**accounts, 'models': {**accounts['models'], holder: {
                **accounts['models'][holder], 'workspace_access': dict(declared, transfer_repository=reads)}}})

        check(IMPORT)
        check({k: v for k, v in IMPORT.items() if not k.startswith('files_count')})
        for broken in ({k: v for k, v in IMPORT.items() if k != 'files_bytes'}, dict(IMPORT, files_count=0),
                       {k: v for k, v in IMPORT.items() if k != 'files_count_reason'}, dict(IMPORT, part_bytes=3)):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                check(broken)


class AReturnIsTakenOnlyAgainstTheTreeOfWhatWasPushed(Configured):
    def test_the_import_runner_is_never_told_the_tree_and_a_manifest_without_the_pushed_tree_takes_no_reply(self):
        # Rule (workspace_transfer.import_lines, record_push; run_dot_task.apply_workspace_reply): the runner rebuilds the
        # tree from what it received and is not told it, so a reply that carries it shows it read the files; until the
        # push is recorded in the manifest there is no tree to check, and no reply is taken.
        ws = repository(self.root / 'w', {'a.py': 'x = 1\n', 'run.sh': 'echo\n'})
        self.configure()
        state = wt.read(ws, probe=lambda address: False, reach=lambda w, c, h: tr.reach(w, c, h, run=private))
        chosen = {'mode': 'transfer', 'form': 'import', 'overlay': False,
                  'planned': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j1', 'executable': ['run.sh']}}
        tree = tr.snapshot(ws, state['commit'], {}, 'import')['tree']
        told = wt.section(state, chosen, dict(ABLE, transfer_repository=IMPORT), True)
        self.assertNotIn(tree, told)
        self.assertIn('TRANSFER TREE', told)
        self.assertIn('--chmod=+x -- run.sh', told)
        _, manifest = wt.write_plan(self.root / 'plan', state, chosen, dict(ABLE, transfer_repository=IMPORT), True)
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'dot-subagent' / 'scripts'))
        import run_dot_task
        reply = f'TRANSFER TREE {tree}\n'
        self.assertEqual(run_dot_task.apply_workspace_reply(reply, manifest), run_dot_task.EXIT_FAILED)
        recorded = wt.record_push(manifest, {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j1', 'tree': tree,
                                             'left_out': {'a.py': 'not text'}})
        self.assertEqual((recorded['transfer']['tree'], 'a.py' in recorded['files']), (tree, False))
        self.assertEqual(run_dot_task.apply_workspace_reply('no tree here\n', manifest), run_dot_task.EXIT_FAILED)


DOT_SCRIPTS = Path(__file__).resolve().parents[2] / 'dot-subagent' / 'scripts'


class TheFormDecidesWhatLeavesOnce(Configured):
    def test_the_count_the_overlay_what_the_runner_is_told_the_manifest_and_the_push_record_read_one_set(self):
        # Rule (workspace_transfer.form_set): the paths a form leaves out are decided once, and the declared count, the
        # packet of local changes, what the runner is told, the manifest and the recorded push all read that set; a file
        # that rode the packet stays one the runner saw.
        ws = repository(self.root / 'w', {'a.py': 'x = 1\n', '.gitattributes': '* text\n', 'b.txt': 'b\n'})
        root = Path(ws)
        (root / '.gitattributes').write_text('* -text\n', encoding='utf-8')
        (root / 'b.txt').write_text('bb\n', encoding='utf-8')
        self.configure()
        state = wt.read(ws, probe=lambda address: False, reach=lambda w, c, h: tr.reach(w, c, h, run=private))
        abilities = dict(ABLE, packet_bytes=150, transfer_repository=dict(IMPORT, files_count=3))
        chosen = wt.transfer(abilities, wt.facts(state), True)
        self.assertEqual(chosen, {'mode': 'transfer', 'overlay': True, 'form': 'import'})
        self.assertEqual(wt.packet(state, chosen), ['b.txt'])
        told = ' '.join(wt.not_seen(state, chosen))
        self.assertIn('.gitattributes', told)
        self.assertNotIn('b.txt', told)
        chosen['planned'] = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j1', 'executable': []}
        _, manifest = wt.write_plan(self.root / 'plan', state, chosen, abilities, True)
        doc = json.loads(manifest.read_text(encoding='utf-8'))
        self.assertNotIn('.gitattributes', doc['files'])
        self.assertIn('.gitattributes', doc['left_out'])
        recorded = wt.record_push(manifest, {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j1', 'tree': 'f' * 40,
                                             'left_out': {'b.txt': 'not text', 'a.py': 'not text'}})
        self.assertEqual(('b.txt' in recorded['files'], 'a.py' in recorded['files']), (True, False))
        self.assertIn('a.py', recorded['left_out'])

    def test_a_reply_writes_no_path_that_was_left_out(self):
        # Rule (unpack_files.apply): a path the manifest says was left out of what the runner was given is not written
        # from its reply, also where no file of that name exists here.
        import hashlib
        sys.path.insert(0, str(DOT_SCRIPTS))
        import unpack_files
        ws = repository(self.root / 'w', {'a.py': 'x = 1\n'})
        reply = f"=== FILE: notes.txt sha256={hashlib.sha256(b'n' + bytes([10])).hexdigest()} ===\nn\n=== END FILE ===\n"
        manifest = {'root': str(ws), 'apply': True, 'files': {}, 'left_out': ['notes.txt']}
        self.assertEqual(unpack_files.apply(reply, manifest), [('notes.txt', 'left_out')])
        self.assertFalse((Path(ws) / 'notes.txt').exists())


class TheImportTreeIsComputedAndReportedOnce(Configured):
    def test_nothing_given_holds_the_tree_and_a_reply_is_taken_only_with_one_matching_tree_line(self):
        # Rule (transfer_repo.push, workspace_transfer.import_lines, run_dot_task.apply_workspace_reply): for the import
        # form nothing the runner is given holds the tree (the pushed commit's message neither), the executable paths
        # reach its shell as one word each, and a reply is taken only with exactly one `TRANSFER TREE <tree>` line equal
        # to the pushed tree, not for the tree appearing elsewhere.
        built = {'archive': None, 'tree': 'e' * 40, 'entries': [], 'objects': '.', 'files': 1, 'bytes': 1, 'left_out': {}}
        messages = []
        with patch.object(tr, 'snapshot', return_value=built), patch.object(tr, 'permit', return_value=None):
            tr.push('.', 'c' * 40, {}, 'owner/dot-transfer', IMPORT, 'j1', run=lambda *a: (0, '', ''),
                    git=lambda repo, branch, message, *rest: messages.append(message) or 'f' * 40)
        self.assertNotIn('e' * 40, messages[0])
        planned = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j1', 'executable': ['bin/run me.sh']}
        told = ' '.join(wt.import_lines({'commit': 'c' * 40}, planned, IMPORT))
        self.assertIn("--chmod=+x -- 'bin/run me.sh'", told)
        sys.path.insert(0, str(DOT_SCRIPTS))
        import run_dot_task
        manifest = self.root / 'manifest.json'
        tree = 'e' * 40
        manifest.write_text(json.dumps({'root': str(self.root), 'apply': False, 'files': {}, 'commit': 'c' * 40,
                                        'transfer': {'repo': 'o/t', 'branch': 'b', 'tree': tree, 'form': 'import'}}),
                            encoding='utf-8')
        for reply, taken in ((f'TRANSFER TREE {tree}\nVerified on: Linux\n', True),
                             (f'`TRANSFER TREE {tree}`\n', True),
                             (f'The tree should be {tree}, I could not run git.\n', False),
                             (f'TRANSFER TREE {tree}\nTRANSFER TREE {"d" * 40}\n', False),
                             (f'TRANSFER TREE {"d" * 40}\n', False)):
            with self.subTest(reply=reply):
                self.assertEqual(run_dot_task.apply_workspace_reply(reply, manifest) == run_dot_task.EXIT_OK, taken)


class TransferRepoPersistenceAndAutoDiscovery(Configured):
    def test_legacy_config_is_read_migrated_and_explicit_clear_blocks_fallback_and_auto_claim(self):
        # Rule (transfer_repo.configured_source, save_configured, ensure_configured): a legacy transfer_repo in
        # dot-plugin.json is read seamlessly without writing; ensure_configured migrates it to transfer-repo.json;
        # saving empty records an explicit clear that neither falls back to legacy nor triggers gh auto-claim.
        self.configure('owner/dot-transfer')
        self.assertEqual(tr.configured_source(), ('owner/dot-transfer', 'legacy'))
        self.assertFalse(tr.config_path().exists())

        migrated = tr.ensure_configured(run=lambda *a: self.fail('gh must not run for legacy migration'), allow_network=False)
        self.assertEqual(migrated, {'action': 'migrated', 'repo': 'owner/dot-transfer', 'source': 'config'})
        self.assertEqual(tr.configured_source(), ('owner/dot-transfer', 'config'))
        self.assertEqual(json.loads(tr.config_path().read_text(encoding='utf-8'))['transfer_repo'], 'owner/dot-transfer')

        tr.save_configured('')
        self.assertEqual(tr.configured_source(), (None, 'cleared'))
        self.assertIsNone(tr.configured())
        cleared = tr.ensure_configured(run=lambda *a: self.fail('gh must not run when explicitly cleared'))
        self.assertEqual(cleared, {'action': 'cleared', 'repo': None, 'source': 'cleared'})

    def test_auto_discover_claims_only_a_unique_separate_private_transfer_repo(self):
        # Rule (transfer_repo.discover_private_repo, ensure_configured): only a unique private (not public/internal,
        # not a workspace own remote) dot-transfer/agentcompass-transfer repository is claimed; ambiguous, public,
        # internal, own-remote, or unauthenticated gh states never claim or write transfer-repo.json.
        ws = repository(self.root / 'ws', {'a.py': 'x = 1\n'})
        git(ws, 'remote', 'add', 'origin', 'https://github.com/owner/own-transfer.git')

        # 1. Public, internal, missing visibility, mismatched nameWithOwner, and unrelated private repos are rejected.
        bad_payload = json.dumps([
            {'nameWithOwner': 'owner/dot-transfer', 'name': 'dot-transfer', 'isPrivate': False, 'visibility': 'PUBLIC'},
            {'nameWithOwner': 'org/agentcompass-transfer', 'name': 'agentcompass-transfer', 'isPrivate': True, 'visibility': 'INTERNAL'},
            {'nameWithOwner': 'owner/dot-transfer', 'name': 'dot-transfer', 'isPrivate': True},
            {'nameWithOwner': 'owner/other-repo', 'name': 'dot-transfer', 'isPrivate': True, 'visibility': 'PRIVATE'},
            {'nameWithOwner': 'owner/other-private', 'name': 'other-private', 'isPrivate': True, 'visibility': 'PRIVATE'},
        ])
        res = tr.ensure_configured(run=lambda *a: (0, bad_payload, ''), workspaces=(ws,))
        self.assertEqual(res['action'], 'not_found')
        self.assertFalse(tr.config_path().exists())

        # 1b. Truncated listing (>= AUTO_DISCOVER_LIMIT) refuses to claim because uniqueness is not proven.
        truncated_items = [
            {'nameWithOwner': 'owner/dot-transfer', 'name': 'dot-transfer', 'isPrivate': True, 'visibility': 'PRIVATE'},
            *[{'nameWithOwner': f'owner/repo-{i}', 'name': f'repo-{i}', 'isPrivate': True, 'visibility': 'PRIVATE'}
              for i in range(tr.AUTO_DISCOVER_LIMIT - 1)],
        ]
        res = tr.ensure_configured(run=lambda *a: (0, json.dumps(truncated_items), ''), workspaces=(ws,))
        self.assertEqual(res['action'], 'truncated')
        self.assertFalse(tr.config_path().exists())

        # 2. Ambiguous candidates (two matching private repos) are not auto-claimed.
        ambiguous_payload = json.dumps([
            {'nameWithOwner': 'owner/dot-transfer', 'name': 'dot-transfer', 'isPrivate': True, 'visibility': 'PRIVATE'},
            {'nameWithOwner': 'owner/agentcompass-transfer', 'name': 'agentcompass-transfer', 'isPrivate': True, 'visibility': 'PRIVATE'},
        ])
        res = tr.ensure_configured(run=lambda *a: (0, ambiguous_payload, ''), workspaces=(ws,))
        self.assertEqual(res['action'], 'ambiguous')
        self.assertEqual(len(res['candidates']), 2)
        self.assertFalse(tr.config_path().exists())

        # 3. Unauthenticated or missing gh does not claim, write, or leak raw stderr text.
        res = tr.ensure_configured(run=lambda *a: (4, '', 'gh auth login needed for secret-user@example.com'))
        self.assertEqual(res['action'], 'gh_unauthenticated')
        self.assertNotIn('secret-user', str(res.get('detail') or ''))
        res = tr.ensure_configured(run=lambda *a: (127, '', 'gh is not installed'))
        self.assertEqual(res['action'], 'gh_unavailable')
        self.assertFalse(tr.config_path().exists())

        # 4. Candidate matching a workspace remote (even passed via a subdirectory) is excluded.
        own_ws = repository(self.root / 'own_ws', {'sub/a.py': 'x = 1\n'})
        git(own_ws, 'remote', 'add', 'origin', 'git@github.com:owner/dot-transfer.git')
        unique_payload = json.dumps([
            {'nameWithOwner': 'owner/dot-transfer', 'name': 'dot-transfer', 'isPrivate': True, 'visibility': 'PRIVATE'},
        ])
        res = tr.ensure_configured(run=lambda *a: (0, unique_payload, ''), workspaces=(Path(own_ws) / 'sub',))
        self.assertEqual(res['action'], 'not_found')
        self.assertFalse(tr.config_path().exists())

        # 5. Unique private separate transfer repo is claimed and persisted.
        res = tr.ensure_configured(run=lambda *a: (0, unique_payload, ''), workspaces=(ws,))
        self.assertEqual(res['action'], 'claimed')
        self.assertEqual(res['repo'], 'owner/dot-transfer')
        self.assertEqual(tr.configured_source(), ('owner/dot-transfer', 'config'))

    def test_toctou_user_save_or_clear_during_discovery_is_never_overwritten(self):
        # Rule (transfer_repo._write_configured_if_source): a user save or explicit clear that happens while gh is
        # being queried must never be overwritten when ensure_configured finishes.
        unique_payload = json.dumps([
            {'nameWithOwner': 'owner/dot-transfer', 'name': 'dot-transfer', 'isPrivate': True, 'visibility': 'PRIVATE'},
        ])

        def user_clears_mid_probe(*args):
            tr.save_configured('')
            return (0, unique_payload, '')

        res = tr.ensure_configured(run=user_clears_mid_probe, workspaces=())
        self.assertEqual(res['action'], 'cleared')
        self.assertEqual(tr.configured_source(), (None, 'cleared'))

        tr.config_path().unlink()

        def user_sets_custom_mid_probe(*args):
            tr.save_configured('owner/custom-transfer')
            return (0, unique_payload, '')

        res = tr.ensure_configured(run=user_sets_custom_mid_probe, workspaces=())
        self.assertEqual(res['action'], 'configured')
        self.assertEqual(tr.configured_source(), ('owner/custom-transfer', 'config'))

    def test_maintain_reserves_cooldown_before_network_and_skips_once_configured(self):
        # Rule (transfer_repo.maintain): background collector ticks reserve the probe cooldown under lock before
        # running gh so concurrent calls do not double-probe, and make zero gh calls once configured.
        calls = []
        nested = []

        def fake_gh(*args):
            calls.append(args)
            if len(calls) == 1:
                nested.append(tr.maintain(run=fake_gh, workspaces=(), now=1001.0, cooldown=3600))
            return (0, '[]', '')

        r1 = tr.maintain(run=fake_gh, workspaces=(), now=1000.0, cooldown=3600)
        r2 = tr.maintain(run=fake_gh, workspaces=(), now=1500.0, cooldown=3600)
        self.assertEqual(r1['action'], 'not_found')
        self.assertEqual(nested[0]['action'], 'cooldown')
        self.assertEqual(r2['action'], 'cooldown')
        self.assertEqual(len(calls), 1)

        tr.save_configured('owner/dot-transfer')
        r3 = tr.maintain(run=lambda *a: self.fail('gh must not run once configured'), workspaces=(), now=9999.0, cooldown=3600)
        self.assertEqual(r3['action'], 'configured')

    def test_known_workspaces_reads_all_history_and_fails_closed_on_corrupt_db(self):
        # Rule (transfer_repo.known_workspaces, ensure_configured, maintain): workspace history is read without a 50-row
        # cap, and a present-but-unreadable dispatch.sqlite3 fails closed so auto-claim never runs blind.
        import sqlite3
        from unittest import mock

        state = tr.state_dir()
        state.mkdir(parents=True, exist_ok=True)
        db = state / 'dispatch.sqlite3'
        conn = sqlite3.connect(db)
        try:
            conn.execute('CREATE TABLE dispatches (data TEXT)')
            for i in range(60):
                conn.execute('INSERT INTO dispatches (data) VALUES (?)',
                             (json.dumps({'workspace': f'D:/work/repo-{i:03d}'}),))
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(tr, 'git_root', side_effect=lambda p: str(p)):
            found = tr.known_workspaces(state_base=state)
        self.assertIn('D:/work/repo-059', found)

        db.write_text('not a sqlite database', encoding='utf-8')
        with self.assertRaises(tr.WorkspaceDiscoveryError):
            tr.known_workspaces(state_base=state)

        gh_called = []
        res = tr.ensure_configured(
            run=lambda *a: (gh_called.append(a), (0, '[]', ''))[1],
            workspaces=None,
            base=state,
        )
        self.assertEqual(res['action'], 'error')
        self.assertEqual(res['detail'], 'workspace_history_unreadable')
        self.assertEqual(gh_called, [])

        mres = tr.maintain(
            run=lambda *a: (gh_called.append(a), (0, '[]', ''))[1],
            workspaces=None,
            base=state,
            now=2000.0,
        )
        self.assertEqual(mres['action'], 'error')
        self.assertEqual(gh_called, [])


class DirtyWorkingTreeUsesTransferRepository(Configured):
    IMPORT_RUNNER = {
        'fetches_public_repository': True,
        'receives_files': True,
        'returns_files': True,
        'packet_bytes': 2285,
        'packet_bytes_reason': 'measured inline packet limit',
        'transfer_repository': {
            'form': 'import',
            'reads_by': 'its GitHub import',
            'files_bytes': 100_000_000,
            'files_bytes_reason': 'stated import limit',
            'files_count': 5000,
            'files_count_reason': 'stated import file limit',
        },
    }

    def _public_repo(self, name, files):
        ws = Path(repository(self.root / name, files))
        subprocess.run(['git', '-C', str(ws), 'remote', 'add', 'origin', 'https://github.com/example/pub.git'],
                       check=True, capture_output=True)
        head = subprocess.run(['git', '-C', str(ws), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(['git', '-C', str(ws), 'update-ref', 'refs/remotes/origin/main', head], check=True, capture_output=True)
        return ws, head

    def test_dirty_public_and_private_workspaces_exceeding_packet_bytes_use_working_tree_transfer(self):
        # Rule (workspace_transfer.read, transfer): clean or small-overlay public repos keep the zero-upload fetch fast
        # path; when tracked uncommitted changes exceed inline packet_bytes on either a public or private repo and a
        # private transfer_repo is configured within bounds, transfer uses working_tree=True with overlay=False.
        self.configure()
        ws, _head = self._public_repo('pub', {'a.py': 'x = 1\n', 'doc.md': 'short\n'})

        reach_calls = []
        clean_state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: (reach_calls.append(a), tr.reach(*a, run=private))[1])
        self.assertEqual(reach_calls, [])
        self.assertEqual(wt.transfer(self.IMPORT_RUNNER, wt.facts(clean_state), True), {'mode': 'fetch', 'overlay': False})

        # Small edit fits inline packet_bytes -> still zero-upload fetch + inline overlay.
        (ws / 'doc.md').write_text('small edit\n', encoding='utf-8', newline='\n')
        small_state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        self.assertEqual(wt.transfer(self.IMPORT_RUNNER, wt.facts(small_state), True), {'mode': 'fetch', 'overlay': True})

        # Large tracked edit exceeds 2,285 bytes -> switches to transfer_repo working-tree snapshot (public & private).
        (ws / 'doc.md').write_text('line\n' * 1200, encoding='utf-8', newline='\n')
        dirty_pub = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        chosen_pub = wt.transfer(self.IMPORT_RUNNER, wt.facts(dirty_pub), True)
        self.assertEqual(chosen_pub, {'mode': 'transfer', 'overlay': False, 'working_tree': True, 'form': 'import'})
        self.assertEqual(wt.packet(dirty_pub, chosen_pub), [])

        dirty_priv = wt.read(str(ws), probe=lambda _u: False, reach=lambda *a: tr.reach(*a, run=private))
        chosen_priv = wt.transfer(self.IMPORT_RUNNER, wt.facts(dirty_priv), True)
        self.assertEqual(chosen_priv, {'mode': 'transfer', 'overlay': False, 'working_tree': True, 'form': 'import'})

        # Exceeding transfer_repository files_bytes still refuses cleanly.
        tight = dict(self.IMPORT_RUNNER, transfer_repository=dict(self.IMPORT_RUNNER['transfer_repository'], files_bytes=100))
        self.assertIn('working tree', wt.transfer(tight, wt.facts(dirty_pub), True)['refused'])

        # Without a configured transfer_repo, large dirty edit is refused cleanly.
        tr.save_configured('')
        no_tr_state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        self.assertIn('no transfer repository is set', wt.transfer(self.IMPORT_RUNNER, wt.facts(no_tr_state), True)['refused'])

    def test_working_tree_snapshot_and_manifest_apply_tracked_edits_and_deletes_while_excluding_untracked_and_ignored(self):
        # Rule (transfer_repo.snapshot, push, workspace_transfer.manifest): working_tree=True pushes tracked uncommitted
        # edits and staged additions, omits tracked deletions, never includes untracked/gitignored/held-back files, and
        # records current working-tree digests in the manifest.
        self.configure()
        ws, head = self._public_repo('wt_snap', {
            '.gitignore': 'ignored.log\n',
            'keep.py': 'v = 1\n',
            'edit.md': 'old\n',
            'drop.txt': 'bye\n',
        })
        new_edit = 'updated line\n' * 400
        (ws / 'edit.md').write_text(new_edit, encoding='utf-8', newline='\n')
        (ws / 'drop.txt').unlink()
        (ws / 'staged.py').write_text('added = True\n', encoding='utf-8', newline='\n')
        subprocess.run(['git', '-C', str(ws), 'add', 'staged.py'], check=True, capture_output=True)
        (ws / 'untracked.txt').write_text('local only\n', encoding='utf-8', newline='\n')
        (ws / '.env').write_text('SECRET=1\n', encoding='utf-8', newline='\n')
        (ws / 'ignored.log').write_text('noise\n', encoding='utf-8', newline='\n')

        state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        chosen = wt.transfer(self.IMPORT_RUNNER, wt.facts(state), True)
        self.assertTrue(chosen.get('working_tree'))

        built = tr.snapshot(str(ws), head, state['held_back'], 'import', working_tree=True)
        names = [p for p, _, _ in built['entries']]
        self.assertIn('keep.py', names)
        self.assertIn('edit.md', names)
        self.assertIn('staged.py', names)
        for absent in ('drop.txt', 'untracked.txt', '.env', 'ignored.log'):
            self.assertNotIn(absent, names)
        edit_blob = dict((p, b) for p, _, b in built['entries'])['edit.md']
        self.assertEqual(built['extra_blobs'][edit_blob], new_edit.encode('utf-8'))

        # Manifest records the working-tree digest of edit.md and staged.py, and omits drop.txt and untracked/ignored.
        chosen_planned = dict(chosen, planned={'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j1', 'executable': []})
        man = wt.manifest(state, chosen_planned, self.IMPORT_RUNNER, True)
        self.assertEqual(man['files']['edit.md'], wt.digest(new_edit.encode('utf-8')))
        self.assertEqual(man['files']['staged.py'], wt.digest(b'added = True\n'))
        self.assertNotIn('drop.txt', man['files'])
        self.assertNotIn('untracked.txt', man['files'])
        self.assertNotIn('.env', man['files'])
        self.assertNotIn('ignored.log', man['files'])

        # Instructions do not ask the runner to manually delete already-deleted paths.
        prompt_text = wt.section(state, chosen_planned, self.IMPORT_RUNNER, True)
        self.assertNotIn('Deleted in the workspace', prompt_text)

    def test_tracked_secret_and_symlink_or_outside_path_are_never_read_or_sent(self):
        # Rule (transfer_repo.working_tree_listing, snapshot; B1): tracked secret files (e.g. staged .env) and tracked
        # paths replaced by a symlink or resolving outside the workspace are held back and never read from disk.
        from unittest import mock

        self.configure()
        ws, head = self._public_repo('wt_sec', {'keep.py': 'v = 1\n', 'swap.txt': 'clean\n'})
        (ws / '.env').write_text('API_KEY=secret\n', encoding='utf-8', newline='\n')
        subprocess.run(['git', '-C', str(ws), 'add', '.env'], check=True, capture_output=True)
        (ws / 'swap.txt').write_text('dirty\n', encoding='utf-8', newline='\n')

        outside = self.root / 'outside-secret.txt'
        outside.write_text('DO_NOT_READ\n', encoding='utf-8', newline='\n')

        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve
        orig_read_bytes = Path.read_bytes
        read_paths = []

        def tracked_read(p):
            read_paths.append(p.name)
            return orig_read_bytes(p)

        # Case 1: path replaced with a symlink after listing (TOCTOU) must never call read_bytes.
        def fake_is_symlink(p):
            if p.name == 'swap.txt':
                return True
            return orig_is_symlink(p)

        with mock.patch.object(Path, 'is_symlink', fake_is_symlink), \
                mock.patch.object(Path, 'read_bytes', tracked_read):
            built = tr.snapshot(str(ws), head, {}, 'import', working_tree=True)
        names = [p for p, _, _ in built['entries']]
        self.assertIn('keep.py', names)
        self.assertNotIn('.env', names)
        self.assertNotIn('swap.txt', names)
        self.assertIn('.env', built['left_out'])
        self.assertEqual(built['left_out'].get('swap.txt'), 'a symbolic link')
        self.assertNotIn('swap.txt', read_paths)

        # Case 2: path resolving outside the workspace (e.g. directory symlink / junction) must never call read_bytes.
        read_paths.clear()

        def fake_resolve(p, *a, **kw):
            if p.name == 'swap.txt':
                return outside.resolve()
            return orig_resolve(p, *a, **kw)

        with mock.patch.object(Path, 'resolve', fake_resolve), \
                mock.patch.object(Path, 'read_bytes', tracked_read):
            built2 = tr.snapshot(str(ws), head, {}, 'import', working_tree=True)
        names2 = [p for p, _, _ in built2['entries']]
        self.assertIn('keep.py', names2)
        self.assertNotIn('swap.txt', names2)
        self.assertEqual(built2['left_out'].get('swap.txt'), wt.OUTSIDE)
        self.assertNotIn('swap.txt', read_paths)

    def test_large_dirty_file_with_tail_nul_or_invalid_utf8_is_held_back(self):
        # Rule (workspace_transfer._not_text, transfer_repo.snapshot; B5): working_tree=True validates full NUL and
        # UTF-8 on files larger than TEXT_CHECK_BYTES so tail binary/invalid bytes cannot enter the transfer repo.
        self.configure()
        ws, head = self._public_repo('wt_big', {'keep.py': 'ok\n', 'big_nul.txt': 'a\n', 'big_bad.txt': 'b\n'})
        pad = b'a' * (wt.TEXT_CHECK_BYTES + 128)
        (ws / 'big_nul.txt').write_bytes(pad + b'\x00tail')
        (ws / 'big_bad.txt').write_bytes(pad + b'\xff\xfe')

        built = tr.snapshot(str(ws), head, {}, 'import', working_tree=True)
        names = [p for p, _, _ in built['entries']]
        self.assertIn('keep.py', names)
        self.assertNotIn('big_nul.txt', names)
        self.assertNotIn('big_bad.txt', names)
        self.assertEqual(built['left_out'].get('big_nul.txt'), 'not text')
        self.assertEqual(built['left_out'].get('big_bad.txt'), 'not UTF-8 text')

    def test_working_tree_snapshot_enforces_actual_byte_bound(self):
        # Rule (transfer_repo.snapshot; B4): actual bytes read for the working-tree snapshot are re-checked against
        # `bound` after reading disk content so growth after pre-check still raises TooLarge.
        from unittest import mock

        self.configure()
        ws, head = self._public_repo('wt_bound', {'a.txt': '1234\n'})
        (ws / 'a.txt').write_text('12345\n', encoding='utf-8', newline='\n')

        orig_read = Path.read_bytes

        def grows_on_read(p):
            if p.name == 'a.txt':
                return b'x' * 50
            return orig_read(p)

        with mock.patch.object(Path, 'read_bytes', grows_on_read):
            with self.assertRaises(tr.TooLarge):
                tr.snapshot(str(ws), head, {}, 'import', bound=20, working_tree=True)

    def test_deferred_push_aborts_on_working_tree_drift_without_pushing(self):
        # Rule (transfer_repo.push_planned, workspace_transfer.record_push; B3): a deferred working-tree transfer plan
        # binds expected file digests from the manifest and aborts before pushing if local files drift.
        self.configure()
        ws, head = self._public_repo('wt_drift', {'a.txt': 'base\n', 'b.txt': 'keep\n'})
        (ws / 'a.txt').write_text('planned edit\n' * 300, encoding='utf-8', newline='\n')
        state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        chosen = {'mode': 'transfer', 'overlay': False, 'working_tree': True, 'form': 'import',
                  'planned': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/jdrift', 'executable': []}}
        _, manifest_path = wt.write_plan(self.root / 'plan_dir', state, chosen, self.IMPORT_RUNNER, True)
        expected = json.loads(manifest_path.read_text(encoding='utf-8'))['files']
        plan_path = tr.write_plan(self.root / 'plan_dir' / 'transfer-plan.json', str(ws), head, state['held_back'],
                                  'owner/dot-transfer', self.IMPORT_RUNNER['transfer_repository'], 'jdrift',
                                  working_tree=True, expected_digests=expected)

        # Mutate local file between plan creation and deferred push.
        (ws / 'a.txt').write_text('drifted edit\n' * 300, encoding='utf-8', newline='\n')
        git_called = []
        with self.assertRaisesRegex(ValueError, 'changed after the transfer plan'):
            tr.push(str(ws), head, state['held_back'], 'owner/dot-transfer',
                    self.IMPORT_RUNNER['transfer_repository'], 'jdrift', run=private,
                    git=lambda *a: (git_called.append(a), 'deadbeef')[1],
                    working_tree=True, expected_digests=expected)
        self.assertEqual(git_called, [])
        with self.assertRaisesRegex(ValueError, 'changed after the transfer plan'):
            tr.push_planned(plan_path, run=private)

    def test_dot_dirty_working_tree_return_patch_rebuilds_base_tree_from_saved_base_objects(self):
        # Rule (transfer_repo.push, workspace_transfer.write_plan, return_change.collect; B2): extra blobs from an
        # unstaged dirty working tree are stored in the transfer directory's base-objects (never in the workspace's
        # .git) so return_change can rebuild the exact base tree and apply the runner's patch.
        import base64
        import gzip
        import hashlib
        import sys

        dot_scripts = str(Path(__file__).resolve().parents[2] / 'dot-subagent' / 'scripts')
        if dot_scripts not in sys.path:
            sys.path.insert(0, dot_scripts)
        import return_change
        import unpack_files
        from unittest import mock

        self.configure()
        ws, head = self._public_repo('wt_dot_ret', {'app.py': 'v = 1\n', 'note.md': 'base\n'})
        dirty_text = 'unstaged line\n' * 300
        (ws / 'note.md').write_text(dirty_text, encoding='utf-8', newline='\n')
        dirty_blob = tr.blob_id(dirty_text.encode('utf-8'))

        reads = {
            'form': 'archive', 'reads_by': 'fetch_blob', 'part_bytes': 120_000,
            'files_bytes': 5_000_000, 'files_bytes_reason': 'limit',
            'files_count': 500, 'files_count_reason': 'limit',
            'returns_branch': 'dot-returns', 'returns_binary': False, 'returns_part_lines': 200,
        }
        abilities = {'fetches_public_repository': True, 'receives_files': True, 'returns_files': True,
                     'packet_bytes': 200, 'transfer_repository': reads}
        state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))

        def fake_gh(*args):
            if args[:2] == ('api', 'repos/owner/dot-transfer') and '--jq' in args:
                return (0, 'private\n', '')
            if args[:2] == ('api', 'repos/owner/dot-transfer/git/ref/heads/dot-returns'):
                return (0, '{"ref":"refs/heads/dot-returns"}\n', '')
            return (0, '', '')

        pushed = tr.push(str(ws), head, state['held_back'], 'owner/dot-transfer', reads, 'jret1',
                         run=fake_gh, git=lambda *a: '1' * 40, returns=True, working_tree=True)
        chosen = {'mode': 'transfer', 'overlay': False, 'working_tree': True, 'form': 'archive', 'pushed': pushed}
        transfer_dir = self.root / 'dot_transfer_dir'
        _, manifest_path = wt.write_plan(transfer_dir, state, chosen, abilities, True)
        man = json.loads(manifest_path.read_text(encoding='utf-8'))

        # Dirty blob must NOT exist in the workspace's own .git object store, and MUST exist in base-objects.
        ws_has_blob = subprocess.run(['git', '-C', str(ws), 'cat-file', '-e', dirty_blob], capture_output=True)
        self.assertNotEqual(ws_has_blob.returncode, 0)
        base_objects = Path(man['transfer']['base_objects'])
        self.assertTrue((base_objects / dirty_blob[:2] / dirty_blob[2:]).is_file())

        # Simulate the runner unpacking the exact given tree, editing note.md, and returning a patch.
        runner_dir = self.root / 'runner_copy'
        runner_dir.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        subprocess.run(['git', 'init', '-q'], cwd=runner_dir, check=True, env=env)
        subprocess.run(['git', 'config', 'core.autocrlf', 'false'], cwd=runner_dir, check=True, env=env)
        ws_objs = subprocess.run(['git', '-C', str(ws), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                                 check=True, capture_output=True, text=True, env=env).stdout.strip() + '/objects'
        (runner_dir / '.git' / 'objects' / 'info' / 'alternates').write_text(
            f'{ws_objs}\n{base_objects}\n', encoding='utf-8', newline='\n')
        rows = ''.join(f'{m} blob {b}\t{p}\n' for p, m, b in man['transfer']['entries'])
        subprocess.run(['git', 'update-index', '--index-info'], cwd=runner_dir, input=rows.encode('utf-8'),
                       check=True, env=env)
        base_tree = subprocess.run(['git', 'write-tree'], cwd=runner_dir, check=True, capture_output=True,
                                   text=True, env=env).stdout.strip()
        self.assertEqual(base_tree, man['transfer']['tree'])
        subprocess.run(['git', 'checkout-index', '-a', '-f'], cwd=runner_dir, check=True, env=env)
        (runner_dir / 'note.md').write_text(dirty_text + 'runner appended\n', encoding='utf-8', newline='\n')
        subprocess.run(['git', 'add', '-A', '-f'], cwd=runner_dir, check=True, env=env)
        patch = subprocess.run(['git', 'diff', '--cached', '--binary', '--full-index', '--no-renames',
                                man['transfer']['tree']], cwd=runner_dir, check=True, capture_output=True,
                               env=env).stdout
        result_tree = subprocess.run(['git', 'write-tree'], cwd=runner_dir, check=True, capture_output=True,
                                     text=True, env=env).stdout.strip()
        encoded = base64.encodebytes(gzip.compress(patch, mtime=0))
        served = {f"{man['transfer']['returns']['path']}/change.patch.part001.b64.txt": encoded}
        reply = (f'Done.\nRESULT TREE {result_tree}\n'
                 f'FILE change.patch {len(patch)} {hashlib.sha256(patch).hexdigest()} parts=1 gzip=yes\n')

        with mock.patch.object(unpack_files, 'git_ignores', return_value=False):
            applied = dict(return_change.collect(reply, man, transfer_dir, get=lambda _r, _b, p: served[p]))
        self.assertEqual(applied, {'note.md': 'ok'})
        self.assertEqual((ws / 'note.md').read_text(encoding='utf-8'), dirty_text + 'runner appended\n')

    def test_working_tree_left_out_drops_deleted_head_exclusions(self):
        # Rule (workspace_transfer._transfer_left_out, manifest): working_tree=True derives left_out from the current
        # working tree rather than stale HEAD entries (e.g. a held-back file in HEAD deleted from the working tree).
        self.configure()
        ws, _head = self._public_repo('wt_left', {'a.py': 'v = 1\n', 'old.pem': 'secret\n'})
        (ws / 'old.pem').unlink()
        (ws / 'a.py').write_text('edit\n' * 600, encoding='utf-8', newline='\n')

        state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        chosen = wt.transfer(self.IMPORT_RUNNER, wt.facts(state), True)
        self.assertTrue(chosen.get('working_tree'))
        chosen_planned = dict(chosen, planned={'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j2', 'executable': []})
        man = wt.manifest(state, chosen_planned, self.IMPORT_RUNNER, True)
        self.assertNotIn('old.pem', man['left_out'])

    def test_manifest_uses_pushed_digests_without_rereading_local_edits_after_push(self):
        # Rule (workspace_transfer.manifest): when `pushed` already carries `digests`, manifest uses those exact
        # digests rather than re-reading disk, so local edits after push are not mistaken for what the runner saw.
        self.configure()
        ws, head = self._public_repo('wt_pushed_digests', {'note.md': 'base\n'})
        sent_text = 'pushed version A\n' * 200
        (ws / 'note.md').write_text(sent_text, encoding='utf-8', newline='\n')
        state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        reads = self.IMPORT_RUNNER['transfer_repository']
        pushed = tr.push(str(ws), head, state['held_back'], 'owner/dot-transfer', reads, 'jdig1',
                         run=private, git=lambda *a: '2' * 40, working_tree=True)

        # User edits the file locally to B after the push completes and before manifest() runs.
        (ws / 'note.md').write_text('local edit B after push\n', encoding='utf-8', newline='\n')
        chosen = {'mode': 'transfer', 'overlay': False, 'working_tree': True, 'form': 'import', 'pushed': pushed}
        man = wt.manifest(state, chosen, self.IMPORT_RUNNER, True)
        self.assertEqual(man['files']['note.md'], wt.digest(sent_text.encode('utf-8')))

    def test_deferred_working_tree_manifest_excludes_large_tail_binary_so_push_does_not_false_drift(self):
        # Rule (workspace_transfer.manifest, transfer_repo.push): deferred working-tree manifest applies the same
        # strict full-payload NUL/UTF-8 filter as snapshot(working_tree=True), placing failing >1 MiB files in left_out
        # so expected_digests matches the pushed snapshot without false drift aborts.
        self.configure()
        ws, head = self._public_repo('wt_strict_align', {'keep.py': 'v = 1\n', 'big_bad.txt': 'ok\n'})
        pad = b'a' * (wt.TEXT_CHECK_BYTES + 128)
        (ws / 'big_bad.txt').write_bytes(pad + b'\x00tail')
        state = wt.read(str(ws), probe=lambda _u: True, reach=lambda *a: tr.reach(*a, run=private))
        chosen = {'mode': 'transfer', 'overlay': False, 'working_tree': True, 'form': 'import',
                  'planned': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/jalign', 'executable': []}}
        _, manifest_path = wt.write_plan(self.root / 'align_dir', state, chosen, self.IMPORT_RUNNER, True)
        man = json.loads(manifest_path.read_text(encoding='utf-8'))

        self.assertIn('big_bad.txt', man['left_out'])
        self.assertNotIn('big_bad.txt', man['files'])
        pushed = tr.push(str(ws), head, state['held_back'], 'owner/dot-transfer',
                         self.IMPORT_RUNNER['transfer_repository'], 'jalign', run=private,
                         git=lambda *a: '3' * 40, working_tree=True, expected_digests=man['files'])
        updated = wt.record_push(manifest_path, pushed)
        self.assertEqual(updated['transfer']['tree'], pushed['tree'])
        self.assertIn('big_bad.txt', updated['left_out'])
        self.assertNotIn('big_bad.txt', updated['files'])


if __name__ == '__main__':
    unittest.main()
