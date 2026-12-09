"""Work on a workspace may go to a runner on a computer of its own (owner, 2026-12-07).

Rules, each stated once: `--workspace` marks nothing local-only, and local-only work still stays here; a remote runner
takes workspace work by its declared abilities and what git says of the workspace, never by its name; only files git
tracks leave this machine, and never one named as credentials or reached through a link that leaves the
workspace; a runner fetches only from an address outside this machine's own network that answers as git; the remote
writer holds the workspace while its task is seen open and until its result is collected, and a result is written only
while it does. No test says which route wins.
"""
import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import account_fleet
import allocator
import candidate_eval
import dispatch_registry as registry
import gemini_task
import host_placement
import roll
import scorer_client
import second_opinion
import task_intake
import transfer_repo
import test_dispatch as td
import test_roll_answers as tra
import workspace_transfer as wt
from router_test_support import isolated_router_state


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, policy=False)


ABLE = {'fetches_public_repository': True, 'receives_files': True, 'returns_files': True, 'packet_bytes': 1000,
        'runs_on': 'Linux'}
# A workspace whose commit no runner can fetch and whose files fit a packet of ABLE.
SMALL = {'dir': 'D:/work/repo', 'commit': 'c' * 40, 'fetch': None, 'no_fetch': 'its commit is not pushed', 'files': 3,
         'bytes': 900, 'changed': 1, 'changed_bytes': 300, 'deleted': 0, 'held_back': 0, 'held_back_changed': 0}
PUBLIC = dict(SMALL, fetch={'url': 'https://example.invalid/o/r', 'commit': 'c' * 40}, no_fetch=None, bytes=10 ** 7)


def git(directory, *args):
    subprocess.run(['git', '-C', str(directory), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                    '-c', 'commit.gpgsign=false', *args], check=True, capture_output=True)


def repository(directory, files, ignore=()):
    directory.mkdir()
    git(directory, 'init', '-q')
    (directory / '.gitignore').write_text(''.join(f'{name}\n' for name in ignore), encoding='utf-8', newline='\n')
    for name, text in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(text if isinstance(text, bytes) else text.encode('utf-8'))
    git(directory, 'add', '-A', '-f', *[n for n in files if n not in ignore], '.gitignore')
    git(directory, 'commit', '-q', '-m', 'first')
    return host_placement.canonical_dir(directory)


class Base(tra.Plain):
    def remote_rows(self, accounts):
        return {m for m, spec in accounts['models'].items() if isinstance(spec, dict) and spec.get('excluded_when')}

    def exclusions(self, needs, accounts, **answered):
        """{model: reasons} of the remote rows in a plan of a task with `needs`, its profile answering `answered`."""
        task = dict(tra.with_profile({'work_kind': 'code_implementation', 'difficulty': 'hard', 'expected_hours': 0.5}),
                    needs=needs)
        task['profile'] = dict(task['profile'], **answered)
        task['work_kind'] = task['profile']['work_kind']
        plan = allocator.plan(task, self.usage, self.now, accounts=accounts)
        remote = self.remote_rows(accounts)
        return {c['bundle']['model']: list(c['excluded']) for c in plan['ranking'] if c['bundle']['model'] in remote}


class OnlyLocalOnlyKeepsTheWorkHere(Base):
    def test_workspace_marks_nothing_local_only_and_local_only_still_does(self):
        # Rule (roll.build_task): --workspace says where the work is; --local-only is the mark, and reads no workspace.
        ws = str(self.root)
        named = roll.build_task(self.args(self.brief_file(), workspace=ws), 'x', 'parent-a', [])
        self.assertNotIn('local_only', named['needs'])
        self.assertEqual(named['needs']['workspace']['dir'], host_placement.canonical_dir(ws))
        kept = roll.build_task(self.args(self.brief_file(), workspace=ws, local_only='needs this machine'), 'x', 'parent-a', [])
        self.assertEqual((kept['needs']['local_only'], kept['needs']['local_only_by']), (True, '--local-only'))
        self.assertNotIn('workspace', kept['needs'])

    def test_workspace_probe_runs_only_for_a_remote_candidate_open_by_other_gates(self):
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n'})
        git(ws, 'remote', 'add', 'origin', 'https://git.example.org/o/r.git')
        git(ws, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        accounts = copy.deepcopy(self.accounts)
        for model in self.remote_rows(accounts):
            accounts['models'][model]['workspace_access'] = dict(ABLE)
        with patch.object(wt, 'answers_a_stranger', return_value=True) as probe:
            args = self.args(self.brief_file(), workspace=ws)
            task = roll.build_task(args, 'x', 'parent-a', [])
            probe.assert_not_called()
            def plan(unavailable):
                return allocator.plan({**tra.with_profile({'work_kind': 'code_implementation', 'difficulty': 'hard',
                                                            'expected_hours': .1}), 'needs': task['needs']},
                                      self.usage, self.now, accounts=accounts, unavailable=unavailable,
                                      host_policy_config={'allowed_accounts': list(accounts['accounts'])})
            remote = self.remote_rows(accounts)
            import account_fleet
            remote_ids = [b['id'] for b in account_fleet.bundles(accounts).values() if b['model'] in remote]
            self.assertTrue(remote_ids)
            plan(remote_ids)
            probe.assert_not_called()
            changed = plan([])
            self.assertTrue(probe.called, [(c['bundle']['model'], c['excluded'])
                                           for c in changed['ranking'] if c['bundle']['model'] in remote])
            probe.assert_called_once_with('https://git.example.org/o/r.git')
            eager = wt.facts(wt.read(ws, probe=lambda _: True))
            self.assertEqual(dict(task['needs']['workspace']), eager)
            self.assertTrue(any(not c['excluded'] and c['bundle']['model'] in remote for c in changed['ranking']))

    def unpublished_remote(self):
        """A workspace whose commit is on a remote-tracking branch (the probe decides), too large for a packet of ABLE."""
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n' * 500})
        git(ws, 'remote', 'add', 'origin', 'https://git.example.org/o/r.git')
        git(ws, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        accounts = copy.deepcopy(self.accounts)
        for model in self.remote_rows(accounts):
            accounts['models'][model]['workspace_access'] = dict(ABLE)
        return ws, accounts

    def remote_plan(self, needs, accounts, **task):
        plan = allocator.plan({**tra.with_profile({'work_kind': 'code_implementation', 'difficulty': 'hard',
                                                   'expected_hours': .1}), 'needs': needs, **task},
                              self.usage, self.now, accounts=accounts,
                              host_policy_config={'allowed_accounts': list(accounts['accounts'])})
        remote = self.remote_rows(accounts)
        return plan, {c['id']: c['excluded'] for c in plan['ranking'] if c['bundle']['model'] in remote}

    def test_a_stored_deferred_reading_replanned_decides_as_the_eager_read(self):
        # Rule (workspace_transfer.resolved): a re-plan of the stored allocation task (roll.reread, dispatch_fallback)
        # reads the probe when a remote candidate is open, in this process or another one.
        ws, accounts = self.unpublished_remote()
        with patch.object(wt, 'answers_a_stranger', return_value=True):
            stored = json.loads(json.dumps(wt.facts(wt.read(ws, defer=True))))
            eager = self.remote_plan({'workspace': wt.facts(wt.read(ws))}, accounts)
            with patch.dict(wt._DEFERRED, clear=True):      # the relaunch observer: another process
                again = self.remote_plan({'workspace': stored}, accounts)
        self.assertEqual((again[0]['choice'], again[1]), (eager[0]['choice'], eager[1]))
        self.assertTrue(any(not reasons for reasons in eager[1].values()))

    def test_the_advisor_with_a_named_model_stays_closed_on_a_workspace_that_cannot_reach_it(self):
        # Rule (candidate_eval, second_opinion.route): an exclusion a reader sets aside (the worker choice) does not
        # hide the workspace verdict the eager read gives.
        ws, accounts = self.unpublished_remote()
        local = next(m for m in accounts['models'] if m not in self.remote_rows(accounts)
                     and isinstance(accounts['models'][m], dict))
        review = tra.with_profile({'work_kind': 'code_audit', 'difficulty': 'hard', 'expected_hours': .1})
        with patch.object(wt, 'answers_a_stranger', return_value=False):
            plan, _ = self.remote_plan({'workspace': wt.facts(wt.read(ws, defer=True), 'read-only')}, accounts,
                                       profile=review['profile'], work_kind='code_audit', constraints={'model': local})
        found = second_opinion.route(plan, accounts)
        self.assertIsNotNone(found)
        self.assertIn('cannot reach', found['why'] or '')

    def test_local_only_work_goes_to_no_remote_runner_whatever_the_workspace_allows(self):
        # Rule (candidate_eval; decision d-7711a10328): the classifier's answer and --local-only keep the work off every
        # remote runner, also when its workspace would reach one.
        accounts = copy.deepcopy(self.accounts)
        for model in self.remote_rows(accounts):
            accounts['models'][model]['workspace_access'] = dict(ABLE)
        for by in task_intake.LOCAL_ONLY_BY:
            with self.subTest(by=by):
                said = self.exclusions({'local_only': True, 'local_only_by': by, 'workspace': SMALL}, accounts)
                self.assertTrue(said)
                for model, reasons in said.items():
                    self.assertTrue(any(task_intake.LOCAL_ONLY_BY[by] in r for r in reasons), (model, reasons))


    def test_repository_files_keep_the_work_here_only_while_nothing_brings_them_and_the_plan_says_why(self):
        # Rule (candidate_eval.NEEDS_REPO_FILES_UNSENT; task_intake.NEEDS_REPO_FILES_QUESTION): the classifier's "needs the
        # repository's files" is a fact apart from local_only. It keeps a remote runner out, with the reason said, only
        # while the roll names no workspace and sends no file; with a workspace the transfer rule alone decides.
        unsent = candidate_eval.NEEDS_REPO_FILES_UNSENT
        accounts = copy.deepcopy(self.accounts)
        for model in self.remote_rows(accounts):
            accounts['models'][model]['workspace_access'] = dict(ABLE)
        for needs, answered, kept_out in (({}, {'needs_repo_files': True}, True), ({}, {}, False),
                                          ({'file_transfer': True}, {'needs_repo_files': True}, False),
                                          ({'workspace': SMALL}, {'needs_repo_files': True}, False)):
            with self.subTest(needs=needs, answered=answered):
                said = self.exclusions(needs, accounts, **answered)
                self.assertTrue(said)
                for model, reasons in said.items():
                    self.assertEqual(unsent in reasons, kept_out, (model, reasons))
                    self.assertFalse(any(text in r for r in reasons for text in task_intake.LOCAL_ONLY_BY.values()))

    def test_the_classifier_reads_what_the_caller_wrote_not_what_git_said_of_the_workspace(self):
        # Rule (scorer_client.scorer_task_fields): needs.workspace is roll's reading of git; it is no part of the question.
        asked = scorer_client.scorer_task_fields({'objective': 'x', 'needs': {'workspace': SMALL, 'outbound_ok': False}})
        self.assertEqual(asked, {'objective': 'x', 'needs': {'outbound_ok': False}})
        self.assertEqual(scorer_client.scorer_task_fields({'objective': 'x', 'needs': {'workspace': SMALL}}), {'objective': 'x'})


class ARemoteRunnerTakesWorkspaceWorkByWhatItDeclares(Base):
    def test_the_exclusion_follows_the_declaration_not_the_row(self):
        # Rule (candidate_eval, accounts.json `workspace_access`): whichever remote row declares the abilities is not
        # excluded for the workspace, and every remote row that declares none is; moving the declaration moves it.
        remote = sorted(self.remote_rows(self.accounts))
        self.assertGreater(len(remote), 1)
        for holder in remote:
            with self.subTest(holder=holder):
                accounts = copy.deepcopy(self.accounts)
                for model in remote:
                    accounts['models'][model].pop('workspace_access', None)
                accounts['models'][holder]['workspace_access'] = dict(ABLE)
                before, after = self.exclusions({}, accounts), self.exclusions({'workspace': SMALL}, accounts)
                added = {model for model in after if set(after[model]) - set(before[model])}
                self.assertEqual(added, set(after) - {holder})

    def test_the_work_stays_here_unless_the_runner_would_work_on_what_the_workspace_holds(self):
        # Rule (workspace_transfer.transfer): local changes ride beside a fetched commit only within the declared bound;
        # a workspace nobody can fetch is sent whole only within it; beyond it the work is refused with the bound said.
        limit = ABLE['packet_bytes']
        self.assertEqual(wt.transfer(ABLE, dict(PUBLIC, changed_bytes=limit), True), {'mode': 'fetch', 'overlay': True})
        self.assertIn(str(limit), wt.transfer(ABLE, dict(PUBLIC, changed_bytes=limit + 1), True)['refused'])
        self.assertEqual(wt.transfer(ABLE, dict(SMALL, bytes=limit), True), {'mode': 'packet'})
        refused = wt.transfer(ABLE, dict(SMALL, bytes=limit + 1), True)['refused']
        for fact in (str(limit), SMALL['no_fetch'], SMALL['dir']):
            self.assertIn(fact, refused)
        self.assertIn('refused', wt.transfer(ABLE, {'dir': 'D:/work/plain', 'unreadable': 'git reads no repository'}, False))

    def test_each_ability_is_read_from_the_declaration(self):
        # Rule (workspace_transfer.transfer): no declaration, no workspace work; work that changes files needs
        # returns_files; a runner that cannot fetch gets a public commit only as a packet; one that receives no files
        # takes only a commit it can fetch unchanged.
        self.assertIn('refused', wt.transfer(None, SMALL, False))
        advisor = dict(ABLE, returns_files=False)
        self.assertIn('refused', wt.transfer(advisor, SMALL, True))
        self.assertEqual(wt.transfer(advisor, SMALL, False), {'mode': 'packet'})
        self.assertEqual(wt.transfer(dict(ABLE, fetches_public_repository=False), dict(PUBLIC, bytes=900), True),
                         {'mode': 'packet'})
        no_files = dict(ABLE, receives_files=False)
        self.assertEqual(wt.transfer(no_files, dict(PUBLIC, changed=0, changed_bytes=0), False), {'mode': 'fetch', 'overlay': False})
        self.assertIn('refused', wt.transfer(no_files, PUBLIC, False))


class OnlyWhatGitTracksLeavesThisMachine(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='ws-transfer-')))

    def test_ignored_files_credentials_and_non_text_are_never_in_a_packet(self):
        # Rule (workspace_transfer.read, NEVER_SENT): a packet holds only files git tracks; one git does not track yet is
        # held back and named, and one named as credentials or keys, or that is not text, even when git tracks it.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n', '.env': 'KEY=1\n', 'deploy.pem': 'k\n', 'logo.bin': b'\0\1',
                                          'local.cfg': 'secret\n'}, ignore=('local.cfg',))
        (Path(ws) / 'new.py').write_text('y = 2\n', encoding='utf-8')
        (Path(ws) / 'id_rsa').write_text('k\n', encoding='utf-8')
        state = wt.read(ws)
        for chosen in ({'mode': 'packet'}, {'mode': 'fetch', 'overlay': True}):
            self.assertLessEqual(set(wt.packet(state, chosen)), {'.gitignore', 'calc.py'})
        self.assertEqual(set(wt.packet(state, {'mode': 'packet'})), {'.gitignore', 'calc.py'})
        self.assertEqual(set(state['held_back']), {'.env', 'deploy.pem', 'logo.bin', 'id_rsa', 'new.py'})
        self.assertEqual(state['held_back']['new.py'], wt.UNTRACKED)
        self.assertNotIn('local.cfg', {*state['files'], *state['held_back']})
        told = ' '.join(wt.said(state, {'mode': 'packet'}, ABLE, True, 'runner'))
        for name in state['held_back']:
            self.assertIn(name, told)

    def test_a_commit_is_fetched_only_from_an_address_that_answers_a_stranger_and_carries_no_credential(self):
        # Rule (workspace_transfer.read, public_address): unpushed, the commit is not fetchable; pushed, it is fetchable
        # only when the remote answers without credentials, and the address a runner gets is host and path alone.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n'})
        asked = []
        self.assertIsNone(wt.read(ws, probe=asked.append)['fetch'])
        self.assertEqual(asked, [])
        git(ws, 'remote', 'add', 'origin', 'https://someone:tok3n@git.example.org/o/r.git')
        git(ws, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.assertIsNone(wt.read(ws, probe=lambda address: False)['fetch'])
        fetch = wt.read(ws, probe=lambda address: asked.append(address) or True)['fetch']
        self.assertEqual(fetch['url'], asked[0])
        for address in (fetch['url'], wt.public_address('ssh://git:tok3n@git.example.org/o/r'), wt.public_address('someone@git.example.org:o/r')):
            self.assertEqual(address.removesuffix('.git'), 'https://git.example.org/o/r')
        self.assertIsNone(wt.public_address('D:/work/elsewhere'))

    def test_a_runner_is_told_to_fetch_only_from_an_address_outside_this_machines_own_network_that_answers_as_git(self):
        # Rule (workspace_transfer.public_address, answers_a_stranger; OWN_NETWORKS, PRIVATE_SUFFIXES): a host in this
        # machine's own network or with a private name is no address for a runner, a port is kept or the address is
        # refused, and only a git advertisement counts as an answer (a page served with status 200 does not).
        for own in ('git@10.0.0.5:team/repo.git', 'https://localhost/team/repo', 'https://192.168.1.2/team/repo',
                    'https://100.64.0.7/team/repo', 'https://[::1]/team/repo', 'https://buildhost/team/repo',
                    'ssh://git@git.example.internal:2222/team/repo.git', 'https://git.example.org.lan/team/repo'):
            with self.subTest(own=own):
                self.assertIsNone(wt.public_address(own))
        self.assertEqual(wt.public_address('https://git.example.org:8443/o/r'), 'https://git.example.org:8443/o/r')
        self.assertIsNone(wt.public_address('ssh://git@git.example.org:2222/o/r'))      # the https port is not guessed
        self.assertTrue(wt.is_advertisement(200, wt.ADVERTISEMENT, b'001e# service=git-upload-pack\n0000'))
        self.assertFalse(wt.is_advertisement(200, 'text/html; charset=utf-8', b'<!DOCTYPE html><title>Sign in</title>'))
        self.assertFalse(wt.is_advertisement(200, wt.ADVERTISEMENT, b'<html>'))
        # A public-looking name that resolves into this machine's own network is not asked at all.
        with patch.object(wt.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('100.64.0.7', 443))]), \
                patch.object(wt.urllib.request, 'build_opener', side_effect=AssertionError('asked')):
            self.assertFalse(wt.answers_a_stranger('https://git.example.org/o/r'))

    def test_a_file_whose_real_path_is_outside_the_workspace_is_held_back_and_named(self):
        # Rule (workspace_transfer._held_back, OUTSIDE): git walks a linked directory (an NTFS junction) as its own, so
        # every file to send resolves inside the workspace root, or is held back with the reason.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n'})
        outside = self.root / 'elsewhere'
        outside.mkdir()
        (outside / 'private-notes.txt').write_text('not of this workspace\n', encoding='utf-8')
        link = Path(ws) / 'linked'
        if sys.platform == 'win32':
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            os.symlink(outside, link, target_is_directory=True)
        state = wt.read(ws, probe=lambda address: False)
        real = Path(ws).resolve()
        self.assertEqual([n for n in state['files'] if real not in (Path(ws) / n).resolve().parents], [])
        held = {n: why for n, why in state['held_back'].items() if n.startswith('linked')}
        self.assertTrue(held)
        self.assertEqual(list(wt.packet(state, {'mode': 'packet'})), ['.gitignore', 'calc.py'])
        self.assertIn(next(iter(held)), ' '.join(wt.not_seen(state, {'mode': 'packet'})))

    def test_a_submodule_is_named_as_not_seen_also_when_the_commit_is_fetched(self):
        # Rule (workspace_transfer.read, not_seen; SUBMODULE): a fetch of the commit does not bring a submodule's files,
        # so the answer names it although it is unchanged here.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n'})
        (Path(ws) / 'vendor' / 'lib').mkdir(parents=True)
        git(ws, 'update-index', '--add', '--cacheinfo', f"160000,{'a' * 40},vendor/lib")
        git(ws, 'commit', '-q', '-m', 'a submodule')
        state = wt.read(ws, probe=lambda address: False)
        self.assertEqual(state['held_back'].get('vendor/lib'), wt.SUBMODULE)
        self.assertNotIn('vendor/lib', state['changed'])
        self.assertIn('vendor/lib', ' '.join(wt.not_seen(state, {'mode': 'fetch', 'overlay': False})))


class TheRemoteWriterHoldsTheWorkspace(Base):
    def send(self, ws, access, task_id='task_1', runner=None):
        args = self.args(self.brief_file(), workspace=ws, access=access)
        task = roll.build_task(args, 'x', 'parent-a', [])
        decision = {'decision_id': f'd-{task_id}', 'selected_bundle': {'provider': 'dot', 'account': 'dot', 'model': 'dot'}}
        remote = roll.remote_workspace(args, decision, decision['selected_bundle'], ws)
        prompt = self.root / f'{task_id}.md'
        prompt.write_text('x\n', encoding='utf-8')
        ran = []
        done = argparse.Namespace(stderr=f'task_id={task_id}\n', returncode=0)
        with patch.object(roll.subprocess, 'run', side_effect=runner or (lambda command, **kw: ran.append(command) or done)), \
                patch.object(roll, 'WORKSPACE_TRANSFERS_DIR', self.root / 'wt'):
            result, _ = roll.dot(args, {'parent_id': 'parent-a'}, prompt, task=task, decision=decision, remote=remote)
        return result, ran, prompt.read_text(encoding='utf-8')

    def test_the_answer_says_what_the_runner_sees_and_the_workspace_keeps_one_writer(self):
        # Rules (roll.dot, registry.claim_external_workspace): the caller names no file and the answer says what is and
        # is not seen and how the result arrives; a remote writer holds the workspace against a second writer until its
        # result is collected, or its hold ends by itself; a reader holds nothing.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n', '.env': 'KEY=1\n'})
        reader, _, _ = self.send(ws, 'read-only', 'task_0')
        self.assertEqual(registry.writers_at(ws), [])
        self.assertFalse(reader['remote_workspace']['writes'])
        result, ran, prompt = self.send(ws, 'write')
        self.assertEqual(result['remote_workspace']['sent'], ['.gitignore', 'calc.py'])
        self.assertNotIn('--file', ran[0])
        self.assertIn('--apply-manifest', result['continuation_argv'])
        told = ' '.join(result['assumptions'])
        for fact in (ws, '.env', 'It sees', 'It does not see', 'Its result', 'Linux'):
            self.assertIn(fact, told)
        self.assertIn('Verified on:', prompt)
        self.assertEqual([h['dispatch_id'] for h in registry.writers_at(ws)], ['dot:task_1'])
        blocked, _, _ = self.send(ws, 'write', 'task_2')
        self.assertEqual(blocked['error'], 'workspace_has_active_writer')
        later = registry.utcnow() + registry.timedelta(seconds=wt.HOLD_SECONDS + 1)
        self.assertEqual(registry.writers_at(ws, now=later), [])
        registry.complete_external('dot', 'task_1')
        self.assertEqual(registry.writers_at(ws), [])

    def test_the_gemini_task_launch_holds_the_workspace_only_when_files_return_and_hands_over_one_command(self):
        # Rules (roll.gemini_task_launch): the run is prepared and recorded before the parent sends it, and the parent
        # gets the one command that sends it; a writing launch holds the workspace against a second writer, a reader
        # holds nothing.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n'})

        def launch(access, task_id):
            args = self.args(self.brief_file(), workspace=ws, access=access)
            task = roll.build_task(args, 'x', 'parent-a', [])
            bundle = {'provider': 'gemini-app', 'account': 'gemini-app-a', 'model': 'gemini-task'}
            decision = {'decision_id': f'd-{task_id}', 'selected_bundle': bundle}
            with patch.object(roll.account_fleet, 'model_spec', return_value={'workspace_access': ABLE}):
                remote = roll.remote_workspace(args, decision, bundle, ws)
            prompt = self.root / f'{task_id}.md'
            prompt.write_text('x\n', encoding='utf-8')
            with patch.object(roll, 'WORKSPACE_TRANSFERS_DIR', self.root / 'wt'):
                return roll.gemini_task_launch(args, {'parent_id': 'parent-a'}, prompt, task=task, decision=decision,
                                               remote=remote)[0]

        reader = launch('read-only', 'g0')
        self.assertEqual(registry.writers_at(ws), [])
        self.assertEqual(reader['caller_action'], 'run_next_argv')
        self.assertIn('gemini-task', reader['next_argv'])
        self.assertTrue((Path(reader['worker']['run']) / 'prompt.md').is_file())
        writer = launch('write', 'g1')
        self.assertTrue(writer['remote_workspace']['writes'])
        self.assertEqual(len(registry.writers_at(ws)), 1)
        self.assertEqual(launch('write', 'g2')['error'], 'workspace_has_active_writer')

        # Rule (gemini_task.run, registry.end_external_hold): a runner that stopped before sending frees the workspace
        # at once; the next send takes it again by the writer rule.
        def unsent(args, timeout, environ=None, home=None):
            out = Path(args[args.index('--out') + 1])
            out.mkdir(parents=True, exist_ok=True)
            (out / 'state.json').write_text('{"status": "account_busy", "submitted": false, "final": true}', encoding='utf-8')
            return {}, 0
        with patch.object(gemini_task, '_tool', unsent), patch.object(gemini_task, 'missing', return_value=None):
            gemini_task.run(writer['worker']['run'], wait=1, environ={'PATH': ''})
        self.assertEqual(registry.writers_at(ws), [])
        self.assertIsNone(gemini_task._take_workspace({'writes': True}, Path(writer['worker']['run']).name))
        self.assertEqual(len(registry.writers_at(ws)), 1)

    def test_a_result_is_written_only_while_its_task_holds_the_workspace_or_can_take_it_again(self):
        # Rule (registry.hold_external_workspace): before returned files are written the task's row holds the workspace;
        # once its hold has ended the workspace is taken again by the writer rule, and with another writer there it is
        # refused, so nothing is written over that writer's work.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n'})
        self.send(ws, 'write')
        self.assertIsNone(registry.hold_external_workspace('dot', 'task_1', ws))
        later = registry.utcnow() + registry.timedelta(seconds=wt.HOLD_SECONDS + 60)
        entered = registry.claim_external_workspace('dot', 'd-other', ws, 600, now=later)
        with self.assertRaises(registry.WorkspaceBusy) as busy:
            registry.hold_external_workspace('dot', 'task_1', ws, now=later)
        self.assertEqual([h['dispatch_id'] for h in busy.exception.holders], [entered['dispatch_id']])
        registry.release_external_claim(entered)
        again = registry.hold_external_workspace('dot', 'task_1', ws, now=later)
        self.assertEqual([h['dispatch_id'] for h in registry.writers_at(ws, now=later)], [again['dispatch_id']])
        registry.release_external_claim(again)
        self.assertEqual(registry.writers_at(ws, now=later), [])

    def test_the_hold_follows_what_is_seen_of_the_task_and_time_is_the_last_resort(self):
        # Rules (registry.external_task_runs, settle_host_claim, roll.dot): a task seen open holds the workspace for
        # another hold from then; a task seen failed ends the hold at once; a runner that did not answer and named no
        # task leaves no hold, since no result can be collected without an id.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n'})
        self.send(ws, 'write')
        seen = registry.utcnow() + registry.timedelta(seconds=wt.HOLD_SECONDS - 60)
        registry.external_task_runs('dot', 'task_1', now=seen)
        still = seen + registry.timedelta(seconds=wt.HOLD_SECONDS - 60)
        self.assertEqual([h['dispatch_id'] for h in registry.writers_at(ws, now=still)], ['dot:task_1'])
        registry.settle_host_claim('dot:task_1', 'failed', 'dot_task_failed')
        self.assertEqual(registry.writers_at(ws), [])

        def unanswered(command, **kw):
            raise subprocess.TimeoutExpired(command, kw['timeout'], stderr='')
        result, _, _ = self.send(ws, 'write', 'task_3', runner=unanswered)
        self.assertEqual(roll.status_of(result, 0), 'pending')
        self.assertEqual((result['launched'], result['error']), (None, 'dot_runner_timeout'))
        self.assertNotIn('continuation_argv', result)
        self.assertEqual(registry.writers_at(ws), [])

    def test_a_remote_surface_takes_a_workspace_only_with_a_transfer_its_launcher_carries(self):
        # Rule (host_placement.place, TRANSFER_SURFACES): a remote runner is never placed in a directory; it takes the
        # work by a transfer, and only on a surface whose launcher carries one, whatever a row declares.
        self.assertTrue(host_placement.place('dot', 'D:/work/repo', transfer={'mode': 'packet'})['ok'])
        refused = host_placement.place('dot', 'D:/work/repo', transfer={'refused': 'it does not fit'})
        self.assertEqual(refused['error'], 'host_cannot_place_directory')
        self.assertIn('it does not fit', refused['next'])
        for surface in set(host_placement.REMOTE_SURFACES) - set(host_placement.TRANSFER_SURFACES):
            with self.subTest(surface=surface):
                briefed = host_placement.place(surface, 'D:/work/repo', transfer={'mode': 'packet'})
                self.assertEqual(briefed['error'], 'host_cannot_place_directory')
                self.assertTrue(host_placement.place(surface, None)['ok'])


class AReaderThatRunsNothingTakesReadOnlyReviewOfAWorkspace(Base):
    def reader(self):
        """The rows of the catalog that advise only and declare how they take a workspace."""
        return {m: s for m, s in self.accounts['models'].items()
                if isinstance(s, dict) and s.get('advisor_only') and s.get('workspace_access')}

    def test_work_that_only_reads_may_go_to_it_and_work_that_runs_or_changes_code_never_does_and_the_plan_says_why(self):
        # Rule (candidate_eval: advisor_for and workspace_transfer.transfer, read from the row's declaration): a read-only
        # review of a workspace is not excluded for it; work of another kind (a run of the tests is not a review) and work
        # that changes files are, with the reason in the plan; a workspace beyond its declared packet is refused.
        rows = self.reader()
        self.assertTrue(rows)
        needs = {'workspace': dict(PUBLIC, changed=0, changed_bytes=0)}
        reviewing = self.exclusions(needs, self.accounts, work_kind='code_audit', access='read-only', read_only_review=True,
                                    needs_repo_files=True)
        running = self.exclusions(needs, self.accounts, work_kind='exploration_forensics', access='read-only', needs_repo_files=True)
        changing = self.exclusions(needs, self.accounts, work_kind='code_implementation', access='write', needs_repo_files=True)
        # A workspace whose changes or files exceed the packet the row declares: refused with the reason in the plan.
        bound = {model: spec['workspace_access']['packet_bytes'] for model, spec in rows.items()}
        dirty = {model: self.exclusions({'workspace': dict(PUBLIC, changed_bytes=size + 1)}, self.accounts,
                                        work_kind='code_audit', read_only_review=True, access='read-only',
                                        needs_repo_files=True)[model] for model, size in bound.items()}
        for model, spec in rows.items():
            with self.subTest(model=model):
                # The test host allows only some accounts: that exclusion is the setting's, not this task's. The review
                # reaches it as its second opinion (candidate_eval.SECOND_OPINION), not as its worker.
                self.assertEqual([r for r in reviewing[model] if r != candidate_eval.OUT_OF_AUTOMATIC_ROUTING],
                                 [candidate_eval.SECOND_OPINION])
                self.assertIn('advisor only; cannot execute', running[model])
                self.assertIn('advisor only; cannot execute', changing[model])
                self.assertIn('cannot return files', ' '.join(changing[model]))
                self.assertTrue(spec['workspace_access']['receives_files'])
                self.assertIn('do not fit', ' '.join(dirty[model]))

    def test_automatic_routing_never_makes_an_advisor_the_worker_of_a_read_only_review_it_advises_and_a_named_route_does(self):
        # Rule (candidate_eval.SECOND_OPINION): a row that declares itself an advisor for the kind of a read-only review
        # is not chosen as its worker by automatic routing; read-only work of its kinds that is not a review keeps it as a
        # candidate, and a route that names its model still reaches it.
        rows = self.reader()
        needs = {'workspace': dict(PUBLIC, changed=0, changed_bytes=0)}
        thinking = self.exclusions(needs, self.accounts, work_kind='architecture_reasoning', access='read-only',
                                   needs_repo_files=True)
        reviewing = self.exclusions(needs, self.accounts, work_kind='code_audit', access='read-only', read_only_review=True,
                                    needs_repo_files=True)
        for model in rows:
            with self.subTest(model=model):
                self.assertIn(candidate_eval.SECOND_OPINION, reviewing[model])
                self.assertNotIn(candidate_eval.SECOND_OPINION, thinking[model])
                task = dict(tra.with_profile({'work_kind': 'code_audit', 'difficulty': 'hard', 'expected_hours': 0.5}),
                            needs=needs, constraints={'model': model})
                task['profile'] = dict(task['profile'], work_kind='code_audit', access='read-only',
                                       read_only_review=True, needs_repo_files=True)
                plan = allocator.plan(task, self.usage, self.now, accounts=self.accounts)
                named = [c for c in plan['ranking'] if c['bundle']['model'] == model]
                self.assertTrue(named)
                self.assertFalse([c for c in named if candidate_eval.SECOND_OPINION in c['excluded']])

    def test_a_remote_route_keeps_work_that_needs_files_only_when_its_launcher_carries_them(self):
        # Rule (account_fleet.HARNESS_CAPABILITIES, candidate_eval): `--file` lifts the "needs the repository's files"
        # exclusion only for a route whose launcher sends files. Every remote surface declares that, none by default, and
        # a consultation (it carries no `--file`) stays excluded with the reason in the plan.
        for surface in host_placement.REMOTE_SURFACES:
            self.assertIn('transfers_local_files', account_fleet.HARNESS_CAPABILITIES[surface])
        self.assertTrue(account_fleet.harness_transfers_files('dot'))
        asked = dict(work_kind='architecture_reasoning', access='read-only', needs_repo_files=True)
        with_files = self.exclusions({'file_transfer': True}, self.accounts, **asked)
        without = self.exclusions({}, self.accounts, **asked)
        for model in self.reader():
            with self.subTest(model=model):
                self.assertIn(candidate_eval.NEEDS_REPO_FILES_UNSENT, without[model])
                self.assertTrue([r for r in with_files[model] if 'cannot transfer' in r])

    def capable(self):
        """The row's declared abilities, with a packet declared: the rows of the shipped data declare none until one is
        measured, and the packet path is the rule under test."""
        return dict(next(iter(self.reader().values()))['workspace_access'], receives_files=True, packet_bytes=40000,
                    packet_bytes_reason='a test bound')

    def workspace(self):
        import tempfile
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='ws-consult-')))
        ws = repository(root / 'r', {'calc.py': 'x = 1\n', 'gone.py': 'y = 1\n', '.env': 'KEY=1\n'}, ignore=('local.cfg',))
        git(ws, 'remote', 'add', 'origin', 'https://git.example.org/o/r.git')
        git(ws, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        (Path(ws) / 'calc.py').write_text('x = 2  # changed here\n', encoding='utf-8')
        (Path(ws) / 'gone.py').unlink()
        (Path(ws) / '.env').write_text('KEY=2\n', encoding='utf-8')
        (Path(ws) / 'local.cfg').write_text('secret = 1\n', encoding='utf-8')
        return root, ws

    def test_the_consultation_names_the_commit_says_what_it_cannot_see_and_asks_which_access_each_fact_came_from(self):
        # Rule (workspace_transfer.consult_section, consult_said): a consultation reading a pushed commit is given its
        # address and full commit id and the changed files as text, is told what it cannot see (what git ignores, what was
        # held back, what was deleted), is asked to name its access and to mark what it could not read, and the parent is
        # told the answer is advice from a reader that ran nothing. Without a pushed commit the files are all it has.
        _, ws = self.workspace()
        ability = self.capable()
        state = wt.read(ws, probe=lambda address: True)
        chosen = wt.transfer(ability, wt.facts(state, 'read-only'), False)
        self.assertEqual(chosen['mode'], 'fetch')
        text = wt.consult_section(state, chosen, ability)
        for fact in (state['fetch']['url'], state['commit'], 'x = 2  # changed here', 'gone.py', '.env', 'git ignores',
                     'not read', ability['reads_repository_by']):
            self.assertIn(fact, text)
        for never in ('KEY=2', 'secret = 1', 'git fetch'):
            self.assertNotIn(never, text)
        self.assertIn(wt.RAN_NOTHING, ' '.join(wt.consult_said(state, chosen, ability, 'a reader')))
        whole = wt.consult_section(state, {'mode': 'packet'}, ability)
        self.assertNotIn(state['commit'], whole)
        for fact in ('x = 2  # changed here', '=== FILE: calc.py', 'Nothing else of it reaches you'):
            self.assertIn(fact, whole)

    def test_the_packet_size_a_plan_reads_is_never_less_than_the_packet_text_the_prompt_carries(self):
        # Rule (workspace_transfer._packed): the bound is compared with what is placed in the prompt as packet text, each
        # name counted as often as it is written (two lines name a file), so a long name cannot slip a packet past it.
        import tempfile
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='ws-size-')))
        # 120 characters: long against the content, and short enough that the path stays under the 260 characters a
        # Windows git without core.longpaths accepts, whatever the temporary directory is.
        names = {'d' * 120 + '.py': 'x = 1\n', 'sub/' + 'e' * 110 + '.md': 'no final newline', 'f' * 120 + '.py': 'y = 2\n'}
        ws = repository(root / 'r', names)
        state = wt.read(ws, probe=lambda address: False)
        written = wt.packet_text(state, {'mode': 'packet'}).encode('utf-8')
        self.assertGreaterEqual(wt._packed(state, state['files']), len(written))

    def test_the_read_grant_is_given_only_to_a_reader_of_a_commit_and_a_consultation_without_a_workspace_stays_advice_only(self):
        # Rule (roll.consult, host_placement.TRANSFER_SURFACES): with a workspace the consultation carries the note that its
        # answer ran nothing, and the grant to read the repository only when it reads a commit by itself (a packet is
        # text in the prompt); without a workspace it is sent as before, with neither.
        root, ws = self.workspace()
        ability = self.capable()
        state = wt.read(ws, probe=lambda address: True)
        args = argparse.Namespace(brief=root / 'b.md', file=[], apply_to=None)
        self.assertTrue(host_placement.place('chatgpt-web', ws, transfer={'mode': 'packet'})['ok'])
        self.assertEqual(host_placement.place('chatgpt-web', ws, transfer={'refused': 'too big'})['error'],
                         'host_cannot_place_directory')
        for chosen, reads in (({'mode': 'fetch', 'overlay': True}, True), ({'mode': 'packet'}, False)):
            with self.subTest(mode=chosen['mode']):
                prompt = root / f"{chosen['mode']}.md"
                prompt.write_text('# brief\n', encoding='utf-8')
                out, _ = roll.consult(args, {}, prompt, remote={'state': state, 'chosen': chosen, 'abilities': ability,
                                                                'label': 'a reader'})
                argv = out['next_argv']
                self.assertEqual('--read-repository' in argv, reads)
                self.assertEqual(argv[argv.index('--answer-note') + 1], wt.RAN_NOTHING)
                self.assertFalse(out['remote_workspace']['writes'])
                self.assertIn('## Workspace', prompt.read_text(encoding='utf-8'))
        plain = root / 'plain.md'
        plain.write_text('# brief\n', encoding='utf-8')
        out, _ = roll.consult(args, {}, plain)
        self.assertFalse({'--read-repository', '--answer-note', '--native-capabilities'} & set(out['next_argv']))
        self.assertEqual(plain.read_text(encoding='utf-8'), '# brief\n')


if __name__ == '__main__':
    unittest.main()


class AnAccountThatCouldNotReadTheTransferRepositoryIsOutOfThatWorkForAWhile(Base):
    def setUp(self):
        super().setUp()
        self.imports = dict(ABLE, transfer_repository={'form': 'import', 'reads_by': 'its app', 'files_bytes': 10 ** 8,
                                                       'files_bytes_reason': 'measured'})
        self.through = dict(SMALL, bytes=10 ** 7, transfer={'files': 3, 'bytes': 4000})
        self.setting = patch.dict(os.environ, {'DOT_TRANSFER_REPO': 'owner/transfer'})
        self.setting.start()
        self.addCleanup(self.setting.stop)

    def marked(self, route=None):
        """The accounts with every remote row reading by import, each remote account marked unable to read the
        configured repository now; and the remote candidates of a plan of transfer work (on `route`)."""
        accounts = copy.deepcopy(self.accounts)
        for model in self.remote_rows(accounts):
            accounts['models'][model]['workspace_access'] = dict(self.imports)
        task = dict(tra.with_profile({'work_kind': 'code_implementation', 'difficulty': 'hard', 'expected_hours': 0.5}),
                    needs={'workspace': self.through})
        remote = [c for c in allocator.plan(task, self.usage, self.now, accounts=accounts, route=route)['ranking']
                  if c['bundle']['model'] in self.remote_rows(accounts)]
        for candidate in remote:
            transfer_repo.mark_unreadable(candidate['bundle']['account'], 'owner/transfer', 'the import call answered 13')
        return accounts, remote

    def test_it_is_out_only_of_work_through_that_repository_and_only_until_a_time_or_a_newer_reading(self):
        # Rule (candidate_eval, transfer_repo.unreadable / readable): an account seen unable to read the configured
        # transfer repository is out of work that reaches it through that repository, with the reason said; other work,
        # and work through another repository, is not touched; it ends by its time, or by a run of that account seen
        # reading that repository after it was marked (an older reading clears nothing), no person clearing it.
        accounts, remote = self.marked()
        out = lambda needs: {m: [r for r in rs if 'seen unable to read' in r]       # noqa: E731
                             for m, rs in self.exclusions(needs, accounts).items()}
        self.assertTrue(out({'workspace': self.through}))
        self.assertTrue(all(out({'workspace': self.through}).values()), out({'workspace': self.through}))
        self.assertFalse(any(out({'workspace': SMALL}).values()))
        with patch.dict(os.environ, {'DOT_TRANSFER_REPO': 'owner/other'}):
            self.assertFalse(any(out({'workspace': self.through}).values()))
        later = transfer_repo.time.time() + transfer_repo.UNREADABLE_SECONDS
        with patch.object(transfer_repo.time, 'time', return_value=later):
            self.assertFalse(any(out({'workspace': self.through}).values()))
        account = remote[0]['bundle']['account']
        marked_at = transfer_repo.unreadable(account, 'owner/transfer')['at']
        transfer_repo.readable(account, 'owner/transfer', marked_at - 60)
        self.assertIsNotNone(transfer_repo.unreadable(account, 'owner/transfer'))
        transfer_repo.readable(account, 'owner/transfer', marked_at + 60)
        self.assertIsNone(transfer_repo.unreadable(account, 'owner/transfer'))

    def test_a_bare_model_name_does_not_pass_it_and_refuses_with_the_end_time_when_every_account_is_marked(self):
        # Rule (candidate_eval, allocator.named_pin_block): a bare model pin does not pass an account's unreadable
        # record; another account of that model takes the work, and when every account of that model is marked the
        # refusal names the unreadable exclusion with the time it ends.
        from datetime import datetime
        accounts = copy.deepcopy(self.accounts)
        for m in self.remote_rows(accounts):
            accounts['models'][m]['workspace_access'] = dict(self.imports)
        probe_task = dict(tra.with_profile({'work_kind': 'code_implementation', 'difficulty': 'hard', 'expected_hours': 0.5}),
                          needs={'workspace': self.through})
        first_cand = next(
            c for c in allocator.plan(probe_task, self.usage, self.now, accounts=accounts)['ranking']
            if c['bundle']['model'] in self.remote_rows(accounts)
            and not accounts['models'][c['bundle']['model']].get('advisor_only')
        )
        model = first_cand['bundle']['model']
        acct_a = first_cand['bundle']['account']
        acct_b = f'{acct_a}-second'
        second_spec = copy.deepcopy(accounts['accounts'][acct_a])
        second_spec['bundles'] = {
            f'{bid}-second': dict(b, id=f'{bid}-second', bundle_id=f'{bid}-second', account=acct_b)
            for bid, b in second_spec['bundles'].items() if b.get('model') == model
        }
        accounts['accounts'][acct_b] = second_spec
        usage = copy.deepcopy(self.usage)
        if acct_a in usage.get('accounts', {}):
            usage['accounts'][acct_b] = copy.deepcopy(usage['accounts'][acct_a])
        allowed = {'allowed_accounts': [*accounts['accounts']]}

        transfer_repo.mark_unreadable(acct_a, 'owner/transfer', 'the import call answered 13')
        task = dict(probe_task, constraints={'model': model})
        one_marked = allocator.plan(copy.deepcopy(task), usage, self.now, accounts=accounts, host_policy_config=allowed)
        row_a = next(c for c in one_marked['ranking'] if c['bundle']['account'] == acct_a and c['bundle']['model'] == model)
        self.assertTrue([r for r in row_a['excluded'] if 'seen unable to read' in r], row_a['excluded'])
        self.assertEqual(one_marked['selected_bundle']['account'], acct_b)

        for c in one_marked['ranking']:
            if c['bundle']['model'] == model:
                transfer_repo.mark_unreadable(c['bundle']['account'], 'owner/transfer', 'the import call answered 13')
        until = datetime.fromtimestamp(
            transfer_repo.unreadable(acct_a, 'owner/transfer')['until']
        ).astimezone().isoformat(timespec='minutes')
        all_marked = allocator.plan(copy.deepcopy(task), usage, self.now, accounts=accounts, host_policy_config=allowed)
        self.assertEqual((all_marked['choice'], all_marked['decision'].get('blocked')), ('none', 'named_model_unavailable'))
        self.assertIn('seen unable to read', all_marked['decision']['reason'])
        self.assertIn(f'after {until}', all_marked['decision']['reason'])
        self.assertIn(f'after {until}', all_marked['next'])

    def test_a_route_the_user_names_is_not_refused_by_it_and_roll_and_record_say_the_warning(self):
        # Rule (candidate_eval, route_judge.record_constraint, roll): an account the user names itself passes the
        # unreadable record, and the note `candidate_eval` writes reaches the caller in `warnings` of both `record` and
        # `roll`.
        import route_judge
        accounts, remote = self.marked()
        chosen = next(c for c in remote if not accounts['models'][c['bundle']['model']].get('advisor_only'))
        named = chosen['id']
        _, pinned = self.marked(route={'pinned_bundle': named})
        row = next(c for c in pinned if c['id'] == named)
        self.assertFalse([r for r in row['excluded'] if 'seen unable to read' in r], row['excluded'])

        bundle = chosen['bundle']
        ws = repository(self.root / 'unreadable-ws', {'big.txt': 'x' * 2000})
        profile = dict(tra.with_profile({'work_kind': 'code_implementation', 'difficulty': 'hard',
                                         'expected_hours': 0.5})['profile'])
        rec_args = route_judge.build_parser().parse_args([
            'record', '--provider', bundle['provider'], '--account', bundle['account'], '--model', bundle['model'],
            '--constraint', 'user_override', '--basis', f"user said run on {bundle['account']}",
        ])
        roll_args = route_judge.build_parser().parse_args([
            'roll', '--brief', str(self.brief_file()), '--workspace', str(ws),
            '--provider', bundle['provider'], '--account', bundle['account'], '--model', bundle['model'],
            '--basis', f"user said run on {bundle['account']}", '--dry-run', '--score',
        ])
        roll_args.brief = roll_args.brief[0]
        with patch.object(transfer_repo, 'visibility', return_value='private'), \
                patch.object(account_fleet, 'load_accounts', return_value=copy.deepcopy(accounts)), \
                patch.object(route_judge.usage_reading, 'usage_snapshot', return_value=copy.deepcopy(self.usage)), \
                patch.object(route_judge.provider_inventory, 'merge_usage', side_effect=lambda u, *a, **k: u), \
                patch.object(route_judge.provider_inventory, 'unavailable_reason', return_value=None), \
                patch.object(scorer_client, 'score_task', return_value=(profile, {'source': 'system_one', 'model': 'm'})):
            recorded = route_judge.record_constraint(rec_args)
            rolled, code = roll.run(roll_args, route_judge)
        self.assertEqual(code, 0)
        self.assertTrue([w for w in recorded.get('warnings') or () if 'seen unable to read' in w], recorded.get('warnings'))
        self.assertTrue([w for w in rolled.get('warnings') or () if 'seen unable to read' in w], rolled.get('warnings'))
