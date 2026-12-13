#include "exposure.hpp"

#include <fstream>
#include <functional>
#include <iostream>
#include <limits>
#include <stdexcept>

namespace {

using nirnay::AccountExposureSnapshot;
using nirnay::AccountPosition;
using nirnay::CumulativeExposurePolicy;
using nirnay::OrderProposal;
using nirnay::RoutePermission;
using nirnay::WorkingExposureOrder;
using quant::Json;

constexpr int64_t kNow = 1750000000000000000LL;
int checks = 0;
int failures = 0;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

std::string Text(const Json& object, const char* key) {
  return object.object().at(key).as_string();
}

int64_t Integer(const Json& object, const char* key) {
  int64_t result = 0;
  if (!object.object().at(key).as_integer(&result))
    throw std::runtime_error(std::string("missing fixture integer: ") + key);
  return result;
}

Json Load(const std::string& path) {
  std::ifstream input(path);
  Json document;
  std::string error;
  if (!Json::Parse(std::string(std::istreambuf_iterator<char>(input),
                               std::istreambuf_iterator<char>()),
                   &document,
                   &error))
    throw std::runtime_error("cannot parse " + path + ": " + error);
  return document;
}

AccountExposureSnapshot Snapshot() {
  AccountExposureSnapshot snapshot;
  snapshot.legal_entity = "test-legal-entity";
  snapshot.account_id = "test-account";
  snapshot.broker = "upstox";
  snapshot.snapshot_version = "account-snapshot-test-v1";
  snapshot.source_evidence_sha256 = std::string(64, 'e');
  snapshot.reconciled_at_utc_ns = kNow - 1;
  snapshot.captured_at_utc_ns = kNow;
  snapshot.expires_at_utc_ns = kNow + 10000000000LL;
  snapshot.available_cash_paise = 50000;
  snapshot.complete_position_census = true;
  snapshot.complete_order_census = true;
  snapshot.positions = {
      {"NSE-CASH-A", std::string(64, 'a'), 10, 1000, kNow - 100},
      {"NSE-CASH-B", std::string(64, 'b'), 5, 2000, kNow - 100},
  };
  snapshot.working_orders = {
      {"working-1",
       "NSE-CASH-A",
       std::string(64, 'a'),
       "BUY",
       "WORKING",
       1,
       5000},
      {"working-2",
       "NSE-CASH-B",
       std::string(64, 'a'),
       "BUY",
       "UNKNOWN",
       1,
       3000},
      {"working-3",
       "NSE-CASH-A",
       std::string(64, 'a'),
       "SELL",
       "UNKNOWN",
       2,
       2000},
  };
  return snapshot;
}

CumulativeExposurePolicy Policy() {
  return {"exposure-policy-test-v1", 40000, 30000, 25000, 10000, 1000, 1000};
}

OrderProposal Proposal() {
  OrderProposal proposal;
  proposal.proposal_id = "exposure-test-proposal";
  proposal.client_order_id = "exposure-test-1";
  proposal.strategy_artifact_sha256 = std::string(64, 'a');
  proposal.canonical_instrument_id = "NSE-CASH-A";
  proposal.listing_id = "NSE-CASH-A-LISTING";
  proposal.contract_revision = "v1";
  proposal.instrument_registry_revision = std::string(64, 'c');
  proposal.instrument_resolution_proof_sha256 = std::string(64, 'd');
  proposal.side = "BUY";
  proposal.order_type = "LIMIT";
  proposal.product = "D";
  proposal.time_in_force = "DAY";
  proposal.quantity = 2;
  proposal.limit_price_paise = 1500;
  proposal.max_notional_paise = 4000;
  proposal.created_at_utc_ns = kNow - 1;
  proposal.expires_at_utc_ns = kNow + 1000000000LL;
  proposal.provider_instrument_id = "TEST_KEY";
  proposal.market_date = "2026-06-01";
  proposal.instrument_resolution_proof.canonical_instrument_id =
      proposal.canonical_instrument_id;
  proposal.instrument_resolution_proof.exchange = "NSE";
  proposal.instrument_resolution_proof.segment = "NSE_EQ";
  proposal.instrument_resolution_proof.instrument_class = "CASH_EQUITY";
  proposal.instrument_resolution_proof.identity_contract_digest =
      std::string(64, '1');
  proposal.instrument_resolution_proof.identity_definition_digest =
      std::string(64, '2');
  proposal.instrument_resolution_proof.identity_resolution_digest =
      proposal.instrument_resolution_proof_sha256;
  proposal.instrument_resolution_proof.listing_id = proposal.listing_id;
  proposal.instrument_resolution_proof.listing_observation_digest =
      std::string(64, '3');
  proposal.instrument_resolution_proof.provider = "upstox";
  proposal.instrument_resolution_proof.provider_instrument_id = "TEST_KEY";
  proposal.instrument_resolution_proof.provider_mapping_observation_digest =
      std::string(64, '4');
  proposal.instrument_resolution_proof.registry_revision_digest =
      proposal.instrument_registry_revision;
  proposal.instrument_resolution_proof.market_date = proposal.market_date;
  proposal.instrument_resolution_proof.known_at_utc_ns =
      proposal.created_at_utc_ns;
  return proposal;
}

RoutePermission Permission() {
  RoutePermission permission;
  permission.legal_entity = "test-legal-entity";
  permission.account_id = "test-account";
  permission.broker = "upstox";
  permission.venue = "NSE";
  permission.segment = "NSE_EQ";
  permission.product = "D";
  permission.algorithm_id = std::string(64, 'a');
  permission.data_rights_id = "test-data-rights";
  permission.approval_id = "test-approval";
  permission.approval_bundle_sha256 = std::string(64, 'b');
  permission.trusted_root_revision = "5";
  permission.status = "LIVE_AUTHORISED";
  permission.approvers = {"test-approver-1", "test-approver-2"};
  permission.instrument_scope = {"NSE-CASH-A", "NSE-CASH-B"};
  permission.order_types = {"LIMIT"};
  permission.time_in_force = {"DAY"};
  permission.max_notional_paise = 10000;
  permission.valid_from_utc_ns = kNow - 1000;
  permission.expires_at_utc_ns = kNow + 10000000000LL;
  permission.fencing_epoch = 7;
  return permission;
}

nirnay::ExposureDecision Evaluate(const AccountExposureSnapshot& snapshot,
                                  const CumulativeExposurePolicy& policy,
                                  const OrderProposal& proposal,
                                  const RoutePermission& permission) {
  return nirnay::EvaluateCumulativeExposure(
      snapshot, policy, proposal, permission, kNow);
}

void Reject(const AccountExposureSnapshot& snapshot,
            const CumulativeExposurePolicy& policy,
            const OrderProposal& proposal,
            const RoutePermission& permission,
            const char* message) {
  bool rejected = false;
  try {
    (void)Evaluate(snapshot, policy, proposal, permission);
  } catch (const std::exception&) {
    rejected = true;
  }
  Check(rejected, message);
}

}  // namespace

int main() {
  try {
    const auto snapshot = Snapshot();
    const auto policy = Policy();
    const auto proposal = Proposal();
    const auto permission = Permission();
    std::string error;
    Check(nirnay::ValidateAccountExposureSnapshot(snapshot, kNow, &error),
          "complete reconciled account snapshot validates");
    const auto buy = Evaluate(snapshot, policy, proposal, permission);
    Check(buy.reservation_cash_paise == 4000 &&
              buy.reservation_sell_quantity == 0,
          "BUY reserves full declared cash bound");
    Check(buy.current_gross_notional_paise == 20000 &&
              buy.working_buy_notional_paise == 8000,
          "positions and working plus UNKNOWN BUY exposure accumulate");
    Check(buy.post_gross_notional_paise == 32000,
          "post-order account gross exposure is exact");
    Check(buy.post_strategy_notional_paise == 22000,
          "strategy concentration includes allocated positions and all working "
          "BUYs");
    Check(buy.post_instrument_notional_paise == 19000,
          "instrument concentration includes existing and reserved exposure");
    Check(buy.free_cash_before_paise == 42000 &&
              buy.free_cash_after_paise == 38000,
          "free cash subtracts working UNKNOWN and new reservations exactly "
          "once");
    Check(buy.account_snapshot_sha256.size() == 64 &&
              buy.decision_sha256.size() == 64,
          "snapshot and exposure decision digests are emitted");
    Check(Evaluate(snapshot, policy, proposal, permission).decision_sha256 ==
              buy.decision_sha256,
          "exposure decision is deterministic");
    auto exhausted = snapshot;
    exhausted.working_orders = {
        {"exhausted-buy",
         "NSE-CASH-A",
         std::string(64, 'a'),
         "BUY",
         "WORKING",
         2,
         0},
    };
    Check(nirnay::ValidateAccountExposureSnapshot(exhausted, kNow, &error),
          "zero-cash residual BUY is valid reconciliation evidence");
    Reject(exhausted,
           policy,
           proposal,
           permission,
           "cash-exhausted residual BUY blocks new account admission");
    const Json fixture = Load("contracts/fixtures/cumulative-exposure-v1.json");
    const Json& expected = *fixture.Find("expected");
    Check(buy.account_snapshot_sha256 ==
                  Text(expected, "account_snapshot_sha256") &&
              buy.policy_sha256 == Text(expected, "policy_sha256") &&
              buy.decision_sha256 == Text(expected, "decision_sha256"),
          "C++ snapshot and decision digests match independent Python bytes");
    Check(buy.current_gross_notional_paise ==
                  Integer(expected, "current_gross_notional_paise") &&
              buy.working_buy_notional_paise ==
                  Integer(expected, "working_buy_notional_paise") &&
              buy.post_gross_notional_paise ==
                  Integer(expected, "post_gross_notional_paise") &&
              buy.post_strategy_notional_paise ==
                  Integer(expected, "post_strategy_notional_paise") &&
              buy.post_instrument_notional_paise ==
                  Integer(expected, "post_instrument_notional_paise") &&
              buy.free_cash_before_paise ==
                  Integer(expected, "free_cash_before_paise") &&
              buy.free_cash_after_paise ==
                  Integer(expected, "free_cash_after_paise"),
          "C++ exposure arithmetic matches independent Python golden totals");
    auto changed_snapshot = snapshot;
    changed_snapshot.available_cash_paise++;
    Check(nirnay::AccountExposureSnapshotDigest(changed_snapshot) !=
              buy.account_snapshot_sha256,
          "snapshot digest binds exact account state");

    auto sell = proposal;
    sell.side = "SELL";
    sell.quantity = 3;
    sell.limit_price_paise = 1000;
    const auto sell_decision = Evaluate(snapshot, policy, sell, permission);
    Check(sell_decision.reservation_cash_paise == 0 &&
              sell_decision.reservation_sell_quantity == 3,
          "delivery SELL reserves quantity rather than cash");
    Check(sell_decision.post_gross_notional_paise == 28000 &&
              sell_decision.free_cash_after_paise == 42000,
          "risk-reducing SELL does not invent new gross or cash exposure");
    auto restrictive = policy;
    restrictive.max_gross_notional_paise = 1;
    Check(Evaluate(snapshot, restrictive, sell, permission)
                  .reservation_sell_quantity == 3,
          "risk-reducing SELL remains available above gross limit");
    Reject(snapshot,
           restrictive,
           proposal,
           permission,
           "BUY above cumulative gross limit is rejected");
    auto boundary = policy;
    boundary.max_gross_notional_paise = 32000;
    Check(Evaluate(snapshot, boundary, proposal, permission)
                  .post_gross_notional_paise == 32000,
          "gross limit accepts exact boundary");
    boundary.max_gross_notional_paise--;
    Reject(snapshot,
           boundary,
           proposal,
           permission,
           "gross limit rejects one paise above boundary");
    boundary = policy;
    boundary.max_strategy_notional_paise = 22000;
    Check(Evaluate(snapshot, boundary, proposal, permission)
                  .post_strategy_notional_paise == 22000,
          "strategy limit accepts exact boundary");
    boundary.max_strategy_notional_paise--;
    Reject(snapshot,
           boundary,
           proposal,
           permission,
           "strategy limit rejects one paise above boundary");
    boundary = policy;
    boundary.max_instrument_notional_paise = 19000;
    Check(Evaluate(snapshot, boundary, proposal, permission)
                  .post_instrument_notional_paise == 19000,
          "instrument limit accepts exact boundary");
    boundary.max_instrument_notional_paise--;
    Reject(snapshot,
           boundary,
           proposal,
           permission,
           "instrument limit rejects one paise above boundary");
    boundary = policy;
    boundary.min_free_cash_paise = 38000;
    Check(Evaluate(snapshot, boundary, proposal, permission)
                  .free_cash_after_paise == 38000,
          "minimum free cash accepts exact boundary");
    boundary.min_free_cash_paise++;
    Reject(snapshot,
           boundary,
           proposal,
           permission,
           "minimum free cash rejects one paise shortfall");

    auto without_unknown = snapshot;
    without_unknown.working_orders.erase(
        without_unknown.working_orders.begin() + 1);
    const auto unknown_removed =
        Evaluate(without_unknown, policy, proposal, permission);
    Check(unknown_removed.free_cash_before_paise == 45000 &&
              unknown_removed.post_gross_notional_paise == 29000,
          "UNKNOWN BUY reservation is proven to affect cash and gross");
    sell.quantity = 9;
    Reject(snapshot,
           policy,
           sell,
           permission,
           "UNKNOWN SELL reservation prevents an oversell");
    auto overreserved_cash = snapshot;
    overreserved_cash.available_cash_paise = 7000;
    Reject(overreserved_cash,
           policy,
           proposal,
           permission,
           "internally inconsistent working cash reservations fail closed");
    auto overreserved_sells = snapshot;
    overreserved_sells.working_orders[2].remaining_quantity = 11;
    Reject(overreserved_sells,
           policy,
           sell,
           permission,
           "internally inconsistent working SELL reservations fail closed");
    auto stale = snapshot;
    stale.positions[0].mark_observed_at_utc_ns = kNow - 1001;
    Reject(
        stale, policy, proposal, permission, "stale position mark is rejected");
    auto incomplete = snapshot;
    incomplete.complete_order_census = false;
    Reject(incomplete,
           policy,
           proposal,
           permission,
           "incomplete order census is rejected");
    incomplete = snapshot;
    incomplete.complete_position_census = false;
    Reject(incomplete,
           policy,
           proposal,
           permission,
           "incomplete position census is rejected");
    auto bad_provenance = snapshot;
    bad_provenance.source_evidence_sha256 = "not-a-digest";
    Reject(bad_provenance,
           policy,
           proposal,
           permission,
           "invalid source evidence digest is rejected");
    auto expired = snapshot;
    expired.expires_at_utc_ns = kNow;
    Reject(expired,
           policy,
           proposal,
           permission,
           "expired account snapshot is rejected");
    auto future = snapshot;
    future.captured_at_utc_ns = kNow + 1;
    future.reconciled_at_utc_ns = kNow;
    Reject(future,
           policy,
           proposal,
           permission,
           "future account snapshot is rejected");
    auto bad_reconciliation = snapshot;
    bad_reconciliation.reconciled_at_utc_ns = kNow + 1;
    Reject(bad_reconciliation,
           policy,
           proposal,
           permission,
           "reconciliation after capture is rejected");
    auto duplicate_position = snapshot;
    duplicate_position.positions.insert(
        duplicate_position.positions.begin() + 1,
        duplicate_position.positions[0]);
    Reject(duplicate_position,
           policy,
           proposal,
           permission,
           "duplicate strategy position allocation is rejected");
    auto unsorted_positions = snapshot;
    std::swap(unsorted_positions.positions[0], unsorted_positions.positions[1]);
    Reject(unsorted_positions,
           policy,
           proposal,
           permission,
           "unsorted position census is rejected");
    auto duplicate_order = snapshot;
    duplicate_order.working_orders[1].order_id =
        duplicate_order.working_orders[0].order_id;
    Reject(duplicate_order,
           policy,
           proposal,
           permission,
           "duplicate or unsorted working order identity is rejected");
    auto invalid_working = snapshot;
    invalid_working.working_orders[0].status = "FILLED";
    Reject(invalid_working,
           policy,
           proposal,
           permission,
           "filled order cannot remain in working census");

    auto market = proposal;
    market.order_type = "MARKET";
    market.limit_price_paise = 0;
    auto market_permission = permission;
    market_permission.order_types.insert("MARKET");
    Reject(snapshot,
           policy,
           market,
           market_permission,
           "MARKET order without qualified price-collar semantics is rejected");
    auto intraday = proposal;
    intraday.product = "I";
    auto intraday_permission = permission;
    intraday_permission.product = "I";
    Reject(snapshot,
           policy,
           intraday,
           intraday_permission,
           "intraday product without margin semantics is rejected");
    auto wrong_account = permission;
    wrong_account.account_id = "other-account";
    Reject(snapshot,
           policy,
           proposal,
           wrong_account,
           "route account substitution is rejected");
    auto wrong_algorithm = permission;
    wrong_algorithm.algorithm_id = std::string(64, 'b');
    Reject(snapshot,
           policy,
           proposal,
           wrong_algorithm,
           "route strategy substitution is rejected");
    auto historical_snapshot = snapshot;
    historical_snapshot.broker = "fyers";
    auto historical_permission = permission;
    historical_permission.broker = "fyers";
    Reject(historical_snapshot,
           policy,
           proposal,
           historical_permission,
           "FYERS account cannot acquire execution exposure authority");
    auto excessive_actual = proposal;
    excessive_actual.quantity = 4;
    Reject(snapshot,
           policy,
           excessive_actual,
           permission,
           "actual limit notional above declared maximum is rejected");
    auto excessive_policy = proposal;
    excessive_policy.max_notional_paise = policy.max_order_notional_paise + 1;
    Reject(snapshot,
           policy,
           excessive_policy,
           permission,
           "declared order maximum above policy is rejected");
    auto excessive_route = proposal;
    excessive_route.max_notional_paise = permission.max_notional_paise + 1;
    auto large_policy = policy;
    large_policy.max_order_notional_paise =
        excessive_route.max_notional_paise + 1;
    Reject(snapshot,
           large_policy,
           excessive_route,
           permission,
           "declared order maximum above route authority is rejected");
    auto beyond_snapshot = proposal;
    beyond_snapshot.expires_at_utc_ns = snapshot.expires_at_utc_ns + 1;
    Reject(snapshot,
           policy,
           beyond_snapshot,
           permission,
           "order lifetime beyond account snapshot validity is rejected");
    auto expired_route = permission;
    expired_route.expires_at_utc_ns = kNow;
    Reject(
        snapshot, policy, proposal, expired_route, "expired route is rejected");
    auto overflow = snapshot;
    overflow.positions = {{"NSE-CASH-A", std::string(64, 'a'), 1, 1, kNow}};
    overflow.working_orders = {
        {"working-1",
         "NSE-CASH-A",
         std::string(64, 'a'),
         "BUY",
         "UNKNOWN",
         1,
         std::numeric_limits<int64_t>::max()},
    };
    overflow.available_cash_paise = std::numeric_limits<int64_t>::max();
    Reject(overflow,
           policy,
           proposal,
           permission,
           "aggregate signed 64-bit exposure overflow is rejected");
    auto zero_policy = policy;
    zero_policy.max_gross_notional_paise = 0;
    Reject(snapshot,
           zero_policy,
           proposal,
           permission,
           "invalid zero policy limit is rejected");
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: exposure test exception: " << error.what() << "\n";
  }
  std::cout << "exposure_checks=" << checks << " failures=" << failures << "\n";
  return failures == 0 ? 0 : 1;
}
