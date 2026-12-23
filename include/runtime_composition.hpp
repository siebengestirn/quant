#ifndef NIRNAY_RUNTIME_COMPOSITION_HPP_
#define NIRNAY_RUNTIME_COMPOSITION_HPP_

#include "admission.hpp"
#include "execution.hpp"
#include "reconciliation.hpp"
#include "trust_root.hpp"

#include <cstdint>
#include <memory>
#include <string>

namespace nirnay {

struct RuntimeDeploymentInput {
  quant::Json trust_document;
  std::string expected_trust_root_sha256;
  SignedArtifact deployment_artifact;
  SignedArtifact route_artifact;
  SignedArtifact registry_artifact;
  SignedArtifact broker_account_artifact;
  std::string expected_issuer;
  std::string expected_audience;
  std::string expected_policy_revision;
  uint64_t max_validity_ns = 0;
  const BrokerExecutionVerifier* broker_execution_verifier = nullptr;
  const reconciliation::QualifiedContractNoteVerifier* contract_note_verifier =
      nullptr;
};

struct RuntimeCompositionHealth {
  bool trust_root_authenticated = false;
  bool deployment_authenticated = false;
  bool instrument_registry_verified = false;
  bool route_authority_composed = false;
  bool risk_authority_composed = false;
  bool broker_account_verified = false;
  bool broker_execution_verifier_present = false;
  bool reconciliation_verifier_present = false;
  bool execution_gateway_fail_closed = false;
  bool recovery_projection_verified = false;
  std::string route_disposition = "NO_ROUTE";
  std::string execution_mode = "DISABLED";
  bool live_trading_enabled = false;
  std::string blocking_reason;
};

class NirnayRuntimeComposition {
 public:
  NirnayRuntimeComposition(const RuntimeDeploymentInput& input,
                           int64_t now_utc_ns);

  NirnayRuntimeComposition(const NirnayRuntimeComposition&) = delete;
  NirnayRuntimeComposition& operator=(const NirnayRuntimeComposition&) = delete;
  NirnayRuntimeComposition(NirnayRuntimeComposition&&) = delete;
  NirnayRuntimeComposition& operator=(NirnayRuntimeComposition&&) = delete;

  const RuntimeCompositionHealth& health() const noexcept {
    return health_;
  }
  const AuthenticatedInstrumentRegistry& instrument_registry() const noexcept;
  const AccountExposureSnapshot& broker_account_snapshot() const noexcept;
  const BrokerExecutionVerifier& broker_execution_verifier() const;
  const reconciliation::QualifiedContractNoteVerifier& contract_note_verifier()
      const;

  std::unique_ptr<ExecutionGateway> CreateFailClosedExecutionGateway(
      ExecutionStore& store);
  void VerifyOperationalProjection(ExecutionStore& store);

 private:
  RuntimeCompositionHealth health_;
  AuthenticatedInstrumentRegistry registry_;
  AccountExposureSnapshot broker_account_;
  const BrokerExecutionVerifier* broker_execution_verifier_;
  const reconciliation::QualifiedContractNoteVerifier* contract_note_verifier_;
  std::unique_ptr<SignedOrderAdmissionVerifier> admission_;
};

}

#endif
