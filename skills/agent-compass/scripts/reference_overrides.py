"""The user's manual numeric overrides, never written or published by AgentCompass."""

import json
import math

import state_upgrade


def load():
    """Read the local override document; absence means no overrides, an invalid edit names its field."""
    path = state_upgrade.state_dir() / 'reference-overrides.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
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

    for k, section in table(data, 'document'):
        if k not in {'models', 'capacity', 'quota_weights'}:
            raise ValueError(f'{path}: unknown section {k}')
        for name, values in table(section, k):
            for field, item in table(values, f'{k}.{name}'):
                label = f'{k}.{name}.{field}'
                if k == 'models' and field == 'usd_per_hour':
                    positive(item, label)
                elif k == 'models' and field != 'duration':
                    raise ValueError(f'{path}: unknown field {label}')
                else:
                    for leaf, value in table(item, label):
                        positive(value, f'{label}.{leaf}')
    return data
