"""Work on a workspace may go to a runner on a computer of its own (owner, 2026-12-07).

Rules, each stated once: `--workspace` marks nothing local-only, and local-only work still stays here; a remote runner
takes workspace work by its declared abilities and what git says of the workspace, never by its name; only files git
tracks or would track leave this machine, and never one named as credentials; the remote writer holds the workspace
until its result is collected or its hold ends. No test says which route wins.
"""
import argparse
import copy
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import allocator
import candidate_eval
import dispatch_registry as registry
import host_placement
import roll
import scorer_client
import task_intake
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
        # Rule (workspace_transfer.read, NEVER_SENT): a packet holds only files git tracks or would track; one named as
        # credentials or keys, and one that is not text, is held back by name even when git tracks it.
        ws = repository(self.root / 'r', {'calc.py': 'x = 1\n', '.env': 'KEY=1\n', 'deploy.pem': 'k\n', 'logo.bin': b'\0\1',
                                          'local.cfg': 'secret\n'}, ignore=('local.cfg',))
        (Path(ws) / 'new.py').write_text('y = 2\n', encoding='utf-8')
        (Path(ws) / 'id_rsa').write_text('k\n', encoding='utf-8')
        state = wt.read(ws)
        for chosen in ({'mode': 'packet'}, {'mode': 'fetch', 'overlay': True}):
            self.assertLessEqual(set(wt.packet(state, chosen)), {'.gitignore', 'calc.py', 'new.py'})
        self.assertEqual(set(wt.packet(state, {'mode': 'packet'})), {'.gitignore', 'calc.py', 'new.py'})
        self.assertEqual(set(state['held_back']), {'.env', 'deploy.pem', 'logo.bin', 'id_rsa'})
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
        git(ws, 'remote', 'add', 'origin', 'https://someone:tok3n@example.invalid/o/r.git')
        git(ws, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.assertIsNone(wt.read(ws, probe=lambda address: False)['fetch'])
        fetch = wt.read(ws, probe=lambda address: asked.append(address) or True)['fetch']
        self.assertEqual(fetch['url'], asked[0])
        for address in (fetch['url'], wt.public_address('ssh://git:tok3n@example.invalid:22/o/r'), wt.public_address('someone@example.invalid:o/r')):
            self.assertEqual(address.removesuffix('.git'), 'https://example.invalid/o/r')
        self.assertIsNone(wt.public_address('D:/work/elsewhere'))


class TheRemoteWriterHoldsTheWorkspace(Base):
    def send(self, ws, access, task_id='task_1'):
        args = self.args(self.brief_file(), workspace=ws, access=access)
        task = roll.build_task(args, 'x', 'parent-a', [])
        decision = {'decision_id': f'd-{task_id}', 'selected_bundle': {'provider': 'dot', 'account': 'dot', 'model': 'dot'}}
        remote = roll.remote_workspace(args, decision, decision['selected_bundle'], ws)
        prompt = self.root / f'{task_id}.md'
        prompt.write_text('x\n', encoding='utf-8')
        ran = []
        done = argparse.Namespace(stderr=f'task_id={task_id}\n', returncode=0)
        with patch.object(roll.subprocess, 'run', side_effect=lambda command, **kw: ran.append(command) or done), \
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

    def test_a_remote_surface_takes_a_workspace_only_with_a_transfer(self):
        # Rule (host_placement.place): a remote runner is never placed in a directory; it takes the work by a transfer.
        self.assertTrue(host_placement.place('dot', 'D:/work/repo', transfer={'mode': 'packet'})['ok'])
        refused = host_placement.place('dot', 'D:/work/repo', transfer={'refused': 'it does not fit'})
        self.assertEqual(refused['error'], 'host_cannot_place_directory')
        self.assertIn('it does not fit', refused['next'])


if __name__ == '__main__':
    unittest.main()
