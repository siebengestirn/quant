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

TrustedSnapshot ReadTrustedSnapshot(const quant::Json& document,
                                    std::optional<uint64_t> previous_epoch);

std::string TrustedSnapshotDocumentDigest(const quant::Json& document);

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

}

#endif
