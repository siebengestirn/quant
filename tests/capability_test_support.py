"""Test-only capability registry and digest-backed fake verifier.

This is a trusted composition fixture, not a production admission authority.
Only tests import this module. Production defaults deny every qualified decision.
"""

from __future__ import annotations

from nirnay.identity.models import CapabilityRecord, CapabilityRegistry


class FakeEvidenceVerifier:
    """Approves exactly the record digests a test explicitly approves."""

    def __init__(self) -> None:
        self.approved_digests: set[str] = set()

    def approve(self, record: CapabilityRecord) -> None:
        self.approved_digests.add(record.digest())

    def verify(self, record: CapabilityRecord) -> bool:
        return record.digest() in self.approved_digests

    def verify_migration(self, record: CapabilityRecord, attestation) -> bool:
        return (
            attestation.record_digest == record.digest()
            and attestation.attestor_id == "test-attestor"
            and attestation.approval_ref == "test-approval:1"
        )


class IsolatedCapabilityRegistry(CapabilityRegistry):
    """Test-instance registry accepting TEST_ONLY records (tests only)."""

    _allow_test_only = True

    def __init__(self, *, clock_value: int = 5000) -> None:
        self.evidence_verifier = FakeEvidenceVerifier()
        super().__init__(
            evidence_verifier=self.evidence_verifier,
            clock=lambda: clock_value,
        )
