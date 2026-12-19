# Shared exact-integer charge model

## Authority and scope

`contracts/broker-charge-schedule-v1.schema.json` is the only versioned charge
contract for research, paper simulation, and the C++ financial model. Python
loads it through `nirnay.finance.charges`; C++ loads the same JSON through
`LoadChargeSchedule` and calculates into the existing integer-paise `Money` and
`CostBreakdown` types. The shared golden vectors are in
`contracts/fixtures/charge-golden-v1.json`.

Version 1 supports only Upstox, NSE, cash-equity delivery, INR, and paise. The
included Upstox schedule is explicitly `SYNTHETIC_UNQUALIFIED`. Its rates and
source digest are test data, not evidence of current Upstox, exchange, tax, or
depository terms. No qualified production schedule or assessed broker charge
fixture is included because no qualifying evidence is present in the
repository.

A schedule identifies its broker, exchange, segment, product, version,
effective interval, evidence, settlement semantics, and digest. Every rule
identifies a charge type, applicable side, basis, exact rate numerator and
denominator, minimum and maximum paise, rounding policy, rule effective
interval, and evidence references. Unknown fields, charge types, rounding
modes, duplicate identities, non-integer numbers, malformed digests, and
floating-point values are rejected.

## Digest and calculation rules

The schedule digest is SHA-256 over compact canonical JSON with sorted object
keys and `scheduleDigest` omitted. Loading authenticates the embedded digest.
Every estimate also requires the caller's expected schedule version and digest;
zero or missing C++ pins are not implicit wildcards. Scope, side, trade date,
instrument identity, settlement date, and rule effectiveness are checked before
a result is returned.

Each component is calculated independently in signed 64-bit integer paise.
Multiplication and addition are checked before use. A component is rounded
before its minimum and maximum are applied, and rounded components are added
with checked arithmetic. GST uses its explicitly declared, already calculated
charge bases. Stamp duty is buy-side only. STT uses nearest-rupee half-up, so an
exact half rupee rounds upward. Zero turnover produces no percentage or fixed
charge, including DP, but does not hide a rule-effectiveness gap.

DP estimates use the first sell per settlement date and instrument. The key is
`settlement-date|instrument-id`; instrument tokens cannot contain the delimiter.
Callers pass whether that settlement was already charged and persist a newly
returned key only after accepting the corresponding fill. The paper runner
uses the trade date as its synthetic settlement date because it has no
qualified settlement calendar. This is deterministic test behavior, not a T+1
or actual depository claim.

## Estimated and assessed costs

All schedule calculations are `ESTIMATED`, including calculations from a
schedule whose source is qualified. Research and paper runs therefore never
label their modelled STT, GST, stamp duty, exchange, SEBI, brokerage, DP, or
slippage amounts as assessed.

`ASSESSED` is available only through the C++ `AssessBrokerCharges` boundary.
This interface requires a non-synthetic schedule,
exact evidence bound to the same schedule ID, version, and digest, every
broker-charge line, matching raw-evidence digests, valid side and settlement
semantics, and a separately supplied qualified-evidence verifier. Structural
validation occurs before verifier invocation. Slippage is never an assessed
broker line. A DP estimate cannot become assessed by relabelling it; an
assessed DP amount must come from the verified broker evidence.

There is no default or self-approving verifier. The synthetic schedule is
rejected before verifier invocation. No successful assessed example is claimed
in the test suite; a real positive assessment test requires real qualified
broker evidence.

## Paper, portfolio, reservations, and replay

Scheduled paper configuration pins the schedule and disables the legacy
basis-point fields. Starting cash and all bar prices must be exact paise. Buy
affordability evaluates fee-inclusive cash using the schedule rather than a
linear approximation. Each fill stores its integer components and schedule
identity in the schema-validated run record, and those fields participate in
replay hashes. Repeating a run from the same inputs recreates component amounts,
cash, positions, DP decisions, and record bytes deterministically. The v2
schema covers itemized charges, residual orders and quantity totals:

| Contract | Repository path |
| --- | --- |
| Simulation run record v2 | `../../python/src/nirnay/resources/schemas/research/simulation-run-record.v2.schema.json` |

The v1 schema and its fill/cash-only emitted-digest projection remain unchanged
for legacy replay; v2 is not a silent v1-compatible claim.

Order quantities and participation capacity are fixed at the decision close.
Capacity is `floor(decision_bar.volume * participation_numerator /
participation_denominator)`; the execution session's completed daily volume is
never an opening-fill authority. Sells consume capacity before buys. Missing or
zero decision volume produces no fill; there is no one-share override.
`max_open_gap_bps` compares each execution open with that instrument's previous
close using exact rational arithmetic. The execution open is used for fill
price, gap gating and binary fee-inclusive affordability only, never to resize
an order. An unaffordable executable buy has zero fill and an
`INSUFFICIENT_CASH` residual. Other unfilled quantities retain typed residual
orders with requested, filled and unfilled amounts, decision-dated liquidity,
participation capacity and a reason. `PARTIAL_UNFILLED` and
`PENDING_EXECUTION` are non-completion evidence, not accepted flat transitions.
Residuals and quantity totals participate in replay hashes. Content-addressed
checkpoints support persistent multi-session resume and deterministic replay;
failed resumed transitions leave the durable checkpoint unchanged.

C++ `Portfolio::Buy` and `Portfolio::Sell` continue to consume `CostBreakdown`.
`FeeInclusiveBuyCash` accepts only a digest-bound estimated breakdown with
reconciled non-negative components and computes turnover plus charges with
checked `Money` arithmetic. `InitialEstimatedBuyReservation` uses that result
in the existing financial-lifecycle reservation type. The older raw reservation
function remains available for legacy contracts but is not schedule-qualified;
its fill transition already rejects gross plus fees above the remaining hold.

The existing production order-proposal and signed-risk schemas do not yet carry
a charge-schedule pin. They are therefore not a qualified schedule-based
production route, and this change does not enable or authorize one. Contract
note ingestion and reconciliation must bind assessed evidence before production
qualification. C++ accounting journals preserve cost status, version identity,
schedule digest, settlement key, and integer components; older cost records
replay only as explicitly estimated legacy records.

## Legacy boundary and limitations

`EstimateCosts`, its floating-point slippage argument, legacy paper basis-point
fields, and older research diagnostics are compatibility behavior only. Their
outputs are estimates, never assessed or authoritative schedule results. New
reservations reject the unversioned C++ breakdown. The versioned C++ calculator
uses no floating-point money or slippage; floating-point reporting such as
break-even basis points is not an accounting input.

The remaining limitations are a synthetic-only Upstox fixture, no actual
settlement-calendar integration, no production qualified-evidence verifier, no
real assessed-evidence vector, and no schedule field in the legacy production
order/risk envelopes. Live controls and broker authority are unchanged.
