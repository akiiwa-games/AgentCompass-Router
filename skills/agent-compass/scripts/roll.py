"""roll: one command from a written task brief to a routed, launched worker.

The classifier reads the original brief; the worker receives it unchanged plus the communication contract.
Classification, allocation, the ledger record, dispatch preparation and launch happen here.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

import account_fleet
import decision_reading
import dispatch_fallback
import dispatch_flow
import entry
import fast_modes
import dispatch_registry as registry
import host_placement
import host_policy
import launch_values
import provider_inventory
import caller_input
import host_job
import public_data
import scorer_client
import second_opinion
import subscription_cli
import turn_refusal
import usage_reading
import worker_context
import worker_sessions
import transfer_repo
import workspace_transfer
from worker_context import NATIVE_HOSTS, harness_session, require_parent_id, resolve_parent

# Launcher families a configured Paseo provider may use: the dispatch adapter's own table, so a ready Grok/ACP
# definition is launched by Paseo instead of falling through to the CLI.
PASEO_LAUNCHER_FAMILIES = tuple(registry.PASEO_LAUNCHER_MODES)
SKILLS = Path(__file__).resolve().parents[2]
DOT_RUNNER = SKILLS / 'dot-subagent' / 'scripts' / 'run_dot_task.py'
STATE_DIR = Path(os.environ.get('ROUTER_STATE_DIR') or Path.home() / '.agent-compass').expanduser()
CLI_RUNS_DIR = STATE_DIR / 'cli-workers'
WORKER_PROMPTS_DIR = STATE_DIR / 'worker-prompts'
RESULTS_DIR = STATE_DIR / 'roll-results'
DOT_WATCH_DIR = STATE_DIR / 'dot-watches'
DOT_WATCH_SECONDS = 3600
WORKSPACE_TRANSFERS_DIR = STATE_DIR / 'workspace-transfers'
WORKER_COMMUNICATION = SKILLS / 'agent-compass' / 'references' / 'worker-communication.md'
# Without Paseo, each CLI family runs one routed bundle unattended with full tool access, as Paseo would launch it:
# executable and flags for (model, effort, cwd). agy takes its prompt only as the argument after --print; the
# others read it from stdin; grok reads neither (headless ignores stdin) and takes --prompt-file.
CLI_RUNS = {
    # Claude has no fast contract (fast_modes.HARNESSES): fastMode is always passed off, so a saved preference never
    # spends paid usage credits.
    'claude': ('claude', lambda model, effort, cwd, fast=False: ['-p', '--model', model, *(['--effort', effort] if effort else []),
                                                                 '--permission-mode', 'bypassPermissions',
                                                                 '--settings', json.dumps({'fastMode': False})]),
    'codex': ('codex', lambda model, effort, cwd, fast=False: ['exec', '-m', model,
                                                               *(['-c', 'model_reasoning_effort=' + launch_values.toml_string(effort)] if effort else []),
                                                               '-c', 'features.fast_mode=' + str(bool(fast)).lower(),
                                                               '-c', 'service_tier="priority"' if fast else 'service_tier="default"',
                                                               '--dangerously-bypass-approvals-and-sandbox',
                                                               '--skip-git-repo-check', '-C', cwd, '-']),
    'pi': ('pi', lambda model, effort, cwd, fast=False: ['-p', '--model', model if '/' in model else f'openai-codex/{model}', *(['--thinking', effort] if effort else [])]),
    # agy's own model ids carry the effort (account_fleet.agy_cli_model); it has no separate effort flag.
    'antigravity-resilient': ('agy', lambda model, effort, cwd, fast=False: [
        '--dangerously-skip-permissions', '--model', account_fleet.agy_cli_model(model, effort), '--add-dir', cwd, '--print']),
    'grok': ('grok', lambda model, effort, cwd, fast=False: ['--always-approve', '-m', model,
                                                           *(['--reasoning-effort', effort] if effort else []), '--cwd', cwd]),
    'opencode': ('opencode', lambda model, effort, cwd, fast=False: [
        # opencode >= 2.5 dropped --dir/--variant: the process already runs in cwd, effort rides as model#variant.
        'run', '-m', (model if '/' in model else f'opencode/{model}') + (f'#{effort}' if effort else ''), '--auto']),
}
PROMPT_ARGUMENT = ('antigravity-resilient', 'opencode')
PROMPT_FILE = ('grok',)
# The caller's own session and subscription; a CLI worker gets its provider's, never these.
# The parent's session identity never reaches a CLI worker: the worker's own host sets its own.
HOST_SESSION_ENV = ('CLAUDE', 'CODEX_', 'PASEO_AGENT', *worker_context.OWN_SESSION_ID_VARS)


def title_of(text):
    for line in text.splitlines():
        line = line.strip().lstrip('#').strip()
        if line:
            return line[:60]
    return 'task'


def read_task_text(args):
    """The assignment exactly as given: --brief file, --task text, or --task - for stdin (no command-line length limit)."""
    if args.brief is not None:
        return caller_input.read_bytes(args, args.brief).decode('utf-8-sig')  # bytes, so CRLF is not rewritten
    if args.task == '-':
        return caller_input.stdin_bytes(args).decode('utf-8-sig')
    return args.task


def build_task(args, text, parent, said=None):
    """The task `roll` routes. `said` (a list) receives what the caller's own flags decided that the caller would not
    otherwise read: the assumptions of the answer."""
    # Same brief, same parent -> same task_id, so a repeated roll cannot open a second live dispatch.
    hours = getattr(args, 'hours', None)
    if hours is not None and not (isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours > 0 and hours != float('inf')):
        raise ValueError('--hours must be a positive number of expected active hours.')
    task = {'objective': text,  # the classifier and the worker both get the whole text
            'task_id': args.task_id or 'roll-' + hashlib.sha256(text.encode()).hexdigest()[:16],
            # Where a new worker runs: an account's cwd_regex is about that directory (host_placement.worker_directory).
            # A worker roll resumes runs in its own, which _run puts here once the registry names the worker
            # (resumed_directory).
            'cwd': host_placement.worker_directory(getattr(args, 'workspace', None))}
    if hours is None:
        # No extra model call: the allocator budgets the classifier's own expected_hours.
        task['hours_source'] = 'classifier_estimate'
    else:
        task['expected_hours'] = float(hours)
    if parent:
        task['parent_agent_id'] = parent
    if getattr(args, 'brief', None) is not None:
        try:
            task['brief_path'] = str(Path(args.brief).resolve())
        except OSError:
            task['brief_path'] = str(args.brief)
    if getattr(args, 'local_only', None) is not None:
        local_only_reason = str(args.local_only).strip()
        if not local_only_reason:
            raise ValueError('--local-only requires a non-empty reason.')
        task['needs'] = {'local_only': True, 'local_only_reason': local_only_reason, 'local_only_by': '--local-only'}
    elif (ws := host_placement.canonical_dir(getattr(args, '_effective_workspace', None) or getattr(args, 'workspace', None))):
        # --workspace says where the work is, not that it must run here: a runner on a computer of its own may take it
        # when the workspace can reach it (workspace_transfer.transfer reads these facts in candidate_eval). What git
        # says is read once; the launch sends from the same reading (args._workspace_state).
        ref_workspaces = getattr(args, '_validated_ref_workspaces', None) or ()
        args._workspace_state = workspace_transfer.read(ws, defer=True, ref_workspaces=ref_workspaces)
        task['needs'] = {'workspace': workspace_transfer.facts(args._workspace_state, getattr(args, 'access', None))}
    has_files = bool(getattr(args, 'file', None))
    has_apply_to = bool(getattr(args, 'apply_to', None))
    has_workspace = bool(getattr(args, 'workspace', None))
    if has_apply_to and not has_files:
        raise ValueError('--apply-to requires at least one --file (for work on a repository, use --workspace instead).')
    if has_files and not has_workspace:
        task.setdefault('needs', {})['file_transfer'] = True
    if getattr(args, 'fast', False):
        task.setdefault('needs', {})['fast'] = True
    can_wait = getattr(args, 'can_wait_hours', None)
    if can_wait is not None:
        if not (isinstance(can_wait, (int, float)) and not isinstance(can_wait, bool) and can_wait >= 0
                and can_wait != float('inf') and can_wait == can_wait):
            raise ValueError('--can-wait-hours must be a non-negative number of hours.')
        # One flag, two readers: the allocator's limit on a later start (five-axis wait logic), and how long a transient
        # provider failure may be waited out before AgentCompass relaunches the brief on the next candidate
        # (dispatch_fallback).
        task['can_wait_hours'] = float(can_wait)
    return task


def hours_assumption(args, decision):
    """Where the budgeted hours came from, in words that are true for every case; never a figure it does not have.
    None when the caller gave --hours: their own figure is not an assumption."""
    if getattr(args, 'hours', None) is not None:
        return None
    est = decision.get('hours_estimate') or {}
    origin = {'classifier_estimate': 'the classifier estimate',
              'caller_profile': "the caller's task profile (its expected_hours)"}.get(est.get('source'))
    if origin and isinstance(est.get('hours'), (int, float)) and not isinstance(est.get('hours'), bool):
        return (f"--hours not given: budgeted {est['hours']:g}h from {origin}; "
                'an estimate, not a measurement. Pass --hours for a large or unusually small task.')
    return ('--hours not given and no classifier estimate: no hours were budgeted, and none were invented. '
            'Pass --hours, or roll again when the classifier answers.')


def is_readonly_review_profile(profile):
    """True when the classified profile describes a read-only review or audit that writes no repo code."""
    if not isinstance(profile, dict):
        return False
    if 'read_only_review' in profile:
        return bool(profile.get('read_only_review'))
    return bool(profile.get('work_kind') == 'code_audit')


def independent_reviewers(workers):
    """Workers that may take a review: only those that have never written code in their history. A worker that
    implemented or fixed the work would be reviewing itself, whatever brief overlap or chain points at it."""
    out = []
    for w in workers:
        profiles = w.get('profiles') or ([w['profile']] if isinstance(w.get('profile'), dict) else [])
        if profiles and not all(is_readonly_review_profile(p) for p in profiles):
            continue
        if isinstance(w.get('read_only_review'), bool):
            if w['read_only_review'] is True:
                out.append(w)
        elif profiles:
            out.append(w)
    return out


def _resolve_worker_bundle(worker, accounts=None):
    """Return a copy of `worker['bundle']` with `bundle_id` resolved, or None if unresolvable."""
    if not isinstance(worker, dict):
        return None
    raw = worker.get('bundle')
    bundle = dict(raw) if isinstance(raw, dict) else {}
    bid = bundle.get('bundle_id') or bundle.get('id') or worker.get('bundle_id')
    if bid:
        bundle['bundle_id'] = bid
        bundle.setdefault('id', bid)
    if not bundle.get('account'):
        return None
    if not (bundle.get('bundle_id') or bundle.get('id')):
        if accounts is None:
            import account_fleet
            accounts = account_fleet.load_accounts()
        resolved = registry.resolve_bundle(bundle, accounts, False)
        if not resolved:
            return None
        bundle = {**bundle, **resolved}
    return bundle


def named_route_conflict(args, bundle, accounts=None):
    """`roll --resume <id>` with model flags: None when every flag given names the worker's own route (they add nothing:
    the turn is the explicit resume), else the error text. --resume names the worker, and its route is the worker's
    own; a different named route contradicts it, so neither is chosen for the caller. Fast mode is part of the route:
    --fast on a worker that runs without it is such a contradiction (the entry cannot tell an absent --fast from a plain
    mode asked for, so only a given --fast is compared), unless the worker's route has no fast mode at all: then --fast
    is read as absent, as for a named route (owner, 2026-11-24)."""
    import account_fleet
    import model_resolution
    if accounts is None:
        accounts = account_fleet.load_accounts()
    if args.model not in (None, ''):
        model_resolution.check_model_pin(args.model, '--model')
    same_owner = args.account in (None, bundle.get('account')) and args.provider in (None, bundle.get('provider'))
    pool = account_fleet.pin_pool(
        accounts,
        account=args.account if same_owner else bundle.get('account'),
        provider=args.provider if same_owner else bundle.get('provider'),
        extra=(bundle,),
    )
    as_read = account_fleet.effective_pin(args.model, pool, accounts) if args.model else None
    model, named_effort = model_resolution.split_model_effort(as_read) if as_read else (None, None)
    if model and not named_effort:
        providers = account_fleet.bundle_providers(bundle, accounts) if '/' not in model else ()
        named_effort = account_fleet.resolve_model(model, accounts, providers)['effort']
    effort = args.effort or named_effort
    # Each flag the caller gave that names another route than the worker's own; the error names only these.
    conflicting = [flag for flag, differs in (
        ('--provider', args.provider and args.provider != bundle.get('provider')),
        ('--account', args.account and args.account != bundle.get('account')),
        ('--model', model and not account_fleet.pin_names_bundle(args.model, bundle, accounts, pool=pool)),
        ('--effort' if args.effort else '--model', effort and effort != bundle.get('effort')),
        # --fast on a worker whose route has no fast mode is read as absent (fast_route_lacks), as for a named route.
        ('--fast', getattr(args, 'fast', False) and not bundle.get('fast') and not fast_route_lacks(bundle, accounts)))
        if differs]
    if not conflicting:
        return None
    own = f"{bundle.get('account')}/{bundle.get('model')}:{bundle.get('effort')}{', fast' if bundle.get('fast') else ''}"
    flags = ' and '.join(dict.fromkeys(conflicting))
    return (f"--resume names the worker and its route is the worker's own ({own}); drop {flags}, or roll "
            'without --resume to launch the named route.')


GATE_CHECK_FAILED = 'the check itself failed: '


def gate_refusal_text(explicit_id, reason):
    """The refusal of a turn to the worker the caller named, in words that blame the worker only for a fact about it."""
    if reason.startswith(GATE_CHECK_FAILED):
        return (f'Nothing was launched: the quota and gate check for worker {explicit_id!r} could not be completed '
                f'({reason[len(GATE_CHECK_FAILED):]}). That is a fault of the request or of the local data, not a state of '
                'the worker: fix it and roll --resume again.')
    return (f'Nothing was launched: worker {explicit_id!r} cannot take a new turn ({reason}). '
            'Omit --resume to start a fresh worker.')


def _worker_gate_refusal(worker, usage_cache_path=None, accounts=None):
    """Gate-enforced refusal for continuing `worker`, or None when permitted. Fails closed if unresolvable."""
    if accounts is None:
        import account_fleet
        accounts = account_fleet.load_accounts()
    bundle = _resolve_worker_bundle(worker, accounts)
    if bundle is None or not (bundle.get('bundle_id') or bundle.get('id')):
        return 'worker bundle could not be resolved'
    try:
        return turn_refusal.gate_refusal(
            worker['agent_id'],
            usage_cache_path=usage_cache_path,
            bundle=bundle,
            dispatch_id=worker.get('dispatch_id'),
            accounts=accounts,
        )
    except ValueError as exc:
        # `worker_not_resolvable` is a fact about the worker (turn_refusal); any other ValueError is a fault of the request
        # or of the local data met while checking it, and says nothing about the worker.
        text = str(exc) or 'worker_not_resolvable'
        return text if text == 'worker_not_resolvable' else GATE_CHECK_FAILED + text


def resume_out_of_routing(args, worker, accounts=None):
    """Why `roll --resume` sends no turn to `worker`: its route is out of automatic routing (turn_refusal.out_of_routing:
    the user's switches take no new work, a turn to an existing worker included) and the user did not name it. The user
    names it as any named route is named (named_route_refusal: --provider, --account, --model and their words in
    --basis), and named_route_conflict refuses any route but the worker's own. None when the turn may go."""
    if accounts is None:
        import account_fleet
        accounts = account_fleet.load_accounts()
    bundle = _resolve_worker_bundle(worker, accounts)
    if bundle is None:
        return None     # _worker_gate_refusal says what could not be resolved
    switched = turn_refusal.out_of_routing(bundle, accounts)
    if not switched or named_route_refusal(args, require=True) is None:
        return None
    provider, account, model = bundle.get('provider'), bundle.get('account'), bundle.get('model')
    return (f"Nothing was launched: worker {worker.get('agent_id')!r} runs on {account}/{model}, and {switched} (the "
            "user's own setting on this machine), so no new turn goes to it. When the user names this route in this "
            f'request, repeat with --provider {provider} --account {account} --model {model} --basis "<their words>"; '
            'otherwise roll without --resume to start a worker on a route in automatic routing.')


def worker_cwd_spec(worker, accounts):
    """The account a resumed worker's turn runs on, as candidate_eval reads its cwd_regex, and that account's spec."""
    import accounts_override
    bundle = _resolve_worker_bundle(worker, accounts)
    if bundle is None:
        return None, {}
    account = accounts_override.preference_account(bundle, bundle['account'], accounts)
    return account, accounts['accounts'].get(account) or {}


def resumed_directory(task, workspace, worker, said):
    """Put the directory the explicitly resumed `worker` runs in into `task['cwd']` (host_placement.worker_directory),
    or return the refusal when it is not known and the worker's account has a cwd_regex: that is the user's own
    boundary, which neither a named route nor a named worker reaches past (as _auto_resumable refuses the same state).
    Unknown on an unrestricted account, nothing is lifted: the task says so (`cwd_unread`) and so does `said`."""
    own = host_placement.worker_directory(workspace, worker)
    if own:
        task['cwd'] = own
        return None
    import account_fleet
    account, spec = worker_cwd_spec(worker, account_fleet.load_accounts())
    agent_id = worker.get('agent_id')
    if spec.get('cwd_regex'):
        return (f'Nothing was launched: the directory of worker {agent_id!r} is not known on this machine (neither its '
                f'Paseo record nor its dispatches name one), and account {account} is restricted to directories matching '
                f"its cwd_regex {spec['cwd_regex']!r} (the user's own account setting on this machine), which neither a "
                'named route nor a named worker reaches past. Omit --resume to start a fresh worker.')
    task.pop('cwd', None)
    task['cwd_unread'] = True
    said.append(f'The directory of worker {agent_id!r} is not known on this machine (neither its Paseo record nor its '
                f'dispatches name one); account {account} has no cwd_regex, so no directory was matched for this turn: '
                'the worker resumes in its own directory.')
    return None


def _auto_resumable(worker, policy, usage_cache_path=None, accounts=None):
    """Whether roll may resume `worker` without being told to. Resuming is then the router's choice, so the two
    preference switches apply as they do to a plan: the account takes part in automatic routing on this host
    (`host_policy.account_allowed`) and the worker's model is not unchecked in model management. The gate must admit
    the turn too. The plan matched the account's `cwd_regex` against the directory a new worker would get, and the
    worker resumed instead runs in its own (host_placement.worker_directory), which the restriction must admit too: one
    that cannot be read is not resumed automatically. An explicit `--resume` is the caller's choice: it reads the gate
    (`_worker_gate_refusal`) and the same two switches unless the user named the route (resume_out_of_routing); its plan
    is matched against the worker's own directory (resumed_directory)."""
    import account_fleet
    if accounts is None:
        accounts = account_fleet.load_accounts()
    bundle = _resolve_worker_bundle(worker, accounts)
    if bundle is None or not host_policy.account_allowed(policy, bundle.get('account')):
        return False
    if fast_session_refusal(worker, accounts):
        return False
    _, cwd_spec = worker_cwd_spec(worker, accounts)
    if cwd_spec.get('cwd_regex'):
        own = host_placement.worker_directory(None, worker)
        if not own or not account_fleet.account_cwd_allowed(cwd_spec, own):
            return False
    rows = [r for r in account_fleet.bundle_rows(accounts, bundle.get('bundle_id') or bundle.get('id'))
            if r['account'] == bundle.get('account')]
    if host_policy.unchecked_bundles(rows):
        return False
    return not _worker_gate_refusal(worker, usage_cache_path=usage_cache_path, accounts=accounts)


def workspace_mismatch_text(agent_id, own_dir, requested):
    return (f'Nothing was launched: worker {agent_id!r} works in {own_dir}, and --workspace names {requested}; a '
            'worker is resumed only in its own directory, and no other worker was started in its place. Drop '
            f'--workspace to resume it where it works, or roll without --resume to start a worker in {requested}.')


def _not_reusable_text(explicit_id, parent, excluded):
    """What a caller reads when the worker it names is not one its parent can resume: the reason the registry gives."""
    refusal = (registry.Refusal('an earlier attempt of this roll already tried it',
                                'It failed this roll: roll without --resume to start a fresh worker.')
               if explicit_id in excluded
               else registry.reuse_refusal(parent, explicit_id)
               or registry.Refusal('it is not an idle worker of this parent', 'Roll without --resume to start a fresh worker.'))
    return (f'Nothing was launched: worker {explicit_id!r} cannot be resumed by parent {parent!r}: {refusal.reason}. '
            f'{refusal.remedy}')


def fast_session_refusal(worker, accounts=None):
    """Why `worker` cannot take a resumed turn as its plain route, else None: it was started fast on a route that has no
    fast contract now (fast_route_lacks). A resumed turn keeps the session's own fast setting (the host relabels the
    worker and sends the prompt; it changes no feature, fast-modes.md), so the turn would still run fast."""
    bundle = _resolve_worker_bundle(worker, accounts) or {}
    if bundle.get('fast') and (reason := fast_route_lacks(bundle, accounts)):
        return (f'Nothing was launched: worker {worker.get("agent_id")!r} was started in fast mode and {reason}; a resumed '
                'turn keeps its session\'s fast mode, so it cannot run as the plain route. Write a handoff brief and omit '
                '--resume to start a fresh worker in the plain mode.')
    return None


def _resume_refusal(out, explicit_id, error, next_text, code=2):
    return dict(out, launched=False, dispatch_mode='paseo', caller_action='roll_fresh_worker',
                error=error, agent_id=explicit_id, next=next_text), code


def match_reusable_worker(args, task, text=None, parent=None, workers=None):
    """Select an idle Paseo worker of `parent` for structured continuation:
    (1) explicit `--resume <agent_id>`, (2) explicit `task['chain']`, (3) exact `task_id` or `brief_path` equality,
    or (4) same canonical `--workspace`."""
    del text
    explicit_id = (getattr(args, 'resume', None) or '').strip()
    if explicit_id and getattr(args, 'new_worker', False):
        return None
    if not parent or getattr(args, 'new_worker', False):
        return None
    excluded = set(getattr(args, '_exclude_agents', None) or ())
    workers = [w for w in (registry.reusable_workers(parent, named=explicit_id or None) if workers is None else workers)
               if w.get('agent_id') not in excluded]
    if explicit_id:
        return next((w for w in workers if w.get('agent_id') == explicit_id), None)
    if not workers or not isinstance(task, dict):
        return None
    raw_chain = task.get('chain')
    chain = raw_chain if isinstance(raw_chain, dict) else None
    chain_agent_id = ''
    chain_id = (task.get('chain_id') or (raw_chain if isinstance(raw_chain, str) else '') or '').strip()
    if chain:
        chain_worker = chain.get('worker') if isinstance(chain.get('worker'), dict) else {}
        chain_agent_id = (chain_worker.get('agent_id') or '').strip()
        chain_id = (chain.get('id') or chain_id or '').strip()
    if chain_agent_id:
        matched = next((w for w in workers if w.get('agent_id') == chain_agent_id), None)
        if matched is not None:
            return matched
    if chain_id:
        eligible = [((not w.get('worn', False), w.get('updated_at') or ''), w)
                    for w in workers
                    if w.get('chain_id') == chain_id or chain_id in (w.get('chain_ids') or ())]
        if eligible:
            return max(eligible, key=lambda item: item[0])[1]
    task_id = task.get('task_id')
    brief_path = task.get('brief_path')
    if brief_path or getattr(args, 'task_id', None) or task_id:
        eligible = []
        for w in workers:
            if (task_id and task_id in (w.get('task_ids') or ())) or (brief_path and brief_path in (w.get('brief_paths') or ())):
                eligible.append(((not w.get('worn', False), w.get('updated_at') or ''), w))
        if eligible:
            return max(eligible, key=lambda item: item[0])[1]
    workspace = host_placement.canonical_dir(getattr(args, 'workspace', None) or task.get('workspace'))
    if workspace:
        eligible = []
        for w in workers:
            w_ws = host_placement.canonical_dir(w.get('workspace'))
            w_cwd = host_placement.canonical_dir(w.get('cwd'))
            if workspace in (w_ws, w_cwd):
                eligible.append(((not w.get('worn', False), w.get('updated_at') or ''), w))
        if eligible:
            return max(eligible, key=lambda item: item[0])[1]
    return None


def _bundle_matches_worker(bundle, worker, same_model=None):
    """`same_model` compares resolved keys, so one model under two spellings is still this worker's."""
    if not isinstance(bundle, dict) or not isinstance(worker, dict) or worker.get('worn'):
        return False
    w_bundle = worker.get('bundle') or {}
    if bool(bundle.get('fast')) != bool(w_bundle.get('fast')):
        return False
    b_id = bundle.get('bundle_id') or bundle.get('id')
    if b_id and worker.get('bundle_id') == b_id and not str(b_id).startswith('user_override_'):
        return True
    if not all(bundle.get(k) and bundle.get(k) == w_bundle.get(k) for k in ('provider', 'account', 'effort')):
        return False
    theirs, ours = w_bundle.get('model'), bundle.get('model')
    return bool(ours) and (ours == theirs or bool(same_model and theirs and same_model(ours, theirs)))


def model_comparison(fleet):
    """Do two names run the same model? A spelling does, a family guess at its target does not."""
    import account_fleet
    return lambda a, b: account_fleet.row_key(a, fleet) == account_fleet.row_key(b, fleet)


def summary(decision):
    bundle = decision.get('selected_bundle') or {}
    out = {'choice': decision.get('choice'),
           'bundle': {k: bundle[k] for k in ('provider', 'harness', 'account', 'model', 'effort', 'modeId', 'launch_model', 'fast') if bundle.get(k)},
           'reason': ((decision.get('decision') or {}).get('reason') or '')[:300] or None,
           'alerts': [a['message'] for a in decision.get('alerts') or [] if a.get('severity') == 'warn'],
           **({'warnings': warnings} if (warnings := decision.get('warnings') or (decision.get('decision') or {}).get('warnings')) else {})}
    return out


NAMED_ROUTE_FLAGS = ('provider', 'account', 'model', 'effort')     # the flags that name a route (`--effort` is optional)


def named_route_given(args):
    """The flags the caller gave that name a route. A named route is a user override: `record_constraint` needs
    `--provider`, `--account`, `--model` and `--basis` (the user's own words) for it."""
    return [flag for flag in NAMED_ROUTE_FLAGS if getattr(args, flag, None)]


def named_route_refusal(args, require=False):
    """The one owner of what a named route needs (`route_judge.record_constraint` reads it). Why the flags the caller gave
    do not make one, in one answer: what it needs, which of those were given and which are missing, and the other way out;
    None when they do make one. With no route flag given it is None, unless `require`: the caller is recording a route.
    A route named to `roll` is the user's own naming and nothing else: beside route flags, a `--constraint` other than
    `user_override` (a project rule) is refused, since only `record` reads one and holds it to this machine's switches."""
    given = named_route_given(args)
    if not given and not require:
        return None
    constraint = getattr(args, 'constraint', None)
    if given and not require and constraint not in (None, 'user_override'):
        return (f"A route named to roll is the user's own naming, with their words in --basis; --constraint {constraint} "
                f'is not that. Record a project rule with `record --constraint {constraint}` (held to this machine\'s '
                'automatic-routing switches: host policy, the model checkbox and the dispatch cadence), or drop '
                '--constraint when the user named this route in this request.')
    basis = bool((getattr(args, 'basis', None) or '').strip())
    missing = [f'--{flag}' for flag in ('provider', 'account', 'model') if flag not in given]
    if not basis:
        missing.append('--basis')
    if not missing:
        return None
    gave = [f'--{flag}' for flag in given] + (['--basis'] if basis else [])
    way_out = (f'drop {", ".join(f"--{flag}" for flag in given)}{" and --basis" if basis else ""} and let the router choose'
               if given or basis else 'leave the route to the router')
    return ('A named route needs --provider, --account, --model and --basis (the user\'s own words); --effort is optional. '
            f'This request gave {", ".join(gave) or "none of them"} and is missing {", ".join(missing)}. Add the missing '
            f'flags, or {way_out}.')


def ignored_flag_notes(args, decision, explicit_id):
    """What the caller gave that did not take effect, each in a sentence (never dropped in silence). Files are handled at
    the launch (`files_not_sent`), where the provider is known."""
    notes = []
    bundle = decision.get('selected_bundle') or {}
    if getattr(args, 'basis', None) and not named_route_given(args) and not explicit_id:
        notes.append('--basis names no route by itself and was ignored: it only quotes the user for --provider, --account, '
                     '--model or --effort.')
    if getattr(args, 'fast', False) and bundle and not bundle.get('fast'):
        # A named route with no fast mode its harness can launch runs as if --fast had not been given (the record's
        # `fast_not_applied`, as for a resume); for the router's choice --fast is a preference.
        own = decision.get('fast_not_applied') or (fast_route_lacks(bundle) if explicit_id else None)
        notes.append(fast_modes.not_applied(own) if own else '--fast was not applied (it is a preference): '
                     + ((decision.get('decision') or {}).get('fast_not_applied') or 'the chosen route runs in its plain mode') + '.')
    return notes


def fast_route_lacks(bundle, accounts=None):
    """Why `bundle`'s route has no fast mode its harness can launch (fast_modes.refusal), else None."""
    import account_fleet
    if accounts is None:
        accounts = account_fleet.load_accounts()
    model = account_fleet.canonical(bundle.get('model'), accounts)
    return fast_modes.refusal(account_fleet.bundle_harness(bundle, bundle.get('account')), model,
                              account_fleet.row_spec(accounts, model))


def files_not_sent(out, args, provider):
    """--file / --apply-to name files for a remote runner; only Dot receives them. Any other route gets neither a copy nor
    a mention of them."""
    if provider == 'dot' or not (getattr(args, 'file', None) or getattr(args, 'apply_to', None)):
        return out
    return dict(out, warnings=[*out.get('warnings', []),
                               f'--file/--apply-to files were not sent: only Dot receives them, and the {provider} route gets neither '
                               'a copy nor a mention of them. Put what the worker needs from them in the brief.'])


def none_next(decision):
    """What a caller reads when no worker fits: when only the user's own local settings keep the closest candidates out,
    name them and the ways out that work; else point to the closest candidates and their exclusions in `route.reason`."""
    settings = (decision.get('decision') or {}).get('local_settings')
    if settings:
        way = ("To use one on the user's word, name it with --provider, --account, --model and --basis (the user's own "
               'words): a named route reaches past allowed_accounts and the model-management checkbox.'
               if settings['named_route_reaches'] else
               "An account's cwd_regex holds for a named route too.")
        return ("No worker fits: only the user's own settings on this machine keep the closest candidates out ("
                + '; '.join(settings['exclusions']) + f"). They are the user's choice, not a fault. {way} Otherwise do the "
                'task yourself.')
    return ('No worker fits this brief (route.reason lists the closest candidates and why each is excluded); do it '
            'yourself.')


def defer_next(decision, wait, *, named=False):
    plan = decision.get('decision') or {}
    bundle = decision.get('selected_bundle') or {}
    wait_for = plan.get('wait_for') or {}
    window = (f"{wait_for['account']}'s {wait_for['window']} window" if wait_for.get('account') and wait_for.get('window')
              else 'its quota window')
    alloc_task = decision.get('_allocation_task') or {}
    alloc_constraints = alloc_task.get('constraints') if isinstance(alloc_task.get('constraints'), dict) else {}
    is_named = bool(
        named
        or (plan.get('task') or {}).get('named_model')
        or alloc_constraints.get('model')
        or alloc_constraints.get('bundle')
        or alloc_task.get('pinned_model')
        or decision.get('constraint') == 'user_override'
    )
    target = bundle.get('bundle_id') or bundle.get('id') or decision.get('choice')
    base = f'Defer {target} for {wait}h until {window} resets; do not launch now. Roll again then.'
    if is_named:
        if plan.get('starts_now'):
            return (f"{base} To launch sooner roll again without --can-wait-hours ({plan['starts_now']} can start now), "
                    'do the task yourself, or tell the user; do not substitute another model.')
        return f'{base} Otherwise do the task yourself or tell the user; do not substitute another model.'
    # A way out is offered only when it works: rolling without the wait helps when something can start now.
    sooner = (f"roll again without --can-wait-hours ({plan['starts_now']} can start now), " if plan.get('starts_now') else '')
    return (f'{base} To launch sooner {sooner}or do the task yourself.' if sooner else
            f'{base} Otherwise do the task yourself.')


def paseo_choice(provider, parent_host, args):
    """`(use_paseo, why_not)`: whether this launch goes through Paseo, and the first condition that says no. Dot, ChatGPT
    web and Grok Bot return before a Paseo launch and never grow a completion watcher; reachability is not asked for
    them, so a remote roll does not dial the daemon."""
    if provider in ('dot', 'chatgpt-web', 'grok-bot', 'gemini-app'):
        return False, None
    if parent_host in ('herdr', *NATIVE_HOSTS):
        return False, f'the parent runs on {parent_host}, not on Paseo'
    if not can_launch_via_paseo(provider):
        return False, f'no Paseo launcher fits the provider {provider!r}'
    if not (os.environ.get('PASEO_AGENT_ID', '').strip() or getattr(args, 'parent_id', None)):
        return False, 'there is no Paseo parent: neither PASEO_AGENT_ID nor --parent-id is set'
    if not (os.environ.get('PASEO_AGENT_ID', '').strip() or dispatch_flow.paseo_reachable()):
        return False, 'the Paseo daemon is not reachable'
    return True, None


def without_paseo(out, why):
    return dict(out, warnings=[*out.get('warnings', []),
                               f'Paseo was not used: {why}. This worker runs through its own CLI, and nothing calls back.'])


def _prepare_cli_launch(source_text, parent, out, why=None, output_path=None, ref_workspaces=None):
    """One owner for every CLI worker launch: unwatched `cli` contract with no parent mailbox, plus any Paseo warning."""
    cli_text, prompt_file = prepare_worker_prompt(
        source_text, parent, 'cli', None, watched=False, output_path=output_path, ref_workspaces=ref_workspaces)
    updated = dict(out, worker_prompt_file=str(prompt_file))
    return cli_text, (without_paseo(updated, why) if why else updated)


def python(script, *argv):
    return [sys.executable, '-X', 'utf8', str(script), *argv]


_INJECTED_FOOTER_RE = re.compile(
    r'\n+---\n+(?:# Worker(?:-to-parent communication contract| 通信与汇报契约)\b[\s\S]*|'
    r'## Output file \(required by `--output`\)\n[\s\S]*|'
    r'## Reference repositories \(read-only, from `--ref-workspace`\)\n[\s\S]*|'
    r'Parent session agent ID: `[^`\n]+`\.\s*(?:Parent host:[^\n]*\n?)?)\Z'
)


def strip_injected_contract(text):
    """Strip any previously injected worker communication contract/footer so re-rolling or pre-pasted briefs do not duplicate it."""
    if not isinstance(text, str):
        return ''
    cleaned = _INJECTED_FOOTER_RE.sub('', text)
    cleaned = re.sub(
        r'(?:\r?\n)+(?:---\r?\n+)?Parent session agent ID: `[^`\n]+`\.(?:\r?\nParent host: `[^`\n]+`\. Parent message address: `[^`\n]+`\.)?\s*\Z',
        '',
        cleaned,
    )
    return cleaned


def recipient_footer(parent, host='paseo', address=None):
    parent = require_parent_id(parent)
    target_addr = 'none (no worker-to-parent mailbox)' if host == 'cli' else (address or parent)
    return (f'Parent session agent ID: `{parent}`.\n'
            f'Parent host: `{host}`. Parent message address: `{target_addr}`.')


def communication_contract(watched=False):
    """The shared rules plus the one channel this dispatch uses. The markdown is the only copy of the rule."""
    text = WORKER_COMMUNICATION.read_text(encoding='utf-8')
    watched_heading = '## 有完成监视'
    unwatched_heading = '## 无完成监视'
    watched_at = text.find('\n' + watched_heading)
    unwatched_at = text.find('\n' + unwatched_heading)
    if watched_at < 0 or unwatched_at < watched_at:
        raise ValueError('worker communication contract is missing a channel section')
    shared = text[:watched_at].rstrip() + '\n'
    section = text[watched_at:unwatched_at] if watched else text[unwatched_at:]
    return shared + '\n' + section.strip() + '\n'


def output_contract(output_path):
    """Contract appended to local worker prompts when `--output <path>` was requested."""
    if not output_path:
        return ''
    return (
        '\n\n## Output file (required by `--output`)\n'
        f'Write your complete final report as UTF-8 (LF) to `{output_path}` (creating parent directories if needed) '
        'before finishing, and confirm the written path in your final reply.\n'
    )


def ref_workspaces_contract(ref_workspaces):
    """Contract appended to local worker prompts when `--ref-workspace` was passed (including `--local-only`)."""
    dirs = [d for d in (ref_workspaces or ()) if d]
    if not dirs:
        return ''
    items = '\n'.join(f'- `{d}`' for d in dirs)
    return (
        '\n\n## Reference repositories (read-only, from `--ref-workspace`)\n'
        'Inspect these additional local Git repositories read-only alongside the primary workspace:\n'
        f'{items}\n'
    )


def prepare_worker_prompt(text, parent, host='paseo', address=None, watched=False, output_path=None,
                          ref_workspaces=None):
    """One channel for this launch; retain the source brief and a durable native-fallback prompt."""
    base = strip_injected_contract(text)
    recipient = recipient_footer(parent, host, address)
    out_block = output_contract(output_path)
    ref_block = ref_workspaces_contract(ref_workspaces)
    prompt = base + '\n\n---\n\n' + communication_contract(watched) + ref_block + out_block + '\n' + recipient + '\n'
    if host == 'herdr':
        prompt += ('\nHerdr core return channel: send questions and [Worker final report] with the argument vector '
                   f'`hc send {parent} <message>`; check the send result. Finish this turn after reporting. '
                   'Your final reply alone is not a parent message. Do not use Paseo or user-dialog tools.\n')
    WORKER_PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
    path = WORKER_PROMPTS_DIR / f'{uuid.uuid4()}.md'
    path.write_bytes(prompt.encode('utf-8'))  # no newline translation of the caller's text
    return prompt, path


def prepare_consult_prompt(text):
    """A consultation's prompt: the brief alone. A consultant is not a worker: it has no parent to message and no report
    to send, so it gets neither the worker-communication contract nor the parent's address."""
    prompt = strip_injected_contract(text).rstrip() + '\n'
    WORKER_PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
    path = WORKER_PROMPTS_DIR / f'{uuid.uuid4()}.md'
    path.write_bytes(prompt.encode('utf-8'))
    return prompt, path


def prepare_resume_prompt(text, parent, host='paseo', address=None, output_path=None, ref_workspaces=None):
    """Resumed turns already received worker-communication.md in turn 1; send only the brief and parent address footer."""
    base = strip_injected_contract(text)
    recipient = recipient_footer(parent, host, address)
    extras = (ref_workspaces_contract(ref_workspaces) + output_contract(output_path)).lstrip('\n')
    return base + '\n\n---\n\n' + (extras + '\n' if extras else '') + recipient + '\n'


def effective_remote_workspace(args, decision, canonical_ws):
    """(workspace, inferred): explicit --workspace when given, else an auto-inferred read-only Git cwd from planning."""
    if canonical_ws:
        return canonical_ws, False
    inferred = getattr(args, '_inferred_workspace', None) or (decision or {}).get('_inferred_workspace')
    if inferred:
        return inferred, True
    return None, False


def dry_run_answer(out, args, decision, workspace):
    """A dry run's answer: nothing recorded or launched; for a remote runner on --workspace, what its launch would carry
    (workspace_transfer.preview): what would be pushed to the transfer repository and in which form, or why it is
    refused."""
    bundle = decision.get('selected_bundle') or {}
    effective_ws, inferred = effective_remote_workspace(args, decision, workspace)
    if bundle.get('provider') in host_placement.REMOTE_SURFACES and (
            remote := remote_workspace(args, decision, bundle, effective_ws, inferred=inferred)):
        out = dict(out, remote_workspace=workspace_transfer.preview(remote['state'], remote['chosen']))
        if inferred:
            out = dict(out, assumptions=[
                *out.get('assumptions', []),
                f'Inferred current Git repository {effective_ws} as a read-only workspace for remote transfer (no --workspace was passed).',
            ])
    declined = getattr(args, 'no_second_opinion', False)
    try:
        found = second_opinion.route(decision)
    except Exception as exc:    # noqa: BLE001 - as at a launch (with_second_opinion): the dry run's answer stands
        found = None
        out = dict(out, second_opinion={'sent': False, 'said': f'No second opinion: it could not be prepared '
                                                               f'({type(exc).__name__}: {str(exc)[:200]}).'})
    if found is not None:
        out = dict(out, second_opinion={'sent': False, 'said': (
            second_opinion.DECLINED if declined else
            second_opinion.held_line(found) if found['why'] else
            f"A launch would also send this brief to {found['label']} as a second opinion beside the worker.")})
    return dict(out, launched=False, dispatch_mode='dry_run', caller_action='none',
                next='Dry run: nothing recorded, pushed or launched.')


def remote_workspace(args, decision, bundle, workspace, *, inferred=False):
    """How the `--workspace` work reaches the remote runner the route chose: the rule the plan read
    (workspace_transfer.transfer), on the same reading of the workspace (build_task). None without that reading:
    no `--workspace`, or `--local-only`."""
    state = getattr(args, '_workspace_state', None)
    if not workspace:
        return None
    if state is None:
        state = workspace_transfer._DEFERRED.get(workspace)
        if state is None:
            return None
    abilities = account_fleet.model_spec(account_fleet.load_accounts(), bundle.get('model')).get('workspace_access')
    access = 'read-only' if inferred else getattr(args, 'access', None)
    found = workspace_transfer.facts(state, access)
    writing = False if inferred else workspace_transfer.writes(found, decision.get('task_profile'))
    return {'state': state, 'abilities': abilities or {}, 'writing': writing,
            'label': bundle.get('model') or bundle.get('provider'),
            'chosen': workspace_transfer.transfer(abilities, found, writing)}


def _transfer_ref_repos(state, working_tree=False):
    """Build the `ref_repos` payload for `transfer_repo.push` / `write_plan` when `state` holds reference repos."""
    if not state.get('ref_repos'):
        return None
    return [{'alias': r['alias'], 'workspace': r['dir'], 'commit': r['commit'],
             'held_back': r['held_back'], 'working_tree': working_tree} for r in state['ref_repos']]


def push_transfer(out, remote, provider):
    """For a `transfer` (workspace_transfer.transfer): push the commit's files that may leave this machine to the user's
    private transfer repository (transfer_repo.push) before the launch, and add what was pushed to the chosen transfer
    the launcher reads. Returns None, or the answer when nothing was pushed (and so nothing is launched)."""
    state, reads = remote['state'], remote['abilities']['transfer_repository']
    public_data.effect('transfer repository push')     # a branch on GitHub: a re-run would push another
    working_tree = bool((remote.get('chosen') or {}).get('working_tree'))
    include_diff = working_tree and not remote['writing']
    try:
        pushed = transfer_repo.push(state['dir'], state['commit'], state['held_back'], state['transfer']['repo'], reads,
                                    uuid.uuid4().hex[:16], returns=remote['writing'],
                                    working_tree=working_tree, include_diff=include_diff,
                                    ref_repos=_transfer_ref_repos(state, working_tree=working_tree),
                                    alias=state.get('alias'))
    except transfer_repo.NoReturnBranch as exc:
        return dict(out, launched=False, dispatch_mode=provider, caller_action='check_error',
                    error='return_branch_missing', next=f'Nothing was launched or pushed: {exc}.')
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return dict(out, launched=False, dispatch_mode=provider, caller_action='check_error',
                    error='transfer_push_failed', next=(
                        f"Nothing was launched: the work on {state['dir']} was to reach {provider} through the private "
                        f"transfer repository {state['transfer']['repo']}, and the push did not happen ({exc}). Check "
                        '`gh auth status` and that this login can push to that repository, then roll again.'))
    remote['chosen'] = dict(remote['chosen'], pushed=pushed)
    return None


DOT_WATCHER_CHECK_SECONDS = 0.15


def _start_dot_watcher(argv, task_id):
    """Start `agentcompass dot status --wait ...` detached with no console window; verify it did not exit
    immediately with an error before returning (pid, log_path)."""
    DOT_WATCH_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DOT_WATCH_DIR / f'{launch_values.path_part(task_id)}.log'
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt' else 0
    with open(log_path, 'ab') as log_handle:
        process = host_job.popen_breakaway(
            [str(a) for a in argv],
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=log_handle,
            creationflags=flags,
            start_new_session=os.name != 'nt',
        )
    deadline = time.monotonic() + DOT_WATCHER_CHECK_SECONDS
    while True:
        rc = process.poll()
        if rc is not None:
            if rc != 0:
                raise OSError(f'Dot watcher exited immediately with code {rc}')
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    return process.pid, log_path


def _accept_dot_sync_reply(reply, manifest):
    """A synchronous reply has no status command. Use that collector's acceptance and transfer cleanup here."""
    if str(DOT_RUNNER.parent) not in sys.path:
        sys.path.insert(0, str(DOT_RUNNER.parent))
    import run_dot_task
    try:
        return run_dot_task.apply_workspace_reply(reply, manifest) == run_dot_task.EXIT_OK
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f'Dot workspace reply could not be checked ({type(exc).__name__}).', file=sys.stderr)
        return False
    finally:
        run_dot_task._transfer_collected(manifest, completed=True)


def dot(args, out, prompt_file, *, task=None, decision=None, remote=None):
    files = [str(f) for f in args.file]
    target_cwd = str(args.apply_to or Path.cwd()) if files else None
    apply_to = ['--apply-to', target_cwd] if target_cwd else []
    sending = [x for f in files for x in ('--file', f)]
    output_path = getattr(args, '_validated_output', None)
    if output_path is None and getattr(args, 'output', None) is not None:
        output_path = host_placement.validate_output_path(args.output)
    output_argv = ['--output', output_path] if output_path else []
    claim = pushed = None
    if remote:
        state, writing = remote['state'], remote['writing']
        if files or args.apply_to:
            out['warnings'] = [*out.get('warnings', []),
                               '--file/--apply-to were not used: for work on --workspace the workspace\'s own files are '
                               'sent and returned (assumptions says which).']
        if writing:
            try:
                claim = registry.claim_external_workspace(
                    'dot', (decision or {}).get('decision_id'), state['dir'], workspace_transfer.HOLD_SECONDS,
                    parent_id=out.get('parent_id'), task_id=(task or {}).get('task_id'),
                    bundle=(decision or {}).get('selected_bundle'), label=getattr(args, 'title', None))
            except registry.WorkspaceBusy as busy:
                return workspace_blocked(out, busy.workspace, busy.holders, dispatch_mode='dot')
        if remote['chosen'].get('mode') == 'transfer':
            # Pushed only now, when nothing of this machine can refuse the launch any more; from here until a launch is
            # seen, every way out removes the branch.
            unpushed = push_transfer(out, remote, 'dot')
            if unpushed:
                if claim:
                    registry.release_external_claim(claim)
                return unpushed, 1
            pushed = remote['chosen']['pushed']
    try:
        if remote:
            # Work on --workspace: what is sent is what git says may be (workspace_transfer), never a list the caller
            # wrote; the result returns against the manifest of what the runner saw.
            plan = (remote['chosen'], remote['abilities'], writing)
            names, manifest = workspace_transfer.write_plan(WORKSPACE_TRANSFERS_DIR / uuid.uuid4().hex, state, *plan)
            prompt_file.write_bytes(prompt_file.read_bytes() + b'\n'
                                    + workspace_transfer.section(state, *plan).encode('utf-8'))
            # A change that returns through the transfer repository's return branch asks for no file blocks.
            blocks = writing and not (remote['chosen'].get('pushed') or {}).get('returns')
            sending = [*(['--files-from', str(names), '--base-dir', state['dir']] if names else []),
                       *(['--expect-files'] if blocks else [])]
            apply_to, target_cwd = ['--apply-manifest', str(manifest)], state['dir'] if writing else None
            out = dict(out, assumptions=[*out.get('assumptions', []),
                                         *workspace_transfer.said(state, *plan, remote['label'])],
                       remote_workspace={'mode': remote['chosen']['mode'], 'manifest': str(manifest),
                                         'sent': workspace_transfer.packet(state, remote['chosen']),
                                         'held_back': state['held_back'], 'runs_on': remote['abilities'].get('runs_on'),
                                         'writes': writing})
        command = python(DOT_RUNNER, 'run', '--prompt-file', str(prompt_file), *sending,
                         *([] if remote else apply_to), '--no-wait')
        public_data.effect('dot worker launch')     # marked before the runner starts: a launch is never repeated
        try:
            proc = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace',
                                  timeout=DOT_SUBMIT_SECONDS)
            code = proc.returncode
            stdout_text = getattr(proc, 'stdout', None) or ''
            said = getattr(proc, 'stderr', None) or ''
        except subprocess.TimeoutExpired as late:
            # The runner was stopped unanswered. What it printed before that still says whether a task exists.
            code = None
            raw_out = late.stdout or ''
            stdout_text = raw_out.decode('utf-8', 'replace') if isinstance(raw_out, bytes) else raw_out
            raw_err = late.stderr or ''
            said = raw_err.decode('utf-8', 'replace') if isinstance(raw_err, bytes) else raw_err
    except BaseException:
        if pushed:
            transfer_repo.remove(pushed['repo'], pushed['branch'])     # nothing was launched to read it
        if claim:
            registry.release_external_claim(claim)
        raise
    found = re.search(r'task_id=(\S+)', said)
    launched = True if found or code == 0 else None if code is None else False
    if claim and not found:
        # No task id can take over this hold. The synchronous collector reacquires it by the writer rule before applying files.
        registry.release_external_claim(claim)
        claim = None
    if pushed and launched is False:
        transfer_repo.remove(pushed['repo'], pushed['branch'])     # no task will read it
    recorded = None
    if launched and found and isinstance(decision, dict) and decision.get('decision_id'):
        try:
            recorded = registry.record_external_launch(
                'dot',
                found.group(1),
                decision['decision_id'],
                decision.get('selected_bundle') or {'provider': 'dot', 'account': 'dot', 'model': 'dot'},
                parent_id=out.get('parent_id'),
                task_id=(task or {}).get('task_id'),
                profile=decision.get('task_profile') or (task or {}).get('profile'),
                brief_path=(task or {}).get('brief_path'),
                cwd=target_cwd,
                claim=claim,
            )
        except OSError:
            pass
    if claim and (recorded or {}).get('workspace') != claim['workspace']:
        # No row of the task took the claim over, so nothing would ever end it but its clock: drop it. The collector
        # takes the workspace by the writer rule when it writes the result (hold_external_workspace).
        try:
            registry.release_external_claim(claim)
        except OSError:
            pass
    sync_reply = (stdout_text if (launched and not found and code == 0 and stdout_text) else None)
    result = dict(out, launched=launched, dispatch_mode='dot',
                  caller_action=('already_launched_do_not_respawn' if launched else
                                 'check_delivery_do_not_resend' if launched is None else 'check_error'),
                  **({'output_path': output_path} if output_path else {}),
                  worker={'provider': 'dot', 'task_id': found.group(1) if found else None, 'exit': code,
                          'reply': sync_reply, 'stderr': said[-1500:] or None,
                          **({'output_path': output_path} if output_path else {})})
    has_next = False
    output_failed = False
    if launched is None:
        result.update(error='dot_runner_timeout', next=(
            f'The Dot runner did not answer within {DOT_SUBMIT_SECONDS} s and printed no task id, so it is not known '
            'whether Dot received the task, and no result can be collected without an id. Do not send the brief again '
            'before checking: run the doctor command of the dot-subagent skill (scripts/dot-subagent.cmd doctor) and '
            'look at the tasks the Dot service lists.'
            + (' The workspace is not held for it.' if remote and remote['writing'] else '')))
        has_next = True
    elif not launched:
        result.update(error=f'dot_runner_exit_{code}', next=dot_failure_next(code))
        has_next = True
    if found:
        tid = found.group(1)
        result['continuation_argv'] = entry.argv('dot', 'status', '--task-id', tid, '--wait', '120', *apply_to, *output_argv)
        notify = out.get('parent_host') == 'paseo' and bool(out.get('parent_id'))
        if launched and notify and not host_job.ends_children():
            title = getattr(args, 'title', None) or title_of((task or {}).get('objective') or '')
            result_file = DOT_WATCH_DIR / f'{launch_values.path_part(tid)}.result.json'
            watch_argv = entry.argv(
                'dot', 'status', '--task-id', tid, '--wait', str(DOT_WATCH_SECONDS),
                *apply_to, *output_argv,
                '--notify-parent', out['parent_id'], f'--notify-title={title}', '--notify-result', str(result_file),
            )
            try:
                pid, log_path = _start_dot_watcher(watch_argv, tid)
            except OSError as exc:
                result['warnings'] = [*result.get('warnings', []),
                                      f'Dot background watcher did not start ({exc}); run continuation_argv to collect the result.']
            else:
                result['worker']['completion_notification'] = {
                    'status': 'watching', 'pid': pid, 'log': str(log_path), 'result': str(result_file),
                }
                out_note = f' and atomically write the complete reply to {output_path}' if output_path else ''
                result['next'] = (
                    f'Worker is ALREADY launched on Dot (task_id={tid}) and watched in the background (PID {pid}). '
                    f'Do NOT call create_agent, Agent, spawn_agent, invoke_subagent, or run next_argv; AgentCompass '
                    f'will notify the parent automatically on completion{out_note}. '
                    'Use continuation_argv only to recover if the watcher stops.'
                )
                has_next = True
    elif launched and code == 0 and (remote or output_path):
        # Acceptance owns transfer cleanup even for an empty reply. --output only requests a copy after acceptance.
        accepted = not remote or _accept_dot_sync_reply(sync_reply or '', manifest)
        empty = not (sync_reply or '').strip()
        if empty or not accepted:
            reason = 'empty_sync_reply' if empty else 'apply_failed'
            explanation = ('Dot exited 0 without a task_id or reply text.' if empty else
                           f'Dot workspace acceptance failed. Check stderr and the diagnostics beside {manifest}.')
            result['worker']['reply'] = None
            if output_path:
                result.update(output_written=False, output_error=reason)
                result['worker'].update(output_written=False, output_error=reason)
                explanation += f' Nothing was written to --output {output_path}.'
            result.update(error=f'dot_{reason}', caller_action='check_error', next=explanation)
            return result, 1
        if output_path:
            try:
                written = host_placement.atomic_write_output(output_path, sync_reply)
            except (OSError, ValueError) as exc:
                err = f'{type(exc).__name__}: {exc}'
                output_failed = True
                result.update(output_written=False, output_error=err, error='output_write_failed',
                              next=f'Dot returned a synchronous reply (kept in worker.reply), but writing --output {output_path} failed: {err}.')
                result['worker'].update(output_written=False, output_error=err)
                has_next = True
            else:
                result.update(output_path=written['output_path'], output_bytes=written['bytes_written'],
                              output_written=True,
                              next=f"Dot completed synchronously and atomically wrote the reply to {written['output_path']} ({written['bytes_written']} bytes).")
                result['worker'].update(output_path=written['output_path'], output_bytes=written['bytes_written'],
                                        output_written=True)
                has_next = True
        else:
            result['next'] = 'Dot completed synchronously. Read the accepted reply in worker.reply.'
            has_next = True
    if launched and not has_next:
        out_note = f' (running continuation_argv writes the completed reply to {output_path})' if output_path else ''
        result['next'] = ('Worker is ALREADY launched on Dot by roll. Do NOT call create_agent, Agent, '
                          f'spawn_agent, or invoke_subagent; use continuation_argv or read worker.reply{out_note}.')
    return result, 1 if output_failed else (0 if launched is None or (launched and code in (0, 3)) else 1)


DOT_SUBMIT_SECONDS = 180    # the runner submits and returns (--no-wait); unanswered after this it is stopped
# What the Dot runner's exit codes mean, by the runner's own documentation (skills/dot-subagent/SKILL.md, Outcomes; its
# EXIT_* constants): 0 completed or submitted, 1 failed, 2 usage or configuration, 3 still open.
DOT_EXIT_MEANING = {
    1: 'the runner reports the task, or its call to dot2api, as failed',
    2: 'the runner refused its arguments, could not read its configuration, or says the Dot service is not running or rejected the credential (its stderr names which)',
    3: 'the runner reports the task as still open but printed no task id',
}


def dot_failure_next(code):
    """What a caller reads when the Dot runner started nothing: its exit code, what the runner means by it and where its
    output is. The runner's own output is not repeated here: it can carry what the service answered, and a filter cannot
    tell which lines are safe to show."""
    meaning = DOT_EXIT_MEANING.get(code, 'the runner ended abnormally')
    return (f'Nothing was launched on Dot: the runner exited {code} ({meaning}) without a task id, so there is no task to '
            'observe. Its output is kept in the file `details` names (worker.stderr). Run the doctor command of the '
            'dot-subagent skill (scripts/dot-subagent.cmd doctor) to check that dot2api is deployed and the credential is '
            'accepted, then roll the brief again.')


def gemini_task_launch(args, out, prompt_file, *, task=None, decision=None, remote=None):
    """The Gemini Task route (gemini_task): a run directory with the prompt, and for work on --workspace the packet,
    the manifest the returned files are checked against and, when the work writes, the hold on the workspace; recorded
    as launched; the parent gets the one command that sends it once, waits for the task and applies its files. A task
    blocks for up to WAIT_SECONDS, so the command is handed over instead of being backgrounded here."""
    import gemini_task
    decision = decision or {}
    bundle = decision.get('selected_bundle') or {}
    text = prompt_file.read_text(encoding='utf-8')
    names = base_dir = manifest = claim = transfer_plan = None
    writing = False
    if remote:
        state, writing = remote['state'], remote['writing']
        if remote['chosen'].get('mode') == 'transfer':
            # The job branch is pushed by the run's own command right before it sends (gemini_task._push): a launch
            # that is never run pushes nothing. What the runner is told names the branch and the files git must mark
            # executable, never the tree (workspace_transfer.import_lines).
            job, reads = uuid.uuid4().hex[:16], remote['abilities']['transfer_repository']
            working_tree = bool(remote['chosen'].get('working_tree'))
            wt_left = ((state['transfer'].get('working_tree') or {}).get('left_out')
                       if working_tree else None)
            base_left = wt_left if isinstance(wt_left, dict) else state['transfer']['left_out']
            skipped = {**base_left, **workspace_transfer.form_set(state, reads['form'])}
            if state.get('ref_repos'):
                executable = []
                all_repos = [{'alias': state['alias'], 'dir': state['dir'], 'commit': state['commit'], 'files': state['files']},
                             *state['ref_repos']]
                for r in all_repos:
                    r_entries = (transfer_repo.working_tree_listing(r['dir']) if working_tree
                                 else transfer_repo.listing(r['dir'], r['commit']))
                    prefix = f"{r['alias']}/"
                    for path, mode, *_ in r_entries:
                        mounted = f'{prefix}{path}'
                        if mode == '100755' and path in r['files'] and mounted not in skipped:
                            executable.append(mounted)
                executable.sort()
            else:
                entries = (transfer_repo.working_tree_listing(state['dir']) if working_tree
                           else transfer_repo.listing(state['dir'], state['commit']))
                executable = sorted(path for path, mode, *_ in entries
                                    if mode == '100755' and path in state['files'] and path not in skipped)
            remote['chosen'] = dict(remote['chosen'], planned={'repo': state['transfer']['repo'],
                                                               'branch': transfer_repo.BRANCH_PREFIX + job,
                                                               'executable': executable})
        plan = (remote['chosen'], remote['abilities'], writing)
        _, manifest = workspace_transfer.write_plan(WORKSPACE_TRANSFERS_DIR / uuid.uuid4().hex, state, *plan)
        if remote['chosen'].get('mode') == 'transfer':
            expected_digests = (json.loads(manifest.read_text(encoding='utf-8')).get('files')
                                if working_tree else None)
            transfer_plan = transfer_repo.write_plan(WORKSPACE_TRANSFERS_DIR / uuid.uuid4().hex / 'transfer-plan.json',
                                                     state['dir'], state['commit'], state['held_back'],
                                                     state['transfer']['repo'], reads, job, working_tree=working_tree,
                                                     expected_digests=expected_digests,
                                                     include_diff=(working_tree and not writing),
                                                     ref_repos=_transfer_ref_repos(state, working_tree=working_tree),
                                                     alias=state.get('alias'))
        text = text.rstrip() + '\n\n' + workspace_transfer.section(state, *plan)
        names, base_dir = workspace_transfer.packet(state, remote['chosen']), state['dir']
        out = dict(out, assumptions=[*out.get('assumptions', []), *workspace_transfer.said(state, *plan, remote['label'])],
                   remote_workspace={'mode': remote['chosen']['mode'], 'manifest': str(manifest), 'sent': names,
                                     'held_back': state['held_back'], 'runs_on': remote['abilities'].get('runs_on'),
                                     'writes': writing})
        if writing:
            try:
                claim = registry.claim_external_workspace(
                    'gemini-app', decision.get('decision_id'), state['dir'], workspace_transfer.HOLD_SECONDS,
                    parent_id=out.get('parent_id'), task_id=(task or {}).get('task_id'), bundle=bundle,
                    label=getattr(args, 'title', None))
            except registry.WorkspaceBusy as busy:
                return workspace_blocked(out, busy.workspace, busy.holders, dispatch_mode='gemini-app')
    output_path = getattr(args, '_validated_output', None)
    if output_path is None and getattr(args, 'output', None) is not None:
        output_path = host_placement.validate_output_path(args.output)
    notify = out.get('parent_host') == 'paseo' and bool(out.get('parent_id'))
    title = getattr(args, 'title', None) or title_of((task or {}).get('objective') or text)
    try:
        composed = gemini_task.compose(text, names, base_dir, expect_files=writing)
        run_id, run_dir = gemini_task.prepare(bundle.get('account'), composed, manifest=manifest,
                                              runs_on=(remote or {}).get('abilities', {}).get('runs_on'),
                                              decision_id=decision.get('decision_id'), writes=writing,
                                              transfer_plan=transfer_plan, output_path=output_path,
                                              parent_id=out.get('parent_id'), notify=notify, title=title)
    except BaseException:
        if claim:
            registry.release_external_claim(claim)      # nothing was prepared, so nothing can be sent
        raise
    public_data.effect('gemini-task worker launch')     # the run is recorded before the parent sends it: never repeated
    recorded = None
    if decision.get('decision_id'):
        try:
            recorded = registry.record_external_launch(
                'gemini-app', run_id, decision['decision_id'], bundle, parent_id=out.get('parent_id'),
                task_id=(task or {}).get('task_id'), profile=decision.get('task_profile') or (task or {}).get('profile'),
                brief_path=(task or {}).get('brief_path'), cwd=(remote or {}).get('state', {}).get('dir') if writing else None,
                claim=claim)
        except OSError:
            pass
    if claim and (recorded or {}).get('workspace') != claim['workspace']:
        try:
            registry.release_external_claim(claim)      # no row took the claim over: the collector takes it when writing
        except OSError:
            pass
    command = entry.argv('gemini-task', 'run', '--run', str(run_dir))
    worker = {'provider': 'gemini-app', 'account': bundle.get('account'), 'run': str(run_dir),
              **({'output_path': output_path} if output_path else {})}
    base_out = dict(out, **({'output_path': output_path} if output_path else {}))
    if notify and not host_job.ends_children():
        try:
            pid = gemini_task.start_background(command, run_dir)
        except OSError as exc:
            base_out = dict(base_out, warnings=[
                *base_out.get('warnings', []),
                f'Gemini Task background runner did not start ({exc}); run next_argv to send and collect it.',
            ])
        else:
            worker.update(
                pid=pid,
                continuation_argv=command,
                completion_notification={'status': 'watching', 'pid': pid, 'log': str(run_dir / 'background.log')},
            )
            out_note = f' and atomically write the complete reply to {output_path}' if output_path else ''
            return dict(
                base_out, launched=True, dispatch_mode='gemini-app', caller_action='already_launched_do_not_respawn',
                worker=worker,
                next=(f'Worker is ALREADY launched on Gemini Task in the background (PID {pid}). Do NOT run next_argv '
                      f'or launch another worker; AgentCompass will notify the parent automatically on completion{out_note}. '
                      'Use worker.continuation_argv only to recover if the background runner stops.'),
            ), 0
    out_note = f' and atomically writes the completed reply to {output_path}' if output_path else ''
    return dict(base_out, launched=False, dispatch_mode='gemini-app', caller_action='run_next_argv', next_argv=command,
                worker=worker,
                next=('Run next_argv once, in the background: it sends the brief to the Gemini Task once, waits up to '
                      f'{gemini_task.WAIT_SECONDS // 60} min for the task{out_note} and prints what became of it (exit 0 done, 3 still '
                      'running: run it again to collect, 4 needs the owner: tell the user its owner_action, 1 failed). '
                      'Running it again never sends the brief twice. Do NOT also launch another worker for this brief.')), 0


def consult_reading(prompt_file, remote, before=''):
    """Work on --workspace for a consultation: the consultation reads the commit (public, or pushed to the transfer
    repository) by its own connector (and only then is given that read-only grant) and receives the rest as text in the
    prompt. It writes nothing, and its answer says that it ran nothing (workspace_transfer.RAN_NOTHING). Appends `before`
    and what the reader is told of the workspace to the prompt; returns (the client's arguments for it, the chosen
    transfer as the reader is told it)."""
    state, chosen, abilities = remote['state'], remote['chosen'], remote['abilities']
    given = []
    if chosen['mode'] == 'transfer':
        # The push happens in the consultation's own command, right before it sends (transfer_repo.push_planned):
        # a consultation that is never run pushes nothing.
        job = uuid.uuid4().hex[:16]
        working_tree = bool(chosen.get('working_tree'))
        plan = transfer_repo.write_plan(WORKSPACE_TRANSFERS_DIR / uuid.uuid4().hex / 'transfer-plan.json',
                                        state['dir'], state['commit'], state['held_back'], state['transfer']['repo'],
                                        abilities['transfer_repository'], job,
                                        working_tree=working_tree, include_diff=working_tree,
                                        ref_repos=_transfer_ref_repos(state, working_tree=working_tree),
                                        alias=state.get('alias'))
        chosen = dict(chosen, planned={'repo': state['transfer']['repo'],
                                       'branch': transfer_repo.BRANCH_PREFIX + job})
        given += ['--transfer-plan', str(plan)]
    prompt_file.write_bytes(prompt_file.read_bytes() + b'\n' + (before + (before and '\n')).encode('utf-8')
                            + workspace_transfer.consult_section(state, chosen, abilities).encode('utf-8'))
    given += [*(['--read-repository'] if chosen['mode'] in ('fetch', 'transfer') else []),
              '--answer-note', workspace_transfer.RAN_NOTHING]
    return given, chosen


def consult(args, out, prompt_file, *, task=None, decision=None, remote=None):
    base = args.brief if args.brief is not None else prompt_file
    target = registry.consult_folder(base)
    given = ['--prompt', str(prompt_file), '--out', str(target)]
    if remote:
        state, abilities = remote['state'], remote['abilities']
        reading, chosen = consult_reading(prompt_file, remote)
        given += reading
        out = dict(out, assumptions=[*out.get('assumptions', []),
                                     *workspace_transfer.consult_said(state, chosen, abilities, remote['label'])],
                   remote_workspace={'mode': chosen['mode'], 'sent': workspace_transfer.packet(state, chosen),
                                     'held_back': state['held_back'], 'runs_on': abilities.get('runs_on'),
                                     'writes': False})
        if args.file or args.apply_to:
            out['warnings'] = [*out.get('warnings', []),
                               '--file/--apply-to were not used: for work on --workspace the workspace\'s own files are '
                               'read or sent (assumptions says which).']
    command = entry.argv('chatgpt-web', *given)
    if isinstance(decision, dict) and decision.get('decision_id'):
        # The one command that sends this consultation is handed over here and roll sees no later step, so the registry
        # records the launch now: the account's dispatch cadence counts it (dispatch_registry.launch_record).
        try:
            registry.record_external_launch(
                'chatgpt-web',
                decision['decision_id'],
                decision['decision_id'],
                decision.get('selected_bundle') or {},
                parent_id=out.get('parent_id'),
                task_id=(task or {}).get('task_id'),
                profile=decision.get('task_profile') or (task or {}).get('profile'),
                brief_path=(task or {}).get('brief_path'),
                cwd=None,
                consult_out=str(target),
            )
        except OSError:
            pass
    # A browser consultation blocks for up to 30 minutes; hand over the one command instead of backgrounding it.
    unsupported_out = getattr(args, '_validated_output', None) or out.get('output_path')
    clean_out = {k: v for k, v in out.items() if k != 'output_path'}
    if unsupported_out:
        clean_out['warnings'] = [
            *clean_out.get('warnings', []),
            f'--output ({unsupported_out}) is not supported by chatgpt-web; read <out>/response.md or copy it after collection.',
        ]
        clean_out['output_unsupported'] = True
    next_msg = 'Run next_argv (blocks until the answer is in <out>/response.md).'
    if unsupported_out:
        next_msg += f' Note: chatgpt-web does not support --output ({unsupported_out}); copy <out>/response.md manually.'
    return dict(clean_out, launched=False, dispatch_mode='chatgpt-web', caller_action='run_next_argv', next_argv=command,
                next=next_msg), 0


def with_second_opinion(args, res, code, decision, task, text, parent, parent_host, workspace):
    """`res` with the second opinion of a read-only review (second_opinion): sent beside the worker when the advisor of
    its kind is open for the brief, else the one line saying why not. The worker's launch is done before this and never
    depends on it: whatever happens here, `res` and `code` stand."""
    if status_of(res, code) not in ('launched', 'pending', 'native'):
        return res, code        # no worker was launched: nothing to give a second opinion beside
    try:
        found = second_opinion.route(decision)
        if found is None:
            return res, code
        if getattr(args, 'no_second_opinion', False):
            return dict(res, second_opinion={'sent': False, 'said': second_opinion.DECLINED}), code
        if found['why']:
            return dict(res, second_opinion={'sent': False, 'said': second_opinion.held_line(found)}), code
        sent = send_second_opinion(args, found, decision, task, text, parent, parent_host, workspace)
    except BaseException as exc:    # noqa: BLE001 - the worker is launched: whatever stops its second opinion, even an
        # interrupt while it is prepared, is only said, and the worker's answer still reaches the caller
        sent = {'sent': False, 'said': f'No second opinion: it could not be prepared ({type(exc).__name__}: '
                                       f'{str(exc)[:200]}); the worker is not affected.'}
    return dict(res, second_opinion=sent), code


def send_second_opinion(args, found, decision, task, text, parent, parent_host, workspace):
    """Compose the advisor's prompt (the brief, what a second reader is asked for, the change and how to read it, the
    workspace as a consultation reads it), record the seat it takes and start, or hand over, the one command that sends
    it (second_opinion.run)."""
    bundle = found['bundle']
    effective_ws, inferred_ws = effective_remote_workspace(args, decision, workspace)
    remote = remote_workspace(args, decision, bundle, effective_ws, inferred=inferred_ws)
    _, prompt_file = prepare_consult_prompt(text)
    job_id = uuid.uuid4().hex[:16]
    # Its own folder, also for two rolls of one brief in the same second: the seat row and the answer are matched to it.
    target = registry.consult_folder(args.brief if args.brief is not None else prompt_file)
    target = target.with_name(f'{target.name}-{job_id[:8]}')
    before = second_opinion.SECTION
    given = ['--prompt', str(prompt_file), '--out', str(target)]
    if remote:
        if not remote['state'].get('ref_repos') and (change := workspace_transfer.review_change(remote['state'])) is not None:
            before += '\n' + workspace_transfer.review_section(change, remote['chosen'])
        reading, chosen = consult_reading(prompt_file, remote, before)
        given += reading
    else:
        prompt_file.write_bytes(prompt_file.read_bytes() + b'\n' + before.encode('utf-8'))
        given += ['--answer-note', workspace_transfer.RAN_NOTHING]
        chosen = None
    public_data.effect('chatgpt-web second opinion')    # its seat is recorded and its command started: never repeated
    # The seat is held from now while the client could still send; its own submission line later sets its time, and a
    # prompt the client records as not sent, or no record past its time to send, frees it (dispatch_registry.launch_records,
    # consult_not_sent); a runner that never starts, or that ends with nothing sent, releases it at once
    # (second_opinion.release_seat).
    seat = registry.record_external_launch(
        'chatgpt-web', job_id, f"{decision['decision_id']}/second-opinion", bundle, parent_id=parent,
        task_id=f"{task.get('task_id')}/second-opinion", profile=decision.get('task_profile'),
        brief_path=task.get('brief_path'), consult_out=str(target)) if decision.get('decision_id') else None
    notify = parent_host == 'paseo' and bool(parent)
    background = notify and not host_job.ends_children()
    try:
        job = second_opinion.write_job(job_id, entry.argv('chatgpt-web', *given), target, parent_id=parent,
                                       notify=notify, label=found['label'],
                                       title=getattr(args, 'title', None) or title_of(text),
                                       dispatch_id=(seat or {}).get('dispatch_id'))
        argv = entry.argv('second-opinion', '--job', str(job))
        pid = second_opinion.start(argv) if background else None
    except BaseException as exc:
        second_opinion.release_seat((seat or {}).get('dispatch_id'), parent,
                                    f'the runner did not start: {type(exc).__name__}: {exc}')
        raise
    reads = (f" and commit {remote['state']['commit'][:10]}" + (
        f" through branch {chosen['planned']['branch']} of the private transfer repository {chosen['planned']['repo']} "
        '(pushed right before it sends, removed when the answer is complete)' if chosen.get('mode') == 'transfer' else
        f" of {remote['state']['fetch']['url']}" if chosen.get('mode') == 'fetch' else ' as files in its prompt')
             if remote else '')
    head = f"Second opinion: {found['label']} reads this brief{reads}."
    out = {'sent': None, 'job': str(job), 'out': str(target), 'prompt_file': str(prompt_file)}
    if background:
        return dict(out, sent=True, pid=pid, said=(
            f'{head} Sent in the background (pid {pid}); its answer comes to you as a message when it is complete '
            f'(GPT-6 Pro takes about 10 minutes or more). {second_opinion.ADVICE}'))
    why = ('this host ends the processes of a command when it returns' if notify
           else 'nothing can message this parent when it ends')
    return dict(out, next_argv=argv, said=(
        f'{head} Not started ({why}): run second_opinion_argv once, in the background; it sends the brief once, waits '
        f'for the complete answer and prints where it is ({target / "response.md"}). Running it again sends nothing. '
        f'{second_opinion.ADVICE}'))


def grok_bot(args, out, prompt_file, task, bundle, *, decision=None):
    """Same external-runner receipt/continuation surface as Dot; no Paseo adapter."""
    import run_grok_bot as runner
    if args.file or args.apply_to or args.local_only or getattr(args, 'workspace', None):
        raise ValueError('grok-bot runs remotely and accepts text only; local-only/file-transfer options are unsupported.')
    if bundle.get('model') != 'grok-bot' or bundle.get('account') != 'grok-bot' or bundle.get('effort'):
        raise ValueError('Use --provider grok-bot --account grok-bot --model grok-bot without an effort; upstream owns model selection.')
    try:
        public_data.effect('grok-bot worker launch')    # marked before the runner starts: a launch is never repeated
        receipt = runner.submit(prompt_file.read_text(encoding='utf-8'), out['parent_id'], task['task_id'])
    except (runner.TransportError, OSError, ValueError) as exc:
        return dict(out, launched=False, dispatch_mode='grok-bot', caller_action='check_error', error=str(exc)), 1
    delivery = receipt['delivery']
    completed = receipt['state'] == 'completed'
    if receipt.get('task_id') and receipt.get('state') != 'failed' and isinstance(decision, dict) and decision.get('decision_id'):
        try:
            registry.record_external_launch(
                'grok-bot',
                receipt['task_id'],
                decision['decision_id'],
                bundle,
                parent_id=out.get('parent_id'),
                task_id=task.get('task_id'),
                profile=decision.get('task_profile') or task.get('profile'),
                brief_path=task.get('brief_path'),
                cwd=None,
                completed=completed,
            )
        except OSError:
            pass
    unsupported_out = getattr(args, '_validated_output', None) or out.get('output_path')
    clean_out = {k: v for k, v in out.items() if k != 'output_path'}
    if unsupported_out:
        clean_out['warnings'] = [
            *clean_out.get('warnings', []),
            f'--output ({unsupported_out}) is not supported by grok-bot; read the reply directly or write it after collection.',
        ]
        clean_out['output_unsupported'] = True
    result = dict(clean_out, launched=True if completed or delivery == 'accepted' else False if delivery == 'rejected' else None,
                  dispatch_mode='grok-bot', completed=completed, worker=receipt,
                  caller_action='completed' if completed else 'already_launched_do_not_respawn' if delivery == 'accepted' else
                  'check_delivery_do_not_resend' if delivery == 'unknown' else 'check_error')
    if receipt['state'] not in ('completed', 'failed'):
        result['continuation_argv'] = entry.argv('grok-bot', 'status', '--task-id', receipt['task_id'], '--wait', '30')
        result['next'] = 'Read continuation_argv; never repeat an uncertain send. Relay needs_input to the parent; resolve cards in the official app.'
        if unsupported_out:
            result['next'] += f' Note: grok-bot does not support --output ({unsupported_out}).'
    elif unsupported_out:
        result['next'] = f'Grok Bot finished without --output support ({unsupported_out}); read worker directly.'
    return result, 1 if receipt['state'] == 'failed' else 0


def settle_claim(claim_row, res, refusal, *, new_worker=False):
    """A host claim after its start: stamped launched when the worker started, or may have (Herdr's uncertain send,
    `launched` None); canceled with `refusal` when nothing started (`launched` False), recording a separate one-use
    `native` hand-over when `roll.cli` hands an expressible launch to the caller (`launch_with_native_host_tool`). A
    worker `roll.cli` started is named by its process in the same stamp, so the registry settles the claim when it exits."""
    if res.get('launched') is False:
        registry.settle_host_claim(claim_row['dispatch_id'], 'canceled', refusal)
        if res.get('caller_action') == 'launch_with_native_host_tool':
            registry.hand_over_native(
                claim_row['dispatch_id'],
                native_tool=res['native_tool'],
                launch_fields=res['launch_fields'],
                hook_model=res.get('hook_model'),
                new_worker=new_worker,
            )
    else:
        worker = res.get('worker') if res.get('dispatch_mode') == 'cli' else None
        registry.host_claim_launched(
            claim_row['dispatch_id'],
            process={'pid': worker.get('pid'), 'started': worker.get('started'), 'run': worker.get('run'),
                     'exited': worker.get('exit') is not None} if isinstance(worker, dict) else None)


def task_access(args, read_only_review=None):
    """--access wins, then the classifier's access / read_only_review, and anything else writes: a wrong block is loud
    and has a way out, a wrong exemption silently lets a second writer in."""
    explicit = getattr(args, 'access', None)
    if explicit:
        return 'read_only' if explicit == 'read-only' else 'write'
    if isinstance(read_only_review, dict):
        classified = read_only_review.get('access')
        if classified in ('read-only', 'read_only'):
            return 'read_only'
        if classified == 'write':
            return 'write'
        read_only_review = read_only_review.get('read_only_review')
    if read_only_review in ('read-only', 'read_only'):
        return 'read_only'
    if read_only_review == 'write':
        return 'write'
    return 'read_only' if read_only_review is True else 'write'


def same_cwd_warning(out, cwd, parent):
    """Without `--workspace`, parallel workers commonly start in one checkout and create their own worktrees, so
    other unsettled writers in `cwd` are reported as a warning and block nothing."""
    others = registry.writers_at(cwd, caller=parent)
    if not others:
        return out
    named = '; '.join(f"{h.get('state')} dispatch {h.get('dispatch_id')} ({h.get('title')})" for h in others)
    note = f'{cwd} already has unsettled writer dispatches and this worker will also write there: {named}.'
    return dict(out, assumptions=[*out.get('assumptions', []), note], warnings=[*out.get('warnings', []), note])


def workspace_blocked(out, workspace, holders, dispatch_mode='paseo', resumable_ids=None):
    named = '; '.join(
        # A remote runner's write work holds the workspace until its result is collected, or its hold ends by itself.
        f"remote task {h['dispatch_id']} writes there: its result is collected by the next_argv its roll returned, and its "
        f"hold ends by itself at {h['held_until']}" if h.get('held_until') else
        # A worker sent a follow-up after its dispatch ended is a writer by what Paseo shows now, not by that dispatch's state.
        f"agent {h['agent_id']} is {h['agent_status']} there now (its dispatch {h.get('dispatch_id')} is {h.get('state')})"
        if h.get('agent_status') and h.get('agent_id') else
        f"{h.get('state')} dispatch {h.get('dispatch_id')} (agent {h.get('agent_id') or 'not created yet'})" for h in holders)
    idle_resume = [h['agent_id'] for h in holders if h.get('agent_id') and h.get('agent_id') in (resumable_ids or ())]
    if idle_resume:
        resume_hint = ' or '.join(f'--resume {aid}' for aid in idle_resume)
        action_hint = f'Resume the idle worker with {resume_hint}, or create a separate worktree for parallel work.'
    else:
        action_hint = 'Wait for it to finish, then roll this brief again, or create a separate worktree for parallel work.'
    return dict(out, launched=False, dispatch_mode=dispatch_mode, caller_action='resolve_workspace_writer',
                error='workspace_has_active_writer', blocked_by=holders,
                next=f'Nothing was launched: workspace {workspace} already has a writer: {named}. {action_hint} '
                     'If this brief only reads, roll it with --access read-only.'), 2


def placement_refused(out, dispatch_mode, placed):
    return dict(out, launched=False, dispatch_mode=dispatch_mode, caller_action=placed['caller_action'],
                error=placed['error'], next=placed['next']), 1


def paseo(args, out, decision, task, text, parent, usage, judge=None):
    dispatch_flow.reconcile()
    decision_profile = (
        decision.get('task_profile')
        or ((decision.get('decision') or {}).get('task') or {}).get('profile')
        or task.get('profile')
    )
    is_ro_review = is_readonly_review_profile(decision_profile)
    access = task_access(args, decision_profile if isinstance(decision_profile, dict) else None)
    workspace = host_placement.canonical_dir(getattr(args, 'workspace', None))
    probe = None
    holders = []
    if workspace:
        if access == 'write':
            holders, unavailable, probe = dispatch_flow.workspace_holders(workspace, parent)
            if probe and probe.get('placeable') is False:
                return placement_refused(out, 'paseo', host_placement.place('paseo', workspace, paseo_probe=probe))
            if unavailable:
                out = dict(out, assumptions=[*out.get('assumptions', []),
                                             f'Running agents in workspace {workspace} could not be read ({unavailable}); only recorded dispatches were checked.'])
        else:
            # A reader holds no claim on the directory: only the placement is read (the holders are not its conflict).
            _, unavailable, probe = dispatch_flow.workspace_holders(workspace, parent)
            if probe and probe.get('placeable') is False:
                return placement_refused(out, 'paseo', host_placement.place('paseo', workspace, paseo_probe=probe))
            if unavailable:
                out = dict(out, assumptions=[*out.get('assumptions', []),
                                             f'Paseo could not be read for workspace {workspace} ({unavailable}); the '
                                             'placement there was not verified, and the worker is started with that cwd.'])
    resume_agent_id = None
    resumed_worker = None
    resume_bundle = None
    explicit_id = (getattr(args, 'resume', None) or '').strip()
    if explicit_id and getattr(args, 'new_worker', False):
        return _resume_refusal(out, explicit_id, 'conflicting_flags',
                               'Cannot combine --resume and --new-worker; pass one or the other.', code=1)
    excluded = set(getattr(args, '_exclude_agents', None) or ())
    all_reusable = [w for w in registry.reusable_workers(parent, named=explicit_id or None)
                    if w.get('agent_id') not in excluded]
    import account_fleet
    fleet = account_fleet.load_accounts()
    same_model = model_comparison(fleet)
    usage_cache_path = getattr(args, 'usage_cache', None)
    if explicit_id:
        explicit_worker = next((w for w in all_reusable if w.get('agent_id') == explicit_id), None)
        if explicit_worker is None:
            return _resume_refusal(
                out, explicit_id, 'resume_worker_unavailable', _not_reusable_text(explicit_id, parent, excluded),
            )
        if is_ro_review and not independent_reviewers([explicit_worker]):
            return _resume_refusal(
                out, explicit_id, 'resume_writer_for_review',
                f'Nothing was launched: worker {explicit_id!r} previously wrote or modified code and cannot be resumed '
                'for an independent read-only review. Omit --resume to start a fresh reviewer.',
            )
        if explicit_worker.get('worn') or (decision.get('decision') or {}).get('action') == 'rotate':
            return _resume_refusal(
                out, explicit_id, 'resume_worker_worn',
                f'Nothing was launched: worker {explicit_id!r} reached the context rotation limit and cannot be resumed. '
                'Write a handoff brief and omit --resume to start a fresh worker.',
            )
        if gate_reason := _worker_gate_refusal(explicit_worker, usage_cache_path=usage_cache_path, accounts=fleet):
            return _resume_refusal(out, explicit_id, 'resume_worker_gated', gate_refusal_text(explicit_id, gate_reason))
        if switched := resume_out_of_routing(args, explicit_worker, fleet):
            return _resume_refusal(out, explicit_id, 'resume_worker_out_of_routing', switched)
        selected_bundle = decision.get('selected_bundle') or {}
        if not _bundle_matches_worker(selected_bundle, explicit_worker, same_model):
            routed_id = selected_bundle.get('bundle_id') or selected_bundle.get('id')
            worker_bid = explicit_worker.get('bundle_id')
            warn = (f'Resuming worker {explicit_id!r} on its existing bundle {worker_bid!r} as requested (--resume); '
                    f'the router would otherwise have chosen {routed_id!r}.')
            out = dict(out, warnings=[*out.get('warnings', ()), warn])
        resume_agent_id, resumed_worker = explicit_id, explicit_worker
        resume_bundle = _resolve_worker_bundle(explicit_worker, fleet)
    elif not getattr(args, 'new_worker', False) and (decision.get('decision') or {}).get('action') != 'rotate':
        selected_bundle = decision.get('selected_bundle') or {}
        policy = host_policy.load_policy()
        compatible = [w for w in all_reusable
                      if _bundle_matches_worker(selected_bundle, w, same_model)
                      and _auto_resumable(w, policy, usage_cache_path=usage_cache_path, accounts=fleet)]
        if is_ro_review:
            compatible = independent_reviewers(compatible)
        chain_worker_id = (((task.get('chain') or {}).get('worker') or {}).get('agent_id')
                           if isinstance(task.get('chain'), dict) else None)
        chained = next((w for w in compatible if chain_worker_id and w['agent_id'] == chain_worker_id), None)
        resumed_worker = chained or (compatible and match_reusable_worker(args, task, text, parent, workers=compatible)) or None
        resume_agent_id = resumed_worker['agent_id'] if resumed_worker else None
    if workspace and access == 'write':
        remaining_holders = [h for h in holders if not (resume_agent_id and h.get('agent_id') == resume_agent_id)]
        if remaining_holders:
            resumable_ids = {
                w['agent_id'] for w in all_reusable
                if not w.get('worn') and not _worker_gate_refusal(w, usage_cache_path=usage_cache_path, accounts=fleet)
            }
            return workspace_blocked(out, workspace, remaining_holders, dispatch_mode='paseo', resumable_ids=resumable_ids)
    # A resumed worker without --workspace stays where it lives, whatever the parent's directory (None: not read).
    default_cwd = host_placement.worker_directory(None, resumed_worker)
    placed = host_placement.place('paseo', workspace, default_cwd=default_cwd, paseo_probe=probe)
    if not placed['ok']:
        return placement_refused(out, 'paseo', placed)
    landing = placed['cwd']
    if not workspace and landing and access == 'write':
        out = same_cwd_warning(out, landing, parent)
    output_path = getattr(args, '_validated_output', None)
    ref_workspaces = getattr(args, '_validated_ref_workspaces', None) or ()
    prompt_for_launch = (prepare_resume_prompt(text, parent, out.get('parent_host') or 'paseo', out.get('parent_address'),
                                               output_path=output_path, ref_workspaces=ref_workspaces)
                         if resume_agent_id else text)
    launch = {'title': args.title or title_of(text), 'initialPrompt': prompt_for_launch, **placed['launch']}
    try:
        row = registry.prepare(decision['decision_id'], task, launch, usage,
                               resume_agent_id=resume_agent_id, fallback_prompt=text if resume_agent_id else None,
                               access=access,
                               new_worker=bool(getattr(args, 'new_worker', False)),
                               workspace=workspace, cwd=landing,
                               resume_bundle=resume_bundle,
                               explicit_resume=bool(explicit_id))
    except registry.WorkspaceBusy as busy:
        return workspace_blocked(out, busy.workspace, busy.holders, dispatch_mode='paseo')
    except registry.ResumedWorkerBusy as busy:
        return _resume_refusal(
            out, busy.agent_id, 'resume_worker_unavailable',
            f'Nothing was launched: worker {busy.agent_id!r} already has an active dispatch and is not idle. '
            'Wait for that dispatch to finish (its next_argv, or `agentcompass dispatch --dispatch-action reconcile`), '
            'then roll --resume again.',
        )
    except registry.RouteFactRefused as refused:
        # The route the user named is held by a fact at the re-check before launch: the refusal its record gives.
        return refused.answer(out, for_roll=True), 2
    except registry.CapacityChanged as refused:
        if explicit_id:
            return _resume_refusal(out, explicit_id, 'resume_worker_gated', gate_refusal_text(explicit_id, str(refused)))
        if not dispatch_fallback.enabled() or judge is None:
            raise
        # The routed bundle could no longer start (e.g. its live model list dropped it): the next candidate does.
        fresh = dict(launch, initialPrompt=text)
        outcome = dispatch_fallback.after_refusal(decision['decision_id'], fresh, refused, access=access,
                                                  workspace=workspace, cwd=landing, judge=judge)
        return fallback_result(out, outcome, decision, parent, args)
    except ValueError as refused:
        if not explicit_id:
            raise
        # A blocked result with the refusal's own text, never an uncaught exception. What refused is the request or the
        # local data (an expired decision, a configuration row that is gone, a missing profile), not a state of the worker.
        return _resume_refusal(
            out, explicit_id, 'resume_worker_unavailable',
            f'Nothing was launched: the turn for worker {explicit_id!r} could not be prepared: {refused}. That is a fault '
            'of the request or of the local data, not a state of the worker: fix it and roll --resume again.',
        )
    if row.get('warnings'):
        out = dict(out, warnings=[*out.get('warnings', []), *row['warnings']])
    receipt = dispatch_flow.launch(row['dispatch_id'], parent, watch_seconds=0)
    if explicit_id and receipt.get('state') in ('failed', 'create_failed'):
        # The named worker did not take the turn (the host refused the resume) or failed on it: nothing was started in
        # its place, and nothing will be (dispatch_flow, dispatch_fallback `worker_named`).
        cause = receipt.get('cause') or receipt.get('error') or receipt.get('state')
        detail = receipt.get('refusal_detail') or {}
        worker_out = dict(out, worker=dict(receipt, provider=decision['selected_bundle']['provider']))
        if receipt.get('error') == 'worker_workspace_mismatch':
            return _resume_refusal(worker_out, explicit_id, 'resume_workspace_mismatch', workspace_mismatch_text(
                explicit_id, detail.get('worker') or 'an unknown directory', detail.get('requested') or landing))
        differs = (f": the worker has {detail.get('worker')}, this turn asked for {detail.get('requested')}"
                   if detail else '')
        condition = receipt.get('refusal_condition')
        return _resume_refusal(
            worker_out, explicit_id, 'resume_worker_unavailable',
            f"Worker {explicit_id!r} did not take this turn ({cause}{' / ' + condition if condition else ''}{differs}); "
            'no other worker was started in its place. '
            + (receipt.get('next_action') or dispatch_flow.resume_refusal_next(cause, condition)))
    if (receipt.get('state') == 'create_failed' or (receipt.get('state') == 'failed' and receipt.get('agent_id'))) \
            and receipt.get('error') not in dispatch_flow.PARENT_SIDE_REFUSALS \
            and dispatch_fallback.enabled() and judge is not None:
        # Paseo confirms no worker runs this brief any more (none was created, or it ended in error while roll watched):
        # AgentCompass retries or relaunches it on the next candidate instead of asking the parent. The bridge's watcher
        # may see the same failure; whichever claims it first relaunches and the other reads that outcome.
        return fallback_result(out, dispatch_fallback.handle(row['dispatch_id'], judge=judge), decision, parent, args)
    if (
        receipt.get('state') == 'failed'
        and receipt.get('error') == 'parent_agent_not_found'
        and not os.environ.get('PASEO_AGENT_ID', '').strip()
        and judge is not None
    ):
        try:
            claim_row = registry.record_host_claim(
                'cli', decision, task, decision['selected_bundle'],
                label=args.title or title_of(text),
                usage=usage, access=access, workspace=workspace, cwd=landing,
            )
        except registry.WorkspaceBusy as busy:
            return workspace_blocked(out, busy.workspace, busy.holders, dispatch_mode='cli')
        # The Paseo parent was not on the host, so this launch has no completion watcher. Rebuild the unwatched contract.
        cli_text, cli_out = _prepare_cli_launch(
            text, parent, out, 'Paseo does not know the parent agent (parent_agent_not_found)',
            output_path=output_path, ref_workspaces=ref_workspaces,
        )
        res, code = cli(args, cli_out, decision['selected_bundle'], cli_text)
        settle_claim(claim_row, res, 'cli_not_launched', new_worker=bool(getattr(args, 'new_worker', False)))
        if res.get('launched') is not False:
            registry.supersede_preflight(
                row['dispatch_id'], 'fallback_to_cli:parent_agent_not_found', replaced_by=claim_row['dispatch_id'],
            )
        return res, code
    failed = receipt.get('state') in ('failed', 'create_failed')
    # launched_at records the single-use claim, before create is sent. Only a
    # validated host observation binds agent_id/observed_at to this dispatch.
    confirmed = bool(receipt.get('agent_id') and receipt.get('observed_at'))
    ended_before_send = (receipt.get('state') in ('canceled', 'expired') and not receipt.get('launched_at'))
    removed = receipt.get('state') == 'canceled' and bool(receipt.get('next_action'))
    uncertain = not failed and not confirmed and not ended_before_send and not removed
    if uncertain:
        receipt = dict(receipt)
        receipt.setdefault('continuation_argv', entry.argv(
            'launch', '--dispatch-id', row['dispatch_id'], '--parent-id', parent, '--watch-seconds', '120'))
        watched = bool(receipt.get('watcher_confirmed'))
        default_next = (
            'Paseo delivery is unconfirmed; AgentCompass watches this dispatch and settles it itself, notifying the '
            'parent of the outcome, so nothing is required. Do not roll again or issue another create request.'
            if watched else
            'Paseo delivery is unconfirmed and no background watcher is confirmed. Run next_argv to observe and settle '
            'this same dispatch in the foreground; do not roll again or issue another create request.'
        )
        return dict(out, launched=None, dispatch_mode='paseo',
                    caller_action='wait_for_notification' if watched else 'run_next_argv',
                    next=receipt.get('next_action') or default_next,
                    worker=dict(receipt, provider=decision['selected_bundle']['provider'])), 0
    if ended_before_send:
        return dict(out, launched=False, dispatch_mode='paseo', caller_action='check_error',
                    next=f"Dispatch {receipt['state']} before a launch was sent; inspect its receipt before scheduling new work.",
                    worker=dict(receipt, provider=decision['selected_bundle']['provider'])), 2
    if removed:
        return dict(out, launched=False, dispatch_mode='paseo', caller_action='check_error', next=receipt['next_action'],
                    worker=dict(receipt, provider=decision['selected_bundle']['provider'])), 2
    if receipt.get('state') == 'create_failed':
        action = 'roll_again_safe' if receipt.get('create_failure_attributed') else 'check_error'
        return dict(out, launched=False, dispatch_mode='paseo', caller_action=action, next=receipt['next_action'],
                    worker=dict(receipt, provider=decision['selected_bundle']['provider'])), 1
    notification = receipt.get('completion_notification') or {}
    notice = ('A completion notification will be sent to the parent on finish/error/permission, and that notice '
              'contains the worker\'s final reply. Finish any independent work and end your turn to wait for it; '
              'do not sleep or poll (paseo ls, get_agent_status, or result files) in a shell command. '
              'The bounded watcher PID, deadline and durable receipt are in worker.completion_notification. '
              'Use worker.continuation_argv to recover observation if that watcher stops.') \
        if dispatch_flow.notice_promised(notification) == 'watching' else \
        ('The completion notification has been delivered to the parent; read that notification instead of waiting or polling.'
         if notification.get('status') == 'delivered' else
         'No active completion notification is confirmed. The caller must collect the result using '
         'worker.continuation_argv or get_agent_activity; do not wait for an unsolicited callback.')
    return dict(out, launched=not failed, dispatch_mode='paseo',
                caller_action='already_launched_do_not_respawn' if not failed else 'check_error',
                next=('Worker is ALREADY launched in Paseo by roll. Do NOT call create_agent, Agent, '
                      'spawn_agent, or invoke_subagent again. ' + notice) if not failed else
                     ('Paseo launch failed: ' + (receipt.get('error') or 'worker failed') + '. ' +
                      ('Repair the local notifier dependencies/state directory, then roll the brief again.'
                       if receipt.get('error') == 'notification_start_failed' else receipt.get('next_action') or notice)),
                worker=dict(receipt, provider=decision['selected_bundle']['provider'])), \
        1 if failed else 0


# roll's `error` for a final relaunch outcome after which nothing runs the brief (dispatch_fallback.NOTHING_RUNS); a
# result not named here is its own code.
FINAL_ERRORS = {'blocked': 'no_candidate_left', 'owner_named': 'owner_named_model_failed',
                'not_relaunched': 'relaunch_not_started'}
# Every `error` roll answers for such an outcome, in NOTHING_RUNS order (roll-reference.md lists each; a test holds them equal).
FALLBACK_ERRORS = tuple(FINAL_ERRORS.get(ending, ending) for ending in dispatch_fallback.NOTHING_RUNS)


def fallback_result(out, outcome, decision, parent, args):
    """roll's answer once dispatch_fallback has relaunched the brief or found nothing left to start it on."""
    attempts = outcome.get('lines') or []
    if outcome.get('action') == 'relaunched':
        dispatch_id = outcome['dispatch_id']
        relaunch_row = registry.inspect(dispatch_id)
        receipt = dispatch_flow.public_chain(relaunch_row)
        receipt.update({k: v for k, v in (outcome.get('receipt') or {}).items()
                        if k in ('completion_notification', 'watcher_confirmed', 'error', 'cause', 'observe_error')})
        bundle = relaunch_row['bundle']
        route = dict(out.get('route') or {}, bundle={k: bundle[k] for k in (
            'provider', 'harness', 'account', 'model', 'effort', 'modeId', 'launch_model', 'fast') if bundle.get(k)})
        out = dict(out, route=route, attempts=attempts)
        worker = dict(receipt, provider=bundle['provider'], attempts=attempts)
        worker['continuation_argv'] = (outcome.get('receipt') or {}).get('continuation_argv') or entry.argv(
            'launch', '--dispatch-id', dispatch_id, '--parent-id', parent, '--watch-seconds', '120')
        if receipt.get('state') in ('launching', 'expired') and not receipt.get('agent_id'):
            ensured = worker.get('completion_notification')
            if not dispatch_flow.watcher_confirmed(ensured, dispatch_id):
                ensured = dispatch_flow.ensure_watcher(relaunch_row)
                if ensured:
                    worker['completion_notification'] = ensured
            watched = dispatch_flow.watcher_carries(ensured, dispatch_id)
            worker['watcher_confirmed'] = watched
            if not watched:
                worker['next_action'] = dispatch_flow.unwatched_pending_next(worker, row=relaunch_row) or (
                    'Paseo delivery of the relaunch is unconfirmed and no background watcher is confirmed. Run '
                    'next_argv to observe and settle it in the foreground; do not roll again.'
                )
            default_relaunch_next = (
                'Paseo delivery of the relaunch is unconfirmed; AgentCompass watches it and settles it itself, '
                'notifying the parent of the outcome, so nothing is required. Do not roll again.'
                if watched else
                'Paseo delivery of the relaunch is unconfirmed and no background watcher is confirmed. Run next_argv '
                'to observe and settle it in the foreground; do not roll again.'
            )
            return dict(out, launched=None, dispatch_mode='paseo',
                        caller_action='wait_for_notification' if watched else 'run_next_argv',
                        next=worker.get('next_action') or default_relaunch_next, worker=worker), 0
        notification = receipt.get('completion_notification') or {}
        notif_status = dispatch_flow.notice_promised(notification)
        if notif_status == 'watching':
            notif_text = ('A completion notification will be sent to the parent; finish any independent work and '
                          'end your turn to wait for it instead of sleeping or polling in a shell command.')
        elif notif_status == 'delivered':
            notif_text = ('The completion notification has been delivered to the parent; read that notification '
                          'instead of waiting or polling.')
        else:
            notif_text = 'No completion notification is confirmed: run worker.continuation_argv to collect the result.'
        return dict(out, launched=True, dispatch_mode='paseo', caller_action='already_launched_do_not_respawn',
                    next=('The routed model failed to start, so AgentCompass relaunched the brief on the next candidate '
                          f'({bundle.get("model")} on {bundle.get("account")}). Do NOT call create_agent, Agent, '
                          'spawn_agent, or invoke_subagent again. ' + notif_text),
                    worker=worker), 0
    if outcome.get('action') == 'final' and outcome.get('result') in dispatch_fallback.NOTHING_RUNS:
        # Nothing runs the brief: the outcome's own text, never the failed row's promise to relaunch it.
        return dict(out, launched=False, dispatch_mode='paseo', caller_action='tell_user',
                    error=FINAL_ERRORS.get(outcome['result'], outcome['result']), attempts=attempts,
                    next=outcome.get('text'),
                    worker={'provider': (decision.get('selected_bundle') or {}).get('provider'),
                            'dispatch_id': outcome.get('root_dispatch_id'), 'attempts': attempts,
                            'next_action': outcome.get('text')}), 2
    if outcome.get('action') in ('pending', 'scheduled'):
        # pending: the bridge's watcher claimed this failure first and is relaunching the brief. scheduled: a transient
        # failure whose same-model retry starts at retry_at, from the watcher or foreground next_argv.
        root = outcome.get('root_dispatch_id')
        scheduled = outcome['action'] == 'scheduled'
        retry_at = outcome.get('retry_at')
        try:
            root_row = registry.inspect(root) if root else {}
        except (KeyError, ValueError, registry.Refused):
            root_row = {}
        fb = root_row.get('fallback') or {}
        watch_id = (fb.get('retry_of') or root) if scheduled else (
            next((fid for fid, item in (fb.get('handled') or {}).items()
                  if isinstance(item, dict) and item.get('action') == 'pending'), None)
            or (registry.current_attempt(root) if root_row else root)
        )
        ensured = outcome.get('completion_notification')
        if not dispatch_flow.watcher_confirmed(ensured, watch_id) and watch_id:
            try:
                watch_row = registry.inspect(watch_id)
            except (KeyError, ValueError, registry.Refused):
                watch_row = None
            if watch_row is not None:
                ensured = dispatch_flow.ensure_watcher(watch_row, retry_at=retry_at if scheduled else None)
        watched = dispatch_flow.watcher_carries(ensured, watch_id)
        watch_sec = dispatch_flow.continuation_watch_seconds(retry_at if scheduled else None)
        text = ((dispatch_flow.FALLBACK_SCHEDULED_NEXT.format(retry_at=retry_at) if scheduled
                 else dispatch_flow.FALLBACK_RUNNING_NEXT.format(where='its watcher is starting the next attempt'))
                if watched else
                (dispatch_flow.UNWATCHED_FALLBACK_SCHEDULED_NEXT.format(retry_at=retry_at) if scheduled
                 else dispatch_flow.UNWATCHED_FALLBACK_RUNNING_NEXT.format(where='another step claimed this attempt')))
        return dict(out, launched=None, dispatch_mode='paseo',
                    caller_action='wait_for_notification' if watched else 'run_next_argv',
                    attempts=attempts, **({'retry_at': retry_at} if scheduled else {}), next=text,
                    worker={'dispatch_id': root, 'attempts': attempts, 'next_action': text,
                            'watcher_confirmed': watched,
                            **({'completion_notification': ensured} if ensured else {}),
                            **({'retry_at': retry_at} if scheduled else {}),
                            'continuation_argv': entry.argv(
                                'launch', '--dispatch-id', root, '--parent-id', parent, '--watch-seconds', str(watch_sec))}), 0
    # Declined (not a failure AgentCompass relaunches) or unsettled: the last attempt's own receipt says what to do.
    last = next((a.get('dispatch_id') for a in reversed(outcome.get('attempts') or []) if a.get('dispatch_id')), None)
    last_row = registry.inspect(last) if last else None
    receipt = dispatch_flow.public_chain(last_row) if last_row else {}
    cause = dispatch_flow.failure_cause(last_row) if last_row else None
    return dict(out, launched=False, dispatch_mode='paseo', caller_action='check_error', attempts=attempts,
                error=cause or receipt.get('state') or outcome.get('action'),
                next=receipt.get('next_action') or outcome.get('text') or 'The relaunch could not be prepared; tell the user.',
                worker=dict(receipt, provider=(decision.get('selected_bundle') or {}).get('provider'),
                            attempts=attempts)), 1


def _router_override_proxy_spec(provider):
    state_dir = Path(os.environ.get('ROUTER_STATE_DIR') or Path.home() / '.agent-compass')
    override_env = os.environ.get('AGENTCOMPASS_ACCOUNTS_OVERRIDE')
    override_path = Path(override_env).expanduser() if override_env else state_dir / 'accounts-override.json'
    import accounts_override
    doc = accounts_override.load_override(override_path) or {}
    accounts = doc.get('accounts') if isinstance(doc, dict) else None
    spec = accounts.get(provider) if isinstance(accounts, dict) else None
    if not isinstance(spec, dict):
        return None
    if str(spec.get('billing') or '').strip().lower() != 'metered':
        return None
    endpoint = str(spec.get('endpoint') or '').strip()
    key = str(spec.get('api_key') or '').strip()
    if endpoint and key:
        return spec
    return None


native_next = host_placement.native_next


def can_launch_via_paseo(provider):
    family = provider_inventory.launcher_family(provider)
    providers = (dispatch_flow.paseo_config().get('agents') or {}).get('providers')
    if provider == family or (isinstance(providers, dict) and provider in providers):
        return family in PASEO_LAUNCHER_FAMILIES
    if _router_override_proxy_spec(provider) is not None:
        return False
    return family in ('claude', 'codex')


def account_home(provider):
    """The home discovery resolved for an extra Claude/Codex account, else the conventional ~/.<provider>."""
    row = (provider_inventory.current().get('accounts') or {}).get(provider) or {}
    return str(row.get('home') or Path.home() / f'.{provider}')


def provider_definition(provider, bundle=None):
    """Paseo's definition of a provider: the CLI family it extends and the env it sets, e.g. a second Claude account
    -> claude with CLAUDE_CONFIG_DIR. An account without a Paseo entry uses its discovered family/home."""
    orig_provider = str(provider or '')
    providers = (dispatch_flow.paseo_config().get('agents') or {}).get('providers')
    providers = providers if isinstance(providers, dict) else {}
    env = {}
    for _ in range(len(providers) + 1):
        spec = providers.get(provider) if isinstance(providers.get(provider), dict) else {}
        env = {**(spec.get('env') or {}), **env}
        if not spec.get('extends'):
            break
        provider = spec['extends']
    if provider not in CLI_RUNS:
        proxy_spec = _router_override_proxy_spec(orig_provider)
        if isinstance(proxy_spec, dict):
            harness = str((bundle or {}).get('harness') or '').strip().lower()
            family = harness if harness in CLI_RUNS else ''
            if not family and (bundle or {}).get('model'):
                import account_fleet
                accounts_doc = account_fleet.load_accounts()
                canon = account_fleet.canonical((bundle or {}).get('model'), accounts_doc)
                api_family = str(account_fleet.row_spec(accounts_doc, canon).get('api_family') or '').strip().lower()
                if api_family in CLI_RUNS:
                    family = api_family
            if not family:
                family = str(proxy_spec.get('family') or proxy_spec.get('extends') or 'codex').strip().lower()
            ep = str(proxy_spec.get('endpoint') or '').strip().rstrip('/')
            key = str(proxy_spec.get('api_key') or '').strip()
            if ep and key:
                if family == 'claude':
                    provider = 'claude'
                    env.setdefault('ANTHROPIC_BASE_URL', ep)
                    env.setdefault('ANTHROPIC_API_KEY', key)
                else:
                    provider = family if family in CLI_RUNS else 'codex'
                    base = ep if ep.endswith('/v1') else f'{ep}/v1'
                    env.setdefault('OPENAI_BASE_URL', base)
                    env.setdefault('OPENAI_API_KEY', key)
        if provider not in CLI_RUNS:
            family = provider_inventory.account_family(orig_provider)
            if family in CLI_RUNS:
                provider = family
        if provider not in CLI_RUNS and provider_inventory.launcher_family(orig_provider) == 'grok':
            provider = 'grok'  # a ready Grok ACP definition extends acp, but its CLI is Grok Build
    if provider == 'claude' and orig_provider != 'claude' and 'CLAUDE_CONFIG_DIR' not in env and 'ANTHROPIC_BASE_URL' not in env:
        env['CLAUDE_CONFIG_DIR'] = account_home(orig_provider)
    elif provider == 'codex' and orig_provider != 'codex' and 'CODEX_HOME' not in env and 'OPENAI_BASE_URL' not in env:
        env['CODEX_HOME'] = account_home(orig_provider)
    return provider, env


def cli_command(family, provider):
    if family == 'grok':
        # The executable the provider's Paseo definition names (its sibling grok when it names agent) is the one to run;
        # a configured command is never swapped for another install. Discovery applies only when none is configured.
        providers = (dispatch_flow.paseo_config().get('agents') or {}).get('providers')
        providers = providers if isinstance(providers, dict) else {}
        for _ in range(len(providers) + 1):
            spec = providers.get(provider) if isinstance(providers.get(provider), dict) else {}
            command = spec.get('command')
            if isinstance(command, list) and command and isinstance(command[0], str):
                name = command[0]
                configured = Path(name)
                if configured.stem.lower() not in ('grok', 'agent'):
                    raise RuntimeError(f'The command configured for {provider!r} is not a Grok executable: {name}')
                if configured.name == name:  # bare name: Paseo resolves it through PATH, never the worker's cwd
                    resolved = shutil.which(name)
                    configured = Path(resolved) if resolved else None
                found = configured and next((c for c in (configured.with_name('grok' + configured.suffix), configured)
                                             if c.is_file()), None)
                if found is None:
                    raise RuntimeError(f'The Grok executable configured for {provider!r} is missing: {name}')
                return subscription_cli.direct_prefix(found)
            if not spec.get('extends'):
                break
            provider = spec['extends']
    return subscription_cli.cli_prefix(CLI_RUNS[family][0])


def _cli_native_or_blocked(out, bundle, workspace, cause_code, failure_prefix, *, native_spec=None, why_not_native=''):
    """When `cli()` cannot start a process: hand over as `native` ONLY when the caller's declared host tool can express
    `bundle` (and the caller (`_run`) will record the hand-over); otherwise return `blocked` (exit 2), never `native`."""
    if native_spec is not None:
        nxt = host_placement.native_next(
            native_spec['host'], bundle, out.get('parent_address'), workspace=workspace, native_spec=native_spec,
        )
        return dict(
            out,
            launched=False,
            dispatch_mode='native',
            caller_action='launch_with_native_host_tool',
            native_tool=native_spec['tool'],
            launch_fields=native_spec['launch_fields'],
            **({'hook_model': native_spec['hook_model']} if native_spec.get('hook_model') else {}),
            warnings=[*out.get('warnings', []), f'{failure_prefix}; handed over to {native_spec["tool"]}.'],
            next=nxt,
        ), 0
    detail = f' ({why_not_native})' if why_not_native else ''
    return dict(
        out,
        launched=False,
        dispatch_mode='none',
        caller_action='start_daemon_or_install_cli',
        error=cause_code,
        next=(f'Nothing was launched: {failure_prefix}, and this session cannot launch the route natively{detail}. '
              'Start the Paseo daemon (`paseo ls`) or install the provider CLI on PATH and roll again, '
              'or do the task yourself or ask the user.'),
    ), 2


def cli(args, out, bundle, text, *, native_spec=None, why_not_native=''):
    """No Paseo here: run the routed bundle through its own CLI, on the account its provider definition selects."""
    workspace = host_placement.canonical_dir(getattr(args, 'workspace', None))
    placed = host_placement.place('cli', workspace, default_cwd=host_placement.parent_cwd())
    cwd = placed['cwd']
    family, provider_env = provider_definition(bundle['provider'], bundle=bundle)
    if family not in CLI_RUNS:
        return _cli_native_or_blocked(
            out, bundle, workspace, 'no_launcher_available',
            f'no Paseo daemon and no CLI runner here for {bundle["provider"]!r}',
            native_spec=native_spec, why_not_native=why_not_native,
        )
    # A value that cannot be one argument refuses this launch here, before anything is written for it.
    model = launch_values.argument('model', bundle.get('launch_model') or bundle['model'])
    effort = bundle.get('effort') and launch_values.argument('effort', bundle['effort'])
    if bundle.get('fast'):
        from fast_modes import validate
        import account_fleet
        accounts = account_fleet.load_accounts()
        c_model = account_fleet.canonical(bundle['model'], accounts)
        validate(family, c_model, account_fleet.row_spec(accounts, c_model))
    executable, flags = CLI_RUNS[family]
    env = {k: v for k, v in subscription_cli.subscription_env().items() if not k.startswith(HOST_SESSION_ENV)}
    env.update(provider_env)
    env.update(AGENTCOMPASS_WORKER='1', ROUTER_PARENT_AGENT_ID=out['parent_id'],
               ROUTER_PARENT_HOST='cli', ROUTER_PARENT_ADDRESS='')
    run = CLI_RUNS_DIR / f'{time.strftime("%Y%m%d-%H%M%S")}-{launch_values.path_part(bundle["provider"])}-{os.getpid()}'
    run.mkdir(parents=True, exist_ok=True)
    (run / 'brief.md').write_bytes(text.encode('utf-8'))
    options = {'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} \
        if os.name == 'nt' else {'start_new_session': True}
    prompt_argument = family in PROMPT_ARGUMENT
    try:
        argv = [*cli_command(family, bundle['provider']),
                *flags(model, effort, cwd, bool(bundle.get('fast')))]
        if family in PROMPT_FILE:
            argv += ['--prompt-file', str(run / 'brief.md')]
        if shutil.which(argv[0]) is None:   # the wrapper would start and its worker not: refused here, as Popen would
            raise FileNotFoundError(argv[0])
        with open(run / 'brief.md', 'rb') as brief, open(run / 'output.txt', 'wb') as stdout, \
                open(run / 'stderr.txt', 'wb') as stderr:
            public_data.effect('cli worker launch')
            # Through cli_worker_exit, so the worker's exit code outlives this process and the registry reads it back.
            # The returned PID must be the process that owns the job, not a venv redirector above it.
            wrapper = python(Path(__file__).with_name('cli_worker_exit.py'), run / 'exit.json',
                             *(argv + [text] if prompt_argument else argv))
            wrapper[0] = host_job.direct_interpreter()
            process = host_job.popen_breakaway(
                wrapper,
                cwd=cwd, env=env,
                stdin=subprocess.DEVNULL if prompt_argument or family in PROMPT_FILE else brief,
                stdout=stdout, stderr=stderr, **options)
    except (RuntimeError, OSError, launch_values.UnreadableLauncher) as exc:
        return _cli_native_or_blocked(
            out, bundle, workspace, 'cli_launch_failed',
            f'the {executable} CLI could not start ({exc})',
            native_spec=native_spec, why_not_native=why_not_native,
        )
    # The process as the registry reads it back (pid and start time): its claim ends when this process does (settle_claim).
    # One that has already ended has no start time to read back: its exit code, which this process alone holds, says so.
    started = registry.process_started(process.pid)
    worker = {'provider': bundle['provider'], 'cli': executable, 'pid': process.pid, 'started': started,
              'output': str(run / 'output.txt'), 'stderr': str(run / 'stderr.txt'), 'run': str(run),
              'exit': process.poll() if started is None else None}
    return dict(out, launched=True, dispatch_mode='cli', caller_action='already_launched_do_not_respawn',
                worker=worker,
                next='No automatic completion notification is installed for this CLI worker. '
                     f'The worker runs as PID {process.pid}; the caller must watch worker.output and worker.stderr. You own this process: '
                     'wait for it, or stop it with its child processes before you finish '
                     f'({stop_tree_text(process.pid)}).'), 0


def stop_tree_text(pid):
    """How a caller stops a CLI worker: the process roll names is cli_worker_exit, which runs the CLI as its child."""
    return f'taskkill /PID {pid} /T /F' if os.name == 'nt' else f'kill -- -{pid}'


def status_of(result, code):
    """One plain state from the existing launch fields. Uncertain delivery is pending, never not_launched."""
    mode, action = result.get('dispatch_mode'), result.get('caller_action')
    if mode == 'dot' and code == 1 and result.get('error'):
        return 'error'  # A successful submission can still fail synchronous delivery.
    if result.get('launched') is True:
        return 'launched'
    if result.get('launched') is None or action in ('check_delivery_do_not_resend', 'run_next_argv', 'wait_for_notification'):
        return 'pending'
    if mode == 'scorer_unavailable' or result.get('error') == 'scorer_unavailable':
        return 'blocked'
    if mode == 'split':
        return 'split'
    if mode == 'native' and code == 0:
        return 'native'
    if mode == 'dry_run':
        return 'dry_run'
    return 'error' if code == 1 else 'blocked'


def launched_next(result, worker, argv):
    """The one accurate sentence for a started worker: who tells the caller it finished depends on the launch surface."""
    mode, exit_code = result.get('dispatch_mode'), worker.get('exit')
    if mode == 'herdr' and worker.get('state') in ('completed', 'failed', 'needs_input', 'cleaned'):
        return f"Herdr operation is {worker['state']}; run next_argv to inspect the existing receipt. Nothing new was launched."
    if mode == 'cli':
        if exit_code is None:
            return (f"Worker is running as PID {worker.get('pid')} and nothing calls back: watch worker_output until it exits, "
                    f"or stop it with its child processes before you finish ({stop_tree_text(worker.get('pid'))}).")
        return 'Worker finished; read worker_output.' if exit_code == 0 else f'Worker exited with code {exit_code}; read worker_output and worker_stderr.'
    notif_status = dispatch_flow.notice_promised(worker.get('completion_notification'))
    if notif_status == 'watching':
        return ('Worker launched; do not launch another. Its completion arrives as a notification: '
                'finish any independent work and end your turn to wait for it; do not sleep or poll '
                '(paseo ls, get_agent_status, or result files) in a shell command.')
    if notif_status == 'delivered':
        return ('Worker launched; do not launch another. Its completion notification has been delivered; '
                'read that notification instead of waiting or polling.')
    if argv:
        return 'Worker launched; do not launch another. No completion notification is confirmed: run next_argv to collect the result.'
    return result.get('next') or 'Worker launched; do not launch another.'


CAUSE_LIMIT = 300


def _raw_cause(result):
    worker = result.get('worker') or {}
    if result.get('error') == 'scorer_unavailable' or result.get('dispatch_mode') == 'scorer_unavailable':
        return result.get('cause') or result.get('reason') or 'scorer_unavailable'
    return result.get('error') or result.get('cause') or worker.get('cause') or worker.get('error') or worker.get('read_error')


def _cause_sentence_ends(raw):
    """End offsets of whole sentences/clauses in `raw` (`; ` or `. ` / `! ` / `? ` outside parentheses/brackets)."""
    ends = []
    depth = 0
    start = 0
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch in '([':
            depth += 1
        elif ch in ')]' and depth > 0:
            depth -= 1
        elif depth == 0 and i + 1 < n and raw[i + 1] == ' ':
            if ch == ';' and raw[start:i].strip():
                ends.append(i)
                i += 2
                while i < n and raw[i] == ' ':
                    i += 1
                start = i
                continue
            if (ch in '.!?'
                    and raw[start:i + 1].strip()
                    and not raw[:i + 1].lower().endswith(('e.g.', 'i.e.', 'vs.', 'etc.'))):
                ends.append(i + 1)
                i += 2
                while i < n and raw[i] == ' ':
                    i += 1
                start = i
                continue
        i += 1
    if raw[start:].strip():
        ends.append(n)
    return ends


def _compact_cause(cause, next_action, detail_path):
    """Short `cause` for `compact`: at most `CAUSE_LIMIT` including its note, never cut mid-word or mid-sentence when
    a boundary exists, and naming where the rest is (`next_action` and/or `the details file`, without repeating `details`)."""
    raw = str(cause)
    if len(raw) <= CAUSE_LIMIT:
        return raw
    in_next = bool(next_action and raw in next_action)
    if not in_next and detail_path is None:
        return raw      # nothing else holds the rest, so nothing is cut (as for route.warnings)
    where = ('next_action and the details file' if in_next and detail_path
             else 'the details file' if detail_path else 'next_action')
    ends = _cause_sentence_ends(raw)
    for idx in range(len(ends) - 2, -1, -1):
        kept = raw[:ends[idx]]
        more = len(ends) - 1 - idx
        note = (f'{kept} The rest ({more} more) is in {where}.'
                if kept.endswith(('.', '!', '?'))
                else f'{kept}; the rest ({more} more) is in {where}')
        if len(note) <= CAUSE_LIMIT:
            return note
    tail = f'... (the rest is in {where})'
    budget = CAUSE_LIMIT - len(tail)
    cut = raw.rfind(' ', 0, budget + 1)
    prefix = raw[:cut].rstrip(' ,;:') if cut > 0 else ''
    if not prefix:
        prefix = raw[:budget]
    return f'{prefix}{tail}'


def compact(result, status, detail_path):
    """The default --task answer: state, worker, reason and the single next action; everything else is on disk."""
    worker = result.get('worker') or {}
    bundle = (result.get('route') or {}).get('bundle') or {}
    argv = worker.get('continuation_argv') or result.get('continuation_argv') or result.get('next_argv')
    nxt = 'Nothing was recorded or launched.' if status == 'dry_run' else result.get('next')
    if status == 'launched':
        nxt = launched_next(result, worker, argv)
    elif status == 'pending' and argv:
        if result.get('dispatch_mode') == 'paseo' and result.get('caller_action') == 'wait_for_notification':
            nxt = worker.get('next_action') or result.get('next') or (
                'AgentCompass watches this dispatch and settles it itself, notifying the parent of the outcome, so '
                'nothing is required. Do not roll again.')
        else:
            nxt = worker.get('next_action') or result.get('next') or 'Run next_argv to observe the same operation; do not roll again.'
    elif status == 'native':
        nxt = (result.get('next')
               if (result.get('native_tool') or 'worker-start' in (result.get('next') or '')
                   or 'delegate_task' in (result.get('next') or ''))
               else ('Launch one native sub-agent with route_bundle (including modeId) and the full contents of '
                     'worker_prompt_file as its prompt (not the filename); keep the parent address and preamble.'))
    worker_summary = {k: bundle.get(k) for k in ('provider', 'account', 'model', 'effort') if bundle.get(k)}
    if worker.get('agent_id'):
        worker_summary['agent_id'] = worker['agent_id']
    if worker_summary and worker.get('resumed'):
        worker_summary['resumed'] = True
    is_scorer_unavail = result.get('error') == 'scorer_unavailable' or result.get('dispatch_mode') == 'scorer_unavailable'
    reason_val = 'scorer_unavailable' if is_scorer_unavail else (((result.get('route') or {}).get('reason') or '')[:160] or None)
    out = {'status': status, 'worker': worker_summary or None,
           'reason': reason_val, 'next_action': nxt}
    if is_scorer_unavail:
        out['error'] = 'scorer_unavailable'
    cause = _raw_cause(result)
    if cause and status in ('error', 'blocked', 'pending'):
        out['cause'] = _compact_cause(cause, nxt, detail_path)
    route_warnings = (result.get('route') or {}).get('warnings') or []
    if route_warnings:
        # The first four, and how many more the details file holds: none is dropped without a word.
        more = len(route_warnings) - 4
        if detail_path is None:     # a dry run writes no details file: nothing holds the rest, so nothing is cut
            out['warnings'] = list(route_warnings)
        else:
            out['warnings'] = route_warnings[:4] + ([f"{more} more {'warning is' if more == 1 else 'warnings are'} in "
                                                     f'route.warnings of the details file ({detail_path}).'] if more > 0 else [])
    if argv and (status == 'pending' or (status == 'launched' and 'next_argv' in (nxt or ''))):
        out['next_argv'] = argv
    if status == 'launched' and result.get('dispatch_mode') == 'cli':
        out['worker_output'], out['worker_stderr'] = worker.get('output'), worker.get('stderr')
    if status == 'native':
        out['route_bundle'], out['worker_prompt_file'] = bundle, result.get('worker_prompt_file')
        out['native_tool'], out['launch_fields'] = result.get('native_tool'), result.get('launch_fields')
    if status == 'split':
        out['task_count'] = result.get('task_count')
    if (status == 'blocked' and result.get('caller_action') in ('wait_for_reset', 'tell_user')) or (
            status == 'pending' and result.get('caller_action') in ('wait_for_notification', 'run_next_argv', 'check_delivery_do_not_resend')):
        out['caller_action'] = result['caller_action']
    if result.get('start_after_hours') is not None:
        out['start_after_hours'] = result['start_after_hours']
    if result.get('retry_at'):
        out['retry_at'] = result['retry_at']
    if result.get('workspace'):
        out['workspace'] = result['workspace']
    if result.get('output_path'):
        out['output_path'] = result['output_path']
    if status == 'dry_run' and result.get('remote_workspace'):
        out['remote_workspace'] = result['remote_workspace']     # what the launch would carry (dry_run_answer)
    if result.get('blocked_by'):
        out['blocked_by'] = result['blocked_by']
    if result.get('attempts'):
        out['attempts'] = result['attempts']
    if result.get('assumptions'):
        out['assumptions'] = result['assumptions']
    if result.get('warnings'):
        out['warnings'] = [*out.get('warnings', []), *result['warnings']]
    if result.get('decision_readings'):
        out['readings'] = result['decision_readings']     # what the route was decided on, and the route a reading passed over
    if result.get('continuation'):
        out['continuation'] = result['continuation']
    if (opinion := result.get('second_opinion')):
        out['second_opinion'] = opinion.get('said')
        if opinion.get('next_argv'):
            out['second_opinion_argv'] = opinion['next_argv']
    out['details'] = detail_path
    return {k: v for k, v in out.items() if v is not None}


# Flags that describe one brief; a batch takes only the shared ones and each brief is rolled as written.
BATCH_ONLY_ALONE = ('task_id', 'title', 'hours', 'can_wait_hours', 'local_only', 'keep_whole', 'output', 'file', 'apply_to', 'ref_workspace', 'provider', 'account',
                    'model', 'effort', 'basis', 'resume')


def run_batch(args, judge):
    """Several one-line briefs: classified at the same time, then routed and launched one after another so each
    allocation sees the reservations of the ones before it."""
    briefs = list(args.brief)
    if len({str(Path(b).resolve()) for b in briefs}) != len(briefs):
        raise ValueError('The same --brief was given twice.')
    alone = [f"--{name.replace('_', '-')}" for name in BATCH_ONLY_ALONE if getattr(args, name, None) not in (None, False, [], 0)]
    if alone:
        raise ValueError('Several --brief files take only shared flags; roll a brief on its own for ' + ', '.join(alone) + '.')
    try:
        host_placement.validate_workspace(getattr(args, 'workspace', None))
    except host_placement.InvalidWorkspace as exc:
        return ({'status': 'error', 'error': 'invalid_workspace_directory', 'cause': 'invalid_workspace_directory',
                 'workspace': getattr(args, 'workspace', None),
                 'next_action': f'Nothing was launched: {exc}'}, 1)
    each = [argparse.Namespace(**{**vars(args), 'brief': Path(b)}) for b in briefs]
    if not args.dry_run:
        scorer_client.prefetch_scores([build_task(one, read_task_text(one), None) for one in each], args.score_timeout)
    results, codes = [], []
    batch_used_agents = set()
    for index, one in enumerate(each):
        one._exclude_agents = set(batch_used_agents)
        try:
            result, code = run(one, judge)
        except KeyboardInterrupt:
            # What the batch has goes out before the interrupt does: a worker launched before it is in this answer.
            print(json.dumps({'status': 'batch', 'results': results, 'interrupted': str(one.brief),
                              'not_started': [str(rest.brief) for rest in each[index + 1:]],
                              'next_action': (f'Interrupted during brief {one.brief}: whether it launched is not known; '
                                              'roll it again (a task that already has a dispatch comes back as that worker, '
                                              'pending), and roll the briefs in not_started.')},
                             ensure_ascii=False, default=str), flush=True)
            raise
        except Exception as exc:
            # OSError, ValueError, RuntimeError: a refusal or a failure of this brief alone, and the batch goes on.
            unexpected = not isinstance(exc, (OSError, ValueError, RuntimeError))
            if unexpected and not results and public_data.is_data_error(exc):
                raise   # nothing done yet: the run falls back to the shipped reference set as a whole (with_fallback)
            failed = judge.failure_answer(exc, 'roll')     # its error class and text, nothing of a host's free text
            result, code = {'status': 'error', 'error_type': failed['error_type'], 'cause': failed['cause'],
                            'next_action': 'Fix the cause, then roll this brief again on its own.'}, 1
            if unexpected:
                # The briefs after it are not started, and the ones before keep their results.
                not_started = [str(rest.brief) for rest in each[index + 1:]]
                results.append({'brief': str(one.brief), **result})
                return {'status': 'batch', 'results': results, 'not_started': not_started,
                        'next_action': (f'Brief {one.brief} failed with an unexpected error (its result says which), and '
                                        f'{len(not_started)} brief(s) after it were not started (not_started). Handle each '
                                        'result on its own; fix the cause, then roll the failed brief and the ones not '
                                        'started again.')}, 1
        used_id = (result.get('worker') or {}).get('agent_id') if isinstance(result, dict) else None
        if isinstance(used_id, str) and used_id:
            batch_used_agents.add(used_id)
        results.append({'brief': str(one.brief), **result})
        codes.append(code)
    code = 0 if not any(codes) else (1 if 1 in codes else 2)
    return {'status': 'batch', 'results': results,
            'next_action': 'Handle each result on its own: its status and next_action say what to do for that brief.'}, code


def run(args, judge):
    """Compact result (status, next action, pointers) for `--task` and `--brief` alike; `--verbose` prints the full result, which is on disk either way."""
    result, code = _run(args, judge)
    status = status_of(result, code)
    result = dict(result, status=status)
    agent_id = (result.get('worker') or {}).get('agent_id')
    if agent_id:
        result['continuation'] = worker_sessions.continuation_verdict(agent_id)
    # The file on disk and --verbose carry the full cause and the same next action as the compact answer.
    if status in ('error', 'blocked', 'pending') and 'cause' not in result and (raw := _raw_cause(result)):
        result['cause'] = str(raw)
    summary = compact(result, status, None)
    result.update({k: summary[k] for k in ('cause', 'next_action') if summary.get(k) and k not in result})
    if getattr(args, 'verbose', False):
        return result, code
    if status == 'dry_run' or getattr(args, 'dry_run', False):
        return compact(result, status, None), code      # a dry run writes nothing, whatever its answer
    path = None
    try:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        path = RESULTS_DIR / f'{int(time.time())}-{uuid.uuid4().hex[:8]}.json'
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    except OSError:
        return result, code  # nowhere durable to put the detail: give the caller all of it
    return compact(result, status, str(path)), code


class DecisionReads:
    """The quota readings one roll takes to decide its route (decision_reading), the warnings a failed one leaves, and the
    first route a fresh reading passed over. One per roll: the decision and its reread share it."""

    def __init__(self, explicit=None):
        # `explicit`: the --usage-cache file the decision reads (None: the collector's own), the one file every
        # freshness check and every plan of this roll reads.
        self.explicit = explicit
        self.readings, self.warnings, self.attempted, self.first_route = [], [], set(), None
        self.waited = 0.0          # seconds this roll has waited for readings; the whole roll is bounded by ROLL_READ_SECONDS
        self.budget_warned = False

    def due(self, account, args):
        """The quota source to read for `account` now, or None: no dry run, no account, an unmetered account, a named
        cache file (not the collector's: nothing can refresh it), a source already read in this roll, or a row held
        that is recent enough to decide on. A source that is due when the roll's reading time is spent is not read, with
        one warning."""
        if getattr(args, 'dry_run', False) or not account:
            return None
        accounts = account_fleet.load_accounts(read_only=True)
        if not decision_reading.reads_quota(account, accounts):
            return None
        if not decision_reading.refreshable(self.explicit):
            return None
        source = provider_inventory.quota_source(account, accounts)
        if source in self.attempted or decision_reading.held_is_recent(source, self.explicit):
            return None
        if self.waited >= decision_reading.ROLL_READ_SECONDS:
            if not self.budget_warned:
                self.budget_warned = True
                self.warnings.append(
                    f'This roll has waited {decision_reading.ROLL_READ_SECONDS} s for quota readings, so the reading of '
                    f'{source} was not taken; the decision stands on the usage snapshot it was made on, which the launch uses too.')
            return None
        return source

    def read(self, source):
        """One forced reading of `source`, waited for within what is left of the roll's reading time; True when it was
        taken. A failed one leaves its warning and nothing else."""
        self.attempted.add(source)
        left = decision_reading.ROLL_READ_SECONDS - self.waited
        record = decision_reading.read(source, timeout=min(decision_reading.READ_TIMEOUT_SECONDS, left))
        self.waited += record['seconds']
        self.readings.append(record)
        if not record['ok']:
            self.warnings.append(decision_reading.warning(record))
        return record['ok']

    def public(self, bundle_id):
        passed = self.first_route if self.first_route not in (None, bundle_id) else None
        return {'readings': [{k: r[k] for k in ('source', 'read_at', 'seconds', 'ok', 'reason')} for r in self.readings],
                **({'passed_over': passed} if passed else {})}


def decision_usage(decision, args):
    """The usage snapshot the launch checks: the one the decision was made on (its plan's `usage`), so the launch and
    the decision see the same rows, and a collection that finishes later cannot change this launch's answer. A decision
    without one (a record of an earlier shape) reads the cache as it stands."""
    return decision.get('usage') or usage_reading.usage_snapshot(getattr(args, 'usage_cache', None))


def _launchable(decision):
    """A decision that would launch a recorded route: a route is chosen, it is not deferred, and it has an id."""
    return (bool(decision.get('selected_bundle')) and decision.get('choice') not in (None, 'none', 'split')
            and (decision.get('decision') or {}).get('action') != 'defer' and bool(decision.get('decision_id'))
            and not decision.get('error'))


def _replan_args(args):
    """The arguments of a re-plan of a stored task: nothing is classified again (no_score), the rest is as the roll gave."""
    return argparse.Namespace(stage='roll', _from_roll=True, dry_run=False, no_score=True, score=False, demo=False, fast=False,
                              access=getattr(args, 'access', None),
                              score_timeout=getattr(args, 'score_timeout', None),
                              usage_cache=getattr(args, 'usage_cache', None), hours=None,
                              keep_whole=getattr(args, 'keep_whole', None))


def reread(decision, args, judge, reads, bound_task, excluded=()):
    """The automatic route, read where the plan chose it. A reading taken now is decided on by the same plan, run again
    over the allocation task the decision stored (never a new classification), bound to `bound_task`: the task the
    caller will prepare (dispatch_registry.prepare checks its digest), and keeping the routes the caller excluded
    (`excluded`: a relaunch's chain). This repeats for each source the new route reaches
    that this roll has not read. A failed reading keeps the decision it was made on."""
    while _launchable(decision):
        bundle = decision['selected_bundle']
        source = reads.due(bundle.get('account'), args)
        if source is None or not reads.read(source):
            return decision
        if reads.first_route is None:
            reads.first_route = bundle.get('bundle_id') or bundle.get('id')
        stored = registry.decision_record(decision['decision_id'])['allocation_task']
        decision, _ = judge.plan_task(stored, _replan_args(args), sorted(excluded), bound_task=bound_task)
    return decision


def _decide(args, judge, task, explicit_id, matched_worker, reads):
    """This roll's route decision. A route the caller names, or a worker it resumes, is read before its one decision,
    which the reading cannot replace; an automatic route is read and re-planned (reread). Returns (decision, None), or
    (None, refusal) when a fact refuses a route the user named (RouteFactRefused)."""
    if explicit_id:
        # The caller named the worker: its route is the worker's own bundle, not what an automatic plan of this
        # task would choose. Model flags that name that same route (named_route_conflict refused any other), with
        # the user's words in --basis, are the user's naming: resume_out_of_routing needs them for a worker whose
        # route is out of automatic routing.
        bundle = _resolve_worker_bundle(matched_worker)      # read before the worker's gate (_run), not again here
        classified = judge.classify_pinned(task, args)
        return (classified['result'] if 'result' in classified else
                judge.record_resume(args, task, classified, bundle, explicit_id)), None
    if named_route_given(args):
        if refusal := named_route_refusal(args):
            raise ValueError(refusal)
        args.constraint = 'user_override'
        args._from_roll = True
        source = reads.due(getattr(args, 'account', None), args)
        if source:
            reads.read(source)
        # Only the model is pinned: the task is classified exactly as an automatic roll's, and the pinned bundle
        # is priced and reserved from that profile.
        classified = judge.classify_pinned(task, args)
        try:
            return (classified['result'] if 'result' in classified else
                    judge.record_constraint(args, task, classified)), None
        except registry.RouteFactRefused as refused:
            return None, refused
    args.stage = 'roll'
    decision, _ = judge.plan_stage({'task': task}, args)
    return reread(decision, args, judge, reads, task), None


def _run(args, judge):
    """judge is the route_judge module (classify_pinned, record_constraint, record_resume, plan_stage,
    scorer_unavailable_result)."""
    text = read_task_text(args)
    if not text.strip():
        raise ValueError('The task is empty.')
    if getattr(args, 'model', None) not in (None, ''):
        import model_resolution
        model_resolution.check_model_pin(args.model, '--model')
    raw_parent_model = getattr(args, 'parent_model', None)
    parent_model = None
    if raw_parent_model not in (None, ''):
        import model_resolution
        parent_model = model_resolution.check_model_pin(raw_parent_model, '--parent-model')
    try:
        canonical_ws = host_placement.validate_workspace(getattr(args, 'workspace', None))
    except host_placement.InvalidWorkspace as exc:
        return ({
            'stage': 'roll',
            'launched': False,
            'dispatch_mode': 'none',
            'caller_action': 'check_error',
            'error': 'invalid_workspace_directory',
            'workspace': getattr(args, 'workspace', None),
            'next': f'Nothing was launched: {exc}',
        }, 1)
    try:
        ref_workspaces = host_placement.validate_ref_workspaces(getattr(args, 'ref_workspace', None))
    except host_placement.InvalidWorkspace as exc:
        return ({
            'stage': 'roll',
            'launched': False,
            'dispatch_mode': 'none',
            'caller_action': 'check_error',
            'error': 'invalid_ref_workspace',
            'ref_workspace': list(getattr(args, 'ref_workspace', None) or []),
            'next': f'Nothing was launched: {exc}',
        }, 1)
    if ref_workspaces:
        if getattr(args, 'access', None) == 'write':
            return ({
                'stage': 'roll',
                'launched': False,
                'dispatch_mode': 'none',
                'caller_action': 'check_error',
                'error': 'ref_workspace_requires_readonly',
                'ref_workspace': ref_workspaces,
                'next': 'Nothing was launched: --ref-workspace is for read-only tasks only and cannot be combined with --access write.',
            }, 1)

        def _check_pure_git(directory, flag_name):
            if not directory:
                return f'{flag_name} requires --workspace <dir> (or running inside a pure Git repository).'
            if host_placement.is_p4_directory(directory):
                return f'{flag_name} {directory} is inside a Perforce workspace; only pure Git repositories are supported.'
            top, _ = workspace_transfer.resolve_git_toplevel(directory)
            if not top or host_placement.is_p4_directory(top):
                return f'{flag_name} {directory} is not a pure Git repository.'
            try:
                head = workspace_transfer._git(top, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}').strip()
            except (OSError, subprocess.TimeoutExpired):
                head = ''
            if not head:
                return f'{flag_name} {directory} has no commit yet; only Git repositories with a valid HEAD commit are supported.'
            return None

        for ref_dir in ref_workspaces:
            if (err := _check_pure_git(ref_dir, '--ref-workspace')):
                return ({
                    'stage': 'roll',
                    'launched': False,
                    'dispatch_mode': 'none',
                    'caller_action': 'check_error',
                    'error': 'invalid_ref_workspace',
                    'ref_workspace': ref_workspaces,
                    'next': f'Nothing was launched: {err}',
                }, 1)
        primary_dir = canonical_ws or host_placement.canonical_dir(host_placement.parent_cwd())
        primary_flag = '--workspace' if canonical_ws else '--ref-workspace'
        if (err := _check_pure_git(primary_dir, primary_flag)):
            return ({
                'stage': 'roll',
                'launched': False,
                'dispatch_mode': 'none',
                'caller_action': 'check_error',
                'error': 'invalid_ref_workspace',
                'ref_workspace': ref_workspaces,
                'next': f'Nothing was launched: {err}',
            }, 1)
        if not canonical_ws:
            canonical_ws = primary_dir
            args._effective_workspace = primary_dir
    args._validated_ref_workspaces = ref_workspaces
    try:
        output_path = host_placement.validate_output_path(getattr(args, 'output', None))
    except host_placement.InvalidOutputPath as exc:
        return ({
            'stage': 'roll',
            'launched': False,
            'dispatch_mode': 'none',
            'caller_action': 'check_error',
            'error': 'invalid_output_path',
            'output_path': getattr(args, 'output', None),
            'next': f'Nothing was launched: {exc}',
        }, 1)
    args._validated_output = output_path
    explicit_id = (getattr(args, 'resume', None) or '').strip()
    if explicit_id and getattr(args, 'new_worker', False):
        return _resume_refusal({'stage': 'roll'}, explicit_id, 'conflicting_flags',
                               'Cannot combine --resume and --new-worker; pass one or the other.', code=1)
    if explicit_id and args.dry_run:
        # A named worker's turn is decided by its own state in the registry (idle, worn, gated, its directory), which a
        # dry run does not read.
        return _resume_refusal({'stage': 'roll'}, explicit_id, 'conflicting_flags',
                               'Nothing was planned: a dry run reads no dispatch state, so it cannot say what a turn of '
                               f'worker {explicit_id!r} would get. Roll --resume without --dry-run to continue that worker, '
                               'or --dry-run without --resume to see the route a fresh worker would get.', code=1)
    # Resolve before classification/ledger writes: never launch an orphan as a fallback.
    if args.dry_run and not (os.environ.get('PASEO_AGENT_ID', '').strip() or args.parent_id):
        parent, parent_host, parent_address = None, None, None
    else:
        parent, parent_host, parent_address = resolve_parent(args)
    said = []
    task = build_task(args, text, parent, said)
    task.update(parent_host=parent_host, parent_address=parent_address)
    if output_path:
        task['output_path'] = output_path
    host_session = harness_session(parent) if parent else ''
    if host_session:
        task['host_session_id'] = host_session
    matched_worker = None
    reads = DecisionReads(getattr(args, 'usage_cache', None))
    if parent and not args.dry_run:
        now = registry.utcnow()
        same_task = not getattr(args, 'new_worker', False)
        stopped_roots = [r for r in registry.read_dispatches()
                         if same_task and (r.get('parent_id'), r.get('task_id')) == (parent, task['task_id'])
                         and (registry.claim_stopped(r, now)
                              or (registry.takeover_allowed(r, now)
                                  and (r.get('fallback') or {}).get('state') == 'retrying'
                                  and (r.get('fallback') or {}).get('retry_of')
                                  and not registry.later((r.get('fallback') or {}).get('retry_at'), now))
                              or registry.fallback_expired(r, now))]
        pending_rows = [r for r in registry.pending() if r.get('parent_id') == parent]
        if pending_rows or stopped_roots:
            launchers = (provider_inventory.current().get('launchers') or {})
            can_reconcile = any(
                (r.get('task_id') == task['task_id'])
                or (launchers.get((r.get('bundle') or {}).get('provider')) or {}).get('status') != 'disabled'
                for r in [*pending_rows, *stopped_roots]
            )
            if can_reconcile:
                for r in stopped_roots:
                    dispatch_fallback.resume_due(r['dispatch_id'], judge=judge)
                for r in pending_rows:
                    dispatch_flow.reconcile(
                        r['dispatch_id'],
                        carry_fallback=(same_task and r.get('task_id') == task['task_id']),
                    )
                pending_rows = [r for r in registry.pending() if r.get('parent_id') == parent]
        # The same task already dispatched by this parent: hand back that worker, without classifying or launching again.
        for row in pending_rows:
            if not getattr(args, 'new_worker', False) and (row['parent_id'], row['task_id']) == (parent, task['task_id']):
                current_id = registry.current_attempt(row['dispatch_id'])
                current_row = row if current_id == row['dispatch_id'] else registry.inspect(current_id)
                active_output = current_row.get('output_path')
                if output_path and (not active_output or Path(output_path) != Path(active_output)):
                    return dict(stage='roll', parent_id=parent, launched=False, dispatch_mode='paseo',
                                caller_action='check_error', error='active_output_conflict',
                                next=(f"Active dispatch {current_id} has a different or no recorded --output target. "
                                      f"It was not changed to {output_path}. No new worker was launched. "
                                      'Omit --output to observe the existing dispatch.')), 1
                fb = row.get('fallback') or {}
                retry_at = fb.get('retry_at') if fb.get('state') == 'retrying' else None
                watch_row = registry.inspect(fb['retry_of']) if retry_at and fb.get('retry_of') else current_row
                notification = dispatch_flow.ensure_watcher(watch_row, retry_at=retry_at)
                watched = dispatch_flow.watcher_carries(notification, watch_row['dispatch_id'])
                pub = dispatch_flow.public_chain(row)
                pub['watcher_confirmed'] = watched
                if notification:
                    pub['completion_notification'] = notification
                if watched:
                    default_next = (f"This task already has an active Paseo dispatch (state {current_row['state']}). "
                                    'AgentCompass watches it and notifies the parent when it finishes, so nothing is '
                                    'required. Do not roll again: it will not create a second worker.')
                    pub.setdefault('next_action', default_next)
                else:
                    if pub.get('next_action'):
                        pub['next_action'] = dispatch_flow.unwatched_pending_next(pub, row=current_row, fallback=fb)
                    pub.setdefault(
                        'next_action',
                        f"This task already has an active Paseo dispatch (state {current_row['state']}) and no "
                        'background watcher is confirmed: run next_argv to observe and finish it in the foreground; '
                        'do not roll again (it will not create a second worker).',
                    )
                watch_sec = dispatch_flow.continuation_watch_seconds(retry_at)
                argv = entry.argv('launch', '--dispatch-id', row['dispatch_id'], '--parent-id', parent,
                                  '--watch-seconds', str(watch_sec))
                return dict(stage='roll', parent_id=parent, launched=None, dispatch_mode='paseo',
                            caller_action='wait_for_notification' if watched else 'run_next_argv',
                            **({'retry_at': retry_at} if retry_at else {}),
                            **({'output_path': active_output} if active_output else {}),
                            worker=dict(pub, continuation_argv=argv),
                            next=pub['next_action']), 0
        excluded = set(getattr(args, '_exclude_agents', None) or ())
        usage_cache_path = getattr(args, 'usage_cache', None)
        all_reusable = [w for w in registry.reusable_workers(parent, named=explicit_id or None)
                        if w.get('agent_id') not in excluded]
        base_out = {'stage': 'roll', 'parent_id': parent, 'parent_host': parent_host, 'parent_address': parent_address,
                    **({'workspace': canonical_ws} if canonical_ws else {})}
        if explicit_id:
            explicit_worker = next((w for w in all_reusable if w.get('agent_id') == explicit_id), None)
            if explicit_worker is None:
                return _resume_refusal(
                    base_out, explicit_id, 'resume_worker_unavailable',
                    _not_reusable_text(explicit_id, parent, excluded),
                )
            if explicit_worker.get('worn'):
                return _resume_refusal(
                    base_out, explicit_id, 'resume_worker_worn',
                    f'Nothing was launched: worker {explicit_id!r} reached the context rotation limit and cannot be resumed. '
                    'Write a handoff brief and omit --resume to start a fresh worker.',
                )
            if fast_refused := fast_session_refusal(explicit_worker):
                return _resume_refusal(base_out, explicit_id, 'resume_worker_fast_mode', fast_refused)
            # The worker's quota gate reads the same fresh observation as the decision: its route is read before it.
            if source := reads.due((_resolve_worker_bundle(explicit_worker) or {}).get('account'), args):
                reads.read(source)
            if reads.warnings:
                base_out = dict(base_out, warnings=list(reads.warnings))
            if gate_reason := _worker_gate_refusal(explicit_worker, usage_cache_path=usage_cache_path):
                return _resume_refusal(base_out, explicit_id, 'resume_worker_gated',
                                       gate_refusal_text(explicit_id, gate_reason))
            if switched := resume_out_of_routing(args, explicit_worker):
                return _resume_refusal(base_out, explicit_id, 'resume_worker_out_of_routing', switched)
            own_dir = host_placement.canonical_dir(host_placement.worker_directory(None, explicit_worker))
            if canonical_ws and own_dir and own_dir != canonical_ws:
                # A worker does not move: the host resumes it only in its own directory (the bridge's
                # `worker_workspace_mismatch`), and a new worker in --workspace would not hold its context.
                return _resume_refusal(base_out, explicit_id, 'resume_workspace_mismatch', workspace_mismatch_text(
                    explicit_id, own_dir, canonical_ws))
            if refused := resumed_directory(task, canonical_ws, explicit_worker, said):
                return _resume_refusal(base_out, explicit_id, 'resume_worker_directory_unknown', refused)
            if named_route_given(args) or getattr(args, 'fast', False):
                conflict = named_route_conflict(args, _resolve_worker_bundle(explicit_worker) or {})
                if conflict:
                    raise ValueError(conflict)
            matched_worker = explicit_worker
        elif not getattr(args, 'new_worker', False):
            policy = host_policy.load_policy()
            eligible = [w for w in all_reusable
                        if not w.get('worn') and _auto_resumable(w, policy, usage_cache_path=usage_cache_path)]
            matched_worker = match_reusable_worker(args, task, text, parent, workers=eligible)
        else:
            matched_worker = None
        if matched_worker and matched_worker.get('bundle_id'):
            task['chain'] = {
                'id': matched_worker['chain_id'],
                'coupling': 'medium',
                'worker': {
                    'agent_id': matched_worker['agent_id'],
                    'bundle': matched_worker['bundle_id'],
                    'read_only_review': matched_worker.get('read_only_review'),
                    **matched_worker['session_state'],
                },
            }
    with provider_inventory.snapshot():
        decision, refused = _decide(args, judge, task, explicit_id, matched_worker, reads)
    if decision is None:
        base = {'stage': 'roll', 'parent_id': parent, 'parent_host': parent_host,
                'parent_address': parent_address, **({'workspace': canonical_ws} if canonical_ws else {})}
        if (notes := ignored_flag_notes(args, {}, explicit_id)):
            base['warnings'] = notes
        if reads.warnings:
            base['warnings'] = [*base.get('warnings', []), *reads.warnings]
        return refused.answer(base, for_roll=True), 2
    out = {'stage': 'roll', 'route': summary(decision), 'parent_id': parent,
           'parent_host': parent_host, 'parent_address': parent_address,
           **({'workspace': canonical_ws} if canonical_ws else {}),
           **({'output_path': output_path} if output_path else {})}
    if (notes := ignored_flag_notes(args, decision, explicit_id)):
        out['warnings'] = notes
    if reads.readings:
        out['decision_readings'] = reads.public((decision.get('selected_bundle') or {}).get('bundle_id'))
        out['warnings'] = [*out.get('warnings', []), *reads.warnings]
    if decision.get('choice') == 'split':
        out['route']['reason'] = decision.get('reason')
        return dict(out, launched=False, dispatch_mode='split', caller_action='roll_each_line',
                    task_count=decision['task_count'], next=decision['next']), 2
    if (hours := hours_assumption(args, decision)) is not None:
        said.insert(0, hours)
    if said:
        out['assumptions'] = said
    if decision.get('error') == 'scorer_unavailable':
        out['route']['reason'] = decision.get('reason') or 'scorer_unavailable'
        return dict(out, launched=False, dispatch_mode='scorer_unavailable',
                    caller_action='execute_self_or_roll_later', error='scorer_unavailable',
                    reason='scorer_unavailable', cause=decision.get('reason'),
                    scorer=decision.get('scorer'), next=decision.get('next')), 2
    if (decision.get('task_profile') or {}).get('urgency') == 'high' and not (decision.get('task_profile') or {}).get('wants_fast'):
        out.setdefault('assumptions', []).append(
            'The task profile notes high urgency without wants_fast: fast mode uses task_profile.wants_fast or --fast, '
            'and is enabled only when quota allows.')
    if ref_workspaces and workspace_transfer.ref_workspace_writes(getattr(args, 'access', None), decision.get('task_profile')):
        return dict(out, launched=False, dispatch_mode='none', caller_action='check_error',
                    error='ref_workspace_requires_readonly', ref_workspace=ref_workspaces,
                    next='Nothing was launched: --ref-workspace is only supported for read-only tasks, and cannot be '
                         'used when either --access or the classifier marks the task as write. Omit --ref-workspace '
                         'for write tasks.'), 1
    if args.dry_run:
        return dry_run_answer(out, args, decision, canonical_ws), 0
    bundle = decision.get('selected_bundle') or {}
    if decision.get('choice') in (None, 'none') or not bundle:
        return dict(out, launched=False, dispatch_mode='none', caller_action='execute_self_or_ask_user',
                    next=decision.get('next') or none_next(decision)), 2
    if (decision.get('decision') or {}).get('action') == 'defer':
        wait = (decision.get('decision') or {}).get('start_after_hours')
        return dict(out, launched=False, dispatch_mode='defer', caller_action='wait_for_reset',
                    start_after_hours=wait, next=defer_next(decision, wait, named=bool(named_route_given(args)))), 2
    res, code = _launch(args, judge, out, decision, task, text, parent, parent_host, parent_address, canonical_ws,
                        parent_model)
    return with_second_opinion(args, res, code, decision, task, text, parent, parent_host, canonical_ws)


def _launch(args, judge, out, decision, task, text, parent, parent_host, parent_address, canonical_ws, parent_model):
    """The worker's launch on the route `decision` chose (`_run` decided that it launches)."""
    bundle = decision.get('selected_bundle') or {}
    provider = bundle.get('provider')
    output_path = getattr(args, '_validated_output', None)
    remote = None
    if provider in host_placement.REMOTE_SURFACES:
        effective_ws, inferred_ws = effective_remote_workspace(args, decision, canonical_ws)
        remote = remote_workspace(args, decision, bundle, effective_ws, inferred=inferred_ws)
        placed = host_placement.place(provider, effective_ws, transfer=remote and remote['chosen'])
        if not placed['ok']:
            return placement_refused(out, provider, placed)
        if inferred_ws and remote:
            out = dict(out, assumptions=[
                *out.get('assumptions', []),
                f'Inferred current Git repository {effective_ws} as a read-only workspace for remote transfer (no --workspace was passed).',
            ])
    out = files_not_sent(out, args, provider)
    if provider in ('dot', 'chatgpt-web', 'grok-bot', 'gemini-app'):
        remote_watched = (
            provider in ('dot', 'gemini-app')
            and parent_host == 'paseo'
            and bool(parent)
            and not host_job.ends_children()
        )
        text, prompt_file = (prepare_consult_prompt(text) if provider == 'chatgpt-web'
                             else prepare_worker_prompt(text, parent, parent_host, parent_address, watched=remote_watched))
        out['worker_prompt_file'] = str(prompt_file)
        if provider == 'dot':
            return dot(args, out, prompt_file, task=task, decision=decision, remote=remote)
        if provider == 'gemini-app':
            return gemini_task_launch(args, out, prompt_file, task=task, decision=decision, remote=remote)
        if provider == 'chatgpt-web':
            return consult(args, out, prompt_file, task=task, decision=decision, remote=remote)
        return grok_bot(args, out, prompt_file, task, bundle, decision=decision)
    import account_fleet
    fleet = account_fleet.load_accounts()
    native_spec, why_not_native = (
        host_placement.native_handover_spec(parent_host, bundle, fleet, parent_model=parent_model)
        if parent_host in NATIVE_HOSTS
        else host_placement.native_handover_spec('native', bundle, fleet, parent_model=parent_model)
    )
    non_paseo_native = parent_host in NATIVE_HOSTS and native_spec is None
    effective_host = parent_host
    if non_paseo_native:
        out = dict(out, warnings=[
            *out.get('warnings', []),
            f'Native hand-over was not used ({why_not_native}); AgentCompass is launching the routed worker directly.',
        ])
        effective_host = 'cli'
    use_paseo, no_paseo_because = (
        (False, f'the parent runs on {parent_host}, not on Paseo')
        if non_paseo_native
        else paseo_choice(provider, effective_host, args)
    )
    # Watched only when a watcher will run after this command: otherwise the worker reports to the parent itself.
    ref_workspaces = getattr(args, '_validated_ref_workspaces', None) or ()
    text, prompt_file = prepare_worker_prompt(text, parent, parent_host, parent_address,
                                              watched=bool(use_paseo) and dispatch_flow.watcher_outlives_command(),
                                              output_path=output_path, ref_workspaces=ref_workspaces)
    out['worker_prompt_file'] = str(prompt_file)
    decision_profile = (
        decision.get('task_profile')
        or ((decision.get('decision') or {}).get('task') or {}).get('profile')
        or task.get('profile')
    )
    access = task_access(args, decision_profile if isinstance(decision_profile, dict) else None)
    if use_paseo:
        return paseo(args, out, decision, task, text, parent, decision_usage(decision, args), judge=judge)
    surface = 'herdr' if effective_host == 'herdr' else effective_host if effective_host in NATIVE_HOSTS else 'cli'
    placed = host_placement.place(surface, canonical_ws, default_cwd=host_placement.parent_cwd(),
                                  bundle=bundle, address=parent_address, native_spec=native_spec)
    if not placed['ok']:
        return placement_refused(out, surface, placed)
    landing = placed['cwd']
    if not canonical_ws and landing and access == 'write':
        out = same_cwd_warning(out, landing, parent)
    usage = decision_usage(decision, args)
    new_worker_flag = bool(getattr(args, 'new_worker', False))
    is_handover = surface in NATIVE_HOSTS
    try:
        claim_row = registry.record_host_claim(
            surface, decision, task, bundle,
            label=getattr(args, 'title', None) or title_of(text),
            usage=usage, access=access,
            workspace=canonical_ws, cwd=landing,
            native_handover=is_handover,
            native_tool=native_spec['tool'] if is_handover else None,
            launch_fields=native_spec['launch_fields'] if is_handover else None,
            hook_model=native_spec.get('hook_model') if is_handover else None,
            new_worker=new_worker_flag,
        )
    except registry.WorkspaceBusy as busy:
        return workspace_blocked(out, busy.workspace, busy.holders,
                                 dispatch_mode='native' if is_handover else surface)
    if surface == 'herdr':
        import host_herdr
        res, code = host_herdr.launch(out, bundle, prompt_file, task['task_id'],
                                      cwd=landing, dispatch_id=claim_row['dispatch_id'])
        settle_claim(claim_row, res, 'herdr_preflight_failed', new_worker=new_worker_flag)
        return res, code
    if is_handover:
        return dict(out, launched=False, dispatch_mode='native', caller_action='launch_with_native_host_tool',
                    native_tool=native_spec['tool'], launch_fields=native_spec['launch_fields'],
                    **({'hook_model': native_spec['hook_model']} if native_spec.get('hook_model') else {}),
                    **({'dispatch_id': claim_row['dispatch_id']} if canonical_ws else {}),
                    next=placed['next']), 0
    cli_text, cli_out = _prepare_cli_launch(
        text, parent, out, no_paseo_because if (no_paseo_because and parent_host not in NATIVE_HOSTS) else None,
        output_path=output_path, ref_workspaces=ref_workspaces,
    )
    res, code = cli(args, cli_out, bundle, cli_text, native_spec=native_spec, why_not_native=why_not_native)
    if res.get('caller_action') == 'launch_with_native_host_tool' and native_spec is not None:
        _, native_pf = prepare_worker_prompt(
            text, parent, native_spec['host'], parent_address, watched=False, output_path=output_path,
            ref_workspaces=ref_workspaces)
        res = dict(res, worker_prompt_file=str(native_pf))
    settle_claim(claim_row, res, 'cli_not_launched', new_worker=new_worker_flag)
    return res, code
