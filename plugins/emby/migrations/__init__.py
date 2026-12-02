"""Migrations for Emby-owned archive projection metadata.

These functions transform JSON metadata only.  They never move or rename
media files; the archive engine retains ownership of the physical layout.
"""
from __future__ import annotations

import copy

CURRENT_SCHEMA_VERSION = 1


def migrate_archive(data) -> dict:
    """Return an independent schema-v1 metadata mapping.

    ``None`` and empty legacy metadata become the minimal v1 object.  Legacy
    mappings without a version (or explicitly marked version 0) retain every
    key while receiving the v1 marker.  Future or malformed versions fail
    closed rather than being destructively interpreted as v1.
    """
    if data is None:
        return {"schema_version": CURRENT_SCHEMA_VERSION}
    if not isinstance(data, dict):
        raise ValueError("archive metadata must be an object or null")
    if not data:
        return {"schema_version": CURRENT_SCHEMA_VERSION}
    migrated = copy.deepcopy(data)
    version = migrated.get("schema_version", 0)
    if type(version) is not int or version < 0:
        raise ValueError("invalid archive schema_version")
    if version > CURRENT_SCHEMA_VERSION:
        raise ValueError("unsupported future archive schema_version")
    if version == 0:
        migrated["schema_version"] = CURRENT_SCHEMA_VERSION
    return migrated


__all__ = ["CURRENT_SCHEMA_VERSION", "migrate_archive"]
