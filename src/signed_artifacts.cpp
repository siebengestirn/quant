#include "signed_artifacts.hpp"

#include <openssl/evp.h>

#include <algorithm>
#include <cctype>
#include <stdexcept>
#include <string_view>
#include <utility>
#include <vector>

namespace nirnay {
namespace {

using quant::Json;

[[noreturn]] void Fail(const std::string& reason) {
  throw std::runtime_error(reason);
}

void TypeArgument(uint8_t major, uint64_t value, std::string* out) {
  const uint8_t initial = static_cast<uint8_t>(major << 5);
  if (value < 24) {
    out->push_back(static_cast<char>(initial | value));
  } else if (value <= 0xff) {
    out->push_back(static_cast<char>(initial | 24));
    out->push_back(static_cast<char>(value));
  } else if (value <= 0xffff) {
    out->push_back(static_cast<char>(initial | 25));
    out->push_back(static_cast<char>(value >> 8));
    out->push_back(static_cast<char>(value));
  } else if (value <= 0xffffffffULL) {
    out->push_back(static_cast<char>(initial | 26));
    for (int shift = 24; shift >= 0; shift -= 8)
      out->push_back(static_cast<char>(value >> shift));
  } else {
    out->push_back(static_cast<char>(initial | 27));
    for (int shift = 56; shift >= 0; shift -= 8)
      out->push_back(static_cast<char>(value >> shift));
  }
}

void Bytes(std::string_view value, std::string* out) {
  TypeArgument(2, value.size(), out);
  out->append(value);
}

void Text(std::string_view value, std::string* out) {
  TypeArgument(3, value.size(), out);
  out->append(value);
}

void Encode(const Json& value, std::string* out);

void EncodeObject(const Json::Object& object, std::string* out) {
  std::vector<std::pair<std::string, const Json*>> fields;
  fields.reserve(object.size());
  for (const auto& [key, value] : object)
    fields.emplace_back(key, &value);
  std::sort(
      fields.begin(), fields.end(), [](const auto& left, const auto& right) {
        if (left.first.size() != right.first.size())
          return left.first.size() < right.first.size();
        return left.first < right.first;
      });
  TypeArgument(5, fields.size(), out);
  for (const auto& [key, value] : fields) {
    Text(key, out);
    Encode(*value, out);
  }
}

void Encode(const Json& value, std::string* out) {
  switch (value.type()) {
    case Json::Type::kNull:
      out->push_back(static_cast<char>(0xf6));
      return;
    case Json::Type::kBool:
      out->push_back(static_cast<char>(value.as_bool() ? 0xf5 : 0xf4));
      return;
    case Json::Type::kInteger: {
      const int64_t number = value.as_int();
      if (number >= 0)
        TypeArgument(0, static_cast<uint64_t>(number), out);
      else
        TypeArgument(1, static_cast<uint64_t>(-1 - number), out);
      return;
    }
    case Json::Type::kUInteger: {
      uint64_t number = 0;
      if (!value.as_uinteger(&number))
        Fail("invalid unsigned integer in signed artefact");
      TypeArgument(0, number, out);
      return;
    }
    case Json::Type::kString:
      Text(value.as_string(), out);
      return;
    case Json::Type::kArray: {
      const auto& array = value.array();
      TypeArgument(4, array.size(), out);
      for (const auto& item : array)
        Encode(item, out);
      return;
    }
    case Json::Type::kObject:
      EncodeObject(value.object(), out);
      return;
    case Json::Type::kNumber:
      Fail("non-integral JSON numbers are not valid in signed artefacts");
  }
}

std::string ProtectedHeader() {
  std::string out;
  TypeArgument(5, 1, &out);
  TypeArgument(0, 1, &out);
  TypeArgument(1, 7, &out);
  return out;
}

bool LowerHex(const std::string& value, size_t size) {
  return value.size() == size &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
         });
}

std::vector<uint8_t> FromHex(const std::string& value) {
  if (value.size() % 2 != 0)
    Fail("hex value has odd length");
  std::vector<uint8_t> out;
  out.reserve(value.size() / 2);
  for (size_t i = 0; i < value.size(); i += 2) {
    const auto nibble = [](char c) -> int {
      if (c >= '0' && c <= '9')
        return c - '0';
      if (c >= 'a' && c <= 'f')
        return c - 'a' + 10;
      if (c >= 'A' && c <= 'F')
        return c - 'A' + 10;
      return -1;
    };
    const int high = nibble(value[i]);
    const int low = nibble(value[i + 1]);
    if (high < 0 || low < 0)
      Fail("hex value is invalid");
    out.push_back(static_cast<uint8_t>((high << 4) | low));
  }
  return out;
}

std::string HexEncode(std::string_view value) {
  static constexpr char kHex[] = "0123456789abcdef";
  std::string encoded;
  encoded.reserve(value.size() * 2);
  for (const unsigned char byte : value) {
    encoded.push_back(kHex[(byte >> 4) & 0xf]);
    encoded.push_back(kHex[byte & 0xf]);
  }
  return encoded;
}

void ValidateText(const std::string& value, const char* field) {
  if (value.empty() || value.size() > 256 ||
      !std::all_of(value.begin(), value.end(), [](unsigned char c) {
        return c >= 0x21 && c <= 0x7e;
      }))
    Fail(std::string("invalid signed-artefact text field: ") + field);
}

bool VerifyEd25519(const std::string& public_key_hex,
                   const std::string& signature_hex,
                   const std::string& message) {
  const auto public_key = FromHex(public_key_hex);
  const auto signature = FromHex(signature_hex);
  if (public_key.size() != 32 || signature.size() != 64)
    Fail("Ed25519 key or signature length is invalid");
  EVP_PKEY* raw_key = EVP_PKEY_new_raw_public_key(
      EVP_PKEY_ED25519, nullptr, public_key.data(), public_key.size());
  if (raw_key == nullptr)
    return false;
  EVP_MD_CTX* context = EVP_MD_CTX_new();
  if (context == nullptr) {
    EVP_PKEY_free(raw_key);
    return false;
  }
  bool valid = false;
  if (EVP_DigestVerifyInit(context, nullptr, nullptr, nullptr, raw_key) == 1) {
    valid =
        EVP_DigestVerify(context,
                         signature.data(),
                         signature.size(),
                         reinterpret_cast<const unsigned char*>(message.data()),
                         message.size()) == 1;
  }
  EVP_MD_CTX_free(context);
  EVP_PKEY_free(raw_key);
  return valid;
}

}

std::string ArtifactTypeName(ArtifactType type) {
  switch (type) {
    case ArtifactType::kRoutePermission:
      return "ROUTE_PERMISSION";
    case ArtifactType::kInstrumentRegistryRelease:
      return "INSTRUMENT_REGISTRY_RELEASE";
    case ArtifactType::kRiskAuthorization:
      return "RISK_AUTHORIZATION";
    case ArtifactType::kRuntimeDeployment:
      return "RUNTIME_DEPLOYMENT";
    case ArtifactType::kBrokerAccountSnapshot:
      return "BROKER_ACCOUNT_SNAPSHOT";
  }
  Fail("unknown signed-artefact type");
}

quant::Json::Object SignedArtifactJson(const SignedArtifact& artifact) {
  return {
      {"artifact_type", Json::String(ArtifactTypeName(artifact.type))},
      {"schema_version", Json::UInteger(artifact.schema_version)},
      {"issuer", Json::String(artifact.issuer)},
      {"key_id", Json::String(artifact.key_id)},
      {"audience", Json::String(artifact.audience)},
      {"issued_at_ns", Json::Integer(artifact.issued_at_ns)},
      {"not_before_ns", Json::Integer(artifact.not_before_ns)},
      {"expires_at_ns", Json::Integer(artifact.expires_at_ns)},
      {"nonce_hex", Json::String(HexEncode(artifact.nonce))},
      {"policy_revision", Json::String(artifact.policy_revision)},
      {"revocation_epoch", Json::UInteger(artifact.revocation_epoch)},
      {"payload", Json::ObjectValue(artifact.payload)},
      {"signature_hex", Json::String(artifact.signature_hex)},
  };
}

bool ParseSignedArtifact(const quant::Json& document,
                         SignedArtifact* out,
                         std::string* error) {
  if (out == nullptr) {
    if (error != nullptr)
      *error = "signed artifact output is required";
    return false;
  }
  try {
    static const std::set<std::string> keys = {"artifact_type",
                                               "schema_version",
                                               "issuer",
                                               "key_id",
                                               "audience",
                                               "issued_at_ns",
                                               "not_before_ns",
                                               "expires_at_ns",
                                               "nonce_hex",
                                               "policy_revision",
                                               "revocation_epoch",
                                               "payload",
                                               "signature_hex"};
    if (document.type() != Json::Type::kObject ||
        document.object().size() != keys.size())
      Fail("stored signed artifact is incomplete or has extras");
    for (const auto& [key, value] : document.object())
      if (!keys.contains(key))
        Fail("unknown stored signed artifact field");
    const auto& object = document.object();
    const auto text = [&](const char* key) {
      const auto found = object.find(key);
      if (found == object.end() || found->second.type() != Json::Type::kString)
        Fail(std::string("stored signed artifact string is invalid: ") + key);
      return found->second.as_string();
    };
    const auto integer = [&](const char* key) {
      const auto found = object.find(key);
      int64_t result = 0;
      if (found == object.end() || !found->second.as_integer(&result))
        Fail(std::string("stored signed artifact integer is invalid: ") + key);
      return result;
    };
    SignedArtifact candidate;
    const std::string type = text("artifact_type");
    if (type == "ROUTE_PERMISSION")
      candidate.type = ArtifactType::kRoutePermission;
    else if (type == "INSTRUMENT_REGISTRY_RELEASE")
      candidate.type = ArtifactType::kInstrumentRegistryRelease;
    else if (type == "RISK_AUTHORIZATION")
      candidate.type = ArtifactType::kRiskAuthorization;
    else if (type == "RUNTIME_DEPLOYMENT")
      candidate.type = ArtifactType::kRuntimeDeployment;
    else if (type == "BROKER_ACCOUNT_SNAPSHOT")
      candidate.type = ArtifactType::kBrokerAccountSnapshot;
    else
      Fail("stored signed artifact type is unsupported");
    const int64_t schema = integer("schema_version");
    if (schema != 1)
      Fail("stored signed artifact schema is unsupported");
    candidate.schema_version = static_cast<uint64_t>(schema);
    candidate.issuer = text("issuer");
    candidate.key_id = text("key_id");
    candidate.audience = text("audience");
    candidate.policy_revision = text("policy_revision");
    ValidateText(candidate.issuer, "issuer");
    ValidateText(candidate.key_id, "key_id");
    ValidateText(candidate.audience, "audience");
    ValidateText(candidate.policy_revision, "policy_revision");
    candidate.issued_at_ns = integer("issued_at_ns");
    candidate.not_before_ns = integer("not_before_ns");
    candidate.expires_at_ns = integer("expires_at_ns");
    if (candidate.issued_at_ns <= 0 ||
        candidate.not_before_ns < candidate.issued_at_ns ||
        candidate.expires_at_ns <= candidate.not_before_ns)
      Fail("stored signed artifact validity is invalid");
    const int64_t epoch = integer("revocation_epoch");
    if (epoch < 0)
      Fail("stored signed artifact revocation epoch is negative");
    candidate.revocation_epoch = static_cast<uint64_t>(epoch);
    const std::string nonce = text("nonce_hex");
    if (!LowerHex(nonce, 32))
      Fail("stored signed artifact nonce encoding is invalid");
    const auto nonce_bytes = FromHex(nonce);
    candidate.nonce.assign(nonce_bytes.begin(), nonce_bytes.end());
    candidate.signature_hex = text("signature_hex");
    if (!LowerHex(candidate.signature_hex, 128))
      Fail("stored signed artifact signature encoding is invalid");
    const auto payload = object.find("payload");
    if (payload == object.end() ||
        payload->second.type() != Json::Type::kObject)
      Fail("stored signed artifact payload must be an object");
    candidate.payload = payload->second.object();
    *out = std::move(candidate);
    return true;
  } catch (const std::exception& exception) {
    if (error != nullptr)
      *error = exception.what();
    return false;
  }
}

void EncodeArtifactObject(const Json::Object& object,
                          const std::string& nonce,
                          std::string* out) {
  std::vector<std::pair<std::string, const Json*>> fields;
  fields.reserve(object.size());
  for (const auto& [key, value] : object)
    fields.emplace_back(key, &value);
  std::sort(
      fields.begin(), fields.end(), [](const auto& left, const auto& right) {
        if (left.first.size() != right.first.size())
          return left.first.size() < right.first.size();
        return left.first < right.first;
      });
  TypeArgument(5, fields.size(), out);
  for (const auto& [key, value] : fields) {
    Text(key, out);
    if (key == "nonce")
      Bytes(nonce, out);
    else
      Encode(*value, out);
  }
}

std::string CanonicalArtifactPayloadCbor(const SignedArtifact& artifact) {
  Json::Object envelope{
      {"artifact_type", Json::String(ArtifactTypeName(artifact.type))},
      {"schema_version", Json::UInteger(artifact.schema_version)},
      {"issuer", Json::String(artifact.issuer)},
      {"key_id", Json::String(artifact.key_id)},
      {"audience", Json::String(artifact.audience)},
      {"issued_at_ns", Json::Integer(artifact.issued_at_ns)},
      {"not_before_ns", Json::Integer(artifact.not_before_ns)},
      {"expires_at_ns", Json::Integer(artifact.expires_at_ns)},
      {"nonce", Json::String(artifact.nonce)},
      {"policy_revision", Json::String(artifact.policy_revision)},
      {"revocation_epoch", Json::UInteger(artifact.revocation_epoch)},
      {"payload", Json::ObjectValue(artifact.payload)},
  };
  std::string encoded;
  EncodeArtifactObject(envelope, artifact.nonce, &encoded);
  return encoded;
}

std::string CoseSign1SigningPayload(const SignedArtifact& artifact) {
  const std::string protected_bytes = ProtectedHeader();
  const std::string payload = CanonicalArtifactPayloadCbor(artifact);
  std::string out;
  TypeArgument(4, 4, &out);
  Text("Signature1", &out);
  Bytes(protected_bytes, &out);
  Bytes("", &out);
  Bytes(payload, &out);
  return out;
}

std::string RiskAuthorizationReplayScope(const SignedArtifact& artifact) {
  if (artifact.type != ArtifactType::kRiskAuthorization ||
      artifact.nonce.size() != 16)
    Fail("risk replay scope requires a valid risk artifact nonce");
  return ArtifactTypeName(artifact.type) + "|" + artifact.issuer + "|" +
         artifact.audience + "|" + HexEncode(artifact.nonce);
}

std::string CoseSign1TaggedBytes(const SignedArtifact& artifact) {
  const auto signature_bytes = FromHex(artifact.signature_hex);
  const std::string signature(signature_bytes.begin(), signature_bytes.end());
  std::string out;
  out.push_back(static_cast<char>(0xd2));
  TypeArgument(4, 4, &out);
  Bytes(ProtectedHeader(), &out);
  out.push_back(static_cast<char>(0xa0));
  Bytes(CanonicalArtifactPayloadCbor(artifact), &out);
  Bytes(signature, &out);
  return out;
}

bool VerifySignedArtifact(const SignedArtifact& artifact,
                          const ArtifactVerificationContext& context,
                          std::string* error) {
  try {
    if (artifact.schema_version != 1)
      Fail("unsupported signed-artefact schema");
    if (artifact.type != context.expected_type)
      Fail("signed artefact type mismatch");
    ValidateText(artifact.issuer, "issuer");
    ValidateText(artifact.key_id, "key_id");
    ValidateText(artifact.audience, "audience");
    if (artifact.nonce.size() != 16)
      Fail("signed artefact nonce must be 16 bytes");
    ValidateText(artifact.policy_revision, "policy_revision");
    if (artifact.issuer != context.expected_issuer)
      Fail("signed artefact issuer is not expected by this verifier");
    if (artifact.policy_revision != context.expected_policy_revision)
      Fail("signed artefact policy revision mismatch");
    if (!context.expected_payload_sha256.empty() &&
        quant::Sha256Hex(CanonicalArtifactPayloadCbor(artifact)) !=
            context.expected_payload_sha256)
      Fail("signed artefact payload digest mismatch");
    if (artifact.issued_at_ns <= 0 || artifact.not_before_ns <= 0 ||
        artifact.not_before_ns < artifact.issued_at_ns ||
        artifact.expires_at_ns <= artifact.not_before_ns)
      Fail("signed-artefact validity interval is invalid");
    if (context.max_validity_ns != 0 &&
        static_cast<uint64_t>(artifact.expires_at_ns - artifact.not_before_ns) >
            context.max_validity_ns)
      Fail("signed artefact validity exceeds policy maximum");
    if (context.now_utc_ns < artifact.not_before_ns)
      Fail("signed artefact is not yet valid");
    if (context.now_utc_ns >= artifact.expires_at_ns)
      Fail("signed artefact is expired");
    if (context.now_utc_ns < artifact.issued_at_ns)
      Fail("signed artefact issue time is in the future");
    if (artifact.audience != context.expected_audience)
      Fail("signed artefact audience mismatch");
    if (artifact.revocation_epoch != context.current_revocation_epoch)
      Fail("revocation snapshot epoch mismatch");
    if (artifact.type == ArtifactType::kRiskAuthorization &&
        context.consumed_nonces.contains(
            RiskAuthorizationReplayScope(artifact)))
      Fail("risk authorization nonce was already consumed");
    auto key =
        context.trusted_keys.find(artifact.issuer + "|" + artifact.key_id);
    if (key == context.trusted_keys.end())
      key = context.trusted_keys.find(artifact.key_id);
    if (key == context.trusted_keys.end())
      Fail("unknown signing key");
    if (key->second.issuer != artifact.issuer)
      Fail("signed artefact issuer mismatch");
    if (key->second.purpose != ArtifactTypeName(artifact.type))
      Fail("signing key purpose mismatch");
    if (!key->second.audiences.contains(artifact.audience))
      Fail("signing key is not permitted for this audience");
    if (key->second.revoked_at_epoch != 0 &&
        key->second.revoked_at_epoch <= context.current_revocation_epoch)
      Fail("signing key is revoked");
    if (!LowerHex(key->second.public_key_hex, 64) ||
        !LowerHex(artifact.signature_hex, 128))
      Fail("artefact key or signature encoding is invalid");
    if (!VerifyEd25519(key->second.public_key_hex,
                       artifact.signature_hex,
                       CoseSign1SigningPayload(artifact)))
      Fail("Ed25519 signature verification failed");
    return true;
  } catch (const std::exception& exception) {
    if (error != nullptr)
      *error = exception.what();
    return false;
  }
}

}
