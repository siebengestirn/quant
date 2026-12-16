#ifndef NIRNAY_RECONCILIATION_HPP_
#define NIRNAY_RECONCILIATION_HPP_

#include "accounting.hpp"

#include <compare>
#include <cstdint>
#include <optional>
#include <string>
#include <vector>

namespace nirnay {
namespace reconciliation {

enum class Status { kMatched, kMismatch, kIncomplete };

const char* StatusName(Status status) noexcept;

enum class DifferenceCode {
  kMalformedEvidence,
  kArithmeticOverflow,
  kMissingExpectedEvidence,
  kMissingContractNoteTrade,
  kUnexpectedContractNoteTrade,
  kDuplicateExpectedTrade,
  kDuplicateContractNoteTrade,
  kConflictingEvidence,
  kTradeMismatch,
  kMissingSettlement,
  kUnexpectedSettlement,
  kSettlementCashMismatch,
  kSettlementPositionMismatch,
  kMissingDpStatement,
  kUnexpectedDpStatement,
  kDpAmountMismatch,
};

const char* DifferenceCodeName(DifferenceCode code) noexcept;

struct ExpectedTrade {
  accounting::AccountingEntry entry;
  quant::CostBreakdown costs;
  std::string settlement_date;
};

struct ContractNoteTrade {
  accounting::BrokerFill fill;
  int64_t gross_paise = 0;
  quant::CostBreakdown charges;
  std::string schedule_id;
  int64_t schedule_version = 0;
  std::string settlement_date;
  int64_t net_cash_delta_paise = 0;
  std::string evidence_sha256;
};

struct SettlementKey {
  std::string legal_entity;
  std::string account_id;
  std::string canonical_instrument_id;
  std::string settlement_date;

  auto operator<=>(const SettlementKey&) const = default;
};

struct SettlementStatementLine {
  SettlementKey key;
  int64_t cash_delta_paise = 0;
  int64_t position_delta = 0;
  std::string evidence_sha256;
};

struct DpStatementLine {
  SettlementKey key;
  int64_t dp_paise = 0;
  std::string evidence_sha256;
};

struct Difference {
  DifferenceCode code = DifferenceCode::kMalformedEvidence;
  Status status = Status::kIncomplete;
  std::string subject;
  std::string field;
  std::string expected;
  std::string actual;
  std::string detail;
};

struct TradeComparison {
  std::string broker;
  std::string execution_id;
  Status status = Status::kIncomplete;
};

struct SettlementComparison {
  SettlementKey key;
  Status status = Status::kIncomplete;
  std::optional<int64_t> expected_cash_delta_paise;
  std::optional<int64_t> actual_cash_delta_paise;
  std::optional<int64_t> cash_difference_paise;
  std::optional<int64_t> expected_position_delta;
  std::optional<int64_t> actual_position_delta;
  std::optional<int64_t> position_difference;
};

struct DpComparison {
  SettlementKey key;
  Status status = Status::kIncomplete;
  std::optional<int64_t> expected_dp_paise;
  std::optional<int64_t> actual_dp_paise;
  std::optional<int64_t> difference_paise;
};

struct ReconciliationReport {
  Status status = Status::kIncomplete;
  std::vector<TradeComparison> trades;
  std::vector<SettlementComparison> settlements;
  std::vector<DpComparison> dp_charges;
  std::vector<Difference> differences;
};

ReconciliationReport Reconcile(
    const std::vector<ExpectedTrade>& expected_trades,
    const std::vector<ContractNoteTrade>& contract_note_trades,
    const std::vector<SettlementStatementLine>& settlement_statement_lines,
    const std::vector<DpStatementLine>& dp_statement_lines);

}
}

#endif
