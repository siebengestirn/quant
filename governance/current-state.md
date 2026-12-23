# Current engineering state — 18 December 2026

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

## 2026-12-18 review corrective implementation

- Paper orders use only decision-close equity, prices and volume for quantity
  and participation. Next-open data is limited to fill price, gap gating and
  binary affordability; tomorrow's open or session volume cannot resize orders.
  Content-addressed checkpoints provide fail-closed resume and replay.
- Forecasts require `AdmittedDatasetSnapshot` and `VerifiedFeaturePanel`; an
  arbitrary panel plus detached receipt is rejected. `PortfolioInputSnapshot`
  binds dataset, strategy, exact market observations, liquidity evidence,
  account state and versioned policies into every optimizer receipt.
- Training-only walk-forward calibration re-derives its input from the verified
  panel, freezes each model before validation and emits uncertainty, baseline,
  calibration, stability, drift, decay, coverage and net-cost diagnostics.
  Calibrated forecasts carry the complete frozen artifact; no strategy is
  thereby accepted.
- Native expected and assessed charge validation is split. Reconciliation
  requires `VerifiedContractNote`, assessed non-synthetic schedules, exact
  itemized evidence and source identity; 81 checks pass with zero failures.
- Runtime composition authenticates trust roots, deployment, route/risk,
  registry and broker-account snapshots, and verifier health without transport;
  14 checks pass with zero failures. Production custody, provider adapters and
  independent approval remain open.
- Complete Python regression: **2,188 passed, 30 runtime-dependent skips, 129
  deselected, and 2 subtests passed**. CTest passes 17 targets with three
  environment-dependent skips under `-j4`. CLI journal users are serialized by
  a CTest resource lock, and invalid dataset statuses are handled explicitly.
  The documentation and state-freshness gates pass. The
  one-test-per-100-code-lines policy passes for Python, C++, q, PostgreSQL and
  shell.
- Native C++ checks under ASan/UBSan: **15,008 passed, 0 failures**. The full
  ASan/UBSan CTest lane also passes with the same three environment-dependent
  skips. The ThreadSanitizer lane passes all 17 runnable targets with no
  reported race warnings and the same three skips.
- These are local engineering results only. External market-data entitlement,
  licensed-runner, independent research/security/operational, broker and
  regulatory acceptance remain pending. Live execution stays disabled.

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
- PostgreSQL execution integration on Release and ASan/UBSan: **370 passed, 0
  failures** on each lane.
- Adversarial acceptance (TD-044 to TD-047, local):
  `RunAdversarialAcceptanceIntegration` pins stale/invalid trust commit
  rejection (not-yet-valid permission, expired authorization,
  proposal/route binding mismatch, understated reservation, out-of-scope,
  over-route-max), risk-authorization replay consumption, fabricated-fill
  rejection (forged token, extra field, side mismatch, wrong proposal,
  cash overrun) with zero accounting effects, and UNKNOWN
  no-redispatch plus projection reconstruction after store reopen. Runs
  against a disposable loopback PostgreSQL cluster created for the test;
  the fixture verifier remains test-only and production trust/broker
  evidence remains open.
- Style-guide audit (2026-12-13): measured against
  `docs/engineering/style-guide.md` and its references. Ruff clean; SQL,
  JSON-fixture, Markdown, and q contracts compliant as recorded in the
  guide's audit record. Remediated: 581 clang-format violations across
  22 C++ files (formatting-only, verified on Release/ASan/TSan) and
  `#pragma once` converted to path-unique `#define` guards including the
  generator template. clang-tidy now runs pinned in CI with warnings
  as errors under the adopted check set (TD-054 implemented, PR #117).
- Code comments removed from every code file (526 Python, 1,106 C++,
  94 q; shell/CMake had none beyond shebangs) and enforced permanently
  by the `code-comments` gate in `scripts/style_contract.py`.
  Docstrings and shebangs remain as non-comment forms; digest-pinned
  SQL inside C++ string literals is schema data and was not stripped.
- Compliance mapping: NIST SP 800-218 (SSDF), SP 800-53 SA-11
  independent verification, and EO 14028 software-verification
  guidance are mapped to repository evidence in
  `docs/engineering/compliance-map.md`, together with Indian
  counterparts (CERT-In, MeitY/STQC and empanelled auditors, SEBI
  algorithmic-trading framework, NCIIPC, NABCB ISO/IEC 27001, DPDP).
  A CycloneDX SBOM is generated from the pinned constraints by
  `scripts/generate_sbom.py`; dependency vulnerability scanning is
  wired in CI (TD-055 implemented). Independent acceptance remains external.
- Execution clock authority wired (TD-046 partial): the previously
  orphaned execution-clock module and its tests are now built and run
  by CI. `PostgresExecutionStore` accepts an injected
  `ExecutionClock` (null selects existing system-time behavior) and
  fails closed on skew or regression at construction and on each
  authoritative read. Production trusted-time source and broker
  reconciliation remain open.
- Production Assurance Foundation v2 (workstream 1): SBOM-02 records
  probed native versions, OS/compiler/build provenance, the dependency
  graph, and optional artifact hashing. Hosted CI now runs pinned
  pip-audit scanning (TD-055 implemented, clean scan), a ThreadSanitizer
  job (CI-01), and a pinned clang-tidy-18 job whose adopted check set
  in `.clang-tidy` passes with zero warnings locally and in CI
  (TD-054 implemented; exclusions documented in the config). Hosted
  native-q (CI-02) and reproducible-build comparison (CI-03) remain
  open external gates.
- Tags removed by owner direction (2026-12-13): git policy now forbids
  tags (`milestone_tags.allowed=false`, enforced by
  `scripts/check_git_policy.py` for local and remote refs). The sole
  historical tag was deleted locally and remotely; its target commit
  remains reachable from main. Historical records mentioning the tag
  are retained as history.
- Signed admission on Release and ASan/UBSan: **32 passed, 0 failures** on each
  lane, including 21 PostgreSQL checks.
- ASan/UBSan component checks: signed artifacts 136, trust root 8,
  authenticated registry 27, route authority 24, exposure 53, accounting 129,
  and financial reservation lifecycle 167, all with zero failures.
- Complete Python regression: **2,010 passed, 0 runtime-dependent skips, 129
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
- HISTORICAL local verification: exact clean commit
  `1ce41425a2bc77c2dfa494fe1f7cbd1df1c2d339` passed the full q-enabled suite
  (2,010 tests, 0 skips, 129 deselections, 2 subtests; native checks 14,883
  on Release, ASan/UBSan, and TSan). Logs are under
  `logs/tests/exact-head-1ce4142/`. The recorded release baseline
  (`2bf62a4`) is intentionally unchanged; this entry attests the later
  merge commit without rewriting the historical baseline. It does not
  create a release bundle or confer independent acceptance.
- Scoped governance closures: **58 scoped closures**;
  `production_qualified=false`.
  These are scoped local engineering records, not independent acceptance.
- HISTORICAL local ThreadSanitizer lane before PR #117
  (`-DQUANT_THREAD_SANITIZER=ON`, KDB-X off): all 14 runnable CTest targets
  passed with zero ThreadSanitizer warnings (destructive PostgreSQL lane
  skipped; no disposable database authorized). Logs are under
  `logs/tests/tsan-lane/`; that local-lane record did not claim hosted TSan
  evidence. All 30 local isolated native-q tests passed; hosted native-q
  qualification remains gated.
- HISTORICAL merged PR #117 exact-head hosted CI passed core, ASan/UBSan,
  ThreadSanitizer, and clang-tidy. This records that head's workflow evidence,
  not independent acceptance or an expansion of the two required branch checks.

## Phase A baseline reconciliation — 13 December 2026

- Baseline snapshot: the canonical clone is this worktree
  (`siebengestirn/quant`); a source zip
  without `.git` cannot establish merge history and is not authoritative.
  After `git fetch --prune origin`, local `main` and `origin/main` are both
  `2bf62a43830d4096373005325d960d1021c511c8` on a clean tree. PR #105 merged
  at `ad93c57477a18e5397040b59ee990a6b7c8ef115` (head `5789b00`), PR #106
  merged at `2bf62a4` (head `e9f8223`); post-merge main-push CI runs
  `49092378899` and `49093055725` both succeeded. The `baseline-20261205`
  tag ref was missing locally and remotely while its annotated object
  survived dangling; the identical existing object was re-pointed locally
  and re-pushed, verified identical on both sides. No tag was recreated
  with new content and none was deleted.
- Branch-protection and ruleset APIs return 403 on this private repository
  plan, so protection settings are not re-verified live; the historical
  capture in `governance/branch-protection-capture.json` is unchanged and
  the PR/merge-commit policy was followed procedurally for #105/#106.
- Reproducible local lanes on the `2bf62a4` tree: Release `build/quant_tests`,
  ASan/UBSan `build-g2-san/quant_tests`, and TSan `build-tsan/quant_tests`
  each pass 14,883 checks with 0 failures (TSan concurrency target also
  passes). The pinned Python suite (`logs/tests/baseline-2bf62a4/`) passes
  2,007 tests with 0 skips, 129 deselections, and 2 subtests.
- `release-state.json` `current_development.baseline` is brought forward to
  `2bf62a4` so `scripts/check_release_state.py check` passes on a clean
  tree. The top-level HISTORICAL capture (R8.4.3/PR #67 baseline, PR #104
  inventory) is intentionally unchanged: current evidence lives in
  `current_development` and this file, historical evidence stays labelled.
- G1 dependency-boundary assessment (from source, this reconciliation):
  the Python `nirnay` module graph is acyclic (enforced by
  `tests/test_build_integrity.py`); package edges are contracts→errors,
  data→contracts+identity modules, identity→contracts and top-level
  `source_control`, providers→contracts+data, and
  research→contracts+data+identity+errors+`source_control`. No lower layer
  imports research and research never imports providers, and no two
  packages depend on each other mutually (enforced by test). C++ external
  dependencies are confined: curl/zlib only in `src/http_client.cpp`
  (extracted from the engine in the TD-053 refactor), libpq only in
  `src/execution.cpp`, OpenSSL only in
  `src/signed_artifacts.cpp`/`src/execution.cpp`, and the KDB-X header only
  in `src/kdbx.cpp`; `include/quant.hpp` depends only on the standard
  library. TD-053 is implemented (transport extracted; provenance
  vocabulary moved to contracts, eliminating the former data↔identity
  mutual edge). G1 production qualification remains open and is not
  claimed.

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

## External broker and data qualification — 18 December 2026

`governance/evidence-taxonomy.json` separates local implementation, local
qualification, external qualification, and independent acceptance. Historical
release PASS fields do not attest the current working tree or authorize
promotion between those categories.

- C++ and Python implement read-only V3 historical daily-candle adapters. The
  older V2-only defect description is superseded. Historical REST success is
  not continuous-feed qualification or an admitted dataset.
- Authenticated V3 WebSocket streaming remains unimplemented. Subscription
  completeness, gaps, reconnects, replay, and full-session evidence are open.
- The actual read-only account gateway still lacks one authoritative holdings,
  positions, open-orders and trades snapshot. Signed runtime account evidence
  and synthetic verifiers do not fill that external gap; missing fields cannot
  silently become zero balances or empty positions.
- No authenticated sandbox order has been sent. Only place, modify and cancel
  mechanics exist; acknowledgement, partial/full fills, rejection, timeout
  recovery and replay remain unqualified.
- NSE Circular NSE/INSP/77559 (20 November 2026), the May 2025 implementation
  standards, SEBI's retail framework, and current Upstox policies are captured
  in `governance/external-references/manifest.json`. Account classification,
  hosting, static IP, API scopes, algo tagging, private data rights, and the
  required broker undertaking remain pending written external answers.
- Upstox's published policy permits private long-term research storage and
  forbids third-party redistribution. Account applicability is not assumed;
  unresolved evidence entries remain unqualified.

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

## Product programme (NP-01 to NP-11)

Scope is locked in `docs/engineering/product-scope.md` (NP-01):
NSE cash equities, end-of-day, long-only delivery, Upstox primary,
real money disabled. The single machine-readable programme dashboard
is `governance/programme-dashboard.json` (milestones, workstreams
A-F, implementation paths, evidence, blockers, business outcomes,
and the TV-01 to TV-11 TradingView subprogramme); this section is
its human-readable mirror. Milestone status against that contract:

| ID | Status |
| --- | --- |
| NP-01 scope lock | This section and the scope document |
| NP-02 qualified daily data release | Strict scoped admission, identity-bound signature v2, coordinated reference/snapshot artifacts, revised corporate-action reconstruction, fail-closed source-authority/capture intake, corporate-action source reconciliation and q schema v4 bar lineage are implemented locally; authoritative external captures, rights, licensed native-q verification and independent data qualification remain outstanding |
| NP-03 research acceptance engine | Acceptance gates, feature/strategy registries, cross-sectional scoring, registered search and registry-bound feature lineage implemented locally; research jobs now require the strict NP-02 evidence bundle; no strategy accepted and the first campaign awaits an NP-02 qualified release |
| NP-04 portfolio construction | Registered cross-sectional score-to-alpha forecasts, externally pinned receipts, panel-evidence recomputation, covariance/risk adjustment, hard liquidity/sector/name/turnover controls, context-pinned Decimal targets and per-position explanations implemented locally with replay/tamper tests; historical-return integration is legacy only, no strategy is accepted, and qualified NP-02/NP-03 inputs remain |
| NP-05 paper/shadow operation | Daily paper runner, exact scheduled charges, volume participation caps, partial fills, residual orders, opening price bands and deterministic replay implemented locally; the Upstox schedule is synthetic, actual settlement-calendar and resume-loader support remain, and continuous/session operation is unproven |
| NP-06 production broker execution | Shared exact charges, fee-inclusive reservations and pure contract-note/settlement reconciliation with exact trade/component/cash/position/DP differences implemented locally; qualified statement adapters, schedule-bound production order/risk envelopes and runtime prerequisites remain, with production blocked on NP-05 and external gates (TD-044–049) |
| NP-07 production infrastructure/DR | `NirnayRuntime`, exact database UTC, deployment-only migrations, verify-only schema checks and least-privilege role boundaries implemented locally; production trust, TLS, backup/restore, failover and independent acceptance remain external |
| NP-08 independent G3/G8 | External; NOT ACCEPTED |
| NP-09 G9 authorization | External; BLOCKED |
| NP-10 G12 live-money authorization | External; NOT AUTHORIZED |
| NP-11 TradingView visualization | Dependency-free UDF datafeed implemented locally over canonical daily bars (config/search/resolve/history/time, D/W/M); downstream display only, no TradingView ingestion |

The shared charge contract, exact arithmetic, synthetic-evidence boundary, and
legacy production limitations are specified in
`docs/engineering/charge-model.md`. No charge schedule or test fixture grants
broker authority or qualifies live execution.

Every PR must name its NP milestone and the capability it completes;
infrastructure polishing without a product or safety reason is deferred.
Before merge, the PR must reconcile the affected milestone's implementation,
evidence, blockers, and next capability in the dashboard. The checklist in
`.github/pull_request_template.md` makes this an explicit review gate. The
historical `governance/release-state.json` baseline is intentionally preserved.

The immediate engineering milestone is **NP-02: Qualified Data Release v1**.
The next-cycle allocation is 30% data foundation and provenance, 25% alpha
research and strategy validation, 20% portfolio and paper execution, 20%
financial integrity and runtime, and 5% sustaining security and governance.
Provider entitlements, authoritative NSE evidence, and the licensed native-q
runner remain parallel external work. Native-q unavailability gates q
qualification, not unrelated Python dataset contracts. Strict-admission
fixtures are explicitly synthetic and test only MARKET-boundary mechanics; they
do not qualify external data or rights. Native v2/raw-capture verifiers are
integrity components, not a separate entitlement decision. Non-revised legacy
lineage is rejected, while coordinated snapshots preserve and recompute exact
revision chains and adjustment factors. Q schema v4 carries the complete
15-field bar lineage, rejects legacy eight-field bars and v3 checkpoints,
preserves the bar replay index across recovery, and refuses mixed dataset
manifests in one feature series. JSON v4 ingestion is closed to unknown fields
and explicitly allowlisted; raw bar reads and checkpoint mutation are isolated
test helpers. Native-q certification requires the v4 lineage/recovery tests.
Local C++ and offline contract evidence does not replace the licensed native-q
runner or qualify any external dataset.

Fail-closed acquisition intake records account-specific source authority and
capture provenance, archives exact raw and decoded bytes by content address,
and registers every new capture as `UNVERIFIED`/`NOT_RUN`; it never promotes a
capture to qualification. Corporate-action source reconciliation compares
economic terms, respects knowledge cutoffs and verifies adjusted-series
recomputation. These are local software capabilities exercised with synthetic
fixtures only: no confirmed authority, authoritative capture, NSE calendar,
corporate-action source or independently accepted dataset follows.

The coherent PR sequence is complete through runtime, database time, and
migration boundaries. No new
strategy families, provider integrations, TradingView expansion, or repeated
security/style work is planned without a new acceptance need. Passing tests
alone are not product progress.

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
8. Exact-current full CI, licensed hosted native-q qualification, and
   independent technical/security acceptance.
9. Written Upstox-primary and Zerodha-backup broker/account/compliance approval,
   plus a separate real-money release decision.
