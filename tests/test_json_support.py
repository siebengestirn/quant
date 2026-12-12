"""Tests for the shared strict JSON duplicate-key hook."""

from __future__ import annotations

import json

import pytest

from nirnay.contracts import json_support as support


def test_reject_duplicate_keys_reports_the_key() -> None:
    """Nested duplicate keys fail with the same diagnostic everywhere."""
    payload = '{"a": {"b": 1, "b": 2}}'
    with pytest.raises(ValueError, match="duplicate JSON key: b"):
        json.loads(payload, object_pairs_hook=support.reject_duplicate_keys)


def test_reject_duplicate_keys_keeps_unique_objects() -> None:
    """A valid object is returned unchanged."""
    result = json.loads(
        '{"a": 1, "b": [2, 3]}',
        object_pairs_hook=support.reject_duplicate_keys,
    )
    assert result == {"a": 1, "b": [2, 3]}
