#!/usr/bin/env python3
"""Binding style contract derived from references/index.md.

Every rule here maps to a curated reference:
  cppguide.html / pyguide.html / shellguide.html -> formatters and linters
  docguide-style.html / markdown-guide.html -> documentation rules below
  jsoncguide.html -> JSON structural rules below
  qbists/style + q/qstyle.toml -> q rules below

There are no ignore files, no per-file waivers and no disabled rules.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tokenize
import tomllib

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAX_LINE = 80
ENTRY_CLASSES = {
    "entrypoint-doc",
    "canonical-doc",
    "policy",
    "tooling-config",
    "tooling-code",
    "evidence-record",
    "historical-evidence",
    "test-fixture",
    "index",
}
RETENTIONS = {"current", "historical", "pinned-reference"}


def git(*args: str) -> list[str]:
    """Run a Git command and return its standard output."""
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return result.stdout.splitlines() if result.returncode == 0 else []


def inventory_entry_errors(entries: list) -> list[str]:
    """Validate every authored-file inventory entry."""
    errors: list[str] = []
    seen: set[str] = set()
    for number, entry in enumerate(entries, 1):
        label = f"governance/inventory.json entry {number}"
        if not isinstance(entry, dict):
            errors.append(f"{label}: object required")
            continue
        for field in ("path", "class", "owner", "purpose", "retention"):
            item = entry.get(field)
            if not isinstance(item, str) or not item.strip():
                errors.append(f"{label}: {field} must be a non-empty string")
        rel = entry.get("path")
        if isinstance(rel, str):
            if rel in seen:
                errors.append(f"{label}: duplicate path {rel}")
            seen.add(rel)
        if entry.get("class") not in ENTRY_CLASSES:
            errors.append(f"{label}: invalid class {entry.get('class')!r}")
        if entry.get("retention") not in RETENTIONS:
            errors.append(
                f"{label}: invalid retention {entry.get('retention')!r}"
            )
    return errors


def inventory_policy_errors(policy: object) -> list[str]:
    """Validate the authored-file inventory policy metadata."""
    if not isinstance(policy, dict):
        return ["governance/inventory.json: policy object required"]
    errors: list[str] = []
    if policy.get("docs_inventory_source") != "governance/inventory.json":
        errors.append("governance/inventory.json: docs_inventory_source wrong")
    if policy.get("generated_paths_are_excluded") is not True:
        errors.append("governance/inventory.json: generated files not excluded")
    exts = policy.get("scope_extensions")
    if not isinstance(exts, list) or set(exts) != {".md", ".json", ".csv"}:
        errors.append("governance/inventory.json: bad scope_extensions")
    rule = policy.get("rule")
    if not isinstance(rule, str) or not rule.strip():
        errors.append("governance/inventory.json: rule must be a string")
    return errors


def load_inventory() -> tuple[dict, list[str]]:
    """Load the authored-file allowlist, failing closed on any defect."""
    path = ROOT / "governance" / "inventory.json"
    if not path.is_file():
        return {}, ["governance/inventory.json missing"]
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, [f"governance/inventory.json unreadable: {exc}"]
    if not isinstance(value, dict):
        return {}, ["governance/inventory.json malformed: object required"]
    entries = value.get("entries")
    if not isinstance(entries, list):
        return {}, [
            "governance/inventory.json malformed: entries must be a list"
        ]
    errors = inventory_entry_errors(entries)
    errors.extend(inventory_policy_errors(value.get("policy")))
    if errors:
        return {}, errors
    return value, []


def generated_rules() -> dict:
    """Read generated-path classification from the root git policy."""
    path = ROOT / "git-policy.json"
    if not path.is_file():
        return {}
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    rules = policy.get("generated_paths") if isinstance(policy, dict) else None
    return rules if isinstance(rules, dict) else {}


def is_generated(path: str, rules: dict) -> bool:
    """Classify a path with the git-policy.json generated-path semantics."""
    forbidden = set(rules.get("forbidden_components", []))
    prefixes = tuple(rules.get("forbidden_component_prefixes", []))
    suffixes = tuple(rules.get("forbidden_suffixes", []))
    exceptions = tuple(rules.get("tracked_exceptions", []))
    excepted_data = any(path.startswith(exception) for exception in exceptions)
    for part in path.split("/"):
        if part.startswith(prefixes):
            return True
        if part in forbidden:
            if part == "data" and excepted_data:
                continue
            return True
    return path.endswith(suffixes)


def check_reference_index() -> list[str]:
    """Validate the reference index entries and hashes."""
    errors: list[str] = []
    index = ROOT / "references" / "index.md"
    if not index.is_file():
        return []
    rows = re.findall(
        r"\| `([^`]+)` \| <[^>]+> \| `([0-9a-f]{64})` \|",
        index.read_text(encoding="utf-8"),
    )
    if not rows:
        return ["references/index.md has no verified entries"]
    expected = {name for name, _digest in rows}
    actual = {
        path.name
        for path in (ROOT / "references").iterdir()
        if path.is_file() and not path.name.startswith(".")
    } - {"index.md"}
    if expected != actual:
        errors.append(
            f"reference file set mismatch: {sorted(actual ^ expected)}"
        )
    for name, digest in rows:
        path = ROOT / "references" / name
        if not path.is_file():
            errors.append(f"reference missing: {name}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            errors.append(f"reference digest mismatch: {name}")
    return errors


def check_documentation() -> list[str]:
    """Validate prose style and fence language rules."""
    errors: list[str] = []
    for rel in git("ls-files", "*.md"):
        path = ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for number, line in enumerate(lines, 1):
            if (
                len(line) > MAX_LINE
                and "|" not in line
                and "http://" not in line
                and "https://" not in line
            ):
                errors.append(f"{rel}:{number}: line exceeds {MAX_LINE}")
            if line != line.rstrip():
                errors.append(f"{rel}:{number}: trailing whitespace")
            if "\t" in line:
                errors.append(f"{rel}:{number}: tab character")
        if not text.endswith("\n"):
            errors.append(f"{rel}: missing final newline")
        in_fence = False
        for number, line in enumerate(lines, 1):
            if line.startswith("```"):
                if not in_fence and len(line.strip()) == 3:
                    errors.append(f"{rel}:{number}: fence without language")
                in_fence = not in_fence
        if in_fence:
            errors.append(f"{rel}: unterminated code fence")
    return errors


def check_docs_inventory() -> list[str]:
    """Require an exact set of allowlisted canonical docs under docs/."""
    inventory, errors = load_inventory()
    if errors:
        return errors
    expected = {
        entry["path"]
        for entry in inventory["entries"]
        if entry["class"] == "canonical-doc"
        and entry["path"].startswith("docs/")
    }
    actual = {
        path
        for path in git("ls-files", "docs/*.md")
        if path != "docs/README.md"
    }
    for path in sorted(actual - expected):
        errors.append(f"docs inventory has unlisted file: {path}")
    for path in sorted(expected - actual):
        errors.append(f"docs inventory lists an absent file: {path}")
    return errors


def check_authored_inventory() -> list[str]:
    """Reconcile tracked authored files with the exact allowlist."""
    inventory, errors = load_inventory()
    if errors:
        return errors
    rules = generated_rules()
    if not rules:
        return ["git-policy.json generated_paths rules missing"]
    allowlisted = {entry["path"] for entry in inventory["entries"]}
    tracked = set(git("ls-files", "*.md", "*.json", "*.csv"))
    for path in sorted(tracked - allowlisted):
        errors.append(f"authored file missing from inventory: {path}")
    for path in sorted(allowlisted - tracked):
        if (ROOT / path).is_file():
            errors.append(f"inventory lists untracked file: {path}")
        else:
            errors.append(f"inventory lists missing file: {path}")
    for path in sorted(allowlisted):
        if is_generated(path, rules):
            errors.append(f"generated path in inventory: {path}")
    for path in sorted(tracked):
        if is_generated(path, rules):
            errors.append(f"generated authored file is tracked: {path}")
    return errors


def check_json() -> list[str]:
    """Validate editable JSON without rewriting classified fixture bytes."""
    inventory, errors = load_inventory()
    if errors:
        return errors
    exempt = {
        entry["path"]
        for entry in inventory["entries"]
        if entry["class"] == "test-fixture"
        or entry["retention"] == "pinned-reference"
    }
    for rel in git("ls-files", "*.json"):
        path = ROOT / rel
        if not path.is_file() or rel in exempt:
            continue
        text = path.read_text(encoding="utf-8")
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            errors.append(f"{rel}: invalid JSON: {exc}")
            continue
        canonical = json.dumps(value, indent=2, sort_keys=True) + "\n"
        if text != canonical:
            errors.append(f"{rel}: not canonical JSON (2-space, sorted keys)")
    return errors


def check_sql_style() -> list[str]:
    """Enforce scoped PostgreSQL safety rules in execution and migration code."""
    paths = (
        "src/execution.cpp",
        "src/execution_migrations.cpp",
        "src/database_clock.cpp",
    )
    texts: dict[str, str] = {}
    for relative in paths:
        path = ROOT / relative
        if not path.is_file():
            return [f"{relative} missing for SQL style validation"]
        texts[relative] = path.read_text(encoding="utf-8")
    errors: list[str] = []
    forbidden = (
        (r"\bSELECT\s+\*\s+FROM\b", "SELECT * is forbidden"),
        (r"PQexec\s*\([^;\n]*\+", "SQL concatenation is forbidden"),
    )
    for relative, text in texts.items():
        for pattern, message in forbidden:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                line = text.count(chr(10), 0, match.start()) + 1
                errors.append(f"{relative}:{line}: {message}")
    required_by_path = {
        "src/execution.cpp": {
            "PQexecParams": "bound SQL parameters",
            "SERIALIZABLE": "serializable financial transactions",
            "pg_advisory_xact_lock": "transaction-scoped advisory lock",
            "execution.": "schema-qualified execution objects",
        },
        "src/execution_migrations.cpp": {
            "PQexecParams": "bound migration parameters",
            "pg_advisory_lock": "session-scoped migration lock",
            "execution.": "schema-qualified migration objects",
        },
        "src/database_clock.cpp": {
            "clock_timestamp()": "authoritative database UTC",
        },
    }
    for relative, required in required_by_path.items():
        text = texts[relative]
        for token, description in required.items():
            if token not in text:
                errors.append(f"{relative}: missing {description}")
    return errors


def check_q_guide() -> list[str]:
    """Enforce mechanically checkable qbists/style rules on q/quant.q."""
    rules = tomllib.loads((ROOT / "q" / "qstyle.toml").read_text())
    step = int(rules["indent_step"])
    errors: list[str] = []
    for number, line in enumerate(
        (ROOT / "q" / "quant.q").read_text(encoding="utf-8").splitlines(), 1
    ):
        if "\t" in line:
            errors.append(f"q/quant.q:{number}: tab character")
        indent = len(line) - len(line.lstrip(" "))
        if indent % step:
            errors.append(
                f"q/quant.q:{number}: indent is not a multiple of {step}"
            )
        if len(line) > int(rules["max_line_length"]):
            errors.append(f"q/quant.q:{number}: exceeds q line limit")
    return errors


def check_tool_configs() -> list[str]:
    """Validate required formatter and linter settings."""
    errors: list[str] = []
    required = {
        ".clang-format": ["BasedOnStyle: Google", "ColumnLimit: 80"],
        ".clang-tidy": ["WarningsAsErrors: '*'", "HeaderFilterRegex"],
        "pyproject.toml": [
            'select = ["E4", "E7", "E9", "F", "I", "B", "UP"]',
            "ignore = []",
        ],
        "q/qstyle.toml": [
            "max_line_length = 80",
            ".quant.asofFeatures",
        ],
    }
    for name, needles in required.items():
        path = ROOT / name
        if not path.is_file():
            errors.append(f"{name} missing")
            continue
        text = path.read_text(encoding="utf-8")
        for needle in needles:
            if needle not in text:
                errors.append(f"{name} missing required contract: {needle}")
    return errors


def check_shell() -> list[str]:
    """Validate shell script syntax and style."""
    errors: list[str] = []
    shell = pathlib.Path("/usr/bin/env")
    del shell
    for rel in git("ls-files", "*.sh"):
        path = ROOT / rel
        if not path.is_file():
            continue
        result = subprocess.run(
            ["shellcheck", str(path)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            errors.append(f"{rel}: shellcheck failed")
    return errors


def _cpp_comment_lines(text: str) -> list[int]:
    lines: list[int] = []
    i = 0
    n = len(text)
    line = 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] in "/*":
            lines.append(line)
            if text[i + 1] == "/":
                while i < n and text[i] != "\n":
                    i += 1
            else:
                i += 2
                while i < n and text[i : i + 2] != "*/":
                    if text[i] == "\n":
                        line += 1
                    i += 1
                i = min(i + 2, n)
            continue
        if ch == "R" and i + 1 < n and text[i + 1] == '"':
            j = i + 2
            delim = ""
            while j < n and text[j] != "(" and len(delim) <= 16:
                delim += text[j]
                j += 1
            if j < n:
                terminator = ")" + delim + '"'
                end = text.find(terminator, j)
                end = n if end == -1 else end + len(terminator)
                line += text.count("\n", i, end)
                i = end
                continue
        if ch in "\"'":
            quote = ch
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                if text[i] == "\n":
                    line += 1
                i += 1
            continue
        i += 1
    return lines


def _hash_comment_lines(text: str, *, shell: bool) -> list[int]:
    lines: list[int] = []
    for number, line_text in enumerate(text.splitlines(), 1):
        if number == 1 and line_text.startswith("#!"):
            continue
        in_single = False
        in_double = False
        i = 0
        while i < len(line_text):
            ch = line_text[i]
            if in_single:
                if ch == "'":
                    in_single = False
            elif in_double:
                if ch == "\\":
                    i += 1
                elif ch == '"':
                    in_double = False
            elif ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "#" and (
                not shell or i == 0 or line_text[i - 1] in " \t;|&("
            ):
                lines.append(number)
                break
            i += 1
    return lines


def _sql_comment_lines(text: str) -> list[int]:
    lines: list[int] = []
    i = 0
    n = len(text)
    line = 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            lines.append(line)
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            lines.append(line)
            i += 2
            while i < n and text[i : i + 2] != "*/":
                if text[i] == "\n":
                    line += 1
                i += 1
            i = min(i + 2, n)
            continue
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                if text[i] == "\n":
                    line += 1
                i += 1
            continue
        i += 1
    return lines


def check_code_comments() -> list[str]:
    """Enforce the no-comments rule for every tracked code file."""
    errors: list[str] = []
    for rel in git("ls-files", "*.py"):
        path = ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        try:
            tokens = tokenize.generate_tokens(io.StringIO(text).readline)
            for tok in tokens:
                if tok.type != tokenize.COMMENT:
                    continue
                if tok.start == (1, 0) and tok.string.startswith("#!"):
                    continue
                errors.append(f"{rel}:{tok.start[0]}: comment forbidden")
        except (tokenize.TokenError, SyntaxError) as exc:
            errors.append(f"{rel}: tokenize failed: {exc}")
    for rel in git("ls-files", "*.cpp", "*.hpp", "*.h"):
        path = ROOT / rel
        if not path.is_file():
            continue
        for number in _cpp_comment_lines(path.read_text(encoding="utf-8")):
            errors.append(f"{rel}:{number}: comment forbidden")
    for rel in git("ls-files", "*.q"):
        path = ROOT / rel
        if not path.is_file():
            continue
        for number, line_text in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1
        ):
            if line_text.startswith("/"):
                errors.append(f"{rel}:{number}: comment forbidden")
    for rel in git("ls-files", "*.sh"):
        path = ROOT / rel
        if not path.is_file():
            continue
        for number in _hash_comment_lines(
            path.read_text(encoding="utf-8"), shell=True
        ):
            errors.append(f"{rel}:{number}: comment forbidden")
    for rel in git("ls-files", "*.sql"):
        path = ROOT / rel
        if not path.is_file():
            continue
        for number in _sql_comment_lines(path.read_text(encoding="utf-8")):
            errors.append(f"{rel}:{number}: comment forbidden")
    for rel in ["CMakeLists.txt", *git("ls-files", "*.cmake")]:
        path = ROOT / rel
        if not path.is_file():
            continue
        for number in _hash_comment_lines(
            path.read_text(encoding="utf-8"), shell=False
        ):
            errors.append(f"{rel}:{number}: comment forbidden")
    return errors


def check_test_density() -> list[str]:
    """Enforce one test case per 100 production code lines in every group."""
    from check_test_density import density_errors

    return density_errors(ROOT)


def main() -> int:
    """Parse arguments and run the research command."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()
    checks = {
        "reference-index": check_reference_index,
        "documentation": check_documentation,
        "docs-inventory": check_docs_inventory,
        "authored-inventory": check_authored_inventory,
        "json": check_json,
        "sql-style": check_sql_style,
        "tool-configs": check_tool_configs,
        "shell": check_shell,
        "q-guide": check_q_guide,
        "test-density": check_test_density,
        "code-comments": check_code_comments,
    }
    report: dict[str, list[str]] = {}
    failures = 0
    for name, check in checks.items():
        errors = check()
        report[name] = errors
        status = "PASS" if not errors else "FAIL"
        print(f"{name}: {status}")
        for error in errors[:20]:
            print(f"  {error}")
        failures += len(errors)
    if args.json_out:
        output = pathlib.Path(args.json_out)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
