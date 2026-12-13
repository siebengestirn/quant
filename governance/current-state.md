# Current engineering state — 12 December 2026

Baseline ancestry: `7cb246cc06cc8640b290f494cccc70d84346b997`. Exact current
source identity is read from Git, and the worktree must be clean for G0 closure.
No baseline commit was rewritten. These are local engineering results, not a
production release attestation.

## Release and execution disposition

- `NO_ROUTE` remains enforced. There is no production release authorization,
  production broker transport, or production broker-execution verifier.
- Independent technical, security, operational, broker, account, and compliance
  acceptance is pending. Implemented and locally tested does not mean qualified
  for real money. No profitable live strategy is established.
- Provider policy: Upstox is primary broker and primary historical/analytics
  source; Zerodha Kite is backup broker only; FYERS is historical data only and
  has no execution role.

## Repository restructuring

- Phase 1 flattened the canonical research package to `nirnay.research` and its
  suite to `tests/research/`, with package version 0.6.0. The `nirnay-quantlab`
  console entry point remains supported.
- The full pinned Python 3.12 suite passed after the move: 1,939 tests, 12
  skips, 129 deselections and 2 subtests. Logs are under
  `logs/tests/layout-research-flatten/`.
- Phase 2 consolidated data, identity, provider, legacy research, and
  operational modules behind the canonical package boundaries. The full pinned
  suite then passed 1,944 tests with 12 skips, 129 deselections, and 2 subtests.
  Logs are under `logs/tests/layout-consolidation-final-3/`.
- Fresh Release and ASan/UBSan builds each passed all 14 runnable CTest targets.
  The destructive PostgreSQL execution target skipped because no disposable
  database reset was authorized for these runs.
- History and replay hardening added request-window, calendar-coverage,
  per-record identity, and replay-request binding checks. The q-enabled full
  suite passed 2,003 tests with no skips, 129 deselections, and 2 subtests.
  Logs are under `logs/tests/g2-history-replay-q-final-2/`.
- Component contracts and migration rules are documented in
  `docs/architecture/repository-layout.md` and
  `docs/migrations/python-research-layout-v0.6.md`. Native dependency-boundary
  and production qualification work remains open; G1 is not complete.

## Recorded working-tree evidence

These are working-tree records, not an exact-commit release attestation. The
fresh local verification performed for the G0 correction is separately scoped
below; production and independent acceptance remain absent.

- Native C++ checks under ASan/UBSan: **14,883 passed, 0 failures**.
- Taxonomy alignment (R9-014/R9-023): C++ carries the ten taxonomy-aligned
  instrument classes with legacy ordinals unchanged, canonical name
  round-trips, and an `applicable_fields` disposition matrix mirroring
  Python exactly. Production C++ universe parsing assigns `CASH_EQUITY`
  (security type still gates eligibility), legacy universe-CSV cash
  ordinals migrate at the read boundary, and Python snapshot admission
  enforces `validate_identity` with taxonomy analytics dispositions behind
  canonical eligibility. Derivative master import remains cash-only
  quarantined by design; independent acceptance remains pending.
- Source provenance (R9-017): production quotes and bars must carry a
  capture SHA-256 over the exact raw payload bytes, an entitlement
  reference, and an observed-at time. `SourceAdmissible` fails closed on
  unbound, partial, or malformed provenance; journal payloads and the
  `RiskAuthorization` signature bind provenance, and snapshot verification
  rejects tampering. Parsed quotes stay unbound until raw-byte ingestion
  binds them; Upstox ingestion binds the exact raw response digest. Origin
  authenticity and entitlement validity remain qualification evidence, and
  no live route is enabled.
- The analytics-only KDB-X publisher adapter passes isolated quote/bar
  self-tests and pre-connection source rejection. Explicit replay projection
  writes no recovery checkpoint and creates no execution authority.
- Raw universe evidence checks cover exact compressed-byte round trips,
  content-addressed capture paths, per-record disposition reconciliation, and
  misclassification, truncation, and reordering rejection.
- ExecutionGateway interlock checks passed on Release, ASan/UBSan, and the
  q-enabled build: missing, denied, throwing, and root-disabled policies cause
  zero store transitions and zero transport calls.
- Fourteen non-PostgreSQL CTest tests passed; the separate PostgreSQL execution
  test also passed, covering all 15 configured tests.
- PostgreSQL execution integration on Release and ASan/UBSan: **334 passed, 0
  failures** on each lane.
- Signed admission on Release and ASan/UBSan: **32 passed, 0 failures** on each
  lane, including 21 PostgreSQL checks.
- ASan/UBSan component checks: signed artifacts 136, trust root 8,
  authenticated registry 27, route authority 24, exposure 53, accounting 129,
  and financial reservation lifecycle 167, all with zero failures.
- Complete Python regression: **2,007 passed, 0 runtime-dependent skips, 129
  deselected, and 2 subtests passed**. Every local runner group passed,
  including all 30 isolated
  native-q integration tests and the migrated canonical package suites.
- HISTORICAL local verification: exact clean commit
  `fba10d35c1527923e4833db9329b7c3da8afdfc8` also passed that full suite.
  Logs are under `logs/tests/exact-head-fba10d3/`; no release
  bundle or independent acceptance follows from this local result.
- HISTORICAL local verification: exact clean commit
  `ca609d19f54684ac25b21f7402e5f269b4e51625` passed the same full suite with
  no skips. Logs are under `logs/tests/exact-head-ca609d1/`. This attestation
  documents that tested commit; it does not attest a later documentation or
  source commit, create a release bundle, or confer independent acceptance.
- HISTORICAL local verification: exact clean commit
  `7b5a736adb0d5e72ad5800ef633d59937d69c6ac` passed the full q-enabled suite
  (2,007 tests, 0 skips, 129 deselections, 2 subtests; native checks 14,883
  on Release and ASan/UBSan). Logs are under
  `logs/tests/exact-head-7b5a736/`. This attestation documents that tested
  commit; it does not attest a later documentation or source commit, create
  a release bundle, or confer independent acceptance.
- Scoped governance closures: **58 scoped closures**;
  `production_qualified=false`.
  These are scoped local engineering records, not independent acceptance.
- ThreadSanitizer local lane (`-DQUANT_THREAD_SANITIZER=ON`, KDB-X off):
  all 14 runnable CTest targets pass with zero ThreadSanitizer warnings
  (destructive PostgreSQL lane skipped; no disposable database authorized).
  Logs are under `logs/tests/tsan-lane/`. No hosted ThreadSanitizer result
  is claimed. All 30 local
  isolated native-q tests passed; hosted qualification remains gated. No current
  remote CI run or clean exact-commit release bundle binds this working tree.

## 2026-12-12 G0 correction verification

The following results were freshly executed against the content now pinned by
the baseline commit, not copied from the imported completion summary:

- Release build completed all 64 build steps with KDB-X disabled.
- The full offline Python runner passed 1,939 tests under worktree-local Python
  3.12.13 with pinned constraints, with 12 runtime-dependent skips, 129
  deselected cases and 2 subtests. Logs are under `logs/tests/`. This includes
  119 focused governance tests and 112 offline Sandbox tests.
- Native unit checks passed 14,795/14,795; the SPSC concurrency check and
  configuration validation passed.
- Offline component checks passed with zero failures: signed artifacts 136,
  trust root 8, authenticated registry 27, route authority 24, exposure 53,
  accounting 129 and financial reservation lifecycle 167.
- Signed admission passed 11 local checks with
  `admission_postgresql=NOT_OBSERVED`.
  The 21 PostgreSQL admission checks and destructive execution integration were
  not run in this review. No networked doctor, credential, broker-order or
  shared-database operation was invoked.

These results establish local software evidence only. They do not close any
production, recovery, security, statistical, regulatory or live-money gate.

## Coherent financial lifecycle

The consolidated financial schema separates route state from execution state.
`ACKNOWLEDGED` and `UNKNOWN` remain transport dispositions, while execution
progress is independently `UNFILLED`, `PARTIALLY_FILLED`, or `FILLED`. A fill
cannot erase dispatch ambiguity or make an order dispatchable again.

Reservations preserve original authorized amounts and explicitly store remaining
cash and quantity. BUY reserves an all-in cash envelope; each fill consumes
`gross_paise + fees_paise`. SELL reserves only quantity and accepts zero cash.
Partial fills retain the remaining hold. Completion or an explicit terminal
release zeroes remaining holds without erasing original authorization.
Cash-exhausted residual orders remain in reconciliation and block new admission.

Broker ingestion accepts bounded evidence, not a caller-constructed fill. The
configured verifier derives the canonical fill, binds it to exact evidence bytes
and the stored order, and records a stable verifier identity. No production
implementation of that verifier exists yet; the integration verifier is
test-only.

Duplicate fills rerun verification over persisted evidence and validate the
whole route, reservation, journal, and accounting history before returning.
Replay reconciles execution IDs, canonical entries, exact evidence bytes,
verifier identity, and every posting in both directions. Write-time replay runs
before commit as well as through the public read-only verifier.

## Migration, time, expiry, and recovery

- The financial cutover removes contradictory constraints in one transaction.
  Populated legacy orders lacking resolution, ownership, or signed reservation
  evidence are refused for explicit reauthorization. Legacy broker executions
  require an audited import; authority is never invented by a backfill.
- A session-scoped advisory lock serializes schema migration. Dedicated
  migration/runtime roles and deployment-time migration remain open work.
- Commit and dispatch revalidate time-sensitive authority after relevant lock
  waits. Lease fencing and recovery also use fresh post-lock time.
- `ExpireUndispatchedOrder` releases only unfilled orders with zero transport
  attempts and records `ORDER_EXPIRED`. ACKNOWLEDGED and UNKNOWN orders still
  require broker reconciliation.
- Dispatch replay binds worker, attempt ID, and lease evidence. Recovery cannot
  append UNKNOWN over inconsistent attempt, reservation, or accounting state.

## Isolated Upstox Sandbox integration

`scripts/upstox_sandbox_orders.py` implements only V3 place, modify and cancel
on `https://api-sandbox.upstox.com`. The dedicated Sandbox Keychain item is
`NIRNAY_UPSTOX_SANDBOX_TOKEN` / `nirnay-prime`; the Analytics token and API
Key/Secret are not used. Production/HFT hosts, localhost, arbitrary hosts and
redirects are rejected. Streaming response limits, strict JSON, payload schemas,
order-ID tracking and sanitized errors are covered by 112 offline checks.
Place/modify/cancel default to dry-run and require explicit confirmation. A
timeout is UNKNOWN and never retried. No authenticated Sandbox order was sent
during implementation. Sandbox is not connected to ExecutionGateway or the
financial ledger, and is not production broker qualification.

## Upstox read-only live qualification

The separate GET-only harness used the dedicated Analytics Token from Keychain
without persisting credentials. The complete master contains 138,251 unique
instrument keys and has pinned-reference SHA-256
`9422ffb9b1aa2f8a5d07f8adddc3f7daee36c038e0e63a4c6fd8a2bc11fc1558`.

- Smoke report `data/upstox-qualification-smoke-002/qualification-report.json`:
  8/8 successful requests, one valid daily history, and zero quality failures.
- Historical report
  `data/upstox-qualification-history-002/qualification-report.json`:
  **355/355 successful GET requests**, **348 feature entries**, **560,961
  observations**, zero quality failures, and no request-budget stop.
- These are bounded REST results, not proof of complete-calendar coverage,
  WebSocket continuity, retention rights, production entitlement, execution
  readiness, or alpha.

## HISTORICAL imported release record

This section is historical imported evidence, not a description of the current
working tree or a current release.

- R8.4.3 / PR #67 is COMPLETE under PORTABLE_RESEARCH. Its product-baseline
  record contains 46 W1 tests and 4 required checks; native q is GATED_NOT_RUN.
- The later PR #104 source-capture inventory records W1 72 tests; this is not a
  new measurement on the PR #67 product baseline. Runner execution is
  NOT_OBSERVED and the attestation mechanism is CHECKED.
- Historical release pins and branch-protection captures remain separate from
  current development evidence and do not authorize a route.

## Remaining production blockers

1. Production composition and independent qualification of the new default-deny
   ExecutionGateway interlock (`TD-052` / `SEC-024`). Offline tests prove that
   missing, denied, throwing, and root-disabled policies cause no store or
   transport calls; no production transport exists.
2. Actual Upstox order/fill transport, response schemas, a production execution
   verifier, and UNKNOWN reconciliation.
3. Authenticated production trust-root distribution, key custody, and rotation.
4. Authoritative Upstox funds, positions, and working-order snapshot ingestion.
5. Trusted database/monotonic clock health, production runtime composition, and
   lease/recovery qualification under fault injection.
6. Authenticated execution ingestion, charges, settlement, and contract-note
   reconciliation with zero unexplained differences.
7. Migration/runtime role separation, verified TLS, backup/restore, and failover
   drills. Concurrent constructor and populated previous-release qualification
   are not a substitute for deployment acceptance.
8. Exact-current full CI, hosted ThreadSanitizer/native-q qualification,
   and independent technical/security acceptance.
9. Written Upstox-primary and Zerodha-backup broker/account/compliance approval,
   plus a separate real-money release decision.
