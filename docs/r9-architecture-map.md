# R9.0 architecture map — declared policy against production paths

> HISTORICAL PLANNING EVIDENCE — SUPERSEDED as the authoritative current
> map. This is the PRE-implementation source audit written before the R9.0
> code changes. Do not read its line coordinates or dispositions as current
> state. The authoritative current map is `docs/r9-current-architecture.md`;
> defect dispositions are in `governance/r9-defects-register.csv`.

Status: Quantitative Research and Trading Infrastructure — under
development; portable research scope; no trading authorization.

This planning artifact was written before R9.0 implementation. It records
read-only source inspection of the paths that exist in the working tree.
It is not acceptance, qualification, certification or a statement of data
coverage. It carries no commit SHA, CI run ID or bundle digest.

## 1. Evidence basis and status boundary

"Actual" in this document means the path compiled and invoked by the
production binary in this working tree, not a target design. "Declared"
means a policy or offline module that exists but is not wired into that
path. Each row is attributed to a file and line so a reviewer can check
it without relying on this prose.

A merged PR or a green CI gate is one automated check, not production
integration. Production integration requires the evidence chain in
`docs/r9-integration-plan.md` to run end to end on real data and to be
independently accepted before a high-risk release gate closes. Defect
dispositions are tracked in `governance/r9-defects-register.csv`.

Line coordinates are the read-only audit baseline recorded for this plan.
Source edits made after that audit are outside this planning artifact;
reviewers should re-check each coordinate against the working tree before
implementation begins.

## 2. Actual production call path

1. Entry. `CommandMarketReport` at `src/main.cpp:1006` and the report
   path at `src/main.cpp:1131` call `BuildReport` at `src/main.cpp:748`.
   Data sync is dispatched at `src/main.cpp:1345`.
2. Universe acquisition. `LoadUniverse` at `src/main.cpp:661` reads the
   BOD cache. `BuildReport` intersects eligible instruments with
   `app.config.seed_symbols` at `src/main.cpp:762-769`; the same list is
   declared at `config.toml:49-61`. `SyncHistory` at
   `src/market_data.cpp:1282` repeats the intersection at
   `src/market_data.cpp:1309-1314`, then falls back to the first
   `universe_limit` eligible instruments at `src/market_data.cpp:1316-1322`.
   The limit defaults to 60 at `include/quant.hpp:299`.
3. Price acquisition. The HTTP call at `src/market_data.cpp:1363` builds a
   daily candle URL from `kUpstoxBase` at `src/market_data.cpp:23`,
   which is the `/v2` API. The FYERS `/v3` base at
   `src/market_data.cpp:26` is used for profile only at
   `src/market_data.cpp:1025`. The offline V3 daily adapter
   `python/upstox_v3.py` is not in the production call path.
4. Normalization. Raw response bytes are written under
   `config_.history_raw_dir`, then parsed by `BuildHistoryCsv` declared at
   `src/market_data.cpp:1187` and called at `src/market_data.cpp:1395`.
   `PublishHistoryFile` at `src/market_data.cpp:1266`, called at
   `src/market_data.cpp:1408`, writes the canonical CSV. A parse with
   errors is not published.
5. Identity. `contract.instrument_ids` is filled from ISIN or provider key
   at `src/market_data.cpp:1347-1349`. `storage_keys` is assigned only
   inside the index loop at `src/market_data.cpp:1350-1353`. The equity
   path subsequently dereferences `contract.storage_keys.at(symbol)` at
   `src/market_data.cpp:1406` and `src/market_data.cpp:1449`. No
   `canonical_instrument_id` is read or written by C++ or q; the helper at
   `src/market_data.cpp:1340-1346` sanitizes id text for path use.
6. Calendar and contract. `contract.calendar_id` is set to the
   self-derived `NSE_CASH_DAILY_OBSERVED` at `src/market_data.cpp:1331`
   from sessions observed in fetched candles. `contract.min_rows` is 1 at
   `src/market_data.cpp:1338`; the contract is published at
   `src/market_data.cpp:1440`. `HistorySyncStatus::kComplete` and
   `kPartial` are declared at `include/quant.hpp:1485` and consumed at
   `src/main.cpp:589-608`, but `SyncHistory` assigns only `kBlocked` and
   `kFailed`, for example at `src/market_data.cpp:1287` and
   `src/market_data.cpp:1436`.
7. Risk. `BuildReport` fills `Signal` at `src/main.cpp:888-893` with
   symbol, strategy, score, features and `tradable`; it does not set
   `permanent_id`, `venue` or `listing_id`. `RiskEngine::Evaluate` at
   `src/engine.cpp:3617-3758` checks that these identity fields match the
   quote at `src/engine.cpp:3629-3637`, then checks freshness, price
   depth, spread and limits, and approves at `src/engine.cpp:3753`. It
   performs no check of `quote.source`. `Quote.source` defaults to
   `Provider::kSynthetic` at `include/quant.hpp:427`.
8. Report. `RenderReport` is declared at `include/quant.hpp:1636` and
   called at `src/main.cpp:1009`. The report carries risk rejections but
   no source-authority field that could close the gap in step 7.
9. q persistence. `MarketDataPipeline::Publish` at
   `src/engine.cpp:1232-1326` replays canonical events and builds a
   `Quote` at `src/engine.cpp:1266-1300`. It copies symbol, provider key,
   prices, volume validity and timestamps, and does not read a source field
   from the payload. q declares `source` columns on `quotes` and `trades`
   at `q/quant.q:29` and `q/quant.q:35`, but the replay path leaves the
   synthetic default in place. Only `bars` is keyed at `q/quant.q:41`;
   `quotes`, `trades`, `depth`, `instruments`, `signals` and `features`
   are unkeyed at `q/quant.q:29`, `q/quant.q:35`, `q/quant.q:38`,
   `q/quant.q:45`, `q/quant.q:50` and `q/quant.q:53`.
10. Execution boundary. `LiveRouteAuthorized` at
    `src/engine.cpp:1082-1093` returns false after its gate checks. Its
    only caller is `src/zerodha.cpp:184`. No live route exists.

## 3. Declared versus actual by component

| Component | Declared | Actual | Effect on integration |
| --- | --- | --- | --- |
| Instrument taxonomy | Ten class-specific identity and field-disposition schemas in `python/instrument_taxonomy.py:26-38`; directive at `RULES.md:6-8` | C++ `InstrumentClass` has eight coarse values at `include/quant.hpp:392-401`; no per-class disposition in C++ | Class-aware contracts are not applied to the production universe |
| Canonical identity | W21 bitemporal registry and effective dating at `docs/master-acceptance-register.md:222`; `canonical_instrument_id` across Python modules | No `canonical_instrument_id` in C++ or q; ISIN or provider key is used as the id at `src/market_data.cpp:1347-1349`; `q/quant.q:45` has no identity key | C++ and q records cannot join to the Python registry |
| Full-universe acquisition | No hardcoded selected list; complete supported universe at `RULES.md:3-4` and `RULES.md:13-15` | Seed filter at `src/main.cpp:762-769`, `src/market_data.cpp:1309-1314` and `config.toml:49-61`; capped fallback at `include/quant.hpp:299` | Coverage is a research seed set, not the declared universe |
| V3 adapter | W2 Upstox V3 adapter at `docs/master-acceptance-register.md:241`; offline `python/upstox_v3.py` | `/v2` base at `src/market_data.cpp:23`; `/v2` candle call at `src/market_data.cpp:1363`; `/v3` used for FYERS profile only | Production history still uses the V2 route and is not V3 qualified |
| Calendar completeness | W5 authoritative NSE calendar at `docs/master-acceptance-register.md:244`, `python/exchange_calendar.py` and `python/verified_calendar.py` | Self-derived calendar id at `src/market_data.cpp:1331`; `min_rows = 1` at `src/market_data.cpp:1338`; sessions come from fetched candles | Session completeness is not verified against an official calendar |
| Risk source authority | Synthetic fixtures are tests only at `RULES.md:26-27`; W17 live authorisation at `RULES.md:39-41` | Synthetic default at `include/quant.hpp:427`; no source check in `src/engine.cpp:3617-3758`; source dropped at `src/engine.cpp:1266-1300` | Approval cannot demonstrate that a real quote was evaluated |
| Sync status | `kComplete` and `kPartial` at `include/quant.hpp:1485`; consumed at `src/main.cpp:589-608` | Only `kBlocked` and `kFailed` assigned in `src/market_data.cpp:1282-1502` | A partial dataset is reported as failed, not qualified as partial |
| q schemas | Per-class identity and calculation contracts at `RULES.md:6-8` and `RULES.md:20-24` | Only `bars` keyed at `q/quant.q:41`; no canonical id in `q/quant.q:45` or `q/quant.q:50`; C++ features use symbol text | Cross-language records cannot be reconciled by identity |

## 4. Synthetic versus real path classification

| Path | Classification | Basis and limit |
| --- | --- | --- |
| Upstox BOD and daily candle HTTP calls at `src/main.cpp:661` and `src/market_data.cpp:1363` | Real provider route in code | Credential required; W2 live qualification not recorded at `docs/master-acceptance-register.md:241` |
| `python/upstox_v3.py` and `python/fyers_socket.py` | Offline adapters, not qualified | Injected transport and mocked tests; W2 and W3 status at `docs/master-acceptance-register.md:241-242` |
| Pinned public master bytes under `governance/instrument-master-snapshots.json` | Real captured public files, pinned reference | Identity evidence only; no live entitlement or data completeness claim |
| `GoodQuote` and synthetic candles at `tests/tests.cpp:80-98`, risk cases at `tests/tests.cpp:2344-2355` | Synthetic test fixture | Tests only by `RULES.md:26-27`; not evidence of real-data approval |
| Replay from journal to q at `src/engine.cpp:1232-1326` | Mixed path | Carries real events if the journal holds them, but drops their source authority field |
| `LiveRouteAuthorized` at `src/engine.cpp:1082-1093` | No execution path | Returns false; no live execution in this build |

## 5. What this map does not claim

This map does not claim full-universe coverage, W2 or W3 provider
qualification, an authoritative NSE calendar, real-data risk approval,
native-q qualification, independent acceptance or trading authorization.
It records the gap between declared policy and the current production
path. The sequencing that closes those gaps is in
`docs/r9-integration-plan.md`; each disposition is in
`governance/r9-defects-register.csv`.
