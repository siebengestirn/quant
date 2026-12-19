#include "reconciliation.hpp"

#include <algorithm>
#include <array>
#include <cstdint>
#include <exception>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

using nirnay::accounting::BrokerFill;
using nirnay::reconciliation::ContractNoteTrade;
using nirnay::reconciliation::Difference;
using nirnay::reconciliation::DifferenceCode;
using nirnay::reconciliation::DpComparison;
using nirnay::reconciliation::DpStatementLine;
using nirnay::reconciliation::ExpectedTrade;
using nirnay::reconciliation::ReconciliationReport;
using nirnay::reconciliation::SettlementComparison;
using nirnay::reconciliation::SettlementStatementLine;
using nirnay::reconciliation::Status;
using nirnay::reconciliation::TradeComparison;
using nirnay::reconciliation::VerifiedContractNote;

int checks = 0;
int failures = 0;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

void SetCostComponents(ExpectedTrade* trade,
                       const std::array<int64_t, 8>& amounts) {
  trade->costs.brokerage = quant::Money::FromPaise(amounts[0]);
  trade->costs.stt = quant::Money::FromPaise(amounts[1]);
  trade->costs.exchange_fee = quant::Money::FromPaise(amounts[2]);
  trade->costs.gst = quant::Money::FromPaise(amounts[3]);
  trade->costs.sebi = quant::Money::FromPaise(amounts[4]);
  trade->costs.stamp = quant::Money::FromPaise(amounts[5]);
  trade->costs.dp = quant::Money::FromPaise(amounts[6]);
  trade->costs.slippage = quant::Money::FromPaise(amounts[7]);
  int64_t total = 0;
  for (const int64_t amount : amounts) {
    total += amount;
  }
  trade->costs.total = quant::Money::FromPaise(total);
  trade->entry.fill.fees_paise = total;
  trade->costs.settlement_key.clear();
  if (amounts[6] != 0) {
    trade->costs.settlement_key = trade->settlement_date + "|" +
                                  trade->entry.fill.canonical_instrument_id;
  }
  nirnay::accounting::AccountingEntry canonical;
  std::string error;
  if (nirnay::accounting::BuildAccountingEntry(
          trade->entry.fill, &canonical, &error)) {
    trade->entry = canonical;
  }
}

ExpectedTrade MakeExpected(BrokerFill::Side side,
                           const std::string& execution_id = "execution-0001") {
  ExpectedTrade trade;
  trade.entry.fill.broker = "upstox";
  trade.entry.fill.execution_id = execution_id;
  trade.entry.fill.proposal_id = "proposal-0001";
  trade.entry.fill.legal_entity = "legal-entity";
  trade.entry.fill.account_id = "account-0001";
  trade.entry.fill.canonical_instrument_id = "NSE-CASH-RELIANCE";
  trade.entry.fill.side = side;
  trade.entry.fill.quantity = 7;
  trade.entry.fill.price_paise = 12345;
  trade.entry.fill.occurred_at_utc_ns = 1750000000000000000LL;
  trade.entry.fill.recorded_at_utc_ns = trade.entry.fill.occurred_at_utc_ns + 1;
  trade.entry.fill.raw_evidence_sha256 = std::string(64, 'a');
  trade.entry.fill_sha256 = std::string(64, 'b');
  trade.entry.entry_id = "entry-" + execution_id;
  trade.entry.gross_paise =
      trade.entry.fill.quantity * trade.entry.fill.price_paise;
  trade.entry.entry_sha256 = std::string(64, 'c');
  trade.settlement_date = "2026-06-02";
  trade.costs.status = quant::CalculationStatus::kCalculated;
  trade.costs.version = "schedule-1@7";
  trade.costs.schedule_digest = std::string(64, 'd');
  const int64_t dp = side == BrokerFill::Side::kSell ? 19 : 0;
  SetCostComponents(&trade, {28, 12, 13, 14, 15, 16, dp, 0});
  return trade;
}

int64_t ExpectedNetCash(const ExpectedTrade& trade) {
  const int64_t gross =
      trade.entry.fill.quantity * trade.entry.fill.price_paise;
  const int64_t fees = trade.costs.total.paise();
  if (trade.entry.fill.side == BrokerFill::Side::kBuy) {
    return -gross - fees;
  }
  return gross - fees;
}

ContractNoteTrade MakeNote(const ExpectedTrade& expected) {
  ContractNoteTrade note;
  note.fill = expected.entry.fill;
  note.gross_paise =
      expected.entry.fill.quantity * expected.entry.fill.price_paise;
  note.charges = expected.costs;
  note.charges.status = quant::CalculationStatus::kAssessed;
  note.schedule_id = "schedule-1";
  note.schedule_version = 7;
  note.settlement_date = expected.settlement_date;
  note.net_cash_delta_paise = ExpectedNetCash(expected);
  note.evidence_sha256 = std::string(64, 'e');
  return note;
}

SettlementStatementLine MakeSettlementLine(const ExpectedTrade& expected) {
  SettlementStatementLine line;
  line.key.legal_entity = expected.entry.fill.legal_entity;
  line.key.account_id = expected.entry.fill.account_id;
  line.key.canonical_instrument_id =
      expected.entry.fill.canonical_instrument_id;
  line.key.settlement_date = expected.settlement_date;
  line.cash_delta_paise = ExpectedNetCash(expected);
  line.position_delta = expected.entry.fill.quantity;
  if (expected.entry.fill.side == BrokerFill::Side::kSell) {
    line.position_delta = -line.position_delta;
  }
  line.evidence_sha256 = std::string(64, 'f');
  return line;
}

DpStatementLine MakeDpLine(const ExpectedTrade& expected,
                           int64_t amount,
                           char evidence_byte = '0') {
  DpStatementLine line;
  line.key.legal_entity = expected.entry.fill.legal_entity;
  line.key.account_id = expected.entry.fill.account_id;
  line.key.canonical_instrument_id =
      expected.entry.fill.canonical_instrument_id;
  line.key.settlement_date = expected.settlement_date;
  line.dp_paise = amount;
  line.evidence_sha256 = std::string(64, evidence_byte);
  return line;
}

class TestContractNoteVerifier final
    : public nirnay::reconciliation::QualifiedContractNoteVerifier {
 public:
  explicit TestContractNoteVerifier(bool accept = true) : accept_(accept) {
  }

  bool Verify(const quant::ChargeSchedule&,
              const ContractNoteTrade&,
              const std::string&,
              const quant::BrokerChargeEvidence&,
              std::string* error) const override {
    if (!accept_ && error != nullptr) {
      *error = "synthetic test verifier rejected source authentication";
    }
    return accept_;
  }

 private:
  bool accept_;
};

quant::ChargeSchedule MakeVerifiedSchedule(const ContractNoteTrade& note) {
  quant::ChargeSchedule schedule;
  schedule.schedule_id = note.schedule_id;
  schedule.schedule_version = note.schedule_version;
  schedule.schedule_digest = note.charges.schedule_digest;
  schedule.evidence_qualification = "QUALIFIED_BROKER_EVIDENCE";
  return schedule;
}

quant::BrokerChargeEvidence MakeVerifiedEvidence(
    const ContractNoteTrade& note) {
  quant::BrokerChargeEvidence evidence;
  evidence.schedule_id = note.schedule_id;
  evidence.schedule_version = note.schedule_version;
  evidence.schedule_digest = note.charges.schedule_digest;
  evidence.raw_evidence_sha256 = note.evidence_sha256;
  const std::array<std::string_view, 7> names = {
      "BROKERAGE", "STT", "EXCHANGE", "GST", "SEBI", "STAMP", "DP"};
  const std::array<quant::Money, 7> amounts = {
      note.charges.brokerage,
      note.charges.stt,
      note.charges.exchange_fee,
      note.charges.gst,
      note.charges.sebi,
      note.charges.stamp,
      note.charges.dp,
  };
  for (std::size_t index = 0; index < names.size(); ++index) {
    quant::BrokerChargeLine line;
    line.charge_type = std::string(names[index]);
    line.amount = amounts[index];
    line.source_evidence_sha256 = note.evidence_sha256;
    evidence.lines.push_back(std::move(line));
  }
  return evidence;
}

VerifiedContractNote VerifyForTest(const ContractNoteTrade& note,
                                   bool verifier_accepts = true) {
  const quant::ChargeSchedule schedule = MakeVerifiedSchedule(note);
  const quant::BrokerChargeEvidence evidence = MakeVerifiedEvidence(note);
  const TestContractNoteVerifier verifier(verifier_accepts);
  std::string error;
  auto verified = nirnay::reconciliation::VerifyContractNote(
      schedule,
      note,
      "synthetic-contract-note-source-v1",
      evidence,
      verifier,
      &error);
  if (!verified.has_value()) {
    throw std::runtime_error("contract-note verification failed: " + error);
  }
  return *verified;
}

ReconciliationReport ReconcileEvidence(
    const std::vector<ExpectedTrade>& expected,
    const std::vector<ContractNoteTrade>& notes,
    const std::vector<SettlementStatementLine>& settlements,
    const std::vector<DpStatementLine>& dp_lines) {
  std::vector<VerifiedContractNote> verified;
  verified.reserve(notes.size());
  for (const ContractNoteTrade& note : notes) {
    verified.push_back(VerifyForTest(note));
  }
  return nirnay::reconciliation::Reconcile(
      expected, verified, settlements, dp_lines);
}

ReconciliationReport ReconcileOne(const ExpectedTrade& expected,
                                  const ContractNoteTrade& note) {
  const std::vector<SettlementStatementLine> settlements = {
      MakeSettlementLine(expected)};
  std::vector<DpStatementLine> dp_lines;
  const int64_t dp = expected.costs.dp.paise();
  if (dp != 0) {
    dp_lines.push_back(MakeDpLine(expected, dp));
  }
  return ReconcileEvidence({expected}, {note}, settlements, dp_lines);
}

bool HasCode(const ReconciliationReport& report, DifferenceCode code) {
  return std::ranges::any_of(
      report.differences,
      [code](const Difference& difference) { return difference.code == code; });
}

bool HasField(const ReconciliationReport& report, const std::string& field) {
  return std::ranges::any_of(report.differences,
                             [&field](const Difference& difference) {
                               return difference.field == field;
                             });
}

std::size_t CountField(const ReconciliationReport& report,
                       const std::string& field) {
  return static_cast<std::size_t>(std::ranges::count_if(
      report.differences, [&field](const Difference& difference) {
        return difference.field == field;
      }));
}

const TradeComparison* FindTrade(const ReconciliationReport& report,
                                 const std::string& execution_id) {
  for (const TradeComparison& trade : report.trades) {
    if (trade.execution_id == execution_id) {
      return &trade;
    }
  }
  return nullptr;
}

void TestMatchedBuyAndSell() {
  const ExpectedTrade buy = MakeExpected(BrokerFill::Side::kBuy);
  const ReconciliationReport buy_report = ReconcileOne(buy, MakeNote(buy));
  Check(buy_report.status == Status::kMatched &&
            buy_report.differences.empty() && buy_report.trades.size() == 1 &&
            buy_report.trades[0].status == Status::kMatched,
        "matched BUY has matched trade and overall statuses");
  Check(buy_report.settlements.size() == 1 &&
            buy_report.settlements[0].status == Status::kMatched &&
            buy_report.settlements[0].expected_cash_delta_paise == -86513 &&
            buy_report.settlements[0].actual_cash_delta_paise == -86513 &&
            buy_report.settlements[0].cash_difference_paise == 0 &&
            buy_report.settlements[0].expected_position_delta == 7 &&
            buy_report.settlements[0].actual_position_delta == 7 &&
            buy_report.settlements[0].position_difference == 0,
        "BUY cash is negative gross plus fees and quantity is positive");
  Check(buy_report.dp_charges.empty(),
        "zero expected and actual DP needs no statement comparison");

  const ExpectedTrade sell = MakeExpected(BrokerFill::Side::kSell);
  const ReconciliationReport sell_report = ReconcileOne(sell, MakeNote(sell));
  Check(sell_report.status == Status::kMatched &&
            sell_report.differences.empty() &&
            sell_report.trades[0].status == Status::kMatched,
        "matched SELL has matched trade and overall statuses");
  Check(sell_report.settlements.size() == 1 &&
            sell_report.settlements[0].expected_cash_delta_paise == 86298 &&
            sell_report.settlements[0].actual_cash_delta_paise == 86298 &&
            sell_report.settlements[0].cash_difference_paise == 0 &&
            sell_report.settlements[0].expected_position_delta == -7 &&
            sell_report.settlements[0].actual_position_delta == -7 &&
            sell_report.settlements[0].position_difference == 0,
        "SELL cash is gross minus fees and quantity is negative");
  Check(sell_report.dp_charges.size() == 1 &&
            sell_report.dp_charges[0].status == Status::kMatched &&
            sell_report.dp_charges[0].expected_dp_paise == 19 &&
            sell_report.dp_charges[0].actual_dp_paise == 19 &&
            sell_report.dp_charges[0].difference_paise == 0,
        "matched SELL reconciles its DP charge exactly");

  ContractNoteTrade wrong_gross = MakeNote(buy);
  ++wrong_gross.gross_paise;
  const ReconciliationReport gross_report = ReconcileOne(buy, wrong_gross);
  Check(gross_report.status == Status::kMismatch &&
            HasField(gross_report, "gross_paise"),
        "note gross cannot replace independently reconstructed gross");
  ContractNoteTrade wrong_net = MakeNote(buy);
  ++wrong_net.net_cash_delta_paise;
  const ReconciliationReport net_report = ReconcileOne(buy, wrong_net);
  Check(net_report.status == Status::kMismatch &&
            HasField(net_report, "net_cash_delta_paise"),
        "note net cash cannot replace independently reconstructed net cash");
}

void TestEveryChargeFieldMismatch() {
  struct ChargeCase {
    quant::Money quant::CostBreakdown::* member;
    const char* field;
  };
  const std::array<ChargeCase, 8> cases = {
      ChargeCase{&quant::CostBreakdown::brokerage, "brokerage_paise"},
      ChargeCase{&quant::CostBreakdown::stt, "stt_paise"},
      ChargeCase{&quant::CostBreakdown::exchange_fee, "exchange_fee_paise"},
      ChargeCase{&quant::CostBreakdown::gst, "gst_paise"},
      ChargeCase{&quant::CostBreakdown::sebi, "sebi_paise"},
      ChargeCase{&quant::CostBreakdown::stamp, "stamp_paise"},
      ChargeCase{&quant::CostBreakdown::dp, "dp_paise"},
      ChargeCase{&quant::CostBreakdown::total, "charge_total_paise"},
  };
  const ExpectedTrade expected = MakeExpected(BrokerFill::Side::kSell);
  for (const ChargeCase& charge_case : cases) {
    ContractNoteTrade note = MakeNote(expected);
    const int64_t prior = (note.charges.*(charge_case.member)).paise();
    note.charges.*(charge_case.member) = quant::Money::FromPaise(prior + 1);
    const ReconciliationReport report = ReconcileOne(expected, note);
    Check(report.status == Status::kMismatch &&
              HasField(report, charge_case.field),
          "every itemized charge field is compared independently");
    Check(
        report.settlements[0].status == Status::kMatched &&
            report.dp_charges[0].status == Status::kMatched,
        "note charge errors do not alter independent settlement expectations");
  }
}

void TestIdentityAndScheduleComparisons() {
  const ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  struct TextCase {
    std::string BrokerFill::* member;
    const char* field;
  };
  const std::array<TextCase, 4> identities = {
      TextCase{&BrokerFill::proposal_id, "proposal_id"},
      TextCase{&BrokerFill::legal_entity, "legal_entity"},
      TextCase{&BrokerFill::account_id, "account_id"},
      TextCase{&BrokerFill::canonical_instrument_id, "canonical_instrument_id"},
  };
  for (const TextCase& identity : identities) {
    ContractNoteTrade note = MakeNote(expected);
    note.fill.*(identity.member) = "changed-identity";
    const ReconciliationReport report = ReconcileOne(expected, note);
    Check(
        report.status == Status::kMismatch && HasField(report, identity.field),
        "trade identity fields are compared exactly");
  }

  ContractNoteTrade note = MakeNote(expected);
  note.fill.side = BrokerFill::Side::kSell;
  Check(HasField(ReconcileOne(expected, note), "side"),
        "trade side is compared");
  note = MakeNote(expected);
  ++note.fill.quantity;
  Check(HasField(ReconcileOne(expected, note), "quantity"),
        "trade quantity is compared");
  note = MakeNote(expected);
  ++note.fill.price_paise;
  Check(HasField(ReconcileOne(expected, note), "price_paise"),
        "trade price is compared");

  note = MakeNote(expected);
  note.schedule_id = "schedule-2";
  note.charges.version = "schedule-2@7";
  ReconciliationReport report = ReconcileOne(expected, note);
  Check(report.status == Status::kMismatch && HasField(report, "schedule_id"),
        "schedule ID mismatch is explicit");
  note = MakeNote(expected);
  note.schedule_version = 8;
  note.charges.version = "schedule-1@8";
  report = ReconcileOne(expected, note);
  Check(report.status == Status::kMismatch &&
            HasField(report, "schedule_version"),
        "schedule version mismatch is explicit");
  note = MakeNote(expected);
  note.charges.schedule_digest = std::string(64, '0');
  report = ReconcileOne(expected, note);
  Check(
      report.status == Status::kMismatch && HasField(report, "schedule_digest"),
      "schedule digest mismatch is explicit");
}

void TestDuplicateMissingAndExtraTrades() {
  const ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  const ContractNoteTrade note = MakeNote(expected);
  ReconciliationReport report = ReconcileOne(expected, note);
  Check(report.status == Status::kMatched, "duplicate fixture starts matched");

  report = ReconcileOne(expected, note);
  Check(report.trades.size() == 1, "single trade comparison has one identity");
  const ReconciliationReport duplicate = ReconcileEvidence(
      {expected}, {note, note}, {MakeSettlementLine(expected)}, {});
  Check(duplicate.status == Status::kIncomplete &&
            HasCode(duplicate, DifferenceCode::kDuplicateContractNoteTrade) &&
            duplicate.settlements[0].status == Status::kMatched,
        "identical duplicate notes are incomplete without double-counting "
        "settlement");

  ContractNoteTrade plus = note;
  ++plus.gross_paise;
  ContractNoteTrade minus = note;
  --minus.gross_paise;
  const ReconciliationReport conflicting = ReconcileEvidence(
      {expected}, {plus, minus}, {MakeSettlementLine(expected)}, {});
  Check(
      conflicting.status == Status::kIncomplete &&
          HasCode(conflicting, DifferenceCode::kDuplicateContractNoteTrade) &&
          HasCode(conflicting, DifferenceCode::kConflictingEvidence) &&
          CountField(conflicting, "gross_paise") == 2,
      "offsetting duplicate trade errors remain separate and cannot net away");

  const ReconciliationReport duplicate_expected = ReconcileEvidence(
      {expected, expected}, {note}, {MakeSettlementLine(expected)}, {});
  Check(duplicate_expected.status == Status::kIncomplete &&
            HasCode(duplicate_expected,
                    DifferenceCode::kDuplicateExpectedTrade) &&
            duplicate_expected.settlements[0].status == Status::kIncomplete &&
            !duplicate_expected.settlements[0]
                 .expected_cash_delta_paise.has_value(),
        "duplicate expected evidence prevents a unique settlement expectation");

  const ReconciliationReport missing =
      ReconcileEvidence({expected}, {}, {MakeSettlementLine(expected)}, {});
  Check(missing.status == Status::kIncomplete &&
            HasCode(missing, DifferenceCode::kMissingContractNoteTrade),
        "missing contract-note trade is incomplete");

  const ExpectedTrade other_expected =
      MakeExpected(BrokerFill::Side::kBuy, "execution-0002");
  const ReconciliationReport extra =
      ReconcileEvidence({expected},
                        {note, MakeNote(other_expected)},
                        {MakeSettlementLine(expected)},
                        {});
  const TradeComparison* original_comparison =
      FindTrade(extra, "execution-0001");
  const TradeComparison* extra_comparison = FindTrade(extra, "execution-0002");
  Check(
      extra.status == Status::kMismatch &&
          HasCode(extra, DifferenceCode::kUnexpectedContractNoteTrade) &&
          original_comparison != nullptr && extra_comparison != nullptr &&
          original_comparison->status == Status::kMatched &&
          extra_comparison->status == Status::kMismatch,
      "extra note is an explicit mismatch and does not poison matched trades");
}

void TestDpAggregation() {
  ExpectedTrade first = MakeExpected(BrokerFill::Side::kSell, "execution-0001");
  ExpectedTrade second =
      MakeExpected(BrokerFill::Side::kSell, "execution-0002");
  SetCostComponents(&second, {28, 12, 13, 14, 15, 16, 0, 0});
  const ContractNoteTrade first_note = MakeNote(first);
  const ContractNoteTrade second_note = MakeNote(second);
  SettlementStatementLine settlement = MakeSettlementLine(first);
  settlement.cash_delta_paise =
      first_note.net_cash_delta_paise + second_note.net_cash_delta_paise;
  settlement.position_delta = -14;
  const std::vector<DpStatementLine> dp_lines = {MakeDpLine(first, 10, '0'),
                                                 MakeDpLine(first, 9, '1')};
  const ReconciliationReport report = ReconcileEvidence(
      {first, second}, {first_note, second_note}, {settlement}, dp_lines);
  Check(report.status == Status::kMatched && report.differences.empty() &&
            report.settlements.size() == 1 &&
            report.settlements[0].expected_cash_delta_paise == 172615 &&
            report.settlements[0].expected_position_delta == -14,
        "settlement expectation aggregates independent trades by full key");
  Check(report.dp_charges.size() == 1 &&
            report.dp_charges[0].status == Status::kMatched &&
            report.dp_charges[0].expected_dp_paise == 19 &&
            report.dp_charges[0].actual_dp_paise == 19 &&
            report.dp_charges[0].difference_paise == 0,
        "DP statement lines aggregate by account instrument and date");

  const ReconciliationReport wrong_dp =
      ReconcileEvidence({first, second},
                        {first_note, second_note},
                        {settlement},
                        {MakeDpLine(first, 18)});
  Check(wrong_dp.status == Status::kMismatch &&
            HasCode(wrong_dp, DifferenceCode::kDpAmountMismatch) &&
            wrong_dp.dp_charges[0].expected_dp_paise == 19 &&
            wrong_dp.dp_charges[0].actual_dp_paise == 18 &&
            wrong_dp.dp_charges[0].difference_paise == -1,
        "DP aggregation reports exact expected actual and signed difference");
}

void TestCashAndPositionDifferences() {
  const ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  const ContractNoteTrade note = MakeNote(expected);
  SettlementStatementLine actual = MakeSettlementLine(expected);
  ++actual.cash_delta_paise;
  ++actual.position_delta;
  const ReconciliationReport report =
      ReconcileEvidence({expected}, {note}, {actual}, {});
  Check(report.status == Status::kMismatch &&
            HasCode(report, DifferenceCode::kSettlementCashMismatch) &&
            HasCode(report, DifferenceCode::kSettlementPositionMismatch),
        "cash and position differences have explicit mismatch codes");
  const SettlementComparison& comparison = report.settlements[0];
  Check(comparison.expected_cash_delta_paise == -86513 &&
            comparison.actual_cash_delta_paise == -86512 &&
            comparison.cash_difference_paise == 1 &&
            comparison.expected_position_delta == 7 &&
            comparison.actual_position_delta == 8 &&
            comparison.position_difference == 1,
        "settlement mismatch retains exact expected actual and difference "
        "values");

  const ReconciliationReport missing =
      ReconcileEvidence({expected}, {note}, {}, {});
  Check(missing.status == Status::kIncomplete &&
            HasCode(missing, DifferenceCode::kMissingSettlement) &&
            missing.settlements[0].expected_cash_delta_paise == -86513 &&
            !missing.settlements[0].actual_cash_delta_paise.has_value(),
        "missing settlement evidence is incomplete without inventing actual "
        "zero");

  SettlementStatementLine extra_line = MakeSettlementLine(expected);
  extra_line.key.account_id = "account-extra";
  const ReconciliationReport extra = ReconcileEvidence(
      {expected}, {note}, {MakeSettlementLine(expected), extra_line}, {});
  Check(extra.status == Status::kMismatch &&
            HasCode(extra, DifferenceCode::kUnexpectedSettlement),
        "extra settlement group cannot be netted against the expected group");
}

void TestOverflow() {
  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  constexpr int64_t kMin = std::numeric_limits<int64_t>::min();
  ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  ContractNoteTrade note = MakeNote(expected);
  expected.entry.fill.quantity = kMax;
  expected.entry.fill.price_paise = 2;
  note.fill.quantity = kMax;
  note.fill.price_paise = 2;
  ReconciliationReport report = ReconcileEvidence({expected}, {note}, {}, {});
  Check(report.status == Status::kIncomplete &&
            HasCode(report, DifferenceCode::kArithmeticOverflow) &&
            HasField(report, "gross_paise"),
        "quantity times price overflow is incomplete rather than wrapped");

  expected = MakeExpected(BrokerFill::Side::kBuy);
  note = MakeNote(expected);
  expected.entry.fill.quantity = kMax;
  expected.entry.fill.price_paise = 1;
  expected.entry.gross_paise = kMax;
  SetCostComponents(&expected, {1, 0, 0, 0, 0, 0, 0, 0});
  note.fill = expected.entry.fill;
  note.charges = expected.costs;
  note.charges.status = quant::CalculationStatus::kAssessed;
  note.gross_paise = kMax;
  note.net_cash_delta_paise = 0;
  report = ReconcileEvidence({expected}, {note}, {}, {});
  Check(report.status == Status::kIncomplete &&
            HasCode(report, DifferenceCode::kArithmeticOverflow) &&
            HasField(report, "net_cash_delta_paise"),
        "BUY gross plus fees overflow is checked before negation");

  expected = MakeExpected(BrokerFill::Side::kSell);
  expected.entry.fill.quantity = kMax;
  expected.entry.fill.price_paise = 1;
  expected.entry.gross_paise = kMax;
  SetCostComponents(&expected, {0, 0, 0, 0, 0, 0, 0, 0});
  note = MakeNote(expected);
  SettlementStatementLine actual = MakeSettlementLine(expected);
  actual.cash_delta_paise = kMin;
  report = ReconcileEvidence({expected}, {note}, {actual}, {});
  Check(report.status == Status::kIncomplete &&
            HasCode(report, DifferenceCode::kArithmeticOverflow) &&
            report.settlements[0].expected_cash_delta_paise == kMax &&
            report.settlements[0].actual_cash_delta_paise == kMin &&
            !report.settlements[0].cash_difference_paise.has_value(),
        "unrepresentable actual minus expected difference is explicit and "
        "exact inputs remain");
}

void TestCanonicalDatesAndScheduleVersion() {
  ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  expected.settlement_date = "0000-01-01";
  ReconciliationReport report = ReconcileOne(expected, MakeNote(expected));
  Check(report.status == Status::kIncomplete &&
            HasField(report, "settlement_date"),
        "expected settlement dates use exchange calendar bounds");

  expected = MakeExpected(BrokerFill::Side::kBuy);
  ContractNoteTrade note = MakeNote(expected);
  note.settlement_date = "0000-01-01";
  report = ReconcileOne(expected, note);
  Check(report.status == Status::kIncomplete &&
            HasField(report, "settlement_date"),
        "contract-note settlement dates use exchange calendar bounds");

  expected = MakeExpected(BrokerFill::Side::kBuy);
  expected.costs.version = "schedule-1@0007";
  note = MakeNote(expected);
  note.charges.version = "schedule-1@7";
  report = ReconcileOne(expected, note);
  Check(report.status == Status::kIncomplete &&
            HasField(report, "schedule_version"),
        "expected schedule versions reject noncanonical leading zeroes");
}

void TestMalformedStatementSiblingScopes() {
  const ExpectedTrade expected = MakeExpected(BrokerFill::Side::kSell);
  SettlementStatementLine settlement = MakeSettlementLine(expected);
  SettlementStatementLine malformed_settlement = settlement;
  malformed_settlement.evidence_sha256 = "bad";
  DpStatementLine dp = MakeDpLine(expected, expected.costs.dp.paise());
  DpStatementLine malformed_dp = dp;
  malformed_dp.dp_paise = -1;
  const ReconciliationReport report =
      ReconcileEvidence({expected},
                        {MakeNote(expected)},
                        {settlement, malformed_settlement},
                        {dp, malformed_dp});
  Check(report.settlements.size() == 1 &&
            report.settlements[0].status == Status::kIncomplete,
        "malformed settlement evidence invalidates its valid sibling scope");
  Check(report.dp_charges.size() == 1 &&
            report.dp_charges[0].status == Status::kIncomplete,
        "malformed DP evidence invalidates its valid sibling scope");

  SettlementStatementLine bad_date = settlement;
  bad_date.key.settlement_date = "0000-01-01";
  const ReconciliationReport date_report =
      ReconcileEvidence({expected}, {MakeNote(expected)}, {bad_date}, {});
  Check(date_report.status == Status::kIncomplete &&
            HasCode(date_report, DifferenceCode::kMalformedEvidence),
        "settlement statement dates use exchange calendar bounds");

  DpStatementLine bad_dp_date = dp;
  bad_dp_date.key.settlement_date = "0000-01-01";
  const ReconciliationReport dp_date_report =
      ReconcileEvidence({expected}, {MakeNote(expected)}, {}, {bad_dp_date});
  Check(dp_date_report.status == Status::kIncomplete &&
            HasCode(dp_date_report, DifferenceCode::kMalformedEvidence),
        "DP statement dates use exchange calendar bounds");
}

void TestAccountingEntryAuthority() {
  ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  expected.entry.postings[0].amount += 1;
  const ReconciliationReport report =
      ReconcileOne(expected, MakeNote(expected));
  Check(report.status == Status::kIncomplete &&
            HasField(report, "accounting_entry"),
        "non-canonical accounting postings are incomplete evidence");
}

void TestIncompleteEvidenceAndStatusBehavior() {
  const ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  ContractNoteTrade note = MakeNote(expected);
  note.evidence_sha256.clear();
  bool rejected = false;
  try {
    (void)VerifyForTest(note);
  } catch (const std::runtime_error&) {
    rejected = true;
  }
  Check(rejected,
        "missing contract-note evidence cannot cross the verified boundary");

  note = MakeNote(expected);
  note.charges.gst = quant::Money::Invalid();
  rejected = false;
  try {
    (void)VerifyForTest(note);
  } catch (const std::runtime_error&) {
    rejected = true;
  }
  Check(rejected, "invalid integer money cannot be verified as assessed");

  note = MakeNote(expected);
  note.fill.raw_evidence_sha256 = std::string(64, '0');
  ReconciliationReport report = ReconcileOne(expected, note);
  Check(report.status == Status::kIncomplete &&
            HasCode(report, DifferenceCode::kConflictingEvidence),
        "conflicting execution evidence is explicit and incomplete");

  const ExpectedTrade second =
      MakeExpected(BrokerFill::Side::kBuy, "execution-0002");
  ContractNoteTrade first_note = MakeNote(expected);
  ++first_note.net_cash_delta_paise;
  ContractNoteTrade second_note = MakeNote(second);
  second_note.settlement_date = "0000-01-01";
  SettlementStatementLine settlement = MakeSettlementLine(expected);
  settlement.cash_delta_paise =
      ExpectedNetCash(expected) + ExpectedNetCash(second);
  settlement.position_delta = 14;
  report = ReconcileEvidence(
      {expected, second}, {first_note, second_note}, {settlement}, {});
  const TradeComparison* first_comparison = FindTrade(report, "execution-0001");
  const TradeComparison* second_comparison =
      FindTrade(report, "execution-0002");
  Check(first_comparison != nullptr && second_comparison != nullptr &&
            first_comparison->status == Status::kMismatch &&
            second_comparison->status == Status::kIncomplete &&
            report.status == Status::kIncomplete &&
            report.settlements[0].status == Status::kMatched,
        "status retains per-trade mismatch and fail-closed aggregate "
        "incompleteness");

  const ReconciliationReport empty = ReconcileEvidence({}, {}, {}, {});
  Check(empty.status == Status::kIncomplete &&
            HasCode(empty, DifferenceCode::kMissingExpectedEvidence) &&
            HasCode(empty, DifferenceCode::kMissingContractNoteTrade),
        "empty evidence cannot produce a vacuous matched result");
  Check(std::string_view(nirnay::reconciliation::StatusName(
            Status::kMatched)) == "MATCHED" &&
            std::string_view(nirnay::reconciliation::StatusName(
                Status::kMismatch)) == "MISMATCH" &&
            std::string_view(nirnay::reconciliation::StatusName(
                Status::kIncomplete)) == "INCOMPLETE",
        "public status names are stable uppercase contract values");
}

void TestExpectedAndAssessedEvidenceBoundaries() {
  ExpectedTrade expected = MakeExpected(BrokerFill::Side::kBuy);
  std::string error;
  Check(nirnay::reconciliation::ValidateExpectedAccountingCosts(expected.costs,
                                                                &error),
        "calculated internal expected costs are accepted");
  expected.costs.status = quant::CalculationStatus::kEstimated;
  Check(nirnay::reconciliation::ValidateExpectedAccountingCosts(expected.costs,
                                                                &error),
        "estimated internal expected costs remain explicitly supported");
  expected.costs.status = quant::CalculationStatus::kAssessed;
  Check(!nirnay::reconciliation::ValidateExpectedAccountingCosts(expected.costs,
                                                                 &error),
        "assessed broker charges cannot replace internal expected costs");

  const ContractNoteTrade note = MakeNote(expected);
  quant::ChargeSchedule schedule = MakeVerifiedSchedule(note);
  quant::BrokerChargeEvidence evidence = MakeVerifiedEvidence(note);
  Check(nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "fully itemized assessed evidence passes exact local validation");
  const VerifiedContractNote verified = VerifyForTest(note);
  Check(verified.source_artifact_id() == "synthetic-contract-note-source-v1" &&
            verified.evidence().raw_evidence_sha256 == note.evidence_sha256,
        "verified note retains exact authenticated source identity");

  ContractNoteTrade changed = note;
  changed.charges.status = quant::CalculationStatus::kEstimated;
  Check(
      !nirnay::reconciliation::ValidateAssessedContractNoteCharges(
          schedule, changed, evidence, &error),
      "estimated charges cannot masquerade as assessed contract-note charges");
  changed = note;
  changed.charges.slippage = quant::Money::FromPaise(1);
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, changed, evidence, &error),
        "slippage cannot be inserted into assessed broker charges");

  schedule.evidence_qualification = "SYNTHETIC_UNQUALIFIED";
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "synthetic schedules cannot authenticate production assessed charges");
  schedule = MakeVerifiedSchedule(note);
  schedule.schedule_id = "other-schedule";
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "assessed schedule ID must match exactly");
  schedule = MakeVerifiedSchedule(note);
  ++schedule.schedule_version;
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "assessed schedule version must match exactly");
  schedule = MakeVerifiedSchedule(note);
  schedule.schedule_digest = std::string(64, '0');
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "assessed schedule digest must match exactly");

  evidence.lines.pop_back();
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "incomplete itemized broker evidence is rejected");
  evidence = MakeVerifiedEvidence(note);
  evidence.lines[0].amount =
      quant::Money::FromPaise(evidence.lines[0].amount.paise() + 1);
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "itemized evidence cannot substitute a different charge amount");
  evidence = MakeVerifiedEvidence(note);
  evidence.raw_evidence_sha256 = std::string(64, '0');
  Check(!nirnay::reconciliation::ValidateAssessedContractNoteCharges(
            schedule, note, evidence, &error),
        "source artifact tampering breaks exact evidence binding");

  evidence = MakeVerifiedEvidence(note);
  bool rejected = false;
  try {
    (void)VerifyForTest(note, false);
  } catch (const std::runtime_error&) {
    rejected = true;
  }
  Check(rejected, "qualified verifier rejection prevents note construction");
  const TestContractNoteVerifier verifier;
  auto missing_source = nirnay::reconciliation::VerifyContractNote(
      schedule, note, "", evidence, verifier, &error);
  Check(!missing_source.has_value(),
        "verified notes require an authenticated source artifact identity");
}

}

int main() {
  try {
    TestMatchedBuyAndSell();
    TestEveryChargeFieldMismatch();
    TestIdentityAndScheduleComparisons();
    TestDuplicateMissingAndExtraTrades();
    TestDpAggregation();
    TestCashAndPositionDifferences();
    TestOverflow();
    TestCanonicalDatesAndScheduleVersion();
    TestMalformedStatementSiblingScopes();
    TestAccountingEntryAuthority();
    TestIncompleteEvidenceAndStatusBehavior();
    TestExpectedAndAssessedEvidenceBoundaries();
  } catch (const std::exception& exception) {
    ++failures;
    std::cout << "FAIL: reconciliation test exception: " << exception.what()
              << "\n";
  }
  std::cout << "reconciliation_checks=" << checks << " failures=" << failures
            << "\n";
  return failures == 0 ? 0 : 1;
}
