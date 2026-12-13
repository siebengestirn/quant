#include "exposure.hpp"

#include <algorithm>
#include <limits>
#include <map>
#include <set>
#include <stdexcept>
#include <tuple>
#include <utility>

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

int64_t Add(int64_t left, int64_t right, const char* field) {
  if (left < 0 || right < 0 ||
      left > std::numeric_limits<int64_t>::max() - right)
    Fail(std::string("signed 64-bit exposure overflow: ") + field);
  return left + right;
}

int64_t Multiply(int64_t left, int64_t right, const char* field) {
  if (left < 0 || right < 0 ||
      (left != 0 && right > std::numeric_limits<int64_t>::max() / left))
    Fail(std::string("signed 64-bit exposure overflow: ") + field);
  return left * right;
}

std::string Text(const Json::Object& object) {
  return Json::ObjectValue(object).Dump();
}

std::string DomainDigest(const std::string& domain,
                         const Json::Object& object) {
  return quant::Sha256Hex(domain + std::string(1, '\0') + Text(object));
}

Json::Object PositionJson(const AccountPosition& position) {
  return {
      {"canonical_instrument_id",
       Json::String(position.canonical_instrument_id)},
      {"mark_observed_at_utc_ns",
       Json::Integer(position.mark_observed_at_utc_ns)},
      {"mark_price_paise", Json::Integer(position.mark_price_paise)},
      {"quantity", Json::Integer(position.quantity)},
      {"strategy_artifact_sha256",
       Json::String(position.strategy_artifact_sha256)},
  };
}

Json::Object WorkingOrderJson(const WorkingExposureOrder& order) {
  return {
      {"canonical_instrument_id", Json::String(order.canonical_instrument_id)},
      {"max_notional_paise", Json::Integer(order.max_notional_paise)},
      {"order_id", Json::String(order.order_id)},
      {"remaining_quantity", Json::Integer(order.remaining_quantity)},
      {"side", Json::String(order.side)},
      {"status", Json::String(order.status)},
      {"strategy_artifact_sha256",
       Json::String(order.strategy_artifact_sha256)},
  };
}

void ValidatePolicy(const CumulativeExposurePolicy& policy) {
  if (!Token(policy.policy_version) || policy.max_gross_notional_paise <= 0 ||
      policy.max_strategy_notional_paise <= 0 ||
      policy.max_instrument_notional_paise <= 0 ||
      policy.max_order_notional_paise <= 0 || policy.min_free_cash_paise < 0 ||
      policy.max_mark_age_ns <= 0)
    Fail("cumulative exposure policy is incomplete or invalid");
}

}  // namespace

quant::Json::Object AccountExposureSnapshotJson(
    const AccountExposureSnapshot& snapshot) {
  std::vector<Json> positions;
  positions.reserve(snapshot.positions.size());
  for (const auto& position : snapshot.positions)
    positions.push_back(Json::ObjectValue(PositionJson(position)));
  std::vector<Json> orders;
  orders.reserve(snapshot.working_orders.size());
  for (const auto& order : snapshot.working_orders)
    orders.push_back(Json::ObjectValue(WorkingOrderJson(order)));
  return {
      {"account_id", Json::String(snapshot.account_id)},
      {"available_cash_paise", Json::Integer(snapshot.available_cash_paise)},
      {"broker", Json::String(snapshot.broker)},
      {"captured_at_utc_ns", Json::Integer(snapshot.captured_at_utc_ns)},
      {"complete_order_census", Json::Bool(snapshot.complete_order_census)},
      {"complete_position_census",
       Json::Bool(snapshot.complete_position_census)},
      {"currency", Json::String(snapshot.currency)},
      {"expires_at_utc_ns", Json::Integer(snapshot.expires_at_utc_ns)},
      {"legal_entity", Json::String(snapshot.legal_entity)},
      {"positions", Json::Array(std::move(positions))},
      {"reconciled_at_utc_ns", Json::Integer(snapshot.reconciled_at_utc_ns)},
      {"snapshot_version", Json::String(snapshot.snapshot_version)},
      {"source_evidence_sha256", Json::String(snapshot.source_evidence_sha256)},
      {"working_orders", Json::Array(std::move(orders))},
  };
}

quant::Json::Object CumulativeExposurePolicyJson(
    const CumulativeExposurePolicy& policy) {
  return {
      {"max_gross_notional_paise",
       Json::Integer(policy.max_gross_notional_paise)},
      {"max_instrument_notional_paise",
       Json::Integer(policy.max_instrument_notional_paise)},
      {"max_mark_age_ns", Json::Integer(policy.max_mark_age_ns)},
      {"max_order_notional_paise",
       Json::Integer(policy.max_order_notional_paise)},
      {"max_strategy_notional_paise",
       Json::Integer(policy.max_strategy_notional_paise)},
      {"min_free_cash_paise", Json::Integer(policy.min_free_cash_paise)},
      {"policy_version", Json::String(policy.policy_version)},
  };
}

bool ParseAccountExposureSnapshot(const quant::Json& document,
                                  AccountExposureSnapshot* out,
                                  std::string* error) {
  if (out == nullptr)
    return Reject(error, "account snapshot output is required");
  try {
    static const std::set<std::string> keys = {"account_id",
                                               "available_cash_paise",
                                               "broker",
                                               "captured_at_utc_ns",
                                               "complete_order_census",
                                               "complete_position_census",
                                               "currency",
                                               "expires_at_utc_ns",
                                               "legal_entity",
                                               "positions",
                                               "reconciled_at_utc_ns",
                                               "snapshot_version",
                                               "source_evidence_sha256",
                                               "working_orders"};
    if (document.type() != Json::Type::kObject ||
        document.object().size() != keys.size())
      Fail("account snapshot JSON is incomplete or has extras");
    const auto& object = document.object();
    for (const auto& [key, value] : object)
      if (keys.count(key) == 0)
        Fail("unknown account snapshot JSON field");
    const auto text = [&](const char* key) {
      const auto found = object.find(key);
      if (found == object.end() || found->second.type() != Json::Type::kString)
        Fail(std::string("account snapshot string is invalid: ") + key);
      return found->second.as_string();
    };
    const auto integer = [&](const Json::Object& row, const char* key) {
      const auto found = row.find(key);
      int64_t result = 0;
      if (found == row.end() || !found->second.as_integer(&result))
        Fail(std::string("account snapshot integer is invalid: ") + key);
      return result;
    };
    const auto boolean = [&](const char* key) {
      const auto found = object.find(key);
      if (found == object.end() || found->second.type() != Json::Type::kBool)
        Fail(std::string("account snapshot boolean is invalid: ") + key);
      return found->second.as_bool();
    };
    AccountExposureSnapshot candidate;
    candidate.legal_entity = text("legal_entity");
    candidate.account_id = text("account_id");
    candidate.broker = text("broker");
    candidate.currency = text("currency");
    candidate.snapshot_version = text("snapshot_version");
    candidate.source_evidence_sha256 = text("source_evidence_sha256");
    candidate.reconciled_at_utc_ns = integer(object, "reconciled_at_utc_ns");
    candidate.captured_at_utc_ns = integer(object, "captured_at_utc_ns");
    candidate.expires_at_utc_ns = integer(object, "expires_at_utc_ns");
    candidate.available_cash_paise = integer(object, "available_cash_paise");
    candidate.complete_position_census = boolean("complete_position_census");
    candidate.complete_order_census = boolean("complete_order_census");
    const auto positions = object.find("positions");
    if (positions == object.end() ||
        positions->second.type() != Json::Type::kArray)
      Fail("account positions must be an array");
    static const std::set<std::string> position_keys = {
        "canonical_instrument_id",
        "mark_observed_at_utc_ns",
        "mark_price_paise",
        "quantity",
        "strategy_artifact_sha256"};
    for (const auto& row : positions->second.array()) {
      if (row.type() != Json::Type::kObject ||
          row.object().size() != position_keys.size())
        Fail("account position JSON is incomplete or has extras");
      for (const auto& [key, value] : row.object()) {
        if (position_keys.count(key) == 0)
          Fail("unknown account position field");
        if ((key == "canonical_instrument_id" ||
             key == "strategy_artifact_sha256") &&
            value.type() != Json::Type::kString)
          Fail("account position text field is invalid");
      }
      AccountPosition position;
      position.canonical_instrument_id =
          row.object().at("canonical_instrument_id").as_string();
      position.strategy_artifact_sha256 =
          row.object().at("strategy_artifact_sha256").as_string();
      position.quantity = integer(row.object(), "quantity");
      position.mark_price_paise = integer(row.object(), "mark_price_paise");
      position.mark_observed_at_utc_ns =
          integer(row.object(), "mark_observed_at_utc_ns");
      candidate.positions.push_back(std::move(position));
    }
    const auto orders = object.find("working_orders");
    if (orders == object.end() || orders->second.type() != Json::Type::kArray)
      Fail("working orders must be an array");
    static const std::set<std::string> order_keys = {
        "canonical_instrument_id",
        "max_notional_paise",
        "order_id",
        "remaining_quantity",
        "side",
        "status",
        "strategy_artifact_sha256"};
    for (const auto& row : orders->second.array()) {
      if (row.type() != Json::Type::kObject ||
          row.object().size() != order_keys.size())
        Fail("working order JSON is incomplete or has extras");
      for (const auto& [key, value] : row.object()) {
        if (order_keys.count(key) == 0)
          Fail("unknown working order field");
        if ((key == "canonical_instrument_id" ||
             key == "strategy_artifact_sha256" || key == "order_id" ||
             key == "side" || key == "status") &&
            value.type() != Json::Type::kString)
          Fail("working order text field is invalid");
      }
      WorkingExposureOrder order;
      order.order_id = row.object().at("order_id").as_string();
      order.canonical_instrument_id =
          row.object().at("canonical_instrument_id").as_string();
      order.strategy_artifact_sha256 =
          row.object().at("strategy_artifact_sha256").as_string();
      order.side = row.object().at("side").as_string();
      order.status = row.object().at("status").as_string();
      order.remaining_quantity = integer(row.object(), "remaining_quantity");
      order.max_notional_paise = integer(row.object(), "max_notional_paise");
      candidate.working_orders.push_back(std::move(order));
    }
    *out = std::move(candidate);
    return true;
  } catch (const std::exception& exception) {
    return Reject(error, exception.what());
  }
}

bool ParseCumulativeExposurePolicy(const quant::Json& document,
                                   CumulativeExposurePolicy* out,
                                   std::string* error) {
  if (out == nullptr)
    return Reject(error, "exposure policy output is required");
  try {
    static const std::set<std::string> keys = {"max_gross_notional_paise",
                                               "max_instrument_notional_paise",
                                               "max_mark_age_ns",
                                               "max_order_notional_paise",
                                               "max_strategy_notional_paise",
                                               "min_free_cash_paise",
                                               "policy_version"};
    if (document.type() != Json::Type::kObject ||
        document.object().size() != keys.size())
      Fail("exposure policy JSON is incomplete or has extras");
    const auto& object = document.object();
    for (const auto& [key, value] : object)
      if (keys.count(key) == 0)
        Fail("unknown exposure policy field");
    const auto integer = [&](const char* key) {
      const auto found = object.find(key);
      int64_t result = 0;
      if (found == object.end() || !found->second.as_integer(&result))
        Fail(std::string("exposure policy integer is invalid: ") + key);
      return result;
    };
    const auto version = object.find("policy_version");
    if (version == object.end() ||
        version->second.type() != Json::Type::kString)
      Fail("exposure policy version must be a string");
    CumulativeExposurePolicy candidate;
    candidate.policy_version = version->second.as_string();
    candidate.max_gross_notional_paise = integer("max_gross_notional_paise");
    candidate.max_strategy_notional_paise =
        integer("max_strategy_notional_paise");
    candidate.max_instrument_notional_paise =
        integer("max_instrument_notional_paise");
    candidate.max_order_notional_paise = integer("max_order_notional_paise");
    candidate.min_free_cash_paise = integer("min_free_cash_paise");
    candidate.max_mark_age_ns = integer("max_mark_age_ns");
    ValidatePolicy(candidate);
    *out = std::move(candidate);
    return true;
  } catch (const std::exception& exception) {
    return Reject(error, exception.what());
  }
}

std::string AccountExposureSnapshotDigest(
    const AccountExposureSnapshot& snapshot) {
  return DomainDigest("NIRNAY-ACCOUNT-EXPOSURE-SNAPSHOT-V1",
                      AccountExposureSnapshotJson(snapshot));
}

std::string CumulativeExposurePolicyDigest(
    const CumulativeExposurePolicy& policy) {
  return DomainDigest("NIRNAY-CUMULATIVE-EXPOSURE-POLICY-V1",
                      CumulativeExposurePolicyJson(policy));
}

bool ValidateAccountExposureSnapshot(const AccountExposureSnapshot& snapshot,
                                     int64_t now_utc_ns,
                                     std::string* error) {
  try {
    if (!Token(snapshot.legal_entity) || !Token(snapshot.account_id) ||
        !Token(snapshot.broker) || !Token(snapshot.snapshot_version) ||
        snapshot.currency != "INR" ||
        !LowerHex64(snapshot.source_evidence_sha256))
      Fail("account snapshot identity or provenance encoding is invalid");
    if (!snapshot.complete_position_census || !snapshot.complete_order_census)
      Fail("account snapshot requires complete position and order censuses");
    if (snapshot.reconciled_at_utc_ns <= 0 ||
        snapshot.captured_at_utc_ns < snapshot.reconciled_at_utc_ns ||
        snapshot.captured_at_utc_ns > now_utc_ns ||
        snapshot.expires_at_utc_ns <= snapshot.captured_at_utc_ns ||
        snapshot.expires_at_utc_ns <= now_utc_ns)
      Fail("account snapshot reconciliation or validity interval is invalid");
    if (snapshot.available_cash_paise < 0)
      Fail("available cash cannot be negative");
    const auto position_order = [](const AccountPosition& left,
                                   const AccountPosition& right) {
      return std::tie(left.canonical_instrument_id,
                      left.strategy_artifact_sha256) <
             std::tie(right.canonical_instrument_id,
                      right.strategy_artifact_sha256);
    };
    if (!std::is_sorted(snapshot.positions.begin(),
                        snapshot.positions.end(),
                        position_order))
      Fail("account position rows are not canonically sorted");
    for (size_t i = 0; i < snapshot.positions.size(); ++i) {
      const auto& position = snapshot.positions[i];
      if (!Token(position.canonical_instrument_id) ||
          !LowerHex64(position.strategy_artifact_sha256) ||
          position.quantity <= 0 || position.mark_price_paise <= 0 ||
          position.mark_observed_at_utc_ns <= 0 ||
          position.mark_observed_at_utc_ns > snapshot.captured_at_utc_ns)
        Fail("account position row is invalid");
      if (i != 0 && !position_order(snapshot.positions[i - 1], position))
        Fail("duplicate account position allocation");
    }
    const auto order_order = [](const WorkingExposureOrder& left,
                                const WorkingExposureOrder& right) {
      return left.order_id < right.order_id;
    };
    if (!std::is_sorted(snapshot.working_orders.begin(),
                        snapshot.working_orders.end(),
                        order_order))
      Fail("working order census is not canonically sorted");
    for (size_t i = 0; i < snapshot.working_orders.size(); ++i) {
      const auto& order = snapshot.working_orders[i];
      if (!Token(order.order_id) || !Token(order.canonical_instrument_id) ||
          !LowerHex64(order.strategy_artifact_sha256) ||
          (order.side != "BUY" && order.side != "SELL") ||
          (order.status != "WORKING" && order.status != "UNKNOWN") ||
          order.remaining_quantity <= 0 ||
          (order.side == "BUY" && order.max_notional_paise < 0) ||
          (order.side == "SELL" && order.max_notional_paise <= 0))
        Fail("working or UNKNOWN order row is invalid");
      if (i != 0 && snapshot.working_orders[i - 1].order_id == order.order_id)
        Fail("duplicate working order identity");
    }
    return true;
  } catch (const std::exception& exception) {
    return Reject(error, exception.what());
  }
}

ExposureDecision EvaluateCumulativeExposure(
    const AccountExposureSnapshot& snapshot,
    const CumulativeExposurePolicy& policy,
    const OrderProposal& proposal,
    const RoutePermission& permission,
    int64_t now_utc_ns) {
  std::string snapshot_error;
  if (!ValidateAccountExposureSnapshot(snapshot, now_utc_ns, &snapshot_error))
    Fail("account snapshot rejected: " + snapshot_error);
  ValidatePolicy(policy);
  ValidateOrderProposal(proposal, now_utc_ns);
  if (permission.broker != "upstox" && permission.broker != "zerodha")
    Fail("provider has no execution role");
  if (permission.legal_entity != snapshot.legal_entity ||
      permission.account_id != snapshot.account_id ||
      permission.broker != snapshot.broker ||
      proposal.currency != snapshot.currency ||
      permission.algorithm_id != proposal.strategy_artifact_sha256)
    Fail("order route and account snapshot ownership mismatch");
  if (permission.status != "LIVE_AUTHORISED" ||
      permission.valid_from_utc_ns > now_utc_ns ||
      permission.expires_at_utc_ns <= now_utc_ns ||
      proposal.created_at_utc_ns < permission.valid_from_utc_ns ||
      proposal.expires_at_utc_ns > permission.expires_at_utc_ns ||
      proposal.expires_at_utc_ns > snapshot.expires_at_utc_ns)
    Fail("order, route or account snapshot validity mismatch");
  if (proposal.product != "D" || permission.product != "D" ||
      proposal.order_type != "LIMIT" ||
      permission.order_types.count(proposal.order_type) == 0 ||
      permission.time_in_force.count(proposal.time_in_force) == 0 ||
      permission.instrument_scope.count(proposal.canonical_instrument_id) == 0)
    Fail(
        "only scoped delivery LIMIT orders have cumulative exposure semantics");
  const int64_t order_notional =
      Multiply(proposal.quantity, proposal.limit_price_paise, "order notional");
  if (order_notional > proposal.max_notional_paise ||
      proposal.max_notional_paise > policy.max_order_notional_paise ||
      proposal.max_notional_paise > permission.max_notional_paise)
    Fail("order exceeds its declared or authorized notional bound");

  int64_t current_gross = 0;
  int64_t current_strategy = 0;
  int64_t current_instrument = 0;
  std::map<std::string, int64_t> position_quantities;
  for (const auto& position : snapshot.positions) {
    if (now_utc_ns - position.mark_observed_at_utc_ns > policy.max_mark_age_ns)
      Fail("account position mark is stale");
    const int64_t value = Multiply(
        position.quantity, position.mark_price_paise, "position value");
    current_gross = Add(current_gross, value, "current gross");
    position_quantities[position.canonical_instrument_id] =
        Add(position_quantities[position.canonical_instrument_id],
            position.quantity,
            "instrument position quantity");
    if (position.strategy_artifact_sha256 == proposal.strategy_artifact_sha256)
      current_strategy = Add(current_strategy, value, "current strategy");
    if (position.canonical_instrument_id == proposal.canonical_instrument_id)
      current_instrument = Add(current_instrument, value, "current instrument");
  }

  int64_t free_cash = snapshot.available_cash_paise;
  int64_t working_buy = 0;
  int64_t working_strategy = 0;
  int64_t working_instrument = 0;
  std::map<std::string, int64_t> sellable = position_quantities;
  for (const auto& order : snapshot.working_orders) {
    if (order.side == "BUY") {
      if (order.max_notional_paise == 0)
        Fail(
            "cash-exhausted residual BUY requires reconciliation before "
            "admission");
      if (order.max_notional_paise > free_cash)
        Fail("working and UNKNOWN BUY reservations exceed available cash");
      free_cash -= order.max_notional_paise;
      working_buy =
          Add(working_buy, order.max_notional_paise, "working BUY exposure");
      if (order.strategy_artifact_sha256 == proposal.strategy_artifact_sha256)
        working_strategy = Add(working_strategy,
                               order.max_notional_paise,
                               "working strategy exposure");
      if (order.canonical_instrument_id == proposal.canonical_instrument_id)
        working_instrument = Add(working_instrument,
                                 order.max_notional_paise,
                                 "working instrument exposure");
    } else {
      auto& quantity = sellable[order.canonical_instrument_id];
      if (order.remaining_quantity > quantity)
        Fail("working and UNKNOWN SELL reservations exceed settled positions");
      quantity -= order.remaining_quantity;
    }
  }

  ExposureDecision decision;
  decision.current_gross_notional_paise = current_gross;
  decision.working_buy_notional_paise = working_buy;
  decision.free_cash_before_paise = free_cash;
  decision.free_cash_after_paise = free_cash;
  decision.post_gross_notional_paise =
      Add(current_gross, working_buy, "post gross");
  decision.post_strategy_notional_paise =
      Add(current_strategy, working_strategy, "post strategy");
  decision.post_instrument_notional_paise =
      Add(current_instrument, working_instrument, "post instrument");
  if (proposal.side == "BUY") {
    decision.reservation_cash_paise = proposal.max_notional_paise;
    if (decision.reservation_cash_paise > free_cash)
      Fail("cumulative cash reservation exceeds free cash");
    decision.free_cash_after_paise =
        free_cash - decision.reservation_cash_paise;
    if (decision.free_cash_after_paise < policy.min_free_cash_paise)
      Fail("cumulative cash reservation breaches minimum free cash");
    decision.post_gross_notional_paise = Add(decision.post_gross_notional_paise,
                                             proposal.max_notional_paise,
                                             "post gross");
    decision.post_strategy_notional_paise =
        Add(decision.post_strategy_notional_paise,
            proposal.max_notional_paise,
            "post strategy");
    decision.post_instrument_notional_paise =
        Add(decision.post_instrument_notional_paise,
            proposal.max_notional_paise,
            "post instrument");
    if (decision.post_gross_notional_paise > policy.max_gross_notional_paise ||
        decision.post_strategy_notional_paise >
            policy.max_strategy_notional_paise ||
        decision.post_instrument_notional_paise >
            policy.max_instrument_notional_paise)
      Fail(
          "cumulative account, strategy or instrument exposure limit breached");
  } else {
    const auto available = sellable.find(proposal.canonical_instrument_id);
    const int64_t quantity =
        available == sellable.end() ? 0 : available->second;
    if (proposal.quantity > quantity)
      Fail(
          "delivery SELL exceeds settled quantity after working and UNKNOWN "
          "reservations");
    decision.reservation_sell_quantity = proposal.quantity;
  }
  decision.account_snapshot_sha256 = AccountExposureSnapshotDigest(snapshot);
  decision.policy_sha256 = CumulativeExposurePolicyDigest(policy);
  const Json::Object digest_payload = {
      {"account_snapshot_sha256",
       Json::String(decision.account_snapshot_sha256)},
      {"policy_sha256", Json::String(decision.policy_sha256)},
      {"free_cash_after_paise", Json::Integer(decision.free_cash_after_paise)},
      {"free_cash_before_paise",
       Json::Integer(decision.free_cash_before_paise)},
      {"policy_version", Json::String(policy.policy_version)},
      {"post_gross_notional_paise",
       Json::Integer(decision.post_gross_notional_paise)},
      {"post_instrument_notional_paise",
       Json::Integer(decision.post_instrument_notional_paise)},
      {"post_strategy_notional_paise",
       Json::Integer(decision.post_strategy_notional_paise)},
      {"proposal_sha256", Json::String(OrderProposalDigest(proposal))},
      {"reservation_cash_paise",
       Json::Integer(decision.reservation_cash_paise)},
      {"reservation_sell_quantity",
       Json::Integer(decision.reservation_sell_quantity)},
      {"route_permission_sha256",
       Json::String(RoutePermissionDigest(permission))},
      {"working_buy_notional_paise",
       Json::Integer(decision.working_buy_notional_paise)},
  };
  decision.decision_sha256 =
      DomainDigest("NIRNAY-EXPOSURE-DECISION-V1", digest_payload);
  return decision;
}

}  // namespace nirnay
