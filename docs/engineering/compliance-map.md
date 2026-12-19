# Nirnay Prime compliance map — NIST and Indian frameworks

This map records how Nirnay Prime follows the NIST secure-software
references and their Indian counterparts. It is an engineering map,
not a legal opinion and not a certification claim: production
qualification still requires the external gates in
`governance/current-state.md`.

## Reference frameworks

- [NIST SP 800-218, Secure Software Development Framework
  (SSDF) v1.1](https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-218.pdf):
  four practice groups — Prepare the Organization (PO),
  Protect the Software (PS), Produce Well-Secured Software (PW),
  and Respond to Vulnerabilities (RV).
- [NIST SP 800-53 SA-11, Developer Testing and
  Evaluation](https://nist-sp-800-53-r5.bsafes.com/docs/3-17-system-and-service-acquisition/sa-11-developer-testing-and-evaluation/):
  ongoing security testing with evidence, plus enhancement (3),
  independent verification of assessment plans and evidence by a
  qualified independent agent.
- [Executive Order 14028 software verification minimum
  standards](https://www.nist.gov/itl/executive-order-14028-improving-nations-cybersecurity/software-supply-chain-security-guidance-2):
  expand on SSDF PW.7 (review human-readable code) and PW.8 (test
  executable code); the EO programme also established SBOM practice.

## Indian counterparts

| Framework or body | Counterpart role for Nirnay Prime |
| --- | --- |
| CERT-In (under the IT Act) | National incident-response authority; its 2022 Directions impose incident reporting, log-retention, and record-preservation duties on covered entities at production operation |
| MeitY and STQC | Software testing and quality certification ecosystem; independent testing counterpart to SA-11(3) verification |
| CERT-In empanelled auditors | Indian channel for independent security audits, counterpart to SA-11(3) independent agents |
| SEBI | Securities-market regulator; algorithmic-trading framework for retail API access applies at the production gate (G9), above broker approval |
| NCIIPC | Critical-information-infrastructure protection guidelines if a deployment were notified as critical infrastructure |
| NABCB (QCI) accredited bodies | ISO/IEC 27001 certification channel in India, complementing SP 800-53 control baselines |
| DPDP Act and IT Act rules | Personal-data duties that attach when production account data is processed |

No directly equivalent Indian SBOM mandate was identified; SBOM
generation is adopted voluntarily following EO 14028 practice.

## Retail algorithmic-trading source register

The production compliance review includes SEBI's 4 February 2025 retail algo
framework, NSE's 5 May 2025 implementation standards, and NSE Circular
NSE/INSP/77559 dated 20 November 2026. The November clarification distinguishes
self-developing tech-savvy retail clients from other arrangements, requires a
broker undertaking, and addresses static-IP/client-hosted and broker-hosted
models. It does not establish Nirnay's classification or eligibility.

The current Upstox API usage policy permits private long-term storage and
research but forbids third-party redistribution. Published rate limits and
static-IP requirements do not replace exchange registration, algo tagging,
risk controls, or account-specific written approval. Source captures and
hashes are pinned in `governance/external-references/manifest.json`; account
and architecture questions are open in
`governance/broker-qualification/upstox-architecture-qualification.json`.
An Indian securities-law professional must review the precise arrangement.

## Nirnay Prime mapping

| Practice | Implementation and evidence |
| --- | --- |
| PO.1 security requirements | `docs/engineering/style-guide.md`, `governance/current-state.md` blockers, fail-closed controls (NO_ROUTE) |
| PO.2 roles | Single-maintainer policy in `git-policy.json`; independent verification role is external by design (SA-11(3)) |
| PO.3 toolchains | Pinned Python 3.12 environment and constraints, Ruff, clang-format/tidy configs, sanitizer lanes (TD-054 for tidy) |
| PO.4 governance | PR-only merges to main, exact-head CI evidence, governance registers |
| PO.5 environments | Separate research/data/identity/provider/execution authorities; disposable test databases only |
| PS.1 protect code | Git repository with signed merge history via GitHub PRs; no direct main pushes |
| PS.2 integrity info | `scripts/generate_sbom.py` CycloneDX SBOM: pinned Python set, probed native versions, OS/compiler/build provenance, dependency graph, optional artifact SHA-256 (SBOM-02) |
| PS.3 archive provenance | Release-state evidence records, exact-head test logs, exact-commit baseline |
| PW.1 design and PW.2 review | Architecture docs under `docs/architecture/`; PR self-review checklist |
| PW.4 acquire/create securely | Pinned dependencies only; no unpinned installs in the test environment |
| PW.6 compiler options | ASan/UBSan and TSan lanes, hardened release builds |
| PW.7 review code | Style contract gate (`code-comments` included), static analysis configs |
| PW.8 test executable | Full pinned Python suite, native checks on Release/ASan/TSan lanes, PostgreSQL execution checks on a disposable cluster, isolated native-q tests locally (exact counts in the exact-head records) |
| PW.9 secure defaults | Disabled-by-default execution (`LIVE_TRADING_ENABLED=false`), loopback-only IPC |
| RV.1 to RV.4 respond | Defect and technical-debt registers with adversarial regression tests per fix |

## Gaps and gates

- Independent verification (SA-11(3), G3/G8) requires an external
  assessor; Indian channels are CERT-In empanelled auditors or
  STQC-ecosystem independent testing. Self-review never substitutes.
- Hosted native-q requires the licensed, governed `quant-native-q` runner;
  hosted TSan runs separately on `ubuntu-latest` in the core CI workflow.
- Dependency vulnerability scanning runs in CI via pinned pip-audit
  over the pinned constraints (TD-055); native-dependency scanning
  beyond version recording remains future work.
- clang-tidy runs in CI at a pinned version with warnings as errors
  under the adopted check set in `.clang-tidy` (TD-054).
- SEBI algorithmic-trading, broker, and CERT-In duties bind at the
  production gate (G9) and must be verified against primary texts
  before any live operation. Until then: NO_ROUTE, NO_TRADE,
  `LIVE_TRADING_ENABLED=false`, `EXECUTION_MODE="DISABLED"`.
