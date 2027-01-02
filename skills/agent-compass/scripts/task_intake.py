"""The task profile: 11 atomic work kinds, deterministic 4D capability envelope projection, validation, and normalization."""

import math

import account_fleet
import axis_scores
import worker_sessions
from model_resolution import DIRECT_SOURCES, check_model_pin, split_model_effort


WORK_KINDS = (
    'creative_ideation',
    'architecture_reasoning',
    'code_implementation',
    'frontend_ui',
    'code_audit',
    'exploration_forensics',
    'web_research',
    'visual_analysis',
    'text_processing',
    'live_loop',
    'gui_control',
)
SECONDARY_KINDS = ('none',) + WORK_KINDS
GENERIC_CALLER_KINDS = (None, 'code_implementation', 'other_or_mixed')

# Role codes per (creativity, coding, aesthetics, tool_operation) for depth s in {1, 2, 3}:
#   '0'  -> 0           (orthogonal: never introduces cross-axis noise)
#   'B'  -> I[s >= 2]   (baseline t1 cap at s >= 2: filters broken models, zero premium above t1)
#   'S'  -> s - 1       (supporting axis: caps at panel median t2 at s = 3, never opening L3 ceiling)
#   'P'  -> s           (primary bottleneck axis: 1:1 with depth, unlocking L3 ceiling at s = 3)
#   'F2' -> 2           (real-time text/API loop responsiveness floor on tool_operation)
#   'F3' -> 3           (real-time visual GUI control floor on tool_operation: responsiveness + image_recognition)
ROLE_FN = {
    '0': lambda s: 0,
    'B': lambda s: 1 if s >= 2 else 0,
    'S': lambda s: s - 1,
    'P': lambda s: s,
    'F2': lambda s: 2,
    'F3': lambda s: 3,
}
# The role each work kind gives each category: a maintainer declaration (2026-11-17), documented in
# references/work-kinds.md. A design rule, not a measurement.
WORK_KIND_SIGNATURES = {
    'creative_ideation': ('P', '0', 'B', '0'),
    'architecture_reasoning': ('S', 'P', '0', '0'),
    'code_implementation': ('B', 'P', '0', 'B'),
    'frontend_ui': ('B', 'P', 'P', 'B'),
    'code_audit': ('B', 'P', '0', '0'),
    'exploration_forensics': ('S', 'P', '0', 'B'),
    'web_research': ('S', 'B', '0', 'B'),
    'visual_analysis': ('B', 'B', 'P', '0'),
    'text_processing': ('B', '0', 'B', '0'),
    'live_loop': ('0', 'S', '0', 'F2'),
    'gui_control': ('0', 'B', 'S', 'F3'),
}

PROFILE_INTEGERS = {'primary_level': (1, 3), 'secondary_level': (0, 3)}
REQUIRED_BOOL_FLAGS = ('needs_repo_files', 'local_only', 'needs_visual', 'wants_fast')
ACCESS_LEVELS = ('read-only', 'write')
DIFFICULTY_ORDER = ('routine', 'hard', 'coupled', 'frontier')
HOURS_RANGE = (0.05, 24.0)
TASK_COUNTS = ('1', '2', '3', '>3')

WORK_KIND_QUESTION = (
    'Primary observable activity of the assignment (choose the core deliverable; ignore role/receipt boilerplate): '
    'creative_ideation = cross-domain association, de-novo concept/mechanism invention, creative writing, dialogue, open brainstorming; '
    'architecture_reasoning = first-principles system architecture, mathematical/formal proof, rigorous trade-off critique or planning without editing code; '
    'code_implementation = write, fix, refactor, or add or change tests for backend, CLI, library, algorithm, data/experiment script, or config code; '
    'frontend_ui = implement or restyle user-facing UI, web/desktop views, CSS, animations, charts, or interactive components; '
    'code_audit = independent read-only code, PR, diff, branch, security, or release review/audit (even when saving a report file); '
    'exploration_forensics = read-only codebase mapping, log/database/metric forensics, runtime root-cause diagnosis, or executing existing checks or tests to report results without modifying code or tests; '
    'web_research = open-web, literature, vendor, documentation, or multi-source public fact gathering and synthesis; '
    'visual_analysis = static offline inspection of images, photos, screenshots, mockups, OCR, UI layout diffs, or fine-grained visual styling/material classification; '
    'text_processing = bounded rule-based text cleaning, translation, formatting, mechanical extraction, or summarization; '
    'live_loop = low-latency observe-act loop attached to a live external text/API stream (live market, ticket polling, live chat); '
    'gui_control = operate a live desktop, browser, or mobile GUI via screenshots, mouse clicks, and keyboard actions.'
)
PRIMARY_LEVEL_QUESTION = (
    'Depth of the primary work_kind (1..3), based on task complexity rather than prompt length: '
    '1 = routine/localized (small script or config tweak, checklist/runbook, coarse OCR, simple lookup or formatting); '
    '2 = standard module/analysis (implement, fix, or audit a production module with tests, standard UI page/chart or mockup diff, structured research synthesis); '
    '3 = frontier/coupled/fine-grained (cross-module concurrency/protocol architecture, de-novo cross-domain invention, design-led UI system, or fine-grained outfit/material/lighting visual classification).'
)
SECONDARY_KIND_QUESTION = (
    'Optional second distinct work_kind ONLY when a single worker must execute a genuinely composite task spanning two atomic domains '
    '(e.g. code_implementation + creative_ideation for inventing a novel mechanism and coding it, frontend_ui + gui_control for coding UI and clicking through a live browser); '
    'use "none" whenever the task belongs to one primary domain (including normal test running, git/CLI usage, or reading files before coding).'
)
SECONDARY_LEVEL_QUESTION = (
    'Depth of secondary_kind: MUST be 0 when secondary_kind is "none"; otherwise 1..3 rating only the secondary part\'s own depth.'
)
ACCESS_QUESTION = (
    'Whether this brief only reads, inspects, reviews, diagnoses, or returns output without modifying repository files or state '
    '("read-only"), or creates, edits, or deletes repository/workspace files or runs mutating commands ("write"). '
    'code_audit is ALWAYS "read-only" (even when saving a review report file); saving a review or research report via '
    '--output or to an output/_tmp/ path without modifying repository files does not by itself make access "write" (it stays '
    '"read-only"); code_implementation and frontend_ui on a repository\'s files are ALWAYS "write".'
)
# Two facts, answered apart. A copy of the repository on another computer satisfies the first and never the second:
# only local_only keeps work off every runner that has a computer of its own.
NEEDS_REPO_FILES_QUESTION = (
    'True when the task reads, runs, reviews, or changes existing files of the project repository that the brief does not inline '
    '(source, tests, docs, a diff or branch of it). False when all required inputs are inlined in the prompt or fetched from the '
    'public web—even if the brief has a workspace header or names a local output path.'
)
LOCAL_ONLY_QUESTION = (
    'True ONLY when a packaged snapshot of the Git repository(ies) (tracked UTF-8 text files, a single baseline/uncommitted '
    'diff patch, additional read-only Git repositories via --ref-workspace, and any external read-only files listed in '
    'needs.attached_files) on another computer cannot perform the requested work, because it needs this machine\'s: '
    '(1) running processes, daemons, local services (localhost ports), host-only local MCP or session tools unavailable '
    'remotely, desktop GUI, installed apps, or hardware; (2) credentials, signed-in accounts, or network/server access '
    '(e.g. git push/gh with this machine\'s sign-in, ssh, VPS, Perforce, internal/deployment servers); (3) runtime '
    'behaviour specific to the operating system this machine runs (work needing an OS this machine does not run is false); '
    '(4) existing non-Git/Perforce files outside the packaged Git repository(ies) that are NOT listed in '
    'needs.attached_files (including unattached external skill/rule docs), files ignored by git read as inputs (local logs, '
    'caches, databases, state directories, captures), or held-back binary assets that must be directly inspected or '
    'executed; or (5) full multi-branch unpushed .git history/object-store comparisons beyond a single baseline diff. '
    'False when a packaged snapshot elsewhere suffices: editing tracked files, running the repo\'s own tests, reviewing '
    'local uncommitted diffs or a single-baseline diff of an unpushed branch, reading in-repo docs or external reference '
    'files listed in needs.attached_files, or read-only code audits spanning multiple local Git repositories; naming local '
    'absolute/worktree paths or --output / output / _tmp/ report paths (an output path by itself never creates a local_only '
    'dependency; judge local_only by inputs and runtime dependencies); merely naming source files of a GUI/daemon component '
    '(tray/deploy.py) without using the running instance; negated/offline/mock constraints (e.g. do not push, offline mocks '
    'only); or tasks whose inputs are inlined or on the public web.'
)
NEEDS_VISUAL_QUESTION = (
    'True ONLY when completing the task requires directly viewing, inspecting, or understanding visual content (images, photos, '
    'screenshots, design mockups, video frames—whether attached, in the repository, or fetched to compare visually) or operating '
    'a live GUI (always true for visual_analysis and gui_control). '
    'False when completing the task requires no direct visual inspection—including text-only web research about image style '
    'libraries, open datasets, video source URLs, or UI/rendering documentation, as well as pure text/code work.'
)
WANTS_FAST_QUESTION = (
    'True ONLY when the assignment affirmatively requests fast mode, priority service tier, urgent/ASAP turnaround, '
    'or a pre-reset quota sprint (e.g. "pre-reset sprint", "before quota resets", "重置前冲刺") for the task itself, '
    'and does not negate or opt out of fast mode (e.g. "do not use fast mode", "no fast mode", or "not urgent" -> '
    'false). False for action adverbs inside runtime steps (e.g. "click Save immediately when the button appears"), '
    'ordinary mentions of quota/reset without requesting fast execution, or ordinary tasks without an explicit speed/fast request.'
)
TASK_COUNT_QUESTION = (
    'How many independent parallel tasks the brief bundles ("1" when it is a single task, including multi-step sequential workflows '
    'like investigate-fix-test, implement+tests, or review+report; "2", "3", or ">3" ONLY when different workers could produce '
    'separate deliverables in parallel without waiting on one another).'
)

# Integers carry minimum/maximum, never an integer enum: Gemini's protobuf schema rejects integer enums ("enum[0] cannot be empty").
TASK_PROFILE_SCHEMA = {
    'type': 'object',
    'properties': {
        'work_kind': {'type': 'string', 'enum': list(WORK_KINDS), 'description': WORK_KIND_QUESTION},
        'primary_level': {'type': 'integer', 'minimum': PROFILE_INTEGERS['primary_level'][0],
                          'maximum': PROFILE_INTEGERS['primary_level'][1], 'description': PRIMARY_LEVEL_QUESTION},
        'secondary_kind': {'type': 'string', 'enum': list(SECONDARY_KINDS), 'description': SECONDARY_KIND_QUESTION},
        'secondary_level': {'type': 'integer', 'minimum': PROFILE_INTEGERS['secondary_level'][0],
                            'maximum': PROFILE_INTEGERS['secondary_level'][1], 'description': SECONDARY_LEVEL_QUESTION},
        'access': {'type': 'string', 'enum': list(ACCESS_LEVELS), 'description': ACCESS_QUESTION},
        'needs_repo_files': {'type': 'boolean', 'description': NEEDS_REPO_FILES_QUESTION},
        'local_only': {'type': 'boolean', 'description': LOCAL_ONLY_QUESTION},
        'needs_visual': {'type': 'boolean', 'description': NEEDS_VISUAL_QUESTION},
        'wants_fast': {'type': 'boolean', 'description': WANTS_FAST_QUESTION},
        'expected_hours': {'type': 'number', 'minimum': HOURS_RANGE[0], 'maximum': HOURS_RANGE[1], 'description': (
            'Active worker-hours this task needs at an ordinary agent pace (quick check, runbook, or small review = 0.05-0.2; '
            'standard investigation, bug fix, or 1-5 file feature with tests = 0.1-0.35; wide 8+ file refactor or broad survey = '
            '0.15-0.4; multi-stage build or sustained live loop = 0.5-0.8). Estimate work, never money, quota or balances; '
            'brief length and boilerplate add nothing. Use 0.17 when the text gives no basis.')},
        'task_count': {'type': 'string', 'enum': list(TASK_COUNTS), 'description': TASK_COUNT_QUESTION},
    },
    'required': [
        'work_kind', 'primary_level', 'secondary_kind', 'secondary_level',
        'access', 'needs_repo_files', 'local_only', 'needs_visual', 'wants_fast', 'expected_hours', 'task_count',
    ],
}


def project_axis_demand(work_kind, primary_level, secondary_kind='none', secondary_level=0):
    """Project `(work_kind, primary_level, secondary_kind, secondary_level)` onto 4D `axis_demand` via tropical max envelope."""
    if work_kind not in WORK_KIND_SIGNATURES:
        raise ValueError('task.profile.work_kind must be one of ' + ', '.join(WORK_KINDS))
    p_low, p_high = PROFILE_INTEGERS['primary_level']
    if isinstance(primary_level, bool) or not isinstance(primary_level, int) or not p_low <= primary_level <= p_high:
        raise ValueError(f'task.profile.primary_level must be an integer from {p_low} to {p_high}')
    if secondary_kind not in SECONDARY_KINDS:
        raise ValueError('task.profile.secondary_kind must be one of ' + ', '.join(SECONDARY_KINDS))
    s_low, s_high = PROFILE_INTEGERS['secondary_level']
    if isinstance(secondary_level, bool) or not isinstance(secondary_level, int) or not s_low <= secondary_level <= s_high:
        raise ValueError(f'task.profile.secondary_level must be an integer from {s_low} to {s_high}')
    primary = [ROLE_FN[r](primary_level) for r in WORK_KIND_SIGNATURES[work_kind]]
    if secondary_kind != 'none' and secondary_level > 0:
        secondary = [ROLE_FN[r](secondary_level) for r in WORK_KIND_SIGNATURES[secondary_kind]]
        levels = [max(a, b) for a, b in zip(primary, secondary)]
    else:
        levels = primary
    return dict(zip(axis_scores.FIVE_AXES, levels))


def _check_int(raw, name, low, high):
    value = raw.get(name)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'task.profile.{name} must be an integer from {low} to {high}')
    return value


def validate_profile(raw):
    """Validate a task profile and populate deterministic derived fields (`axis_demand`, `needs_gui`, `read_only_review`,
    `multi_task`). A derived field the input already carries is checked against its derivation; an explicit `axis_demand`
    stands as given (a validated profile read back, the simulation grid and the tray's quota probe name a point of the
    demand space directly)."""
    if not isinstance(raw, dict):
        raise ValueError('task.profile must be an object')
    work_kind = raw.get('work_kind')
    if not isinstance(work_kind, str) or work_kind not in WORK_KINDS:
        raise ValueError('task.profile.work_kind must be one of ' + ', '.join(WORK_KINDS))
    primary_level = _check_int(raw, 'primary_level', *PROFILE_INTEGERS['primary_level'])
    secondary_kind = raw.get('secondary_kind')
    if not isinstance(secondary_kind, str) or secondary_kind not in SECONDARY_KINDS:
        raise ValueError('task.profile.secondary_kind must be one of ' + ', '.join(SECONDARY_KINDS))
    secondary_level = _check_int(raw, 'secondary_level', *PROFILE_INTEGERS['secondary_level'])
    if secondary_kind == 'none' and secondary_level != 0:
        raise ValueError("task.profile.secondary_level must be 0 when secondary_kind is 'none'")
    if secondary_kind != 'none' and secondary_level == 0:
        raise ValueError("task.profile.secondary_level must be 1 to 3 when secondary_kind is not 'none'")
    if secondary_kind == work_kind:
        raise ValueError("task.profile.secondary_kind must differ from work_kind (use 'none' for single-domain tasks)")

    profile = {
        'work_kind': work_kind,
        'primary_level': primary_level,
        'secondary_kind': secondary_kind,
        'secondary_level': secondary_level,
    }
    for name in REQUIRED_BOOL_FLAGS:
        if not isinstance(raw.get(name), bool):
            raise ValueError(f'task.profile.{name} must be true or false')
        profile[name] = raw[name]

    kinds_used = (work_kind,) if secondary_kind == 'none' else (work_kind, secondary_kind)
    derived_gui = 'gui_control' in kinds_used
    if 'needs_gui' in raw and raw['needs_gui'] is not None:
        if not isinstance(raw['needs_gui'], bool):
            raise ValueError('task.profile.needs_gui must be true or false')
        if derived_gui and raw['needs_gui'] is False:
            raise ValueError("task.profile.needs_gui false contradicts gui_control")
        profile['needs_gui'] = raw['needs_gui']
    else:
        profile['needs_gui'] = derived_gui

    if profile['needs_gui'] or 'visual_analysis' in kinds_used:
        profile['needs_visual'] = True

    derived_ro = work_kind == 'code_audit'
    if 'read_only_review' in raw and raw['read_only_review'] is not None:
        if not isinstance(raw['read_only_review'], bool):
            raise ValueError('task.profile.read_only_review must be true or false')
        if derived_ro and raw['read_only_review'] is False:
            raise ValueError("task.profile.read_only_review false contradicts work_kind 'code_audit'")
        profile['read_only_review'] = raw['read_only_review']
    else:
        profile['read_only_review'] = derived_ro

    access = raw.get('access')
    if access not in ACCESS_LEVELS:
        raise ValueError('task.profile.access must be one of ' + ', '.join(ACCESS_LEVELS))
    if profile['read_only_review'] is True and access == 'write':
        raise ValueError("task.profile.access 'write' contradicts read_only_review / work_kind 'code_audit'")
    if ((profile['local_only'] or profile['needs_repo_files']) and work_kind in ('code_implementation', 'frontend_ui')
            and access == 'read-only'):
        raise ValueError(f"task.profile.access 'read-only' contradicts {work_kind!r} on this machine or on a repository's files")
    profile['access'] = access

    hours = raw.get('expected_hours')
    if hours is not None:
        try:
            finite = not isinstance(hours, bool) and isinstance(hours, (int, float)) and math.isfinite(hours)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError('task.profile.expected_hours must be a finite number')
        profile['expected_hours'] = round(min(max(float(hours), HOURS_RANGE[0]), HOURS_RANGE[1]), 2)

    reason = raw.get('reason')
    if isinstance(reason, str) and reason.strip():
        profile['reason'] = reason.strip()[:300].rstrip()

    profile['task_count'] = task_count_bucket(raw.get('task_count'))
    derived_multi = profile['task_count'] != '1'
    if 'multi_task' in raw and raw['multi_task'] is not None:
        if not isinstance(raw['multi_task'], bool):
            raise ValueError('task.profile.multi_task must be true or false')
        if raw['multi_task'] != derived_multi:
            raise ValueError(f"task.profile.multi_task {str(raw['multi_task']).lower()} contradicts "
                             f"task.profile.task_count {profile['task_count']!r}")
    profile['multi_task'] = derived_multi

    if 'axis_demand' in raw and raw['axis_demand'] is not None:
        profile['axis_demand'] = axis_scores.validate_axis_demand(raw['axis_demand'])
    else:
        profile['axis_demand'] = project_axis_demand(work_kind, primary_level, secondary_kind, secondary_level)
    return profile


class InvalidCallerProfile(ValueError):
    """A profile the caller wrote failed validation; the classifier's own failures retry or block instead."""


def validate_caller_profile(raw):
    try:
        return validate_profile(raw)
    except ValueError as exc:
        raise InvalidCallerProfile(f'invalid_caller_profile: {exc}') from None


def task_count_bucket(value):
    """The schema's task-count band for a band or a positive whole number; anything else is an invalid profile."""
    if isinstance(value, str) and value in TASK_COUNTS:
        return value
    whole = value if isinstance(value, int) and not isinstance(value, bool) else (
        int(value) if isinstance(value, float) and value.is_integer() else None)
    if whole is not None and whole >= 1:
        return TASK_COUNTS[min(whole, 4) - 1]
    raise ValueError('task.profile.task_count must be one of ' + ', '.join(TASK_COUNTS) + ' or a positive whole number')


def profile_difficulty(profile, policy):
    """Display label for a profile's primary_level, from the policy's `profile.difficulty_by_level` (nothing scores or
    gates on it)."""
    lvl = profile['primary_level']
    if lvl == 3 and (
        profile.get('work_kind') in ('architecture_reasoning', 'creative_ideation')
        or profile.get('secondary_level') == 3
    ):
        return 'frontier'
    return policy['profile']['difficulty_by_level'][str(lvl)]


def named_route(profile):
    """A classifier route other than the unmatched bucket. None when the profile did not name one."""
    if not isinstance(profile, dict):
        return None
    named = profile.get('work_kind')
    if named in WORK_KINDS:
        return named
    return None


def profile_kind(profile):
    """The route a profile names (`work_kind`); a profile that names none is `gui_control` when it needs a GUI, else the
    unmatched bucket."""
    named = named_route(profile)
    if named:
        return named
    if isinstance(profile, dict) and profile.get('needs_gui'):
        return 'gui_control'
    return 'other_or_mixed'


def task_kind(task, capabilities):
    """The route plan() uses: the profile's work_kind when caller left work_kind unset or repeated it, else caller's valid route, else other_or_mixed."""
    routes = capabilities['routes']
    if not isinstance(task, dict):
        return 'other_or_mixed'
    prof = task.get('profile') if isinstance(task.get('profile'), dict) else None
    caller = task.get('work_kind')
    named = named_route(prof)
    if named in routes and (caller is None or caller == named):
        return named
    if prof and prof.get('needs_gui') and caller in GENERIC_CALLER_KINDS and named is None:
        return 'gui_control'
    if caller in routes:
        return task['work_kind']
    if not task.get('work_kind') and prof is not None:
        try:
            kind = profile_kind(validate_profile(prof))
        except ValueError:
            return 'other_or_mixed'
        return kind if kind in routes else 'other_or_mixed'
    return 'other_or_mixed'


def _flag_present(mapping, key):
    return isinstance(mapping, dict) and key in mapping and mapping.get(key) is not None


def resolve_modality_needs(needs, profile, implies):
    """Resolve visual and local_only.

    An explicit caller true or false wins, including false. A profile value fills a flag the caller
    left unset (a missing profile key stays unset). Route implies fill only what both left unset.
    needs_gui still forces visual unless the caller explicitly set visual=false.
    """
    needs = needs if isinstance(needs, dict) else {}
    profile = profile if isinstance(profile, dict) else None
    implies = implies if isinstance(implies, dict) else {}
    if _flag_present(needs, 'visual'):
        visual = bool(needs.get('visual'))
    elif profile is not None and (_flag_present(profile, 'needs_visual') or _flag_present(profile, 'needs_gui')):
        visual = bool(profile.get('needs_visual') or profile.get('needs_gui'))
    else:
        visual = bool(implies.get('visual'))
    if profile is not None and profile.get('needs_gui') and not _flag_present(needs, 'visual'):
        visual = True
    if _flag_present(needs, 'local_only'):
        local_only = bool(needs.get('local_only'))
    elif profile is not None and _flag_present(profile, 'local_only'):
        local_only = bool(profile.get('local_only'))
    else:
        local_only = bool(implies.get('local_only'))
    return {'visual': visual, 'local_only': local_only}


def _dot_accepts_visual(accounts=None, *, named=False):
    """Whether Dot can take visual work, using the same harness and public `image_input` status as `candidate_eval`."""
    if not account_fleet.harness_accepts_visual('dot', 'dot'):
        return False
    img_status = (axis_scores.model_image_input('dot', accounts=accounts) or {}).get('status')
    if img_status == 'yes':
        return True
    if img_status == 'no':
        return False
    # Mode B (`missing` / uncited): excluded from automatic routing; still reachable when explicitly named.
    return bool(named)


def dot_may_take(kind, needs, capabilities, profile=None, accounts=None, *, named=False):
    """Whether Dot is a candidate. It has its own computer and several ways to receive data and return files, so every
    route admits it except work the caller or classifier marks needs.local_only (it must run on this machine), or
    visual work when Dot's harness or effective `image_input` modality rejects it (matching `candidate_eval`, including
    mode B on missing modality unless Dot is explicitly named). Explicit false is kept. Route implies fill a flag only
    when the caller and the profile left it unset."""
    route = capabilities['routes'].get(kind) or {}
    resolved = resolve_modality_needs(needs, profile, route.get('implies') or {})
    if resolved.get('local_only'):
        return False
    needs_image = bool(resolved.get('visual'))
    if not needs_image and isinstance(profile, dict):
        demand = profile.get('axis_demand') if isinstance(profile.get('axis_demand'), dict) else None
        if demand is not None and (demand.get('tool_operation') or 0) >= axis_scores.IMAGE_INPUT_LEVEL:
            needs_image = True
    if needs_image and not _dot_accepts_visual(accounts, named=named):
        return False
    return True


def named_pin(constraints, task, accounts):
    """(model the user named, effort the user named) from the constraints or the pinned_* request fields.

    The effort comes from its own field, else from the name (`model:effort`). A name that only a family guess could
    place stays itself: naming gemini-2.5-pro never launches the flagship the family folds to."""
    effort = constraints.get('effort') or task.get('pinned_effort')
    effort = effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
    has_c_model = 'model' in constraints and constraints.get('model') not in (None, '')
    has_p_model = 'pinned_model' in task and task.get('pinned_model') not in (None, '')
    if not has_c_model and not has_p_model:
        bundle = constraints.get('bundle')
        if bundle not in (None, ''):
            return check_model_pin(bundle, 'constraints.bundle'), effort
        return None, effort
    field = 'constraints.model' if has_c_model else 'pinned_model'
    raw = check_model_pin(constraints['model'] if has_c_model else task['pinned_model'], field)
    pool = (account_fleet.pin_pool(accounts)
            if isinstance(accounts, dict) and isinstance(accounts.get('accounts'), dict) else ())
    as_read = account_fleet.effective_pin(raw, pool, accounts) if pool else raw
    resolved = account_fleet.resolve_model(as_read, accounts)
    name = resolved['key'] if resolved['source'] in DIRECT_SOURCES else split_model_effort(as_read)[0]
    return name, effort or resolved['effort']


# Route fields: what AgentCompass sets for itself on the task it plans, from a decision it recorded. They reach
# `normalize_task` only through its `route` argument (allocator.plan(route=...)), never from a caller's task, since each
# changes what may launch without the decision that authorizes it:
# - pinned_bundle: the bundle a recorded user_override launches (dispatch_registry.prepare);
# - user_named_bundle: the bundle the user's naming or an explicit resume launches, which the two routing preferences do
#   not govern (candidate_eval: OUT_OF_AUTOMATIC_ROUTING, UNCHECKED);
# - unclassified: a named launch with no classifier answer, planned from --hours (route_judge.classify_pinned);
# - force_fast: a named fast route (route_judge.record_constraint, prepare).
ROUTE_FIELDS = ('pinned_bundle', 'user_named_bundle', 'unclassified', 'force_fast')
# Keys a caller's task may not carry at all: the route fields, the state the allocator itself derives on the planned task
# (`metered_fallback`, `worker`, `constraint_raw_model`; a caller names its worker in chain.worker and its pin in
# constraints/pinned_*), the rows a record keeps for a listed model, and `include_unverified`, which would lift the
# launch-evidence check (`verified` is discovery's fact).
NOT_CALLER_INPUT = (*ROUTE_FIELDS, 'metered_fallback', 'worker', 'listed_rows', 'include_unverified', 'constraint_raw_model')


def router_fields(task):
    """The fields of `task` only AgentCompass sets (NOT_CALLER_INPUT, and `needs.force_fast`), by name."""
    task = task if isinstance(task, dict) else {}
    needs = task.get('needs') if isinstance(task.get('needs'), dict) else {}
    return [k for k in NOT_CALLER_INPUT if k in task] + [f'needs.{k}' for k in ('force_fast',) if k in needs]


ROLL_READ_NEEDS = ('local_only_by', 'workspace')


def own_local_only_mark(task):
    """A caller's document (plan --input) that marks local-only marks it as the caller, whatever its local_only_by says:
    the tokens that name a flag are set only by the code that read the flag (roll.build_task), the classifier's by
    route_judge.plan_stage. The same holds for `needs.workspace`: what git says of a workspace is read by roll
    (workspace_transfer.read), never taken from a document."""
    needs = task.get('needs') if isinstance(task.get('needs'), dict) else None
    if not needs or not any(k in needs for k in ROLL_READ_NEEDS):
        return task
    return {**task, 'needs': {k: v for k, v in needs.items() if k not in ROLL_READ_NEEDS}}


def check_caller_task(task, *, allow_access_override=False):
    """Refuse a caller's task that carries a field only AgentCompass sets (router_fields), by name; never drop it.
    Called where a caller's task enters (route_judge: plan --input, record), not on a task AgentCompass stored: a stored
    decision in an earlier version's shape is dispatch_registry.earlier_version's. `allow_access_override` is True only
    for trusted `roll --access write` paths that set `needs.read_only_review=False`."""
    task = task if isinstance(task, dict) else {}
    needs = task.get('needs') if isinstance(task.get('needs'), dict) else {}
    by = needs.get('local_only_by')
    if by is not None and by not in LOCAL_ONLY_BY:
        raise ValueError(f"invalid_task_input: needs.local_only_by is {by!r}; it is one of {', '.join(LOCAL_ONLY_BY)}, "
                         'set by AgentCompass where it reads the flag (or the classifier); leave it out of a task you write.')
    if 'cwd_unread' in task:
        # roll.build_task's mark of a resumed worker whose directory it could not read; it lifts an account's cwd_regex
        # (candidate_eval). The task AgentCompass stores keeps it, so it is not a router field (earlier_version).
        raise ValueError('invalid_task_input: cwd_unread is set only by roll for a worker it resumes; leave it out of a '
                         'task you write and give the directory the worker runs in as cwd.')
    if 'read_only_review' in task:
        # Kept out of NOT_CALLER_INPUT because stored decisions written by roll --access write carry needs.read_only_review.
        raise ValueError('invalid_task_input: read_only_review is set by AgentCompass from the classifier or --access '
                         'write, never by a caller task document. Remove read_only_review; pass --access write on roll '
                         'if this task writes.')
    if 'read_only_review' in needs and not (allow_access_override and needs['read_only_review'] is False):
        raise ValueError('invalid_task_input: needs.read_only_review is set by AgentCompass from --access write, never '
                         'by a caller task document. Remove needs.read_only_review; pass --access write on roll if '
                         'this task writes.')
    found = router_fields(task)
    if found:
        raise ValueError(
            f"invalid_task_input: {', '.join(found)} {'is' if len(found) == 1 else 'are'} set by AgentCompass itself, "
            "never by the caller's task. Remove it; to launch a route the user named, use --provider/--account/--model "
            "with the user's words in --basis.")
    return task


COUPLINGS = ('low', 'medium', 'high')       # chain.coupling; high is a related task that continues its worker
# The inputs that mark work local-only (`needs.local_only_by`, written where each sets `needs.local_only`: roll.build_task,
# route_judge.plan_stage), in the words the exclusion of a remote runner says them (candidate_eval). A fixed set, never the
# reason's text: the plan reads no free text of the task. Unset: the caller's own needs.local_only. `--workspace` is not
# among them: it says where the work is, and a remote runner takes it or not by workspace_transfer.transfer.
LOCAL_ONLY_BY = {'--local-only': 'the parent marked this work local-only (--local-only)',
                 'classifier': 'the classifier judged this work local-only (its profile)'}


def normalize_task(raw, policy, capabilities, accounts, route=None):
    """`raw` is the task to plan: a caller's, checked where it entered (check_caller_task), or one a decision stored;
    a route field in it is never read. `route` holds the route fields AgentCompass passes for a decision it recorded
    (ROUTE_FIELDS)."""
    task = dict(raw or {})
    route = dict(route or {})
    unknown = sorted(set(route) - set(ROUTE_FIELDS))
    if unknown:
        raise ValueError(f"route fields must be among {', '.join(ROUTE_FIELDS)}, not {', '.join(unknown)}")
    profile = validate_caller_profile(task['profile']) if task.get('profile') is not None else None
    needs = dict(task.get('needs')) if isinstance(task.get('needs'), dict) else {}
    if not _flag_present(needs, 'gui') and _flag_present(task, 'needs_gui'):
        needs['gui'] = bool(task['needs_gui'])
    if not _flag_present(needs, 'visual') and _flag_present(task, 'needs_visual'):
        needs['visual'] = bool(task['needs_visual'])
    if not _flag_present(needs, 'local_only') and _flag_present(task, 'local_only'):
        needs['local_only'] = bool(task['local_only'])
    if _flag_present(needs, 'fast'):
        wants_fast = bool(needs['fast'])
    elif _flag_present(task, 'fast'):
        wants_fast = bool(task['fast'])
    elif _flag_present(task, 'wants_fast'):
        wants_fast = bool(task['wants_fast'])
    elif profile is not None and 'wants_fast' in profile:
        wants_fast = bool(profile['wants_fast'])
    else:
        wants_fast = False
    if _flag_present(needs, 'read_only_review'):
        read_only_review = bool(needs['read_only_review'])
    elif _flag_present(task, 'read_only_review'):
        read_only_review = bool(task['read_only_review'])
    elif profile is not None and 'read_only_review' in profile:
        read_only_review = bool(profile['read_only_review'])
    else:
        read_only_review = False
    if profile is not None:
        profile = {
            **profile,
            'wants_fast': wants_fast,
            'read_only_review': read_only_review,
        }
    # A named route launched without a classifier answer (route_judge.classify_pinned, only with --hours) carries the
    # reason instead of a profile: no work kind, no difficulty and no category demand are known, and none is made up.
    unclassified = route.get('unclassified') if profile is None and isinstance(route.get('unclassified'), str) else None
    if profile is None and not unclassified:
        raise ValueError('task.profile is required: the classifier always produces it, with its axis_demand')
    if unclassified:
        kind = derived = difficulty = None
        source = 'unclassified'
    else:
        kind = task_kind({**task, 'profile': profile}, capabilities)
        derived = profile_difficulty(profile, policy)
        difficulty = task.get('difficulty') or derived
        source = 'caller' if task.get('difficulty') else 'profile'
        if difficulty not in DIFFICULTY_ORDER:
            raise ValueError('difficulty must be one of ' + ', '.join(DIFFICULTY_ORDER))
    chain = task.get('chain') if isinstance(task.get('chain'), dict) else {}
    coupling = chain.get('coupling') or 'low'
    if coupling not in COUPLINGS:
        raise ValueError('chain.coupling must be low, medium or high')
    if not (task.get('expected_hours') or (profile or {}).get('expected_hours')):
        raise ValueError('expected_hours is required: the caller gives it (--hours) or the classifier estimates it in task.profile')
    hours = float(task.get('expected_hours') or profile['expected_hours'])
    constraints = task.get('constraints') if isinstance(task.get('constraints'), dict) else {}
    raw_pin_model = constraints.get('model') or task.get('pinned_model')
    constraint_raw_model = raw_pin_model.strip() if isinstance(raw_pin_model, str) and raw_pin_model.strip() else None
    constraint_model, constraint_effort = named_pin(constraints, task, accounts)
    implies = (capabilities['routes'][kind].get('implies') or {}) if kind else {}
    # Caller false stands. The profile fills an unset flag. Route implies fill only what both left unset.
    needs.update(resolve_modality_needs(needs, profile, implies))
    worker = dict(chain['worker']) if isinstance(chain.get('worker'), dict) else None
    if worker and worker.get('agent_id'):
        hist = worker_sessions.session_state(worker['agent_id'])
        for k, v in hist.items():
            if k in ('compactions', 'compacted_tokens', 'historical_context_tokens') and isinstance(v, (int, float)):
                worker[k] = max(worker.get(k) or 0, v)
            else:
                worker.setdefault(k, v)
    if _flag_present(needs, 'gui'):
        needs_gui = bool(needs['gui'])
    elif _flag_present(task, 'needs_gui'):
        needs_gui = bool(task['needs_gui'])
    elif profile is not None and _flag_present(profile, 'needs_gui'):
        needs_gui = bool(profile['needs_gui'])
    else:
        needs_gui = bool(kind == 'gui_control')
    return {'kind': kind, 'difficulty': difficulty, 'difficulty_source': source, 'hours': hours,
            'profile': profile, 'profile_difficulty': derived, 'unclassified': unclassified,
            'needs_gui': needs_gui,
            'wants_fast': wants_fast,
            'read_only_review': read_only_review,
            'force_fast': bool(route.get('force_fast')),
            'disable_fast': bool(task.get('disable_fast') or needs.get('disable_fast')),
            'pinned_bundle': route.get('pinned_bundle'), 'user_named_bundle': route.get('user_named_bundle'),
            'chain_hours': float(chain.get('total_hours') or hours), 'coupling': coupling, 'worker': worker,
            'handoff_ready': bool(chain.get('handoff_ready')), 'needs_visual': needs['visual'],
            'local_only': bool(needs.get('local_only')),
            # Which input marked the work local (LOCAL_ONLY_BY): the exclusion of a remote runner says it.
            'local_only_by': needs.get('local_only_by') if needs.get('local_only_by') in LOCAL_ONLY_BY else None,
            # The classifier's other fact (NEEDS_REPO_FILES_QUESTION): a runner on a computer of its own has the
            # repository's files only through a transfer of a named --workspace or files the parent sent.
            'needs_repo_files': bool(profile and profile.get('needs_repo_files')),
            'file_transfer': bool(needs.get('file_transfer')), 'outbound_ok': needs.get('outbound_ok'),
            # What git says of the --workspace the work is on (roll.build_task): a remote runner's candidacy reads it.
            'workspace': needs.get('workspace') if isinstance(needs.get('workspace'), dict) else None,
            'constraint_bundle': constraints.get('bundle') if isinstance(constraints.get('bundle'), str) else None,
            'constraint_raw_model': constraint_raw_model,
            'constraint_model': constraint_model, 'constraint_effort': constraint_effort,
            'metered_ok': bool(task.get('metered_ok')),
            'can_wait_hours': float(task.get('can_wait_hours') or 0), 'chain_id': chain.get('id'),
            'cwd': task.get('cwd'), 'cwd_unread': bool(task.get('cwd_unread')),
            # The host the parent runs on (roll): a candidate it cannot launch is excluded (host_herdr.cannot_run).
            'parent_host': task.get('parent_host')}
