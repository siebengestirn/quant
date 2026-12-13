#ifndef NIRNAY_ADMISSION_HPP_
#define NIRNAY_ADMISSION_HPP_

#include "authenticated_registry.hpp"
#include "risk_authority.hpp"
#include "route_authority.hpp"

#include <cstdint>
#include <string>

namespace nirnay {

class SignedOrderAdmissionVerifier final : public OrderAdmissionVerifier {
 public:
  SignedOrderAdmissionVerifier(SignedArtifact route_artifact,
                               ArtifactVerificationContext route_context,
                               SignedArtifact registry_artifact,
                               ArtifactVerificationContext registry_context,
                               ArtifactVerificationContext risk_context);

  bool Verify(const RoutePermission& permission,
              int64_t now_utc_ns,
              std::string* error) const override;

  bool VerifyAdmission(const RoutePermission& permission,
                       const RiskAuthorization& authorization,
                       const OrderProposal& proposal,
                       int64_t now_utc_ns,
                       std::string* error) const override;

  bool AuthorizeAccountSnapshot(const AccountAdmissionState& state,
                                const RoutePermission& permission,
                                const RiskAuthorization& authorization,
                                const OrderProposal& proposal,
                                AccountSnapshotUpdate* update,
                                std::string* error) const override;

 private:
  SignedRouteAuthorizationVerifier route_verifier_;
  SignedArtifact registry_artifact_;
  ArtifactVerificationContext registry_context_;
  ArtifactVerificationContext risk_context_;
};

}

#endif
