#!/usr/bin/env python3
"""Validate programme semantics and per-PR milestone reconciliation."""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from nirnay.contracts.canonical_json import strict_json_loads

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_RELATIVE = "governance/programme-dashboard.json"
RELEASE_RELATIVE = "governance/release-state.json"
DEBT_RELATIVE = "governance/technical-debt-register.csv"
MILESTONE_IDS = tuple(f"NP-{number:02d}" for number in range(1, 12))
RECONCILED_FIELDS = (
    "implementation",
    "evidence",
    "blockers",
    "next_capability",
)
EXPECTED_CONTROLS = {
    "execution_mode": "DISABLED",
    "live_trading_enabled": False,
    "route": "NO_ROUTE",
    "trade": "NO_TRADE",
}
SHA1_RE = re.compile(r"[0-9a-f]{40}")
DEBT_RE = re.compile(r"TD-\d{3}")


def load_document(path: Path) -> dict:
    """Decode one strict JSON object without accepting duplicate members."""
    value = strict_json_loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"{path}: JSON object required")
    return value


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(_nonempty(item) for item in value)


def _cycle_errors(milestones: Mapping[str, Mapping]) -> list[str]:
    errors: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(identifier: str, trail: tuple[str, ...]) -> None:
        if identifier in visiting:
            errors.append("milestone dependency cycle: " + " -> ".join(trail))
            return
        if identifier in visited:
            return
        visiting.add(identifier)
        milestone = milestones[identifier]
        dependencies = milestone.get("depends_on", [])
        if isinstance(dependencies, list):
            for dependency in dependencies:
                if isinstance(dependency, str) and dependency in milestones:
                    visit(dependency, (*trail, dependency))
        visiting.remove(identifier)
        visited.add(identifier)

    for identifier in milestones:
        visit(identifier, (identifier,))
    return sorted(set(errors))


def _allocation_errors(document: Mapping) -> list[str]:
    allocation = document.get("allocation_next_cycle")
    if not isinstance(allocation, dict) or not allocation:
        return ["allocation_next_cycle must be a non-empty object"]
    errors = []
    total = 0
    for name, value in allocation.items():
        if not _nonempty(name) or type(value) is not int or value < 0:
            errors.append(f"invalid allocation entry: {name!r}")
        elif type(value) is int:
            total += value
    if total != 100:
        errors.append(f"allocation_next_cycle sums to {total}, expected 100")
    return errors


def _control_errors(release: Mapping, controls: object) -> list[str]:
    errors = []
    controls_valid = isinstance(controls, dict) and set(controls) == set(
        EXPECTED_CONTROLS
    )
    if controls_valid:
        controls_valid = all(
            type(controls[name]) is type(expected)
            and controls[name] == expected
            for name, expected in EXPECTED_CONTROLS.items()
        )
    if not controls_valid:
        errors.append("live_controls differ from the fail-closed contract")
    authorization = release.get("trading_authorization")
    development = release.get("current_development")
    if (
        not isinstance(authorization, dict)
        or authorization.get("decision") != "NO_TRADE"
        or authorization.get("live_execution") != "DISABLED"
    ):
        errors.append("release-state trading authorization is not fail-closed")
    if (
        not isinstance(development, dict)
        or development.get("disposition") != "NO_ROUTE"
    ):
        errors.append("release-state current development route is not NO_ROUTE")
    return errors


def validate_dashboard(
    root: Path, document: Mapping, release: Mapping | None = None
) -> list[str]:
    """Return semantic errors without treating prose as proof of evidence."""
    errors = _allocation_errors(document)
    if (
        type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
    ):
        errors.append("schema_version must be 1")
    milestones_value = document.get("milestones")
    if not isinstance(milestones_value, list):
        return [*errors, "milestones must be a list"]
    milestones: dict[str, Mapping] = {}
    for index, milestone in enumerate(milestones_value):
        label = f"milestones[{index}]"
        if not isinstance(milestone, dict):
            errors.append(f"{label} must be an object")
            continue
        identifier = milestone.get("id")
        if identifier not in MILESTONE_IDS or identifier in milestones:
            errors.append(f"{label} has an invalid or duplicate id")
            continue
        milestones[identifier] = milestone
        for field in (
            "business_outcome",
            "next_capability",
            "objective",
            "status",
        ):
            if not _nonempty(milestone.get(field)):
                errors.append(f"{identifier}.{field} must be non-empty")
        for field in ("blockers", "depends_on", "evidence", "implementation"):
            if not _string_list(milestone.get(field)):
                errors.append(f"{identifier}.{field} must be a string list")
        if not milestone.get("evidence"):
            errors.append(f"{identifier}.evidence must not be empty")
        dependencies = milestone.get("depends_on", [])
        if isinstance(dependencies, list):
            for dependency in dependencies:
                if dependency not in MILESTONE_IDS or dependency == identifier:
                    errors.append(
                        f"{identifier} has invalid dependency {dependency!r}"
                    )
        implementation = milestone.get("implementation", [])
        if isinstance(implementation, list):
            for relative in implementation:
                if not isinstance(relative, str):
                    continue
                path = root / relative
                if Path(relative).is_absolute() or not path.is_file():
                    errors.append(
                        f"{identifier} implementation path is absent: "
                        f"{relative}"
                    )
    if tuple(milestones) != MILESTONE_IDS:
        errors.append("milestones must be exactly NP-01 through NP-11 in order")
    errors.extend(_cycle_errors(milestones))

    release_document = release
    if release_document is None:
        try:
            release_document = load_document(root / RELEASE_RELATIVE)
        except (OSError, ValueError) as exc:
            errors.append(f"release state is unavailable: {exc}")
            release_document = {}
    errors.extend(
        _control_errors(release_document, document.get("live_controls"))
    )

    dashboard_text = json.dumps(document, sort_keys=True)
    for field in ("main_commit", "source_commit"):
        pin = release_document.get(field)
        if isinstance(pin, str) and pin and pin in dashboard_text:
            errors.append(
                f"historical release pin reused as current state: {field}"
            )

    debt_ids: set[str] = set()
    try:
        with (root / DEBT_RELATIVE).open(
            newline="", encoding="utf-8"
        ) as stream:
            debt_ids = {row["id"] for row in csv.DictReader(stream)}
    except (OSError, csv.Error, KeyError) as exc:
        errors.append(f"technical-debt register is unavailable: {exc}")
    workstreams = document.get("workstreams")
    if not isinstance(workstreams, dict):
        errors.append("workstreams must be an object")
    else:
        for name, workstream in workstreams.items():
            if not isinstance(workstream, dict):
                errors.append(f"workstream {name} must be an object")
                continue
            if workstream.get("milestone") not in milestones:
                errors.append(f"workstream {name} has an unknown milestone")
            debt = workstream.get("debt")
            if not _string_list(debt):
                errors.append(f"workstream {name}.debt must be a string list")
                continue
            for reference in debt:
                if (
                    DEBT_RE.fullmatch(reference) is None
                    or reference not in debt_ids
                ):
                    errors.append(
                        f"workstream {name} has unknown debt {reference!r}"
                    )
    return sorted(errors)


def _milestones_by_id(document: Mapping) -> dict[str, Mapping]:
    milestones = document.get("milestones")
    if not isinstance(milestones, list):
        return {}
    return {
        item["id"]: item
        for item in milestones
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def _implementation_paths(milestone: Mapping) -> set[str]:
    paths = milestone.get("implementation")
    if not isinstance(paths, list):
        return set()
    return {path for path in paths if isinstance(path, str)}


def freshness_errors(
    base_document: Mapping,
    head_document: Mapping,
    changed_paths: Sequence[str],
) -> list[str]:
    """Require reconciliation when a milestone's declared inputs change."""
    base = _milestones_by_id(base_document)
    head = _milestones_by_id(head_document)
    changed = set(changed_paths)
    errors: list[str] = []
    for identifier in sorted(set(base) | set(head)):
        before = base.get(identifier, {})
        after = head.get(identifier, {})
        declared_paths = _implementation_paths(before) | _implementation_paths(
            after
        )
        if not changed & declared_paths:
            continue
        if all(
            before.get(field) == after.get(field) for field in RECONCILED_FIELDS
        ):
            errors.append(
                f"{identifier} inputs changed without reconciling "
                + ", ".join(RECONCILED_FIELDS)
            )
    return errors


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "unknown Git failure"
        raise RuntimeError(detail)
    return result.stdout


def check_freshness(root: Path, base: str) -> list[str]:
    """Compare declared implementation inputs between a PR base and HEAD."""
    if SHA1_RE.fullmatch(base) is None:
        raise ValueError("base must be a full lowercase Git commit SHA")
    base_text = _git(root, "show", f"{base}:{DASHBOARD_RELATIVE}")
    base_document = strict_json_loads(base_text)
    if not isinstance(base_document, dict):
        raise ValueError("base programme dashboard must be an object")
    head_document = load_document(root / DASHBOARD_RELATIVE)
    changed = _git(root, "diff", "--name-only", base, "HEAD", "--").splitlines()
    return freshness_errors(base_document, head_document, changed)


def main(argv: list[str] | None = None) -> int:
    """Run semantic validation or the base-diff freshness gate."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "freshness"))
    parser.add_argument("--base", help="full PR base commit for freshness")
    args = parser.parse_args(argv)
    try:
        errors = validate_dashboard(
            ROOT, load_document(ROOT / DASHBOARD_RELATIVE)
        )
        if args.action == "freshness":
            if args.base is None:
                parser.error("freshness requires --base")
            errors.extend(check_freshness(ROOT, args.base))
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        errors = [str(exc)]
    for error in errors:
        print(error)
    print(
        f"programme dashboard {args.action}: {'PASS' if not errors else 'FAIL'}"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
