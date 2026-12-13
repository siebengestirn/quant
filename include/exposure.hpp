#ifndef NIRNAY_EXPOSURE_HPP_
#define NIRNAY_EXPOSURE_HPP_

#include "execution.hpp"
#include "quant.hpp"

#include <cstdint>
#include <string>
#include <vector>

namespace nirnay {

struct AccountPosition {
  std::string canonical_instrument_id;
  std::string strategy_artifact_sha256;
  int64_t quantity = 0;
  int64_t mark_price_paise = 0;
  int64_t mark_observed_at_utc_ns = 0;
};

struct WorkingExposureOrder {
  std::string order_id;
  std::string canonical_instrument_id;
  std::string strategy_artifact_sha256;
  std::string side;
  std::string status;
  int64_t remaining_quantity = 0;

  int64_t max_notional_paise = 0;
};

struct AccountExposureSnapshot {
  std::string legal_entity;
  std::string account_id;
  std::string broker;
  std::string currency = "INR";
  std::string snapshot_version;
  std::string source_evidence_sha256;
  int64_t reconciled_at_utc_ns = 0;
  int64_t captured_at_utc_ns = 0;
  int64_t expires_at_utc_ns = 0;

  int64_t available_cash_paise = 0;
  bool complete_position_census = false;
  bool complete_order_census = false;
  std::vector<AccountPosition> positions;
  std::vector<WorkingExposureOrder> working_orders;
};

struct CumulativeExposurePolicy {
  std::string policy_version;
  int64_t max_gross_notional_paise = 0;
  int64_t max_strategy_notional_paise = 0;
  int64_t max_instrument_notional_paise = 0;
  int64_t max_order_notional_paise = 0;
  int64_t min_free_cash_paise = 0;
  int64_t max_mark_age_ns = 0;
};

struct ExposureDecision {
  int64_t reservation_cash_paise = 0;
  int64_t reservation_sell_quantity = 0;
  int64_t current_gross_notional_paise = 0;
  int64_t working_buy_notional_paise = 0;
  int64_t post_gross_notional_paise = 0;
  int64_t post_strategy_notional_paise = 0;
  int64_t post_instrument_notional_paise = 0;
  int64_t free_cash_before_paise = 0;
  int64_t free_cash_after_paise = 0;
  std::string account_snapshot_sha256;
  std::string policy_sha256;
  std::string decision_sha256;
};

quant::Json::Object AccountExposureSnapshotJson(
    const AccountExposureSnapshot& snapshot);
quant::Json::Object CumulativeExposurePolicyJson(
    const CumulativeExposurePolicy& policy);
bool ParseAccountExposureSnapshot(const quant::Json& document,
                                  AccountExposureSnapshot* out,
                                  std::string* error);
bool ParseCumulativeExposurePolicy(const quant::Json& document,
                                   CumulativeExposurePolicy* out,
                                   std::string* error);
std::string AccountExposureSnapshotDigest(
    const AccountExposureSnapshot& snapshot);
std::string CumulativeExposurePolicyDigest(
    const CumulativeExposurePolicy& policy);

bool ValidateAccountExposureSnapshot(const AccountExposureSnapshot& snapshot,
                                     int64_t now_utc_ns,
                                     std::string* error);

ExposureDecision EvaluateCumulativeExposure(
    const AccountExposureSnapshot& snapshot,
    const CumulativeExposurePolicy& policy,
    const OrderProposal& proposal,
    const RoutePermission& permission,
    int64_t now_utc_ns);

}

#endif
