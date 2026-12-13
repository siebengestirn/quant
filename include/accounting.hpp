#ifndef NIRNAY_ACCOUNTING_HPP_
#define NIRNAY_ACCOUNTING_HPP_

#include "quant.hpp"

#include <cstddef>
#include <cstdint>
#include <map>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace nirnay {
namespace accounting {

struct BrokerFill {
  std::string broker;
  std::string execution_id;
  std::string proposal_id;
  std::string legal_entity;
  std::string account_id;
  std::string canonical_instrument_id;
  enum class Side { kBuy, kSell };
  Side side = Side::kBuy;
  int64_t quantity = 0;
  int64_t price_paise = 0;
  int64_t fees_paise = 0;
  int64_t occurred_at_utc_ns = 0;
  int64_t recorded_at_utc_ns = 0;
  std::string raw_evidence_sha256;
};

const char* SideName(BrokerFill::Side side) noexcept;

enum class UnitKind { kCurrency, kInstrumentQuantity };
enum class PostingType { kDebit, kCredit };

const char* UnitKindName(UnitKind kind) noexcept;
const char* PostingTypeName(PostingType type) noexcept;

struct Posting {
  std::string posting_id;
  std::string role;
  std::string account;
  UnitKind unit_kind = UnitKind::kCurrency;
  std::string unit;
  PostingType type = PostingType::kDebit;
  int64_t amount = 0;
};

struct AccountingEntry {
  BrokerFill fill;
  std::string fill_sha256;
  std::string entry_id;
  int64_t gross_paise = 0;
  std::vector<Posting> postings;
  std::string entry_sha256;
};

std::string Sha256Hex(std::string_view bytes);

bool ValidateBrokerFill(const BrokerFill& fill, std::string* error);
quant::Json::Object BrokerFillJson(const BrokerFill& fill);
bool ParseBrokerFill(const quant::Json& document,
                     BrokerFill* out,
                     std::string* error);

bool BrokerFillDigest(const BrokerFill& fill,
                      std::string* digest,
                      std::string* error);
bool BuildAccountingEntry(const BrokerFill& fill,
                          AccountingEntry* out,
                          std::string* error);

bool VerifyBalancedPostings(const std::vector<Posting>& postings,
                            std::string* error);

bool ValidateAccountingEntry(const AccountingEntry& entry, std::string* error);

enum class IngestStatus { kInserted, kDuplicate, kConflict, kInvalid };

const char* IngestStatusName(IngestStatus status) noexcept;

struct IngestResult {
  IngestStatus status = IngestStatus::kInvalid;
  std::string entry_id;
  std::string error;
};

class InMemoryAccountingLedger {
 public:
  IngestResult Ingest(const BrokerFill& fill);
  IngestResult Ingest(const AccountingEntry& entry);

  const AccountingEntry* Find(const std::string& broker,
                              const std::string& execution_id) const noexcept;
  std::size_t size() const noexcept {
    return entries_.size();
  }

 private:
  using FillKey = std::pair<std::string, std::string>;
  std::map<FillKey, AccountingEntry> entries_;
};

}
}

#endif
