from __future__ import annotations

import hashlib
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from nirnay.contracts.canonical_json import (
    canonical_json_bytes,
    strict_json_loads,
)
from nirnay.errors import ValidationError

_SCHEMA_RESOURCE = files(__package__).joinpath("schemas/research-intent-v1.schema.json")
_SCHEMA = strict_json_loads(_SCHEMA_RESOURCE.read_bytes())
Draft202012Validator.check_schema(_SCHEMA)
_VALIDATOR = Draft202012Validator(_SCHEMA)


def validate_research_intent(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError("research intent must be a JSON object")
    errors = sorted(
        _VALIDATOR.iter_errors(value),
        key=lambda error: (list(error.absolute_path), error.message),
    )
    if errors:
        error = errors[0]
        path = ".".join(str(part) for part in error.absolute_path) or "$"
        raise ValidationError(f"research intent {path}: {error.message}")
    if value["expires_at_ns"] <= value["created_at_ns"]:
        raise ValidationError("research intent expiry must be after creation")
    return value


def load_research_intent(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    try:
        value = strict_json_loads(source.read_bytes())
    except OSError as exc:
        raise ValidationError(f"cannot read research intent: {source}") from exc
    return validate_research_intent(value)


def research_intent_digest(value: Mapping[str, Any]) -> str:
    validated = validate_research_intent(dict(value))
    return hashlib.sha256(canonical_json_bytes(validated)).hexdigest()
