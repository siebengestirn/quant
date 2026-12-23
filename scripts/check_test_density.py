#!/usr/bin/env python3
"""Enforce at least one independent test case per 100 production code lines.

The versioned policy binds each language to production roots and directly
related test evidence. Python counts active static test functions after the
research deselection inventory. Native tests count explicit test/check calls.
The ratio is a coverage floor, not proof of correctness or production quality.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

POLICY_PATH = Path("contracts/test-density-policy.json")
INVENTORY_PATH = Path("contracts/inventories/TEST-POLICY-INVENTORY.json")
_NATIVE_CHECK = re.compile(
    r"^\s*(?:Check|ExpectThrow|REQUIRE|CHECK|ASSERT_[A-Z]+|EXPECT_[A-Z]+|"
    r"TEST(?:_F|_P)?|TEST_CASE)\s*\("
)
_GROUP_FIELDS = {
    "code_extensions",
    "code_paths",
    "counter",
    "name",
    "test_extensions",
    "test_paths",
}


def _load_policy(root: Path) -> dict:
    path = root / POLICY_PATH
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("test density policy must be an object")
    if value.get("schema_version") != 1:
        raise ValueError("unsupported test density policy schema")
    if value.get("minimum_tests_per_100_code_lines") != 1:
        raise ValueError("test density floor must be exactly one per 100 lines")
    groups = value.get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("test density policy requires language groups")
    names = set()
    for group in groups:
        if not isinstance(group, dict) or set(group) != _GROUP_FIELDS:
            raise ValueError("test density group has missing or unknown fields")
        if group["name"] in names:
            raise ValueError("duplicate test density language group")
        names.add(group["name"])
        if group["counter"] not in {"python_tests", "native_checks"}:
            raise ValueError("unknown test density counter")
        for field in (
            "code_extensions",
            "code_paths",
            "test_extensions",
            "test_paths",
        ):
            if not isinstance(group[field], list) or not group[field]:
                raise ValueError(f"{field} must be a non-empty list")
            if any(
                not isinstance(item, str) or not item for item in group[field]
            ):
                raise ValueError(f"{field} entries must be non-empty strings")
        if group["counter"] == "python_tests" and group["test_extensions"] != [
            ".py"
        ]:
            raise ValueError("Python test counter requires .py test files")
        if group["counter"] == "native_checks" and not set(
            group["test_extensions"]
        ) <= {".cpp", ".hpp", ".h"}:
            raise ValueError("native counter requires native test files")
    return value


def _safe_relative(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("test density paths must be repository-relative")
    return path


def _files(root: Path, paths: list[str], extensions: list[str]) -> list[Path]:
    suffixes = set(extensions)
    selected = []
    for item in paths:
        base = root / _safe_relative(item)
        if base.is_symlink():
            raise ValueError(f"test density path is redirected: {item}")
        if base.is_file():
            if base.suffix in suffixes:
                selected.append(base)
            continue
        if not base.is_dir():
            raise ValueError(f"test density path is missing: {item}")
        for path in base.rglob("*"):
            if path.is_symlink():
                continue
            if not path.is_file() or path.suffix not in suffixes:
                continue
            if any(
                part.startswith(".") or part == "__pycache__"
                for part in path.relative_to(base).parts
            ):
                continue
            selected.append(path)
    return sorted(set(selected))


def _code_lines(path: Path) -> int:
    return sum(
        bool(line.strip())
        for line in path.read_text(encoding="utf-8").splitlines()
    )


def _deselected(root: Path) -> dict[str, set[str]]:
    path = root / INVENTORY_PATH
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    modules = value.get("modules", {})
    return {
        name: set(entry.get("deselect", [])) for name, entry in modules.items()
    }


def _inventory_name(root: Path, path: Path) -> str:
    relative = path.relative_to(root).as_posix()
    prefix = "tests/research/"
    if relative.startswith(prefix):
        return "research/python/tests/" + relative[len(prefix) :]
    return relative


def _python_tests(root: Path, paths: list[Path]) -> int:
    deselected = _deselected(root)
    total = 0
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        excluded = deselected.get(_inventory_name(root, path), set())

        def visit(
            body: list[ast.stmt],
            parents: tuple[str, ...],
            *,
            excluded: set[str] = excluded,
        ) -> None:
            nonlocal total
            for node in body:
                if isinstance(node, ast.ClassDef):
                    visit(node.body, (*parents, node.name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name.startswith("test_"):
                        qualified = "::".join((*parents, node.name))
                        if qualified not in excluded:
                            total += 1

        visit(tree.body, ())
    return total


def _native_checks(paths: list[Path]) -> int:
    return sum(
        bool(_NATIVE_CHECK.match(line))
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
    )


def evaluate(root: Path) -> list[dict]:
    """Return one independently checked density result per language group."""
    policy = _load_policy(root)
    results = []
    for group in policy["groups"]:
        code_files = _files(root, group["code_paths"], group["code_extensions"])
        test_files = _files(root, group["test_paths"], group["test_extensions"])
        code_lines = sum(_code_lines(path) for path in code_files)
        required = (code_lines + 99) // 100
        if group["counter"] == "python_tests":
            tests = _python_tests(root, test_files)
        else:
            tests = _native_checks(test_files)
        ratio = tests / (code_lines / 100) if code_lines else 0.0
        results.append(
            {
                "name": group["name"],
                "code_files": len(code_files),
                "code_lines": code_lines,
                "required_tests": required,
                "test_files": len(test_files),
                "test_cases": tests,
                "tests_per_100_code_lines": ratio,
                "status": "PASS" if tests >= required else "FAIL",
            }
        )
    return results


def density_errors(root: Path) -> list[str]:
    """Return fail-closed policy and density errors for style enforcement."""
    try:
        results = evaluate(root)
    except (
        OSError,
        UnicodeError,
        ValueError,
        SyntaxError,
        json.JSONDecodeError,
    ) as exc:
        return [f"test-density: {exc}"]
    return [
        f"{result['name']}: {result['test_cases']} tests for "
        f"{result['code_lines']} code lines; "
        f"{result['required_tests']} required"
        for result in results
        if result["status"] != "PASS"
    ]


def main() -> int:
    """Run the density policy for one repository root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", default=str(Path(__file__).resolve().parents[1])
    )
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()
    try:
        results = evaluate(Path(args.root).resolve())
    except (
        OSError,
        UnicodeError,
        ValueError,
        SyntaxError,
        json.JSONDecodeError,
    ) as exc:
        print(f"test-density: FAIL: {exc}")
        return 1
    for result in results:
        print(
            f"{result['name']}: {result['status']} "
            f"tests={result['test_cases']} required={result['required_tests']} "
            f"code_lines={result['code_lines']}"
        )
    if args.json_out:
        output = Path(args.json_out)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(results, indent=2) + "\n", encoding="utf-8"
        )
    return 1 if any(item["status"] != "PASS" for item in results) else 0


if __name__ == "__main__":
    sys.exit(main())
