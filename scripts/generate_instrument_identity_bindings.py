#!/usr/bin/env python3
"""Generate and verify instrument schema resources and compatibility views."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = (
    "instrument-identity-v1.schema.json",
    "instrument-registry-v2.schema.json",
    "dataset-identity-v1.schema.json",
)
RESOURCE_NAMES = {
    "instrument-identity-v1.schema.json": "identity-v1.schema.json",
    "instrument-registry-v2.schema.json": "registry-v2.schema.json",
    "dataset-identity-v1.schema.json": "dataset-identity-v1.schema.json",
}


def identity_document() -> dict:
    return json.loads((ROOT / "contracts" / SCHEMAS[0]).read_text(encoding="utf-8"))


def identity_digest() -> str:
    return hashlib.sha256((ROOT / "contracts" / SCHEMAS[0]).read_bytes()).hexdigest()


def cpp_string(value: str) -> str:
    return json.dumps(value)


def cpp_vector(values: list[str]) -> str:
    return "{" + ", ".join(cpp_string(value) for value in values) + "}"


def cpp_map(rules: dict[str, list[str]]) -> str:
    return (
        "{\n"
        + ",\n".join(
            f"  {{{cpp_string(name)}, {cpp_vector(values)}}}"
            for name, values in rules.items()
        )
        + "\n}"
    )


def cpp_view(identity: dict) -> str:
    rules = identity["x-class-rules"]
    identities = {name: rule["identity_fields"] for name, rule in rules.items()}
    definitions = {name: rule["definition_fields"] for name, rule in rules.items()}
    underliers = {name: rule["underlier_classes"] for name, rule in rules.items()}
    references = {
        name: rule["identity_fields"]
        for name, rule in identity["x-reference-rules"].items()
    }
    return f"""// Generated from contracts/instrument-identity-v1.schema.json.
#ifndef NIRNAY_QUANT_INSTRUMENT_IDENTITY_RULES_HPP_
#define NIRNAY_QUANT_INSTRUMENT_IDENTITY_RULES_HPP_

#include <map>
#include <string>
#include <vector>

namespace quant::instrument_rules {{

inline const std::string& IdentityContractDigest() {{
  static const std::string value = {cpp_string(identity_digest())};
  return value;
}}

inline const std::map<std::string, std::vector<std::string>>& IdentityFields() {{
  static const std::map<std::string, std::vector<std::string>> value = {cpp_map(identities)};
  return value;
}}

inline const std::map<std::string, std::vector<std::string>>& DefinitionFields() {{
  static const std::map<std::string, std::vector<std::string>> value = {cpp_map(definitions)};
  return value;
}}

inline const std::map<std::string, std::vector<std::string>>& UnderlierClasses() {{
  static const std::map<std::string, std::vector<std::string>> value = {cpp_map(underliers)};
  return value;
}}

inline const std::map<std::string, std::vector<std::string>>& ReferenceFields() {{
  static const std::map<std::string, std::vector<std::string>> value = {cpp_map(references)};
  return value;
}}

}}  // namespace quant::instrument_rules

#endif  // NIRNAY_QUANT_INSTRUMENT_IDENTITY_RULES_HPP_
"""


def python_view(identity: dict) -> str:
    return (
        '"""Generated from contracts/instrument-identity-v1.schema.json."""\n\n'
        f'CONTRACT_DIGEST = "{identity_digest()}"\n\n'
        f"CLASS_RULES = {json.dumps(identity['x-class-rules'], indent=2, sort_keys=True)}\n\n"
        f"REFERENCE_RULES = {json.dumps(identity['x-reference-rules'], indent=2, sort_keys=True)}\n"
    )


def formatted_cpp(identity: dict) -> str:
    result = subprocess.run(
        ["clang-format"],
        input=cpp_view(identity),
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout


def generate() -> None:
    destination = (
        ROOT / "python" / "src" / "nirnay" / "resources" / "schemas" / "instrument"
    )
    destination.mkdir(parents=True, exist_ok=True)
    for name in SCHEMAS:
        (destination / RESOURCE_NAMES[name]).write_bytes(
            (ROOT / "contracts" / name).read_bytes()
        )
    identity = identity_document()
    (ROOT / "python" / "src" / "nirnay" / "identity" / "_rules.py").write_text(
        python_view(identity), encoding="utf-8"
    )
    (ROOT / "include" / "quant" / "instrument_identity_rules.hpp").write_text(
        formatted_cpp(identity), encoding="utf-8"
    )


def verify() -> list[str]:
    problems: list[str] = []
    destination = (
        ROOT / "python" / "src" / "nirnay" / "resources" / "schemas" / "instrument"
    )
    for name in SCHEMAS:
        expected = (ROOT / "contracts" / name).read_bytes()
        resource = destination / RESOURCE_NAMES[name]
        if not resource.is_file() or resource.read_bytes() != expected:
            problems.append(f"schema resource differs: {resource}")
    identity = identity_document()
    generated = ROOT / "python" / "src" / "nirnay" / "identity" / "_rules.py"
    if not generated.is_file() or generated.read_text(encoding="utf-8") != python_view(
        identity
    ):
        problems.append(f"generated compatibility view differs: {generated}")
    header = ROOT / "include" / "quant" / "instrument_identity_rules.hpp"
    if not header.is_file() or header.read_text(encoding="utf-8") != formatted_cpp(
        identity
    ):
        problems.append(f"generated compatibility view differs: {header}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if not args.verify:
        generate()
        return 0
    problems = verify()
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
