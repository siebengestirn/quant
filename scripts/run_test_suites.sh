#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"

"${PYTHON}" -m pytest -q tests/quantlab
"${PYTHON}" -m pytest -q \
  tests/test_corporate_actions.py \
  tests/test_data_provenance.py \
  tests/test_dataset_adversarial.py \
  tests/test_dataset_contract.py \
  tests/test_exchange_calendar.py
"${PYTHON}" -m pytest -q \
  tests/test_fyers_history.py \
  tests/test_fyers_socket.py \
  tests/test_instrument_master.py \
  tests/test_dataset_identity.py \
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
"${PYTHON}" -m pytest -q \
  tests/test_kdbx.py \
  tests/test_pit_universe.py \
  tests/test_provider_golden.py \
  tests/test_research.py \
  tests/test_research_provenance.py \
  tests/test_upstox_v3.py \
  tests/test_upstox_live_qualification.py \
  tests/test_upstox_sandbox_orders.py \
  tests/test_verified_calendar.py
"${PYTHON}" -m pytest -q \
  tests/test_audit_disposition.py \
  tests/test_capture_attestation.py \
  tests/test_capture_provenance.py \
  tests/test_build_integrity.py \
  tests/test_ci_security.py \
  tests/test_experiment_quarantine.py \
  tests/test_native_q_ci.py
"${PYTHON}" -m pytest -q tests/test_clean_room.py
"${PYTHON}" -m pytest -q tests/test_release_bundle.py
"${PYTHON}" -m pytest -q \
  tests/test_release_state.py \
  tests/test_style_contract.py \
  tests/test_runner_attestation.py \
  tests/test_runner_evidence.py \
  tests/test_verify_report.py
