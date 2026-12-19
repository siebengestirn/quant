#ifndef NIRNAY_SIGNED_ARTIFACTS_HPP_
#define NIRNAY_SIGNED_ARTIFACTS_HPP_

#include "quant.hpp"

#include <cstdint>
#include <map>
#include <set>
#include <string>

namespace nirnay {

enum class ArtifactType {
  kRoutePermission,
  kInstrumentRegistryRelease,
  kRiskAuthorization,
  kRuntimeDeployment,
  kBrokerAccountSnapshot,
};

struct SignedArtifact {
  ArtifactType type = ArtifactType::kRoutePermission;
  uint64_t schema_version = 1;
  std::string issuer;
  std::string key_id;
  std::string audience;
  int64_t issued_at_ns = 0;
  int64_t not_before_ns = 0;
  int64_t expires_at_ns = 0;
  std::string nonce;
  std::string policy_revision;
  uint64_t revocation_epoch = 0;
  quant::Json::Object payload;
  std::string signature_hex;
};

struct TrustedArtifactKey {
  std::string public_key_hex;
  std::string issuer;
  std::string purpose;
  std::set<std::string> audiences;
  uint64_t revoked_at_epoch = 0;
};

struct ArtifactVerificationContext {
  std::map<std::string, TrustedArtifactKey> trusted_keys;
  ArtifactType expected_type = ArtifactType::kRoutePermission;
  std::string expected_issuer;
  std::string expected_audience;
  std::string expected_policy_revision;
  std::string expected_payload_sha256;
  uint64_t max_validity_ns = 0;
  uint64_t current_revocation_epoch = 0;
  int64_t now_utc_ns = 0;

  std::set<std::string> consumed_nonces;
};

std::string ArtifactTypeName(ArtifactType type);
quant::Json::Object SignedArtifactJson(const SignedArtifact& artifact);
bool ParseSignedArtifact(const quant::Json& document,
                         SignedArtifact* out,
                         std::string* error);
std::string CanonicalArtifactPayloadCbor(const SignedArtifact& artifact);
std::string CoseSign1SigningPayload(const SignedArtifact& artifact);
std::string CoseSign1TaggedBytes(const SignedArtifact& artifact);

std::string RiskAuthorizationReplayScope(const SignedArtifact& artifact);
bool VerifySignedArtifact(const SignedArtifact& artifact,
                          const ArtifactVerificationContext& context,
                          std::string* error);

}

#endif
