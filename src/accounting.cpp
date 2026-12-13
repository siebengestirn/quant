#include "accounting.hpp"

#include "quant.hpp"

#include <array>
#include <initializer_list>
#include <limits>
#include <set>
#include <stdexcept>
#include <utility>

namespace nirnay {
namespace accounting {
namespace {

bool Reject(std::string* error, const std::string& reason) {
  if (error != nullptr) {
    *error = reason;
  }
  return false;
}

bool Accept(std::string* error) {
  if (error != nullptr) {
    error->clear();
  }
  return true;
}

bool IsToken(const std::string& value) {
  if (value.empty() || value.size() > 256) {
    return false;
  }
  for (const unsigned char c : value) {
    if (c < 0x21 || c > 0x7e) {
      return false;
    }
  }
  return true;
}

bool IsLowerHexSha256(const std::string& value) {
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

bool CheckedAdd(int64_t left, int64_t right, int64_t* out) {
  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  constexpr int64_t kMin = std::numeric_limits<int64_t>::min();
  if ((right > 0 && left > kMax - right) ||
      (right < 0 && left < kMin - right)) {
    return false;
  }
  if (out != nullptr) {
    *out = left + right;
  }
  return true;
}

bool CheckedMultiplyNonNegative(int64_t left, int64_t right, int64_t* out) {
  if (left < 0 || right < 0) {
    return false;
  }
  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  if (left != 0 && right > kMax / left) {
    return false;
  }
  if (out != nullptr) {
    *out = left * right;
  }
  return true;
}

class Sha256 {
 public:
  void Update(const uint8_t* bytes, std::size_t size) {
    bytes_.append(reinterpret_cast<const char*>(bytes), size);
  }

  void Update(std::string_view bytes) {
    Update(reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size());
  }

  std::string FinalHex() {
    return quant::Sha256Hex(bytes_);
  }

 private:
  std::string bytes_;
};

void AddUnsigned(Sha256* hash, uint64_t value) {
  std::array<uint8_t, 8> encoded{};
  for (std::size_t i = 0; i < encoded.size(); ++i) {
    encoded[7 - i] = static_cast<uint8_t>(value >> (i * 8));
  }
  hash->Update(encoded.data(), encoded.size());
}

void AddInteger(Sha256* hash, int64_t value) {
  AddUnsigned(hash, static_cast<uint64_t>(value));
}

void AddText(Sha256* hash, std::string_view value) {
  AddUnsigned(hash, value.size());
  hash->Update(value);
}

std::string FillDigestValidated(const BrokerFill& fill) {
  Sha256 hash;
  AddText(&hash, "NIRNAY-BROKER-FILL-V1");
  AddText(&hash, fill.broker);
  AddText(&hash, fill.execution_id);
  AddText(&hash, fill.proposal_id);
  AddText(&hash, fill.legal_entity);
  AddText(&hash, fill.account_id);
  AddText(&hash, fill.canonical_instrument_id);
  AddText(&hash, SideName(fill.side));
  AddInteger(&hash, fill.quantity);
  AddInteger(&hash, fill.price_paise);
  AddInteger(&hash, fill.fees_paise);
  AddInteger(&hash, fill.occurred_at_utc_ns);
  AddInteger(&hash, fill.recorded_at_utc_ns);
  AddText(&hash, fill.raw_evidence_sha256);
  return hash.FinalHex();
}

std::string EntryIdDigest(const std::string& fill_sha256) {
  Sha256 hash;
  AddText(&hash, "NIRNAY-ACCOUNTING-ENTRY-ID-V1");
  AddText(&hash, fill_sha256);
  return hash.FinalHex();
}

std::string PostingIdDigest(const std::string& entry_id,
                            std::size_t ordinal,
                            const Posting& posting) {
  Sha256 hash;
  AddText(&hash, "NIRNAY-ACCOUNTING-POSTING-ID-V1");
  AddText(&hash, entry_id);
  AddUnsigned(&hash, ordinal);
  AddText(&hash, posting.role);
  AddText(&hash, posting.account);
  AddText(&hash, UnitKindName(posting.unit_kind));
  AddText(&hash, posting.unit);
  AddText(&hash, PostingTypeName(posting.type));
  AddInteger(&hash, posting.amount);
  return hash.FinalHex();
}

std::string EntryDigest(const AccountingEntry& entry) {
  Sha256 hash;
  AddText(&hash, "NIRNAY-ACCOUNTING-ENTRY-V1");
  AddText(&hash, entry.fill_sha256);
  AddText(&hash, entry.entry_id);
  AddInteger(&hash, entry.gross_paise);
  AddUnsigned(&hash, entry.postings.size());
  for (const auto& posting : entry.postings) {
    AddText(&hash, posting.posting_id);
    AddText(&hash, posting.role);
    AddText(&hash, posting.account);
    AddText(&hash, UnitKindName(posting.unit_kind));
    AddText(&hash, posting.unit);
    AddText(&hash, PostingTypeName(posting.type));
    AddInteger(&hash, posting.amount);
  }
  return hash.FinalHex();
}

std::string EscapeAccountComponent(std::string_view component) {
  static constexpr char kHex[] = "0123456789ABCDEF";
  std::string escaped;
  for (const unsigned char c : component) {
    const bool unreserved = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                            (c >= '0' && c <= '9') || c == '-' || c == '.' ||
                            c == '_' || c == '~';
    if (unreserved) {
      escaped.push_back(static_cast<char>(c));
    } else {
      escaped.push_back('%');
      escaped.push_back(kHex[c >> 4U]);
      escaped.push_back(kHex[c & 0x0fU]);
    }
  }
  return escaped;
}

std::string MakeAccount(std::string_view prefix,
                        std::initializer_list<std::string_view> components) {
  std::string account(prefix);
  for (const auto component : components) {
    account.push_back('/');
    account += EscapeAccountComponent(component);
  }
  return account;
}

std::string PositionAccount(const BrokerFill& fill) {
  return MakeAccount(
      "position/instrument",
      {fill.legal_entity, fill.account_id, fill.canonical_instrument_id});
}

std::string BrokerPositionAccount(const BrokerFill& fill) {
  return MakeAccount("broker-position-clearing/instrument",
                     {fill.broker,
                      fill.legal_entity,
                      fill.account_id,
                      fill.canonical_instrument_id});
}

std::string CashAccount(const BrokerFill& fill) {
  return MakeAccount("cash/INR", {fill.legal_entity, fill.account_id});
}

std::string BrokerCashAccount(const BrokerFill& fill) {
  return MakeAccount("broker-cash-clearing/INR",
                     {fill.broker, fill.legal_entity, fill.account_id});
}

std::string FeeAccount(const BrokerFill& fill) {
  return MakeAccount("fee-expense/INR", {fill.legal_entity, fill.account_id});
}

bool SamePosting(const Posting& left, const Posting& right) {
  return left.posting_id == right.posting_id && left.role == right.role &&
         left.account == right.account && left.unit_kind == right.unit_kind &&
         left.unit == right.unit && left.type == right.type &&
         left.amount == right.amount;
}

IngestResult IngestResultFor(IngestStatus status,
                             std::string entry_id,
                             std::string error = {}) {
  IngestResult result;
  result.status = status;
  result.entry_id = std::move(entry_id);
  result.error = std::move(error);
  return result;
}

}  // namespace

const char* SideName(BrokerFill::Side side) noexcept {
  switch (side) {
    case BrokerFill::Side::kBuy:
      return "BUY";
    case BrokerFill::Side::kSell:
      return "SELL";
  }
  return "INVALID";
}

const char* UnitKindName(UnitKind kind) noexcept {
  switch (kind) {
    case UnitKind::kCurrency:
      return "CURRENCY";
    case UnitKind::kInstrumentQuantity:
      return "INSTRUMENT_QUANTITY";
  }
  return "INVALID";
}

const char* PostingTypeName(PostingType type) noexcept {
  switch (type) {
    case PostingType::kDebit:
      return "DEBIT";
    case PostingType::kCredit:
      return "CREDIT";
  }
  return "INVALID";
}

const char* IngestStatusName(IngestStatus status) noexcept {
  switch (status) {
    case IngestStatus::kInserted:
      return "INSERTED";
    case IngestStatus::kDuplicate:
      return "DUPLICATE";
    case IngestStatus::kConflict:
      return "CONFLICT";
    case IngestStatus::kInvalid:
      return "INVALID";
  }
  return "INVALID";
}

std::string Sha256Hex(std::string_view bytes) {
  Sha256 hash;
  hash.Update(bytes);
  return hash.FinalHex();
}

quant::Json::Object BrokerFillJson(const BrokerFill& fill) {
  return {
      {"account_id", quant::Json::String(fill.account_id)},
      {"broker", quant::Json::String(fill.broker)},
      {"canonical_instrument_id",
       quant::Json::String(fill.canonical_instrument_id)},
      {"execution_id", quant::Json::String(fill.execution_id)},
      {"fees_paise", quant::Json::Integer(fill.fees_paise)},
      {"legal_entity", quant::Json::String(fill.legal_entity)},
      {"occurred_at_utc_ns", quant::Json::Integer(fill.occurred_at_utc_ns)},
      {"price_paise", quant::Json::Integer(fill.price_paise)},
      {"proposal_id", quant::Json::String(fill.proposal_id)},
      {"quantity", quant::Json::Integer(fill.quantity)},
      {"raw_evidence_sha256", quant::Json::String(fill.raw_evidence_sha256)},
      {"recorded_at_utc_ns", quant::Json::Integer(fill.recorded_at_utc_ns)},
      {"side", quant::Json::String(SideName(fill.side))},
  };
}

bool ParseBrokerFill(const quant::Json& document,
                     BrokerFill* out,
                     std::string* error) {
  if (out == nullptr)
    return Reject(error, "broker fill output is required");
  try {
    static const std::set<std::string> keys = {"account_id",
                                               "broker",
                                               "canonical_instrument_id",
                                               "execution_id",
                                               "fees_paise",
                                               "legal_entity",
                                               "occurred_at_utc_ns",
                                               "price_paise",
                                               "proposal_id",
                                               "quantity",
                                               "raw_evidence_sha256",
                                               "recorded_at_utc_ns",
                                               "side"};
    if (document.type() != quant::Json::Type::kObject ||
        document.object().size() != keys.size())
      return Reject(error, "broker fill JSON is incomplete or has extras");
    const auto& object = document.object();
    for (const auto& [key, value] : object)
      if (keys.count(key) == 0)
        return Reject(error, "unknown broker fill field");
    const auto text = [&](const char* key) {
      const auto found = object.find(key);
      if (found == object.end() ||
          found->second.type() != quant::Json::Type::kString)
        throw std::runtime_error(
            std::string("broker fill string is invalid: ") + key);
      return found->second.as_string();
    };
    const auto integer = [&](const char* key) {
      const auto found = object.find(key);
      int64_t result = 0;
      if (found == object.end() || !found->second.as_integer(&result))
        throw std::runtime_error(
            std::string("broker fill integer is invalid: ") + key);
      return result;
    };
    BrokerFill candidate;
    candidate.broker = text("broker");
    candidate.execution_id = text("execution_id");
    candidate.proposal_id = text("proposal_id");
    candidate.legal_entity = text("legal_entity");
    candidate.account_id = text("account_id");
    candidate.canonical_instrument_id = text("canonical_instrument_id");
    const std::string side = text("side");
    if (side == "BUY")
      candidate.side = BrokerFill::Side::kBuy;
    else if (side == "SELL")
      candidate.side = BrokerFill::Side::kSell;
    else
      return Reject(error, "broker fill side is invalid");
    candidate.quantity = integer("quantity");
    candidate.price_paise = integer("price_paise");
    candidate.fees_paise = integer("fees_paise");
    candidate.occurred_at_utc_ns = integer("occurred_at_utc_ns");
    candidate.recorded_at_utc_ns = integer("recorded_at_utc_ns");
    candidate.raw_evidence_sha256 = text("raw_evidence_sha256");
    if (!ValidateBrokerFill(candidate, error))
      return false;
    *out = std::move(candidate);
    return true;
  } catch (const std::exception& exception) {
    return Reject(error, exception.what());
  }
}

bool ValidateBrokerFill(const BrokerFill& fill, std::string* error) {
  if (!IsToken(fill.broker) || !IsToken(fill.execution_id) ||
      !IsToken(fill.proposal_id) || !IsToken(fill.legal_entity) ||
      !IsToken(fill.account_id) || !IsToken(fill.canonical_instrument_id)) {
    return Reject(error,
                  "fill identities must be printable ASCII tokens of 1..256 "
                  "bytes");
  }
  if (fill.side != BrokerFill::Side::kBuy &&
      fill.side != BrokerFill::Side::kSell) {
    return Reject(error, "fill side must be BUY or SELL");
  }
  if (fill.quantity <= 0) {
    return Reject(error, "fill quantity must be positive");
  }
  if (fill.price_paise <= 0) {
    return Reject(error, "fill price must be positive paise");
  }
  if (fill.fees_paise < 0) {
    return Reject(error, "fill fees cannot be negative");
  }
  if (fill.occurred_at_utc_ns <= 0 || fill.recorded_at_utc_ns <= 0) {
    return Reject(error, "fill timestamps must be positive Unix nanoseconds");
  }
  if (fill.recorded_at_utc_ns < fill.occurred_at_utc_ns) {
    return Reject(error, "fill recording cannot precede occurrence");
  }
  if (!IsLowerHexSha256(fill.raw_evidence_sha256)) {
    return Reject(error,
                  "raw evidence SHA-256 must be exactly 64 lowercase hex "
                  "characters");
  }
  int64_t gross = 0;
  if (!CheckedMultiplyNonNegative(fill.quantity, fill.price_paise, &gross)) {
    return Reject(error, "signed 64-bit fill gross overflow");
  }
  if (!CheckedAdd(gross, fill.fees_paise, nullptr)) {
    return Reject(error, "signed 64-bit gross plus fees overflow");
  }
  return Accept(error);
}

bool BrokerFillDigest(const BrokerFill& fill,
                      std::string* digest,
                      std::string* error) {
  if (digest == nullptr) {
    return Reject(error, "fill digest output is required");
  }
  if (!ValidateBrokerFill(fill, error)) {
    return false;
  }
  const std::string candidate = FillDigestValidated(fill);
  *digest = candidate;
  return Accept(error);
}

bool VerifyBalancedPostings(const std::vector<Posting>& postings,
                            std::string* error) {
  if (postings.empty()) {
    return Reject(error, "an accounting entry requires postings");
  }
  struct Totals {
    int64_t debits = 0;
    int64_t credits = 0;
    std::size_t count = 0;
  };
  std::map<std::pair<UnitKind, std::string>, Totals> balances;
  for (const auto& posting : postings) {
    if (posting.amount <= 0) {
      return Reject(error, "posting amounts must be positive");
    }
    if (posting.role.empty() || !IsToken(posting.role) ||
        posting.account.empty()) {
      return Reject(error, "posting role or account is invalid");
    }
    if (posting.unit_kind == UnitKind::kCurrency) {
      if (posting.unit != "INR") {
        return Reject(error, "the only supported currency unit is INR");
      }
    } else if (posting.unit_kind == UnitKind::kInstrumentQuantity) {
      if (!IsToken(posting.unit)) {
        return Reject(error, "instrument quantity unit is invalid");
      }
    } else {
      return Reject(error, "posting unit kind is invalid");
    }
    if (posting.type != PostingType::kDebit &&
        posting.type != PostingType::kCredit) {
      return Reject(error, "posting type must be DEBIT or CREDIT");
    }
    auto& totals = balances[{posting.unit_kind, posting.unit}];
    ++totals.count;
    int64_t* side =
        posting.type == PostingType::kDebit ? &totals.debits : &totals.credits;
    if (!CheckedAdd(*side, posting.amount, side)) {
      return Reject(error, "signed 64-bit per-unit posting total overflow");
    }
  }
  for (const auto& [unit, totals] : balances) {
    (void)unit;
    if (totals.count < 2 || totals.debits <= 0 || totals.credits <= 0 ||
        totals.debits != totals.credits) {
      return Reject(error,
                    "debits and credits must balance independently for every "
                    "unit");
    }
  }
  return Accept(error);
}

bool BuildAccountingEntry(const BrokerFill& fill,
                          AccountingEntry* out,
                          std::string* error) {
  if (out == nullptr) {
    return Reject(error, "accounting entry output is required");
  }
  if (!ValidateBrokerFill(fill, error)) {
    return false;
  }

  AccountingEntry candidate;
  candidate.fill = fill;
  candidate.fill_sha256 = FillDigestValidated(fill);
  candidate.entry_id = EntryIdDigest(candidate.fill_sha256);
  if (!CheckedMultiplyNonNegative(
          fill.quantity, fill.price_paise, &candidate.gross_paise)) {
    return Reject(error, "signed 64-bit fill gross overflow");
  }

  const std::string instrument_unit = fill.canonical_instrument_id;
  const auto append = [&](const std::string& role,
                          const std::string& account,
                          UnitKind unit_kind,
                          const std::string& unit,
                          PostingType type,
                          int64_t amount) {
    Posting posting;
    posting.role = role;
    posting.account = account;
    posting.unit_kind = unit_kind;
    posting.unit = unit;
    posting.type = type;
    posting.amount = amount;
    posting.posting_id =
        PostingIdDigest(candidate.entry_id, candidate.postings.size(), posting);
    candidate.postings.push_back(std::move(posting));
  };

  const bool buy = fill.side == BrokerFill::Side::kBuy;
  append("POSITION_QUANTITY",
         PositionAccount(fill),
         UnitKind::kInstrumentQuantity,
         instrument_unit,
         buy ? PostingType::kDebit : PostingType::kCredit,
         fill.quantity);
  append("BROKER_POSITION_CLEARING",
         BrokerPositionAccount(fill),
         UnitKind::kInstrumentQuantity,
         instrument_unit,
         buy ? PostingType::kCredit : PostingType::kDebit,
         fill.quantity);
  append("BROKER_CASH_CLEARING",
         BrokerCashAccount(fill),
         UnitKind::kCurrency,
         "INR",
         buy ? PostingType::kDebit : PostingType::kCredit,
         candidate.gross_paise);
  append("CASH_PRINCIPAL",
         CashAccount(fill),
         UnitKind::kCurrency,
         "INR",
         buy ? PostingType::kCredit : PostingType::kDebit,
         candidate.gross_paise);
  if (fill.fees_paise != 0) {
    append("FEE_EXPENSE",
           FeeAccount(fill),
           UnitKind::kCurrency,
           "INR",
           PostingType::kDebit,
           fill.fees_paise);
    append("CASH_FEES",
           CashAccount(fill),
           UnitKind::kCurrency,
           "INR",
           PostingType::kCredit,
           fill.fees_paise);
  }

  if (!VerifyBalancedPostings(candidate.postings, error)) {
    return false;
  }
  candidate.entry_sha256 = EntryDigest(candidate);
  *out = std::move(candidate);
  return Accept(error);
}

bool ValidateAccountingEntry(const AccountingEntry& entry, std::string* error) {
  AccountingEntry expected;
  if (!BuildAccountingEntry(entry.fill, &expected, error)) {
    return false;
  }
  if (!VerifyBalancedPostings(entry.postings, error)) {
    return false;
  }
  if (entry.fill_sha256 != expected.fill_sha256) {
    return Reject(error, "fill SHA-256 does not match the canonical fill");
  }
  if (entry.entry_id != expected.entry_id) {
    return Reject(error, "entry ID does not match the canonical fill");
  }
  if (entry.gross_paise != expected.gross_paise) {
    return Reject(error, "entry gross paise does not match quantity*price");
  }
  if (entry.postings.size() != expected.postings.size()) {
    return Reject(error, "posting count or zero-fee representation is invalid");
  }
  for (std::size_t i = 0; i < entry.postings.size(); ++i) {
    if (!SamePosting(entry.postings[i], expected.postings[i])) {
      return Reject(error,
                    "postings differ from canonical order, identity, or "
                    "content");
    }
  }
  if (entry.entry_sha256 != expected.entry_sha256) {
    return Reject(error, "entry SHA-256 does not match canonical contents");
  }
  return Accept(error);
}

IngestResult InMemoryAccountingLedger::Ingest(const BrokerFill& fill) {
  AccountingEntry entry;
  std::string error;
  if (!BuildAccountingEntry(fill, &entry, &error)) {
    return IngestResultFor(IngestStatus::kInvalid, {}, std::move(error));
  }
  return Ingest(entry);
}

IngestResult InMemoryAccountingLedger::Ingest(const AccountingEntry& entry) {
  std::string error;
  if (!ValidateAccountingEntry(entry, &error)) {
    return IngestResultFor(IngestStatus::kInvalid, {}, std::move(error));
  }
  const FillKey key{entry.fill.broker, entry.fill.execution_id};
  const auto existing = entries_.find(key);
  if (existing != entries_.end()) {
    if (existing->second.fill_sha256 == entry.fill_sha256 &&
        existing->second.entry_sha256 == entry.entry_sha256) {
      return IngestResultFor(IngestStatus::kDuplicate,
                             existing->second.entry_id);
    }
    return IngestResultFor(
        IngestStatus::kConflict,
        existing->second.entry_id,
        "broker execution ID is already bound to a different fill");
  }
  const std::string entry_id = entry.entry_id;
  entries_.emplace(key, entry);
  return IngestResultFor(IngestStatus::kInserted, entry_id);
}

const AccountingEntry* InMemoryAccountingLedger::Find(
    const std::string& broker, const std::string& execution_id) const noexcept {
  const auto found = entries_.find({broker, execution_id});
  return found == entries_.end() ? nullptr : &found->second;
}

}  // namespace accounting
}  // namespace nirnay
