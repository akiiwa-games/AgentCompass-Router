"""Provenance checks for the reference data under references/ and for every set published from it.

No code path reads the boards at run time; between releases only what the maintainer publishes moves
(../references/router-internals.md, Reference data). These checks hold the reference files to the data provenance
rule: every declaration in accounts.json and plan-templates.json is a dated public citation or a dated maintainer
declaration, and references/user-scores.json holds maintainer scores only. `data publish` and an install run them before accepting a published set
(public_data.accept); axis_scores.py applies the declaration checks to the entries it reads.
"""
import hashlib
import json
import math
from pathlib import Path
import re

import model_resolution
import user_scores

_ISO_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def valid_public_declaration(entry):
    if not isinstance(entry, dict) or entry.get('kind') == 'user':
        return False
    url = str(entry.get('url') or '').strip()
    if url.startswith('https://'):
        return True
    as_of = str(entry.get('as_of') or '').strip()
    return entry.get('kind') == 'maintainer' and bool(_ISO_DATE.match(as_of))


def valid_capacity_rule(entry):
    if not valid_public_declaration(entry):
        return False
    for key in ('target_family', 'target_window', 'reference_family', 'reference_window'):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            return False
    forbidden = {'plan', 'base_plan', 'plan_price_usd_per_month', 'base_plan_price_usd_per_month', 'capacity_usd'}
    if forbidden & set(entry) or any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in entry.values()):
        return False
    return True


def valid_vendor_price_source(entry):
    if not isinstance(entry, dict) or entry.get('kind') != 'vendor':
        return False
    url = str(entry.get('url') or '').strip()
    as_of = str(entry.get('as_of') or '').strip()
    return url.startswith('https://') and bool(_ISO_DATE.match(as_of))


MEASURED_BOUNDS = ('measurement', 'lower_bound')


def valid_measured_capacity(entry):
    """True for a plan's `capacity_measured`: the maintainer's dated measurement of an allowance the vendor sizes nowhere
    (kind maintainer, ISO as_of, a statement), in USD at public list price (`capacity_usd` > 0), over the period it was
    measured (`period_hours` > 0), saying whether it is the measurement or a lower bound (`bound`, MEASURED_BOUNDS:
    `measurement` when the spend reached the vendor's limit, `lower_bound` when it did not), and the model and request
    count it rests on. The statement says the rest (the client, how the period is known, the reset the limit gave)."""
    if not valid_public_declaration(entry) or entry.get('kind') != 'maintainer':
        return False
    def positive(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
    requests = entry.get('requests')
    return (positive(entry.get('capacity_usd')) and positive(entry.get('period_hours'))
            and entry.get('bound') in MEASURED_BOUNDS
            and isinstance(entry.get('model'), str) and bool(entry['model'].strip())
            and isinstance(requests, int) and not isinstance(requests, bool) and requests > 0
            and bool(str(entry.get('statement') or '').strip()))


def validate_plan_templates_provenance(doc):
    """Ensure every `price_source` declared in plan-templates.json is a dated vendor https citation."""
    if not isinstance(doc, dict):
        raise ValueError('plan-templates.json must be a JSON object')
    for family, plans in doc.items():
        if not isinstance(plans, dict):
            continue
        for plan, tpl in plans.items():
            if not isinstance(tpl, dict):
                continue
            if 'price_source' in tpl and not valid_vendor_price_source(tpl.get('price_source')):
                raise ValueError(f'plan-templates[{family!r}][{plan!r}].price_source requires kind="vendor", https url and ISO as_of')
            if 'capacity_measured' in tpl and 'capacity_unpublished' not in tpl:
                raise ValueError(f'plan-templates[{family!r}][{plan!r}].capacity_measured stands only beside the '
                                 "vendor's capacity_unpublished citation (anywhere else it is a bare figure)")
            if 'capacity_unpublished' in tpl:
                # The vendor sizes the allowance nowhere and charges nothing for it: both are vendor facts.
                if not (valid_vendor_price_source(tpl['capacity_unpublished'])
                        and str(tpl['capacity_unpublished'].get('statement') or '').strip()):
                    raise ValueError(f'plan-templates[{family!r}][{plan!r}].capacity_unpublished requires kind="vendor", '
                                     'https url, ISO as_of and the statement read')
                if tpl.get('price_usd_per_month') != 0 or not valid_vendor_price_source(tpl.get('price_source')):
                    raise ValueError(f'plan-templates[{family!r}][{plan!r}].capacity_unpublished is declared only on a plan '
                                     'whose cited vendor price is $0 (price_usd_per_month 0 with a price_source)')
                # "Publishes no capacity" cannot stand beside a capacity figure or a declared window.
                if 'capacity_usd' in tpl or tpl.get('windows'):
                    raise ValueError(f'plan-templates[{family!r}][{plan!r}] declares capacity_unpublished beside a '
                                     'capacity figure or a window (the allowance window is the free pool\'s own)')
                # The one figure that may stand beside it: the maintainer's own dated measurement (the vendor publishes
                # none, the maintainer measured one; both are true).
                if 'capacity_measured' in tpl and not valid_measured_capacity(tpl['capacity_measured']):
                    raise ValueError(f'plan-templates[{family!r}][{plan!r}].capacity_measured requires kind="maintainer", '
                                     'ISO as_of, a statement, capacity_usd > 0 at list price, period_hours > 0, bound '
                                     f'{" or ".join(MEASURED_BOUNDS)}, and the model and request count it rests on')
                # Without the prefix every bundle of the provider would draw the allowance, a paid one launched under
                # another prefix included, and a measurement beside it would size that whole provider.
                prefix = tpl.get('allowance_launch_prefix')
                if not (isinstance(prefix, str) and prefix.strip()):
                    raise ValueError(f'plan-templates[{family!r}][{plan!r}].allowance_launch_prefix must be the provider '
                                     'prefix the allowance is launched under (non-empty text), required beside '
                                     'capacity_unpublished')


def validate_accounts_provenance(doc):
    """Ensure every capability/equivalence declaration in accounts.json has a public https URL or dated maintainer kind."""
    if not isinstance(doc, dict):
        raise ValueError('accounts.json must be a JSON object')
    for row, entry in (doc.get('same_model') or {}).items():
        if not valid_public_declaration(entry):
            raise ValueError(f'same_model[{row!r}] requires an https url or dated kind="maintainer" (with as_of)')
        if 'capacity' in entry:
            raise ValueError(f'same_model[{row!r}].capacity may not hard-code a plan or price; use rule-only capacity_rule')
        if 'at_effort' in entry and (not isinstance(entry['at_effort'], dict) or not isinstance(entry['at_effort'].get('effort'), str)
                                     or not valid_public_declaration(entry['at_effort'])):
            raise ValueError(f'same_model[{row!r}].at_effort requires an effort and an https url or dated kind="maintainer"')
        if 'capacity_rule' in entry and not valid_capacity_rule(entry.get('capacity_rule')):
            raise ValueError(
                f'same_model[{row!r}].capacity_rule requires dated kind="maintainer" (or https url) and family/window rule fields without plan or price literals'
            )
    _validate_between(doc)
    for model, spec in (doc.get('models') or {}).items():
        if not isinstance(spec, dict):
            continue
        rt = spec.get('response_time_source')
        if rt is not None and not (isinstance(rt, dict) and valid_public_declaration(rt)
                                   and str(rt.get('statement') or '').strip()
                                   and isinstance(rt.get('min_seconds'), (int, float)) and not isinstance(rt.get('min_seconds'), bool)
                                   and rt['min_seconds'] > 0):
            raise ValueError(f'models[{model!r}].response_time_source requires a statement, `min_seconds` above 0 and an '
                             'https url or dated kind="maintainer"')
        if spec.get('text_only') and not valid_public_declaration(spec.get('text_only_source')):
            raise ValueError(f'models[{model!r}].text_only requires a cited or dated maintainer text_only_source (with as_of)')
        if 'image_input' in spec and not valid_public_declaration(spec.get('image_input_source')):
            raise ValueError(f'models[{model!r}].image_input requires a cited or dated maintainer image_input_source (with as_of)')
        for field in ('text_only_source', 'image_input_source', 'model_source'):
            if field in spec and not valid_public_declaration(spec.get(field)):
                raise ValueError(f'models[{model!r}].{field} requires an https url or dated kind="maintainer" (with as_of)')
        _validate_model_data(model, spec)
    _validate_catalog_tables(doc)
    _validate_cited_tables(doc)
    _validate_provider_names(doc)


BETWEEN_KEYS = {'planner', 'implementer', 'share', 'share_declaration', 'id_declaration', 'kind', 'url', 'as_of',
                'statement'}


def _validate_between(doc):
    """`between` (calibration/five_axis.py between_declaration): a row read at a declared share between two other rows,
    its planner and its implementer. Each declaration is a row of the catalog, cites the relation (https url or dated
    maintainer, with its statement), names two other rows that are not themselves `between` rows, and gives `share` in
    (0, 1) with its own dated declaration (`share_declaration`); an `id_declaration` (the id is the product the citation
    names) is a dated declaration too. No other key. A between row is no one's base: no `same_model` row names one."""
    table = doc.get('between')
    if table is None:
        return
    if not isinstance(table, dict):
        raise ValueError('accounts.json between maps a row to {planner, implementer, share, share_declaration, citation}')
    models = {k for k, v in (doc.get('models') or {}).items() if isinstance(v, dict)}
    for row, entry in table.items():
        where = f'between[{row!r}]'
        if not isinstance(entry, dict) or not set(entry) <= BETWEEN_KEYS:
            raise ValueError(f'{where}: only {", ".join(sorted(BETWEEN_KEYS))}')
        share = entry.get('share')
        bases = [entry.get('planner'), entry.get('implementer')]
        problems = [
            *([] if row in models else ['is not a row of models']),
            *([] if valid_public_declaration(entry) and str(entry.get('statement') or '').strip() else
              ['needs a statement and an https url or dated kind="maintainer" (with as_of)']),
            *([] if all(isinstance(b, str) and b in models and b != row and b not in table for b in bases)
              and bases[0] != bases[1] else
              ['planner and implementer must be two other rows of models, neither a between row']),
            *([] if isinstance(share, (int, float)) and not isinstance(share, bool) and 0 < share < 1 else
              ['share must be a number in (0, 1)']),
            *([] if valid_public_declaration(entry.get('share_declaration'))
              and str((entry.get('share_declaration') or {}).get('statement') or '').strip() else
              ['share_declaration needs a statement and an https url or dated kind="maintainer"']),
            *([] if 'id_declaration' not in entry or (valid_public_declaration(entry['id_declaration'])
                                                      and str(entry['id_declaration'].get('statement') or '').strip()) else
              ['id_declaration needs a statement and an https url or dated kind="maintainer"']),
        ]
        if problems:
            raise ValueError(f'{where}: ' + '; '.join(problems))
    copies = sorted(r for r, e in (doc.get('same_model') or {}).items() if isinstance(e, dict) and e.get('model') in table)
    if copies:
        raise ValueError(f'same_model rows {", ".join(copies)} name a between row: a between row is no one\'s base')


PROVIDER_NAME_KEYS = {'model', 'status', 'canonical_id', 'kind', 'url', 'as_of', 'statement'}
PROVIDER_NAME_KINDS = ('vendor', 'community', 'maintainer')


def _validate_provider_names(doc):
    """`provider_names` (model_resolution.provider_name_table): each declaration cites its source with its date and
    statement (a maker's page, models.dev, or a dated maintainer declaration) and names a served name lowercase, with no
    provider part or effort. A provider's declaration (`rows`) names a row the catalog has, or none with a status
    (model_resolution.PROVIDER_NAME_STATUSES; `retired` cites the maker), under a provider id written lowercase (as
    every lookup reads it); a default (`defaults`) is the maker's statement (kind vendor) or the owner's rule applied by
    the maintainer (kind maintainer, citing the maker's page it rests on) and names a row; a moved name is itself a row of
    the catalog (the undated id a listing that only repeats the name gives), and a name with an owner part is a full id
    (a maker's repository id) read before its last segment (model_resolution.default_for). A shipped account bundle whose launch name a declaration makes another row runs that
    row (a name with no row there has no bundle)."""
    table = model_resolution.provider_name_table(doc)
    models = doc.get('models') or {}
    problems = []

    def check(where, name, d, default):
        if (not isinstance(d, dict) or not set(d) <= PROVIDER_NAME_KEYS or d.get('kind') not in PROVIDER_NAME_KINDS
                or not valid_public_declaration(d) or not _ISO_DATE.match(str(d.get('as_of') or ''))
                or not str(d.get('statement') or '').strip()):
            return f'{where}: {{model, kind ({", ".join(PROVIDER_NAME_KINDS)}), url, as_of, statement}}'
        if name != name.lower() or model_resolution.split_model_effort(name)[1] or '' in name.split('/'):
            return f'{where}: a served name is lowercase, without an effort (a full id keeps its owner part)'
        if 'canonical_id' in d and not str(d['canonical_id'] or '').strip():
            return f'{where}: canonical_id is the id models.dev gives the pair'
        if default and (d.get('kind') not in ('vendor', 'maintainer') or 'status' in d or d.get('model') not in models
                        or ('/' not in name and name not in models)):
            return (f"{where}: a default is the maker's statement (kind vendor) or a maintainer declaration, names a row "
                    'the catalog has, and its name is a row of the catalog (the undated id the name repeats)')
        if d.get('model') is None and (d.get('status') not in model_resolution.PROVIDER_NAME_STATUSES
                                       or (d['status'] == 'retired' and d.get('kind') != 'vendor') or 'canonical_id' in d):
            return (f"{where}: no row only with a status of {', '.join(model_resolution.PROVIDER_NAME_STATUSES)} "
                    "(retired: the maker's notice, kind vendor)")
        if d.get('model') is not None and ('status' in d or d['model'] not in models):
            return f"{where}: names row {d['model']!r}, which the catalog does not have (or carries a status)"
        return None

    for name, d in sorted(table['defaults'].items()):
        problems.append(check(f'defaults/{name}', name, d, True))
    for provider, names in sorted(table['rows'].items()):
        if not isinstance(names, dict) or not str(provider).strip() or provider != provider.lower() or '/' in provider:
            problems.append(f'rows/{provider!r}: {{served name: declaration}} under a lowercase provider id (lookups read '
                            'provider ids lowercase)')
            continue
        for name, d in sorted(names.items()):
            problems.append(check(f'rows/{provider}/{name}', name, d, False))
    extra = sorted(set(table) - {'statement', 'defaults', 'rows', 'host_providers'})
    if extra:
        problems.append(f"provider_names unknown keys: {', '.join(extra)}")
    if 'host_providers' in table:
        if not isinstance(table['host_providers'], dict) or not table['host_providers']:
            problems.append('host_providers: {host kind: {host provider id: {providers, kind, url, as_of, statement}}}')
        else:
            for host_kind, mapping in sorted(table['host_providers'].items()):
                if not isinstance(host_kind, str) or not host_kind.strip() or host_kind != host_kind.lower() or '/' in host_kind or not isinstance(mapping, dict) or not mapping:
                    problems.append(f'host_providers/{host_kind!r}: {{host provider id: {{providers, kind, url, as_of, statement}}}}')
                    continue
                for host_id, entry in sorted(mapping.items()):
                    targets = entry.get('providers') if isinstance(entry, dict) else None
                    if (not isinstance(host_id, str) or not host_id.strip() or host_id != host_id.lower() or '/' in host_id
                            or not isinstance(entry, dict) or set(entry) != {'providers', 'kind', 'url', 'as_of', 'statement'}
                            or entry.get('kind') not in PROVIDER_NAME_KINDS or not valid_public_declaration(entry)
                            or not _ISO_DATE.match(str(entry.get('as_of') or '')) or not str(entry.get('statement') or '').strip()
                            or not isinstance(targets, list) or not targets or targets == [host_id]
                            or len(set(targets)) != len(targets)
                            or any(not isinstance(t, str) or not t.strip() or t != t.lower() or '/' in t for t in targets)):
                        problems.append(f'host_providers/{host_kind}/{host_id!r}: {{providers: [lowercase target id, ...], kind, url, as_of, statement}}')
    problems = [x for x in problems if x]
    for account, spec in sorted((doc.get('accounts') or {}).items()):
        for bid, b in sorted(((spec or {}).get('bundles') or {}).items()):
            if not isinstance(b, dict) or not b.get('model'):
                continue
            served = b.get('launch_model') or b['model']
            found = model_resolution.resolve_model(served, models, doc.get('aliases') or {},
                                                   model_resolution.family_patterns(doc), table)
            declared = found['source'] in ('provider', 'default', 'conflict', *model_resolution.PROVIDER_NAME_STATUSES)
            if declared and (found['key'] is None or model_resolution.split_model_effort(b['model'])[0] != found['key']):
                problems.append(f"accounts[{account}].bundles[{bid}]: {served} is "
                                f"{found['key'] or 'no row (' + str(found['source']) + ')'} by provider_names, the bundle "
                                f"runs {b['model']}")
    if problems:
        raise ValueError('accounts.json provider_names: ' + '; '.join(problems[:8]))


def _validate_cited_tables(doc):
    """`alias_sources` and `dispatch_efforts_sources`: each cited row is a public declaration of an alias or a launch row
    the catalog has, and every alias is cited with its date and statement (round 4)."""
    def rows(name):
        table = doc.get(name, {'rows': {}})
        if not isinstance(table, dict) or not isinstance(table.get('rows'), dict):
            raise ValueError(f'accounts.json {name} needs {{statement, rows}}')
        return table['rows']
    launch = doc.get('dispatch_efforts') or {}
    checks = {
        'alias_sources': {k: (e, k in (doc.get('aliases') or {})) for k, e in rows('alias_sources').items()},
        'dispatch_efforts_sources': {f'{h}/{m}': (e, m in (launch.get(h) or {}))
                                     for h, per in rows('dispatch_efforts_sources').items() for m, e in per.items()},
    }
    # A dated maintainer declaration is no statement of identity: it stands only for a shorthand, the maintainer's short
    # name for a row (`shorthand: true`, "short name for <row>"); an identity alias cites a public page (round 5 review A).
    aliases = doc.get('aliases') or {}
    wrong = sorted(k for k, e in rows('alias_sources').items() if isinstance(e, dict) and k in aliases and (
        (e.get('kind') == 'maintainer') != (e.get('shorthand') is True)
        or (e.get('shorthand') is True and f'short name for {aliases[k]}' not in str(e.get('statement') or ''))
        or (e.get('shorthand') is not True and not str(e.get('url') or '').startswith('https://'))))
    if wrong:
        raise ValueError('accounts.json alias_sources: a maintainer row is a shorthand (shorthand: true, "short name for '
                         f'<row>") and every other alias cites a public https page: {", ".join(wrong)}')
    uncited = sorted(set(doc.get('aliases') or {}) - set(rows('alias_sources')))
    if uncited:
        raise ValueError('accounts.json aliases need their public statement in alias_sources (a vendor statement, a cited '
                         f'catalog such as models.dev, or a dated maintainer declaration): {", ".join(uncited)}')
    for name, cited in checks.items():
        missing = [k for k, (_, known) in cited.items() if not known]
        if missing:
            raise ValueError(f'accounts.json {name} cites rows the catalog does not have: {", ".join(missing)}')
        bad = [k for k, (e, _) in cited.items() if not valid_public_declaration(e)]
        if bad:
            raise ValueError(f'accounts.json {name} rows need an https url or a dated maintainer declaration: {", ".join(bad)}')
    undated = [k for k, (e, _) in checks['alias_sources'].items()
               if not _ISO_DATE.match(str(e.get('as_of') or '')) or not str(e.get('statement') or '').strip()]
    if undated:
        raise ValueError(f'accounts.json alias_sources rows need the date they were read (as_of) and the statement: '
                         f'{", ".join(undated)}')


LISTING_BOARDS = ('arena', 'aa')        # calibration/tiers.py LISTING_BOARDS: `listed_as` keys
LIST_PRICE_FIELDS = ('input', 'cache_write_5m', 'cache_write_1h', 'cache_read', 'output')


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _price_table(value, fields):
    return isinstance(value, dict) and set(value) == set(fields) and all(_number(value[f]) for f in fields)


def _validate_model_data(model, spec):
    """Shape of the per-model reference fields (`listed_as`, `list_price`, `vendor_fast_mode`, `fast_capable`)."""
    if 'listed_as' in spec:
        names = spec['listed_as']
        if (not isinstance(names, dict) or not names or not set(names) <= set(LISTING_BOARDS)
                or not all(isinstance(v, str) and v.strip() for v in names.values())):
            raise ValueError(f'models[{model!r}].listed_as maps {"/".join(LISTING_BOARDS)} to the name each board lists the model under')
    if 'list_price' in spec:
        if not _price_table(spec['list_price'], LIST_PRICE_FIELDS):
            raise ValueError(f'models[{model!r}].list_price needs numeric {", ".join(LIST_PRICE_FIELDS)} (USD per million tokens)')
        if not valid_vendor_price_source(spec.get('list_price_source')):
            raise ValueError(f'models[{model!r}].list_price requires list_price_source with kind="vendor", https url and ISO as_of')
    if 'vendor_fast_mode' in spec:
        fast = spec['vendor_fast_mode']
        ok = (isinstance(fast, dict) and _number(fast.get('price_multiplier')) and _number(fast.get('speed_multiplier'))
              and all(_price_table(fast.get(k), ('input', 'output', 'cache_read')) for k in ('fast_price', 'standard_price'))
              and all(str(fast.get(k) or '').startswith('https://') for k in ('url', 'pricing_url'))
              and bool(_ISO_DATE.match(str(fast.get('as_of') or ''))) and isinstance(fast.get('statement'), str))
        if not ok:
            raise ValueError(f'models[{model!r}].vendor_fast_mode needs price_multiplier, speed_multiplier, fast_price, '
                             'standard_price, https url and pricing_url, ISO as_of and the vendor statement')
    if 'fast_capable' in spec and not isinstance(spec['fast_capable'], bool):
        raise ValueError(f'models[{model!r}].fast_capable must be true or false')
    if 'workspace_access' in spec:
        # What a runner on a computer of its own can do with a workspace of this machine (workspace_transfer.transfer):
        # measured facts, so a dated maintainer statement; a packet bound comes with its reason.
        access = spec['workspace_access']
        flags = ('fetches_public_repository', 'receives_files', 'returns_files')
        ok = (isinstance(access, dict)
              and set(access) <= {*flags, 'packet_bytes', 'packet_bytes_reason', 'reads_repository_by', 'runs_on', 'source',
                                  'transfer_repository'}
              and all(isinstance(access.get(k), bool) for k in flags)
              and ('reads_repository_by' not in access
                   or (access['fetches_public_repository'] and isinstance(access['reads_repository_by'], str)
                       and bool(access['reads_repository_by'].strip())))
              and isinstance(access.get('runs_on'), str) and bool(access['runs_on'].strip())
              and valid_public_declaration(access.get('source')) and bool(str(access['source'].get('statement') or '').strip())
              and (not access.get('receives_files')
                   or (isinstance(access.get('packet_bytes'), int) and not isinstance(access['packet_bytes'], bool)
                       and access['packet_bytes'] > 0 and bool(str(access.get('packet_bytes_reason') or '').strip())))
              and ('transfer_repository' not in access or _transfer_reading(access['transfer_repository'], access)))
        if not ok:
            raise ValueError(f'models[{model!r}].workspace_access needs fetches_public_repository, receives_files and '
                             'returns_files (true or false), runs_on, a cited or dated maintainer source with its '
                             'statement, reads_repository_by (how it reads a public commit when not by git; only with '
                             'fetches_public_repository), with receives_files a positive packet_bytes and its packet_bytes_reason, '
                             'and transfer_repository (how it reads the private transfer repository: form branch with reads_by, for '
                             'a runner that returns no files; form import with reads_by, a positive files_bytes and its '
                             'files_bytes_reason and optionally a positive files_count with its files_count_reason, for a '
                             'runner whose app imports the branch; or form archive with reads_by, a positive part_bytes and '
                             'files_bytes and files_bytes_reason, for one that returns files, and optionally '
                             'returns_branch (not main), a positive returns_part_lines and a boolean returns_binary '
                             'together)')


def _transfer_reading(reads, access):
    """workspace_access.transfer_repository: how a runner reads what transfer_repo pushes. `branch`: a reader that reads
    files at a branch through its connector and returns none (it takes no copy). `archive`: a runner that rebuilds the
    files on its own computer from whole text parts and returns files, with the part size and the archive text it is
    measured to read, and optionally the branch of that repository it writes a change back to (returns_branch, never
    `main`), the lines per part it writes (returns_part_lines) and whether it can return a file that is not text
    (returns_binary), all three together. `import`: a runner whose app imports the branch by its address onto the
    runner's computer, with the most it is measured or documented to import (files_bytes, and optionally files_count,
    each with its reason); it returns files, if at all, in its reply."""
    count = lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0      # noqa: E731
    if not isinstance(reads, dict) or not (isinstance(reads.get('reads_by'), str) and reads['reads_by'].strip()):
        return False
    if reads.get('form') == 'branch':
        return set(reads) == {'form', 'reads_by'} and not access['returns_files']
    if reads.get('form') == 'import':
        keys, counted = {'form', 'reads_by', 'files_bytes', 'files_bytes_reason'}, {'files_count', 'files_count_reason'}
        reason = lambda k: isinstance(reads.get(k), str) and bool(reads[k].strip())      # noqa: E731
        return (set(reads) in (keys, keys | counted) and count(reads['files_bytes']) and reason('files_bytes_reason')
                and ('files_count' not in reads or (count(reads['files_count']) and reason('files_count_reason'))))
    back = {'returns_branch', 'returns_part_lines', 'returns_binary'}
    keys = {'form', 'reads_by', 'part_bytes', 'files_bytes', 'files_bytes_reason'}
    return (reads.get('form') == 'archive' and access['returns_files']
            and set(reads) in (keys, keys | back)
            and count(reads['part_bytes']) and count(reads['files_bytes'])
            and isinstance(reads['files_bytes_reason'], str) and bool(reads['files_bytes_reason'].strip())
            and ('returns_branch' not in reads
                 or (isinstance(reads['returns_branch'], str)
                     and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', reads['returns_branch']) is not None
                     and reads['returns_branch'] not in ('main', 'master')
                     and count(reads['returns_part_lines']) and isinstance(reads['returns_binary'], bool))))


def _validate_catalog_tables(doc):
    """The catalog-wide model tables: `families` (model_resolution) and `calibration_panel` (calibration/measurements.py)."""
    models = {k for k, v in (doc.get('models') or {}).items() if isinstance(v, dict)}
    families = doc.get('families')
    if not valid_public_declaration(families) or not isinstance(families.get('rows'), list):
        raise ValueError('accounts.json needs families {rows: [{pattern, models}]} as a dated maintainer declaration')
    for i, entry in enumerate(families['rows']):
        if not isinstance(entry, dict) or not isinstance(entry.get('pattern'), str) or not isinstance(entry.get('models'), list):
            raise ValueError(f'families.rows[{i}] needs a pattern and a models list')
        try:
            re.compile(entry['pattern'])
        except re.error as exc:
            raise ValueError(f'families.rows[{i}].pattern {entry["pattern"]!r} is not a regular expression: {exc}') from None
        unknown = [m for m in entry['models'] if m not in models]
        if unknown:
            raise ValueError(f'families.rows[{i}] ({entry["pattern"]}) names models without a row: {", ".join(map(str, unknown))}')
        if entry.get('size') not in model_resolution.FAMILY_SIZES:
            raise ValueError(f'families.rows[{i}] ({entry["pattern"]}) needs a size, one of '
                             f'{", ".join(model_resolution.FAMILY_SIZES)} (calibration/series.py)')
        if not all(isinstance(entry.get(k), str) and entry[k].strip() for k in ('maker', 'product', 'line')):
            raise ValueError(f'families.rows[{i}] ({entry["pattern"]}) needs a maker, a product and a line '
                             '(calibration/series.py: the relatives of a row)')
    by_pattern = {e['pattern']: e for e in families['rows']}
    for i, entry in enumerate(families['rows']):
        if 'tier_up' in entry and (entry['size'] != 'small' or (by_pattern.get(entry['tier_up']) or {}).get('size') != 'full'):
            raise ValueError(f'families.rows[{i}] ({entry["pattern"]}) tier_up must be on a small row and name the pattern '
                             f'of a full row: {entry["tier_up"]!r}')
        if ('tier_up' in entry) != ('tier_up_version' in entry) or entry.get('tier_up_version', 'same') not in ('same', 'nearest'):
            raise ValueError(f'families.rows[{i}] ({entry["pattern"]}) tier_up needs tier_up_version `same` or `nearest` '
                             'and tier_up_version needs tier_up')
        older = entry.get('tier_up_older')
        if older is not None:
            larger = (by_pattern.get(entry.get('tier_up')) or {}).get('pattern')
            ok = isinstance(older, dict) and bool(older) and larger is not None and all(
                k in models and k not in entry['models'] and re.search(entry['pattern'], k)
                and isinstance(rel, dict) and set(rel) == {'model', 'version'} and rel['model'] in models
                and re.search(larger, rel['model']) and rel['version'] in ('same', 'nearest') for k, rel in older.items())
            if not ok:
                raise ValueError(f'families.rows[{i}] ({entry["pattern"]}) tier_up_older needs tier_up and maps older model '
                                 'rows of this pattern (not current members) to {model: a row of the tier_up pattern, '
                                 'version: same | nearest}')
    panel = doc.get('calibration_panel')
    if not valid_public_declaration(panel) or not isinstance(panel.get('anchor'), str) or not isinstance(panel.get('models'), list):
        raise ValueError('accounts.json needs calibration_panel {anchor, models} as a dated maintainer declaration')
    members = panel.get('members')
    if not isinstance(members, list) or not members:
        raise ValueError('calibration_panel needs `members`, the declared panel (calibration/measurements.py)')
    readings = doc.get('effort_readings')
    reads = (readings or {}).get('reads') if isinstance(readings, dict) else None
    if (not valid_public_declaration(readings) or not isinstance(reads, dict) or not reads
            or not all(isinstance(k, str) and k not in user_scores.EFFORTS and v in user_scores.MEASURED_EFFORTS
                       for k, v in reads.items())):
        raise ValueError('accounts.json needs effort_readings {reads: {effort name off the scale: the measured effort it '
                         'reads}} as a dated maintainer declaration (calibration/five_axis.py effort_readings)')
    unknown = [m for m in [panel['anchor'], *panel['models'], *members] if m not in models]
    if unknown or panel['anchor'] not in panel['models'] or not set(panel['models']) <= set(members):
        raise ValueError(f'calibration_panel anchor, models and members must be model rows, the anchor among the models '
                         f'and the models among the members' + (f' (no row: {", ".join(map(str, unknown))})' if unknown else ''))


REFERENCES = Path(__file__).resolve().parents[1] / 'references'


DRIFT_KEYS = {'drift', 'n', 'members', 'spread', 'common_shift', 'snapshot_as_of', 'fetched_as_of'}


def _drift_problem(where, d, scaled):
    """Why a `drift_correction` record is malformed, or None (calibration/refresh.py board_drift)."""
    date = lambda v: isinstance(v, str) and re.match(r'^\d{4}-\d{2}-\d{2}$', v)
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if not isinstance(d, dict) or set(d) != DRIFT_KEYS:
        return f'{where}: drift_correction has exactly {", ".join(sorted(DRIFT_KEYS))}'
    if not num(d['drift']) or not isinstance(d['n'], int) or d['n'] < 2 or not isinstance(d['members'], list) \
            or len(d['members']) != d['n']:
        return f'{where}: drift_correction needs a numeric drift and n >= 2 panel members named in members'
    spread = d['spread']
    if not (isinstance(spread, dict) and set(spread) == {'min', 'max', 'mad'} and all(num(v) for v in spread.values())
            and spread['min'] <= d['drift'] <= spread['max'] and spread['mad'] >= 0):
        return f'{where}: drift_correction.spread is {{min, max, mad}} around the drift'
    if d['common_shift'] is not (abs(d['drift']) > spread['mad']):
        return f'{where}: drift_correction.common_shift is whether |drift| is above the median absolute deviation'
    if not (date(d['snapshot_as_of']) and date(d['fetched_as_of'])):
        return f'{where}: drift_correction names both dates (snapshot_as_of, fetched_as_of)'
    if not scaled:
        return f'{where}: drift_correction on a source without a scale'
    return None


def validate_measurements_provenance(doc):
    """A measurement corrected by its board's drift states the correction in that shape, on a scaled source."""
    bad = []
    for model, row in sorted((doc.get('models') or {}).items()):
        for field, items in sorted(row.items()):
            for e in items:
                if 'drift_correction' in e:
                    scaled = bool(((doc.get('sources') or {}).get(e.get('source')) or {}).get('scale'))
                    bad.append(_drift_problem(f"models.{model}.{field} {e.get('source')}", e['drift_correction'], scaled))
    bad = [b for b in bad if b]
    if bad:
        raise ValueError('; '.join(bad))


def validate_five_axis_provenance(doc, measurements):
    """A cell source carrying drift_correction carries the one of its measurement entry, unchanged."""
    bad = []
    for model, row in sorted((doc.get('models') or {}).items()):
        entries = {e.get('source'): e for items in ((measurements.get('models') or {}).get(model) or {}).values()
                   for e in items}
        for axis, ax in sorted((row.get('axes') or {}).items()):
            for facet, cell in sorted((ax.get('facets') or {}).items()):
                for src, rec in sorted((cell.get('sources') or {}).items()):
                    if 'drift_correction' in rec and rec['drift_correction'] != (entries.get(src) or {}).get('drift_correction'):
                        bad.append(f'models.{model}.{axis}.{facet} {src}: drift_correction differs from its measurement')
    if bad:
        raise ValueError('; '.join(bad))


FLOOR_TARGETS = ('tool_operation.responsiveness', 'tool_operation')


def validate_scores_against_floors(scores, accounts, five_axis, measurements):
    """A shipped maintainer score on a row's responsiveness never contradicts a declared floor of the same row's response
    time (owner, 2026-11-19, round 7): the score's level read on the facet's level scale is no faster than the floor read
    through the time-to-first-answer transform (`models.<id>.response_time_source`). A later declaration supersedes an
    older score; the error names both. A score's key is resolved to its row first (`user_scores.resolve_model_key`: an
    alias, a provider-qualified name), as the overlay that applies it reads it, so another spelling of the row is checked
    too (round 8). A local user's score is the user's and is not checked. An ability score below a row's operating point
    is not an error: the overlay bounds it (`user_scores.operating_point_floor`)."""
    scale = ((((measurements or {}).get('sources') or {}).get('aa.ttfa') or {}).get('scale') or {})
    targets = ((five_axis or {}).get('anchor') or {}).get('targets') or {}
    keyed = {}
    for key, recs in sorted((((scores or {}).get('scores')) or {}).items()):
        keyed.setdefault(user_scores.resolve_model_key(key, accounts), []).append((key, recs))
    bad = []
    for model, spec in sorted(((accounts or {}).get('models') or {}).items()):
        floor = (spec or {}).get('response_time_source') if isinstance(spec, dict) else None
        if not isinstance(floor, dict) or not scale.get('sd_panel'):
            continue
        z_floor = (-math.log(floor['min_seconds']) - scale['anchor_raw']) / scale['sd_panel']
        for key, target in ((key, target) for key, _ in keyed.get(model, ()) for target in FLOOR_TARGETS):
            rec = ((((scores or {}).get('scores')) or {}).get(key) or {}).get(target)
            if not isinstance(rec, dict):
                continue
            z = user_scores.level_to_z(rec['level'], *user_scores.target_triad(targets, 'tool_operation', 'responsiveness'))
            named = key if key == model else f'{key} (row {model})'
            if z > z_floor + 1e-9:
                bad.append(f"user-scores.json {named} {target} level {rec['level']} ({rec.get('kind')}, {rec.get('as_of')}) reads "
                           f"responsiveness z {z:.3f}, faster than the declared floor accounts.json "
                           f"models.{model}.response_time_source ({floor['min_seconds']} s, {floor.get('as_of')}: z {z_floor:.3f})")
    if bad:
        raise ValueError('; '.join(bad))


def validate_references(directory=REFERENCES):
    """Raise ValueError naming the file and the field when a shipped reference file breaks the provenance rule."""
    directory = Path(directory)

    def read(name):
        return json.loads((directory / name).read_text(encoding='utf-8-sig'))

    for name, check in (('accounts.json', validate_accounts_provenance),
                        ('plan-templates.json', validate_plan_templates_provenance),
                        ('user-scores.json', lambda doc: user_scores.validate_document(doc, expected_kind='maintainer'))):
        try:
            check(read(name))
        except ValueError as exc:
            raise ValueError(f'{directory / name} is invalid: {exc}') from None
    f = directory / 'five-axis-scores.json'
    if f.is_file():
        scores = read(f.name)
        try:
            validate_fixed_figures(scores)
            validate_scores_against_floors(read('user-scores.json'), read('accounts.json'), scores,
                {'sources': {'aa.ttfa': {'scale': scores.get('response_floor_scale', {})}}})
        except ValueError as exc:
            raise ValueError(f'{f} is invalid: {exc}') from None


def validate_fixed_figures(doc):
    """The current values, not a comparison with a generator or a fetch, are the release inputs."""
    def cited(rec):
        if not isinstance(rec, dict) or not _ISO_DATE.fullmatch(str(rec.get('as_of') or '')):
            return False
        return str(rec.get('url') or '').startswith('https://') or (
            rec.get('kind') == 'maintainer' and bool(rec.get('statement') or rec.get('method')))

    def require(ok, where):
        if not ok:
            raise ValueError(f'{where} needs a dated source (HTTPS URL or dated maintainer declaration)')

    def numeric_tree(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                yield from numeric_tree(child, f'{path}.{key}')
        elif value is not None:
            require(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value), path)
            yield path, value

    for name, row in (doc.get('models') or {}).items():
        where = f'models.{name}'
        inherited = row.get('inherited_figures') or {}
        explicit = row.get('figure_sources') or {}
        baseline = doc.get('fixed_baseline')
        duration = row.get('duration_multiplier') or {}
        values = []
        for effort, value in (duration.get('by_effort') or {}).items():
            key = f'duration_multiplier.by_effort.{effort}'
            require(bool((duration.get('basis_by_effort') or {}).get(effort, {}).get('method')), f'{where}.{key} basis')
            require(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0,
                    f'{where}.{key}')
            values.append((key, value))
        for category, cell in (row.get('axes') or {}).items():
            prefix = f'axes.{category}'
            for key in ('value', 'by_effort', 'by_level'):
                # Tier-level cells may also carry descriptive metadata outside the numeric effort map.
                datum = cell.get(key)
                if key == 'by_level' and isinstance(datum, dict):
                    for level, spec in datum.items():
                        for field in ('value', 'by_effort'):
                            values.extend(numeric_tree((spec or {}).get(field), f'{prefix}.{key}.{level}.{field}'))
                else:
                    values.extend(numeric_tree(datum, f'{prefix}.{key}'))
            for facet, sub in (cell.get('facets') or {}).items():
                for key in ('value', 'by_effort'):
                    values.extend(numeric_tree(sub.get(key), f'{prefix}.facets.{facet}.{key}'))
        hourly = row.get('usd_per_hour') or {}
        if hourly.get('value') is not None:
            values.extend(numeric_tree(hourly['value'], 'usd_per_hour.value'))
        for key, value in values:
            if key == 'usd_per_hour.value' and (key not in inherited and any(cited(rec) and rec.get('value') == value
                                                              for rec in (hourly.get('sources') or {}).values())):
                continue
            digest = hashlib.sha256(json.dumps([key, value], separators=(',', ':')).encode()).hexdigest()
            require(cited(explicit.get(key)) or (cited(baseline) and inherited.get(key) == digest), f'{where}.{key}')
    for family, plans in (doc.get('capacity') or {}).items():
        for plan, windows in plans.items():
            for wid, row in windows.items():
                if row.get('capacity_usd') is not None:
                    require(any(cited(r) for r in row.get('sources') or ()), f'capacity.{family}.{plan}.{wid}')
    for family, models in (doc.get('quota_weights') or {}).items():
        for model, windows in models.items():
            for wid, row in windows.items():
                value = row.get('value')
                require(cited(row) and not isinstance(value, bool) and isinstance(value, (int, float))
                        and math.isfinite(value) and value > 0, f'quota_weights.{family}.{model}.{wid}')
