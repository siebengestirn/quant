from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "style_contract", ROOT / "scripts" / "style_contract.py"
)
assert SPEC is not None and SPEC.loader is not None
STYLE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STYLE)


def test_json_exemptions_follow_inventory_classification(
    monkeypatch, tmp_path: Path
) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text('{"z": 1, "a": 2}\n', encoding="utf-8")
    fixture = tmp_path / "fixture.json"
    fixture.write_text("{intentionally malformed", encoding="utf-8")
    inventory = {
        "entries": [
            {
                "class": "policy",
                "owner": "maintainer",
                "path": "policy.json",
                "purpose": "editable policy",
                "retention": "current",
            },
            {
                "class": "test-fixture",
                "owner": "QA",
                "path": "fixture.json",
                "purpose": "raw parser fixture",
                "retention": "current",
            },
        ]
    }
    monkeypatch.setattr(STYLE, "ROOT", tmp_path)
    monkeypatch.setattr(
        STYLE,
        "git",
        lambda *args: ["policy.json", "fixture.json"],
    )
    monkeypatch.setattr(STYLE, "load_inventory", lambda: (inventory, []))

    errors = STYLE.check_json()

    assert errors == ["policy.json: not canonical JSON (2-space, sorted keys)"]


def test_sql_style_rejects_select_star_and_concatenation(
    monkeypatch, tmp_path: Path
) -> None:
    source = tmp_path / "src" / "execution.cpp"
    source.parent.mkdir(parents=True)
    source.write_text(
        "SELECT * FROM execution.orders;\n"
        "PQexec(connection, sql + user_supplied_suffix);\n",
        encoding="utf-8",
    )
    migration = tmp_path / "src" / "execution_migrations.cpp"
    migration.write_text(
        "PQexecParams(connection.get(), sql.data(), 1, types.data(), "
        "values.data(), nullptr, nullptr, 0);\n"
        "SELECT pg_advisory_lock(hashtext($1));\n"
        "SELECT id FROM execution.schema_migrations;\n",
        encoding="utf-8",
    )
    clock = tmp_path / "src" / "database_clock.cpp"
    clock.write_text("SELECT clock_timestamp();\n", encoding="utf-8")
    monkeypatch.setattr(STYLE, "ROOT", tmp_path)

    errors = STYLE.check_sql_style()

    assert any("SELECT * is forbidden" in error for error in errors)
    assert any("SQL concatenation is forbidden" in error for error in errors)


def test_sql_style_accepts_required_execution_controls(
    monkeypatch, tmp_path: Path
) -> None:
    source = tmp_path / "src" / "execution.cpp"
    source.parent.mkdir(parents=True)
    source.write_text(
        "PQexecParams(connection.get(), sql.data(), 1, types.data(), "
        "values.data(), nullptr, nullptr, 0);\n"
        "BEGIN ISOLATION LEVEL SERIALIZABLE;\n"
        "SELECT pg_advisory_xact_lock(hashtext($1));\n"
        "SELECT pg_advisory_lock(hashtext($1));\n"
        "SELECT id FROM execution.orders;\n",
        encoding="utf-8",
    )
    migration = tmp_path / "src" / "execution_migrations.cpp"
    migration.write_text(
        "PQexecParams(connection.get(), sql.data(), 1, types.data(), "
        "values.data(), nullptr, nullptr, 0);\n"
        "SELECT pg_advisory_lock(hashtext($1));\n"
        "SELECT id FROM execution.schema_migrations;\n",
        encoding="utf-8",
    )
    clock = tmp_path / "src" / "database_clock.cpp"
    clock.write_text("SELECT clock_timestamp();\n", encoding="utf-8")
    monkeypatch.setattr(STYLE, "ROOT", tmp_path)

    assert STYLE.check_sql_style() == []
