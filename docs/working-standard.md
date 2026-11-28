# Working standard — permanent quality bar

Status: standing instruction binding every change in this repository.
It is not a release claim and adds no entitlement, qualification or
trading authorization.

> "Be rigorous and no lazy, i expect excellent results from now on keep that
> in memory from now on."

The sentence above is recorded verbatim as a permanent working standard.
It is referenced from `RULES.md` and is not superseded by release state.

## 1. Reproduce before fixing

Run the exact command that exposes the defect before editing anything.
Record the command, its exit status, the observed output and the count
that failed. Keep the reproduction command in the change record so a
reviewer can repeat it. A fix without a prior reproduction is incomplete.

## 2. Trace through actual production consumers

Name every consumer of the changed field or function and verify it in
the compiled path, not in an offline module. For market data the chain is
provider capture -> `src/market_data.cpp` -> journal -> `src/engine.cpp`
-> `q/quant.q` -> `src/main.cpp` report -> risk decision. A change is not
done until each link is checked and the unchecked links are listed.

## 3. No claims without evidence

Every status word (IMPLEMENTED, VERIFIED, QUALIFIED, COMPLETE, ACCEPTED)
must cite a command, exit status, count, file and line, or a labelled
evidence record. Inference from a merged pull request or a green gate is
not evidence of production integration. Keep claims narrower than the
artifact that supports them.

## 4. Negative and fault-injection tests at every boundary

For each boundary list the fail-closed case and run it: source authority,
journal replay, direct q client, q ingest, calendar verification, storage
key lookup, volume validity and execution lock. A positive-only test
does not close a boundary. Record the negative command and its result.

## 5. Exact commands and counts

Report the command line, exit status, pass and failure counts, gate names
and unresolved gates without rounding or paraphrase. When a count is
derived from a generated report, name the report field. Do not claim a
total that was not observed.

## 6. Independent review for high-risk changes

Source authority, canonical identity, provider route changes, q schema
changes, gating and release-state records require an independent
reviewer disposition. Self-review and automated gates do not replace it.
If no disposition exists, the status stays OPEN or PENDING.

## 7. Preserve uncertainty

Keep UNKNOWN, UNVERIFIED PROVENANCE, PARTIAL, NOT QUALIFIED and
GATED_NOT_RUN labels. Do not upgrade a status by inference. Label
historical values explicitly and keep volatile SHAs, run IDs and bundle
digests out of tracked documentation as current values. Where evidence is
absent, state the absence.

## 8. Do not fabricate credentials, reviews or qualification

No invented token, entitlement, reviewer name, acceptance record or
qualification may be written into a register or document. Credentials
stay in Keychain and are read as presence only; they are never printed.
A synthetic fixture does not establish real-data qualification.

## 9. How this standard is applied

Reproduce the defect, trace the consumers, change code and documentation
in the same review unit, add boundary tests, run the full gate suite,
record exact results and seek independent disposition at defined high-risk
gates. The current architecture map is `docs/r9-current-architecture.md`;
open defects are in `governance/r9-defects-register.csv`.
