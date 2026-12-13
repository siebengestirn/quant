"""Generate a CycloneDX SBOM from the pinned Python constraints."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import zlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONSTRAINTS = ROOT / "python" / "constraints" / "python-research.txt"
PIN_RE = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;]+)", re.MULTILINE)
VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")
NATIVE_COMPONENTS = ("libcurl", "zlib", "libpq", "OpenSSL")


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


def _sanitize(value: str) -> str:
    """Reduce a probed version string to a purl-safe token."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", value).strip("-")
    return cleaned or "unknown"


def _probe_version(argv: list[str]) -> str:
    """Return the first version-looking token from a probe command."""
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, check=False, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    match = VERSION_RE.search(result.stdout + result.stderr)
    return match.group(1) if match else "unknown"


def _native_versions() -> dict[str, str]:
    """Probe exact versions of the linked native system libraries."""
    return {
        "libcurl": _probe_version(["curl", "--version"]),
        "zlib": zlib.ZLIB_VERSION,
        "libpq": _probe_version(["pg_config", "--version"]),
        "OpenSSL": _probe_version(["openssl", "version"]),
    }


def _purl_name(name: str) -> str:
    """Map a display component name to its generic purl name."""
    return {"OpenSSL": "openssl"}.get(name, name)


def _build_type(build_dir: pathlib.Path | None) -> str:
    """Read CMAKE_BUILD_TYPE from a build tree cache when available."""
    if build_dir is None:
        return "not-recorded"
    cache = build_dir / "CMakeCache.txt"
    if not cache.is_file():
        return "not-recorded"
    match = re.search(
        r"^CMAKE_BUILD_TYPE:STRING=(.+)$", cache.read_text(encoding="utf-8"), re.M
    )
    return match.group(1).strip() if match else "not-recorded"


def _compiler_version() -> str:
    """Return the first line of the default C compiler version output."""
    compiler = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    if compiler is None:
        return "unknown"
    try:
        result = subprocess.run(
            [compiler, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    lines = (result.stdout + result.stderr).splitlines()
    return lines[0].strip() if lines else "unknown"


def build_sbom(
    build_dir: pathlib.Path | None = None,
    artifact: pathlib.Path | None = None,
) -> dict:
    """Build the CycloneDX document for the pinned dependency set."""
    text = CONSTRAINTS.read_text(encoding="utf-8")
    components = []
    for name, version in sorted(PIN_RE.findall(text), key=lambda item: item[0].lower()):
        purl = f"pkg:pypi/{name.lower()}@{version}"
        component = {
            "type": "library",
            "name": name,
            "version": version,
            "purl": purl,
            "bom-ref": purl,
            "scope": "required",
        }
        if name.lower() == "pykx":
            component["properties"] = [
                {
                    "name": "license-note",
                    "value": "proprietary KX license; see KX terms",
                }
            ]
        components.append(component)
    versions = _native_versions()
    for name in NATIVE_COMPONENTS:
        version = versions[name]
        purl = f"pkg:generic/{_purl_name(name)}@{_sanitize(version)}"
        components.append(
            {
                "type": "library",
                "name": name,
                "version": version,
                "group": "system",
                "purl": purl,
                "bom-ref": purl,
                "scope": "required",
            }
        )
    head = git_head()
    metadata_component = {
        "type": "application",
        "name": "nirnay-prime",
        "version": head[:12],
        "bom-ref": "nirnay-prime",
    }
    if artifact is not None and artifact.is_file():
        metadata_component["hashes"] = [
            {
                "alg": "SHA-256",
                "content": hashlib.sha256(artifact.read_bytes()).hexdigest(),
            }
        ]
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {
            "component": metadata_component,
            "tools": [{"name": "scripts/generate_sbom.py", "version": "1"}],
            "properties": [
                {"name": "os", "value": platform.platform()},
                {"name": "python", "value": sys.version.split()[0]},
                {"name": "compiler", "value": _compiler_version()},
                {"name": "build-type", "value": _build_type(build_dir)},
            ],
        },
        "components": components,
        "dependencies": [
            {
                "ref": "nirnay-prime",
                "dependsOn": [c["purl"] for c in components],
            }
        ],
    }


def write_sbom(
    output: pathlib.Path,
    build_dir: pathlib.Path | None = None,
    artifact: pathlib.Path | None = None,
) -> pathlib.Path:
    """Write the SBOM deterministically to output and return the path."""
    document = build_sbom(build_dir=build_dir, artifact=artifact)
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
    parser.add_argument("--build-dir", type=pathlib.Path, default=None)
    parser.add_argument("--artifact", type=pathlib.Path, default=None)
    args = parser.parse_args()
    print(
        write_sbom(
            args.output, build_dir=args.build_dir, artifact=args.artifact
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
