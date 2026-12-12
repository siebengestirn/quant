# Python research package migration to 0.6

Date: 2026-12-12

## Change

The canonical research package is flattened from `nirnay.research.quantlab` to `nirnay.research`, and its tests move from `tests/quantlab` to `tests/research`.

Example:

- Old: `from nirnay.research.quantlab.experiments import ExperimentRegistry`
- New: `from nirnay.research.experiments import ExperimentRegistry`

The package version changes from 0.5.0 to 0.6.0 because the Python import namespace changed. No duplicate module identities are created by aliasing both namespaces. The `nirnay-quantlab` console command remains supported and now resolves to `nirnay.research.cli:main`.

## Mechanical migration rules

- `nirnay.research.quantlab.<module>` becomes `nirnay.research.<module>`.
- `python/src/nirnay/research/quantlab/` becomes `python/src/nirnay/research/`.
- `tests/quantlab/` becomes `tests/research/`.
- Relative imports to `nirnay.contracts` and `nirnay.errors` lose one package level.
- Package schema resources remain under `python/src/nirnay/research/schemas/`.
- Dated contract inventories are immutable and retain their historical paths; the test-policy mapper translates the new test location onto those inventory keys.

## Validation

- Import the canonical CLI and experiment modules.
- Refresh the editable install and verify `nirnay-quantlab --help`.
- Run the research suite, then the complete pinned Python 3.12 suite.
- Run Ruff, release-state validation, freshness validation, and `git diff --check`.
- Review every `__file__`-relative repository/package root calculation.

This migration changes layout and import paths only. It does not change research acceptance, statistical evidence, execution authority, or live-route disposition.
