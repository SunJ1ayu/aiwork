"""Publisher-owned conclusion metadata; shared format with the gate."""
import json
from pathlib import Path

SCHEMA = json.loads((Path(__file__).resolve().parent.parent / 'gate/publication-filter-schema.json').read_text())
FIELD = SCHEMA['field']


def publication_metadata(indices):
    rule = SCHEMA['value']
    item = rule['items']
    if (not isinstance(indices, list)
            or any(type(index) is not int or not item['minimum'] <= index <= item['maximum']
                   for index in indices)
            or (rule['uniqueItems'] and len(set(indices)) != len(indices))):
        raise ValueError('invalid publication downgrade indices')
    return {FIELD: list(indices)}
