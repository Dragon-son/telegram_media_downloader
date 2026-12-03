"""Standard-library-only, rule-driven message archiving (Python 3.11+, POSIX)."""
from .engine import OrganizerEngine
from .errors import (
    OrganizerError,
    RuleMatchSkip,
    PluginExecutionError,
    PluginNotFoundError,
    PluginTimeoutError,
    PluginValidationError,
    VersionConflictError,
)

__all__ = [
    "OrganizerEngine", "OrganizerError", "PluginExecutionError", "PluginNotFoundError",
    "PluginTimeoutError", "PluginValidationError", "VersionConflictError", "RuleMatchSkip",
]
