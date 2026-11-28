QUANT DEVELOPMENT DIRECTIVE — FULL-UNIVERSE FIRST

1. No production subsystem may depend on a hardcoded
   list of selected securities.

2. All instrument classes within the declared supported
   market scope must have explicit identity and contract
   schemas.

3. Every provider instrument-master record must receive
   an explicit disposition. No silent dropping.

4. All historical ingestion must operate across the
   complete supported universe, with resumable batching
   and deterministic reconciliation.

5. Every data field must preserve provenance, validity,
   freshness and missing-value semantics.

6. Features must be defined through a versioned,
   instrument-class-aware feature registry.

7. C++, Python and q must implement consistent
   calculation contracts.

8. Synthetic fixtures are for software tests only.
   They cannot establish real-data qualification.

9. Unsupported, unavailable, ambiguous, stale and
   invalid observations must remain explicitly visible.

10. Qualification must reflect actual data coverage,
    provider entitlement and independently reproducible
    evidence.

11. No new alpha strategy development should take
    priority over full-universe data correctness.

12. No live execution until research, accounting,
    operational risk, independent acceptance and
    compliance gates have passed.

13. The permanent working standard is recorded in
    `docs/working-standard.md`; apply it to every change.
    The authoritative current architecture map is
    `docs/r9-current-architecture.md`.
