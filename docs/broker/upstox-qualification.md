# Upstox architecture and account qualification

## Disposition

Nirnay Prime remains `NO_ROUTE`, `NO_TRADE`,
`LIVE_TRADING_ENABLED=false`, and `EXECUTION_MODE=DISABLED`. No production
connector, static-IP registration, broker-hosted deployment, or capital
transition is authorized by the local implementation.

The machine-readable qualification record is
`governance/broker-qualification/upstox-architecture-qualification.json`.
Private research data rights are tracked separately in
`governance/data-qualification/upstox-private-research-entitlement.json`.
Both are pending external confirmation, not approvals.

## Current primary-source constraints

The NSE November 2026 clarification states that the tech-savvy category is for
retail clients who develop their own algorithms using programming knowledge.
The broker must obtain the applicable undertaking. It also distinguishes
client-hosted algorithms using a static IP from strategies and order messages
that must be broker-hosted. A static IP or VPS does not establish eligibility.

NSE's implementation standards separately address API static IPs, daily session
logout, order-per-second thresholds, registration, algo ID tagging, audit
trail, and risk controls. These are independent of a working API token.

Upstox's published policy allows private users to store raw and normalized
market data long term for private research and backtesting. It forbids
third-party redistribution. Its documented order limits are 10 requests per
second for regular algos and 50 for registered algos, with 50 for standard
APIs. Order APIs need a registered static IP. These are technical limits, not
exchange or broker approval.

Primary captures and SHA-256 values are pinned in
`governance/external-references/manifest.json`.

## Required external answers

Before production adapter work, obtain written Upstox answers on:

1. Account eligibility for the intended client-direct algorithmic arrangement.
2. Applicability of the November 2026 tech-savvy clarification to the exact
   development and hosting model.
3. Permission for the NSE cash-equity delivery strategy under the API agreement.
4. Required hosting topology and the client/broker undertaking.
5. Primary and secondary static IP requirements.
6. Authentication and daily session requirements.
7. API scopes for funds, positions, holdings, orders, and trades.
8. API and exchange order-tagging requirements.
9. Algo identification, registration, and approval route.
10. Permitted products, order types, quantities, rates, modifications, and
    cancellations.
11. Available execution and order-event evidence.
12. Charges and contract-note delivery.
13. Account-specific retention and private research permissions.
14. Sandbox environment and credentials.

An Indian securities-law professional must review the exact operating
arrangement. This document is an engineering register, not legal advice.

## Current implementation gaps

- C++ and Python implement read-only V3 historical daily-candle adapters. The
  older V2-only defect description is superseded. Historical REST success is
  not a qualified daily dataset or a continuous feed.
- Authenticated V3 WebSocket streaming is not implemented. Authentication,
  subscription completeness, gaps, reconnect, replay, and full-session evidence
  remain separate qualification work.
- The read-only account gateway exposes profile, registered IP, kill-switch,
  funds, and margin data, but not one authoritative holdings, positions, open
  orders, and trades snapshot. Missing fields must never become zero balances
  or empty positions.
- The isolated sandbox implements only place, modify, and cancel, defaults to
  dry-run, and has sent no authenticated order. Acknowledgement, partial and
  full fills, rejection, timeout recovery, and replay are unqualified.
- Provider evidence records with unknown entitlement, fetcher commit, licensing,
  validation, or reconciliation fields remain unqualified. Public policy text
  does not replace account-specific evidence.

## Evidence separation

`governance/evidence-taxonomy.json` separates local implementation, local
qualification, external qualification, and independent acceptance. No category
silently promotes another. Historical release PASS records do not attest the
current working tree or production deployment.
