"""Emby plugin option schema and validation."""
from collections.abc import Mapping

RATING_OPTIONS = ('', 'G', 'PG', 'PG-13', 'R', 'NC-17', 'TV-Y', 'TV-Y7', 'TV-G', 'TV-PG', 'TV-14', 'TV-MA')
DEFAULT_OPTIONS = {'rating': ''}


def validate(value):
    if not isinstance(value, Mapping):
        raise ValueError('Emby options must be an object')
    unknown = set(value) - {'rating'}
    if unknown:
        raise ValueError('unsupported Emby options: ' + ', '.join(sorted(str(key) for key in unknown)))
    rating = value.get('rating', DEFAULT_OPTIONS['rating'])
    if not isinstance(rating, str) or rating not in RATING_OPTIONS:
        raise ValueError('invalid Emby rating')
    return {'rating': rating}
