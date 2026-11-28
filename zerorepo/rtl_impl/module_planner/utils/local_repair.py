"""Bounded, stage-specific repairs with explicit targets and whole-artifact validation."""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from pydantic import BaseModel

from .json_repair import strip_code_fences


REPAIR_POLICY_VERSION = "local_repair_v1"


def fingerprint(value: Any) -> str:
    def encode(item):
        if isinstance(item, BaseModel):
            return item.model_dump(mode="json")
        raise TypeError(f"Unsupported fingerprint value: {type(item).__name__}")
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=encode)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strict_json(raw: Any) -> Any:
    """Never auto-close a truncated object or accept a valid prefix as a candidate."""
    if isinstance(raw, BaseModel):
        return raw.model_dump(mode="json")
    if isinstance(raw, (dict, list)):
        return copy.deepcopy(raw)
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError(f"Invalid JSON numeric constant: {value}")
    from zerorepo.rtl_impl.json_output import escape_invalid_json_backslashes
    text = escape_invalid_json_backslashes(strip_code_fences(str(raw)))
    return json.loads(text, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
