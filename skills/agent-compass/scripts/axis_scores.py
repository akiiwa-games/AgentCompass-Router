"""Four-category (five-axis) scoring: model score data, the account overlay, demand, targets and fit."""

import copy
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import account_state
import quota_exhaustion
import model_resolution
import provider_inventory
import public_data
import reference_provenance
import user_scores
import reference_overrides
import account_fleet


# --- Scoring: the four category scores and the quota economy (the only scoring) -----------------------------------------
# Model data comes from references/five-axis-scores.json (calibration/five_axis.py, cited public sources only). The four
# categories (user, 2026-11-11; unified 2026-11-17): creativity, coding, aesthetics, tool_operation. Every board is read as
# a panel standard score: z = (x - x_anchor) / sd_panel, the anchor (Opus 5.5) at High is 0 and one unit is one panel
# standard deviation; parallel boards of one facet are linked and averaged, the facets of a category combine by `min`, and a
# facet a model lacks is estimated (same-series sibling, else the fit on the arena.ai Overall tier) and marked estimated.
# - A task demands levels 0..3 on the four categories (`axis_demand`, projected deterministically in `task_intake` from the
#   classifier's `work_kind`, `primary_level`, `secondary_kind`, and `secondary_level`) and nothing else scores or gates on
#   quality: no scalar tier, no route preference or restriction lists, no harness quality factors, no difficulty floors, no
#   free-usage bonus.
# - Targets come from the panel (five-axis-scores.json `anchor.targets`): level 1 the panel's weakest, level 2 its median,
#   level 3 its maximum (owner 2026-11-18; the anchor is the origin of z, not a level). `aesthetics` and `tool_operation` ask per facet (`LEVEL_FACETS`): `aesthetics` asks `design` at
#   level 1 and `min(design, image_recognition)` at levels 2 and 3 (sharing `tool_operation.image_recognition`);
#   `tool_operation` asks nothing at level 1, `responsiveness` at level 2, and `min(responsiveness, image_recognition)` at
#   level 3, never less of a facet than the level below. Each level-3 row also carries its `ceiling`, the best measured
#   High value among the catalogued models (owner, 2026-11-13).
# - Fit (five_axis_fit) = sum_a w_a x (min(z_a, c_a) - t1_a) / sum_a w_a over the demanded categories, w_a the demand
#   level, t1_a the level-1 target (the panel's weakest) and c_a the cap: the level's target at levels 1 and 2, the
#   ceiling at level 3. It is in panel standard deviations: 0 is the panel's weakest model on every demanded category,
#   routine levels give no credit above their target, and the hardest level keeps rewarding ability up to the best
#   measured model. A candidate below the panel's weakest scores below 0. The economy reads the same fit, and 0 is
#   its total loss.
# - Continuity: continuing a related worker (coupling high, the same bundle) is worth one demand level, the largest
#   positive t3 - t2 among the task's highest-demand categories (else 0); the context rotation cap (worker_worn) stands.
# - Missing data (rule B): a demanded category with no data at all, or no cited usd on a billed account, leaves
#   automatic routing; a named model still runs, with the data error as a warning.
# - Plan capacity is the cited figure of the capacity ladder (community, time-to-exhaust, vendor multiplier), priced at
#   the merged usd scale; a window with an empty ladder is a data error that still prices scarcity from its live
#   percentage and reset time.
# - Economy: every long window charges the candidate's burn (usd over the window's capacity) times the window's quota
#   price (FiveAxisEconomy), counted in hours of the window's reference model.
FIVE_AXES = ('creativity', 'coding', 'aesthetics', 'tool_operation')
FIVE_AXIS_DEFAULTS = {
    # fit and continuity are both in panel standard deviations: one unit each, not a hand-set trade-off
    'weights': {'fit': 1.0, 'continuity': 1.0},
    'demanded_level': 1,         # rule B: a category demanded at this level or above must have data
}
# Per-level facets (`calibration/five_axis.LEVEL_FACETS`): aesthetics L1 asks design, L2/L3 ask min(design, image_recognition);
# tool_operation L1 imposes no ability requirement, L2 asks responsiveness, L3 asks min(responsiveness, image_recognition).
AESTHETICS_LEVEL_FACETS = {1: ('design',), 2: ('design', 'image_recognition'), 3: ('design', 'image_recognition')}
TOOL_LEVEL_FACETS = {1: (), 2: ('responsiveness',), 3: ('responsiveness', 'image_recognition')}
LEVEL_FACETS = {'aesthetics': AESTHETICS_LEVEL_FACETS, 'tool_operation': TOOL_LEVEL_FACETS}
FACET_CATEGORY = {
    'design': 'aesthetics',
    'responsiveness': 'tool_operation',
    'image_recognition': 'tool_operation',
}
IMAGE_INPUT_LEVEL = 3           # tool_operation at this level must read images: a text-only model leaves the task


def five_axis_config(policy):
    raw = (policy or {}).get('five_axis')
    raw = raw if isinstance(raw, dict) else {}
    return {**FIVE_AXIS_DEFAULTS, **raw, 'weights': {**FIVE_AXIS_DEFAULTS['weights'], **(raw.get('weights') or {})}}


def load_five_axis(path=None):
    """five-axis-scores.json: the file at ``path``, else that of the reference set this process holds."""
    if path is not None:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    return public_data.document(account_fleet.REFERENCES / 'five-axis-scores.json')


def model_image_input(model, accounts=None, data=None):
    """Effective `image_input` modality fact for `model`, from the same source as `five_axis_overlay` / `candidate_eval`.

    Reads `models[model].five_axis.image_input` when `accounts` has already been overlaid; otherwise reads
    `five-axis-scores.json` (honoring `accounts.scoring.five_axis.path` when present). Returns `{'status': 'missing'}`
    when the model or its modality fact is absent."""
    if isinstance(accounts, dict):
        spec = (accounts.get('models') or {}).get(model)
        if isinstance(spec, dict) and isinstance(spec.get('five_axis'), dict):
            return spec['five_axis'].get('image_input') or {'status': 'missing'}
    cfg_path = five_axis_config(accounts.get('scoring') if isinstance(accounts, dict) else None).get('path')
    doc = data if data is not None else load_five_axis(cfg_path)
    row = (doc.get('models') or {}).get(model)
    return (row or {}).get('image_input') or {'status': 'missing'}


FIVE_AXIS_SCHEMA = 'agent-compass.five-axis-scores/12'


def require_current_schema(data):
    """Fail fast on a five-axis-scores.json of another schema than the one this code reads. Schema /6 changed what level 3
    means (the panel maximum, no longer the anchor), so an older file would be read with the wrong scale; schema /7 adds a
    value at every effort and the `effort_steps` table manual scores fill from; /8 adds `minimal` and `size_steps`; /9 adds
    `ultra`, the declared `effort_readings` and size steps per pair; /10 adds `none`. A shipped file always matches its code, so there is no
    reader for the older one."""
    schema = data.get('schema')
    if schema != FIVE_AXIS_SCHEMA:
        raise ValueError(
            f'five-axis-scores.json has schema {schema!r}; this code reads {FIVE_AXIS_SCHEMA} (level 3 is the panel maximum '
            'there). Update AgentCompass or restore the reference set for this checkout.')


def validate_axis_demand(raw):
    if not isinstance(raw, dict) or set(raw) != set(FIVE_AXES):
        raise ValueError('task.profile.axis_demand must give exactly ' + ', '.join(FIVE_AXES))
    out = {}
    for axis in FIVE_AXES:
        value = raw[axis]
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
            raise ValueError(f'task.profile.axis_demand.{axis} must be an integer from 0 to 3')
        out[axis] = value
    return out


def opencode_list_prices(models_table):
    """{name or alias: (table name, cited list price row)} for models whose public data carries an input and output list
    price in USD per million tokens (`five_axis.list_price`, from the data's `price`: AA first, OpenRouter second)."""
    prices = {}
    for name, info in (models_table or {}).items():
        price = ((info or {}).get('five_axis') or {}).get('list_price') if isinstance(info, dict) else None
        value = (price or {}).get('value') if isinstance(price, dict) else None
        if isinstance(value, dict) and all(isinstance(value.get(k), (int, float)) and not isinstance(value.get(k), bool)
                                           for k in ('input', 'output')):
            for key in (name, *(info.get('aliases') or ())):
                prices[str(key)] = (name, price)
    return prices


def opencode_token_usd(price, tok_in, tok_out, tok_cache_read, tok_cache_write):
    """List-price dollars of one model's tokens: input and cache writes at the input price, cache reads at the cited
    cache-read price (0 when the data has none: a lower bound), output (with reasoning) at the output price."""
    value = price['value']
    return (float(tok_in or 0) * value['input'] + float(tok_cache_write or 0) * value['input']
            + float(tok_cache_read or 0) * float(value.get('cache_read') or 0.0)
            + float(tok_out or 0) * value['output']) / 1e6


def opencode_db_path():
    """OpenCode's own local database: `OPENCODE_DB_PATH`, else its default place under the home directory."""
    return Path(os.environ.get('OPENCODE_DB_PATH') or (Path.home() / '.local' / 'share' / 'opencode' / 'opencode.db'))


def opencode_failure_reset(message, at, *, cut_at=None, read_local_db=True):
    """The reset OpenCode gave as data for a failed turn whose error text is `message`, as an aware datetime, else None.

    OpenCode keeps a failed turn's error object in its session store (`session_message.data.error`, read 2026-11-24 from
    opencode v2.2.6): {type, message, status, response, retryAfterMs}. Paseo's turn failure keeps only `message`
    (@getpaseo/server opencode/v2/turns.js, `finish`), so the router reads the field here: the newest row stamped no
    later than a minute after `at` whose error text is `message` (a text cut at `cut_at` characters matches as a prefix) and
    whose `retryAfterMs` is a positive number gives its stamp plus that delay. The caller bounds it like any stated reset
    (quota_exhaustion.record), so a row of an earlier failure, whose reset has passed, gives nothing."""
    import sqlite3
    text = message.strip() if isinstance(message, str) else ''
    db_path = opencode_db_path() if read_local_db else None
    if not text or at is None or db_path is None or not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT time_created, data FROM session_message WHERE time_created <= ? AND data LIKE '%retryAfterMs%' "
                "ORDER BY time_created DESC LIMIT 200", (int((at + timedelta(minutes=1)).timestamp() * 1000),)).fetchall()
        finally:
            conn.close()
    except Exception:
        return None
    for stamp, raw in rows:
        try:
            error = json.loads(raw).get('error')
        except (TypeError, ValueError, AttributeError):
            continue
        said = error.get('message') if isinstance(error, dict) else None
        delay = error.get('retryAfterMs') if isinstance(error, dict) else None
        said = said.strip() if isinstance(said, str) else None
        if (said is not None and (said == text or bool(cut_at) and len(text) >= cut_at and said.startswith(text))
                and isinstance(stamp, (int, float))
                and isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay > 0):
            return datetime.fromtimestamp((stamp + delay) / 1000, timezone.utc)
    return None


def opencode_local_spend(models_table, discovery=None, *, read_local_db=True, since=None, until=None):
    """(spend, unpriced, unreadable): lower-bound USD per model from local `opencode.db` token counts at the model's public list
    price, and the sorted ids of models with tokens but no list price in the data (round 12 S6). A model id matches a
    table name or alias exactly; there is no prefix guessing and no invented price, so a model without a cited price is
    a surfaced gap (mode B), never a $0 or a borrowed rate. When `read_local_db=False` (fresh/public evaluation),
    no machine-local `opencode.db` is read.

    `since` / `until` (aware datetimes) bound the read by time: only messages the database stamps (`time_created`, ms)
    at or after `since` and before `until`. Discovery's token totals carry no time, so a bounded read is the database's
    alone.

    Only an absent opencode.db is zero spend. A database that cannot be read (locked, corrupt, or not in the shape read
    here: sqlite3.Error, OSError) is a read failure, returned as `unreadable` (its error, else None), never 0 spend
    silently; what was read is still a lower bound (review round 3 S1)."""
    import sqlite3
    prices = opencode_list_prices(models_table)
    readings = []       # (source, model id, input, output + reasoning, cache read, cache write)
    bounded = since is not None or until is not None
    disc_models = {} if bounded else (
        (((discovery or {}).get('accounts') or {}).get('opencode') or {}).get('usage', {}).get('models') or {})
    for model_id, m_row in disc_models.items():
        if isinstance(m_row, dict):
            readings.append(('discovery', model_id, m_row.get('input'),
                             float(m_row.get('output') or 0) + float(m_row.get('reasoning') or 0),
                             m_row.get('cache_read'), m_row.get('cache_write')))
    db_path = opencode_db_path() if read_local_db else None
    unreadable = None
    if db_path is not None and db_path.exists():
        try:
            conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=1.0)
            try:
                rows = conn.execute(
                    "SELECT json_extract(data, '$.modelID'), "
                    "SUM(COALESCE(json_extract(data, '$.tokens.input'), 0)), "
                    "SUM(COALESCE(json_extract(data, '$.tokens.output'), 0) + COALESCE(json_extract(data, '$.tokens.reasoning'), 0)), "
                    "SUM(COALESCE(json_extract(data, '$.tokens.cache.read'), 0)), "
                    "SUM(COALESCE(json_extract(data, '$.tokens.cache.write'), 0)) "
                    "FROM message WHERE json_extract(data, '$.role') = 'assistant' "
                    + ("AND time_created >= ? AND time_created < ? " if bounded else "")
                    + "GROUP BY json_extract(data, '$.modelID')",
                    (int(since.timestamp() * 1000) if since is not None else -2 ** 62,
                     int(until.timestamp() * 1000) if until is not None else 2 ** 62) if bounded else ()
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            rows, unreadable = [], f'{type(exc).__name__}: {exc}'
        readings += [('db', *row) for row in rows if row[0]]
    by_source = {'discovery': {}, 'db': {}}
    unpriced = set()
    for source, model_id, tok_in, tok_out, tok_cr, tok_cw in readings:
        if float(tok_in or 0) + float(tok_out or 0) + float(tok_cr or 0) + float(tok_cw or 0) <= 0:
            continue
        hit = prices.get(str(model_id))
        if hit is None:
            unpriced.add(str(model_id))
            continue
        name, price = hit
        by_source[source][name] = by_source[source].get(name, 0.0) + opencode_token_usd(price, tok_in, tok_out, tok_cr, tok_cw)
    spend = {}
    for name in set(by_source['discovery']) | set(by_source['db']):     # the two reads can overlap: keep the larger
        usd = max(by_source['discovery'].get(name, 0.0), by_source['db'].get(name, 0.0))
        if usd > 0:
            spend[name] = round(usd, 4)
    return spend, sorted(unpriced), unreadable


def unreadable_gap(unreadable):
    """The gap entry of a spend read that failed: what failed, and that the pool still routes on the lower bound."""
    return (f'opencode.db could not be read ({unreadable}): the spend read is a lower bound and the pool routes on it, '
            'as with an unpriced model')


def _capacity_rules(accounts):
    """Map `(target_family, target_window) -> rule` for valid `same_model[row].capacity_rule` declarations."""
    rules = {}
    for model_key, entry in sorted((accounts.get('same_model') or {}).items()):
        if not isinstance(entry, dict) or not reference_provenance.valid_public_declaration(entry):
            continue
        rule = entry.get('capacity_rule')
        if reference_provenance.valid_capacity_rule(rule):
            rules[(rule['target_family'].strip(), rule['target_window'].strip())] = {**rule, 'model': model_key}
    return rules


def _plan_unknown_text(src_spec, raw_plan):
    if isinstance(src_spec, dict) and src_spec.get('plan_unknown'):
        return str(src_spec['plan_unknown'])
    raw_str = str(raw_plan or '').strip()
    if not account_state.plan_reported(raw_str):
        return 'subscription tier not reported'
    return f'unrecognized tier {raw_str!r}'


def _resolve_rule_capacity(accounts, community, cap_family, raw_plan, plan, src_spec, rule, shipped=None):
    """Apply a `same_model` monthly-price capacity rule at runtime from `plan-templates.json` and `community` ladder."""
    table = provider_inventory.plan_table(accounts, cap_family, shipped=shipped)
    target_tpl = provider_inventory.plan_defaults(accounts, cap_family, plan, shipped=shipped) if plan and plan in table else None
    if target_tpl is None:
        reason = _plan_unknown_text(src_spec, raw_plan)
        return None, {'status': 'plan_unknown', 'as_of': None, 'plan': None, 'reason': reason}, reason
    target_price = target_tpl.get('price_usd_per_month')
    target_psrc = target_tpl.get('price_source')
    if isinstance(target_price, bool) or not isinstance(target_price, (int, float)) or target_price <= 0:
        reason = f'plan {plan!r} has no paid monthly price (${target_price or 0:g}/mo)'
        return None, {'status': 'unpriced_plan', 'as_of': None, 'plan': plan, 'reason': reason}, reason
    if not reference_provenance.valid_vendor_price_source(target_psrc):
        reason = f'plan {plan!r} has no cited vendor price_source'
        return None, {'status': 'uncited_plan_price', 'as_of': None, 'plan': plan, 'reason': reason}, reason
    ref_family = rule['reference_family'].strip()
    ref_window = rule['reference_window'].strip()
    candidates = []
    for ref_plan, raw_ref in sorted(provider_inventory.plan_table(accounts, ref_family, shipped=shipped).items()):
        if not isinstance(raw_ref, dict) or 'alias' in raw_ref:
            continue
        ref_tpl = provider_inventory.plan_defaults(accounts, ref_family, ref_plan, shipped=shipped)
        if not isinstance(ref_tpl, dict):
            continue
        ref_price = ref_tpl.get('price_usd_per_month')
        ref_psrc = ref_tpl.get('price_source')
        ref_row = ((community.get(ref_family) or {}).get(ref_plan) or {}).get(ref_window) or {}
        ref_cap = ref_row.get('capacity_usd')
        if (isinstance(ref_price, bool) or not isinstance(ref_price, (int, float)) or ref_price <= 0
                or not reference_provenance.valid_vendor_price_source(ref_psrc)
                or not isinstance(ref_cap, (int, float)) or ref_cap <= 0):
            continue
        candidates.append({
            'plan': ref_plan,
            'price': float(ref_price),
            'url': str(ref_psrc['url']).strip(),
            'cap': float(ref_cap),
            'row': ref_row,
        })
    if not candidates:
        return None, {'status': 'missing', 'as_of': None, 'plan': plan}, None
    target_p = float(target_price)
    exact_matches = [c for c in candidates if abs(c['price'] - target_p) < 1e-9]
    if exact_matches:
        chosen = min(exact_matches, key=lambda c: c['plan'])
        exact = True
        ratio = 1.0
    else:
        chosen = min(candidates, key=lambda c: (abs(c['price'] - target_p), c['price'], c['plan']))
        exact = False
        ratio = target_p / chosen['price']
    scaled = round(ratio * chosen['cap'], 2)
    target_url = str(target_psrc['url']).strip()
    ref_url = chosen['url']
    if exact:
        evidence = (
            f"same-price {ref_family} subscription: {ref_family}/{chosen['plan']} ({ref_window}, "
            f"${chosen['price']:g}/mo [{ref_url}]) matches {cap_family}/{plan} "
            f"(${target_p:g}/mo [{target_url}]) at 1x -> ${scaled:g}"
        )
    else:
        evidence = (
            f"no {ref_family} subscription at ${target_p:g}/mo; nearest plan by price is "
            f"{ref_family}/{chosen['plan']} (${chosen['price']:g}/mo [{ref_url}]), scaled by price ratio "
            f"{ratio:g}x (${target_p:g}/mo {cap_family}/{plan} [{target_url}] / "
            f"${chosen['price']:g}/mo {ref_family}/{chosen['plan']}) -> ${scaled:g}"
        )
    meta = {
        'status': chosen['row'].get('status', 'ok'),
        'as_of': chosen['row'].get('as_of'),
        'plan': plan,
        'detected_tier': raw_plan,
        'plan_price_usd_per_month': target_p,
        'plan_price_url': target_url,
        'match': 'exact_price' if exact else 'nearest_price_scaled',
        'reference_family': ref_family,
        'reference_plan': chosen['plan'],
        'reference_window': ref_window,
        'reference_price_usd_per_month': chosen['price'],
        'reference_price_url': ref_url,
        'price_ratio': round(ratio, 6),
        'capacity_usd': scaled,
        'rule': {k: rule[k] for k in ('kind', 'as_of', 'statement', 'model') if rule.get(k)},
        'derived_from': chosen['row'].get('sources') or [],
        'evidence': evidence,
    }
    return scaled, meta, None


def unpublished_capacity(accounts, family, plan, shipped=None):
    """The dated vendor declaration that `family`'s `plan` publishes no capacity for its allowance (plan-templates
    `capacity_unpublished`, with the plan it was read from), else None. Read from data, never from a name."""
    resolved = provider_inventory.configured_plan(family, plan, accounts=accounts, shipped=shipped) if family else None
    if not resolved or resolved not in provider_inventory.plan_table(accounts, family, shipped=shipped):
        return None
    template = provider_inventory.plan_defaults(accounts, family, resolved, shipped=shipped) or {}
    declared = template.get('capacity_unpublished')
    if not isinstance(declared, dict):
        return None
    prefix = template.get('allowance_launch_prefix')
    measured = template.get('capacity_measured')
    return {**declared, 'plan': resolved, **({'allowance_launch_prefix': prefix} if isinstance(prefix, str) and prefix else {}),
            **({'measured': dict(measured)} if reference_provenance.valid_measured_capacity(measured) else {})}


FREE_WINDOW = 'allowance'       # the one window of a free pool (five_axis_overlay)


def _allowance_models(spec, accounts, drawing=True):
    """The names of the models of the account's bundles that draw the free allowance (declared data: a bundle's
    `draws`, set from the plan's `allowance_launch_prefix`), or with `drawing=False` of those declared to draw nothing
    of it (`draws == []`), in the spellings a spend read may use: the row key, the bundle's model and its launch id
    without the provider prefix."""
    names = set()
    for b in (spec.get('bundles') or {}).values():
        if not isinstance(b, dict) or (b.get('draws') == []) == drawing:
            continue
        model = str(b.get('model') or '')
        names |= {account_fleet.canonical(model, accounts), model,
                  str(b.get('launch_model') or model).rpartition('/')[2]} - {''}
    return names


def _allowance_spend(spec, spend, accounts):
    """USD the free pool's allowance spent, from per-model `spend`: the models of the bundles that draw it, and nothing
    else (review round 3 S2): a model that draws nothing of it, or one of no bundle, adds nothing."""
    drawing = _allowance_models(spec, accounts)
    return sum(usd for name, usd in spend.items() if name in drawing)


def _allowance_gap(spec, unpriced, accounts):
    """The unpriced models whose spend the allowance may hold: all but those a bundle declares to draw nothing of it
    (a model of no bundle, run outside the router, may still have spent it, so its missing price stays a gap)."""
    elsewhere = _allowance_models(spec, accounts, drawing=False) - _allowance_models(spec, accounts)
    return [m for m in unpriced if m not in elsewhere]


def free_allowance_period(name, spec, unpublished, accounts, *, read_local_state, now):
    """The capacity C, the period T and the current reading of a free allowance the vendor sizes nowhere
    (`unpublished`), from these sources in this order (owner, 2026-11-24):

    1. this account's own observation at its limit error (quota_exhaustion.observation, local state): the pool was at 0
       then, so its spend since the period began (the stated reset less the stated period) is C, and the stated reset
       fixes the period's boundary;
    2. the maintainer's shipped measurement (plan-templates `capacity_measured`, over the period it was measured);
    3. with neither, None: no capacity, and the pool stays mode B (`capacity_unknown`).

    The observation prices only what this machine's opencode.db holds, and the measurement states its own bound: both
    bound the same capacity from below, so where both exist C is the larger, and the source given is the one read
    (addendum 3 B1). A tiny or pruned observation never pushes the pool below the shipped figure. With no measurement
    the observation is the pool's only figure and stands until the next one replaces it; when it is too small for any
    work the full-capacity rule leaves the pool out of automatic routing and usable by name, and a named run that
    reaches the limit observes again.

    Spend is opencode.db token counts at public list price (`opencode_local_spend` bounded by time). An observed period
    in which a model with no list price spent gives no C (a surfaced gap, never $0). The reading's used share is U / C,
    U the spend since the current period began. With no observed boundary the reading is the conservative one: U is the
    spend of the last T hours (the most any period that contains now can hold) and the reset is T hours away (the
    longest it can take), so the pool reads at least as full, and its recovery at least as late, as under any true
    boundary.

    Returns {'capacity_usd', 'source', 'period_hours', 'reading'}, {'gap': reason}, or None."""
    def spent(since, until):
        spend, gap, unreadable = opencode_local_spend(accounts.get('models') or {}, accounts.get('_discovery'),
                                                      read_local_db=bool(read_local_state), since=since, until=until)
        return _allowance_spend(spec, spend, accounts), _allowance_gap(spec, gap, accounts), unreadable
    obs = quota_exhaustion.observation(name) if read_local_state else None
    measured = (unpublished or {}).get('measured')
    found, gap_reason = None, None
    # The period between resets: stated by the error ("today's"), else the one the shipped measurement was taken over.
    obs_period = (obs or {}).get('period_hours') or (float(measured['period_hours']) if measured else None)
    if obs and not obs_period:
        gap_reason = (f"the limit error at {obs['observed_at'].isoformat()} gave its reset but no period, and no "
                      'measurement ships one: no period to read its spend over')
    elif obs:
        period = obs_period
        start = obs['resets_at'] - timedelta(hours=period)
        used, gap, unreadable = (None, (), None) if start > obs['observed_at'] else spent(start, obs['observed_at'])
        if unreadable:
            gap_reason = (f"the limit error at {obs['observed_at'].isoformat()} ended a period whose spend could not be "
                          f'read ({unreadable}): no capacity to read from it')
        elif used is None:
            gap_reason = (f"the limit error at {obs['observed_at'].isoformat()} gave a reset more than {period:g} h "
                          'away: it does not end a period of that length')
        elif gap:
            gap_reason = (f"the limit error at {obs['observed_at'].isoformat()} ended a period in which models with no "
                          f"list price spent ({', '.join(gap)}): its capacity cannot be priced")
        elif used <= 0:
            gap_reason = (f"the limit error at {obs['observed_at'].isoformat()} ended a period with no priced spend in "
                          'opencode.db: no capacity to read from it')
        else:
            found = (round(used, 4), {
                'status': 'observed', 'as_of': obs['observed_at'].isoformat(), 'period_hours': period,
                'evidence': (f"spent ${used:.4f} at public list price (opencode.db) from {start.isoformat()} to the "
                             f"limit error at {obs['observed_at'].isoformat()}, which gave the reset "
                             f"{obs['resets_at'].isoformat()}; a {period:g} h period "
                             f"({'stated by the error' if obs.get('period_hours') else 'of the shipped measurement'})")},
                     period)
    if measured:
        shipped = (float(measured['capacity_usd']), {
            'status': 'maintainer', 'as_of': measured['as_of'], 'period_hours': float(measured['period_hours']),
            'bound': measured['bound'], 'evidence': str(measured['statement'])}, float(measured['period_hours']))
        if found is not None and found[0] < shipped[0]:
            # Two lower bounds of one capacity: the larger is read; the smaller observation is said beside it.
            shipped[1]['evidence'] += (f"; this account's observation (${found[0]:.4f}, {found[1]['as_of']}) is below it, "
                                       'and both are lower bounds, so the larger is read')
        if found is None or found[0] < shipped[0]:
            found = shipped
    if found is None:
        return {'gap': gap_reason} if gap_reason else None
    capacity, source, period = found
    if obs and obs_period == period and obs['resets_at'] - timedelta(hours=period) <= obs['observed_at']:
        resets = obs['resets_at']
        if resets <= now:
            resets += timedelta(hours=period) * (int((now - resets) / timedelta(hours=period)) + 1)
        start, boundary = resets - timedelta(hours=period), 'observed'
    else:
        resets, start, boundary = now + timedelta(hours=period), now - timedelta(hours=period), 'assumed'
    used, gap, unreadable = spent(start, now)
    gap = [*gap, *([unreadable_gap(unreadable)] if unreadable else [])]
    return {'capacity_usd': capacity, 'source': source, 'period_hours': period,
            **({'unreadable': unreadable} if unreadable else {}),
            'reading': {'window': FREE_WINDOW, 'used_usd': round(used, 4), 'period_start': start.isoformat(),
                        'resets_at': resets.isoformat(), 'boundary': boundary, **({'gap': gap} if gap else {})}}


def with_local_readings(usage, accounts, now):
    """`usage` plus, for each free pool whose allowance has a capacity and a period (five_axis_overlay `local_period`)
    and no reading of its own, the reading of its current period from local spend: used share U / C, reset at the
    period's end. A copy; `usage` is not changed."""
    import usage_reading
    out = {**(usage or {}), 'accounts': dict((usage or {}).get('accounts') or {})}
    for name, spec in ((accounts or {}).get('accounts') or {}).items():
        period = spec.get('local_period') if isinstance(spec, dict) else None
        cap = (spec.get('capacity_usd') or {}).get(FREE_WINDOW) if period else None
        row = out['accounts'].get(name) or {}
        if not cap or any(isinstance(w, dict) and w.get('id') == FREE_WINDOW for w in row.get('windows') or ()):
            continue
        # `local_estimate`: the reading is this machine's spend at list price, not the vendor's (a route the user
        # names launches past it with a warning, candidate_eval.local_estimate_warning).
        window = {**usage_reading.window_state({'id': FREE_WINDOW, 'used_pct': 100.0 * period['used_usd'] / cap,
                                                'resets_at': period['resets_at']}, now), 'local_estimate': True}
        out['accounts'][name] = {**row, 'status': 'fresh', 'available': True, 'fetched_at': now.isoformat(),
                                 'source': 'opencode.db spend at public list price (lower bound)',
                                 'windows': [*(row.get('windows') or ()), window]}
    return out


def five_axis_overlay(accounts, data=None, *, read_local_state=True, public_scores=None, local_scores=None, now=None):
    """A copy of `accounts` carrying the scoring data of references/five-axis-scores.json plus manual scores
    (`references/user-scores.json` maintainer layer, then local `user-scores.json` when `read_local_state=True`).

    Each model row gets `five_axis` {categories (the scores file's category cells: value, by_effort, facets), scores,
    missing, estimates, axis_status, tier, usd_status, image_input, fast_mode, duration: {status, by_effort,
    basis_by_effort, efforts_without_time}}: the time a task takes per effort as a multiple of
    the anchor's Artificial Analysis Time/Task at High, each with its cited basis (`duration_at`); usd_per_hour becomes the
    merged cited value (an unsourced usd is removed, not defaulted). Each windowed account's capacity is the
    data's community real-usage figure for its plan and window (round 4), replacing the packaged figure and any dated
    change; a window without one is marked unknown, with no template fallback. Free pools are ordinary quota pools with
    C/U/t0/T (round 11): when capacity is unreadable, they enter mode B (`capacity_unknown`), out of automatic routing.
    A plan whose vendor sizes the allowance nowhere (`capacity_unpublished`) reads C and T from `free_allowance_period`
    (this account's observation at its limit error, else the maintainer's shipped measurement) and is priced like any
    window; with neither it is mode B too (owner, 2026-11-24). `now` dates that period."""
    explicit_data = data is not None
    now = now or datetime.now(timezone.utc)
    cfg_path = five_axis_config(accounts.get('scoring')).get('path')
    data = data if explicit_data else load_five_axis(cfg_path)
    templates = provider_inventory.shipped_plan_templates()
    overrides = reference_overrides.load(accounts, data, templates) if read_local_state else {}
    out = copy.deepcopy(accounts)
    rows = data.get('models') or {}
    for name, info in (out.get('models') or {}).items():
        if not isinstance(info, dict):
            continue
        row = rows.get(name)
        usd = ((row or {}).get('usd_per_hour') or {}).get('value')
        img = (row or {}).get('image_input') or {'status': 'missing'}
        fast = (row or {}).get('fast_mode') or {'status': 'not_offered'}
        dur_row = (row or {}).get('duration_multiplier') or {}
        price = (row or {}).get('price')       # public list price, USD per million tokens (aa.price, else openrouter.price)
        manual = overrides.get('models', {}).get(name, {})
        usd = manual.get('usd_per_hour', usd)
        for effort, value in manual.get('duration', {}).items():
            dur_row = {**dur_row, 'by_effort': {**dur_row.get('by_effort', {}), effort: value},
                       'basis_by_effort': {**dur_row.get('basis_by_effort', {}), effort: {'method': 'user'}}}
        cats = (row or {}).get('axes') or {}
        info['five_axis'] = {'effort_readings': dict(data['effort_readings']),
                             'categories': {a: cats[a] for a in FIVE_AXES if isinstance(cats.get(a), dict)},
                             'scores': {a: (cats.get(a) or {}).get('value') for a in FIVE_AXES},
                             'missing': list(FIVE_AXES) if row is None else list(row.get('missing_axes') or ()),
                             'estimates': {} if row is None else estimate_summary(row),
                             'axis_status': {a: (cats.get(a) or {}).get('status', 'missing') for a in FIVE_AXES},
                             'tier': (row or {}).get('tier') or {'value': None, 'method': 'none'},
                             'usd_status': 'ok' if usd is not None else 'missing',
                             'image_input': img,
                             'fast_mode': fast,
                             'duration': {k: dur_row[k] for k in ('status', 'by_effort', 'basis_by_effort',
                                                                  'efforts_without_time') if k in dur_row},
                             **({'list_price': price} if isinstance(price, dict) and price.get('value') else {})}
        if usd is not None:
            info['usd_per_hour'] = usd
        else:
            info.pop('usd_per_hour', None)
    local_spend, local_unpriced, local_unreadable = opencode_local_spend(
        out.get('models') or {}, out.get('_discovery'), read_local_db=bool(read_local_state))
    community = data.get('capacity') or {}
    quota_weights = data.get('quota_weights') or {}
    cap_rules = _capacity_rules(out)
    rule_families = {fam for fam, _ in cap_rules}
    shipped_templates = templates
    families_by_account = {}
    for name, spec in (out.get('accounts') or {}).items():
        if not isinstance(spec, dict):
            continue
        family = str(provider_inventory.account_family(name, out, out.get('_discovery') or {}) or account_fleet.account_family(spec) or '')
        family = family.removesuffix('-resilient')
        families_by_account[name] = family
    for name, spec in (out.get('accounts') or {}).items():
        if not isinstance(spec, dict):
            continue
        spec.pop('observed', None)          # never feed 3h/24h historical rates into five-axis economics
        # A free pool is OpenCode's free starter allowance, declared by the account's own `free_allowance` field (or a
        # free plan), never by its name. `unmetered` alone does not make one: Dot and ChatGPT Web are purpose-limited
        # channels that usually cannot be used up, and stay in automatic routing (owner, 2026-11-10).
        is_free_pool = bool(spec.get('free_allowance') or str(spec.get('plan') or '') == 'free')
        family = families_by_account[name]
        # A free pool whose plan the vendor sizes nowhere (plan-templates `capacity_unpublished`, a dated vendor
        # declaration) reads its capacity from `free_allowance_period`; with none it stays mode B (owner, 2026-11-24).
        spec.pop('capacity_unpublished', None)
        spec.pop('local_period', None)
        spec.pop('local_spend_unreadable', None)
        free_period = None
        unpublished = (unpublished_capacity(out, family, spec.get('plan'), shipped=shipped_templates)
                       if is_free_pool and spec.get('billing') != 'metered' else None)
        if unpublished:
            spec['capacity_unpublished'] = unpublished
        if is_free_pool and spec.get('billing') != 'metered':
            # Round 11 (user 2026-11-10): "free" models are an ordinary quota pool (same C/U/t0/T; a starter allowance
            # has T = inf so recovery line is 0 and X = S). Remove unmetered / unlimited / $0 spend on the five-axis path.
            spec.pop('unmetered', None)
            spec.pop('unlimited', None)
            spec['five_axis_free_pool'] = True
            if not spec.get('windows'):
                spec['windows'] = {'allowance': {'hours': None}}
                spec['capacity_usd'] = {}
                spec['capacity_unknown'] = True
                spec['capacity_source'] = {'allowance': {'status': 'missing', 'plan': spec.get('plan') or 'free'}}
                # Auto bundles were derived while this account declared no window, so they carry an explicit empty `draws`
                # (authoritative): every model of a free pool spends the one allowance, so they draw it (round 15). A plan
                # that names the provider prefix its free models launch under (`allowance_launch_prefix`) scopes it: a
                # model the account launches under another prefix of its own (a paid product on the same provider) draws
                # nothing of it.
                prefix = (unpublished or {}).get('allowance_launch_prefix')
                for b in (spec.get('bundles') or {}).values():
                    if not isinstance(b, dict) or b.get('draws') not in (None, []):
                        continue
                    head, sep, _ = str(b.get('launch_model') or b.get('model') or '').partition('/')
                    if prefix and sep and head != prefix:
                        b['draws'] = []
                    elif b.get('draws') == [] or prefix:
                        b['draws'] = ['allowance']
                if unpublished:
                    free_period = free_allowance_period(name, spec, unpublished, out,
                                                        read_local_state=read_local_state, now=now)
                    if (free_period or {}).get('capacity_usd'):
                        # A capacity and a period: an ordinary periodic window, read from the period's local spend.
                        spec['windows'] = {FREE_WINDOW: {'hours': free_period['period_hours']}}
                        spec['local_period'] = free_period['reading']
            acct_spend = _allowance_spend(spec, local_spend, out)
            if acct_spend > 0:
                spec['local_spend_usd'] = round(acct_spend, 4)
                spec['local_spend_source'] = 'opencode.db token counts x public list price (lower bound)'
            unreadable = local_unreadable or (free_period or {}).get('unreadable')
            if unreadable:
                # A read failure of the store this pool's spend comes from, carried where an unpriced model is.
                spec['local_spend_unreadable'] = unreadable
            unpriced = _allowance_gap(spec, local_unpriced, out)
            if unpriced:
                # no cited list price for these models: their spend is a surfaced gap, not $0 and not a borrowed rate
                spec['local_spend_gap'] = unpriced
        cap_family = family
        raw_plan = spec.get('plan')
        src_spec = spec
        qsrc = provider_inventory.quota_source(name, out)
        if qsrc != name and isinstance((out.get('accounts') or {}).get(qsrc), dict):
            src_spec = out['accounts'][qsrc]
            cap_family = families_by_account.get(qsrc) or cap_family
            raw_plan = src_spec.get('plan')
        # A vendor meter (Go Console dollars or gateway credits priced at a declared rate) sizes its own
        # windows. A partial reading leaves the missing windows unpriced, never filled from a plan.
        if spec.get('vendor_meter') and spec.get('capacity_usd'):
            caps = spec['capacity_usd']
            spec['capacity_source'] = {wid: {'status': 'explicit' if wid in caps else 'missing',
                                             'as_of': None, 'plan': raw_plan} for wid in spec['windows']}
            if spec['windows'].keys() - caps.keys():
                spec['capacity_unknown'] = True
            else:
                spec.pop('capacity_unknown', None)
            spec.pop('plan_unknown_reason', None)
            continue
        if not spec.get('windows') or spec.get('unmetered'):
            if not spec.get('unmetered') and not spec.get('unlimited') and cap_family in rule_families:
                probe_plan = provider_inventory.configured_plan(cap_family, raw_plan, accounts=out, shipped=shipped_templates)
                probe_table = provider_inventory.plan_table(out, cap_family, shipped=shipped_templates)
                probe_tpl = provider_inventory.plan_defaults(out, cap_family, probe_plan, shipped=shipped_templates) if probe_plan and probe_plan in probe_table else None
                probe_price = (probe_tpl or {}).get('price_usd_per_month')
                if probe_tpl is None or isinstance(probe_price, bool) or not isinstance(probe_price, (int, float)) or probe_price <= 0:
                    spec['capacity_unknown'] = True
                    spec['plan_unknown_reason'] = (
                        _plan_unknown_text(src_spec, raw_plan) if probe_tpl is None
                        else f'plan {probe_plan!r} has no paid monthly price (${probe_price or 0:g}/mo)'
                    )
                else:
                    spec.pop('capacity_unknown', None)
                    spec.pop('plan_unknown_reason', None)
            continue
        plan = provider_inventory.configured_plan(cap_family, raw_plan, accounts=out, shipped=shipped_templates)
        if cap_family == 'pi':      # Pi signs in with ChatGPT and spends the Codex account's allowance: its plan's windows
            cap_family, plan = 'codex', next((provider_inventory.configured_plan('codex', s.get('plan'), accounts=out, shipped=shipped_templates)
                                              for n, s in (out.get('accounts') or {}).items() if isinstance(s, dict)
                                              and families_by_account.get(n) == 'codex'), plan)
        rows_ = (community.get(cap_family) or {}).get(plan) or {}
        explicit_caps = spec.get('capacity_usd') if isinstance(spec.get('capacity_usd'), dict) else {}
        caps = {wid: float(rows_[wid]['capacity_usd']) for wid in spec['windows']
                if isinstance((rows_.get(wid) or {}).get('capacity_usd'), (int, float))}
        cap_sources = {wid: {'status': (rows_.get(wid) or {}).get('status', 'missing'),
                             'as_of': (rows_.get(wid) or {}).get('as_of'), 'plan': plan or None}
                       for wid in spec['windows']}
        plan_unknown_reason = None
        for wid in spec['windows']:
            if wid in caps:
                continue
            rule = cap_rules.get((cap_family, wid))
            if rule is not None:
                scaled_val, rule_meta, err_reason = _resolve_rule_capacity(
                    out, community, cap_family, raw_plan, plan, src_spec, rule, shipped=shipped_templates)
                cap_sources[wid] = rule_meta
                if scaled_val is not None:
                    caps[wid] = scaled_val
                elif err_reason and not plan_unknown_reason:
                    plan_unknown_reason = err_reason
        # A free allowance or a metered account (a prepaid $200 proxy) states its own capacity: community data measures
        # subscription plans only. A subscription's packaged figure is not a declaration and stays unknown (round 11).
        if not caps and explicit_caps and (is_free_pool or spec.get('billing') == 'metered'):
            caps = {wid: float(v) for wid, v in explicit_caps.items()
                    if wid in spec['windows'] and isinstance(v, (int, float)) and v > 0}
            for wid in caps:
                cap_sources[wid] = {'status': 'explicit', 'as_of': None, 'plan': plan or None}
        if (free_period or {}).get('capacity_usd') and FREE_WINDOW in spec['windows'] and (
                free_period['source']['status'] == 'observed' or FREE_WINDOW not in caps):
            # The free pool's C (free_allowance_period: the larger of its observation and the shipped measurement)
            # beats a figure stated elsewhere when it comes from the account's own observation; the shipped measurement
            # fills only a missing one.
            caps[FREE_WINDOW] = free_period['capacity_usd']
            cap_sources[FREE_WINDOW] = {**free_period['source'], 'plan': plan or None}
        for wid, value in overrides.get('capacity', {}).get(cap_family, {}).get(plan, {}).items():
            if wid in spec['windows']:
                caps[wid] = value
                cap_sources[wid] = {'status': 'user', 'plan': plan}
        spec['quota_weights'] = quota_weights.get(cap_family, {})
        custom = overrides.get('quota_weights', {}).get(cap_family, {})
        if custom:
            spec['quota_weights'] = {**spec['quota_weights'], **{
                model: {**({} if '*' in weights else spec['quota_weights'].get(model, {})),
                        **{w: {'value': v} for w, v in weights.items()}}
                for model, weights in custom.items()}}
        spec['capacity_usd'] = caps
        if unpublished:
            for wid in spec['windows']:
                if wid not in caps:
                    cap_sources[wid] = {'status': 'unpublished', 'as_of': unpublished.get('as_of'),
                                        'plan': unpublished.get('plan'), 'source': unpublished.get('url'),
                                        **({'reason': free_period['gap']} if (free_period or {}).get('gap') else {})}
        unknown = [wid for wid in spec['windows'] if wid not in caps]
        if (unknown and not plan_unknown_reason and not is_free_pool
                and spec.get('billing') != 'metered' and not src_spec.get('plan_priced_as')):
            table = provider_inventory.plan_table(out, cap_family, shipped=shipped_templates)
            known_tpl = provider_inventory.plan_defaults(out, cap_family, plan, shipped=shipped_templates) if plan and plan in table else None
            if known_tpl is None and table:
                plan_unknown_reason = _plan_unknown_text(src_spec, raw_plan)
                for wid in unknown:
                    if cap_sources.get(wid, {}).get('status') == 'missing':
                        cap_sources[wid] = {'status': 'plan_unknown', 'as_of': None, 'plan': None, 'reason': plan_unknown_reason}
        spec['capacity_source'] = cap_sources
        if unknown:
            spec['capacity_unknown'] = True
            if plan_unknown_reason:
                spec['plan_unknown_reason'] = plan_unknown_reason
            else:
                spec.pop('plan_unknown_reason', None)
        else:
            spec.pop('capacity_unknown', None)
            spec.pop('plan_unknown_reason', None)
    anchor = data.get('anchor') or {}
    targets = anchor.get('targets') or {}
    if not anchor.get('model') or set(targets) != set(FIVE_AXES):
        raise public_data.ReferenceDataError('five-axis-scores.json names no anchor model or no panel targets for the four '
                                             'categories: the fit has nothing to stand on')
    try:
        require_current_schema(data)
    except ValueError as exc:
        raise public_data.ReferenceDataError(str(exc)) from None
    anchor_rate = ((rows.get(anchor['model']) or {}).get('usd_per_hour') or {}).get('value')
    if not isinstance(anchor_rate, (int, float)) or isinstance(anchor_rate, bool) or not 0 < anchor_rate < float('inf'):
        raise public_data.ReferenceDataError('five-axis-scores.json: quota pricing requires a positive anchor usd_per_hour')
    out['_five_axis'] = {'generated_at': data.get('generated_at'), 'anchor': anchor['model'], 'targets': targets,
                         'anchor_usd_per_hour': anchor_rate, 'panel_n': anchor.get('panel_n')}
    pub_manual = public_scores if public_scores is not None else (
        None if explicit_data else user_scores.load_public()
    )
    loc_manual = local_scores if local_scores is not None else (user_scores.load_local() if read_local_state else None)
    user_scores.apply_overlay(
        out.setdefault('models', {}), targets,
        provider_names=model_resolution.provider_name_table(out),
        public_scores=pub_manual, local_scores=loc_manual, aliases=out.get('aliases'),
        effort_steps=data.get('effort_steps'),
    )
    for info in (out.get('models') or {}).values():
        if isinstance(info, dict) and isinstance(info.get('five_axis'), dict):
            info['five_axis']['shares'] = five_axis_shares(five_axis_values(info['five_axis'], 'high'), targets)
    return out


def five_axis_demand(task):
    """{category: level 0..3}: the classifier's `axis_demand` as it stands (validated with the profile). An all-zero answer
    is a task that asks nothing of the categories: every model fits it alike and the economy decides. An unclassified
    named launch (task_intake `unclassified`) has no demand on record, so it asks nothing of the categories either."""
    if task.get('profile') is None and task.get('unclassified'):
        return {axis: 0 for axis in FIVE_AXES}
    return dict(task['profile']['axis_demand'])


def estimate_summary(row):
    """{'category.facet': provenance} for the facets of a five-axis-scores row that were estimated (a same-series sibling
    or the fit on the tier) rather than measured."""
    return {f'{a}.{f}': dict(comp.get('estimate') or {})
            for a, ax in (row.get('axes') or {}).items() for f, comp in (ax.get('facets') or {}).items()
            if comp.get('status') == 'estimated'}


def _at_effort(cell, effort):
    """A score cell's value at `effort`: its per-effort entry in `by_effort` when `by_effort` is present (an effort-less
    bundle runs its single configuration, keyed `'high'` or its lone entry), else `cell['value']` for minimal cells."""
    if not isinstance(cell, dict):
        return None
    if 'by_effort' in cell and isinstance(cell.get('by_effort'), dict):
        by = cell['by_effort']
        if not by:
            return None
        value = by.get(effort) if effort else (by.get('high') if 'high' in by else cell.get('value'))
        return None if value is None else float(value)
    value = cell.get('value')
    return None if value is None else float(value)


def _facet_at_effort(cats, category, facet, effort):
    cat_cell = cats.get(category) or {}
    facets = cat_cell.get('facets') if isinstance(cat_cell, dict) else None
    if isinstance(facets, dict) and facet in facets:
        return _at_effort(facets.get(facet), effort)
    return None


def reading_effort(state, effort):
    """The effort whose stored values a launch at `effort` reads (owner 2026-11-18): an effort name off the scale reads the
    effort five-axis-scores.json `effort_readings` declares for it (`default`: High, where the calibration stores a board's
    effort-less listing); a bundle that names no effort runs its single configuration, the `default` reading; an effort on
    the scale (user_scores.EFFORTS) reads itself. `state` is a model's `five_axis` (five_axis_overlay)."""
    key = effort or 'default'
    return (state or {}).get('effort_readings', {}).get(key, key)


def five_axis_values(state, effort):
    """{category: z}, with aesthetics and tool_operation as {facet: z}: this model's panel standard scores at `effort`
    (None where it has no value; an effort off the scale reads its declared effort, `reading_effort`). Aesthetics shares
    `tool_operation.image_recognition` alongside its own `design` facet."""
    effort = reading_effort(state, effort)
    cats = (state or {}).get('categories') or {}
    out = {a: _at_effort(cats.get(a), effort) for a in FIVE_AXES if a not in LEVEL_FACETS}
    for a, by_lvl in LEVEL_FACETS.items():
        out[a] = {f: _facet_at_effort(cats, FACET_CATEGORY[f], f, effort) for f in by_lvl[3]}
    return out


def five_axis_targets(demand, targets):
    """{category: the demanded level's target row} from five-axis-scores.json `anchor.targets`, for every demanded category
    that asks for something (tool_operation level 1 asks for nothing). `cap` is where the fit stops counting: the target
    itself at levels 1 and 2, the level-3 row's `ceiling` (the best measured model) at level 3."""
    def row_of(r, w):
        return {'target': r['target'], 'zero': r['zero'], 'cap': r['ceiling']['value'] if w == 3 else r['target']}
    out = {}
    for a, w in demand.items():
        if w <= 0:
            continue
        row = ((targets.get(a) or {}).get('levels') or {}).get(str(w)) or {}
        if a in LEVEL_FACETS:
            if row.get('by_facet'):
                out[a] = {'by_facet': {f: row_of(r, w) for f, r in row['by_facet'].items()}}
        elif row.get('target') is not None:
            out[a] = row_of(row, w)
    return out


def five_axis_fit(values, demand, targets):
    """(fit, {category: row}): sum_a w_a x (min(z_a, c_a) - t1_a) / sum_a w_a over the demanded categories that ask for
    something, in panel standard deviations (module comment above); c_a is the row's `cap` (five_axis_targets): the
    target at levels 1 and 2, the category's ceiling at level 3. tool_operation reads min over its level's facets of
    (min(z_f, c_f) - t1_f). The shortfall is still measured to the target. A category or facet without a value stands at
    its zero (the panel's weakest): rule B keeps such a model out of automatic routing, so this only prices a named
    dispatch."""
    rows, value, total = {}, 0.0, 0
    for a, w in demand.items():
        tgt = targets.get(a)
        if w <= 0 or not tgt:
            continue
        if 'by_facet' in tgt:
            parts = {}
            for f, t in tgt['by_facet'].items():
                z = (values.get(a) or {}).get(f)
                parts[f] = {'score': None if z is None else round(z, 4), 'target': t['target'], 'zero': t['zero'],
                            'cap': t['cap'], 'term': round((min(z, t['cap']) - t['zero']) if z is not None else 0.0, 4)}
            scored = list(parts.values())
            term = min(p['term'] for p in scored)
            rows[a] = {'demand': w, 'facets': parts, 'term': term,
                       'shortfall': round(max(max(0.0, p['target'] - p['score']) if p['score'] is not None
                                              else p['target'] - p['zero'] for p in scored), 4)}
        else:
            z = values.get(a)
            term = round((min(z, tgt['cap']) - tgt['zero']) if z is not None else 0.0, 4)
            rows[a] = {'demand': w, 'score': None if z is None else round(z, 4), 'target': tgt['target'],
                       'zero': tgt['zero'], 'cap': tgt['cap'], 'term': term,
                       'shortfall': round(max(0.0, tgt['target'] - z) if z is not None else tgt['target'] - tgt['zero'], 4)}
        value += w * term
        total += w
    return (value / total if total else 0.0), rows


def five_axis_headroom(rows, targets):
    """{category: {'above_anchor', 'ceiling', 'model'}} for the categories `rows` (five_axis_fit) demand at level 3: the
    level-3 cap the fit reads there (the category's ceiling, with the model that sets it) and the part of the candidate's
    score above the anchor that the fit counts, min(z, ceiling) above z = 0 (z is anchor-relative, so this is the same
    reference as the ceiling; 0 at or below the anchor). tool_operation reports the facet that decides its term
    (`facet`). Display only (the decision radar's hover): the radar spoke itself stays five_axis_shares."""
    out = {}
    for a, r in rows.items():
        if r['demand'] != 3:
            continue
        level3 = ((targets.get(a) or {}).get('levels') or {}).get('3') or {}
        facet = {}
        if 'facets' in r:
            f, part = min(r['facets'].items(), key=lambda kv: kv[1]['term'])
            r, ceiling, facet = part, level3['by_facet'][f]['ceiling'], {'facet': f}
        else:
            ceiling = level3['ceiling']
        z = r['score']
        out[a] = {'above_anchor': None if z is None else round(max(0.0, min(z, ceiling['value'])), 4),
                  'ceiling': ceiling['value'], 'model': ceiling['model'], **facet}
    return out


def five_axis_shares(values, targets):
    """{category: 0..1} for display (the tray radar): (min(z, t3) - t1) / (t3 - t1), where t1 is the level-1 target (the
    panel's weakest) and t3 the level-3 target (the panel's maximum): 0 at the panel's weakest, 1 at the panel's best, never
    more; a level-3 demand's credit above that up to the ceiling is shown in the decision hover (five_axis_headroom).
    tool_operation takes the weakest of its level-3 facets when all required level-3 facets have a value; None where any
    required facet has no value."""
    def share(z, row):
        if z is None or not row or row.get('target') is None or row['target'] <= row['zero']:
            return None
        return round(max(0.0, (min(z, row['target']) - row['zero']) / (row['target'] - row['zero'])), 4)
    out = {}
    for a in FIVE_AXES:
        level3 = ((targets.get(a) or {}).get('levels') or {}).get('3') or {}
        if a in LEVEL_FACETS:
            val_map = values.get(a) if isinstance(values.get(a), dict) else {}
            parts = [share(val_map.get(f), r) for f, r in (level3.get('by_facet') or {}).items()]
            out[a] = min(parts) if parts and all(p is not None for p in parts) else None
        else:
            out[a] = share(values.get(a), level3)
    return out


def five_axis_level(rows):
    """The demand-weighted mean of the candidate's scores over the demanded categories (tool_operation: the weakest of its
    level's facets), uncapped: the last tie-break between equal net scores. A missing value stands at its zero."""
    total, value = 0, 0.0
    for r in rows.values():
        if 'facets' in r:
            z = min(p['score'] if p['score'] is not None else p['zero'] for p in r['facets'].values())
        else:
            z = r['score'] if r['score'] is not None else r['zero']
        value += r['demand'] * z
        total += r['demand']
    return value / total if total else 0.0


def five_axis_continuity_value(demand, targets):
    """One demand level in panel SDs, shared by continuity and quota pricing (d-be893564ab).
    Use exactly fit's active categories and denominator, even for a category whose gap is zero."""
    active = five_axis_targets(demand, targets)
    total = sum(demand[a] for a in active)
    return sum(demand[a] * targets[a]['continuity'] for a in active) / total if total else 0.0
