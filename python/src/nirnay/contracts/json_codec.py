"""Strict JSON decoding for untrusted provider and persistence payloads.

This module is a thin adapter over the repository's single strict decoder,
:func:`nirnay.contracts.canonical_json.strict_json_loads`. It exists so trust
boundaries that report :class:`nirnay.errors.IntegrityError` (rather than
``ValidationError``) can share exactly the same parsing rules instead of
carrying a second implementation that could drift.

There is deliberately one decoder: duplicate object members and non-finite
constants are refused everywhere.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from nirnay.contracts.canonical_json import (
    strict_json_loads as _strict_json_loads,
)
from nirnay.errors import IntegrityError, ValidationError


def strict_json_loads(
    payload: str | bytes | bytearray,
    *,
    parse_float: Callable[[str], Any] = float,
    parse_int: Callable[[str], Any] = int,
) -> Any:
    """Decode JSON while rejecting duplicate object members and NaN/Infinity."""
    try:
        return _strict_json_loads(payload, parse_float=parse_float, parse_int=parse_int)
    except ValidationError as exc:
        raise IntegrityError(str(exc)) from exc
