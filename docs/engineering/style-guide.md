# Nirnay-Prime engineering style guide

This is the canonical engineering style contract for C++, Python, JSON,
Markdown, PostgreSQL, and q/KDB-X. It favors simple, fast, reviewable
code and explicit authority boundaries over clever constructs or arbitrary file
fragmentation.

## Reference policies

- [Google C++ Style Guide](https://google.github.io/styleguide/cppguide.html)
- [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html)
- [Google JSON Style Guide](https://google.github.io/styleguide/jsoncguide.html)
- [Google Markdown Style Guide](https://google.github.io/styleguide/docguide/style.html)
- [qbists q style guide](https://github.com/qbists/style), adapted from Stevan
  Apter’s “Remarks on Style”
- [PostgreSQL data definition](https://www.postgresql.org/docs/current/ddl.html)
- [PostgreSQL transactions](https://www.postgresql.org/docs/current/sql-begin.html)
- [NIST SP 800-218 SSDF](https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-218.pdf)
- [NIST SP 800-53 SA-11](https://nist-sp-800-53-r5.bsafes.com/docs/3-17-system-and-service-acquisition/sa-11-developer-testing-and-evaluation/)
- [EO 14028 software verification](https://www.nist.gov/itl/executive-order-14028-improving-nations-cybersecurity/software-supply-chain-security-guidance-2)

Indian counterparts (CERT-In, MeitY/STQC, SEBI, NCIIPC, NABCB) and the
control mapping are recorded in `docs/engineering/compliance-map.md`.

These references guide new work and remediation; they do not authorize a change
to an immutable contract, schema, fixture, or historical evidence record.

## Code comments

Code files contain no comments, in any language: no C++ `//` or block
comments, no Python `#` comments, no q `/` comments, no shell or CMake
comments, and no SQL comments in standalone SQL files. The binding gate
is `code-comments` in `scripts/style_contract.py`. Two forms are not
comments and remain: shebang lines (functional interpreter directives)
and Python docstrings (string literals). SQL text embedded in C++
string literals is digest-pinned schema data, not code comments:
changing it would break migration checksums, so it is neither stripped
nor scanned by the gate. `.clang-format` sets
`FixNamespaceComments: false` so formatting never re-adds comments.

## C++ contract

- Target C++20 without compiler-specific extensions. Keep headers
  self-contained,
  use path-unique include guards, and include what each translation unit uses.
- Preserve the existing `.hpp` convention for consistency. Do not mix in `.h`
  versions of the same interface or create transitive-include dependencies.
- Keep functions and public headers focused. Split by responsibility and failure
  semantics, not by byte count. Avoid unnecessary object ownership, global
  mutable state, and non-trivial static destruction.
- Use exact integer/fixed-point representations for money and quantities. Never
  silently widen, round, or convert financial values through binary floating
  point. Floats remain limited to explicitly non-authoritative analytics.
- Use `clang-format` with Google style and an 80-column limit. `clang-tidy`
  warnings are errors, not suggestions.
- Prefer simple standard-library facilities and explicit error handling. Any
  performance optimization must retain deterministic behavior and have evidence.

## Python contract

- Use one installed package and full package import names. Do not mutate
  `sys.path`, use relative imports, or load siblings through ad hoc path shims.
- Keep modules cohesive and imports acyclic. Research has no execution, ledger,
  reservation, trust-root, or production broker-write authority.
- Use four spaces, standard exception types, precise docstrings, type
  annotations on public interfaces, and no mutable default arguments.
- Do not use assertions for production validation. Assertions are expected in
  tests. Avoid catch-all handlers, hidden side effects, mutable global state,
  and unnecessary metaprogramming.
- Use the pinned Ruff configuration with an 80-column target. Existing long
  lines are remediated separately from behavior changes; no new long-line
  suppression or blanket formatting-only commit is allowed.
- Build and test through the pinned Python 3.12 environment. A checkout-only
  import is insufficient: installed-package and console-entry checks are also
  required.

## JSON and schema contract

- Use valid JSON with double quotes, no comments, meaningful versioned property
  names, and deterministic encoding. Reject duplicate keys before any semantic
  interpretation.
- Use lower camel case for new public API properties unless an existing
  versioned schema specifies another convention. Do not rename established
  `snake_case` evidence fields merely to follow a new preference.
- Use strings for enums, RFC 3339 for dates, and ISO 8601 for durations. Do not
  put JavaScript expressions, credentials, or executable content in JSON.
- Preserve canonical schema paths, digest pins, and fixture bytes. Treat
  packaged
  schema mirrors as generated package data and verify them against the canonical
  contract rather than deduplicating them manually.
- Canonical editable JSON uses two-space indentation, sorted keys, and a final
  newline. Classified raw fixtures are exempt from rewriting, not from parsing
  and schema-specific validation.

## Documentation contract

- Keep one H1 per document, unique descriptive headings, short introductions,
  accurate current content, and fenced code blocks with declared languages.
- Prefer portable Markdown, 80-column prose, numbered lists, informative links,
  and repository-relative paths that resolve. Use trailing backslashes only for
  deliberate hard line breaks.
- Record architecture decisions, migration semantics, acceptance evidence, and
  remaining blockers together. A polished document never upgrades an offline
  implementation to production qualification.
- Historical records retain their coordinates and caveats. Current records must
  not cite moved files as if the move had not occurred.

## PostgreSQL and financial-SQL contract

- PostgreSQL is the sole order, reservation, outbox, account-transition, replay,
  and accounting authority. Research datasets and q tables are derived models.
- Use schema-qualified, lower snake_case object names in the `execution` schema.
  Keep identifiers in allowlists or validated fixed sets; never interpolate a
  caller-controlled identifier into SQL text.
- Parameterize values through `PQexecParams` or an equivalent bound-parameter
  API. `SELECT *` and SQL string concatenation are forbidden in the execution
  source. Explicitly enumerate required columns and invariants.
- Use exact integer/NUMERIC financial values, UTC `TIMESTAMPTZ`, durable attempt
  identities, foreign keys and checks for structural invariants, and balanced
  double-entry postings. Never silently repair a discrepancy.
- Execute related financial transitions in one serializable transaction with
  the required advisory lock, fencing, retry, and recovery semantics. A timeout
  or disconnect is `UNKNOWN`, never proof of broker or database inaction.
- Migrations are explicit, versioned, digest-pinned, fenced, and separately
  deployable. Runtime roles are least-privilege and are not implicit schema
  owners. Rollback and populated-upgrade behavior must be tested.
- `scripts/style_contract.py` enforces the scoped mechanical SQL rules above;
  complete SQL correctness, isolation, and recovery require database and
  failure-injection evidence, not a text scan.

## q/KDB-X contract

- Follow qbists modularity: each function does one thing well, coupling is
  visible, shared functions are in utility directories, and local functions stay
  local. Keep the `.quant` entry namespace and do not create hidden parallel
  financial authorities.
- Prefer short, direct functions and one thought per line. Long functions or
  deeply nested conditionals require decomposition. Keep names pronounceable,
  meaningful, and consistent with the existing `.quant` vocabulary.
- `q/qstyle.toml` enforces two-space indentation, no tabs, an 80-column limit,
  required tables/functions, and forbidden dynamic shell/eval constructs. New q
  work should target the qbists 50-character guidance where it improves clarity.
- q has no order, reservation, accounting, or route authority. Do not introduce
  raw `eval`, arbitrary IPC commands, unvalidated callback evaluation, or q
  floats
  as authoritative money.
- Treat q persistence, IPC authentication, replay, recovery, and journal
  generation as one versioned contract. Native q evidence must come from a real
  licensed runner; local textual inspection is not hosted qualification.

## Review and enforcement

`scripts/style_contract.py` is the binding mechanical gate for reference config,
Markdown, JSON, shell, q, inventory, and scoped PostgreSQL rules. Ruff,
clang-format, clang-tidy, schema tests, and native/database tests complement it.

No ignore file, per-file waiver, broad suppression, or formatter-generated
release claim is permitted. Every exception to a style preference must be a
documented compatibility or correctness requirement owned by a named reviewer.

## Local audit record — 13 December 2026

Measured against this contract and the reference policies above:

- Python: pinned Ruff is clean over the package sources, scripts, and
  tests.
  No relative imports, `sys.path` mutation, mutable defaults, or bare
  `except:` in the package. Production `assert` is confined to the
  synthetic self-test in `research.legacy`; remaining `except Exception`
  sites convert at a boundary or roll back and re-raise.
- JSON: canonical editable files conform and are gated by
  `scripts/style_contract.py`. The tracked non-canonical files are
  classified raw fixtures, exempt from rewriting and still parsed and
  schema-validated.
- Markdown: lines over 80 columns are link lines only (a Google guide
  exception).
- PostgreSQL: no `SELECT *`; values are parameterized through the
  `PQexecParams` wrapper; literal `PQexec` is limited to COMMIT and
  ROLLBACK.
- q: no line exceeds 80 columns (`q/qstyle.toml`). The qbists
  50-character guidance is not retroactively enforced on existing code.
- C++: every header compiles standalone; include guards are path-unique
  `#define` guards (including `include/quant/`); no `.h` files or
  `using namespace` in headers. The 581 clang-format violations found
  by audit were remediated in a dedicated formatting-only change,
  verified by full Release, ASan/UBSan, and TSan rebuilds.
- HISTORICAL initial audit: clang-tidy was NOT RUN because the binary was
  unavailable locally and CI did not yet invoke it, so the warnings-as-errors
  rule was unenforced at that audit point (TD-054).
- Follow-up at merged PR #117: pinned clang-tidy-18 passed in the dedicated
  exact-head hosted CI job under the adopted warnings-as-errors contract
  (TD-054 implemented). Local binary availability is not a substitute for
  exact-head CI evidence.
- Code comments: removed everywhere (526 Python, 1,106 C++, 94 q;
  shell and CMake files contained none beyond shebangs) and enforced
  by the `code-comments` gate. Docstrings and shebangs remain.
