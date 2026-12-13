#ifndef NIRNAY_RISK_AUTHORITY_HPP_
#define NIRNAY_RISK_AUTHORITY_HPP_

#include "exposure.hpp"
#include "signed_artifacts.hpp"

#include <cstdint>
#include <string>

namespace nirnay {

bool VerifySignedRiskAuthorization(const RiskAuthorization& authorization,
                                   const OrderProposal& proposal,
                                   const RoutePermission& permission,
                                   const ArtifactVerificationContext& context,
                                   int64_t now_utc_ns,
                                   std::string* error);

}

#endif
