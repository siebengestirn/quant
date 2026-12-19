#include "runtime_composition.hpp"

#include <set>
#include <stdexcept>
#include <utility>

namespace nirnay {
namespace {

using quant::Json;

[[noreturn]] void Fail(const std::string& reason) {
  throw std::runtime_error(reason);
}

void ExactFields(const Json::Object& payload,
                 const std::set<std::string>& expected,
                 const std::string& owner) {
  if (payload.size() != expected.size()) {
    Fail(owner + " payload has missing or unknown fields");
  }
  for (const auto& [name, value] : payload) {
    (void)value;
    if (!expected.contains(name)) {
      Fail(owner + " payload has missing or unknown fields");
    }
  }
}

std::string Text(const Json::Object& payload, const char* name) {
  const auto value = payload.find(name);
  if (value == payload.end() || value->second.type() != Json::Type::kString ||
      value->second.as_string().empty()) {
    Fail(std::string("deployment text field is invalid: ") + name);
  }
  return value->second.as_string();
}

int64_t Integer(const Json::Object& payload, const char* name) {
  const auto value = payload.find(name);
  int64_t result = 0;
  if (value == payload.end() || !value->second.as_integer(&result)) {
    Fail(std::string("deployment integer field is invalid: ") + name);
  }
  return result;
}

bool Boolean(const Json::Object& payload, const char* name) {
  const auto value = payload.find(name);
  if (value == payload.end() || value->second.type() != Json::Type::kBool) {
    Fail(std::string("deployment Boolean field is invalid: ") + name);
  }
  return value->second.as_bool();
}

std::string PayloadDigest(const SignedArtifact& artifact) {
  return quant::Sha256Hex(CanonicalArtifactPayloadCbor(artifact));
}

void ValidateDeployment(const RuntimeDeploymentInput& input,
                        const SignedArtifact& route,
                        const SignedArtifact& registry,
                        const SignedArtifact& account) {
  static const std::set<std::string> kFields = {
      "schema_version",
      "route_disposition",
      "execution_mode",
      "live_trading_enabled",
      "trust_root_sha256",
      "route_artifact_sha256",
      "registry_artifact_sha256",
      "broker_account_snapshot_sha256",
      "monitoring_policy_version",
      "recovery_policy_version",
  };
  const Json::Object& payload = input.deployment_artifact.payload;
  ExactFields(payload, kFields, "runtime deployment");
  if (Integer(payload, "schema_version") != 1 ||
      Text(payload, "route_disposition") != "NO_ROUTE" ||
      Text(payload, "execution_mode") != "DISABLED" ||
      Boolean(payload, "live_trading_enabled") ||
      Text(payload, "trust_root_sha256") != input.expected_trust_root_sha256 ||
      Text(payload, "route_artifact_sha256") != PayloadDigest(route) ||
      Text(payload, "registry_artifact_sha256") != PayloadDigest(registry)) {
    Fail("runtime deployment trust, route, or safety binding is invalid");
  }
  (void)Text(payload, "monitoring_policy_version");
  (void)Text(payload, "recovery_policy_version");
  (void)account;
}

AccountExposureSnapshot ReadBrokerAccount(const SignedArtifact& artifact,
                                          const RoutePermission& permission,
                                          const RuntimeDeploymentInput& input,
                                          int64_t now_utc_ns) {
  static const std::set<std::string> kFields = {"account_snapshot",
                                                "source_artifact_id"};
  ExactFields(artifact.payload, kFields, "broker account");
  (void)Text(artifact.payload, "source_artifact_id");
  const auto snapshot = artifact.payload.find("account_snapshot");
  AccountExposureSnapshot result;
  std::string error;
  if (!ParseAccountExposureSnapshot(snapshot->second, &result, &error) ||
      !ValidateAccountExposureSnapshot(result, now_utc_ns, &error)) {
    Fail("broker account snapshot is invalid: " + error);
  }
  if (result.legal_entity != permission.legal_entity ||
      result.account_id != permission.account_id ||
      result.broker != permission.broker) {
    Fail("broker account and signed route ownership differ");
  }
  if (Text(input.deployment_artifact.payload,
           "broker_account_snapshot_sha256") !=
      AccountExposureSnapshotDigest(result)) {
    Fail("deployment broker-account snapshot digest mismatch");
  }
  return result;
}

}

NirnayRuntimeComposition::NirnayRuntimeComposition(
    const RuntimeDeploymentInput& input, int64_t now_utc_ns) {
  if (now_utc_ns <= 0 || input.expected_issuer.empty() ||
      input.expected_audience.empty() ||
      input.expected_policy_revision.empty() ||
      input.expected_trust_root_sha256.empty()) {
    throw std::invalid_argument(
        "runtime trust composition fields are required");
  }
  if (input.broker_execution_verifier == nullptr ||
      input.contract_note_verifier == nullptr) {
    throw std::invalid_argument(
        "runtime broker and reconciliation verifiers are required");
  }
  const TrustedSnapshot trust = ReadTrustedSnapshot(input.trust_document, {});
  if (TrustedSnapshotDocumentDigest(input.trust_document) !=
      input.expected_trust_root_sha256) {
    Fail("operational trust-root digest is not independently pinned");
  }
  const auto context = [&](ArtifactType type) {
    return TrustVerificationContext(trust,
                                    type,
                                    input.expected_issuer,
                                    input.expected_audience,
                                    input.expected_policy_revision,
                                    now_utc_ns,
                                    input.max_validity_ns);
  };
  std::string error;
  if (!VerifySignedArtifact(input.deployment_artifact,
                            context(ArtifactType::kRuntimeDeployment),
                            &error)) {
    Fail("authenticated runtime deployment was rejected: " + error);
  }
  health_.trust_root_authenticated = true;
  health_.deployment_authenticated = true;
  ValidateDeployment(input,
                     input.route_artifact,
                     input.registry_artifact,
                     input.broker_account_artifact);
  RoutePermission permission;
  if (!ReadSignedRoutePermission(input.route_artifact,
                                 context(ArtifactType::kRoutePermission),
                                 now_utc_ns,
                                 &permission,
                                 &error)) {
    Fail("signed runtime route authority was rejected: " + error);
  }
  if (!AuthenticatedInstrumentRegistry::VerifyRelease(
          input.registry_artifact,
          context(ArtifactType::kInstrumentRegistryRelease),
          &registry_,
          &error)) {
    Fail("authenticated instrument snapshot was rejected: " + error);
  }
  health_.instrument_registry_verified = true;
  broker_account_ = ReadBrokerAccount(
      input.broker_account_artifact, permission, input, now_utc_ns);
  health_.broker_account_verified = true;
  admission_ = std::make_unique<SignedOrderAdmissionVerifier>(
      input.route_artifact,
      context(ArtifactType::kRoutePermission),
      input.registry_artifact,
      context(ArtifactType::kInstrumentRegistryRelease),
      context(ArtifactType::kRiskAuthorization));
  health_.route_authority_composed = true;
  health_.risk_authority_composed = true;
  broker_execution_verifier_ = input.broker_execution_verifier;
  contract_note_verifier_ = input.contract_note_verifier;
  health_.broker_execution_verifier_present = true;
  health_.reconciliation_verifier_present = true;
  health_.execution_gateway_fail_closed = true;
  health_.blocking_reason =
      "NO_ROUTE: qualified transport and independent production authorization "
      "are absent; composition grants no execution authority";
}

const AuthenticatedInstrumentRegistry&
NirnayRuntimeComposition::instrument_registry() const noexcept {
  return registry_;
}

const AccountExposureSnapshot&
NirnayRuntimeComposition::broker_account_snapshot() const noexcept {
  return broker_account_;
}

const BrokerExecutionVerifier&
NirnayRuntimeComposition::broker_execution_verifier() const {
  if (broker_execution_verifier_ == nullptr) {
    throw std::logic_error("broker execution verifier is unavailable");
  }
  return *broker_execution_verifier_;
}

const reconciliation::QualifiedContractNoteVerifier&
NirnayRuntimeComposition::contract_note_verifier() const {
  if (contract_note_verifier_ == nullptr) {
    throw std::logic_error("contract-note verifier is unavailable");
  }
  return *contract_note_verifier_;
}

std::unique_ptr<ExecutionGateway>
NirnayRuntimeComposition::CreateFailClosedExecutionGateway(
    ExecutionStore& store) {
  if (admission_ == nullptr) {
    throw std::logic_error("runtime admission is not composed");
  }
  return std::make_unique<ExecutionGateway>(
      store, *admission_, nullptr, nullptr);
}

void NirnayRuntimeComposition::VerifyOperationalProjection(
    ExecutionStore& store) {
  store.VerifyProjection();
  health_.recovery_projection_verified = true;
}

}
