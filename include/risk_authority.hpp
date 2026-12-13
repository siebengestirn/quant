#ifndef NIRNAY_RISK_AUTHORITY_HPP_
#define NIRNAY_RISK_AUTHORITY_HPP_

#include "exposure.hpp"
#include "signed_artifacts.hpp"

#include <cstdint>
#include <string>

namespace nirnay {

// Verifies the persisted signed artifact and recomputes cumulative exposure
// against the exact proposal and route. A structure-only RiskAuthorization is
// never accepted as authority by this boundary.
bool VerifySignedRiskAuthorization(const RiskAuthorization& authorization,
                                   const OrderProposal& proposal,
                                   const RoutePermission& permission,
                                   const ArtifactVerificationContext& context,
                                   int64_t now_utc_ns,
                                   std::string* error);

}  // namespace nirnay

#endif  // NIRNAY_RISK_AUTHORITY_HPP_
