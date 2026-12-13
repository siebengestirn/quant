#ifndef NIRNAY_ROUTE_AUTHORITY_HPP_
#define NIRNAY_ROUTE_AUTHORITY_HPP_

#include "execution.hpp"
#include "signed_artifacts.hpp"

#include <string>

namespace nirnay {

// Verifies and decodes the exact signed route payload. No network, broker,
// compliance or production-key loading is performed by this offline boundary.
bool ReadSignedRoutePermission(const SignedArtifact& artifact,
                               const ArtifactVerificationContext& context,
                               int64_t now_utc_ns,
                               RoutePermission* out,
                               std::string* error);

// Adapter for the existing execution-store boundary. The signed artifact and
// trust context are fixed at construction; callers cannot select another key
// or substitute a different permission without changing its digest.
class SignedRouteAuthorizationVerifier final
    : public RouteAuthorizationVerifier {
 public:
  SignedRouteAuthorizationVerifier(SignedArtifact artifact,
                                   ArtifactVerificationContext context);

  bool Verify(const RoutePermission& permission,
              int64_t now_utc_ns,
              std::string* error) const override;

  // Adds the exact proposal restrictions that the legacy verifier interface
  // cannot express, including strategy-artifact and order-lifetime binding.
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

}  // namespace nirnay

#endif  // NIRNAY_ROUTE_AUTHORITY_HPP_
