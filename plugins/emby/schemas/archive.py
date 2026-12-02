"""Versioned Emby archive card schema and validation."""
import json
from collections.abc import Mapping

from ..migrations import migrate_archive


def _json(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError('archive card data must be finite JSON') from exc
    if len(encoded.encode('utf-8')) > 65536:
        raise ValueError('archive card data exceeds 64 KiB')
    return json.loads(encoded)


def validate(value):
    """Migrate and validate the provider-owned v1 projection without mutating input."""
    if not isinstance(value, Mapping):
        raise ValueError('archive card data must be an object')
    migrated = migrate_archive(dict(value))
    if not isinstance(migrated, dict) or type(migrated.get('schema_version')) is not int:
        raise ValueError('archive migration returned an invalid schema')
    if migrated['schema_version'] != 1:
        raise ValueError('unsupported Emby archive schema')
    card = migrated.get('card')
    compatibility = migrated.get('compatibility')
    if not isinstance(card, Mapping) or not isinstance(compatibility, Mapping):
        raise ValueError('Emby archive projection needs card and compatibility objects')
    for key in ('title', 'author', 'plot'):
        if not isinstance(compatibility.get(key), str):
            raise ValueError('invalid compatibility field: ' + key)
    poster_url = compatibility.get('poster_url')
    if poster_url is not None and not isinstance(poster_url, str):
        raise ValueError('poster_url must be a string or null')
    for key in ('title', 'author', 'plot'):
        text = card.get(key)
        if not isinstance(text, str):
            raise ValueError('invalid Emby card field: ' + key)
    _json(migrated)
    return migrated
