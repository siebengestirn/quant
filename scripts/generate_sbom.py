"""Generate a CycloneDX SBOM from the pinned Python constraints."""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONSTRAINTS = ROOT / "python" / "constraints" / "python-research.txt"
PIN_RE = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;]+)", re.MULTILINE)
NATIVE_COMPONENTS = (
    ("libcurl", "pkg:generic/libcurl@system"),
    ("zlib", "pkg:generic/zlib@system"),
    ("libpq", "pkg:generic/libpq@system"),
    ("OpenSSL", "pkg:generic/openssl@system"),
)


def git_head() -> str:
    """Return the current git HEAD identifier or unknown."""
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    head = result.stdout.strip()
    return head if result.returncode == 0 and head else "unknown"


def build_sbom() -> dict:
    """Build the CycloneDX document for the pinned dependency set."""
    text = CONSTRAINTS.read_text(encoding="utf-8")
    components = []
    for name, version in sorted(PIN_RE.findall(text), key=lambda item: item[0].lower()):
        components.append(
            {
                "type": "library",
                "name": name,
                "version": version,
                "purl": f"pkg:pypi/{name.lower()}@{version}",
                "scope": "required",
            }
        )
    for name, purl in NATIVE_COMPONENTS:
        components.append(
            {
                "type": "library",
                "name": name,
                "group": "system",
                "purl": purl,
                "scope": "required",
            }
        )
    head = git_head()
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "name": "nirnay-prime",
                "version": head[:12],
                "bom-ref": "nirnay-prime",
            },
            "tools": [{"name": "scripts/generate_sbom.py", "version": "1"}],
        },
        "components": components,
    }


def write_sbom(output: pathlib.Path) -> pathlib.Path:
    """Write the SBOM deterministically to output and return the path."""
    document = build_sbom()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return output


def main() -> int:
    """Write the SBOM to the default data path or --output."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=ROOT / "data" / "assurance" / "sbom.cdx.json",
    )
    args = parser.parse_args()
    print(write_sbom(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
