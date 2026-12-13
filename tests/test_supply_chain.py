"""Supply-chain SBOM tests for EO 14028 and SSDF PS.2 evidence."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN_RE = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;]+)", re.MULTILINE)


def load_sbom_module():
    """Load the SBOM generator script as a module."""
    spec = importlib.util.spec_from_file_location(
        "generate_sbom", ROOT / "scripts" / "generate_sbom.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sbom_covers_every_pinned_constraint():
    """Every pinned Python component appears exactly once in the SBOM."""
    module = load_sbom_module()
    document = module.build_sbom()
    assert document["bomFormat"] == "CycloneDX"
    assert document["specVersion"] == "1.5"
    constraints = (ROOT / "python" / "constraints" / "python-research.txt").read_text(
        encoding="utf-8"
    )
    pinned = {(name.lower(), version) for name, version in PIN_RE.findall(constraints)}
    pypi = {
        (c["name"].lower(), c["version"])
        for c in document["components"]
        if c["purl"].startswith("pkg:pypi/")
    }
    assert pypi == pinned
    assert len(document["components"]) == len(pinned) + len(
        module.NATIVE_COMPONENTS
    )


def test_sbom_lists_native_system_components_and_head():
    """Native libraries and the exact source revision are recorded."""
    module = load_sbom_module()
    document = module.build_sbom()
    names = {c["name"] for c in document["components"]}
    assert {"libcurl", "zlib", "libpq", "OpenSSL"} <= names
    version = document["metadata"]["component"]["version"]
    assert version and version != "unknown"
    for component in document["components"]:
        if component.get("group") == "system":
            assert component["version"]
            assert component["version"] in component["purl"] or (
                component["name"] == "OpenSSL"
                and f"@{component['version']}" in component["purl"]
            )


def test_sbom_records_provenance_dependencies_and_artifact_hash(tmp_path: Path):
    """Build provenance, dependency graph, and artifact hash are present."""
    module = load_sbom_module()
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"release-artifact-bytes")
    document = module.build_sbom(artifact=artifact)
    properties = {
        item["name"]: item["value"] for item in document["metadata"]["properties"]
    }
    assert {"os", "python", "compiler", "build-type"} <= set(properties)
    assert properties["os"]
    expected_hash = hashlib.sha256(b"release-artifact-bytes").hexdigest()
    hashes = document["metadata"]["component"]["hashes"]
    assert hashes == [{"alg": "SHA-256", "content": expected_hash}]
    dependencies = document["dependencies"]
    assert len(dependencies) == 1
    assert dependencies[0]["ref"] == "nirnay-prime"
    assert set(dependencies[0]["dependsOn"]) == {
        c["purl"] for c in document["components"]
    }
    pykx = [
        c for c in document["components"] if c["name"].lower() == "pykx"
    ]
    assert pykx and pykx[0]["properties"][0]["name"] == "license-note"


def test_sbom_output_is_deterministic(tmp_path: Path):
    """Two generations produce byte-identical documents."""
    module = load_sbom_module()
    first = module.write_sbom(tmp_path / "one.json").read_bytes()
    second = module.write_sbom(tmp_path / "two.json").read_bytes()
    assert first == second
    assert json.loads(first)["bomFormat"] == "CycloneDX"
