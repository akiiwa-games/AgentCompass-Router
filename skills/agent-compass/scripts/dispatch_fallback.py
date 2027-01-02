"""Retry or relaunch a Paseo dispatch whose chosen model failed, so the parent hears only the final outcome.

Owner requirement (2026-11-10): "roll首选模型失败时，重试和自动选第二个模型都自己做好，不要让主会话自己重试。"

Contract:
- Covered failures of one attempt (`failure_of`): a create Paseo confirms failed (a provider INVALID_MODEL included;
  model_latch then holds that model) or a bundle refused at prepare/claim (registry.CapacityChanged: an exclusion that
  appeared since the plan, such as a live model list that dropped it, a launch floor or a disabled account); a worker that
  ended in error; a provider that kept retrying (`provider_retry_stuck`, only when the bridge's stop took); a turn the
  provider failed (`provider_turn_failed`, e.g. 429 or an exhausted quota). What a provider failure blocks is the
  System-One classifier's scope that provider_retry recorded for that dispatch (model, account, transient, unknown):
  this module reads the scope and nothing else, no message text, no model or provider names.
- Not covered, reported to the parent as before: scope `task_input` (the brief's own input) and `none` (the worker's own
  error), a stop that did not take (the worker may still be running), a removed or finished worker, a launch the host
  refused before creating anything for reasons of its own (parent, notifier), and every non-Paseo surface.
- Transient: the same bundle once more after its provider_retry backoff, when that wait fits the task's `can_wait_hours`
  (none given: nothing waits and the next candidate starts now). Nothing sleeps through the wait: the step records the
  retry time (`scheduled`) and returns; the failed attempt's watcher, or any later launch/observe of the brief
  (`resume_due`), runs `handle` again once it is due. The failed attempt's claim and the first dispatch's guard both
  last until then, so no other observer relaunches it meanwhile. The guard lasts as long as the task can wait
  (can_wait_hours); a retry nobody started by then is retired (`retry_expired`), never run beside a new dispatch of
  the brief. The parent's release of the dispatch cancels a scheduled retry (registry.retire_scheduled), and a parent
  follow-up that resumes a failed attempt's worker retires any pending retry or switch (`resumed`) and restores that
  attempt as `current`. A forced route (FORCED_ROUTES: the model the owner named, `roll --model` or `record
  --constraint user_override`; a project rule or user instruction, `record --constraint hard_constraint`) follows the same
  can_wait_hours rule and is never moved to another model: when its backoff does not fit, the parent is told
  (`owner_named` for the owner's model, `not_relaunched` saying the forced route could not start for a rule's). A worker
  the caller named (`roll --resume`, constraint `explicit_resume`) is never retried on a new worker nor replaced: its
  failure is reported as it is (`worker_named`).
- Otherwise: allocation runs again on the original decision's allocation task (its classifier profile, needs such as
  local_only, fast) with every bundle that failed in this dispatch marked unavailable; the classifier is not asked
  again. The winner is launched with the first dispatch's title, workspace, cwd, access, parent and the original prompt,
  prefixed by a note naming the failed attempts and asking the worker to check the workspace before continuing.
- One worker per brief: a relaunch is prepared only after the failed attempt is terminal and confirmed dead (create
  failed, or the worker ended in error, or the bridge's stop was confirmed), and `Chain.run` rechecks the failed
  attempt's host status via `dispatch_flow.reconcile` before launching so a worker the parent resumed never gets a
  sibling. Between attempts the first dispatch carries a guard (registry.fallback_guard) so the parent or another
  observer cannot start the brief a second time. A failed attempt is claimed once (`handled`), so two observers never
  relaunch it twice.
- Bound: every failure puts its bundle in the dispatch's excluded set (a transient one after its single same-bundle
  retry), and allocation never returns an excluded bundle, so one dispatch makes at most (startable candidates +
  transient retries) attempts, and ends `blocked` with every attempt's cause once allocation has nothing left.
- A promise is kept or answered: `Chain.next_attempt` owns one next attempt from choosing it (re-plan or same-model
  retry) to its launch. Anything in it that fails before a create is sent releases what it prepared and ends the
  dispatch `not_relaunched`, so no prepared row is left for a later observation to start; a re-plan that answers an
  error (no profile to plan with, for one) ends there too, saying so, never `blocked`. A launch that fails after the
  create may have been sent keeps that attempt as `current`: observing the dispatch settles it, and nothing else starts.
  The failure's text is the one `route_judge.failure_cause` allows; the ledger line keeps its kind (`error_kind`:
  `internal` for a defect of AgentCompass, told apart in the parent's text too), its class and its stack frames, never
  its message (`frames`). Every final result
  after which nothing runs the brief (NOTHING_RUNS) carries its own text, and that text is what the parent reads: roll's
  answer when roll ran the step, the watcher's one notice when the watcher did, and any later observation of the
  dispatch.
- Bookkeeping: each attempt is its own registry row with its own decision, lease, labels and holds, linked by
  `attempt_of` (the first dispatch, the id the parent holds) and `previous_attempt`; the first dispatch keeps
  `fallback` = {state, current, attempts, handled, outcome}. Each step writes a `stage: fallback` ledger line and each
  re-plan its own plan line. A failed row is terminal, so its lease is released before the next attempt takes one.
"""
import argparse
import json
import os
import traceback
from pathlib import Path
from datetime import timedelta

import dispatch_registry as registry

PROVIDER_FAILURES = ('provider_retry_stuck', 'provider_turn_failed')
TRANSIENT = 'transient'
NOT_COVERED_SCOPES = ('none', 'task_input')
# The constraints of a forced route: the one place that says a route may not be substituted by another model. The owner's
# own naming (`roll --model`, `record --constraint user_override`) and a project rule or user instruction (`record
# --constraint hard_constraint`, its --basis says which). Either is retried only as the rule allows (a transient failure
# whose backoff fits can_wait_hours), never relaunched on another model.
FORCED_ROUTES = ('user_override', 'hard_constraint')


def forced_route(decision):
    """The constraint that forces this decision's route (FORCED_ROUTES), or None when a relaunch may choose again."""
    constraint = (decision or {}).get('constraint')
    return constraint if constraint in FORCED_ROUTES else None


class NotReplanned(Exception):
    """The re-plan answered an error code instead of a route or `none` (`scorer_unavailable`: a stored task with no
    profile to plan with): the next attempt cannot be chosen, which is not "no candidate left"."""

    def __init__(self, error):
        super().__init__(f'the stored task could not be planned again ({error})')


# The sentence beside `disabled` and `unsettled`, for a person who runs the action: the watcher branches on `action`
# alone and the bridge keeps no other key of these two.
DISABLED_MEANING = ('Automatic retry and relaunch of a failed attempt is off on this machine (AGENTCOMPASS_ROLL_FALLBACK=off), '
                    'so nothing was retried or relaunched; the parent is told of the failure as it is.')
UNCLOSED_MEANING = ('Nothing was changed: the attempt was not closed, because {why}. Only the watcher of an attempt whose '
                    'covered failure its fallback step could not finish closes it this way. Observe the dispatch with '
                    '--dispatch-action reconcile.')
UNSETTLED_MEANING = ('This dispatch has not ended (state {state}), and only an attempt that ended in a failure is retried or '
                     'relaunched, so nothing was done. Observe it with --dispatch-action reconcile.')


def enabled():
    return os.environ.get('AGENTCOMPASS_ROLL_FALLBACK', '').strip().lower() != 'off'


def notification_dir():
    return Path(os.environ.get('ROUTER_STATE_DIR') or Path.home() / '.agent-compass') / 'paseo-notifications'


def failure_of(row):
    """What ended one attempt: {covered, kind ('switch' | 'transient' | None), label, scope}."""
    state, code = row.get('state'), row.get('failure_code')
    if row.get('not_sent'):
        # The host refused the launch before it sent anything: no worker ran, so there is no worker failure to cover.
        return {'covered': False, 'kind': None, 'scope': None, 'label': f"not_sent:{row['not_sent']}"}
    if state == 'create_failed':
        import launch_failures
        creation = row.get('creation') or {}
        cause = row.get('failure_class') or ('outcome_unknown' if creation.get('phase') == 'failed'
                                             else creation.get('phase') or 'unknown')
        covered = bool(launch_failures.candidate_failure_class(row.get('failure_class'), code))
        return {'covered': covered, 'kind': 'switch' if covered else None, 'scope': None,
                'label': ':'.join(str(p) for p in ('create_failed', cause, code) if p)}
    if state != 'failed' or not row.get('agent_id'):
        reason = next((e.get('reason') for e in reversed(row.get('events') or ()) if e.get('reason')), None)
        return {'covered': False, 'kind': None, 'scope': None, 'label': ':'.join(p for p in (state, reason) if p)}
    if code in PROVIDER_FAILURES:
        if (row.get('failure_detail') or {}).get('cancelled') is False:
            return {'covered': False, 'kind': None, 'scope': None, 'label': f'{code}:stop_failed'}
        import provider_retry
        scope = provider_retry.dispatch_scope(row['dispatch_id']) or 'unknown'
        if scope in NOT_COVERED_SCOPES:
            return {'covered': False, 'kind': None, 'scope': scope, 'label': f'{code} (classifier scope {scope})'}
        if sign_in := provider_retry.auth_receipt(row['dispatch_id']):
            return {'covered': True, 'kind': 'switch', 'scope': 'account',
                    'label': 'inference authentication failed', 'detail': sign_in}
        return {'covered': True, 'kind': TRANSIENT if scope == TRANSIENT else 'switch', 'scope': scope,
                'label': f'{code} (classifier scope {scope})'}
    if code == 'task_input_rejected':
        return {'covered': False, 'kind': None, 'scope': 'task_input', 'label': code}
    if code == 'worker_turn_failed':
        return {'covered': False, 'kind': None, 'scope': 'none', 'label': code}
    if code is None:
        return {'covered': True, 'kind': 'switch', 'scope': None, 'label': 'worker_error'}
    return {'covered': False, 'kind': None, 'scope': None, 'label': str(code)}


def refused(exc):
    import route_judge
    return {'covered': True, 'kind': 'switch', 'scope': None, 'label': 'refused_before_launch',
            'detail': route_judge.failure_cause(exc)}


def refusals():
    """The exception types this repository raises on purpose to refuse a request (their text is a rule's own): a
    next attempt stopped by one is `refused`; any other ValueError is a defect (`internal`)."""
    import host_placement
    import host_policy
    import launch_values
    import state_upgrade
    import task_intake
    return (registry.Refused, host_placement.InvalidWorkspace, host_policy.HostPolicyError, launch_values.LaunchValueError,
            task_intake.InvalidCallerProfile, state_upgrade.StateIssue)


def frames(exc):
    """What the ledger keeps of an exception that stopped a step: its class and its stack frames (file, line and function
    of each, innermost last), never its message, which may carry a host's reply, a token or transcript text, nor a
    source line. The text the owner allows out (route_judge.failure_cause) is the line's `error`."""
    lines = [f'{frame.filename}:{frame.lineno} in {frame.name}' for frame in traceback.extract_tb(exc.__traceback__)]
    return {'error_type': type(exc).__name__, 'traceback': '\n'.join(lines)[-4000:]}


def bundle_view(bundle):
    bundle = bundle or {}
    return {k: bundle.get(k) for k in ('bundle_id', 'provider', 'account', 'model', 'effort') if bundle.get(k)}


def hold_key(bundle):
    import provider_retry
    try:
        entry = provider_retry.entry_for(bundle, provider_retry.active(now=registry.utcnow()))
    except OSError:
        return None
    return provider_retry.entry_key(entry) if entry else None


def line(attempt, following=None):
    head = f"attempt {attempt['attempt']}: {attempt.get('model')} on {attempt.get('account')}"
    if not attempt.get('failure'):
        return head + (' (current attempt)' if attempt.get('dispatch_id') else '')
    text = f"{head} failed: {attempt['failure']}" + (f" ({attempt['detail']})" if attempt.get('detail') else '')
    if following is None:
        return text
    if following.get('bundle_id') == attempt.get('bundle_id'):
        return text + '; retried the same model after its backoff'
    return text + f"; switched to {following.get('model')} on {following.get('account')}"


def lines(attempts):
    return [line(a, attempts[i + 1] if i + 1 < len(attempts) else None) for i, a in enumerate(attempts)]


def relaunch_prompt(base, attempts):
    failed = [f"- attempt {a['attempt']}: model {a.get('model')} on account {a.get('account')} failed with "
              f"{a.get('failure')}" for a in attempts if a.get('failure')]
    return ('AgentCompass note: earlier attempts at this brief stopped before finishing:\n' + '\n'.join(failed) +
            '\nThey may have left work in this workspace. Before you start, check its state (uncommitted changes, '
            'partial commits on the branch, files the brief names) and continue from it rather than starting over or '
            'discarding it.\n\n---\n\n' + base)


def write_attempts_file(dispatch_id, root_id, attempt_lines):
    """What the new attempt's watcher puts in the parent's notification (paseo_dispatch_bridge.mjs attemptsNote)."""
    folder = notification_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'{dispatch_id}.json.attempts').write_bytes(
            json.dumps({'root_dispatch_id': root_id, 'lines': attempt_lines}, ensure_ascii=False).encode('utf-8'))
    except OSError:
        pass  # the notification then names only this attempt; the registry still has the whole chain


def lease_end(stamp):
    try:
        return registry.stamp(registry.parse(stamp) + timedelta(seconds=registry.RUN_LEASE)) if stamp else None
    except ValueError:
        return None


class AlreadyHandled(Exception):
    def __init__(self, outcome):
        super().__init__('already handled')
        self.outcome = outcome


class Unclosable(Exception):
    """The attempt a closing claim names is not one a fallback step may close (dispatch_registry.unclosable)."""
    def __init__(self, why, state):
        super().__init__(why)
        self.why, self.state = why, state


def _effective_access(decision):
    """Resolve effective launch access from a stored decision's effective needs/profile (raw profile stays intact)."""
    decision = decision if isinstance(decision, dict) else {}
    alloc_task = decision.get('allocation_task') if isinstance(decision.get('allocation_task'), dict) else {}
    raw_task = decision.get('task') if isinstance(decision.get('task'), dict) else {}
    for src in (alloc_task, raw_task):
        src_needs = src.get('needs') if isinstance(src.get('needs'), dict) else {}
        if isinstance(src_needs.get('read_only_review'), bool):
            return 'read_only' if src_needs['read_only_review'] else 'write'
    profile = (
        alloc_task.get('profile')
        if isinstance(alloc_task.get('profile'), dict)
        else (raw_task.get('profile') if isinstance(raw_task.get('profile'), dict) else None)
    )
    if isinstance(profile, dict):
        if profile.get('read_only_review') is True or profile.get('work_kind') == 'code_audit':
            return 'read_only'
        if profile.get('access') in ('read-only', 'read_only'):
            return 'read_only'
    return 'write'


class Chain:
    """The attempts of one brief, from its first dispatch (`root`) or, before any row exists, from its decision."""

    def __init__(self, decision, launch, *, root=None, access=None, workspace=None, cwd=None,
                 judge=None, host=None):
        if judge is None:
            import route_judge as judge
        self.judge, self.host = judge, host
        self.decision = decision
        self.forced_by = forced_route(decision)
        self.owner_named = self.forced_by == 'user_override'
        self.basis = decision.get('basis')
        # `roll --resume <id>` named a worker, not a route: no other worker, and no retry on a new one, replaces it.
        self.worker_named = decision.get('constraint') == 'explicit_resume'
        task = dict(decision.get('allocation_task') or decision['task'])
        task.pop('chain', None)   # a relaunch is a new worker, never a resume
        self.task = task
        self.parent = decision['parent_id']
        self.launch = launch
        self.access = _effective_access(decision) if access is None else access
        self.workspace, self.cwd = workspace, cwd
        self.root = root
        self.reads = None    # roll.DecisionReads of this chain's relaunches, made when the first is planned
        fallback = (root or {}).get('fallback') or {}
        self.attempts = [dict(a) for a in fallback.get('attempts') or ()]
        if root is not None and not self.attempts:
            self.attempts = [self.entry(root['bundle'], root)]

    @classmethod
    def of(cls, root, **kwargs):
        request = root['request']
        base = root.get('fallback_prompt') or request['initialPrompt']
        launch = {'title': request['title'], 'initialPrompt': base,
                  **({'cwd': request['cwd']} if request.get('cwd') else {})}
        return cls(registry.decision_record(root['decision_id']), launch, root=root, access=root.get('access', 'write'),
                   workspace=root.get('workspace'), cwd=root.get('cwd') or request.get('cwd'), **kwargs)

    @property
    def root_id(self):
        return self.root['dispatch_id'] if self.root else None

    def entry(self, bundle, row=None):
        return {'attempt': len(self.attempts) + 1, **bundle_view(bundle),
                **({'dispatch_id': row['dispatch_id'], 'decision_id': row['decision_id']} if row else {})}

    def recorded_earlier(self):
        """True when this brief's decision was recorded by an earlier version (dispatch_registry.earlier_version): it is
        neither replanned nor read again (`dispatch_registry.prepare` refuses the same decision), so its relaunch ends
        here with a reason."""
        return registry.earlier_version(self.task) is not None

    def failed(self, attempt, failure, row=None):
        attempt.update(failure=failure['label'], kind=failure['kind'], covered=failure['covered'],
                       **({'scope': failure['scope']} if failure.get('scope') else {}),
                       **({'detail': failure['detail']} if failure.get('detail') else {}),
                       **({'state': row['state'], 'agent_id': row.get('agent_id')} if row else {}))
        if failure['covered']:
            held = hold_key({k: attempt.get(k) for k in ('account', 'provider', 'model')}) if failure['scope'] else None
            if held:
                attempt['hold'] = held

    def excluded(self):
        """Bundles this dispatch must not start again: each covered failure's, a transient one once retried."""
        out = set()
        for a in self.attempts:
            if not a.get('covered') or not a.get('bundle_id'):
                continue
            if a.get('kind') != TRANSIENT or self.transient_tries(a['bundle_id']) > 1 or not self.can_retry(a):
                out.add(a['bundle_id'])
        return out

    def transient_tries(self, bundle_id):
        return sum(1 for a in self.attempts if a.get('bundle_id') == bundle_id and a.get('kind') == TRANSIENT)

    def can_retry(self, attempt):
        """The same rule for every model, the owner's included: the backoff must fit the task's can_wait_hours."""
        return self.backoff(attempt) <= float(self.task.get('can_wait_hours') or 0) * 3600

    def backoff(self, attempt):
        """Seconds until provider_retry lets this model be tried again; its own first backoff when nothing is held."""
        import provider_retry
        try:
            entry = provider_retry.entry_for({k: attempt.get(k) for k in ('account', 'provider', 'model')},
                                             provider_retry.active(now=registry.utcnow()))
        except OSError:
            entry = None
        due = provider_retry.due_at(entry) if entry else None
        if due is not None:
            return max(0.0, (due - registry.utcnow()).total_seconds())
        return float(provider_retry.retry_seconds(1))

    def ledger(self, action, attempt, **extra):
        import decision_ledger
        try:
            decision_ledger.append_ledger({'v': 1, 'at': registry.stamp(registry.utcnow()), 'stage': 'fallback',
                                      'action': action, 'parent_id': self.parent, 'task_id': self.task.get('task_id'),
                                      'root_dispatch_id': self.root_id, 'attempt': attempt.get('attempt'),
                                      'failed': {k: attempt.get(k) for k in (
                                          'dispatch_id', 'bundle_id', 'provider', 'account', 'model', 'effort',
                                          'failure', 'scope', 'hold', 'detail') if attempt.get(k)}, **extra})
        except Exception:   # noqa: BLE001 - auditing never stops a relaunch
            pass

    def save(self, state, **fields):
        if not self.root:
            return None
        attempts = [dict(a) for a in self.attempts]

        def change(fallback):
            fallback.update(state=state, attempts=attempts, lines=lines(attempts), **fields)
            if state not in ('retrying', 'relaunching'):
                fallback.pop('until', None)
            fallback.pop('released_at', None)
            if state == 'relaunching':
                # The step launching the next attempt: its guard binds while this process runs (registry.relaunch_held).
                fallback['holder'] = registry.process_identity()
            else:
                fallback.pop('holder', None)
            if state != 'retrying':
                fallback.pop('retry_at', None)
                fallback.pop('retry_of', None)
        self.root = registry.update_fallback(self.root['dispatch_id'], change)
        return self.root

    def claim(self, failed_id, closing=False):
        """Only one observer handles a failed attempt; a second gets the first one's outcome. Returns True when the
        claim is the scheduled same-bundle retry falling due (run it with resume=True), False for a fresh failure.

        A step in progress holds its claim while its own process runs, however long (the claim names it:
        registry.step_binds); a scheduled retry holds until its retry time (no observer may take a failure over while
        its backoff is still being waited out). Only a claim no longer held (its holder ended or released it; a claim
        naming no holder, written by older code, that outlived its lease) or a scheduled retry that is due may be taken.

        A scheduled retry only runs while the first dispatch's guard holds (fallback `until`, see `schedule`): the
        guard is what keeps the brief from being dispatched again, so a retry found due after it lapsed is retired
        (`retry_expired`) in this same transaction instead, and a fresh dispatch of the brief and this retry never both
        run. Taking a due retry renews the guard, so it cannot lapse between the claim and the relaunch's own guard.

        `closing` (abandon): the claim is taken only on an attempt a fallback step may close, decided on the attempt's
        row as this same transaction reads it (dispatch_registry.unclosable); otherwise nothing is written and
        Unclosable is raised."""
        claimed = {}

        def change(fallback, attempt=None):
            now = registry.utcnow()
            handled = dict(fallback.get('handled') or {})
            before = claimed['before'] = handled.get(failed_id)
            action = (before or {}).get('action')
            due = action == 'scheduled' and not registry.later(before.get('retry_at'), now)
            stale = action == 'pending' and not registry.claim_held(
                {**before, 'until': before.get('until') or lease_end(before.get('at'))}, now)
            resume = due or (stale and bool(before.get('resume')))
            if resume and fallback.get('retry_of') == failed_id and not registry.later(fallback.get('until'), now):
                registry.retire_scheduled(fallback, now, 'retry_expired', RETRY_EXPIRED_NEXT, self.root_id)
                claimed['before'] = fallback['handled'][failed_id]
                claimed['take'] = False
                return
            claimed['take'] = before is None or due or stale
            if claimed['take'] and not closing and self.root is not None and not registry.takeover_allowed(self.root, now):
                claimed.update(take=False, expired_lifetime=True)
                return
            if claimed['take'] and closing:
                why = registry.unclosable(attempt)
                if why:
                    claimed.update(take=False, unclosable=(why, attempt.get('state')))
                    return
            if not claimed['take']:
                _heal_stale_relaunching(fallback, before, now)
            if claimed['take']:
                handled[failed_id] = {'action': 'pending', 'at': registry.stamp(now), 'until': registry.stamp(
                    now + timedelta(seconds=registry.RUN_LEASE)), 'holder': registry.process_identity(),
                    **({'resume': True} if resume else {})}
                claimed['resume'] = resume
                fallback['handled'] = handled
                if resume:
                    lease = registry.stamp(now + timedelta(seconds=registry.RUN_LEASE))
                    fallback['until'] = max(fallback['until'], lease, key=registry.parse)
        self.root = registry.update_fallback(self.root['dispatch_id'], change, attempt=failed_id if closing else None)
        if claimed.get('expired_lifetime'):
            raise AlreadyHandled(_close_expired_fallback(
                self.root, registry.utcnow(), failed_id=failed_id, check_pending=True, check_scheduled=True))
        if claimed.get('unclosable'):
            raise Unclosable(*claimed['unclosable'])
        before = claimed['before']
        if claimed['take']:
            return claimed['resume']
        if before.get('action') == 'pending':
            raise AlreadyHandled({'action': 'pending', 'root_dispatch_id': self.root_id,
                                  'detail': 'another observer is relaunching this attempt'})
        raise AlreadyHandled(before)

    def release(self, failed_id):
        """This process's step on `failed_id` stops without an outcome (an exception left `handle`): its claim and its
        relaunch guard end now, in one transaction, so the next step takes the attempt over at once instead of every
        observer waiting out RUN_LEASE for a step nobody runs. A claim another process took meanwhile is left alone."""
        if not self.root or not failed_id:
            return
        me = registry.process_identity()

        def change(fallback):
            now = registry.stamp(registry.utcnow())
            item = (fallback.get('handled') or {}).get(failed_id)
            if isinstance(item, dict) and item.get('action') == 'pending' and item.get('holder') == me:
                fallback['handled'] = {**fallback['handled'], failed_id: {**item, 'released_at': now}}
            if fallback.get('state') == 'relaunching' and fallback.get('holder') == me:
                fallback['released_at'] = now
        try:
            self.root = registry.update_fallback(self.root['dispatch_id'], change)
        except Exception:   # noqa: BLE001 - the registry cannot be written: the claim's lease still ends it
            pass

    def drop_unsent(self):
        """Taking over a step that stopped while it launched the next attempt (`relaunching`, no longer held:
        registry.relaunch_held): an attempt it prepared but never claimed sent nothing, so it is released and left out
        of the chain, and this step chooses the next attempt afresh. One already claimed may have reached the host and
        stays `current` (`launch_failed`); observing the dispatch settles it."""
        fallback = (self.root or {}).get('fallback') or {}
        current = fallback.get('current')
        if fallback.get('state') != 'relaunching' or not current or current == self.root_id \
                or registry.relaunch_held(fallback, registry.utcnow()):
            return
        try:
            if registry.inspect(current)['state'] != 'prepared':
                return
            registry.release(current, self.parent, 'relaunch_not_started', failed=True)
        except Exception:   # noqa: BLE001 - its prepare lease lapses on its own
            return
        self.attempts = [a for a in self.attempts if a.get('dispatch_id') != current]

    def outcome(self, failed_id, outcome):
        if not self.root or not failed_id:
            return outcome

        def change(fallback):
            fallback['handled'] = {**(fallback.get('handled') or {}), failed_id: outcome}
        self.root = registry.update_fallback(self.root['dispatch_id'], change)
        return outcome

    # The loop.

    def run(self, failure, row=None, bundle=None, resume=False):
        """From one failed attempt to the next live worker, a scheduled retry or a final state. `row` is the failed
        attempt's row (None when its bundle was refused before a row existed); `bundle` the refused bundle then.
        `resume`: the scheduled same-bundle retry of `row` is due (claim said so); it starts without deciding again."""
        failed_id = row['dispatch_id'] if row else None
        while True:
            attempt = next((a for a in self.attempts if row and a.get('dispatch_id') == row['dispatch_id']), None)
            if attempt is None:
                attempt = self.entry(bundle or row['bundle'], row)
                self.attempts.append(attempt)
            kept = len(self.attempts)
            if self.recorded_earlier():
                if not resume:
                    self.failed(attempt, failure, row)
                self.ledger('older_profile', attempt)
                return self.finish('older_profile', failure, failed_id)
            if self.worker_named and not resume:
                self.failed(attempt, failure, row)
                self.ledger('worker_named', attempt)
                return self.finish('worker_named', failure, failed_id)
            due, resume = resume, False
            if not due:
                self.failed(attempt, failure, row)
                if not failure['covered']:
                    self.ledger('declined', attempt)
                    return self.finish('declined', failure, failed_id)
            outcome = self.resume_outcome(attempt, failed_id, kept)
            if outcome:
                return outcome
            live = self.live_attempt(failed_id)
            if live:
                live_row = registry.inspect(live)
                self.save('relaunched', current=live)
                if live_row['state'] not in registry.TERMINAL:
                    try:
                        import dispatch_flow
                        dispatch_flow.ensure_watcher(live_row, host=self.host)
                    except Exception:   # noqa: BLE001 - best-effort watcher start
                        pass
                return self.outcome(failed_id, {'action': 'relaunched', 'dispatch_id': live,
                                                'root_dispatch_id': self.root_id, 'agent_id': live_row.get('agent_id'),
                                                'attempts': self.attempts, 'lines': lines(self.attempts),
                                                'detail': 'another attempt of this brief is live'})
            step = self.next_attempt(attempt, row, failed_id, kept, retry_due=due)
            if step[0] == 'again':
                _, row, bundle, failure = step
                continue
            return step[1]

    def next_attempt(self, attempt, row, failed_id, kept, retry_due=False):
        """One next attempt of the brief, owned from choosing it (re-plan, or the same-model retry: `retry_due`, the
        scheduled one fallen due) to its launch. ('again', row, bundle, failure) when the attempt failed in a way the
        chain goes on from (a bundle refused at prepare or claim, a worker that ended at once); ('done', outcome)
        otherwise. Anything that fails here before a create was sent releases what this step prepared and ends the
        dispatch `not_relaunched` (no prepared row is left for a later observation to start); a launch that fails after
        the create may have been sent keeps that attempt as `current`, which observing the dispatch settles."""
        import usage_reading
        label = 'retry_failed' if retry_due else 'replan_failed'
        try:
            choice = (self.same_bundle(attempt), 'retry_same', 0) if retry_due else self.next_choice(attempt)
        except NotReplanned as exc:
            return 'done', self.not_relaunched(attempt, None, 'not_replanned', exc, failed_id)
        except Exception as exc:   # noqa: BLE001 - nothing was sent yet: the brief ends here, and says why
            return 'done', self.not_relaunched(attempt, None, label, exc, failed_id)
        if choice is None:
            if self.forced_by == 'hard_constraint':
                self.ledger('not_relaunched', attempt, excluded=sorted(self.excluded()), forced_by=self.forced_by)
                return 'done', self.finish('not_relaunched', {'covered': True}, failed_id, forced=True)
            kind = 'owner_named' if self.owner_named else 'blocked'
            self.ledger(kind, attempt, excluded=sorted(self.excluded()))
            return 'done', self.finish(kind, {'covered': True}, failed_id)
        decision, how, wait = choice
        if how == 'scheduled':
            return 'done', self.schedule(attempt, wait, failed_id)
        if how == 'switch':
            outcome = self.resume_outcome(attempt, failed_id, kept)
            if outcome:
                return 'done', outcome
        new_bundle = decision['selected_bundle']
        self.ledger(how, attempt, next={'decision_id': decision['decision_id'], **bundle_view(new_bundle)})
        try:
            new = registry.prepare(decision['decision_id'], self.task, dict(
                self.launch, initialPrompt=relaunch_prompt(self.launch['initialPrompt'], self.attempts)),
                decision.get('usage') or usage_reading.usage_snapshot(None), access=self.access,
                workspace=self.workspace, cwd=self.cwd,
                attempt={'attempt_of': self.root_id, 'attempt': len(self.attempts) + 1,
                         'previous_attempt': (row or {}).get('dispatch_id')} if self.root else None)
        except registry.CapacityChanged as exc:
            return 'again', None, new_bundle, refused(exc)
        except Exception as exc:   # noqa: BLE001 - a writer appeared, the decision cannot dispatch, or anything else
            live = self.live_attempt(failed_id)
            if live:
                # Another attempt of this brief already runs (its own watcher reports): this failure is settled by
                # it, and the chain's record must keep pointing at it.
                self.save('relaunched', current=live)
                return 'done', self.outcome(failed_id, {'action': 'relaunched', 'dispatch_id': live,
                                                        'root_dispatch_id': self.root_id, 'attempts': self.attempts,
                                                        'lines': lines(self.attempts),
                                                        'detail': 'another attempt of this brief is live'})
            return 'done', self.not_relaunched(attempt, new_bundle, 'not_prepared', exc, failed_id)
        try:
            if self.root is None:
                # Refused before the first row existed: this attempt becomes the dispatch the parent holds.
                self.root = new
                self.attempts.append(self.entry(new_bundle, new))
                self.save('relaunching', current=new['dispatch_id'])
            else:
                self.attempts.append(self.entry(new_bundle, new))
                self.save('relaunching', current=new['dispatch_id'],
                          until=registry.stamp(registry.utcnow() + timedelta(seconds=registry.RUN_LEASE)))
            write_attempts_file(new['dispatch_id'], self.root_id, lines(self.attempts))
            import dispatch_flow
            try:
                receipt = dispatch_flow.launch(new['dispatch_id'], self.parent, host=self.host, watch_seconds=0)
            except registry.CapacityChanged as exc:   # refused at claim: nothing was sent
                registry.release(new['dispatch_id'], self.parent, 'refused_at_claim', failed=True)
                return 'again', registry.inspect(new['dispatch_id']), new_bundle, refused(exc)
            current = registry.inspect(new['dispatch_id'])
        except Exception as exc:   # noqa: BLE001 - after prepare: release what was prepared, unless a create may be out
            return 'done', self.launch_failed(new, new_bundle, attempt, exc, failed_id)
        # A relaunched worker can finish before this read: completed is this attempt's success, not its failure.
        if current['state'] in registry.TERMINAL and current['state'] not in ('expired', 'completed'):
            return 'again', current, new_bundle, failure_of(current)
        self.save('relaunched', current=current['dispatch_id'])
        outcome = {'action': 'relaunched', 'dispatch_id': current['dispatch_id'], 'root_dispatch_id': self.root_id,
                   'agent_id': current.get('agent_id'), 'attempts': self.attempts, 'lines': lines(self.attempts),
                   'receipt': receipt}
        return 'done', self.outcome(failed_id, outcome)

    def launch_failed(self, new, new_bundle, attempt, exc, failed_id):
        """The prepared attempt `new` raised before it was confirmed launched. Still `prepared` (its claim never took,
        so nothing was sent): it is released and its entry dropped, and the dispatch ends `not_relaunched`. Past that
        (claimed: a create may have reached the host), it stays the chain's `current`: observing the dispatch finds the
        worker by its labels or settles the row, and no other attempt starts meanwhile."""
        try:
            state = registry.inspect(new['dispatch_id'])['state']
        except Exception:   # noqa: BLE001 - the row cannot be read: whether a create went out is unknown
            state = None
        if state == 'prepared':
            try:
                registry.release(new['dispatch_id'], self.parent, 'relaunch_not_started', failed=True)
            except Exception:   # noqa: BLE001 - its lease lapses on its own; the chain no longer names it
                pass
            self.attempts = [a for a in self.attempts if a.get('dispatch_id') != new['dispatch_id']]
            if self.root and self.root['dispatch_id'] == new['dispatch_id']:
                self.root = None
            return self.not_relaunched(attempt, new_bundle, 'not_launched', exc, failed_id)
        cause = self.cause_of(exc)
        self.ledger('launch_unconfirmed', attempt, next={'dispatch_id': new['dispatch_id'], **bundle_view(new_bundle)},
                    error_kind=cause['kind'], error=cause['text'], **frames(exc))
        try:
            self.save('relaunched', current=new['dispatch_id'])
        except Exception:   # noqa: BLE001 - the root still names it from `relaunching`
            pass
        receipt = {}
        try:
            import dispatch_flow
            ensured = dispatch_flow.ensure_watcher(registry.inspect(new['dispatch_id']), host=self.host)
            if ensured:
                receipt = {'completion_notification': ensured}
        except Exception:   # noqa: BLE001 - best-effort watcher start
            pass
        return self.outcome(failed_id, {'action': 'relaunched', 'dispatch_id': new['dispatch_id'],
                                        'root_dispatch_id': self.root_id, 'attempts': self.attempts,
                                        'lines': lines(self.attempts), 'receipt': receipt,
                                        'detail': 'the launch failed after its claim; AgentCompass watches and settles it'})

    def next_choice(self, attempt):
        """(decision, 'retry_same' | 'switch', 0) for the next attempt now, (None, 'scheduled', seconds) for a same-bundle
        retry after its backoff, or None when nothing may start."""
        if attempt.get('kind') == TRANSIENT and self.transient_tries(attempt['bundle_id']) == 1 and self.can_retry(attempt):
            wait = self.backoff(attempt)
            if wait > 0:
                return None, 'scheduled', wait
            return self.same_bundle(attempt), 'retry_same', 0
        if self.forced_by:
            return None
        decision = self.replan()
        return (decision, 'switch', 0) if decision else None

    def schedule(self, attempt, wait, failed_id):
        """Nothing blocks for the backoff: the retry time is recorded and the step returns. The failed attempt's watcher
        (paseo_dispatch_bridge.mjs, outcome `scheduled`) or any later observation (`resume_due`, from dispatch launch or
        observe) runs `handle` again once it is due; the claim and the guard hold until then, so no one starts the brief
        in between and the observer that resumes is the only one.

        The guard (fallback `until`) lasts as long as the task said it can wait (can_wait_hours from the failure), and at
        least RUN_LEASE past the retry time: a retry nobody started by then is retired by the next claim (`claim`), so
        the guard never lapses while the retry may still run."""
        now = registry.utcnow()
        retry_at = registry.stamp(now + timedelta(seconds=wait))
        until = registry.stamp(now + timedelta(seconds=max(wait + registry.RUN_LEASE,
                                                            float(self.task.get('can_wait_hours') or 0) * 3600)))
        self.ledger('scheduled', attempt, wait_seconds=round(wait), retry_at=retry_at)
        self.save('retrying', current=attempt.get('dispatch_id'), retry_of=failed_id, retry_at=retry_at, until=until)
        out = self.outcome(failed_id, {'action': 'scheduled', 'root_dispatch_id': self.root_id, 'retry_at': retry_at,
                                       'attempts': self.attempts, 'lines': lines(self.attempts)})
        if failed_id:
            try:
                import dispatch_flow
                ensured = dispatch_flow.ensure_watcher(registry.inspect(failed_id), host=self.host, retry_at=retry_at)
                if ensured:
                    out = dict(out, completion_notification=ensured)
            except Exception:   # noqa: BLE001 - best-effort watcher start
                pass
        return out

    def same_bundle(self, attempt):
        """The decision for a transient failure's retry on its own bundle. It is issued and written to the ledger like
        every routed start (a plan line, or a record line for the owner's model), so the audit sees a route for it."""
        import decision_ledger
        # A transient failure is a provider's, so it always has the row whose bundle it was.
        failed_row = registry.inspect(attempt['dispatch_id'])
        bundle = dict(failed_row['bundle'])
        # A named route keeps what its record decided: the rows a provider listed for a model the shipped data has no row
        # for (provider_inventory), and its route fields (an unclassified launch stays priced from its hours).
        failed_decision = registry.decision_record(failed_row['decision_id']) if self.forced_by else {}
        listed = failed_decision.get('listed_rows')
        result = {'stage': 'record' if self.forced_by else 'plan', 'source': 'fallback_retry',
                  'choice': bundle.get('bundle_id'), 'selected_bundle': bundle, 'decision': {'action': 'start'},
                  'parent_id': self.parent,
                  **({'constraint': self.forced_by,
                      'basis': f'AgentCompass transient retry of dispatch {self.root_id} on the route forced by '
                               f'{self.forced_by}: {self.basis or ""}'[:400]}
                     if self.forced_by else
                     {'basis': f'AgentCompass transient retry of dispatch {self.root_id} on its routed bundle'})}
        issued = registry.issue(result, self.task, allocation_task=failed_decision.get('allocation_task') or self.task,
                                listed_rows=listed, route=failed_decision.get('route'), from_roll=True)
        decision = {**result, **issued}
        try:
            decision_ledger.append_ledger({
                'v': 1, 'at': registry.stamp(registry.utcnow()), 'stage': decision['stage'], 'source': 'fallback_retry',
                'choice': decision['choice'],
                **{k: decision[k] for k in ('decision_id', 'parent_id', 'task_hash', 'bound') if decision.get(k)},
                **({'task_id': self.task['task_id']} if self.task.get('task_id') else {}),
                'constraint': decision.get('constraint'), 'basis': decision['basis'][:400],
                'bundle': {k: bundle.get(k) for k in ('provider', 'account', 'model', 'effort', 'bundle_id', 'fast')
                           if bundle.get(k) is not None},
                'action': 'start', 'root_dispatch_id': self.root_id, 'attempt': len(self.attempts) + 1})
        except Exception:   # noqa: BLE001 - auditing never stops a relaunch
            pass
        return decision

    def live_attempt(self, failed_id):
        """Another attempt of this brief that is running or may still appear, if the chain's record names one."""
        current = ((self.root or {}).get('fallback') or {}).get('current')
        if not current or current in (failed_id, None):
            return None
        try:
            row = registry.inspect(current)
        except (KeyError, ValueError):
            return None
        return current if registry.unresolved(row, registry.utcnow()) else None

    def resumed_attempt(self, not_observed=None):
        """One fresh check of the whole guarded chain, both before and after a replan."""
        if not self.root:
            return None
        import dispatch_flow
        # Reconcile expands the guarded root to every failed worker, including the attempt saved
        # before its launch. Reconciling the children separately would ask about each one twice.
        dispatch_flow.reconcile(self.root_id, host=self.host, carry_fallback=False, not_observed=not_observed)
        self.root = registry.inspect(self.root_id)
        fb = self.root.get('fallback') or {}
        if fb.get('state') == 'final' and (fb.get('outcome') or {}).get('result') == 'resumed':
            return fb.get('current') or self.root_id
        return None

    def resume_outcome(self, attempt, failed_id, kept):
        """A resumed worker wins even over a partial read. Otherwise an unanswered lookup defers the switch."""
        import dispatch_flow
        skipped = []
        resumed_id = self.resumed_attempt(skipped)
        if resumed_id:
            self.attempts[kept:] = []
            return self.settle_resumed(resumed_id, attempt, failed_id)
        if not any(item['why'] == dispatch_flow.NOT_OBSERVED['unanswered']
                   and item.get('error') != 'agent_not_observed' for item in skipped):
            return None
        # Hand the pending step to the next watcher poll, not a new worker. Keep a short lease
        # instead of this process's identity: a foreground reader can outlive the next poll.
        until = registry.stamp(registry.utcnow() + timedelta(seconds=dispatch_flow.OBSERVE_FLOOR))
        me = registry.process_identity()

        def defer(fallback):
            item = (fallback.get('handled') or {}).get(failed_id)
            for claim in (item, fallback if fallback.get('state') == 'relaunching' else None):
                if claim and claim.get('holder') == me:
                    claim.pop('holder')
                    claim['until'] = until

        self.root = registry.update_fallback(self.root_id, defer)
        return {'action': 'pending', 'root_dispatch_id': self.root_id,
                'detail': 'Paseo did not confirm whether a failed worker resumed'}

    def settle_resumed(self, resumed_id, attempt, failed_id):
        self.ledger('resumed', attempt, resumed_dispatch_id=resumed_id)
        attempts = [dict(a) for a in self.attempts]

        def change(fallback):
            fallback.update(attempts=attempts, lines=lines(attempts))
            registry.retire_scheduled(fallback, registry.utcnow(), 'resumed', registry.RESUMED_NEXT,
                                      self.root_id, current=resumed_id, extra_ids=(failed_id,))
        self.root = registry.update_fallback(self.root['dispatch_id'], change)
        return self.root['fallback']['handled'][failed_id or resumed_id]

    def replan(self):
        """Allocation again on the original inputs with this dispatch's failed bundles unavailable."""
        import roll
        import scorer_client
        excluded = self.excluded()
        profile = self.task.get('profile') if isinstance(self.task.get('profile'), dict) else {}
        args = argparse.Namespace(stage='plan', dry_run=False, no_score=True, score=False, demo=False, fast=False,
                                  score_timeout=scorer_client.SCORER_TIMEOUT_SECONDS, usage_cache=None,
                                  hours=None,
                                  keep_whole=(f'AgentCompass relaunch of dispatch {self.root_id}: the original roll '
                                              'kept this brief whole') if profile.get('multi_task') else None)
        # The relaunch is decided on a quota reading taken for it, as a roll's launch is (roll.reread), within the
        # reading time of this chain's own relaunches.
        reads = self.reads = self.reads or roll.DecisionReads()
        for _ in range(len(excluded) + 64):
            # The stored allocation task, as AgentCompass keeps it: never through a caller's entry (plan_stage), whose
            # rewrite of the router's own marks would bind the new decision to another task than the one prepared.
            decision, _ = self.judge.plan_task(self.task, args, sorted(excluded))
            if decision.get('error'):
                raise NotReplanned(decision['error'])
            decision = roll.reread(decision, args, self.judge, reads, self.task, excluded)
            bundle = decision.get('selected_bundle') or {}
            if (decision.get('choice') in (None, 'none', 'split') or not bundle
                    or (decision.get('decision') or {}).get('action') == 'defer'
                    or not decision.get('decision_id')):
                return None
            bundle_id = bundle.get('bundle_id') or decision.get('choice')
            if bundle_id in excluded:
                return None
            if not roll.can_launch_via_paseo(bundle.get('provider')):
                # This relaunch runs on Paseo; a candidate only another surface starts is passed over, not launched.
                excluded.add(bundle_id)
                self.attempts.append({**self.entry(bundle), 'failure': 'not_launchable_on_paseo', 'kind': 'switch',
                                      'covered': True})
                continue
            return decision
        return None

    @staticmethod
    def cause_of(exc):
        """{kind, text} of an exception that stopped a next attempt. The text is the one route_judge.failure_cause allows
        (the owner of what a failure may say). The kind tells a refusal of this repository's rules or of the local state
        (`refused`, `environment`, `data`) from a defect of AgentCompass (`internal`: any other exception type, such as an
        AttributeError or a TypeError, raised by its code or by data in a shape it does not read), which the
        parent's text names as such and the ledger line keeps with its stack frames (`frames`)."""
        import sqlite3
        import route_judge
        import public_data
        if isinstance(exc, NotReplanned):
            return {'kind': 'not_replanned', 'text': str(exc)[:400]}
        if isinstance(exc, public_data.ReferenceDataError):
            kind = 'data'
        elif isinstance(exc, refusals()):
            kind = 'refused'
        elif isinstance(exc, (OSError, sqlite3.Error, TimeoutError, RuntimeError)):
            kind = 'environment'    # the local state, the host or its reply (a RuntimeError carries a host's answer)
        else:
            # A KeyError, TypeError, AttributeError or a ValueError no rule raised: a defect of the code, or data in a
            # shape the code does not read; the type cannot tell which, the stack frames can.
            kind = 'internal'
        return {'kind': kind, 'text': route_judge.failure_cause(exc) if kind != 'internal' else route_judge.withheld_cause(exc)}

    def not_relaunched(self, attempt, bundle, label, exc, failed_id):
        """The failed attempt was one AgentCompass promised to relaunch, and the next attempt could not be made before
        anything was sent (its choice raised or answered an error, or its decision could not be prepared or launched).
        The brief ends here with a final outcome that says so, which roll answers and the watcher sends (NOTHING_RUNS):
        never `declined`, whose answer is the failed row's own promise to relaunch. A next attempt with a bundle is an
        attempt of its own and lists as one; a choice that failed leaves the failed attempt's own cause as it was."""
        cause = self.cause_of(exc)
        step = {'failure': label, 'detail': cause['text'], 'error_kind': cause['kind']}
        if bundle:
            failed = self.entry(bundle)
            self.attempts.append(failed)
            self.failed(failed, {'covered': False, 'kind': None, 'scope': None, 'label': label, 'detail': cause['text']})
            step = None
        self.ledger('not_relaunched', self.attempts[-1] if bundle else attempt,
                    **({'next_step': step} if step else {}), error_kind=cause['kind'], error=cause['text'], **frames(exc))
        return self.finish('not_relaunched', {'label': label}, failed_id, step=step, internal=cause['kind'] == 'internal')

    def finish(self, kind, failure, failed_id, step=None, internal=False, forced=False):
        text = final_text(kind, self.attempts, self.task, step=step, internal=internal,
                          forced_by=self.forced_by if forced else None, basis=self.basis)
        self.save('final', outcome={'result': kind, 'next_action': text}, current=(
            self.attempts[-1].get('dispatch_id') if self.attempts else None) or self.root_id)
        outcome = {'action': 'final', 'result': kind, 'covered': bool(failure.get('covered')),
                   'root_dispatch_id': self.root_id, 'attempts': self.attempts, 'lines': lines(self.attempts),
                   'text': text}
        return self.outcome(failed_id, outcome)


RETRY_EXPIRED_NEXT = ('AgentCompass scheduled a retry of this brief on the same model after a transient provider failure, '
                      'but nothing started it before the wait the task allows (can_wait_hours) ran out, so the retry is '
                      'retired and nothing runs this brief. Tell the user; roll it again if it is still wanted.')


# The final results after which nothing runs the brief though its failure did not say so: the outcome's own text is what
# the parent reads (roll's answer, dispatch observe via dispatch_flow.with_fallback, and the watcher's notice, whose
# list in paseo_dispatch_bridge.mjs composeNotice is this one). `declined` is not among them: its failure was one
# AgentCompass does not relaunch, and the failed row's own text says what to do.
NOTHING_RUNS = ('blocked', 'owner_named', 'older_profile', 'worker_named', 'retry_expired', 'not_relaunched')


def final_text(kind, attempts, task, step=None, internal=False, forced_by=None, basis=None):
    listed = '\n'.join(lines(attempts))
    if kind == 'not_relaunched' and forced_by:
        return (f'The route of this brief was forced ({forced_by}: {(basis or "no basis recorded")[:200]}), so AgentCompass '
                f'retried only what that allows and does not move it to another model, and the forced route could not '
                f'start:\n{listed}\nNothing is running this brief. Tell the user; the rule that forces the route decides '
                'what runs it instead.')
    if kind == 'not_relaunched':
        if step:
            listed += f"\nthe next attempt could not be chosen: {step['failure']} ({step['detail']})"
        if internal:
            return ('AgentCompass hit an internal error of its own while starting the next attempt of this brief after its '
                    f'failure, so nothing is running it:\n{listed}\nThis is a defect of AgentCompass (its code, or local '
                    'or reference data in a shape it does not read), not of the brief or the accounts; its stack frames are in the local ledger (stage fallback, action not_relaunched). Tell the '
                    'user; rolling the brief again routes it afresh (nothing holds it now).')
        return ('AgentCompass could not start the next attempt of this brief after its failure, so nothing is running '
                f'it:\n{listed}\nThe brief did not start. Roll it again to route it afresh (nothing holds it now), or '
                'tell the user.')
    if kind == 'blocked':
        return ('AgentCompass retried or relaunched this brief on every startable candidate and none is left:\n'
                f'{listed}\nNothing is running it. The holds and cooldowns behind these failures lift on their own '
                '(plan/roll warnings and the tray account list say when). Tell the user.')
    if kind == 'older_profile':
        return ('This brief was routed by an earlier version of AgentCompass, in a shape this version does not read, so '
                f'it was not relaunched after its failure:\n{listed}\nNothing is running it. Tell the user; roll the '
                'brief again to route it afresh.')
    if kind == 'worker_named':
        return ('The caller named this worker with --resume, so AgentCompass does not start another worker in its place '
                f'(a new one would not have its context):\n{listed}\nNothing is running this brief. Roll it without '
                '--resume to let the router choose, or name a route.')
    if kind == 'owner_named':
        return ('The model was named by the owner, so AgentCompass retried only a transient failure and does not '
                f'switch to another model:\n{listed}\nNothing is running this brief. Tell the user; to let the router '
                'choose, roll it without --model.')
    return listed


def _heal_stale_relaunching(fallback, entry, now):
    if fallback.get('state') != 'relaunching' or registry.relaunch_held(fallback, now):
        return
    action = entry.get('action') if isinstance(entry, dict) else None
    if action == 'relaunched':
        fallback['state'] = 'relaunched'
        if entry.get('dispatch_id'):
            fallback['current'] = entry['dispatch_id']
        for key in ('until', 'holder', 'released_at'):
            fallback.pop(key, None)
    elif action == 'final':
        fallback['state'] = 'final'
        fallback['outcome'] = {'result': entry.get('result') or 'not_relaunched',
                               'next_action': entry.get('text') or ''}
        for key in ('until', 'holder', 'released_at', 'retry_at', 'retry_of'):
            fallback.pop(key, None)


def _stored_terminal_outcome(root, dispatch_id, now=None):
    fb = root.get('fallback') or {}
    entry = (fb.get('handled') or {}).get(dispatch_id)
    if not (isinstance(entry, dict) and entry.get('action') not in (None, 'pending', 'scheduled')):
        return None
    if fb.get('state') == 'relaunching':
        now = now or registry.utcnow()
        if not registry.relaunch_held(fb, now):
            resolved = {}

            def heal(fallback):
                cur = (fallback.get('handled') or {}).get(dispatch_id)
                if isinstance(cur, dict) and cur.get('action') not in (None, 'pending', 'scheduled'):
                    _heal_stale_relaunching(fallback, cur, now)
                    resolved['outcome'] = dict(cur)

            registry.update_fallback(root['dispatch_id'], heal, now=now)
            if 'outcome' in resolved:
                return resolved['outcome']
    return dict(entry)


def _expired_fallback_action(root, dispatch_id, now, *, closing=False):
    """Handle an expired root (`not registry.takeover_allowed(root, now)`) without calling `Chain.of(root)`."""
    root_id = root['dispatch_id']
    res = {}

    def probe(fallback, attempt=None):
        handled = fallback.get('handled') or {}
        entry = handled.get(dispatch_id)
        action = entry.get('action') if isinstance(entry, dict) else None
        if isinstance(entry, dict) and action not in (None, 'pending', 'scheduled'):
            _heal_stale_relaunching(fallback, entry, now)
            res['outcome'] = dict(entry)
            return
        if action == 'scheduled' and fallback.get('retry_of') == dispatch_id and not registry.later(fallback.get('until'), now):
            registry.retire_scheduled(fallback, now, 'retry_expired', RETRY_EXPIRED_NEXT, root_id)
            res['outcome'] = dict(fallback['handled'][dispatch_id])
            return
        if action == 'pending' and registry.claim_held(
            {**entry, 'until': entry.get('until') or lease_end(entry.get('at'))}, now
        ):
            res['outcome'] = {'action': 'pending', 'root_dispatch_id': root_id,
                              'detail': 'another observer is relaunching this attempt'}
            return
        if closing:
            why = registry.unclosable(attempt)
            if why:
                res['unchanged'] = (why, attempt.get('state'))
                return
        if fallback.get('state') == 'final' and isinstance(fallback.get('outcome'), dict):
            outcome = fallback['outcome']
            res['outcome'] = {
                'action': 'final',
                'result': outcome.get('result') or 'not_relaunched',
                'covered': True,
                'root_dispatch_id': root_id,
                'attempts': fallback.get('attempts') or [],
                'lines': fallback.get('lines') or [],
                'text': outcome.get('next_action') or '',
            }
            return

    updated = registry.update_fallback(root_id, probe, now=now, attempt=dispatch_id if closing else None)
    if 'outcome' in res:
        return res['outcome']
    if 'unchanged' in res:
        why, state = res['unchanged']
        return {'action': 'unchanged', 'dispatch_id': dispatch_id, 'state': state,
                'meaning': UNCLOSED_MEANING.format(why=why)}
    if closing:
        return _close_expired_fallback(updated, now, failed_id=dispatch_id, label='step_stopped',
                                       detail=STEP_STOPPED_DETAIL, error_kind='internal',
                                       closing=True, check_pending=True, check_scheduled=True)
    return _close_expired_fallback(updated, now, failed_id=dispatch_id,
                                   check_pending=True, check_scheduled=True)


def handle(dispatch_id, *, judge=None, host=None):
    """The bridge's watcher calls this (`agentcompass dispatch --dispatch-action fallback --dispatch-id ID`) when an
    attempt ends in a failure, and roll when a create fails at once. Returns {'action': 'relaunched' | 'scheduled' |
    'final' | 'unsettled' | 'disabled' | 'pending', ...}; the watcher stays silent on `relaunched`, calls again at
    `retry_at` on `scheduled`, looks again on `pending`, and sends one notification otherwise. Called again for a
    failure whose scheduled retry is due, it starts that retry."""
    if not enabled():
        return {'action': 'disabled', 'meaning': DISABLED_MEANING}
    import dispatch_flow
    row = registry.inspect(dispatch_id)
    if row['state'] not in registry.TERMINAL or row['state'] == 'expired':
        dispatch_flow.reconcile(dispatch_id, host=host, carry_fallback=False)
        row = registry.inspect(dispatch_id)
    if row['state'] not in registry.TERMINAL or row['state'] == 'expired':
        return {'action': 'unsettled', 'state': row['state'], 'meaning': UNSETTLED_MEANING.format(state=row['state'])}
    root_id = registry.chain_root(row)
    root = row if root_id == dispatch_id else registry.inspect(root_id)
    now = registry.utcnow()
    stored = _stored_terminal_outcome(root, dispatch_id, now)
    if stored is not None:
        return stored
    if registry.fallback_guard(root, now):
        dispatch_flow.reconcile(root_id, host=host, carry_fallback=False)
        root = registry.inspect(root_id)
        now = registry.utcnow()
        stored = _stored_terminal_outcome(root, dispatch_id, now)
        if stored is not None:
            return stored
    if not registry.takeover_allowed(root, now):
        return _expired_fallback_action(root, dispatch_id, now)
    chain = Chain.of(root, judge=judge, host=host)
    try:
        resume = chain.claim(dispatch_id)
    except AlreadyHandled as done:
        return done.outcome
    try:
        chain.drop_unsent()
        return chain.run(failure_of(row), row, resume=resume)
    except BaseException:
        # Stopped without an outcome (an error of its own, an interrupt): the claim ends with this step, not with its
        # lease. A process killed outright cannot get here; its claim names it, and its end releases it the same way.
        chain.release(dispatch_id)
        raise


STEP_STOPPED_DETAIL = ("the step that relaunches it ended twice without an answer (its process exited before it "
                       "finished)")
STEP_EXPIRED_DETAIL = "the step stopped and was not taken over in time (the dispatch's lifetime ended)"


def _close_expired_fallback(root, now, *, failed_id=None, label='step_expired', detail=STEP_EXPIRED_DETAIL,
                            error_kind='refused', closing=False, check_pending=False, check_scheduled=False):
    """Close an unclosed fallback chain once as `final` (`not_relaunched` in `NOTHING_RUNS`) without launching anything
    or requiring a `decisions` row, release any unsent `prepared` replacement, and queue the parent's one end notice.
    Terminal selection is decided atomically in one registry transaction so only the first winner writes, logs, and
    queues the notice while concurrent or later observers return the exact stored outcome."""
    root_id = root['dispatch_id']
    won = False
    target_id = None
    target_attempt = None
    outcome = None
    step = {'failure': label, 'detail': detail, 'error_kind': error_kind}
    with registry.transaction() as connection:
        latest_root = registry.get(connection, 'dispatches', root_id)
        fb = dict(latest_root.get('fallback') or {})
        handled_in = fb.get('handled') or {}
        if failed_id is not None:
            entry = handled_in.get(failed_id)
            action = entry.get('action') if isinstance(entry, dict) else None
            if isinstance(entry, dict) and action not in (None, 'pending', 'scheduled'):
                if fb.get('state') == 'relaunching' and not registry.relaunch_held(fb, now):
                    _heal_stale_relaunching(fb, entry, now)
                    fb['updated_at'] = registry.stamp(now)
                    latest_root['fallback'] = fb
                    registry.save(connection, latest_root)
                return dict(entry)
            if check_scheduled and action == 'scheduled' and fb.get('retry_of') == failed_id \
                    and not registry.later(fb.get('until'), now):
                registry.retire_scheduled(fb, now, 'retry_expired', RETRY_EXPIRED_NEXT, root_id)
                fb['updated_at'] = registry.stamp(now)
                latest_root['fallback'] = fb
                registry.save(connection, latest_root)
                return dict(fb['handled'][failed_id])
            if check_pending and action == 'pending' and registry.claim_held(
                {**entry, 'until': entry.get('until') or lease_end(entry.get('at'))}, now
            ):
                return {'action': 'pending', 'root_dispatch_id': root_id,
                        'detail': 'another observer is relaunching this attempt'}
            if closing:
                attempt_row = latest_root if failed_id == root_id else registry.get(connection, 'dispatches', failed_id)
                why = registry.unclosable(attempt_row)
                if why:
                    return {'action': 'unchanged', 'dispatch_id': failed_id, 'state': attempt_row.get('state'),
                            'meaning': UNCLOSED_MEANING.format(why=why)}
        current_id = fb.get('current')
        attempts = [dict(a) for a in (fb.get('attempts') or ())
                    if not (fb.get('state') == 'relaunching' and a.get('dispatch_id') == current_id
                            and current_id != root_id)]
        if not attempts:
            attempts = [{'attempt': 1, **bundle_view(latest_root.get('bundle')),
                         'dispatch_id': root_id, 'decision_id': latest_root.get('decision_id')}]
        open_ids = [fid for fid, item in handled_in.items()
                    if isinstance(item, dict) and item.get('action') in ('pending', 'scheduled')]
        target_id = failed_id or (open_ids[0] if open_ids else fb.get('retry_of')) or next(
            (a.get('dispatch_id') for a in reversed(attempts) if a.get('dispatch_id') and a.get('failure')),
            root_id,
        )
        if fb.get('state') == 'final' and isinstance(fb.get('outcome'), dict):
            existing = handled_in.get(target_id)
            if isinstance(existing, dict) and existing.get('action') not in (None, 'pending', 'scheduled'):
                return dict(existing)
            stored = fb['outcome']
            return {
                'action': 'final',
                'result': stored.get('result') or 'not_relaunched',
                'covered': True,
                'root_dispatch_id': root_id,
                'attempts': fb.get('attempts') or [],
                'lines': fb.get('lines') or [],
                'text': stored.get('next_action') or '',
            }
        if fb.get('state') == 'relaunching' and current_id and current_id != root_id \
                and not registry.relaunch_held(fb, now):
            try:
                cur_row = registry.get(connection, 'dispatches', current_id)
                if cur_row.get('state') == 'prepared' and cur_row.get('parent_id') == latest_root.get('parent_id'):
                    registry.event(cur_row, 'failed', now, 'relaunch_not_started')
                    registry.save(connection, cur_row)
            except (KeyError, ValueError):
                pass
        try:
            target_row = latest_root if target_id == root_id else registry.get(connection, 'dispatches', target_id)
        except (KeyError, ValueError):
            target_row = latest_root
        target_attempt = next((a for a in attempts if a.get('dispatch_id') == target_id), None)
        if target_attempt is None and isinstance(target_row, dict):
            target_attempt = {'attempt': len(attempts) + 1, **bundle_view(target_row.get('bundle')),
                              'dispatch_id': target_row['dispatch_id'], 'decision_id': target_row.get('decision_id')}
            attempts.append(target_attempt)
        if target_attempt is not None and not target_attempt.get('failure') and isinstance(target_row, dict):
            info = failure_of(target_row)
            target_attempt.update(failure=info['label'], kind=info['kind'], covered=info['covered'],
                                  state=target_row.get('state'),
                                  **({'agent_id': target_row['agent_id']} if target_row.get('agent_id') else {}))
        text = final_text('not_relaunched', attempts, {}, step=step, internal=(error_kind == 'internal'))
        outcome = {'action': 'final', 'result': 'not_relaunched', 'covered': True,
                   'root_dispatch_id': root_id, 'attempts': attempts, 'lines': lines(attempts),
                   'text': text, 'at': registry.stamp(now)}
        handled = dict(handled_in)
        for fid in list(dict.fromkeys([*open_ids, target_id])):
            if fid:
                handled[fid] = outcome
        fb.update(
            state='final',
            attempts=attempts,
            lines=lines(attempts),
            handled=handled,
            outcome={'result': 'not_relaunched', 'next_action': text},
            current=(attempts[-1].get('dispatch_id') if attempts else None) or root_id,
            updated_at=registry.stamp(now),
        )
        for key in ('until', 'holder', 'released_at', 'retry_at', 'retry_of'):
            fb.pop(key, None)
        latest_root['fallback'] = fb
        registry.save(connection, latest_root)
        won = True
    if won:
        try:
            import decision_ledger
            decision_ledger.append_ledger({
                'v': 1, 'at': registry.stamp(now), 'stage': 'fallback', 'action': 'not_relaunched',
                'parent_id': latest_root.get('parent_id'), 'task_id': latest_root.get('task_id'),
                'root_dispatch_id': root_id,
                'attempt': target_attempt.get('attempt') if target_attempt else 1,
                'failed': {k: (target_attempt or {}).get(k) for k in (
                    'dispatch_id', 'bundle_id', 'provider', 'account', 'model', 'effort', 'failure') if (target_attempt or {}).get(k)},
                'next_step': step, 'error_kind': error_kind, 'error': detail,
            })
        except Exception:   # noqa: BLE001
            pass
        _queue_final_fallback_notice(target_id, outcome, now)
    return outcome


def abandon(dispatch_id, *, judge=None, host=None):
    """The watcher's fallback step for this failed attempt ended twice without an answer (paseo_dispatch_bridge.mjs:
    the process ran and exited, or could not be read). Whatever it claimed ended with it, so this closes the attempt
    in the registry (`not_relaunched`, nothing runs the brief) before the watcher tells the parent: the notice and every
    later observation then say the same, and no later step relaunches a brief the parent was told to roll again.
    Another live step's claim, or an outcome already decided, is returned as it stands.

    It exists for that one caller in that one state, a step between the router's own processes: whether the attempt
    may be closed (it ended in a failure the fallback covers: dispatch_registry.unclosable) is decided in the
    transaction that takes the claim, and any other attempt (a dispatch running fine included) is returned unchanged
    with why (`action: unchanged`). The watcher's ending is first written from its receipt (dispatch_flow.settle, no
    host call), since the step that would have settled it is the one that stopped."""
    if not enabled():
        return {'action': 'disabled', 'meaning': DISABLED_MEANING}
    import dispatch_flow
    row = registry.inspect(dispatch_id)
    if row['state'] not in registry.TERMINAL:
        dispatch_flow.settle(dispatch_id)
        row = registry.inspect(dispatch_id)
    root_id = registry.chain_root(row)
    root = row if root_id == dispatch_id else registry.inspect(root_id)
    now = registry.utcnow()
    stored = _stored_terminal_outcome(root, dispatch_id, now)
    if stored is not None:
        return stored
    if not registry.takeover_allowed(root, now):
        return _expired_fallback_action(root, dispatch_id, now, closing=True)
    chain = Chain.of(root, judge=judge, host=host)
    try:
        chain.claim(dispatch_id, closing=True)
    except AlreadyHandled as done:
        return done.outcome
    except Unclosable as refused:
        return {'action': 'unchanged', 'dispatch_id': dispatch_id, 'state': refused.state,
                'meaning': UNCLOSED_MEANING.format(why=refused.why)}
    try:
        row = registry.inspect(dispatch_id)
        chain.drop_unsent()
        attempt = next((a for a in chain.attempts if a.get('dispatch_id') == dispatch_id), None)
        if attempt is None:
            attempt = chain.entry(row['bundle'], row)
            chain.attempts.append(attempt)
        chain.failed(attempt, failure_of(row), row)
        step = {'failure': 'step_stopped', 'detail': STEP_STOPPED_DETAIL, 'error_kind': 'internal'}
        chain.ledger('not_relaunched', attempt, next_step=step, error_kind='internal')
        return chain.finish('not_relaunched', {'label': 'step_stopped'}, dispatch_id, step=step, internal=True)
    except BaseException:
        chain.release(dispatch_id)
        raise


_ACTIVE_RESUME_DUE = set()


def _queue_final_fallback_notice(target_id, outcome, now):
    """Ensure a background fallback ending in `NOTHING_RUNS` (`blocked`, `not_relaunched`, `retry_expired`, ...) leaves a
    due end notice and readable receipt when no live `--watch` owns `target_id` (for instance on a `create_failed`
    attempt whose `stopWatcher` wrote `status: 'creation_failed'` before `roll` scheduled or started fallback)."""
    if not isinstance(outcome, dict) or outcome.get('action') != 'final' or outcome.get('result') not in NOTHING_RUNS:
        return
    try:
        import dispatch_flow
        row = registry.inspect(target_id)
        parent_id = row.get('parent_id')
        if not isinstance(parent_id, str) or not parent_id.strip() or parent_id == 'top-level':
            return
        file = dispatch_flow.notification_file(target_id)
        marker = Path(f'{file}.creation-failed')
        receipt = registry.watcher_receipt(target_id)
        if (isinstance(receipt, dict) and receipt.get('status') == 'watching' and not marker.exists()
                and isinstance(receipt.get('pid'), int) and registry.process_started(receipt['pid']) is not None):
            return
        notice = row.get('end_notice') if isinstance(row.get('end_notice'), dict) else {}
        if notice.get('state') == 'sent' and notice.get('source') != 'creation_failed':
            return
        now_iso = registry.stamp(now)
        now_ms = int(now.timestamp() * 1000)
        file.parent.mkdir(parents=True, exist_ok=True)
        marker.unlink(missing_ok=True)
        base = receipt if isinstance(receipt, dict) and receipt.get('dispatch_id') == target_id else {
            'dispatch_id': target_id,
            'parent_id': parent_id,
            **({'agent_id': row['agent_id']} if row.get('agent_id') else {}),
            'created_at': now_ms,
            'deadline': now_ms + 3600_000,
            'creation_deadline': now_ms,
            'delivered': [],
            'pending': None,
        }
        updated_receipt = {
            **base,
            'status': 'delivery_failed',
            'terminal': base.get('terminal') or {
                'reason': 'creation failed' if row.get('state') == 'create_failed' else 'error',
                'status': None,
                'attentionReason': None,
                'at': now_iso,
            },
            'fallback': {
                'status': 'done',
                'action': 'final',
                'result': outcome['result'],
                'root_dispatch_id': outcome.get('root_dispatch_id') or registry.chain_root(row),
                'text': str(outcome.get('text') or '')[:6000],
                'lines': [str(item) for item in (outcome.get('lines') or ())[:64]],
            },
        }
        tmp = file.with_name(f'{file.name}.{os.getpid()}.tmp')
        tmp.write_text(json.dumps(updated_receipt), encoding='utf-8')
        tmp.replace(file)
        with registry.transaction(upkeep=True) as connection:
            latest = registry.get(connection, 'dispatches', target_id)
            if latest.get('state') in registry._END_NOTICE_STATES:
                cur_notice = latest.get('end_notice') if isinstance(latest.get('end_notice'), dict) else {}
                if cur_notice.get('state') != 'sent' or cur_notice.get('source') == 'creation_failed':
                    latest['end_notice'] = {'state': 'due', 'message_id': registry.end_notice_message_id(target_id)}
                    registry.save(connection, latest)
    except Exception:   # noqa: BLE001 - best-effort notice handoff
        pass


def _live_retry_watcher(retry_id):
    """True when `--watch <retry_id>` has a live process and active receipt owning a scheduled retry."""
    if not isinstance(retry_id, str) or not retry_id:
        return False
    try:
        import dispatch_flow
        file = dispatch_flow.notification_file(retry_id)
        if Path(f'{file}.creation-failed').exists():
            return False
        receipt = registry.watcher_receipt(retry_id)
        pid = receipt.get('pid') if isinstance(receipt, dict) and receipt.get('status') == 'watching' else None
        return isinstance(pid, int) and pid > 0 and registry.process_started(pid) is not None
    except Exception:   # noqa: BLE001
        return False


def resume_due(dispatch_id=None, *, judge=None, host=None, now=None):
    """Carry what a brief's fallback still owes from an authorized launching owner (`launch`, `roll` of the same task, or
    the tray's `reconcile` pass): inside `registry.takeover_allowed`, a scheduled same-bundle retry once due and a failed
    attempt whose step stopped before it finished (`registry.claim_stopped`); past `hard_until` (`registry.fallback_expired`),
    close the chain once as final without launching anything."""
    if not enabled():
        return None
    now = now or registry.utcnow()
    if dispatch_id is None:
        all_rows = registry.read_dispatches()
        by_id = {r['dispatch_id']: r for r in all_rows}
        seen = set()
        last = None
        for row in all_rows:
            root_id = registry.chain_root(row)
            if root_id in seen:
                continue
            seen.add(root_id)
            root = by_id.get(root_id, row)
            if registry.fallback_expired(root, now):
                done = resume_due(root_id, judge=judge, host=host, now=now)
                if done is not None:
                    last = done
                continue
            if not registry.takeover_allowed(root, now):
                continue
            fb = root.get('fallback') or {}
            due_without_watcher = (
                fb.get('state') == 'retrying'
                and fb.get('retry_of')
                and not registry.later(fb.get('retry_at'), now)
                and (not registry.later(fb.get('until'), now) or not _live_retry_watcher(fb['retry_of']))
            )
            if registry.claim_stopped(root, now) or due_without_watcher:
                done = resume_due(root_id, judge=judge, host=host, now=now)
                if done is not None:
                    last = done
        return last
    try:
        row = registry.inspect(dispatch_id)
        root = row if registry.chain_root(row) == dispatch_id else registry.inspect(registry.chain_root(row))
    except (KeyError, ValueError):
        return None
    if root['dispatch_id'] in _ACTIVE_RESUME_DUE:
        return None
    if registry.fallback_expired(root, now):
        return _close_expired_fallback(root, now)
    if not registry.takeover_allowed(root, now):
        return None
    fallback = root.get('fallback') or {}
    stopped = [failed_id for failed_id, item in (fallback.get('handled') or {}).items()
               if isinstance(item, dict) and item.get('action') == 'pending' and not registry.claim_held(item, now)]
    if not stopped and fallback.get('state') == 'relaunching' and not registry.step_binds(fallback, now):
        last_failed = next((a.get('dispatch_id') for a in reversed(fallback.get('attempts') or [])
                            if a.get('dispatch_id') and a.get('failure')), None) or root['dispatch_id']
        stopped = [last_failed]
    target_id = stopped[0] if stopped else (
        fallback['retry_of'] if fallback.get('state') == 'retrying' and fallback.get('retry_of')
        and not registry.later(fallback.get('retry_at'), now) else None)
    if target_id is None:
        return None
    _ACTIVE_RESUME_DUE.add(root['dispatch_id'])
    try:
        try:
            outcome = handle(target_id, judge=judge, host=host)
        except Exception as exc:   # noqa: BLE001 - close unrecoverable takeover so no state spins forever
            cause = Chain.cause_of(exc)
            return _close_expired_fallback(
                registry.inspect(root['dispatch_id']), now, failed_id=target_id,
                label='takeover_failed', detail=cause['text'], error_kind=cause['kind'],
            )
        refreshed = registry.inspect(root['dispatch_id'])
        if outcome.get('action') == 'unsettled' and registry.claim_stopped(refreshed, now):
            cur = (refreshed.get('fallback') or {}).get('current')
            if cur and cur != target_id:
                try:
                    cur_row = registry.inspect(cur)
                    if registry.unresolved(cur_row, now):
                        registry.update_fallback(
                            refreshed['dispatch_id'],
                            lambda fb: (fb.update(state='relaunched', current=cur),
                                        fb.pop('until', None), fb.pop('holder', None), fb.pop('released_at', None)),
                            now=now,
                        )
                        return {'action': 'relaunched', 'dispatch_id': cur, 'root_dispatch_id': refreshed['dispatch_id']}
                except Exception:   # noqa: BLE001
                    pass
            return _close_expired_fallback(
                refreshed, now, failed_id=target_id,
                label='takeover_unsettled', detail=str(outcome.get('meaning') or 'unsettled')[:400],
            )
        _queue_final_fallback_notice(target_id, outcome, now)
        return outcome
    finally:
        _ACTIVE_RESUME_DUE.discard(root['dispatch_id'])


def after_refusal(decision_id, launch, reason, *, access=None, workspace=None, cwd=None, judge=None, host=None):
    """roll's first prepare was refused (registry.CapacityChanged) before any row existed: go on to the next candidate."""
    decision = registry.decision_record(decision_id)
    chain = Chain(decision, launch, access=access, workspace=workspace, cwd=cwd, judge=judge, host=host)
    return chain.run(refused(reason), bundle=decision['bundle'])
