#!/usr/bin/env python3
"""QUANT quantitative research (Python).

Research only. Accounting, costs, risk and order decisions live in the C++
trading runtime. This module computes signal statistics and multiple-testing
diagnostics without manufacturing orders, fills or executable P&L.

Labels: VERIFIED = observed, ESTIMATED = modelled, INCONCLUSIVE = insufficient
evidence, NOT IMPLEMENTED = absent.

An optional offline W1 resolver annotates dataset/feature records; no live
qualification is claimed and C++/q/journal integration is FUTURE WORK.

Persistent experiment registration is opt-in only: ``analyze`` uses a null
sink unless a caller supplies a sink explicitly. No live qualification is
claimed by any registration.

Production REAL_DATA_RESEARCH admission is performed by a separate external
verifier service. No token, trust root, evidence flag or approval callback in
this process can qualify data here: analysis emits only SYNTHETIC_OR_UNVERIFIED
records. NO TRADE.

Usage:
    python3 python/research.py [--data data/cache/history] [--out data/reports]
    python3 python/research.py --self-test
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import itertools
import json
import math
import random
import statistics
import subprocess
import sys
import tempfile
from collections.abc import Callable
from numbers import Real
from pathlib import Path
from types import ModuleType
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
_registry_service = importlib.import_module("instrument_registry_service")
_provenance = importlib.import_module("data_provenance")
_provenance_research = importlib.import_module("research_provenance")

DataClassification = _provenance.DataClassification
ExperimentAuthorization = _provenance.ExperimentAuthorization
SIMULATED_CLASSES = _provenance.SIMULATED_CLASSES
REAL_SOURCE_CLASSES = _provenance.REAL_SOURCE_CLASSES
REFERENCE_ONLY_CLASSES = _provenance.REFERENCE_ONLY_CLASSES
require_real_source = _provenance.require_real_source
configuration_digest = _provenance.configuration_digest
is_sha256_hex = _provenance.is_sha256_hex
weakest_classification = _provenance.weakest_classification
CLASSIFICATION_RANK = _provenance.CLASSIFICATION_RANK
# Offline library types are re-exported for provenance tooling and tests only;
# they are not an in-process admission path.
BoundDatasetEvidence = _provenance_research.BoundDatasetEvidence
VerifiedArtifact = _provenance_research.VerifiedArtifact
verify_capture_artifact = _provenance_research.verify_capture_artifact
bind_dataset_evidence = _provenance_research.bind_dataset_evidence
is_production_trust_root = _provenance_research.is_production_trust_root
PRODUCTION_TRUST_ROOT = _provenance_research.PRODUCTION_TRUST_ROOT


def _register_sibling(name: str, filename: str) -> None:
    """Register one research sibling by path before importing it by name."""
    if name in sys.modules:
        return
    sibling = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(name, sibling)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)


_register_sibling("quant_research_dataset", "research_dataset.py")
_register_sibling("quant_research_experiments", "research_experiments.py")
_dataset: ModuleType = importlib.import_module("quant_research_dataset")
_experiments: ModuleType = importlib.import_module("quant_research_experiments")

ValidatedDataset = _dataset.ValidatedDataset
DatasetProvenance = _dataset.DatasetProvenance
dataset_provenance = _dataset.dataset_provenance
parse_iso_date = _dataset.parse_iso_date
canonical_digest = _dataset.canonical_digest
load_history_with_errors = _dataset.load_history_with_errors
load_universe_status = _dataset.load_universe_status
load_session_calendar = _dataset.load_session_calendar
verify_history_manifest = _dataset.verify_history_manifest
load_history = _dataset.load_history
load_history_validated = _dataset.load_history_validated
dataset_quality = _dataset.dataset_quality
point_in_time_universe = _dataset.point_in_time_universe

ExperimentSink = _experiments.ExperimentSink
NullExperimentSink = _experiments.NullExperimentSink
InMemoryExperimentSink = _experiments.InMemoryExperimentSink
FileExperimentSink = _experiments.FileExperimentSink
experiment_configuration = _experiments.experiment_configuration
experiment_record = _experiments.experiment_record
registration_summary = _experiments.registration_summary
classification_value = _experiments.classification_value
SEED = _experiments.SEED
TRIALS = _experiments.TRIALS

# Research constants (ESTIMATED). They are not trading parameters.
KDBX_WHITELIST = (
    ".quant.counts[]",
    ".quant.state[]",
    ".quant.featureTable[]",
    ".quant.dbStatus[]",
)
KDBX_DEFAULT_HOST = "127.0.0.1"
KDBX_DEFAULT_PORT = 5001

HOLDING_SESSIONS = 5
PURGE_SESSIONS = 2
EMBARGO_SESSIONS = 5
TRAIN_WINDOW = 180
TEST_WINDOW = 40
MIN_HISTORY = 130
BOOTSTRAP_DRAWS = 1000


def features(rows: list[dict[str, float]], index: int) -> dict[str, float]:
    """Features computed strictly from rows[:index+1] (no lookahead)."""
    window = rows[: index + 1]
    close = [row["close"] for row in window]
    volume = [row["volume"] for row in window]

    def ret(periods: int) -> float:
        """Return the simple return over the requested lag."""
        if len(close) <= periods or close[-1 - periods] <= 0:
            return 0.0
        return close[-1] / close[-1 - periods] - 1.0

    recent = close[-20:]
    return_source = close[-21:] if len(close) >= 21 else close
    returns = [
        return_source[i] / return_source[i - 1] - 1.0
        for i in range(1, len(return_source))
        if return_source[i - 1] > 0
    ]
    vols = volume[-20:]
    avg_volume = statistics.fmean(vols) if vols else 0.0
    vwap_window = window[-20:]
    typical = [
        (row["high"] + row["low"] + row["close"]) / 3.0 for row in vwap_window
    ]
    weighted = sum(
        price * size for price, size in zip(typical, volume[-20:], strict=False)
    )
    daily_vwap = weighted / sum(vols) if sum(vols) > 0 else close[-1]
    sma20 = statistics.fmean(recent) if recent else 0.0
    sma60 = statistics.fmean(close[-60:]) if len(close) >= 60 else 0.0
    sma120 = statistics.fmean(close[-120:]) if len(close) >= 120 else 0.0
    checks = 1 + int(len(close) >= 60) + int(len(close) >= 120)
    bullish = int(close[-1] > sma20)
    if len(close) >= 60:
        bullish += int(sma20 > sma60)
    if len(close) >= 120:
        bullish += int(sma20 > sma120)
    last20 = window[-20:]
    high = max(row["high"] for row in last20)
    low = min(row["low"] for row in last20)
    span = high - low
    breakout = (close[-1] - low) / span * 2 - 1 if span > 0 else 0.0
    # Canonical feature contract (version 2):
    #   returns: P_t/P_(t-n)-1 from sessions available at time t;
    #   vol20:   population standard deviation (divide by n) of the last 20
    #            daily simple returns, matching C++ StdDev and q dev/mdev;
    #   vwap_dev: deviation from the daily volume-weighted typical-price
    #            proxy, not intraday VWAP;
    #   valid:   false until the 21-session warm-up is complete. Unavailable
    #            features are reported through validity metadata, never as a
    #            silently valid zero.
    warmup_complete = len(close) >= 21
    return {
        "valid": warmup_complete,
        "validity_reason": (
            "READY" if warmup_complete else "INSUFFICIENT_HISTORY"
        ),
        "ret5": ret(5),
        "ret20": ret(20),
        "ret60": ret(60),
        "ret120": ret(120),
        "vol20": statistics.pstdev(returns[-20:]) if returns else 0.0,
        "volume_surprise": (
            (vols[-1] / avg_volume - 1) if avg_volume > 0 else 0.0
        ),
        "trend": bullish / checks,
        "breakout": max(-1.0, min(1.0, breakout)),
        "vwap_dev": (close[-1] / daily_vwap - 1) if daily_vwap > 0 else 0.0,
    }


def feature_history(
    rows: list[dict[str, float]], resolver=None, symbol="", observed_at=""
) -> list[dict[str, float]]:
    """Point-in-time features with availability at the next observed session."""
    result = []
    for index, _row in enumerate(rows):
        item = features(rows, index)
        if resolver is not None:
            item = _registry_service.annotate_record(
                item, resolver, symbol, str(rows[index]["date"]), observed_at
            )
        item["index"] = index
        # The final observed session has no known subsequent exchange
        # boundary in this dataset, so its availability is explicitly
        # unavailable rather than silently pointing at itself.
        item["availability_index"] = (
            index + 1 if index + 1 < len(rows) else None
        )
        item["date"] = rows[index]["date"]
        result.append(item)
    return result


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    """Bound a value to the inclusive numeric range."""
    return max(low, min(high, value))


def score_momentum(f: dict[str, float]) -> float:
    """Score an instrument by short-horizon price momentum."""
    raw = (
        0.15 * f["ret5"]
        + 0.25 * f["ret20"]
        + 0.35 * f["ret60"]
        + 0.25 * f["ret120"]
    )
    return clamp(raw / max(f["vol20"], 0.005) * 0.05)


def score_trend(f: dict[str, float]) -> float:
    """Score an instrument by medium-horizon trend strength."""
    return clamp((f["trend"] - 0.5) * 2 + f["breakout"] * 0.3)


def score_breakout(f: dict[str, float]) -> float:
    """Score an instrument by range-breakout position."""
    return clamp(
        f["breakout"] * 0.6
        + clamp(f["volume_surprise"], -1, 2) * 0.2
        + clamp(f["vwap_dev"] * 20, -1, 1) * 0.2
    )


STRATEGIES: dict[str, Callable[[dict[str, float]], float]] = {
    "momentum_5_20_60_120": score_momentum,
    "time_series_trend": score_trend,
    "volume_breakout": score_breakout,
    "ensemble": lambda f: clamp(
        0.30 * score_momentum(f)
        + 0.22 * score_trend(f)
        + 0.18 * score_breakout(f)
        + 0.12 * (score_momentum(f) - 0.0)
        + 0.10 * 1.0
        - 0.08 * 0.12
    ),
}
BASELINES = ("no_trade",)


def spearman(xs: list[float], ys: list[float]) -> float:
    """Rank correlation via average ranks. ESTIMATED diagnostic."""
    if len(xs) < 8 or len(ys) != len(xs):
        return 0.0

    def ranks(values: list[float]) -> list[float]:
        """Return ascending cross-sectional ranks without ties."""
        order = sorted(range(len(values)), key=lambda i: values[i])
        out = [0.0] * len(values)
        position = 0
        while position < len(order):
            end = position + 1
            while (
                end < len(order)
                and values[order[end]] == values[order[position]]
            ):
                end += 1
            average = (position + end - 1) / 2 + 1
            for i in range(position, end):
                out[order[i]] = average
            position = end
        return out

    rx, ry = ranks(xs), ranks(ys)
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    numerator = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=False))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    return numerator / (dx * dy) if dx > 0 and dy > 0 else 0.0


def forward_return(
    rows: list[dict[str, float]], index: int, sessions: int
) -> float:
    """Return the realized return over the forward horizon."""
    end = min(index + sessions, len(rows) - 1)
    if end <= index or rows[index]["close"] <= 0:
        return 0.0
    return rows[end]["close"] / rows[index]["close"] - 1.0


def walk_forward_ic(
    history: dict[str, list[dict[str, float]]],
    score_fn: Callable[[dict[str, float]], float],
) -> dict[str, float]:
    """Purged, embargoed walk-forward information coefficient (ESTIMATED).

    At each decision date, rank all instruments by score and correlate with
    their next HOLDING_SESSIONS return. Purge and embargo prevent overlap.
    """
    dates: dict[str, int] = {}
    for rows in history.values():
        for row in rows:
            dates[row["date"]] = dates.get(row["date"], 0) + 1
    ordered = sorted(dates)
    ics: list[float] = []
    output: dict[str, float] = {}
    folds = 0
    start = TRAIN_WINDOW
    while start + TEST_WINDOW + HOLDING_SESSIONS < len(ordered):
        test_dates = ordered[start + PURGE_SESSIONS : start + TEST_WINDOW]
        xs: list[float] = []
        ys: list[float] = []
        for session_date in test_dates:
            scores: list[float] = []
            returns: list[float] = []
            for symbol, rows in history.items():
                if symbol in ("NIFTY 50", "INDIA VIX"):
                    continue
                positions = [
                    i
                    for i, row in enumerate(rows)
                    if row["date"] == session_date
                ]
                if not positions:
                    continue
                i = positions[0]
                if i < MIN_HISTORY:
                    continue
                scores.append(score_fn(features(rows, i)))
                returns.append(forward_return(rows, i, HOLDING_SESSIONS))
            if len(scores) >= 5:
                xs.extend(scores)
                ys.extend(returns)
        if len(xs) >= 20:
            ics.append(spearman(xs, ys))
            folds += 1
        start += TEST_WINDOW + EMBARGO_SESSIONS
    if ics:
        output = {
            "folds": folds,
            "mean_ic": statistics.fmean(ics),
            "ic_std": statistics.stdev(ics) if len(ics) > 1 else 0.0,
            "positive_folds": sum(1 for value in ics if value > 0),
            "observations": len(ics),
            "fold_ics": ics,
        }
    else:
        output = {
            "folds": 0,
            "mean_ic": 0.0,
            "ic_std": 0.0,
            "positive_folds": 0,
            "observations": 0,
            "fold_ics": [],
        }
    return output


def forward_label(
    rows: list[dict[str, float]], index: int, sessions: int
) -> float | None:
    """Executable forward label; None when the horizon is censored."""
    if sessions <= 0 or index + sessions >= len(rows):
        return None
    base = rows[index]["close"]
    if base <= 0 or not math.isfinite(base):
        return None
    end = rows[index + sessions]["close"]
    if end <= 0 or not math.isfinite(end):
        return None
    return end / base - 1.0


def spearman_strict(xs: list[float], ys: list[float]) -> float | None:
    """Rank correlation that reports UNDEFINED instead of a fabricated zero."""
    if len(xs) != len(ys) or len(xs) < 4:
        return None
    if not all(math.isfinite(v) for v in xs + ys):
        return None
    value = spearman(xs, ys)
    return value if math.isfinite(value) else None


def cross_sectional_spread_returns(
    history: dict[str, list[dict[str, float]]],
    score_fn: Callable[[dict[str, float]], float],
    horizon: int = HOLDING_SESSIONS,
    eligible: dict[str, list[str]] | None = None,
) -> list[float]:
    """Gross top-minus-bottom spread returns; no execution costs included."""
    by_date: dict[str, list[tuple[float, float]]] = {}
    for symbol, rows in history.items():
        if symbol in ("NIFTY 50", "INDIA VIX"):
            continue
        for index, row in enumerate(rows):
            if index < MIN_HISTORY:
                continue
            if eligible is not None and symbol not in eligible.get(
                row["date"], []
            ):
                continue
            label = forward_label(rows, index, horizon)
            if label is None:
                continue
            score = score_fn(features(rows, index))
            if math.isfinite(score):
                by_date.setdefault(row["date"], []).append((score, label))
    spreads: list[float] = []
    for session_date in sorted(by_date):
        values = by_date[session_date]
        if len(values) < 6:
            continue
        values.sort(key=lambda item: item[0])
        cutoff = len(values) // 2
        top = statistics.fmean(label for _score, label in values[cutoff:])
        bottom = statistics.fmean(label for _score, label in values[:cutoff])
        spreads.append(top - bottom)
    return spreads


def daily_cross_sectional_ic(
    history: dict[str, list[dict[str, float]]],
    score_fn: Callable[[dict[str, float]], float],
    horizon: int = HOLDING_SESSIONS,
    min_instruments: int = 5,
    eligible: dict[str, list[str]] | None = None,
) -> dict:
    """Daily Spearman IC across the eligible universe for each decision date.

    A label is included only when the full forward horizon exists. Censored
    observations are excluded, never replaced with zero.
    """
    by_date: dict[str, dict[str, tuple[int, dict[str, float]]]] = {}
    for symbol, rows in history.items():
        if symbol in ("NIFTY 50", "INDIA VIX"):
            continue
        for index, row in enumerate(rows):
            if index < MIN_HISTORY:
                continue
            if eligible is not None and symbol not in eligible.get(
                row["date"], []
            ):
                continue
            by_date.setdefault(row["date"], {})[symbol] = (
                index,
                row,
            )
    daily: list[float] = []
    daily_dates: list[str] = []
    coverage: list[int] = []
    for session_date in sorted(by_date):
        scores: list[float] = []
        labels: list[float] = []
        for symbol, (index, _row) in by_date[session_date].items():
            rows = history[symbol]
            label = forward_label(rows, index, horizon)
            if label is None:
                continue
            score = score_fn(features(rows, index))
            if not math.isfinite(score):
                continue
            scores.append(score)
            labels.append(label)
        if len(scores) < min_instruments:
            continue
        value = spearman_strict(scores, labels)
        if value is None:
            continue
        daily.append(value)
        daily_dates.append(session_date)
        coverage.append(len(scores))
    if not daily:
        return {
            "observations": 0,
            "mean_ic": 0.0,
            "median_ic": 0.0,
            "ic_std": 0.0,
            "coverage": 0,
            "effective_sample_size": 0,
            "daily_ics": [],
            "dates": [],
            "status": "UNDEFINED",
        }
    return {
        "observations": len(daily),
        "mean_ic": statistics.fmean(daily),
        "median_ic": statistics.median(daily),
        "ic_std": (statistics.stdev(daily) if len(daily) > 1 else 0.0),
        "coverage": min(coverage),
        "effective_sample_size": sum(coverage),
        "daily_ics": daily,
        "dates": daily_dates,
        "status": "CALCULATED",
    }


def cscv_pbo(performance: list[list[float]], max_splits: int = 256) -> dict:
    """Combinatorially Symmetric Cross-Validation probability of overfitting.

    Rows are candidate configurations; columns are out-of-sample periods.
    For every symmetric half-split the best in-sample configuration is chosen
    and its out-of-sample logit rank is accumulated. PBO is the fraction of
    logits that are non-positive.
    """
    if len(performance) < 2 or len(performance[0]) < 4:
        return {"status": "UNDEFINED", "pbo": 1.0, "splits": 0}
    width = len(performance[0])
    if any(len(row) != width for row in performance):
        return {"status": "INVALID_INPUT", "pbo": 1.0, "splits": 0}
    # Bound the combinatorial space explicitly. A full CSCV over hundreds of
    # periods is intractable; the declared subset is recorded in the result.
    columns = (
        list(range(width))
        if width <= 12
        else [round(i * (width - 1) / 11) for i in range(12)]
    )
    combinations = list(itertools.combinations(columns, len(columns) // 2))
    if len(combinations) > max_splits:
        step = max(1, len(combinations) // max_splits)
        combinations = combinations[::step][:max_splits]
    logits: list[float] = []
    count = len(performance)
    for train_columns in combinations:
        test_columns = [i for i in columns if i not in train_columns]
        in_sample = [
            statistics.fmean(row[i] for i in train_columns)
            for row in performance
        ]
        out_sample = [
            statistics.fmean(row[i] for i in test_columns)
            for row in performance
        ]
        winner = max(range(count), key=lambda i, values=in_sample: values[i])
        final_rank = (
            sum(1 for value in out_sample if value < out_sample[winner]) + 1
        )
        probability = final_rank / (count + 1)
        if probability <= 0.0 or probability >= 1.0:
            continue
        logits.append(math.log(probability / (1.0 - probability)))
    if not logits:
        return {"status": "UNDEFINED", "pbo": 1.0, "splits": 0}
    return {
        "status": "CALCULATED",
        "pbo": sum(1 for value in logits if value <= 0.0) / len(logits),
        "splits": len(logits),
        "mean_logit": statistics.fmean(logits),
        "periods_used": len(columns),
        "periods_total": width,
    }


def deflated_sharpe_ratio(returns: list[float], trials: int) -> dict:
    """Deflated Sharpe ratio probability under multiple testing.

    Uses per-observation Sharpe, skew and excess kurtosis, and the expected
    maximum Sharpe over the declared trial universe. Returns a probability,
    not a heuristic haircut.
    """
    n = len(returns)
    if n < 4 or trials < 1 or not all(math.isfinite(v) for v in returns):
        return {"status": "UNDEFINED", "dsr": 0.0}
    mean = statistics.fmean(returns)
    sigma = statistics.pstdev(returns)
    if sigma <= 0.0:
        return {"status": "UNDEFINED", "dsr": 0.0}
    sr = mean / sigma
    log_trials = math.log(trials)
    expected_max = math.sqrt(2.0 * log_trials)
    if expected_max > 0.0:
        expected_max -= (0.5772156649 + math.log(4.0 * math.pi)) / (
            2.0 * expected_max
        )
    sr_zero = expected_max / math.sqrt(n)
    centered = [value - mean for value in returns]
    skew = sum(value**3 for value in centered) / n / sigma**3
    kurtosis = sum(value**4 for value in centered) / n / sigma**4
    variance = 1.0 - skew * sr + (kurtosis - 1.0) / 4.0 * sr**2
    if variance <= 0.0:
        return {"status": "UNDEFINED", "dsr": 0.0}
    z = (sr - sr_zero) * math.sqrt(max(1, n - 1)) / math.sqrt(variance)
    return {
        "status": "CALCULATED",
        "dsr": statistics.NormalDist().cdf(z),
        "observed_sharpe": sr,
        "expected_max_sharpe": sr_zero,
        "trials": trials,
        "observations": n,
    }


def block_bootstrap_ci(
    values: list[float], block_length: int = 5, draws: int = 2000
) -> list[float]:
    """Moving-block bootstrap CI for serially dependent daily statistics."""
    n = len(values)
    if n < 4 or block_length < 1 or block_length >= n or draws < 100:
        return [0.0, 0.0, 0.0]
    rng = random.Random(SEED)
    blocks = n // block_length
    means: list[float] = []
    for _ in range(draws):
        sample: list[float] = []
        for _ in range(blocks):
            start = rng.randrange(0, n - block_length + 1)
            sample.extend(values[start : start + block_length])
        means.append(statistics.fmean(sample))
    means.sort()
    return [
        means[int(0.025 * draws)],
        means[draws // 2],
        means[int(0.975 * draws) - 1],
    ]


def hac_standard_error(values: list[float], lags: int = 5) -> float:
    """Newey-West HAC standard error of the mean."""
    n = len(values)
    if n < 4 or lags < 0 or lags >= n:
        return 0.0
    mean = statistics.fmean(values)
    centered = [value - mean for value in values]
    variance = sum(value * value for value in centered) / n
    for lag in range(1, lags + 1):
        weight = 1.0 - lag / (lags + 1.0)
        autocov = (
            sum(centered[i] * centered[i - lag] for i in range(lag, n)) / n
        )
        variance += 2.0 * weight * autocov
    return math.sqrt(max(0.0, variance) / n)


def split_development_holdout(
    history: dict[str, list[dict[str, float]]], holdout_sessions: int = 20
) -> tuple[
    dict[str, list[dict[str, float]]],
    dict[str, list[dict[str, float]]],
    list[str],
]:
    """Seal the final sessions before any strategy selection occurs."""
    dates = sorted({row["date"] for rows in history.values() for row in rows})
    holdout_dates = dates[-holdout_sessions:] if holdout_sessions else []
    cutoff = holdout_dates[0] if holdout_dates else None
    development: dict[str, list[dict[str, float]]] = {}
    holdout: dict[str, list[dict[str, float]]] = {}
    for symbol, rows in history.items():
        development[symbol] = [
            row for row in rows if cutoff is None or row["date"] < cutoff
        ]
        holdout[symbol] = [
            row for row in rows if cutoff is not None and row["date"] >= cutoff
        ]
    return development, holdout, holdout_dates


def select_on_development(
    development: dict[str, list[dict[str, float]]],
) -> tuple[str, dict[str, dict]]:
    """Choose one strategy using development data only."""
    stats: dict[str, dict] = {}
    for name, score_fn in STRATEGIES.items():
        stats[name] = daily_cross_sectional_ic(development, score_fn)
    best = max(
        stats.items(),
        key=lambda item: item[1].get("mean_ic", 0.0),
        default=("none", {}),
    )
    return best[0], stats


def purged_walk_forward(
    history: dict[str, list[dict[str, float]]],
    score_fn: Callable[[dict[str, float]], float],
    train_window: int = 130,
    test_window: int = 20,
    purge_sessions: int = HOLDING_SESSIONS,
    embargo_sessions: int = HOLDING_SESSIONS,
    final_holdout: int = 20,
) -> dict:
    """Chronological train/select/test with purge and embargo."""
    dates = sorted({row["date"] for rows in history.values() for row in rows})
    usable_dates = (
        dates[: len(dates) - final_holdout] if final_holdout else dates
    )
    scores: dict[str, dict[str, float]] = {}
    labels: dict[str, dict[str, float]] = {}
    for symbol, rows in history.items():
        if symbol in ("NIFTY 50", "INDIA VIX"):
            continue
        scores[symbol] = {}
        labels[symbol] = {}
        for index, row in enumerate(rows):
            label = forward_label(rows, index, HOLDING_SESSIONS)
            if index >= MIN_HISTORY and label is not None:
                value = score_fn(features(rows, index))
                if math.isfinite(value):
                    scores[symbol][row["date"]] = value
                    labels[symbol][row["date"]] = label
    folds: list[dict] = []
    start = train_window
    fold_number = 0
    while start + test_window <= len(usable_dates):
        test_dates = usable_dates[start : start + test_window]
        train_end = max(0, start - purge_sessions)
        train_dates = usable_dates[:train_end]
        selected = [
            symbol
            for symbol, series in scores.items()
            if len(set(train_dates) & set(series)) >= 5
        ]
        fold_ics: list[float] = []
        fold_scores: list[float] = []
        fold_labels: list[float] = []
        for session_date in test_dates:
            xs = [
                scores[s][session_date]
                for s in selected
                if session_date in scores[s]
            ]
            ys = [
                labels[s][session_date]
                for s in selected
                if session_date in labels[s]
            ]
            if len(xs) >= 5:
                ic = spearman_strict(xs, ys)
                if ic is not None:
                    fold_ics.append(ic)
            for symbol in selected:
                if (
                    session_date in scores[symbol]
                    and session_date in labels[symbol]
                ):
                    fold_scores.append(scores[symbol][session_date])
                    fold_labels.append(labels[symbol][session_date])
        fold_ics_global = spearman_strict(fold_scores, fold_labels)
        folds.append(
            {
                "fold": fold_number,
                "train_dates": len(train_dates),
                "test_dates": len(test_dates),
                "purged": purge_sessions,
                "embargoed": embargo_sessions,
                "selected_instruments": len(selected),
                "daily_ic": statistics.fmean(fold_ics) if fold_ics else 0.0,
                "pooled_ic": (
                    fold_ics_global if fold_ics_global is not None else 0.0
                ),
            }
        )
        fold_number += 1
        start += test_window + embargo_sessions
    if not folds:
        return {
            "status": "UNDEFINED",
            "folds": [],
            "holdout_sessions": final_holdout,
        }
    return {
        "status": "CALCULATED",
        "folds": folds,
        "mean_ic": statistics.fmean(f["daily_ic"] for f in folds),
        "holdout_sessions": final_holdout,
        "holdout_used_for_selection": False,
        "protocol": "chronological purged walk-forward with embargo",
    }


def _score_label_maps(
    history: dict[str, list[dict[str, float]]],
    score_fn: Callable[[dict[str, float]], float],
) -> dict[str, dict[str, tuple[float, float]]]:
    """Compute finite score-label pairs per symbol and date."""
    result: dict[str, dict[str, tuple[float, float]]] = {}
    for symbol, rows in history.items():
        if symbol in ("NIFTY 50", "INDIA VIX"):
            continue
        result[symbol] = {}
        for index, row in enumerate(rows):
            label = forward_label(rows, index, HOLDING_SESSIONS)
            if index < MIN_HISTORY or label is None:
                continue
            score = score_fn(features(rows, index))
            if math.isfinite(score):
                result[symbol][row["date"]] = (score, label)
    return result


def _ic_for_dates(
    maps: dict[str, dict[str, tuple[float, float]]],
    dates: list[str],
    min_instruments: int = 5,
) -> list[float]:
    """Compute per-session Spearman IC over the requested dates only."""
    daily: list[float] = []
    for session_date in dates:
        xs: list[float] = []
        ys: list[float] = []
        for series in maps.values():
            if session_date not in series:
                continue
            score, label = series[session_date]
            xs.append(score)
            ys.append(label)
        if len(xs) < min_instruments:
            continue
        ic = spearman_strict(xs, ys)
        if ic is not None:
            daily.append(ic)
    return daily


def fold_bootstrap_ci(
    fold_values: list[list[float]], draws: int = BOOTSTRAP_DRAWS
) -> list[float]:
    """Bootstrap by whole folds so outer-test boundaries are preserved."""
    if not fold_values:
        return [0.0, 0.0, 0.0]
    rng = random.Random(SEED)
    means = []
    for _ in range(draws):
        sample = [
            fold_values[rng.randrange(len(fold_values))] for _ in fold_values
        ]
        values = [value for fold in sample for value in fold]
        means.append(statistics.fmean(values) if values else 0.0)
    means.sort()
    return [
        means[int(0.025 * draws)],
        means[draws // 2],
        means[int(0.975 * draws) - 1],
    ]


def populate_outer_test_report(report: dict, nested: dict) -> None:
    """Derive every OOS statistic exclusively from nested outer-test rows."""
    for name in STRATEGIES:
        selected_folds = [
            fold
            for fold in nested.get("folds", [])
            if fold["selected_strategy"] == name
        ]
        fold_ics = [fold["test_ic"] for fold in selected_folds]
        oos_values = [value for fold in fold_ics for value in fold]
        per_fold = [fold["test_mean_ic"] for fold in selected_folds]
        oos = {
            "scope": "OUTER_TEST_ONLY",
            "folds_selected": len(selected_folds),
            "observations": len(oos_values),
            "fold_ics": fold_ics,
            "mean_ic": statistics.fmean(per_fold) if per_fold else None,
            "ic_std": (
                statistics.stdev(per_fold) if len(per_fold) > 1 else 0.0
            ),
            "positive_folds": sum(
                1 for value in per_fold if value and value > 0
            ),
            "ic_bootstrap_95ci": fold_bootstrap_ci(fold_ics),
            "ic_hac_se": hac_standard_error(per_fold),
        }
        mean_ic = oos["mean_ic"]
        oos["deflated_mean_ic"] = (
            deflated(mean_ic, TRIALS, max(1, len(per_fold)))
            if mean_ic is not None
            else None
        )
        target = report["walk_forward"][name]
        descriptive = dict(target)
        descriptive["scope"] = "DEVELOPMENT_DESCRIPTIVE"
        target["development_descriptive"] = descriptive
        target["outer_test"] = oos
        target["folds"] = len(selected_folds)
        target["fold_ics"] = oos_values
        target["scope"] = "OUT_OF_SAMPLE_FOLDS"
        target["oos_status"] = (
            "CALCULATED" if len(selected_folds) >= 3 else "INSUFFICIENT_FOLDS"
        )
        target["mean_ic"] = mean_ic
        target["ic_std"] = oos["ic_std"]
        target["positive_folds"] = oos["positive_folds"]
        target["ic_bootstrap_95ci"] = oos["ic_bootstrap_95ci"]
        target["ic_hac_se"] = oos["ic_hac_se"]
        target["deflated_mean_ic"] = oos["deflated_mean_ic"]
        for field in ("dsr", "gross_spread_mean", "gross_spread_observations"):
            target.pop(field, None)
        all_folds = nested.get("folds", [])
        all_values = [value for fold in all_folds for value in fold["test_ic"]]
        target["all_fold_count"] = len(all_folds)
        target["all_observation_count"] = len(all_values)


def nested_walk_forward(
    development: dict[str, list[dict[str, float]]],
    strategies: dict[str, Callable[[dict[str, float]], float]] | None = None,
    train_window: int = 130,
    test_window: int = 20,
    purge_sessions: int = HOLDING_SESSIONS,
    embargo_sessions: int = HOLDING_SESSIONS,
) -> dict[str, Any]:
    """Run selection strictly inside each outer training window."""
    universe = strategies if strategies is not None else STRATEGIES
    dates = sorted(
        {row["date"] for rows in development.values() for row in rows}
    )
    maps = {
        name: _score_label_maps(development, fn)
        for name, fn in universe.items()
    }
    folds: list[dict[str, Any]] = []
    start = train_window
    while start + test_window <= len(dates):
        train_dates = dates[: max(0, start - purge_sessions)]
        test_dates = dates[start : start + test_window]
        train_ics = {
            name: _ic_for_dates(maps[name], train_dates) for name in universe
        }
        means = {
            name: statistics.fmean(values) if values else None
            for name, values in train_ics.items()
        }
        eligible_names = [
            name for name, value in means.items() if value is not None
        ]
        selected = (
            max(eligible_names, key=lambda name: means[name])
            if eligible_names
            else "none"
        )
        oos_ic = (
            _ic_for_dates(maps[selected], test_dates)
            if selected != "none"
            else []
        )
        folds.append(
            {
                "fold": len(folds),
                "train_sessions": len(train_dates),
                "test_sessions": len(test_dates),
                "purged": purge_sessions,
                "embargoed": embargo_sessions,
                "train_mean_ic": means,
                "selected_strategy": selected,
                "test_ic": oos_ic,
                "daily_ic": (statistics.fmean(oos_ic) if oos_ic else 0.0),
                "test_mean_ic": statistics.fmean(oos_ic) if oos_ic else None,
            }
        )
        start += test_window + embargo_sessions
    if not folds:
        return {"status": "UNDEFINED", "folds": []}
    oos_values = [value for fold in folds for value in fold["test_ic"]]
    selected_values = [
        value
        for fold in folds
        if fold["selected_strategy"] != "none"
        for value in fold["test_ic"]
    ]
    return {
        "status": "CALCULATED",
        "protocol": "nested chronological purged walk-forward",
        "selection_scope": "training window only, per outer fold",
        "evaluation_scope": "outer test window only",
        "folds": folds,
        "outer_test_observations": len(oos_values),
        "outer_test_mean_ic": (
            statistics.fmean(oos_values) if oos_values else None
        ),
        "selected_strategy_test_mean_ic": (
            statistics.fmean(selected_values) if selected_values else None
        ),
        "selected_strategy_test_observations": len(selected_values),
        "selection_counts": {
            name: sum(1 for fold in folds if fold["selected_strategy"] == name)
            for name in universe
        },
        "full_trial_matrix": [
            fold["train_mean_ic"].get(name) or 0.0
            for fold in folds
            for name in universe
        ],
    }


def _stationary_bootstrap_indices(
    observations: int, block_length: int, rng: random.Random
) -> list[int]:
    """Draw Politis-Romano stationary-bootstrap indices in time order.

    A new uniformly located block starts with probability ``1/block_length``;
    otherwise the next chronological observation is used, wrapping at the end.
    The same index path must be applied to every trial to retain both serial
    and cross-sectional dependence. Unit blocks are the iid special case.
    """
    if block_length == 1:
        return [rng.randrange(observations) for _ in range(observations)]
    index = rng.randrange(observations)
    indices: list[int] = []
    for position in range(observations):
        if position > 0 and rng.random() < 1.0 / block_length:
            index = rng.randrange(observations)
        indices.append(index)
        index = (index + 1) % observations
    return indices


def _selection_test_failure(status: str, reason: str) -> dict:
    """Keep unavailable and invalid results distinguishable from p-values."""
    return {
        "status": status,
        "reason": reason,
        "white_rc_pvalue": None,
        "hansen_spa_pvalue": None,
    }


def selection_test_status(
    trial_matrix: list[list[float]] | None,
    *,
    draws: int = BOOTSTRAP_DRAWS,
    block_length: int = 5,
    seed: int = SEED,
) -> dict:
    """Calculate White RC and consistent Hansen SPA p-values.

    Rows are trials and columns are chronologically ordered performance
    observations; larger performance is better. In the absence of a separately
    registered benchmark, the benchmark is the cross-sectional mean at each
    time. Relative loss is benchmark performance minus trial performance, so
    its negative (trial minus benchmark) is the advantage used below.

    White's Reality Check max-statistic uses advantages centered at every
    trial's full-sample mean. Hansen's consistent SPA (SPA-C) studentizes with
    Bartlett-HAC standard errors (``block_length - 1`` lags), recomputed in each
    bootstrap sample, and recenters only trials satisfying Hansen's
    ``-sqrt(2 * log(log(n)))`` standard-error relevance bound. A degenerate
    bootstrap variance falls back to the corresponding full-sample scale. For
    a degenerate full sample, a local floating-point scale preserves the
    zero-variance limit instead of discarding the trial or inventing variance.

    Dependence is handled by a circular stationary bootstrap (Politis and
    Romano, 1994) with the requested expected block length. Each draw resamples
    whole time vectors synchronously across trials. The local deterministic
    random generator never mutates global random state. P-values are the
    fraction of bootstrap max-statistics greater than or equal to the observed
    statistic. Including ties is conservative for discrete and degenerate
    bootstrap distributions; in particular, identical trials yield p-value 1.

    These are numerical multiple-testing diagnostics for the supplied matrix,
    not evidence of production readiness or strategy promotion. See White
    (2000), Hansen (2005), and Politis and Romano (1994) for the methods.
    """
    if trial_matrix is None:
        return _selection_test_failure(
            "UNAVAILABLE", "complete trial performance matrix not registered"
        )
    if not isinstance(trial_matrix, (list, tuple)):
        return _selection_test_failure(
            "INVALID_INPUT", "trial matrix must be a rectangular numeric matrix"
        )
    if not trial_matrix:
        return _selection_test_failure(
            "UNAVAILABLE", "complete trial performance matrix not registered"
        )
    if not all(isinstance(row, (list, tuple)) for row in trial_matrix):
        return _selection_test_failure(
            "INVALID_INPUT", "every trial must be a numeric observation sequence"
        )

    observations = len(trial_matrix[0])
    if any(len(row) != observations for row in trial_matrix):
        return _selection_test_failure(
            "INVALID_INPUT", "trial matrix must be rectangular"
        )
    matrix: list[list[float]] = []
    for trial_index, row in enumerate(trial_matrix):
        converted: list[float] = []
        for time_index, value in enumerate(row):
            if isinstance(value, bool) or not isinstance(value, Real):
                return _selection_test_failure(
                    "INVALID_INPUT",
                    "trial matrix values must be real numbers; "
                    f"invalid value at trial {trial_index}, time {time_index}",
                )
            try:
                numeric = float(value)
            except (OverflowError, TypeError, ValueError):
                return _selection_test_failure(
                    "INVALID_INPUT",
                    "trial matrix values must be finite real numbers; "
                    f"invalid value at trial {trial_index}, time {time_index}",
                )
            if not math.isfinite(numeric):
                return _selection_test_failure(
                    "INVALID_INPUT",
                    "trial matrix values must be finite; "
                    f"invalid value at trial {trial_index}, time {time_index}",
                )
            converted.append(numeric)
        matrix.append(converted)

    trials = len(matrix)
    if trials < 8 or observations < 8:
        return _selection_test_failure(
            "UNAVAILABLE",
            "complete trial performance matrix requires at least 8 trials "
            "and 8 chronological observations",
        )
    if type(draws) is not int or draws < 1:
        return _selection_test_failure(
            "INVALID_INPUT", "draws must be a positive integer"
        )
    if type(block_length) is not int or not 1 <= block_length <= observations:
        return _selection_test_failure(
            "INVALID_INPUT",
            "block_length must be an integer between 1 and the observation count",
        )
    if type(seed) is not int or seed < 0:
        return _selection_test_failure(
            "INVALID_INPUT", "seed must be a non-negative integer"
        )

    benchmark = [
        statistics.fmean(matrix[trial][time] for trial in range(trials))
        for time in range(observations)
    ]
    advantages = [
        [value - benchmark[time] for time, value in enumerate(row)]
        for row in matrix
    ]
    means = [statistics.fmean(series) for series in advantages]
    lags = block_length - 1
    raw_scales = [hac_standard_error(series, lags=lags) for series in advantages]
    scales: list[float] = []
    for series, scale in zip(advantages, raw_scales, strict=True):
        magnitude = max(abs(value) for value in series)
        # A positive constant differential has a well-defined zero-variance
        # limit. math.ulp supplies a scale-local denominator; an all-zero
        # series instead has the exactly neutral statistic 0 / 1.
        floor = math.ulp(magnitude) if magnitude > 0.0 else 1.0
        scales.append(scale if scale > 0.0 else floor)

    white_observed = max(means)
    spa_observed = max(
        mean / scale for mean, scale in zip(means, scales, strict=True)
    )
    relevance_bound = math.sqrt(2.0 * math.log(math.log(observations)))
    spa_relevant = [
        mean >= -scale * relevance_bound
        for mean, scale in zip(means, scales, strict=True)
    ]
    spa_centers = [
        mean if relevant else 0.0
        for mean, relevant in zip(means, spa_relevant, strict=True)
    ]

    rng = random.Random(seed)
    white_exceedances = 0
    spa_exceedances = 0
    for _ in range(draws):
        indices = _stationary_bootstrap_indices(observations, block_length, rng)
        sampled = [
            [series[index] for index in indices] for series in advantages
        ]
        sampled_means = [statistics.fmean(series) for series in sampled]
        white_max = max(
            sampled_mean - mean
            for sampled_mean, mean in zip(sampled_means, means, strict=True)
        )
        if white_max >= white_observed:
            white_exceedances += 1

        spa_values: list[float] = []
        for trial, series in enumerate(sampled):
            bootstrap_scale = hac_standard_error(series, lags=lags)
            if bootstrap_scale <= 0.0:
                bootstrap_scale = scales[trial]
            spa_values.append(
                (sampled_means[trial] - spa_centers[trial]) / bootstrap_scale
            )
        if max(spa_values) >= spa_observed:
            spa_exceedances += 1

    return {
        "status": "CALCULATED",
        "white_rc_pvalue": white_exceedances / draws,
        "hansen_spa_pvalue": spa_exceedances / draws,
        "white_rc_statistic": white_observed,
        "hansen_spa_statistic": spa_observed,
        "white_rc_exceedances": white_exceedances,
        "hansen_spa_exceedances": spa_exceedances,
        "method": "White RC and consistent Hansen SPA (SPA-C)",
        "bootstrap_method": "circular stationary (Politis-Romano)",
        "draws": draws,
        "block_length": block_length,
        "expected_block_length": block_length,
        "hac_lags": lags,
        "seed": seed,
        "trials": trials,
        "observations": observations,
        "benchmark": "cross-sectional mean performance per time",
        "studentization": (
            "Bartlett-HAC; recomputed per draw with full-sample fallback"
        ),
        "zero_variance_trials": sum(scale <= 0.0 for scale in raw_scales),
        "pvalue_convention": (
            "bootstrap max-statistic greater than or equal to observed"
        ),
    }


def bootstrap_ci(
    values: list[float], draws: int = BOOTSTRAP_DRAWS
) -> list[float]:
    """Return a percentile bootstrap interval for the values."""
    if not values:
        return [0.0, 0.0, 0.0]
    rng = random.Random(SEED)
    means = []
    for _ in range(draws):
        sample = [values[rng.randrange(len(values))] for _ in values]
        means.append(statistics.fmean(sample))
    means.sort()
    return [
        means[int(0.025 * draws)],
        means[draws // 2],
        means[int(0.975 * draws) - 1],
    ]


def deflated(value: float, trials: int, observations: int) -> float:
    """Apply a deflation factor for the declared trial count."""
    if observations < 3:
        return 0.0
    factor = math.sqrt(
        max(0.0, 1 - math.log(trials + 1) / math.log(observations + 1))
    )
    return value * factor


def probability_backtest_overfitting(ics: list[float]) -> float:
    """ESTIMATED CSCV-style PBO proxy from fold-level IC signs.

    Full CSCV requires the logit distribution over all parameter combinations;
    the reported proxy is the fraction of folds with non-positive
    out-of-sample IC.
    """
    if not ics:
        return 1.0
    return sum(1 for value in ics if value <= 0) / len(ics)


def _venv_python(root: Path) -> str:
    """Interpreter with PyKX installed; created during KDB-X integration."""
    candidate = root / "data" / "venv" / "bin" / "python"
    return str(candidate) if candidate.exists() else sys.executable


def pykx_query(
    function: str,
    root: Path,
    host: str = KDBX_DEFAULT_HOST,
    port: int = KDBX_DEFAULT_PORT,
) -> dict:
    """Query the external q process through PyKX IPC (VERIFIED when successful).

    Only whitelisted, zero-argument .quant.* functions are accepted. Embedded
    q is never used as the server; the q process runs independently.
    """
    if function not in KDBX_WHITELIST:
        return {
            "status": "NOT IMPLEMENTED",
            "detail": "function not whitelisted",
        }
    script = """
import json
import sys
import pykx as kx

host, port, function = sys.argv[1], int(sys.argv[2]), sys.argv[3]
with kx.SyncQConnection(host=host, port=port) as q:
    result = q(function)
    value = result.py() if hasattr(result, "py") else result
    sys.stdout.write(json.dumps(value, default=str))
"""
    try:
        completed = subprocess.run(
            [_venv_python(root), "-c", script, host, str(port), function],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {"status": "INCONCLUSIVE", "detail": str(error)}
    if completed.returncode != 0:
        return {"status": "INCONCLUSIVE", "detail": completed.stderr[-1000:]}
    try:
        value = json.loads(completed.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"status": "INCONCLUSIVE", "detail": "non-JSON PyKX response"}
    return {"status": "VERIFIED", "function": function, "value": value}


def kdbx_research_summary(root: Path) -> dict:
    """Small PyKX research snapshot; large datasets stay in q."""
    summary: dict[str, dict] = {}
    for function in KDBX_WHITELIST:
        summary[function] = pykx_query(function, root)
    return summary


def synthetic_history() -> dict[str, list[dict[str, float]]]:
    """Deterministic SIMULATED dataset for self-tests only."""
    rng = random.Random(SEED)
    history: dict[str, list[dict[str, float]]] = {}
    for symbol, drift in (
        ("AAA", 0.0012),
        ("BBB", 0.0003),
        ("CCC", -0.0004),
        ("DDD", 0.0008),
        ("EEE", -0.0002),
    ):
        price = 100.0
        rows = []
        for day in range(260):
            open_price = price
            price *= 1 + drift + rng.gauss(0, 0.012)
            rows.append(
                {
                    "date": f"SIM-{day:04d}",
                    "open": open_price,
                    "high": max(open_price, price) * 1.008,
                    "low": min(open_price, price) * 0.992,
                    "close": price,
                    "volume": 1_000_000 * (1 + rng.random()),
                }
            )
        history[symbol] = rows
    index_rows = []
    price = 20000.0
    for day in range(260):
        open_price = price
        price *= 1 + 0.0002 + rng.gauss(0, 0.006)
        index_rows.append(
            {
                "date": f"SIM-{day:04d}",
                "open": open_price,
                "high": max(open_price, price) * 1.004,
                "low": min(open_price, price) * 0.996,
                "close": price,
                "volume": 1e9,
            }
        )
    history["NIFTY 50"] = index_rows
    return history


def analyze(
    history: dict[str, list[dict[str, float]]],
    root: Path,
    dataset: ValidatedDataset | None = None,
    *,
    experiment_sink: ExperimentSink | None = None,
) -> dict:
    """Produce a research report from a validated dataset.

    Registration is opt-in: the default sink performs no I/O. All registered
    records are labelled SYNTHETIC_OR_UNVERIFIED; production real-data
    admission belongs to an external verifier service and is unavailable here.
    """
    sink: ExperimentSink = (
        NullExperimentSink() if experiment_sink is None else experiment_sink
    )
    evidence = None if dataset is None else dataset.evidence
    binding = evidence if isinstance(evidence, BoundDatasetEvidence) else None
    registered: list[str] = []
    if dataset is not None and dataset.status in (
        "BLOCKED",
        "PARTIAL",
        "OBSERVED_ONLY",
    ):
        return {
            "labels": {"statistics": dataset.status},
            "input_series": 0,
            "observations_per_series": 0,
            "multiple_testing": {},
            "best_strategy": "none",
            "status_errors": list(dataset.status_errors),
            "coverage_gaps": list(dataset.coverage_gaps),
            "conclusion": (
                f"{dataset.status}: research input failed its data contract"
            ),
            "data_contract": {
                "status": dataset.status,
                "source": dataset.source,
                "vintage": dataset.vintage,
                "invalid_rows": dataset.invalid_rows,
                "status_errors": list(dataset.status_errors),
                "coverage_gaps": list(dataset.coverage_gaps),
                "session_eligibility": (
                    "ENFORCED" if dataset.pit_enforced else "NOT ENFORCED"
                ),
            },
            "walk_forward": {},
            "baselines": {},
            "experiment_registration": registration_summary(sink, registered),
            "rejections": [
                f"{dataset.status} research dataset rejected before analysis"
            ],
        }
    eligibility = None
    if dataset is not None:
        history = dataset.history
        if dataset.pit_enforced:
            eligibility = dataset.eligible_dates
    development, holdout, holdout_dates = split_development_holdout(
        {
            symbol: rows
            for symbol, rows in history.items()
            if len(rows) >= MIN_HISTORY
            and symbol not in ("NIFTY 50", "INDIA VIX")
        }
    )
    usable = development
    report: dict = {
        "labels": {
            "statistics": "ESTIMATED",
            "live_trading": "NOT IMPLEMENTED (locked)",
        },
        "input_series": len(usable),
        "data_contract": {
            "status": "UNVALIDATED" if dataset is None else dataset.status,
            "source": (
                "direct dictionary" if dataset is None else dataset.source
            ),
            "vintage": "UNSPECIFIED" if dataset is None else dataset.vintage,
            "invalid_rows": 0 if dataset is None else dataset.invalid_rows,
            "corporate_actions": (
                "NOT INCORPORATED"
                if dataset is None
                else dataset.corporate_actions
            ),
            "session_eligibility": (
                "NOT ENFORCED"
                if dataset is None or not dataset.pit_enforced
                else "ENFORCED"
            ),
            "status_errors": [] if dataset is None else dataset.status_errors,
            "coverage_gaps": [] if dataset is None else dataset.coverage_gaps,
            "calendar_basis": (
                "NONE" if dataset is None else dataset.calendar_basis
            ),
            "digests": {
                "dataset": (
                    binding.dataset_digest
                    if binding is not None
                    else ("" if dataset is None else dataset.dataset_digest)
                ),
                "universe": (
                    binding.universe_digest
                    if binding is not None
                    else ("" if dataset is None else dataset.universe_digest)
                ),
                "calendar": (
                    binding.calendar_digest
                    if binding is not None
                    else ("" if dataset is None else dataset.calendar_digest)
                ),
                "code": "" if dataset is None else dataset.code_version,
            },
        },
        "observations_per_series": min(
            (len(rows) for rows in usable.values()), default=0
        ),
        "walk_forward": {},
        "baselines": {},
        "multiple_testing": {
            "trials": TRIALS,
            "deflated_sharpe_note": (
                "CALCULATED on gross cross-sectional spread returns; "
                "costs and execution effects are excluded"
            ),
        },
        "experiment_registration": registration_summary(sink, registered),
        "rejections": [],
    }
    if len(usable) < 5:
        report["rejections"].append(
            "INCONCLUSIVE: fewer than 5 usable instruments; "
            "no signal claims made"
        )
        report["conclusion"] = "INCONCLUSIVE: insufficient eligible universe"
        return report

    data_classification = (
        binding.effective_classification
        if binding is not None
        else (
            classification_value(dataset.provenance.data_classification)
            if dataset is not None
            else "UNVERIFIED"
        )
    )
    if (
        binding is None
        and dataset is not None
        and classification_value(dataset.provenance.data_classification)
        in REAL_SOURCE_CLASSES
    ):
        data_classification = "UNVERIFIED"
    experiment_classification = "SYNTHETIC_OR_UNVERIFIED"

    for name, score_fn in STRATEGIES.items():
        stats = daily_cross_sectional_ic(usable, score_fn, eligible=eligibility)
        stats["folds"] = 0
        stats["fold_ics"] = stats["daily_ics"]
        stats["scope"] = "DEVELOPMENT_DESCRIPTIVE"
        stats["oos_status"] = "NOT_EVALUATED"
        report["walk_forward"][name] = stats
        if stats["observations"]:
            values = stats["daily_ics"]
            report["walk_forward"][name]["ic_bootstrap_95ci"] = (
                block_bootstrap_ci(values)
            )
            report["walk_forward"][name]["ic_hac_se"] = hac_standard_error(
                values
            )
            report["walk_forward"][name]["deflated_mean_ic"] = deflated(
                stats["mean_ic"], TRIALS, stats["observations"]
            )
            spread = cross_sectional_spread_returns(
                usable, score_fn, eligible=eligibility
            )
            ratio = deflated_sharpe_ratio(spread, TRIALS)
            report["walk_forward"][name]["gross_spread_mean"] = (
                statistics.fmean(spread) if spread else 0.0
            )
            report["walk_forward"][name]["dsr"] = ratio
            report["walk_forward"][name]["cost_model"] = "GROSS_ONLY"
            report["walk_forward"][name]["gross_spread_observations"] = len(
                spread
            )
            record = _experiments.experiment_record(
                name,
                dataset,
                stats,
                data_classification,
                experiment_classification,
            )
            sink.append(record)
            registered.append(experiment_classification)
    date_maps = [
        dict(
            zip(
                report["walk_forward"][name]["dates"],
                report["walk_forward"][name]["daily_ics"],
                strict=False,
            )
        )
        for name in STRATEGIES
    ]
    common_dates = sorted(set.intersection(*[set(m) for m in date_maps]))
    if len(common_dates) >= 4:
        matrix = [
            [mapping[date] for date in common_dates] for mapping in date_maps
        ]
        report["multiple_testing"]["cscv_pbo"] = cscv_pbo(matrix)
    else:
        report["multiple_testing"]["cscv_pbo"] = {
            "status": "UNDEFINED",
            "pbo": 1.0,
            "reason": "fewer than four common decision dates",
        }
    report["baselines"]["no_trade"] = {
        "expected_return": 0.0,
        "cost": 0.0,
        "note": "VERIFIED benchmark; always available",
    }

    nested = nested_walk_forward(development)
    report["methodology_nested"] = nested
    trial_matrix = nested.get("full_trial_matrix", [])
    report["multiple_testing"]["selection_tests"] = selection_test_status(
        [trial_matrix] if trial_matrix else None
    )
    report["multiple_testing"]["registered_trials"] = len(trial_matrix)
    populate_outer_test_report(report, nested)
    counts = nested.get("selection_counts", {})
    best_name = max(counts, key=counts.get) if counts else "none"
    oos_ic = nested.get("outer_test_mean_ic")
    if nested.get("status") != "CALCULATED" or oos_ic is None:
        report["conclusion"] = "INCONCLUSIVE: insufficient independent folds"
    elif oos_ic <= 0:
        report["conclusion"] = "NO TRADE: no positive out-of-sample IC"
    else:
        report["conclusion"] = (
            "ESTIMATED: nested outer-test IC is positive; not deployable "
            "until cost-adjusted walk-forward P&L is independently verified"
        )
    report["best_strategy"] = best_name
    report["methodology"] = {
        "signal_diagnostics_scope": (
            "DESCRIPTIVE: daily cross-sectional IC and bounded CSCV on "
            "four strategy families; not strategy-selection evidence"
        ),
        "formal_selection_scope": (
            "NOT ESTABLISHED: full trial universe, net portfolio returns, "
            "block bootstrap/HAC, White Reality Check and Hansen SPA "
            "required before any promotion decision"
        ),
        "selection_tests": selection_test_status(
            [nested["full_trial_matrix"]]
            if nested.get("full_trial_matrix")
            else None
        ),
        "nested_validation": nested,
        "purged_walk_forward": nested,
        "nested_fold_count": len(nested.get("folds", [])),
        "bootstrap": "moving-block, 5-session blocks",
        "cost_model": (
            "GROSS_ONLY: no turnover, fees, taxes, spread, impact or "
            "capacity model; fixed-basis haircuts not applied"
        ),
        "holdout_dates": holdout_dates,
        "holdout_sessions": len(holdout_dates),
        "holdout_used_for_selection": False,
        "holdout_status": "SEALED_NOT_EVALUATED",
        "oos_metric": "mean of nested outer-test fold daily IC",
        "strategy_selection_scope": (
            "INSIDE_TRAINING_WINDOW_ONLY: selection repeats per outer fold"
        ),
        "outer_test_observations": nested.get("outer_test_observations", 0),
        "holdout_labels": {
            symbol: len(rows) for symbol, rows in holdout.items()
        },
    }
    report["experiment_registration"] = registration_summary(sink, registered)
    return report


def render_markdown(report: dict) -> str:
    """Render the research report as Markdown."""
    lines = [
        "# QUANT research verification",
        "",
        f"- Input series: {report['input_series']}",
        f"- Minimum observations per series: "
        f"{report['observations_per_series']}",
        f"- Conclusion: **{report.get('conclusion', 'INCONCLUSIVE')}**",
        f"- Selection: development data only; holdout sessions "
        f"{report.get('methodology', {}).get('holdout_sessions', 0)} sealed",
        "- Cost model: "
        f"{report.get('methodology', {}).get('cost_model', 'UNKNOWN')}",
        "",
        "## Purged walk-forward IC (ESTIMATED)",
        "",
        "| Strategy | Outer folds selected | Outer-test mean IC | "
        "Outer fold IC std | Positive outer folds | Deflated IC | "
        "Bounded CSCV PBO |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    pbo = report.get("multiple_testing", {}).get("cscv_pbo", {}).get("pbo", 1)
    for name, stats in report["walk_forward"].items():
        oos = stats.get("outer_test", {})
        value = oos.get("mean_ic")
        lines.append(
            f"| {name} | {oos.get('folds_selected', 0)} | "
            f"{(value if value is not None else 0):.4f} | "
            f"{oos.get('ic_std', 0):.4f} | "
            f"{oos.get('positive_folds', 0)} | "
            f"{(oos.get('deflated_mean_ic') or 0):.4f} | {pbo:.3f} |"
        )
    lines += [
        "",
        "## Rejections and limitations",
        "",
    ]
    for rejection in report["rejections"]:
        lines.append(f"- {rejection}")
    lines += [
        "- NOT IMPLEMENTED in this build: LightGBM meta-labeling, Kalman fair "
        "value, HMM, GARCH/EGARCH, Johansen cointegration and full order-book "
        "microstructure. White RC/Hansen SPA require a registered rectangular "
        "trial-by-time matrix and remain numerical diagnostics, not promotion "
        "evidence. CSCV is bounded over four IC signal families, not a full "
        "parameter-search logit distribution.",
        "- No orders, fills, execution simulation or executable P&L are produced "
        "by this research report.",
        "",
    ]
    return "\n".join(lines)


def self_test() -> int:
    """Exercise research functions on deterministic simulated data."""
    history = synthetic_history()
    root = Path(__file__).resolve().parent.parent
    registry = root / "data" / "assurance" / "experiments.jsonl"
    before = registry.read_bytes() if registry.is_file() else None
    with tempfile.TemporaryDirectory() as temporary:
        sink = FileExperimentSink(
            Path(temporary) / "synthetic" / "experiments.jsonl",
            ExperimentAuthorization(
                classification=DataClassification.SIMULATED_MARKET_DATA,
                approved_by="self_test",
                reason="offline deterministic self-test on synthetic data; "
                "no real market data and no live qualification",
                approval_reference="self-test-synthetic",
            ),
        )
        report = analyze(history, root, experiment_sink=sink)
        lines = sink.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4, lines
    assert all(
        json.loads(line)["experiment_classification"]
        == "SYNTHETIC_OR_UNVERIFIED"
        for line in lines
    )
    after = registry.read_bytes() if registry.is_file() else None
    assert after == before, "self-test must not modify the persistent registry"
    assert report["input_series"] == 5, report["input_series"]
    assert len(report["walk_forward"]) == len(STRATEGIES), report[
        "walk_forward"
    ]
    assert report["walk_forward"][report["best_strategy"]]["folds"] > 0
    assert report["methodology"]["holdout_used_for_selection"] is False
    ci = bootstrap_ci([0.01, -0.01, 0.02, -0.005])
    assert ci[0] <= ci[1] <= ci[2], ci
    assert deflated(2.0, 8, 100) < 2.0
    assert math.isfinite(spearman([1, 2, 3, 4], [4, 3, 2, 1]))
    print("python research self-test: PASS (SIMULATED data only)")
    return 0


def main() -> int:
    """Parse arguments and run the research command."""
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parent.parent
    parser.add_argument(
        "--data", default=str(root / "data" / "cache" / "history")
    )
    parser.add_argument("--out", default=str(root / "data" / "reports"))
    parser.add_argument("--universe-status", default="")
    parser.add_argument("--sessions", default="")
    parser.add_argument(
        "--diagnostic-observed-only",
        action="store_true",
        help="explicitly labelled diagnostic; never a COMPLETE result",
    )
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument(
        "--kdbx-check",
        action="store_true",
        help="query the running q process through PyKX IPC",
    )
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if args.kdbx_check:
        summary = kdbx_research_summary(root)
        print(json.dumps(summary, indent=2))
        values = [item.get("status") for item in summary.values()]
        return 0 if values.count("VERIFIED") == len(values) else 2
    status_records, status_errors = (
        load_universe_status(Path(args.universe_status))
        if args.universe_status
        else ([], ["universe status not supplied"])
    )
    sessions, calendar_errors = (
        load_session_calendar(Path(args.sessions))
        if args.sessions
        else ([], ["exchange calendar not supplied"])
    )
    dataset = load_history_validated(
        Path(args.data),
        status_records,
        "CACHED",
        sessions,
        status_errors,
        calendar_errors,
        args.diagnostic_observed_only,
    )
    report = analyze(dataset.history, root, dataset)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "research.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    (out / "research.md").write_text(render_markdown(report), encoding="utf-8")
    print(render_markdown(report))
    print(f"Saved: {out / 'research.json'}")
    if dataset.status == "BLOCKED":
        return 2
    if dataset.status in ("PARTIAL", "OBSERVED_ONLY"):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
