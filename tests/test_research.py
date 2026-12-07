"""Pytest coverage for Python research diagnostics (SIMULATED data only)."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import random
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_loader_support import load_test_module

ROOT = Path(__file__).resolve().parent.parent
research = load_test_module("quant_research", ROOT / "python" / "research.py")
provenance = load_test_module(
    "quant_data_provenance_for_research",
    ROOT / "python" / "data_provenance.py",
)
research_provenance = load_test_module(
    "quant_research_provenance_for_research",
    ROOT / "python" / "research_provenance.py",
)
PRODUCTION_ADMISSION_ERROR = (
    "production admission requires an external verifier service and is not "
    "available in this process"
)
experiments = load_test_module(
    "quant_research_experiments_bypass_test",
    ROOT / "python" / "research_experiments.py",
)


class _DeceptiveClassification(str):
    """A str subclass whose declared value disagrees with its content."""

    @property
    def value(self) -> str:
        """Declare a synthetic classification while serializing a real one."""
        return "SYNTHETIC_OR_UNVERIFIED"


class _ValueOnlyClassification:
    """An object that presents a classification-like value attribute."""

    value = "SYNTHETIC_OR_UNVERIFIED"


def _authorization(
    classification=provenance.DataClassification.SIMULATED_MARKET_DATA,
    approval_reference: str = "pytest-synthetic-1",
) -> research.ExperimentAuthorization:
    """Authorized offline registration for simulated test fixtures."""
    return research.ExperimentAuthorization(
        classification=classification,
        approved_by="test",
        reason="offline pytest fixture on synthetic data",
        approval_reference=approval_reference,
    )


def _registry(tmp_path: Path) -> Path:
    """Explicit registry file path used by the sink and direct registration."""
    return tmp_path / "data" / "assurance" / "experiments.jsonl"


def _synthetic_dataset(**overrides: object) -> research.ValidatedDataset:
    """Wrap simulated history as a COMPLETE dataset without PIT filtering."""
    provenance_fields: dict = {
        "data_classification": (
            provenance.DataClassification.SIMULATED_MARKET_DATA
        ),
        "source_artifact_digest": "e" * 64,
    }
    for key in (
        "data_classification",
        "source_artifact_digest",
        "corporate_action_digest",
        "feature_version_digest",
        "instrument_registry_digest",
    ):
        if key in overrides:
            provenance_fields[key] = overrides.pop(key)
    fields: dict = {
        "history": research.synthetic_history(),
        "quality": {},
        "eligible_dates": {},
        "status": "COMPLETE",
        "source": "SYNTHETIC_TEST_FIXTURE",
        "vintage": "TEST",
        "invalid_rows": 0,
        "pit_enforced": False,
        "dataset_digest": "a" * 64,
        "universe_digest": "b" * 64,
        "calendar_digest": "c" * 64,
        "code_version": "d" * 64,
        "provenance": research.DatasetProvenance(**provenance_fields),
    }
    fields.update(overrides)
    return research.ValidatedDataset(**fields)


def test_synthetic_history_is_deterministic():
    """Enforce the QUANT style contract."""
    first = research.synthetic_history()
    second = research.synthetic_history()
    assert list(first) == list(second)
    assert first["AAA"][-1]["close"] == second["AAA"][-1]["close"]


def test_features_do_not_read_future_rows():
    """Enforce the QUANT style contract."""
    rows = research.synthetic_history()["AAA"]
    cut = 100
    before = research.features(rows[: cut + 1], cut)
    extended = list(rows)
    extended[cut + 1]["close"] *= 50.0
    after = research.features(extended[: cut + 2], cut)
    assert before == after


def test_purged_walk_forward_returns_folds():
    """Enforce the QUANT style contract."""
    history = research.synthetic_history()
    stats = research.walk_forward_ic(history, research.score_momentum)
    assert stats["folds"] >= 1
    assert stats["observations"] >= stats["folds"]
    assert -1.0 <= stats["mean_ic"] <= 1.0
    assert len(stats["fold_ics"]) == stats["folds"]


def test_statistical_helpers():
    """Enforce the QUANT style contract."""
    ci = research.bootstrap_ci([0.01, -0.01, 0.02, -0.005], 100)
    assert ci[0] <= ci[1] <= ci[2]
    assert research.deflated(2.0, 8, 100) < 2.0
    assert math.isfinite(research.spearman([1, 2, 3, 4], [4, 3, 2, 1]))
    assert research.probability_backtest_overfitting([0.1, -0.1]) == 0.5


def test_report_labels_are_explicit():
    """Enforce the QUANT style contract."""
    history = research.synthetic_history()
    report = research.analyze(history, ROOT)
    assert "authoritative_pnl" not in report["labels"]
    assert "authoritative_cpp_backtest" not in report
    assert report["labels"]["live_trading"] == "NOT IMPLEMENTED (locked)"
    assert len(report["walk_forward"]) == len(research.STRATEGIES)


def test_cross_language_feature_fixture():
    """C++ ComputeFeatures and Python features share one canonical fixture."""
    import math

    rows = []
    for i in range(25):
        close = 100.0 + 0.7 * i + 2.0 * math.sin(i)
        rows.append(
            {
                "date": f"D{i:03d}",
                "open": close,
                "high": close + 3.0,
                "low": close - 2.0,
                "close": close,
                "volume": 1000.0 + 37.0 * i,
            }
        )
    result = research.features(rows, 24)
    expected = {
        "ret5": 0.012227921299313493,
        "ret20": 0.13528419355169152,
        "vol20": 0.012173429881693497,
        "volume_surprise": 0.22876667751383017,
        "vwap_dev": 0.03664852280982922,
        "trend": 1.0,
        "breakout": 0.5569266238518116,
    }
    for key, value in expected.items():
        assert abs(result[key] - value) < 1e-12, key
    assert result["valid"] is True
    assert result["validity_reason"] == "READY"


def test_warmup_and_final_availability_are_explicit():
    """Enforce the QUANT style contract."""
    rows = research.synthetic_history()["AAA"]
    early = research.features(rows[:10], 9)
    assert early["valid"] is False
    assert early["validity_reason"] == "INSUFFICIENT_HISTORY"
    history = research.feature_history(rows)
    assert history[-1]["availability_index"] is None
    assert history[0]["availability_index"] == 1


def test_forward_label_is_censored_not_zero():
    """Enforce the QUANT style contract."""
    rows = [{"close": float(100 + i)} for i in range(5)]
    assert research.forward_label(rows, 4, 2) is None
    assert research.forward_label(rows, 2, 2) is not None
    assert research.forward_label(rows, 0, 0) is None


def test_daily_cross_sectional_ic_reports_validity():
    """Enforce the QUANT style contract."""
    history = research.synthetic_history()
    result = research.daily_cross_sectional_ic(history, research.score_momentum)
    assert result["status"] == "CALCULATED"
    assert result["observations"] > 0
    assert len(result["daily_ics"]) == result["observations"]
    assert len(result["dates"]) == result["observations"]
    assert -1.0 <= result["mean_ic"] <= 1.0
    assert result["coverage"] >= 5


def test_cscv_pbo_is_a_probability():
    """Enforce the QUANT style contract."""
    matrix = [
        [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8],
        [0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1],
        [0.4, 0.5, 0.4, 0.5, 0.4, 0.5, 0.4, 0.5],
    ]
    result = research.cscv_pbo(matrix)
    assert result["status"] == "CALCULATED"
    assert 0.0 <= result["pbo"] <= 1.0
    assert result["splits"] > 0
    assert research.cscv_pbo([[1.0, 2.0]])["status"] == "UNDEFINED"


def test_deflated_sharpe_accounts_for_trials():
    """Enforce the QUANT style contract."""
    rng = __import__("random").Random(7)
    returns = [rng.gauss(0.0004, 0.01) for _ in range(120)]
    small = research.deflated_sharpe_ratio(returns, 2)
    large = research.deflated_sharpe_ratio(returns, 200)
    assert small["status"] == "CALCULATED"
    assert 0.0 <= large["dsr"] <= 1.0
    assert large["dsr"] <= small["dsr"]
    assert research.deflated_sharpe_ratio([1.0, 2.0], 3)["status"] == (
        "UNDEFINED"
    )


def test_experiment_registry_is_append_only(tmp_path):
    """Enforce the QUANT style contract."""
    sink = research.FileExperimentSink(_registry(tmp_path), _authorization())
    first = sink.append(
        {
            "strategy": "x",
            "experiment_classification": "SYNTHETIC_OR_UNVERIFIED",
        }
    )
    second = sink.append(
        {
            "strategy": "y",
            "experiment_classification": "SYNTHETIC_OR_UNVERIFIED",
        }
    )
    assert first != second
    lines = _registry(tmp_path).read_text().splitlines()
    assert len(lines) == 2
    assert research.json.loads(lines[0])["id"] == first


def _write_pit_fixtures(tmp_path: Path, dates: list[str]) -> tuple[Path, Path]:
    """Enforce the QUANT style contract."""
    status = tmp_path / "status.txt"
    status.write_text(
        "symbol,exchange,isin,effective_from,effective_to,eligible,"
        "published_at,revision\n"
        + "".join(f"AAA,NSE,INE001A01DD1,{dates[0]},,true,{dates[0]},1\n")
    )
    calendar = tmp_path / "sessions.txt"
    calendar.write_text("\n".join(dates) + "\n")
    return status, calendar


DATASET_CONTRACT = load_test_module(
    "quant_dataset_contract_test", ROOT / "python" / "dataset_contract.py"
)


def _write_manifest(directory: Path) -> None:
    """Write a v2 contract and manifest for every CSV in the directory."""
    storage = {path.stem: path for path in directory.glob("*.csv")}
    expectations_path = directory / "contract.json"
    if expectations_path.is_file():
        prior = research.json.loads(expectations_path.read_text())
        keys = prior["storage_keys"]
    else:
        keys = {stem: stem for stem in storage}
    symbols = sorted(keys)
    sessions = sorted(
        {
            line.split(",", 1)[0]
            for path in storage.values()
            for line in path.read_text(encoding="utf-8").splitlines()[1:]
            if line
        }
    )
    expectations = {
        "schema_version": 2,
        "snapshot_id": "SNAP-TEST-FIXTURE",
        "calendar_id": "NSE_CASH_DAILY_OBSERVED",
        "generated_at_ms": 1769000000000,
        "provenance": "PYTEST_FIXTURE",
        "symbols": symbols,
        "sessions": sessions,
        "first_date": sessions[0],
        "last_date": sessions[-1],
        "min_rows": 1,
        "instrument_ids": {symbol: f"ID-{symbol}" for symbol in symbols},
        "storage_keys": {
            symbol: keys.get(
                symbol, DATASET_CONTRACT.storage_key(f"ID-{symbol}")
            )
            for symbol in symbols
        },
    }
    DATASET_CONTRACT.write_contract(directory, expectations)
    errors = DATASET_CONTRACT.write_manifest(directory, expectations)
    if not errors:
        return
    # Malformed fixtures cannot be published by the strict writer. Build a
    # structurally valid manifest so the verifier can fail closed on content.
    files = {}
    for symbol in symbols:
        content = storage[expectations["storage_keys"][symbol]].read_bytes()
        rows = len(content.decode("utf-8").splitlines()) - 1
        files[symbol] = {
            "digest": DATASET_CONTRACT.sha256_hex(content),
            "rows": rows,
            "first_date": sessions[0],
            "last_date": sessions[-1],
            "instrument_id": expectations["instrument_ids"][symbol],
            "raw_digest": "",
        }
    manifest = {
        "schema_version": 2,
        "digest_algorithm": "sha256",
        "contract_digest": DATASET_CONTRACT.contract_digest(expectations),
        "contract_sha256": DATASET_CONTRACT.sha256_hex(
            (directory / "contract.json").read_bytes()
        ),
        "expectations": expectations,
        "files": files,
    }
    (directory / "manifest.json").write_text(
        research.json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )


def test_dataset_quality_reports_missing_and_malformed():
    """Enforce the QUANT style contract."""
    rows = [
        {
            "date": "D1",
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "volume": 100,
        },
        {
            "date": "D2",
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 0,
            "volume": 100,
        },
        {
            "date": "D2",
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "volume": 100,
        },
        {
            "date": "D3",
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "volume": 100,
        },
    ]
    for row, value in zip(
        rows,
        ["2026-01-01", "2026-01-02", "2026-01-02", "2026-01-03"],
        strict=True,
    ):
        row["date"] = value
    result = research.dataset_quality(
        rows, ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"]
    )
    assert result["status"] == "PARTIAL"
    assert result["missing_sessions"] == ["2026-01-04"]
    assert result["duplicate_count"] == 1
    assert result["invalid_bar_count"] == 1
    complete = research.dataset_quality(rows[:1], ["2026-01-01"])
    assert complete["status"] == "COMPLETE"
    impossible = research.dataset_quality(
        [
            {
                "date": "2026-02-31",
                "open": 10,
                "high": 11,
                "low": 9,
                "close": 10,
                "volume": 100,
            }
        ],
        ["2026-02-31"],
    )
    assert impossible["invalid_bar_count"] == 1


def test_point_in_time_universe_ignores_future_status():
    """Enforce the QUANT style contract."""
    records = [
        {"symbol": "AAA", "eligible": True, "effective_from": "2020-01-01"},
        {"symbol": "BBB", "eligible": True, "effective_from": "2021-01-01"},
        {
            "symbol": "AAA",
            "eligible": False,
            "effective_from": "2022-01-01",
        },
    ]
    assert research.point_in_time_universe(records, "2020-06-01") == ["AAA"]
    assert research.point_in_time_universe(records, "2022-06-01") == ["BBB"]


def test_validated_dataset_rejects_blocked_input(tmp_path):
    """Enforce the QUANT style contract."""
    (tmp_path / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-01,100,102,99,101,1000\n"
        "2026-01-02,101,103,100,102,1000\n"
    )
    _write_manifest(tmp_path)
    status, calendar = _write_pit_fixtures(
        tmp_path, ["2026-01-01", "2026-01-02"]
    )
    records, errors = research.load_universe_status(status)
    sessions, calendar_errors = research.load_session_calendar(calendar)
    assert not errors and not calendar_errors
    dataset = research.load_history_validated(
        tmp_path, records, "TEST", sessions, errors, calendar_errors
    )
    assert dataset.status == "COMPLETE"
    assert dataset.invalid_rows == 0
    report = research.analyze(dataset.history, ROOT, dataset)
    assert report["data_contract"]["status"] == "COMPLETE"
    assert report["data_contract"]["digests"]["universe"]
    assert report["data_contract"]["digests"]["calendar"]
    assert report["data_contract"]["session_eligibility"] == "ENFORCED"


def test_validated_dataset_flags_malformed_ohlc(tmp_path):
    """Enforce the QUANT style contract."""
    (tmp_path / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-01,100,102,99,101,1000\n"
        "2026-01-02,50,103,100,102,1000\n"
    )
    _write_manifest(tmp_path)
    status, calendar = _write_pit_fixtures(
        tmp_path, ["2026-01-01", "2026-01-02"]
    )
    records, errors = research.load_universe_status(status)
    sessions, calendar_errors = research.load_session_calendar(calendar)
    dataset = research.load_history_validated(
        tmp_path, records, "TEST", sessions, errors, calendar_errors
    )
    assert dataset.status == "BLOCKED"
    assert not dataset.history
    report = research.analyze(dataset.history, ROOT, dataset)
    assert report["conclusion"].startswith("BLOCKED")


def test_point_in_time_universe_uses_revision_precedence():
    """Enforce the QUANT style contract."""
    records = [
        {
            "symbol": "AAA",
            "eligible": True,
            "effective_from": "2020-01-01",
            "revision": 1,
        },
        {
            "symbol": "AAA",
            "eligible": False,
            "effective_from": "2020-01-01",
            "revision": 2,
        },
    ]
    assert research.point_in_time_universe(records, "2020-06-01") == []


def test_eligibility_map_filters_daily_cross_section():
    """Enforce the QUANT style contract."""
    history = research.synthetic_history()
    all_symbols = sorted(k for k in history if k != "NIFTY 50")
    eligible = {row["date"]: all_symbols for row in history["AAA"]}
    full = research.daily_cross_sectional_ic(
        history,
        research.score_momentum,
        eligible=eligible,
        min_instruments=4,
    )
    restricted_map = {
        date: [symbol for symbol in symbols if symbol != "AAA"]
        for date, symbols in eligible.items()
    }
    restricted = research.daily_cross_sectional_ic(
        history,
        research.score_momentum,
        eligible=restricted_map,
        min_instruments=4,
    )
    assert full["status"] == "CALCULATED"
    assert restricted["status"] == "CALCULATED"
    assert restricted["coverage"] == full["coverage"] - 1
    assert restricted["effective_sample_size"] < full["effective_sample_size"]


def _run_cli(data: Path, out: Path, *extra: str) -> tuple[int, dict]:
    """Enforce the QUANT style contract."""
    import subprocess

    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "python" / "research.py"),
            "--data",
            str(data),
            "--out",
            str(out),
            *extra,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode, json.loads((out / "research.json").read_text())


def test_cli_exit_codes_reflect_dataset_status(tmp_path):
    """Enforce the QUANT style contract."""
    data = tmp_path / "history"
    data.mkdir()
    out = tmp_path / "reports"
    status, calendar = _write_pit_fixtures(
        tmp_path, ["2026-01-01", "2026-01-02"]
    )
    (data / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-01,100,102,99,101,1000\n"
        "2026-01-02,101,103,100,102,1000\n"
    )
    _write_manifest(data)
    code, report = _run_cli(
        data, out, "--universe-status", str(status), "--sessions", str(calendar)
    )
    assert code == 0
    assert report["data_contract"]["status"] == "COMPLETE"

    (data / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-01,100,102,99,101,1000\n"
        "2026-01-02,50,103,100,102,1000\n"
    )
    _write_manifest(data)
    code, report = _run_cli(
        data, out, "--universe-status", str(status), "--sessions", str(calendar)
    )
    assert code == 2
    assert report["conclusion"].startswith("BLOCKED")

    (data / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-01,100,102,not-a-number,101,1000\n"
    )
    _write_manifest(data)
    code, report = _run_cli(
        data, out, "--universe-status", str(status), "--sessions", str(calendar)
    )
    assert code == 2
    assert report["conclusion"].startswith("BLOCKED")
    assert report["data_contract"]["invalid_rows"] >= 1


def test_cli_fails_closed_without_pit_or_calendar(tmp_path):
    """Enforce the QUANT style contract."""
    data = tmp_path / "history"
    data.mkdir()
    out = tmp_path / "reports"
    (data / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n" "2026-01-01,100,102,99,101,1000\n"
    )
    code, report = _run_cli(data, out)
    assert code == 2
    assert report["data_contract"]["status"] == "BLOCKED"
    assert "universe status not supplied" in (
        report["data_contract"]["status_errors"]
    )

    status, _calendar = _write_pit_fixtures(tmp_path, ["2026-01-01"])
    code, report = _run_cli(data, out, "--universe-status", str(status))
    assert code == 2
    assert "exchange calendar not supplied" in (
        report["data_contract"]["status_errors"]
    )

    code, report = _run_cli(data, out, "--diagnostic-observed-only")
    assert code == 3
    assert report["data_contract"]["status"] == "OBSERVED_ONLY"
    assert report["data_contract"]["session_eligibility"] != "ENFORCED"


def test_malformed_pit_records_fail_closed(tmp_path):
    """Enforce the QUANT style contract."""
    data = tmp_path / "history"
    data.mkdir()
    out = tmp_path / "reports"
    (data / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n" "2026-01-01,100,102,99,101,1000\n"
    )
    calendar = tmp_path / "sessions.txt"
    calendar.write_text("2026-01-01\n")
    status = tmp_path / "status.txt"
    status.write_text(
        "symbol,exchange,isin,effective_from,effective_to,eligible,"
        "published_at,revision\n"
        "AAA,NSE,INE001A01DD1,2026-01-01,,maybe,2026-01-01,1\n"
    )
    code, report = _run_cli(
        data, out, "--universe-status", str(status), "--sessions", str(calendar)
    )
    assert code == 2
    assert report["data_contract"]["status"] == "BLOCKED"
    assert any(
        "eligible" in item for item in report["data_contract"]["status_errors"]
    )


def test_duplicate_csv_headers_rejected(tmp_path):
    """Enforce the QUANT style contract."""
    (tmp_path / "AAA.csv").write_text(
        "date,date,open,high,low,close,volume\n"
        "2026-01-01,2026-01-01,100,102,99,101,1000\n"
    )
    history, _count, detail = research.load_history_with_errors(tmp_path)
    assert history == {}
    assert any("duplicate header" in item for item in detail)


def test_late_published_status_cannot_alter_earlier_decision():
    """Enforce the QUANT style contract."""
    records = [
        {
            "symbol": "AAA",
            "effective_from": "2020-01-01",
            "eligible": False,
            "published_at": "2023-01-01",
            "revision": 2,
        }
    ]
    assert research.point_in_time_universe(records, "2021-06-01") == []


def test_shared_canonical_date_fixture():
    """Enforce the QUANT style contract."""
    fixture = ROOT / "tests" / "fixtures" / "canonical_dates.csv"
    with fixture.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 14
    for row in rows:
        parsed = research.parse_iso_date(row["date"])
        assert (parsed is not None) == (row["valid"] == "true"), row["date"]


def test_dependence_aware_uncertainty():
    """Enforce the QUANT style contract."""
    rng = __import__("random").Random(3)
    values = [0.0]
    for _ in range(119):
        values.append(0.8 * values[-1] + rng.gauss(0, 0.01))
    ci = research.block_bootstrap_ci(values, block_length=5, draws=500)
    assert ci[0] <= ci[1] <= ci[2]
    assert ci[2] > ci[0]
    assert research.hac_standard_error(values, lags=5) > 0
    assert research.block_bootstrap_ci([1.0, 2.0]) == [0.0, 0.0, 0.0]


def test_purged_walk_forward_protocol():
    """Enforce the QUANT style contract."""
    history = research.synthetic_history()
    result = research.purged_walk_forward(history, research.score_momentum)
    assert result["status"] == "CALCULATED"
    assert len(result["folds"]) > 0
    assert result["holdout_used_for_selection"] is False
    assert result["holdout_sessions"] == 20
    for fold in result["folds"]:
        assert fold["purged"] == research.HOLDING_SESSIONS
        assert fold["embargoed"] == research.HOLDING_SESSIONS


def test_selection_tests_are_not_overclaimed():
    """Enforce the QUANT style contract."""
    assert research.selection_test_status(None)["status"] == "UNAVAILABLE"
    report = research.analyze(research.synthetic_history(), ROOT)
    assert report["methodology"]["signal_diagnostics_scope"].startswith(
        "DESCRIPTIVE"
    )
    assert report["methodology"]["formal_selection_scope"].startswith(
        "NOT ESTABLISHED"
    )
    assert report["methodology"]["selection_tests"]["status"] == ("UNAVAILABLE")


def _selection_oracle_matrix(path: list[float]) -> list[list[float]]:
    """Create complementary trial paths with a known best mean advantage."""
    effect = 0.127
    offsets = [effect] + [-effect / 7.0] * 7
    return [
        [
            offset + value
            for value in (
                path if trial % 2 == 0 else [1.0 - item for item in path]
            )
        ]
        for trial, offset in enumerate(offsets)
    ]


def test_selection_tests_match_independent_unit_block_oracle():
    """Match closed-form binomial tails for both RC and studentized SPA-C."""
    path = [0.0, 1.0] * 4
    draws = 200
    seed = 17
    result = research.selection_test_status(
        _selection_oracle_matrix(path), draws=draws, block_length=1, seed=seed
    )

    # Each path has four zeros and four ones, and each time has four of each
    # across trials. Thus the per-time benchmark is 1/2 and every full-sample
    # HAC(0) standard error is 0.5/sqrt(8). If S indices point to a one and
    # q=S/8, the recentered RC maximum is |q-1/2|. The observed RC statistic
    # is 0.127, so its inclusive tail is S<=2 or S>=6. The studentized SPA
    # maximum is |q-1/2| / sqrt(q(1-q)/8), with the full-sample scale used for
    # constant resamples; its observed value is about 0.71842 and its tail is
    # S<=3 or S>=5. Counting indices independently avoids using the
    # implementation under test as its own oracle.
    rng = random.Random(seed)
    rc_tail = 0
    spa_tail = 0
    for _ in range(draws):
        indices = [rng.randrange(8) for _ in range(8)]
        successes = int(sum(path[index] for index in indices))
        rc_tail += successes <= 2 or successes >= 6
        spa_tail += successes <= 3 or successes >= 5

    assert result["status"] == "CALCULATED"
    assert result["white_rc_pvalue"] == rc_tail / draws
    assert result["hansen_spa_pvalue"] == spa_tail / draws
    assert result["white_rc_exceedances"] == rc_tail
    assert result["hansen_spa_exceedances"] == spa_tail
    assert result["white_rc_statistic"] == pytest.approx(0.127)
    assert result["hansen_spa_statistic"] == pytest.approx(
        0.127 / (0.5 / math.sqrt(8))
    )
    assert result["white_rc_pvalue"] != result["hansen_spa_pvalue"]
    assert result["method"] == "White RC and consistent Hansen SPA (SPA-C)"
    assert result["bootstrap_method"] == "circular stationary (Politis-Romano)"
    assert result["draws"] == draws
    assert result["block_length"] == 1
    assert result["expected_block_length"] == 1
    assert result["hac_lags"] == 0
    assert result["seed"] == seed
    assert result["trials"] == 8
    assert result["observations"] == 8


def test_selection_tests_respect_time_order_and_determinism():
    """Stationary blocks retain chronology and local seeds are reproducible."""
    indices = research._stationary_bootstrap_indices(8, 4, random.Random(0))
    assert indices == [6, 7, 0, 1, 2, 3, 4, 5]

    interleaved = _selection_oracle_matrix([0.0, 1.0] * 4)
    ordered = _selection_oracle_matrix([0.0] * 4 + [1.0] * 4)
    random.seed(91)
    state = random.getstate()
    first = research.selection_test_status(
        interleaved, draws=200, block_length=4, seed=23
    )
    assert random.getstate() == state
    second = research.selection_test_status(
        interleaved, draws=200, block_length=4, seed=23
    )
    assert first == second

    reordered = research.selection_test_status(
        ordered, draws=200, block_length=4, seed=23
    )
    assert reordered["hansen_spa_statistic"] != first["hansen_spa_statistic"]
    assert (
        reordered["white_rc_pvalue"],
        reordered["hansen_spa_pvalue"],
    ) != (first["white_rc_pvalue"], first["hansen_spa_pvalue"])


def test_selection_tests_handle_constant_and_zero_variance_matrices():
    """Degenerate scales produce bounded numeric diagnostics, never NaN."""
    identical = research.selection_test_status(
        [[2.0] * 8 for _ in range(8)], draws=40, block_length=4
    )
    assert identical["status"] == "CALCULATED"
    assert identical["white_rc_pvalue"] == 1.0
    assert identical["hansen_spa_pvalue"] == 1.0
    assert identical["zero_variance_trials"] == 8
    assert math.isfinite(identical["hansen_spa_statistic"])

    effect = 0.25
    offsets = [effect] + [-effect / 7.0] * 7
    constant_differentials = research.selection_test_status(
        [[offset] * 8 for offset in offsets], draws=40, block_length=4
    )
    assert constant_differentials["status"] == "CALCULATED"
    assert constant_differentials["white_rc_pvalue"] == 0.0
    assert constant_differentials["hansen_spa_pvalue"] == 0.0
    assert constant_differentials["zero_variance_trials"] == 8
    assert math.isfinite(constant_differentials["hansen_spa_statistic"])


def test_selection_tests_preserve_unavailable_boundaries():
    """Absent and undersized registrations do not acquire fabricated p-values."""
    matrices = (
        None,
        [],
        [[0.0] * 8 for _ in range(7)],
        [[0.0] * 7 for _ in range(8)],
        [[] for _ in range(8)],
    )
    for matrix in matrices:
        result = research.selection_test_status(matrix)
        assert result["status"] == "UNAVAILABLE"
        assert result["white_rc_pvalue"] is None
        assert result["hansen_spa_pvalue"] is None


def test_selection_tests_reject_invalid_matrices_and_configuration():
    """Ragged, non-finite and non-numeric inputs fail without bootstrapping."""
    valid = _selection_oracle_matrix([0.0, 1.0] * 4)
    ragged = [row.copy() for row in valid]
    ragged[-1].pop()
    nan_matrix = [row.copy() for row in valid]
    nan_matrix[2][3] = math.nan
    infinite_matrix = [row.copy() for row in valid]
    infinite_matrix[2][3] = math.inf
    text_matrix = [row.copy() for row in valid]
    text_matrix[2][3] = "0.1"
    boolean_matrix = [row.copy() for row in valid]
    boolean_matrix[2][3] = True
    for matrix in (
        "not a matrix",
        [0.0] * 8,
        ragged,
        nan_matrix,
        infinite_matrix,
        text_matrix,
        boolean_matrix,
    ):
        result = research.selection_test_status(matrix)
        assert result["status"] == "INVALID_INPUT"
        assert result["white_rc_pvalue"] is None
        assert result["hansen_spa_pvalue"] is None

    for configuration in (
        {"draws": 0},
        {"draws": 1.5},
        {"block_length": 0},
        {"block_length": 9},
        {"block_length": 1.5},
        {"seed": -1},
    ):
        assert research.selection_test_status(valid, **configuration)["status"] == (
            "INVALID_INPUT"
        )


def test_experiment_registry_records_reproducibility_inputs(tmp_path):
    """Enforce the QUANT style contract."""
    sink = research.FileExperimentSink(_registry(tmp_path), _authorization())
    identifier = sink.append(
        {
            "strategy": "x",
            "experiment_classification": "SYNTHETIC_OR_UNVERIFIED",
        }
    )
    line = _registry(tmp_path).read_text().splitlines()[0]
    entry = research.json.loads(line)
    assert entry["id"] == identifier
    assert entry["random_seed"] == research.SEED
    assert entry["trial_count"] == research.TRIALS
    assert entry["code_commit"]


def test_holdout_mutation_cannot_change_selection():
    """Enforce the QUANT style contract."""
    history = research.synthetic_history()
    baseline = research.analyze(history, ROOT)
    mutated = {
        symbol: [
            (
                dict(row)
                if i < len(rows) - 20
                else {**row, "close": row["close"] * 100.0}
            )
            for i, row in enumerate(rows)
        ]
        for symbol, rows in history.items()
    }
    changed = research.analyze(mutated, ROOT)
    assert changed["best_strategy"] == baseline["best_strategy"]
    assert changed["methodology"]["holdout_dates"] == (
        baseline["methodology"]["holdout_dates"]
    )
    for name in research.STRATEGIES:
        assert changed["walk_forward"][name]["mean_ic"] == (
            baseline["walk_forward"][name]["mean_ic"]
        )
        assert changed["walk_forward"][name]["dates"] == (
            baseline["walk_forward"][name]["dates"]
        )


def test_fold_count_is_not_observation_count():
    """Enforce the QUANT style contract."""
    report = research.analyze(research.synthetic_history(), ROOT)
    best = report["best_strategy"]
    stats = report["walk_forward"][best]
    nested = report["methodology"]["nested_validation"]
    assert stats["folds"] == sum(
        1 for fold in nested["folds"] if fold["selected_strategy"] == best
    )
    assert stats["folds"] <= len(nested["folds"])
    assert stats["folds"] != stats["observations"]
    assert stats["cost_model"] == "GROSS_ONLY"


def test_oos_fold_metrics_drive_report():
    report = research.analyze(research.synthetic_history(), ROOT)
    best = report["best_strategy"]
    stats = report["walk_forward"][best]
    nested = report["methodology"]["nested_validation"]
    folds = [
        fold for fold in nested["folds"] if fold["selected_strategy"] == best
    ]
    values = [value for fold in folds for value in fold["test_ic"]]
    expected = research.statistics.fmean(values) if values else None
    assert stats["scope"] == "OUT_OF_SAMPLE_FOLDS"
    assert stats["mean_ic"] == expected
    assert stats["folds"] == len(folds)
    assert report["methodology"]["holdout_status"] == "SEALED_NOT_EVALUATED"
    assert report["methodology"]["oos_metric"]


def test_future_fold_mutation_does_not_alter_earlier_folds():
    history = research.synthetic_history()
    baseline = research.purged_walk_forward(
        history, research.score_momentum, final_holdout=0
    )
    dates = sorted({row["date"] for rows in history.values() for row in rows})
    mutated = {
        symbol: [
            (
                {**row, "close": row["close"] * 10.0}
                if row["date"] in dates[-10:]
                else dict(row)
            )
            for row in rows
        ]
        for symbol, rows in history.items()
    }
    changed = research.purged_walk_forward(
        mutated, research.score_momentum, final_holdout=0
    )
    assert baseline["folds"][0] == changed["folds"][0]


def test_nested_selection_ignores_outer_test_data():
    history = research.synthetic_history()
    dates = sorted({row["date"] for rows in history.values() for row in rows})
    baseline = research.nested_walk_forward(history)
    mutated = {
        symbol: [
            (
                {**row, "close": row["close"] * 20.0}
                if row["date"] in dates[-25:]
                else dict(row)
            )
            for row in rows
        ]
        for symbol, rows in history.items()
    }
    changed = research.nested_walk_forward(mutated)
    assert baseline["folds"][0]["selected_strategy"] == (
        changed["folds"][0]["selected_strategy"]
    )
    assert baseline["folds"][0]["train_mean_ic"] == (
        changed["folds"][0]["train_mean_ic"]
    )


def test_nested_registers_full_trial_universe():
    history = research.synthetic_history()
    nested = research.nested_walk_forward(history)
    strategies = len(research.STRATEGIES)
    folds = len(nested["folds"])
    assert len(nested["full_trial_matrix"]) == strategies * folds
    assert all(
        0 <= count <= folds for count in nested["selection_counts"].values()
    )
    assert nested["outer_test_observations"] > 0
    report = research.analyze(history, ROOT)
    analysis_nested = report["methodology"]["nested_validation"]
    assert report["multiple_testing"]["registered_trials"] == (
        strategies * len(analysis_nested["folds"])
    )
    assert report["methodology"]["holdout_status"] == "SEALED_NOT_EVALUATED"


def test_report_separates_development_and_outer_test_scopes():
    report = research.analyze(research.synthetic_history(), ROOT)
    best = report["best_strategy"]
    stats = report["walk_forward"][best]
    assert "development_descriptive" in stats
    assert stats["development_descriptive"]["scope"] == (
        "DEVELOPMENT_DESCRIPTIVE"
    )
    oos = stats["outer_test"]
    assert oos["scope"] == "OUTER_TEST_ONLY"
    assert oos["folds_selected"] == stats["folds"]
    assert stats["mean_ic"] == oos["mean_ic"]
    assert stats["ic_std"] == oos["ic_std"]
    assert stats["positive_folds"] == oos["positive_folds"]
    for field in ("dsr", "gross_spread_mean", "gross_spread_observations"):
        assert field in stats["development_descriptive"]
        assert field not in oos
    assert report["methodology"]["holdout_status"] == "SEALED_NOT_EVALUATED"


RESEARCH_OBSERVED_AT = "2026-01-03T00:00:00Z"


def _identity_resolution(
    identity: str = "CID-AAA",
    status: str = "RESOLVED",
    validity: str = "KNOWN_INTERVAL",
) -> dict:
    """Return a resolver-shaped canonical identity result."""
    return {
        "status": status,
        "canonical_instrument_id": identity,
        "validity": validity,
        "eligibility": "ELIGIBLE",
    }


def _resolver_for(status: str, validity: str):
    """Return a resolver producing one fixed, explicit resolution outcome."""

    def resolver(*_args):
        """Return the configured identity outcome for any query."""
        return _identity_resolution(status=status, validity=validity)

    return resolver


def _fixed_resolution(*_args):
    """Return a stable canonical identity for any resolver query."""
    return _identity_resolution()


def _attribute_resolver(*_args):
    """Return an attribute-bearing canonical identity result."""
    return SimpleNamespace(**_identity_resolution())


def _expired_attribute_resolver(*_args):
    """Return an attribute-bearing result with a past validity bound."""
    result = _identity_resolution()
    result["valid_to"] = "2026-01-01"
    return SimpleNamespace(**result)


def _missing_resolver(*_args):
    """Return no resolution at all."""
    return None


def _write_research_dataset(tmp_path: Path) -> tuple[Path, Path, list, list]:
    """Write a minimal manifest-backed dataset for resolver tests."""
    (tmp_path / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-01,100,102,99,101,1000\n"
        "2026-01-02,101,103,100,102,1000\n"
    )
    _write_manifest(tmp_path)
    status, calendar = _write_pit_fixtures(
        tmp_path, ["2026-01-01", "2026-01-02"]
    )
    records, errors = research.load_universe_status(status)
    sessions, calendar_errors = research.load_session_calendar(calendar)
    assert not errors and not calendar_errors
    return status, calendar, records, sessions


def test_dataset_resolver_records_identity_and_default_is_unchanged(tmp_path):
    """A supplied resolver annotates bars; symbol-keyed default stays as-is."""
    _status, _calendar, records, sessions = _write_research_dataset(tmp_path)
    calls: list[tuple[str, str, str]] = []

    def resolver(identifier, market_date, observed_at):
        """Resolve every bar to one canonical identity."""
        calls.append((identifier, market_date, observed_at))
        return _identity_resolution()

    dataset = research.load_history_validated(
        tmp_path,
        records,
        "TEST",
        sessions,
        [],
        [],
        resolver=resolver,
        observed_at=RESEARCH_OBSERVED_AT,
    )
    assert dataset.status == "COMPLETE"
    assert not dataset.coverage_gaps
    assert len(dataset.history["AAA"]) == 2
    assert all(
        row["canonical_instrument_id"] == "CID-AAA" and row["symbol"] == "AAA"
        for row in dataset.history["AAA"]
    )
    assert calls == [
        ("AAA", "2026-01-01", RESEARCH_OBSERVED_AT),
        ("AAA", "2026-01-02", RESEARCH_OBSERVED_AT),
    ]
    default = research.load_history_validated(
        tmp_path, records, "TEST", sessions, [], []
    )
    assert all(
        "canonical_instrument_id" not in row for row in default.history["AAA"]
    )


def test_dataset_resolver_refuses_records_without_established_validity(
    tmp_path,
):
    """Unknown validity and expired aliases never enter accepted history."""
    _status, _calendar, records, sessions = _write_research_dataset(tmp_path)
    for validity, status in (
        ("UNKNOWN_INTERVAL", "UNKNOWN_INTERVAL"),
        ("KNOWN_INTERVAL", "EXPIRED"),
    ):
        candidate = tmp_path / "candidate"
        candidate.mkdir(exist_ok=True)
        (candidate / "AAA.csv").write_text((tmp_path / "AAA.csv").read_text())
        for name in ("contract.json", "manifest.json"):
            (candidate / name).write_text((tmp_path / name).read_text())
        dataset = research.load_history_validated(
            candidate,
            records,
            "TEST",
            sessions,
            [],
            [],
            resolver=_resolver_for(status, validity),
            observed_at=RESEARCH_OBSERVED_AT,
        )
        assert not dataset.history
        assert len(dataset.coverage_gaps) == 2
        assert all(
            "unresolved identity" in gap for gap in dataset.coverage_gaps
        )


def test_feature_path_records_identity_without_changing_math():
    """Feature values stay identical while canonical metadata is attached."""
    rows = research.synthetic_history()["AAA"]
    plain = research.features(rows, 100)
    history = research.feature_history(
        rows,
        resolver=_fixed_resolution,
        symbol="AAA",
        observed_at=RESEARCH_OBSERVED_AT,
    )
    enriched = history[100]
    assert enriched["symbol"] == "AAA"
    assert enriched["canonical_instrument_id"] == "CID-AAA"
    assert enriched["resolution_status"] == "RESOLVED"
    for key, value in plain.items():
        assert enriched[key] == value
    assert "canonical_instrument_id" not in research.feature_history(rows)[0]
    assert research.score_momentum(enriched) == research.score_momentum(plain)


def test_feature_path_refuses_unresolved_identity():
    """A refused resolution leaves no canonical ID on any feature record."""
    rows = research.synthetic_history()["AAA"]
    history = research.feature_history(
        rows,
        resolver=_resolver_for("EXPIRED", "KNOWN_INTERVAL"),
        symbol="AAA",
        observed_at=RESEARCH_OBSERVED_AT,
    )
    assert all(item["canonical_instrument_id"] is None for item in history)
    assert all(item["resolution_status"] == "EXPIRED" for item in history)


def test_feature_path_accepts_attribute_results_and_rejects_missing():
    """Mapping and attribute results work; unknown axis bounds are refused."""
    rows = research.synthetic_history()["AAA"][:1]
    accepted = research.feature_history(
        rows,
        resolver=_attribute_resolver,
        symbol="AAA",
        observed_at=RESEARCH_OBSERVED_AT,
    )
    assert accepted[0]["canonical_instrument_id"] == "CID-AAA"
    for resolver in (_expired_attribute_resolver, _missing_resolver):
        refused = research.feature_history(
            rows,
            resolver=resolver,
            symbol="AAA",
            observed_at=RESEARCH_OBSERVED_AT,
        )
        assert refused[0]["canonical_instrument_id"] is None


def test_service_bound_resolver_integrates_with_dataset_path(tmp_path):
    """The optional resolver accepts a provider-bound registry service."""
    im = load_test_module(
        "quant_instrument_master_research_test",
        ROOT / "python" / "instrument_master.py",
    )
    svc = load_test_module(
        "quant_registry_service_research_test",
        ROOT / "python" / "instrument_registry_service.py",
    )
    identity = "NSE-CASH-RESEARCH-TEST"
    observed_at = "2025-12-31T09:00:00Z"

    def row(name, value, *, provider=""):
        """Build one observation with an attested interval."""
        attribute = im.provider_attribute(provider, name) if provider else name
        return im.observation(
            identity,
            attribute,
            value,
            observed_at=observed_at,
            valid_from="2026-01-01",
            valid_to="2026-02-01",
            source_digest="a" * 64,
        )

    rows = [
        row(im.ATTR_IDENTITY_STATUS, im.VERIFIED),
        row(im.ATTR_CONFORMANCE_STATUS, im.PASS),
        row(im.ATTR_PROVIDER_TRADING_STATUS, im.ACTIVE),
        row(im.ATTR_EXCHANGE_STATUS, im.OPEN),
        row(im.ATTR_EXCHANGE_ELIGIBILITY, im.ALLOWED),
        row(im.ATTR_DATA_FRESHNESS, im.FRESH),
        row(
            im.PROVIDER_KEY_ATTRIBUTE,
            im.provider_alias("upstox", "AAA"),
            provider="upstox",
        ),
    ]
    resolver = svc.InstrumentRegistryService(
        im.build_registry(rows)
    ).for_provider("upstox")
    _status, _calendar, records, sessions = _write_research_dataset(tmp_path)
    dataset = research.load_history_validated(
        tmp_path,
        records,
        "TEST",
        sessions,
        [],
        [],
        resolver=resolver,
        observed_at=observed_at,
    )
    assert dataset.status == "COMPLETE"
    assert not dataset.coverage_gaps
    assert all(
        entry["canonical_instrument_id"] == identity
        for entry in dataset.history["AAA"]
    )


def test_analyze_default_sink_never_registers(tmp_path):
    """The default sink must not create or modify any registry file."""
    persistent = ROOT / "data" / "assurance" / "experiments.jsonl"
    before = persistent.read_bytes() if persistent.is_file() else None
    report = research.analyze(research.synthetic_history(), ROOT)
    assert report["experiment_registration"]["sink"] == "NullExperimentSink"
    assert report["experiment_registration"]["records"] == 4
    research.analyze(research.synthetic_history(), tmp_path)
    assert not _registry(tmp_path).exists()
    after = persistent.read_bytes() if persistent.is_file() else None
    assert after == before


def test_synthetic_sink_records_are_never_real_data_research(tmp_path):
    """Synthetic analysis can only emit SYNTHETIC_OR_UNVERIFIED records."""
    sink = research.InMemoryExperimentSink()
    report = research.analyze(
        research.synthetic_history(), ROOT, experiment_sink=sink
    )
    assert len(sink.records()) == 4
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )
    assert all(
        record["experiment_classification"] != "REAL_DATA_RESEARCH"
        for record in sink.records()
    )
    assert report["experiment_registration"]["classification"] == (
        "SYNTHETIC_OR_UNVERIFIED"
    )

    path = _registry(tmp_path)
    file_sink = research.FileExperimentSink(path, _authorization())
    research.analyze(
        research.synthetic_history(), ROOT, experiment_sink=file_sink
    )
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(entries) == 4
    assert all(
        entry["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for entry in entries
    )
    assert all(entry["approved_by"] == "test" for entry in entries)
    assert path.stat().st_mode & 0o777 == 0o600


def test_real_classification_refused_without_digest_or_classification(
    tmp_path,
):
    """A real-source claim without a digest cannot become real research."""
    dataset = _synthetic_dataset(
        data_classification=provenance.DataClassification.PROVIDER_API_CAPTURE,
        source_artifact_digest="",
    )
    assert dataset.provenance.data_classification == "UNVERIFIED"
    assert any(
        "real-source classification refused" in error
        for error in dataset.status_errors
    )
    sink = research.InMemoryExperimentSink()
    research.analyze(dataset.history, ROOT, dataset, experiment_sink=sink)
    assert len(sink.records()) == 4
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        and record["data_classification"] == "UNVERIFIED"
        for record in sink.records()
    )

    unclassified = _synthetic_dataset(data_classification="UNVERIFIED")
    refused = research.InMemoryExperimentSink()
    research.analyze(
        unclassified.history, ROOT, unclassified, experiment_sink=refused
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in refused.records()
    )

    real_auth = research.ExperimentAuthorization(
        classification=provenance.DataClassification.PROVIDER_API_CAPTURE,
        approved_by="test",
        reason="offline negative case",
        approval_reference="pytest-unauthorized-1",
    )
    real_sink = research.FileExperimentSink(_registry(tmp_path), real_auth)
    with pytest.raises(ValueError):
        real_sink.append(
            {"experiment_classification": "SYNTHETIC_OR_UNVERIFIED"}
        )
    assert not _registry(tmp_path).exists()


def test_lineage_digests_and_configuration_digest_are_recorded(tmp_path):
    """Lineage fields flow through loaders and into experiment records."""
    _status, _calendar, records, sessions = _write_research_dataset(tmp_path)
    lineage = {
        "corporate_action_digest": "1" * 64,
        "feature_version_digest": "2" * 64,
        "instrument_registry_digest": "3" * 64,
    }
    dataset = research.load_history_validated(
        tmp_path,
        records,
        "TEST",
        sessions,
        [],
        [],
        provenance=research.DatasetProvenance(
            data_classification=(
                provenance.DataClassification.SIMULATED_MARKET_DATA
            ),
            **lineage,
        ),
    )
    assert dataset.provenance.data_classification == ("SIMULATED_MARKET_DATA")
    for key, value in lineage.items():
        assert getattr(dataset.provenance, key) == value
    missing = research.load_history_validated(
        tmp_path, records, "TEST", sessions, [], []
    )
    assert missing.provenance.corporate_action_digest == "UNKNOWN"
    assert missing.provenance.feature_version_digest == "UNKNOWN"
    assert missing.provenance.instrument_registry_digest == "UNKNOWN"

    analyzed = _synthetic_dataset(**lineage)
    sink = research.InMemoryExperimentSink()
    research.analyze(analyzed.history, ROOT, analyzed, experiment_sink=sink)
    assert len(sink.records()) == 4
    assert all(
        all(record[key] == value for key, value in lineage.items())
        and provenance.is_sha256_hex(record["configuration_digest"])
        for record in sink.records()
    )


def test_experiment_record_reconstructable_from_digests():
    """The configuration digest is reproducible from recorded fields."""
    dataset = _synthetic_dataset()
    sink = research.InMemoryExperimentSink()
    research.analyze(dataset.history, ROOT, dataset, experiment_sink=sink)
    record = sink.records()[0]
    config = research.experiment_configuration(record)
    assert research.configuration_digest(config) == (
        record["configuration_digest"]
    )
    rebuilt = {
        "strategy": record["strategy"],
        "dataset_digest": record["dataset_digest"],
        "universe_digest": record["universe_digest"],
        "calendar_digest": record["calendar_digest"],
        "source_artifact_digest": record["source_artifact_digest"],
        "corporate_action_digest": record["corporate_action_digest"],
        "feature_version_digest": record["feature_version_digest"],
        "instrument_registry_digest": record["instrument_registry_digest"],
        "code_commit": record["code_commit"],
        "data_classification": record["data_classification"],
        "experiment_classification": record["experiment_classification"],
        "random_seed": record["random_seed"],
        "trial_count": record["trial_count"],
        "holdout_status": record["holdout_status"],
    }
    assert config == rebuilt
    assert research.configuration_digest(rebuilt) == (
        record["configuration_digest"]
    )
    assert record["status"] == "INCONCLUSIVE"
    assert record["holdout_status"] == "SEALED_NOT_EVALUATED"
    assert record["random_seed"] == research.SEED
    assert record["trial_count"] == research.TRIALS


# Provenance hardening: declarations and fabricated digests are not evidence.
# All artifacts below are real bytes under a TEMPORARY trust root, which never
# grants production status. No live provider data is invented or contacted.


_LINEAGE = {
    "corporate_action_digest": "1" * 64,
    "feature_version_digest": "2" * 64,
    "instrument_registry_digest": "3" * 64,
}


def _capture_manifest(
    trust_root: Path,
    artifact_root: Path,
    name: str,
    payload: bytes,
    *,
    classification: str = "PROVIDER_API_CAPTURE",
    parents: tuple[str, ...] = (),
    decoded_payload: bytes | None = None,
) -> Path:
    """Write real bytes plus a strict manifest under a temporary trust root."""
    decoded = payload if decoded_payload is None else decoded_payload
    raw_path = artifact_root / f"{name}-raw.bin"
    decoded_path = artifact_root / f"{name}-decoded.bin"
    raw_path.write_bytes(payload)
    decoded_path.write_bytes(decoded)
    manifest = provenance.canonical_provenance(
        artifact_id=f"artifact-{name}",
        data_classification=classification,
        provider_or_exchange="UPSTOX",
        source_url="https://api.upstox.com/v2/historical",
        capture_timestamp_utc="2026-11-26T00:00:00Z",
        provider_updated_timestamp="2026-11-25T00:00:00Z",
        market_date="2026-11-26",
        request_parameters="UNKNOWN",
        http_status=200,
        content_type="application/json",
        content_length=len(payload),
        etag="UNKNOWN",
        last_modified="UNKNOWN",
        raw_sha256=hashlib.sha256(payload).hexdigest(),
        decoded_sha256=hashlib.sha256(decoded).hexdigest(),
        schema_version="capture-attestation-v1",
        fetcher_commit="f" * 40,
        transformation_version="v1",
        parent_artifact_digests=[],
        licensing_and_retention_status="RESEARCH_RETAINED",
    )
    manifest["raw_path"] = raw_path.name
    manifest["decoded_path"] = decoded_path.name
    manifest["parent_classifications"] = list(parents)
    manifest_path = trust_root / f"{name}.json"
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    return manifest_path


def _bound_dataset(
    tmp_path: Path,
    *,
    classification: str = "PROVIDER_API_CAPTURE",
    parents: tuple[str, ...] = (),
    lineage: dict | None = None,
    declared=provenance.DataClassification.PROVIDER_API_CAPTURE,
) -> SimpleNamespace:
    """Bind synthetic test history to real bytes under a temporary root."""
    trust_root = tmp_path / "trust"
    artifact_root = trust_root / "payloads"
    artifact_root.mkdir(parents=True, exist_ok=True)
    dataset = _synthetic_dataset(data_classification=declared)
    history = dataset.history
    universe_records = [{"symbol": "AAA", "eligible": True}]
    calendar_records = sorted(
        {row["date"] for rows in history.values() for row in rows}
    )
    universe_bytes = json.dumps(
        universe_records, sort_keys=True, separators=(",", ":")
    ).encode()
    calendar_bytes = json.dumps(
        calendar_records, sort_keys=True, separators=(",", ":")
    ).encode()
    source_manifest = _capture_manifest(
        trust_root,
        artifact_root,
        "source",
        b'{"fixture":"source"}',
        classification=classification,
        parents=parents,
    )
    universe_manifest = _capture_manifest(
        trust_root, artifact_root, "universe", universe_bytes
    )
    calendar_manifest = _capture_manifest(
        trust_root, artifact_root, "calendar", calendar_bytes
    )
    source = research.verify_capture_artifact(
        source_manifest, artifact_root, trust_root
    )
    universe = research.verify_capture_artifact(
        universe_manifest, artifact_root, trust_root
    )
    calendar = research.verify_capture_artifact(
        calendar_manifest, artifact_root, trust_root
    )
    evidence = research.bind_dataset_evidence(
        history,
        source_artifact=source,
        universe_artifact=universe,
        calendar_artifact=calendar,
        universe_records=universe_records,
        calendar_records=calendar_records,
        canonical_digest=research.canonical_digest,
        lineage=lineage,
    )
    dataset.evidence = evidence
    return SimpleNamespace(
        dataset=dataset,
        evidence=evidence,
        trust_root=trust_root,
        artifact_root=artifact_root,
        source=source,
        universe=universe,
        calendar=calendar,
        universe_records=universe_records,
        calendar_records=calendar_records,
        source_manifest=source_manifest,
        universe_manifest=universe_manifest,
        calendar_manifest=calendar_manifest,
    )


def _real_record(dataset, evidence, classification="REAL_DATA_RESEARCH"):
    """Build a real-looking mapping for offline admission checks only."""
    record = research.experiment_record(
        "momentum_5_20_60_120",
        dataset,
        {"mean_ic": 0.0, "observations": 0},
        evidence.effective_classification,
        "SYNTHETIC_OR_UNVERIFIED",
    )
    record["experiment_classification"] = classification
    return record


def test_synthetic_history_with_fake_hex_hashes_never_real():
    """1/12: fabricated 64-hex hashes do not substantiate a real claim."""
    dataset = _synthetic_dataset(
        data_classification=provenance.DataClassification.PROVIDER_API_CAPTURE,
        source_artifact_digest="e" * 64,
        **_LINEAGE,
    )
    assert dataset.status == "COMPLETE"
    assert all(
        research.is_sha256_hex(value)
        for value in (
            dataset.source_artifact_digest,
            dataset.dataset_digest,
            dataset.universe_digest,
            dataset.calendar_digest,
        )
    )
    sink = research.InMemoryExperimentSink()
    report = research.analyze(
        dataset.history, ROOT, dataset, experiment_sink=sink
    )
    assert report["experiment_registration"]["classification"] == (
        "SYNTHETIC_OR_UNVERIFIED"
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_synthetic_history_in_complete_dataset_never_real(tmp_path):
    """2/12: a COMPLETE synthetic dataset is not real research."""
    dataset = _synthetic_dataset(
        data_classification=provenance.DataClassification.PROVIDER_API_CAPTURE,
        source_artifact_digest="e" * 64,
        **_LINEAGE,
    )
    assert dataset.status == "COMPLETE"
    assert dataset.provenance.data_classification == "PROVIDER_API_CAPTURE"
    path = _registry(tmp_path)
    sink = research.FileExperimentSink(path, _authorization())
    report = research.analyze(
        dataset.history, ROOT, dataset, experiment_sink=sink
    )
    assert report["experiment_registration"]["classification"] == (
        "SYNTHETIC_OR_UNVERIFIED"
    )
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(entries) == 4
    assert all(
        entry["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for entry in entries
    )


def test_provider_class_without_verified_source_artifact_never_real():
    """3/12: a provider declaration without verified bytes is not real."""
    dataset = _synthetic_dataset(
        data_classification=provenance.DataClassification.PROVIDER_API_CAPTURE,
        source_artifact_digest="e" * 64,
        **_LINEAGE,
    )
    assert dataset.evidence is None
    sink = research.InMemoryExperimentSink()
    research.analyze(
        dataset.history,
        ROOT,
        dataset,
        experiment_sink=sink,
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )
    errors = research_provenance.admission_errors(
        record={
            "experiment_classification": "REAL_DATA_RESEARCH",
            "dataset_digest": "a" * 64,
            "universe_digest": "b" * 64,
            "calendar_digest": "c" * 64,
            "source_artifact_digest": "e" * 64,
        },
        evidence=None,
        authorization=_authorization(
            provenance.DataClassification.PROVIDER_API_CAPTURE,
            "pytest-real-1",
        ),
    )
    assert any("bound dataset evidence" in error for error in errors)


def test_derived_dataset_with_synthetic_parent_never_real(tmp_path):
    """4/12: a derived dataset inherits its synthetic parent's weakness."""
    fixture = _bound_dataset(
        tmp_path,
        classification="DERIVED_DATASET",
        parents=("SIMULATED_MARKET_DATA",),
    )
    assert fixture.evidence.effective_classification == (
        "SIMULATED_MARKET_DATA"
    )
    sink = research.InMemoryExperimentSink()
    research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_derived_dataset_with_unknown_parent_never_real(tmp_path):
    """5/12: an unclassified parent cannot support a derived real claim."""
    fixture = _bound_dataset(
        tmp_path,
        classification="DERIVED_DATASET",
        parents=("UNKNOWN",),
    )
    assert fixture.evidence.effective_classification == "UNKNOWN"
    sink = research.InMemoryExperimentSink()
    research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_artifact_changed_after_validation_never_real(tmp_path):
    """6/12: a changed artifact invalidates its earlier verification."""
    fixture = _bound_dataset(tmp_path, lineage=_LINEAGE)
    artifact = fixture.artifact_root / "universe-raw.bin"
    original = artifact.read_bytes()
    artifact.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with pytest.raises(ValueError, match="sha256 mismatch"):
        research.verify_capture_artifact(
            fixture.universe_manifest,
            fixture.artifact_root,
            fixture.trust_root,
        )
    artifact.write_bytes(original)
    sink = research.InMemoryExperimentSink()
    research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_dataset_changed_after_loading_never_real(tmp_path):
    """7/12: mutated post-load history no longer matches bound evidence."""
    fixture = _bound_dataset(tmp_path, lineage=_LINEAGE)
    fixture.dataset.history["AAA"][0]["close"] *= 2.0
    fixture.dataset.dataset_digest = "a" * 64
    sink = research.InMemoryExperimentSink()
    report = research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert report["experiment_registration"]["classification"] == (
        "SYNTHETIC_OR_UNVERIFIED"
    )
    assert report["data_contract"]["digests"]["dataset"] == (
        fixture.evidence.dataset_digest
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_universe_hash_changed_after_binding_never_real(tmp_path):
    """8/12: changed universe records fail the verified digest binding."""
    fixture = _bound_dataset(tmp_path)
    with pytest.raises(
        ValueError, match="universe digest does not match verified artifact"
    ):
        research.bind_dataset_evidence(
            fixture.dataset.history,
            source_artifact=fixture.source,
            universe_artifact=fixture.universe,
            calendar_artifact=fixture.calendar,
            universe_records=[{"symbol": "BBB", "eligible": True}],
            calendar_records=fixture.calendar_records,
            canonical_digest=research.canonical_digest,
        )
    sink = research.InMemoryExperimentSink()
    research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_calendar_hash_changed_after_binding_never_real(tmp_path):
    """9/12: changed calendar records fail the verified digest binding."""
    fixture = _bound_dataset(tmp_path)
    with pytest.raises(
        ValueError, match="calendar digest does not match verified artifact"
    ):
        research.bind_dataset_evidence(
            fixture.dataset.history,
            source_artifact=fixture.source,
            universe_artifact=fixture.universe,
            calendar_artifact=fixture.calendar,
            universe_records=fixture.universe_records,
            calendar_records=["SIM-9999"],
            canonical_digest=research.canonical_digest,
        )
    sink = research.InMemoryExperimentSink()
    research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_classification_inconsistent_with_manifest_never_real(tmp_path):
    """10/12: the capture manifest sets the classification floor."""
    fixture = _bound_dataset(
        tmp_path,
        classification="SIMULATED_MARKET_DATA",
        declared=provenance.DataClassification.PROVIDER_API_CAPTURE,
    )
    assert fixture.dataset.provenance.data_classification == (
        "PROVIDER_API_CAPTURE"
    )
    assert fixture.evidence.effective_classification == (
        "SIMULATED_MARKET_DATA"
    )
    sink = research.InMemoryExperimentSink()
    research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        and record["data_classification"] == "SIMULATED_MARKET_DATA"
        for record in sink.records()
    )


def test_unauthorized_approval_identity_never_real(tmp_path):
    """11/12: no in-process approval capability admits an identity."""
    fixture = _bound_dataset(tmp_path, lineage=_LINEAGE)
    assert not hasattr(research_provenance, "_VERIFIER_TOKEN")
    assert not hasattr(fixture.evidence, "verification_tokens")
    assert research.is_production_trust_root(fixture.trust_root) is False
    errors = research_provenance.admission_errors(
        record=_real_record(fixture.dataset, fixture.evidence),
        evidence=fixture.evidence,
        authorization=_authorization(
            provenance.DataClassification.PROVIDER_API_CAPTURE,
            "pytest-real-1",
        ),
    )
    assert any("external attestation key is unavailable" in e for e in errors)
    sink = research.InMemoryExperimentSink()
    research.analyze(
        fixture.dataset.history, ROOT, fixture.dataset, experiment_sink=sink
    )
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for record in sink.records()
    )


def test_low_level_registry_writer_is_private(tmp_path):
    """12/12: no public low-level writer can bypass sink admission."""
    assert not hasattr(research, "register_experiment")
    experiments = load_test_module(
        "quant_research_experiments_privacy_check",
        ROOT / "python" / "research_experiments.py",
    )
    assert not hasattr(experiments, "register_experiment")
    assert callable(experiments._append_registry_entry)
    missing = "register_experiment"
    with pytest.raises(AttributeError):
        getattr(research, missing)
    assert "register_experiment" not in vars(research)
    assert not _registry(tmp_path).exists()


def test_private_registry_writer_refuses_real_record(tmp_path):
    """A direct persistent write cannot admit a REAL_DATA_RESEARCH record."""
    path = tmp_path / "reg.jsonl"
    record = {
        "experiment_classification": "REAL_DATA_RESEARCH",
        "data_classification": "PROVIDER_API_CAPTURE",
        "strategy": "x",
    }
    with pytest.raises(ValueError) as exc:
        experiments._append_registry_entry(
            path, record, authorization=_authorization()
        )
    assert str(exc.value) == experiments.PRODUCTION_ADMISSION_ERROR
    assert str(exc.value) == PRODUCTION_ADMISSION_ERROR
    assert not path.exists()


def test_private_registry_writer_refuses_real_authorization(tmp_path):
    """A real-source authorization cannot persist any record locally."""
    path = tmp_path / "reg.jsonl"
    real_auth = _authorization(
        provenance.DataClassification.PROVIDER_API_CAPTURE,
        "pytest-private-real-1",
    )
    records = (
        {
            "experiment_classification": "REAL_DATA_RESEARCH",
            "data_classification": "PROVIDER_API_CAPTURE",
            "strategy": "x",
        },
        {
            "experiment_classification": "SYNTHETIC_OR_UNVERIFIED",
            "strategy": "x",
        },
        {"strategy": "x"},
    )
    for record in records:
        with pytest.raises(ValueError) as exc:
            experiments._append_registry_entry(
                path, record, authorization=real_auth
            )
        assert str(exc.value) == PRODUCTION_ADMISSION_ERROR
    assert not path.exists()


@pytest.mark.parametrize(
    "record",
    (
        None,
        ["not-a-mapping"],
        "not-a-mapping",
        {"experiment_classification": "UNRECOGNIZED"},
        {"experiment_classification": None},
        {"experiment_classification": {"value": "SYNTHETIC_OR_UNVERIFIED"}},
    ),
)
def test_private_registry_writer_refuses_malformed_record(tmp_path, record):
    """Malformed records are rejected before any file is created."""
    path = tmp_path / "malformed" / "reg.jsonl"
    with pytest.raises(ValueError) as exc:
        experiments._append_registry_entry(
            path, record, authorization=_authorization()
        )
    assert str(exc.value) == PRODUCTION_ADMISSION_ERROR
    assert not path.exists()
    assert not path.parent.exists()


def test_private_registry_writer_appends_synthetic_record(tmp_path):
    """An ordinary synthetic record is appended without an upgrade."""
    path = tmp_path / "reg.jsonl"
    record = {
        "strategy": "x",
        "data_classification": "SIMULATED_MARKET_DATA",
        "experiment_classification": "SYNTHETIC_OR_UNVERIFIED",
    }
    identifier = experiments._append_registry_entry(
        path, record, authorization=_authorization()
    )
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(entries) == 1
    assert entries[0]["id"] == identifier
    assert entries[0]["experiment_classification"] == (
        "SYNTHETIC_OR_UNVERIFIED"
    )
    assert entries[0]["authorization_classification"] == (
        "SIMULATED_MARKET_DATA"
    )
    assert entries[0]["strategy"] == "x"


def test_public_sinks_refuse_real_record(tmp_path):
    """Every public sink still refuses a REAL_DATA_RESEARCH record."""
    record = {
        "experiment_classification": "REAL_DATA_RESEARCH",
        "data_classification": "PROVIDER_API_CAPTURE",
        "strategy": "x",
    }
    sinks = (
        research.NullExperimentSink(),
        research.InMemoryExperimentSink(),
        research.FileExperimentSink(_registry(tmp_path), _authorization()),
        research.FileExperimentSink(
            _registry(tmp_path),
            _authorization(
                provenance.DataClassification.PROVIDER_API_CAPTURE,
                "pytest-public-real-1",
            ),
        ),
    )
    for sink in sinks:
        with pytest.raises(ValueError) as exc:
            sink.append(record)
        assert str(exc.value) == PRODUCTION_ADMISSION_ERROR
    assert not _registry(tmp_path).exists()


def test_deceptive_str_subclass_classification_is_refused(tmp_path):
    """A str subclass cannot declare synthetic while persisting real."""
    record = {
        "strategy": "x",
        "experiment_classification": _DeceptiveClassification(
            "REAL_DATA_RESEARCH"
        ),
    }
    path = _registry(tmp_path)
    sinks = (
        research.NullExperimentSink(),
        research.InMemoryExperimentSink(),
        research.FileExperimentSink(path, _authorization()),
    )
    with pytest.raises(ValueError):
        research.classification_value(record["experiment_classification"])
    for sink in sinks:
        with pytest.raises(ValueError):
            sink.append(record)
    with pytest.raises(ValueError) as exc:
        experiments._append_registry_entry(
            path, record, authorization=_authorization()
        )
    assert str(exc.value) == PRODUCTION_ADMISSION_ERROR
    with pytest.raises(ValueError):
        research.experiment_record(
            "x",
            None,
            {"mean_ic": 0.0, "observations": 0},
            "SIMULATED_MARKET_DATA",
            record["experiment_classification"],
        )
    with pytest.raises(ValueError):
        research.registration_summary(
            research.NullExperimentSink(), [record["experiment_classification"]]
        )
    assert not path.exists()
    assert not path.parent.exists()


def test_non_exact_classification_values_are_refused(tmp_path):
    """Only exact strings and str-valued enums are classification inputs."""
    path = tmp_path / "reg.jsonl"
    for value in (
        _ValueOnlyClassification(),
        None,
        b"SYNTHETIC_OR_UNVERIFIED",
        _DeceptiveClassification("SYNTHETIC_OR_UNVERIFIED"),
    ):
        with pytest.raises(ValueError):
            experiments.classification_value(value)
        record = {"strategy": "x", "experiment_classification": value}
        with pytest.raises(ValueError):
            research.NullExperimentSink().append(record)
        with pytest.raises(ValueError) as exc:
            experiments._append_registry_entry(
                path, record, authorization=_authorization()
            )
        assert str(exc.value) == PRODUCTION_ADMISSION_ERROR
    assert not path.exists()


def test_exact_str_and_enum_classifications_are_accepted(tmp_path):
    """Exact strings and str-valued enums remain valid classification data."""
    enum_classification = provenance.DataClassification.SIMULATED_MARKET_DATA
    assert research.classification_value("SYNTHETIC_OR_UNVERIFIED") == (
        "SYNTHETIC_OR_UNVERIFIED"
    )
    assert research.classification_value(enum_classification) == (
        "SIMULATED_MARKET_DATA"
    )
    path = tmp_path / "reg.jsonl"
    record = {
        "strategy": "x",
        "experiment_classification": "SYNTHETIC_OR_UNVERIFIED",
        "data_classification": enum_classification,
    }
    identifier = experiments._append_registry_entry(
        path, record, authorization=_authorization(enum_classification)
    )
    entry = json.loads(path.read_text())
    assert entry["id"] == identifier
    assert type(entry["experiment_classification"]) is str
    assert entry["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
    assert entry["authorization_classification"] == "SIMULATED_MARKET_DATA"
    built = research.experiment_record(
        "x",
        None,
        {"mean_ic": 0.0, "observations": 0},
        enum_classification,
        "SYNTHETIC_OR_UNVERIFIED",
    )
    assert type(built["data_classification"]) is str
    assert built["data_classification"] == "SIMULATED_MARKET_DATA"
    summary = research.registration_summary(
        research.NullExperimentSink(),
        ["SYNTHETIC_OR_UNVERIFIED", enum_classification],
    )
    assert summary["classification"] == "SYNTHETIC_OR_UNVERIFIED"


def test_external_verifier_bypass_cannot_be_injected(tmp_path):
    """A readable token, fabricated evidence and permissive verifier fail."""
    fabricated = research.BoundDatasetEvidence(
        dataset_digest="a" * 64,
        universe_digest="b" * 64,
        calendar_digest="c" * 64,
        source_artifact_id="forged",
        source_artifact_digest="d" * 64,
        parent_artifact_ids=("forged",),
        parent_classifications=("PROVIDER_API_CAPTURE",),
        effective_classification="PROVIDER_API_CAPTURE",
        lineage_digests=tuple(sorted(_LINEAGE.items())),
        trust_roots=(str(tmp_path / "trust"),) * 3,
        manifest_digests=("f" * 64,) * 3,
    )
    assert not hasattr(research_provenance, "_VERIFIER_TOKEN")
    assert not hasattr(fabricated, "verification_token")
    assert not hasattr(fabricated, "trust_root_is_production")
    auth = _authorization(
        provenance.DataClassification.PROVIDER_API_CAPTURE,
        "pytest-forged-1",
    )
    with pytest.raises(TypeError):
        research.FileExperimentSink(
            _registry(tmp_path),
            auth,
            evidence=fabricated,
            approval_verifier=lambda _: True,
        )
    dataset = _synthetic_dataset(
        evidence=fabricated,
        dataset_digest="a" * 64,
        universe_digest="b" * 64,
        calendar_digest="c" * 64,
        **_LINEAGE,
    )
    with pytest.raises(TypeError):
        research.analyze(
            dataset.history,
            ROOT,
            dataset,
            approval_verifier=lambda _: True,
        )
    assert not _registry(tmp_path).exists()

    record = {
        "strategy": "forged",
        "experiment_classification": "REAL_DATA_RESEARCH",
        "dataset_digest": "a" * 64,
        "universe_digest": "b" * 64,
        "calendar_digest": "c" * 64,
        "source_artifact_digest": "d" * 64,
    }
    sink = research.FileExperimentSink(_registry(tmp_path), _authorization())
    with pytest.raises(ValueError) as exc:
        sink.append(record)
    assert str(exc.value) == PRODUCTION_ADMISSION_ERROR
    with pytest.raises(ValueError) as memory_exc:
        research.InMemoryExperimentSink().append(record)
    assert str(memory_exc.value) == PRODUCTION_ADMISSION_ERROR
    assert not _registry(tmp_path).exists()

    memory_sink = research.InMemoryExperimentSink()
    report = research.analyze(
        dataset.history, ROOT, dataset, experiment_sink=memory_sink
    )
    assert len(memory_sink.records()) == 4
    assert all(
        item["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        for item in memory_sink.records()
    )
    assert report["experiment_registration"]["classification"] == (
        "SYNTHETIC_OR_UNVERIFIED"
    )


def test_temporary_trust_root_verification_is_mechanics_only(tmp_path):
    """Real bytes verify and recompute digests, but cannot grant production."""
    fixture = _bound_dataset(tmp_path, lineage=_LINEAGE)
    assert isinstance(fixture.source, research.VerifiedArtifact)
    assert (
        fixture.source.raw_sha256
        == hashlib.sha256(b'{"fixture":"source"}').hexdigest()
    )
    assert fixture.evidence.dataset_digest == research.canonical_digest(
        fixture.dataset.history
    )
    assert fixture.evidence.universe_digest == research.canonical_digest(
        fixture.universe_records
    )
    assert research.is_production_trust_root(fixture.trust_root) is False
    sink = research.InMemoryExperimentSink()
    report = research.analyze(
        fixture.dataset.history,
        ROOT,
        fixture.dataset,
        experiment_sink=sink,
    )
    assert report["experiment_registration"]["classification"] == (
        "SYNTHETIC_OR_UNVERIFIED"
    )
    assert len(sink.records()) == 4
    assert all(
        record["experiment_classification"] == "SYNTHETIC_OR_UNVERIFIED"
        and record["dataset_digest"] == fixture.evidence.dataset_digest
        and record["universe_digest"] == fixture.evidence.universe_digest
        and record["calendar_digest"] == fixture.evidence.calendar_digest
        and record["source_artifact_digest"]
        == fixture.evidence.source_artifact_digest
        and all(record[key] == value for key, value in _LINEAGE.items())
        for record in sink.records()
    )
    errors = research_provenance.admission_errors(
        record=_real_record(fixture.dataset, fixture.evidence),
        evidence=fixture.evidence,
        authorization=_authorization(
            provenance.DataClassification.PROVIDER_API_CAPTURE,
            "pytest-real-1",
        ),
    )
    assert any("external attestation key is unavailable" in e for e in errors)
