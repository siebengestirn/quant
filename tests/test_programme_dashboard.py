from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

from nirnay.contracts.canonical_json import strict_json_loads
from nirnay.errors import ValidationError

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "programme_dashboard", ROOT / "scripts" / "programme_dashboard.py"
)
assert SPEC is not None and SPEC.loader is not None
DASHBOARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DASHBOARD)


def _document() -> dict:
    return DASHBOARD.load_document(ROOT / DASHBOARD.DASHBOARD_RELATIVE)


def _release() -> dict:
    return DASHBOARD.load_document(ROOT / DASHBOARD.RELEASE_RELATIVE)


def test_current_dashboard_is_canonical_and_semantically_valid() -> None:
    path = ROOT / DASHBOARD.DASHBOARD_RELATIVE
    document = _document()
    canonical = json.dumps(document, indent=2, sort_keys=True) + "\n"
    assert path.read_text(encoding="utf-8") == canonical
    assert DASHBOARD.validate_dashboard(ROOT, document, _release()) == []


def test_dashboard_loader_rejects_duplicate_members(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.json"
    path.write_text('{"milestones": [], "milestones": []}\n', encoding="utf-8")
    with pytest.raises(ValidationError, match="duplicate member"):
        DASHBOARD.load_document(path)
    with pytest.raises(ValidationError, match="duplicate member"):
        strict_json_loads('{"a": 1, "a": 2}')


def test_milestone_ids_dependencies_and_cycles_are_enforced() -> None:
    document = _document()
    document["milestones"][0]["depends_on"] = ["NP-11"]
    errors = DASHBOARD.validate_dashboard(ROOT, document, _release())
    assert any("dependency cycle" in error for error in errors)

    missing = _document()
    del missing["milestones"][-1]
    errors = DASHBOARD.validate_dashboard(ROOT, missing, _release())
    assert any("exactly NP-01 through NP-11" in error for error in errors)

    invalid = _document()
    invalid["milestones"][1]["depends_on"] = ["NP-02"]
    errors = DASHBOARD.validate_dashboard(ROOT, invalid, _release())
    assert any("invalid dependency" in error for error in errors)


def test_required_fields_and_implementation_paths_are_enforced() -> None:
    document = _document()
    document["milestones"][1]["implementation"].append("docs/absent-current.md")
    document["milestones"][2]["evidence"] = []
    document["milestones"][3]["next_capability"] = ""
    errors = DASHBOARD.validate_dashboard(ROOT, document, _release())
    assert any("implementation path is absent" in error for error in errors)
    assert any("NP-03.evidence must not be empty" in error for error in errors)
    assert any("NP-04.next_capability" in error for error in errors)


def test_allocation_controls_and_workstream_references_are_enforced() -> None:
    document = _document()
    document["allocation_next_cycle"]["data_foundation_and_provenance"] = 29
    document["live_controls"]["route"] = "ENABLED"
    document["live_controls"]["live_trading_enabled"] = 0
    document["schema_version"] = True
    document["workstreams"]["A"]["debt"] = ["TD-999"]
    document["workstreams"]["A"]["milestone"] = "NP-99"
    errors = DASHBOARD.validate_dashboard(ROOT, document, _release())
    assert any("sums to 99" in error for error in errors)
    assert any("fail-closed contract" in error for error in errors)
    assert any("schema_version must be 1" in error for error in errors)
    assert any("unknown debt" in error for error in errors)
    assert any("unknown milestone" in error for error in errors)


def test_historical_release_pins_cannot_be_reused_as_current_state() -> None:
    document = _document()
    release = _release()
    document["milestones"][0]["evidence"].append(release["main_commit"])
    errors = DASHBOARD.validate_dashboard(ROOT, document, release)
    assert any("historical release pin" in error for error in errors)


def test_roadmap_and_human_mirror_are_current() -> None:
    document = _document()
    sequence = document["next_pr_sequence"]
    assert [item["id"] for item in sequence] == list("BCDEFGH")
    assert all(item["objective"] and item["acceptance"] for item in sequence)
    mirror = (ROOT / "governance" / "current-state.md").read_text(
        encoding="utf-8"
    )
    for identifier in DASHBOARD.MILESTONE_IDS:
        assert f"| {identifier} " in mirror
    assert "The next coherent PR sequence is strict dataset identity" in mirror
    assert "The next coherent PR sequence is dashboard correction" not in mirror


def test_freshness_requires_reconciliation_for_declared_input_changes() -> None:
    base = _document()
    head = copy.deepcopy(base)
    path = head["milestones"][1]["implementation"][0]
    errors = DASHBOARD.freshness_errors(base, head, [path])
    assert errors == [
        "NP-02 inputs changed without reconciling implementation, evidence, "
        "blockers, next_capability"
    ]

    head["milestones"][1]["evidence"].append("PR #145 reviewed input change")
    assert DASHBOARD.freshness_errors(base, head, [path]) == []


def test_freshness_handles_unrelated_and_removed_inputs() -> None:
    base = _document()
    head = copy.deepcopy(base)
    assert (
        DASHBOARD.freshness_errors(base, head, ["scripts/unrelated.py"]) == []
    )

    removed = base["milestones"][1]["implementation"][0]
    head["milestones"][1]["implementation"].remove(removed)
    errors = DASHBOARD.freshness_errors(base, head, [removed])
    assert errors == []
    head["milestones"][1] = copy.deepcopy(base["milestones"][1])
    assert DASHBOARD.freshness_errors(base, head, [removed]) != []
