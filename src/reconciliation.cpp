#include "reconciliation.hpp"

#include <algorithm>
#include <array>
#include <cstddef>
#include <exception>
#include <map>
#include <set>
#include <string_view>
#include <utility>

namespace nirnay {
namespace reconciliation {
namespace {

using quant::money_detail::CheckedAdd;
using quant::money_detail::CheckedMultiply;
using quant::money_detail::CheckedSubtract;
using TradeKey = std::pair<std::string, std::string>;

constexpr std::size_t kDpComponent = 6;

bool IsToken(const std::string& value) {
  if (value.empty() || value.size() > 256) {
    return false;
  }
  return std::ranges::all_of(
      value, [](unsigned char c) { return c >= 0x21 && c <= 0x7e; });
}

bool IsLowerHexSha256(const std::string& value) {
  if (value.size() != 64) {
    return false;
  }
  return std::ranges::all_of(value, [](unsigned char c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
  });
}

bool IsCanonicalDate(const std::string& value) {
  return quant::IsCanonicalExchangeDate(value);
}

const char* SideText(accounting::BrokerFill::Side side) noexcept {
  switch (side) {
    case accounting::BrokerFill::Side::kBuy:
      return "BUY";
    case accounting::BrokerFill::Side::kSell:
      return "SELL";
  }
  return "INVALID";
}

bool ValidateFillShape(const accounting::BrokerFill& fill, std::string* error) {
  if (!IsToken(fill.broker) || !IsToken(fill.execution_id) ||
      !IsToken(fill.proposal_id) || !IsToken(fill.legal_entity) ||
      !IsToken(fill.account_id) || !IsToken(fill.canonical_instrument_id)) {
    *error = "fill identities must be non-empty printable ASCII tokens";
    return false;
  }
  if (fill.side != accounting::BrokerFill::Side::kBuy &&
      fill.side != accounting::BrokerFill::Side::kSell) {
    *error = "fill side is invalid";
    return false;
  }
  if (fill.quantity <= 0 || fill.price_paise <= 0 || fill.fees_paise < 0) {
    *error = "fill quantity, price, or fees are outside their exact domain";
    return false;
  }
  if (fill.occurred_at_utc_ns <= 0 || fill.recorded_at_utc_ns <= 0 ||
      fill.recorded_at_utc_ns < fill.occurred_at_utc_ns) {
    *error = "fill timestamps are invalid";
    return false;
  }
  if (!IsLowerHexSha256(fill.raw_evidence_sha256)) {
    *error = "fill execution evidence digest is malformed";
    return false;
  }
  return true;
}

struct ChargeValues {
  std::array<int64_t, 8> components{};
  int64_t stated_total = 0;
  int64_t reconstructed_total = 0;
};

bool ReadCharges(const quant::CostBreakdown& costs,
                 ChargeValues* out,
                 std::string* error,
                 bool* overflow,
                 bool assessed) {
  *overflow = false;
  const bool expected_status =
      costs.status == quant::CalculationStatus::kCalculated ||
      costs.status == quant::CalculationStatus::kEstimated;
  if ((assessed && costs.status != quant::CalculationStatus::kAssessed) ||
      (!assessed && !expected_status)) {
    *error = assessed
                 ? "contract-note charges must have assessed broker status"
                 : "expected costs must be calculated or estimated internally";
    return false;
  }
  const std::array<quant::Money, 8> money_components = {
      costs.brokerage,
      costs.stt,
      costs.exchange_fee,
      costs.gst,
      costs.sebi,
      costs.stamp,
      costs.dp,
      costs.slippage,
  };
  for (std::size_t i = 0; i < money_components.size(); ++i) {
    if (!money_components[i].TryPaise(&out->components[i]) ||
        out->components[i] < 0) {
      *error = "charge components must be valid non-negative paise";
      return false;
    }
  }
  if (!costs.total.TryPaise(&out->stated_total) || out->stated_total < 0) {
    *error = "charge total must be valid non-negative paise";
    return false;
  }
  for (const int64_t component : out->components) {
    if (!CheckedAdd(
            out->reconstructed_total, component, &out->reconstructed_total)) {
      *overflow = true;
      *error = "signed 64-bit reconstructed charge total overflow";
      return false;
    }
  }
  if (!IsLowerHexSha256(costs.schedule_digest)) {
    *error = "charge schedule digest is malformed";
    return false;
  }
  return true;
}

bool ParseScheduleVersion(std::string_view text,
                          std::string* schedule_id,
                          int64_t* schedule_version) {
  const std::size_t separator = text.rfind('@');
  if (separator == std::string_view::npos || separator == 0 ||
      separator + 1 == text.size()) {
    return false;
  }
  *schedule_id = std::string(text.substr(0, separator));
  if (!IsToken(*schedule_id)) {
    return false;
  }
  int64_t version = 0;
  for (std::size_t i = separator + 1; i < text.size(); ++i) {
    const char c = text[i];
    if (c < '0' || c > '9' || !CheckedMultiply(version, 10, &version) ||
        !CheckedAdd(version, static_cast<int64_t>(c - '0'), &version)) {
      return false;
    }
  }
  if (version <= 0) {
    return false;
  }
  *schedule_version = version;
  return true;
}

std::string ScheduleVersionText(const std::string& schedule_id,
                                int64_t schedule_version) {
  return schedule_id + "@" + std::to_string(schedule_version);
}

bool ReadAssessedContractNoteCharges(
    const quant::ChargeSchedule& schedule,
    const ContractNoteTrade& trade,
    const quant::BrokerChargeEvidence& evidence,
    ChargeValues* out,
    std::string* error) {
  ChargeValues values;
  bool overflow = false;
  if (!ReadCharges(trade.charges, &values, error, &overflow, true)) {
    return false;
  }
  if (schedule.synthetic() ||
      schedule.evidence_qualification != "QUALIFIED_BROKER_EVIDENCE") {
    *error = "assessed charges require qualified non-synthetic broker evidence";
    return false;
  }
  if (!IsToken(schedule.schedule_id) || schedule.schedule_version <= 0 ||
      !IsLowerHexSha256(schedule.schedule_digest) ||
      trade.schedule_id != schedule.schedule_id ||
      trade.schedule_version != schedule.schedule_version ||
      trade.charges.version != ScheduleVersionText(schedule.schedule_id,
                                                   schedule.schedule_version) ||
      trade.charges.schedule_digest != schedule.schedule_digest ||
      evidence.schedule_id != schedule.schedule_id ||
      evidence.schedule_version != schedule.schedule_version ||
      evidence.schedule_digest != schedule.schedule_digest) {
    *error = "assessed schedule identity, version, or digest is inconsistent";
    return false;
  }
  if (!IsLowerHexSha256(evidence.raw_evidence_sha256) ||
      trade.evidence_sha256 != evidence.raw_evidence_sha256) {
    *error = "contract-note source evidence digest is not bound exactly";
    return false;
  }
  if (values.components[7] != 0) {
    *error = "estimated slippage is not an assessed broker charge";
    return false;
  }
  static const std::map<std::string, std::size_t> kChargeComponents = {
      {"BROKERAGE", 0},
      {"STT", 1},
      {"EXCHANGE", 2},
      {"GST", 3},
      {"SEBI", 4},
      {"STAMP", 5},
      {"DP", 6},
  };
  std::set<std::string> supplied;
  for (const quant::BrokerChargeLine& line : evidence.lines) {
    const auto component = kChargeComponents.find(line.charge_type);
    int64_t amount = 0;
    if (component == kChargeComponents.end() ||
        !supplied.insert(line.charge_type).second ||
        !line.amount.TryPaise(&amount) || amount < 0 ||
        amount != values.components[component->second] ||
        line.source_evidence_sha256 != evidence.raw_evidence_sha256) {
      *error = "assessed charge evidence has invalid or substituted lines";
      return false;
    }
  }
  if (supplied.size() != kChargeComponents.size()) {
    *error = "assessed charge evidence is not completely itemized";
    return false;
  }
  if (out != nullptr) {
    *out = values;
  }
  return true;
}

bool ComputeExpectedNetCash(accounting::BrokerFill::Side side,
                            int64_t gross,
                            int64_t fees,
                            int64_t* out) {
  if (side == accounting::BrokerFill::Side::kSell) {
    return CheckedSubtract(gross, fees, out);
  }
  int64_t outflow = 0;
  return CheckedAdd(gross, fees, &outflow) && CheckedSubtract(0, outflow, out);
}

struct ExpectedEvaluation {
  const ExpectedTrade* source = nullptr;
  bool valid = false;
  DifferenceCode error_code = DifferenceCode::kMalformedEvidence;
  std::string error_field;
  std::string error_detail;
  ChargeValues charges;
  int64_t gross = 0;
  int64_t net_cash = 0;
  std::string schedule_id;
  int64_t schedule_version = 0;
};

ExpectedEvaluation EvaluateExpected(const ExpectedTrade& trade) {
  ExpectedEvaluation result;
  result.source = &trade;
  std::string error;
  if (!ValidateFillShape(trade.entry.fill, &error)) {
    result.error_field = "fill";
    result.error_detail = std::move(error);
    return result;
  }
  bool overflow = false;
  if (!ReadCharges(trade.costs, &result.charges, &error, &overflow, false)) {
    result.error_code = overflow ? DifferenceCode::kArithmeticOverflow
                                 : DifferenceCode::kMalformedEvidence;
    result.error_field = "charges";
    result.error_detail = std::move(error);
    return result;
  }
  if (!ParseScheduleVersion(
          trade.costs.version, &result.schedule_id, &result.schedule_version) ||
      trade.costs.version !=
          ScheduleVersionText(result.schedule_id, result.schedule_version)) {
    result.error_field = "schedule_version";
    result.error_detail = "expected schedule identity is not canonical";
    return result;
  }
  if (!IsCanonicalDate(trade.settlement_date)) {
    result.error_field = "settlement_date";
    result.error_detail = "expected settlement date is not canonical";
    return result;
  }
  if (!CheckedMultiply(trade.entry.fill.quantity,
                       trade.entry.fill.price_paise,
                       &result.gross)) {
    result.error_code = DifferenceCode::kArithmeticOverflow;
    result.error_field = "gross_paise";
    result.error_detail = "signed 64-bit expected gross overflow";
    return result;
  }
  if (!ComputeExpectedNetCash(trade.entry.fill.side,
                              result.gross,
                              result.charges.reconstructed_total,
                              &result.net_cash)) {
    result.error_code = DifferenceCode::kArithmeticOverflow;
    result.error_field = "net_cash_delta_paise";
    result.error_detail = "signed 64-bit expected net cash overflow";
    return result;
  }
  if (!accounting::ValidateAccountingEntry(trade.entry, &error)) {
    result.error_field = "accounting_entry";
    result.error_detail = std::move(error);
    return result;
  }
  result.valid = true;
  return result;
}

struct NoteEvaluation {
  const ContractNoteTrade* source = nullptr;
  bool valid = false;
  DifferenceCode error_code = DifferenceCode::kMalformedEvidence;
  std::string error_field;
  std::string error_detail;
  ChargeValues charges;
};

NoteEvaluation EvaluateNote(const VerifiedContractNote& note) {
  NoteEvaluation result;
  const ContractNoteTrade& trade = note.trade();
  result.source = &trade;
  std::string error;
  if (!ValidateFillShape(trade.fill, &error)) {
    result.error_field = "fill";
    result.error_detail = std::move(error);
    return result;
  }
  if (!ReadAssessedContractNoteCharges(
          note.schedule(), trade, note.evidence(), &result.charges, &error)) {
    result.error_field = "charges";
    result.error_detail = std::move(error);
    return result;
  }
  if (!IsToken(trade.schedule_id) || trade.schedule_version <= 0 ||
      trade.charges.version !=
          ScheduleVersionText(trade.schedule_id, trade.schedule_version)) {
    result.error_field = "schedule_version";
    result.error_detail = "contract-note schedule identity is inconsistent";
    return result;
  }
  if (!IsCanonicalDate(trade.settlement_date)) {
    result.error_field = "settlement_date";
    result.error_detail = "contract-note settlement date is not canonical";
    return result;
  }
  if (!IsLowerHexSha256(trade.evidence_sha256)) {
    result.error_field = "evidence_sha256";
    result.error_detail = "contract-note evidence digest is malformed";
    return result;
  }
  int64_t gross = 0;
  if (!CheckedMultiply(trade.fill.quantity, trade.fill.price_paise, &gross)) {
    result.error_code = DifferenceCode::kArithmeticOverflow;
    result.error_field = "gross_paise";
    result.error_detail = "signed 64-bit contract-note fill gross overflow";
    return result;
  }
  result.valid = true;
  return result;
}

void UpdateStatus(Status* current, Status incoming) {
  if (current == nullptr) {
    return;
  }
  if (*current == Status::kIncomplete || incoming == Status::kIncomplete) {
    *current = Status::kIncomplete;
    return;
  }
  if (*current == Status::kMismatch || incoming == Status::kMismatch) {
    *current = Status::kMismatch;
  }
}

void AddDifference(ReconciliationReport* report,
                   DifferenceCode code,
                   Status status,
                   std::string_view subject,
                   std::string_view field,
                   std::string_view expected,
                   std::string_view actual,
                   std::string_view detail,
                   Status* comparison_status) {
  Difference difference;
  difference.code = code;
  difference.status = status;
  difference.subject = subject;
  difference.field = field;
  difference.expected = expected;
  difference.actual = actual;
  difference.detail = detail;
  report->differences.push_back(std::move(difference));
  UpdateStatus(&report->status, status);
  UpdateStatus(comparison_status, status);
}

void AddEvaluationError(const DifferenceCode code,
                        const std::string& field,
                        const std::string& detail,
                        const std::string& subject,
                        ReconciliationReport* report,
                        Status* comparison_status) {
  AddDifference(report,
                code,
                Status::kIncomplete,
                subject,
                field,
                "valid",
                "invalid",
                detail,
                comparison_status);
}

std::string TradeSubject(const TradeKey& key) {
  return key.first + "|" + key.second;
}

std::string ExpectedSubject(const TradeKey& key, std::size_t occurrence) {
  std::string subject = TradeSubject(key);
  if (occurrence != 0) {
    subject += "#expected[" + std::to_string(occurrence) + "]";
  }
  return subject;
}

std::string NoteSubject(const TradeKey& key, std::size_t occurrence) {
  std::string subject = TradeSubject(key);
  if (occurrence != 0) {
    subject += "#contract-note[" + std::to_string(occurrence) + "]";
  }
  return subject;
}

void CompareInteger(int64_t expected,
                    int64_t actual,
                    std::string_view field,
                    const std::string& subject,
                    ReconciliationReport* report,
                    Status* comparison_status) {
  if (expected == actual) {
    return;
  }
  AddDifference(report,
                DifferenceCode::kTradeMismatch,
                Status::kMismatch,
                subject,
                field,
                std::to_string(expected),
                std::to_string(actual),
                "exact integer values differ",
                comparison_status);
}

void CompareText(std::string_view expected,
                 std::string_view actual,
                 std::string_view field,
                 const std::string& subject,
                 ReconciliationReport* report,
                 Status* comparison_status) {
  if (expected == actual) {
    return;
  }
  AddDifference(report,
                DifferenceCode::kTradeMismatch,
                Status::kMismatch,
                subject,
                field,
                expected,
                actual,
                "exact text values differ",
                comparison_status);
}

void CheckExpectedInternalConsistency(const ExpectedEvaluation& expected,
                                      const std::string& subject,
                                      ReconciliationReport* report,
                                      Status* comparison_status) {
  const ExpectedTrade& source = *expected.source;
  CompareInteger(expected.gross,
                 source.entry.gross_paise,
                 "accounting_entry_gross_paise",
                 subject,
                 report,
                 comparison_status);
  CompareInteger(expected.charges.reconstructed_total,
                 source.entry.fill.fees_paise,
                 "accounting_fill_fees_paise",
                 subject,
                 report,
                 comparison_status);
  CompareInteger(expected.charges.reconstructed_total,
                 expected.charges.stated_total,
                 "expected_charge_total_paise",
                 subject,
                 report,
                 comparison_status);
}

void CompareTrades(const ExpectedEvaluation& expected,
                   const NoteEvaluation& note,
                   const std::string& subject,
                   ReconciliationReport* report,
                   Status* comparison_status) {
  const ExpectedTrade& wanted = *expected.source;
  const ContractNoteTrade& actual = *note.source;
  const accounting::BrokerFill& left = wanted.entry.fill;
  const accounting::BrokerFill& right = actual.fill;
  CompareText(
      left.broker, right.broker, "broker", subject, report, comparison_status);
  CompareText(left.execution_id,
              right.execution_id,
              "execution_id",
              subject,
              report,
              comparison_status);
  CompareText(left.proposal_id,
              right.proposal_id,
              "proposal_id",
              subject,
              report,
              comparison_status);
  CompareText(left.legal_entity,
              right.legal_entity,
              "legal_entity",
              subject,
              report,
              comparison_status);
  CompareText(left.account_id,
              right.account_id,
              "account_id",
              subject,
              report,
              comparison_status);
  CompareText(left.canonical_instrument_id,
              right.canonical_instrument_id,
              "canonical_instrument_id",
              subject,
              report,
              comparison_status);
  CompareText(SideText(left.side),
              SideText(right.side),
              "side",
              subject,
              report,
              comparison_status);
  CompareInteger(left.quantity,
                 right.quantity,
                 "quantity",
                 subject,
                 report,
                 comparison_status);
  CompareInteger(left.price_paise,
                 right.price_paise,
                 "price_paise",
                 subject,
                 report,
                 comparison_status);
  CompareInteger(left.occurred_at_utc_ns,
                 right.occurred_at_utc_ns,
                 "occurred_at_utc_ns",
                 subject,
                 report,
                 comparison_status);
  CompareInteger(left.recorded_at_utc_ns,
                 right.recorded_at_utc_ns,
                 "recorded_at_utc_ns",
                 subject,
                 report,
                 comparison_status);
  if (left.raw_evidence_sha256 != right.raw_evidence_sha256) {
    AddDifference(report,
                  DifferenceCode::kConflictingEvidence,
                  Status::kIncomplete,
                  subject,
                  "fill.raw_evidence_sha256",
                  left.raw_evidence_sha256,
                  right.raw_evidence_sha256,
                  "execution evidence is bound to different bytes",
                  comparison_status);
  }
  CompareInteger(expected.gross,
                 actual.gross_paise,
                 "gross_paise",
                 subject,
                 report,
                 comparison_status);

  constexpr std::array<const char*, 8> kChargeFields = {
      "brokerage_paise",
      "stt_paise",
      "exchange_fee_paise",
      "gst_paise",
      "sebi_paise",
      "stamp_paise",
      "dp_paise",
      "slippage_paise",
  };
  for (std::size_t i = 0; i < kChargeFields.size(); ++i) {
    CompareInteger(expected.charges.components[i],
                   note.charges.components[i],
                   kChargeFields[i],
                   subject,
                   report,
                   comparison_status);
  }
  CompareInteger(expected.charges.reconstructed_total,
                 actual.fill.fees_paise,
                 "fees_paise",
                 subject,
                 report,
                 comparison_status);
  CompareInteger(expected.charges.reconstructed_total,
                 note.charges.stated_total,
                 "charge_total_paise",
                 subject,
                 report,
                 comparison_status);
  CompareText(expected.schedule_id,
              actual.schedule_id,
              "schedule_id",
              subject,
              report,
              comparison_status);
  CompareInteger(expected.schedule_version,
                 actual.schedule_version,
                 "schedule_version",
                 subject,
                 report,
                 comparison_status);
  CompareText(wanted.costs.schedule_digest,
              actual.charges.schedule_digest,
              "schedule_digest",
              subject,
              report,
              comparison_status);
  CompareText(wanted.costs.settlement_key,
              actual.charges.settlement_key,
              "settlement_key",
              subject,
              report,
              comparison_status);
  CompareText(wanted.settlement_date,
              actual.settlement_date,
              "settlement_date",
              subject,
              report,
              comparison_status);
  CompareInteger(expected.net_cash,
                 actual.net_cash_delta_paise,
                 "net_cash_delta_paise",
                 subject,
                 report,
                 comparison_status);
}

bool SameMoney(quant::Money left, quant::Money right) {
  int64_t left_paise = 0;
  int64_t right_paise = 0;
  const bool left_valid = left.TryPaise(&left_paise);
  const bool right_valid = right.TryPaise(&right_paise);
  return left_valid == right_valid &&
         (!left_valid || left_paise == right_paise);
}

bool SameCosts(const quant::CostBreakdown& left,
               const quant::CostBreakdown& right) {
  return SameMoney(left.brokerage, right.brokerage) &&
         SameMoney(left.stt, right.stt) &&
         SameMoney(left.exchange_fee, right.exchange_fee) &&
         SameMoney(left.gst, right.gst) && SameMoney(left.sebi, right.sebi) &&
         SameMoney(left.stamp, right.stamp) && SameMoney(left.dp, right.dp) &&
         SameMoney(left.slippage, right.slippage) &&
         SameMoney(left.total, right.total) && left.status == right.status &&
         left.version == right.version &&
         left.schedule_digest == right.schedule_digest &&
         left.settlement_key == right.settlement_key &&
         left.error == right.error;
}

bool SameFill(const accounting::BrokerFill& left,
              const accounting::BrokerFill& right) {
  return left.broker == right.broker &&
         left.execution_id == right.execution_id &&
         left.proposal_id == right.proposal_id &&
         left.legal_entity == right.legal_entity &&
         left.account_id == right.account_id &&
         left.canonical_instrument_id == right.canonical_instrument_id &&
         left.side == right.side && left.quantity == right.quantity &&
         left.price_paise == right.price_paise &&
         left.fees_paise == right.fees_paise &&
         left.occurred_at_utc_ns == right.occurred_at_utc_ns &&
         left.recorded_at_utc_ns == right.recorded_at_utc_ns &&
         left.raw_evidence_sha256 == right.raw_evidence_sha256;
}

bool SameEntry(const accounting::AccountingEntry& left,
               const accounting::AccountingEntry& right) {
  if (!SameFill(left.fill, right.fill) ||
      left.fill_sha256 != right.fill_sha256 ||
      left.entry_id != right.entry_id ||
      left.gross_paise != right.gross_paise ||
      left.entry_sha256 != right.entry_sha256 ||
      left.postings.size() != right.postings.size()) {
    return false;
  }
  for (std::size_t i = 0; i < left.postings.size(); ++i) {
    const auto& a = left.postings[i];
    const auto& b = right.postings[i];
    if (a.posting_id != b.posting_id || a.role != b.role ||
        a.account != b.account || a.unit_kind != b.unit_kind ||
        a.unit != b.unit || a.type != b.type || a.amount != b.amount) {
      return false;
    }
  }
  return true;
}

bool SameExpected(const ExpectedTrade& left, const ExpectedTrade& right) {
  return SameEntry(left.entry, right.entry) &&
         SameCosts(left.costs, right.costs) &&
         left.settlement_date == right.settlement_date;
}

bool SameNote(const ContractNoteTrade& left, const ContractNoteTrade& right) {
  return SameFill(left.fill, right.fill) &&
         left.gross_paise == right.gross_paise &&
         SameCosts(left.charges, right.charges) &&
         left.schedule_id == right.schedule_id &&
         left.schedule_version == right.schedule_version &&
         left.settlement_date == right.settlement_date &&
         left.net_cash_delta_paise == right.net_cash_delta_paise &&
         left.evidence_sha256 == right.evidence_sha256;
}

SettlementKey ExpectedKey(const ExpectedTrade& trade) {
  return SettlementKey{trade.entry.fill.legal_entity,
                       trade.entry.fill.account_id,
                       trade.entry.fill.canonical_instrument_id,
                       trade.settlement_date};
}

std::string SettlementSubject(const SettlementKey& key) {
  return key.legal_entity + "|" + key.account_id + "|" +
         key.canonical_instrument_id + "|" + key.settlement_date;
}

bool ValidateSettlementKey(const SettlementKey& key, std::string* error) {
  if (!IsToken(key.legal_entity) || !IsToken(key.account_id) ||
      !IsToken(key.canonical_instrument_id)) {
    *error = "settlement identities must be non-empty printable ASCII tokens";
    return false;
  }
  if (!IsCanonicalDate(key.settlement_date)) {
    *error = "settlement date is not canonical";
    return false;
  }
  return true;
}

struct SettlementGroup {
  bool expected_present = false;
  bool expected_started = false;
  bool expected_settlement_complete = true;
  bool expected_dp_complete = true;
  bool duplicate_reported = false;
  int64_t expected_cash = 0;
  int64_t expected_position = 0;
  int64_t expected_dp = 0;

  bool actual_settlement_present = false;
  bool actual_settlement_started = false;
  bool actual_settlement_complete = true;
  int64_t actual_cash = 0;
  int64_t actual_position = 0;

  bool actual_dp_present = false;
  bool actual_dp_started = false;
  bool actual_dp_complete = true;
  int64_t actual_dp = 0;

  Status settlement_status = Status::kMatched;
  Status dp_status = Status::kMatched;
};

void AddSettlementDifference(ReconciliationReport* report,
                             SettlementComparison* comparison,
                             DifferenceCode code,
                             Status status,
                             std::string_view field,
                             std::string_view expected,
                             std::string_view actual,
                             std::string_view detail) {
  AddDifference(report,
                code,
                status,
                SettlementSubject(comparison->key),
                field,
                expected,
                actual,
                detail,
                &comparison->status);
}

void AddDpDifference(ReconciliationReport* report,
                     DpComparison* comparison,
                     DifferenceCode code,
                     Status status,
                     std::string_view field,
                     std::string_view expected,
                     std::string_view actual,
                     std::string_view detail) {
  AddDifference(report,
                code,
                status,
                SettlementSubject(comparison->key),
                field,
                expected,
                actual,
                detail,
                &comparison->status);
}

}

bool ValidateExpectedAccountingCosts(const quant::CostBreakdown& costs,
                                     std::string* error) {
  std::string discarded;
  std::string* destination = error == nullptr ? &discarded : error;
  ChargeValues values;
  bool overflow = false;
  if (!ReadCharges(costs, &values, destination, &overflow, false)) {
    return false;
  }
  return true;
}

bool ValidateAssessedContractNoteCharges(
    const quant::ChargeSchedule& schedule,
    const ContractNoteTrade& trade,
    const quant::BrokerChargeEvidence& evidence,
    std::string* error) {
  std::string discarded;
  std::string* destination = error == nullptr ? &discarded : error;
  return ReadAssessedContractNoteCharges(
      schedule, trade, evidence, nullptr, destination);
}

std::optional<VerifiedContractNote> VerifyContractNote(
    const quant::ChargeSchedule& schedule,
    const ContractNoteTrade& trade,
    const std::string& source_artifact_id,
    const quant::BrokerChargeEvidence& evidence,
    const QualifiedContractNoteVerifier& verifier,
    std::string* error) {
  std::string discarded;
  std::string* destination = error == nullptr ? &discarded : error;
  if (!IsToken(source_artifact_id)) {
    *destination = "contract-note source artifact identity is invalid";
    return std::nullopt;
  }
  if (!ReadAssessedContractNoteCharges(
          schedule, trade, evidence, nullptr, destination)) {
    return std::nullopt;
  }
  try {
    if (!verifier.Verify(
            schedule, trade, source_artifact_id, evidence, destination)) {
      if (destination->empty()) {
        *destination = "qualified contract-note evidence was rejected";
      }
      return std::nullopt;
    }
  } catch (const std::exception& exception) {
    *destination = exception.what();
    return std::nullopt;
  }
  return VerifiedContractNote(schedule, trade, source_artifact_id, evidence);
}

const char* StatusName(Status status) noexcept {
  switch (status) {
    case Status::kMatched:
      return "MATCHED";
    case Status::kMismatch:
      return "MISMATCH";
    case Status::kIncomplete:
      return "INCOMPLETE";
  }
  return "INVALID";
}

const char* DifferenceCodeName(DifferenceCode code) noexcept {
  switch (code) {
    case DifferenceCode::kMalformedEvidence:
      return "MALFORMED_EVIDENCE";
    case DifferenceCode::kArithmeticOverflow:
      return "ARITHMETIC_OVERFLOW";
    case DifferenceCode::kMissingExpectedEvidence:
      return "MISSING_EXPECTED_EVIDENCE";
    case DifferenceCode::kMissingContractNoteTrade:
      return "MISSING_CONTRACT_NOTE_TRADE";
    case DifferenceCode::kUnexpectedContractNoteTrade:
      return "UNEXPECTED_CONTRACT_NOTE_TRADE";
    case DifferenceCode::kDuplicateExpectedTrade:
      return "DUPLICATE_EXPECTED_TRADE";
    case DifferenceCode::kDuplicateContractNoteTrade:
      return "DUPLICATE_CONTRACT_NOTE_TRADE";
    case DifferenceCode::kConflictingEvidence:
      return "CONFLICTING_EVIDENCE";
    case DifferenceCode::kTradeMismatch:
      return "TRADE_MISMATCH";
    case DifferenceCode::kMissingSettlement:
      return "MISSING_SETTLEMENT";
    case DifferenceCode::kUnexpectedSettlement:
      return "UNEXPECTED_SETTLEMENT";
    case DifferenceCode::kSettlementCashMismatch:
      return "SETTLEMENT_CASH_MISMATCH";
    case DifferenceCode::kSettlementPositionMismatch:
      return "SETTLEMENT_POSITION_MISMATCH";
    case DifferenceCode::kMissingDpStatement:
      return "MISSING_DP_STATEMENT";
    case DifferenceCode::kUnexpectedDpStatement:
      return "UNEXPECTED_DP_STATEMENT";
    case DifferenceCode::kDpAmountMismatch:
      return "DP_AMOUNT_MISMATCH";
  }
  return "INVALID";
}

ReconciliationReport Reconcile(
    const std::vector<ExpectedTrade>& expected_trades,
    const std::vector<VerifiedContractNote>& contract_note_trades,
    const std::vector<SettlementStatementLine>& settlement_statement_lines,
    const std::vector<DpStatementLine>& dp_statement_lines) {
  ReconciliationReport report;
  report.status = Status::kMatched;
  if (expected_trades.empty()) {
    AddDifference(&report,
                  DifferenceCode::kMissingExpectedEvidence,
                  Status::kIncomplete,
                  "input",
                  "expected_trades",
                  "present",
                  "missing",
                  "no independent accounting trades were supplied",
                  nullptr);
  }
  if (contract_note_trades.empty()) {
    AddDifference(&report,
                  DifferenceCode::kMissingContractNoteTrade,
                  Status::kIncomplete,
                  "input",
                  "contract_note_trades",
                  "present",
                  "missing",
                  "no contract-note trades were supplied",
                  nullptr);
  }

  std::vector<ExpectedEvaluation> expected;
  expected.reserve(expected_trades.size());
  std::map<TradeKey, std::vector<std::size_t>> expected_by_key;
  for (const auto& trade : expected_trades) {
    expected.push_back(EvaluateExpected(trade));
    expected_by_key[{trade.entry.fill.broker, trade.entry.fill.execution_id}]
        .push_back(expected.size() - 1);
  }
  std::vector<NoteEvaluation> notes;
  notes.reserve(contract_note_trades.size());
  std::map<TradeKey, std::vector<std::size_t>> notes_by_key;
  for (const auto& note : contract_note_trades) {
    notes.push_back(EvaluateNote(note));
    notes_by_key[{note.trade().fill.broker, note.trade().fill.execution_id}]
        .push_back(notes.size() - 1);
  }

  std::set<TradeKey> trade_keys;
  for (const auto& [key, indices] : expected_by_key) {
    (void)indices;
    trade_keys.insert(key);
  }
  for (const auto& [key, indices] : notes_by_key) {
    (void)indices;
    trade_keys.insert(key);
  }

  for (const auto& key : trade_keys) {
    TradeComparison comparison;
    comparison.broker = key.first;
    comparison.execution_id = key.second;
    comparison.status = Status::kMatched;
    static const std::vector<std::size_t> kNoIndices;
    const auto expected_found = expected_by_key.find(key);
    const auto note_found = notes_by_key.find(key);
    const auto& expected_indices = expected_found == expected_by_key.end()
                                       ? kNoIndices
                                       : expected_found->second;
    const auto& note_indices =
        note_found == notes_by_key.end() ? kNoIndices : note_found->second;

    for (std::size_t i = 0; i < expected_indices.size(); ++i) {
      const ExpectedEvaluation& evaluation = expected[expected_indices[i]];
      const std::string subject = ExpectedSubject(key, i);
      if (!evaluation.valid) {
        AddEvaluationError(evaluation.error_code,
                           evaluation.error_field,
                           evaluation.error_detail,
                           subject,
                           &report,
                           &comparison.status);
      } else {
        CheckExpectedInternalConsistency(
            evaluation, subject, &report, &comparison.status);
      }
      if (i != 0) {
        AddDifference(&report,
                      DifferenceCode::kDuplicateExpectedTrade,
                      Status::kIncomplete,
                      subject,
                      "expected_trade",
                      "unique",
                      "duplicate",
                      "duplicate accounting execution identity",
                      &comparison.status);
        const ExpectedTrade& first = *expected[expected_indices[0]].source;
        if (!SameExpected(first, *evaluation.source)) {
          AddDifference(
              &report,
              DifferenceCode::kConflictingEvidence,
              Status::kIncomplete,
              subject,
              "expected_trade",
              "occurrence 0",
              "occurrence " + std::to_string(i),
              "duplicate accounting identities have different contents",
              &comparison.status);
        }
      }
    }
    for (std::size_t i = 0; i < note_indices.size(); ++i) {
      const NoteEvaluation& evaluation = notes[note_indices[i]];
      const std::string subject = NoteSubject(key, i);
      if (!evaluation.valid) {
        AddEvaluationError(evaluation.error_code,
                           evaluation.error_field,
                           evaluation.error_detail,
                           subject,
                           &report,
                           &comparison.status);
      }
      if (i != 0) {
        AddDifference(&report,
                      DifferenceCode::kDuplicateContractNoteTrade,
                      Status::kIncomplete,
                      subject,
                      "contract_note_trade",
                      "unique",
                      "duplicate",
                      "duplicate contract-note execution identity",
                      &comparison.status);
        const ContractNoteTrade& first = *notes[note_indices[0]].source;
        if (!SameNote(first, *evaluation.source)) {
          const char* field =
              first.evidence_sha256 == evaluation.source->evidence_sha256
                  ? "contract_note_trade"
                  : "evidence_sha256";
          AddDifference(
              &report,
              DifferenceCode::kConflictingEvidence,
              Status::kIncomplete,
              subject,
              field,
              first.evidence_sha256,
              evaluation.source->evidence_sha256,
              "duplicate contract-note identities have different contents",
              &comparison.status);
        }
      }
    }

    if (expected_indices.empty()) {
      for (std::size_t i = 0; i < note_indices.size(); ++i) {
        AddDifference(&report,
                      DifferenceCode::kUnexpectedContractNoteTrade,
                      Status::kMismatch,
                      NoteSubject(key, i),
                      "contract_note_trade",
                      "expected trade",
                      "extra trade",
                      "contract-note trade has no independent accounting trade",
                      &comparison.status);
      }
    } else if (note_indices.empty()) {
      for (std::size_t i = 0; i < expected_indices.size(); ++i) {
        AddDifference(&report,
                      DifferenceCode::kMissingContractNoteTrade,
                      Status::kIncomplete,
                      ExpectedSubject(key, i),
                      "contract_note_trade",
                      "present",
                      "missing",
                      "accounting trade has no contract-note trade",
                      &comparison.status);
      }
    } else {
      const NoteEvaluation& first_note = notes[note_indices[0]];
      for (std::size_t i = 0; i < expected_indices.size(); ++i) {
        const ExpectedEvaluation& wanted = expected[expected_indices[i]];
        if (wanted.valid && first_note.valid) {
          CompareTrades(wanted,
                        first_note,
                        ExpectedSubject(key, i),
                        &report,
                        &comparison.status);
        }
      }
      const ExpectedEvaluation& first_expected = expected[expected_indices[0]];
      for (std::size_t i = 1; i < note_indices.size(); ++i) {
        const NoteEvaluation& actual = notes[note_indices[i]];
        if (first_expected.valid && actual.valid) {
          CompareTrades(first_expected,
                        actual,
                        NoteSubject(key, i),
                        &report,
                        &comparison.status);
        }
      }
    }
    report.trades.push_back(std::move(comparison));
  }

  std::map<SettlementKey, SettlementGroup> groups;
  for (std::size_t i = 0; i < expected.size(); ++i) {
    const ExpectedEvaluation& evaluation = expected[i];
    if (!evaluation.valid) {
      continue;
    }
    const ExpectedTrade& source = *evaluation.source;
    const SettlementKey key = ExpectedKey(source);
    const std::string subject = SettlementSubject(key);
    SettlementGroup& group = groups[key];
    group.expected_present = true;
    if (!group.expected_started) {
      group.expected_started = true;
      group.expected_cash = 0;
      group.expected_position = 0;
      group.expected_dp = 0;
    }
    const TradeKey trade_key{source.entry.fill.broker,
                             source.entry.fill.execution_id};
    if (expected_by_key[trade_key].size() != 1) {
      group.expected_settlement_complete = false;
      group.expected_dp_complete = false;
      if (!group.duplicate_reported) {
        group.duplicate_reported = true;
        AddDifference(&report,
                      DifferenceCode::kDuplicateExpectedTrade,
                      Status::kIncomplete,
                      subject,
                      "settlement_expected",
                      "unique trades",
                      "duplicate trades",
                      "duplicate accounting identities prevent a unique "
                      "settlement expectation",
                      &group.settlement_status);
        UpdateStatus(&group.dp_status, Status::kIncomplete);
      }
      continue;
    }
    if (group.expected_settlement_complete) {
      int64_t next_cash = 0;
      int64_t next_position = 0;
      const bool cash_ok =
          CheckedAdd(group.expected_cash, evaluation.net_cash, &next_cash);
      bool position_ok = false;
      if (source.entry.fill.side == accounting::BrokerFill::Side::kBuy) {
        position_ok = CheckedAdd(group.expected_position,
                                 source.entry.fill.quantity,
                                 &next_position);
      } else {
        position_ok = CheckedSubtract(group.expected_position,
                                      source.entry.fill.quantity,
                                      &next_position);
      }
      if (!cash_ok) {
        AddDifference(&report,
                      DifferenceCode::kArithmeticOverflow,
                      Status::kIncomplete,
                      subject,
                      "expected_cash_delta_paise",
                      "representable",
                      "overflow",
                      "signed 64-bit expected settlement cash overflow",
                      &group.settlement_status);
      }
      if (!position_ok) {
        AddDifference(&report,
                      DifferenceCode::kArithmeticOverflow,
                      Status::kIncomplete,
                      subject,
                      "expected_position_delta",
                      "representable",
                      "overflow",
                      "signed 64-bit expected settlement position overflow",
                      &group.settlement_status);
      }
      if (cash_ok && position_ok) {
        group.expected_cash = next_cash;
        group.expected_position = next_position;
      } else {
        group.expected_settlement_complete = false;
      }
    }
    if (group.expected_dp_complete) {
      int64_t next_dp = 0;
      if (!CheckedAdd(group.expected_dp,
                      evaluation.charges.components[kDpComponent],
                      &next_dp)) {
        group.expected_dp_complete = false;
        AddDifference(&report,
                      DifferenceCode::kArithmeticOverflow,
                      Status::kIncomplete,
                      subject,
                      "expected_dp_paise",
                      "representable",
                      "overflow",
                      "signed 64-bit expected DP aggregation overflow",
                      &group.dp_status);
      } else {
        group.expected_dp = next_dp;
      }
    }
  }

  for (const auto& line : settlement_statement_lines) {
    std::string error;
    const std::string subject = SettlementSubject(line.key);
    if (!ValidateSettlementKey(line.key, &error)) {
      AddDifference(&report,
                    DifferenceCode::kMalformedEvidence,
                    Status::kIncomplete,
                    subject,
                    "settlement_statement",
                    "valid",
                    "invalid",
                    error,
                    nullptr);
      continue;
    }
    SettlementGroup& group = groups[line.key];
    if (!IsLowerHexSha256(line.evidence_sha256)) {
      AddDifference(&report,
                    DifferenceCode::kMalformedEvidence,
                    Status::kIncomplete,
                    subject,
                    "settlement_statement",
                    "valid",
                    "invalid",
                    "settlement statement evidence digest is malformed",
                    &group.settlement_status);
      continue;
    }
    group.actual_settlement_present = true;
    if (!group.actual_settlement_started) {
      group.actual_settlement_started = true;
      group.actual_cash = 0;
      group.actual_position = 0;
    }
    if (!group.actual_settlement_complete) {
      continue;
    }
    int64_t next_cash = 0;
    int64_t next_position = 0;
    const bool cash_ok =
        CheckedAdd(group.actual_cash, line.cash_delta_paise, &next_cash);
    const bool position_ok =
        CheckedAdd(group.actual_position, line.position_delta, &next_position);
    if (!cash_ok) {
      AddDifference(&report,
                    DifferenceCode::kArithmeticOverflow,
                    Status::kIncomplete,
                    subject,
                    "actual_cash_delta_paise",
                    "representable",
                    "overflow",
                    "signed 64-bit actual settlement cash overflow",
                    &group.settlement_status);
    }
    if (!position_ok) {
      AddDifference(&report,
                    DifferenceCode::kArithmeticOverflow,
                    Status::kIncomplete,
                    subject,
                    "actual_position_delta",
                    "representable",
                    "overflow",
                    "signed 64-bit actual settlement position overflow",
                    &group.settlement_status);
    }
    if (cash_ok && position_ok) {
      group.actual_cash = next_cash;
      group.actual_position = next_position;
    } else {
      group.actual_settlement_complete = false;
    }
  }

  for (const auto& line : dp_statement_lines) {
    std::string error;
    const std::string subject = SettlementSubject(line.key);
    if (!ValidateSettlementKey(line.key, &error)) {
      AddDifference(&report,
                    DifferenceCode::kMalformedEvidence,
                    Status::kIncomplete,
                    subject,
                    "dp_statement",
                    "valid",
                    "invalid",
                    error,
                    nullptr);
      continue;
    }
    SettlementGroup& group = groups[line.key];
    if (!IsLowerHexSha256(line.evidence_sha256) || line.dp_paise < 0) {
      AddDifference(&report,
                    DifferenceCode::kMalformedEvidence,
                    Status::kIncomplete,
                    subject,
                    "dp_statement",
                    "valid",
                    "invalid",
                    "DP statement amount or evidence digest is malformed",
                    &group.dp_status);
      continue;
    }
    group.actual_dp_present = true;
    if (!group.actual_dp_started) {
      group.actual_dp_started = true;
      group.actual_dp = 0;
    }
    if (!group.actual_dp_complete) {
      continue;
    }
    int64_t next_dp = 0;
    if (!CheckedAdd(group.actual_dp, line.dp_paise, &next_dp)) {
      group.actual_dp_complete = false;
      AddDifference(&report,
                    DifferenceCode::kArithmeticOverflow,
                    Status::kIncomplete,
                    subject,
                    "actual_dp_paise",
                    "representable",
                    "overflow",
                    "signed 64-bit actual DP aggregation overflow",
                    &group.dp_status);
    } else {
      group.actual_dp = next_dp;
    }
  }

  for (auto& [key, group] : groups) {
    if (group.expected_present || group.actual_settlement_present) {
      SettlementComparison comparison;
      comparison.key = key;
      comparison.status = group.settlement_status;
      if (group.expected_present && group.expected_settlement_complete) {
        comparison.expected_cash_delta_paise = group.expected_cash;
        comparison.expected_position_delta = group.expected_position;
      }
      if (group.actual_settlement_present && group.actual_settlement_complete) {
        comparison.actual_cash_delta_paise = group.actual_cash;
        comparison.actual_position_delta = group.actual_position;
      }
      if (!group.expected_present) {
        AddSettlementDifference(
            &report,
            &comparison,
            DifferenceCode::kUnexpectedSettlement,
            Status::kMismatch,
            "settlement",
            "expected settlement",
            "extra settlement",
            "settlement statement has no independent expected group");
      } else if (!group.actual_settlement_present) {
        AddSettlementDifference(&report,
                                &comparison,
                                DifferenceCode::kMissingSettlement,
                                Status::kIncomplete,
                                "settlement",
                                "present",
                                "missing",
                                "expected group has no settlement statement");
      }
      if (comparison.expected_cash_delta_paise.has_value() &&
          comparison.actual_cash_delta_paise.has_value() &&
          comparison.expected_position_delta.has_value() &&
          comparison.actual_position_delta.has_value()) {
        int64_t cash_difference = 0;
        if (!CheckedSubtract(*comparison.actual_cash_delta_paise,
                             *comparison.expected_cash_delta_paise,
                             &cash_difference)) {
          AddSettlementDifference(
              &report,
              &comparison,
              DifferenceCode::kArithmeticOverflow,
              Status::kIncomplete,
              "cash_difference_paise",
              "representable",
              "overflow",
              "signed 64-bit settlement cash difference overflow");
        } else {
          comparison.cash_difference_paise = cash_difference;
          if (cash_difference != 0) {
            AddSettlementDifference(
                &report,
                &comparison,
                DifferenceCode::kSettlementCashMismatch,
                Status::kMismatch,
                "cash_delta_paise",
                std::to_string(*comparison.expected_cash_delta_paise),
                std::to_string(*comparison.actual_cash_delta_paise),
                "actual minus expected is " + std::to_string(cash_difference));
          }
        }
        int64_t position_difference = 0;
        if (!CheckedSubtract(*comparison.actual_position_delta,
                             *comparison.expected_position_delta,
                             &position_difference)) {
          AddSettlementDifference(
              &report,
              &comparison,
              DifferenceCode::kArithmeticOverflow,
              Status::kIncomplete,
              "position_difference",
              "representable",
              "overflow",
              "signed 64-bit settlement position difference overflow");
        } else {
          comparison.position_difference = position_difference;
          if (position_difference != 0) {
            AddSettlementDifference(
                &report,
                &comparison,
                DifferenceCode::kSettlementPositionMismatch,
                Status::kMismatch,
                "position_delta",
                std::to_string(*comparison.expected_position_delta),
                std::to_string(*comparison.actual_position_delta),
                "actual minus expected is " +
                    std::to_string(position_difference));
          }
        }
      }
      report.settlements.push_back(std::move(comparison));
    }

    const bool dp_expected_nonzero = group.expected_present &&
                                     group.expected_dp_complete &&
                                     group.expected_dp != 0;
    if (!group.actual_dp_present && !dp_expected_nonzero) {
      continue;
    }
    DpComparison dp_comparison;
    dp_comparison.key = key;
    dp_comparison.status = group.dp_status;
    if (group.expected_present && group.expected_dp_complete) {
      dp_comparison.expected_dp_paise = group.expected_dp;
    }
    if (group.actual_dp_present && group.actual_dp_complete) {
      dp_comparison.actual_dp_paise = group.actual_dp;
    }
    if (!group.expected_present) {
      AddDpDifference(&report,
                      &dp_comparison,
                      DifferenceCode::kUnexpectedDpStatement,
                      Status::kMismatch,
                      "dp_statement",
                      "expected DP charge",
                      "extra statement",
                      "DP statement has no independent expected group");
    } else if (!group.actual_dp_present && dp_expected_nonzero) {
      AddDpDifference(&report,
                      &dp_comparison,
                      DifferenceCode::kMissingDpStatement,
                      Status::kIncomplete,
                      "dp_statement",
                      "present",
                      "missing",
                      "non-zero expected DP charge has no statement");
    }
    if (dp_comparison.expected_dp_paise.has_value() &&
        dp_comparison.actual_dp_paise.has_value()) {
      int64_t difference = 0;
      if (!CheckedSubtract(*dp_comparison.actual_dp_paise,
                           *dp_comparison.expected_dp_paise,
                           &difference)) {
        AddDpDifference(&report,
                        &dp_comparison,
                        DifferenceCode::kArithmeticOverflow,
                        Status::kIncomplete,
                        "difference_paise",
                        "representable",
                        "overflow",
                        "signed 64-bit DP difference overflow");
      } else {
        dp_comparison.difference_paise = difference;
        if (difference != 0) {
          AddDpDifference(
              &report,
              &dp_comparison,
              DifferenceCode::kDpAmountMismatch,
              Status::kMismatch,
              "dp_paise",
              std::to_string(*dp_comparison.expected_dp_paise),
              std::to_string(*dp_comparison.actual_dp_paise),
              "actual minus expected is " + std::to_string(difference));
        }
      }
    }
    report.dp_charges.push_back(std::move(dp_comparison));
  }
  return report;
}

}
}
