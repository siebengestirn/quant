# R9.0 integration plan — dependency order and PR sequence

Status: planning artifact written before R9.0 implementation. It defines
integration dependencies and reviewable PR boundaries; it does not record
implementation results. It carries no commit SHA, CI run ID or bundle
digest. A merged PR or a green CI gate is not production integration.

Defects are registered in `governance/r9-defects-register.csv`; the audited
production paths are mapped in `docs/r9-architecture-map.md`. Line
coordinates follow that audit baseline; re-check them against the working
tree at PR review time.

## 1. Five non-negotiable invariants

1. No production subsystem depends on a hardcoded selected-security list.
   The full supported universe is the acquisition scope. Basis:
   `RULES.md:3-4`.
2. Every provider instrument-master record receives an explicit
   disposition. No silent dropping. Basis: `RULES.md:10-11`.
3. Identity is canonical and instrument-class-aware. Equity ISIN is not a
   universal identity and no field value is fabricated. Basis:
   `RULES.md:6-8` and `governance/full-universe-directive.md:45`.
4. Provenance, validity, freshness and missing-value semantics are
   preserved. Unsupported, unavailable, ambiguous, stale and invalid
   observations remain visible. Basis: `RULES.md:17-18` and
   `RULES.md:29-30`.
5. Synthetic fixtures are for software tests only and there is no live
   execution. Basis: `RULES.md:26-27` and `RULES.md:39-41`. The boundary
   at `src/engine.cpp:1082-1093` stays closed in this release series.

## 2. Mandatory end-to-end evidence chain

No PR closes an integration gate unless the following chain is traceable
from a real source record to an evaluated risk decision:

| Link | Required evidence | Current gap |
| --- | --- | --- |
| Official source | Entitled provider BOD and historical payloads with raw capture | V2 route at `src/market_data.cpp:23` and `src/market_data.cpp:1363` |
| Canonical identity | Class-aware id joined across provider records | ISIN or provider key at `src/market_data.cpp:1347-1349` |
| Real historical data | Complete canonical series with per-field provenance | `min_rows = 1` at `src/market_data.cpp:1338` |
| Verified calendar | Official session set checked for completeness | Self-derived set at `src/market_data.cpp:1331` |
| Canonical C++/Python/q records | Matching identity, source and validity columns | Unkeyed q tables at `q/quant.q:29` and `q/quant.q:45` |
| Features | Versioned, class-aware definitions with parity | Symbol-keyed features at `q/quant.q:53` |
| Risk evaluation | Approval on a real-sourced quote with matching identity | Source not checked at `src/engine.cpp:3617-3758` |

The chain order is mandatory. A downstream link cannot be claimed from a
synthetic fixture or from an offline adapter alone.

## 3. Dependency plan

Source authority is the foundation because no downstream record can be
trusted before its source is represented. B consumes A; C consumes A and
B; D consumes A and C. E consumes C and D; F consumes E; G consumes B and
E; H consumes D and G; I consumes E and H; J consumes F and I; K consumes
H; L consumes J and K; M consumes H and I; N consumes every prior PR.

Each PR changes one integration boundary, keeps documentation and tests in
the same PR as code, and states which defect rows it closes. No new alpha
strategy work takes priority over universe data correctness.

## 4. PR sequence R9.0-A through R9.0-N

| PR | Scope | Depends on | Integration exit | Consumer |
| --- | --- | --- | --- | --- |
| R9.0-A | Source authority | none | Real source survives construction, replay and risk rejection of synthetic | Risk and q paths |
| R9.0-B | Full-universe ingestion | A | No seed filter in production paths; full universe with storage keys and reconciled status | Dataset contract |
| R9.0-C | Canonical identity | A, B | One class-aware id across C++, Python and q and into report signals | Risk identity match |
| R9.0-D | Provider unification | A, C | One qualified provider route with raw archive; V2 production call removed | Acquisition and journal |
| R9.0-E | W1 instrument master and W5 calendar | C, D | Effective-dated registry and authoritative session set wired in | G and I |
| R9.0-F | W6 corporate actions | E | Versioned action ledger joined by canonical id | J |
| R9.0-G | W22 historical platform | B, E | Resumable batching and deterministic full-universe reconciliation | H |
| R9.0-H | W4 provider-to-journal-to-q path | D, G | Canonical events replay into q with source and identity intact | M and N |
| R9.0-I | W23 feature registry | E, H | Versioned class-aware definitions with C++ and q parity | J |
| R9.0-J | W7 research acceptance | F, I | Trial registry and statistical checks on real data | L and N |
| R9.0-K | Accounting postings and reconciliation | H | Integer postings traceable to canonical events | L |
| R9.0-L | Paper OMS lifecycle | J, K | Full lifecycle on canonical records with restart evidence | N |
| R9.0-M | Native-q persistence | H, I | Keyed canonical tables and hosted native-q gate passed | N |
| R9.0-N | Independent acceptance | all prior PRs | Independent disposition of the full evidence chain | Release decision |

## 5. R9.0-A — source authority

Files: `include/quant.hpp:227`; `include/quant.hpp:421-440`;
`include/quant.hpp:477-490`; `src/engine.cpp:1082-1093`;
`src/engine.cpp:1232-1326`; `src/engine.cpp:3617-3758`;
`src/main.cpp:748-893`; `src/market_data.cpp:1395-1420`;
`tests/tests.cpp:80-98`; `tests/tests.cpp:2344-2355`.
Defect rows: R9-006, R9-007, R9-008, R9-012.

Exit criterion: a Quote reaches risk evaluation only with an explicit
authoritative source; default construction cannot supply that source; the
same source survives journal replay into q; Evaluate rejects synthetic or
unknown source before setting `approved`.

Positive tests: a quote with an authoritative provider source, matching
identity and valid depth is approved; a replayed event restores its source
field and publishes it to the q `source` column.

Negative tests: a default-constructed quote is rejected; a quote whose
source is dropped from the payload is rejected on replay; `GoodQuote` as a
synthetic fixture is rejected by `TestRisk`.

Consumer path: `src/main.cpp:888-893` builds the signal and quote,
`src/engine.cpp:3617-3758` evaluates, `src/engine.cpp:1232-1326` replays
and publishes, `q/quant.q:29` stores the source.

## 6. R9.0-B — full-universe ingestion

Files: `config.toml:45-62`; `src/main.cpp:661-780`;
`src/main.cpp:1345-1470`; `src/market_data.cpp:1282-1502`;
`include/quant.hpp:299`; `include/quant.hpp:1485`;
`tests/tests.cpp`; `governance/r9-defects-register.csv`.
Defect rows: R9-001, R9-003, R9-004, R9-015.

Exit criterion: no production path intersects eligible instruments with
the seed list; every eligible source record has a disposition; storage
keys exist for equities and indices; `SyncHistory` assigns `kComplete` or
`kPartial` from reconciled coverage; the command exit matches that status.

Positive tests: a universe larger than the seed set yields a complete
target set; an equity CSV is written through its storage key; a fully
reconciled sync reports `kComplete` and exits zero.

Negative tests: a missing source record produces a disposition and a
partial status, not a silent drop; a missing storage key fails the write
with an explicit error; coverage below the declared set cannot be reported
as complete.

Consumer path: `config.toml:45-62` supplies entitlement and scope,
`src/main.cpp:661` loads the BOD universe, `src/market_data.cpp:1282`
syncs history, `src/market_data.cpp:1440` publishes the contract,
`src/main.cpp:748` builds the report.

## 7. R9.0-C — canonical identity

Files: `include/quant.hpp:392-419`; `include/quant.hpp:477-490`;
`src/market_data.cpp:1347-1353`; `src/main.cpp:888-893`;
`q/quant.q:29`; `q/quant.q:41`; `q/quant.q:45`;
`q/quant.q:50`; `python/instrument_taxonomy.py:26-38`;
`python/instrument_registry_service.py`; `tests/tests.cpp`.
Defect rows: R9-009, R9-011, R9-014.

Exit criterion: one canonical class-aware id is carried by C++ records,
signals and q tables and matches the Python registry; `BuildReport` sets
`permanent_id`, `venue` and `listing_id` so the `Evaluate` identity match
can succeed in production; ISIN is not used as a universal id.

Positive tests: an Upstox record and its FYERS counterpart resolve to the
same canonical id; a report signal matches its quote on all three identity
fields; a q record joins to the registry by that id.

Negative tests: an ambiguous or expired resolution produces no canonical
id and is rejected; a signal with an empty venue or listing id is rejected;
a reused ISIN across classes fails closed.

Consumer path: `src/market_data.cpp:1347-1349` assigns the id,
`src/main.cpp:888-893` sets signal identity,
`src/engine.cpp:3629-3637` matches it, `q/quant.q:45` stores it.

## 8. R9.0-D — provider unification

Files: `src/market_data.cpp:23`; `src/market_data.cpp:26`;
`src/market_data.cpp:991`; `src/market_data.cpp:1025`;
`src/market_data.cpp:1363`; `src/market_data.cpp:1528`;
`src/market_data.cpp:1564`; `src/market_data.cpp:1615`;
`python/upstox_v3.py`; `python/fyers_socket.py`;
`src/engine.cpp:1232-1326`; `tests/tests.cpp`.
Defect row: R9-002.

Exit criterion: the production historical route uses the qualified V3
adapter and raw payload archive; the V2 production candle call is gone;
both providers emit one canonical event schema with source and identity.
Live entitlement qualification remains a separate gate and is not claimed
by this PR.

Positive tests: a V3 candle payload normalizes into the canonical series;
the FYERS Data Socket adapter emits the same schema; the journal records
raw and normalized bytes with matching digests.

Negative tests: a V2 route used in production fails the integration test;
a malformed V3 payload fails closed; a payload without source or identity
is not published.

Consumer path: `python/upstox_v3.py` and `python/fyers_socket.py` feed
`src/market_data.cpp:1363` replacement, then `src/engine.cpp:1232-1326`
replays canonical events into q.

## 9. Scope boundary

Synthetic fixtures remain tests only under `RULES.md:26-27`. They cannot
establish real-data qualification, close the evidence chain in section 2
or support a risk approval claim. There is no live execution in this plan;
`src/engine.cpp:1082-1093` remains closed through R9.0-N. Merged PRs and
green CI gates are automated checks, not production integration and not
independent acceptance.
