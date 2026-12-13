"""Integrity tests for scoped governance closure archival."""
from __future__ import annotations

import csv
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
DONE = ROOT / "governance/done.csv"
SEGMENTS = {
    "technical-debt-register": ("governance/technical-debt-register.csv", "id"),
    "security-findings": ("governance/security-findings.csv", "id"),
    "research-report-registry": ("governance/research-report-registry.csv", "report_id"),
    "requirements-traceability": ("governance/requirements-traceability.csv", "requirement_id"),
    "defects-register": ("governance/defects-register.csv", "defect_id"),
}


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def fields(path: Path) -> tuple[str, ...]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames is not None
        return tuple(reader.fieldnames)


def load_archive_module() -> object:
    module_path = ROOT / "scripts/archive_completed_governance.py"
    spec = importlib.util.spec_from_file_location(
        "archive_completed_governance", module_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def copy_governance(tmp_path: Path) -> Path:
    governance = tmp_path / "governance"
    governance.mkdir()
    for relative, _ in SEGMENTS.values():
        shutil.copy2(ROOT / relative, governance / Path(relative).name)
    shutil.copy2(DONE, governance / "done.csv")
    return governance


def write_rows(
    path: Path, fieldnames: tuple[str, ...], records: list[dict[str, str]]
) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)


def snapshot(governance: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in governance.glob("*.csv")}


def restore_all_archived_rows(
    governance: Path, archived_on: str | None = None
) -> None:
    """Build a real pre-archive tree, optionally selecting one archive date."""
    archived = rows(governance / "done.csv")
    selected = [
        row for row in archived
        if archived_on is None or row["archived_on"] == archived_on
    ]
    retained = [
        row for row in archived
        if archived_on is not None and row["archived_on"] != archived_on
    ]
    for archived_row in selected:
        source = governance / Path(archived_row["source_path"]).name
        source_rows = rows(source)
        source_rows.append(json.loads(archived_row["original_record_json"]))
        write_rows(source, fields(source), source_rows)
    write_rows(governance / "done.csv", fields(governance / "done.csv"), retained)


def configure_archive(module: object, tmp_path: Path, governance: Path) -> None:
    module.ROOT = tmp_path
    module.DESTINATION = governance / "done.csv"
    module.ARCHIVED_ON = "2026-12-10"


def test_done_segments_preserve_source_rows_and_residuals() -> None:
    archived = rows(DONE)
    assert len(archived) == 58
    assert {row["segment"] for row in archived} == set(SEGMENTS)
    keys = set()
    for row in archived:
        key = (row["segment"], row["source_id"])
        assert key not in keys
        keys.add(key)
        contract = SEGMENTS[row["segment"]]
        assert row["source_path"] == contract[0]
        assert row["production_qualified"] == "false"
        assert row["residual_blockers"]
        original = json.loads(row["original_record_json"])
        assert original[contract[1]] == row["source_id"]
        status_field = {
            "technical-debt-register": "status",
            "security-findings": "status",
            "requirements-traceability": "current_status",
            "defects-register": "status",
        }.get(row["segment"])
        if status_field is not None:
            status = original[status_field].upper()
            assert "PARTIAL" not in status
            assert "OPEN" not in status
            assert "PENDING" not in status
            assert "NOT IMPLEMENTED" not in status
            assert "IN PROGRESS" not in status


def test_archived_rows_use_exact_source_schemas() -> None:
    for archived in rows(DONE):
        relative, _ = SEGMENTS[archived["segment"]]
        source_fields = fields(ROOT / relative)
        original = json.loads(archived["original_record_json"])
        assert set(original) == set(source_fields), archived["source_id"]
        if "release_metadata" in source_fields:
            metadata = original["release_metadata"]
            assert metadata.strip()
            assert not metadata.startswith("release_metadata ")


def test_archived_research_baseline_is_explicitly_unpinned() -> None:
    archived = rows(DONE)
    record = next(row for row in archived if row["source_id"] == "RR-004")
    original = json.loads(record["original_record_json"])
    assert "48ef6c5a1989b1719e86d7c43414620f58316d40" in original["research_sha"]
    assert "UNPINNED" in original["research_sha"]


def test_archived_ids_are_absent_from_active_registers() -> None:
    archived = rows(DONE)
    for segment, (relative, id_field) in SEGMENTS.items():
        active = {row[id_field] for row in rows(ROOT / relative)}
        completed = {row["source_id"] for row in archived if row["segment"] == segment}
        assert active.isdisjoint(completed)


def test_unresolved_production_blockers_remain_active() -> None:
    required = {
        "technical-debt-register": {"TD-008", "TD-016", "TD-044", "TD-045", "TD-046", "TD-047", "TD-051"},
        "security-findings": {"SEC-006", "SEC-012", "SEC-020"},
        "research-report-registry": {"RR-001", "RR-002", "RR-003"},
        "requirements-traceability": {"W7", "W10", "W16", "W17", "W27"},
        "defects-register": {"R10-005", "R10-006"},
    }
    for segment, expected in required.items():
        relative, id_field = SEGMENTS[segment]
        active = {row[id_field] for row in rows(ROOT / relative)}
        assert expected <= active


def test_archive_script_is_idempotent(tmp_path: Path) -> None:
    module = load_archive_module()
    governance = copy_governance(tmp_path)
    configure_archive(module, tmp_path, governance)
    before = snapshot(governance)
    module.main()
    assert snapshot(governance) == before


@pytest.mark.parametrize("archived_on", ("2026-12-10", "2026-12-11"))
def test_archive_script_roundtrip_moves_rows_and_is_idempotent(
    tmp_path: Path, archived_on: str
) -> None:
    module = load_archive_module()
    governance = copy_governance(tmp_path)
    canonical = snapshot(governance)
    restore_all_archived_rows(governance, archived_on)
    configure_archive(module, tmp_path, governance)
    module.ARCHIVED_ON = archived_on

    module.main()
    assert snapshot(governance) == canonical
    module.main()
    assert snapshot(governance) == canonical


@pytest.mark.parametrize("failure_point", range(1, len(SEGMENTS) + 2))
def test_archive_commit_failure_rolls_back_every_replacement(
    tmp_path: Path, failure_point: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_archive_module()
    governance = copy_governance(tmp_path)
    restore_all_archived_rows(governance)
    configure_archive(module, tmp_path, governance)
    before = snapshot(governance)
    replacements = 0
    real_replace = os.replace

    def fail_once(source: Path, destination: Path) -> None:
        nonlocal replacements
        if Path(destination).suffix != ".csv":
            real_replace(source, destination)
            return
        replacements += 1
        if replacements == failure_point:
            raise OSError("injected replacement failure")
        real_replace(source, destination)

    monkeypatch.setattr(module.os, "replace", fail_once)
    with pytest.raises(OSError, match="injected replacement failure"):
        module.main()

    assert snapshot(governance) == before
    assert list(governance.glob(".*.tmp")) == []
    assert not (governance / module.RECOVERY_DIRECTORY_NAME).exists()


def test_secondary_recovery_failure_preserves_generation_for_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_archive_module()
    governance = copy_governance(tmp_path)
    canonical = snapshot(governance)
    restore_all_archived_rows(governance, "2026-12-10")
    configure_archive(module, tmp_path, governance)
    before = snapshot(governance)
    recovery = governance / module.RECOVERY_DIRECTORY_NAME
    real_replace = os.replace
    csv_replacements = 0
    commit_failed = False

    def fail_commit_then_recovery(source: Path, destination: Path) -> None:
        nonlocal csv_replacements, commit_failed
        if Path(destination).suffix != ".csv":
            real_replace(source, destination)
            return
        if commit_failed:
            raise OSError("injected recovery failure")
        csv_replacements += 1
        if csv_replacements == 2:
            assert (recovery / "manifest.json").is_file()
            assert len(list((recovery / "backups").iterdir())) == len(SEGMENTS) + 1
            commit_failed = True
            raise OSError("injected commit failure")
        real_replace(source, destination)

    monkeypatch.setattr(module.os, "replace", fail_commit_then_recovery)
    with pytest.raises(RuntimeError, match="durable recovery evidence preserved"):
        module.main()
    assert recovery.is_dir()
    assert json.loads((recovery / "manifest.json").read_text())["phase"] == "PREPARED"

    monkeypatch.setattr(module.os, "replace", real_replace)
    with pytest.raises(RuntimeError, match="recovered; rerun archival"):
        module.main()
    assert snapshot(governance) == before
    assert not recovery.exists()

    module.main()
    assert snapshot(governance) == canonical


def test_archive_staging_failure_leaves_every_source_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_archive_module()
    governance = copy_governance(tmp_path)
    restore_all_archived_rows(governance)
    configure_archive(module, tmp_path, governance)
    before = snapshot(governance)
    calls = 0
    real_writerows = csv.DictWriter.writerows

    def fail_second_output(self: csv.DictWriter, records: list[dict[str, str]]) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected staging failure")
        real_writerows(self, records)

    monkeypatch.setattr(module.csv.DictWriter, "writerows", fail_second_output)
    with pytest.raises(OSError, match="injected staging failure"):
        module.main()

    assert snapshot(governance) == before
    assert list(governance.glob(".*.tmp")) == []
    assert not (governance / module.RECOVERY_DIRECTORY_NAME).exists()


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("production_qualified", "true"),
        ("closure_scope", "UNREVIEWED_CLOSURE"),
        ("residual_blockers", ""),
        ("original_record_json", "{not valid JSON"),
    ),
)
def test_existing_archive_corruption_is_rejected_without_writes(
    tmp_path: Path, field: str, value: str
) -> None:
    module = load_archive_module()
    governance = copy_governance(tmp_path)
    archived = rows(governance / "done.csv")
    archived[0][field] = value
    write_rows(governance / "done.csv", fields(governance / "done.csv"), archived)
    configure_archive(module, tmp_path, governance)
    before = snapshot(governance)

    with pytest.raises(ValueError):
        module.main()

    assert snapshot(governance) == before


@pytest.mark.parametrize("segment", tuple(SEGMENTS))
def test_archive_script_rejects_same_width_header_corruption(
    tmp_path: Path, segment: str
) -> None:
    module = load_archive_module()
    governance = copy_governance(tmp_path)
    path = governance / Path(SEGMENTS[segment][0]).name
    with path.open(newline="", encoding="utf-8") as handle:
        source_rows = list(csv.reader(handle))
    source_rows[0][-1] += " Imported source record — PR #104"
    with path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle, lineterminator="\n").writerows(source_rows)
    configure_archive(module, tmp_path, governance)
    before = snapshot(governance)

    with pytest.raises(ValueError, match="noncanonical CSV header"):
        module.main()

    assert snapshot(governance) == before
