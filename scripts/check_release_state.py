#!/usr/bin/env python3
"""Validate the canonical release state and its governed evidence.

Usage:
  python3 scripts/check_release_state.py check
  python3 scripts/check_release_state.py show

The canonical record is ``governance/release-state.json``. It is the only
place where the current release identifiers are pinned in Git; volatile pins
are labelled as captured evidence and verified here against ``git HEAD``,
the assurance report, the release manifest contract and the current-state
sections of the governed documentation. No release identity or test total is
hardcoded: every expected value is derived from the canonical record itself
and reconciled with the generated report and the governed documents.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import io
import json
import pathlib
import re
import subprocess
import sys

from governance_register_contract import (
    ARCHIVE_SOURCE_HEADERS,
    CLOSURES,
    CSV_HEADERS,
    CSV_RELEASE_RECORD_IDS,
    DONE_FIELDS,
    DONE_SEGMENT_CONTRACTS,
    validate_done_rows,
)
from quant_common import HISTORICAL_MARKERS

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATE_RELATIVE = "governance/release-state.json"
REPORT_RELATIVE = "data/assurance/verification-report.json"
INVENTORY_RELATIVE = "governance/inventory.json"
BRANCH_PROTECTION_CAPTURE_RELATIVE = "governance/branch-protection-capture.json"
DOC_PATHS = ("governance/current-state.md",)
CSV_STATUS_FIELDS = {
    "governance/requirements-traceability.csv": 3,
    "governance/technical-debt-register.csv": 5,
    "governance/security-findings.csv": 5,
}
CSV_ID_PATTERNS = {
    "governance/requirements-traceability.csv": re.compile(
        r"(?:W\d+(?:-[A-Z])?|R\d+(?:\.\d+)+|CURRENT-RELEASE)"
    ),
    "governance/technical-debt-register.csv": re.compile(r"TD-\d{3}"),
    "governance/security-findings.csv": re.compile(r"SEC-\d{3}"),
    "governance/research-report-registry.csv": re.compile(
        r"(?:RR-\d{3}|IMPORTED-RELEASE|CURRENT-RELEASE)"
    ),
}
CSV_ENUM_FIELDS = {
    "governance/technical-debt-register.csv": {
        "priority": frozenset({"P0", "P1", "P2", "P3"}),
    },
    "governance/security-findings.csv": {
        "severity": frozenset({"LOW", "MEDIUM", "HIGH", "CRITICAL"}),
    },
}
CSV_INTEGER_OR_SENTINEL_FIELDS = {
    "governance/research-report-registry.csv": {"trades"},
}
CSV_DIGEST_OR_SENTINEL_FIELDS = {
    "governance/research-report-registry.csv": {
        "dataset_digest",
        "report_digest",
    },
}
CSV_FIELD_SENTINELS = frozenset({"NOT APPLICABLE", "NOT VERIFIED"})
CSV_PROVENANCE_SENTINELS = CSV_FIELD_SENTINELS | {"UNVERIFIED PROVENANCE"}
CSV_REGEX_OR_SENTINEL_FIELDS = {
    "governance/research-report-registry.csv": {
        "net_pnl": (
            re.compile(r"-?INR (?:0|[1-9]\d*)\.\d{2}"),
            CSV_FIELD_SENTINELS,
            "an INR amount or sentinel",
        ),
        "sharpe": (
            re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?"),
            CSV_FIELD_SENTINELS,
            "a decimal number or sentinel",
        ),
        "research_sha": (
            re.compile(r"[0-9a-fA-F]{40}"),
            CSV_PROVENANCE_SENTINELS,
            "a full commit SHA or sentinel",
        ),
    },
}
REQUIRED_FIELDS = (
    "branch_protection",
    "capture_mode",
    "current_development",
    "current_workstreams",
    "gate_results",
    "historical_releases",
    "independent_acceptance",
    "latest_branch_protection_captured",
    "latest_source_revision",
    "main_commit",
    "manifest_sha256",
    "merged_pull_requests",
    "native_q_runner_execution",
    "native_q_status",
    "release_id",
    "release_scope",
    "release_status",
    "release_version",
    "required_gate_set",
    "runner_attestation_mechanism",
    "source_commit",
    "test_inventory",
    "trading_authorization",
    "verification_report_sha256",
)
REQUIRED_WORKSTREAMS = (
    "W1",
    "W1-D",
    "W2",
    "W3",
    "W4",
    "W5",
    "W6",
    "W7",
    "W8",
    "W9",
    "W10",
    "W11",
    "W12",
    "W13",
    "W14",
    "W15",
    "W16",
    "W17",
    "W18",
    "W19",
    "W20",
    "W21",
    "W22",
    "W23",
    "W25",
    "W26",
    "W27",
    "W34",
)
REQUIRED_CHECKS = (
    "core build and tests",
    "ASan/UBSan",
    "Style contract (reference guides)",
    "Release assurance (offline)",
)
# Each gate maps an inventory field to the count field of its generated
# report gate. Counts themselves come from the current record and report.
GATE_COUNT_KEYS = {
    "audit_disposition_tests": ("audit_disposition_tests", "passed"),
    "historical_data_and_provenance_tests": (
        "historical_data_and_provenance_tests",
        "passed",
    ),
    "portable_cpp": ("cpp_checks", "checks"),
    "sanitizer": ("sanitizer_checks", "sanitizer_checks"),
    "portable_pytest": ("portable_pytest", "passed"),
    "w1": ("w1", "passed"),
    "release_bundle_tests": ("release_bundle_tests", "passed"),
    "verify_report_tests": ("verify_report_tests", "passed"),
    "native_q_checker_tests": ("native_q_checker_tests", "passed"),
    "ci_security_tests": ("ci_security_tests", "passed"),
}
SHA256_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
COMMIT_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])")
RANGE_RE = re.compile(r"^(\d+)-(\d+)$")
SOURCE_PR_RE = re.compile(r"^PR #(\d+)$")
VERSION_RE = re.compile(r"^R\d+(?:\.\d+)+$")
LINE_MARKERS = (*HISTORICAL_MARKERS, "at pr #")
SECTION_MARKERS = (
    "historical",
    "superseded",
    "release history",
    "archive",
)


def canonical_text(payload: object) -> str:
    """Render the canonical JSON form used by every tracked JSON file."""
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def pr_suffix(state: dict) -> str:
    """Return the final PR number in the merged pull request range."""
    value = str(state.get("merged_pull_requests", ""))
    return value.rsplit("-", maxsplit=1)[-1]


def source_pr_number(state: dict) -> int | None:
    """Return the latest source revision PR number from the state."""
    match = SOURCE_PR_RE.fullmatch(str(state.get("latest_source_revision", "")))
    return int(match.group(1)) if match else None


def is_historical(state: dict) -> bool:
    """Report the explicit capture mode; prose never changes validation."""
    return state.get("capture_mode") == "HISTORICAL"


def success_verdict(state: dict) -> str:
    """Avoid presenting historical structural consistency as a release PASS."""
    return "HISTORICAL_CONSISTENCY_PASS" if is_historical(state) else "PASS"


def read_text(root: pathlib.Path, relative: str) -> str | None:
    """Read a UTF-8 file, returning None when it is absent or unreadable."""
    try:
        return (root / relative).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def load_state(root: pathlib.Path) -> tuple[dict, str, list[str]]:
    """Load the canonical state and report every structural defect."""
    text = read_text(root, STATE_RELATIVE)
    if text is None:
        return {}, "", [f"{STATE_RELATIVE}: missing or unreadable"]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, text, [f"{STATE_RELATIVE}: invalid JSON: {exc}"]
    if not isinstance(payload, dict):
        return {}, text, [f"{STATE_RELATIVE}: object required"]
    errors: list[str] = []
    if text != canonical_text(payload):
        errors.append(f"{STATE_RELATIVE}: not canonical JSON (2-space, sorted)")
    return payload, text, errors


def git_head(root: pathlib.Path) -> str:
    """Return the tracked repository HEAD, or an empty string on failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def git_worktree_dirty(root: pathlib.Path) -> bool | None:
    """Return worktree dirtiness, or None when Git status is unavailable."""
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    return bool(result.stdout.strip()) if result.returncode == 0 else None


def git_is_ancestor(root: pathlib.Path, ancestor: str, head: str) -> bool:
    """Require a valid baseline commit reachable from the current HEAD."""
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, head],
            cwd=root,
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def verification_module() -> object | None:
    """Import gate and scope policy from the verification script."""
    path = ROOT / "scripts" / "verify_report.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("verify_report_state", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (ImportError, OSError, RuntimeError, SyntaxError, ValueError):
        return None
    return module


def release_scopes() -> frozenset[str] | None:
    """Return the release scopes accepted by the verification script."""
    module = verification_module()
    scopes = getattr(module, "RELEASE_SCOPES", None) if module else None
    if not isinstance(scopes, (set, frozenset, list, tuple)):
        return None
    return frozenset(map(str, scopes))


def inventory_errors(root: pathlib.Path) -> list[str]:
    """Require the canonical state to be an allowlisted current policy file."""
    text = read_text(root, INVENTORY_RELATIVE)
    if text is None:
        return [f"{INVENTORY_RELATIVE}: missing or unreadable"]
    try:
        inventory = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"{INVENTORY_RELATIVE}: invalid JSON: {exc}"]
    entries = inventory.get("entries") if isinstance(inventory, dict) else None
    if not isinstance(entries, list):
        return [f"{INVENTORY_RELATIVE}: entries must be a list"]
    matches = [
        entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("path") == STATE_RELATIVE
    ]
    if len(matches) != 1:
        return [f"{INVENTORY_RELATIVE}: {STATE_RELATIVE} needs one entry"]
    entry = matches[0]
    expected = {
        "class": "policy",
        "owner": "maintainer",
        "retention": "current",
    }
    return [
        f"{INVENTORY_RELATIVE}: {STATE_RELATIVE} {field} must be {value!r}"
        for field, value in expected.items()
        if entry.get(field) != value
    ]


def pr_token(state: dict) -> str:
    """Return the current PR token used in governed documents."""
    end = pr_suffix(state)
    return f"PR #{end}" if end.isdigit() else "current PR"


def w1_count(state: dict) -> int | None:
    """Return the current W1 pass count from the canonical inventory."""
    inventory = state.get("test_inventory")
    value = inventory.get("w1") if isinstance(inventory, dict) else None
    return value if type(value) is int else None


def required_check_count(state: dict) -> int | None:
    """Return the required-check count from the canonical branch policy."""
    protection = state.get("branch_protection")
    checks = (
        protection.get("required_checks")
        if isinstance(protection, dict)
        else None
    )
    return len(checks) if isinstance(checks, list) else None


W1_COUNT_RE = re.compile(
    r"\bW1(?=\s|:)[^\n]{0,60}?\b(\d+)\s+(?:offline\s+)?(?:pytest\s+)?"
    r"(?:tests?|passes)\b"
    r"|\b(\d+)\s+(?:offline\s+)?(?:pytest\s+)?W1\s+(?:offline\s+)?"
    r"(?:pytest\s+)?(?:tests?|passes)\b",
    re.IGNORECASE,
)


def w1_count_re(count: int) -> re.Pattern[str]:
    """Match an explicit W1 test count in either word order."""
    number = str(count)
    return re.compile(
        rf"\bW1(?=\s|:)[^\n]{{0,60}}?\b{number}\s+(?:offline\s+)?"
        rf"(?:pytest\s+)?(?:tests?|passes)\b"
        rf"|\b{number}\s+(?:offline\s+)?(?:pytest\s+)?W1\s+"
        rf"(?:offline\s+)?(?:pytest\s+)?(?:tests?|passes)\b",
        re.IGNORECASE,
    )


def checks_count_re(count: int) -> re.Pattern[str]:
    """Match a required-check count."""
    return re.compile(rf"\b{count}\s+required checks\b", re.IGNORECASE)


def historical_tokens(state: dict) -> tuple[set[str], set[str]]:
    """Return historical release versions and PR numbers from the state."""
    versions: set[str] = set()
    prs: set[str] = set()
    records = state.get("historical_releases")
    if not isinstance(records, list):
        return versions, prs
    for record in records:
        if not isinstance(record, dict):
            continue
        version = str(record.get("release_version", ""))
        if version:
            versions.add(version)
        number = str(record.get("pr", ""))
        if number.isdigit():
            prs.add(number)
    return versions, prs


def stale_patterns(state: dict) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Build stale-current-claim patterns from the canonical record."""
    patterns: list[tuple[re.Pattern[str], str]] = []
    historical_versions, prs = historical_tokens(state)
    for version in sorted(filter(None, historical_versions)):
        escaped = re.escape(version)
        patterns.append(
            (
                re.compile(
                    rf"\b{escaped}\b[^\n]{{0,80}}"
                    rf"\b(?:is|are|was|remains|becomes)"
                    rf"\s+(?:the\s+)?(?:CURRENT|current|final)\b"
                    rf"|\b(?:CURRENT|current|final)\s+release"
                    rf"[^\n]{{0,40}}\b{escaped}\b(?!\.)",
                    re.IGNORECASE,
                ),
                f"stale {version} current claim",
            )
        )
        patterns.append(
            (
                re.compile(
                    rf"\b{escaped}\b[^\n]{{0,40}}\bIN PROGRESS\b"
                    rf"|\bIN PROGRESS\b[^\n]{{0,40}}\b{escaped}\b",
                    re.IGNORECASE,
                ),
                f"stale {version} IN PROGRESS",
            )
        )
    current = str(state.get("release_version", ""))
    if current:
        escaped = re.escape(current)
        patterns.append(
            (
                re.compile(
                    rf"\b{escaped}\b[^\n]{{0,40}}\bIN PROGRESS\b"
                    rf"|\bIN PROGRESS\b[^\n]{{0,40}}\b{escaped}\b",
                    re.IGNORECASE,
                ),
                f"stale {current} IN PROGRESS",
            )
        )
    for number in sorted(prs):
        token = rf"PR\s*#{number}\b"
        patterns.append(
            (
                re.compile(
                    rf"\b{token}[^\n]{{0,20}}\b(?:is|was|remains)\s+"
                    rf"(?:the\s+)?(?:CURRENT|current|final)\b"
                    rf"|\b(?:CURRENT|current|final)\s+release"
                    rf"[^\n]{{0,30}}{token}"
                    rf"|\b(?:is|was|remains)\s+(?:the\s+)?"
                    rf"(?:CURRENT|current|final)"
                    rf"\s+release[^\n]{{0,40}}{token}",
                    re.IGNORECASE,
                ),
                f"stale PR #{number} current claim",
            )
        )
    return tuple(patterns)


def stale_errors(
    text_lines: list[str], labels: list[bool], state: dict
) -> list[str]:
    """Report old release claims made in unlabelled current-state records."""
    errors: list[str] = []
    patterns = stale_patterns(state)
    count = w1_count(state)
    for number, (line, labelled) in enumerate(
        zip(text_lines, labels, strict=True), 1
    ):
        if labelled:
            continue
        for pattern, label in patterns:
            if pattern.search(line):
                errors.append(f"{number}: {label}")
        if count is None:
            continue
        for match in W1_COUNT_RE.finditer(line):
            observed = match.group(1) or match.group(2)
            if int(observed) != count:
                errors.append(f"{number}: stale W1 {observed} tests")
        checks = required_check_count(state)
        if checks is None:
            continue
        for match in re.finditer(
            r"\b(\d+)\s+required checks\b", line, re.IGNORECASE
        ):
            if int(match.group(1)) != checks:
                errors.append(
                    f"{number}: stale {match.group(1)} required checks"
                )
    return errors


def labelled_lines(lines: list[str]) -> list[bool]:
    """Flag historical sections and records that may retain old values."""
    labels: list[bool] = []
    historical = False
    for line in lines:
        if line.startswith("#"):
            historical = any(
                marker in line.lower() for marker in SECTION_MARKERS
            )
        labels.append(
            historical or any(marker in line.lower() for marker in LINE_MARKERS)
        )
    return labels


def token_errors(label: str, current_text: str, state: dict) -> list[str]:
    """Require every current-record token somewhere in a document or CSV."""
    count = w1_count(state)
    checks = required_check_count(state)
    native = str(state.get("native_q_status", ""))
    scope = str(state.get("release_scope", ""))
    revision = str(state.get("latest_source_revision", ""))
    execution = str(state.get("native_q_runner_execution", ""))
    mechanism = str(state.get("runner_attestation_mechanism", ""))
    required = (
        (
            str(state.get("release_version", "")),
            str(state.get("release_version", "")) in current_text,
        ),
        (pr_token(state), pr_token(state) in current_text),
        (
            str(state.get("release_status", "")),
            str(state.get("release_status", "")) in current_text,
        ),
        (
            f"W1 {count} tests",
            count is not None and bool(w1_count_re(count).search(current_text)),
        ),
        (
            f"{checks} required checks",
            checks is not None
            and bool(checks_count_re(checks).search(current_text)),
        ),
        (scope, scope in current_text),
        (native, native in current_text),
        (revision, revision in current_text),
        (execution, execution in current_text),
        (mechanism, mechanism in current_text),
    )
    return [
        f"{label}: current record missing {name}"
        for name, found in required
        if not found
    ]


def current_csv_row_errors(
    relative: str, row: list[str], state: dict
) -> list[str]:
    """Validate a current row independently of header or trailing metadata."""
    current = row[0] == "CURRENT-RELEASE"
    index = CSV_STATUS_FIELDS.get(relative)
    if index is not None:
        status = row[index].upper()
        current = status.startswith("CURRENT") and "NOT CURRENT" not in status
    if not current:
        return []
    return token_errors(relative, "\n".join(row), state)


def csv_field_errors(relative: str, row: list[str]) -> list[str]:
    """Validate logical field types after the exact row width is known."""
    record = dict(zip(CSV_HEADERS[relative], row, strict=True))
    errors: list[str] = []
    for field, value in record.items():
        if not value.strip():
            errors.append(f"field {field} must be non-empty text")
        if "\x00" in value:
            errors.append(f"field {field} must not contain NUL")
    identifier = row[0]
    if not CSV_ID_PATTERNS[relative].fullmatch(identifier):
        errors.append(f"field {CSV_HEADERS[relative][0]} has an invalid identifier")
    for field, allowed in CSV_ENUM_FIELDS.get(relative, {}).items():
        if record[field] not in allowed:
            errors.append(
                f"field {field} must be one of {', '.join(sorted(allowed))}"
            )
    for field in CSV_INTEGER_OR_SENTINEL_FIELDS.get(relative, set()):
        value = record[field]
        if value not in CSV_FIELD_SENTINELS and not re.fullmatch(
            r"0|[1-9]\d*", value
        ):
            errors.append(f"field {field} must be a non-negative integer or sentinel")
    for field in CSV_DIGEST_OR_SENTINEL_FIELDS.get(relative, set()):
        value = record[field]
        if (
            value not in CSV_PROVENANCE_SENTINELS
            and not SHA256_RE.fullmatch(value)
        ):
            errors.append(f"field {field} must be a SHA-256 digest or sentinel")
    for field, (pattern, sentinels, description) in (
        CSV_REGEX_OR_SENTINEL_FIELDS.get(relative, {}).items()
    ):
        value = record[field]
        if value not in sentinels and not pattern.fullmatch(value):
            errors.append(f"field {field} must be {description}")
    return errors


def csv_errors(root: pathlib.Path, state: dict) -> list[str]:
    """Require exact schemas, typed rows and one coherent release record."""
    errors: list[str] = []
    for relative, expected_header in CSV_HEADERS.items():
        text = read_text(root, relative)
        if text is None:
            errors.append(f"{relative}: missing or unreadable")
            continue
        lines = text.splitlines()
        try:
            rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
        except csv.Error as exc:
            errors.append(f"{relative}: malformed CSV: {exc}")
            continue
        if not rows:
            errors.append(f"{relative}: empty CSV")
            continue
        if tuple(rows[0]) != expected_header:
            errors.append(f"{relative}:1: header is not canonical")
        count = len(expected_header)
        for number, row in enumerate(rows[1:], 2):
            if len(row) != count:
                errors.append(
                    f"{relative}:{number}: {len(row)} fields, expected {count}"
                )
                continue
            for detail in csv_field_errors(relative, row):
                errors.append(f"{relative}:{number}: {detail}")
            for detail in current_csv_row_errors(relative, row, state):
                errors.append(f"{relative}:{number}: {detail}")
        identifiers = [row[0] for row in rows[1:] if len(row) == count]
        if len(identifiers) != len(set(identifiers)):
            errors.append(f"{relative}: duplicate record identifiers")
        for detail in stale_errors(lines, labelled_lines(lines), state):
            errors.append(f"{relative}:{detail}")
        release_id = CSV_RELEASE_RECORD_IDS[relative]
        release_rows = [
            row
            for row in rows[1:]
            if len(row) == count and row[0] == release_id
        ]
        if len(release_rows) != 1:
            errors.append(
                f"{relative}: expected exactly one {release_id} release record"
            )
        else:
            errors.extend(
                token_errors(relative, "\n".join(release_rows[0]), state)
            )
    return errors


def doc_errors(root: pathlib.Path, state: dict) -> list[str]:
    """Require current-state sections to agree with the canonical record."""
    errors: list[str] = []
    for relative in DOC_PATHS:
        text = read_text(root, relative)
        if text is None:
            errors.append(f"{relative}: missing or unreadable")
            continue
        lines = text.splitlines()
        labels = labelled_lines(lines)
        current_lines = [
            line
            for line, labelled in zip(lines, labels, strict=True)
            if not labelled
        ]
        current_text = "\n".join(current_lines)
        for detail in stale_errors(
            current_lines, [False] * len(current_lines), state
        ):
            errors.append(f"{relative}:{detail}")
        token_text = text if is_historical(state) else current_text
        errors.extend(token_errors(relative, token_text, state))
    return errors


def required_field_errors(state: dict) -> list[str]:
    """Report every missing or empty field of the canonical state."""
    return [
        f"{STATE_RELATIVE}: missing required field {field}"
        for field in REQUIRED_FIELDS
        if field not in state or state[field] in (None, "", [], {})
    ]


def identity_errors(root: pathlib.Path, state: dict) -> list[str]:
    """Validate derived release identity, digests and the captured commit."""
    errors: list[str] = []
    if state.get("capture_mode") not in {"CURRENT", "HISTORICAL"}:
        errors.append(
            f"{STATE_RELATIVE}: capture_mode must be CURRENT or HISTORICAL"
        )
    version = str(state.get("release_version", ""))
    if not VERSION_RE.fullmatch(version):
        errors.append(
            f"{STATE_RELATIVE}: release_version is not a release version"
        )
    pr = pr_suffix(state)
    expected_id = f"{version}-PR{pr}" if pr.isdigit() else ""
    if not expected_id or state.get("release_id") != expected_id:
        errors.append(
            f"{STATE_RELATIVE}: release_id is not bound to version and PR"
        )
    scope = str(state.get("release_scope", ""))
    scopes = release_scopes()
    if scopes is None or not scopes:
        errors.append(f"{STATE_RELATIVE}: release-scope policy is unavailable")
    elif not scope or scope not in scopes:
        errors.append(
            f"{STATE_RELATIVE}: release_scope is not an allowed scope"
        )
    if state.get("release_status") != "COMPLETE":
        errors.append(f"{STATE_RELATIVE}: release_status is not COMPLETE")
    if state.get("independent_acceptance") != "PENDING":
        errors.append(
            f"{STATE_RELATIVE}: independent_acceptance is not PENDING"
        )
    baseline = state["main_commit"]
    if not isinstance(baseline, str) or not COMMIT_RE.fullmatch(baseline):
        errors.append(f"{STATE_RELATIVE}: main_commit is not a full commit SHA")
    commit = state["source_commit"]
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        errors.append(f"{STATE_RELATIVE}: source_commit is not a full SHA-1")
    elif not is_historical(state):
        head = git_head(root)
        if not head:
            errors.append(f"{STATE_RELATIVE}: git HEAD is unavailable")
        elif head != commit:
            errors.append(
                f"{STATE_RELATIVE}: source_commit does not match git HEAD"
            )
    revision = source_pr_number(state)
    if revision is None:
        errors.append(
            f"{STATE_RELATIVE}: latest_source_revision must be 'PR #<number>'"
        )
    elif not pr.isdigit() or revision < int(pr):
        errors.append(
            f"{STATE_RELATIVE}: latest_source_revision predates the "
            "product release baseline"
        )
    for field in ("manifest_sha256", "verification_report_sha256"):
        digest = state.get(field)
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            errors.append(f"{STATE_RELATIVE}: {field} is not a SHA-256 digest")
    return errors


def report_file_errors(
    state: dict, commit: str, historical: bool, report_text: str
) -> tuple[list[str], dict, bool]:
    """Validate a generated report, returning its gates and parse validity."""
    errors: list[str] = []
    digest = hashlib.sha256(report_text.encode("utf-8")).hexdigest()
    if not historical and digest != state.get("verification_report_sha256"):
        errors.append(f"{STATE_RELATIVE}: verification_report_sha256 mismatch")
    try:
        report = json.loads(report_text)
    except json.JSONDecodeError as exc:
        errors.append(f"{REPORT_RELATIVE}: invalid JSON: {exc}")
        return errors, {}, False
    if not isinstance(report, dict):
        errors.append(f"{REPORT_RELATIVE}: object required")
        return errors, {}, False
    if not historical and report.get("commit") != commit:
        errors.append(f"{REPORT_RELATIVE}: commit differs from main_commit")
    if report.get("release_scope") != state.get("release_scope"):
        errors.append(f"{REPORT_RELATIVE}: scope differs from state")
    if report.get("overall") != "PASS" and not historical:
        errors.append(f"{REPORT_RELATIVE}: overall is not PASS")
    gate_items = report.get("gates")
    if not isinstance(gate_items, list):
        errors.append(f"{REPORT_RELATIVE}: gates must be a list")
        return errors, {}, False
    gates: dict[str, dict] = {}
    for gate in gate_items:
        if not isinstance(gate, dict) or not isinstance(gate.get("name"), str):
            errors.append(f"{REPORT_RELATIVE}: every gate must have a name")
            return errors, {}, False
        name = gate["name"]
        if name in gates:
            errors.append(f"{REPORT_RELATIVE}: duplicate gate {name}")
        gates[name] = gate
    return errors, gates, True


def inventory_structure_errors(state: dict) -> list[str]:
    """Validate inventory policy and count types without requiring a report."""
    errors: list[str] = []
    inventory = state.get("test_inventory")
    if not isinstance(inventory, dict):
        return [f"{STATE_RELATIVE}: test_inventory must be an object"]
    expected_keys = {
        inventory_key for inventory_key, _report_key in GATE_COUNT_KEYS.values()
    }
    if set(inventory) != expected_keys:
        errors.append(f"{STATE_RELATIVE}: test_inventory fields differ from policy")
    for name, (inventory_key, _report_key) in GATE_COUNT_KEYS.items():
        recorded = inventory.get(inventory_key)
        if type(recorded) is not int or recorded < 1:
            errors.append(
                f"{STATE_RELATIVE}: {name} inventory count is not a positive integer"
            )
    return errors


def state_schema_errors(state: dict) -> list[str]:
    """Validate state-owned structures in both CURRENT and HISTORICAL modes."""
    errors: list[str] = []
    results = state.get("gate_results")
    if not isinstance(results, dict):
        errors.append(f"{STATE_RELATIVE}: gate_results must be an object")
        results = {}
    elif any(
        not isinstance(name, str)
        or not name
        or not isinstance(result, str)
        or not result
        for name, result in results.items()
    ):
        errors.append(f"{STATE_RELATIVE}: gate_results entries must be text")
    required = state.get("required_gate_set")
    if (
        not isinstance(required, list)
        or not all(isinstance(name, str) and name for name in required)
        or len(required) != len(set(required))
    ):
        errors.append(f"{STATE_RELATIVE}: required_gate_set must be unique text")
    elif sorted(required) != sorted(results):
        errors.append(f"{STATE_RELATIVE}: required_gate_set differs from gate_results")
    errors.extend(inventory_structure_errors(state))
    if state.get("native_q_status") not in {"GATED_NOT_RUN", "PASS"}:
        errors.append(f"{STATE_RELATIVE}: native_q_status is not recognized")
    if state.get("native_q_runner_execution") not in {"NOT_OBSERVED", "OBSERVED"}:
        errors.append(f"{STATE_RELATIVE}: native_q_runner_execution is not recognized")
    return errors


def gate_errors(state: dict, gates: dict) -> list[str]:
    """Reconcile the recorded gate set and results with the report."""
    errors: list[str] = []
    results = state.get("gate_results")
    if not isinstance(results, dict):
        return [f"{STATE_RELATIVE}: gate_results must be an object"]
    if set(gates) != set(results):
        errors.append(f"{STATE_RELATIVE}: gate_results differ from report")
    for name, result in results.items():
        gate = gates.get(name)
        if gate is None:
            continue
        if gate.get("result") != result:
            errors.append(f"{STATE_RELATIVE}: gate {name} result differs")
    required = state.get("required_gate_set")
    if (
        not isinstance(required, list)
        or not all(isinstance(name, str) for name in required)
        or sorted(required) != sorted(gates)
    ):
        errors.append(
            f"{STATE_RELATIVE}: required_gate_set differs from report"
        )
    return errors


def test_inventory_errors(state: dict, gates: dict) -> list[str]:
    """Reconcile every recorded test count with the generated report."""
    errors: list[str] = []
    inventory = state.get("test_inventory")
    if not isinstance(inventory, dict):
        return errors
    for name, (inventory_key, report_key) in GATE_COUNT_KEYS.items():
        gate = gates.get(name)
        counts = gate.get("counts") if isinstance(gate, dict) else None
        if not isinstance(counts, dict):
            errors.append(f"{STATE_RELATIVE}: {name} counts must be an object")
            continue
        observed = counts.get(report_key)
        if type(observed) is not int or observed < 1:
            errors.append(
                f"{STATE_RELATIVE}: {name} report count is not a positive integer"
            )
            continue
        recorded = inventory.get(inventory_key)
        if type(recorded) is int and recorded != observed:
            errors.append(f"{STATE_RELATIVE}: {name} test count differs")
    return errors


def branch_policy_errors(state: dict) -> list[str]:
    """Validate the state-owned branch, runner and trading policy."""
    errors: list[str] = []
    protection = state.get("branch_protection")
    if not isinstance(protection, dict):
        errors.append(f"{STATE_RELATIVE}: branch_protection must be an object")
    else:
        checks = protection.get("required_checks")
        if (
            not isinstance(checks, list)
            or not all(isinstance(check, str) for check in checks)
            or sorted(checks) != sorted(REQUIRED_CHECKS)
        ):
            errors.append(f"{STATE_RELATIVE}: required check names differ")
        approvals = protection.get("required_approvals")
        if type(approvals) is not int or approvals != 0:
            errors.append(f"{STATE_RELATIVE}: required_approvals is not 0")
        if protection.get("native_q_gated") is not True:
            errors.append(f"{STATE_RELATIVE}: native q is not gated")
    native = state.get("native_q_status")
    expected_execution = (
        "NOT_OBSERVED" if native == "GATED_NOT_RUN" else "OBSERVED"
    )
    if state.get("native_q_runner_execution") != expected_execution:
        errors.append(
            f"{STATE_RELATIVE}: native_q_runner_execution does not match "
            "the native-q gate result"
        )
    if state.get("runner_attestation_mechanism") != "CHECKED":
        errors.append(
            f"{STATE_RELATIVE}: runner_attestation_mechanism is not CHECKED"
        )
    if state.get("latest_branch_protection_captured") is not True:
        errors.append(
            f"{STATE_RELATIVE}: latest_branch_protection_captured is not true"
        )
    trading = state.get("trading_authorization")
    if (
        not isinstance(trading, dict)
        or trading.get("live_execution") != "DISABLED"
        or trading.get("decision") != "NO_TRADE"
    ):
        errors.append(f"{STATE_RELATIVE}: trading authorization is not locked")
    return errors


def branch_policy_report_errors(state: dict, gates: dict) -> list[str]:
    """Reconcile the native-q gate with the generated hosted-ci evidence."""
    hosted_gate = gates.get("hosted_ci")
    hosted = hosted_gate.get("counts") if isinstance(hosted_gate, dict) else None
    if not isinstance(hosted, dict):
        return [f"{STATE_RELATIVE}: hosted_ci counts must be an object"]
    native = hosted.get("native_q_result")
    if native != "GATED_NOT_RUN" or state.get("native_q_status") != native:
        return [f"{STATE_RELATIVE}: native_q_status is not GATED_NOT_RUN"]
    return []


def capture_envelope_errors(
    relative: str, text: str, payload: dict, state: dict
) -> list[str]:
    """Validate the capture metadata, digest and historical labelling."""
    errors: list[str] = []
    if text != canonical_text(payload):
        errors.append(f"{relative}: not canonical JSON (2-space, sorted)")
    digest = payload.get("response_sha256")
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        errors.append(f"{relative}: response_sha256 is not a SHA-256 digest")
    if payload.get("http_status") != 200:
        errors.append(f"{relative}: http_status is not 200")
    for field in ("api_version", "captured_at"):
        if not str(payload.get(field, "")).strip():
            errors.append(f"{relative}: missing {field}")
    note = str(payload.get("note", "")).lower()
    if "historical" not in note:
        errors.append(f"{relative}: capture is not labelled HISTORICAL")
    revision = str(state.get("latest_source_revision", ""))
    if revision and revision.lower() not in note:
        errors.append(f"{relative}: capture is not at {revision}")
    return errors


def capture_policy_errors(
    relative: str, payload: dict, state: dict
) -> list[str]:
    """Reconcile captured settings with the canonical branch policy."""
    errors: list[str] = []
    protection = state.get("branch_protection")
    if not isinstance(protection, dict):
        return [f"{relative}: state branch_protection must be an object"]
    expected = {
        "branch": "main",
        "main_sha": state.get("source_commit"),
        "required_approvals": protection.get("required_approvals"),
    }
    for field, value in expected.items():
        if payload.get(field) != value:
            errors.append(f"{relative}: {field} differs from the state")
    if type(payload.get("required_approvals")) is not int:
        errors.append(f"{relative}: required_approvals is not an integer")
    checks = payload.get("required_checks")
    state_checks = protection.get("required_checks")
    if (
        not isinstance(checks, list)
        or not isinstance(state_checks, list)
        or not all(isinstance(check, str) for check in checks)
        or not all(isinstance(check, str) for check in state_checks)
    ):
        errors.append(f"{relative}: required_checks differ from the state")
    elif sorted(checks) != sorted(protection["required_checks"]):
        errors.append(f"{relative}: required_checks differ from the state")
    for field in (
        "strict_checks",
        "required_conversation_resolution",
        "enforce_admins",
    ):
        if payload.get(field) is not True:
            errors.append(f"{relative}: {field} is not true")
    for field in ("allow_force_pushes", "allow_deletions"):
        if payload.get(field) is not False:
            errors.append(f"{relative}: {field} is not false")
    return errors


def capture_history_errors(relative: str, payload: dict) -> list[str]:
    """Require earlier labelled captures to be preserved."""
    history = payload.get("historical_captures")
    if not isinstance(history, list) or not history:
        return [f"{relative}: historical_captures must be retained"]
    errors: list[str] = []
    for number, item in enumerate(history, 1):
        label = f"{relative}: historical_captures[{number}]"
        if not isinstance(item, dict):
            errors.append(f"{label} incomplete")
            continue
        if "historical" not in str(item.get("note", "")).lower():
            errors.append(f"{label} not labelled HISTORICAL")
        old = str(item.get("response_sha256", ""))
        if not SHA256_RE.fullmatch(old):
            errors.append(f"{label} response_sha256 is not SHA-256")
    return errors


def branch_protection_capture_errors(
    root: pathlib.Path, state: dict
) -> list[str]:
    """Cross-check the fresh branch-protection capture with the state."""
    relative = BRANCH_PROTECTION_CAPTURE_RELATIVE
    text = read_text(root, relative)
    if text is None:
        return [f"{relative}: missing or unreadable"]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"{relative}: invalid JSON: {exc}"]
    if not isinstance(payload, dict):
        return [f"{relative}: object required"]
    errors = capture_envelope_errors(relative, text, payload, state)
    errors.extend(capture_policy_errors(relative, payload, state))
    errors.extend(capture_history_errors(relative, payload))
    return errors


def workstream_errors(state: dict) -> list[str]:
    """Validate workstream coverage, PR range and labelled release history."""
    errors: list[str] = []
    workstreams = state.get("current_workstreams")
    if not isinstance(workstreams, dict):
        errors.append(
            f"{STATE_RELATIVE}: current_workstreams must be an object"
        )
    else:
        missing = set(REQUIRED_WORKSTREAMS) - set(workstreams)
        if missing:
            errors.append(
                f"{STATE_RELATIVE}: missing workstreams "
                f"{', '.join(sorted(missing))}"
            )
    match = RANGE_RE.match(str(state.get("merged_pull_requests")))
    pr = pr_suffix(state)
    if (
        not match
        or not pr.isdigit()
        or match.group(2) != pr
        or (int(match.group(1)) >= int(pr))
    ):
        errors.append(
            f"{STATE_RELATIVE}: merged_pull_requests must end at current PR"
        )
        return errors
    history = state.get("historical_releases")
    if not isinstance(history, list) or not history:
        errors.append(f"{STATE_RELATIVE}: historical_releases must be a list")
        return errors
    for number, record in enumerate(history, 1):
        required = {"note", "pr", "release_version", "scope", "status"}
        label = f"{STATE_RELATIVE}: historical_releases[{number}]"
        if not isinstance(record, dict) or not required <= set(record):
            errors.append(f"{label} incomplete")
            continue
        if "historical" not in str(record["note"]).lower():
            errors.append(f"{label} not labelled historical")
        if type(record["pr"]) is not int or record["pr"] >= int(pr):
            errors.append(f"{label} has an invalid historical PR")
        if not VERSION_RE.fullmatch(str(record["release_version"])):
            errors.append(f"{label} has an invalid release version")
        if record["release_version"] == state.get("release_version"):
            errors.append(f"{label} duplicates the current release version")
    return errors


def read_dict_csv(
    root: pathlib.Path, relative: str, expected_header: tuple[str, ...]
) -> tuple[list[dict[str, str]], list[str]]:
    """Read an exact-schema CSV without silently accepting ragged rows."""
    text = read_text(root, relative)
    if text is None:
        return [], [f"{relative}: missing or unreadable"]
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        rows = list(reader)
    except csv.Error as exc:
        return [], [f"{relative}: malformed CSV: {exc}"]
    errors: list[str] = []
    if tuple(reader.fieldnames or ()) != expected_header:
        errors.append(f"{relative}:1: header is not canonical")
    valid_rows: list[dict[str, str]] = []
    for number, row in enumerate(rows, 2):
        if None in row or any(value is None for value in row.values()):
            errors.append(f"{relative}:{number}: malformed CSV row")
        else:
            valid_rows.append(row)
    return valid_rows, errors


def archive_and_dependency_errors(root: pathlib.Path) -> tuple[int | None, list[str]]:
    """Validate archive contents, active identities and dependency references."""
    done_rows, errors = read_dict_csv(root, "governance/done.csv", DONE_FIELDS)
    active_ids: dict[str, set[str]] = {}
    active_rows: dict[str, list[dict[str, str]]] = {}
    for segment, (relative, id_field) in DONE_SEGMENT_CONTRACTS.items():
        rows, source_errors = read_dict_csv(
            root, relative, ARCHIVE_SOURCE_HEADERS[relative]
        )
        errors.extend(source_errors)
        active_rows[segment] = rows
        identifiers = [row.get(id_field, "") for row in rows]
        if len(identifiers) != len(set(identifiers)):
            errors.append(f"{relative}: duplicate record identifiers")
        active_ids[segment] = set(identifiers)
    errors.extend(
        validate_done_rows(done_rows, closures=CLOSURES, active_ids=active_ids)
    )
    archived_debt = {
        row["source_id"]
        for row in done_rows
        if row.get("segment") == "technical-debt-register"
    }
    for number, row in enumerate(active_rows.get("technical-debt-register", []), 2):
        references = set(re.findall(r"TD-\d{3}", row.get("blocked_by", "")))
        stale = references & archived_debt
        if stale:
            errors.append(
                "governance/technical-debt-register.csv:"
                f"{number}: archived blockers are not open dependencies: "
                + ", ".join(sorted(stale))
            )
    return (len(done_rows) if done_rows or not errors else None), errors


def current_development_errors(root: pathlib.Path, state: dict) -> list[str]:
    """Bind working-tree safety, evidence counts and archive cardinality."""
    errors: list[str] = []
    development = state.get("current_development")
    label = f"{STATE_RELATIVE}: current_development"
    if not isinstance(development, dict):
        return [f"{label} must be an object"]

    head = git_head(root)
    dirty = git_worktree_dirty(root)
    baseline = development.get("baseline")
    match = (
        re.fullmatch(r"([0-9a-fA-F]{40})( plus current working tree)?", baseline)
        if isinstance(baseline, str)
        else None
    )
    if (
        not match
        or not head
        or dirty is None
        or not git_is_ancestor(root, match.group(1), head)
        or bool(match.group(2)) != dirty
    ):
        errors.append(f"{label}.baseline does not match git HEAD and worktree state")
    if development.get("disposition") != "NO_ROUTE":
        errors.append(f"{label}.disposition is not NO_ROUTE")
    if development.get("independent_acceptance") != "PENDING":
        errors.append(f"{label}.independent_acceptance is not PENDING")
    if development.get("independent_acceptance") != state.get(
        "independent_acceptance"
    ):
        errors.append(f"{label}.independent_acceptance differs from release state")

    def count(section: str, field: str, *, positive: bool = False) -> int | None:
        container = development.get(section)
        if not isinstance(container, dict):
            errors.append(f"{label}.{section} must be an object")
            return None
        value = container.get(field)
        minimum = 1 if positive else 0
        if type(value) is not int or value < minimum:
            errors.append(f"{label}.{section}.{field} is not a valid count")
            return None
        return value

    native = development.get("native_checks")
    if type(native) is not int or native < 1:
        errors.append(f"{label}.native_checks is not a positive count")
        native = None
    execution_release = count("execution_integration", "release", positive=True)
    execution_asan = count("execution_integration", "asan_ubsan", positive=True)
    if (
        execution_release is not None
        and execution_asan is not None
        and execution_release != execution_asan
    ):
        errors.append(f"{label}.execution_integration lane counts differ")
    admission = count("signed_admission", "checks", positive=True)
    admission_pg = count("signed_admission", "postgresql_checks")
    if (
        admission is not None
        and admission_pg is not None
        and admission_pg > admission
    ):
        errors.append(f"{label}.signed_admission PostgreSQL count exceeds total")
    exposure = count("cumulative_exposure", "checks", positive=True)
    closures = count("governance_done", "scoped_closures")
    python_passed = count("python_regression", "passed", positive=True)
    python_skipped = count("python_regression", "skipped_runtime_dependent")
    python_deselected = count("python_regression", "deselected")
    python_subtests = count("python_regression", "subtests_passed")
    sandbox_orders = count("upstox_sandbox", "authenticated_orders_sent")
    if sandbox_orders != 0:
        errors.append(f"{label}.upstox_sandbox authenticated orders are not zero")
    done_policy = development.get("governance_done")
    production_qualified = (
        done_policy.get("production_qualified")
        if isinstance(done_policy, dict)
        else None
    )
    if production_qualified is not False:
        errors.append(f"{label}.governance_done.production_qualified is not false")

    observed, archive_errors = archive_and_dependency_errors(root)
    errors.extend(archive_errors)
    if closures is not None and observed != closures:
        errors.append(
            f"{label}.governance_done.scoped_closures differs from done.csv"
        )

    doc_text = read_text(root, "governance/current-state.md")
    if doc_text is None:
        errors.append("governance/current-state.md: missing or unreadable")
        return errors
    doc_lines = doc_text.splitlines()
    current_lines = [
        line
        for line, labelled in zip(doc_lines, labelled_lines(doc_lines), strict=True)
        if not labelled
    ]
    normalized = " ".join(" ".join(current_lines).split())
    fragments = []
    if native is not None:
        fragments.append(f"Native C++ checks under ASan/UBSan: **{native:,} passed")
    if execution_release is not None:
        fragments.append(
            "PostgreSQL execution integration on Release and ASan/UBSan: "
            f"**{execution_release} passed"
        )
    if admission is not None and admission_pg is not None:
        fragments.extend(
            (
                f"Signed admission on Release and ASan/UBSan: **{admission} passed",
                f"including {admission_pg} PostgreSQL checks",
            )
        )
    if exposure is not None:
        fragments.append(f"exposure {exposure}")
    if closures is not None:
        fragments.append(f"{closures} scoped closures")
    if all(
        value is not None
        for value in (
            python_passed,
            python_skipped,
            python_deselected,
            python_subtests,
        )
    ):
        fragments.append(
            f"Complete Python regression: **{python_passed:,} passed, "
            f"{python_skipped} runtime-dependent skips, {python_deselected} "
            f"deselected, and {python_subtests} subtests passed"
        )
    for fragment in fragments:
        if fragment not in normalized:
            errors.append(f"{label}: current-state evidence missing {fragment!r}")
    return errors


def state_errors(root: pathlib.Path, state: dict) -> list[str]:
    """Cross-check the state against read-only repository evidence."""
    errors = required_field_errors(state)
    if errors:
        return errors
    errors.extend(state_schema_errors(state))
    errors.extend(identity_errors(root, state))
    errors.extend(branch_protection_capture_errors(root, state))
    errors.extend(workstream_errors(state))
    errors.extend(branch_policy_errors(state))
    report_text = read_text(root, REPORT_RELATIVE)
    if report_text is None:
        # A generated report is absent in a clean checkout. A point-in-time
        # capture does not claim that volatile file, so generated gates are
        # NOT_APPLICABLE there; a current-state record must still provide it.
        if not is_historical(state):
            errors.append(f"{REPORT_RELATIVE}: missing or unreadable")
        return errors
    report_errors, gates, valid = report_file_errors(
        state, state["source_commit"], is_historical(state), report_text
    )
    errors.extend(report_errors)
    if not valid or is_historical(state):
        return errors
    errors.extend(gate_errors(state, gates))
    errors.extend(test_inventory_errors(state, gates))
    errors.extend(branch_policy_report_errors(state, gates))
    return errors


def check(root: pathlib.Path = ROOT) -> list[str]:
    """Return every release-state defect, with file and field coordinates."""
    state, _text, errors = load_state(root)
    if not state and errors:
        return errors
    errors.extend(state_errors(root, state))
    errors.extend(current_development_errors(root, state))
    errors.extend(inventory_errors(root))
    errors.extend(csv_errors(root, state))
    errors.extend(doc_errors(root, state))
    return errors


def show(root: pathlib.Path = ROOT) -> int:
    """Print a concise summary of the canonical release state."""
    state, _text, errors = load_state(root)
    if errors:
        for error in errors:
            print(error)
        return 1
    for name in (
        "capture_mode",
        "release_id",
        "release_version",
        "release_status",
        "release_scope",
        "merged_pull_requests",
        "main_commit",
        "latest_source_revision",
        "source_commit",
        "manifest_sha256",
        "verification_report_sha256",
        "native_q_status",
        "native_q_runner_execution",
        "runner_attestation_mechanism",
        "latest_branch_protection_captured",
        "independent_acceptance",
    ):
        print(f"{name}: {state.get(name, 'missing')}")
    trading = state.get("trading_authorization")
    if not isinstance(trading, dict):
        trading = {}
    print(
        "trading_authorization: "
        f"{trading.get('live_execution', 'missing')} / "
        f"{trading.get('decision', 'missing')}"
    )
    gate_results = state.get("gate_results")
    if not isinstance(gate_results, dict):
        gate_results = {}
    for name, result in sorted(gate_results.items()):
        print(f"gate {name}: {result}")
    errors = check(root)
    verdict = "FAIL" if errors else success_verdict(state)
    print(f"release state check: {verdict}")
    return 1 if errors else 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command-line interface."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check", help="validate all release-state evidence")
    subparsers.add_parser("show", help="print a canonical state summary")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Dispatch the requested command, failing closed on any defect."""
    args = parse_args(argv)
    try:
        if args.command == "show":
            return show(ROOT)
        errors = check(ROOT)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for error in errors:
        print(error)
    state, _text, _load_errors = load_state(ROOT)
    verdict = "FAIL" if errors else success_verdict(state)
    print(f"release state check: {verdict}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
