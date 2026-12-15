import base64
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from test_dataset_admission import _dimensions, _record
from test_instrument_identity import registry_fixture, replace_revision

from nirnay.contracts.provider_evidence import ProviderEvidenceEntry
from nirnay.data.corporate_actions import (
    ActionEvent,
    event_payload,
    load_ledger,
)
from nirnay.data.dataset_identity import (
    DatasetIdentityEvidence,
    _v2_digest,
    read_identity_sidecar_v2,
)
from nirnay.data.exchange_calendar import (
    SCHEMA_VERSION,
    CalendarDocument,
    CalendarSession,
    document_digest,
    document_fields,
    session_digest,
)
from nirnay.data.provider_evidence import ProviderEvidenceLedger
from nirnay.identity.identity import canonical_json, resolve_provider_instrument
from nirnay.research.cli import main as cli_main
from nirnay.research.coordinated_pit import (
    CoordinatedPITReference,
    CoordinatedPITSnapshot,
    _model_dict,
    read_coordinated_snapshot,
)
from nirnay.research.dataset_admission import (
    DatasetAdmissionError,
    _verify_universe_row,
    admit_published_dataset,
)
from nirnay.research.experiments.reproducibility import bind_published_dataset
from nirnay.research.market import BookLevel, MarketEvent, canonical_bytes
from nirnay.research.point_in_time import (
    CorporateAction,
    PITDatasetBuilder,
    PITListing,
    PITReferenceData,
    PITUniverseMembership,
    _utc_date,
    verify_published_dataset,
    write_dataset,
)
from nirnay.research.providers import FyersV3Normalizer, UpstoxV3Normalizer
from nirnay.research.reconcile import reconcile_pair


class ProviderTests(unittest.TestCase):
    def test_upstox_normalizes_market_ff_and_keeps_timestamp_semantics(self):
        msg = {
            "type": "live_feed",
            "currentTs": "1794372000000",
            "feeds": {
                "NSE_EQ|INE002A01018": {
                    "fullFeed": {
                        "marketFF": {
                            "ltpc": {"ltp": 600.5, "ltt": "1794371999000", "ltq": "4", "cp": 590},
                            "marketLevel": {
                                "bidAskQuote": [
                                    {"bidP": 600.4, "bidQ": "20", "askP": 600.6, "askQ": "30"},
                                    {"bidP": 600.3, "bidQ": "50", "askP": 600.7, "askQ": "40"},
                                ]
                            },
                            "vtt": "12345",
                        }
                    }
                }
            },
        }
        events = UpstoxV3Normalizer({"NSE_EQ|INE002A01018": "in.ine002a01018"}).normalize(
            msg, received_utc_ns=1794372000000000000, local_sequence=4
        )
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.instrument_id, "in.ine002a01018")
        self.assertEqual(event.bids[0].price, Decimal("600.4"))
        self.assertEqual(event.asks[0].quantity, 30)
        self.assertEqual(event.source_timestamp_ns, 1794372000000000000)
        self.assertEqual(
            event.source_timestamp_semantics, "upstox_currentTs_feed_envelope_epoch_ms"
        )
        self.assertEqual(event.last_trade_time_ns, 1794371999000000000)
        self.assertEqual(event.last_trade_time_semantics, "upstox_ltpc_ltt_epoch_ms")

    def test_fyers_symbol_and_depth_are_distinct_shapes(self):
        normalizer = FyersV3Normalizer({"NSE:SBIN-EQ": "in.sbin"})
        quote = normalizer.normalize(
            {
                "type": "sf",
                "symbol": "NSE:SBIN-EQ",
                "ltp": 100.2,
                "exch_feed_time": 1794371999,
                "last_traded_time": 1794371998,
                "bid_price": 100.15,
                "bid_size": 10,
                "ask_price": 100.25,
                "ask_size": 15,
                "last_traded_qty": 2,
                "vol_traded_today": 1000,
            },
            received_utc_ns=1794372000000000000,
            local_sequence=5,
        )
        depth = normalizer.normalize(
            {
                "type": "dp",
                "symbol": "NSE:SBIN-EQ",
                "bid_price1": 100.15,
                "bid_size1": 10,
                "bid_order1": 2,
                "ask_price1": 100.25,
                "ask_size1": 15,
                "ask_order1": 3,
            },
            received_utc_ns=1794372000000000000,
            local_sequence=6,
        )
        self.assertEqual(quote.event_kind, "quote")
        self.assertEqual(depth.event_kind, "depth")
        self.assertEqual(depth.bids[0].order_count, 2)
        self.assertIsNone(
            depth.source_timestamp_ns
        )
        self.assertIsNone(normalizer.normalize({"type": "cn"}, received_utc_ns=1))

    def test_upstox_emits_new_last_trade_observation_not_on_repeated_snapshot(self):
        normalizer = UpstoxV3Normalizer({"NSE_EQ|X": "in.x"})

        def payload(ts, qty, volume):
            market = {
                "ltpc": {"ltp": "100.25", "ltt": str(ts), "ltq": str(qty)},
                "marketLevel": {
                    "bidAskQuote": [{"bidP": "100.2", "bidQ": "10", "askP": "100.3", "askQ": "10"}]
                },
                "vtt": str(volume),
            }
            return {
                "currentTs": str(ts + 1),
                "feeds": {"NSE_EQ|X": {"fullFeed": {"marketFF": market}}},
            }

        first = normalizer.normalize(
            payload(1794371999000, 2, 100), received_utc_ns=1794372000000000000
        )
        repeated = normalizer.normalize(
            payload(1794371999000, 2, 100), received_utc_ns=1794372001000000000
        )
        advanced = normalizer.normalize(
            payload(1794372000000, 3, 103), received_utc_ns=1794372002000000000
        )
        self.assertEqual([x.event_kind for x in first], ["depth"])
        self.assertEqual([x.event_kind for x in repeated], ["depth"])
        self.assertEqual([x.event_kind for x in advanced], ["depth", "last_trade_observation"])
        self.assertIsNone(advanced[-1].aggressor_side)
        self.assertIn("aggressor_side_unknown", advanced[-1].quality_flags)

    def test_fyers_emits_trade_only_after_last_trade_tuple_advances(self):
        normalizer = FyersV3Normalizer({"NSE:SBIN-EQ": "in.sbin"})
        base = {
            "type": "sf",
            "symbol": "NSE:SBIN-EQ",
            "ltp": 100.2,
            "exch_feed_time": 1794371999,
            "last_traded_time": 1794371998,
            "bid_price": 100.15,
            "bid_size": 10,
            "ask_price": 100.25,
            "ask_size": 15,
            "last_traded_qty": 2,
            "vol_traded_today": 1000,
        }
        first = normalizer.normalize_observations(base, received_utc_ns=1794372000000000000)
        repeated = normalizer.normalize_observations(base, received_utc_ns=1794372001000000000)
        advanced = dict(
            base,
            exch_feed_time=1794372000,
            last_traded_time=1794371999,
            vol_traded_today=1002,
            last_traded_qty=2,
        )
        third = normalizer.normalize_observations(advanced, received_utc_ns=1794372002000000000)
        self.assertEqual([x.event_kind for x in first], ["quote"])
        self.assertEqual([x.event_kind for x in repeated], ["quote"])
        self.assertEqual([x.event_kind for x in third], ["quote", "last_trade_observation"])

    def test_upstox_timestamp_regression_does_not_rewind_trade_deduplication(self):
        normalizer = UpstoxV3Normalizer({"NSE_EQ|X": "in.x"})

        def payload(ts, volume):
            return {
                "currentTs": str(ts + 1),
                "feeds": {
                    "NSE_EQ|X": {
                        "fullFeed": {
                            "marketFF": {
                                "ltpc": {"ltp": "100", "ltt": str(ts), "ltq": "2"},
                                "marketLevel": {
                                    "bidAskQuote": [
                                        {
                                            "bidP": "99.9",
                                            "bidQ": "10",
                                            "askP": "100.1",
                                            "askQ": "10",
                                        }
                                    ]
                                },
                                "vtt": str(volume),
                            }
                        }
                    }
                },
            }

        first = normalizer.normalize(payload(1000, 100), received_utc_ns=2_000_000_000)
        regressed = normalizer.normalize(payload(900, 90), received_utc_ns=2_100_000_000)
        recovered = normalizer.normalize(payload(1100, 110), received_utc_ns=2_200_000_000)
        self.assertNotIn("last_trade_observation", [x.event_kind for x in first])
        self.assertIn("trade_timestamp_regression", regressed[0].quality_flags)
        self.assertEqual([x.event_kind for x in recovered], ["depth", "last_trade_observation"])

    def test_fyers_timestamp_regression_does_not_rewind_trade_deduplication(self):
        normalizer = FyersV3Normalizer({"NSE:SBIN-EQ": "in.sbin"})

        def payload(ts, volume):
            return {
                "type": "sf",
                "symbol": "NSE:SBIN-EQ",
                "ltp": 100,
                "exch_feed_time": ts + 1,
                "last_traded_time": ts,
                "bid_price": 99.9,
                "bid_size": 10,
                "ask_price": 100.1,
                "ask_size": 10,
                "last_traded_qty": 2,
                "vol_traded_today": volume,
            }

        first = normalizer.normalize_observations(payload(1000, 100), received_utc_ns=2_000_000_000)
        regressed = normalizer.normalize_observations(
            payload(900, 90), received_utc_ns=2_100_000_000
        )
        recovered = normalizer.normalize_observations(
            payload(1100, 110), received_utc_ns=2_200_000_000
        )
        self.assertEqual([x.event_kind for x in first], ["quote"])
        self.assertIn("trade_timestamp_regression", regressed[0].quality_flags)
        self.assertEqual([x.event_kind for x in recovered], ["quote", "last_trade_observation"])

    def test_inferred_last_trade_observation_is_not_a_confirmed_print(self):
        normalizer = FyersV3Normalizer({"NSE:SBIN-EQ": "in.sbin"})
        base = {
            "type": "sf",
            "symbol": "NSE:SBIN-EQ",
            "ltp": 100.2,
            "exch_feed_time": 1794371999,
            "last_traded_time": 1794371998,
            "bid_price": 100.15,
            "bid_size": 10,
            "ask_price": 100.25,
            "ask_size": 15,
            "last_traded_qty": 2,
            "vol_traded_today": 1000,
        }
        normalizer.normalize_observations(base, received_utc_ns=1794372000000000000)
        advanced = dict(
            base, exch_feed_time=1794372000, last_traded_time=1794371999, vol_traded_today=1002
        )
        events = normalizer.normalize_observations(advanced, received_utc_ns=1794372001000000000)
        observation = next(x for x in events if x.event_kind == "last_trade_observation")
        self.assertIn("not_a_confirmed_trade_print", observation.quality_flags)
        self.assertIsNone(observation.aggressor_side)

    def test_reconcile_latest_ignores_last_trade_observations(self):
        from nirnay.research.reconcile import reconcile_latest

        up = MarketEvent(
            1,
            "up-book",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            "quote",
            100,
            None,
            2,
            None,
            None,
            90,
            "last_trade",
            Decimal("100"),
            1,
            None,
            None,
            (BookLevel(Decimal("99.9"), 10),),
            (BookLevel(Decimal("100.1"), 10),),
            "a" * 64,
        )
        fy = MarketEvent(
            1,
            "fy-book",
            "fyers",
            "NSE:X-EQ",
            "in.x",
            "NSE",
            "quote",
            100,
            None,
            2,
            None,
            None,
            90,
            "last_trade",
            Decimal("100"),
            1,
            None,
            None,
            (BookLevel(Decimal("99.9"), 10),),
            (BookLevel(Decimal("100.1"), 10),),
            "b" * 64,
        )
        inferred = MarketEvent(
            1,
            "fy-ltp",
            "fyers",
            "NSE:X-EQ",
            "in.x",
            "NSE",
            "last_trade_observation",
            101,
            None,
            3,
            None,
            None,
            91,
            "last_trade",
            Decimal("101"),
            1,
            None,
            None,
            (),
            (),
            "c" * 64,
            ("not_a_confirmed_trade_print",),
        )
        result = reconcile_latest([up, fy, inferred], now_ns=110)
        self.assertEqual(result[0].status, "consistent_within_tolerance")

    def test_cross_feed_reconciliation_requires_comparable_trade_timestamps(self):
        up = MarketEvent(
            1,
            "u",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            "quote",
            1_000_000_000,
            None,
            1,
            None,
            None,
            900_000_000,
            "last_trade",
            Decimal("100"),
            1,
            None,
            None,
            (BookLevel(Decimal("99.9"), 10),),
            (BookLevel(Decimal("100.1"), 10),),
            "a" * 64,
        )
        fy = MarketEvent(
            1,
            "f",
            "fyers",
            "NSE:X-EQ",
            "in.x",
            "NSE",
            "quote",
            1_100_000_000,
            None,
            1,
            None,
            None,
            910_000_000,
            "last_trade",
            Decimal("100"),
            1,
            None,
            None,
            (BookLevel(Decimal("99.9"), 10),),
            (BookLevel(Decimal("100.1"), 10),),
            "b" * 64,
        )
        result = reconcile_pair(up, fy, now_ns=1_200_000_000)
        self.assertEqual(result.status, "consistent_within_tolerance")
        self.assertEqual(result.price_difference_bps, 0)


class PointInTimeTests(unittest.TestCase):
    def _event(self):
        return MarketEvent(
            1,
            "u1",
            "upstox",
            "NSE_EQ|X",
            None,
            "NSE",
            "quote",
            1794372000000000000,
            None,
            1,
            None,
            None,
            1794371999000000000,
            "last_trade",
            Decimal("100"),
            1,
            None,
            None,
            (BookLevel(Decimal("99.9"), 10),),
            (BookLevel(Decimal("100.1"), 10),),
            "c" * 64,
        )

    def test_dataset_uses_provider_observation_date_not_late_receive_date(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        ist = ZoneInfo("Asia/Kolkata")
        receive_ns = int(datetime(2026, 11, 13, 0, 2, tzinfo=ist).timestamp() * 1_000_000_000)
        source_ns = int(
            datetime(2026, 11, 12, 15, 0, tzinfo=ZoneInfo("UTC")).timestamp() * 1_000_000_000
        )
        event = MarketEvent(
            1,
            "late",
            "upstox",
            "NSE_EQ|X",
            None,
            "NSE",
            "quote",
            receive_ns,
            None,
            1,
            source_ns,
            "provider_feed_timestamp",
            None,
            None,
            Decimal("100"),
            1,
            None,
            None,
            (),
            (),
            "c" * 64,
            (),
            "f" * 64,
        )
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 12),
            date(2026, 11, 12),
            receive_ns - 1,
            "nse-master",
            "d" * 64,
        )
        rows, manifest = PITDatasetBuilder(PITReferenceData([listing])).build(
            [event], dataset_id="late-feed", created_at_utc_ns=receive_ns
        )
        self.assertEqual(rows[0].session_date_ist, "2026-11-12")
        self.assertEqual(rows[0].session_date_source, "provider_feed_timestamp")
        self.assertEqual(manifest.source_frame_hashes, ("f" * 64,))
        self.assertNotIn("some_rows_lack_original_capture_frame_hash", manifest.warnings)

    def test_dataset_marks_local_receive_date_fallback_and_missing_wire_lineage(self):
        from dataclasses import replace

        event = replace(
            self._event(),
            source_timestamp_ns=None,
            source_timestamp_semantics=None,
            last_trade_time_ns=None,
            last_trade_time_semantics=None,
        )
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "nse-master",
            "d" * 64,
        )
        rows, manifest = PITDatasetBuilder(PITReferenceData([listing])).build(
            [event], dataset_id="fallback", created_at_utc_ns=event.received_utc_ns
        )
        self.assertEqual(rows[0].session_date_source, "local_receive_time_fallback")
        self.assertIn("some_rows_lack_original_capture_frame_hash", manifest.warnings)
        self.assertIn("local_receive", manifest.session_date_policy)

    def test_bitemporal_listing_and_known_split_are_preserved(self):
        now = 1794372000000000000
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            now - 1,
            "nse-master",
            "d" * 64,
        )
        action = CorporateAction(
            "CA1",
            "in.x",
            "split",
            now - 10,
            date(2026, 11, 12),
            now - 4,
            now - 5,
            "exchange-announcement",
            "e" * 64,
            2,
            1,
        )
        refs = PITReferenceData([listing], [action])
        rows, manifest = PITDatasetBuilder(refs).build(
            [self._event()], dataset_id="fixture", created_at_utc_ns=now
        )
        self.assertEqual(rows[0].split_price_factor_num, 1)
        self.assertEqual(rows[0].split_price_factor_den, 2)
        self.assertEqual(rows[0].action_lineage, ("CA1",))
        self.assertTrue(manifest.point_in_time)
        self.assertFalse(manifest.raw_prices_mutated)
        with tempfile.TemporaryDirectory() as d:
            from nirnay.research.point_in_time import verify_published_dataset

            destination = Path(d) / "dataset"
            write_dataset(rows, manifest, destination)
            self.assertTrue((destination / "events.jsonl").exists())
            self.assertTrue((destination / "manifest.json").exists())
            self.assertEqual(
                verify_published_dataset(destination)["status"], "verified_internal_integrity"
            )

    def test_dataset_manifest_carries_input_code_and_config_digests(self):
        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "nse-master",
            "d" * 64,
        )
        reference = PITReferenceData([listing])
        rows, manifest = PITDatasetBuilder(reference).build(
            [event],
            dataset_id="provenance",
            created_at_utc_ns=event.received_utc_ns,
            input_sha256="a" * 64,
        )
        for digest in (manifest.input_sha256, manifest.code_digest, manifest.config_digest):
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(manifest.input_sha256, "a" * 64)
        _, changed = PITDatasetBuilder(reference).build(
            [event], dataset_id="different", created_at_utc_ns=event.received_utc_ns
        )
        self.assertNotEqual(manifest.config_digest, changed.config_digest)
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "dataset"
            write_dataset(rows, manifest, destination)
            self.assertEqual(
                verify_published_dataset(destination)["status"], "verified_internal_integrity"
            )

    def test_dataset_rejects_provider_listing_venue_mismatch(self):
        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "BSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "master",
            "a" * 64,
        )
        with self.assertRaisesRegex(ValueError, "conflicts with point-in-time listing venue"):
            PITDatasetBuilder(PITReferenceData([listing])).build(
                [event], dataset_id="venue-mismatch", created_at_utc_ns=event.received_utc_ns
            )

    def test_late_mapping_does_not_rewrite_historical_knowledge(self):
        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns + 1,
            "master",
            "a" * 64,
        )
        with self.assertRaisesRegex(ValueError, "missing point-in-time"):
            PITDatasetBuilder(PITReferenceData([listing])).build(
                [event], dataset_id="x", created_at_utc_ns=event.received_utc_ns
            )

    def test_complex_action_requires_explicit_transform(self):
        action = CorporateAction(
            "CA2", "in.x", "rights", 10, date(2026, 11, 12), 20, 15, "source", "f" * 64, 1, 1
        )
        refs = PITReferenceData([], [action])
        with self.assertRaisesRegex(ValueError, "requires an approved"):
            refs.split_adjustment(
                "in.x", observation_date=date(2026, 11, 11), decision_knowledge_ns=30
            )

    def test_revised_corporate_action_is_bitemporal_and_preserves_superseded_lineage(self):
        original = CorporateAction(
            "CA1", "in.x", "split", 10, date(2026, 12, 1), 20, 15, "exchange", "a" * 64, 2, 1
        )
        revised = CorporateAction(
            "CA2",
            "in.x",
            "split",
            10,
            date(2026, 12, 5),
            40,
            35,
            "exchange-corrigendum",
            "b" * 64,
            3,
            1,
            status="revised",
            supersedes_action_id="CA1",
            record_date=date(2026, 12, 8),
        )
        refs = PITReferenceData([], [original, revised])
        before_revision = refs.known_actions("in.x", known_at_ns=30)
        after_revision = refs.known_actions("in.x", known_at_ns=50)
        self.assertEqual([x.action_id for x in before_revision], ["CA1"])
        self.assertEqual([x.action_id for x in after_revision], ["CA2"])
        self.assertEqual(
            refs.action_revision_lineage(after_revision[0], known_at_ns=50), ("CA1", "CA2")
        )
        factor_before, _ = refs.split_adjustment(
            "in.x", observation_date=date(2026, 11, 20), decision_knowledge_ns=30
        )
        factor_after, _ = refs.split_adjustment(
            "in.x", observation_date=date(2026, 11, 20), decision_knowledge_ns=50
        )
        self.assertEqual(factor_before, __import__("fractions").Fraction(1, 2))
        self.assertEqual(factor_after, __import__("fractions").Fraction(1, 3))

    def test_cancelled_action_does_not_adjust_but_retains_audit_lineage(self):
        original = CorporateAction(
            "CA1", "in.x", "bonus", 10, date(2026, 12, 1), 20, 15, "exchange", "a" * 64, 2, 1
        )
        cancelled = CorporateAction(
            "CA2",
            "in.x",
            "bonus",
            10,
            date(2026, 12, 1),
            40,
            35,
            "exchange-cancellation",
            "b" * 64,
            2,
            1,
            status="cancelled",
            supersedes_action_id="CA1",
        )
        refs = PITReferenceData([], [original, cancelled])
        heads = refs.known_actions("in.x", known_at_ns=50)
        self.assertEqual([x.action_id for x in heads], ["CA2"])
        factor, lineage = refs.split_adjustment(
            "in.x", observation_date=date(2026, 11, 20), decision_knowledge_ns=50
        )
        self.assertEqual(factor, __import__("fractions").Fraction(1, 1))
        self.assertEqual(lineage, ())
        self.assertEqual(refs.action_revision_lineage(heads[0], known_at_ns=50), ("CA1", "CA2"))

    def test_listing_correction_does_not_rewrite_earlier_knowledge(self):
        initial = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.old",
            "NSE",
            date(2026, 11, 1),
            None,
            10,
            "master-v1",
            "a" * 64,
        )
        corrected = PITListing(
            "L2",
            "upstox",
            "NSE_EQ|X",
            "in.new",
            "NSE",
            date(2026, 11, 1),
            None,
            20,
            "master-correction",
            "b" * 64,
            supersedes_listing_id="L1",
        )
        refs = PITReferenceData([initial, corrected])
        self.assertEqual(
            refs.resolve(
                "upstox", "NSE_EQ|X", valid_on=date(2026, 11, 12), known_at_ns=15
            ).instrument_id,
            "in.old",
        )
        self.assertEqual(
            refs.resolve(
                "upstox", "NSE_EQ|X", valid_on=date(2026, 11, 12), known_at_ns=25
            ).instrument_id,
            "in.new",
        )

    def test_point_in_time_universe_membership_filters_without_current_constituent_lookahead(self):
        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 10,
            "master",
            "d" * 64,
        )
        admitted = PITUniverseMembership(
            "M1",
            "nifty-fixture",
            "in.x",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 5,
            "historical-index-bulletin",
            "e" * 64,
        )

        future_only = PITUniverseMembership(
            "M2",
            "nifty-fixture",
            "in.x",
            date(2026, 11, 1),
            None,
            event.received_utc_ns + 5,
            "later-correction",
            "f" * 64,
            supersedes_membership_id="M1",
        )
        refs = PITReferenceData([listing], [], [admitted, future_only])
        rows, manifest = PITDatasetBuilder(refs).build(
            [event],
            dataset_id="universe",
            created_at_utc_ns=event.received_utc_ns,
            universe_id="nifty-fixture",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].universe_membership_id, "M1")
        self.assertTrue(manifest.universe_membership_filter_applied)
        self.assertFalse(manifest.survivorship_completeness_independently_verified)

    def test_dataset_verifier_recomputes_nested_capture_frame_hashes(self):
        from dataclasses import replace

        event = replace(self._event(), source_frame_sha256="f" * 64)
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "master",
            "d" * 64,
        )
        rows, manifest = PITDatasetBuilder(PITReferenceData([listing])).build(
            [event], dataset_id="capture-frame-lineage", created_at_utc_ns=event.received_utc_ns
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "dataset"
            write_dataset(rows, manifest, target)
            self.assertEqual(
                verify_published_dataset(target)["status"], "verified_internal_integrity"
            )
            manifest_path = target / "manifest.json"
            publication = __import__("json").loads(manifest_path.read_text())
            publication["dataset"]["source_frame_hashes"] = []
            manifest_path.write_text(__import__("json").dumps(publication))
            with self.assertRaisesRegex(ValueError, "source_frame_hashes"):
                verify_published_dataset(target)

    def test_dataset_rejects_duplicate_canonical_event_ids(self):
        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "master",
            "d" * 64,
        )
        with self.assertRaisesRegex(ValueError, "duplicate canonical event_id"):
            PITDatasetBuilder(PITReferenceData([listing])).build(
                [event, event], dataset_id="dup", created_at_utc_ns=event.received_utc_ns
            )

    def test_dataset_writer_is_immutable_and_refuses_overwrite(self):
        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "master",
            "d" * 64,
        )
        rows, manifest = PITDatasetBuilder(PITReferenceData([listing])).build(
            [event], dataset_id="fixture", created_at_utc_ns=event.received_utc_ns
        )
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "published"
            write_dataset(rows, manifest, target)
            with self.assertRaises(FileExistsError):
                write_dataset(rows, manifest, target)
            import json

            published = json.loads((target / "manifest.json").read_text())
            self.assertIn("events.jsonl", published["artifacts"])
            self.assertEqual(published["dataset"]["row_count"], 1)
            verified = verify_published_dataset(target)
            self.assertEqual(verified["status"], "verified_internal_integrity")
            self.assertFalse(verified["cryptographic_signature"])

    def test_signed_dataset_requires_trusted_key_and_verifies_detached_signature(self):
        import base64

        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            PublicFormat,
        )

        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "master",
            "d" * 64,
        )
        rows, manifest = PITDatasetBuilder(PITReferenceData([listing])).build(
            [event], dataset_id="signed-fixture", created_at_utc_ns=event.received_utc_ns
        )
        private = Ed25519PrivateKey.generate()

        class Signer:
            public_key_b64 = base64.b64encode(
                private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            ).decode("ascii")

            @staticmethod
            def sign(message: bytes) -> bytes:
                return private.sign(message)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "signed-dataset"
            write_dataset(
                rows, manifest, target, signer=Signer(), signing_key_id="research-data-2026"
            )
            with self.assertRaisesRegex(RuntimeError, "explicit trusted_public_keys"):
                verify_published_dataset(target)
            trusted = {"research-data-2026": Signer.public_key_b64}
            verified = verify_published_dataset(target, trusted_public_keys=trusted)
            self.assertTrue(verified["cryptographic_signature"])
            self.assertTrue(verified["cryptographic_signature_verified"])
            self.assertEqual(verified["signature_key_id"], "research-data-2026")


            manifest_path = target / "manifest.json"
            publication = __import__("json").loads(manifest_path.read_text())
            publication["dataset"]["created_at_utc_ns"] += 1
            manifest_path.write_text(__import__("json").dumps(publication, sort_keys=True) + "\n")
            with self.assertRaisesRegex(ValueError, "manifest digest mismatch"):
                verify_published_dataset(target, trusted_public_keys=trusted)

    def test_parquet_roundtrip_is_semantically_verified_against_canonical_jsonl(self):
        import pytest

        pytest.importorskip("pyarrow")
        import hashlib
        import json

        import pyarrow as pa
        import pyarrow.parquet as pq

        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "master",
            "d" * 64,
        )
        rows, manifest = PITDatasetBuilder(PITReferenceData([listing])).build(
            [event], dataset_id="parquet-semantic", created_at_utc_ns=event.received_utc_ns
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "dataset"
            write_dataset(rows, manifest, target, parquet=True)
            verified = verify_published_dataset(target)
            self.assertTrue(verified["parquet_semantically_verified"])


            publication_path = target / "manifest.json"
            publication = json.loads(publication_path.read_text())
            parquet_path = target / "events.parquet"
            table = pq.read_table(parquet_path)
            altered_rows = table.to_pylist()
            altered_rows[0]["session_date_ist"] = "2099-01-01"
            changed = pa.Table.from_pylist(altered_rows).replace_schema_metadata(
                table.schema.metadata
            )
            pq.write_table(
                changed, parquet_path, compression="zstd", version="2.6", data_page_version="2.0"
            )
            publication["artifacts"]["events.parquet"] = hashlib.sha256(
                parquet_path.read_bytes()
            ).hexdigest()
            publication_path.write_text(
                json.dumps(publication, sort_keys=True, separators=(",", ":")) + "\n"
            )
            with self.assertRaisesRegex(ValueError, "semantic row differs"):
                verify_published_dataset(target)

    def test_dataset_verifier_detects_artifact_tampering(self):
        event = self._event()
        listing = PITListing(
            "L1",
            "upstox",
            "NSE_EQ|X",
            "in.x",
            "NSE",
            date(2026, 11, 1),
            None,
            event.received_utc_ns - 1,
            "master",
            "d" * 64,
        )
        rows, manifest = PITDatasetBuilder(PITReferenceData([listing])).build(
            [event], dataset_id="fixture", created_at_utc_ns=event.received_utc_ns
        )
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "published"
            write_dataset(rows, manifest, target)
            with (target / "events.jsonl").open("ab") as stream:
                stream.write(b" ")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                verify_published_dataset(target)


ROOT = Path(__file__).resolve().parents[2]
RECEIVED = 1_794_372_000_000_000_000
SESSION = _utc_date(RECEIVED).isoformat()
SCOPE = {
    "provider": "upstox",
    "product": "daily-candles",
    "venue": "NSE",
    "segment": "NSE_EQ",
}


def _write(path: Path, payload: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def _calendar(session_date: str, captured_at: str) -> tuple[CalendarDocument, bytes]:
    session = CalendarSession(
        "NSE",
        "NSE_EQ",
        session_date,
        None,
        None,
        f"{session_date}T03:45:00Z",
        f"{session_date}T10:00:00Z",
        None,
        (),
        False,
        False,
        False,
        (),
        "synthetic-nse-calendar-2026",
        captured_at,
        "",
    )
    session = session._replace(digest=session_digest(session))
    document = CalendarDocument(
        SCHEMA_VERSION,
        "synthetic-nse-calendar-2026",
        captured_at,
        "",
        (session,),
    )
    document = document._replace(digest=document_digest(document))
    payload = {**document_fields(document), "digest": document.digest}
    return document, canonical_json(payload)


def _signer() -> tuple[object, dict[str, str]]:
    private = Ed25519PrivateKey.generate()

    class Signer:
        public_key_b64 = base64.b64encode(
            private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode("ascii")

        @staticmethod
        def sign(message: bytes) -> bytes:
            return private.sign(message)

    return Signer(), {"strict-test-publisher": Signer.public_key_b64}


def _entry(
    digest: str,
    size: int,
    reference: str,
    provider: str,
    role: str,
    *,
    report_digest: str | None = None,
    qualified: bool = True,
) -> ProviderEvidenceEntry:
    return ProviderEvidenceEntry(
        provider_or_exchange=provider,
        source_url="https://example.invalid/strict-fixture",
        source_reference=reference,
        data_classification="EXCHANGE_OFFICIAL_CAPTURE",
        capture_timestamp_utc="2026-11-01T00:00:00Z",
        market_date=SESSION,
        entitlement_ref="written:rights-record-2026",
        licensing_and_retention_status="RETAIN_OK",
        raw_sha256=digest,
        decoded_sha256=digest,
        schema_version="strict-fixture-v1",
        fetcher_commit="f" * 40,
        original_bytes=size,
        decoded_bytes=size,
        validation_status="VERIFIED" if qualified else "UNVERIFIED",
        reconciliation_status="PASS" if qualified else "NOT_RUN",
        reconciliation_report_digest=(
            report_digest
            if report_digest is not None
            else hashlib.sha256(f"report:{reference}".encode()).hexdigest()
        ),
        parent_artifact_digests=(),
        revision=1,
        supersedes=None,
        dataset_scope=dict(SCOPE),
        evidence_role=role,
    )


def _bundle(
    tmp_path: Path,
    *,
    signed: bool = True,
    wrong_calendar: bool = False,
    invalid_feature: bool = False,
    future_observation: bool = False,
    with_action: bool = False,
    revised_action: bool = False,
    coordinated: bool = False,
) -> SimpleNamespace:
    """Build synthetic MARKET-boundary mechanics, never external evidence."""
    inputs = tmp_path / "inputs"
    captures = tmp_path / "captures"
    captures.mkdir(parents=True)
    payloads: dict[str, bytes] = {}

    def capture(name: str, payload: bytes) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        payloads[digest] = payload
        return digest

    event_digest = capture("event", b'{"synthetic":"upstox-event"}')
    frame_digest = capture("frame", b'{"synthetic":"upstox-frame"}')
    listing_digest = capture("listing", b'{"synthetic":"TEST_KEY-listing"}')
    membership_digest = capture(
        "membership", b'{"synthetic":"strict-universe-membership"}'
    )
    _, original_revision = registry_fixture()
    records = []
    for record in original_revision.records:
        document = record.as_dict()
        document["source_digest"] = listing_digest
        records.append(document)
    revision = replace_revision(original_revision, records)
    registry_bytes = canonical_bytes({"revision": revision.as_dict()})
    registry_path = inputs / "registry.json"
    registry_digest = _write(registry_path, registry_bytes)
    payloads[registry_digest] = registry_bytes
    proof = resolve_provider_instrument(
        revision, "upstox", "TEST_KEY", SESSION, RECEIVED
    )

    calendar_date = SESSION
    if wrong_calendar:
        calendar_date = date.fromisoformat(SESSION).toordinal()
        calendar_date = date.fromordinal(calendar_date + 1).isoformat()
    calendar, calendar_bytes = _calendar(calendar_date, "2026-11-01T00:00:00Z")
    calendar_path = inputs / "calendar.json"
    calendar_digest = _write(calendar_path, calendar_bytes)
    payloads[calendar_digest] = calendar_bytes

    action_evidence_digest: str | None = None
    pit_actions: list[CorporateAction] = []
    action_events: list[ActionEvent] = []
    if with_action:
        action_evidence_digest = capture(
            "action-evidence", b'{"synthetic":"two-for-one-split"}'
        )
        pit_actions.append(
            CorporateAction(
                action_id="CA1",
                instrument_id=proof.canonical_instrument_id,
                kind="split",
                announced_at_ns=RECEIVED - 3,
                effective_date=date(2026, 12, 1),
                recorded_at_ns=RECEIVED - 1,
                source_retrieved_at_ns=RECEIVED - 2,
                source_id="strict-action-source",
                source_sha256=action_evidence_digest,
                share_ratio_numerator=2,
                share_ratio_denominator=1,
            )
        )
        action_events.append(
            ActionEvent(
                corporate_action_id="CA1",
                canonical_instrument_id=proof.canonical_instrument_id,
                action_type="SPLIT",
                announcement_timestamp="2026-11-11T04:39:58Z",
                record_date=None,
                ex_date="2026-12-01",
                effective_date="2026-12-01",
                payment_date=None,
                ratio=2.0,
                cash_amount=None,
                currency=None,
                successor_instrument_id=None,
                source="strict-action-source",
                source_digest=action_evidence_digest,
                observed_at="2026-11-11T04:39:59Z",
                revision=2 if revised_action else 1,
                adjustment_version="strict-actions-v1",
                ingested_at="2026-11-11T04:40:00Z",
            )
        )
        if revised_action:
            pit_actions.append(
                CorporateAction(
                    action_id="CA2",
                    instrument_id=proof.canonical_instrument_id,
                    kind="split",
                    announced_at_ns=RECEIVED - 2,
                    effective_date=date(2026, 12, 1),
                    recorded_at_ns=RECEIVED,
                    source_retrieved_at_ns=RECEIVED - 1,
                    source_id="strict-action-source",
                    source_sha256=action_evidence_digest,
                    share_ratio_numerator=3,
                    share_ratio_denominator=1,
                    status="revised",
                    supersedes_action_id="CA1",
                )
            )
    action_path = inputs / "actions.json"
    action_bytes = canonical_bytes(
        {"events": [event_payload(item) for item in action_events]}
    )
    action_digest = _write(action_path, action_bytes)
    payloads[action_digest] = action_bytes
    action_ledger = load_ledger(action_path)

    universe_record = {
        "membership_id": "M1",
        "universe_id": "strict-universe",
        "instrument_id": None,
        "valid_from": "2026-01-01",
        "valid_to": None,
        "recorded_at_ns": RECEIVED - 1,
        "source_id": "strict-universe-source",
        "source_sha256": membership_digest,
        "supersedes_membership_id": None,
        "status": "active",
    }
    universe_record["instrument_id"] = proof.canonical_instrument_id
    universe_bytes = canonical_bytes(
        {"universe_version": "strict-universe-v1", "records": [universe_record]}
    )
    universe_digest = capture("universe", universe_bytes)

    event = MarketEvent(
        schema_version=1,
        event_id="strict-event-1",
        provider="upstox",
        provider_instrument_id="TEST_KEY",
        instrument_id=proof.canonical_instrument_id,
        venue="NSE",
        event_kind="trade",
        received_utc_ns=RECEIVED,
        received_monotonic_ns=1,
        local_sequence=1,
        source_timestamp_ns=RECEIVED + int(future_observation),
        source_timestamp_semantics="synthetic_provider_time",
        last_trade_time_ns=RECEIVED,
        last_trade_time_semantics="synthetic_trade_time",
        last_price=Decimal("100.25"),
        last_quantity=10,
        cumulative_volume=10,
        aggressor_side="buy",
        bids=(),
        asks=(),
        raw_sha256=event_digest,
        quality_flags=(),
        source_frame_sha256=frame_digest,
    )
    listing = PITListing(
        proof.listing_id,
        "upstox",
        "TEST_KEY",
        proof.canonical_instrument_id,
        "NSE",
        date(2026, 1, 1),
        None,
        RECEIVED - 1,
        "synthetic-listing-source",
        listing_digest,
    )
    membership = PITUniverseMembership(
        "M1",
        "strict-universe",
        proof.canonical_instrument_id,
        date(2026, 1, 1),
        None,
        RECEIVED - 1,
        "synthetic-universe-source",
        membership_digest,
    )
    reference = PITReferenceData(
        [listing], actions=pit_actions, universe_memberships=[membership]
    )
    feature_lineage = None
    if invalid_feature:
        from nirnay.research.features.lineage import FeatureLineage

        feature_lineage = FeatureLineage(
            "unregistered.v1",
            "f" * 64,
            RECEIVED - 1,
            RECEIVED - 2,
            {},
        )
    coordinated_snapshot = None
    if coordinated:
        status = {
            "canonical_instrument_id": proof.canonical_instrument_id,
            "status_event_id": "U1",
            "eligible": True,
            "effective_from": "2026-01-01",
            "effective_to": None,
            "published_at": "2026-11-01T00:00:00Z",
            "observed_at": "2026-11-01T00:00:00Z",
            "revision": 1,
            "source_digest": membership_digest,
        }
        reference_document = {
            "schema_version": "coordinated-pit-reference-v1",
            "exchange": "NSE",
            "segment": "NSE_EQ",
            "listings": [_model_dict(listing)],
            "corporate_actions": [_model_dict(action) for action in pit_actions],
            "universe_memberships": [_model_dict(membership)],
            "universe_status_history": {
                proof.canonical_instrument_id: [status]
            },
            "universe_symbols": ["TEST"],
            "universe_aliases": [
                {
                    "symbol": "TEST",
                    "provider": "upstox",
                    "provider_instrument_id": "TEST_KEY",
                }
            ],
        }
        coordinated_reference = CoordinatedPITReference.from_dict(
            reference_document
        )
        coordinated_snapshot = CoordinatedPITSnapshot.create(
            coordinated_reference,
            calendar,
            calendar_source_sha256=calendar_digest,
            knowledge_utc_ns=RECEIVED,
            universe_id="strict-universe",
            session_dates=[SESSION],
        )
        action_path = inputs / "coordinated-reference.json"
        action_bytes = canonical_bytes(reference_document)
        payloads.pop(action_digest, None)
        action_digest = _write(action_path, action_bytes)
        payloads[action_digest] = action_bytes
        action_revision = coordinated_snapshot.corporate_action_snapshot_digest
        publication_proof = resolve_provider_instrument(
            revision, "upstox", "TEST_KEY", SESSION, RECEIVED
        )
    else:
        action_revision = action_ledger.digest
        publication_proof = proof
    rows, manifest = PITDatasetBuilder(reference).build(
        [event],
        dataset_id="strict-release",
        created_at_utc_ns=RECEIVED,
        universe_id="strict-universe",
        feature_lineage=feature_lineage,
        dataset_origin="MARKET",
        coordinated_snapshot=coordinated_snapshot,
    )
    dataset_dir = tmp_path / "release"
    signer, trusted = _signer()
    write_dataset(
        rows,
        manifest,
        dataset_dir,
        signer=signer if signed else None,
        signing_key_id="strict-test-publisher" if signed else None,
        identity_evidence=DatasetIdentityEvidence(
            revision=revision,
            proofs=(publication_proof,),
            registry_source_path=registry_path,
            calendar_source_path=calendar_path,
            corporate_action_source_path=action_path,
        ),
        coordinated_snapshot=coordinated_snapshot,
    )

    snapshot_digest = None
    if coordinated_snapshot is not None:
        snapshot_bytes = (
            dataset_dir / "reference-snapshot.json"
        ).read_bytes()
        snapshot_digest = capture("coordinated-snapshot", snapshot_bytes)
    providers = {event_digest: "upstox", frame_digest: "upstox"}
    roles = {
        event_digest: "MARKET_OBSERVATION",
        frame_digest: "MARKET_OBSERVATION",
        listing_digest: "REGISTRY",
        registry_digest: "REGISTRY",
        calendar_digest: "CALENDAR",
        action_digest: "CORPORATE_ACTION",
        universe_digest: "UNIVERSE",
        membership_digest: "UNIVERSE",
    }
    if action_evidence_digest is not None:
        roles[action_evidence_digest] = "CORPORATE_ACTION"
    if snapshot_digest is not None:
        roles[snapshot_digest] = "CORPORATE_ACTION"

    def evidence_entry(
        digest: str, reference: str, role: str
    ) -> ProviderEvidenceEntry:
        report = canonical_json(
            {
                "schema_version": "synthetic-reconciliation-v1",
                "status": "PASS",
                "source_sha256": digest,
                "dataset_scope": dict(SCOPE),
                "knowledge_time_ns": RECEIVED,
            }
        )
        report_digest = capture(f"report:{reference}", report)
        return _entry(
            digest,
            len(payloads[digest]),
            reference,
            providers.get(digest, "NSE"),
            role,
            report_digest=report_digest,
        )

    entries = [
        evidence_entry(digest, f"strict-source-{index}", roles[digest])
        for index, digest in enumerate(list(payloads), 1)
    ]
    evidence_path = tmp_path / "provider-evidence.json"
    binding = bind_published_dataset(dataset_dir)
    record = _record()
    record["admission_profile"] = "strict-v2"
    record["dataset"].update(
        {
            "dataset_id": binding["dataset_id"],
            "dataset_version": binding["dataset_version"],
            "source_scope": dict(SCOPE),
            "universe_id": "strict-universe",
            "as_of_ns": RECEIVED,
            "manifest_sha256": binding["dataset_manifest_sha256"],
            "data_sha256": binding["dataset_lineage"]["data_sha256"],
        }
    )
    record["rights"]["review_date"] = SESSION
    record["rights"]["valid_until"] = "2026-12-31"
    record["rights"]["scope"] = dict(SCOPE)
    record["coverage"]["valid_until"] = "2026-12-31"
    record["coverage"]["scope"] = dict(SCOPE)
    record["coverage"]["universe_id"] = "strict-universe"
    record["coverage"]["as_of_ns"] = RECEIVED
    record["coverage"]["survivorship_completeness_independently_verified"] = True
    record["coverage"]["dimensions"] = _dimensions()
    for dimension in record["coverage"]["dimensions"]:
        dimension["scope"] = dict(SCOPE)
        dimension["as_of_ns"] = RECEIVED
    record["release"].update(
        {
            "publication_identity": "strict-test-publisher",
            "dataset_id": binding["dataset_id"],
            "dataset_version": binding["dataset_version"],
            "manifest_sha256": binding["dataset_manifest_sha256"],
            "data_sha256": binding["dataset_lineage"]["data_sha256"],
        }
    )
    record["lineage"].update(
        {
            "as_of_ns": RECEIVED,
            "universe_id": "strict-universe",
            "source_scope": dict(SCOPE),
            "universe_version": "strict-universe-v1",
            "universe_source_reference": "strict-universe-source",
            "instrument_identity_source_reference": "strict-registry-source",
            "corporate_action_source_reference": "strict-action-source",
            "universe_source_sha256": universe_digest,
            "instrument_identity_source_sha256": registry_digest,
            "corporate_action_source_sha256": action_digest,
            "calendar_source_reference": calendar.source_reference,
            "calendar_source_sha256": calendar_digest,
            "calendar_revision": calendar.digest,
            "corporate_action_revision": action_revision,
            "knowledge_time_ns": RECEIVED,
        }
    )
    rights_bytes = canonical_json(
        {
            key: value
            for key, value in record["rights"].items()
            if key != "record_sha256"
        }
    )
    rights_digest = capture("rights-document", rights_bytes)
    record["rights"]["record_sha256"] = rights_digest
    coverage_bytes = canonical_json(
        {
            key: value
            for key, value in record["coverage"].items()
            if key != "certificate_sha256"
        }
    )
    coverage_digest = capture("coverage-certificate", coverage_bytes)
    record["coverage"]["certificate_sha256"] = coverage_digest
    entries.append(evidence_entry(rights_digest, "rights-evidence", "RIGHTS"))
    entries.append(
        evidence_entry(coverage_digest, "coverage-evidence", "COVERAGE")
    )
    for digest, payload in payloads.items():
        _write(captures / f"{digest}.bin", payload)
    evidence_ledger = ProviderEvidenceLedger(entries)
    evidence_path.write_bytes(
        canonical_json(
            {
                "schema_version": 1,
                "entries": [entry.to_dict() for entry in entries],
                "register_digest": evidence_ledger.digest,
            }
        )
    )
    record["provider_evidence"] = {
        "register_digest": evidence_ledger.digest,
        "entry_ids": [entry.entry_id for entry in entries],
    }
    admission_path = tmp_path / "admission.json"
    admission_path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    return SimpleNamespace(
        dataset_dir=dataset_dir,
        admission_path=admission_path,
        record=record,
        revision=revision,
        evidence_ledger=evidence_ledger,
        trusted=trusted,
        signer=signer,
        captures=captures,
        registry_path=registry_path,
        evidence_path=evidence_path,
        manifest=manifest,
        rows=rows,
        calendar=calendar,
        action_ledger=action_ledger,
        coordinated_snapshot=coordinated_snapshot,
        proof=proof,
        universe_record=universe_record,
        sources=payloads,
    )


def _admit(bundle: SimpleNamespace) -> dict:
    return admit_published_dataset(
        bundle.dataset_dir,
        bundle.admission_path,
        provider_evidence_ledger=bundle.evidence_ledger,
        require_provider_evidence=True,
        registry_revision=bundle.revision,
        trusted_public_keys=bundle.trusted,
        raw_capture_root=bundle.captures,
    )


def _rewrite_sidecar(bundle: SimpleNamespace) -> None:
    path = bundle.dataset_dir / "identity.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["identity_sidecar_digest"] = _v2_digest(payload)
    path.write_bytes(canonical_json(payload) + b"\n")


def test_signed_identity_bound_release_is_admitted_and_schema_valid(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path)
    result = _admit(bundle)
    assert result["verification_status"] == "verified_internal_integrity"
    assert result["cryptographic_signature_verified"] is True
    assert result["identity_schema_version"] == "dataset-identity-v2"
    sidecar = read_identity_sidecar_v2(
        bundle.dataset_dir / "manifest.json", bundle.revision
    )
    schema = json.loads(
        (ROOT / "contracts" / "dataset-identity-v2.schema.json").read_text()
    )
    registry_schema = json.loads(
        (ROOT / "contracts" / "instrument-registry-v2.schema.json").read_text()
    )
    registry = Registry().with_resource(
        "urn:nirnay:instrument-registry:2",
        Resource.from_contents(registry_schema),
    )
    Draft202012Validator(schema, registry=registry).validate(sidecar)


def test_non_revised_corporate_action_lineage_is_recomputed(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, with_action=True)
    assert bundle.rows[0].action_lineage == ("CA1",)
    assert bundle.rows[0].split_price_factor_num == 1
    assert bundle.rows[0].split_price_factor_den == 2
    assert _admit(bundle)["verification_status"] == "verified_internal_integrity"
    revised = _bundle(
        tmp_path / "revised", with_action=True, revised_action=True
    )
    with pytest.raises(
        DatasetAdmissionError,
        match="knowledge selection differs|coordinated producer",
    ):
        _admit(revised)


def test_cli_admission_uses_the_same_strict_evidence_boundary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = _bundle(tmp_path)
    key_id, public_key = next(iter(bundle.trusted.items()))
    arguments = [
        "--dataset",
        str(bundle.dataset_dir),
        "--admission",
        str(bundle.admission_path),
        "--provider-evidence-register",
        str(bundle.evidence_path),
        "--instrument-registry",
        str(bundle.registry_path),
        "--raw-capture-root",
        str(bundle.captures),
        "--trusted-key",
        f"{key_id}={public_key}",
    ]
    assert cli_main(["admit-dataset", *arguments]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["identity_schema_version"] == "dataset-identity-v2"
    assert cli_main(
        [
            "verify-dataset",
            str(bundle.dataset_dir),
            "--for-research",
            *arguments[2:],
        ]
    ) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["cryptographic_signature_verified"] is True
    assert verified["admission"]["identity_schema_version"] == (
        "dataset-identity-v2"
    )


def test_strict_inputs_and_signature_are_mandatory(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    with pytest.raises(
        DatasetAdmissionError,
        match="provider evidence ledger|qualified admission requires",
    ):
        admit_published_dataset(bundle.dataset_dir, bundle.admission_path)
    unsigned = _bundle(tmp_path / "unsigned", signed=False)
    with pytest.raises(DatasetAdmissionError, match="verified dataset signature"):
        _admit(unsigned)


def test_manifest_and_raw_capture_substitution_are_rejected(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path / "manifest")
    manifest_path = bundle.dataset_dir / "manifest.json"
    publication = json.loads(manifest_path.read_text(encoding="utf-8"))
    publication["dataset"]["created_at_utc_ns"] += 1
    manifest_path.write_text(json.dumps(publication, sort_keys=True) + "\n")
    with pytest.raises(ValueError, match="manifest digest mismatch"):
        _admit(bundle)

    replaced = _bundle(tmp_path / "capture")
    event_digest = replaced.rows[0].event["raw_sha256"]
    (replaced.captures / f"{event_digest}.bin").write_bytes(b"substituted")
    with pytest.raises(DatasetAdmissionError, match="byte digest mismatch"):
        _admit(replaced)


def test_identity_and_provider_mapping_substitution_are_rejected(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path / "instrument")
    sidecar_path = bundle.dataset_dir / "identity.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar["identity_resolution_proofs"][0]["canonical_instrument_id"] = (
        "NSE-CASH-substituted"
    )
    sidecar_path.write_text(json.dumps(sidecar, sort_keys=True) + "\n")
    _rewrite_sidecar(bundle)
    with pytest.raises(
        ValueError, match="proof mismatch|identity sidecar signature digest"
    ):
        _admit(bundle)

    future = _bundle(tmp_path / "future")
    future_proof = resolve_provider_instrument(
        future.revision, "upstox", "TEST_KEY", SESSION, RECEIVED + 1
    )
    path = future.dataset_dir / "identity.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["identity_resolution_proofs"] = [future_proof.as_dict()]
    path.write_text(json.dumps(payload, sort_keys=True) + "\n")
    _rewrite_sidecar(future)
    with pytest.raises(
        DatasetAdmissionError,
        match="no exact instrument|identity sidecar signature digest",
    ):
        _admit(future)

    wrong_revision = _bundle(tmp_path / "revision")
    _, original = registry_fixture()
    wrong_revision.revision = original
    with pytest.raises(ValueError, match="registry revision mismatch"):
        _admit(wrong_revision)


def test_entitlement_and_unqualified_evidence_are_rejected(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path / "rights")
    entries = [
        replace(entry, entitlement_ref="written:other-rights")
        for entry in bundle.evidence_ledger.entries
    ]
    bundle.evidence_ledger = ProviderEvidenceLedger(entries)
    bundle.record["provider_evidence"] = {
        "register_digest": bundle.evidence_ledger.digest,
        "entry_ids": [entry.entry_id for entry in entries],
    }
    bundle.admission_path.write_text(json.dumps(bundle.record, sort_keys=True))
    with pytest.raises(DatasetAdmissionError, match="entitlement differs"):
        _admit(bundle)

    unqualified = _bundle(tmp_path / "unqualified")
    entries = list(unqualified.evidence_ledger.entries)
    entries[0] = replace(
        entries[0], validation_status="UNVERIFIED", reconciliation_status="NOT_RUN"
    )
    unqualified.evidence_ledger = ProviderEvidenceLedger(entries)
    unqualified.record["provider_evidence"] = {
        "register_digest": unqualified.evidence_ledger.digest,
        "entry_ids": [entry.entry_id for entry in entries],
    }
    unqualified.admission_path.write_text(
        json.dumps(unqualified.record, sort_keys=True)
    )
    with pytest.raises(DatasetAdmissionError, match="not qualified"):
        _admit(unqualified)


def test_detached_declarations_duplicates_and_universe_semantics_are_checked(
    tmp_path: Path,
) -> None:
    tampered = _bundle(tmp_path / "declaration")
    tampered.record["rights"]["retention_period"] = "P91D"
    tampered.admission_path.write_text(
        json.dumps(tampered.record, sort_keys=True)
    )
    with pytest.raises(DatasetAdmissionError, match="evidence document differs"):
        _admit(tampered)

    future_rights = _bundle(tmp_path / "future-rights")
    future_rights.record["rights"]["review_date"] = "2026-11-12"
    future_rights.admission_path.write_text(
        json.dumps(future_rights.record, sort_keys=True)
    )
    with pytest.raises(DatasetAdmissionError, match="rights review"):
        _admit(future_rights)

    duplicate = _bundle(tmp_path / "duplicate")
    identifiers = duplicate.record["provider_evidence"]["entry_ids"]
    identifiers[0] = identifiers[1]
    duplicate.admission_path.write_text(
        json.dumps(duplicate.record, sort_keys=True)
    )
    with pytest.raises(DatasetAdmissionError, match="duplicate provider evidence"):
        _admit(duplicate)

    universe = _bundle(tmp_path / "universe")
    row = universe.rows[0].as_dict()
    wrong_record = dict(
        universe.universe_record, instrument_id="NSE-CASH-substituted"
    )
    with pytest.raises(DatasetAdmissionError, match="unique point-in-time"):
        _verify_universe_row(row, [wrong_record], "strict-universe")


def test_wrong_calendar_and_unregistered_feature_spec_are_rejected(
    tmp_path: Path,
) -> None:
    wrong_calendar = _bundle(tmp_path / "calendar", wrong_calendar=True)
    with pytest.raises(DatasetAdmissionError, match="no observable exchange session"):
        _admit(wrong_calendar)
    feature = _bundle(tmp_path / "feature", invalid_feature=True)
    with pytest.raises(DatasetAdmissionError, match="registry"):
        _admit(feature)


def test_missing_sidecar_and_missing_capture_are_rejected(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path / "sidecar")
    (bundle.dataset_dir / "identity.json").unlink()
    with pytest.raises(DatasetAdmissionError, match="identity"):
        _admit(bundle)
    capture = _bundle(tmp_path / "missing-capture")
    digest = capture.rows[0].event["source_frame_sha256"]
    (capture.captures / f"{digest}.bin").unlink()
    with pytest.raises(DatasetAdmissionError, match="source capture is missing"):
        _admit(capture)


def test_scoped_evidence_publisher_and_observation_boundaries(
    tmp_path: Path,
) -> None:
    unscoped = _bundle(tmp_path / "unscoped")
    entries = [
        replace(
            entry,
            dataset_scope=None,
            evidence_role=None,
        )
        for entry in unscoped.evidence_ledger.entries
    ]
    unscoped.evidence_ledger = ProviderEvidenceLedger(entries)
    unscoped.record["provider_evidence"] = {
        "register_digest": unscoped.evidence_ledger.digest,
        "entry_ids": [entry.entry_id for entry in entries],
    }
    unscoped.admission_path.write_text(
        json.dumps(unscoped.record, sort_keys=True)
    )
    with pytest.raises(DatasetAdmissionError, match="scope or artifact role"):
        _admit(unscoped)

    wrong_key = _bundle(tmp_path / "publisher")
    wrong_key.record["release"]["publication_identity"] = "other-publisher"
    wrong_key.admission_path.write_text(
        json.dumps(wrong_key.record, sort_keys=True)
    )
    with pytest.raises(DatasetAdmissionError, match="publication identity"):
        _admit(wrong_key)

    future = _bundle(tmp_path / "observation", future_observation=True)
    with pytest.raises(DatasetAdmissionError, match="observation time exceeds"):
        _admit(future)


def test_unrelated_identity_proof_cannot_cover_or_extend_a_release(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path)
    unrelated = resolve_provider_instrument(
        bundle.revision, "upstox", "TEST_KEY", SESSION, RECEIVED - 1
    )
    path = bundle.dataset_dir / "identity.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["identity_resolution_proofs"].append(unrelated.as_dict())
    payload["identity_resolution_proofs"].sort(
        key=lambda item: (
            item["provider"],
            item["provider_instrument_id"],
            item["market_date"],
            item["known_at_utc_ns"],
            item["canonical_instrument_id"],
            item["listing_id"],
        )
    )
    path.write_text(json.dumps(payload, sort_keys=True) + "\n")
    _rewrite_sidecar(bundle)
    with pytest.raises(
        DatasetAdmissionError,
        match="unused or substituted proofs|identity sidecar signature digest",
    ):
        _admit(bundle)


def test_coordinated_release_reconstructs_and_admits_snapshot(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path, coordinated=True)
    result = _admit(bundle)
    assert result["identity_schema_version"] == "dataset-identity-v2"
    assert bundle.manifest.knowledge_mode == "COORDINATED_SNAPSHOT"
    snapshot_path = bundle.dataset_dir / "reference-snapshot.json"
    snapshot = read_coordinated_snapshot(snapshot_path.read_bytes())
    assert snapshot.digest == bundle.coordinated_snapshot.digest
    assert snapshot.universe_decision_digest == (
        bundle.manifest.universe_decision_digest
    )
    reference_schema = json.loads(
        (ROOT / "contracts" / "coordinated-pit-reference-v1.schema.json").read_text()
    )
    snapshot_schema = json.loads(
        (ROOT / "contracts" / "coordinated-pit-snapshot-v1.schema.json").read_text()
    )
    registry = Registry().with_resource(
        "https://nirnay.dev/contracts/coordinated-pit-reference-v1.schema.json",
        Resource.from_contents(reference_schema),
    )
    Draft202012Validator(reference_schema).validate(snapshot.reference.document)
    Draft202012Validator(snapshot_schema, registry=registry).validate(
        snapshot.document
    )
    manifest_schema = json.loads(
        (
            ROOT
            / "python"
            / "src"
            / "nirnay"
            / "resources"
            / "schemas"
            / "research"
            / "dataset-manifest.v1.schema.json"
        ).read_text()
    )
    publication = json.loads(
        (bundle.dataset_dir / "manifest.json").read_text(encoding="utf-8")
    )
    Draft202012Validator(manifest_schema).validate(publication["dataset"])
    snapshot_path.write_bytes(snapshot_path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="checksum mismatch|canonical artifact"):
        _admit(bundle)


def test_coordinated_revised_action_chain_is_exact_and_legacy_rejects_it(
    tmp_path: Path,
) -> None:
    bundle = _bundle(
        tmp_path / "coordinated",
        coordinated=True,
        with_action=True,
        revised_action=True,
    )
    result = _admit(bundle)
    assert result["identity_schema_version"] == "dataset-identity-v2"
    row = bundle.rows[0]
    assert row.known_action_ids == ("CA2",)
    assert row.action_revision_lineage == ("CA1", "CA2")
    assert row.split_price_factor_num == 1
    assert row.split_price_factor_den == 3
    legacy = _bundle(
        tmp_path / "legacy",
        with_action=True,
        revised_action=True,
    )
    with pytest.raises(
        DatasetAdmissionError,
        match="revised PIT corporate-action|knowledge selection differs",
    ):
        _admit(legacy)


def test_snapshot_action_knowledge_boundaries_and_calendar_fail_closed(
    tmp_path: Path,
) -> None:
    bundle = _bundle(
        tmp_path,
        coordinated=True,
        with_action=True,
        revised_action=True,
    )
    snapshot = bundle.coordinated_snapshot
    document = json.loads(json.dumps(snapshot.reference.document))
    document["listings"][0]["recorded_at_ns"] = RECEIVED - 4
    document["universe_memberships"][0]["recorded_at_ns"] = RECEIVED - 4
    reference = CoordinatedPITReference.from_dict(document)
    early = CoordinatedPITSnapshot.create(
        reference,
        snapshot.calendar,
        calendar_source_sha256=snapshot.calendar_source_sha256,
        knowledge_utc_ns=RECEIVED - 4,
        universe_id="strict-universe",
        session_dates=[SESSION],
    )
    middle = CoordinatedPITSnapshot.create(
        reference,
        snapshot.calendar,
        calendar_source_sha256=snapshot.calendar_source_sha256,
        knowledge_utc_ns=RECEIVED - 1,
        universe_id="strict-universe",
        session_dates=[SESSION],
    )
    late = CoordinatedPITSnapshot.create(
        reference,
        snapshot.calendar,
        calendar_source_sha256=snapshot.calendar_source_sha256,
        knowledge_utc_ns=RECEIVED,
        universe_id="strict-universe",
        session_dates=[SESSION],
    )
    assert early.visible_action_count == 0
    assert middle.visible_action_count == 1
    assert late.visible_action_count == 2
    without_revision = json.loads(json.dumps(document))
    without_revision["corporate_actions"] = without_revision[
        "corporate_actions"
    ][:1]
    alternate = CoordinatedPITSnapshot.create(
        CoordinatedPITReference.from_dict(without_revision),
        snapshot.calendar,
        calendar_source_sha256=snapshot.calendar_source_sha256,
        knowledge_utc_ns=RECEIVED - 4,
        universe_id="strict-universe",
        session_dates=[SESSION],
    )
    assert alternate.corporate_action_snapshot_digest == (
        early.corporate_action_snapshot_digest
    )
    assert alternate.reference_artifact_sha256 != early.reference_artifact_sha256

    with pytest.raises(ValueError, match="session|calendar"):
        _bundle(
            tmp_path / "wrong-calendar",
            coordinated=True,
            wrong_calendar=True,
        )
