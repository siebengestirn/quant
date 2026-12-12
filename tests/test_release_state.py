#!/usr/bin/env python3
"""Offline tests for the canonical release-state validator.

The fixture uses a fictional release identity and counts. A
validator that pins any real-world version, PR, commit or test total fails
these tests, so governance can advance without rewriting the checker.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
_SPEC = importlib.util.spec_from_file_location(
    "check_release_state", ROOT / "scripts" / "check_release_state.py"
)
assert _SPEC is not None and _SPEC.loader is not None
CHECK = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(CHECK)

COMMIT = "a" * 40
STALE_COMMIT = "b" * 40
VERSION = "R9.0.1"
PR = 77
HISTORICAL_VERSION = "R9.0.0"
HISTORICAL_PR = 76
PR_RANGE = f"47-{PR}"
RELEASE_ID = f"{VERSION}-PR{PR}"
SCOPE = "PORTABLE_RESEARCH"
NATIVE = "GATED_NOT_RUN"
W1_TESTS = 47
OLD_W1_TESTS = 14
REQUIRED_CHECKS = 4
LATEST_SOURCE_PR = PR + 1
LATEST_SOURCE_REVISION = f"PR #{LATEST_SOURCE_PR}"
RUNNER_EXECUTION = "NOT_OBSERVED"
ATTESTATION_MECHANISM = "CHECKED"
DOC_PATHS = CHECK.DOC_PATHS
GATE_NAMES = (
    "audit_disposition_tests",
    "ci_security_tests",
    "historical_data_and_provenance_tests",
    "hosted_ci",
    "native_q_checker_tests",
    "portable_cpp",
    "portable_pytest",
    "release_bundle_tests",
    "sanitizer",
    "state_freshness",
    "terminology_audit",
    "verify_report_tests",
    "w1",
)
GATE_COUNTS = {
    "audit_disposition_tests": {"passed": 38},
    "ci_security_tests": {"passed": 13},
    "historical_data_and_provenance_tests": {"passed": 355},
    "hosted_ci": {"native_q_result": NATIVE},
    "native_q_checker_tests": {"passed": 7},
    "portable_cpp": {"checks": 901},
    "portable_pytest": {"passed": 52},
    "release_bundle_tests": {"passed": 142},
    "sanitizer": {"sanitizer_checks": 901},
    "verify_report_tests": {"passed": 172},
    "w1": {"passed": W1_TESTS},
}
INVENTORY_KEYS = {
    "audit_disposition_tests": "audit_disposition_tests",
    "ci_security_tests": "ci_security_tests",
    "historical_data_and_provenance_tests": (
        "historical_data_and_provenance_tests"
    ),
    "native_q_checker_tests": "native_q_checker_tests",
    "portable_cpp": "cpp_checks",
    "portable_pytest": "portable_pytest",
    "release_bundle_tests": "release_bundle_tests",
    "sanitizer": "sanitizer_checks",
    "verify_report_tests": "verify_report_tests",
    "w1": "w1",
}
CSV_HEADERS = {
    "governance/requirements-traceability.csv": (
        "requirement_id",
        "workstream",
        "requirement",
        "current_status",
        "evidence",
        "verification",
        "gated_by",
        "acceptance_evidence",
        "release_metadata",
    ),
    "governance/technical-debt-register.csv": (
        "id",
        "priority",
        "area",
        "description",
        "evidence",
        "status",
        "blocked_by",
        "exit_evidence",
        "release_metadata",
    ),
    "governance/security-findings.csv": (
        "id",
        "severity",
        "area",
        "finding",
        "evidence",
        "status",
        "mitigation",
        "residual_risk",
        "release_metadata",
    ),
    "governance/research-report-registry.csv": (
        "report_id",
        "snapshot",
        "trades",
        "net_pnl",
        "sharpe",
        "holdout_status",
        "dataset_digest",
        "research_sha",
        "strategy_version",
        "universe_version",
        "cost_model",
        "report_digest",
        "provenance_status",
        "release_metadata",
    ),
}
CURRENT_RECORD = (
    f"{VERSION} / PR #{PR} is COMPLETE; {W1_TESTS} W1 tests; "
    f"{REQUIRED_CHECKS} required checks; {SCOPE}; "
    f"native q {NATIVE}; runner execution {RUNNER_EXECUTION}; "
    f"attestation mechanism {ATTESTATION_MECHANISM}; "
    f"latest source revision {LATEST_SOURCE_REVISION}.\n"
)
HISTORICAL_RECORD = (
    "\n## HISTORICAL release history\n\n"
    f"{HISTORICAL_VERSION} IN PROGRESS; PR #{HISTORICAL_PR}; "
    f"W1 {OLD_W1_TESTS} tests; 12 offline tests.\n"
)
DEVELOPMENT_RECORD = (
    "\n## Current measured development evidence\n\n"
    "Native C++ checks under ASan/UBSan: **14,795 passed, 0 failures**.\n"
    "PostgreSQL execution integration on Release and ASan/UBSan: "
    "**334 passed, 0 failures** on each lane.\n"
    "Signed admission on Release and ASan/UBSan: **32 passed, 0 failures** "
    "on each lane, including 21 PostgreSQL checks.\n"
    "Component checks include exposure 53.\n"
    "Complete Python regression: **1,857 passed, 12 runtime-dependent skips, "
    "129 deselected, and 2 subtests passed**.\n"
    "Scoped governance closures: 2 scoped closures; production_qualified=false.\n"
)


def git(root: Path, *args: str) -> str:
    """Run Git in a temporary repository and require success."""
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result.stdout.strip()


def write_json(root: Path, relative: str, payload: dict) -> None:
    """Write canonical JSON to a path under the temporary repository."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CHECK.canonical_text(payload), encoding="utf-8")


def write_csv(root: Path, relative: str, header: tuple[str, ...]) -> None:
    """Write one typed fixture row carrying the designated release record."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    row = ["fixture"] * len(header)
    row[0] = CHECK.CSV_RELEASE_RECORD_IDS[relative]
    row[-1] = CURRENT_RECORD.strip()
    for index, field in enumerate(header):
        if field == "priority":
            row[index] = "P1"
        elif field == "severity":
            row[index] = "MEDIUM"
        elif field in {
            "trades",
            "net_pnl",
            "sharpe",
            "dataset_digest",
            "research_sha",
            "report_digest",
        }:
            row[index] = "NOT APPLICABLE"
    status_index = CHECK.CSV_STATUS_FIELDS.get(relative)
    if status_index is not None:
        row[status_index] = "HISTORICAL"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerow(row)


def make_report(commit: str = COMMIT) -> dict:
    """Build a minimal, valid assurance report with fixture counts."""
    gates = []
    for name in GATE_NAMES:
        gates.append(
            {
                "name": name,
                "command": "offline fixture",
                "exit_code": 0,
                "counts": GATE_COUNTS.get(name, {}),
                "result": "PASS",
                "steps": [],
            }
        )
    return {
        "schema_version": 1,
        "release_scope": SCOPE,
        "commit": commit,
        "overall": "PASS",
        "gates": gates,
    }


def make_state(commit: str, digest: str) -> dict:
    """Build a canonical release state for the fixture repository."""
    return {
        "branch_protection": {
            "native_q_gated": True,
            "required_approvals": 0,
            "required_checks": list(CHECK.REQUIRED_CHECKS),
        },
        "capture_context": f"Point-in-time capture at PR #{PR}",
        "capture_mode": "CURRENT",
        "captured_state_basis": f"captured fixture evidence at PR #{PR}",
        "current_development": {
            "baseline": f"{commit} plus current working tree",
            "cumulative_exposure": {"checks": 53},
            "disposition": "NO_ROUTE",
            "execution_integration": {
                "asan_ubsan": 334,
                "release": 334,
                "thread_sanitizer": "NOT_RUN",
            },
            "governance_done": {
                "production_qualified": False,
                "scoped_closures": 2,
            },
            "independent_acceptance": "PENDING",
            "native_checks": 14795,
            "python_regression": {
                "deselected": 129,
                "passed": 1857,
                "skipped_runtime_dependent": 12,
                "status": "PASS",
                "subtests_passed": 2,
            },
            "signed_admission": {
                "checks": 32,
                "postgresql_checks": 21,
            },
            "upstox_sandbox": {"authenticated_orders_sent": 0},
        },
        "current_workstreams": {
            name: "PARTIAL" for name in CHECK.REQUIRED_WORKSTREAMS
        },
        "gate_results": {name: "PASS" for name in GATE_NAMES},
        "historical_releases": [
            {
                "note": f"HISTORICAL fixture release at PR #{HISTORICAL_PR}",
                "pr": HISTORICAL_PR,
                "release_version": HISTORICAL_VERSION,
                "scope": SCOPE,
                "status": "COMPLETE",
            }
        ],
        "independent_acceptance": "PENDING",
        "latest_branch_protection_captured": True,
        "latest_source_revision": LATEST_SOURCE_REVISION,
        "main_captured_basis": (
            f"captured product baseline commit at PR #{PR}"
        ),
        "main_commit": STALE_COMMIT,
        "manifest_basis": "captured fixture manifest",
        "manifest_sha256": "0" * 64,
        "merged_pull_requests": PR_RANGE,
        "native_q_runner_execution": RUNNER_EXECUTION,
        "native_q_status": NATIVE,
        "release_id": RELEASE_ID,
        "release_scope": SCOPE,
        "release_status": "COMPLETE",
        "release_version": VERSION,
        "report_basis": "captured fixture report",
        "required_gate_set": list(GATE_NAMES),
        "runner_attestation_mechanism": ATTESTATION_MECHANISM,
        "source_commit": commit,
        "source_commit_basis": (
            f"captured fixture source commit at PR #{LATEST_SOURCE_PR}"
        ),
        "test_inventory": {
            inventory_key: GATE_COUNTS[gate]["passed"]
            for gate, inventory_key in INVENTORY_KEYS.items()
            if "passed" in GATE_COUNTS[gate]
        }
        | {
            "cpp_checks": GATE_COUNTS["portable_cpp"]["checks"],
            "sanitizer_checks": GATE_COUNTS["sanitizer"]["sanitizer_checks"],
        },
        "trading_authorization": {
            "decision": "NO_TRADE",
            "live_execution": "DISABLED",
        },
        "verification_report_sha256": digest,
    }


def write_branch_protection_capture(root: Path, head: str) -> None:
    """Write a fresh, HISTORICAL-labelled branch-protection capture."""
    write_json(
        root,
        CHECK.BRANCH_PROTECTION_CAPTURE_RELATIVE,
        {
            "allow_deletions": False,
            "allow_force_pushes": False,
            "api_version": "2022-11-28",
            "branch": "main",
            "captured_at": "2026-11-28T00:00:00Z",
            "endpoint": (
                "https://api.github.com/repos/fixture/quant/branches/main/"
                "protection"
            ),
            "enforce_admins": True,
            "historical_captures": [
                {
                    "captured_at": "2026-11-27T00:00:00Z",
                    "main_sha": STALE_COMMIT,
                    "note": (
                        f"HISTORICAL point-in-time capture at PR #{PR - 1}"
                    ),
                    "response_sha256": "1" * 64,
                }
            ],
            "http_protocol": "HTTP/2.0",
            "http_status": 200,
            "main_sha": head,
            "note": (
                "HISTORICAL point-in-time capture at " + LATEST_SOURCE_REVISION
            ),
            "required_approvals": 0,
            "required_checks": list(CHECK.REQUIRED_CHECKS),
            "required_conversation_resolution": True,
            "response_sha256": "2" * 64,
            "strict_checks": True,
        },
    )


def write_state(root: Path) -> None:
    """Refresh the fixture state with the current HEAD and report digest."""
    report_bytes = (root / CHECK.REPORT_RELATIVE).read_bytes()
    digest = hashlib.sha256(report_bytes).hexdigest()
    head = git(root, "rev-parse", "HEAD")
    write_branch_protection_capture(root, head)
    write_json(root, CHECK.STATE_RELATIVE, make_state(head, digest))


@pytest.fixture(name="sandbox")
def _sandbox(tmp_path: Path) -> Path:
    """Build a clean repository with a valid canonical release state."""
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "user.name", "Release State Test")
    report = make_report()
    write_json(tmp_path, CHECK.REPORT_RELATIVE, report)
    for relative in DOC_PATHS:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"# Fixture\n\n## CURRENT RELEASE RECORD (authoritative)\n\n"
            f"{CURRENT_RECORD}{DEVELOPMENT_RECORD}{HISTORICAL_RECORD}",
            encoding="utf-8",
        )
    for relative, header in CSV_HEADERS.items():
        write_csv(tmp_path, relative, header)
    archived = []
    for segment, source_id in (
        ("technical-debt-register", "TD-005"),
        ("security-findings", "SEC-001"),
    ):
        source_path, id_field = CHECK.DONE_SEGMENT_CONTRACTS[segment]
        original = {
            field: "fixture" for field in CHECK.ARCHIVE_SOURCE_HEADERS[source_path]
        }
        original[id_field] = source_id
        closure_scope, residual_blockers = CHECK.CLOSURES[segment]["records"][
            source_id
        ]
        archived.append(
            {
                "segment": segment,
                "source_path": source_path,
                "source_id": source_id,
                "closure_scope": closure_scope,
                "archived_on": "2026-12-10",
                "production_qualified": "false",
                "residual_blockers": residual_blockers,
                "original_record_json": json.dumps(original, sort_keys=True),
            }
        )
    with (tmp_path / "governance/done.csv").open(
        "w", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=CHECK.DONE_FIELDS)
        writer.writeheader()
        writer.writerows(archived)
    defects = tmp_path / "governance/defects-register.csv"
    with defects.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(
            CHECK.ARCHIVE_SOURCE_HEADERS["governance/defects-register.csv"]
        )
    write_json(
        tmp_path,
        CHECK.INVENTORY_RELATIVE,
        {
            "entries": [
                {
                    "class": "policy",
                    "owner": "maintainer",
                    "path": CHECK.STATE_RELATIVE,
                    "purpose": "Canonical release state",
                    "retention": "current",
                }
            ]
        },
    )
    tracked = [
        CHECK.REPORT_RELATIVE,
        CHECK.INVENTORY_RELATIVE,
        *DOC_PATHS,
        *CSV_HEADERS,
    ]
    git(tmp_path, "add", *tracked)
    git(tmp_path, "commit", "-q", "-m", "fixture evidence")
    head = git(tmp_path, "rev-parse", "HEAD")
    write_json(tmp_path, CHECK.REPORT_RELATIVE, make_report(head))
    write_state(tmp_path)
    return tmp_path


def update_state(sandbox: Path, **changes: object) -> dict:
    """Apply fixture state changes and persist canonical JSON."""
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state.update(changes)
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    return state


def test_valid_state_passes(sandbox: Path) -> None:
    """A clean canonical state and reconciled documents pass every check."""
    assert CHECK.check(sandbox) == []


def test_identity_is_derived_not_hardcoded(sandbox: Path) -> None:
    """A fictional release identity passes, proving no pinned real release."""
    assert VERSION != "R8.4.2" and PR != 66
    assert LATEST_SOURCE_PR != 70
    assert CHECK.check(sandbox) == []


def test_capture_mode_is_explicit_not_negated_prose(sandbox: Path) -> None:
    update_state(
        sandbox,
        capture_context="NOT HISTORICAL current release",
        capture_mode="NOT HISTORICAL",
    )

    errors = CHECK.check(sandbox)

    assert any("capture_mode must be CURRENT or HISTORICAL" in e for e in errors)


def test_historical_success_is_not_an_unqualified_release_pass(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mark_historical(sandbox)

    assert CHECK.show(sandbox) == 0
    assert "HISTORICAL_CONSISTENCY_PASS" in capsys.readouterr().out


def test_missing_release_scope_policy_fails_closed(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    monkeypatch.setattr(CHECK, "ROOT", sandbox / "missing-policy-root")

    errors = CHECK.identity_errors(sandbox, state)

    assert "governance/release-state.json: release-scope policy is unavailable" in errors


def test_bound_identity_fails(sandbox: Path) -> None:
    """A release id that disagrees with version and PR fails closed."""
    update_state(sandbox, release_id="R9.9.9-PR99")
    errors = CHECK.check(sandbox)
    assert any("release_id is not bound to version and PR" in e for e in errors)


def test_stale_source_commit_fails(sandbox: Path) -> None:
    """A source commit that no longer matches git HEAD fails closed."""
    update_state(sandbox, source_commit=STALE_COMMIT)
    errors = CHECK.check(sandbox)
    assert any("source_commit does not match git HEAD" in e for e in errors)


def test_baseline_commit_may_differ_from_latest_source(sandbox: Path) -> None:
    """The captured product baseline pin is not the latest source commit."""
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    assert state["main_commit"] != state["source_commit"]
    assert CHECK.check(sandbox) == []


def test_source_revision_must_follow_product_baseline(sandbox: Path) -> None:
    """A source revision older than the product release baseline fails."""
    update_state(sandbox, latest_source_revision=f"PR #{PR - 1}")
    errors = CHECK.check(sandbox)
    assert any("latest_source_revision predates" in e for e in errors)


def test_source_revision_grammar_fails_closed(sandbox: Path) -> None:
    """The source revision must be an explicit PR token."""
    update_state(sandbox, latest_source_revision="v78")
    errors = CHECK.check(sandbox)
    assert any("latest_source_revision must be" in e for e in errors)


def test_runner_execution_must_match_native_q_result(sandbox: Path) -> None:
    """A skipped native-q result cannot claim observed runner execution."""
    update_state(sandbox, native_q_runner_execution="OBSERVED")
    errors = CHECK.check(sandbox)
    assert any("native_q_runner_execution does not match" in e for e in errors)


def test_attestation_mechanism_must_be_checked(sandbox: Path) -> None:
    """An unverified attestation mechanism fails closed."""
    update_state(sandbox, runner_attestation_mechanism="ASSUMED")
    errors = CHECK.check(sandbox)
    assert any(
        "runner_attestation_mechanism is not CHECKED" in e for e in errors
    )


def test_boolean_required_approvals_is_not_an_integer_zero(sandbox: Path) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["branch_protection"]["required_approvals"] = False
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any("required_approvals is not 0" in error for error in errors)


def test_duplicate_required_check_fails_closed(sandbox: Path) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["branch_protection"]["required_checks"].append(
        state["branch_protection"]["required_checks"][0]
    )
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any("required check names differ" in error for error in errors)


def test_invalid_pr_range_returns_errors_without_including_history(
    sandbox: Path,
) -> None:
    update_state(sandbox, merged_pull_requests="invalid")

    errors = CHECK.check(sandbox)

    assert any("merged_pull_requests must end at current PR" in e for e in errors)


def test_branch_protection_capture_flag_is_required(sandbox: Path) -> None:
    """The fresh branch-protection capture must be declared present."""
    update_state(sandbox, latest_branch_protection_captured=False)
    errors = CHECK.check(sandbox)
    assert any(
        "latest_branch_protection_captured is not true" in e for e in errors
    )


def test_branch_protection_capture_digest_must_be_sha256(
    sandbox: Path,
) -> None:
    """A malformed response digest in the fresh capture fails closed."""
    path = sandbox / CHECK.BRANCH_PROTECTION_CAPTURE_RELATIVE
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["response_sha256"] = "not-a-digest"
    write_json(sandbox, CHECK.BRANCH_PROTECTION_CAPTURE_RELATIVE, payload)
    errors = CHECK.check(sandbox)
    assert any("response_sha256 is not a SHA-256 digest" in e for e in errors)


def test_captured_boolean_approvals_is_not_an_integer_zero(
    sandbox: Path,
) -> None:
    path = sandbox / CHECK.BRANCH_PROTECTION_CAPTURE_RELATIVE
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["required_approvals"] = False
    write_json(sandbox, CHECK.BRANCH_PROTECTION_CAPTURE_RELATIVE, payload)

    errors = CHECK.check(sandbox)

    assert any("required_approvals is not an integer" in e for e in errors)


def test_pr_range_binding_fails(sandbox: Path) -> None:
    """A changed PR range breaks the derived release-id binding."""
    update_state(sandbox, merged_pull_requests=f"47-{HISTORICAL_PR}")
    errors = CHECK.check(sandbox)
    assert any("release_id is not bound to version and PR" in e for e in errors)


def test_required_current_workstream_cannot_be_removed(sandbox: Path) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    del state["current_workstreams"]["W34"]
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any("missing workstreams W34" in error for error in errors)


def update_development(sandbox: Path, **changes: object) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["current_development"].update(changes)
    write_json(sandbox, CHECK.STATE_RELATIVE, state)


def test_current_development_route_lock_fails_closed(sandbox: Path) -> None:
    update_development(sandbox, disposition="ROUTE_ALLOWED")

    errors = CHECK.check(sandbox)

    assert any("disposition is not NO_ROUTE" in error for error in errors)


def test_current_development_baseline_must_match_head(sandbox: Path) -> None:
    update_development(sandbox, baseline=f"{STALE_COMMIT} plus current working tree")

    errors = CHECK.check(sandbox)

    assert any("baseline does not match git HEAD" in error for error in errors)


def test_current_development_baseline_can_be_ancestor_on_clean_head(
    sandbox: Path,
) -> None:
    ancestor = git(sandbox, "rev-parse", "HEAD")
    mark_historical(sandbox)
    update_development(sandbox, baseline=ancestor)
    git(sandbox, "add", "-A")
    git(sandbox, "commit", "-q", "-m", "test: advance clean baseline")

    assert git(sandbox, "rev-parse", "HEAD") != ancestor
    assert git(sandbox, "status", "--porcelain") == ""
    assert CHECK.check(sandbox) == []


def test_current_development_python_count_must_match_document(
    sandbox: Path,
) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["current_development"]["python_regression"]["passed"] += 1
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any("Complete Python regression" in error for error in errors)


def test_current_development_archive_count_must_match_done_csv(
    sandbox: Path,
) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["current_development"]["governance_done"]["scoped_closures"] += 1
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any("scoped_closures differs from done.csv" in error for error in errors)


def test_authenticated_sandbox_order_count_must_remain_zero(
    sandbox: Path,
) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["current_development"]["upstox_sandbox"]["authenticated_orders_sent"] = 1
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any("authenticated orders are not zero" in error for error in errors)


def test_test_inventory_must_match_report(sandbox: Path) -> None:
    """A recorded count that disagrees with the generated report fails."""
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["test_inventory"]["w1"] = W1_TESTS + 1
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    errors = CHECK.check(sandbox)
    assert any("w1 test count differs" in e for e in errors)


@pytest.mark.parametrize("gate_name", tuple(CHECK.GATE_COUNT_KEYS))
def test_every_inventory_count_rejects_boolean_values(
    sandbox: Path, gate_name: str
) -> None:
    inventory_key, _report_key = CHECK.GATE_COUNT_KEYS[gate_name]
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["test_inventory"][inventory_key] = True
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any(
        f"{gate_name} inventory count is not a positive integer" in error
        for error in errors
    )


def test_report_inventory_count_rejects_boolean_values(sandbox: Path) -> None:
    report_path = sandbox / CHECK.REPORT_RELATIVE
    report = json.loads(report_path.read_text())
    next(gate for gate in report["gates"] if gate["name"] == "w1")["counts"][
        "passed"
    ] = True
    write_json(sandbox, CHECK.REPORT_RELATIVE, report)
    digest = hashlib.sha256(report_path.read_bytes()).hexdigest()
    update_state(sandbox, verification_report_sha256=digest)

    errors = CHECK.check(sandbox)

    assert any("w1 report count is not a positive integer" in e for e in errors)


def test_unmapped_inventory_field_fails_closed(sandbox: Path) -> None:
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["test_inventory"]["unvalidated_tests"] = 999
    write_json(sandbox, CHECK.STATE_RELATIVE, state)

    errors = CHECK.check(sandbox)

    assert any("test_inventory fields differ from policy" in e for e in errors)


def test_malformed_gate_results_return_validation_errors(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    update_state(sandbox, gate_results="not-an-object")

    errors = CHECK.check(sandbox)

    assert any("gate_results must be an object" in error for error in errors)
    assert CHECK.show(sandbox) == 1
    capsys.readouterr()


def test_malformed_gate_counts_return_validation_errors(sandbox: Path) -> None:
    report_path = sandbox / CHECK.REPORT_RELATIVE
    report = json.loads(report_path.read_text())
    next(gate for gate in report["gates"] if gate["name"] == "w1")["counts"] = (
        "not-an-object"
    )
    write_json(sandbox, CHECK.REPORT_RELATIVE, report)
    digest = hashlib.sha256(report_path.read_bytes()).hexdigest()
    update_state(sandbox, verification_report_sha256=digest)

    errors = CHECK.check(sandbox)

    assert any("w1 counts must be an object" in error for error in errors)


def test_gate_result_must_match_report(sandbox: Path) -> None:
    """A changed gate result fails against the current report."""
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    state["gate_results"]["w1"] = "FAIL"
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    errors = CHECK.check(sandbox)
    assert any("gate w1 result differs" in e for e in errors)


def test_stale_test_count_in_current_doc_fails(sandbox: Path) -> None:
    """An old W1 test count in a current-state section fails."""
    path = sandbox / DOC_PATHS[0]
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            CURRENT_RECORD, CURRENT_RECORD + f"W1 {OLD_W1_TESTS} tests.\n"
        ),
        encoding="utf-8",
    )
    errors = CHECK.check(sandbox)
    assert any(f"stale W1 {OLD_W1_TESTS} tests" in e for e in errors)


def test_stale_pr_claim_in_current_doc_fails(sandbox: Path) -> None:
    """A historical PR claimed as a current release fails."""
    path = sandbox / DOC_PATHS[0]
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            CURRENT_RECORD,
            CURRENT_RECORD + f"PR #{HISTORICAL_PR} is the current release.\n",
        ),
        encoding="utf-8",
    )
    errors = CHECK.check(sandbox)
    assert any(f"stale PR #{HISTORICAL_PR} current claim" in e for e in errors)


def test_stale_version_claim_in_current_doc_fails(sandbox: Path) -> None:
    """A historical version claimed as a current release fails."""
    path = sandbox / DOC_PATHS[0]
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            CURRENT_RECORD,
            CURRENT_RECORD + f"{HISTORICAL_VERSION} is the current release.\n",
        ),
        encoding="utf-8",
    )
    errors = CHECK.check(sandbox)
    assert any(f"stale {HISTORICAL_VERSION} current claim" in e for e in errors)


def test_historical_section_with_old_values_passes(sandbox: Path) -> None:
    """Historical-labelled records may retain superseded values."""
    assert CHECK.check(sandbox) == []


def test_missing_required_field_fails(sandbox: Path) -> None:
    """A canonical state with a missing required field fails."""
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    del state["manifest_sha256"]
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    errors = CHECK.check(sandbox)
    assert any("missing required field manifest_sha256" in e for e in errors)


def test_bad_csv_field_count_fails(sandbox: Path) -> None:
    """A register row with the wrong field count fails."""
    path = sandbox / "governance/requirements-traceability.csv"
    with path.open("a", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(["short", "row"])
    errors = CHECK.check(sandbox)
    assert any("expected 9" in e for e in errors)


@pytest.mark.parametrize("relative", tuple(CHECK.CSV_HEADERS))
def test_csv_header_cannot_contain_appended_release_metadata(
    sandbox: Path, relative: str
) -> None:
    """Metadata appended to a column name fails even at the same width."""
    path = sandbox / relative
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert tuple(rows[0]) == CHECK.CSV_HEADERS[relative]
    rows[0][-1] += " Imported source record — PR #104; R8.4.3 COMPLETE."
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)

    errors = CHECK.check(sandbox)

    assert f"{relative}:1: header is not canonical" in errors


@pytest.mark.parametrize("relative", tuple(CHECK.CSV_HEADERS))
def test_release_tokens_cannot_be_assembled_from_unrelated_rows(
    sandbox: Path, relative: str
) -> None:
    """Only the designated release row can satisfy release-token checks."""
    path = sandbox / relative
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    unrelated = rows[1].copy()
    unrelated[0] = {
        "governance/requirements-traceability.csv": "W99",
        "governance/technical-debt-register.csv": "TD-999",
        "governance/security-findings.csv": "SEC-999",
        "governance/research-report-registry.csv": "RR-999",
    }[relative]
    rows[1][-1] = "HISTORICAL imported metadata"
    rows.append(unrelated)
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)

    errors = CHECK.check(sandbox)

    assert any(
        f"{relative}: current record missing W1 {W1_TESTS} tests" in error
        for error in errors
    )


@pytest.mark.parametrize(
    ("relative", "field", "value", "expected"),
    (
        (
            "governance/technical-debt-register.csv",
            "priority",
            "P9",
            "field priority must be one of",
        ),
        (
            "governance/security-findings.csv",
            "severity",
            "UNKNOWN",
            "field severity must be one of",
        ),
        (
            "governance/research-report-registry.csv",
            "trades",
            "1.5",
            "field trades must be a non-negative integer or sentinel",
        ),
        (
            "governance/research-report-registry.csv",
            "dataset_digest",
            "not-a-digest",
            "field dataset_digest must be a SHA-256 digest or sentinel",
        ),
        (
            "governance/research-report-registry.csv",
            "net_pnl",
            "INR 1.234",
            "field net_pnl must be an INR amount or sentinel",
        ),
        (
            "governance/research-report-registry.csv",
            "sharpe",
            "1.2.3",
            "field sharpe must be a decimal number or sentinel",
        ),
        (
            "governance/research-report-registry.csv",
            "research_sha",
            "48ef6c5 plus current working tree",
            "field research_sha must be a full commit SHA or sentinel",
        ),
        (
            "governance/requirements-traceability.csv",
            "requirement_id",
            "not a valid identifier",
            "field requirement_id has an invalid identifier",
        ),
    ),
)
def test_csv_logical_field_types_fail_closed(
    sandbox: Path, relative: str, field: str, value: str, expected: str
) -> None:
    path = sandbox / relative
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    rows[1][rows[0].index(field)] = value
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)

    errors = CHECK.check(sandbox)

    assert any(expected in error for error in errors)


def test_malformed_csv_returns_a_validation_error(sandbox: Path) -> None:
    relative = "governance/requirements-traceability.csv"
    path = sandbox / relative
    path.write_text(
        ",".join(CHECK.CSV_HEADERS[relative]) + '\n"unterminated',
        encoding="utf-8",
    )

    errors = CHECK.check(sandbox)

    assert any(f"{relative}: malformed CSV:" in error for error in errors)


def test_non_release_current_wording_is_not_a_release_status(
    sandbox: Path,
) -> None:
    relative = "governance/technical-debt-register.csv"
    path = sandbox / relative
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    rows[1][CHECK.CSV_STATUS_FIELDS[relative]] = (
        "PARTIAL / EXACT CURRENT FULL RERUN OPEN"
    )
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)

    assert CHECK.check(sandbox) == []


@pytest.mark.parametrize(
    "replacement",
    (
        f"{W1_TESTS} unrelated tests",
        f"W1-D {W1_TESTS} tests",
        f"W1-A: {W1_TESTS} tests",
        f"W10 {W1_TESTS} tests",
    ),
)
def test_unrelated_test_total_does_not_satisfy_w1(
    sandbox: Path, replacement: str
) -> None:
    relative = "governance/technical-debt-register.csv"
    path = sandbox / relative
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    rows[1][-1] = rows[1][-1].replace(
        f"{W1_TESTS} W1 tests", replacement
    )
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)

    errors = CHECK.check(sandbox)

    assert any("current record missing W1 47 tests" in e for e in errors)


def test_duplicate_csv_identifier_fails_closed(sandbox: Path) -> None:
    relative = "governance/security-findings.csv"
    path = sandbox / relative
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    duplicate = rows[1].copy()
    rows.append(duplicate)
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)

    errors = CHECK.check(sandbox)

    assert f"{relative}: duplicate record identifiers" in errors


def test_done_archive_contents_are_validated(sandbox: Path) -> None:
    path = sandbox / "governance/done.csv"
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows[0]["production_qualified"] = "true"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CHECK.DONE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    errors = CHECK.check(sandbox)

    assert any("production_qualified is not false" in e for e in errors)


def test_unwhitelisted_archive_closure_fails_release_validation(
    sandbox: Path,
) -> None:
    path = sandbox / "governance/done.csv"
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows[0]["source_id"] = "TD-999"
    original = json.loads(rows[0]["original_record_json"])
    original["id"] = "TD-999"
    rows[0]["original_record_json"] = json.dumps(original, sort_keys=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CHECK.DONE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    errors = CHECK.check(sandbox)

    assert any("closure is not in the explicit whitelist" in e for e in errors)


def test_archive_closure_metadata_must_match_shared_whitelist(
    sandbox: Path,
) -> None:
    path = sandbox / "governance/done.csv"
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows[0]["closure_scope"] = "UNREVIEWED_CLOSURE"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CHECK.DONE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    errors = CHECK.check(sandbox)

    assert any("closure metadata differs from whitelist" in e for e in errors)


def test_ragged_done_row_returns_validation_errors(sandbox: Path) -> None:
    path = sandbox / "governance/done.csv"
    with path.open("a", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(
            ("technical-debt-register", "governance/technical-debt-register.csv")
        )

    errors = CHECK.check(sandbox)

    assert any("governance/done.csv:4: malformed CSV row" in e for e in errors)


def test_active_debt_cannot_depend_on_archived_debt(sandbox: Path) -> None:
    path = sandbox / "governance/technical-debt-register.csv"
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows[0]["blocked_by"] = "TD-005"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    errors = CHECK.check(sandbox)

    assert any("archived blockers are not open dependencies: TD-005" in e for e in errors)


def test_current_csv_row_cannot_hide_behind_header_or_historical_metadata(
    sandbox: Path,
) -> None:
    """A contradictory CURRENT row fails even when the header is current."""
    path = sandbox / "governance/requirements-traceability.csv"
    rows = list(csv.reader(path.read_text(encoding="utf-8").splitlines()))
    rows[1] = ["outdated", "outdated", "outdated", "CURRENT"] + [
        "outdated"
    ] * 4 + ["HISTORICAL trailing metadata"]
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)
    errors = CHECK.check(sandbox)
    assert any("current record missing W1 47 tests" in error for error in errors)
    assert any(
        "current record missing PR #78" in error
        for error in errors
    )


def test_noncanonical_json_fails(sandbox: Path) -> None:
    """Reformatted JSON fails the canonical-form requirement."""
    path = sandbox / CHECK.STATE_RELATIVE
    path.write_text(json.dumps(json.loads(path.read_text())), encoding="utf-8")
    errors = CHECK.check(sandbox)
    assert any("not canonical JSON" in e for e in errors)


def test_missing_source_commit_fails(sandbox: Path) -> None:
    """A state without the latest source commit fails required-field checks."""
    state = json.loads((sandbox / CHECK.STATE_RELATIVE).read_text())
    del state["source_commit"]
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    errors = CHECK.check(sandbox)
    assert any("missing required field source_commit" in e for e in errors)


def test_show_reports_the_canonical_state(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The show command prints both release identities and evidence status."""
    assert CHECK.show(sandbox) == 0
    printed = capsys.readouterr().out
    for token in (
        RELEASE_ID,
        LATEST_SOURCE_REVISION,
        RUNNER_EXECUTION,
        ATTESTATION_MECHANISM,
    ):
        assert token in printed


def mark_historical(sandbox: Path) -> dict:
    """Label the fixture state as a historical capture and return it."""
    return update_state(
        sandbox,
        capture_context=f"HISTORICAL capture at PR #{HISTORICAL_PR}",
        capture_mode="HISTORICAL",
    )


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    (
        ("gate_results", "not-an-object", "gate_results must be an object"),
        ("required_gate_set", "not-a-list", "required_gate_set must be unique text"),
        ("native_q_status", "ARBITRARY", "native_q_status is not recognized"),
        (
            "native_q_runner_execution",
            "ARBITRARY",
            "native_q_runner_execution is not recognized",
        ),
    ),
)
def test_historical_mode_still_validates_state_structure(
    sandbox: Path, field: str, value: object, expected: str
) -> None:
    mark_historical(sandbox)
    (sandbox / CHECK.REPORT_RELATIVE).unlink()
    update_state(sandbox, **{field: value})

    errors = CHECK.check(sandbox)

    assert any(expected in error for error in errors)


def test_historical_mode_still_validates_inventory_fields(sandbox: Path) -> None:
    state = mark_historical(sandbox)
    state["test_inventory"]["unvalidated_tests"] = True
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    (sandbox / CHECK.REPORT_RELATIVE).unlink()

    errors = CHECK.check(sandbox)

    assert any("test_inventory fields differ from policy" in e for e in errors)


def test_historical_state_without_generated_report_passes(
    sandbox: Path,
) -> None:
    """A generated report absent from a clean historical checkout is N/A."""
    mark_historical(sandbox)
    (sandbox / CHECK.REPORT_RELATIVE).unlink()
    assert CHECK.check(sandbox) == []


def test_current_state_without_generated_report_fails(sandbox: Path) -> None:
    """A current-state record must still provide the generated report."""
    (sandbox / CHECK.REPORT_RELATIVE).unlink()
    errors = CHECK.check(sandbox)
    assert any(
        f"{CHECK.REPORT_RELATIVE}: missing or unreadable" in error
        for error in errors
    )


def test_clean_checkout_still_validates_runner_fields(sandbox: Path) -> None:
    """A missing generated report does not waive runner evidence fields."""
    mark_historical(sandbox)
    (sandbox / CHECK.REPORT_RELATIVE).unlink()
    update_state(sandbox, runner_attestation_mechanism="ASSUMED")
    errors = CHECK.check(sandbox)
    assert any(
        "runner_attestation_mechanism is not CHECKED" in e for e in errors
    )


def test_historical_capture_tolerates_unsynced_generated_gates(
    sandbox: Path,
) -> None:
    """A point-in-time capture does not claim volatile generated gates."""
    mark_historical(sandbox)
    report_path = sandbox / CHECK.REPORT_RELATIVE
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["overall"] = "FAIL"
    write_json(sandbox, CHECK.REPORT_RELATIVE, report)
    assert CHECK.check(sandbox) == []


def test_historical_state_with_invalid_report_fails(sandbox: Path) -> None:
    """A present but malformed report is never treated as not applicable."""
    mark_historical(sandbox)
    (sandbox / CHECK.REPORT_RELATIVE).write_text(
        "{not valid json", encoding="utf-8"
    )
    errors = CHECK.check(sandbox)
    assert any("invalid JSON" in error for error in errors)


def test_current_state_with_invalid_report_fails(sandbox: Path) -> None:
    """A malformed generated report fails closed for a current record."""
    (sandbox / CHECK.REPORT_RELATIVE).write_text(
        "{not valid json", encoding="utf-8"
    )
    errors = CHECK.check(sandbox)
    assert any("invalid JSON" in error for error in errors)


def test_historical_state_keeps_checking_current_doc_values(
    sandbox: Path,
) -> None:
    """A historical label never excuses a stale current-state document."""
    mark_historical(sandbox)
    path = sandbox / DOC_PATHS[0]
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            CURRENT_RECORD, CURRENT_RECORD + f"W1 {OLD_W1_TESTS} tests.\n"
        ),
        encoding="utf-8",
    )
    errors = CHECK.check(sandbox)
    assert any(f"stale W1 {OLD_W1_TESTS} tests" in e for e in errors)


def test_historical_state_keeps_checking_required_fields(
    sandbox: Path,
) -> None:
    """Missing required fields fail even without a generated report."""
    state = mark_historical(sandbox)
    del state["manifest_sha256"]
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    (sandbox / CHECK.REPORT_RELATIVE).unlink()
    errors = CHECK.check(sandbox)
    assert any(
        "missing required field manifest_sha256" in error for error in errors
    )


def test_historical_state_tolerates_captured_commit(sandbox: Path) -> None:
    """A historical capture does not claim to match the live HEAD commit."""
    state = mark_historical(sandbox)
    state["main_commit"] = STALE_COMMIT
    write_json(sandbox, CHECK.STATE_RELATIVE, state)
    (sandbox / CHECK.REPORT_RELATIVE).unlink()
    assert CHECK.check(sandbox) == []
