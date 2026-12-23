#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"
RUN_ID="${NIRNAY_TEST_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
RUN_DIR="${NIRNAY_TEST_LOG_DIR:-${PWD}/logs/tests}/${RUN_ID}"
mkdir -p "${RUN_DIR}/tmp"
export TMPDIR="${RUN_DIR}/tmp"

{
  printf 'run_id=%s\n' "${RUN_ID}"
  printf 'head=%s\n' "$(git rev-parse HEAD)"
  printf 'worktree=%s\n' "${PWD}"
  printf 'python=%s\n' "${PYTHON}"
} | tee "${RUN_DIR}/environment.log"

run_pytest() {
  local name="$1"
  shift
  "${PYTHON}" -m pytest -q "$@" \
    --basetemp="${RUN_DIR}/tmp/${name}" \
    --junitxml="${RUN_DIR}/${name}.xml" \
    2>&1 | tee "${RUN_DIR}/${name}.log"
}

run_pytest research tests/research
run_pytest data-contracts \
  tests/test_authoritative_acquisition.py \
  tests/test_calendar_intake.py \
  tests/test_capture_reconciliation.py \
  tests/test_charges.py \
  tests/test_corporate_actions.py \
  tests/test_daily_reconciliation.py \
  tests/test_data_provenance.py \
  tests/test_dataset_adversarial.py \
  tests/test_dataset_contract.py \
  tests/test_exchange_calendar.py
run_pytest providers-and-identity \
  tests/test_fyers_history.py \
  tests/test_fyers_socket.py \
  tests/test_instrument_master.py \
  tests/test_dataset_identity.py \
  tests/test_provider_evidence_register.py \
  tests/test_instrument_identity.py \
  tests/test_instrument_registry_service.py \
  tests/test_instrument_taxonomy.py \
  tests/test_instrument_taxonomy_v2.py \
  tests/test_signed_artifact_vectors.py \
  tests/test_trust_root.py \
  tests/test_governance_done.py \
  tests/test_authenticated_registry.py \
  tests/test_route_authority.py \
  tests/test_exposure_vector.py \
  tests/test_risk_authority.py \
  tests/test_json_support.py
run_pytest research-and-runtime \
  tests/test_kdbx.py \
  tests/test_pit_universe.py \
  tests/test_provider_golden.py \
  tests/test_research.py \
  tests/test_research_provenance.py \
  tests/test_upstox_v3.py \
  tests/test_upstox_live_qualification.py \
  tests/test_upstox_sandbox_orders.py \
  tests/test_tradingview_datafeed.py \
  tests/test_verified_calendar.py
run_pytest ci-security \
  tests/test_audit_disposition.py \
  tests/test_capture_attestation.py \
  tests/test_capture_provenance.py \
  tests/test_build_integrity.py \
  tests/test_ci_security.py \
  tests/test_experiment_quarantine.py \
  tests/test_native_q_ci.py \
  tests/test_supply_chain.py \
  tests/test_shell_entrypoints.py \
  tests/test_test_density.py \
  tests/test_evidence_manifest.py
run_pytest clean-room tests/test_clean_room.py
run_pytest release-bundle tests/test_release_bundle.py
run_pytest release-state \
  tests/test_programme_dashboard.py \
  tests/test_release_state.py \
  tests/test_style_contract.py \
  tests/test_runner_attestation.py \
  tests/test_runner_evidence.py \
  tests/test_verify_report.py

printf 'test_logs=%s\n' "${RUN_DIR}" | tee "${RUN_DIR}/completed.log"
