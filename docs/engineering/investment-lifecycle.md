# Verified research-to-paper investment lifecycle

## Authority boundaries

The local lifecycle is a deterministic research and isolated-paper pipeline. It
does not qualify external market data, accept a strategy, authorize a route, or
claim profitability. `NO_ROUTE`, `NO_TRADE`, `EXECUTION_MODE=DISABLED`, and
`LIVE_TRADING_ENABLED=false` remain unchanged.

## Admitted data and verified panels

`AdmittedDatasetSnapshot` is constructed only by strict signed dataset admission
with provider evidence, identity proofs, trusted publisher keys, and raw capture
verification. It re-verifies the published directory, manifest lineage, feature
registry, exact row bytes, observation bounds, universe membership, calendar and
corporate-action revisions, and knowledge boundary on every trusted use.

`VerifiedFeaturePanel` derives rectangular instrument/timestamp values only
from admitted rows. Its digest binds the source snapshot and registered feature.
`build_registered_xs_forecast` requires this typed panel; an arbitrary mapping
or detached dataset receipt is not an alternative authority. Value, instrument,
ordering, timestamp, corporate-action, and unregistered-feature substitutions
are rejected before scoring and again at optimization.

## Calibrated forecasts

`WalkForwardAlphaCalibration` re-derives causal score/forward-return pairs from
the admitted panel and recomputes the complete calibration report before use.
Each walk-forward model is fitted only on its training window and frozen before
validation. `build_calibrated_xs_forecast` uses one explicitly selected frozen
window, carries its report/model/training lineage, and emits per-instrument mean
and new-observation uncertainty. The registered fixed-scale path remains
explicit and cannot masquerade as a statistically calibrated model. Neither path
is independent strategy acceptance.

Calibration reports include calibration error, baseline skill, net-cost
diagnostics when positions are supplied, monotonicity, drift, decay, interval
coverage, turnover, and coefficient stability. Holdout geometry is authenticated
and development outcomes cannot be changed by sealed-holdout values.

## Portfolio input snapshot

`PortfolioInputSnapshot` is the sole optimizer input bundle. It binds:

- dataset release, manifest, universe, knowledge time, snapshot, and panel;
- strategy ID/version and independently retained forecast digest;
- exact panel-derived reference prices and their observation times;
- effective-dated sector classifications and source-bound liquidity evidence;
- identified account capital, cash, holdings and snapshot digests with exact
  Decimal cash-plus-holdings reconciliation;
- versioned portfolio and risk policy declarations with a digest over all
  optimizer constraints.

Serialization requires the typed panel and forecast receipt to reconstruct and
rebind the snapshot. The integration receipt embeds the complete snapshot and
its digest, so targets explain which evidence produced every integer quantity.

## Paper execution and recovery

Orders are sized only from decision-close equity, prices, volume, and rational
participation. The next open is used for fill price, gap gating, and binary
fee-inclusive affordability only. Tomorrow's open or completed session volume
cannot change a submitted quantity. Unaffordable executable buys have zero fill
and an `INSUFFICIENT_CASH` residual; no hidden partial downsizing occurs.

Content-addressed checkpoints pin run identity, configuration, pending orders,
fills, residuals, marks, cash, positions, and processed bars. Resume rejects
overlap, tampering, and configuration changes; failed transitions leave the
durable checkpoint unchanged.

## Financial and runtime evidence

Native reconciliation separates expected calculated/estimated costs from
assessed broker charges. `VerifiedContractNote` requires a qualified verifier,
non-synthetic schedule, exact schedule identity, complete itemized evidence,
and zero slippage. The reconciler accepts only that verified type.

`NirnayRuntimeComposition` verifies the independently pinned trust root,
signed deployment, route and risk composition, authenticated instrument and
broker-account snapshots, broker execution verifier, and contract-note verifier.
It composes an execution gateway with no transport and verifies projection
health before marking recovery ready. Missing, substituted, stale, or unhealthy
mandatory components fail closed; production custody, adapters, independent
assurance, and live authorization remain external gates.
