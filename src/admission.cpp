#include "admission.hpp"

#include <map>
#include <stdexcept>
#include <utility>

namespace nirnay {
namespace {

bool Reject(std::string* error, const std::string& reason) {
  if (error != nullptr)
    *error = reason;
  return false;
}

}  // namespace

SignedOrderAdmissionVerifier::SignedOrderAdmissionVerifier(
    SignedArtifact route_artifact,
    ArtifactVerificationContext route_context,
    SignedArtifact registry_artifact,
    ArtifactVerificationContext registry_context,
    ArtifactVerificationContext risk_context)
    : route_verifier_(std::move(route_artifact), std::move(route_context)),
      registry_artifact_(std::move(registry_artifact)),
      registry_context_(std::move(registry_context)),
      risk_context_(std::move(risk_context)) {
  if (route_verifier_.revocation_epoch() !=
          registry_context_.current_revocation_epoch ||
      route_verifier_.revocation_epoch() !=
          risk_context_.current_revocation_epoch ||
      route_verifier_.expected_audience() !=
          registry_context_.expected_audience ||
      route_verifier_.expected_audience() != risk_context_.expected_audience)
    throw std::invalid_argument(
        "route, registry and risk admission trust contexts disagree");
}

bool SignedOrderAdmissionVerifier::Verify(const RoutePermission& permission,
                                          int64_t now_utc_ns,
                                          std::string* error) const {
  return route_verifier_.Verify(permission, now_utc_ns, error);
}

bool SignedOrderAdmissionVerifier::VerifyAdmission(
    const RoutePermission& permission,
    const RiskAuthorization& authorization,
    const OrderProposal& proposal,
    int64_t now_utc_ns,
    std::string* error) const {
  try {
    if (!route_verifier_.VerifyForProposal(
            permission, proposal, now_utc_ns, error))
      return false;
    ArtifactVerificationContext timed = registry_context_;
    timed.now_utc_ns = now_utc_ns;
    AuthenticatedInstrumentRegistry registry;
    if (!AuthenticatedInstrumentRegistry::VerifyRelease(
            registry_artifact_, timed, &registry, error))
      return false;
    if (!registry.VerifyOrderBinding(proposal.instrument_resolution_proof,
                                     proposal,
                                     permission,
                                     proposal.provider_instrument_id,
                                     proposal.market_date,
                                     error))
      return false;
    if (!VerifySignedRiskAuthorization(authorization,
                                       proposal,
                                       permission,
                                       risk_context_,
                                       now_utc_ns,
                                       error))
      return false;
    return true;
  } catch (const std::exception& exception) {
    return Reject(error, exception.what());
  }
}

bool SignedOrderAdmissionVerifier::AuthorizeAccountSnapshot(
    const AccountAdmissionState& state,
    const RoutePermission& permission,
    const RiskAuthorization& authorization,
    const OrderProposal& proposal,
    AccountSnapshotUpdate* update,
    std::string* error) const {
  try {
    if (update == nullptr)
      return Reject(error, "account snapshot update is required");
    const auto snapshot_json =
        authorization.signed_artifact.payload.find("account_snapshot");
    if (snapshot_json == authorization.signed_artifact.payload.end() ||
        snapshot_json->second.type() != quant::Json::Type::kObject)
      return Reject(error, "signed account snapshot is missing");
    AccountExposureSnapshot snapshot;
    if (!ParseAccountExposureSnapshot(snapshot_json->second, &snapshot, error))
      return false;
    if (snapshot.legal_entity != permission.legal_entity ||
        snapshot.account_id != permission.account_id ||
        snapshot.broker != permission.broker ||
        snapshot.snapshot_version != authorization.account_snapshot_version)
      return Reject(error,
                    "signed account snapshot ownership or version mismatch");
    const std::string snapshot_digest = AccountExposureSnapshotDigest(snapshot);
    if (state.has_snapshot &&
        (snapshot.captured_at_utc_ns <= state.latest_captured_at_utc_ns ||
         (snapshot.snapshot_version == state.latest_snapshot_version &&
          snapshot_digest != state.latest_snapshot_sha256)))
      return Reject(
          error, "account snapshot is stale or conflicts at the same version");
    std::map<std::string, const WorkingExposureOrder*> working;
    for (const auto& order : snapshot.working_orders) {
      if (!working.emplace(order.order_id, &order).second)
        return Reject(error,
                      "duplicate working order in signed account census");
    }
    for (const auto& active : state.active_orders) {
      const auto found = working.find(active.proposal.proposal_id);
      if (found == working.end())
        return Reject(error,
                      "active database order is missing from signed census");
      const WorkingExposureOrder& order = *found->second;
      const std::string expected_status =
          active.status == "UNKNOWN" ? "UNKNOWN" : "WORKING";
      if (active.filled_quantity < 0 ||
          active.filled_quantity >= active.proposal.quantity)
        return Reject(error, "active database fill quantity is invalid");
      const int64_t remaining =
          active.proposal.quantity - active.filled_quantity;
      // For BUY, max_notional_paise is the remaining all-in cash hold. For
      // SELL it remains the declared order bound; quantity is the actual hold.
      const int64_t expected_cash = active.proposal.side == "BUY"
                                        ? active.remaining_cash_paise
                                        : active.proposal.max_notional_paise;
      const int64_t expected_sell =
          active.proposal.side == "SELL" ? remaining : 0;
      if (active.remaining_cash_paise < 0 ||
          active.remaining_sell_quantity < 0 ||
          active.remaining_sell_quantity != expected_sell ||
          order.canonical_instrument_id !=
              active.proposal.canonical_instrument_id ||
          order.strategy_artifact_sha256 !=
              active.proposal.strategy_artifact_sha256 ||
          order.side != active.proposal.side ||
          order.remaining_quantity != remaining ||
          order.max_notional_paise != expected_cash ||
          order.status != expected_status)
        return Reject(error,
                      "active database order disagrees with signed census");
    }
    // The new proposal must not already be represented as another working
    // order.
    if (working.count(proposal.proposal_id) != 0)
      return Reject(error,
                    "new proposal is duplicated in signed working census");
    update->snapshot_version = snapshot.snapshot_version;
    update->snapshot_sha256 = snapshot_digest;
    update->captured_at_utc_ns = snapshot.captured_at_utc_ns;
    return true;
  } catch (const std::exception& exception) {
    return Reject(error, exception.what());
  }
}

}  // namespace nirnay
