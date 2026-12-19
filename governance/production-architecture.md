# Nirnay Prime production composition and reuse contract

## Purpose

This is the authoritative component boundary for the current refactor. It exists
to prevent independent packages from becoming parallel trading systems. Passing
a package test is not production acceptance. `NO_ROUTE` remains the only live
route disposition until every external gate is genuinely satisfied.

## One production flow

A single `NirnayRuntime` composition root must own the production flow in this
order; no CLI command or research engine may reconstruct a different chain:

1. authenticated deployment configuration and trust-root distribution;
2. healthy time authority (database UTC plus system/monotonic health evidence);
3. authenticated instrument release and deterministic provider resolution proof;
4. signed route permission for the exact strategy, account, venue and order;
5. signed risk authorization with the latest complete account snapshot and full
   cumulative exposure decision;
6. one serializable PostgreSQL transaction for account transition, order,
   reservation, replay consumption and journal commit;
7. attempt-fenced outbox dispatch, heartbeat and broker-specific reconciliation;
8. authenticated broker executions, balanced accounting, settlement and
   contract-note reconciliation;
9. independently verified recovery, deployment and release evidence.

A failure stops the relevant transition. It never invokes PaperBroker, synthetic
fills, fabricated account authority or a second shadow execution path.

## Component ownership and reuse

- **Identity:** `quant::RegistryRevision`, `ResolutionProof`, and
  `AuthenticatedInstrumentRegistry` provide one canonical resolver. Python and q
  consume bindings; they do not derive competing production identities.
- **Signed evidence:** `SignedArtifact`, `TrustedSnapshot`, OpenSSL Ed25519, and
  `quant::Sha256Hex` provide one encoding and one hash implementation. No
  package-local crypto or caller-selected keys are permitted.
- **Route:** `SignedRouteAuthorizationVerifier` is used only through
  `OrderAdmissionVerifier`; route-only checks are not order admission.
- **Exposure:** `AccountExposureSnapshot`, `CumulativeExposurePolicy`, and
  `EvaluateCumulativeExposure` provide one exact-integer delivery-LIMIT model.
  Legacy `quant::RiskEngine` remains research/legacy only.
- **Admission:** `SignedOrderAdmissionVerifier` composes route, registry, risk,
  and active account census. No production custom bypass verifier is allowed.
- **Persistence:** `PostgresExecutionStore` is the sole order, reservation,
  outbox, replay, and account-transition authority. Runtime and migration roles
  must be separated before deployment.
- **Dispatch:** `ExecutionGateway` plus attempt lease state provides one attempt
  protocol. No direct broker writes are allowed from Python, research commands,
  or another OMS.
- **Reservations:** `financial_lifecycle::Reservation` and its pure reducer
  share original and remaining cash/quantity semantics across commit, ingestion,
  retry, and replay. BUY consumes gross plus fees; SELL reserves quantity only.
- **Execution evidence:** `BrokerExecutionEvidence` and
  `VerifiedBrokerExecution` keep raw caller fills outside the authority
  boundary.
  A production verifier must derive fills from exact broker evidence; test
  verifiers remain test-only.
- **Accounting:** `accounting::AccountingEntry`, balanced postings, and
  transaction-local full replay validate entries, evidence, and every posting
  before commit and duplicate success. Legacy `quant::Portfolio` arithmetic is
  test/legacy support.
- **Analytics:** KDB-X/PyKX, the feature registry, and research reports are
  read-only. q and Python cannot authorize orders or invent financial state.
- **Providers:** Upstox is primary broker/data, Zerodha is backup broker only,
  and FYERS is historical only. Provider role is enforced at composition and
  route verification. FYERS has no execution adapter.
- **Sandbox:** `UpstoxSandboxClient` is an isolated development client for V3
  place, modify and cancel on `api-sandbox.upstox.com`. It uses a dedicated
  Keychain token, defaults to dry-run and never connects to ExecutionGateway,
  the financial ledger, Analytics or production order routing.

## Financial lifecycle invariants

- Route state and execution progress are independent. A fill never changes an
  `UNKNOWN` route into a dispatchable state.
- Original reservations are immutable audit values. Remaining values are reduced
  by the pure reducer and reach zero on terminal release.
- Every unfilled order stays in account reconciliation, including a partial BUY
  with zero remaining cash. That condition blocks new admission.
- Expiry is terminal only for unfilled orders with zero transport attempts.
  ACKNOWLEDGED and UNKNOWN orders require broker reconciliation.
- Duplicate ingestion reruns evidence verification and full replay. Idempotency
  is not a consistency waiver.
- Populated legacy orders without complete authority are refused for explicit
  reauthorization. A migration never invents missing signed evidence.

## Time and recovery rules

- The target production authority is database UTC with system/monotonic health
  evidence. The store now accepts an injected `ExecutionClock` seam
  (PR #119): with a clock injected it validates samples at construction
  and fails closed on skew or regression; with none injected (the
  default today) it uses system UTC exactly as before. Post-lock
  revalidation is implemented. Wiring a production clock source into
  the composition root remains future work (see sequence below).
- Database UTC is the authoritative execution timestamp. System UTC and
  monotonic readings are health evidence, not alternative authorities.
- Clock samples are validated for positive values, regression and bounded
  system/database skew, then acquired after relevant blocking locks.
- Clock-health failure latches the store; it never clamps time or converts an
  order to UNKNOWN merely to make progress.
- Lease expiry is checked again in SQL. Heartbeats cannot shorten leases and
  lease addition cannot overflow.
- Recovery of an abandoned attempt becomes UNKNOWN for broker reconciliation;
  expiry alone never authorizes another submission.

## Production/test boundary

- Test verifiers and scripted transports remain in test binaries only.
- `NirnayRuntime` must not expose an arbitrary transport/verifier injection that
  production configuration can select. Test composition is built separately.
- Test vectors use declared test keys and synthetic identifiers. They are never
  production roots, account snapshots, broker responses or release evidence.
- A boolean `read_ok`, credential presence, a valid signature or a passing local
  test is never promoted to live authorization by itself.

## Local runtime implementation boundary

PR H implements the local composition skeleton and migration boundary:

- `NirnayRuntime` requires distinct runtime and migration DSNs. Only its
  explicit `DeploySchema` operation runs the versioned migration module; normal
  store construction uses read-only `kVerifyOnly` schema/checksum verification.
- `PostgresExecutionClock` supplies exact database UTC nanoseconds, while system
  UTC and monotonic readings remain health evidence. Clock failures latch and
  never fall back to system time. Dispatch lease addition is overflow checked.
- `scripts/execution_roles.sql` documents separate migration and runtime roles.
  The runtime role has table DML plus read-only migration-manifest access and no
  DDL or migration-history writes. Future tables default to read-only until an
  administrator explicitly grants their DML. Test DSNs do not prove production
  role isolation, TLS, backup/restore, or failover.
- A healthy local runtime verifies projection health but exposes no dispatch or
  transport method. It remains `NO_ROUTE` because production trust, broker
  adapters, and independent approval are unavailable.
- `NirnayRuntimeComposition` now authenticates a pinned trust root, signed
  deployment, route/risk composition, instrument release and broker-account
  snapshot, and requires broker-execution and contract-note verifier interfaces.
  It composes only a no-transport gateway and marks recovery healthy after
  projection verification. Signed deployment pins `NO_ROUTE`, `DISABLED`, and
  `live_trading_enabled=false`; local verifier fixtures are not production key
  custody, broker adapters, or independent acceptance.

## Remaining refactor sequence

1. Construction-time clock seam, concrete database clock, and checked lease
   arithmetic are implemented locally. Production clock-source qualification,
   TLS, and independent recovery evidence remain open.
2. `NirnayRuntime` is implemented as a fail-closed local composition root;
   `src/main.cpp` remains read-only and explicitly `NO_ROUTE` by default.
3. Implement authenticated Upstox account snapshots and order/fill adapters with
   bounded schemas and real response evidence. No blind resubmission.
4. Qualify the production evidence verifier and actual Upstox execution adapter;
   independently reconstruct charges, cash and positions and reconcile contract
   notes before any release decision. Local fill/evidence/replay and pure
   reconciliation tests are not broker qualification.
5. Migration/runtime role separation is implemented locally. Verify production
   roles and TLS, test backup/restore and failover, rerun all local CI lanes,
   and obtain independent acceptance.
6. Only after authentic broker/account/compliance approval may a separately
   reviewed production root enable a bounded real-money route. Enabling it is
   not implied by this architecture or any code completion milestone.
