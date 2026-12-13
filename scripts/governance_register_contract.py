#!/usr/bin/env python3
"""Canonical schemas and validation for governed CSV registers."""

from __future__ import annotations

import datetime
import json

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

# Release evidence belongs to one explicit row per register. Never assemble it
# from a header or unrelated rows that happen to mention the release version.
CSV_RELEASE_RECORD_IDS = {
    "governance/requirements-traceability.csv": "W18",
    "governance/technical-debt-register.csv": "TD-015",
    "governance/security-findings.csv": "SEC-016",
    "governance/research-report-registry.csv": "IMPORTED-RELEASE",
}

DONE_FIELDS = (
    "segment",
    "source_path",
    "source_id",
    "closure_scope",
    "archived_on",
    "production_qualified",
    "residual_blockers",
    "original_record_json",
)
DONE_SEGMENT_CONTRACTS = {
    "technical-debt-register": ("governance/technical-debt-register.csv", "id"),
    "security-findings": ("governance/security-findings.csv", "id"),
    "research-report-registry": (
        "governance/research-report-registry.csv",
        "report_id",
    ),
    "requirements-traceability": (
        "governance/requirements-traceability.csv",
        "requirement_id",
    ),
    "defects-register": ("governance/defects-register.csv", "defect_id"),
}
ARCHIVE_SOURCE_HEADERS = {
    path: header for path, _id_field in DONE_SEGMENT_CONTRACTS.values()
    if (header := CSV_HEADERS.get(path)) is not None
}
ARCHIVE_SOURCE_HEADERS["governance/defects-register.csv"] = (
    "defect_id",
    "workstream",
    "severity",
    "component",
    "file_line",
    "observed_behaviour",
    "required_fix",
    "status",
    "verification_evidence",
)


# The whitelist is deliberately explicit. A status containing IMPLEMENTED or
# MITIGATED is not sufficient for archival: scope and residual work are reviewed.
CLOSURES = {
    "technical-debt-register": {
        "path": "governance/technical-debt-register.csv",
        "id": "id",
        "records": {
            "TD-005": ("OFFLINE_ADAPTER_ONLY", "TD-039;W3-A"),
            "TD-009": ("OFFLINE_ADAPTER_ONLY", "TD-039;TD-051;W2-A"),
            "TD-030": ("HISTORICAL_LOCAL_IMPLEMENTATION", "TD-016;TD-043;W16"),
            "TD-031": ("HISTORICAL_LOCAL_IMPLEMENTATION", "TD-016;TD-043;W16"),
            "TD-032": ("HISTORICAL_LOCAL_IMPLEMENTATION", "TD-016;TD-050;W16"),
            "TD-033": ("HISTORICAL_LOCAL_IMPLEMENTATION", "TD-016;TD-050;W16"),
            "TD-034": ("HISTORICAL_LOCAL_IMPLEMENTATION", "TD-016;TD-050;W16"),
            "TD-035": ("HISTORICAL_SCOPED_RELEASE_RECORD", "TD-011;TD-015;TD-016;W1-D;W11;W16"),
            "TD-036": ("HISTORICAL_SCOPED_RELEASE_RECORD", "TD-011;TD-015;TD-016;W1-D;W11;W16"),
            "TD-037": ("HISTORICAL_SCOPED_RELEASE_RECORD", "TD-011;TD-015;TD-025;TD-016;W1-D;W11;W16;W18"),
            "TD-038": ("HISTORICAL_SCOPED_RELEASE_RECORD", "TD-011;TD-015;TD-016;W1-D;W11;W16"),
        },
    },
    "security-findings": {
        "path": "governance/security-findings.csv",
        "id": "id",
        "records": {
            "SEC-001": ("LOCAL_MITIGATION", "SEC-006;TD-016;W16"),
            "SEC-002": ("LOCAL_MITIGATION", "SEC-006;TD-016;W16"),
            "SEC-003": ("LOCAL_MITIGATION", "SEC-006;TD-016;W16"),
            "SEC-005": ("ROUTE_LOCK_INVARIANT_ONLY", "SEC-012;TD-008;W17"),
            "SEC-014": ("LOCAL_MITIGATION", "SEC-006;SEC-013;W4;W16"),
            "SEC-015": ("LOCAL_MITIGATION", "SEC-006;SEC-013;W4;W16"),
            "SEC-017": ("LOCAL_MITIGATION", "TD-051;TD-016;W16"),
            "SEC-018": ("LOCAL_MITIGATION", "TD-047;TD-051;W10"),
            "SEC-019": ("BOUNDED_READ_ONLY_EVIDENCE", "TD-039;TD-051;W2;W25"),
            "SEC-021": ("OFFLINE_CONTRACT_ONLY", "TD-044;TD-045;TD-046;W27"),
            "SEC-022": ("OFFLINE_STRUCTURAL_CONTRACT_ONLY", "TD-044;TD-045;TD-046;W27"),
        },
    },
    "research-report-registry": {
        "path": "governance/research-report-registry.csv",
        "id": "report_id",
        "records": {
            "RR-004": ("BOUNDED_READ_ONLY_EVIDENCE", "TD-039;TD-051;W2;W7;W25"),
        },
    },
    "requirements-traceability": {
        "path": "governance/requirements-traceability.csv",
        "id": "requirement_id",
        "records": {
            "R8.4": ("HISTORICAL_SCOPED_RELEASE_RECORD", "TD-011;TD-015;TD-016;W1-D;W11;W16"),
            "R8.4.1": ("HISTORICAL_SCOPED_RELEASE_RECORD", "TD-011;TD-015;TD-016;W1-D;W11;W16"),
            "R8.4.2": ("HISTORICAL_SCOPED_RELEASE_RECORD", "TD-011;TD-015;TD-025;W1-D;W11;W16;W18"),
            "R8.4.3": ("HISTORICAL_IMPORT_ONLY", "TD-011;TD-015;TD-016;W1-D;W11;W16;W18"),
            "W24": ("PHASE_0_IMPLEMENTATION_ONLY", "TD-016;TD-044;TD-046;TD-047;TD-050;W10;W17"),
            "W28": ("OFFLINE_CONTRACT_ONLY", "TD-044;W27;W29"),
            "W29": ("OFFLINE_STRUCTURAL_CONTRACT_ONLY", "TD-044;W27"),
            "W30": ("EXECUTION_PATH_LOCAL_QUALIFICATION", "TD-044;TD-047;W27"),
            "W31": ("EXECUTION_PATH_LOCAL_QUALIFICATION", "TD-045;TD-047;W27"),
            "W32": ("EXECUTION_PATH_LOCAL_QUALIFICATION", "TD-044;TD-048;W27"),
            "W33": ("EXECUTION_PATH_LOCAL_QUALIFICATION", "TD-046;W27"),
        },
    },
    "defects-register": {
        "path": "governance/defects-register.csv",
        "id": "defect_id",
        "records": {
            "R9-001": ("HISTORICAL_VERIFIED_DEFECT_FIX", "TD-016;TD-043;W16"),
            "R9-003": ("HISTORICAL_VERIFIED_DEFECT_FIX", "TD-016;TD-043;W16"),
            "R9-004": ("HISTORICAL_VERIFIED_DEFECT_FIX", "TD-016;TD-043;W16"),
            "R9-006": ("HISTORICAL_VERIFIED_DEFECT_FIX", "R9-017;TD-016;W17"),
            "R9-007": ("HISTORICAL_VERIFIED_DEFECT_FIX", "R9-017;TD-016;W17"),
            "R9-008": ("HISTORICAL_VERIFIED_DEFECT_FIX", "TD-016;TD-043;W16"),
            "R9-011": ("HISTORICAL_VERIFIED_DEFECT_FIX", "R9-009;R9-017;W21"),
            "R9-012": ("HISTORICAL_VERIFIED_DEFECT_FIX", "R9-016;R9-017;W4"),
            "R9-015": ("HISTORICAL_VERIFIED_DEFECT_FIX", "R9-018;W21"),
            "R9-024": ("LOCAL_VERIFIED_DEFECT_FIX", "TD-015;TD-016;W11;W16"),
            "R10-001": ("LOCAL_VERIFIED_DEFECT_FIX", "TD-046;TD-050;W10"),
            "R10-002": ("LOCAL_VERIFIED_DEFECT_FIX", "TD-047;TD-051;W10"),
            "R10-003": ("LOCAL_VERIFIED_DEFECT_FIX", "TD-046;TD-050;W10"),
            "R10-004": ("BOUNDED_READ_ONLY_DEFECT_FIX", "TD-039;TD-051;W25"),
            "R10-007": ("LOCAL_VERIFIED_DEFECT_FIX", "TD-015;TD-050;W11"),
            "R10-008": ("OFFLINE_CONTRACT_DEFECT_FIX", "TD-044;W27"),
            "R10-009": ("OFFLINE_STRUCTURAL_DEFECT_FIX", "TD-044;W27"),
            "R10-010": ("EXECUTION_PATH_DEFECT_FIX", "TD-044;TD-047;W27"),
            "R10-011": ("EXECUTION_PATH_DEFECT_FIX", "TD-045;TD-047;TD-048;W27"),
            "R10-012": ("EXECUTION_PATH_DEFECT_FIX", "R10-005;TD-046;W27"),
            "R10-013": ("LOCAL_VERIFIED_RESERVATION_LIFECYCLE", "TD-045;TD-047;W27"),
            "R10-014": ("LOCAL_VERIFIED_EVIDENCE_IDEMPOTENCY", "TD-044;TD-047;W27"),
            "R10-015": ("LOCAL_VERIFIED_AUTHORITY_RECOVERY", "R10-005;TD-046;TD-048;W27"),
            "R10-016": ("LOCAL_VERIFIED_ACCOUNTING_REPLAY", "TD-047;TD-049;W9;W27"),
        },
    },
}


def strict_json_object(text: str) -> dict[str, str]:
    """Decode a string-valued JSON object while rejecting duplicate keys."""
    def object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = value
        return result

    value = json.loads(text, object_pairs_hook=object_pairs)
    if not isinstance(value, dict):
        raise ValueError("original record must be a JSON object")
    if not all(isinstance(key, str) and isinstance(item, str) for key, item in value.items()):
        raise ValueError("original record fields must be strings")
    return value


def validate_done_rows(
    rows: list[dict[str, str]],
    *,
    closures: dict | None = None,
    active_ids: dict[str, set[str]] | None = None,
) -> list[str]:
    """Validate archived rows independently of their cardinality."""
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    for number, row in enumerate(rows, 2):
        label = f"governance/done.csv:{number}"
        if (
            set(row) != set(DONE_FIELDS)
            or None in row
            or any(value is None for value in row.values())
        ):
            errors.append(f"{label}: archived row does not match the canonical schema")
            continue
        segment = row["segment"]
        source_id = row["source_id"]
        contract = DONE_SEGMENT_CONTRACTS.get(segment)
        if contract is None:
            errors.append(f"{label}: unknown segment")
            continue
        source_path, id_field = contract
        key = (segment, source_id)
        if key in seen:
            errors.append(f"{label}: duplicate segment/source_id")
        seen.add(key)
        if row["source_path"] != source_path:
            errors.append(f"{label}: source_path differs from its segment")
        if not row["closure_scope"].strip():
            errors.append(f"{label}: closure_scope is empty")
        if row["production_qualified"] != "false":
            errors.append(f"{label}: production_qualified is not false")
        if not row["residual_blockers"].strip():
            errors.append(f"{label}: residual_blockers is empty")
        try:
            datetime.date.fromisoformat(row["archived_on"])
        except ValueError:
            errors.append(f"{label}: archived_on is not an ISO date")
        try:
            original = strict_json_object(row["original_record_json"])
        except (json.JSONDecodeError, ValueError) as exc:
            errors.append(f"{label}: invalid original_record_json: {exc}")
            continue
        expected_header = ARCHIVE_SOURCE_HEADERS[source_path]
        if set(original) != set(expected_header):
            errors.append(f"{label}: original record schema differs from source")
        if original.get(id_field) != source_id:
            errors.append(f"{label}: original record ID differs from source_id")
        if active_ids is not None and source_id in active_ids.get(segment, set()):
            errors.append(f"{label}: archived ID is also active")
        if closures is not None:
            selected = closures.get(segment, {}).get("records", {})
            expected = selected.get(source_id)
            if expected is None:
                errors.append(f"{label}: closure is not in the explicit whitelist")
            elif (row["closure_scope"], row["residual_blockers"]) != expected:
                errors.append(f"{label}: closure metadata differs from whitelist")
    return errors
