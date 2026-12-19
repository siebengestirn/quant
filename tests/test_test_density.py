"""Tests for the language-aware one-test-per-100-lines policy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts import check_test_density

ROOT = Path(__file__).resolve().parents[1]


def _write_policy(root: Path, group: dict) -> None:
    path = root / "contracts" / "test-density-policy.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "minimum_tests_per_100_code_lines": 1,
                "groups": [group],
            }
        )
    )


def _group(counter: str = "python_tests") -> dict:
    native = counter == "native_checks"
    return {
        "name": "example",
        "code_paths": ["src"],
        "code_extensions": [".cpp"] if native else [".py"],
        "test_paths": ["tests"],
        "test_extensions": [".cpp"] if native else [".py"],
        "counter": counter,
    }


def _code_lines(count: int) -> str:
    return "".join(f"value_{index} = {index}\n" for index in range(count))


def test_repository_satisfies_every_language_density_floor() -> None:
    """Every configured production language exceeds the binding minimum."""
    results = check_test_density.evaluate(ROOT)
    assert {item["name"] for item in results} == {
        "python",
        "cpp",
        "q",
        "postgresql",
        "shell",
    }
    assert all(item["status"] == "PASS" for item in results)
    assert all(item["test_cases"] >= item["required_tests"] for item in results)


def test_density_rejects_a_test_shortfall(tmp_path: Path) -> None:
    """One hundred and one code lines require more than one test."""
    _write_policy(tmp_path, _group())
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "code.py").write_text(_code_lines(101))
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_code.py").write_text("value = 1\n")
    result = check_test_density.evaluate(tmp_path)[0]
    assert result["required_tests"] == 2
    assert result["test_cases"] == 0
    assert result["status"] == "FAIL"


def test_deselected_research_tests_do_not_count(tmp_path: Path) -> None:
    """Withdrawn synthetic tests cannot inflate active test evidence."""
    _write_policy(tmp_path, _group())
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "code.py").write_text(_code_lines(100))
    test_dir = tmp_path / "tests" / "research"
    test_dir.mkdir(parents=True)
    (test_dir / "test_code.py").write_text(
        "def test_active():\n    pass\n\ndef test_withdrawn():\n    pass\n"
    )
    inventory = tmp_path / check_test_density.INVENTORY_PATH
    inventory.parent.mkdir(parents=True)
    inventory.write_text(
        json.dumps(
            {
                "modules": {
                    "research/python/tests/test_code.py": {
                        "deselect": ["test_withdrawn"]
                    }
                }
            }
        )
    )
    result = check_test_density.evaluate(tmp_path)[0]
    assert result["required_tests"] == 1
    assert result["test_cases"] == 1
    assert result["status"] == "PASS"


def test_native_checks_and_missing_paths_fail_closed(tmp_path: Path) -> None:
    """Native checks satisfy the floor and redirected roots are rejected."""
    _write_policy(tmp_path, _group("native_checks"))
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "code.cpp").write_text(_code_lines(100))
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "code_tests.cpp").write_text(
        "void Example() {\n  Check(true);\n}\n"
    )
    result = check_test_density.evaluate(tmp_path)[0]
    assert result["test_cases"] == 1
    assert result["status"] == "PASS"
    group = _group()
    group["code_paths"] = ["../outside"]
    _write_policy(tmp_path, group)
    with pytest.raises(ValueError, match="repository-relative"):
        check_test_density.evaluate(tmp_path)
