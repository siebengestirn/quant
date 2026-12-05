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
