# Contract-note and settlement reconciliation

## Authority and evidence boundary

The reconciliation layer is a pure comparison over existing accounting entries,
itemized charge breakdowns, verified contract notes, and settlement statements.
It does not create fills, postings, cash, positions, reservations, or route
authority, and it does not maintain a parallel ledger. PostgreSQL remains the
financial authority; this layer evaluates evidence supplied by a caller without
mutating that authority.

`ValidateExpectedAccountingCosts` accepts only internal calculated or estimated
expected costs. Contract-note charges use the separate
`ValidateAssessedContractNoteCharges` boundary, which requires `kAssessed`,
a `QUALIFIED_BROKER_EVIDENCE` schedule, exact schedule ID/version/digest
binding, complete itemized broker evidence, and zero slippage. Estimated charges
and
modelled slippage cannot cross that boundary.

`Reconcile` accepts `VerifiedContractNote` values rather than caller-constructed
contract-note trades. `VerifyContractNote` constructs one only after local
validation and approval by a `QualifiedContractNoteVerifier`. The verified
value retains the exact source artifact identity, charge schedule, raw evidence
digest, and itemized evidence so replay cannot silently substitute another
document.

Synthetic native fixtures prove comparison and verifier-boundary mechanics only.
They are not broker contract notes, depository statements, qualified charge
evidence, or independent production acceptance. No production statement adapter
or real qualified assessed-evidence fixture is included.

## Trade-level rules

Each expected and observed execution is compared by broker, execution, proposal,
legal entity, account, and canonical instrument identity. Side, quantity, price,
gross paise, schedule ID/version/digest, settlement date, raw-evidence digest,
and every itemized charge component must agree. Expected gross and net cash are
recomputed from quantity, price, side, and itemized charges rather than copied
from statement totals.

`INCOMPLETE` identifies absent, duplicated, conflicting, or otherwise unusable
evidence. `MISMATCH` identifies a well-formed financial difference or an
unexpected extra statement. `MATCHED` requires every trade and every
statement-level comparison to succeed.
A total that happens to agree cannot hide a trade-level difference, and matched
net totals cannot hide component-level differences.

## Settlement rules

Expected settlement deltas are grouped by legal entity, account, canonical
instrument, and settlement date. For each trade:

- BUY increases instrument quantity by the filled quantity and decreases cash by
  gross plus itemized charges.
- SELL decreases instrument quantity by the filled quantity and increases cash
  by gross minus itemized charges.

Cash and position expectations are signed 64-bit integer paise and quantities,
with overflow treated as incomplete evidence rather than a partial result.
Charges are not dropped or approximated. In particular, DP evidence is compared
at the account/instrument/settlement-date level, so statement aggregation cannot
conceal a missing first-sell charge or a duplicated charge.

Every reported difference identifies its scope and carries exact expected and
actual values. Settlement and DP comparisons additionally expose signed
actual-minus-expected integer differences when representable; malformed or
missing evidence never invents a numeric difference. Callers can therefore
measure zero or nonzero unexplained quantity, gross, component, net-cash, and
position differences without floating-point tolerance.

## Current limitations

- No real contract-note or settlement evidence is qualified.
- No statement ingestion changes accounting state or authorizes a route.
- No production risk/order envelope schedule binding is added by this work.
- No continuous paper-session resume or production recovery claim follows.
- `NO_ROUTE`, `NO_TRADE`, `EXECUTION_MODE=DISABLED`, and
  `LIVE_TRADING_ENABLED=false` remain unchanged.
