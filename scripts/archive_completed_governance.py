#!/usr/bin/env python3
"""Archive explicitly closed, scoped governance records without hiding residual work.

The active registers keep open and partial items.  ``governance/done.csv`` uses a
single tabular schema; its ``segment`` field identifies the source register and
``original_record_json`` preserves the complete source row.  Archiving a local
implementation milestone is never a production or independent-acceptance claim.

Outputs use a prepared generation under ``.governance-archive-recovery`` with
fsynced staged files, original backups and a manifest. An interrupted generation
is recovered before the next archival run; do not delete that evidence manually.
This protocol is defensive local engineering, not power-loss qualification.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from governance_register_contract import (
    ARCHIVE_SOURCE_HEADERS,
    CLOSURES,
    DONE_FIELDS,
    validate_done_rows,
)

ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / "governance/done.csv"
ARCHIVED_ON = "2026-12-11"

FIELDS = DONE_FIELDS


def read_rows(
    path: Path, expected_fields: tuple[str, ...] | None = None
) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, strict=True)
        if reader.fieldnames is None:
            raise ValueError(f"missing CSV header: {path}")
        fields = tuple(reader.fieldnames)
        if expected_fields is not None and fields != expected_fields:
            raise ValueError(f"noncanonical CSV header: {path}")
        rows = list(reader)
        if any(None in row or any(value is None for value in row.values()) for row in rows):
            raise ValueError(f"malformed CSV row: {path}")
        return list(fields), rows


RECOVERY_DIRECTORY_NAME = ".governance-archive-recovery"


def fsync_directory(path: Path) -> None:
    """Persist directory entries where the platform supports directory fsync."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def stage_bytes(path: Path, content: bytes, directory: Path | None = None) -> Path:
    """Durably stage bytes without modifying the destination."""
    destination_directory = directory or path.parent
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=destination_directory
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        fsync_directory(destination_directory)
        return temporary
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def stage_rows(
    path: Path,
    fields: list[str],
    rows: list[dict[str, str]],
    directory: Path | None = None,
) -> Path:
    """Serialize and fsync one output without replacing its destination."""
    destination_directory = directory or path.parent
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=destination_directory
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        fsync_directory(destination_directory)
        return temporary
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def write_manifest(recovery: Path, payload: dict) -> None:
    """Atomically persist the recovery generation manifest."""
    path = recovery / "manifest.json"
    content = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
    temporary = stage_bytes(path, content, recovery)
    os.replace(temporary, path)
    fsync_directory(recovery)


def remove_recovery(recovery: Path) -> None:
    """Rename a resolved generation aside before deleting its evidence."""
    resolved = recovery.with_name(recovery.name + ".resolved")
    if resolved.exists():
        shutil.rmtree(resolved)
    os.replace(recovery, resolved)
    fsync_directory(resolved.parent)
    shutil.rmtree(resolved)
    fsync_directory(resolved.parent)


def recover_outputs(recovery: Path) -> None:
    """Recover a durable generation; leave it intact after any failure."""
    payload = json.loads((recovery / "manifest.json").read_text(encoding="utf-8"))
    entries = payload["files"]
    phase = payload["phase"]
    if phase == "COMMITTED":
        for entry in entries:
            destination = Path(entry["destination"])
            digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            if digest != entry["staged_sha256"]:
                raise ValueError(f"committed output digest mismatch: {destination}")
        remove_recovery(recovery)
        return
    if phase != "PREPARED":
        raise ValueError(f"unknown archive recovery phase: {phase}")
    for entry in reversed(entries):
        destination = Path(entry["destination"])
        backup_name = entry["backup"]
        if backup_name is None:
            destination.unlink(missing_ok=True)
            fsync_directory(destination.parent)
            continue
        backup = (recovery / backup_name).read_bytes()
        original_digest = entry["original_sha256"]
        if hashlib.sha256(backup).hexdigest() != original_digest:
            raise ValueError(f"recovery backup digest mismatch: {destination}")
        if destination.exists() and hashlib.sha256(
            destination.read_bytes()
        ).hexdigest() == original_digest:
            continue
        temporary = stage_bytes(destination, backup, destination.parent)
        try:
            os.replace(temporary, destination)
            fsync_directory(destination.parent)
        finally:
            temporary.unlink(missing_ok=True)
    remove_recovery(recovery)


def commit_outputs(outputs: list[tuple[Path, list[str], list[dict[str, str]]]]) -> None:
    """Commit a fsynced generation with durable pre-commit recovery evidence."""
    if not outputs:
        raise ValueError("no archive outputs supplied")
    recovery = outputs[-1][0].parent / RECOVERY_DIRECTORY_NAME
    if recovery.exists():
        raise RuntimeError(f"archive recovery is required: {recovery}")
    staged_directory = recovery / "staged"
    backup_directory = recovery / "backups"
    entries: list[dict] = []
    try:
        staged_directory.mkdir(parents=True)
        backup_directory.mkdir()
        for path, fields, rows in outputs:
            staged = stage_rows(path, fields, rows, staged_directory)
            backup = None
            original_sha256 = None
            if path.exists():
                backup = stage_bytes(path, path.read_bytes(), backup_directory)
                original_sha256 = hashlib.sha256(backup.read_bytes()).hexdigest()
            entries.append(
                {
                    "destination": str(path),
                    "backup": str(backup.relative_to(recovery)) if backup else None,
                    "original_sha256": original_sha256,
                    "staged": str(staged.relative_to(recovery)),
                    "staged_sha256": hashlib.sha256(staged.read_bytes()).hexdigest(),
                }
            )
        write_manifest(recovery, {"phase": "PREPARED", "files": entries})
    except BaseException:
        shutil.rmtree(recovery, ignore_errors=True)
        raise

    try:
        for entry in entries:
            destination = Path(entry["destination"])
            os.replace(recovery / entry["staged"], destination)
            fsync_directory(destination.parent)
        write_manifest(recovery, {"phase": "COMMITTED", "files": entries})
    except BaseException as error:
        try:
            recover_outputs(recovery)
        except BaseException as recovery_error:
            raise RuntimeError(
                "archive commit failed; durable recovery evidence preserved at "
                f"{recovery}: {recovery_error}"
            ) from error
        raise
    remove_recovery(recovery)


def main() -> None:
    recovery = DESTINATION.parent / RECOVERY_DIRECTORY_NAME
    if recovery.exists():
        recover_outputs(recovery)
        raise RuntimeError("interrupted archive generation recovered; rerun archival")
    archived: list[dict[str, str]] = []
    if DESTINATION.exists():
        _done_fields, archived = read_rows(DESTINATION, DONE_FIELDS)
        archived_errors = validate_done_rows(archived, closures=CLOSURES)
        if archived_errors:
            raise ValueError("\n".join(archived_errors))
    archived_keys = {(row["segment"], row["source_id"]) for row in archived}
    archived_dates = {
        (row["segment"], row["source_id"]): row["archived_on"]
        for row in archived
    }
    if len(archived_keys) != len(archived):
        raise ValueError("duplicate segment/source_id in done.csv")

    # Validate and plan every register before modifying any of them.
    plans = []
    for segment, contract in CLOSURES.items():
        source = ROOT / contract["path"]
        fields, rows = read_rows(source, ARCHIVE_SOURCE_HEADERS[contract["path"]])
        id_field = contract["id"]
        selected = contract["records"]
        source_ids = [row[id_field] for row in rows]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError(f"duplicate source ID in {source}")
        present = set(source_ids)
        for source_id, (scope, residual) in selected.items():
            key = (segment, source_id)
            if source_id not in present:
                if key not in archived_keys:
                    raise ValueError(f"{segment}/{source_id} is neither active nor archived")
                continue
            if key in archived_keys:
                raise ValueError(f"{segment}/{source_id} exists in both active and done registers")
            row = next(row for row in rows if row[id_field] == source_id)
            archived.append({
                "segment": segment,
                "source_path": contract["path"],
                "source_id": source_id,
                "closure_scope": scope,
                "archived_on": archived_dates.get(key, ARCHIVED_ON),
                "production_qualified": "false",
                "residual_blockers": residual,
                "original_record_json": json.dumps(row, sort_keys=True, separators=(",", ":")),
            })
            archived_keys.add(key)
        retained = [row for row in rows if row[id_field] not in selected]
        plans.append((source, fields, retained))

    archived.sort(key=lambda row: (list(CLOSURES).index(row["segment"]), row["source_id"]))
    active_ids = {
        segment: {
            row[contract["id"]]
            for row in retained
        }
        for (segment, contract), (_source, _fields, retained) in zip(
            CLOSURES.items(), plans, strict=True
        )
    }
    output_errors = validate_done_rows(
        archived, closures=CLOSURES, active_ids=active_ids
    )
    if output_errors:
        raise ValueError("\n".join(output_errors))
    outputs = [*plans, (DESTINATION, list(FIELDS), archived)]
    commit_outputs(outputs)
    print(f"archived_records={len(archived)} destination={DESTINATION}")


if __name__ == "__main__":
    main()
