#include "authenticated_registry.hpp"
#include "trust_root.hpp"

#include <fstream>
#include <iostream>
#include <stdexcept>

namespace {

using nirnay::ArtifactType;
using nirnay::AuthenticatedInstrumentRegistry;
using nirnay::OrderProposal;
using nirnay::RoutePermission;
using nirnay::SignedArtifact;
using quant::Json;
using quant::ResolutionProof;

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
  const std::string type = Text(value, "artifact_type");
  if (type != "INSTRUMENT_REGISTRY_RELEASE")
    throw std::runtime_error("registry test vector has wrong type");
  artifact.type = ArtifactType::kInstrumentRegistryRelease;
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
      ArtifactType::kInstrumentRegistryRelease,
      Text(source, "expected_issuer"),
      Text(source, "expected_audience"),
      Text(source, "expected_policy_revision"),
      Integer(source, "now_utc_ns"),
      UInteger(source, "max_validity_ns"),
      Text(source, "expected_payload_sha256"));
}

OrderProposal Proposal(const ResolutionProof& proof) {
  OrderProposal proposal;
  proposal.proposal_id = "registry-binding-test-proposal";
  proposal.client_order_id = "registry-test-1";
  proposal.strategy_artifact_sha256 = std::string(64, 'a');
  proposal.canonical_instrument_id = proof.canonical_instrument_id;
  proposal.listing_id = proof.listing_id;
  proposal.contract_revision = quant::kInstrumentContractVersion;
  proposal.instrument_registry_revision = proof.registry_revision_digest;
  proposal.instrument_resolution_proof_sha256 =
      proof.identity_resolution_digest;
  proposal.instrument_resolution_proof = proof;
  proposal.provider_instrument_id = proof.provider_instrument_id;
  proposal.market_date = proof.market_date;
  proposal.side = "BUY";
  proposal.order_type = "LIMIT";
  proposal.product = "D";
  proposal.time_in_force = "DAY";
  proposal.quantity = 1;
  proposal.limit_price_paise = 10000;
  proposal.max_notional_paise = 10000;
  proposal.created_at_utc_ns = proof.known_at_utc_ns;
  proposal.expires_at_utc_ns = proof.known_at_utc_ns + 1000000000;
  return proposal;
}

RoutePermission Permission(const ResolutionProof& proof) {
  RoutePermission permission;
  permission.broker = proof.provider;
  permission.venue = proof.exchange;
  permission.segment = proof.segment;
  permission.instrument_scope = {proof.canonical_instrument_id};
  permission.expires_at_utc_ns = 1790000000000000000LL;
  return permission;
}

void RejectBinding(const AuthenticatedInstrumentRegistry& registry,
                   const ResolutionProof& proof,
                   const OrderProposal& proposal,
                   const RoutePermission& permission,
                   const char* message) {
  std::string error;
  Check(!registry.VerifyOrderBinding(
            proof, proposal, permission, "TEST_KEY", "2026-06-01", &error) &&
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
    const auto artifact = Artifact(vectors, "valid_registry_release");
    const auto context =
        Context(snapshot, Vector(vectors, "valid_registry_release"));
    AuthenticatedInstrumentRegistry registry;
    std::string error;
    Check(AuthenticatedInstrumentRegistry::VerifyRelease(
              artifact, context, &registry, &error),
          "signed canonical registry release verifies");
    Check(
        registry.registry_revision_digest() ==
            "ccd4207f0f41e08c5ff91808977604a018e41b745aef0fd773a9af3b21735e3a",
        "authenticated registry revision matches golden fixture");
    Check(registry.release_payload_sha256() ==
              Text(*Vector(vectors, "valid_registry_release").Find("context"),
                   "expected_payload_sha256"),
          "authenticated release binds exact signed payload digest");

    SignedArtifact tampered = artifact;
    tampered.signature_hex = std::string(128, '0');
    AuthenticatedInstrumentRegistry rejected_registry;
    Check(!AuthenticatedInstrumentRegistry::VerifyRelease(
              tampered, context, &rejected_registry, &error),
          "registry signature tampering is rejected");
    const auto invalid_revision =
        Artifact(vectors, "signed_registry_with_invalid_revision");
    const auto invalid_context = Context(
        snapshot, Vector(vectors, "signed_registry_with_invalid_revision"));
    Check(!AuthenticatedInstrumentRegistry::VerifyRelease(
              invalid_revision, invalid_context, &rejected_registry, &error),
          "correctly signed but invalid registry revision is rejected");
    const auto unknown_payload =
        Artifact(vectors, "signed_registry_with_unknown_payload_field");
    const auto unknown_context =
        Context(snapshot,
                Vector(vectors, "signed_registry_with_unknown_payload_field"));
    Check(!AuthenticatedInstrumentRegistry::VerifyRelease(
              unknown_payload, unknown_context, &rejected_registry, &error),
          "correctly signed unknown registry payload field is rejected");

    constexpr int64_t kKnownAt = 1700000002000000000LL;
    ResolutionProof proof;
    Check(registry.Resolve(
              "upstox", "TEST_KEY", "2026-06-01", kKnownAt, &proof, &error),
          "authenticated provider mapping resolves point-in-time proof");
    Check(!registry.Resolve("upstox",
                            "TEST_KEY",
                            "2026-06-01",
                            context.now_utc_ns + 1,
                            &proof,
                            &error),
          "resolution after authentication time is rejected");
    Check(!registry.Resolve("upstox",
                            "TEST_KEY",
                            "2026-06-01",
                            artifact.not_before_ns - 1,
                            &proof,
                            &error),
          "resolution before signed release validity is rejected");
    Check(!registry.Resolve(
              "fyers", "TEST_KEY", "2026-06-01", kKnownAt, &proof, &error),
          "historical-only provider cannot resolve an execution mapping");
    Check(registry.Resolve(
              "upstox", "TEST_KEY", "2026-06-01", kKnownAt, &proof, &error),
          "valid resolution is restored before binding checks");

    const auto proposal = Proposal(proof);
    const auto permission = Permission(proof);
    Check(registry.VerifyOrderBinding(
              proof, proposal, permission, "TEST_KEY", "2026-06-01", &error),
          "exact order route and registry proof binding verifies");
    {
      auto changed = proposal;
      changed.canonical_instrument_id =
          "NSE-CASH-00000000000000000000000000000000";
      RejectBinding(registry,
                    proof,
                    changed,
                    permission,
                    "canonical instrument substitution is rejected");
    }
    {
      auto changed = proposal;
      changed.listing_id = "OTHER-LISTING";
      RejectBinding(registry,
                    proof,
                    changed,
                    permission,
                    "listing substitution is rejected");
    }
    {
      auto changed = proposal;
      changed.instrument_registry_revision = std::string(64, '0');
      RejectBinding(registry,
                    proof,
                    changed,
                    permission,
                    "registry revision substitution is rejected");
    }
    {
      auto changed = proposal;
      changed.instrument_resolution_proof_sha256 = std::string(64, '0');
      RejectBinding(registry,
                    proof,
                    changed,
                    permission,
                    "resolution proof digest substitution is rejected");
    }
    {
      auto changed = proposal;
      changed.contract_revision = "other-contract";
      RejectBinding(registry,
                    proof,
                    changed,
                    permission,
                    "identity contract substitution is rejected");
    }
    {
      auto changed = permission;
      changed.venue = "BSE";
      RejectBinding(registry,
                    proof,
                    proposal,
                    changed,
                    "route venue substitution is rejected");
    }
    {
      auto changed = permission;
      changed.segment = "NSE_FO";
      RejectBinding(registry,
                    proof,
                    proposal,
                    changed,
                    "route segment substitution is rejected");
    }
    {
      auto changed = permission;
      changed.broker = "fyers";
      RejectBinding(registry,
                    proof,
                    proposal,
                    changed,
                    "FYERS execution role is rejected");
    }
    {
      auto changed = permission;
      changed.instrument_scope = {"OTHER-INSTRUMENT"};
      RejectBinding(registry,
                    proof,
                    proposal,
                    changed,
                    "route instrument scope substitution is rejected");
    }
    {
      auto changed = proof;
      changed.identity_resolution_digest = std::string(64, '0');
      RejectBinding(registry,
                    changed,
                    proposal,
                    permission,
                    "caller-modified resolution proof is rejected");
    }
    {
      auto changed = proposal;
      changed.created_at_utc_ns++;
      RejectBinding(registry,
                    proof,
                    changed,
                    permission,
                    "order creation and resolution time unbinding is rejected");
    }
    {
      auto changed = proposal;
      changed.expires_at_utc_ns = artifact.expires_at_ns + 1;
      auto longer_permission = permission;
      longer_permission.expires_at_utc_ns = artifact.expires_at_ns + 2;
      RejectBinding(registry,
                    proof,
                    changed,
                    longer_permission,
                    "order lifetime beyond registry release is rejected");
    }
    {
      auto changed_permission = permission;
      changed_permission.expires_at_utc_ns = proposal.expires_at_utc_ns - 1;
      RejectBinding(registry,
                    proof,
                    proposal,
                    changed_permission,
                    "order lifetime beyond route permission is rejected");
    }
    Check(!registry.VerifyOrderBinding(
              proof, proposal, permission, "OTHER_KEY", "2026-06-01", &error),
          "provider instrument substitution is rejected");
    Check(!registry.VerifyOrderBinding(
              proof, proposal, permission, "TEST_KEY", "2026-06-02", &error),
          "market-date substitution is rejected");
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: authenticated-registry test exception: " << error.what()
              << "\n";
  }
  std::cout << "authenticated_registry_checks=" << checks
            << " failures=" << failures << "\n";
  return failures == 0 ? 0 : 1;
}
