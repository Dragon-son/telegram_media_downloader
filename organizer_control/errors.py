"""Shared typed errors translated to JSON by the web adapter."""


class ControlError(Exception):
    status_code = 400


class ValidationError(ControlError):
    pass


class ConflictError(ControlError):
    status_code = 409


class NotFoundError(ControlError):
    status_code = 404


class UnavailableError(ControlError):
    status_code = 503


class RateLimitedError(UnavailableError):
    status_code = 429

    def __init__(self, message, retry_after):
        super().__init__(message)
        self.retry_after = retry_after


class AuthorizationError(ControlError):
    status_code = 401
