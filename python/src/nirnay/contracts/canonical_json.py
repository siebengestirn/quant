"""Strict compact JSON helpers used in content identities and journal records."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from nirnay.errors import ValidationError


def _check_json_value(value: Any, path: str = "$", *, allow_floats: bool = False) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if allow_floats:
            return
        raise ValidationError(f"floating-point value forbidden in canonical contract at {path}")
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValidationError(f"non-string JSON key at {path}")
            _check_json_value(child, f"{path}.{key}", allow_floats=allow_floats)
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for index, child in enumerate(value):
            _check_json_value(child, f"{path}[{index}]", allow_floats=allow_floats)
        return
    raise ValidationError(f"unsupported JSON value {type(value).__name__} at {path}")


def canonical_json_bytes(value: Any, *, allow_floats: bool = False) -> bytes:
    """Serialize compact UTF-8 JSON with lexicographic keys and no NaN/Infinity.

    Source Event Envelope v1 explicitly excludes floating point values. The
    optional float mode exists only for generic diagnostics, never for digests.
    """
    _check_json_value(value, allow_floats=allow_floats)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def serde_json_bytes(value: Any) -> bytes:
    """Serialize compact UTF-8 JSON in insertion/struct-field order.

    Rust serde_json serializes struct members in declaration order. This helper
    is reserved for wire formats whose field order is part of a byte digest,
    notably NRJ1 StoredBody. Content identities continue to use canonical JSON.
    """
    _check_json_value(value)
    return json.dumps(
        value,
        sort_keys=False,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def reject_duplicate_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            # The wording is part of the observable contract: capability and
            # capture parity tests assert the exact ``duplicate member 'x'``
            # fragment that the Rust ``serde_json`` oracle reports.
            raise ValidationError(f"duplicate member '{key}'")
        out[key] = value
    return out


def reject_non_finite_constant(value: str) -> None:
    """Refuse ``NaN``/``Infinity``/``-Infinity``, which JSON does not define."""
    raise ValidationError(f"non-standard JSON numeric constant is forbidden: {value}")


def strict_json_loads(
    raw: bytes | str | bytearray,
    *,
    parse_float: Callable[[str], Any] = float,
    parse_int: Callable[[str], Any] = int,
) -> Any:
    """Decode JSON, rejecting duplicate members and non-finite constants.

    This is the single strict decoder for the repository. Every trust boundary
    (rights registries, capture metadata, journals, NDC envelopes, research
    records) decodes through here so a duplicate member can never be coerced
    into the last-value-wins reading that turns an ``UNKNOWN`` right into a
    grant. :mod:`nirnay.contracts.json_codec` delegates here and maps failures
    to :class:`IntegrityError`; call sites that already expect ``ValidationError``
    use this function directly.
    """
    try:
        return json.loads(
            raw,
            object_pairs_hook=reject_duplicate_object_pairs,
            parse_constant=reject_non_finite_constant,
            parse_float=parse_float,
            parse_int=parse_int,
        )
    except ValidationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValidationError(f"invalid JSON: {exc}") from exc
