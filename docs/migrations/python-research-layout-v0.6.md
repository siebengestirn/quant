# Python research package migration to 0.6

Date: 2026-12-12

## Change

The canonical research package is flattened from `nirnay.research.quantlab` to
`nirnay.research`, and its tests move from `tests/quantlab/` to
`tests/research/`.

Example:

- Old: `from nirnay.research.quantlab.experiments import ExperimentRegistry`
- New: `from nirnay.research.experiments import ExperimentRegistry`

The package version changes from 0.5.0 to 0.6.0 because the Python import
namespace changed. No general module alias is provided. One deprecated
`nirnay.research.quantlab.cli` shim and its fixed legacy manifest command prefix
remain for 0.5 compatibility; new code must use `nirnay.research.cli`. The
`nirnay-quantlab` console command remains supported and resolves to that current
entry point.

## Mechanical migration rules

- `nirnay.research.quantlab.<module>` becomes `nirnay.research.<module>`.
- `python/src/nirnay/research/quantlab/` becomes `python/src/nirnay/research/`.
- `tests/quantlab/` becomes `tests/research/`; these paths are migration text,
  not links to current directories.
- Relative imports to `nirnay.contracts` and `nirnay.errors` lose one package
  level.
- Package schema resources remain under `python/src/nirnay/research/schemas/`.
- Dated contract inventories are immutable and retain their historical paths;
  the test-policy mapper translates the new test location onto those inventory
  keys.

## Validation

- Import the canonical CLI and experiment modules.
- Refresh the editable install and verify `nirnay-quantlab --help`.
- Run the research suite, then the complete pinned Python 3.12 suite.
- Run Ruff, release-state validation, freshness validation, and
  `git diff --check`.
- Review every `__file__`-relative repository/package root calculation.

This migration changes layout and import paths only. It does not change research
acceptance, statistical evidence, execution authority, or live-route
disposition.

## Provider, data, identity, and legacy consolidation

The 0.6 migration also establishes these canonical boundaries:

- Packaged Upstox REST lives at `nirnay.providers.upstox.rest`.
- FYERS history and Data Socket live at `nirnay.providers.fyers.history` and
  `nirnay.providers.fyers.socket`.
- Upstox Analytics qualification and the isolated Sandbox client are operational
  scripts under `scripts/`; they are not production adapter exports.
- Dataset, calendar, corporate-action, universe, and provenance modules live at
  `nirnay.data`.
- Instrument identity, taxonomy, registry, and snapshot retrieval live at
  `nirnay.identity`.
- Older research implementations live at `nirnay.research.legacy`,
  `legacy_dataset`, `legacy_experiments`, and `provenance`. They are
  compatibility modules, not new public APIs.

`nirnay.research.providers` remains in the research package because its
normalizers depend on `research.market`. Shared providers must not depend on
research. Registry construction follows `registry service -> snapshot fetcher
-> master`; the master never imports the fetcher.

All imports use full package names. No production module mutates `sys.path` or
uses relative imports. Operational scripts use ordinary installed-package
imports for shared contracts. The CLI wrapper at
`scripts/fetch_instrument_snapshots.py` remains available and delegates to
`nirnay.identity.snapshot_fetcher`.

## Schema and code identity

`python/src/nirnay/research/schemas/` is generated package data mirrored from
`contracts/research-intent-v1.schema.json`; it is not an independently edited
schema. The move preserves its bytes and the canonical contract path.

Source paths participate in code and dataset manifests. The move therefore
creates a new code identity. Frozen historical manifests are verified against
their original source generation and are never rewritten to claim that the new
layout produced them. New manifests must use the migrated package and versioned
command prefixes.
