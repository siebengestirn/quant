"""Append-only experiment registry contract and holdout-discipline tests."""

from __future__ import annotations

import base64
import csv
import json
import sqlite3
import threading
from dataclasses import asdict
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from nirnay.research.alpha_search import (
    AlphaCosts,
    Bar,
    default_candidate_family,
)
from nirnay.research.cli import main
from nirnay.research.experiments import (
    DuplicateExperimentError,
    ExperimentError,
    ExperimentRegistry,
    HoldoutReuseError,
    build_acceptance_criteria,
    build_search_space,
    calendar_binding,
    content_hash,
    evaluate_acceptance_criteria,
    holdout_key,
    make_attempt,
    search_adapter,
    validate_acceptance_criteria,
)
from nirnay.research.experiments.cadence import validate_bar_cadence
from nirnay.research.experiments.schema import (
    NOT_APPLICABLE_INTERVAL,
    SYNTHETIC_ANNUALIZATION_BASIS,
    diagnostic_acceptance_metrics,
    validate_registered_experiment,
)
from nirnay.research.experiments.search_adapter import run_registered_search
from nirnay.research.point_in_time import PITDatasetBuilder

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "research" / "python" / "fixtures"
DATASET_ID = "synthetic:minute-bars"
DATASET_VERSION = DATASET_ID + ":" + "a" * 16
MINUTE_INTERVAL_NS = 60_000_000_000
DAILY_INTERVAL_NS = 86_400_000_000_000


def _lineage() -> dict:
    return {
        "data_sha256": "a" * 64,
        "input_sha256": "b" * 64,
        "code_digest": "c" * 64,
        "config_digest": "d" * 64,
        "source_event_hashes": ["e" * 64],
        "source_frame_hashes": ["f" * 64],
        "listing_source_hashes": ["1" * 64],
        "corporate_action_source_hashes": [],
    }


def _configs(count: int = 4) -> list[dict]:
    return [
        {"family": "momentum", "lookback": value, "threshold_bps": 0.0}
        for value in range(3, 3 + count)
    ]


def _registered(experiment_id: str = "EXP-0001", *, counts: int = 4) -> dict:
    validation = {"start_index": 361, "end_index": 480}
    holdout = {"start_index": 481, "end_index": 600}
    train = {"start_index": 1, "end_index": 360}
    configs = _configs(counts)
    space = build_search_space("momentum", configs, train_period=train, candidate_configs=configs)
    costs = asdict(AlphaCosts())
    return {
        "experiment_id": experiment_id,
        "hypothesis": "Pre-registered momentum screen; not an alpha assertion.",
        "economic_rationale": "Trend persistence is hypothesized but not established.",
        "dataset_ref": "synthetic:minute-bars:seed-20261121",
        "dataset_manifest_sha256": "9" * 64,
        "dataset_point_in_time": True,
        "code_revision": "test-revision-0001",
        "config": {"lookback": 5, "synthetic": True},
        "status": "registered",
        "registered_at_utc": "2026-11-12T00:00:00Z",
        "falsification_rule": "Reject if net holdout expectancy is not positive after costs.",
        "dataset_id": DATASET_ID,
        "dataset_origin": "SYNTHETIC",
        "dataset_version": DATASET_VERSION,
        "dataset_lineage": _lineage(),
        "universe_id": "fixture-universe",
        "feature_version": "features.v1",
        "strategy_code_hash": "7" * 64,
        "search_space": space,
        "attempted_configs": [],
        "validation_period": validation,
        "holdout_period": holdout,
        "holdout_key": holdout_key(
            DATASET_VERSION, "fixture-universe", "features.v1", validation, holdout
        ),
        "cost_model": {"assumptions": costs, "cost_model_sha256": content_hash(costs)},
        "execution_assumptions": {
            "execution_latency_model": "not_modelled",
            "queue_model": "not_modelled",
            "liquidity_model": "not_calibrated",
        },
        "bar_kind": "minute",
        "bar_interval_ns": MINUTE_INTERVAL_NS,
        "bar_timezone": "UTC",
        "bar_anchor": "bar_close",
        "timestamp_semantics": "bar_close",
        **calendar_binding("synthetic:fixed-1m-v1"),
        "session_definition": "Synthetic continuous one-minute bars; no exchange session",
        "annualization_basis": SYNTHETIC_ANNUALIZATION_BASIS,
        "periods_per_year": 525_600.0,
        "point_in_time_basis": "chronological_only",
        "acceptance_criteria": build_acceptance_criteria(
            require_statistical_significance=False
        ),
    }


def _report(counts: int, *, passed: bool = True) -> dict:
    report = {
        "schema_version": 1,
        "status": "rejected_or_unproven",
        "warning": "Research screening only.",
        "candidate_family_size": counts,
        "candidate_scores": [
            {
                "config": config,
                "validation_net_mean": 0.0,
                "validation_holm_p": 1.0,
                "holdout_net_mean": 0.0,
            }
            for config in _configs(counts)
        ],
        "selected": _configs(counts)[0],
        "selected_validation_holm_p": 0.5,
        "untouched_holdout_net_mean": 0.001 if passed else 0.0,
        "untouched_holdout_sharpe": 1.0 if passed else 0.0,
        "untouched_holdout_p_value_approx": 0.5,
        "multiple_testing_diagnostics": {
            "cscv_pbo": {
                "uses_final_holdout": False,
                "pbo_estimate": 0.0 if passed else 1.0,
            },
            "deflated_sharpe_validation_only": {
                "trials": counts,
                "probability": 1.0 if passed else 0.0,
            },
        },
    }
    report["report_sha256"] = content_hash(report)
    return report


def _terminal(registered: dict, *, status: str = "completed", counts: int = 4) -> dict:
    report = _report(counts, passed=status == "completed")
    attempts = [
        make_attempt(config, {"validation_net_mean": 0.0, "selected": False})
        for config in _configs(counts)
    ]
    _cscv_pbo, _dsr_probability = diagnostic_acceptance_metrics(
        report["multiple_testing_diagnostics"]
    )
    evaluation = evaluate_acceptance_criteria(
        registered["acceptance_criteria"],
        holdout_net_mean=report["untouched_holdout_net_mean"],
        holdout_sharpe=report["untouched_holdout_sharpe"],
        holdout_p_value=report["untouched_holdout_p_value_approx"],
        validation_holm_p=report["selected_validation_holm_p"],
        cscv_pbo=_cscv_pbo,
        deflated_sharpe_probability=_dsr_probability,
    )
    return {
        **registered,
        "status": status,
        "attempted_configs": attempts,
        "result": {
            "status": report["status"],
            "report_sha256": report["report_sha256"],
            "acceptance_evaluation": evaluation,
        },
        "validation": {"dataset_point_in_time": True, "holdout_used_for_selection": False},
        "results": report,
        "diagnostics": report["multiple_testing_diagnostics"],
    }


def _bars() -> list[Bar]:
    with (FIXTURES / "alpha-bars-minute.seed-20261121.csv").open(
        newline="", encoding="utf-8"
    ) as stream:
        return [
            Bar(int(row["timestamp_ns"]), float(row["close"])) for row in csv.DictReader(stream)
        ]


@pytest.mark.market_shaped_fixture
def test_extended_record_freezes_deterministically():
    from nirnay.research.experiments import freeze_registered_experiment

    first, digest = freeze_registered_experiment(_registered())
    second, second_digest = freeze_registered_experiment(_registered())
    assert first == second
    assert digest == second_digest
    assert len(digest) == 64


@pytest.mark.market_shaped_fixture
def test_unknown_and_nonfinite_fields_still_rejected():
    from nirnay.research.experiments import validate_experiment

    record = _registered()
    record["unregistered_field"] = "not in schema"
    with pytest.raises(ExperimentError):
        validate_experiment(record)
    record = _registered()
    record["config"] = {"threshold": float("nan")}
    with pytest.raises(ExperimentError):
        validate_experiment(record)


@pytest.mark.market_shaped_fixture
def test_append_is_hash_chained_and_sequence_contiguous(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    first = registry.register(_registered())
    registry.append_result(_terminal(_registered()))
    rows = registry.records()
    assert [row.sequence for row in rows] == [1, 2]
    assert rows[0].previous_hash == "0" * 64
    assert rows[1].previous_hash == first.record_hash


@pytest.mark.market_shaped_fixture
def test_verify_detects_tampered_body_and_reordered_records(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    registry.append_result(_terminal(_registered()))
    path = registry.path
    connection = sqlite3.connect(path)
    connection.execute("DROP TRIGGER experiment_records_no_update")
    connection.execute(
        "UPDATE experiment_records SET body_json=REPLACE(body_json, 'fixture-universe', "
        "'tampered-universe') WHERE sequence=1"
    )
    connection.commit()
    connection.close()
    with pytest.raises(ExperimentError, match="hash mismatch"):
        registry.verify_integrity()

    registry = ExperimentRegistry(tmp_path / "chain.sqlite3")
    registry.register(_registered())
    connection = sqlite3.connect(registry.path)
    connection.execute("DROP TRIGGER experiment_records_no_update")
    connection.execute(
        "UPDATE experiment_records SET previous_hash=? WHERE sequence=1", ("1" * 64,)
    )
    connection.commit()
    connection.close()
    with pytest.raises(ExperimentError, match="predecessor mismatch"):
        registry.verify_integrity()


@pytest.mark.market_shaped_fixture
def test_storage_rejects_update_and_delete(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    connection = sqlite3.connect(registry.path)
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE experiment_records SET status='candidate'")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM experiment_records")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM holdout_claims")
    connection.close()
    assert registry.verify_integrity()["record_count"] == 1


@pytest.mark.market_shaped_fixture
def test_duplicate_experiment_id_rejected(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    with pytest.raises(DuplicateExperimentError):
        registry.register(_registered())


@pytest.mark.market_shaped_fixture
def test_holdout_reuse_rejected_after_terminal_record(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered("EXP-0001"))
    registry.append_result(_terminal(_registered("EXP-0001")))
    with pytest.raises(HoldoutReuseError):
        registry.register(_registered("EXP-0002"))


@pytest.mark.market_shaped_fixture
def test_universe_version_and_feature_digest_participate_in_holdout_key():
    from nirnay.research.experiments import validate_registered_experiment

    record = _registered()
    record["universe_version"] = "universe.v2"
    record["feature_digest"] = "5" * 64
    record["holdout_key"] = holdout_key(
        record["dataset_version"],
        record["universe_id"],
        record["feature_version"],
        record["validation_period"],
        record["holdout_period"],
        record["universe_version"],
        record["feature_digest"],
    )
    validate_registered_experiment(record)
    record["universe_version"] = "universe.v3"
    with pytest.raises(ExperimentError, match="holdout_key"):
        validate_registered_experiment(record)


@pytest.mark.market_shaped_fixture
def test_concurrent_registration_claims_holdout_once(tmp_path):
    ExperimentRegistry(tmp_path / "registry.sqlite3")
    barrier = threading.Barrier(2)
    results: list[str | None] = [None, None]

    def attempt(index: int) -> None:
        local = ExperimentRegistry(tmp_path / "registry.sqlite3")
        barrier.wait(timeout=10)
        try:
            local.register(_registered(f"EXP-{index:04d}"))
            results[index] = "ok"
        except ExperimentError as exc:
            results[index] = type(exc).__name__

    threads = [threading.Thread(target=attempt, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert results.count("ok") == 1
    assert "HoldoutReuseError" in results


@pytest.mark.market_shaped_fixture
def test_verification_only_claim_requires_replicates(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered("EXP-0002")
    record["holdout_use"] = "verification_only"
    with pytest.raises(ExperimentError, match="replicates"):
        registry.claim_holdout(record, claim_kind="verification_only")
    registry.register(_registered("EXP-0001"))
    with pytest.raises(ExperimentError, match="replicates"):
        registry.claim_holdout(record, replicates="EXP-9999", claim_kind="verification_only")
    record["replicates"] = "EXP-0001"
    claim = registry.claim_holdout(record, claim_kind="verification_only")
    assert claim.claim_kind == "verification_only"
    assert registry.verify_integrity()["holdout_claims"] == 2


@pytest.mark.market_shaped_fixture
def test_validation_holdout_overlap_rejected():
    record = _registered()
    record["holdout_period"] = {"start_index": 330, "end_index": 420}
    with pytest.raises(ExperimentError, match="overlap"):
        from nirnay.research.experiments import validate_registered_experiment

        validate_registered_experiment(record)


@pytest.mark.market_shaped_fixture
def test_nonchronological_periods_rejected():
    record = _registered()
    from nirnay.research.experiments import build_search_space

    record["search_space"] = build_search_space(
        "momentum", _configs(), train_period={"start_index": 400, "end_index": 440}
    )
    with pytest.raises(ExperimentError, match="overlap"):
        from nirnay.research.experiments import validate_registered_experiment

        validate_registered_experiment(record)


@pytest.mark.market_shaped_fixture
def test_leaked_dataset_cannot_be_candidate(tmp_path):
    record = _terminal(_registered(), status="candidate")
    record["dataset_point_in_time"] = False
    with pytest.raises(ExperimentError, match="leakage"):
        ExperimentRegistry(tmp_path / "registry.sqlite3").append_result(record)


@pytest.mark.market_shaped_fixture
def test_terminal_requires_result_validation(tmp_path):
    record = _registered()
    record["status"] = "completed"
    with pytest.raises(ExperimentError, match="terminal experiment status requires result object"):
        ExperimentRegistry(tmp_path / "registry.sqlite3").append_result(record)


@pytest.mark.market_shaped_fixture
def test_all_attempted_configs_persisted_including_losers(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered(counts=25)
    family = [asdict(config) for config in default_candidate_family()]
    record["search_space"] = build_search_space(
        "momentum",
        family,
        train_period={"start_index": 1, "end_index": 360},
    )
    record["search_space"]["candidate_configs"] = family
    record["search_space"]["search_space_sha256"] = content_hash(
        {
            key: value
            for key, value in record["search_space"].items()
            if key != "search_space_sha256"
        }
    )
    registry.register(record)
    report, receipt = run_registered_search(registry, "EXP-0001", _bars())
    stored = registry.record("EXP-0001")
    assert len(stored.body["attempted_configs"]) == 25
    assert len(report["candidate_scores"]) == 25
    assert any(
        attempt["outcome"]["selected"] is False for attempt in stored.body["attempted_configs"]
    )
    assert receipt.status in {"completed", "rejected"}


@pytest.mark.market_shaped_fixture
def test_dsr_trial_count_equals_registry_attempts(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    registry.register(record)
    _, _ = run_registered_search(registry, "EXP-0001", _bars())
    stored = registry.record("EXP-0001")
    attempts = len(stored.body["attempted_configs"])
    assert (
        stored.body["results"]["multiple_testing_diagnostics"]["deflated_sharpe_validation_only"][
            "trials"
        ]
        == attempts
    )


@pytest.mark.market_shaped_fixture
def test_report_binds_dataset_manifest_digest(tmp_path):
    from nirnay.research.cli import _load_reference_data as load_references
    from nirnay.research.experiments.reproducibility import (
        bind_published_dataset,
    )
    from nirnay.research.market import market_event_from_dict as decode
    from nirnay.research.point_in_time import write_dataset

    events = [
        decode(json.loads(line))
        for line in (FIXTURES / "canonical-events.example.jsonl").read_text().splitlines()
        if line
    ]
    rows, manifest = PITDatasetBuilder(
        load_references(FIXTURES / "reference-data.example.json")
    ).build(
        events,
        dataset_id="e2e-synthetic-nse-session",
        created_at_utc_ns=1_735_789_503_000_000_000,
        universe_id="fixture-universe",
    )
    dataset_dir = write_dataset(rows, manifest, tmp_path / "published")
    binding = bind_published_dataset(dataset_dir)
    record = _registered()
    record["dataset_manifest_sha256"] = binding["dataset_manifest_sha256"]
    record["dataset_id"] = binding["dataset_id"]
    record["dataset_version"] = binding["dataset_version"]
    record["dataset_lineage"] = binding["dataset_lineage"]
    record["holdout_key"] = holdout_key(
        record["dataset_version"],
        record["universe_id"],
        record["feature_version"],
        record["validation_period"],
        record["holdout_period"],
    )
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(record)
    assert registry.verify_integrity(dataset_dir=dataset_dir)["status"] == (
        "verified_internal_integrity"
    )
    manifest_path = dataset_dir / "manifest.json"
    payload = json.loads(manifest_path.read_text())
    payload["dataset"]["row_count"] = 999
    manifest_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(ExperimentError, match="manifest"):
        registry.verify_integrity(dataset_dir=dataset_dir)


@pytest.mark.market_shaped_fixture
def test_signed_head_verifies_and_tampered_head_fails(tmp_path):
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    trusted = {"key-1": base64.b64encode(public).decode("ascii")}

    class Signer:
        public_key_b64 = trusted["key-1"]

        def __init__(self, key):
            self.key = key

        def sign(self, message):
            return self.key.sign(message)

    class BadSigner:
        def sign(self, message):
            return b"\x00" * 64

    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    registry.sign_head(Signer(private), "key-1")
    assert registry.verify_integrity(trusted_public_keys=trusted)["signature_verified"] is True
    with pytest.raises(ExperimentError, match="trusted_public_keys"):
        registry.verify_integrity()
    bad = ExperimentRegistry(tmp_path / "bad.sqlite3")
    bad.register(_registered())
    bad.sign_head(BadSigner(), "key-1")
    with pytest.raises(ExperimentError):
        bad.verify_integrity(trusted_public_keys=trusted)


@pytest.mark.market_shaped_fixture
def test_cscv_diagnostics_never_use_final_holdout(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    _, _ = run_registered_search(registry, "EXP-0001", _bars())
    report = registry.record("EXP-0001").body["results"]
    assert report["multiple_testing_diagnostics"]["cscv_pbo"]["uses_final_holdout"] is False
    assert report["warning"].startswith("Research screening only")


@pytest.mark.market_shaped_fixture
def test_rejected_experiment_is_retained(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    registry.append_result(_terminal(_registered(), status="rejected"))
    assert registry.verify_integrity()["record_count"] == 2
    assert registry.record("EXP-0001", terminal_only=True).status == "rejected"


@pytest.mark.market_shaped_fixture
def test_cli_alpha_search_requires_registered_experiment(tmp_path):
    csv_path = tmp_path / "bars.csv"
    bars = _bars()
    csv_path.write_text(
        "timestamp_ns,close\n" + "".join(f"{bar.timestamp_ns},{bar.close}\n" for bar in bars),
        encoding="utf-8",
    )
    registry_path = tmp_path / "registry.sqlite3"
    assert (
        main(
            [
                "alpha-search",
                str(csv_path),
                "--registry",
                str(registry_path),
                "--experiment-id",
                "EXP-9999",
            ]
        )
        == 2
    )
    record = _registered(counts=25)
    family = [asdict(config) for config in default_candidate_family()]
    record["search_space"] = build_search_space(
        "momentum", family, train_period={"start_index": 1, "end_index": 360}
    )
    record["search_space"]["candidate_configs"] = family
    record["search_space"]["search_space_sha256"] = content_hash(
        {
            key: value
            for key, value in record["search_space"].items()
            if key != "search_space_sha256"
        }
    )
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    registry = ExperimentRegistry(registry_path)
    registry.register(record)
    assert (
        main(
            [
                "alpha-search",
                str(csv_path),
                "--registry",
                str(registry_path),
                "--experiment-id",
                "EXP-0001",
                "--output",
                str(tmp_path / "report.json"),
            ]
        )
        == 0
    )
    assert (tmp_path / "report.json").exists()


@pytest.mark.market_shaped_fixture
def test_minute_registration_runs_with_declared_annualisation(tmp_path: Path) -> None:
    """A new minute fixture runs under its own registration and declared factor."""
    registered = _registered("EXP-CADENCE-0001")
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(registered)
    bars = _bars()
    assert len(bars) == 600
    report, receipt = run_registered_search(registry, "EXP-CADENCE-0001", bars)
    declared = registered["periods_per_year"]
    assert report["periods_per_year_for_sharpe_annualisation"] == declared
    assert (
        registry.record("EXP-CADENCE-0001").body["results"][
            "periods_per_year_for_sharpe_annualisation"
        ]
        == declared
    )
    assert receipt.status in {"completed", "rejected"}
    attempts = registry.record("EXP-CADENCE-0001").body["attempted_configs"]
    selected = [item for item in attempts if item["outcome"]["selected"]]
    assert len(selected) == 1
    assert selected[0]["outcome"]["holdout_evaluation"] == "evaluated"
    assert isinstance(selected[0]["outcome"]["holdout_net_mean"], float)
    for attempt in attempts:
        outcome = attempt["outcome"]
        if outcome["selected"]:
            continue
        assert outcome["holdout_evaluation"] == "not_evaluated"
        assert outcome["holdout_net_mean"] is None
        assert outcome["holdout_sharpe"] is None
        assert outcome["holdout_observations"] is None
    for score in report["candidate_scores"]:
        if score["holdout_evaluation"] == "not_evaluated":
            assert score["holdout_net_mean"] is None


@pytest.mark.market_shaped_fixture
def test_daily_registration_rejects_minute_timestamps(tmp_path: Path) -> None:
    """A daily registration never accepts minute-spaced observations."""
    registered = _registered("EXP-CADENCE-DAILY")
    registered["bar_kind"] = "daily"
    registered["bar_interval_ns"] = DAILY_INTERVAL_NS
    registered.update(calendar_binding("synthetic:fixed-1d-v1"))
    timestamps = [bar.timestamp_ns for bar in _bars()]
    with pytest.raises(ExperimentError, match="unexpected bar timestamp"):
        validate_bar_cadence(registered, timestamps)
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(registered)
    with pytest.raises(ExperimentError, match="unexpected bar timestamp"):
        run_registered_search(registry, "EXP-CADENCE-DAILY", _bars())
    assert registry.record("EXP-CADENCE-DAILY").status == "registered"
    registered["bar_interval_ns"] = MINUTE_INTERVAL_NS
    with pytest.raises(ExperimentError, match="shorter than an exchange trading day"):
        validate_bar_cadence(registered, timestamps)


@pytest.mark.market_shaped_fixture
def test_minute_registration_rejects_incompatible_interval() -> None:
    """A minute registration rejects intervals that disagree with the bars."""
    registered = _registered()
    timestamps = [bar.timestamp_ns for bar in _bars()]
    registered["bar_interval_ns"] = 300_000_000_000
    with pytest.raises(ExperimentError, match="disagrees"):
        validate_bar_cadence(registered, timestamps)
    registered["bar_interval_ns"] = DAILY_INTERVAL_NS
    with pytest.raises(ExperimentError, match="minute sampling range"):
        validate_bar_cadence(registered, timestamps)


@pytest.mark.market_shaped_fixture
def test_annualisation_factor_conflicts_with_registered_basis() -> None:
    """A named basis fixes its period count and bar family."""
    registered = _registered()
    registered["bar_kind"] = "daily"
    registered["bar_interval_ns"] = DAILY_INTERVAL_NS
    registered["annualization_basis"] = "daily_252"
    registered["periods_per_year"] = 252.0
    validate_registered_experiment(registered)
    registered["periods_per_year"] = 365.0
    with pytest.raises(ExperimentError, match="periods_per_year differs"):
        validate_registered_experiment(registered)
    registered["periods_per_year"] = 252.0
    registered["annualization_basis"] = "unlisted_basis"
    with pytest.raises(ExperimentError, match="unknown annualization_basis"):
        validate_registered_experiment(registered)
    registered["annualization_basis"] = "daily_252"
    registered["bar_kind"] = "minute"
    with pytest.raises(ExperimentError, match="requires daily bars"):
        validate_registered_experiment(registered)


@pytest.mark.market_shaped_fixture
def test_cli_periods_per_year_cannot_override_registration(tmp_path: Path) -> None:
    """The CLI value is an assertion and can never replace the registered factor."""
    csv_path = tmp_path / "bars.csv"
    bars = _bars()
    csv_path.write_text(
        "timestamp_ns,close\n" + "".join(f"{bar.timestamp_ns},{bar.close}\n" for bar in bars),
        encoding="utf-8",
    )
    record = _registered("EXP-CADENCE-CLI", counts=25)
    family = [asdict(config) for config in default_candidate_family()]
    record["search_space"] = build_search_space(
        "momentum", family, train_period={"start_index": 1, "end_index": 360}
    )
    record["search_space"]["candidate_configs"] = family
    record["search_space"]["search_space_sha256"] = content_hash(
        {
            key: value
            for key, value in record["search_space"].items()
            if key != "search_space_sha256"
        }
    )
    registry_path = tmp_path / "registry.sqlite3"
    registry = ExperimentRegistry(registry_path)
    registry.register(record)
    conflicting = [
        "alpha-search",
        str(csv_path),
        "--registry",
        str(registry_path),
        "--experiment-id",
        "EXP-CADENCE-CLI",
        "--periods-per-year",
        "252",
    ]
    assert main(conflicting) == 2
    assert registry.record("EXP-CADENCE-CLI").status == "registered"
    matching = [
        "alpha-search",
        str(csv_path),
        "--registry",
        str(registry_path),
        "--experiment-id",
        "EXP-CADENCE-CLI",
        "--periods-per-year",
        "525600",
        "--output",
        str(tmp_path / "report.json"),
    ]
    assert main(matching) == 0
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["periods_per_year_for_sharpe_annualisation"] == 525600.0


@pytest.mark.market_shaped_fixture
def test_calendar_metadata_missing_or_inconsistent_rejected() -> None:
    """Calendar identity must be present and agree with the dataset kind."""
    timestamps = [bar.timestamp_ns for bar in _bars()]
    missing = _registered()
    missing.pop("calendar_id")
    with pytest.raises(ExperimentError, match="missing registry fields"):
        validate_registered_experiment(missing)
    with pytest.raises(ExperimentError, match="calendar_id is missing"):
        validate_bar_cadence(missing, timestamps)

    market = _registered()
    market["dataset_origin"] = "MARKET"
    market["config"] = {"lookback": 5, "synthetic": True}
    with pytest.raises(ExperimentError, match="market dataset cannot use a synthetic calendar"):
        validate_bar_cadence(market, timestamps)

    synthetic = _registered()
    synthetic.update(calendar_binding("market:fixture-minute-v1"))
    synthetic["bar_timezone"] = "Asia/Kolkata"
    with pytest.raises(ExperimentError, match="synthetic dataset requires a synthetic calendar"):
        validate_bar_cadence(synthetic, timestamps)
    synthetic.update(calendar_binding("synthetic:fixed-1m-v1"))
    synthetic["bar_timezone"] = "UTC"
    synthetic["bar_interval_ns"] = NOT_APPLICABLE_INTERVAL
    with pytest.raises(ExperimentError, match="synthetic dataset requires a fixed"):
        validate_bar_cadence(synthetic, timestamps)


@pytest.mark.market_shaped_fixture
def test_numeric_latency_without_model_rejected() -> None:
    """A one-nanosecond latency needs an explicit event-level model."""
    registered = _registered()
    registered["execution_assumptions"] = {"order_latency_ns": 1}
    with pytest.raises(ExperimentError, match="execution_latency_model"):
        validate_registered_experiment(registered)
    registered["execution_assumptions"] = {
        "order_latency_ns": 1,
        "execution_latency_model": "not_modelled",
    }
    with pytest.raises(ExperimentError, match="requires event_level_modelled"):
        validate_registered_experiment(registered)
    registered["execution_assumptions"] = {"execution_latency_model": "not_modelled"}
    validate_registered_experiment(registered)


@pytest.mark.market_shaped_fixture
def test_point_in_time_basis_limits_boolean_certification() -> None:
    """Ordering alone does not certify universe or corporate-action lineage."""
    registered = _registered()
    registered["dataset_point_in_time"] = False
    registered["point_in_time_basis"] = "none"
    validate_registered_experiment(registered)
    registered["point_in_time_basis"] = "universe_and_corporate_actions"
    with pytest.raises(ExperimentError, match="requires dataset_point_in_time"):
        validate_registered_experiment(registered)
    registered["dataset_point_in_time"] = True
    registered["point_in_time_basis"] = "none"
    with pytest.raises(ExperimentError, match="cannot certify"):
        validate_registered_experiment(registered)
    registered["point_in_time_basis"] = "universe_and_corporate_actions"
    with pytest.raises(ExperimentError, match="universe_version"):
        validate_registered_experiment(registered)
    registered["universe_version"] = "universe.v2"
    registered["holdout_key"] = holdout_key(
        DATASET_VERSION,
        "fixture-universe",
        "features.v1",
        registered["validation_period"],
        registered["holdout_period"],
        registered["universe_version"],
    )
    with pytest.raises(ExperimentError, match="corporate_action_source_hashes"):
        validate_registered_experiment(registered)


def _np03_calendar_fields(calendar_id):
    return {
        "calendar_id": calendar_id,
        "calendar_source": "checked_in_fixture",
        "calendar_timezone": "UTC",
        "calendar_sha256": "a" * 64,
    }


@pytest.fixture
def _np03_calendar(monkeypatch):
    monkeypatch.setitem(globals(), "calendar_binding", _np03_calendar_fields)


def _np03_bars():
    values = [100.0 + ((index * 37) % 11) - 5.0 for index in range(600)]
    start_ns = 1_700_000_000_000_000_000
    return [
        Bar(start_ns + index * MINUTE_INTERVAL_NS, values[index])
        for index in range(600)
    ]


def _disable_cadence(monkeypatch):
    monkeypatch.setattr(
        search_adapter, "validate_bar_cadence", lambda record, timestamps: None
    )


@pytest.mark.market_shaped_fixture
def test_acceptance_criteria_are_closed_and_evaluated():
    criteria = build_acceptance_criteria(
        minimum_holdout_net_mean=0.001,
        minimum_holdout_sharpe=0.5,
        maximum_validation_holm_p=0.05,
        maximum_holdout_p_value=0.05,
        require_statistical_significance=True,
    )
    passing = evaluate_acceptance_criteria(
        criteria,
        holdout_net_mean=0.002,
        holdout_sharpe=0.5,
        holdout_p_value=0.05,
        validation_holm_p=0.01,
        cscv_pbo=0.0,
        deflated_sharpe_probability=1.0,
    )
    assert passing["passed"] is True
    boundary = evaluate_acceptance_criteria(
        criteria,
        holdout_net_mean=0.001,
        holdout_sharpe=0.5,
        holdout_p_value=0.05,
        validation_holm_p=0.01,
        cscv_pbo=0.0,
        deflated_sharpe_probability=1.0,
    )
    assert boundary["passed"] is False
    assert boundary["checks"]["holdout_net_mean"] is False
    significant = evaluate_acceptance_criteria(
        criteria,
        holdout_net_mean=0.002,
        holdout_sharpe=1.0,
        holdout_p_value=0.5,
        validation_holm_p=0.01,
        cscv_pbo=0.0,
        deflated_sharpe_probability=1.0,
    )
    assert significant["passed"] is False
    assert significant["checks"]["holdout_p_value"] is False
    relaxed = build_acceptance_criteria(require_statistical_significance=False)
    ignored = evaluate_acceptance_criteria(
        relaxed,
        holdout_net_mean=0.002,
        holdout_sharpe=1.0,
        holdout_p_value=0.5,
        validation_holm_p=0.5,
        cscv_pbo=0.0,
        deflated_sharpe_probability=1.0,
    )
    assert ignored["passed"] is True
    assert ignored["checks"]["validation_holm_p"] is None
    missing_diagnostics = evaluate_acceptance_criteria(
        relaxed,
        holdout_net_mean=0.002,
        holdout_sharpe=1.0,
        holdout_p_value=0.5,
        validation_holm_p=0.5,
    )
    assert missing_diagnostics["passed"] is False
    assert missing_diagnostics["checks"]["cscv_pbo"] is False
    assert missing_diagnostics["checks"]["deflated_sharpe_probability"] is False
    strict_diagnostics = build_acceptance_criteria(
        maximum_cscv_pbo=0.1,
        minimum_deflated_sharpe_probability=0.9,
        require_statistical_significance=False,
    )
    weak_diagnostics = evaluate_acceptance_criteria(
        strict_diagnostics,
        holdout_net_mean=0.002,
        holdout_sharpe=1.0,
        holdout_p_value=0.5,
        validation_holm_p=0.5,
        cscv_pbo=0.5,
        deflated_sharpe_probability=0.5,
    )
    assert weak_diagnostics["passed"] is False
    assert weak_diagnostics["checks"]["cscv_pbo"] is False
    assert weak_diagnostics["checks"]["deflated_sharpe_probability"] is False
    for broken in (
        {"minimum_holdout_net_mean": 0.0},
        {**criteria, "unexpected": 1},
        {**criteria, "minimum_holdout_sharpe": -1.0},
        {**criteria, "maximum_holdout_p_value": 1.5},
        {**criteria, "maximum_cscv_pbo": 1.5},
        {**criteria, "minimum_deflated_sharpe_probability": -0.1},
        {**criteria, "require_statistical_significance": "yes"},
    ):
        with pytest.raises(ExperimentError):
            validate_acceptance_criteria(broken)


@pytest.mark.market_shaped_fixture
def test_registered_search_rejects_cost_override_without_consuming_holdout(
    tmp_path, _np03_calendar, monkeypatch
):
    _disable_cadence(monkeypatch)
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    registry.register(record)
    with pytest.raises(ExperimentError, match="cost override differs"):
        run_registered_search(
            registry,
            "EXP-0001",
            _np03_bars(),
            costs=AlphaCosts(brokerage_bps=0.0),
        )
    assert registry.holdout_evaluation(record["holdout_key"]) is None
    assert registry.record("EXP-0001").status == "registered"
    _, receipt = run_registered_search(registry, "EXP-0001", _np03_bars())
    assert receipt.status in {"completed", "rejected"}
    assert registry.holdout_evaluation(record["holdout_key"]) is not None


@pytest.mark.market_shaped_fixture
def test_registered_search_rejects_threshold_and_geometry_overrides(
    tmp_path, _np03_calendar, monkeypatch
):
    _disable_cadence(monkeypatch)
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    registry.register(record)
    with pytest.raises(ExperimentError, match="conflicts with registered acceptance_criteria"):
        run_registered_search(
            registry, "EXP-0001", _np03_bars(), minimum_net_expectancy=999.0
        )
    with pytest.raises(ExperimentError, match="unsupported override: train_fraction"):
        run_registered_search(registry, "EXP-0001", _np03_bars(), train_fraction=0.5)
    assert registry.holdout_evaluation(record["holdout_key"]) is None
    assert registry.record("EXP-0001").status == "registered"


@pytest.mark.market_shaped_fixture
def test_registered_search_requires_declared_acceptance_criteria(
    tmp_path, _np03_calendar, monkeypatch
):
    _disable_cadence(monkeypatch)
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    record.pop("acceptance_criteria")
    registry.register(record)
    with pytest.raises(ExperimentError, match="acceptance_criteria are required"):
        run_registered_search(registry, "EXP-0001", _np03_bars())
    assert registry.holdout_evaluation(record["holdout_key"]) is None


@pytest.mark.market_shaped_fixture
def test_holdout_evaluation_is_consumed_once_and_cannot_retry_after_failure(
    tmp_path, _np03_calendar, monkeypatch
):
    _disable_cadence(monkeypatch)
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    registry.register(record)

    def exploding_search(*args, **kwargs):
        raise RuntimeError("synthetic search failure after holdout authority consumption")

    monkeypatch.setattr(search_adapter, "search_alpha", exploding_search)
    with pytest.raises(RuntimeError, match="synthetic search failure"):
        run_registered_search(registry, "EXP-0001", _np03_bars())
    consumed = registry.holdout_evaluation(record["holdout_key"])
    assert consumed is not None
    assert consumed.experiment_id == "EXP-0001"
    assert registry.record("EXP-0001").status == "registered"
    with pytest.raises(HoldoutReuseError, match="one-time"):
        run_registered_search(registry, "EXP-0001", _np03_bars())
    assert registry.verify_integrity()["holdout_evaluations"] == 1


@pytest.mark.market_shaped_fixture
def test_terminal_acceptance_evaluation_tampering_is_rejected(tmp_path, _np03_calendar):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    tampered = _terminal(_registered())
    tampered["result"]["acceptance_evaluation"]["passed"] = False
    with pytest.raises(ExperimentError, match="acceptance_evaluation does not match"):
        registry.append_result(tampered)
    mismatched = _terminal(_registered(), status="rejected")
    mismatched["results"] = _report(4, passed=True)
    mismatched["diagnostics"] = mismatched["results"]["multiple_testing_diagnostics"]
    mismatched["results"]["report_sha256"] = content_hash(
        {key: value for key, value in mismatched["results"].items() if key != "report_sha256"}
    )
    mismatched["result"] = {
        "status": mismatched["results"]["status"],
        "report_sha256": mismatched["results"]["report_sha256"],
        "acceptance_evaluation": evaluate_acceptance_criteria(
            mismatched["acceptance_criteria"],
            holdout_net_mean=mismatched["results"]["untouched_holdout_net_mean"],
            holdout_sharpe=mismatched["results"]["untouched_holdout_sharpe"],
            holdout_p_value=mismatched["results"]["untouched_holdout_p_value_approx"],
            validation_holm_p=mismatched["results"]["selected_validation_holm_p"],
            cscv_pbo=diagnostic_acceptance_metrics(
                mismatched["results"]["multiple_testing_diagnostics"]
            )[0],
            deflated_sharpe_probability=diagnostic_acceptance_metrics(
                mismatched["results"]["multiple_testing_diagnostics"]
            )[1],
        ),
    }
    assert mismatched["result"]["acceptance_evaluation"]["passed"] is True
    with pytest.raises(ExperimentError, match="terminal status differs"):
        registry.append_result(mismatched)


@pytest.mark.market_shaped_fixture
def test_search_terminal_status_uses_declared_sharpe_criterion(
    tmp_path, _np03_calendar, monkeypatch
):
    _disable_cadence(monkeypatch)
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    record["acceptance_criteria"] = build_acceptance_criteria(
        minimum_holdout_sharpe=999.0,
        require_statistical_significance=False,
    )
    registry.register(record)
    _, receipt = run_registered_search(registry, "EXP-0001", _np03_bars())
    assert receipt.status == "rejected"
    stored = registry.record("EXP-0001")
    evaluation = stored.body["result"]["acceptance_evaluation"]
    assert evaluation["passed"] is False
    assert evaluation["checks"]["holdout_sharpe"] is False
    assert stored.body["validation"]["holdout_evaluation"] == "consumed_one_time"
