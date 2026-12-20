"""A read-only review's second opinion: the advisor of its kind reads the same brief beside the worker.

A row that declares itself an advisor (`advisor_only`) for the review's kind (`advisor_for`) is never the worker of a
read-only review chosen by automatic routing (candidate_eval.SECOND_OPINION); `roll` launches the worker and, when the
advisor is open for the brief by the gates the plan already applied, sends the advisor the same brief and commit as a
consultation (`route` reads those gates; roll composes the prompt and the job).

The consultation runs as `agentcompass second-opinion --job <file>`: started in the background when the parent is a Paseo
session and the host leaves a command's processes running after it (host_job), else handed to the parent as the one
command that finishes it. It sends the prompt once (the consultation client refuses an output folder that exists, and
the job's start marker refuses a second run), waits for the client to end by its own states and times, and tells the
parent what became of it: on Paseo as a message, the way a worker's completion arrives; else on its own output.
"""
import argparse
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import time

if str(Path(__file__).resolve().parent) not in sys.path:     # run as `agentcompass second-opinion` (python -I)
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import account_fleet  # noqa: E402
import candidate_eval  # noqa: E402

STATE_DIR = Path(os.environ.get('ROUTER_STATE_DIR') or Path.home() / '.agent-compass').expanduser()
JOBS_DIR = STATE_DIR / 'second-opinions'
# The consultation client ends by its own states and times: up to 90 s to start the bridge, 600 s waiting for a busy
# surface, and a stream that may stay silent for up to 1800 s at a time (consult_bridge). A client still running after
# this is stopped, and what it said stays in its output folder.
RUN_SECONDS = 3 * 3600
NOTICE_INLINE = 8000        # an answer up to this long is in the notice whole, as a worker's final reply is
NOTICE_SUMMARY = 1500
NOTICE_PREFIX = 'agentcompass-second-opinion:'
NOTICE_RETRY_SECONDS = (60, 300)    # waits before the retries of a notice the host did not take
CLIENT_POLL_SECONDS = 10           # how often a run finishing a stopped one looks whether the client has ended
NOT_SENT = ('prepared', 'ui_preflight_failed', 'ui_surface_busy', 'not_sent')   # dispatch_registry.CONSULT_NOT_SENT
DECLINED = 'No second opinion: declined for this roll (--no-second-opinion).'
ADVICE = ('It is advice from a reader that ran nothing: no test or command was run and nothing was verified on any '
          'machine. Treat each finding as a lead to prove by a run before acting on it.')

SECTION = """## Second opinion (added by AgentCompass)

A worker that can run code was given this same brief and does the review it asks for. You are a second, independent
reader of a different model family, and your answer goes to the parent session beside that worker's report. Do not
produce the brief's deliverable in its form (no report file, no path to save to): answer in this conversation. For each
defect you find, name the file and the lines you read, say how sure you are and what run would prove it; say also where
you looked and found nothing wrong.
"""


def route(decision, accounts=None):
    """The advisor of this plan's read-only review: {'candidate', 'bundle', 'label', 'why'} with `why` None when the
    advisor is open for the brief by the gates the plan applied (every exclusion but those choosing the worker,
    candidate_eval.WORKER_CHOICE, and a free seat now), else what holds it. None when the brief is not a read-only review,
    when no row declares itself an advisor of its kind, or when the worker itself is such a row."""
    d_task = (decision.get('decision') or {}).get('task') or {}
    if not d_task.get('read_only_review'):
        return None
    accounts = accounts or account_fleet.load_accounts()
    kind = d_task.get('kind')

    def advises(bundle):
        info = account_fleet.model_spec(accounts, (bundle or {}).get('model')) if (bundle or {}).get('model') else {}
        return bool(info.get('advisor_only')) and kind in (info.get('advisor_for') or ())

    if advises(decision.get('selected_bundle')):
        return None
    found = []
    for c in decision.get('ranking') or ():
        if not isinstance(c, dict) or not advises(c.get('bundle')):
            continue
        held = [r for r in c.get('excluded') or () if r not in candidate_eval.WORKER_CHOICE]
        why = '; '.join(candidate_eval.said_exclusions({**c, 'excluded': held})) if held else None
        if why is None and c.get('available_in_hours'):
            at = _parse(decision.get('observed_at')) or datetime.now(timezone.utc)
            free = (at + timedelta(hours=float(c['available_in_hours']))).strftime('%Y-%m-%d %H:%M UTC')
            why = f"no seat is free until {free} (its {c.get('waiting_on') or 'quota'} window)"
        bundle = dict(c['bundle'], bundle_id=c.get('base_id') or c['id'])
        found.append({'candidate': c['id'], 'bundle': bundle, 'why': why,
                      'label': f"{bundle.get('provider')}/{bundle.get('model')}"})
    if not found:
        return None
    return next((f for f in found if f['why'] is None), found[0])


def _parse(value):
    try:
        at = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def held_line(found):
    return f"No second opinion: {found['label']} is out for this brief: {found['why']}."


def write_job(job_id, command, out, *, parent_id, notify, label, title, dispatch_id=None):
    """The job file the runner reads: the consultation command, its output folder, whom to tell and the registry row
    that holds its seat."""
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    path = JOBS_DIR / f'{job_id}.json'
    path.write_text(json.dumps({'job_id': job_id, 'command': [str(c) for c in command], 'out': str(out),
                                'parent_id': parent_id, 'notify': bool(notify), 'label': label, 'title': title,
                                'dispatch_id': dispatch_id, 'created_at': datetime.now(timezone.utc).isoformat()},
                               ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    return path


def release_seat(dispatch_id, parent_id, reason):
    """Free at once the advisor's seat the registry row holds for a consultation that sent nothing (the runner never
    started, or the client ended before its output folder held a record, which dispatch_registry.consult_not_sent holds
    for the client's time to send). Returns None when the seat is free, else why it is still counted."""
    if not dispatch_id:
        return None
    import dispatch_registry
    try:
        dispatch_registry.release(dispatch_id, parent_id, reason[:300], failed=True, not_sent='second_opinion_not_sent')
    except Exception as exc:     # noqa: BLE001 - said in the notice; the seat then ends with its cadence window
        return f'{type(exc).__name__}: {exc}'[:200]
    return None


def start(argv):
    """Start the runner in the background with no window (its children inherit a hidden console) and return its pid.
    Called only where the host leaves a command's processes running (host_job.ends_children is false)."""
    import host_job
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt' else 0
    process = host_job.popen_breakaway([str(a) for a in argv], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, creationflags=flags, start_new_session=os.name != 'nt')
    return process.pid


def outcome(out, code, log_text):
    """What became of the consultation, from the client's own record in its output folder (consult_bridge.main)."""
    out = Path(out)
    try:
        state = json.loads((out / 'state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    said = [line.strip() for line in (log_text or '').splitlines() if line.strip() and not line.lstrip().startswith('{')]
    reason = (said[-1] if said else f'the client exited {code}')[:300]
    status = state.get('status')
    if status == 'completed' and (out / 'response.md').is_file():
        return {'status': 'completed', 'answer': str(out / 'response.md')}
    if status == 'incomplete':
        return {'status': 'incomplete', 'reason': reason, 'partial': state.get('partial_response')}
    if not state or status in NOT_SENT:
        return {'status': 'not_sent', 'reason': state.get('detail') or reason}
    return {'status': 'unresolved', 'reason': reason, 'state': str(out / 'state.json')}


def notice(job, result):
    """The message the parent receives: what became of the second opinion, the answer itself when it is short, and that
    it is advice from a reader that ran nothing."""
    head = f"[AgentCompass second opinion] {job['label']} on the read-only review \"{job['title']}\": "
    status = result['status']
    if status == 'completed':
        text = Path(result['answer']).read_text(encoding='utf-8')
        body = (f"its answer ({len(text)} characters) is in {result['answer']}.\n{ADVICE}\n\n"
                + (f'Answer:\n{text}\n' if len(text) <= NOTICE_INLINE else
                   f'Beginning of the answer:\n{text[:NOTICE_SUMMARY]}\n...\n'))
    elif status == 'incomplete':
        body = (f"its answer could not be captured whole ({result['reason']}). "
                + (f"The part that arrived is in {result['partial']}: read it as incomplete. " if result.get('partial') else '')
                + f'Do not send the brief to it again.\n{ADVICE}\n')
    elif status == 'not_sent':
        body = (f"nothing was sent ({result['reason']}), so there is no second opinion this time"
                + (f"; its seat could not be freed ({result['seat']}) and counts until its window ends.\n"
                   if result.get('seat') else ' and its seat is free again.\n'))
    else:
        body = (f"whether the prompt was sent is not known ({result['reason']}); do not send it again: "
                f"{result['state']} says what the bridge saw.\n")
    return head + body


def deliver(job, text, send, retry=False):
    """Send the notice under an id derived from the job; a retry first looks for that id in the parent's timeline, so an
    attempt whose outcome was not known is never a second message."""
    message_id = hashlib.sha256((NOTICE_PREFIX + job['job_id']).encode()).hexdigest()
    try:
        answer = send({'operation': 'send_notice', 'parent_id': job['parent_id'], 'text': text,
                       'message_id': message_id, 'timeout_seconds': 60, **({'check_first': True} if retry else {})})
    except Exception as exc:     # noqa: BLE001 - the answer stays in its folder whatever the host says
        return {'sent': False, 'error': f'{type(exc).__name__}: {exc}'[:200]}
    answer = answer if isinstance(answer, dict) else {}
    return {'sent': bool(answer.get('sent') or answer.get('already')), 'message_id': message_id,
            **({'error': answer['error']} if answer.get('error') else {})}


def run(job_path, send=None):
    """Run one job: the consultation once, then the notice. Returns (result, exit code)."""
    job_path = Path(job_path)
    job = json.loads(job_path.read_text(encoding='utf-8'))
    marker = job_path.with_suffix('.started')
    me = {'pid': os.getpid(), 'started': _started(os.getpid()), 'at': datetime.now(timezone.utc).isoformat()}
    try:
        with open(marker, 'x', encoding='utf-8') as handle:
            handle.write(json.dumps(me))
    except FileExistsError:
        return resume(job, job_path, send)
    began = time.monotonic()
    with open(job_path.with_suffix('.log'), 'wb') as handle:
        try:
            client = subprocess.Popen(job['command'], stdin=subprocess.DEVNULL, stdout=handle, stderr=handle,
                                      creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        except OSError as exc:
            handle.write(f'{exc}\n'.encode())
            code = None
        else:
            # The client's process goes into the marker: a later run of a job whose runner died tells from it whether
            # the client still runs (resume).
            marker.write_text(json.dumps(dict(me, client={'pid': client.pid, 'started': _started(client.pid)})),
                              encoding='utf-8', newline='\n')
            try:
                code = client.wait(timeout=RUN_SECONDS)
            except subprocess.TimeoutExpired:
                client.kill()
                client.wait()
                code = None
    return finish(job, job_path, code, round(time.monotonic() - began), send)


def finish(job, job_path, code, seconds, send, retry=False):
    """What became of the consultation, from its output folder, told to the parent and saved as the job's result."""
    try:
        log_text = job_path.with_suffix('.log').read_text(encoding='utf-8', errors='replace')
    except OSError:
        log_text = ''
    result = dict(outcome(job['out'], code, log_text), out=job['out'], seconds=seconds)
    if result['status'] == 'not_sent' and (held := release_seat(job.get('dispatch_id'), job.get('parent_id'),
                                                                f"nothing was sent: {result['reason']}")):
        result['seat'] = held
    result['notice_text'] = notice(job, result)
    if job.get('notify') and job.get('parent_id'):
        result['notice'] = deliver(job, result['notice_text'], send or _host_call(), retry=retry)
        for wait in NOTICE_RETRY_SECONDS:
            if result['notice']['sent'] or result['notice'].get('error') == 'parent_unavailable':
                break
            time.sleep(wait)
            result['notice'] = deliver(job, result['notice_text'], send or _host_call(), retry=True)
    _save(job_path.with_suffix('.result.json'), result)
    return result, {'completed': 0, 'not_sent': 1, 'incomplete': 3}.get(result['status'], 3)


def resume(job, job_path, send=None):
    """A run of a job already started. The prompt is never sent again. A notice the first run could not deliver is
    delivered now; a first run whose process is gone without a result (stopped half-way) is finished here from the
    client's output folder, once the client has ended, its notice under the same id (as a retry). While the first run
    still runs, or cannot be told, it tells the parent itself."""
    result_path = job_path.with_suffix('.result.json')
    said = {'status': 'already_started', 'out': job['out'],
            'next': f"This second opinion was already started; nothing was sent again. Its answer arrives in {job['out']}."}
    if result_path.exists():
        return redeliver(job, result_path, send, said), 0
    try:
        first = json.loads(job_path.with_suffix('.started').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        first = {}
    if _runs(first) is not False:
        return said, 0
    deadline = (_parse(first.get('at')) or datetime.now(timezone.utc)) + timedelta(seconds=RUN_SECONDS)
    while isinstance(first.get('client'), dict) and _runs(first['client']) and datetime.now(timezone.utc) < deadline:
        time.sleep(CLIENT_POLL_SECONDS)
    return finish(job, job_path, None, None, send, retry=True)


def redeliver(job, result_path, send, said):
    """A notice the first run saved but could not deliver, delivered now (as a retry); else what the first run left."""
    try:
        done = json.loads(result_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        done = None
    if not (done and job.get('notify') and job.get('parent_id') and done.get('notice_text')
            and not (done.get('notice') or {}).get('sent')):
        return said
    done['notice'] = deliver(job, done['notice_text'], send or _host_call(), retry=True)
    _save(result_path, done)
    return dict(said, notice=done['notice'])


def _started(pid):
    import dispatch_registry
    return dispatch_registry.process_started(pid)


def _runs(process):
    """Whether the process a marker names still runs: True, False (certainly not), or None (cannot be told)."""
    import dispatch_registry
    return dispatch_registry.process_runs(process.get('pid'), process.get('started'))


def _host_call():
    import dispatch_flow
    return dispatch_flow.host_call


def _save(path, result):
    try:
        path.write_text(json.dumps(result, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agentcompass second-opinion', description=__doc__)
    parser.add_argument('--job', type=Path, required=True, help='the job file roll wrote')
    args = parser.parse_args(argv)
    result, code = run(args.job)
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == '__main__':
    sys.exit(main())
