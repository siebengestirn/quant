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

// A fill is an externally supplied execution contract, not proof that a broker
// authenticated it. raw_evidence_sha256 only commits to raw evidence retained
// elsewhere; this package neither captures that evidence nor verifies its
// signature, transport, completeness, freshness, or broker authenticity.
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

// Amounts are positive integers and the posting type carries the sign. Unit
// kind is part of the balance key: INR cash can never be netted against an
// instrument whose identifier happens to be "INR".
struct Posting {
  std::string posting_id;
  std::string role;
  std::string account;
  UnitKind unit_kind = UnitKind::kCurrency;
  std::string unit;
  PostingType type = PostingType::kDebit;
  int64_t amount = 0;
};

// All identifiers and digests are lowercase hexadecimal SHA-256 values. The
// entry ID is determined by the complete fill digest. A corrected fill must
// therefore be handled as a conflict at the broker execution-ID boundary, not
// silently overwrite an existing entry.
struct AccountingEntry {
  BrokerFill fill;
  std::string fill_sha256;
  std::string entry_id;
  int64_t gross_paise = 0;
  std::vector<Posting> postings;
  std::string entry_sha256;
};

// General-purpose SHA-256 is exposed so a caller can commit to exact raw
// evidence bytes without a crypto-library dependency. Hashing is not
// authentication.
std::string Sha256Hex(std::string_view bytes);

// Identifiers are non-empty printable ASCII tokens of at most 256 bytes.
// Quantity and price are positive, fees may be zero, both timestamps are
// positive Unix nanoseconds, and recording cannot precede occurrence. Fill
// validation also checks quantity*price and gross+fees for int64 overflow.
bool ValidateBrokerFill(const BrokerFill& fill, std::string* error);
quant::Json::Object BrokerFillJson(const BrokerFill& fill);
bool ParseBrokerFill(const quant::Json& document,
                     BrokerFill* out,
                     std::string* error);

// These operations have a strong output guarantee: out is unchanged on
// failure. Null output pointers are rejected. Digests use versioned domains,
// length-prefixed text, and fixed-width big-endian integers.
bool BrokerFillDigest(const BrokerFill& fill,
                      std::string* digest,
                      std::string* error);
bool BuildAccountingEntry(const BrokerFill& fill,
                          AccountingEntry* out,
                          std::string* error);

// Balance is checked independently for every (unit_kind, unit), using checked
// int64 totals. Zero legs are invalid; a zero-fee fill simply omits the fee
// pair. Empty journals, one-sided units, and arithmetic overflow are rejected.
bool VerifyBalancedPostings(const std::vector<Posting>& postings,
                            std::string* error);

// Rebuilds the canonical entry and verifies all derived values, posting order,
// IDs, and digests. This rejects reordered, netted, substituted, or otherwise
// non-canonical postings even if their aggregate happens to balance.
bool ValidateAccountingEntry(const AccountingEntry& entry, std::string* error);

enum class IngestStatus { kInserted, kDuplicate, kConflict, kInvalid };

const char* IngestStatusName(IngestStatus status) noexcept;

struct IngestResult {
  IngestStatus status = IngestStatus::kInvalid;
  std::string entry_id;
  std::string error;
};

// A deterministic model of the required ingestion semantics, not a production
// datastore. The idempotency key is (broker, execution_id). Replaying the same
// fill is a no-op; reusing that key for any different fill is a conflict.
// PostgreSQL adapters should enforce that key, entry_id, and posting_id with
// unique constraints and compare fill_sha256 after an idempotency-key conflict.
// This class is intentionally not thread-safe and makes no durability claim.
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

}  // namespace accounting
}  // namespace nirnay

#endif  // NIRNAY_ACCOUNTING_HPP_
