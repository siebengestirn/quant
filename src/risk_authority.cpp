#include "risk_authority.hpp"

#include <algorithm>
#include <set>
#include <stdexcept>

namespace nirnay {
namespace {

using quant::Json;

[[noreturn]] void Fail(const std::string& reason) {
  throw std::runtime_error(reason);
}

bool Reject(std::string* error, const std::string& reason) {
  if (error != nullptr)
    *error = reason;
  return false;
}

bool Token(const std::string& value) {
  return !value.empty() && value.size() <= 256 &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return c >= 0x21 && c <= 0x7e;
         });
}

bool LowerHex64(const std::string& value) {
  return value.size() == 64 &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
         });
}

std::string Text(const Json::Object& object, const char* key) {
  const auto found = object.find(key);
  if (found == object.end() || found->second.type() != Json::Type::kString)
    Fail(std::string("signed risk string is invalid: ") + key);
  const std::string result = found->second.as_string();
  if (!Token(result))
    Fail(std::string("signed risk text is invalid: ") + key);
  return result;
}

int64_t Integer(const Json::Object& object, const char* key) {
  const auto found = object.find(key);
  int64_t result = 0;
  if (found == object.end() || !found->second.as_integer(&result))
    Fail(std::string("signed risk integer is invalid: ") + key);
  return result;
}

const Json::Object& Object(const Json::Object& object, const char* key) {
  const auto found = object.find(key);
  if (found == object.end() || found->second.type() != Json::Type::kObject)
    Fail(std::string("signed risk object is invalid: ") + key);
  return found->second.object();
}

}  // namespace

bool VerifySignedRiskAuthorization(const RiskAuthorization& authorization,
                                   const OrderProposal& proposal,
                                   const RoutePermission& permission,
                                   const ArtifactVerificationContext& context,
                                   int64_t now_utc_ns,
                                   std::string* error) {
  try {
    const SignedArtifact& artifact = authorization.signed_artifact;
    ArtifactVerificationContext timed = context;
    timed.now_utc_ns = now_utc_ns;
    if (!VerifySignedArtifact(artifact, timed, error))
      return false;
    static const std::set<std::string> keys = {
        "authorization_id",
        "proposal_sha256",
        "route_permission_sha256",
        "risk_policy_version",
        "account_snapshot",
        "exposure_policy",
        "market_data_watermark",
        "authorization_expires_at_utc_ns",
        "exposure_decision_sha256",
        "reservation_cash_paise",
        "reservation_sell_quantity"};
    if (artifact.payload.size() != keys.size())
      Fail("signed risk payload is incomplete or has extras");
    for (const auto& [key, value] : artifact.payload)
      if (keys.count(key) == 0)
        Fail("unknown signed risk payload field");
    const std::string authorization_id =
        Text(artifact.payload, "authorization_id");
    const std::string proposal_sha = Text(artifact.payload, "proposal_sha256");
    const std::string route_sha =
        Text(artifact.payload, "route_permission_sha256");
    const std::string policy_version =
        Text(artifact.payload, "risk_policy_version");
    const std::string watermark =
        Text(artifact.payload, "market_data_watermark");
    const std::string expected_decision =
        Text(artifact.payload, "exposure_decision_sha256");
    if (!LowerHex64(proposal_sha) || !LowerHex64(route_sha) ||
        !LowerHex64(expected_decision))
      Fail("signed risk digest encoding is invalid");
    if (authorization_id != authorization.authorization_id ||
        policy_version != authorization.risk_policy_version ||
        policy_version != artifact.policy_revision ||
        watermark != authorization.market_data_watermark)
      Fail("signed risk identity or policy does not match authorization");
    if (proposal_sha != authorization.proposal_sha256 ||
        proposal_sha != OrderProposalDigest(proposal) ||
        route_sha != authorization.route_permission_sha256 ||
        route_sha != RoutePermissionDigest(permission))
      Fail("signed risk does not bind the exact proposal and route");
    const int64_t authorization_expiry =
        Integer(artifact.payload, "authorization_expires_at_utc_ns");
    if (authorization_expiry != authorization.expires_at_utc_ns ||
        authorization_expiry <= now_utc_ns ||
        authorization_expiry > artifact.expires_at_ns ||
        proposal.expires_at_utc_ns > authorization_expiry)
      Fail("signed risk authorization lifetime is invalid");
    AccountExposureSnapshot snapshot;
    if (!ParseAccountExposureSnapshot(
            Json::ObjectValue(Object(artifact.payload, "account_snapshot")),
            &snapshot,
            error))
      return false;
    CumulativeExposurePolicy policy;
    if (!ParseCumulativeExposurePolicy(
            Json::ObjectValue(Object(artifact.payload, "exposure_policy")),
            &policy,
            error))
      return false;
    if (snapshot.snapshot_version != authorization.account_snapshot_version ||
        policy.policy_version != authorization.risk_policy_version)
      Fail("signed risk snapshot or policy version mismatch");
    const ExposureDecision decision = EvaluateCumulativeExposure(
        snapshot, policy, proposal, permission, now_utc_ns);
    if (decision.decision_sha256 != expected_decision)
      Fail("signed risk exposure decision mismatch");
    if (Integer(artifact.payload, "reservation_cash_paise") !=
            decision.reservation_cash_paise ||
        Integer(artifact.payload, "reservation_sell_quantity") !=
            decision.reservation_sell_quantity ||
        authorization.reservation_cash_paise !=
            decision.reservation_cash_paise ||
        authorization.reservation_sell_quantity !=
            decision.reservation_sell_quantity)
      Fail("signed risk reservation does not match cumulative exposure");
    return true;
  } catch (const std::exception& exception) {
    return Reject(error, exception.what());
  }
}

}  // namespace nirnay
