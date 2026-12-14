# Capability and milestone

- Affected NP milestone(s):
- End-to-end capability or safety improvement:
- Acceptance evidence (local software and external evidence distinguished):

# Dashboard freshness

- [ ] I updated `implementation`, `evidence`, `blockers`, and
      `next_capability` for every affected milestone in
      `governance/programme-dashboard.json`.
- [ ] If no milestone field changed, I explained why this PR does not alter
      programme implementation, evidence, blockers, or the next capability.
- [ ] I preserved `governance/release-state.json` as historical evidence.
- [ ] I did not claim authoritative data, strategy acceptance, production
      qualification, broker approval, or live-money authorization without
      independent evidence.

# Verification and controls

- [ ] Exact-head CI passed on this PR head.
- [ ] Tests exercise the capability and its failure boundaries, not only the
      happy path.
- [ ] `NO_ROUTE`, `NO_TRADE`, `EXECUTION_MODE=DISABLED`, and
      `LIVE_TRADING_ENABLED=false` remain unchanged unless a separately
      authorized gate explicitly applies.
- [ ] I completed a self-review of the final diff.
