#include "route_authority.hpp"

#include <algorithm>
#include <set>
#include <stdexcept>
#include <utility>
#include <vector>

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
    Fail(std::string("missing string: ") + key);
  const std::string result = found->second.as_string();
  if (!Token(result))
    Fail(std::string("invalid route text field: ") + key);
  return result;
}

int64_t Integer(const Json::Object& object, const char* key) {
  const auto found = object.find(key);
  int64_t result = 0;
  if (found == object.end() || !found->second.as_integer(&result))
    Fail(std::string("missing integer: ") + key);
  return result;
}

uint64_t UInteger(const Json::Object& object, const char* key) {
  const int64_t result = Integer(object, key);
  if (result < 0)
    Fail(std::string("negative unsigned integer: ") + key);
  return static_cast<uint64_t>(result);
}

std::vector<std::string> StringArray(const Json::Object& object,
                                     const char* key) {
  const auto found = object.find(key);
  if (found == object.end() || found->second.type() != Json::Type::kArray)
    Fail(std::string("missing string array: ") + key);
  std::vector<std::string> result;
  for (const auto& value : found->second.array()) {
    if (value.type() != Json::Type::kString || !Token(value.as_string()))
      Fail(std::string("invalid route array member: ") + key);
    result.push_back(value.as_string());
  }
  if (result.empty() || !std::is_sorted(result.begin(), result.end()) ||
      std::adjacent_find(result.begin(), result.end()) != result.end())
    Fail(std::string("route array must be sorted and unique: ") + key);
  return result;
}

std::set<std::string> StringSet(const Json::Object& object, const char* key) {
  const auto values = StringArray(object, key);
  return {values.begin(), values.end()};
}

RoutePermission Parse(const Json::Object& payload) {
  static const std::set<std::string> allowed = {"legal_entity",
                                                "account_id",
                                                "broker",
                                                "venue",
                                                "segment",
                                                "product",
                                                "algorithm_id",
                                                "data_rights_id",
                                                "approval_id",
                                                "approval_bundle_sha256",
                                                "trusted_root_revision",
                                                "status",
                                                "approvers",
                                                "instrument_scope",
                                                "order_types",
                                                "time_in_force",
                                                "max_notional_paise",
                                                "valid_from_utc_ns",
                                                "expires_at_utc_ns",
                                                "fencing_epoch"};
  if (payload.size() != allowed.size())
    Fail("signed route payload is incomplete or has extras");
  for (const auto& [key, value] : payload)
    if (allowed.count(key) == 0)
      Fail("unknown signed route payload field");
  RoutePermission permission;
  permission.legal_entity = Text(payload, "legal_entity");
  permission.account_id = Text(payload, "account_id");
  permission.broker = Text(payload, "broker");
  permission.venue = Text(payload, "venue");
  permission.segment = Text(payload, "segment");
  permission.product = Text(payload, "product");
  permission.algorithm_id = Text(payload, "algorithm_id");
  permission.data_rights_id = Text(payload, "data_rights_id");
  permission.approval_id = Text(payload, "approval_id");
  permission.approval_bundle_sha256 = Text(payload, "approval_bundle_sha256");
  permission.trusted_root_revision = Text(payload, "trusted_root_revision");
  permission.status = Text(payload, "status");
  permission.approvers = StringArray(payload, "approvers");
  permission.instrument_scope = StringSet(payload, "instrument_scope");
  permission.order_types = StringSet(payload, "order_types");
  permission.time_in_force = StringSet(payload, "time_in_force");
  permission.max_notional_paise = Integer(payload, "max_notional_paise");
  permission.valid_from_utc_ns = Integer(payload, "valid_from_utc_ns");
  permission.expires_at_utc_ns = Integer(payload, "expires_at_utc_ns");
  permission.fencing_epoch = UInteger(payload, "fencing_epoch");
  return permission;
}

void Validate(const SignedArtifact& artifact,
              const ArtifactVerificationContext& context,
              const RoutePermission& permission,
              int64_t now_utc_ns) {
  if (permission.broker != "upstox" && permission.broker != "zerodha")
    Fail("provider has no execution role");
  if (permission.status != "LIVE_AUTHORISED" ||
      permission.approvers.size() < 2 || permission.approvers.size() > 8)
    Fail("signed route is not independently approved");
  if (!LowerHex64(permission.algorithm_id) ||
      !LowerHex64(permission.approval_bundle_sha256))
    Fail("signed route algorithm or approval digest is invalid");
  if (permission.trusted_root_revision !=
      std::to_string(context.current_revocation_epoch))
    Fail("signed route trust-root revision mismatch");
  if ((permission.product != "D" && permission.product != "I") ||
      permission.max_notional_paise <= 0 || permission.fencing_epoch == 0)
    Fail("signed route product, limit or fencing epoch is invalid");
  for (const auto& value : permission.order_types)
    if (value != "LIMIT" && value != "MARKET")
      Fail("unsupported signed order type");
  for (const auto& value : permission.time_in_force)
    if (value != "DAY" && value != "IOC")
      Fail("unsupported signed time in force");
  if (permission.valid_from_utc_ns < artifact.not_before_ns ||
      permission.valid_from_utc_ns < artifact.issued_at_ns ||
      permission.expires_at_utc_ns <= permission.valid_from_utc_ns ||
      permission.expires_at_utc_ns > artifact.expires_at_ns)
    Fail("route validity is outside the signed artifact envelope");
  if (now_utc_ns < permission.valid_from_utc_ns ||
      now_utc_ns >= permission.expires_at_utc_ns)
    Fail("signed route permission is not currently valid");
}

}  // namespace

bool ReadSignedRoutePermission(const SignedArtifact& artifact,
                               const ArtifactVerificationContext& context,
                               int64_t now_utc_ns,
                               RoutePermission* out,
                               std::string* error) {
  if (out == nullptr)
    return Reject(error, "signed route output is required");
  try {
    ArtifactVerificationContext timed = context;
    timed.now_utc_ns = now_utc_ns;
    if (!VerifySignedArtifact(artifact, timed, error))
      return false;
    RoutePermission candidate = Parse(artifact.payload);
    Validate(artifact, context, candidate, now_utc_ns);
    *out = std::move(candidate);
    return true;
  } catch (const std::exception& exception) {
    if (error != nullptr)
      *error = exception.what();
    return false;
  }
}

SignedRouteAuthorizationVerifier::SignedRouteAuthorizationVerifier(
    SignedArtifact artifact, ArtifactVerificationContext context)
    : artifact_(std::move(artifact)), context_(std::move(context)) {
}

bool SignedRouteAuthorizationVerifier::Verify(const RoutePermission& permission,
                                              int64_t now_utc_ns,
                                              std::string* error) const {
  try {
    RoutePermission signed_permission;
    if (!ReadSignedRoutePermission(
            artifact_, context_, now_utc_ns, &signed_permission, error))
      return false;
    if (RoutePermissionDigest(signed_permission) !=
        RoutePermissionDigest(permission))
      return Reject(error, "route permission does not match signed payload");
    return true;
  } catch (const std::exception& exception) {
    if (error != nullptr)
      *error = exception.what();
    return false;
  }
}

bool SignedRouteAuthorizationVerifier::VerifyForProposal(
    const RoutePermission& permission,
    const OrderProposal& proposal,
    int64_t now_utc_ns,
    std::string* error) const {
  try {
    if (!Verify(permission, now_utc_ns, error))
      return false;
    ValidateOrderProposal(proposal, now_utc_ns);
    if (permission.algorithm_id != proposal.strategy_artifact_sha256)
      Fail("order strategy artifact is outside signed route authority");
    if (permission.instrument_scope.count(proposal.canonical_instrument_id) ==
            0 ||
        permission.order_types.count(proposal.order_type) == 0 ||
        permission.time_in_force.count(proposal.time_in_force) == 0 ||
        permission.product != proposal.product)
      Fail("order proposal is outside signed route scope");
    if (permission.max_notional_paise < proposal.max_notional_paise)
      Fail("order notional limit exceeds signed route authority");
    if (proposal.order_type == "LIMIT" &&
        proposal.limit_price_paise >
            proposal.max_notional_paise / proposal.quantity)
      Fail("limit order notional exceeds its declared bound");
    if (proposal.created_at_utc_ns < permission.valid_from_utc_ns ||
        proposal.expires_at_utc_ns > permission.expires_at_utc_ns)
      Fail("order lifetime exceeds signed route validity");
    return true;
  } catch (const std::exception& exception) {
    if (error != nullptr)
      *error = exception.what();
    return false;
  }
}

}  // namespace nirnay
