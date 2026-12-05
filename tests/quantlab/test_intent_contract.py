from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from nirnay.errors import ValidationError
from nirnay.research.quantlab.intent_contract import (
    load_research_intent,
    research_intent_digest,
    validate_research_intent,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "research-intent-valid.json"
CPP_VALIDATOR = Path(
    os.environ.get("QUANT_CONTRACT_BIN", str(ROOT / "build" / "quant_contract"))
)


def test_python_contract_validates_and_canonicalizes() -> None:
    value = load_research_intent(FIXTURE)
    assert validate_research_intent(value) == value
    assert research_intent_digest(value) == hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("research_only", False),
        ("quantity", True),
        ("dataset_sha256", "z" * 64),
        ("order_type", "MARKET"),
        ("expires_at_ns", 1_000_000),
        ("unexpected", "not-allowed"),
    ],
)
def test_python_contract_rejects_invalid_intents(field: str, replacement: object) -> None:
    value = json.loads(FIXTURE.read_text())
    value[field] = replacement
    with pytest.raises(ValidationError):
        validate_research_intent(value)


def test_cpp_and_python_accept_the_same_valid_intent() -> None:
    result = subprocess.run(
        [str(CPP_VALIDATOR), "validate-intent", str(FIXTURE)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {
        "research_only": True,
        "schema_version": 1,
        "valid": True,
    }


def test_cpp_rejects_expired_intent(tmp_path: Path) -> None:
    value = json.loads(FIXTURE.read_text())
    value["expires_at_ns"] = value["created_at_ns"]
    invalid = tmp_path / "expired.json"
    invalid.write_text(json.dumps(value))
    result = subprocess.run(
        [str(CPP_VALIDATOR), "validate-intent", str(invalid)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["valid"] is False


def test_packaged_and_repository_schemas_are_identical() -> None:
    packaged = (
        ROOT
        / "python"
        / "src"
        / "nirnay"
        / "research"
        / "quantlab"
        / "schemas"
        / "research-intent-v1.schema.json"
    )
    repository = ROOT / "contracts" / "research-intent-v1.schema.json"
    assert hashlib.sha256(packaged.read_bytes()).digest() == hashlib.sha256(
        repository.read_bytes()
    ).digest()
