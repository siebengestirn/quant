#include "accounting.hpp"

#include <array>
#include <cstdint>
#include <exception>
#include <iostream>
#include <limits>
#include <set>
#include <string>
#include <utility>
#include <vector>

namespace {

using nirnay::accounting::AccountingEntry;
using nirnay::accounting::BrokerFill;
using nirnay::accounting::Posting;
using nirnay::accounting::PostingType;
using nirnay::accounting::UnitKind;

int checks = 0;
int failures = 0;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

BrokerFill ValidFill() {
  BrokerFill fill;
  fill.broker = "upstox";
  fill.execution_id = "execution-0001";
  fill.proposal_id = "proposal-0001";
  fill.legal_entity = "legal-entity";
  fill.account_id = "account-0001";
  fill.canonical_instrument_id = "NSE-CASH-RELIANCE";
  fill.side = BrokerFill::Side::kBuy;
  fill.quantity = 7;
  fill.price_paise = 12345;
  fill.fees_paise = 37;
  fill.occurred_at_utc_ns = 1750000000000000000LL;
  fill.recorded_at_utc_ns = fill.occurred_at_utc_ns + 1;
  fill.raw_evidence_sha256 = std::string(64, 'a');
  return fill;
}

void ExpectInvalidFill(const BrokerFill& fill, const char* message) {
  std::string error;
  Check(!nirnay::accounting::ValidateBrokerFill(fill, &error), message);
  Check(!error.empty(), "invalid fill reports a reason");
}

void ExpectFillOverflow(const BrokerFill& fill, const char* message) {
  std::string error;
  Check(!nirnay::accounting::ValidateBrokerFill(fill, &error), message);
  Check(error.find("overflow") != std::string::npos,
        "fill arithmetic overflow is identified");
}

Posting MakePosting(UnitKind unit_kind,
                    const std::string& unit,
                    PostingType type,
                    int64_t amount) {
  Posting posting;
  posting.posting_id = "test-posting";
  posting.role = "TEST_ROLE";
  posting.account = "test/account";
  posting.unit_kind = unit_kind;
  posting.unit = unit;
  posting.type = type;
  posting.amount = amount;
  return posting;
}

Posting Cash(PostingType type, int64_t amount) {
  return MakePosting(UnitKind::kCurrency, "INR", type, amount);
}

Posting Quantity(const std::string& unit, PostingType type, int64_t amount) {
  return MakePosting(UnitKind::kInstrumentQuantity, unit, type, amount);
}

void ExpectUnbalanced(const std::vector<Posting>& postings,
                      const char* message) {
  std::string error;
  Check(!nirnay::accounting::VerifyBalancedPostings(postings, &error), message);
  Check(!error.empty(), "invalid posting set reports a reason");
}

bool IsLowerHexDigest(const std::string& value) {
  if (value.size() != 64) {
    return false;
  }
  for (const unsigned char c : value) {
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
      return false;
    }
  }
  return true;
}

void CheckPosting(const AccountingEntry& entry,
                  std::size_t index,
                  const std::string& role,
                  const std::string& account,
                  UnitKind unit_kind,
                  const std::string& unit,
                  PostingType type,
                  int64_t amount,
                  const char* message) {
  const auto& posting = entry.postings.at(index);
  Check(posting.role == role && posting.account == account &&
            posting.unit_kind == unit_kind && posting.unit == unit &&
            posting.type == type && posting.amount == amount &&
            IsLowerHexDigest(posting.posting_id),
        message);
}

bool SameDerivedEntry(const AccountingEntry& left,
                      const AccountingEntry& right) {
  if (left.fill_sha256 != right.fill_sha256 ||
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

void TestFillValidation() {
  const auto fill = ValidFill();
  std::string error = "stale error";
  Check(nirnay::accounting::ValidateBrokerFill(fill, &error),
        "valid integer fill validates");
  Check(error.empty(), "successful fill validation clears prior error");
  Check(nirnay::accounting::ValidateBrokerFill(fill, nullptr),
        "fill validation permits a null error output");

  const std::array<std::string BrokerFill::*, 6> identity_fields = {
      &BrokerFill::broker,
      &BrokerFill::execution_id,
      &BrokerFill::proposal_id,
      &BrokerFill::legal_entity,
      &BrokerFill::account_id,
      &BrokerFill::canonical_instrument_id,
  };
  for (const auto field : identity_fields) {
    auto invalid = fill;
    (invalid.*field).clear();
    ExpectInvalidFill(invalid, "empty fill identity is rejected");
    invalid = fill;
    invalid.*field = "contains space";
    ExpectInvalidFill(invalid, "non-token fill identity is rejected");
    invalid = fill;
    invalid.*field = std::string(257, 'x');
    ExpectInvalidFill(invalid, "oversized fill identity is rejected");
  }

  auto invalid = fill;
  invalid.side = static_cast<BrokerFill::Side>(99);
  ExpectInvalidFill(invalid, "unknown fill side is rejected");
  invalid = fill;
  invalid.quantity = 0;
  ExpectInvalidFill(invalid, "zero fill quantity is rejected");
  invalid.quantity = -1;
  ExpectInvalidFill(invalid, "negative fill quantity is rejected");
  invalid = fill;
  invalid.price_paise = 0;
  ExpectInvalidFill(invalid, "zero fill price is rejected");
  invalid.price_paise = -1;
  ExpectInvalidFill(invalid, "negative fill price is rejected");
  invalid = fill;
  invalid.fees_paise = -1;
  ExpectInvalidFill(invalid, "negative fill fee is rejected");
  invalid = fill;
  invalid.occurred_at_utc_ns = 0;
  ExpectInvalidFill(invalid, "non-positive occurrence timestamp is rejected");
  invalid = fill;
  invalid.recorded_at_utc_ns = 0;
  ExpectInvalidFill(invalid, "non-positive recording timestamp is rejected");
  invalid = fill;
  invalid.recorded_at_utc_ns = invalid.occurred_at_utc_ns - 1;
  ExpectInvalidFill(invalid, "recording before occurrence is rejected");
  invalid = fill;
  invalid.raw_evidence_sha256.clear();
  ExpectInvalidFill(invalid, "missing raw evidence digest is rejected");
  invalid = fill;
  invalid.raw_evidence_sha256 = std::string(64, 'A');
  ExpectInvalidFill(invalid, "uppercase raw evidence digest is rejected");
  invalid = fill;
  invalid.raw_evidence_sha256 = std::string(63, 'a') + 'g';
  ExpectInvalidFill(invalid, "non-hex raw evidence digest is rejected");

  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  invalid = fill;
  invalid.quantity = kMax;
  invalid.price_paise = 2;
  invalid.fees_paise = 0;
  ExpectFillOverflow(invalid, "quantity times price overflow is rejected");
  invalid = fill;
  invalid.quantity = kMax;
  invalid.price_paise = 1;
  invalid.fees_paise = 1;
  ExpectFillOverflow(invalid, "gross plus fees overflow is rejected");

  auto boundary = fill;
  boundary.quantity = kMax - 1;
  boundary.price_paise = 1;
  boundary.fees_paise = 1;
  AccountingEntry boundary_entry;
  Check(nirnay::accounting::BuildAccountingEntry(
            boundary, &boundary_entry, &error),
        "gross plus fees accepts the exact int64 boundary");
  Check(boundary_entry.gross_paise == kMax - 1 &&
            nirnay::accounting::VerifyBalancedPostings(boundary_entry.postings,
                                                       &error),
        "int64 boundary postings remain balanced without overflow");

  AccountingEntry unchanged;
  unchanged.entry_id = "unchanged-entry";
  std::string unchanged_digest = "unchanged-digest";
  Check(
      !nirnay::accounting::BuildAccountingEntry(invalid, &unchanged, &error) &&
          unchanged.entry_id == "unchanged-entry" && unchanged.postings.empty(),
      "failed entry construction preserves its output");
  Check(!nirnay::accounting::BrokerFillDigest(
            invalid, &unchanged_digest, &error) &&
            unchanged_digest == "unchanged-digest",
        "failed fill digest preserves its output");
  Check(!nirnay::accounting::BuildAccountingEntry(fill, nullptr, &error),
        "null accounting entry output is rejected");
  Check(!nirnay::accounting::BrokerFillDigest(fill, nullptr, &error),
        "null fill digest output is rejected");
}

void TestBuyAndSellEntries() {
  const auto fill = ValidFill();
  constexpr int64_t kGross = 7 * 12345;
  std::string error;
  AccountingEntry buy;
  Check(nirnay::accounting::BuildAccountingEntry(fill, &buy, &error),
        "BUY fill builds an accounting entry");
  Check(buy.gross_paise == kGross && buy.postings.size() == 6 &&
            IsLowerHexDigest(buy.fill_sha256) &&
            IsLowerHexDigest(buy.entry_id) &&
            IsLowerHexDigest(buy.entry_sha256),
        "BUY entry has exact gross and deterministic digest shapes");

  CheckPosting(buy,
               0,
               "POSITION_QUANTITY",
               "position/instrument/legal-entity/account-0001/"
               "NSE-CASH-RELIANCE",
               UnitKind::kInstrumentQuantity,
               "NSE-CASH-RELIANCE",
               PostingType::kDebit,
               7,
               "BUY debits position quantity");
  CheckPosting(buy,
               1,
               "BROKER_POSITION_CLEARING",
               "broker-position-clearing/instrument/upstox/legal-entity/"
               "account-0001/NSE-CASH-RELIANCE",
               UnitKind::kInstrumentQuantity,
               "NSE-CASH-RELIANCE",
               PostingType::kCredit,
               7,
               "BUY credits broker position clearing quantity");
  CheckPosting(buy,
               2,
               "BROKER_CASH_CLEARING",
               "broker-cash-clearing/INR/upstox/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kDebit,
               kGross,
               "BUY debits broker cash clearing at gross");
  CheckPosting(buy,
               3,
               "CASH_PRINCIPAL",
               "cash/INR/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kCredit,
               kGross,
               "BUY credits cash principal at gross");
  CheckPosting(buy,
               4,
               "FEE_EXPENSE",
               "fee-expense/INR/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kDebit,
               37,
               "BUY separately debits fees");
  CheckPosting(buy,
               5,
               "CASH_FEES",
               "cash/INR/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kCredit,
               37,
               "BUY separately credits fee cash");
  error = "stale error";
  Check(nirnay::accounting::VerifyBalancedPostings(buy.postings, &error) &&
            error.empty(),
        "BUY postings balance independently in quantity and INR");
  Check(nirnay::accounting::ValidateAccountingEntry(buy, &error),
        "canonical BUY entry validates");

  AccountingEntry buy_again;
  Check(nirnay::accounting::BuildAccountingEntry(fill, &buy_again, &error) &&
            SameDerivedEntry(buy, buy_again),
        "BUY entry bytes, IDs, posting order, and amounts are deterministic");
  std::set<std::string> posting_ids;
  for (const auto& posting : buy.postings) {
    posting_ids.insert(posting.posting_id);
  }
  Check(posting_ids.size() == buy.postings.size(),
        "BUY posting identities are distinct");

  auto sell_fill = fill;
  sell_fill.side = BrokerFill::Side::kSell;
  AccountingEntry sell;
  Check(nirnay::accounting::BuildAccountingEntry(sell_fill, &sell, &error) &&
            sell.gross_paise == kGross && sell.postings.size() == 6,
        "SELL fill builds a six-posting entry with fees");
  CheckPosting(sell,
               0,
               "POSITION_QUANTITY",
               "position/instrument/legal-entity/account-0001/"
               "NSE-CASH-RELIANCE",
               UnitKind::kInstrumentQuantity,
               "NSE-CASH-RELIANCE",
               PostingType::kCredit,
               7,
               "SELL credits position quantity");
  CheckPosting(sell,
               1,
               "BROKER_POSITION_CLEARING",
               "broker-position-clearing/instrument/upstox/legal-entity/"
               "account-0001/NSE-CASH-RELIANCE",
               UnitKind::kInstrumentQuantity,
               "NSE-CASH-RELIANCE",
               PostingType::kDebit,
               7,
               "SELL debits broker position clearing quantity");
  CheckPosting(sell,
               2,
               "BROKER_CASH_CLEARING",
               "broker-cash-clearing/INR/upstox/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kCredit,
               kGross,
               "SELL credits broker cash clearing at gross");
  CheckPosting(sell,
               3,
               "CASH_PRINCIPAL",
               "cash/INR/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kDebit,
               kGross,
               "SELL debits cash principal at gross");
  CheckPosting(sell,
               4,
               "FEE_EXPENSE",
               "fee-expense/INR/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kDebit,
               37,
               "SELL fee remains a debit");
  CheckPosting(sell,
               5,
               "CASH_FEES",
               "cash/INR/legal-entity/account-0001",
               UnitKind::kCurrency,
               "INR",
               PostingType::kCredit,
               37,
               "SELL fee cash remains a credit");
  Check(nirnay::accounting::VerifyBalancedPostings(sell.postings, &error) &&
            nirnay::accounting::ValidateAccountingEntry(sell, &error),
        "SELL postings balance per unit and validate canonically");
  AccountingEntry sell_again;
  Check(nirnay::accounting::BuildAccountingEntry(
            sell_fill, &sell_again, &error) &&
            SameDerivedEntry(sell, sell_again),
        "SELL entry generation is deterministic");
  Check(sell.entry_id != buy.entry_id && sell.entry_sha256 != buy.entry_sha256,
        "entry digest binds BUY versus SELL side");

  auto zero_fee_fill = fill;
  zero_fee_fill.fees_paise = 0;
  AccountingEntry zero_fee;
  Check(nirnay::accounting::BuildAccountingEntry(
            zero_fee_fill, &zero_fee, &error) &&
            zero_fee.postings.size() == 4,
        "zero-fee fill omits the fee pair rather than emitting zero legs");
  Check(nirnay::accounting::VerifyBalancedPostings(zero_fee.postings, &error) &&
            nirnay::accounting::ValidateAccountingEntry(zero_fee, &error),
        "zero-fee entry remains balanced and canonical");
  Check(zero_fee.entry_id != buy.entry_id,
        "fee amount is bound into deterministic entry identity");

  auto reordered = buy;
  std::swap(reordered.postings[0], reordered.postings[1]);
  Check(
      nirnay::accounting::VerifyBalancedPostings(reordered.postings, &error) &&
          !nirnay::accounting::ValidateAccountingEntry(reordered, &error),
      "balanced but reordered postings are not accepted as canonical");
  auto wrong_id = buy;
  wrong_id.postings[0].posting_id[0] =
      wrong_id.postings[0].posting_id[0] == '0' ? '1' : '0';
  Check(!nirnay::accounting::ValidateAccountingEntry(wrong_id, &error),
        "posting identity substitution is rejected");
  auto wrong_digest = buy;
  wrong_digest.entry_sha256[0] =
      wrong_digest.entry_sha256[0] == '0' ? '1' : '0';
  Check(!nirnay::accounting::ValidateAccountingEntry(wrong_digest, &error),
        "entry digest substitution is rejected");
}

void TestPerUnitBalanceAndOverflow() {
  std::string error = "stale error";
  const std::vector<Posting> balanced = {
      Cash(PostingType::kDebit, 100),
      Cash(PostingType::kCredit, 100),
      Quantity("NSE-CASH-A", PostingType::kDebit, 5),
      Quantity("NSE-CASH-A", PostingType::kCredit, 5),
  };
  Check(nirnay::accounting::VerifyBalancedPostings(balanced, &error) &&
            error.empty(),
        "multiple independently zero-sum units validate");

  const std::vector<Posting> cross_unit_netting = {
      Cash(PostingType::kDebit, 100),
      Cash(PostingType::kCredit, 90),
      Quantity("NSE-CASH-A", PostingType::kDebit, 90),
      Quantity("NSE-CASH-A", PostingType::kCredit, 100),
  };
  ExpectUnbalanced(cross_unit_netting,
                   "global zero sum cannot hide nonzero per-unit balances");

  const std::vector<Posting> cross_kind_netting = {
      Cash(PostingType::kDebit, 100),
      Cash(PostingType::kCredit, 90),
      Quantity("INR", PostingType::kDebit, 90),
      Quantity("INR", PostingType::kCredit, 100),
  };
  ExpectUnbalanced(cross_kind_netting,
                   "currency and instrument units cannot net by unit text");

  ExpectUnbalanced({}, "empty posting journal is rejected");
  ExpectUnbalanced({Cash(PostingType::kDebit, 100)},
                   "one-sided currency unit is rejected");
  ExpectUnbalanced(
      {Cash(PostingType::kDebit, 0), Cash(PostingType::kCredit, 0)},
      "zero posting legs are rejected");
  ExpectUnbalanced(
      {Cash(PostingType::kDebit, -1), Cash(PostingType::kCredit, -1)},
      "negative posting legs are rejected");
  ExpectUnbalanced(
      {MakePosting(UnitKind::kCurrency, "USD", PostingType::kDebit, 1),
       MakePosting(UnitKind::kCurrency, "USD", PostingType::kCredit, 1)},
      "unsupported currency unit is rejected");
  ExpectUnbalanced(
      {MakePosting(static_cast<UnitKind>(99), "INR", PostingType::kDebit, 1),
       MakePosting(static_cast<UnitKind>(99), "INR", PostingType::kCredit, 1)},
      "unknown posting unit kind is rejected");
  ExpectUnbalanced(
      {MakePosting(UnitKind::kCurrency, "INR", static_cast<PostingType>(99), 1),
       Cash(PostingType::kCredit, 1)},
      "unknown posting type is rejected");

  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  const std::vector<Posting> max_balanced = {
      Cash(PostingType::kDebit, kMax),
      Cash(PostingType::kCredit, kMax),
  };
  Check(nirnay::accounting::VerifyBalancedPostings(max_balanced, &error),
        "per-unit balance accepts the exact int64 maximum");
  ExpectUnbalanced({Cash(PostingType::kDebit, kMax),
                    Cash(PostingType::kDebit, 1),
                    Cash(PostingType::kCredit, kMax)},
                   "per-unit debit accumulation overflow is rejected");
  ExpectUnbalanced({Cash(PostingType::kDebit, kMax),
                    Cash(PostingType::kCredit, kMax),
                    Cash(PostingType::kCredit, 1)},
                   "per-unit credit accumulation overflow is rejected");
  ExpectUnbalanced({Quantity("NSE-CASH-A", PostingType::kDebit, kMax),
                    Quantity("NSE-CASH-A", PostingType::kDebit, 1),
                    Quantity("NSE-CASH-A", PostingType::kCredit, kMax)},
                   "instrument quantity accumulation overflow is rejected");
}

void TestDigestPrimitive() {
  Check(nirnay::accounting::Sha256Hex("") ==
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "SHA-256 empty-input vector");
  Check(nirnay::accounting::Sha256Hex("abc") ==
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        "SHA-256 abc vector");
}

}  // namespace

int main() {
  try {
    TestFillValidation();
    TestBuyAndSellEntries();
    TestPerUnitBalanceAndOverflow();
    TestDigestPrimitive();
  } catch (const std::exception& exception) {
    ++failures;
    std::cout << "FAIL: accounting test exception: " << exception.what()
              << "\n";
  }
  std::cout << "accounting_checks=" << checks << " failures=" << failures
            << "\n";
  return failures == 0 ? 0 : 1;
}
