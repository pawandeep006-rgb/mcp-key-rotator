"""Safe, user-facing exceptions."""


class RotatorError(Exception):
    """Base error whose message must not contain credentials."""


class ConfigError(RotatorError):
    """Invalid or incomplete configuration."""


class UnknownProviderError(RotatorError):
    """The requested provider is not configured."""


class UnknownKeyError(RotatorError):
    """The requested key is not configured for a provider."""


class NoEligibleKeysError(RotatorError):
    """No configured key can start a new session."""


class AdapterError(RotatorError):
    """A provider adapter could not complete an operation."""
