"""Resolve YAML environment references without persisting resolved credentials."""
from __future__ import annotations

import os
import re

_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_environment(value):
    """Match LLMConfig semantics: unset ${VAR} expands to an empty string."""
    if isinstance(value, str):
        return _PLACEHOLDER.sub(lambda match: os.environ.get(match[1], ""), value)
    if isinstance(value, dict):
        return {key: expand_environment(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_environment(item) for item in value]
    return value
