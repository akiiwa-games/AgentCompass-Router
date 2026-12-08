"""A read-only review's second opinion (second_opinion, roll.with_second_opinion, workspace_transfer.review_change)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import account_fleet
import candidate_eval
import dispatch_registry as registry
import host_job
import roll
import second_opinion
import workspace_transfer as wt
from router_test_support import isolated_router_state


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, policy=False)


WORKER = {'provider': 'claude', 'account': 'claude-lab', 'model': 'claude-opus-5-5', 'effort': 'high'}


def advisor_bundle():
    """A bundle of a row that declares itself an advisor of code audits, whatever its name."""
    accounts = account_fleet.load_accounts()
    for account, spec in accounts['accounts'].items():
        for bundle_id, bundle in (spec.get('bundles') or {}).items():
            info = account_fleet.model_spec(accounts, bundle.get('model'))
            if info.get('advisor_only') and 'code_audit' in (info.get('advisor_for') or ()):
                return bundle_id, dict(bundle, account=account)
    raise AssertionError('the fleet fixture declares no advisor of code audits')


def plan(excluded=(candidate_eval.SECOND_OPINION,), wait=None, review=True, selected=None):
    bundle_id, bundle = advisor_bundle()
    return {'decision_id': 'd-test', 'observed_at': '2026-12-08T00:00:00+00:00', 'selected_bundle': selected or WORKER,
            'decision': {'task': {'kind': 'code_audit', 'read_only_review': review}},
            'task_profile': {'work_kind': 'code_audit', 'access': 'read-only', 'read_only_review': review},
            'ranking': [{'id': 'worker', 'bundle': WORKER, 'excluded': []},
                        {'id': bundle_id, 'bundle': bundle, 'excluded': list(excluded), 'available_in_hours': wait,
                         'waiting_on': 'cadence' if wait else None}]}


def git(directory, *args):
    subprocess.run(['git', '-C', str(directory), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                    '-c', 'commit.gpgsign=false', *args], check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='second-opinion-')))
        self.enterContext(patch.object(second_opinion, 'JOBS_DIR', self.root / 'jobs'))
        self.enterContext(patch.object(roll, 'WORKER_PROMPTS_DIR', self.root / 'prompts'))
        self.brief = self.root / 'review.md'
        self.brief.write_text('# Review the change\n\nRead the diff and report defects.\n', encoding='utf-8')

    def args(self, **over):
        return argparse.Namespace(**{'brief': self.brief, 'title': None, 'no_second_opinion': False, 'access': None,
                                     'workspace': None, **over})


class TheAdvisorIsAskedOnlyWhenItsGatesAreOpen(Base):
    def test_the_advisor_takes_the_brief_only_when_nothing_but_the_worker_choice_holds_it_and_a_seat_is_free(self):
        # Rule (second_opinion.route): the advisor of a read-only review's kind is open when no exclusion but those that
        # choose the worker (candidate_eval.WORKER_CHOICE) holds it and it can start now; otherwise the line says why
        # (the exclusion in its words, or when the seat frees). Not a review, or the worker itself an advisor: nothing.
        self.assertIsNone(second_opinion.route(plan())['why'])
        self.assertIsNone(second_opinion.route(plan(excluded=candidate_eval.WORKER_CHOICE))['why'])
        held = second_opinion.route(plan(excluded=(candidate_eval.SECOND_OPINION, 'held: provider says no')))
        self.assertEqual(held['why'], 'held: provider says no')
        self.assertIn('held: provider says no', second_opinion.held_line(held))
        waiting = second_opinion.route(plan(wait=2.5))
        self.assertIn('no seat is free until 2026-12-08 02:30 UTC', waiting['why'])
        self.assertIsNone(second_opinion.route(plan(review=False)))
        self.assertIsNone(second_opinion.route(plan(selected=advisor_bundle()[1])))


class RollSendsItBesideTheWorker(Base):
    LAUNCHED = {'launched': True, 'dispatch_mode': 'paseo', 'caller_action': 'wait_for_notification',
                'worker': {'agent_id': 'w-1'}}

    def send(self, ends_children=False, parent_host='paseo', **over):
        started = []
        with patch.object(host_job, 'ends_children', return_value=ends_children), \
                patch.object(second_opinion, 'start', side_effect=lambda argv: started.append(argv) or 4242):
            res, code = roll.with_second_opinion(self.args(**over), dict(self.LAUNCHED), 0, plan(), {'task_id': 't-1'},
                                                 self.brief.read_text(encoding='utf-8'), 'parent-a', parent_host, None)
        self.assertEqual(code, 0)
        self.assertEqual({k: v for k, v in res.items() if k != 'second_opinion'}, self.LAUNCHED)
        return res.get('second_opinion'), started

    def test_the_brief_goes_to_the_advisor_in_the_background_or_as_the_one_command_and_holds_one_seat(self):
        # Rule (roll.send_second_opinion): beside a launched worker, the advisor gets the brief with what a second reader
        # is asked for and no worker contract; its seat is recorded with the folder the client writes to; the job runs
        # in the background only for a Paseo parent on a host that leaves a command's processes running, and is
        # otherwise handed over as the one command (second_opinion_argv) that finishes it.
        sent, started = self.send()
        self.assertTrue(sent['sent'])
        self.assertEqual(started, [roll.entry.argv('second-opinion', '--job', sent['job'])])
        self.assertIn(second_opinion.ADVICE, sent['said'])
        job = json.loads(Path(sent['job']).read_text(encoding='utf-8'))
        self.assertEqual((job['parent_id'], job['notify'], job['out']), ('parent-a', True, sent['out']))
        self.assertEqual(job['command'][job['command'].index('--out') + 1], sent['out'])
        self.assertIn(wt.RAN_NOTHING, job['command'])
        prompt = Path(sent['prompt_file']).read_text(encoding='utf-8')
        self.assertIn('Read the diff and report defects.', prompt)
        self.assertIn(second_opinion.SECTION, prompt)
        self.assertNotIn('Parent session agent ID', prompt)
        rows = [r for r in registry.read_dispatches() if r.get('consult_out') == sent['out']]
        self.assertEqual([r['dispatch_mode'] for r in rows], ['chatgpt-web'])
        for ends_children, parent_host in ((True, 'paseo'), (False, 'cli')):
            with self.subTest(ends_children=ends_children, parent_host=parent_host):
                handed, started = self.send(ends_children=ends_children, parent_host=parent_host)
                self.assertEqual(started, [])
                self.assertEqual(handed['next_argv'], roll.entry.argv('second-opinion', '--job', handed['job']))
                self.assertEqual(json.loads(Path(handed['job']).read_text(encoding='utf-8'))['notify'],
                                 parent_host == 'paseo')
                shown = roll.compact(dict(self.LAUNCHED, second_opinion=handed), 'launched', None)
                self.assertEqual(shown['second_opinion_argv'], handed['next_argv'])

    def test_it_never_changes_the_workers_answer_and_the_caller_can_decline_it(self):
        # Rule (roll.with_second_opinion): no worker, no second opinion; --no-second-opinion declines it for one roll; a
        # second opinion that fails to be prepared is one line, and the worker's answer and exit code stand.
        declined, started = self.send(no_second_opinion=True)
        self.assertEqual((declined['said'], started), (second_opinion.DECLINED, []))
        failed = {'launched': False, 'dispatch_mode': 'paseo', 'caller_action': 'check_error', 'error': 'x'}
        self.assertEqual(roll.with_second_opinion(self.args(), failed, 1, plan(), {}, 'b', 'parent-a', 'paseo', None),
                         (failed, 1))
        with patch.object(roll, 'send_second_opinion', side_effect=OSError('disk full')):
            broken, _ = self.send()
        self.assertFalse(broken['sent'])
        self.assertIn('disk full', broken['said'])
        with patch.object(roll, 'send_second_opinion', side_effect=KeyboardInterrupt):
            interrupted, _ = self.send()        # send() asserts the worker's answer and exit code stand
        self.assertIn('KeyboardInterrupt', interrupted['said'])

    def test_two_second_opinions_of_one_brief_in_the_same_second_have_their_own_folders(self):
        # Rule (roll.send_second_opinion): each second opinion writes to a folder of its own, which its seat row and its
        # answer are matched by (dispatch_registry.launch_records, second_opinion.outcome).
        stamp = roll.registry.time.localtime()
        folder = roll.registry.consult_folder
        with patch.object(roll.registry, 'consult_folder', side_effect=lambda brief, when=None: folder(brief, stamp)):
            first, _ = self.send()
            second, _ = self.send()
        self.assertNotEqual(first['out'], second['out'])


class TheRunnerSendsOnceAndTellsTheParent(Base):
    CLIENT = ('import json, pathlib, sys\n'
              'out = pathlib.Path(sys.argv[1])\n'
              'if sys.argv[2] == "refuse":\n'
              '    print("The ChatGPT Web bridge is not running; nothing was sent.", file=sys.stderr); sys.exit(1)\n'
              'out.mkdir()\n'
              '(out / "response.md").write_text("Defect: calc.py line 3 divides by zero.", encoding="utf-8")\n'
              '(out / "state.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")\n')

    def job(self, name, how):
        out = self.root / f'{name}-out'
        return second_opinion.write_job(name, [sys.executable, '-c', self.CLIENT, str(out), how], out,
                                        parent_id='parent-a', notify=True, label='chatgpt-web/advisor', title='Review')

    def test_the_answer_reaches_the_parent_once_as_advice_and_a_second_run_sends_nothing(self):
        # Rule (second_opinion.run): the client runs once (the job's start marker refuses a second run), the parent gets
        # one message under an id derived from the job with the answer and the advice note; a prompt that was not sent
        # is told as such.
        sent = []
        answer = lambda payload: sent.append(payload) or {'ok': True, 'sent': True}     # noqa: E731
        job = self.job('j1', 'answer')
        result, code = second_opinion.run(job, send=answer)
        self.assertEqual((result['status'], code, result['notice']['sent']), ('completed', 0, True))
        [payload] = sent
        self.assertEqual((payload['operation'], payload['parent_id']), ('send_notice', 'parent-a'))
        self.assertEqual(payload['message_id'], hashlib.sha256(b'agentcompass-second-opinion:j1').hexdigest())
        self.assertIn('divides by zero', payload['text'])
        self.assertIn(second_opinion.ADVICE, payload['text'])
        again, _ = second_opinion.run(job, send=answer)
        self.assertEqual((again['status'], len(sent)), ('already_started', 1))
        refused, code = second_opinion.run(self.job('j2', 'refuse'), send=answer)
        self.assertEqual((refused['status'], code), ('not_sent', 1))
        self.assertIn('nothing was sent', sent[-1]['text'])
        self.assertIn('bridge is not running', sent[-1]['text'])

    def test_a_notice_the_host_did_not_take_is_retried_under_its_id_and_a_second_run_delivers_it(self):
        # Rule (second_opinion.run, redeliver): a notice the host did not take is retried, each retry asking the bridge
        # to look for its id first (check_first) so it is never a second message; a second run of the job sends nothing
        # to the advisor and delivers a notice the first run could not.
        calls = []

        def host(payload):
            calls.append(payload)
            return {'ok': True, 'sent': True} if payload.get('check_first') else {'ok': False, 'error': 'daemon unavailable'}

        with patch.object(second_opinion, 'NOTICE_RETRY_SECONDS', (0,)):
            result, _ = second_opinion.run(self.job('j4', 'answer'), send=host)
        self.assertTrue(result['notice']['sent'])
        self.assertEqual([c.get('check_first') for c in calls], [None, True])
        self.assertEqual(len({c['message_id'] for c in calls}), 1)
        down = lambda payload: calls.append(payload) or {'ok': False, 'error': 'daemon unavailable'}  # noqa: E731
        with patch.object(second_opinion, 'NOTICE_RETRY_SECONDS', ()):
            job = self.job('j5', 'answer')
            result, _ = second_opinion.run(job, send=down)
        self.assertFalse(result['notice']['sent'])
        again, _ = second_opinion.run(job, send=host)
        self.assertEqual((again['status'], again['notice']['sent'], calls[-1]['check_first']),
                         ('already_started', True, True))
        self.assertIn('divides by zero', calls[-1]['text'])


    def test_a_run_whose_first_run_was_stopped_half_way_tells_the_parent_from_the_folder_and_sends_nothing(self):
        # Rule (second_opinion.resume): a job whose start marker names a runner that is gone and that left no result is
        # finished by the next run from the client's output folder once the client has ended: one notice under the
        # job's id, as a retry; the client is never run again. A first run that still runs is left to tell it itself.
        ended = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.5)'])
        gone = {'pid': ended.pid, 'started': registry.process_started(ended.pid)}
        ended.wait()
        out, again = self.root / 'j6-out', self.root / 'client-ran-again'
        job = second_opinion.write_job('j6', [sys.executable, '-c', f'open({str(again)!r}, "w")'], out,
                                       parent_id='parent-a', notify=True, label='chatgpt-web/advisor', title='Review')
        out.mkdir()
        (out / 'response.md').write_text('Defect: calc.py line 3 divides by zero.', encoding='utf-8')
        (out / 'state.json').write_text(json.dumps({'status': 'completed'}), encoding='utf-8')
        marker = job.with_suffix('.started')
        sent = []
        send = lambda payload: sent.append(payload) or {'ok': True, 'sent': True}     # noqa: E731
        marker.write_text(json.dumps({'pid': os.getpid(), 'started': registry.process_started(os.getpid())}),
                          encoding='utf-8')
        self.assertEqual((second_opinion.run(job, send=send)[0]['status'], sent), ('already_started', []))
        marker.write_text(json.dumps(dict(gone, client=gone)), encoding='utf-8')
        result, code = second_opinion.run(job, send=send)
        self.assertEqual((result['status'], code, result['notice']['sent']), ('completed', 0, True))
        [payload] = sent
        self.assertEqual((payload['message_id'], payload['check_first']),
                         (hashlib.sha256(b'agentcompass-second-opinion:j6').hexdigest(), True))
        self.assertIn('divides by zero', payload['text'])
        self.assertTrue(job.with_suffix('.result.json').is_file())
        self.assertFalse(again.exists())


class ASecondOpinionThatSendsNothingHoldsNoSeat(Base):
    CLIENT = TheRunnerSendsOnceAndTellsTheParent.CLIENT

    def test_a_runner_that_never_starts_or_a_client_that_ends_before_its_record_frees_the_seat(self):
        # Rule (roll.send_second_opinion, second_opinion.run -> release_seat): the seat roll records is freed when nothing
        # was sent: the runner did not start, or the client ended before its output folder held a record (which the
        # registry would otherwise read as sent, dispatch_registry.consult_not_sent).
        accounts = account_fleet.load_accounts()

        def counted(dispatch_id):
            return [r['at'] is not None for r in registry.launch_records(accounts) if r['dispatch_id'] == dispatch_id]

        with patch.object(host_job, 'ends_children', return_value=False),                 patch.object(second_opinion, 'start', side_effect=OSError('no executable')):
            res, code = roll.with_second_opinion(self.args(), dict(RollSendsItBesideTheWorker.LAUNCHED), 0, plan(),
                                                 {'task_id': 't-1'}, 'b', 'parent-a', 'paseo', None)
        self.assertIn('no executable', res['second_opinion']['said'])
        [row] = [r for r in registry.read_dispatches() if r.get('decision_id') == 'd-test/second-opinion']
        self.assertEqual(counted(row['dispatch_id']), [False])
        out = self.root / 'j3-out'
        seat = registry.record_external_launch('chatgpt-web', 'j3', 'd-j3/second-opinion', advisor_bundle()[1],
                                               parent_id='parent-a', consult_out=str(out))
        self.assertEqual(counted(seat['dispatch_id']), [True])
        job = second_opinion.write_job('j3', [sys.executable, '-c', self.CLIENT, str(out), 'refuse'], out,
                                       parent_id='parent-a', notify=True, label='chatgpt-web/advisor', title='Review',
                                       dispatch_id=seat['dispatch_id'])
        sent = []
        result, _ = second_opinion.run(job, send=lambda payload: sent.append(payload) or {'ok': True, 'sent': True})
        self.assertEqual((result['status'], counted(seat['dispatch_id'])), ('not_sent', [False]))
        self.assertIn('its seat is free again', sent[-1]['text'])


class TheSecondReaderIsToldTheChange(Base):
    def test_it_is_told_the_base_the_commits_and_files_between_and_that_a_comparison_gives_counts_only(self):
        # Rule (workspace_transfer.review_change, review_section): the base is the newest commit of the workspace's
        # history a public remote holds; the commits after it are counted (their messages named only for a public
        # commit) and the sendable files that differ are named with their counts; a reader whose connector is granted
        # is told that its comparison of two commits gives counts and no patch text, one without it that it cannot read
        # the base. A base no stranger can read is said, not guessed.
        ws = self.root / 'r'
        ws.mkdir()
        git(ws, 'init', '-q')
        (ws / 'calc.py').write_text('x = 1\n', encoding='utf-8')
        (ws / 'old.py').write_text('gone = 1\n', encoding='utf-8')
        git(ws, 'add', '-A')
        git(ws, 'commit', '-q', '-m', 'base')
        git(ws, 'remote', 'add', 'origin', 'https://git.example.org/o/r.git')
        git(ws, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        base = subprocess.run(['git', '-C', str(ws), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        (ws / 'calc.py').write_text('x = 1\ny = 2\n', encoding='utf-8')
        git(ws, 'rm', '-q', 'old.py')
        git(ws, 'commit', '-q', '-am', 'add y')
        (ws / '.env').write_text('KEY=1\n', encoding='utf-8')
        git(ws, 'add', '-f', '.env')
        git(ws, 'commit', '-q', '-m', 'add env')
        state = wt.read(roll.host_placement.canonical_dir(ws), probe=lambda address: False)
        change = wt.review_change(state, probe=lambda address: True)
        self.assertEqual((change['base']['commit'], change['base']['url']), (base, 'https://git.example.org/o/r.git'))
        self.assertEqual((change['commits'], change['count']), (None, 2))
        self.assertEqual(change['files'], [('calc.py', '1', '0'), ('old.py', '0', '1')])
        text = wt.review_section(change, {'mode': 'transfer'})
        for fact in (base, state['commit'], 'Commits between them: 2, on this machine only', 'calc.py +1 -0',
                     'old.py +0 -1 (deleted)', 'counts per file and no patch text'):
            self.assertIn(fact, text)
        for held in ('.env', 'add y'):      # an unpushed commit's message stays on this machine, as its history does
            self.assertNotIn(held, text)
        public = wt.review_change(dict(state, fetch={'url': 'https://git.example.org/o/r.git'}))
        self.assertIn('add env', wt.review_section(public, {'mode': 'fetch'}))
        packet = wt.review_section(change, {'mode': 'packet'})
        self.assertIn('which you cannot read in this conversation', packet)
        self.assertNotIn('through your connector', packet)
        unread = wt.review_change(state, probe=lambda address: False)
        self.assertIsNone(unread['base'])
        self.assertIn('No base you can read', wt.review_section(unread, {'mode': 'transfer'}))


if __name__ == '__main__':
    unittest.main()
