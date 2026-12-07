"""Canonical simulation namespace re-exports identical objects across submodules."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from nirnay.research.quantlab.sim import (
    BaselineParams,
    ConservativeMbpModel,
    CostModel,
    EngineConfig,
    ReplaySeeds,
    SimulationEngine,
    default_cost_model,
)
from nirnay.research.quantlab.sim import compare_records as sim_compare_records
from nirnay.research.quantlab.sim import read_record as sim_read_record
from nirnay.research.quantlab.sim.execution import BaselineParams as ExecBaselineParams
from nirnay.research.quantlab.sim.execution import CostModel as ExecCostModel
from nirnay.research.quantlab.sim.execution import default_cost_model as exec_cost
from nirnay.research.quantlab.sim.replay import (
    RunRecord,
    build_record,
    compare_records,
    read_record,
    record_to_dict,
    write_record,
)


def _record(*, latency_seed: int = 3) -> RunRecord:
    config = EngineConfig(
        starting_cash=Decimal("100000"),
        order_latency_ns=1,
        cancel_latency_ns=1,
        max_participation=Decimal("1"),
    )
    params = BaselineParams(
        order_latency_ns=1,
        cancel_latency_ns=1,
        max_participation=Decimal("1"),
        max_book_age_ns=1_000_000_000,
        cost_model=default_cost_model(),
    )
    seeds = ReplaySeeds(1, 2, latency_seed, 4)
    model = ConservativeMbpModel(params)
    result = SimulationEngine(config).run((), models=model, seeds=seeds)
    return build_record(result, engine_config=config, model_config=params.to_dict(), seeds=seeds)


def test_namespace_symbols_are_identical_objects():
    assert compare_records is sim_compare_records
    assert read_record is sim_read_record
    assert BaselineParams is ExecBaselineParams
    assert CostModel is ExecCostModel
    assert exec_cost is default_cost_model


def test_canonical_write_and_read_record_round_trip(tmp_path: Path) -> None:
    """Written canonical records round-trip through the replay reader."""
    record = _record()
    path = write_record(record, tmp_path)
    assert read_record(path) == record


def test_initial_state_hash_commits_to_latency_seed() -> None:
    first = _record(latency_seed=3)
    changed = _record(latency_seed=4)
    assert first.config_hash == changed.config_hash
    assert first.seeds_digest != changed.seeds_digest
    assert first.initial_state_hash != changed.initial_state_hash


def test_record_publication_is_concurrency_safe_and_never_overwrites(tmp_path: Path) -> None:
    record = _record()
    with ThreadPoolExecutor(max_workers=6) as pool:
        paths = list(pool.map(lambda _: write_record(record, tmp_path), range(12)))
    assert set(paths) == {tmp_path / f"{record.record_sha256}.json"}
    assert read_record(paths[0]) == record
    assert list(tmp_path.glob("*.json")) == paths[:1]
    assert not list(tmp_path.glob("*.tmp"))

    collision = replace(record, run_id="different-content-same-claimed-address")
    with pytest.raises(ValueError, match="content address collision"):
        write_record(collision, tmp_path)
    assert read_record(paths[0]) == record


def test_canonical_record_round_trip_and_tampered_fill_digest() -> None:
    """A tampered fill digest fails canonical replay comparison."""
    record = _record()
    assert record_to_dict(record)["schema_version"] == 1
    comparison = compare_records(record, record)
    assert comparison.verified is True
    assert comparison.pnl_basis == "recomputed"
    tampered = replace(record, fills_digest="1" * 64)
    failed = compare_records(record, tampered)
    assert failed.verified is False
    assert failed.verified_equal["fills_digest"] is False


def _availability_window(start=1, end=100):
    from nirnay.research.quantlab.sim import CalendarAdmission

    return CalendarAdmission(
        venue="NSE",
        instrument_id="*",
        session_id="SYNTHETIC-AVAILABILITY-TEST",
        calendar_revision="synthetic-availability-v1",
        source_class="synthetic_test_calendar",
        valid_from_ns=start,
        valid_to_ns=end,
    )


def _availability_run(events, admissions=()):
    from test_sim_core import config, params

    configured = replace(config(), calendar_admissions=admissions)
    model = ConservativeMbpModel(params())
    return SimulationEngine(configured).run(
        tuple(events), models=model, seeds=ReplaySeeds(1, 2, 3, 4)
    )


def test_missing_coverage_never_defaults_open_and_calendar_admits_explicitly():
    from test_sim_core import order_add

    rejected = _availability_run((order_add("missing", 2),))
    assert rejected.emitted[0].report_type == "reject"
    assert "missing_coverage" in rejected.emitted[0].reason
    accepted = _availability_run(
        (order_add("covered", 2),), admissions=(_availability_window(),)
    )
    assert accepted.final_state.orders["covered"].status in {"pending_new", "working"}


def test_expired_status_and_calendar_intervals_fail_closed():
    from test_sim_core import MarketStatus, envelope, order_add

    expired = MarketStatus(
        **envelope("expired-open", 1), status="open", effective_until_ns=3
    )
    result = _availability_run(
        (expired, order_add("after-expiry", 4)),
        admissions=(_availability_window(),),
    )
    assert result.emitted[0].report_type == "reject"
    assert "stale_status" in result.emitted[0].reason
    stale_calendar = _availability_run(
        (order_add("after-calendar", 101),),
        admissions=(_availability_window(),),
    )
    assert "stale_calendar" in stale_calendar.emitted[0].reason


def test_synthetic_open_requires_calendar_but_authoritative_open_is_independent():
    from test_sim_core import MarketStatus, envelope, order_add

    synthetic_open = MarketStatus(
        **envelope("synthetic-open", 1, origin="synthetic"), status="open"
    )
    unverified = _availability_run((synthetic_open, order_add("unverified", 2)))
    assert "unverified_status" in unverified.emitted[0].reason
    covered = _availability_run(
        (synthetic_open, order_add("calendar-covered", 2)),
        admissions=(_availability_window(),),
    )
    assert covered.final_state.orders["calendar-covered"].status in {
        "pending_new",
        "working",
    }
    authoritative_open = MarketStatus(
        **envelope("authoritative-open", 1, origin="sdk_callback"), status="open"
    )
    authoritative = _availability_run(
        (authoritative_open, order_add("authoritative", 2))
    )
    assert authoritative.final_state.orders["authoritative"].status in {
        "pending_new",
        "working",
    }


@pytest.mark.parametrize("status", ["closed", "suspended", "unknown", "halt", "circuit"])
def test_explicit_non_open_statuses_are_distinct_and_non_tradable(status):
    from test_sim_core import MarketStatus, envelope, order_add

    event = MarketStatus(**envelope("status-" + status, 1), status=status)
    result = _availability_run(
        (event, order_add("order-" + status, 2)),
        admissions=(_availability_window(),),
    )
    assert result.emitted[0].report_type == "reject"
    assert status in result.emitted[0].reason


def test_calendar_admissions_are_part_of_replay_identity_and_overlap_is_rejected():
    first = _availability_window()
    second = replace(
        first,
        session_id="SYNTHETIC-AVAILABILITY-TEST-SECOND",
        valid_from_ns=50,
        valid_to_ns=150,
    )
    with pytest.raises(ValueError, match="overlap"):
        _availability_run((), admissions=(first, second))
    from nirnay.research.quantlab.sim import state_hash

    left = _availability_run((), admissions=(first,))
    right = _availability_run((), admissions=(first,))
    assert state_hash(left.final_state) == state_hash(right.final_state)
    changed = _availability_run(
        (), admissions=(replace(first, calendar_revision="changed-revision"),)
    )
    assert state_hash(changed.final_state) != state_hash(left.final_state)
