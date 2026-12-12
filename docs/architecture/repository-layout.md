# Repository layout and ownership boundaries

Status: APPROVED FOR INCREMENTAL IMPLEMENTATION, not production acceptance.

## Principles

1. Organize by authority and failure semantics, not by technology fashion.
2. Keep components small enough to own and test, but never split files to satisfy an arbitrary byte count.
3. Use Git moves, explicit import migrations, immutable baselines, and full regression evidence for every structural phase.
4. Research may propose intentions. It never receives broker, ledger, reservation, or live-route authority.
5. Generated data and logs are not source; immutable evidence is not rewritten to match a new layout.

## Canonical source areas

| Area | Responsibility |
| --- | --- |
| `include/` and `src/` | C++ execution authority, admission, risk, accounting, provider access, and shared contracts |
| `q/` | KDB-X/q analytics and recovery functions |
| `python/src/nirnay/contracts/` | Strict JSON and canonical-encoding primitives |
| `python/src/nirnay/data/` | Dataset, calendar, corporate-action, and provenance contracts; introduced by a later migration phase |
| `python/src/nirnay/identity/` | Instrument identity, registry, aliases, and taxonomy; introduced by a later migration phase |
| `python/src/nirnay/providers/` | Broker/provider adapters without financial or execution authority; introduced by a later migration phase |
| `python/src/nirnay/research/` | Research runtime, experiments, features, validation, and typed strategy proposals |
| `contracts/` | Versioned language-independent schemas and controlled fixtures |
| `reference-data/` | Immutable, digest-pinned provider/reference snapshots |
| `governance/` | Current state, acceptance records, blockers, and evidence registers |
| `docs/architecture/` | Component contracts and architecture decisions |
| `docs/migrations/` | Explicit source and import migration records |
| `tests/` | Cross-language tests; `tests/research/` contains the Python research suite |
| `scripts/` | Reviewed build, test, assurance, migration, and operational entry points |
| `data/` | Ignored runtime data and worktree-local virtual environments |
| `logs/` | Ignored test, operational, and recovery logs; only its policy documents are tracked |

Areas marked for a later phase are target boundaries, not claims that those directories already exist or are qualified.

## Dependency direction

- Providers depend on shared contracts and identity, never on research strategies.
- Research depends on admitted datasets and provider-neutral canonical events.
- Research produces proposals only; it cannot construct broker orders or mutate financial state.
- C++ admission and risk authorities independently validate proposals and reservations.
- PostgreSQL is the sole order, reservation, outbox, replay, and accounting-transition authority.
- KDB-X/q is an analytics consumer and projection, not an alternate order or financial authority.
- Production composition owns transport selection. Tests never inject production-selectable transports or verifiers.

## Test and generated-artifact layout

- Python and C++ tests remain independently invocable as well as through the common test workflow.
- Test fixtures with market-shaped historical policy restrictions retain their immutable inventory paths.
- `logs/tests/<run-id>/` stores console logs, JUnit files, environment metadata, and isolated temporary directories.
- Build trees, virtual environments, caches, and generated evidence remain untracked.
- A passing test log is local engineering evidence, not independent or production acceptance.

## Git workflow

- Large moves occur on a dedicated topic branch/worktree from an immutable baseline.
- Each structural phase is separately reviewable and tested before the next phase.
- No history rewrite, stash-based concealment, generated-artifact commits, or direct production enablement.
- Final acceptance requires a clean tree, exact-head tests, reviewed provenance, and updated governance records.
