# Full-universe-first directive (AUTHORED policy)

Status: AUTHORED policy. This document declares scope, vocabulary and
evidence rules. It is not acceptance, qualification, certification or a
statement of current data coverage. It carries no run identifiers.

## 1. Policy statement

Selected-security-first design is retired. No production subsystem may
depend on a hardcoded list of selected securities. Every instrument class
inside the declared scope carries an explicit identity and contract schema,
and every provider source record receives an explicit disposition before it
is dropped, stored or reported.

## 2. Twelve-point full-universe-first policy

1. No production subsystem may depend on a hardcoded list of selected
   securities.
2. All instrument classes within the declared supported market scope must
   have explicit identity and contract schemas.
3. Every provider instrument-master record must receive an explicit
   disposition. No silent dropping.
4. All historical ingestion must operate across the complete supported
   universe, with resumable batching and deterministic reconciliation.
5. Every data field must preserve provenance, validity, freshness and
   missing-value semantics.
6. Features must be defined through a versioned, instrument-class-aware
   feature registry.
7. C++, Python and q must implement consistent calculation contracts.
8. Synthetic fixtures are for software tests only. They cannot establish
   real-data qualification.
9. Unsupported, unavailable, ambiguous, stale and invalid observations must
   remain explicitly visible.
10. Qualification must reflect actual data coverage, provider entitlement
    and independently reproducible evidence.
11. No new alpha strategy development should take priority over
    full-universe data correctness.
12. No live execution until research, accounting, operational risk,
    independent acceptance and compliance gates have passed.

## 3. Workstream scope

| Workstream | Declared scope | Concrete contract |
| --- | --- | --- |
| W21 | Full-universe instrument and contract coverage | Every declared class has an identity schema in `python/instrument_taxonomy.py`; equity ISIN is not a universal identity |
| W22 | Full-universe historical data platform | Ingestion across the declared universe, resumable batching, deterministic reconciliation and per-field provenance |
| W23 | Universal feature and analytics framework | Versioned, instrument-class-aware feature registry with consistent C++, Python and q calculation contracts |

W21 covers class identity and contract terms, not data completeness. W22
covers historical acquisition and reconciliation, not entitlement. W23
covers feature definition, not signal acceptance. Each workstream reports
its own disposition and evidence; none implies another workstream's exit.

## 4. Disposition requirement

| Rule | Requirement |
| --- | --- |
| Disposition census | 100% of source records carry an explicit disposition |
| Vocabulary | SUPPORTED, NOT_APPLICABLE, NOT_PROVIDED, NOT_ENTITLED, UNKNOWN, INVALID |
| Missing or unsupported input | Remains visible and fails closed to UNKNOWN |
| Inapplicable fields | Recorded as NOT_APPLICABLE, not as numeric zero |
| Source-dependent fields | Recorded as UNKNOWN until a provider contract is observed |
| Five-symbol smoke tests | Not acceptance proof; never recorded as acceptance evidence |

A record without a disposition is a defect in the disposition census, not a
dropped observation. `python/instrument_taxonomy.py` declares the class
schemas and field dispositions used by this census. The tests in
`tests/test_instrument_taxonomy.py` are synthetic software checks; they are
not a data-quality or qualification result.

## 5. Covered versus qualified

Covered means the class identity and contract schema is declared, the source
record carries a disposition, and an ingestion and analytics path is defined
for it.

Qualified means independently reproducible evidence establishes actual data
coverage, provider entitlement, provenance and acceptance for that class.
Covered does not imply qualified. Qualification is a separate gate and is
recorded with its evidence; this directive records no qualification state.

Five-symbol smoke tests exercise plumbing with a bounded sample. They are
not acceptance proof, not a coverage census and not a qualification gate.

## 6. Evidence required for a full-universe claim

A full-universe claim is supported by a class-by-class disposition census,
provider entitlement records, reconciliation results, provenance for each
field and an independently reproducible run. Absent any of these, the
claim stays INCONCLUSIVE. Under point 12, no live execution follows from a
coverage or feature result.
