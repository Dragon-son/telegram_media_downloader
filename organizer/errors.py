"""Public domain failures; safe for a management layer to render as messages."""


class OrganizerError(ValueError):
    """Invalid input or failed, unpublished archive operation."""


class PluginValidationError(OrganizerError):
    """A script violates the restricted rule language."""


class PluginExecutionError(OrganizerError):
    """A rule failed in its isolated worker process."""


class PluginTimeoutError(PluginExecutionError):
    """The wall-clock execution deadline was exceeded."""


class PluginNotFoundError(OrganizerError, KeyError):
    """Unknown stable plugin ID or immutable version."""


class VersionConflictError(OrganizerError):
    """An optimistic edit used a stale version."""
