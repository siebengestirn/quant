"""Generate the governed provider evidence register from snapshot pins."""

from __future__ import annotations

import argparse
import json
import pathlib

from nirnay.data.provider_evidence import register_from_snapshot_pins

ROOT = pathlib.Path(__file__).resolve().parents[1]
PINS = ROOT / "governance" / "instrument-master-snapshots.json"
OUTPUT = ROOT / "governance" / "provider-evidence-register.json"


def main() -> int:
    """Write the provider evidence register document deterministically."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=OUTPUT)
    args = parser.parse_args()
    document = json.loads(PINS.read_text(encoding="utf-8"))
    ledger = register_from_snapshot_pins(document["snapshots"])
    register = {
        "schema_version": 1,
        "generated_by": "scripts/generate_provider_evidence_register.py from snapshot pins",
        "entries": [entry.to_dict() for entry in ledger.entries],
        "register_digest": ledger.digest,
    }
    args.output.write_text(
        json.dumps(register, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
