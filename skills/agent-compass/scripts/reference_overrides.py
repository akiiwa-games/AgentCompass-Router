"""The user's manual numeric overrides, never written or published by AgentCompass."""

import json
import math

import state_upgrade
import user_scores


def load(accounts, data, templates):
    """Read the local override document; absence means no overrides, an invalid edit names its field."""
    path = state_upgrade.state_dir() / 'reference-overrides.json'
    try:
        doc = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise ValueError(f'{path}: {exc}') from None

    def table(value, where):
        if not isinstance(value, dict):
            raise ValueError(f'{path}: {where} must be an object')
        return value.items()

    def positive(value, where):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError(f'{path}: {where} needs a finite positive number')

    public = data
    def unknown(where):
        raise ValueError(f'{path}: unknown key {where}')

    models = set((data.get('models') or {})) | set((accounts.get('models') or {}))
    capacity = public.get('capacity') or {}
    extra = accounts.get('plan_templates') or {}
    families = set(templates) | set(capacity) | set(extra) | set(public.get('quota_weights') or {})
    def windows(family, plan):
        result = set((capacity.get(family, {}).get(plan) or {}))
        domain = {**templates.get(family, {}), **extra.get(family, {})}
        entry = domain.get(plan) or {}
        entry = domain.get(entry.get('alias'), entry)
        result.update(entry.get('windows') or {})
        if entry.get('capacity_unpublished'):
            result.add('allowance')
        return result

    for k, section in table(doc, 'document'):
        if k not in {'models', 'capacity', 'quota_weights'}:
            raise ValueError(f'{path}: unknown section {k}')
        for name, values in table(section, k):
            if name not in (models if k == 'models' else families):
                unknown(f'{k}.{name}')
            domain = set(templates.get(name, {})) | set(extra.get(name, {})) | set(capacity.get(name, {}))
            for field, item in table(values, f'{k}.{name}'):
                label = f'{k}.{name}.{field}'
                if k == 'models' and field == 'usd_per_hour':
                    positive(item, label)
                elif k == 'models' and field != 'duration':
                    raise ValueError(f'{path}: unknown field {label}')
                else:
                    if k == 'capacity' and field not in domain:
                        unknown(label)
                    if k == 'quota_weights' and field not in models:
                        unknown(label)
                    leaves = (set(user_scores.EFFORTS) if k == 'models' else windows(name, field) if k == 'capacity'
                              else {'*'}.union(*(windows(name, plan) for plan in domain)))
                    for leaf, value in table(item, label):
                        if leaf not in leaves:
                            unknown(f'{label}.{leaf}')
                        positive(value, f'{label}.{leaf}')
    return doc
