#include "signed_artifacts.hpp"

#include <fstream>
#include <iostream>
#include <stdexcept>

namespace {

using nirnay::ArtifactType;
using nirnay::ArtifactVerificationContext;
using nirnay::SignedArtifact;
using nirnay::TrustedArtifactKey;
using quant::Json;

int checks = 0;
int failures = 0;

void Check(bool condition, const std::string& message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

std::string Text(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  return value == nullptr ? "" : value->as_string();
}

int64_t Integer(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  int64_t result = 0;
  if (value == nullptr || !value->as_integer(&result))
    throw std::runtime_error(std::string("missing integer: ") + key);
  return result;
}

uint64_t UInteger(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  uint64_t result = 0;
  if (value == nullptr || !value->as_uinteger(&result))
    throw std::runtime_error(std::string("missing unsigned integer: ") + key);
  return result;
}

ArtifactType Type(const std::string& name) {
  if (name == "ROUTE_PERMISSION")
    return ArtifactType::kRoutePermission;
  if (name == "INSTRUMENT_REGISTRY_RELEASE")
    return ArtifactType::kInstrumentRegistryRelease;
  if (name == "RISK_AUTHORIZATION")
    return ArtifactType::kRiskAuthorization;
  throw std::runtime_error("unknown artefact type in vector");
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

SignedArtifact ReadArtifact(const Json& value) {
  SignedArtifact artifact;
  artifact.type = Type(Text(value, "artifact_type"));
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

ArtifactVerificationContext ReadContext(const Json& value) {
  ArtifactVerificationContext context;
  for (const auto& [id, key] : value.Find("trusted_keys")->object()) {
    TrustedArtifactKey trusted;
    trusted.public_key_hex = Text(key, "public_key_hex");
    trusted.issuer = Text(key, "issuer");
    trusted.purpose = Text(key, "purpose");
    for (const auto& audience : key.Find("audiences")->array())
      trusted.audiences.insert(audience.as_string());
    trusted.revoked_at_epoch = UInteger(key, "revoked_at_epoch");
    context.trusted_keys.emplace(id, trusted);
  }
  context.expected_type = Type(Text(value, "expected_type"));
  context.expected_issuer = Text(value, "expected_issuer");
  context.expected_audience = Text(value, "expected_audience");
  context.expected_policy_revision = Text(value, "expected_policy_revision");
  context.expected_payload_sha256 = Text(value, "expected_payload_sha256");
  context.max_validity_ns = UInteger(value, "max_validity_ns");
  context.current_revocation_epoch =
      UInteger(value, "current_revocation_epoch");
  context.now_utc_ns = Integer(value, "now_utc_ns");
  for (const auto& nonce : value.Find("consumed_nonces")->array())
    context.consumed_nonces.insert(nonce.as_string());
  return context;
}

std::string Hex(const std::string& bytes) {
  static const char* digits = "0123456789abcdef";
  std::string out;
  out.reserve(bytes.size() * 2);
  for (unsigned char c : bytes) {
    out.push_back(digits[c >> 4]);
    out.push_back(digits[c & 15]);
  }
  return out;
}

}  // namespace

int main() {
  try {
    std::ifstream input("tests/fixtures/signed-artifacts/vectors-v1.json");
    Json document;
    std::string error;
    if (!Json::Parse(std::string(std::istreambuf_iterator<char>(input),
                                 std::istreambuf_iterator<char>()),
                     &document,
                     &error))
      throw std::runtime_error("cannot parse signed-artefact vectors: " +
                               error);
    for (const auto& vector : document.Find("vectors")->array()) {
      const std::string name = Text(vector, "name");
      const auto artifact = ReadArtifact(*vector.Find("artifact"));
      const auto context = ReadContext(*vector.Find("context"));
      const bool expected = vector.Find("expected")->as_bool();
      std::string verification_error;
      const bool actual =
          nirnay::VerifySignedArtifact(artifact, context, &verification_error);
      Check(actual == expected,
            name + " expected=" + (expected ? "VERIFY" : "REJECT") +
                (actual ? " VERIFY" : " REJECT") +
                " error=" + verification_error);
      Check(Hex(nirnay::CanonicalArtifactPayloadCbor(artifact)) ==
                Text(vector, "payload_cbor_hex"),
            name + " canonical payload bytes match independent vector");
      Check(Hex(nirnay::CoseSign1SigningPayload(artifact)) ==
                Text(vector, "signing_payload_hex"),
            name + " COSE signing bytes match independent vector");
      Check(Hex(nirnay::CoseSign1TaggedBytes(artifact)) ==
                Text(vector, "tagged_cose_sign1_hex"),
            name + " tagged COSE object matches independent vector");
    }
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: signed-artefact test exception: " << error.what()
              << "\n";
  }
  std::cout << "signed_artifact_checks=" << checks << " failures=" << failures
            << "\n";
  return failures == 0 ? 0 : 1;
}
