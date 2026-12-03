"""Generic option transport; domain defaults and validation live in packages."""
import copy
import json
import re
from collections.abc import Mapping

from organizer.packages import PackageCatalog

from .errors import ValidationError

_RESERVED = frozenset(('plugin_version', 'authors', 'expected_media_count', 'expected_media_ids'))
_SECRET_PARTS = ('password', 'secret', 'token', 'credential', 'session', 'authorization', 'cookie', 'api_hash')


def _catalog(catalog=None):
    # Legacy injected engines may be broad mocks; their auto-created attributes
    # are not package catalogs and must not decide ownership or validation.
    return catalog if isinstance(catalog, PackageCatalog) else PackageCatalog()


def bounded_options(options):
    if not isinstance(options, Mapping):
        raise ValidationError('plugin_options 必须是 JSON 对象')
    value = copy.deepcopy(dict(options))
    if any(not isinstance(key, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', key)
           or key in _RESERVED or any(word in key.lower() for word in _SECRET_PARTS)
           for key in value):
        raise ValidationError('plugin_options 包含保留字段或不安全字段')
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValidationError('plugin_options 必须为有限 JSON 数据') from exc
    if len(encoded.encode('utf-8')) > 65536:
        raise ValidationError('plugin_options 超过大小限制')
    # YAML round-trip scalars are JSON-compatible subclasses, but the worker
    # accepts only builtin JSON values. Normalize before the very first parse.
    return json.loads(encoded)


def fields(identifier, catalog=None):
    package = _catalog(catalog).for_rule(identifier) if identifier else None
    values = package.manifest.get('channel_fields', []) if package else []
    return [field for field in values if isinstance(field, dict) and isinstance(field.get('key'), str)]


def legacy_fields(catalog=None):
    result = {}
    for descriptor in _catalog(catalog).list():
        for field in descriptor.get('channel_fields', []):
            key = field.get('legacy_key')
            if key:
                result[key] = copy.deepcopy(field.get('default'))
    return result


def aliases(identifier, options, catalog=None):
    return {field['legacy_key']: copy.deepcopy(options.get(field['key'], field.get('default')))
            for field in fields(identifier, catalog) if field.get('legacy_key')}


def validate_options(identifier, options, catalog=None):
    clean = bounded_options(options)
    package = _catalog(catalog).for_rule(identifier) if identifier else None
    if not package:
        return clean
    validator = getattr(package.hooks, 'validate_options', None)
    if not callable(validator):
        if clean:
            raise ValidationError('插件未声明可配置参数')
        return clean
    try:
        return bounded_options(validator(clean))
    except ValidationError:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise ValidationError('插件参数验证失败：' + str(exc)) from exc


def channel_options(channel, catalog=None, state_dir=None):
    """Resolve one channel, without rewriting legacy configuration or old jobs."""
    catalog = _catalog(catalog)
    identifier = channel.get('organizer') or ''
    if not identifier:
        return {}
    package = catalog.for_rule(identifier)
    explicit = bounded_options(channel.get('plugin_options') or {})
    defaults = {}
    if package and state_dir is not None:
        defaults = package.data(state_dir).read_json('settings', 'options.json', {})
        defaults = bounded_options(defaults)
    merged = dict(defaults)
    for field in fields(identifier, catalog):
        legacy = field.get('legacy_key')
        if legacy and legacy in channel and field['key'] not in explicit:
            merged[field['key']] = channel[legacy]
    merged.update(explicit)
    candidate = dict(channel, plugin_options=merged)
    reader = getattr(package.hooks, 'channel_options', None) if package else None
    if callable(reader):
        try:
            merged = reader(candidate)
        except (ValueError, TypeError, KeyError) as exc:
            raise ValidationError('插件频道参数无效：' + str(exc)) from exc
    return validate_options(identifier, merged, catalog)


def channel_patch(existing, patch, catalog=None, state_dir=None):
    """Migrate declared legacy aliases and validate before any configuration write."""
    catalog = _catalog(catalog)
    identifier = patch.get('organizer', existing.get('organizer') or '') or ''
    changed = identifier != (existing.get('organizer') or '')
    overrides = {} if changed else bounded_options(existing.get('plugin_options') or {})
    # Adopt legacy values once, preserving the original effective setting.
    if not changed:
        for field in fields(identifier, catalog):
            legacy = field.get('legacy_key')
            if legacy and legacy in existing and field['key'] not in overrides:
                overrides[field['key']] = existing[legacy]
    incoming = bounded_options(patch.get('plugin_options') or {}) if 'plugin_options' in patch else {}
    for field in fields(identifier, catalog):
        legacy = field.get('legacy_key')
        if legacy and legacy in patch:
            key = field['key']
            if key in incoming and incoming[key] != patch[legacy]:
                raise ValidationError('旧参数别名与 plugin_options 冲突')
            incoming[key] = patch[legacy]
    overrides.update(incoming)
    if not identifier:
        overrides = {}
    candidate = dict(existing)
    candidate.update(patch)
    candidate['organizer'] = identifier
    candidate['plugin_options'] = overrides
    # Canonical options are authoritative; no stale alias may override them.
    for legacy in legacy_fields(catalog):
        candidate.pop(legacy, None)
    effective = channel_options(candidate, catalog, state_dir)
    result = dict(patch, plugin_options=overrides)
    for legacy, default in legacy_fields(catalog).items():
        if legacy in existing or legacy in patch or not identifier:
            result[legacy] = copy.deepcopy(aliases(identifier, effective, catalog).get(legacy, default))
    return result


def snapshot_options(snapshot, catalog=None):
    """Read frozen options, translating aliases only for pre-canonical jobs."""
    if 'plugin_options' in snapshot:
        # Presence, not truthiness, is authoritative: even {} must not acquire
        # current provider defaults or stale aliases when an old job is read.
        return bounded_options(snapshot['plugin_options'])
    # Legacy snapshots have no canonical options. Resolve only their saved
    # fields and package-owned compatibility defaults, never live settings.
    return channel_options(snapshot, catalog)


def canonical_policy(snapshot, catalog=None):
    """Compare old/new policy representations without requeueing equivalent work."""
    catalog = _catalog(catalog)
    result = copy.deepcopy(dict(snapshot))
    if result.get('organizer'):
        result['plugin_options'] = snapshot_options(result, catalog)
    else:
        result.pop('plugin_options', None)
    for legacy in legacy_fields(catalog):
        result.pop(legacy, None)
    return result
