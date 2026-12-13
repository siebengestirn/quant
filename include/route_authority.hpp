#ifndef NIRNAY_ROUTE_AUTHORITY_HPP_
#define NIRNAY_ROUTE_AUTHORITY_HPP_

#include "execution.hpp"
#include "signed_artifacts.hpp"

#include <string>

namespace nirnay {

bool ReadSignedRoutePermission(const SignedArtifact& artifact,
                               const ArtifactVerificationContext& context,
                               int64_t now_utc_ns,
                               RoutePermission* out,
                               std::string* error);

class SignedRouteAuthorizationVerifier final
    : public RouteAuthorizationVerifier {
 public:
  SignedRouteAuthorizationVerifier(SignedArtifact artifact,
                                   ArtifactVerificationContext context);

  bool Verify(const RoutePermission& permission,
              int64_t now_utc_ns,
              std::string* error) const override;

  bool VerifyForProposal(const RoutePermission& permission,
                         const OrderProposal& proposal,
                         int64_t now_utc_ns,
                         std::string* error) const;

  uint64_t revocation_epoch() const {
    return context_.current_revocation_epoch;
  }
  const std::string& expected_audience() const {
    return context_.expected_audience;
  }

 private:
  SignedArtifact artifact_;
  ArtifactVerificationContext context_;
};

}

#endif
