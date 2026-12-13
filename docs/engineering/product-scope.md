# Nirnay Prime product scope v1.0 and programme milestones

This document locks the initial product scope (NP-01) and records the
programme milestones NP-02 to NP-11 with their dependencies and
executable acceptance criteria. It is a scope contract, not a
qualification claim: every milestone still requires its own evidence,
and the production gates in `governance/current-state.md` are
unchanged (`NO_ROUTE`, `NO_TRADE`, live execution disabled).

## Product scope v1.0

| Dimension | Initial scope |
| --- | --- |
| Market | Indian equities |
| Exchange | NSE |
| Instruments | Cash equities |
| Trading style | Systematic swing/position trading |
| Frequency | End-of-day decisions |
| Direction | Long-only |
| Product | Delivery |
| Strategy approach | Multi-strategy, after individual validation |
| Market data | Qualified Upstox source (primary) |
| Research | Python |
| Execution authority | C++ |
| Analytics | KDB-X/q |
| Persistence | PostgreSQL |
| Initial deployment | Read-only data, research, isolated paper/shadow |
| Real-money trading | Disabled until G12 |

Deliberately excluded from v1.0: intraday trading, HFT, options,
futures, short-selling, multi-asset trading, and multi-broker
execution failover. Upstox is the primary broker/data source to
qualify; Zerodha remains intended backup broker and FYERS
historical-data-only, each separately qualified when required.
TradingView, if adopted, is a downstream visualization interface
(NP-11) fed by Nirnay's canonical data — never a data source or
decision input, per its display-only data terms.

## Milestones and acceptance criteria

| ID | Objective | Depends on | Acceptance criterion |
| --- | --- | --- | --- |
| NP-01 | Lock v1.0 scope and this contract | None | This document merged; scope exclusions explicit |
| NP-02 | Qualified NSE daily market-data release | TD-039–042, TD-051 | Reviewer reproduces the canonical dataset from authorized raw captures by release ID |
| NP-03 | Research and alpha acceptance engine | NP-02, TD-004 | One strategy shows reproducible out-of-sample edge net of costs, all trials accounted |
| NP-04 | Portfolio construction and risk | NP-03 | Fixed inputs reproduce identical constraint-compliant target holdings |
| NP-05 | Continuous paper/shadow operation | NP-02–NP-04 | Predeclared sessions run with zero unexplained data/position/accounting differences |
| NP-06 | Production broker execution and reconciliation | NP-05, TD-044–049 | Every order traces authorization→ack→fills→fees→ledger→reconciliation, zero unexplained |
| NP-07 | Production infrastructure and DR | NP-06 | Backup/restore and recovery drills pass on the production composition |
| NP-08 | Independent G3/G8 assessment | NP-02–NP-07 | External assessor accepts or lists findings; no self-approval |
| NP-09 | G9 broker/regulatory authorization | NP-06–NP-08 | Written broker and regulatory approvals on file |
| NP-10 | G12 live-money authorization | All above | Separate capital authorization decision recorded |
| NP-11 | TradingView visualization integration | NP-02 | Nirnay datafeed adapter serves canonical data; no TradingView data enters decisions |

Progress is measured by capability evidence (data coverage, lineage,
out-of-sample results, constraint compliance, zero unexplained
financial differences), not by test counts or closed tickets.
