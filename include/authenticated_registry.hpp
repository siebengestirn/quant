#ifndef NIRNAY_AUTHENTICATED_REGISTRY_HPP_
#define NIRNAY_AUTHENTICATED_REGISTRY_HPP_

#include "execution.hpp"
#include "quant/instrument_identity.hpp"
#include "signed_artifacts.hpp"

#include <cstdint>
#include <string>

namespace nirnay {

class AuthenticatedInstrumentRegistry {
 public:
  static bool VerifyRelease(const SignedArtifact& artifact,
                            const ArtifactVerificationContext& context,
                            AuthenticatedInstrumentRegistry* out,
                            std::string* error);

  bool Resolve(const std::string& provider,
               const std::string& provider_instrument_id,
               const std::string& market_date,
               int64_t known_at_utc_ns,
               quant::ResolutionProof* out,
               std::string* error) const;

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

}

#endif
