#include "trust_root.hpp"

#include <fstream>
#include <iostream>
#include <stdexcept>

namespace {

using nirnay::ArtifactType;
using nirnay::SignedArtifact;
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
  if (found == fields.end())
    throw std::runtime_error(std::string("missing integer: ") + key);
  int64_t result = 0;
  if (!found->second.as_integer(&result))
    throw std::runtime_error(std::string("missing integer: ") + key);
  return result;
}

uint64_t UInteger(const Json& object, const char* key) {
  const int64_t result = Integer(object, key);
  if (result < 0)
    throw std::runtime_error(std::string("negative unsigned integer: ") + key);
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

SignedArtifact RouteArtifact(
    const std::string& name = "valid_route_permission") {
  const Json document = Load("tests/fixtures/signed-artifacts/vectors-v1.json");
  const Json* selected = nullptr;
  for (const auto& candidate : document.Find("vectors")->array()) {
    if (candidate.Find("name")->as_string() == name) {
      selected = candidate.Find("artifact");
      break;
    }
  }
  if (selected == nullptr)
    throw std::runtime_error("missing route vector: " + name);
  const Json& value = *selected;
  SignedArtifact artifact;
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

std::string PayloadDigest(const std::string& name = "valid_route_permission") {
  const Json document = Load("tests/fixtures/signed-artifacts/vectors-v1.json");
  for (const auto& candidate : document.Find("vectors")->array()) {
    if (candidate.Find("name")->as_string() == name)
      return Text(*candidate.Find("context"), "expected_payload_sha256");
  }
  throw std::runtime_error("missing payload digest for vector: " + name);
}

}  // namespace

int main() {
  try {
    const auto artifact = RouteArtifact();
    const auto rotated_artifact = RouteArtifact("rotated_route_permission");
    const Json vectors_document =
        Load("tests/fixtures/signed-artifacts/vectors-v1.json");
    const auto now =
        Integer(*vectors_document.Find("vectors")->array()[0].Find("context"),
                "now_utc_ns");
    const auto snapshot = nirnay::ReadTrustedSnapshot(
        Load("tests/fixtures/trust-root/snapshot-v5.json"), std::nullopt);
    const auto context =
        nirnay::TrustVerificationContext(snapshot,
                                         ArtifactType::kRoutePermission,
                                         "nirnay-test-operations-authority",
                                         "nirnay-execution-test",
                                         "route-policy-test-v1",
                                         now,
                                         300000000000000000ULL,
                                         PayloadDigest());
    std::string error;
    Check(nirnay::VerifySignedArtifact(artifact, context, &error),
          "valid trust snapshot and route artefact verify");
    const auto rotated = nirnay::ReadTrustedSnapshot(
        Load("tests/fixtures/trust-root/snapshot-v6.json"), snapshot.epoch);
    const auto rotated_context = nirnay::TrustVerificationContext(
        rotated,
        ArtifactType::kRoutePermission,
        "nirnay-test-operations-authority",
        "nirnay-execution-test",
        "route-policy-test-v1",
        now,
        300000000000000000ULL,
        PayloadDigest("rotated_route_permission"));
    Check(
        nirnay::VerifySignedArtifact(rotated_artifact, rotated_context, &error),
        "trust snapshot rotation advances epoch without changing verification");
    const auto revoked = nirnay::ReadTrustedSnapshot(
        Load("tests/fixtures/trust-root/snapshot-v7-revoked.json"),
        rotated.epoch);
    const auto revoked_context =
        nirnay::TrustVerificationContext(revoked,
                                         ArtifactType::kRoutePermission,
                                         "nirnay-test-operations-authority",
                                         "nirnay-execution-test",
                                         "route-policy-test-v1",
                                         now,
                                         300000000000000000ULL,
                                         PayloadDigest());
    Check(!nirnay::VerifySignedArtifact(artifact, revoked_context, &error),
          "revoked signing key is rejected");
    bool rollback = false;
    try {
      (void)nirnay::ReadTrustedSnapshot(
          Load("tests/fixtures/trust-root/snapshot-v5.json"), 5);
    } catch (const std::exception&) {
      rollback = true;
    }
    Check(rollback, "trust snapshot epoch rollback is rejected");
    bool duplicate = false;
    try {
      (void)nirnay::ReadTrustedSnapshot(
          Load("tests/fixtures/trust-root/snapshot-duplicate-key.json"),
          std::nullopt);
    } catch (const std::exception&) {
      duplicate = true;
    }
    Check(duplicate, "duplicate key selector is rejected");
    bool unknown = false;
    try {
      (void)nirnay::ReadTrustedSnapshot(
          Load("tests/fixtures/trust-root/snapshot-unknown-field.json"),
          std::nullopt);
    } catch (const std::exception&) {
      unknown = true;
    }
    Check(unknown, "unknown snapshot field is rejected");
    std::string text;
    {
      std::ifstream input("tests/fixtures/trust-root/snapshot-v5.json");
      text.assign(std::istreambuf_iterator<char>(input),
                  std::istreambuf_iterator<char>());
    }
    const auto original_digest = Text(
        Load("tests/fixtures/trust-root/snapshot-v5.json"), "snapshot_digest");
    text.replace(text.find(original_digest),
                 original_digest.size(),
                 std::string(64, '0'));
    Json bad_digest;
    std::string parse_error;
    if (!Json::Parse(text, &bad_digest, &parse_error))
      throw std::runtime_error("bad-digest fixture parse failed");
    bool digest_rejected = false;
    try {
      (void)nirnay::ReadTrustedSnapshot(bad_digest, std::nullopt);
    } catch (const std::exception&) {
      digest_rejected = true;
    }
    Check(digest_rejected, "snapshot digest substitution is rejected");
    const auto wrong_audience_context =
        nirnay::TrustVerificationContext(snapshot,
                                         ArtifactType::kRoutePermission,
                                         "nirnay-test-operations-authority",
                                         "other-audience",
                                         "route-policy-test-v1",
                                         now,
                                         300000000000000000ULL,
                                         PayloadDigest());
    Check(
        !nirnay::VerifySignedArtifact(artifact, wrong_audience_context, &error),
        "key audience restriction is enforced");
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: trust-root test exception: " << error.what() << "\n";
  }
  std::cout << "trust_root_checks=" << checks << " failures=" << failures
            << "\n";
  return failures == 0 ? 0 : 1;
}
