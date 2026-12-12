#!/usr/bin/env python3
"""Generate structural trust-root fixtures (not production trust roots)."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "trust-root"
vectors = json.loads((ROOT / "tests" / "fixtures" / "signed-artifacts" / "vectors-v1.json").read_text())["vectors"]
trusted = next(v for v in vectors if v["name"] == "valid_route_permission")["context"]["trusted_keys"]


def digest(document: dict) -> str:
    body = {key: value for key, value in document.items() if key != "snapshot_digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def write(name: str, epoch: int, *, revoked=False, duplicate=False, unknown=False) -> None:
    keys = []
    for selector, entry in trusted.items():
        item = dict(entry)
        item["key_id"] = selector
        if revoked and selector == "route-test-key-1":
            item["revoked_at_epoch"] = 6
        keys.append(item)
    if duplicate:
        keys.append(copy.deepcopy(keys[0]))
    document = {"schema_version": 1, "epoch": epoch, "keys": keys}
    if unknown:
        document["unexpected"] = True
    document["snapshot_digest"] = digest(document)
    (OUT / f"{name}.json").write_text(json.dumps(document, indent=2) + "\n")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    write("snapshot-v5.json", 5)
    write("snapshot-v6.json", 6)
    write("snapshot-v7-revoked.json", 7, revoked=True)
    write("snapshot-duplicate-key.json", 5, duplicate=True)
    write("snapshot-unknown-field.json", 5, unknown=True)
    print(f"wrote trust fixtures to {OUT}")


if __name__ == "__main__":
    main()
