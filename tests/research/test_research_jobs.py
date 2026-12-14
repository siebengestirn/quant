"""Pure manifest tests for the local research job runner.

D11 removed the generated synthetic dataset and the synthetic job entry. These
tests consume only scalar manifest declarations; running a job requires an
already admitted, externally published dataset and is not exercised here.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nirnay.research import research_jobs as jobs
from nirnay.research.experiments import ExperimentError
from nirnay.research.research_jobs import (
    COMMAND_PREFIX,
    DATASET_PLACEHOLDER,
    LEGACY_COMMAND_PREFIX,
    _resolve_command,
    default_job,
    environment_block,
    validate_manifest,
)


@pytest.fixture(scope="module")
def environment() -> dict:
    return environment_block(commit="ec0b216f07e7b7e653e8f784b18c6517d6335696")


def _binding() -> dict:
    """Scalar published-release identity; no observation or artifact is built."""
    return {
        "dataset_id": "admitted-release",
        "dataset_version": "admitted-release:0123456789abcdef",
        "dataset_manifest_sha256": "a" * 64,
        "dataset_origin": {},
        "dataset_lineage": {},
    }


def _manifest(environment: dict) -> dict:
    return {
        "schema_version": 1,
        "environment": json.loads(json.dumps(environment)),
        "jobs": [default_job(environment, _binding())],
    }


def test_pure_manifest_accepts_valid_declaration(environment: dict) -> None:
    """A scalar binding and pinned environment validate as a v1 manifest."""
    assert validate_manifest(_manifest(environment))["schema_version"] == 1


def test_pure_manifest_schema_rejects_invalid_cases(environment: dict) -> None:
    """Schema and command allowlist reject malformed scalar declarations."""
    cases = []
    wrong_version = _manifest(environment)
    wrong_version["schema_version"] = 2
    cases.append(wrong_version)

    missing = _manifest(environment)
    del missing["jobs"][0]["dataset_sha256"]
    cases.append(missing)

    bad_hash = _manifest(environment)
    bad_hash["jobs"][0]["dataset_sha256"] = "not-a-digest"
    cases.append(bad_hash)

    not_dry = _manifest(environment)
    not_dry["jobs"][0]["dry_run"] = False
    cases.append(not_dry)

    bad_schedule = _manifest(environment)
    bad_schedule["jobs"][0]["schedule_hint"] = "always-on-daemon"
    cases.append(bad_schedule)

    bad_command = _manifest(environment)
    bad_command["jobs"][0]["command"] = ["curl", "https://example.invalid"]
    cases.append(bad_command)

    extra = _manifest(environment)
    extra["jobs"][0]["shell"] = "echo hi"
    cases.append(extra)

    for case in cases:
        with pytest.raises(ExperimentError):
            validate_manifest(case)


def test_pure_manifest_cross_field_invariants(environment: dict) -> None:
    """Digest drift and duplicate job ids are refused without data access."""
    mismatch = _manifest(environment)
    mismatch["jobs"][0]["code_digest"] = "0" * 64
    with pytest.raises(ExperimentError, match="code_digest"):
        validate_manifest(mismatch)

    duplicate = _manifest(environment)
    duplicate["jobs"].append(dict(duplicate["jobs"][0]))
    with pytest.raises(ExperimentError, match="duplicate"):
        validate_manifest(duplicate)


@pytest.mark.parametrize("prefix", [COMMAND_PREFIX, LEGACY_COMMAND_PREFIX])
def test_current_and_legacy_console_prefixes_are_accepted(
    environment: dict, prefix: tuple[str, ...]
) -> None:
    command = [*prefix, DATASET_PLACEHOLDER]
    manifest = _manifest(environment)
    manifest["jobs"][0]["command"] = command

    assert validate_manifest(manifest)["jobs"][0]["command"] == command
    resolved = _resolve_command(command, Path("/admitted/dataset"))

    assert resolved[0] == sys.executable
    assert resolved[1:] == ["-m", prefix[2], "verify-dataset", "/admitted/dataset"]


def test_run_job_registers_before_execution(monkeypatch, tmp_path) -> None:
    events: list[tuple] = []
    dataset_sha = "a" * 64
    code_digest = "c" * 64
    binding = {
        "dataset_id": "admitted-release",
        "dataset_version": "admitted-release:0123456789abcdef",
        "dataset_manifest_sha256": dataset_sha,
        "dataset_origin": {},
        "dataset_lineage": {},
    }
    admission = {
        "contract_version": "test-v1",
        "release_id": "REL-1",
        "rights_record_reference": "rights-1",
        "coverage_certificate_reference": "coverage-1",
        "lineage_basis": "test",
        "as_of_ns": 1,
        "verification_status": "verified",
        "universe_id": "fixture-universe",
    }
    job = {
        "job_id": "job-1",
        "dataset_id": binding["dataset_id"],
        "dataset_version": binding["dataset_version"],
        "dataset_sha256": dataset_sha,
        "code_digest": code_digest,
        "constraint_file": "constraints/python-research.txt",
        "command": [*COMMAND_PREFIX, DATASET_PLACEHOLDER],
        "schedule_hint": "manual-opt-in",
        "dry_run": True,
    }
    manifest = {"environment": {"commit": "test-commit"}, "jobs": [job]}

    class FakeRegistry:
        def __init__(self, path):
            self.path = path

        def register(self, record):
            events.append(("register", record["experiment_id"]))
            return SimpleNamespace(sequence=1, record_hash="r" * 64, status="registered")

        def append_result(self, record):
            events.append(("append", record["status"]))
            return SimpleNamespace(sequence=2, record_hash="t" * 64, status=record["status"])

        def verify_integrity(self, dataset_dir=None):
            return {"status": "verified_internal_integrity"}

    def fake_execute(argv, root=None):
        events.append(("execute", tuple(argv)))
        return ("ok", "", 0, 1.0)

    monkeypatch.setattr(
        jobs,
        "calendar_binding",
        lambda calendar_id: {
            "calendar_id": calendar_id,
            "calendar_source": "checked_in_fixture",
            "calendar_timezone": "UTC",
            "calendar_sha256": "a" * 64,
        },
    )
    monkeypatch.setattr(jobs, "load_manifest", lambda path: manifest)
    monkeypatch.setattr(
        jobs,
        "assert_pinned_environment",
        lambda environment, selected, root=None: {
            "code_digest": code_digest,
            "constraint_sha256": "b" * 64,
        },
    )
    monkeypatch.setattr(
        jobs,
        "admit_published_dataset",
        lambda dataset, record, **kwargs: admission,
    )
    monkeypatch.setattr(jobs, "bind_published_dataset", lambda dataset: binding)
    monkeypatch.setattr(jobs, "ExperimentRegistry", FakeRegistry)
    monkeypatch.setattr(jobs, "_execute", fake_execute)

    result = jobs.run_job(
        tmp_path / "jobs.json",
        tmp_path / "registry.sqlite3",
        dataset_dir=tmp_path / "release",
        admission=tmp_path / "admission.json",
    )
    assert [event[0] for event in events] == ["register", "execute", "append"]
    output_prefix = hashlib.sha256(b"ok").hexdigest()[:16]
    assert output_prefix not in events[0][1]
    assert dataset_sha[:16] in events[0][1]
    assert result.registry_sequence == 2
    assert result.record_hash == "t" * 64
