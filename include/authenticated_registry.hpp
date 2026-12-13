#ifndef NIRNAY_AUTHENTICATED_REGISTRY_HPP_
#define NIRNAY_AUTHENTICATED_REGISTRY_HPP_

#include "execution.hpp"
#include "quant/instrument_identity.hpp"
#include "signed_artifacts.hpp"

#include <cstdint>
#include <string>

namespace nirnay {

// A registry release is authenticated once at an explicit trust-context time.
// The revision is private so callers cannot substitute unsigned records after
// verification. This class does not load production trust roots or authorize a
// broker route by itself.
class AuthenticatedInstrumentRegistry {
 public:
  static bool VerifyRelease(const SignedArtifact& artifact,
                            const ArtifactVerificationContext& context,
                            AuthenticatedInstrumentRegistry* out,
                            std::string* error);

  // Resolution knowledge time must be inside the signed release validity and
  // no later than the time at which the release was authenticated.
  bool Resolve(const std::string& provider,
               const std::string& provider_instrument_id,
               const std::string& market_date,
               int64_t known_at_utc_ns,
               quant::ResolutionProof* out,
               std::string* error) const;

  // Recomputes the proof from the authenticated revision and binds it to the
  // exact order and route. instrument_resolution_proof_sha256 is the existing
  // canonical identity_resolution_digest, not a caller-selected proof digest.
  bool VerifyOrderBinding(const quant::ResolutionProof& proof,
                          const OrderProposal& proposal,
                          const RoutePermission& permission,
                          const std::string& provider_instrument_id,
                          const std::string& market_date,
                          std::string* error) const;

  const std::string& registry_revision_digest() const {
    return revision_.registry_revision_digest;
  }
  const std::string& release_payload_sha256() const {
    return release_payload_sha256_;
  }
  int64_t verified_at_utc_ns() const {
    return verified_at_utc_ns_;
  }

 private:
  quant::RegistryRevision revision_;
  std::string release_payload_sha256_;
  int64_t release_not_before_utc_ns_ = 0;
  int64_t release_expires_at_utc_ns_ = 0;
  int64_t verified_at_utc_ns_ = 0;
};

}  // namespace nirnay

#endif  // NIRNAY_AUTHENTICATED_REGISTRY_HPP_
