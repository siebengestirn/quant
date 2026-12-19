"""Corporate action ledger tests using SYNTHETIC events only.

No real announcement, ratio, dividend or price is represented here. Every
value below is a small synthetic fixture created by this test module. Golden
returns are calculated independently from the formulas documented in
``python/src/nirnay/data/corporate_actions.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nirnay.data import corporate_actions as ca

ROOT = Path(__file__).resolve().parent.parent

ID = "SYNTHETIC-CID"
SOURCE = "SYNTHETIC-CORPORATE-ACTION-FIXTURE"
DIGEST = "c" * 64
VERSION = "synthetic-v1"
JAN1 = "2024-01-01"
JAN2 = "2024-01-02"
JAN3 = "2024-01-03"
JAN4 = "2024-01-04"
JAN5 = "2024-01-05"
JAN10 = "2024-01-10"
ANNOUNCED = "2023-12-01T04:00:00Z"
OBSERVED = "2023-12-01T05:00:00Z"
INGESTED = "2023-12-01T06:00:00Z"


def _event(**overrides: object) -> ca.ActionEvent:
    """Build one SYNTHETIC split event with complete provenance."""
    values: dict[str, object] = {
        "corporate_action_id": "SYNTHETIC-ACTION-1",
        "canonical_instrument_id": ID,
        "action_type": ca.SPLIT,
        "announcement_timestamp": ANNOUNCED,
        "record_date": JAN2,
        "ex_date": JAN3,
        "effective_date": JAN3,
        "payment_date": None,
        "ratio": 2.0,
        "cash_amount": None,
        "currency": None,
        "successor_instrument_id": None,
        "source": SOURCE,
        "source_digest": DIGEST,
        "observed_at": OBSERVED,
        "revision": 1,
        "adjustment_version": VERSION,
        "ingested_at": INGESTED,
    }
    values.update(overrides)
    return ca.ActionEvent(**values)


def _dividend(cash: float = 5.0, **overrides: object) -> ca.ActionEvent:
    """Build one SYNTHETIC cash dividend event."""
    values: dict[str, object] = {
        "corporate_action_id": "SYNTHETIC-DIVIDEND",
        "action_type": ca.DIVIDEND,
        "ratio": None,
        "cash_amount": cash,
        "currency": "INR",
        "payment_date": JAN10,
    }
    values.update(overrides)
    return _event(**values)


def _bars() -> tuple[ca.PriceBar, ...]:
    """Return a small SYNTHETIC raw price series."""
    return (
        ca.PriceBar(JAN1, 100.0),
        ca.PriceBar(JAN2, 120.0),
        ca.PriceBar(JAN3, 120.0),
    )


def _series(
    bars: tuple[ca.PriceBar, ...],
    events: tuple[ca.ActionEvent, ...],
    version: str = VERSION,
    **kwargs: object,
) -> ca.AdjustedSeries:
    """Derive a series from a SYNTHETIC ledger."""
    return ca.adjust_series(
        bars, ca.ActionLedger(events), version, ID, **kwargs
    )


@pytest.mark.parametrize("action_type", [ca.DIVIDEND, ca.CASH_DIVIDEND])
def test_dividend_then_split_uses_one_share_basis(action_type: str) -> None:
    """Reproduce PR #77: 5 cash on 100 must be zero return, not +5%."""
    bars = (
        ca.PriceBar(JAN1, 100.0),
        ca.PriceBar(JAN2, 95.0),
        ca.PriceBar(JAN3, 47.5),
    )
    dividend = _dividend(
        cash=5.0, ex_date=JAN2, effective_date=None, action_type=action_type
    )
    split = _event(ex_date=JAN3)
    series = _series(bars, (dividend, split))



    assert [row.adjusted_close for row in series.bars] == [
        pytest.approx(50.0),
        pytest.approx(47.5),
        pytest.approx(47.5),
    ]
    assert series.bars[1].price_return == pytest.approx(-0.05)
    assert series.bars[1].cash_entitlement == pytest.approx(2.5)
    assert series.bars[1].total_return == pytest.approx(0.0)
    assert series.bars[1].total_return != pytest.approx(0.05)
    assert series.bars[2].price_return == pytest.approx(0.0)
    assert series.bars[1].applied_event_ids == ("SYNTHETIC-DIVIDEND",)
    assert series.bars[2].applied_event_ids == ("SYNTHETIC-ACTION-1",)


def test_split_then_dividend_keeps_cash_on_post_split_basis() -> None:
    """A later dividend needs no scaling once prices are post-split."""
    bars = (
        ca.PriceBar(JAN1, 100.0),
        ca.PriceBar(JAN2, 50.0),
        ca.PriceBar(JAN3, 47.5),
    )
    split = _event(ex_date=JAN2, record_date=JAN1)
    dividend = _dividend(cash=2.5, ex_date=JAN3)
    series = _series(bars, (split, dividend))


    assert [row.adjusted_close for row in series.bars] == [
        pytest.approx(50.0),
        pytest.approx(50.0),
        pytest.approx(47.5),
    ]
    assert series.bars[2].price_return == pytest.approx(-0.05)
    assert series.bars[2].cash_entitlement == pytest.approx(2.5)
    assert series.bars[2].total_return == pytest.approx(0.0)


def test_dividend_before_two_splits_scales_cash_fourfold() -> None:
    """Two future 2:1 splits scale both the price and cash by four."""
    bars = (
        ca.PriceBar(JAN1, 80.0),
        ca.PriceBar(JAN2, 76.0),
        ca.PriceBar(JAN3, 38.0),
        ca.PriceBar(JAN4, 19.0),
    )
    dividend = _dividend(cash=4.0, ex_date=JAN2, effective_date=None)
    first = _event(corporate_action_id="SYNTHETIC-SPLIT-1", ex_date=JAN3)
    second = _event(
        corporate_action_id="SYNTHETIC-SPLIT-2",
        ex_date=JAN4,
        effective_date=JAN4,
    )
    series = _series(bars, (dividend, first, second))


    assert [row.adjusted_close for row in series.bars] == [
        pytest.approx(20.0),
        pytest.approx(19.0),
        pytest.approx(19.0),
        pytest.approx(19.0),
    ]
    assert series.bars[1].price_return == pytest.approx(-0.05)
    assert series.bars[1].cash_entitlement == pytest.approx(1.0)
    assert series.bars[1].total_return == pytest.approx(0.0)
    assert series.bars[2].price_return == pytest.approx(0.0)
    assert series.bars[3].price_return == pytest.approx(0.0)


def test_bonus_then_dividend_uses_incremental_bonus_ratio() -> None:
    """A 1:1 bonus gives two shares per held share, factor 1 + ratio."""
    bars = (
        ca.PriceBar(JAN1, 100.0),
        ca.PriceBar(JAN2, 50.0),
        ca.PriceBar(JAN3, 49.0),
    )
    bonus = _event(
        corporate_action_id="SYNTHETIC-BONUS",
        action_type=ca.BONUS,
        ratio=1.0,
        ex_date=JAN2,
    )
    dividend = _dividend(cash=1.0, ex_date=JAN3)
    series = _series(bars, (bonus, dividend))


    assert [row.adjusted_close for row in series.bars] == [
        pytest.approx(50.0),
        pytest.approx(50.0),
        pytest.approx(49.0),
    ]
    assert bonus.ratio_semantics == ca.BONUS_PER_HELD
    assert series.bars[2].price_return == pytest.approx(-0.02)
    assert series.bars[2].cash_entitlement == pytest.approx(1.0)
    assert series.bars[2].total_return == pytest.approx(0.0)


def test_consolidation_back_adjustment_and_cash_basis() -> None:
    """One-for-two consolidation uses old_shares_per_new_share = 2."""
    bars = (
        ca.PriceBar(JAN1, 100.0),
        ca.PriceBar(JAN2, 96.0),
        ca.PriceBar(JAN3, 200.0),
    )
    dividend = _dividend(cash=4.0, ex_date=JAN2, effective_date=None)
    consolidation = _event(
        corporate_action_id="SYNTHETIC-CONSOLIDATION",
        action_type=ca.CONSOLIDATION,
        ratio=2.0,
        ex_date=JAN3,
    )
    series = _series(bars, (dividend, consolidation))



    assert [row.adjusted_close for row in series.bars] == [
        pytest.approx(200.0),
        pytest.approx(192.0),
        pytest.approx(200.0),
    ]
    assert series.bars[1].price_return == pytest.approx(-0.04)
    assert series.bars[1].cash_entitlement == pytest.approx(8.0)
    assert series.bars[1].total_return == pytest.approx(0.0)
    assert consolidation.ratio_semantics == ca.OLD_PER_NEW


def test_split_and_dividend_on_same_ex_date_share_basis() -> None:
    """Same-day events use the previous bar's basis for cash."""
    bars = (
        ca.PriceBar(JAN1, 80.0),
        ca.PriceBar(JAN2, 40.0),
        ca.PriceBar(JAN3, 40.0),
    )
    split = _event(ex_date=JAN2)
    dividend = _dividend(cash=4.0, ex_date=JAN2, effective_date=None)
    series = _series(bars, (split, dividend))


    assert [row.adjusted_close for row in series.bars] == [
        pytest.approx(40.0),
        pytest.approx(40.0),
        pytest.approx(40.0),
    ]
    assert series.bars[1].price_return == pytest.approx(0.0)
    assert series.bars[1].cash_entitlement == pytest.approx(2.0)
    assert series.bars[1].total_return == pytest.approx(0.05)
    assert series.bars[1].applied_event_ids == (
        "SYNTHETIC-ACTION-1",
        "SYNTHETIC-DIVIDEND",
    )


def test_ratio_semantics_are_explicit_and_validated() -> None:
    """Each action type has one declared ratio meaning and its own formula."""
    assert ca.RATIO_SEMANTICS[ca.SPLIT] == ca.NEW_PER_OLD
    assert ca.RATIO_SEMANTICS[ca.BONUS] == ca.BONUS_PER_HELD
    assert ca.RATIO_SEMANTICS[ca.CONSOLIDATION] == ca.OLD_PER_NEW
    assert ca.RATIO_SEMANTICS[ca.DIVIDEND] == ca.CASH_PER_SHARE
    assert ca.RATIO_SEMANTICS[ca.CASH_DIVIDEND] == ca.CASH_PER_SHARE
    assert _event().ratio_semantics == ca.NEW_PER_OLD
    assert _dividend().ratio_semantics == ca.CASH_PER_SHARE


    assert ca.share_factor(_event(ratio=2.0)) == pytest.approx(2.0)
    assert ca.share_factor(_event(action_type=ca.BONUS, ratio=1.0)) == (
        pytest.approx(2.0)
    )
    assert ca.share_factor(
        _event(action_type=ca.CONSOLIDATION, ratio=2.0)
    ) == pytest.approx(0.5)

    errors = ca.validate_event(_event(ratio=1.0))
    assert "split ratio must exceed one" in errors
    errors = ca.validate_event(_event(action_type=ca.CONSOLIDATION, ratio=1.0))
    assert "consolidation ratio must exceed one" in errors
    assert "cash_amount not supported for share action" in ca.validate_event(
        _event(cash_amount=1.0)
    )
    assert "ratio not supported for dividend" in ca.validate_event(
        _dividend(ratio=2.0)
    )
    assert "successor_instrument_id required" in ca.validate_event(
        _event(action_type=ca.MERGER, ratio=3.0)
    )


def test_unsupported_terms_are_ledgered_but_not_applied() -> None:
    """Rights, merger and demerger terms never become price multipliers."""
    bars = (
        ca.PriceBar(JAN1, 100.0),
        ca.PriceBar(JAN2, 50.0),
        ca.PriceBar(JAN3, 49.0),
    )
    rights = _event(
        corporate_action_id="SYNTHETIC-RIGHTS",
        action_type=ca.RIGHTS,
        ratio=2.0,
        ex_date=JAN2,
    )
    merger = _event(
        corporate_action_id="SYNTHETIC-MERGER",
        action_type=ca.MERGER,
        ratio=3.0,
        ex_date=JAN3,
        successor_instrument_id="SYNTHETIC-SUCCESSOR",
    )
    demerger = _event(
        corporate_action_id="SYNTHETIC-DEMERGER",
        action_type=ca.DEMERGER,
        ratio=4.0,
        ex_date=JAN3,
        successor_instrument_id="SYNTHETIC-SUCCESSOR",
    )
    assert ca.validate_event(rights) == ()
    assert ca.validate_event(merger) == ()
    assert ca.validate_event(demerger) == ()
    series = _series(bars, (rights, merger, demerger))

    assert [row.adjusted_close for row in series.bars] == [100.0, 50.0, 49.0]
    assert series.bars[1].price_return == pytest.approx(-0.5)
    assert all(row.applied_event_ids == () for row in series.bars)
    assert series.unapplied_terms == (
        ("SYNTHETIC-DEMERGER", ca.UNAPPLIED_UNSUPPORTED_TERMS),
        ("SYNTHETIC-MERGER", ca.UNAPPLIED_UNSUPPORTED_TERMS),
        ("SYNTHETIC-RIGHTS", ca.UNAPPLIED_UNSUPPORTED_TERMS),
    )
    assert series.unapplied_event_ids == (
        "SYNTHETIC-DEMERGER",
        "SYNTHETIC-MERGER",
        "SYNTHETIC-RIGHTS",
    )
    assert set(series.event_ids) == set(series.unapplied_event_ids)


def test_known_as_of_distinguishes_latest_from_historically_knowable() -> None:
    """A later-ingested correction changes the as-known dataset only."""
    bars = (ca.PriceBar(JAN1, 100.0), ca.PriceBar(JAN2, 95.0))
    original = _dividend(cash=5.0, ex_date=JAN2, effective_date=None)
    original_ledger = ca.ActionLedger((original,))
    first = ca.adjust_series(bars, original_ledger, VERSION, ID)
    revised = ca.revise_event(
        original_ledger,
        "SYNTHETIC-DIVIDEND",
        adjustment_version="synthetic-v2",
        cash_amount=2.0,
        ingested_at="2024-01-05T06:00:00Z",
    )
    latest = ca.adjust_series(bars, revised, "synthetic-v2", ID)
    historical = ca.adjust_series(
        bars, revised, "synthetic-v2", ID, known_as_of="2024-01-03T00:00:00Z"
    )

    assert latest.bars[1].cash_entitlement == pytest.approx(2.0)
    assert latest.bars[1].total_return == pytest.approx(-0.03)
    assert historical.bars[1].cash_entitlement == pytest.approx(5.0)
    assert historical.bars[1].total_return == pytest.approx(0.0)
    assert latest.digest != historical.digest
    assert historical.event_ids == ("SYNTHETIC-DIVIDEND",)
    assert historical.adjustment_version == "synthetic-v2"
    assert ca.adjust_series(bars, revised, VERSION, ID) == first
    assert first.digest == ca.adjust_series(bars, revised, VERSION, ID).digest
    assert historical == ca.adjust_series(
        bars, revised, "synthetic-v2", ID, known_as_of=JAN3
    )


def test_knowledge_gates_use_announcement_observation_and_ingestion() -> None:
    """Every knowledge timestamp must be at or before the cutoff."""
    bars = (ca.PriceBar(JAN1, 100.0), ca.PriceBar(JAN2, 95.0))
    late_ingest = _event(
        corporate_action_id="SYNTHETIC-LATE-INGEST",
        ingested_at="2024-01-05T06:00:00Z",
    )
    ledger = ca.ActionLedger((late_ingest,))
    before = ca.adjust_series(
        bars, ledger, VERSION, ID, known_as_of="2024-01-04T00:00:00Z"
    )
    after = ca.adjust_series(
        bars, ledger, VERSION, ID, known_as_of="2024-01-06T00:00:00Z"
    )
    assert before.event_ids == ()
    assert before.bars[0].adjusted_close == 100.0
    assert after.event_ids == ("SYNTHETIC-LATE-INGEST",)
    assert after.bars[0].adjusted_close == pytest.approx(50.0)

    late_announcement = _event(
        corporate_action_id="SYNTHETIC-LATE-ANNOUNCEMENT",
        announcement_timestamp="2024-01-06T04:00:00Z",
        observed_at="2024-01-06T05:00:00Z",
        ingested_at="2024-01-06T06:00:00Z",
    )
    unseen = ca.adjust_series(
        bars,
        ca.ActionLedger((late_announcement,)),
        VERSION,
        ID,
        known_as_of="2024-01-05T00:00:00Z",
    )
    assert unseen.event_ids == ()
    with pytest.raises(ValueError, match="invalid known_as_of"):
        ca.adjust_series(
            bars, ledger, VERSION, ID, known_as_of="not-a-timestamp"
        )


def test_dates_are_validated_per_action_not_by_one_chain() -> None:
    """T+1 conventions and action-specific missingness are supported."""
    t_plus_one = _event(record_date=JAN4, ex_date=JAN3, effective_date=JAN3)
    assert ca.validate_event(t_plus_one) == ()



    unusual_dividend = _dividend(
        record_date=JAN4, ex_date=JAN3, effective_date=JAN1
    )
    assert ca.validate_event(unusual_dividend) == ()
    assert ca.validate_event(_dividend(ex_date=None, effective_date=None)) == ()
    missing_rights = _event(
        action_type=ca.RIGHTS,
        ratio=None,
        ex_date=None,
        record_date=None,
        effective_date=None,
    )
    assert ca.validate_event(missing_rights) == ()

    assert "payment_date must not precede ex_date" in ca.validate_event(
        _dividend(ex_date=JAN3, payment_date=JAN2)
    )
    assert "payment_date not supported for share action" in ca.validate_event(
        _event(payment_date=JAN10)
    )
    assert "effective_date required for share action" in ca.validate_event(
        _event(effective_date=None)
    )
    assert "effective_date required for status action" in ca.validate_event(
        _event(
            action_type=ca.DELISTING,
            ex_date=None,
            effective_date=None,
            ratio=None,
        )
    )
    assert "invalid ex_date" in ca.validate_event(
        _dividend(ex_date="2024-02-30")
    )


def test_append_only_versions_and_deterministic_rebuild() -> None:
    """Corrections append new versions; old datasets rebuild identically."""
    original = ca.ActionLedger((_event(),))
    appended = original.append(_event(corporate_action_id="SYNTHETIC-2"))
    assert len(original.events) == 1
    assert len(appended.events) == 2
    assert original.digest != appended.digest

    revised = ca.revise_event(
        original,
        "SYNTHETIC-ACTION-1",
        adjustment_version="synthetic-v2",
        ratio=3.0,
    )
    assert len(revised.events) == 2
    assert revised.events[0] == original.events[0]
    assert revised.events[1].revision == 2
    assert revised.versions(ID) == (VERSION, "synthetic-v2")
    first = ca.adjust_series(_bars(), original, VERSION, ID)
    old_again = ca.adjust_series(_bars(), revised, VERSION, ID)
    corrected = ca.adjust_series(_bars(), revised, "synthetic-v2", ID)
    assert first == old_again
    assert first.digest == old_again.digest
    assert corrected.bars[0].adjusted_close == pytest.approx(100.0 / 3)
    with pytest.raises(ValueError, match="duplicate event revision"):
        ca.ActionLedger((_event(), _event()))
    with pytest.raises(ValueError, match="unknown corporate_action_id"):
        ca.revise_event(original, "SYNTHETIC-UNKNOWN")
    with pytest.raises(ValueError, match="unrevisable fields: revision"):
        ca.revise_event(original, "SYNTHETIC-ACTION-1", revision=3)


def test_all_action_types_and_mapping_round_trip_validate() -> None:
    """Every supported action has a valid, provenanced synthetic form."""
    events = [
        _event(action_type=item, ratio=2.0)
        for item in (ca.SPLIT, ca.BONUS, ca.CONSOLIDATION)
    ]
    events.append(_event(action_type=ca.RIGHTS, ratio=2.0))
    events.extend(
        _event(
            action_type=item,
            ratio=2.0,
            successor_instrument_id="SYNTHETIC-SUCCESSOR",
        )
        for item in (ca.MERGER, ca.DEMERGER)
    )
    events.append(_dividend())
    events.append(_dividend(action_type=ca.CASH_DIVIDEND))
    events.append(
        _event(
            action_type=ca.DELISTING,
            ex_date=None,
            ratio=None,
            payment_date=None,
        )
    )
    events.append(
        _event(
            action_type=ca.RELISTING,
            ex_date=None,
            ratio=None,
            payment_date=None,
        )
    )
    distinct = tuple(
        item._replace(corporate_action_id=f"SYNTHETIC-ACTION-{index}")
        for index, item in enumerate(events, start=1)
    )
    assert len(distinct) == 10
    assert all(ca.validate_event(item) == () for item in distinct)
    assert ca.validate_ledger(distinct) == ()
    assert ca.ActionLedger(distinct).digest == ca.ledger_digest(distinct)

    data = ca.event_payload(_dividend())
    assert data["ingested_at"] == INGESTED
    assert ca.event_from_mapping(data) == _dividend()
    assert ca.validate_event(ca.event_from_mapping(data)) == ()


def test_missingness_and_duplicate_versions_fail_closed() -> None:
    """Unknown closes, undated events and duplicate actions are explicit."""
    bars = (ca.PriceBar(JAN1, None), ca.PriceBar(JAN2, 120.0))
    undated = _event(ex_date=None)
    series = _series(bars, (undated,))
    assert series.bars[0].adjusted_close is None
    assert series.bars[0].price_return is None
    assert series.bars[1].price_return is None
    assert series.unapplied_terms == (
        ("SYNTHETIC-ACTION-1", ca.UNAPPLIED_MISSING_EX_DATE),
    )

    invalid = _dividend(cash=None)
    assert any(
        "cash_amount required" in item for item in ca.validate_event(invalid)
    )
    with pytest.raises(ValueError, match="cash_amount required"):
        ca.ActionLedger((invalid,))
    with pytest.raises(ValueError, match="duplicate action in one adjustment"):
        _series(
            _bars(),
            (_event(), _event(revision=2)),
        )


def test_load_ledger_round_trip_and_rejections(tmp_path):
    path = tmp_path / "ledger.json"
    event = _event()
    path.write_text(
        __import__("json").dumps({"events": [event._asdict()]}), encoding="utf-8"
    )
    loaded = ca.load_ledger(path)
    assert loaded.events == (event,)
    bad = tmp_path / "bad-ledger.json"
    bad.write_text(__import__("json").dumps({"events": [], "extra": 1}), encoding="utf-8")
    with pytest.raises(ValueError, match="exactly events"):
        ca.load_ledger(bad)
    with pytest.raises(ValueError, match="missing or redirected"):
        ca.load_ledger(tmp_path / "absent.json")


def test_row_adapters_apply_adjusted_close():
    rows = [
        {"date": JAN1, "close": 100.0},
        {"session_date": JAN2, "close": 120.0},
        {"market_date": JAN3, "close": 120.0},
    ]
    bars = ca.price_bars_from_rows(rows)
    assert bars == (
        ca.PriceBar(JAN1, 100.0),
        ca.PriceBar(JAN2, 120.0),
        ca.PriceBar(JAN3, 120.0),
    )
    with pytest.raises(ValueError, match="requires close"):
        ca.price_bars_from_rows([{"date": JAN1}])
    with pytest.raises(ValueError, match="duplicate"):
        ca.price_bars_from_rows([{"date": JAN1, "close": 1.0}, {"date": JAN1, "close": 2.0}])
    ledger = ca.ActionLedger([_event(), _event(corporate_action_id="SYNTHETIC-RIGHTS", action_type=ca.RIGHTS, ratio=None)])
    series = ca.adjust_series(bars, ledger, VERSION, ID)
    assert series.unapplied_terms
    with pytest.raises(ValueError, match="unapplied corporate-action terms"):
        ca.apply_adjusted_close(rows, series)
    lenient = ca.apply_adjusted_close(rows, series, require_fully_applied=False)
    assert [row["adjusted_close"] for row in lenient] == [50.0, 60.0, 120.0]
    split_only = ca.adjust_series(bars, ca.ActionLedger([_event()]), VERSION, ID)
    adjusted = ca.apply_adjusted_close(rows, split_only)
    assert [row["adjusted_close"] for row in adjusted] == [50.0, 60.0, 120.0]
    assert [row["close"] for row in adjusted] == [100.0, 120.0, 120.0]


def test_legacy_history_wiring_applies_adjusted_close(tmp_path):
    from nirnay.research.legacy_dataset import (
        canonical_digest,
        load_history_validated,
    )

    history_dir = tmp_path / "history"
    history_dir.mkdir()
    (history_dir / "AAA.csv").write_text(
        "date,open,high,low,close,volume\n"
        f"{JAN1},100,100,100,100,1000\n"
        f"{JAN2},120,120,120,120,1000\n"
        f"{JAN3},120,120,120,120,1000\n",
        encoding="utf-8",
    )
    ledger = ca.ActionLedger([_event(canonical_instrument_id="AAA")])
    dataset = load_history_validated(
        history_dir,
        manifest=False,
        diagnostic=True,
        corporate_action_ledger=ledger,
        adjustment_version=VERSION,
    )
    rows = dataset.history["AAA"]
    assert [row["close"] for row in rows] == [100.0, 120.0, 120.0]
    assert [row["adjusted_close"] for row in rows] == [50.0, 60.0, 120.0]
    assert dataset.corporate_actions.startswith(f"{VERSION}:")
    assert dataset.corporate_action_digest != "UNKNOWN"
    assert len(dataset.corporate_action_digest) == 64
    series = ca.adjust_series(
        ca.price_bars_from_rows(rows), ledger, VERSION, "AAA"
    )
    assert dataset.corporate_action_digest == canonical_digest({"AAA": series.digest})

    rights = ca.ActionLedger(
        [
            _event(
                canonical_instrument_id="AAA",
                corporate_action_id="SYNTHETIC-RIGHTS-One",
                action_type=ca.RIGHTS,
                ratio=None,
            )
        ]
    )
    blocked = load_history_validated(
        history_dir,
        manifest=False,
        diagnostic=True,
        corporate_action_ledger=rights,
        adjustment_version=VERSION,
    )
    assert blocked.corporate_actions == "NOT INCORPORATED"
    assert any(
        "corporate-action adjustment refused" in error
        for error in blocked.status_errors
    )
    assert all("adjusted_close" not in row for row in blocked.history["AAA"])


def test_reconcile_action_sources_compares_terms_not_provenance() -> None:
    authoritative = (
        _event(source="SYNTHETIC-NSE-CAPTURE", source_digest="a" * 64),
    )
    candidate = (
        _event(source="SYNTHETIC-INTERNAL-LEDGER", source_digest="b" * 64),
    )
    report = ca.reconcile_action_sources(authoritative, candidate)
    assert report.status == "PASS"
    assert report.as_of is None
    assert report.missing_action_ids == ()
    assert report.unexpected_action_ids == ()
    assert report.conflicts == ()
    assert len(report.report_digest) == 64
    again = ca.reconcile_action_sources(authoritative, candidate)
    assert again == report
    strict = ca.reconcile_action_sources(
        authoritative, candidate, include_provenance=True
    )
    assert strict.status == "FAIL"
    assert strict.conflicts == (
        ("SYNTHETIC-ACTION-1", "source"),
        ("SYNTHETIC-ACTION-1", "source_digest"),
    )
    payload = report.to_dict()
    assert payload["status"] == "PASS"
    assert "report_digest" not in payload


def test_reconcile_action_sources_fails_on_missing_or_unexpected() -> None:
    split = _event()
    extra = _dividend(corporate_action_id="SYNTHETIC-ACTION-2")
    missing = ca.reconcile_action_sources((split,), ())
    assert missing.status == "FAIL"
    assert missing.missing_action_ids == ("SYNTHETIC-ACTION-1",)
    assert missing.unexpected_action_ids == ()
    unexpected = ca.reconcile_action_sources((split,), (split, extra))
    assert unexpected.status == "FAIL"
    assert unexpected.missing_action_ids == ()
    assert unexpected.unexpected_action_ids == ("SYNTHETIC-ACTION-2",)


def test_reconcile_action_sources_fails_on_economic_conflict() -> None:
    authoritative = (_event(),)
    candidate = (_event(ratio=3.0, adjustment_version="synthetic-v2"),)
    report = ca.reconcile_action_sources(authoritative, candidate)
    assert report.status == "FAIL"
    assert report.conflicts == (("SYNTHETIC-ACTION-1", "ratio"),)
    assert report.authoritative_ledger_digest != (
        report.candidate_ledger_digest
    )


def test_reconcile_action_sources_honours_knowledge_cutoff() -> None:
    revision_one = _event()
    revision_two = _event(
        ratio=3.0,
        revision=2,
        adjustment_version="synthetic-v2",
        observed_at="2023-12-02T05:00:00Z",
        ingested_at="2023-12-02T06:00:00Z",
    )
    authoritative = (revision_one, revision_two)
    before = "2023-12-02T00:00:00Z"
    candidate_stale = (revision_one,)
    matched = ca.reconcile_action_sources(
        authoritative, candidate_stale, as_of=before
    )
    assert matched.status == "PASS"
    assert matched.as_of == before
    current = ca.reconcile_action_sources(authoritative, candidate_stale)
    assert current.status == "FAIL"
    assert current.conflicts == (("SYNTHETIC-ACTION-1", "ratio"),)
    current_candidate = ca.reconcile_action_sources(
        authoritative, (revision_two,)
    )
    assert current_candidate.status == "PASS"
    assert current_candidate.conflicts == ()
    with pytest.raises(ValueError, match="invalid as_of"):
        ca.reconcile_action_sources(
            authoritative, candidate_stale, as_of="not-a-date"
        )


def test_reconcile_action_sources_rejects_invalid_ledgers() -> None:
    with pytest.raises(ValueError, match="authoritative|invalid"):
        ca.reconcile_action_sources((_event(action_type="BOGUS"),), (_event(),))
    duplicate = (_event(), _event(source="SYNTHETIC-OTHER"))
    with pytest.raises(ValueError, match="duplicate event revision"):
        ca.reconcile_action_sources((_event(),), duplicate)


def test_verify_adjusted_series_detects_any_change() -> None:
    bars = _bars()
    ledger = ca.ActionLedger((_event(),))
    series = ca.adjust_series(bars, ledger, VERSION, ID)
    matched, digest = ca.verify_adjusted_series(
        bars, series, ledger, ID
    )
    assert matched is True
    assert digest == series.digest
    tampered = series._replace(digest="0" * 64)
    matched, recomputed = ca.verify_adjusted_series(
        bars, tampered, ledger, ID
    )
    assert matched is False
    assert recomputed == series.digest
    different_bars = (ca.PriceBar(JAN1, 100.0), ca.PriceBar(JAN2, 121.0))
    matched, _ = ca.verify_adjusted_series(
        different_bars, series, ledger, ID
    )
    assert matched is False
    with pytest.raises(ValueError, match="invalid known_as_of"):
        ca.verify_adjusted_series(
            bars, series, ledger, ID, known_as_of="not-a-date"
        )
