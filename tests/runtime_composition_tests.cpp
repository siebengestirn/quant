#include "runtime_composition.hpp"

#include <openssl/evp.h>

#include <array>
#include <cstdint>
#include <exception>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {

using nirnay::ArtifactType;
using nirnay::ArtifactTypeName;
using nirnay::BrokerExecutionEvidence;
using nirnay::OrderProposal;
using nirnay::RoutePermission;
using nirnay::RuntimeDeploymentInput;
using nirnay::SignedArtifact;
using nirnay::VerifiedBrokerExecution;
using quant::Json;

int checks = 0;
int failures = 0;
constexpr int64_t kNow = 1000;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

template <typename Callable>
void ExpectThrow(Callable&& callable, const char* message) {
  try {
    callable();
    Check(false, message);
  } catch (const std::exception&) {
    Check(true, message);
  }
}

std::string Hex(const unsigned char* data, std::size_t size) {
  static const char digits[] = "0123456789abcdef";
  std::string result;
  result.reserve(size * 2);
  for (std::size_t index = 0; index < size; ++index) {
    result.push_back(digits[data[index] >> 4]);
    result.push_back(digits[data[index] & 15]);
  }
  return result;
}

Json ReadJson(const std::string& path) {
  std::ifstream stream(path);
  std::string text((std::istreambuf_iterator<char>(stream)),
                   std::istreambuf_iterator<char>());
  std::string error;
  Json result;
  if (!Json::Parse(text, &result, &error)) {
    throw std::runtime_error(error);
  }
  return result;
}

class TestBrokerVerifier final : public nirnay::BrokerExecutionVerifier {
 public:
  bool Verify(const BrokerExecutionEvidence&,
              const OrderProposal&,
              const RoutePermission&,
              VerifiedBrokerExecution*,
              std::string*) const override {
    return true;
  }
};

class TestNoteVerifier final
    : public nirnay::reconciliation::QualifiedContractNoteVerifier {
 public:
  bool Verify(const quant::ChargeSchedule&,
              const nirnay::reconciliation::ContractNoteTrade&,
              const std::string&,
              const quant::BrokerChargeEvidence&,
              std::string*) const override {
    return true;
  }
};

class TestStore final : public nirnay::ExecutionStore {
 public:
  bool fail_projection = false;
  int projection_calls = 0;
  int unexpected_calls = 0;

  nirnay::CommittedOrder CommitAuthorizedOrder(
      const RoutePermission&,
      const nirnay::RiskAuthorization&,
      const OrderProposal&,
      const nirnay::RouteAuthorizationVerifier&) override {
    ++unexpected_calls;
    throw std::runtime_error("unexpected commit");
  }
  std::optional<nirnay::CommittedOrder> QueryCommittedOrder(
      const std::string&) override {
    ++unexpected_calls;
    return std::nullopt;
  }
  nirnay::PreparedDispatch BeginDispatch(
      const nirnay::CommittedOrder&,
      const OrderProposal&,
      const RoutePermission&,
      const nirnay::RouteAuthorizationVerifier&,
      const std::string&) override {
    ++unexpected_calls;
    throw std::runtime_error("unexpected dispatch");
  }
  nirnay::CommittedOrder CompleteDispatch(
      const nirnay::CommittedOrder&, const nirnay::TransportResult&) override {
    ++unexpected_calls;
    throw std::runtime_error("unexpected completion");
  }
  nirnay::CommittedOrder HeartbeatDispatch(const nirnay::CommittedOrder&,
                                           const std::string&) override {
    ++unexpected_calls;
    throw std::runtime_error("unexpected heartbeat");
  }
  nirnay::CommittedOrder RecoverAbandonedDispatch(const std::string&,
                                                  const std::string&) override {
    ++unexpected_calls;
    throw std::runtime_error("unexpected recovery");
  }
  nirnay::CommittedOrder ExpireUndispatchedOrder(const std::string&) override {
    ++unexpected_calls;
    throw std::runtime_error("unexpected expiry");
  }
  nirnay::ExecutionIngestResult IngestBrokerExecution(
      const BrokerExecutionEvidence&,
      const nirnay::BrokerExecutionVerifier&) override {
    ++unexpected_calls;
    throw std::runtime_error("unexpected ingestion");
  }
  void VerifyProjection() override {
    ++projection_calls;
    if (fail_projection) {
      throw std::runtime_error("projection failure");
    }
  }
};

struct Fixture {
  EVP_PKEY* key = nullptr;
  std::string public_hex;
  TestBrokerVerifier broker_verifier;
  TestNoteVerifier note_verifier;
  RuntimeDeploymentInput input;

  Fixture() {
    std::array<unsigned char, 32> seed{};
    for (std::size_t index = 0; index < seed.size(); ++index) {
      seed[index] = static_cast<unsigned char>(index + 1);
    }
    key = EVP_PKEY_new_raw_private_key(
        EVP_PKEY_ED25519, nullptr, seed.data(), seed.size());
    std::array<unsigned char, 32> public_key{};
    std::size_t public_size = public_key.size();
    if (key == nullptr || EVP_PKEY_get_raw_public_key(
                              key, public_key.data(), &public_size) != 1) {
      throw std::runtime_error("test key generation failed");
    }
    public_hex = Hex(public_key.data(), public_size);
    input.expected_issuer = "nirnay-test";
    input.expected_audience = "runtime-test";
    input.expected_policy_revision = "runtime-policy-v1";
    input.max_validity_ns = 10000;
    input.broker_execution_verifier = &broker_verifier;
    input.contract_note_verifier = &note_verifier;
    Build();
  }

  ~Fixture() {
    EVP_PKEY_free(key);
  }

  SignedArtifact Sign(SignedArtifact artifact,
                      const std::string& key_id) const {
    artifact.key_id = key_id;
    const std::string message = nirnay::CoseSign1SigningPayload(artifact);
    EVP_MD_CTX* context = EVP_MD_CTX_new();
    if (context == nullptr ||
        EVP_DigestSignInit(context, nullptr, nullptr, nullptr, key) != 1) {
      EVP_MD_CTX_free(context);
      throw std::runtime_error("test signing initialization failed");
    }
    std::size_t size = 0;
    if (EVP_DigestSign(context,
                       nullptr,
                       &size,
                       reinterpret_cast<const unsigned char*>(message.data()),
                       message.size()) != 1) {
      EVP_MD_CTX_free(context);
      throw std::runtime_error("test signing size failed");
    }
    std::vector<unsigned char> signature(size);
    if (EVP_DigestSign(context,
                       signature.data(),
                       &size,
                       reinterpret_cast<const unsigned char*>(message.data()),
                       message.size()) != 1) {
      EVP_MD_CTX_free(context);
      throw std::runtime_error("test signing failed");
    }
    EVP_MD_CTX_free(context);
    artifact.signature_hex = Hex(signature.data(), size);
    return artifact;
  }

  SignedArtifact MakeArtifact(ArtifactType type,
                              const Json::Object& payload,
                              const std::string& key_id) const {
    SignedArtifact artifact;
    artifact.type = type;
    artifact.issuer = input.expected_issuer;
    artifact.audience = input.expected_audience;
    artifact.issued_at_ns = 900;
    artifact.not_before_ns = 900;
    artifact.expires_at_ns = 2000;
    artifact.nonce = std::string(16, static_cast<char>(type));
    artifact.policy_revision = input.expected_policy_revision;
    artifact.revocation_epoch = 1;
    artifact.payload = payload;
    return Sign(std::move(artifact), key_id);
  }

  Json TrustDocument() const {
    std::vector<Json> keys;
    const std::array<std::pair<ArtifactType, std::string>, 5> purposes = {{
        {ArtifactType::kRuntimeDeployment, "deployment-key"},
        {ArtifactType::kRoutePermission, "route-key"},
        {ArtifactType::kInstrumentRegistryRelease, "registry-key"},
        {ArtifactType::kBrokerAccountSnapshot, "account-key"},
        {ArtifactType::kRiskAuthorization, "risk-key"},
    }};
    for (const auto& [type, key_id] : purposes) {
      Json::Object item;
      item["issuer"] = Json::String(input.expected_issuer);
      item["key_id"] = Json::String(key_id);
      item["public_key_hex"] = Json::String(public_hex);
      item["purpose"] = Json::String(ArtifactTypeName(type));
      item["audiences"] = Json::Array({Json::String(input.expected_audience)});
      item["revoked_at_epoch"] = Json::Integer(0);
      keys.push_back(Json::ObjectValue(item));
    }
    Json::Object document;
    document["schema_version"] = Json::Integer(1);
    document["epoch"] = Json::Integer(1);
    document["keys"] = Json::Array(keys);
    document["snapshot_digest"] = Json::String("");
    const std::string digest =
        nirnay::TrustedSnapshotDocumentDigest(Json::ObjectValue(document));
    document["snapshot_digest"] = Json::String(digest);
    return Json::ObjectValue(document);
  }

  void Build() {
    input.trust_document = TrustDocument();
    input.expected_trust_root_sha256 =
        nirnay::TrustedSnapshotDocumentDigest(input.trust_document);
    Json::Object route;
    route["legal_entity"] = Json::String("entity");
    route["account_id"] = Json::String("account");
    route["broker"] = Json::String("upstox");
    route["venue"] = Json::String("NSE");
    route["segment"] = Json::String("NSE_EQ");
    route["product"] = Json::String("D");
    route["algorithm_id"] = Json::String(std::string(64, 'a'));
    route["data_rights_id"] = Json::String("rights-v1");
    route["approval_id"] = Json::String("approval-v1");
    route["approval_bundle_sha256"] = Json::String(std::string(64, 'b'));
    route["trusted_root_revision"] = Json::String("1");
    route["status"] = Json::String("LIVE_AUTHORISED");
    route["approvers"] =
        Json::Array({Json::String("approver-a"), Json::String("approver-b")});
    route["instrument_scope"] = Json::Array({Json::String("NSE-CASH-TEST")});
    route["order_types"] = Json::Array({Json::String("LIMIT")});
    route["time_in_force"] = Json::Array({Json::String("DAY")});
    route["max_notional_paise"] = Json::Integer(1000000);
    route["valid_from_utc_ns"] = Json::Integer(900);
    route["expires_at_utc_ns"] = Json::Integer(2000);
    route["fencing_epoch"] = Json::Integer(1);
    input.route_artifact =
        MakeArtifact(ArtifactType::kRoutePermission, route, "route-key");
    const Json registry =
        ReadJson("contracts/fixtures/instrument-registry-revision.json");
    Json::Object registry_payload;
    registry_payload["registry"] = *registry.Find("revision");
    input.registry_artifact =
        MakeArtifact(ArtifactType::kInstrumentRegistryRelease,
                     registry_payload,
                     "registry-key");
    nirnay::AccountExposureSnapshot snapshot;
    snapshot.legal_entity = "entity";
    snapshot.account_id = "account";
    snapshot.broker = "upstox";
    snapshot.snapshot_version = "account-v1";
    snapshot.source_evidence_sha256 = std::string(64, 'c');
    snapshot.reconciled_at_utc_ns = 940;
    snapshot.captured_at_utc_ns = 950;
    snapshot.expires_at_utc_ns = 1900;
    snapshot.available_cash_paise = 1000000;
    snapshot.complete_position_census = true;
    snapshot.complete_order_census = true;
    Json::Object account;
    account["account_snapshot"] =
        Json::ObjectValue(nirnay::AccountExposureSnapshotJson(snapshot));
    account["source_artifact_id"] = Json::String("account-source-v1");
    input.broker_account_artifact = MakeArtifact(
        ArtifactType::kBrokerAccountSnapshot, account, "account-key");
    RebuildDeployment(snapshot);
  }

  void RebuildDeployment(const nirnay::AccountExposureSnapshot& snapshot) {
    Json::Object deployment;
    deployment["schema_version"] = Json::Integer(1);
    deployment["route_disposition"] = Json::String("NO_ROUTE");
    deployment["execution_mode"] = Json::String("DISABLED");
    deployment["live_trading_enabled"] = Json::Bool(false);
    deployment["trust_root_sha256"] =
        Json::String(input.expected_trust_root_sha256);
    deployment["route_artifact_sha256"] = Json::String(quant::Sha256Hex(
        nirnay::CanonicalArtifactPayloadCbor(input.route_artifact)));
    deployment["registry_artifact_sha256"] = Json::String(quant::Sha256Hex(
        nirnay::CanonicalArtifactPayloadCbor(input.registry_artifact)));
    deployment["broker_account_snapshot_sha256"] =
        Json::String(nirnay::AccountExposureSnapshotDigest(snapshot));
    deployment["monitoring_policy_version"] = Json::String("monitoring-v1");
    deployment["recovery_policy_version"] = Json::String("recovery-v1");
    input.deployment_artifact = MakeArtifact(
        ArtifactType::kRuntimeDeployment, deployment, "deployment-key");
  }
};

void TestAuthenticatedCompositionAndNoRoute() {
  Fixture fixture;
  nirnay::NirnayRuntimeComposition composition(fixture.input, kNow);
  const auto& health = composition.health();
  Check(health.trust_root_authenticated && health.deployment_authenticated &&
            health.instrument_registry_verified &&
            health.route_authority_composed && health.risk_authority_composed &&
            health.broker_account_verified &&
            health.broker_execution_verifier_present &&
            health.reconciliation_verifier_present &&
            health.execution_gateway_fail_closed,
        "all mandatory local trust and evidence components compose");
  Check(health.route_disposition == "NO_ROUTE" &&
            health.execution_mode == "DISABLED" &&
            !health.live_trading_enabled && !health.blocking_reason.empty(),
        "authenticated composition preserves NO_ROUTE and DISABLED");
  Check(!composition.instrument_registry().registry_revision_digest().empty() &&
            composition.broker_account_snapshot().account_id == "account",
        "authenticated registry and broker snapshots remain accessible");
  TestStore store;
  auto gateway = composition.CreateFailClosedExecutionGateway(store);
  std::string error;
  const nirnay::CommittedOrder command;
  const OrderProposal proposal;
  const RoutePermission permission;
  const auto result =
      gateway->Dispatch(command, proposal, permission, "worker", &error);
  Check(error.starts_with("LIVE_ROUTE_DISABLED") &&
            store.unexpected_calls == 0 &&
            result.proposal_id == command.proposal_id,
        "composed gateway has no transport and no store side effects");
  composition.VerifyOperationalProjection(store);
  Check(
      store.projection_calls == 1 && health.recovery_projection_verified,
      "projection health changes only after successful recovery verification");
}

void TestTrustAndDeploymentTamperingFailsClosed() {
  Fixture fixture;
  auto missing = fixture.input;
  missing.broker_execution_verifier = nullptr;
  ExpectThrow([&] { nirnay::NirnayRuntimeComposition bad(missing, kNow); },
              "missing broker verifier fails construction");
  missing = fixture.input;
  missing.contract_note_verifier = nullptr;
  ExpectThrow([&] { nirnay::NirnayRuntimeComposition bad(missing, kNow); },
              "missing reconciliation verifier fails construction");
  auto wrong_root = fixture.input;
  wrong_root.expected_trust_root_sha256 = std::string(64, '0');
  ExpectThrow([&] { nirnay::NirnayRuntimeComposition bad(wrong_root, kNow); },
              "independently pinned trust-root digest is mandatory");
  auto unsafe = fixture.input;
  unsafe.deployment_artifact.payload["live_trading_enabled"] = Json::Bool(true);
  unsafe.deployment_artifact =
      fixture.Sign(unsafe.deployment_artifact, "deployment-key");
  ExpectThrow([&] { nirnay::NirnayRuntimeComposition bad(unsafe, kNow); },
              "signed unsafe deployment flags still fail closed");
  auto substituted = fixture.input;
  substituted.route_artifact.payload["account_id"] = Json::String("other");
  substituted.route_artifact =
      fixture.Sign(substituted.route_artifact, "route-key");
  ExpectThrow([&] { nirnay::NirnayRuntimeComposition bad(substituted, kNow); },
              "route substitution breaks deployment binding");
  auto bad_signature = fixture.input;
  bad_signature.deployment_artifact.signature_hex[0] ^= 1;
  ExpectThrow(
      [&] { nirnay::NirnayRuntimeComposition bad(bad_signature, kNow); },
      "deployment signature tampering is rejected");
}

void TestAccountOwnershipAndRecoveryFailureFailClosed() {
  Fixture fixture;
  auto wrong_account = fixture.input;
  Json::Object payload = wrong_account.broker_account_artifact.payload;
  Json::Object document = payload["account_snapshot"].object();
  document["account_id"] = Json::String("other");
  payload["account_snapshot"] = Json::ObjectValue(document);
  wrong_account.broker_account_artifact.payload = payload;
  wrong_account.broker_account_artifact =
      fixture.Sign(wrong_account.broker_account_artifact, "account-key");
  ExpectThrow(
      [&] { nirnay::NirnayRuntimeComposition bad(wrong_account, kNow); },
      "broker account ownership or deployment digest mismatch fails");
  Fixture operational;
  nirnay::NirnayRuntimeComposition composition(operational.input, kNow);
  TestStore store;
  store.fail_projection = true;
  ExpectThrow([&] { composition.VerifyOperationalProjection(store); },
              "projection failure is propagated");
  Check(!composition.health().recovery_projection_verified,
        "failed projection never marks recovery healthy");
}

}

int main() {
  try {
    TestAuthenticatedCompositionAndNoRoute();
    TestTrustAndDeploymentTamperingFailsClosed();
    TestAccountOwnershipAndRecoveryFailureFailClosed();
  } catch (const std::exception& exception) {
    ++failures;
    std::cout << "FAIL: runtime composition exception: " << exception.what()
              << "\n";
  }
  std::cout << "runtime_composition_checks=" << checks
            << " failures=" << failures << "\n";
  return failures == 0 ? 0 : 1;
}
