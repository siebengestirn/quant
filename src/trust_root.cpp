#include "trust_root.hpp"

#include <algorithm>
#include <stdexcept>

namespace nirnay {
namespace {

using quant::Json;

[[noreturn]] void Fail(const std::string& reason) {
  throw std::runtime_error(reason);
}

std::string Text(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  return value == nullptr ? "" : value->as_string();
}

uint64_t Integer(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  uint64_t result = 0;
  if (value == nullptr || !value->as_uinteger(&result))
    Fail(std::string("missing unsigned integer: ") + key);
  return result;
}

bool LowerHex64(const std::string& value) {
  return value.size() == 64 &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
         });
}

void ValidateText(const std::string& value, const char* field) {
  if (value.empty() || value.size() > 256 ||
      !std::all_of(value.begin(), value.end(), [](unsigned char c) {
        return c >= 0x21 && c <= 0x7e;
      }))
    Fail(std::string("invalid trust snapshot text field: ") + field);
}

ArtifactType Purpose(const std::string& value) {
  if (value == "ROUTE_PERMISSION")
    return ArtifactType::kRoutePermission;
  if (value == "INSTRUMENT_REGISTRY_RELEASE")
    return ArtifactType::kInstrumentRegistryRelease;
  if (value == "RISK_AUTHORIZATION")
    return ArtifactType::kRiskAuthorization;
  if (value == "RUNTIME_DEPLOYMENT")
    return ArtifactType::kRuntimeDeployment;
  if (value == "BROKER_ACCOUNT_SNAPSHOT")
    return ArtifactType::kBrokerAccountSnapshot;
  Fail("unsupported trusted-key purpose");
}

std::string SnapshotDigest(const Json& document) {
  Json::Object copy = document.object();
  copy.erase("snapshot_digest");
  return quant::Sha256Hex(Json::ObjectValue(copy).Dump());
}

}

TrustedSnapshot ReadTrustedSnapshot(const quant::Json& document,
                                    std::optional<uint64_t> previous_epoch) {
  static const std::set<std::string> allowed_top = {
      "schema_version", "epoch", "keys", "snapshot_digest"};
  if (document.type() != Json::Type::kObject)
    Fail("trust snapshot must be an object");
  for (const auto& [key, value] : document.object())
    if (!allowed_top.contains(key))
      Fail("unknown trust snapshot field");
  if (Integer(document, "schema_version") != 1)
    Fail("unsupported trust snapshot schema");
  if (Text(document, "snapshot_digest") != SnapshotDigest(document))
    Fail("trust snapshot digest mismatch");
  TrustedSnapshot snapshot;
  snapshot.epoch = Integer(document, "epoch");
  if (snapshot.epoch == 0)
    Fail("trust snapshot epoch must be positive");
  if (previous_epoch.has_value() && snapshot.epoch <= *previous_epoch)
    Fail("trust snapshot epoch rollback");
  const Json* keys = document.Find("keys");
  if (keys == nullptr || keys->type() != Json::Type::kArray)
    Fail("trust snapshot keys must be an array");
  for (const auto& key : keys->array()) {
    static const std::set<std::string> allowed = {"issuer",
                                                  "key_id",
                                                  "public_key_hex",
                                                  "purpose",
                                                  "audiences",
                                                  "revoked_at_epoch"};
    if (key.type() != Json::Type::kObject)
      Fail("trusted key must be an object");
    for (const auto& [name, value] : key.object())
      if (!allowed.contains(name))
        Fail("unknown trusted key field");
    const std::string issuer = Text(key, "issuer");
    const std::string key_id = Text(key, "key_id");
    const std::string public_key = Text(key, "public_key_hex");
    const std::string purpose = Text(key, "purpose");
    ValidateText(issuer, "issuer");
    ValidateText(key_id, "key_id");
    ValidateText(purpose, "purpose");
    if (!LowerHex64(public_key))
      Fail("trusted public key encoding is invalid");
    TrustedArtifactKey trusted;
    trusted.issuer = issuer;
    trusted.purpose = purpose;
    trusted.public_key_hex = public_key;
    trusted.audiences = [&]() {
      const Json* audiences = key.Find("audiences");
      if (audiences == nullptr || audiences->type() != Json::Type::kArray ||
          audiences->array().empty())
        Fail("trusted key audiences must be nonempty");
      std::set<std::string> result;
      for (const auto& audience : audiences->array()) {
        ValidateText(audience.as_string(), "audience");
        if (!result.insert(audience.as_string()).second)
          Fail("duplicate trusted-key audience");
      }
      return result;
    }();
    trusted.revoked_at_epoch = Integer(key, "revoked_at_epoch");
    std::string selector = issuer;
    selector += '|';
    selector += key_id;
    if (!snapshot.keys.emplace(selector, std::move(trusted)).second)
      Fail("duplicate trusted key selector");

    (void)Purpose(purpose);
  }
  return snapshot;
}

std::string TrustedSnapshotDocumentDigest(const quant::Json& document) {
  if (document.type() != Json::Type::kObject) {
    Fail("trust snapshot must be an object");
  }
  return SnapshotDigest(document);
}

ArtifactVerificationContext TrustVerificationContext(
    const TrustedSnapshot& snapshot,
    ArtifactType expected_type,
    const std::string& expected_issuer,
    const std::string& expected_audience,
    const std::string& expected_policy_revision,
    int64_t now_utc_ns,
    uint64_t max_validity_ns,
    const std::string& expected_payload_sha256,
    const std::set<std::string>& consumed_nonces) {
  ArtifactVerificationContext context;
  context.trusted_keys = snapshot.keys;
  context.expected_type = expected_type;
  context.expected_issuer = expected_issuer;
  context.expected_audience = expected_audience;
  context.expected_policy_revision = expected_policy_revision;
  context.max_validity_ns = max_validity_ns;
  context.current_revocation_epoch = snapshot.epoch;
  context.now_utc_ns = now_utc_ns;
  context.expected_payload_sha256 = expected_payload_sha256;
  context.consumed_nonces = consumed_nonces;
  return context;
}

}
