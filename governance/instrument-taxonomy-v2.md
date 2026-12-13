# Nirnay Universal Instrument Taxonomy v2 — Specification

Status: Implemented offline; production qualification pending.
Freeze/rights: this specification introduces **no** data rights, entitlements,
or trading capability. All fixtures are `TEST_ONLY`. Production resolution of
real instruments still requires future instrument-master admission.

## 1. Concepts (strict separation)

- **Issuer:** legal/fund entity behind a security (company, sovereign, fund
  house AMC, commodity reference body). It is not itself tradable. Examples are
  a company, Government of India, or an AMC.
- **Security:** the issued instrument/obligation (share class, bond issue, fund
  scheme). Identity survives venue moves. An example is an equity share class
  identified by ISIN.
- **Listing:** security × venue × segment × validity interval. A security may
  list on several venues, such as the same ISIN on NSE_EQ and BSE_EQ.
- **Tradable instrument:** the canonical Nirnay instrument: a listing for cash
  products, or a specific derivative contract (underlying × expiry × strike…).
  **This is what `instrument_id` identifies**, for example NSE cash equity or
  one GOLD option contract.
- **Reference asset:** non-tradable underlying reference (index, currency pair,
  commodity specification). It has its own derived reference ID and is never an
  orderable instrument by itself, such as NIFTY 50, USDINR, or a GOLD spec.
- **Broker/provider reference:** external alias (token, symbol, instrument key)
  valid for a scope and interval. It is never identity. Examples are Upstox
  `NSE_EQ\|INE…`, a Zerodha token, or a FYERS symbol.

An `instrument_id` must never be a broker token, exchange display symbol, or
ticker. Tickers/symbols are aliases with validity intervals (they are reused).

## 2. Canonical identity derivation (backward compatible)

Derivation is deterministic: same class + venue + segment + identity fields
⇒ same `instrument_id`, forever. Two rule generations coexist:

- **v1 (legacy, preserved exactly)** —
  `python/src/nirnay/identity/identity.py`:
  - `CASH_EQUITY` on `NSE`/`NSE_EQ` only: `NSE-CASH-<sha256[:32]>` over
    `version ␟ exchange ␟ segment ␟ isin ␟ trading_series`. **Unchanged.**
  - All other v1 classes (ETF, INDEX, futures, options, OTHER_APPROVED):
    `NIRNAY-<CLASS>-<sha256[:32]>` over the v1 domain-separated preimage.
    **Unchanged.**
- **v2 (new scopes/classes)** —
  `python/src/nirnay/identity/models.py` (`derive_instrument_id_v2`):
  domain `NIRNAY-INSTRUMENT-IDENTITY-v2`, canonical JSON of
  `{instrument_class, exchange, segment, fields (identity fields only),
  identity_schema_version: "v2"}` → `NIRNAY-<CLASS>-<sha256[:32]>`.
  Applies to: non-legacy `CASH_EQUITY` (any other venue/segment, including US),
  `REIT`, `INVIT`, `DEBT_GOVERNMENT`, `DEBT_CORPORATE`, `MUTUAL_FUND`.

Records carry `identity_schema_version` (`v1`/`v2`) so resolution never guesses
the rule. Changing derivation for an existing scope requires a new version.

### 2.1 Identity fields per class (v2 additions in bold conceptually)

- CASH_EQUITY (v2 path): `identifier_scheme ∈ {ISIN, CUSIP, FIGI}`,
  `identifier_value`, `series`. (Legacy path: `isin`, `trading_series`.)
- ETF / REIT / INVIT: `isin`, `series`.
- INDEX: `index_id`, `currency` (v1 rule).
- Futures: `contract_series_id`, `underlying_reference_class`,
  `underlying_reference_id`, `expiry` (v1 rule).
- Options: futures fields + `strike`,
  `option_type ∈ {CE, PE, CALL, PUT}` (v1 rule).
- DEBT_GOVERNMENT / DEBT_CORPORATE: `isin`, `series`.
- MUTUAL_FUND: `isin` (where present) **or** (`fund_house_id`, `scheme_id`),
  plus `plan` (e.g. DIRECT/REGULAR) and `option` (GROWTH/IDCW) as identity
  components — a plan/option is a distinct tradable unit.
- OTHER_APPROVED: `contract_id`, `contract_schema_version`, `approval_ref` (v1).

Definition (non-identity) contract fields never enter the preimage; they are
digested separately (`identity_definition_digest`) so coupon/lot/tick changes
create a new definition version, not a new instrument — except contract terms
that distinguish derivative contracts (strike/expiry/multiplier-class terms
fixed at listing are identity fields above).

### 2.2 Contract (definition) fields validated per class

Futures: `expiry`, `multiplier`, `lot_size`, `tick_size`, `settlement_type`;
commodities additionally `delivery_mode`, `delivery_unit`, `delivery_centre`.
Options: + `exercise_style ∈ {AMERICAN, EUROPEAN}`,
`settlement_style ∈ {CASH, PHYSICAL}`, deliverable description where physical.
Debt: `issuer_ref`, `coupon_rate`, `coupon_frequency`, `day_count ∈
{ACT_ACT, ACT_365, ACT_360, THIRTY_360}`, `maturity_date`, `face_value`,
`currency`. Funds: `nav_currency`, `cutoff_time`. Cash/ETF/REIT/INVIT:
`quote_currency`, `lot_size`, `tick_size` where applicable. Validators return
explicit error lists; absence is never fabricated (see dispositions in
`python/src/nirnay/identity/taxonomy.py`, retained unchanged).

## 3. Venue / jurisdiction / segment registry

`VENUES` in `python/src/nirnay/identity/models.py` (schema:
`contracts/instrument-venue-registry-v1.schema.json`):
jurisdiction (`IN`, `US`), legal venue code, MIC-style code, IANA timezone,
segments (code, `calendar_id` reference, allowed instrument classes).
India: NSE, BSE, MCX, NCDEX + `FUND_IN` pseudo-venue for non-exchange funds.
US: NYSE, NASDAQ, ARCA, CME + `FUND_US` pseudo-venue.
MIC values are registry join keys — verify against ISO 10383 before any
production admission. Segment→class allowances are taxonomy constraints, not
claims that a venue currently lists such products or that any broker offers
them.

## 4. Effective-dated aliases (bitemporal)

`InstrumentAlias`: instrument_id, scheme
(`EXCHANGE_SYMBOL, PROVIDER_TOKEN, BROKER_TOKEN, ISIN, CUSIP, FIGI, CIK`),
value, venue (or global `None`), `valid_from/valid_to` (market validity),
`known_from_ns/known_to_ns` (knowledge time), source reference + SHA-256
digest, lifecycle status (`ACTIVE, SUSPENDED, SUPERSEDED, RETIRED`).
Resolution takes `(scheme, value, venue, valid_on, known_at_ns)`:
zero matches ⇒ unresolved (explicit `None`); >1 live match ⇒ ambiguity error;
exactly 1 ⇒ alias. Registration rejects overlapping live aliases for the same
(scheme, value, venue-scope) whose valid **and** known intervals overlap.
Corrections supersede; they never rewrite earlier knowledge. This mirrors the
bitemporal model of `python/src/nirnay/identity/master.py` (W1) at the alias
level.

## 5. Lifecycle

Instrument/listing states: `ACTIVE, SUSPENDED, EXPIRED` (derivatives past
expiry), `DELISTED, MATURED` (debt redemption), `SUPERSEDED` (identity
replaced by corporate action/remapping — new id, alias lineage preserved).
Corporate actions (splits, bonuses, mergers, spin-offs, symbol changes) create
new listings/aliases or successor instruments; raw history is never rewritten.

## 6. Capability registry (declarative, fail-closed)

`CapabilityRecord` scope: jurisdiction × venue × segment × instrument_class ×
provider/broker × operation
(`DISCOVER, HISTORY_RETRIEVAL, CAPTURE, STORE, REPLAY, RESEARCH, BACKTEST,
PAPER, ORDER_ENTRY, MODIFY, CANCEL, RECONCILE`) × state from the Master Plan
lifecycle (`DISCOVERED → SPECIFIED → RIGHTS_APPROVED → ENTITLED → NORMALIZED →
RESEARCH_QUALIFIED → BACKTEST_QUALIFIED → PAPER_QUALIFIED → LIVE_QUALIFIED`,
plus `BLOCKED/DEGRADED/EXPIRED/REVOKED/RETIRED`).
Evaluation defaults to **DENY** (unknown scope, unqualified state, missing
`rights_ref`/evidence digest, or `test_only` record outside tests).
RESEARCH/BACKTEST require ≥ RESEARCH_QUALIFIED; PAPER ≥ PAPER_QUALIFIED;
order operations require LIVE_QUALIFIED. The shipped registry is empty:
every query denies. Capability metadata claims nothing about current broker
offerings; there are no live probes in Taxonomy v2.

## 7. Migration from current repository state

- v1 derivation, fixtures and C++/Python parity vectors: **unchanged** (v2
  delegates).
- `python/src/nirnay/identity/taxonomy.py` (10-class field validator): retained;
  v2 classes REIT/INVIT/DEBT/FUND are additive in
  `python/src/nirnay/identity/models.py` with their own contract validation.
  Wiring taxonomy validators into production importers (R9-023) remains a
  follow-up, now well-defined against v2 classes.
- C++ `InstrumentClass`: migration implemented — v2 classes were added
  as new enum values with legacy ordinals unchanged, canonical name
  round-trips and the disposition matrix mirror Python, and legacy
  cash branch remains byte-identical. The taxonomy was later expanded
  to the full 15-class universe (REIT, INVIT, government and corporate
  debt, mutual funds) in both languages, and the venue registry gained
  MSEI, the IFSC exchanges (NSE IFSC, India INX), HKEX, CBOE, ICE
  Futures US, NYMEX, and SGX with MICs verified against ISO 10383
  (see `governance/mic-source-snapshot.json`).
- `python/src/nirnay/identity/master.py` (W1 registry):
  observations/snapshots seed alias
  records in a future adapter; alias ≠ observation. No snapshot data is
  re-interpreted in Taxonomy v2.
- Identifier licensing: CUSIP/FIGI values in fixtures are fabricated TEST_ONLY
  strings; any real identifier database needs its own rights review (future
  instrument-master admission).

## 8. Correction addendum (Taxonomy v2 owner review, 2026-12-09)

- **Alias lifecycle:** corrections are append-only via
  `AliasRegistry.register_correction(previous, corrected)`: the corrected
  ACTIVE record starts at its `known_from_ns`, the previous record's
  knowledge interval closes at that instant (closure list, records never
  mutated/deleted). Queries before correction resolve the old instrument;
  at/after resolve the new one; validity and knowledge are independent.
- **Capability scope:** scope validation requires jurisdiction == venue
  jurisdiction, segment supports class, canonical non-empty provider.
  Duplicate exact-scope registration is rejected (no last-write-wins);
  evaluation denies on any conflict. `for_test` bypass removed: production
  `CapabilityRegistry` refuses TEST_ONLY records; tests use the separate
  `IsolatedCapabilityRegistry` type.
- **MIC registry validation MICs:** ARCA→ARCX and AMEX (NYSE American)→XASE
  added; MCX→XIMC (XMCE is an expired Spanish market). Pinned snapshot:
  `governance/mic-source-snapshot.json` (ISO 10383, pub. 2026-11-09,
  implementation 2026-11-23, dataset SHA-256 recorded there). Listing venue
  (alias scope) vs execution venue (capability scope) are distinct roles.
  Future gate (unchanged): `register_calendar_artifact` + self-declared
  QUALIFIED is not admission evidence; a controlled admission service is
  required before any real calendar admission (future instrument-master
  admission).
- **Contract validation:** `validate_contract_fields` returns
  `ContractValidation{VALID|INCOMPLETE|INVALID, missing, errors}` with a
  per-class requiredness matrix (physical-settlement deliverable and
  commodity physical-delivery terms are conditionally required).
- **Fund identity:** one canonical basis — ISIN alone, or AMC/scheme pair
  alone (both together rejected); plan/option normalized to
  {DIRECT,REGULAR}×{GROWTH,IDCW}; free tokens (series, scheme ids) are
  case-sensitive, enumerated fields are case-insensitive-normalized.
- **Schema parity:** representative valid/invalid instances tested for all
  three schemas; `validate_identity_record` enforces shape + venue/class/
  jurisdiction consistency + identifier standards; venue IANA regex is a
  portable ECMA-262 subset (no possessive quantifiers).
- **Registry immutability:** `VENUES` is a `MappingProxyType` over frozen
  dataclasses; runtime mutation raises `TypeError`.
- **Identifier validation:** ISIN/CUSIP check digits verified
  (`validate_identifier`); FIGI format-only (no check-digit claim);
  derivation enforces shape, admission-grade validators enforce digits.
  Synthetic XX fixture identifiers remain TEST_ONLY shape fixtures.
- **Coverage:** venue, segment and instrument-class registry in this document;
  production eligibility remains independently unverified. Seeded taxonomy
  coverage only; everything else NOT_YET_MODELED/UNVERIFIED.

## 9. Market priority and expansion policy

**India-first, global-capable.** India (NSE/BSE/MCX/NCDEX + fund namespace) is
the primary end-to-end qualification target; the United States and Hong Kong
are secondary expansion targets; further jurisdictions follow through the same
venue/segment registry mechanism. Priority is a roadmap attribute only — it
is **not** an authorization state and never overrides capability evaluation,
rights gates, or the research freeze. Seeded taxonomy coverage is not support:
every venue/segment/product remains UNVERIFIED until its own data rights,
reference data, calendars, backtest assumptions, risk rules, paper evidence,
broker/venue permissions, operational controls, and owner acceptance exist.
Coverage priorities are implementation order only, not eligibility or
entitlement. HKEX is seeded with MIC XHKG (ISO 10383 verified) but
remains UNVERIFIED for production eligibility until its own evidence
package exists.

Current normative semantics:
alias values are validated against their declared scheme standard
(ISIN/CUSIP check digits, FIGI format, CIK digits, token grammar);
capability records are immutable versioned events (digest-linked
supersession, legal transitions only, forks/expired/revoked deny, no
`for_test` bypass — test registry lives in test support code);
contract validation distinguishes VALID/INCOMPLETE/INVALID with the
requiredness matrix in `python/src/nirnay/identity/models.py` (cash classes
require
quote_currency/lot_size/tick_size; debt requires issuer_ref + ISO 4217
currency from the controlled vocabulary; funds require nav_currency +
cutoff_time); `validate_identity_record` mirrors every required field of
`contracts/instrument-identity-v2.schema.json`; derivation/decision tables and
`VENUES` are immutable at runtime; provider ids are canonical lowercase
snake_case tokens with an explicit kind vocabulary.

## 10. Current capability and evidence rules

Capability authorization is now a verified lifecycle, not a label:
genesis must be DISCOVERED (qualified import only via digest-bound
`register_migration` with verifier approval); transitions advance one
adjacent gate with gate evidence (DEGRADED recovery returns only to the
pre-degradation state); evaluation requires explicit time (`as_of_ns` or
injected clock, half-open effective interval, known-at dimension) and a
successful evidence verification for qualified states — the shipped
default verifier denies everything, so no record can authorize RESEARCH
or above until a real admission verifier is wired. Provider ids are
canonical registered tokens (unknown providers DISCOVERED-only; kind must
match the registry). Jurisdiction codes are extensible ISO alpha-2
(IN/US/HK seeded as codes; HKEX venue remains UNVERIFIED/unseeded).
Alias correction applies only to the current ACTIVE head.
