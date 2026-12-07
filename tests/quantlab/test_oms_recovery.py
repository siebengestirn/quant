from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from test_durable_oms import intent

from nirnay.research.quantlab.durable_oms import DurableOMSStore
from nirnay.research.quantlab.oms import OmsError
from nirnay.research.quantlab.oms_projection import ProjectionError
from nirnay.research.quantlab.oms_schema import (
    MIGRATIONS,
    MigrationError,
    migrate_oms_schema,
)


def test_fresh_migrations_are_checksummed_backed_up_and_reopen_cleanly(tmp_path):
    path = tmp_path / "state" / "oms.db"
    store = DurableOMSStore(path)
    report = store.migration_report
    assert report["applied"] == [1, 2, 3]
    assert report["adopted"] == []
    assert len(report["backups"]) == 3
    assert all(Path(item).is_file() for item in report["backups"])
    with sqlite3.connect(path) as db:
        rows = db.execute(
            "SELECT version,checksum,application_kind FROM oms_schema_migrations ORDER BY version"
        ).fetchall()
    assert [row[0] for row in rows] == [1, 2, 3]
    assert [row[1] for row in rows] == [item.checksum for item in MIGRATIONS]
    assert {row[2] for row in rows} == {"APPLIED"}
    store.close()
    reopened = DurableOMSStore(path)
    assert reopened.migration_report["applied"] == []
    assert reopened.migration_report["backups"] == []
    assert reopened.verify_event_chain()["projection"]["orders"] == 0
    reopened.close()


def test_unversioned_predecessor_with_data_is_adopted_then_migrated(tmp_path):
    source_path = tmp_path / "source" / "source.db"
    source = DurableOMSStore(source_path)
    source.accept_intent(intent(), broker="paper", now_ns=1)
    source.close()
    predecessor_path = tmp_path / "predecessor" / "oms.db"
    predecessor_path.parent.mkdir(mode=0o700)
    db = sqlite3.connect(predecessor_path)
    db.row_factory = sqlite3.Row
    for migration in MIGRATIONS[:2]:
        for statement in migration.statements:
            db.execute(statement)
    with sqlite3.connect(source_path) as source_db:
        source_db.row_factory = sqlite3.Row
        event_rows = source_db.execute("SELECT * FROM oms_events").fetchall()
        order = source_db.execute("SELECT * FROM oms_orders").fetchone()
        command = source_db.execute("SELECT * FROM oms_outbox").fetchone()
    db.executemany(
        "INSERT INTO oms_events VALUES(?,?,?,?,?,?,?,?)",
        [tuple(row) for row in event_rows],
    )
    db.execute(
        "INSERT INTO oms_orders VALUES(?,?,?,?,?,?,?,?,?,?)",
        tuple(order),
    )
    outbox_columns = [
        "outbox_id",
        "client_order_id",
        "broker",
        "command_type",
        "payload_json",
        "state",
        "attempts",
        "lease_owner",
        "lease_until_ns",
        "created_at_ns",
    ]
    db.execute(
        f"INSERT INTO oms_outbox({','.join(outbox_columns)}) VALUES({','.join('?' for _ in outbox_columns)})",
        tuple(command[name] for name in outbox_columns),
    )
    db.commit()
    db.close()
    migrated = DurableOMSStore(predecessor_path)
    assert migrated.migration_report["adopted"] == [1, 2]
    assert migrated.migration_report["applied"] == [3]
    assert migrated.order("c-1").status == "PENDING_NEW"
    assert migrated.verify_recovery_projection()["orders"] == 1
    migrated.close()


def test_interrupted_migration_rolls_back_current_stage_and_resumes():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    clock = iter(range(1, 100))
    backups = []

    def interrupt(version, statement):
        if version == 2 and statement == 1:
            raise RuntimeError("injected interruption after ALTER")

    with pytest.raises(RuntimeError, match="injected interruption"):
        migrate_oms_schema(
            db,
            clock_ns=lambda: next(clock),
            backup=lambda version: backups.append(version) or f"backup-{version}",
            statement_observer=interrupt,
        )
    assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    columns = {row["name"] for row in db.execute("PRAGMA table_info(oms_orders)")}
    assert "last_update_sequence" not in columns
    report = migrate_oms_schema(
        db,
        clock_ns=lambda: next(clock),
        backup=lambda version: backups.append(version) or f"backup-{version}",
    )
    assert report["applied"] == [2, 3]
    assert report["schema_version"] == 3
    assert backups == [1, 2, 2, 3]
    db.close()


def populated_store(path):
    store = DurableOMSStore(path)
    order = intent()
    store.accept_intent(order, broker="paper", now_ns=1)
    command = store.claim_next(worker_id="worker", now_ns=2)
    store.mark_dispatch_started(command.outbox_id, worker_id="worker", now_ns=3)
    store.acknowledge_submission(command.outbox_id, "broker-c-1", now_ns=4)
    store.apply_broker_event(
        broker="paper",
        client_order_id="c-1",
        event_id="order-event-1",
        status="PARTIALLY_FILLED",
        sequence=1,
        fill_quantity=1,
        fill_price="500",
        execution_id="execution-1",
        broker_order_id="broker-c-1",
        now_ns=5,
    )
    assert store.verify_recovery_projection()["execution_ids"] == 1
    return store


def test_projection_corruption_is_detected_with_intact_event_chain(tmp_path):
    store = populated_store(tmp_path / "state" / "oms.db")
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE oms_orders SET filled_quantity=0 WHERE client_order_id='c-1'")
        db.commit()
    with pytest.raises(ProjectionError, match="filled_quantity"):
        store.verify_recovery_projection()
    store.close()


@pytest.mark.parametrize(
    "statement,match",
    [
        ("UPDATE oms_outbox SET state='PENDING'", "state"),
        ("UPDATE oms_execution_ids SET client_order_id='other'", "foreign-key"),
        ("UPDATE oms_broker_events SET digest='corrupt'", "digest"),
        ("UPDATE oms_orders SET average_fill_price='999'", "average_fill_price"),
    ],
)
def test_store_refuses_to_open_after_projection_tampering(tmp_path, statement, match):
    path = tmp_path / "state" / "oms.db"
    store = populated_store(path)
    store.close()
    with sqlite3.connect(path) as db:
        db.execute(statement)
        db.commit()
    with pytest.raises((ProjectionError, MigrationError, OmsError), match=match):
        DurableOMSStore(path)


def test_event_tampering_and_migration_checksum_tampering_fail_closed(tmp_path):
    path = tmp_path / "state" / "oms.db"
    store = populated_store(path)
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE oms_events SET payload_json='{}' WHERE sequence=1")
        db.commit()
    with pytest.raises(OmsError, match="record hash mismatch"):
        DurableOMSStore(path)

    path = tmp_path / "other" / "oms.db"
    store = populated_store(path)
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE oms_schema_migrations SET checksum=? WHERE version=1", ("0" * 64,))
        db.commit()
    with pytest.raises(MigrationError, match="checksum"):
        DurableOMSStore(path)


def test_newer_schema_symlinks_and_unsafe_parent_are_rejected_without_chmod(tmp_path):
    path = tmp_path / "state" / "oms.db"
    store = DurableOMSStore(path)
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=99")
    with pytest.raises(MigrationError, match="newer"):
        DurableOMSStore(path)

    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o755)
    os.chmod(unsafe, 0o755)
    with pytest.raises(OmsError, match="mode 0700"):
        DurableOMSStore(unsafe / "oms.db")
    assert unsafe.stat().st_mode & 0o777 == 0o755

    target = tmp_path / "target.db"
    target.touch(mode=0o600)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "linked.db").symlink_to(target)
    with pytest.raises(OSError):
        DurableOMSStore(private / "linked.db")


def test_pre_migration_backup_can_be_restored_and_brought_current(tmp_path):
    path = tmp_path / "state" / "oms.db"
    store = populated_store(path)
    backup = Path(store.migration_report["backups"][-1])
    store.close()
    restore_dir = tmp_path / "restore"
    restore_dir.mkdir(mode=0o700)
    restored_path = restore_dir / "restored.db"
    shutil.copyfile(backup, restored_path)
    os.chmod(restored_path, 0o600)
    restored = DurableOMSStore(restored_path)
    assert restored.migration_report["schema_version"] == 3
    restored.accept_intent(intent(), broker="paper", now_ns=10)
    assert restored.order("c-1").status == "PENDING_NEW"
    assert restored.verify_recovery_projection()["orders"] == 1
    restored.close()
