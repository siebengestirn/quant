#ifndef NIRNAY_TRUST_ROOT_HPP_
#define NIRNAY_TRUST_ROOT_HPP_

#include "signed_artifacts.hpp"

#include <cstdint>
#include <optional>

namespace nirnay {

struct TrustedSnapshot {
  uint64_t epoch = 0;
  std::map<std::string, TrustedArtifactKey> keys;
};

// Structural and digest validation only. Production trust-root authentication,
// distribution and key custody are separate, explicitly open requirements.
TrustedSnapshot ReadTrustedSnapshot(const quant::Json& document,
                                    std::optional<uint64_t> previous_epoch);

ArtifactVerificationContext TrustVerificationContext(
    const TrustedSnapshot& snapshot,
    ArtifactType expected_type,
    const std::string& expected_issuer,
    const std::string& expected_audience,
    const std::string& expected_policy_revision,
    int64_t now_utc_ns,
    uint64_t max_validity_ns,
    const std::string& expected_payload_sha256 = "",
    const std::set<std::string>& consumed_nonces = {});

}  // namespace nirnay

#endif  // NIRNAY_TRUST_ROOT_HPP_
