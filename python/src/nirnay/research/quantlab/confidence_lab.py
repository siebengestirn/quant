#!/usr/bin/env python3
"""Nirnay confidence lab: strategies, a validation battery, ML, and a gate calibrator.

Purpose
-------
Build *justified* confidence (or justified doubt) in a research pipeline.
The central idea is to test the research GATE itself on synthetic worlds
whose true alpha is known:

* worlds with NO alpha  -> the gate must accept at (or below) its stated
  false-discovery rate;
* worlds WITH alpha     -> the gate must accept at a useful power.

Results on synthetic data say nothing about whether a strategy has edge in
real markets. They only say whether the gate is trustworthy. Real data goes
through the same gate via the ``report`` command.

Dependencies: numpy, pandas, scipy only (all already pinned in
python/constraints/python-research.txt). The ML models are implemented in
numpy so no new dependency needs supply-chain review.

Commands
--------
    python nirnay_confidence_lab.py selftest
    python nirnay_confidence_lab.py calibrate [--worlds 40] [--kind trend]
    python nirnay_confidence_lab.py ml-demo [--kind trend] [--strength 0.08]
    python nirnay_confidence_lab.py report --csv prices.csv [--cost-bps 5]

``prices.csv``: first column a date, remaining columns daily close prices
(one column per instrument), already adjusted for corporate actions.

Conventions
-----------
* Returns are simple daily returns, a DataFrame (dates x assets).
* A strategy is a function ``returns -> weights`` (dates x assets, gross
  exposure 1 per row). Weights at row t may use data up to and including t;
  the backtest applies them to returns from t+1 onward (one-bar lag).
* Strategies must be causal. ``check_causal`` proves it by truncation.
"""

from __future__ import annotations

import argparse
import itertools
import math
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from scipy import stats
from scipy.signal import lfilter

Strategy = Callable[[pd.DataFrame], pd.DataFrame]
EULER_GAMMA = 0.5772156649015329
ANN = 252


# --------------------------------------------------------------------------
# 1. Synthetic worlds with known ground truth
# --------------------------------------------------------------------------
def _ar1(rng: np.random.Generator, shape: tuple[int, ...], phi: float) -> np.ndarray:
    """Unit-variance AR(1) along axis 0."""
    noise = rng.standard_normal(shape) * math.sqrt(1.0 - phi * phi)
    return lfilter([1.0], [1.0, -phi], noise, axis=0)


def simulate_world(
    n_days: int = 1000,
    n_assets: int = 20,
    kind: str = "none",
    strength: float = 0.0,
    seed: int = 0,
) -> pd.DataFrame:
    """Daily returns with fat tails, volatility clustering and a market factor.

    kind="none"      pure noise (no exploitable structure)
    kind="trend"     slow latent drift: trailing returns carry information
    kind="reversion" short-lived deviations: recent losers outperform
    strength         predictable drift as a fraction of daily volatility
    """
    if kind not in {"none", "trend", "reversion"}:
        raise ValueError("kind must be none, trend or reversion")
    rng = np.random.default_rng(seed)
    t, n = n_days, n_assets
    log_vol = 0.30 * _ar1(rng, (t, 1), 0.98) + 0.40 * _ar1(rng, (t, n), 0.97)
    sigma = rng.uniform(0.010, 0.022, n) * np.exp(log_vol * 0.25)
    t_scale = math.sqrt(5.0 / 3.0)
    shocks = rng.standard_t(5, (t, n)) / t_scale
    market = rng.standard_t(5, t) / t_scale * 0.008
    beta = rng.uniform(0.6, 1.4, n)
    ret = beta * market[:, None] + sigma * shocks
    if kind == "trend" and strength > 0:
        s = _ar1(rng, (t, n), 0.97)
        ret[1:] += strength * sigma[1:] * s[:-1]
    elif kind == "reversion" and strength > 0:
        x = _ar1(rng, (t, n), 0.70)
        ret[1:] += strength * 3.0 * sigma[1:] * (x[1:] - x[:-1])
    index = pd.bdate_range("2018-01-01", periods=t)
    return pd.DataFrame(ret, index=index, columns=[f"A{i:02d}" for i in range(n)])


# --------------------------------------------------------------------------
# 2. Strategy library (all causal, all gross-exposure-1)
# --------------------------------------------------------------------------
def _gross_one(w: pd.DataFrame) -> pd.DataFrame:
    w = w.replace([np.inf, -np.inf], np.nan)
    gross = w.abs().sum(axis=1).replace(0.0, np.nan)
    return w.div(gross, axis=0).fillna(0.0)


def _demean(x: pd.DataFrame) -> pd.DataFrame:
    return x.sub(x.mean(axis=1), axis=0)


def ts_momentum(lookback: int) -> Strategy:
    """Time-series trend: long assets with positive trailing return, short negative,
    weighted by inverse trailing volatility."""

    def fn(rets: pd.DataFrame) -> pd.DataFrame:
        sign = np.sign(rets.rolling(lookback).sum())
        vol = rets.rolling(20).std()
        return _gross_one(sign / vol)

    fn.__name__ = f"ts_mom_{lookback}"
    return fn


def xs_momentum(lookback: int) -> Strategy:
    """Cross-sectional momentum: dollar-neutral, long recent winners."""

    def fn(rets: pd.DataFrame) -> pd.DataFrame:
        score = rets.rolling(lookback).sum().rank(axis=1)
        return _gross_one(_demean(score))

    fn.__name__ = f"xs_mom_{lookback}"
    return fn


def mean_reversion(lookback: int) -> Strategy:
    """Short-horizon reversal: dollar-neutral, long recent losers."""

    def fn(rets: pd.DataFrame) -> pd.DataFrame:
        score = -rets.rolling(lookback).sum()
        return _gross_one(_demean(score))

    fn.__name__ = f"mean_rev_{lookback}"
    return fn


def low_volatility(lookback: int) -> Strategy:
    """Defensive factor: long low-volatility, short high-volatility names."""

    def fn(rets: pd.DataFrame) -> pd.DataFrame:
        score = -rets.rolling(lookback).std().rank(axis=1)
        return _gross_one(_demean(score))

    fn.__name__ = f"low_vol_{lookback}"
    return fn


def default_trials() -> dict[str, Strategy]:
    """The declared trial set. Its size is the multiple-testing count."""
    trials: dict[str, Strategy] = {}
    grid = (
        [ts_momentum(lb) for lb in (10, 21, 63, 126)]
        + [xs_momentum(lb) for lb in (21, 63, 126)]
        + [mean_reversion(lb) for lb in (3, 5, 10)]
        + [low_volatility(lb) for lb in (21, 63)]
    )
    for fn in grid:
        trials[fn.__name__] = fn
    return trials


# --------------------------------------------------------------------------
# 3. Backtest and causality proof
# --------------------------------------------------------------------------
def backtest(rets: pd.DataFrame, weights: pd.DataFrame, cost_bps: float = 5.0) -> pd.Series:
    """Net daily strategy returns. Weights are applied with a one-bar lag."""
    w = weights.reindex_like(rets).fillna(0.0).shift(1).fillna(0.0)
    gross = (w * rets).sum(axis=1)
    turnover = w.diff().abs().sum(axis=1)
    turnover.iloc[0] = w.iloc[0].abs().sum()
    return gross - turnover * cost_bps / 1e4


def check_causal(strategy: Strategy, rets: pd.DataFrame, cuts: tuple[int, ...] | None = None) -> bool:
    """Truncation invariance: weights on a prefix must equal the weights computed
    on the full history, restricted to that prefix. Any look-ahead breaks this."""
    full = strategy(rets).fillna(0.0)
    n = len(rets)
    cuts = cuts or (n // 3, n // 2, (2 * n) // 3)
    for c in cuts:
        part = strategy(rets.iloc[:c]).fillna(0.0)
        if not np.allclose(full.iloc[:c].to_numpy(), part.to_numpy(), atol=1e-10, rtol=0.0):
            return False
    return True


# --------------------------------------------------------------------------
# 4. Statistics: Sharpe, PSR/DSR, CSCV-PBO, Reality Check, SPA
# --------------------------------------------------------------------------
def sharpe(r: np.ndarray | pd.Series, ann: int = ANN) -> float:
    x = np.asarray(r, dtype=float)
    sd = x.std(ddof=1)
    return float(math.sqrt(ann) * x.mean() / sd) if sd > 0 else 0.0


def psr(returns: np.ndarray, benchmark_sr: float = 0.0) -> float:
    """Probabilistic Sharpe ratio (Bailey and Lopez de Prado), per-period units."""
    x = np.asarray(returns, dtype=float)
    t = len(x)
    sd = x.std(ddof=1)
    if t < 10 or sd <= 0:
        return 0.0
    sr = x.mean() / sd
    skew = float(stats.skew(x))
    kurt = float(stats.kurtosis(x, fisher=False))
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 0:
        return 0.0
    z = (sr - benchmark_sr) * math.sqrt(t - 1.0) / math.sqrt(denom)
    return float(stats.norm.cdf(z))


def expected_max_sharpe(n_trials: int, var_sr: float) -> float:
    """Expected maximum per-period Sharpe among n unskilled trials."""
    if n_trials < 2 or var_sr <= 0:
        return 0.0
    n = float(n_trials)
    return math.sqrt(var_sr) * (
        (1.0 - EULER_GAMMA) * stats.norm.ppf(1.0 - 1.0 / n)
        + EULER_GAMMA * stats.norm.ppf(1.0 - 1.0 / (n * math.e))
    )


def deflated_sharpe(best: np.ndarray, trial_returns: pd.DataFrame) -> float:
    """Probability the best trial's Sharpe exceeds what selection alone would produce."""
    per_period = trial_returns.mean() / trial_returns.std(ddof=1).replace(0.0, np.nan)
    var_sr = float(np.nanvar(per_period.to_numpy(), ddof=1)) if trial_returns.shape[1] > 1 else 0.0
    return psr(best, expected_max_sharpe(trial_returns.shape[1], var_sr))


def cscv_pbo(perf: pd.DataFrame, n_blocks: int = 8) -> dict[str, float]:
    """Probability of Backtest Overfitting via combinatorially symmetric CV.

    For every split of the sample into equal in-sample / out-of-sample block sets,
    pick the in-sample best trial and record its out-of-sample rank. PBO is the
    share of splits where that trial lands at or below the OOS median."""
    x = perf.to_numpy(dtype=float)
    t, n = x.shape
    if n < 2 or t < n_blocks * 5:
        return {"pbo": float("nan"), "oos_sharpe_of_is_best": float("nan")}
    blocks = np.array_split(np.arange(t), n_blocks)
    logits, oos_srs = [], []
    for combo in itertools.combinations(range(n_blocks), n_blocks // 2):
        is_idx = np.concatenate([blocks[i] for i in combo])
        oos_idx = np.concatenate([blocks[i] for i in range(n_blocks) if i not in combo])
        sr_is = x[is_idx].mean(0) / np.maximum(x[is_idx].std(0, ddof=1), 1e-12)
        sr_oos = x[oos_idx].mean(0) / np.maximum(x[oos_idx].std(0, ddof=1), 1e-12)
        best = int(np.argmax(sr_is))
        rank = int((sr_oos <= sr_oos[best]).sum())
        omega = rank / (n + 1.0)
        logits.append(math.log(omega / (1.0 - omega)))
        oos_srs.append(sr_oos[best] * math.sqrt(ANN))
    logits_arr = np.asarray(logits)
    return {
        "pbo": float((logits_arr <= 0.0).mean()),
        "oos_sharpe_of_is_best": float(np.mean(oos_srs)),
    }


def _stationary_indices(t: int, mean_block: float, b: int, rng: np.random.Generator) -> np.ndarray:
    p = 1.0 / mean_block
    idx = np.empty((b, t), dtype=np.int64)
    idx[:, 0] = rng.integers(0, t, b)
    for i in range(1, t):
        restart = rng.random(b) < p
        idx[:, i] = np.where(restart, rng.integers(0, t, b), (idx[:, i - 1] + 1) % t)
    return idx


def _boot_means(x: np.ndarray, idx: np.ndarray, chunk: int = 100) -> np.ndarray:
    out = np.empty((idx.shape[0], x.shape[1]))
    for s in range(0, idx.shape[0], chunk):
        out[s : s + chunk] = x[idx[s : s + chunk]].mean(axis=1)
    return out


def reality_check_and_spa(
    perf: pd.DataFrame, boot: int = 500, mean_block: float = 10.0, seed: int = 0
) -> dict[str, float]:
    """White's Reality Check (2000) and Hansen's SPA (2005) against a zero benchmark.

    Tests H0: no trial has positive expected net return, accounting for the fact
    that the best of N was selected. SPA studentises and recentres, so it is less
    sensitive to poor trials. Both use the stationary bootstrap."""
    x = perf.to_numpy(dtype=float)
    t, n = x.shape
    rng = np.random.default_rng(seed)
    idx = _stationary_indices(t, mean_block, boot, rng)
    bm = _boot_means(x, idx)
    dbar = x.mean(axis=0)
    v = math.sqrt(t) * dbar.max()
    v_star = math.sqrt(t) * (bm - dbar).max(axis=1)
    p_rc = float((1 + (v_star >= v).sum()) / (boot + 1))
    omega = np.maximum(math.sqrt(t) * bm.std(axis=0, ddof=1), 1e-12)
    t_stat = math.sqrt(t) * dbar / omega
    t_spa = max(0.0, float(t_stat.max()))
    a_t = math.sqrt(2.0 * math.log(math.log(max(t, 16))))
    mu_c = np.where(t_stat <= -a_t, dbar, 0.0)
    z = math.sqrt(t) * (bm - dbar + mu_c) / omega
    t_boot = np.maximum(0.0, z.max(axis=1))
    p_spa = float((1 + (t_boot >= t_spa).sum()) / (boot + 1))
    return {"p_rc": p_rc, "p_spa": p_spa}


def block_stability(r: np.ndarray, n_blocks: int = 8) -> float:
    """Share of contiguous sub-periods with positive mean return."""
    parts = np.array_split(np.asarray(r, dtype=float), n_blocks)
    return float(np.mean([p.mean() > 0 for p in parts]))


def holm_adjust(p_values: list[float]) -> list[float]:
    order = sorted(range(len(p_values)), key=lambda i: p_values[i])
    adj = [0.0] * len(p_values)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(p_values) - rank) * p_values[i]))
        adj[i] = running
    return adj


# --------------------------------------------------------------------------
# 5. The research gate
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class GateConfig:
    cost_bps: float = 5.0
    cost_stress_multiple: float = 2.0
    dsr_min: float = 0.95
    pbo_max: float = 0.50
    spa_alpha: float = 0.05
    stable_blocks_min: float = 0.60
    boot: int = 400
    seed: int = 7


DEFAULT_GATE_CONFIG = GateConfig()


@dataclass
class GateResult:
    accepted: bool
    best: str
    metrics: dict[str, float] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)


def evaluate_trials(
    rets: pd.DataFrame, trials: dict[str, Strategy], cost_bps: float
) -> pd.DataFrame:
    cols = {name: backtest(rets, fn(rets), cost_bps) for name, fn in trials.items()}
    return pd.DataFrame(cols)


def research_gate(
    rets: pd.DataFrame,
    trials: dict[str, Strategy] | None = None,
    cfg: GateConfig = DEFAULT_GATE_CONFIG,
) -> GateResult:
    """Accept the best trial only if ALL independent criteria pass.

    The multiple-testing count is the size of the declared trial set. Anything
    tried outside this set must be added to it, or the gate is optimistic."""
    trials = trials or default_trials()
    net = evaluate_trials(rets, trials, cfg.cost_bps)
    net = net.iloc[max(trial_warmup(trials), 0):]
    sr = net.apply(lambda c: sharpe(c.to_numpy()))
    best = str(sr.idxmax())
    best_r = net[best].to_numpy()
    stress = evaluate_trials(rets, {best: trials[best]}, cfg.cost_bps * cfg.cost_stress_multiple)
    stress_sr = sharpe(stress[best].iloc[max(trial_warmup(trials), 0):].to_numpy())
    pbo = cscv_pbo(net)
    tests = reality_check_and_spa(net, boot=cfg.boot, seed=cfg.seed)
    metrics = {
        "best_sharpe": float(sr[best]),
        "dsr": deflated_sharpe(best_r, net),
        "pbo": pbo["pbo"],
        "oos_sharpe_of_is_best": pbo["oos_sharpe_of_is_best"],
        "p_rc": tests["p_rc"],
        "p_spa": tests["p_spa"],
        "stress_sharpe": stress_sr,
        "stable_blocks": block_stability(best_r),
        "n_trials": float(net.shape[1]),
    }
    failed = []
    if not metrics["dsr"] >= cfg.dsr_min:
        failed.append("dsr")
    if not metrics["pbo"] <= cfg.pbo_max:
        failed.append("pbo")
    if not metrics["p_spa"] <= cfg.spa_alpha:
        failed.append("spa")
    if not metrics["stress_sharpe"] > 0:
        failed.append("cost_stress")
    if not metrics["stable_blocks"] >= cfg.stable_blocks_min:
        failed.append("stability")
    return GateResult(accepted=not failed, best=best, metrics=metrics, failed=failed)


def trial_warmup(trials: dict[str, Strategy]) -> int:
    """Rows to discard so every trial has a defined signal (longest lookback)."""
    longest = 20
    for name in trials:
        tail = name.rsplit("_", 1)[-1]
        if tail.isdigit():
            longest = max(longest, int(tail))
    return longest + 1


# --------------------------------------------------------------------------
# 6. ML: numpy-only models, purged walk-forward, label-shuffle null
# --------------------------------------------------------------------------
def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -35.0, 35.0)))


class RidgeLogit:
    """L2-regularised logistic regression fitted by Newton's method (IRLS)."""

    def __init__(self, l2: float = 50.0, iters: int = 25) -> None:
        self.l2, self.iters = l2, iters

    def fit(self, x: np.ndarray, y: np.ndarray) -> RidgeLogit:
        self.mu, self.sd = x.mean(0), np.maximum(x.std(0), 1e-12)
        xb = np.column_stack([np.ones(len(x)), (x - self.mu) / self.sd])
        pen = np.eye(xb.shape[1]) * self.l2
        pen[0, 0] = 0.0
        w = np.zeros(xb.shape[1])
        for _ in range(self.iters):
            p = _sigmoid(xb @ w)
            grad = xb.T @ (y - p) - pen @ w
            hess = xb.T @ (xb * (p * (1 - p))[:, None]) + pen
            step = np.linalg.solve(hess, grad)
            w += step
            if np.max(np.abs(step)) < 1e-8:
                break
        self.w = w
        return self

    def predict(self, x: np.ndarray) -> np.ndarray:
        xb = np.column_stack([np.ones(len(x)), (x - self.mu) / self.sd])
        return _sigmoid(xb @ self.w)


class StumpBooster:
    """Gradient-boosted decision stumps on logistic loss (histogram splits).

    Deliberately tiny and heavily regularised: shallow trees, small learning rate,
    large minimum leaf. A strong model on a weak signal mostly learns noise."""

    def __init__(self, rounds: int = 60, lr: float = 0.08, bins: int = 16, l2: float = 20.0, min_leaf: int = 300):
        self.rounds, self.lr, self.bins, self.l2, self.min_leaf = rounds, lr, bins, l2, min_leaf

    def fit(self, x: np.ndarray, y: np.ndarray) -> StumpBooster:
        n, f = x.shape
        qs = np.linspace(0, 1, self.bins + 1)[1:-1]
        self.edges = [np.unique(np.quantile(x[:, j], qs)) for j in range(f)]
        binned = np.column_stack([np.searchsorted(self.edges[j], x[:, j], side="left") for j in range(f)])
        p0 = float(np.clip(y.mean(), 1e-3, 1 - 1e-3))
        self.base = math.log(p0 / (1 - p0))
        raw = np.full(n, self.base)
        self.stumps: list[tuple[int, float, float, float]] = []
        for _ in range(self.rounds):
            p = _sigmoid(raw)
            g, h = y - p, p * (1 - p)
            best = (-np.inf, -1, -1, 0.0, 0.0)
            for j in range(f):
                nb = len(self.edges[j]) + 1
                gs = np.bincount(binned[:, j], weights=g, minlength=nb)
                hs = np.bincount(binned[:, j], weights=h, minlength=nb)
                cs = np.bincount(binned[:, j], minlength=nb)
                gl, hl, cl = np.cumsum(gs)[:-1], np.cumsum(hs)[:-1], np.cumsum(cs)[:-1]
                gt, ht = gs.sum(), hs.sum()
                gr, hr, cr = gt - gl, ht - hl, n - cl
                gain = gl**2 / (hl + self.l2) + gr**2 / (hr + self.l2) - gt**2 / (ht + self.l2)
                gain[(cl < self.min_leaf) | (cr < self.min_leaf)] = -np.inf
                k = int(np.argmax(gain))
                if gain[k] > best[0]:
                    best = (float(gain[k]), j, k, float(gl[k] / (hl[k] + self.l2)), float(gr[k] / (hr[k] + self.l2)))
            if best[1] < 0:
                break
            _, j, k, vl, vr = best
            raw += self.lr * np.where(binned[:, j] <= k, vl, vr)
            self.stumps.append((j, float(self.edges[j][k]), self.lr * vl, self.lr * vr))
        return self

    def predict(self, x: np.ndarray) -> np.ndarray:
        raw = np.full(len(x), self.base)
        for j, thr, vl, vr in self.stumps:
            raw += np.where(x[:, j] <= thr, vl, vr)
        return _sigmoid(raw)


FEATURE_NAMES = ["ret_1", "ret_5", "ret_21", "ret_63", "vol_21", "rev_5_rank", "mom_63_rank"]


def build_features(rets: pd.DataFrame) -> np.ndarray:
    """Causal features, shape (dates, assets, features). Row t uses data <= t."""
    r1, r5, r21, r63 = (rets.rolling(k).sum() for k in (1, 5, 21, 63))
    vol = rets.rolling(21).std()
    rank5 = _demean(-r5.rank(axis=1, pct=True))
    rank63 = _demean(r63.rank(axis=1, pct=True))
    stack = [df.to_numpy() for df in (r1, r5, r21, r63, vol, rank5, rank63)]
    return np.stack(stack, axis=2)


def build_labels(rets: pd.DataFrame, horizon: int) -> np.ndarray:
    """1 if the next-`horizon`-day return beats the cross-sectional median.
    Row t uses returns t+1..t+horizon, so it is unknown until t+horizon."""
    fwd = rets[::-1].rolling(horizon).sum()[::-1].shift(-1)
    med = fwd.median(axis=1)
    lab = fwd.gt(med, axis=0).astype(float)
    lab[fwd.isna()] = np.nan
    return lab.to_numpy()


def ml_walk_forward(
    rets: pd.DataFrame,
    model_factory: Callable[[], object],
    horizon: int = 5,
    min_train: int = 252,
    refit_every: int = 63,
    embargo: int = 1,
    shuffle_labels: bool = False,
    seed: int = 0,
) -> pd.DataFrame:
    """Expanding-window walk-forward with purging.

    A model fitted at date r only trains on samples t <= r - horizon - embargo,
    so no training label depends on returns after r. Predictions for the next
    `refit_every` days use that frozen model."""
    feats = build_features(rets)
    labels = build_labels(rets, horizon)
    t, n, _ = feats.shape
    rng = np.random.default_rng(seed)
    weights = np.zeros((t, n))
    for r in range(min_train, t, refit_every):
        last_train = r - horizon - embargo
        xf, yf = feats[: last_train + 1].reshape(-1, feats.shape[2]), labels[: last_train + 1].reshape(-1)
        ok = np.isfinite(xf).all(axis=1) & np.isfinite(yf)
        if ok.sum() < 2000:
            continue
        x_train, y_train = xf[ok], yf[ok]
        if shuffle_labels:
            y_train = rng.permutation(y_train)
        model = model_factory().fit(x_train, y_train)
        for day in range(r, min(r + refit_every, t)):
            xd = feats[day]
            valid = np.isfinite(xd).all(axis=1)
            if valid.sum() < 4:
                continue
            score = np.zeros(n)
            score[valid] = model.predict(xd[valid]) - 0.5
            score[valid] -= score[valid].mean()
            gross = np.abs(score).sum()
            weights[day] = score / gross if gross > 0 else 0.0
    return pd.DataFrame(weights, index=rets.index, columns=rets.columns)


def ml_strategy(kind: str, **kw) -> Strategy:
    factory = {"logit": RidgeLogit, "boost": StumpBooster}[kind]

    def fn(rets: pd.DataFrame) -> pd.DataFrame:
        return ml_walk_forward(rets, factory, **kw)

    fn.__name__ = f"ml_{kind}"
    return fn


def shuffle_null(rets: pd.DataFrame, kind: str, runs: int, cost_bps: float, seed: int = 0) -> np.ndarray:
    """Sharpe distribution when labels are permuted: the 'no relationship' baseline."""
    factory = {"logit": RidgeLogit, "boost": StumpBooster}[kind]
    out = []
    for k in range(runs):
        w = ml_walk_forward(rets, factory, shuffle_labels=True, seed=seed + k)
        out.append(sharpe(backtest(rets, w, cost_bps).to_numpy()))
    return np.asarray(out)


# --------------------------------------------------------------------------
# 7. Calibration: how often does the gate accept, per world type?
# --------------------------------------------------------------------------
def calibrate(
    kind: str, strengths: list[float], worlds: int, days: int, assets: int, cfg: GateConfig
) -> pd.DataFrame:
    rows = []
    for strength in strengths:
        accepted = 0
        fail_counts = {k: 0 for k in ("dsr", "pbo", "spa", "cost_stress", "stability")}
        single = {k: 0 for k in fail_counts}
        for w in range(worlds):
            rets = simulate_world(days, assets, kind if strength > 0 else "none", strength, seed=10_000 + w)
            res = research_gate(rets, cfg=cfg)
            accepted += int(res.accepted)
            for name in fail_counts:
                fail_counts[name] += int(name in res.failed)
            for name in single:
                single[name] += int(name not in res.failed)
        rows.append(
            {
                "kind": kind if strength > 0 else "none",
                "strength": strength,
                "worlds": worlds,
                "gate_accept_rate": accepted / worlds,
                **{f"pass_{k}": v / worlds for k, v in single.items()},
            }
        )
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------
# 8. Self-test
# --------------------------------------------------------------------------
def selftest() -> int:
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= cond
        print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")

    rets = simulate_world(600, 12, "none", 0.0, seed=1)
    for fn in default_trials().values():
        if not check_causal(fn, rets):
            check(f"causal {fn.__name__}", False)
            break
    else:
        check("all library strategies are causal", True)

    def leaky(r: pd.DataFrame) -> pd.DataFrame:  # uses tomorrow's return
        return _gross_one(np.sign(r.shift(-1)))

    check("causality check catches look-ahead", not check_causal(leaky, rets))

    sr0 = expected_max_sharpe(1, 0.01)
    check("expected-max Sharpe grows with trial count", expected_max_sharpe(50, 0.01) > expected_max_sharpe(5, 0.01) >= sr0)

    rng = np.random.default_rng(3)
    noise = pd.DataFrame(rng.normal(0, 0.01, (800, 12)))
    pbo_noise = cscv_pbo(noise)["pbo"]
    check("PBO near 0.5 on pure noise", 0.3 <= pbo_noise <= 0.7, f"(pbo={pbo_noise:.2f})")

    planted = noise.copy()
    planted.iloc[:, 0] += 0.004
    pbo_planted = cscv_pbo(planted)["pbo"]
    check("PBO low when one trial has real edge", pbo_planted < 0.2, f"(pbo={pbo_planted:.2f})")

    p_null = reality_check_and_spa(noise, boot=300)["p_spa"]
    p_real = reality_check_and_spa(planted, boot=300)["p_spa"]
    check("SPA rejects planted edge, not noise", p_real < 0.05 < p_null, f"(null p={p_null:.2f}, edge p={p_real:.3f})")

    fm = ml_strategy("logit", min_train=252, refit_every=126)
    check("ML walk-forward is causal (truncation test)", check_causal(fm, simulate_world(480, 10, "trend", 0.05, 2), cuts=(300, 400)))

    print("SELFTEST", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


# --------------------------------------------------------------------------
# 9. CLI
# --------------------------------------------------------------------------
def _fmt(res: GateResult) -> str:
    m = res.metrics
    lines = [
        f"best trial            : {res.best}",
        f"net Sharpe (annual)   : {m['best_sharpe']:.2f}",
        f"deflated Sharpe prob. : {m['dsr']:.3f}  (need >= 0.95)",
        f"PBO (CSCV)            : {m['pbo']:.3f}  (need <= 0.50)",
        f"OOS Sharpe of IS-best : {m['oos_sharpe_of_is_best']:.2f}",
        f"Reality Check p       : {m['p_rc']:.3f}",
        f"SPA p                 : {m['p_spa']:.3f}  (need <= 0.05)",
        f"Sharpe at 2x costs    : {m['stress_sharpe']:.2f}  (need > 0)",
        f"positive sub-periods  : {m['stable_blocks']:.2f}  (need >= 0.60)",
        f"trials counted        : {int(m['n_trials'])}",
        f"DECISION              : {'ACCEPT' if res.accepted else 'REJECT'}"
        + ("" if res.accepted else f" (failed: {', '.join(res.failed)})"),
    ]
    return "\n".join(lines)


def cmd_calibrate(a: argparse.Namespace) -> int:
    cfg = GateConfig(cost_bps=a.cost_bps)
    strengths = [0.0] + [float(s) for s in a.strengths.split(",")]
    t0 = time.time()
    table = calibrate(a.kind, strengths, a.worlds, a.days, a.assets, cfg)
    pd.set_option("display.width", 160)
    print(table.round(3).to_string(index=False))
    null_rate = float(table.loc[table.strength == 0.0, "gate_accept_rate"].iloc[0])
    se = math.sqrt(max(null_rate * (1 - null_rate), 0.0025) / a.worlds)
    print(f"\nfalse-accept rate on pure noise: {null_rate:.3f} (+/- {1.96 * se:.3f}, {a.worlds} worlds)")
    print(f"elapsed {time.time() - t0:.0f}s. Synthetic results test the gate, not the market.")
    return 0


def cmd_ml(a: argparse.Namespace) -> int:
    rets = simulate_world(a.days, a.assets, a.kind, a.strength, seed=a.seed)
    print(f"world: kind={a.kind} strength={a.strength} days={a.days} assets={a.assets}")
    for kind in ("logit", "boost"):
        w = ml_walk_forward(rets, {"logit": RidgeLogit, "boost": StumpBooster}[kind])
        net = backtest(rets, w, a.cost_bps).iloc[300:]
        null = shuffle_null(rets, kind, a.null_runs, a.cost_bps, seed=100)
        s = sharpe(net.to_numpy())
        pval = float((1 + (null >= s).sum()) / (len(null) + 1))
        print(
            f"{kind:5s} net Sharpe {s:6.2f} | shuffled-label Sharpe mean {null.mean():5.2f} "
            f"sd {null.std(ddof=1):4.2f} | rank p={pval:.3f} | PSR {psr(net.to_numpy()):.3f}"
        )
    print("Read: the real-label Sharpe must clearly exceed the shuffled-label distribution,"
          " and survive the full gate, before the model is trusted.")
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    prices = pd.read_csv(a.csv, index_col=0, parse_dates=True).sort_index()
    rets = prices.pct_change().dropna(how="all").dropna(axis=1, how="any")
    print(f"data: {rets.shape[0]} days x {rets.shape[1]} assets, {rets.index[0].date()} to {rets.index[-1].date()}")
    trials = default_trials()
    if not all(check_causal(f, rets) for f in trials.values()):
        print("ABORT: a trial failed the causality check")
        return 2
    net = evaluate_trials(rets, trials, a.cost_bps).iloc[trial_warmup(trials):]
    table = pd.DataFrame({"sharpe": net.apply(lambda c: sharpe(c.to_numpy())),
                          "psr": net.apply(lambda c: psr(c.to_numpy()))}).sort_values("sharpe", ascending=False)
    print(table.round(3).to_string())
    print()
    print(_fmt(research_gate(rets, trials, GateConfig(cost_bps=a.cost_bps))))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("selftest")
    c = sub.add_parser("calibrate")
    c.add_argument("--kind", default="trend", choices=["trend", "reversion"])
    c.add_argument("--strengths", default="0.03,0.06,0.10")
    c.add_argument("--worlds", type=int, default=40)
    c.add_argument("--days", type=int, default=1000)
    c.add_argument("--assets", type=int, default=20)
    c.add_argument("--cost-bps", type=float, default=5.0)
    m = sub.add_parser("ml-demo")
    m.add_argument("--kind", default="trend", choices=["none", "trend", "reversion"])
    m.add_argument("--strength", type=float, default=0.08)
    m.add_argument("--days", type=int, default=1200)
    m.add_argument("--assets", type=int, default=20)
    m.add_argument("--seed", type=int, default=5)
    m.add_argument("--null-runs", type=int, default=8)
    m.add_argument("--cost-bps", type=float, default=5.0)
    r = sub.add_parser("report")
    r.add_argument("--csv", required=True)
    r.add_argument("--cost-bps", type=float, default=5.0)
    a = p.parse_args(argv)
    return {"selftest": lambda _: selftest(), "calibrate": cmd_calibrate, "ml-demo": cmd_ml, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
