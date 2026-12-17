"""
Utility functions for Open edX AI Extensions.
"""

from types import GeneratorType

# Standardized error message for mid-stream failures.
# This MUST match the frontend's ERROR_MESSAGES.streaming_failed for consistency.
# Keys whose values are credentials: redacted for the frontend, stripped before persisting.
SENSITIVE_KEYS = frozenset({
    "api_key",
    "apikey",
    "secret",
    "password",
    "token",
    "authorization",
})
# LiteLLM takes many credential parameters (aws_secret_access_key, vertex_credentials, azure_ad_token, ...).
SENSITIVE_SUFFIXES = ("key", "secret", "token", "password", "credential", "credentials")

STREAMING_FAILED_MESSAGE = "The AI service encountered an error while generating the response. Please try again."


def normalize_input_to_text(input_data) -> str:
    """
    Coerce input_data to a plain string suitable for use as message content.

    Handles: str, dict with 'text' key, other dicts (JSON-serialised), None.
    """
    if isinstance(input_data, str):
        return input_data
    if isinstance(input_data, dict):
        return input_data.get("text") or ""
    if input_data is None:
        return ""
    return str(input_data)


def is_generator(result):
    """
    Check if the given object is a generator.

    Args:
        result (Any): The object to check.

    Returns:
        bool: True if the object is an instance of GeneratorType, False otherwise.
    """
    return isinstance(result, GeneratorType)


def is_sensitive_key(key):
    """Whether a config key names a credential."""
    name = str(key).lower()
    return name in SENSITIVE_KEYS or name.endswith(SENSITIVE_SUFFIXES)


def strip_sensitive_config(node, _schema_properties=False):
    """
    Return a copy of a config with every sensitive key removed, at any depth.

    The keys of a JSON schema ``properties`` object are field names, not credentials, so they are kept.
    """
    if isinstance(node, dict):
        return {
            k: strip_sensitive_config(v, k == "properties" and isinstance(v, dict))
            for k, v in node.items()
            if _schema_properties or not is_sensitive_key(k)
        }
    if isinstance(node, list):
        return [strip_sensitive_config(item) for item in node]
    return node


def restore_sensitive_config(config, source):
    """Return ``config`` with the sensitive keys it lacks copied back from ``source``, where the paths match."""
    if not (isinstance(config, dict) and isinstance(source, dict)):
        return config
    restored = {k: restore_sensitive_config(v, source.get(k)) for k, v in config.items()}
    restored.update({k: v for k, v in source.items() if is_sensitive_key(k) and k not in config})
    return restored
