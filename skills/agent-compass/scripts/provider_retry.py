"""Providers that failed a router worker, held out of dispatch until their retry time or an observed fact lifts them.

Contract: the Paseo bridge's watcher records a terminal sighting carrying the provider's own message verbatim when
  - `provider_retry_stuck`: it stopped a worker whose provider kept retrying one request with nothing else happening
    for its whole window (`stuckProviderRetry`; opencode 1.x `session.status` retry, pi `auto_retry_start`, omp's
    auto-retry status line), with the provider's next retry time when it gave one, or
  - `provider_turn_failed`: the worker's turn ended in error with the provider's error text (agent.lastError; opencode
    2.x fails a free model at once: "Free usage limit reached. Connect a provider or subscribe to OpenCode Go ...").
The classifier (`classify_scope`) reads the message once for scope and three flags: `quota_exhausted`,
`subscription_inactive`, and `authentication_failed`. No code decides scope or authentication from the message;
no classifier answer is `unknown` with no flags. The same classification reads a create failure the bridge could
not name from fields (`creation_failure_class`).
This module records each turn failure once in <state dir>/provider-retry.json:
  - Scope: the configured System-One classifier reads the provider's message and answers `model` (this model only),
    `account` (every model of the account, e.g. rejected credentials or a limit shared by its models), `transient`, `none` (not
    the provider refusing or failing to serve, e.g. a tool or code error), `task_input` (this task's own input was
    refused, e.g. a prompt too long for the model), or `unknown`. `none` and `task_input` hold nothing, and a failed
    turn read that way is the worker's error, not the provider's (`outcome_code`).
    `unknown`, or no classifier answer, holds the model and widens to its pool once a
    second model of the same pool is held the same way, i.e. a recent hold whose scope was also `unknown` (a
    `transient` or `model` hold never widens anything); `transient` and `model` hold only the model.
  - Authentication: a terminal turn classified `account` with `authentication_failed` holds the account, never
    a quota pool. Sign-in advice comes from local account configuration and discovery, never the failure text.
    It expires at the normal account retry time; naming the route, a usage lift or Clear does not end it.
  - Pools: one account (one Paseo provider) can hold several independent quotas, so an `account` answer, or a widened
    guess, holds the quota pool that contains the failed model, keyed `account#pool`, and the whole account only when
    the account has a single pool. The pools come from structure, never from names (`pool_of`): models that draw a
    common quota window are one pool (quota_pools.bundle_pools: the windows' `models`/`models_except` scopes, the usage
    readings' own `models`, a bundle's explicit `draws`; Antigravity's Gemini and third-party windows), and where one
    provider of the account launches models under several provider prefixes of its own (`opencode/...` Zen free models
    and `opencode-go/...` Go models: OpenCode's own provider ids), each prefix is its own pool. Widening never crosses
    a pool: a guess about one quota says nothing about another. An account hold taken while the account had one pool
    becomes a hold of its failed models' pools once the account has several (`scope_account_holds`).
  - Every hold ends by itself at its retry time; past it the next roll may pick the candidate again and so re-probes
    it. A model, transient or widened hold backs off like a failing usage reading (usage_core.failure_retry_seconds):
    2 minutes, doubling with each consecutive hold of the same key, capped at the idle poll interval. An account or
    pool hold the classifier itself scoped `account` is about a subscription, a balance or credentials, which do not
    change in minutes: it lasts the re-probe period the latches share (account_state.LATCH_RETRY_HOURS) from its
    observation, from the first hold on, since each re-probe costs the caller a failed launch. A later `next` from the
    provider wins. The trade, kept on purpose (review round 2 N3): a transient error the classifier mis-scopes as
    `account` now holds for that period instead of 2 minutes, while a quota message no longer reaches this hold at all
    (it is a latch with its own time, below), so an `account` hold is about a subscription, a balance or credentials,
    and a good usage reading, a re-login or a named route lifts it earlier (Lifting early). No hold waits for a person (owner,
    2026-11-24): a hold written without a retry time (by v0.7.x, which held a classifier `account` answer until
    cleared) is due by the same rule, counted from its `observed_at` (`due_at`).
  - A failed turn the classifier answered `account` with `quota_exhausted` is not a provider hold: it is recorded as
    the exhaustion of the windows the bundle draws (`latch_quota`, which a create failure the classifier read the same
    way goes through too: dispatch_registry.quota_latch, the whole account only when it
    declares no window at all), with the reset the message states (`quota_exhaustion.record`), and the dispatch keeps
    the classifier's scope for the fall-back. A bundle drawing none of its account's windows (another launch prefix of
    the account), or an account whose windows cannot be read, has no window to latch: the classifier's hold of its own
    pool stands. One answered `account` with `subscription_inactive` latches the account's plan as inactive
    (account_state.record_launch_error) instead of a hold.
  - Lifting early: the tray's clear button (one pool at a time when pools are held), `agentcompass hold --clear ACCOUNT`
    (every ordinary hold of it, and the account's quota and plan latches, `clear_key`), `ACCOUNT#POOL` (that pool's hold and its
    models') or `ACCOUNT/MODEL` (that model's hold only);
    a probe for ordinary holds: routing never picks a held bundle, but a model the user names explicitly (`roll --model`) is dispatched
    anyway, and a dispatch launched after the hold whose turn ended on the model's reply clears the account's hold,
    its pool's and that model's (dispatch_registry.observe; a start, a stop or a cancel does not); or, on an account
    with a usage reader, a good usage reading newer than a hold, or a different credential (re-login), which lifts that
    account or pool hold and its model holds (`lift_after_reading`, from provider_inventory.discover).
Ordinary holds store a capped message; authentication holds store only fixed sign-in advice.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

# `agentcompass hold` runs this file with `python -I`, which leaves its own folder off the path.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import account_state
import override_store

FAILURE_CODE = 'provider_retry_stuck'
TURN_FAILED_CODE = 'provider_turn_failed'
FAILURE_CODES = (FAILURE_CODE, TURN_FAILED_CODE)
# The host refused to create the worker and no field named why (paseo_dispatch_bridge.mjs creationFailureText).
CREATE_FAILED_CODE = 'host_creation_failed'
FLAGS = ('quota_exhausted', 'subscription_inactive', 'authentication_failed')
# What an answer about a create failure's text means as a create failure class (launch_failures), by its scope. A flag
# counts only on an `account` answer, as on a failed turn (`flagged`): `subscription_inactive` is that class and latches
# the plan; `quota_exhausted` latches the windows the bundle draws (`latch_quota`) and is the class `quota`, or, with no
# window to latch, reads as the scope. `unknown` cools nothing and switches nothing.
CREATION_SCOPE_CLASSES = {'model': 'model_unavailable', 'account': 'provider_unavailable',
                          'transient': 'model_unavailable', 'none': 'request_invalid',
                          'task_input': 'request_invalid', 'unknown': 'unknown'}
# A failed turn whose message the classifier reads as not the provider's doing.
WORKER_TURN_FAILED_CODE = 'worker_turn_failed'
TASK_INPUT_CODE = 'task_input_rejected'
# No other model is tried after these (dispatch_fallback.failure_of): the work, not the provider, failed.
WORKER_CODES = (WORKER_TURN_FAILED_CODE, TASK_INPUT_CODE)
# Ordinary holds use this prefix so a named model can probe; authentication is a distinct launch fact.
EXCLUSION_PREFIX = 'provider failure hold'
AUTH_PREFIX = 'inference authentication hold'
CLEAR_COMMAND = 'agentcompass hold --clear'
FILE = 'provider-retry.json'
MESSAGE_LIMIT = 2000
SCOPES = ('model', 'account', 'transient', 'none', 'task_input', 'unknown')
NO_HOLD = ('none', 'task_input')
# A hold whose retry time passed longer ago than this starts a new streak, and no longer widens a second model's hold.
STREAK_HOURS = account_state.LATCH_RETRY_HOURS
CLASSIFIER_TIMEOUT_SECONDS = 25
SCOPE_SCHEMA = {
    'type': 'object',
    'properties': {
        'scope': {'type': 'string', 'enum': list(SCOPES)},
        'reason': {'type': 'string', 'description': 'One short sentence: what in the message decides the scope.'},
        'quota_exhausted': {'type': 'boolean',
                            'description': 'True only when the message says a usage quota, credit balance or spending '
                                           'limit is used up.'},
        'subscription_inactive': {'type': 'boolean',
                                  'description': 'True only when the message says the subscription or plan has expired, '
                                                 'was cancelled, is unpaid or is inactive.'},
        'authentication_failed': {'type': 'boolean',
                                  'description': 'True only when the inference provider or gateway rejects this '
                                                 'account\'s credentials or requires sign-in to serve the account.'},
    },
    'required': ['scope', 'reason', *FLAGS],
}
SCOPE_INSTRUCTIONS = (
    'You are a System-One classifier. Do NOT call tools, run commands, or read files. Return ONLY structured JSON.\n'
    'A coding agent sent a request to a model provider. The request failed: either the provider kept answering with an '
    'error and retrying without getting through (`failure`: provider_retry_stuck), the agent\'s turn ended with this '
    'error (`failure`: provider_turn_failed), or the agent host refused to create the agent with this error (`failure`: '
    'host_creation_failed). Read the provider\'s or host\'s own message below and say what it blocks:\n'
    '- `model`: only this model is affected; other models of the same account would still work (for example this model '
    'is overloaded, removed, or not included in the plan).\n'
    '- `account`: every model of this account or login is blocked (for example a usage quota, credit balance, spending '
    'limit or rate limit shared by the account or by all of its free models, an expired or unpaid subscription, or '
    'rejected credentials).\n'
    '- `transient`: a short fault expected to clear by itself within minutes that is not about quota or billing (a '
    'network error, a server error, a timeout).\n'
    '- `none`: the message is not the provider refusing or failing to serve the model (for example a tool, file or '
    'code error inside the agent\'s own work, or the user stopping it).\n'
    '- `task_input`: the provider refused this one request because of the task\'s own input, not because of the '
    'provider, the model or the account: another task would go through (for example the prompt or context is too long '
    'for the model, an attachment is too large or unsupported, or the request content is malformed or refused).\n'
    '- `unknown`: the message does not say which.\n'
    'Also answer three flags: `quota_exhausted` is true only when the message says a usage quota, credit balance or '
    'spending limit is used up (a short rate limit that clears in seconds is not); `subscription_inactive` is true only '
    'when the message says the subscription or plan has expired, was cancelled, is unpaid or is inactive (a plan that '
    'only lacks this model is not); `authentication_failed` is true only when the inference provider or gateway '
    'says this account or its credentials cannot be authenticated, or that sign-in is needed. A status number alone, '
    'a transient gateway fault and authentication errors from tools or quoted material inside the task are not '
    'inference authentication. Each flag is false unless the message supports it.\n'
    'Answer from the meaning of the message in any language, not from single words.'
)


def enabled():
    return os.environ.get('ROUTER_PROVIDER_RETRY', '').strip().lower() != 'off'


def state_dir():
    return Path(os.environ.get('ROUTER_STATE_DIR') or Path.home() / '.agent-compass')


def store_path():
    override = os.environ.get('ROUTER_PROVIDER_RETRY', '').strip()
    if override and override.lower() != 'off':
        return Path(override)
    return state_dir() / FILE


def _time(value):
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _read(path):
    try:
        doc = json.loads(override_store.retry_denied(lambda: Path(path).read_text(encoding='utf-8')))
    except (FileNotFoundError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    entries = doc.get('entries') if isinstance(doc.get('entries'), dict) else {}
    dispatches = doc.get('dispatches') if isinstance(doc.get('dispatches'), dict) else {}
    return {'entries': entries, 'dispatches': dispatches}


def launch_model(bundle):
    return (bundle or {}).get('launch_model') or (bundle or {}).get('model')


def key(account, model=None):
    return account if model is None else f'{account}/{model}'


POOL_SEPARATOR = '#'


def pool_key(account, pool_id):
    return f'{account}{POOL_SEPARATOR}{pool_id}'


def hold_pool(entry):
    """The pool an account-level hold covers, or None for a hold of the whole account (or of a model)."""
    pool = entry.get('pool') if isinstance(entry, dict) and entry.get('model') is None else None
    return pool if isinstance(pool, dict) and isinstance(pool.get('id'), str) and pool['id'] else None


def entry_key(entry):
    """The key a hold is stored and cleared under: `account`, `account#pool` or `account/model`."""
    pool = hold_pool(entry)
    return pool_key(entry['account'], pool['id']) if pool else key(entry['account'], entry.get('model'))


def _prefix(model):
    """The provider prefix of a launch model id (`opencode-go` in `opencode-go/kimi-k3`), else None."""
    head, sep, rest = str(model or '').partition('/')
    return head if sep and head and rest else None


def pool_of(bundle, accounts, observed=None):
    """The quota pool of the bundle's account that contains its model, or None when the account has a single pool.

    Structure only: the account's bundles are its models. Where one provider of the account launches models under
    more than one provider prefix of its own (OpenCode's `opencode/` and `opencode-go/`), each prefix is a bucket;
    within a bucket, models drawing a common quota window (quota_pools.bundle_pools, `observed` being the account's
    usage reading by window id) are one pool, and models drawing no window share one. The pool keeps its member models
    and, when windows split the bucket, each window's scope, so `in_pool` can place a model without the accounts.
    """
    account, model = (bundle or {}).get('account'), launch_model(bundle)
    specs = (accounts or {}).get('accounts') if isinstance((accounts or {}).get('accounts'), dict) else {}
    spec = specs.get(account) if isinstance(account, str) else None
    if not isinstance(spec, dict) or not isinstance(model, str):
        return None
    import quota_pools
    import window_scope
    members = {}
    for bid, row in (spec.get('bundles') or {}).items():
        if isinstance(row, dict) and isinstance(launch_model(row), str):
            members.setdefault(launch_model(row), {**row, 'id': bid, 'account': account})
    members.setdefault(model, dict(bundle))
    prefixes = {}
    for row in members.values():
        prefixes.setdefault(row.get('provider') or account, set()).add(_prefix(launch_model(row)))

    def bucket(row):
        provider = row.get('provider') or account
        return (provider, _prefix(launch_model(row))) if len(prefixes[provider]) > 1 else None
    observed = observed if isinstance(observed, dict) else {}
    groups = []   # (bucket, member models, windows drawn)
    for name, row in sorted(members.items()):
        own, windows = bucket(row), set(quota_pools.bundle_pools(row, accounts, observed))
        joined = [g for g in groups if g[0] == own and (g[2] & windows or not (g[2] or windows))]
        groups = [g for g in groups if g not in joined] + [
            (own, {name}.union(*(g[1] for g in joined)), windows.union(*(g[2] for g in joined)))]
    if len(groups) < 2:
        return None
    own, models, windows = next(g for g in groups if model in g[1])
    split = sum(1 for g in groups if g[0] == own) > 1
    parts = ([own[1] or own[0]] if own else []) + (['+'.join(sorted(windows)) or 'no-window'] if split else [])
    pool = {'id': ':'.join(parts) or 'rest', 'models': sorted(models)}
    if own:
        pool.update(provider=own[0], prefix=own[1])
    if split and windows:
        configured = spec.get('windows') if isinstance(spec.get('windows'), dict) else {}
        pool['windows'] = {wid: [scope for scope in (window_scope.scope_of(configured.get(wid)),
                                                     window_scope.scope_of(observed.get(wid))) if scope]
                           for wid in sorted(windows)}
    return pool


def in_pool(bundle, pool):
    """Does this bundle's model draw on the pool (`pool_of`)? Its member models, else the same provider prefix and a
    window of the pool it draws (explicit `draws`, else the window's scope)."""
    model = launch_model(bundle)
    if not isinstance(pool, dict) or not isinstance(model, str):
        return False
    if model in (pool.get('models') or ()):
        return True
    if 'prefix' in pool and ((bundle.get('provider') or bundle.get('account')) != pool.get('provider')
                             or _prefix(model) != pool.get('prefix')):
        return False
    windows = pool.get('windows') if isinstance(pool.get('windows'), dict) else None
    if not windows:
        return 'prefix' in pool
    draws = bundle.get('draws')
    if isinstance(draws, (list, tuple)):
        return bool(set(draws) & set(windows))
    import window_scope
    names = (bundle.get('model') or '', model)
    return any(scopes and window_scope.binds_any(names, *scopes) for scopes in windows.values())


def resolve_pool(bundle, accounts=None):
    """`pool_of` against the installed accounts and the account's cached usage reading; None (the whole account) when
    they cannot be read."""
    try:
        import account_fleet
        import quota_pools
        if accounts is None:
            accounts = account_fleet.load_accounts()
        observed = {}
        try:
            import usage_cache
            spec = (accounts.get('accounts') or {}).get(bundle.get('account')) or {}
            row = usage_cache.providers().get(bundle.get('account')) or {}
            for window in row.get('windows') or ():
                if isinstance(window, dict) and window.get('id'):
                    observed.setdefault(quota_pools.canonical_window_id(spec, window['id']), window)
        except Exception:   # no readable reading: the configured scopes alone
            observed = {}
        return pool_of(bundle, accounts, observed)
    except Exception:
        return None


def validate_scope(answer):
    scope = (answer or {}).get('scope') if isinstance(answer, dict) else None
    if scope not in SCOPES:
        raise ValueError('Classifier answered no known scope.')
    if any(not isinstance(answer.get(name), bool) for name in FLAGS):
        raise ValueError('Classifier answered without its flags.')
    reason = answer.get('reason')
    return {'scope': scope, **{name: answer[name] for name in FLAGS},
            **({'reason': reason[:300]} if isinstance(reason, str) and reason else {})}


def sign_in_location(bundle):
    """Use the routed account's own configured endpoint or discovered login product, never the error text.
    Show only a URL's hostname: userinfo, query, and paths can contain credentials."""
    import account_fleet
    import accounts_override
    import provider_inventory

    account = bundle['account']
    try:
        override = accounts_override.load_override(account_fleet.accounts_override_path()) or {}
        address = (override.get('accounts', {}).get(account) or {}).get('endpoint')
        if isinstance(address, str):
            url = urlsplit(address)
            if url.scheme in ('https', 'http') and url.hostname:
                return url.hostname
    except (OSError, ValueError):
        pass
    try:
        inventory = provider_inventory.discover()
        row = (inventory.get('accounts') or {}).get(account) or {}
        if any(item.get('source') == 'magpie_config' and item.get('removal_pauses')
               and account in (item.get('bound_to') or ()) for item in inventory.get('saved') or ()):
            return 'Magpie'
        if isinstance(row.get('family'), str) and row['family']:
            return row['family']
    except (OSError, ValueError):
        pass
    return None


def turn_error_text(message):
    """A worker turn's own error text as AgentCompass keeps and forwards it (the classifier's scope question, the
    registry's failure_detail, the parent's answer): the watcher's rule (paseo_dispatch_bridge.mjs turnFailure), stripped
    of surrounding whitespace and cut at MESSAGE_LIMIT. None when there is none."""
    text = message.strip() if isinstance(message, str) else ''
    return text[:MESSAGE_LIMIT] or None


def classify_scope(account, provider, model, message, failure=FAILURE_CODE):
    """(scope, metadata) from the configured System-One classifier; `unknown` when it cannot answer. The metadata
    carries each flag (`FLAGS`) the answer set true; no answer sets none."""
    if not isinstance(message, str) or not message:
        return 'unknown', {'source': 'no_message'}
    import scorer_client
    text = json.dumps({'account': account, 'provider': provider, 'model': model, 'failure': failure,
                       'provider_message': message}, ensure_ascii=False, indent=2)
    cases = scorer_client.load_classifier_cases().get('failure_scope_cases')
    instructions = SCOPE_INSTRUCTIONS
    if cases:
        instructions += '\nCalibration examples (not the message to classify):\n' + json.dumps(cases, ensure_ascii=False)
    answer, meta = scorer_client.classify_structured(instructions, text, SCOPE_SCHEMA, validate_scope,
                                                     timeout=CLASSIFIER_TIMEOUT_SECONDS)
    if answer is None:
        return 'unknown', meta
    return answer['scope'], {**meta, **{name: True for name in FLAGS if answer.get(name) is True},
                             **({'reason': answer['reason']} if answer.get('reason') else {})}


def flagged(scope, meta, name):
    """Whether the classifier's `account` answer set flag `name`. A flag on any other answer, or on none, holds no
    latch."""
    return scope == 'account' and isinstance(meta, dict) and meta.get(name) is True


def latch_quota(bundle, message, drawn, *, at, source):
    """Latch a used-up quota the classifier read from the bundle's failure: `drawn`, the windows the bundle draws as
    dispatch_registry.quota_latch reads them, with the reset the vendor gave as data, else the one the message states
    (quota_exhaustion.record). False when there is no window to latch. The one path of a failed turn and a create
    failure."""
    import quota_exhaustion
    if drawn is not None:
        # The reset the vendor gave as data beats the sentence: OpenCode's retry-after, which Paseo's turn failure
        # drops, read back from OpenCode's own store (axis_scores.opencode_failure_reset).
        import axis_scores
        quota_exhaustion.record(drawn.subscription or bundle['account'], message, windows=drawn.windows,
                                at=at.isoformat(), source=source,
                                resets_at=axis_scores.opencode_failure_reset(message, at, cut_at=MESSAGE_LIMIT))
    return drawn is not None


def creation_failure_class(scope, meta, quota_drawn=False):
    """The create failure class the classifier's answer about a create failure's text means: `subscription_inactive`
    for an `account` answer with that flag (`flagged`), `quota` when its used-up quota has a window to latch
    (`quota_drawn`, `latch_quota`), else the scope's (CREATION_SCOPE_CLASSES); `unknown` for an answer it does not list."""
    if flagged(scope, meta, 'subscription_inactive'):
        return 'subscription_inactive'
    if quota_drawn:
        return 'quota'
    return CREATION_SCOPE_CLASSES.get(scope, 'unknown')


def _failure_quota(bundle, accounts, dispatch):
    """(target, unattributable). A receipt without a binding cannot speak for today's subscription.
    Consume that receipt without either a quota latch or an account hold on the replacement login."""
    import dispatch_registry
    if dispatch is not None and (saved := dispatch.get('subscription_quota')):
        return dispatch_registry.QuotaLatch(**saved), False
    drawn = dispatch_registry.quota_latch(bundle, accounts)
    if dispatch is not None and drawn and drawn.subscription:
        return None, True
    return drawn, False


def classify_creation(dispatch, message):
    """(failure class, metadata) of a create failure the bridge could not name from fields, from its text: the same
    classifier question as a failed turn's (`classify_scope`, failure `host_creation_failed`), with the same consequence
    of a flag. It reads and writes nothing: an `account` answer with `quota_exhausted` is the class `quota` when the
    bundle draws a window to latch, and the metadata carries those windows (`quota_drawn`) for the caller to latch
    (`latch_quota`) once the failure is settled; one with `subscription_inactive` is the class the caller latches the
    plan from. No text, or no answer, is `unknown`."""
    bundle = dispatch['bundle']
    account, model = bundle.get('account'), launch_model(bundle)
    scope, meta = classify_scope(account, bundle.get('provider') or account, model, turn_error_text(message),
                                 CREATE_FAILED_CODE)
    drawn = None
    if not flagged(scope, meta, 'subscription_inactive') and flagged(scope, meta, 'quota_exhausted'):
        drawn, unbound = _failure_quota(bundle, None, dispatch)
        if unbound:
            return 'unknown', dict(meta, scope=scope)
    return (creation_failure_class(scope, meta, drawn is not None),
            dict(meta, scope=scope, **({'quota_drawn': drawn} if drawn is not None else {})))


def retry_seconds(streak, account_scoped=False):
    """Seconds a hold lasts after `streak` consecutive holds of its key: the latches' re-probe period for a hold the
    classifier scoped `account` (`account_scoped`: a subscription, balance or credential, which does not change in
    minutes), from the first hold on; otherwise the usage reader's failure backoff, capped at the idle poll interval."""
    import usage_core
    if account_scoped:
        return int(account_state.LATCH_RETRY_HOURS * 3600)
    return usage_core.failure_retry_seconds(streak, usage_core.IDLE_REFRESH_SECONDS)


def _account_hold(entry):
    return isinstance(entry, dict) and entry.get('model') is None


def account_scoped(entry):
    """An account or pool hold the classifier itself scoped `account` (it lasts the latches' re-probe period)."""
    return _account_hold(entry) and entry.get('scope') == 'account'


def due_at(entry):
    """When the hold ends by itself: its retry time, else (a hold written without one) its `observed_at` plus the
    backoff of its streak and scope. None only for an entry with neither time, which holds nothing."""
    retry = _time((entry or {}).get('retry_at'))
    if retry is not None:
        return retry
    observed = _time((entry or {}).get('observed_at'))
    if observed is None:
        return None
    return observed + timedelta(seconds=retry_seconds(int(entry.get('streak') or 1), account_scoped(entry)))


def outcome_code(code, scope):
    """The dispatch's failure code once the classifier read its message: a failed turn that is not the provider's
    doing is the worker's error."""
    if code == TURN_FAILED_CODE and scope == 'task_input':
        return TASK_INPUT_CODE
    if code == TURN_FAILED_CODE and scope == 'none':
        return WORKER_TURN_FAILED_CODE
    return code


def _receipt_time(value):
    return _time(value.get('at') if isinstance(value, dict) else value)


def dispatch_scope(dispatch_id, path=None):
    """The scope this dispatch's failure was recorded with, or None when it was not (or before scopes were kept)."""
    if not enabled():
        return None
    value = _read(path or store_path())['dispatches'].get(dispatch_id)
    return value.get('scope') if isinstance(value, dict) else None


def _recent(entry, now):
    retry = due_at(entry)
    return retry is not None and retry > now - timedelta(hours=STREAK_HOURS)


def record(bundle, failure, *, dispatch_id, at=None, classify=None, path=None, accounts=None, dispatch=None):
    """Hold the bundle's model, pool or account for a provider failure sighting. Once per dispatch; returns the entry
    written, or None when nothing was (disabled, recorded before, or not this failure). `accounts` places the model in
    its pool (`resolve_pool`); without it the installed accounts are read. For a receipt, `dispatch` is the private
    registry row that binds the failure to its launch, not the receipt supplied by the host."""
    failure = failure if isinstance(failure, dict) else {}
    account, model = (bundle or {}).get('account'), launch_model(bundle)
    code = failure.get('failure_code')
    if (not enabled() or code not in FAILURE_CODES or not isinstance(account, str)
            or not isinstance(model, str) or not isinstance(dispatch_id, str)):
        return None
    path = path or store_path()
    if dispatch_id in _read(path)['dispatches']:
        return None
    # Watcher, observer and sweep may see the same failure. Serialize the paid answer as well as the
    # write, without holding the main store lock while waiting for the classifier. Use bounded lock stripes.
    stripe = hashlib.sha256(dispatch_id.encode()).digest()[0] % 64
    with override_store.locked(f'{path}.observe-{stripe}', timeout=120):
        if dispatch_id in _read(path)['dispatches']:
            return None
        return _record(bundle, failure, dispatch_id, at, classify, path, accounts, account, model, code, dispatch)


def _record(bundle, failure, dispatch_id, at, classify, path, accounts, account, model, code, dispatch):
    provider = bundle.get('provider') or account
    message = turn_error_text(failure.get('provider_message'))
    scope, meta = (classify or classify_scope)(account, provider, model, message, code)
    scope = scope if scope in SCOPES else 'unknown'
    auth = code == TURN_FAILED_CODE and flagged(scope, meta, 'authentication_failed')
    place = sign_in_location(bundle) if auth else None
    at = _time(at) or _time(failure.get('at')) or datetime.now(timezone.utc)
    # A used-up quota the classifier scoped `account` is not a provider hold: it is the exhaustion of the windows the
    # bundle draws, latched with the reset the message states (quota_exhaustion owns both); a lapsed subscription it
    # scoped `account` latches the account's plan. The dispatch keeps the classifier's scope for the fall-back. Any
    # other answer, and no answer, stands as answered: no latch.
    lapsed = not auth and flagged(scope, meta, 'subscription_inactive')
    if lapsed:
        account_state.record_launch_error(account, code='subscription_inactive', at=at.isoformat(), source=dispatch_id)
    if not auth and not lapsed and flagged(scope, meta, 'quota_exhausted'):
        drawn, unbound = _failure_quota(bundle, accounts, dispatch)
        quota = unbound or latch_quota(bundle, message, drawn, at=at, source=dispatch_id)
    else:
        quota = False
    # Reading the accounts can take a moment too, and a scope that holds nothing needs no pool.
    pool = resolve_pool(bundle, accounts) if not auth and scope not in NO_HOLD and not (quota or lapsed) else None
    nxt = _time(failure.get('next'))
    with override_store.locked(path):
        doc = _read(path)
        if dispatch_id in doc['dispatches']:
            return None
        doc['dispatches'][dispatch_id] = {'at': at.isoformat(), 'scope': scope,
                                          **({'sign_in_at': place} if auth else {}),
                                          **({'quota_exhausted': True} if quota else {}),
                                          **({'subscription_inactive': True} if lapsed else {})}
        if scope in NO_HOLD or quota or lapsed:
            # Read, and not the provider's doing (or a latch holds it): nothing to hold, and never read again.
            override_store.write(path, doc)
            return None
        entries = doc['entries']
        # Only another model of the same pool held for the same unknown reason widens: a transient blip or a
        # model-only refusal on it says nothing about the account, and a guess about one quota nothing about another.
        others = sorted(v.get('model') for k, v in entries.items()
                        if isinstance(v, dict) and v.get('account') == account and v.get('model') not in (None, model)
                        and v.get('scope') == 'unknown' and _recent(v, at)
                        and (pool is None or _in_held_pool(v, pool)))
        widened = scope == 'unknown' and bool(others)
        wide = scope == 'account' or widened
        held = (pool_key(account, pool['id']) if pool else key(account)) if wide else key(account, model)
        previous = entries.get(held) if isinstance(entries.get(held), dict) else {}
        # A weaker failure or a late receipt cannot overwrite a newer authentication fact.
        observed = _time(previous.get('observed_at'))
        if 'sign_in_at' in previous and observed and (
                observed > at or (not auth and (due_at(previous) or at) > at)):
            override_store.write(path, doc)
            return None
        streak = int(previous.get('streak') or 0) + 1 if _recent(previous, at) else 1
        # Every hold has a retry time; the classifier's own `account` answer lasts the latches' re-probe period.
        retry = at + timedelta(seconds=retry_seconds(streak, wide and scope == 'account'))
        if nxt and nxt > retry and not auth:
            retry = nxt
        entry = {'account': account, 'provider': provider, 'model': None if wide else model,
                 'failure_code': code, 'scope': scope,
                 'scope_source': 'widened' if widened else ('classifier' if scope != 'unknown' else 'unknown_default'),
                 'classifier': {k: meta.get(k) for k in ('source', 'scorer_type', 'provider', 'model', 'reason',
                                                          'fallback_reason') if meta.get(k) and (not auth or k not in ('reason', 'fallback_reason'))},
                 'message': message if not auth else None, 'next': nxt.isoformat() if nxt and not auth else None,
                 'attempts': failure.get('attempts'), 'retrying_since': failure.get('retrying_since'),
                 'observed_at': at.isoformat(), 'streak': streak, 'retry_at': retry.isoformat(),
                 'source': dispatch_id}
        if auth:
            entry['sign_in_at'] = place
        if pool:
            # A pool hold covers the pool; a model hold remembers its pool, so lifting the pool lifts it too.
            entry.update({'pool': pool} if wide else {'pool_id': pool['id']})
        if wide:
            entry['models'] = sorted({*(previous.get('models') or ()), *others, model})
            # The login the hold was taken under: a re-login with another credential lifts it (lift_after_reading).
            credential = None if auth else account_state._latch_context(account)[0]
            if credential:
                entry['credential_key'] = credential
        entries[held] = entry
        # Old dispatch receipts only guard against recording one twice; a week is longer than any watch.
        cutoff = at - timedelta(days=7)
        doc['dispatches'] = {k: v for k, v in doc['dispatches'].items() if (_receipt_time(v) or at) >= cutoff}
        override_store.write(path, doc)
    return entry


def _account_hold_pools(entry, accounts):
    """{pool id: (pool, models)} for an account hold's recorded models once the account has several pools, else None
    (the account still has one pool, or the hold names no model)."""
    pools = {}
    for model in entry.get('models') or ():
        if not isinstance(model, str):
            continue
        pool = resolve_pool({'account': entry.get('account'), 'provider': entry.get('provider'), 'model': model,
                             'launch_model': model}, accounts)
        if pool is None:
            return None
        pools.setdefault(pool['id'], (pool, []))[1].append(model)
    return pools or None


def scope_account_holds(accounts, *, path=None):
    """An account hold taken while its account had a single pool (or before pools were kept) holds only the pools of
    the models it was recorded for once the account has several: a Zen free-usage hold on `opencode` must not keep
    blocking OpenCode Go connected after it. Rewrites such holds into pool holds (account_fleet.load_accounts, which knows
    the accounts), keeping their scope, retry time and login; returns the keys written. A pool hold already recorded
    for the same pool is newer and is kept."""
    if not enabled() or not isinstance(accounts, dict):
        return []
    path = path or store_path()
    if not path.exists():
        return []
    try:
        entries = _read(path)['entries']
    except PermissionError:
        return []
    plans = {k: _account_hold_pools(v, accounts) for k, v in entries.items()
             if _account_hold(v) and 'sign_in_at' not in v and not hold_pool(v) and k == key(v.get('account'))}
    plans = {k: pools for k, pools in plans.items() if pools}
    if not plans:
        return []
    written = []
    with override_store.locked(path):
        doc = _read(path)
        changed = False
        for k, pools in plans.items():
            entry = doc['entries'].get(k)
            # Compare-and-swap: a hold rewritten or recorded again since the read is left for the next pass.
            if not (isinstance(entry, dict) and 'sign_in_at' not in entry and not hold_pool(entry)
                    and entry.get('observed_at') == entries[k].get('observed_at')):
                continue
            doc['entries'].pop(k)
            changed = True
            for pool_id, (pool, models) in sorted(pools.items()):
                held = pool_key(entry['account'], pool_id)
                if held not in doc['entries']:
                    doc['entries'][held] = {**entry, 'pool': pool, 'models': sorted(models), 'scoped_from': k}
                    written.append(held)
        if changed:
            override_store.write(path, doc)
    return written


def active(*, now=None, path=None):
    """Holds still in effect, keyed `account`, `account#pool` or `account/model`. Reading never writes."""
    if not enabled():
        return {}
    now = now or datetime.now(timezone.utc)
    path = path or store_path()
    if not path.exists():
        return {}
    try:
        entries = _read(path)['entries']
    except PermissionError:
        return {}
    return {k: v for k, v in entries.items()
            if isinstance(v, dict) and (due_at(v) or now) > now}


def pool_holds(entries, account):
    """The account's pool holds among `entries`, by key."""
    return {k: v for k, v in sorted((entries or {}).items())
            if isinstance(v, dict) and v.get('account') == account and hold_pool(v)}


def _model_bundle(entry):
    return {'account': entry.get('account'), 'provider': entry.get('provider'), 'model': entry.get('model'),
            'launch_model': entry.get('model')}


def _in_held_pool(entry, pool):
    """Is this hold `pool`'s own, or a model hold of a model in `pool`?"""
    if entry.get('model') is None:
        return (hold_pool(entry) or {}).get('id') == pool.get('id')
    return entry.get('pool_id') == pool.get('id') or in_pool(_model_bundle(entry), pool)


def entry_for(bundle, entries):
    """The hold that keeps this bundle out: its account's, else its pool's, else its model's."""
    if not entries:
        return None
    account = (bundle or {}).get('account')
    if entries.get(key(account)):
        return entries[key(account)]
    pooled = next((v for v in pool_holds(entries, account).values() if in_pool(bundle, hold_pool(v))), None)
    names = (launch_model(bundle), (bundle or {}).get('model'), _legacy_model(bundle))
    return pooled or next((entries[key(account, n)] for n in names if n and entries.get(key(account, n))), None)


def _legacy_model(bundle):
    """The `<model>-<effort>` name an Antigravity bundle was held under before the provider listed its thinking options
    as a separate field (a hold lasts at most hours, so one written by an earlier version still counts until it ends)."""
    harness = (bundle or {}).get('harness') or (bundle or {}).get('provider')
    if harness != 'antigravity-resilient' or not (bundle or {}).get('effort'):
        return None
    import account_fleet
    return account_fleet.agy_cli_model(launch_model(bundle), bundle['effort'])


def retry_text(entry):
    """When the router tries the held key again (`due_at`): every hold ends by itself."""
    due = due_at(entry)
    return f"next retry at {due.isoformat() if due else 'unknown'}"


def sign_in_advice(entry):
    place = entry.get('sign_in_at')
    return f'sign in again in {place} for this account' if place else 'sign in to the configured account again'


def describe(entry):
    if 'sign_in_at' in entry:
        return (f"{AUTH_PREFIX} on account {entry['account']}: {sign_in_advice(entry)}; "
                f"{retry_text(entry)}")
    pool = hold_pool(entry)
    scope = f"quota pool {pool['id']} of the account" if pool else 'account' if _account_hold(entry) else 'model'
    what = 'turn failed' if entry.get('failure_code') == TURN_FAILED_CODE else 'kept retrying without progress'
    return (f"{EXCLUSION_PREFIX} on this {scope}: provider {what} ({entry.get('message') or 'no message'}); "
            f"{retry_text(entry)}")


def reason(bundle, entries):
    """Exclusion text for a held bundle, else None."""
    entry = entry_for(bundle, entries)
    if not entry:
        return None
    return describe(entry)


def auth_reason(account, now=None):
    """The account's inference-auth fact; unlike an ordinary hold it cannot be bypassed by naming a route."""
    entry = active(now=now).get(key(account))
    return describe(entry) if entry and 'sign_in_at' in entry else None


def auth_receipt(dispatch_id, path=None):
    """Safe sign-in advice for an observed failed turn, even if fallback later switches accounts."""
    if not enabled():
        return None
    try:
        entry = _read(path or store_path())['dispatches'].get(dispatch_id)
    except OSError:
        return None
    if isinstance(entry, dict) and 'sign_in_at' in entry:
        return sign_in_advice(entry)
    return None


def warnings(entries, allowed=None):
    """One `plan`/`roll` line per hold. `allowed(account)` skips accounts this host does not use."""
    return [f"{k}: {describe(v)}; excluded from dispatch until then"
            for k, v in sorted((entries or {}).items()) if allowed is None or allowed(v.get('account'))]


def _pool_members(entries, account, pool_id):
    """Keys of `pool_id`'s hold and of the model holds in that pool."""
    pool = hold_pool(entries.get(pool_key(account, pool_id))) or {'id': pool_id}
    return [k for k, v in entries.items() if isinstance(v, dict) and v.get('account') == account
            and _in_held_pool(v, pool)]


def clear(account, model=None, *, include_account=False, launched_at=None, path=None, pool=None, bundle=None):
    """Drop every hold of the account when neither `model` nor `pool` is given; with `pool` (an id), that pool's hold
    and its models' holds; else `model`'s hold only, and with `include_account` (a completed probe) also the account's
    own and the pool hold that covers the model (placed by `bundle` when given). With `launched_at`, only holds
    observed before that launch: a dispatch that began before the hold says nothing about it. Inference-auth holds expire by time only."""
    path = path or store_path()
    if not enabled() or not isinstance(account, str) or not path.exists():
        return False
    launched = _time(launched_at) if launched_at is not None else None
    probe = {**(bundle or {}), 'account': account, 'launch_model': model}

    def wanted(v):
        if model is None or v.get('model') == model:
            return True
        held = hold_pool(v)
        return include_account and v.get('model') is None and (held is None or in_pool(probe, held))
    with override_store.locked(path):
        doc = _read(path)
        members = set(_pool_members(doc['entries'], account, pool)) if pool is not None else None
        keys = [k for k, v in doc['entries'].items() if isinstance(v, dict) and v.get('account') == account
                and 'sign_in_at' not in v
                and (k in members if members is not None else wanted(v))
                and (launched_at is None or (launched and (_time(v.get('observed_at')) or launched) < launched))]
        if not keys:
            return False
        for k in keys:
            doc['entries'].pop(k)
        override_store.write(path, doc)
    return True


def _lifts(entry, last_good, credential_key):
    if not _account_hold(entry) or 'sign_in_at' in entry:
        return False
    held_key = entry.get('credential_key')
    if held_key and credential_key and held_key != credential_key:
        return True
    good, observed = _time(last_good), _time(entry.get('observed_at'))
    return bool(good and observed and good > observed)


def _lifted(entries, account, last_good, credential_key):
    """Keys a reading lifts: every hold of the account when its account hold lifts, else each lifting pool hold with
    its pool's model holds."""
    if _lifts(entries.get(key(account)), last_good, credential_key):
        return [k for k, v in entries.items() if isinstance(v, dict) and v.get('account') == account]
    return sorted({k for pool_hold in pool_holds(entries, account).values()
                   if _lifts(pool_hold, last_good, credential_key)
                   for k in _pool_members(entries, account, hold_pool(pool_hold)['id'])})


def lift_after_reading(account, *, last_good=None, credential_key=None, path=None):
    """Re-login recovery for an account with a usage reader (provider_inventory.discover): a good usage reading newer than
    the account's hold or one of its pool holds, or a credential other than the one that hold was taken under, lifts
    that hold and its model holds (the pool's, for a pool hold). Compare-and-clear: a hold recorded after the read is
    kept. Returns whether anything was lifted."""
    path = path or store_path()
    if not enabled() or not isinstance(account, str) or not path.exists():
        return False
    try:
        if not _lifted(_read(path)['entries'], account, last_good, credential_key):
            return False
    except PermissionError:
        return False
    with override_store.locked(path):
        doc = _read(path)
        lifted = _lifted(doc['entries'], account, last_good, credential_key)
        if not lifted:
            return False
        for k in lifted:
            doc['entries'].pop(k)
        override_store.write(path, doc)
    return True


def ingest(*, classify=None, registry_path=None, notifications=None, path=None, accounts=None):
    """Record every stuck-retry sighting the bridge's watchers wrote that is not recorded yet, so a roll excludes it
    before the registry next observes that dispatch. Returns the entries written."""
    if not enabled():
        return []
    folder = Path(notifications) if notifications else state_dir() / 'paseo-notifications'
    if not folder.is_dir():
        return []
    path = path or store_path()
    seen = _read(path)['dispatches']
    import dispatch_registry
    written = []
    for file in folder.glob('*.json'):
        try:
            receipt = json.loads(file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        terminal = receipt.get('terminal') if isinstance(receipt, dict) else None
        dispatch_id = receipt.get('dispatch_id') if isinstance(receipt, dict) else None
        if not isinstance(terminal, dict) or terminal.get('failure_code') not in FAILURE_CODES or dispatch_id in seen:
            continue
        try:
            row = dispatch_registry.inspect(dispatch_id, registry_path)
        except (ValueError, OSError):
            continue
        if not dispatch_registry.admits_provider_failure(
                row, terminal, receipt=receipt,
                superseded=dispatch_registry.has_later_dispatch(row, registry_path)):
            continue
        if accounts is None:
            try:   # read once for every sighting, to place each failed model in its pool
                import account_fleet
                accounts = account_fleet.load_accounts()
            except Exception:
                accounts = {}
        entry = record(row.get('bundle'), terminal, dispatch_id=dispatch_id, classify=classify, path=path,
                       accounts=accounts, dispatch=row)
        if entry:
            written.append(entry)
    return written


def clear_key(value):
    """Clear `ACCOUNT` (every hold of it), `ACCOUNT#POOL` (that pool's hold and its models') or `ACCOUNT/MODEL` (that
    model's hold only) by hand."""
    head, _, model_name = str(value or '').partition('/')
    account_name, _, pool_id = head.partition(POOL_SEPARATOR)
    if not account_name:
        return False
    if pool_id:
        return clear(account_name, pool=pool_id)
    return clear(account_name, model_name or None)


def clear_latches(account):
    """The account's confirmed quota latch (quota_exhaustion) and plan-inactive latch (account_state), cleared by hand;
    True when either held. Each also ends by itself at its own time."""
    import quota_exhaustion
    import provider_inventory
    key = quota_exhaustion.subscription(account, provider_inventory.current(read_only=True)['accounts']) or account
    quota = quota_exhaustion.ends(key) is not None and quota_exhaustion.clear(key)
    plan = account_state.clear_latch(account)
    return bool(quota or plan)


def clear_command(value):
    """`agentcompass hold --clear VALUE`: a bare ACCOUNT clears every hold of it, its quota and plan latches and its
    models latched as unavailable (model_latch); an `ACCOUNT#POOL` clears that hold only, an `ACCOUNT/MODEL` that model's
    hold and its latch. True when anything held."""
    import model_latch
    held = clear_key(value)
    if value and POOL_SEPARATOR not in value:
        account, _, model = value.partition('/')
        held = model_latch.clear(account, model or None) or held
        if not model:
            held = clear_latches(account) or held
    return held


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog='agentcompass hold', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--clear', metavar='ACCOUNT[#POOL|/MODEL]',
                        help='Clear one held or latched model, one held quota pool, or ACCOUNT for all its holds and its '
                             'quota, plan and model latches. Inference authentication holds expire by time only.')
    args = parser.parse_args(argv)
    if args.clear and not clear_command(args.clear):
        print(f'nothing held for {args.clear}')
    print(json.dumps(_read(store_path())['entries'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
