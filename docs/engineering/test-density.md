# Test-density contract

## Binding rule

Every configured production language must have at least **one independent test
case per 100 non-blank physical production code lines**, rounded up. The rule
applies to Python, C++, q, PostgreSQL, and shell code. The machine-readable
language roots and counters are pinned in `contracts/test-density-policy.json`.

The binding command is:

```bash
python3 scripts/check_test_density.py
```

`python3 scripts/style_contract.py` runs the same check as its `test-density`
gate. Missing or redirected production/test roots, malformed policy data,
unsupported counters, and any shortfall fail closed. There are no per-file
waivers.

## Counting semantics

- Production code lines are non-blank physical lines in the configured source
  roots. Tests, fixtures, generated files, dependency checkouts, and build
  directories are not production code.
- Python evidence counts static `test_*` functions and methods. Tests explicitly
  deselected by `contracts/inventories/TEST-POLICY-INVENTORY.json` are excluded
  and cannot inflate the result.
- C++ and PostgreSQL evidence counts explicit native test/check invocations in
  the directly related native test files.
- q evidence comes from its native-q integration test module. Shell evidence
  comes from the shell entrypoint contract tests. Both use active Python test
  functions.
- PostgreSQL evidence includes execution, migration, clock, accounting,
  admission, exposure, and financial-lifecycle checks associated with the SQL
  and PostgreSQL authority boundaries.

The floor is deliberately conservative: parameterized Python cases count once,
while native assertion checks count independently. It is a minimum test
inventory rule, not a claim of branch coverage, statistical validity,
market-data qualification, or production acceptance. Required adversarial,
deterministic replay, sanitizer, integration, and external acceptance gates
remain separate.

## Adding code or tests

When production lines are added, add enough directly related tests to preserve
the ratio. New languages require a new policy group with explicit production
roots, test roots, and a supported counter; silently counting unrelated tests is
not permitted. Changes to the policy must preserve the exact
`minimum_tests_per_100_code_lines: 1` value and pass
`tests/test_test_density.py`.
