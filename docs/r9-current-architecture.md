# R9.0 current architecture — authoritative map after PR #101

Status: AUTHORITATIVE CURRENT map of the production state after PR #101,
with PR #103 as the next planned integration unit. Portable research
scope; no live qualification; native q GATED_NOT_RUN; NO TRADE.

This document supersedes the PRE-implementation planning map in
`docs/r9-architecture-map.md`, which is retained as HISTORICAL evidence.
Defect dispositions are in `governance/r9-defects-register.csv`.
Line coordinates are read from the working tree at the PR #101 baseline;
re-check them at review time. No commit SHA, CI run ID or bundle digest
is pinned here.

## 1. Source authority boundaries

The Provider enum at `include/quant.hpp:229` has kFyers, kUpstox,
kZerodha, kSynthetic and kUnknown. An unset source no longer defaults to
synthetic; it is kUnknown. Risk evaluation rejects synthetic and unknown
source at `src/engine.cpp:3617-3758`, and the report requires an explicit
source authority.

Boundaries and their present disposition:

| Boundary | Location | Present disposition |
| --- | --- | --- |
| Normalisation | `src/market_data.cpp:1143` | Raw array census built before filtering |
| Journal replay | `src/engine.cpp`, `MarketDataPipeline::Publish` | Source ordinal restored then checked by `SourceAdmissible`; missing source fails closed |
| Direct q client | `src/kdbx.cpp`, `KdbxClient::IngestQuote` | `SourceAdmissible` runs before any connection; synthetic only via isolated test flag |
| q ingest | `q/quant.q`, `.quant.ingest` / `.quant.ingestJson` | Source allowlist, non-empty canonical ID and value validation; synthetic only in isolated test mode (native runtime NOT_OBSERVED) |
| Risk gate | `src/engine.cpp`, `RiskEngine::Evaluate` | Synthetic and unknown rejected via `SourceAdmissible` |
| Self-test | `src/kdbx.cpp`, `KdbxClient::SelfTest` / `Benchmark` | Synthetic labelled `kSynthetic`, admitted only after verified isolated test mode |

A provider label is metadata, not provenance: no entitlement, capture
digest or observation time travels with it (R9-017). Raw compressed BOD
bytes are not preserved or hashed (R9-019).

## 2. Seed removal and raw census

`config.toml:45-48` declares the full eligible universe from the provider
BOD file; UNIVERSE_LIMIT is a display cap only. The seed intersection is
removed from production acquisition and report paths. `HistoryTargets`
at `src/market_data.cpp:1423` and `SyncHistory` at
`src/market_data.cpp:1641` operate on the eligible universe.

`BuildRawUniverseCensus` at `src/market_data.cpp:1363` builds the census
from the raw provider array before filtering, and the census is published
to the universe census report at `src/market_data.cpp:1683`. The census
is aggregate only; no per-record disposition ledger exists (R9-018), and
no raw byte archive is bound to it (R9-019).

## 3. Historical route and requested window

`kUpstoxHistoryBase` at `src/market_data.cpp:26` is the V3 base;
`HistoryRequestUrl` at `src/market_data.cpp:1309` uses the documented
`days/1` V3 path. The V2 base remains for market-status calls, not for
historical candles. The `csv_schema` field is set to v3 at
`src/market_data.cpp:1657`. Live entitlement qualification and a raw
payload archive remain NOT QUALIFIED (R9-002), and `BuildHistoryCsv`
does not validate the requested from/to window (R9-020).

## 4. Canonical identity scope

`CanonicalInstrumentId` builds a W1 cash-equity id from the versioned
tuple (v1, exchange, segment, ISIN, trading series), matching the Python
registry derivation. Non-cash classes receive an empty id rather than an
invented one; the C++ InstrumentClass enum at `include/quant.hpp:395-404`
still has eight coarse values and production importers do not call the
Python taxonomy validators (R9-023). The q `canonicalInstrumentId`
column is present on the canonical tables.

`q/quant.q` declares schema version 3. It carries `canonicalInstrumentId`
on the canonical tables and enforces a source allowlist in production;
`synthetic` data is accepted only in isolated test mode. Older HDB
generations must be re-pinned or migrated before recovery. Native q is
GATED_NOT_RUN, so this schema is code-verified but not runtime-qualified.

## 5. Calendar and dataset status

`contract.calendar_verified` is initialised false at
`src/market_data.cpp:1651`; the contract id is the unverified sentinel.
`ResolveHistorySyncStatus` at `src/market_data.cpp:1527` returns a
partial status when sessions are present but the calendar is unverified,
and the report command at `src/main.cpp:822-826` requires the verified
flag before a dataset can be treated as complete. An unverified calendar
does not produce a complete contract in this state.

## 6. Remaining NOT IMPLEMENTED items

- Multi-class acquisition: class-aware schemas exist in Python only;
  production acquisition and the C++ enum are not aligned (R9-023).
- Per-record disposition ledger: the census is aggregate (R9-018).
- W22 scheduler: no resumable full-universe batch scheduler exists;
  W22 is NOT IMPLEMENTED in `docs/master-acceptance-register.md`.
- Production publisher: `MarketDataPublisher` at
  `include/quant.hpp:1150-1152` has no production implementation
  (R9-021).
- Native-q: hosted native q is GATED_NOT_RUN. `bars` is keyed by
  `date` and `canonicalInstrumentId`; `symbol` is an attribute column,
  so a rename no longer splits history (R9-022 needs native runtime
  verification).
- Raw compressed BOD archive and byte digest (R9-019).
- Requested-window validation in the canonical CSV builder (R9-020).
- Universal feature framework (W23): an offline q feature contract
  exists; no class-aware production registry.

## 7. Status boundary

Nothing in this map claims live qualification, independent acceptance,
full-universe coverage, an authoritative NSE calendar, or trading
authorization. Synthetic fixtures remain tests only under `RULES.md`.
The trading decision is NO TRADE and live execution is DISABLED. Native q
is GATED_NOT_RUN. PR #103 is a planned review unit, not an accepted
release, and no outcome is claimed for it.
