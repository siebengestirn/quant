from __future__ import annotations

import base64
import copy
import json
from dataclasses import asdict

import pytest

from nirnay.research.quantlab.risk_daemon import (
    RuntimeEvidenceApplication,
    _validate_daemon_config,
)
from nirnay.research.quantlab.risk_evidence import (
    OrderRiskRequest,
    SignedControlObservation,
)
from nirnay.research.quantlab.risk_gateway import MutualTlsObservationSource
from nirnay.research.quantlab.risk_service import RiskServiceError


class _FakeTlsContext:
    minimum_version = None

    def load_cert_chain(self, **_kwargs):
        return None


class _FakeResponse:
    status = 200

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self.body[:size]


@pytest.fixture
def control_files(tmp_path):
    paths = {}
    for name in ("ca.pem", "client.pem", "client.key"):
        path = tmp_path / name
        path.write_text("test-only fixture data")
        paths[name] = str(path)
    return paths


def _valid_daemon_config(tmp_path, control_files):
    registry_path = tmp_path / "registry.json"
    policy_path = tmp_path / "policy.json"
    registry_path.write_text("{}")
    policy_path.write_text("{}")
    return {
        "server": {
            "bind_host": "127.0.0.1",
            "port": 9443,
            "server_cert_file": control_files["client.pem"],
            "server_key_file": control_files["client.key"],
            "client_ca_file": control_files["ca.pem"],
            "allowed_client_cert_sha256": ["a" * 64],
            "risk_signing_enabled": False,
        },
        "registry": {
            "path": str(registry_path),
            "root_public_key_b64": base64.b64encode(b"r" * 32).decode(),
        },
        "risk_policy": {"path": str(policy_path)},
        "risk_signer": {
            "kms_key_arn": "arn:aws:kms:ap-south-1:123:key/risk-service-1",
            "region": "ap-south-1",
        },
        "replay_ledger": {"path": str(tmp_path / "replay.sqlite3")},
        "control_sources": {
            "source_urls": {"source": "https://source.internal/observation"},
            "ca_file": control_files["ca.pem"],
            "client_cert_file": control_files["client.pem"],
            "client_key_file": control_files["client.key"],
            "timeout_seconds": 2,
        },
    }


def _request():
    return OrderRiskRequest(
        commit_sha="a" * 40,
        broker="zerodha",
        account="acct-1",
        strategy="strategy-1",
        instrument_id="NSE:SBIN",
        venue="NSE",
        side="buy",
        order_type="limit",
        product="CNC",
        quantity=1,
        notional_paise=50_000,
        client_order_id="client-risk-1",
        limit_price_paise=50_000,
        currency="INR",
        time_in_force="day",
    )


def test_mutual_tls_source_collects_typed_observation_and_passes_it_to_gate(
    monkeypatch, control_files
):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import nirnay.research.quantlab.risk_gateway as gateway_module
    from nirnay.research.quantlab.market import canonical_bytes
    from nirnay.research.quantlab.risk_evidence import CONTROL_OBSERVATION_DOMAIN

    private = Ed25519PrivateKey.generate()
    provisional = SignedControlObservation(
        source_id="account-risk-source",
        role="account_risk",
        source_sequence=3,
        observed_at_utc_ns=1_800_000_000_000_000_000,
        expires_at_utc_ns=1_800_000_002_000_000_000,
        payload={
            "account": "acct-1",
            "projected_exposure_paise": 50_000,
            "projected_daily_loss_paise": 0,
        },
        signature_b64="",
    )
    signature = private.sign(
        CONTROL_OBSERVATION_DOMAIN + canonical_bytes(provisional.signed_body())
    )
    response = {
        **provisional.signed_body(),
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }
    monkeypatch.setattr(
        gateway_module.ssl, "create_default_context", lambda *_a, **_k: _FakeTlsContext()
    )
    monkeypatch.setattr(
        gateway_module.urllib.request,
        "urlopen",
        lambda *_a, **_k: _FakeResponse(json.dumps(response).encode()),
    )
    source = MutualTlsObservationSource(
        {"account-risk-source": "https://risk-source.internal/v1/observation"},
        ca_file=control_files["ca.pem"],
        client_cert_file=control_files["client.pem"],
        client_key_file=control_files["client.key"],
    )
    observations = source.collect(_request(), now_utc_ns=1_800_000_001_000_000_000)
    assert len(observations) == 1
    assert observations[0].source_id == "account-risk-source"
    assert observations[0].source_sequence == 3


def test_mutual_tls_source_rejects_non_https_and_embedded_credentials(control_files):
    for endpoint in ("http://example.com/observation", "https://user:pass@example.com/observation"):
        with pytest.raises(ValueError):
            MutualTlsObservationSource(
                {"source": endpoint},
                ca_file=control_files["ca.pem"],
                client_cert_file=control_files["client.pem"],
                client_key_file=control_files["client.key"],
            )


def test_mutual_tls_source_rejects_endpoint_identity_mismatch(monkeypatch, control_files):
    import nirnay.research.quantlab.risk_gateway as gateway_module

    body = {
        "schema_version": 1,
        "source_id": "unexpected",
        "role": "account_risk",
        "source_sequence": 1,
        "observed_at_utc_ns": 1,
        "expires_at_utc_ns": 2,
        "payload": {},
        "signature_b64": "AA==",
    }
    monkeypatch.setattr(
        gateway_module.ssl, "create_default_context", lambda *_a, **_k: _FakeTlsContext()
    )
    monkeypatch.setattr(
        gateway_module.urllib.request,
        "urlopen",
        lambda *_a, **_k: _FakeResponse(json.dumps(body).encode()),
    )
    source = MutualTlsObservationSource(
        {"expected": "https://source.internal/obs"},
        ca_file=control_files["ca.pem"],
        client_cert_file=control_files["client.pem"],
        client_key_file=control_files["client.key"],
    )
    with pytest.raises(RiskServiceError, match="different source identity"):
        source.collect(_request(), now_utc_ns=10)


def test_daemon_refuses_config_without_exact_client_certificate_allowlist(control_files):
    config = {
        "server": {
            "bind_host": "127.0.0.1",
            "port": 9443,
            "server_cert_file": control_files["client.pem"],
            "server_key_file": control_files["client.key"],
            "client_ca_file": control_files["ca.pem"],
            "allowed_client_cert_sha256": [],
            "risk_signing_enabled": False,
        },
        "registry": {"path": "/tmp/registry.json", "root_public_key_b64": "x"},
        "risk_policy": {"path": "/tmp/policy.json"},
        "risk_signer": {
            "kms_key_arn": "arn:aws:kms:ap-south-1:123:key/abc",
            "region": "ap-south-1",
        },
        "replay_ledger": {"path": "/tmp/replay.sqlite"},
        "control_sources": {
            "source_urls": {"s": "https://source.internal"},
            "ca_file": control_files["ca.pem"],
            "client_cert_file": control_files["client.pem"],
            "client_key_file": control_files["client.key"],
            "timeout_seconds": 2,
        },
    }
    with pytest.raises(ValueError, match="fingerprints"):
        _validate_daemon_config(config)


def test_daemon_config_registry_has_key_and_policy_sections_are_path_only(
    tmp_path, control_files
):
    config = _valid_daemon_config(tmp_path, control_files)
    assert _validate_daemon_config(config) is config

    missing_root = copy.deepcopy(config)
    missing_root["registry"].pop("root_public_key_b64")
    with pytest.raises(ValueError, match="registry must include"):
        _validate_daemon_config(missing_root)

    for section in ("risk_policy", "replay_ledger"):
        extra_key = copy.deepcopy(config)
        extra_key[section]["root_public_key_b64"] = "not-applicable"
        with pytest.raises(ValueError, match=f"{section}.path"):
            _validate_daemon_config(extra_key)


def test_fully_valid_daemon_construction_uses_controlled_registry_and_risk_signers(
    tmp_path, control_files, monkeypatch
):
    from test_oms_and_live_auth import _pub, signed_authorisation

    import nirnay.research.quantlab.risk_daemon as daemon_module
    import nirnay.research.quantlab.risk_gateway as gateway_module
    from nirnay.research.quantlab.market import canonical_bytes

    config = _valid_daemon_config(tmp_path, control_files)
    root, registry, _, _, risk_private = signed_authorisation()
    risk_key_id = config["risk_signer"]["kms_key_arn"]
    risk_record = registry["body"]["risk_services"].pop("risk-service-1")
    registry["body"]["risk_services"][risk_key_id] = risk_record
    registry["root_signature"] = base64.b64encode(
        root.sign(b"NIRNAY-TRUST-REGISTRY-V1\x00" + canonical_bytes(registry["body"]))
    ).decode()
    config["registry"]["root_public_key_b64"] = _pub(root)
    config["control_sources"]["source_urls"] = {
        source_id: f"https://{source_id}.internal/observation"
        for source_id in registry["body"]["control_sources"]
    }
    with open(config["registry"]["path"], "w", encoding="utf-8") as stream:
        json.dump(registry, stream)

    policy = {
        "policy_id": "daemon-test-policy",
        "max_order_quantity": 10,
        "max_order_notional_paise": 100_000,
        "max_open_exposure_paise": 500_000,
        "max_daily_loss_paise": 10_000,
        "max_clock_offset_ns": 1_000_000,
        "max_snapshot_age_ns": 1_000_000_000,
        "max_evidence_ttl_ns": 5_000_000_000,
        "allowed_brokers": ["upstox"],
        "allowed_accounts": ["acct-test"],
        "allowed_strategies": ["fixture.ema-cross.v1"],
        "allowed_instruments": ["in.sbin"],
        "allowed_venues": ["NSE"],
        "allowed_sides": ["buy"],
        "allowed_order_types": ["limit"],
        "allowed_products": ["CNC"],
    }
    with open(config["risk_policy"]["path"], "w", encoding="utf-8") as stream:
        json.dump(policy, stream)

    class ControlledSigner:
        public_key_b64 = _pub(risk_private)

        @staticmethod
        def sign(message):
            return risk_private.sign(message)

    class ControlledKmsFactory:
        @classmethod
        def from_default_aws_credentials(cls, key_id, *, region_name):
            assert key_id == risk_key_id and region_name == "ap-south-1"
            return ControlledSigner()

    monkeypatch.setattr(daemon_module, "AwsKmsEd25519Signer", ControlledKmsFactory)
    monkeypatch.setattr(
        gateway_module.ssl, "create_default_context", lambda *_args, **_kwargs: _FakeTlsContext()
    )
    app = RuntimeEvidenceApplication.from_config(config)
    assert app.risk_signing_enabled is False
    assert isinstance(app.gate.risk_service.signer, ControlledSigner)
    assert app.gate.risk_service.signer.public_key_b64 == _pub(risk_private)
    assert set(app.source.source_urls) == set(registry["body"]["control_sources"])


def test_runtime_evidence_http_application_rejects_disabled_and_extra_request_fields():
    class FakeGate:
        source = object()

        def authorize(self, *_args, **_kwargs):
            raise AssertionError("disabled gate must not authorize")

    disabled = RuntimeEvidenceApplication(
        gate=FakeGate(), risk_signing_enabled=False, source=object()
    )
    status, body = disabled.evaluate(json.dumps(asdict(_request())).encode())
    assert status == 503 and "disabled" in body["error"]

    enabled = RuntimeEvidenceApplication(
        gate=FakeGate(), risk_signing_enabled=True, source=object()
    )
    invalid = {**asdict(_request()), "runtime_evidence": True}
    status, body = enabled.evaluate(json.dumps(invalid).encode())
    assert status == 400 and body["error"] == "invalid order-risk request"
