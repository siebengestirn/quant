#include "route_authority.hpp"
#include "trust_root.hpp"
#include "quant/instrument_identity.hpp"

#include <fstream>
#include <iostream>
#include <stdexcept>

namespace {

using nirnay::ArtifactType;
using nirnay::OrderProposal;
using nirnay::RoutePermission;
using nirnay::SignedArtifact;
using nirnay::SignedRouteAuthorizationVerifier;
using quant::Json;

int checks = 0;
int failures = 0;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

std::string Text(const Json& object, const char* key) {
  const auto& fields = object.object();
  const auto found = fields.find(key);
  return found == fields.end() ? "" : found->second.as_string();
}

int64_t Integer(const Json& object, const char* key) {
  const auto& fields = object.object();
  const auto found = fields.find(key);
  int64_t result = 0;
  if (found == fields.end() || !found->second.as_integer(&result))
    throw std::runtime_error(std::string("missing integer: ") + key);
  return result;
}

uint64_t UInteger(const Json& object, const char* key) {
  const int64_t result = Integer(object, key);
  if (result < 0)
    throw std::runtime_error("negative unsigned integer");
  return static_cast<uint64_t>(result);
}

Json Load(const std::string& path) {
  std::ifstream input(path);
  Json document;
  std::string error;
  if (!Json::Parse(std::string(std::istreambuf_iterator<char>(input),
                               std::istreambuf_iterator<char>()),
                   &document,
                   &error))
    throw std::runtime_error("cannot parse " + path + ": " + error);
  return document;
}

std::string BytesFromHex(const std::string& value) {
  if (value.size() % 2 != 0)
    throw std::runtime_error("invalid hex byte count");
  std::string out;
  out.reserve(value.size() / 2);
  for (size_t i = 0; i < value.size(); i += 2)
    out.push_back(
        static_cast<char>(std::stoi(value.substr(i, 2), nullptr, 16)));
  return out;
}

const Json& Vector(const Json& document, const std::string& name) {
  for (const auto& candidate : document.object().at("vectors").array())
    if (Text(candidate, "name") == name)
      return candidate;
  throw std::runtime_error("missing signed vector: " + name);
}

SignedArtifact Artifact(const Json& document, const std::string& name) {
  const Json& value = *Vector(document, name).Find("artifact");
  SignedArtifact artifact;
  if (Text(value, "artifact_type") != "ROUTE_PERMISSION")
    throw std::runtime_error("route test vector has wrong type");
  artifact.type = ArtifactType::kRoutePermission;
  artifact.schema_version = UInteger(value, "schema_version");
  artifact.issuer = Text(value, "issuer");
  artifact.key_id = Text(value, "key_id");
  artifact.audience = Text(value, "audience");
  artifact.issued_at_ns = Integer(value, "issued_at_ns");
  artifact.not_before_ns = Integer(value, "not_before_ns");
  artifact.expires_at_ns = Integer(value, "expires_at_ns");
  artifact.nonce = BytesFromHex(Text(value, "nonce_hex"));
  artifact.policy_revision = Text(value, "policy_revision");
  artifact.revocation_epoch = UInteger(value, "revocation_epoch");
  artifact.payload = value.Find("payload")->object();
  artifact.signature_hex = Text(value, "signature_hex");
  return artifact;
}

nirnay::ArtifactVerificationContext Context(
    const nirnay::TrustedSnapshot& snapshot, const Json& vector) {
  const Json& source = *vector.Find("context");
  return nirnay::TrustVerificationContext(
      snapshot,
      ArtifactType::kRoutePermission,
      Text(source, "expected_issuer"),
      Text(source, "expected_audience"),
      Text(source, "expected_policy_revision"),
      Integer(source, "now_utc_ns"),
      UInteger(source, "max_validity_ns"),
      Text(source, "expected_payload_sha256"));
}

OrderProposal Proposal(int64_t now) {
  OrderProposal proposal;
  proposal.proposal_id = "route-authority-test-proposal";
  proposal.client_order_id = "route-test-1";
  proposal.strategy_artifact_sha256 = std::string(64, 'a');
  proposal.canonical_instrument_id =
      "NSE-CASH-14cfc95d85251914eae612536c350312";
  proposal.listing_id = "NSE-CASH-LISTING-TEST";
  proposal.contract_revision = quant::kInstrumentContractVersion;
  proposal.instrument_registry_revision = std::string(64, 'c');
  proposal.instrument_resolution_proof_sha256 = std::string(64, 'd');
  proposal.side = "BUY";
  proposal.order_type = "LIMIT";
  proposal.product = "D";
  proposal.time_in_force = "DAY";
  proposal.quantity = 10;
  proposal.limit_price_paise = 1000;
  proposal.max_notional_paise = 10000;
  proposal.created_at_utc_ns = now;
  proposal.expires_at_utc_ns = now + 1000000000;
  proposal.provider_instrument_id = "TEST_KEY";
  proposal.market_date = "2026-06-01";
  proposal.instrument_resolution_proof.canonical_instrument_id =
      proposal.canonical_instrument_id;
  proposal.instrument_resolution_proof.exchange = "NSE";
  proposal.instrument_resolution_proof.segment = "NSE_EQ";
  proposal.instrument_resolution_proof.instrument_class = "CASH_EQUITY";
  proposal.instrument_resolution_proof.identity_contract_digest =
      std::string(64, '1');
  proposal.instrument_resolution_proof.identity_definition_digest =
      std::string(64, '2');
  proposal.instrument_resolution_proof.identity_resolution_digest =
      proposal.instrument_resolution_proof_sha256;
  proposal.instrument_resolution_proof.listing_id = proposal.listing_id;
  proposal.instrument_resolution_proof.listing_observation_digest =
      std::string(64, '3');
  proposal.instrument_resolution_proof.provider = "upstox";
  proposal.instrument_resolution_proof.provider_instrument_id = "TEST_KEY";
  proposal.instrument_resolution_proof.provider_mapping_observation_digest =
      std::string(64, '4');
  proposal.instrument_resolution_proof.registry_revision_digest =
      proposal.instrument_registry_revision;
  proposal.instrument_resolution_proof.market_date = proposal.market_date;
  proposal.instrument_resolution_proof.known_at_utc_ns = now;
  return proposal;
}

void RejectArtifact(const Json& vectors,
                    const nirnay::TrustedSnapshot& snapshot,
                    const std::string& name,
                    int64_t now,
                    const char* message) {
  const auto artifact = Artifact(vectors, name);
  const auto context = Context(snapshot, Vector(vectors, name));
  RoutePermission permission;
  std::string error;
  Check(!nirnay::ReadSignedRoutePermission(
            artifact, context, now, &permission, &error) &&
            !error.empty(),
        message);
}

}  // namespace

int main() {
  try {
    const Json vectors =
        Load("tests/fixtures/signed-artifacts/vectors-v1.json");
    const auto snapshot = nirnay::ReadTrustedSnapshot(
        Load("tests/fixtures/trust-root/snapshot-v5.json"), std::nullopt);
    const auto artifact = Artifact(vectors, "valid_route_permission");
    const auto context =
        Context(snapshot, Vector(vectors, "valid_route_permission"));
    const int64_t now = context.now_utc_ns;
    RoutePermission permission;
    std::string error;
    Check(nirnay::ReadSignedRoutePermission(
              artifact, context, now, &permission, &error),
          "signed route payload verifies and decodes");
    Check(permission.status == "LIVE_AUTHORISED" &&
              permission.approvers.size() == 2 &&
              permission.trusted_root_revision == "5",
          "route approval and trust-root fields are bound");
    Check(nirnay::RoutePermissionDigest(permission) ==
              Text(Vector(vectors, "valid_route_permission"),
                   "route_permission_sha256"),
          "C++ route digest matches independent Python golden bytes");
    SignedRouteAuthorizationVerifier verifier(artifact, context);
    Check(verifier.Verify(permission, now, &error),
          "signed verifier accepts exact route permission");
    auto changed_permission = permission;
    changed_permission.account_id = "substituted-account";
    Check(!verifier.Verify(changed_permission, now, &error),
          "unsigned route permission substitution is rejected");
    auto tampered = artifact;
    tampered.signature_hex = std::string(128, '0');
    SignedRouteAuthorizationVerifier tampered_verifier(tampered, context);
    Check(!tampered_verifier.Verify(permission, now, &error),
          "route signature tampering is rejected");

    RejectArtifact(vectors,
                   snapshot,
                   "signed_route_with_duplicate_approvers",
                   now,
                   "duplicate route approver is rejected");
    RejectArtifact(vectors,
                   snapshot,
                   "signed_route_with_single_approver",
                   now,
                   "single-approver route is rejected");
    RejectArtifact(vectors,
                   snapshot,
                   "signed_route_with_historical_only_broker",
                   now,
                   "FYERS signed execution route is rejected");
    RejectArtifact(vectors,
                   snapshot,
                   "signed_route_with_wrong_trust_root",
                   now,
                   "signed route trust-root substitution is rejected");
    RejectArtifact(vectors,
                   snapshot,
                   "signed_route_with_unknown_payload_field",
                   now,
                   "unknown signed route payload field is rejected");
    RejectArtifact(vectors,
                   snapshot,
                   "signed_route_with_excessive_lifetime",
                   now,
                   "route lifetime beyond artifact envelope is rejected");

    const auto proposal = Proposal(now);
    Check(verifier.VerifyForProposal(permission, proposal, now, &error),
          "exact strategy order and signed route binding verifies");
    {
      auto changed = proposal;
      changed.strategy_artifact_sha256 = std::string(64, 'b');
      Check(!verifier.VerifyForProposal(permission, changed, now, &error),
            "strategy artifact substitution is rejected");
    }
    {
      auto changed = proposal;
      changed.canonical_instrument_id = "OTHER-INSTRUMENT";
      Check(!verifier.VerifyForProposal(permission, changed, now, &error),
            "out-of-scope order instrument is rejected");
    }
    {
      auto changed = proposal;
      changed.product = "I";
      Check(!verifier.VerifyForProposal(permission, changed, now, &error),
            "order product outside signed route is rejected");
    }
    {
      auto changed = proposal;
      changed.max_notional_paise = permission.max_notional_paise + 1;
      Check(!verifier.VerifyForProposal(permission, changed, now, &error),
            "order notional above signed route is rejected");
    }
    {
      auto changed = proposal;
      changed.quantity = 11;
      Check(!verifier.VerifyForProposal(permission, changed, now, &error),
            "actual limit notional above declared bound is rejected");
    }
    {
      auto changed = proposal;
      changed.expires_at_utc_ns = permission.expires_at_utc_ns + 1;
      Check(!verifier.VerifyForProposal(permission, changed, now, &error),
            "order lifetime beyond route permission is rejected");
    }
    {
      auto changed = proposal;
      changed.created_at_utc_ns = permission.valid_from_utc_ns - 1;
      Check(!verifier.VerifyForProposal(permission, changed, now, &error),
            "order created before route validity is rejected");
    }
    const auto limit_artifact =
        Artifact(vectors, "valid_limit_day_route_permission");
    const auto limit_context =
        Context(snapshot, Vector(vectors, "valid_limit_day_route_permission"));
    SignedRouteAuthorizationVerifier limit_verifier(limit_artifact,
                                                    limit_context);
    RoutePermission limit_permission;
    Check(nirnay::ReadSignedRoutePermission(
              limit_artifact, limit_context, now, &limit_permission, &error),
          "restricted limit-day route verifies");
    {
      auto changed = proposal;
      changed.order_type = "MARKET";
      changed.limit_price_paise = 0;
      Check(!limit_verifier.VerifyForProposal(
                limit_permission, changed, now, &error),
            "market order outside limit-only signed route is rejected");
    }
    {
      auto changed = proposal;
      changed.time_in_force = "IOC";
      Check(!limit_verifier.VerifyForProposal(
                limit_permission, changed, now, &error),
            "IOC outside day-only signed route is rejected");
    }
    Check(!verifier.Verify(permission, permission.expires_at_utc_ns, &error),
          "expired signed route is rejected at exact expiry");
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: route-authority test exception: " << error.what()
              << "\n";
  }
  std::cout << "route_authority_checks=" << checks << " failures=" << failures
            << "\n";
  return failures == 0 ? 0 : 1;
}
