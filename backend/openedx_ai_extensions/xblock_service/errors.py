"""
Exceptions of the ``ai_extensions.v1`` service.

XBlocks catch these, never LiteLLM or Django exception types.
"""


class AIExtensionsError(Exception):
    """Base class of every error raised by the service."""


class ProfileNotFoundError(AIExtensionsError):
    """No profile exists with the requested slug."""


class InvalidConfigurationError(AIExtensionsError):
    """The configuration is invalid, or cannot be used with the requested action."""


class UnsupportedActionError(AIExtensionsError):
    """The profile's orchestrator does not implement the requested action."""


class InvalidSessionError(AIExtensionsError):
    """The session reach or key is invalid (see ADR 0013)."""


class LLMError(AIExtensionsError):
    """The LLM call, or the action running it, failed."""
