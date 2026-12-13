"""Daily candle reconciliation and evidence supersession tests."""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal

import pytest

from nirnay.contracts.provider_evidence import ProviderEvidenceEntry
from nirnay.data.capture_reconciliation import superseding_entry
from nirnay.research.reconcile import DailyCandle, reconcile_daily_candles

D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)
D3 = date(2026, 1, 7)


def _candle(day: date, close: str, volume: str | None = "1000") -> DailyCandle:
    return DailyCandle(
        session_date=day,
        open=Decimal("100"),
        high=Decimal(max("110", close, key=Decimal)),
        low=Decimal("95"),
        close=Decimal(close),
        volume=Decimal(volume) if volume is not None else None,
    )


def _entry(**changes) -> ProviderEvidenceEntry:
    values = {
        "provider_or_exchange": "SYNTHETIC-EXCHANGE",
        "source_url": "https://example.invalid/feed.json",
        "source_reference": "synthetic-feed-2026-01-05",
        "data_classification": "EXCHANGE_OFFICIAL_CAPTURE",
        "capture_timestamp_utc": "2026-01-05T09:00:00Z",
        "market_date": "2026-01-05",
        "entitlement_ref": "ENTITLEMENT-1",
        "licensing_and_retention_status": "RETAIN_OK",
        "raw_sha256": hashlib.sha256(b"raw").hexdigest(),
        "decoded_sha256": hashlib.sha256(b"decoded").hexdigest(),
        "schema_version": "synthetic-v1",
        "fetcher_commit": "f" * 64,
        "original_bytes": 3,
        "decoded_bytes": 7,
        "validation_status": "VERIFIED",
        "reconciliation_status": "NOT_RUN",
        "reconciliation_report_digest": "UNKNOWN",
        "parent_artifact_digests": (),
        "revision": 1,
        "supersedes": None,
    }
    values.update(changes)
    return ProviderEvidenceEntry(**values)


def test_identical_candles_pass_with_deterministic_digest():
    rows = [_candle(D1, "105"), _candle(D2, "106")]
    report = reconcile_daily_candles(
        rows,
        list(rows),
        expected_sessions=[D1, D2],
        price_tolerance_bps=Decimal("5"),
        entry_id="entry-1",
    )
    assert report.status == "PASS"
    assert report.matched_sessions == 2
    assert report.report_digest == reconcile_daily_candles(
        rows,
        list(rows),
        expected_sessions=[D1, D2],
        price_tolerance_bps=Decimal("5"),
        entry_id="entry-1",
    ).report_digest
    changed = reconcile_daily_candles(
        rows,
        [_candle(D1, "105"), _candle(D2, "106.01")],
        expected_sessions=[D1, D2],
        price_tolerance_bps=Decimal("0"),
        entry_id="entry-1",
    )
    assert changed.report_digest != report.report_digest


def test_missing_extra_and_divergent_sessions_fail():
    primary = [_candle(D1, "105"), _candle(D2, "106")]
    secondary = [_candle(D1, "105")]
    missing = reconcile_daily_candles(
        primary,
        secondary,
        expected_sessions=[D1, D2],
        price_tolerance_bps=Decimal("5"),
        entry_id="entry-1",
    )
    assert missing.status == "FAIL"
    assert missing.missing_secondary == (D2,)
    divergent = reconcile_daily_candles(
        primary,
        [_candle(D1, "105"), _candle(D2, "109")],
        expected_sessions=[D1, D2],
        price_tolerance_bps=Decimal("5"),
        entry_id="entry-1",
    )
    assert divergent.status == "FAIL"
    assert [item.field for item in divergent.divergences] == ["close"]
    extra = reconcile_daily_candles(
        primary + [_candle(D3, "107")],
        primary,
        expected_sessions=[D1, D2],
        price_tolerance_bps=Decimal("5"),
        entry_id="entry-1",
    )
    assert extra.status == "FAIL"
    assert extra.extra_primary == (D3,)


def test_volume_tolerance_and_duplicate_guards():
    rows = [_candle(D1, "105", "1000")]
    drifted = [_candle(D1, "105", "1500")]
    without_tolerance = reconcile_daily_candles(
        rows,
        drifted,
        expected_sessions=[D1],
        price_tolerance_bps=Decimal("5"),
        entry_id="entry-1",
    )
    assert without_tolerance.status == "PASS"
    with_tolerance = reconcile_daily_candles(
        rows,
        drifted,
        expected_sessions=[D1],
        price_tolerance_bps=Decimal("5"),
        volume_tolerance=Decimal("100"),
        entry_id="entry-1",
    )
    assert with_tolerance.status == "FAIL"
    assert with_tolerance.divergences[0].field == "volume"
    with pytest.raises(ValueError, match="duplicate primary"):
        reconcile_daily_candles(
            rows + rows,
            rows,
            expected_sessions=[D1],
            price_tolerance_bps=Decimal("5"),
            entry_id="entry-1",
        )


def test_daily_report_supersedes_evidence_entry():
    entry = _entry()
    rows = [_candle(D1, "105")]
    report = reconcile_daily_candles(
        rows,
        list(rows),
        expected_sessions=[D1],
        price_tolerance_bps=Decimal("5"),
        entry_id=entry.entry_id,
    )
    assert report.status == "PASS"
    successor = superseding_entry(
        entry, report, capture_timestamp_utc="2026-01-06T09:00:00Z"
    )
    assert successor.revision == 2
    assert successor.reconciliation_status == "PASS"
    assert successor.reconciliation_report_digest == report.report_digest
    assert successor.qualified() is True
    mismatched = reconcile_daily_candles(
        rows,
        list(rows),
        expected_sessions=[D1],
        price_tolerance_bps=Decimal("5"),
        entry_id="other-entry",
    )
    with pytest.raises(ValueError, match="different evidence entry"):
        superseding_entry(
            entry, mismatched, capture_timestamp_utc="2026-01-06T09:00:00Z"
        )
