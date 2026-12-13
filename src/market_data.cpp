#include "quant.hpp"

#include "quant/instrument_identity.hpp"

#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <filesystem>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cctype>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <iomanip>
#include <limits>
#include <map>
#include <set>
#include <sstream>

namespace quant {
namespace {

// Legacy V2 route retained for non-history endpoints pending provider
// unification. History uses the documented V3 route below.
constexpr const char* kUpstoxBase = "https://api.upstox.com/v2";
constexpr const char* kUpstoxHistoryBase = "https://api.upstox.com/v3";
constexpr const char* kAssetsBase =
    "https://assets.upstox.com/market-quote/instruments/exchange";
constexpr const char* kFyersBase = "https://api-t1.fyers.in/api/v3";

bool StrictVolume(const Json& value, double* out);

std::string UrlEncode(std::string_view value) {
  static constexpr char kHex[] = "0123456789ABCDEF";
  std::string out;
  for (unsigned char c : value) {
    if (std::isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~') {
      out.push_back(static_cast<char>(c));
    } else {
      out.push_back('%');
      out.push_back(kHex[c >> 4]);
      out.push_back(kHex[c & 0x0f]);
    }
  }
  return out;
}

std::string CsvEscape(std::string value) {
  if (value.find_first_of(",\"\n") == std::string::npos)
    return value;
  std::string out = "\"";
  for (char c : value) {
    if (c == '"')
      out += "\"\"";
    else
      out.push_back(c);
  }
  return out + "\"";
}

std::string UniverseCsvContent(const std::vector<Instrument>& instruments) {
  std::ostringstream oss;
  oss << "symbol,exchange,isin,provider_key,name,security_type,tick_size,"
         "cas_eligible,eligible,reason,instrument_class,"
         "canonical_instrument_id\n";
  for (const Instrument& instrument : instruments) {
    oss << CsvEscape(instrument.symbol) << ',' << instrument.exchange << ','
        << instrument.isin << ',' << CsvEscape(instrument.provider_key) << ','
        << CsvEscape(instrument.name) << ',' << instrument.security_type << ','
        << instrument.tick_size << ','
        << (instrument.cas_eligible ? "true" : "false") << ','
        << (instrument.eligible ? "true" : "false") << ','
        << CsvEscape(instrument.eligibility_reason) << ','
        << static_cast<int>(instrument.instrument_class) << ','
        << CsvEscape(instrument.canonical_instrument_id) << '\n';
  }
  return oss.str();
}

[[maybe_unused]] bool WriteUniverseCsv(
    const std::string& path,
    const std::vector<Instrument>& instruments,
    std::string* error) {
  const std::string error_text =
      WriteTextFile(path, UniverseCsvContent(instruments));
  if (!error_text.empty()) {
    if (error)
      *error = error_text;
    return false;
  }
  return true;
}

std::string IndexKey(const std::string& symbol) {
  if (symbol == "NIFTY 50")
    return "NSE_INDEX|Nifty 50";
  if (symbol == "NIFTY BANK" || symbol == "BANKNIFTY")
    return "NSE_INDEX|Nifty Bank";
  if (symbol == "INDIA VIX")
    return "NSE_INDEX|India VIX";
  if (symbol == "GIFT NIFTY")
    return "GLOBAL_INDEX|SGX NIFTY";
  return "";
}

std::string SafeInstrumentIdentity(std::string value) {
  for (char& c : value) {
    const unsigned char byte = static_cast<unsigned char>(c);
    if (!(std::isalnum(byte) || c == '.' || c == '_' || c == ':' || c == '-'))
      c = '_';
  }
  return value.empty() ? std::string("UNKNOWN_ID") : value;
}

bool IsHistorySupported(const Instrument& instrument) {
  return instrument.eligible && !instrument.symbol.empty() &&
         !instrument.provider_key.empty() &&
         (!instrument.canonical_instrument_id.empty() ||
          !instrument.isin.empty()) &&
         std::isfinite(instrument.tick_size) && instrument.tick_size > 0.0 &&
         instrument.instrument_class == InstrumentClass::kCashEquity &&
         instrument.security_type == "NORMAL" &&
         instrument.symbol.find('&') == std::string::npos;
}

// Suspended records are classified from the raw suspended array, before the
// equity-only filter discards anything. Both provider keys and symbols are
// collected because the BOD feed uses both across files.
void CollectSuspendedKeys(const Json& root, std::set<std::string>* keys) {
  if (root.type() != Json::Type::kArray)
    return;
  for (const Json& item : root.array()) {
    if (item.type() != Json::Type::kObject)
      continue;
    for (const char* field : {"instrument_key", "trading_symbol"}) {
      const Json* value = item.Find(field);
      if (value != nullptr && value->type() == Json::Type::kString &&
          !value->as_string().empty())
        keys->insert(value->as_string());
    }
  }
}

std::vector<Instrument> ParseInstruments(const Json& root) {
  std::vector<Instrument> instruments;
  if (root.type() != Json::Type::kArray)
    return instruments;
  for (const Json& item : root.array()) {
    if (item.Find("segment") == nullptr ||
        item.Find("segment")->as_string() != "NSE_EQ") {
      continue;
    }
    if (item.Find("instrument_type") == nullptr ||
        item.Find("instrument_type")->as_string() != "EQ") {
      continue;
    }
    const Json* symbol = item.Find("trading_symbol");
    const Json* key = item.Find("instrument_key");
    if (symbol == nullptr || key == nullptr)
      continue;
    Instrument instrument;
    instrument.symbol = symbol->as_string();
    instrument.provider_key = key->as_string();
    instrument.exchange = item.Find("exchange") != nullptr
                              ? item.Find("exchange")->as_string()
                              : "";
    instrument.isin =
        item.Find("isin") != nullptr ? item.Find("isin")->as_string() : "";
    // W1 identity is derived here, once, from the verified master components.
    // Provider symbols and keys remain versioned aliases downstream.
    instrument.canonical_instrument_id =
        CanonicalInstrumentId(instrument.exchange,
                              item.Find("segment")->as_string(),
                              instrument.isin,
                              item.Find("instrument_type")->as_string());
    instrument.name =
        item.Find("name") != nullptr ? item.Find("name")->as_string() : "";
    instrument.security_type = item.Find("security_type") != nullptr
                                   ? item.Find("security_type")->as_string()
                                   : "";
    // Taxonomy-aligned assignment (R9-014): every NSE_EQ/EQ record is a
    // cash equity. The provider security_type is preserved separately and
    // still gates eligibility (only NORMAL is eligible), so SME and other
    // non-NORMAL cash records keep their explicit ineligibility reason
    // without inventing a coarse pseudo-class.
    if (item.Find("segment")->as_string().find("INDEX") != std::string::npos) {
      instrument.instrument_class = InstrumentClass::kIndex;
    } else {
      instrument.instrument_class = InstrumentClass::kCashEquity;
    }
    instrument.tick_size = item.Find("tick_size") != nullptr
                               ? item.Find("tick_size")->as_double(0.0)
                               : 0.0;
    instrument.freeze_quantity =
        item.Find("freeze_quantity") != nullptr
            ? item.Find("freeze_quantity")->as_double(0.0)
            : 0.0;
    instrument.cas_eligible = item.Find("cas_eligible") != nullptr &&
                              item.Find("cas_eligible")->as_bool(false);
    instruments.push_back(instrument);
  }
  std::sort(instruments.begin(),
            instruments.end(),
            [](const Instrument& a, const Instrument& b) {
              return a.symbol < b.symbol;
            });
  return instruments;
}

bool DownloadGzipJson(const HttpClient& http,
                      const std::string& url,
                      Json* out,
                      std::string* error,
                      std::string* compressed_bytes = nullptr) {
  const HttpResponse response = http.Get(url, {});
  if (!response.error.empty()) {
    if (error)
      *error = "HTTP error (" + response.error + ")";
    return false;
  }
  if (response.status != 200) {
    if (error)
      *error = "HTTP status " + std::to_string(response.status);
    return false;
  }
  if (compressed_bytes != nullptr)
    *compressed_bytes = response.body;
  const std::vector<uint8_t> bytes(response.body.begin(), response.body.end());
  const std::vector<uint8_t> decoded = Gunzip(bytes, error);
  if (decoded.empty())
    return false;
  return Json::Parse(
      std::string_view(reinterpret_cast<const char*>(decoded.data()),
                       decoded.size()),
      out,
      error);
}

}  // namespace

namespace {

// Universe audit identity uses the same SHA-256 algorithm as the dataset
// contract, so a content digest has one meaning across the whole system.
std::string UniverseAuditDigest(const std::string& content) {
  return Sha256Hex(content);
}

bool AppendUniverseAudit(Journal* journal,
                         const char* action,
                         const std::string& transaction_id,
                         const std::string& digest,
                         size_t records,
                         std::string* error) {
  if (journal == nullptr) {
    if (error)
      *error = "universe publication requires an audit journal";
    return false;
  }
  Json::Object payload;
  payload["action"] = Json::String(action);
  payload["transaction_id"] = Json::String(transaction_id);
  payload["content_digest"] = Json::String(digest);
  payload["schema_version"] = Json::UInteger(1);
  payload["records"] = Json::UInteger(static_cast<uint64_t>(records));
  Event event;
  event.type = EventType::kHeartbeat;
  event.payload = Json::ObjectValue(payload).Dump();
  return journal->Append(&event, error);
}

bool BuildUniverseTransactions(Journal* journal,
                               std::map<std::string, UniverseTransaction>* out,
                               std::string* error) {
  if (journal == nullptr || out == nullptr) {
    if (error)
      *error = "transaction reconstruction requires a journal";
    return false;
  }
  out->clear();
  auto fail = [error](const std::string& reason) {
    if (error)
      *error = reason;
    return false;
  };
  const std::vector<Event> events = journal->Replay(error);
  if (error != nullptr && !error->empty())
    return false;
  for (const Event& event : events) {
    if (event.type != EventType::kHeartbeat)
      continue;
    Json payload;
    std::string parse_error;
    if (!Json::Parse(event.payload, &payload, &parse_error))
      continue;  // Unrelated heartbeat payloads are not universe records.
    const Json* action = payload.Find("action");
    if (action == nullptr || action->type() != Json::Type::kString ||
        (action->as_string() != "UNIVERSE_PUBLISH" &&
         action->as_string() != "UNIVERSE_PUBLISH_COMMIT"))
      continue;
    const Json* tx = payload.Find("transaction_id");
    const Json* digest = payload.Find("content_digest");
    const Json* size = payload.Find("records");
    if (tx == nullptr || digest == nullptr || size == nullptr ||
        tx->type() != Json::Type::kString ||
        digest->type() != Json::Type::kString || !size->is_exact_integer())
      return fail("malformed universe transaction record");
    const std::string id = tx->as_string();
    const std::string value = digest->as_string();
    const int64_t records = size->as_int(0);
    if (id.empty() || value.empty() || records < 0)
      return fail("malformed universe transaction identity");
    UniverseTransaction& transaction = (*out)[id];
    if (transaction.id.empty())
      transaction.id = id;
    if (action->as_string() == "UNIVERSE_PUBLISH") {
      if (transaction.published)
        return fail("duplicate publish-begin record for one transaction");
      if (transaction.committed &&
          (transaction.digest != value ||
           transaction.size != static_cast<size_t>(records)))
        return fail("committed transaction id reused with a different payload");
      transaction.digest = value;
      transaction.size = static_cast<size_t>(records);
      transaction.published = true;
      ++transaction.publishes;
    } else {
      if (!transaction.published)
        return fail("commit without a publish record");
      if (transaction.digest != value ||
          transaction.size != static_cast<size_t>(records))
        return fail("commit record conflicts with its publish record");
      transaction.committed = true;
      ++transaction.commits;
      if (transaction.commits > 1)
        return fail("duplicate commit record for one transaction");
    }
  }
  return true;
}

bool SyncDirectory(const std::string& path, std::string* error) {
  const size_t slash = path.find_last_of('/');
  const std::string directory =
      slash == std::string::npos ? "." : path.substr(0, slash);
  const int fd = open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (fd < 0 || fsync(fd) != 0) {
    if (fd >= 0)
      close(fd);
    if (error)
      *error = "universe directory synchronization failed";
    return false;
  }
  close(fd);
  return true;
}

}  // namespace

bool ValidTransactionId(std::string_view id) {
  if (id.empty() || id.size() > 64)
    return false;
  const unsigned char first = static_cast<unsigned char>(id.front());
  if (!(std::isalnum(first) || id.front() == '_'))
    return false;
  for (char c : id) {
    const unsigned char value = static_cast<unsigned char>(c);
    if (!(std::isalnum(value) || c == '_' || c == '-'))
      return false;
  }
  return true;
}

bool WriteStagedExclusive(const std::string& directory,
                          const std::string& name,
                          const std::string& content,
                          std::string* error) {
  auto fail = [error](const char* reason) {
    if (error)
      *error = reason;
    return false;
  };
  int dirfd = open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (dirfd < 0)
    return fail("cannot open publication directory");
  int fd = openat(dirfd,
                  name.c_str(),
                  O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
                  0600);
  if (fd < 0) {
    close(dirfd);
    return fail("exclusive staging creation failed");
  }
  struct stat metadata{};
  if (fstat(fd, &metadata) != 0 || !S_ISREG(metadata.st_mode)) {
    close(fd);
    close(dirfd);
    return fail("staging object is not a regular file");
  }
  size_t written = 0;
  while (written < content.size()) {
    const ssize_t count =
        write(fd, content.data() + written, content.size() - written);
    if (count < 0 && errno == EINTR)
      continue;
    if (count <= 0) {
      close(fd);
      close(dirfd);
      return fail("staged write failed");
    }
    written += static_cast<size_t>(count);
  }
  const bool durable = fsync(fd) == 0;
  close(fd);
  const bool directory_durable = fsync(dirfd) == 0;
  close(dirfd);
  if (!durable || !directory_durable)
    return fail("staged fsync failed");
  return true;
}

bool ReadNoFollow(int dir_fd,
                  const std::string& name,
                  std::string* content,
                  std::string* error) {
  int fd = openat(
      dir_fd, name.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
  if (fd < 0) {
    if (error)
      *error = "publication object rejected: " + name;
    return false;
  }
  struct stat metadata{};
  if (fstat(fd, &metadata) != 0 || !S_ISREG(metadata.st_mode)) {
    close(fd);
    if (error)
      *error = "publication object is not a regular file: " + name;
    return false;
  }
  content->clear();
  char buffer[16384];
  while (true) {
    const ssize_t count = read(fd, buffer, sizeof(buffer));
    if (count < 0 && errno == EINTR)
      continue;
    if (count < 0) {
      close(fd);
      if (error)
        *error = "publication object read failed: " + name;
      return false;
    }
    if (count == 0)
      break;
    content->append(buffer, static_cast<size_t>(count));
  }
  close(fd);
  return true;
}

int ObjectTypeNoFollow(int dir_fd, const std::string& name) {
  struct stat metadata{};
  if (fstatat(dir_fd, name.c_str(), &metadata, AT_SYMLINK_NOFOLLOW) != 0)
    return -1;
  return S_ISREG(metadata.st_mode) ? 0 : 1;
}

int OpenPublicationDirectory(const std::string& path, std::string* error) {
  const size_t separator = path.find_last_of('/');
  const std::string directory =
      separator == std::string::npos ? "." : path.substr(0, separator);
  int fd = open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (fd < 0 && error)
    *error = "cannot pin publication directory";
  return fd;
}

bool RenameStaged(const std::string& directory,
                  const std::string& from,
                  const std::string& to,
                  std::string* error) {
  int dirfd = open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (dirfd < 0) {
    if (error)
      *error = "cannot open publication directory for rename";
    return false;
  }
  const bool ok = renameat(dirfd, from.c_str(), dirfd, to.c_str()) == 0 &&
                  fsync(dirfd) == 0;
  close(dirfd);
  if (!ok && error)
    *error = "descriptor-relative publication rename failed";
  return ok;
}

bool WriteAndSyncFile(const std::string& path,
                      const std::string& content,
                      std::string* error) {
  const int fd =
      open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
  if (fd < 0) {
    if (error)
      *error = "cannot open staged universe file";
    return false;
  }
  size_t written = 0;
  while (written < content.size()) {
    const ssize_t count =
        write(fd, content.data() + written, content.size() - written);
    if (count < 0 && errno == EINTR)
      continue;
    if (count <= 0) {
      close(fd);
      if (error)
        *error = "staged universe write failed";
      return false;
    }
    written += static_cast<size_t>(count);
  }
  if (fsync(fd) != 0) {
    close(fd);
    if (error)
      *error = "staged universe fsync failed";
    return false;
  }
  if (close(fd) != 0) {
    if (error)
      *error = "staged universe close failed";
    return false;
  }
  return true;
}

bool PublishUniverse(const std::string& path,
                     const std::string& content,
                     Journal* journal,
                     const std::string& transaction_id,
                     PublicationFailurePoint inject,
                     std::string* error) {
  auto fail = [error](const std::string& reason) {
    if (error)
      *error = reason;
    return false;
  };
  if (!ValidTransactionId(transaction_id))
    return fail("publication transaction id violates canonical grammar");
  std::map<std::string, UniverseTransaction> known;
  if (!BuildUniverseTransactions(journal, &known, error)) {
    return false;
  }
  const std::string digest = UniverseAuditDigest(content);
  const auto prior = known.find(transaction_id);
  if (prior != known.end()) {
    if (prior->second.digest != digest || prior->second.size != content.size())
      return fail("transaction id reused with a different payload");
    if (prior->second.committed) {
      std::ifstream published(path, std::ios::binary);
      const std::string current((std::istreambuf_iterator<char>(published)),
                                std::istreambuf_iterator<char>());
      if (UniverseAuditDigest(current) != digest ||
          current.size() != content.size())
        return fail("committed transaction target was modified externally");
      return true;  // Idempotent retry: no rewrite and no new audit record.
    }
    return fail("pending transaction requires recovery, not a new publish");
  }
  const std::string staging_name = ".staging." + transaction_id;
  const size_t separator = path.find_last_of('/');
  const std::string directory =
      separator == std::string::npos ? "." : path.substr(0, separator);
  const std::string staged = directory + "/" + staging_name;
  if (!WriteStagedExclusive(directory, staging_name, content, error)) {
    return false;
  }
  const std::string staged_content = [](const std::string& p) {
    std::ifstream input(p, std::ios::binary);
    return std::string((std::istreambuf_iterator<char>(input)),
                       std::istreambuf_iterator<char>());
  }(staged);
  if (UniverseAuditDigest(staged_content) != digest ||
      staged_content.size() != content.size())
    return fail("staged content digest does not match transaction identity");
  if (!AppendUniverseAudit(journal,
                           "UNIVERSE_PUBLISH",
                           transaction_id,
                           digest,
                           content.size(),
                           error))
    return false;
  if (inject == PublicationFailurePoint::kAfterAuditBeforeRename)
    return false;
  const size_t final_separator = path.find_last_of('/');
  const std::string final_name = final_separator == std::string::npos
                                     ? path
                                     : path.substr(final_separator + 1);
  if (!RenameStaged(directory, staging_name, final_name, error)) {
    return false;
  }
  if (inject == PublicationFailurePoint::kAfterRenameBeforeCommit)
    return false;
  std::string final_content;
  int publish_dir_fd = OpenPublicationDirectory(path, error);
  if (publish_dir_fd < 0)
    return false;
  const bool final_ok =
      ReadNoFollow(publish_dir_fd, final_name, &final_content, error);
  close(publish_dir_fd);
  if (!final_ok)
    return false;
  if (UniverseAuditDigest(final_content) != digest ||
      final_content.size() != content.size())
    return fail("published content digest does not match transaction identity");
  return AppendUniverseAudit(journal,
                             "UNIVERSE_PUBLISH_COMMIT",
                             transaction_id,
                             digest,
                             content.size(),
                             error);
}

bool RecoverUniversePublication(const std::string& path,
                                Journal* journal,
                                UniverseRecoveryReport* report,
                                std::string* error,
                                PublicationFailurePoint inject) {
  auto fail = [error](const std::string& reason) {
    if (error)
      *error = reason;
    return false;
  };
  UniverseRecoveryReport local;
  std::map<std::string, UniverseTransaction> transactions;
  if (!BuildUniverseTransactions(journal, &transactions, error))
    return false;
  int dir_fd = OpenPublicationDirectory(path, nullptr);
  if (dir_fd < 0) {
    if (transactions.empty())
      return true;
    if (error)
      *error = "publication directory unavailable for pending transactions";
    return false;
  }
  const size_t separator = path.find_last_of('/');
  const std::string directory =
      separator == std::string::npos ? "." : path.substr(0, separator);
  const std::string final_name =
      separator == std::string::npos ? path : path.substr(separator + 1);
  for (const auto& [id, transaction] : transactions) {
    if (transaction.committed) {
      ++local.committed;
      continue;
    }
    const std::string staging_name = ".staging." + id;
    bool published = false;
    const int staged_type = ObjectTypeNoFollow(dir_fd, staging_name);
    if (staged_type == 1) {
      close(dir_fd);
      return fail("staged publication object is not a regular file");
    }
    if (staged_type == 0) {
      std::string staged_content;
      if (!ReadNoFollow(dir_fd, staging_name, &staged_content, error)) {
        close(dir_fd);
        return false;
      }
      if (UniverseAuditDigest(staged_content) == transaction.digest &&
          staged_content.size() == transaction.size) {
        if (inject ==
            PublicationFailurePoint::kAfterRecoveryVerificationBeforeRename) {
          close(dir_fd);
          return fail("recovery fault injected before rename");
        }
        if (!RenameStaged(directory, staging_name, final_name, error)) {
          close(dir_fd);
          return false;
        }
        published = true;
      }
    }
    if (!published) {
      const int final_type = ObjectTypeNoFollow(dir_fd, final_name);
      if (final_type == 1) {
        close(dir_fd);
        return fail("final publication object is not a regular file");
      }
      if (final_type == 0) {
        std::string final_content;
        if (!ReadNoFollow(dir_fd, final_name, &final_content, error)) {
          close(dir_fd);
          return false;
        }
        if (UniverseAuditDigest(final_content) == transaction.digest &&
            final_content.size() == transaction.size)
          published = true;
      }
    }
    if (!published) {
      local.unresolved.push_back(id);
      continue;
    }
    if (!SyncDirectory(path, error)) {
      close(dir_fd);
      return false;
    }
    if (!AppendUniverseAudit(journal,
                             "UNIVERSE_PUBLISH_COMMIT",
                             id,
                             transaction.digest,
                             transaction.size,
                             error)) {
      close(dir_fd);
      return false;
    }
    ++local.recovered;
  }
  close(dir_fd);
  if (report)
    *report = local;
  if (!local.unresolved.empty())
    return fail("unresolved universe publication transactions: " +
                std::to_string(local.unresolved.size()));
  return true;
}

// ---------------------------------------------------------------------------
// Normalisation helpers.

// ---------------------------------------------------------------------------
bool ParseFixedDecimal(const std::string& text,
                       size_t at,
                       size_t count,
                       int* value) {
  if (at > text.size() || count > text.size() - at)
    return false;
  int parsed = 0;
  for (size_t i = 0; i < count; ++i) {
    const unsigned char c = static_cast<unsigned char>(text[at + i]);
    if (!std::isdigit(c))
      return false;
    parsed = parsed * 10 + (c - '0');
  }
  *value = parsed;
  return true;
}

// ---------------------------------------------------------------------------
int64_t ParseIsoTimestampMs(const std::string& text) {
  // Grammar: YYYY-MM-DDTHH:MM:SS[.1-3 digits](Z|z|+HH:MM|-HH:MM). Every
  // component is validated before a calendar table is indexed or timegm is
  // called. Each failure path returns the explicit sentinel -1.
  constexpr size_t kShape = 19;
  if (text.size() < kShape + 1 || text[4] != '-' || text[7] != '-' ||
      text[10] != 'T' || text[13] != ':' || text[16] != ':')
    return -1;

  int year = 0;
  int month = 0;
  int day = 0;
  int hour = 0;
  int minute = 0;
  int second = 0;
  if (!ParseFixedDecimal(text, 0, 4, &year) ||
      !ParseFixedDecimal(text, 5, 2, &month) ||
      !ParseFixedDecimal(text, 8, 2, &day) ||
      !ParseFixedDecimal(text, 11, 2, &hour) ||
      !ParseFixedDecimal(text, 14, 2, &minute) ||
      !ParseFixedDecimal(text, 17, 2, &second))
    return -1;

  // The month range check precedes the days-in-month lookup. A leap second
  // is rejected rather than normalised into the following minute.
  if (year < 1970 || month < 1 || month > 12)
    return -1;
  static constexpr int kDaysInMonth[] = {
      31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  const bool leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0;
  const int max_day = kDaysInMonth[month - 1] + ((month == 2 && leap) ? 1 : 0);
  if (day < 1 || day > max_day || hour > 23 || minute > 59 || second > 59)
    return -1;

  size_t at = kShape;
  int millis = 0;
  if (at < text.size() && text[at] == '.') {
    ++at;
    size_t digits = 0;
    while (at < text.size() &&
           std::isdigit(static_cast<unsigned char>(text[at]))) {
      if (digits < 3)
        millis = millis * 10 + (text[at] - '0');
      ++digits;
      ++at;
    }
    if (digits < 1 || digits > 3)
      return -1;
    while (digits < 3) {
      millis *= 10;
      ++digits;
    }
  }

  int offset_minutes = 0;
  if (at < text.size() && (text[at] == 'Z' || text[at] == 'z')) {
    ++at;
  } else if (at + 6 <= text.size() && (text[at] == '+' || text[at] == '-')) {
    if (text[at + 3] != ':')
      return -1;
    int offset_hour = 0;
    int offset_minute = 0;
    if (!ParseFixedDecimal(text, at + 1, 2, &offset_hour) ||
        !ParseFixedDecimal(text, at + 4, 2, &offset_minute))
      return -1;
    if (offset_hour > 23 || offset_minute > 59)
      return -1;
    offset_minutes =
        (text[at] == '+' ? 1 : -1) * (offset_hour * 60 + offset_minute);
    at += 6;
  } else {
    return -1;
  }
  if (at != text.size())
    return -1;

  std::tm time{};
  time.tm_year = year - 1900;
  time.tm_mon = month - 1;
  time.tm_mday = day;
  time.tm_hour = hour;
  time.tm_min = minute;
  time.tm_sec = second;
  const std::time_t base = timegm(&time);
  if (base < 0)
    return -1;
  return static_cast<int64_t>(base) * 1000 + millis -
         static_cast<int64_t>(offset_minutes) * 60000;
}

int64_t ParseProviderMillis(const Json* value) {
  if (value == nullptr)
    return 0;
  if (value->type() == Json::Type::kString) {
    const std::string text = value->as_string();
    if (text.find('T') != std::string::npos)
      return ParseIsoTimestampMs(text);
    if (text.empty())
      return 0;
    try {
      size_t used = 0;
      const long long parsed = std::stoll(text, &used, 10);
      return used == text.size() ? static_cast<int64_t>(parsed) : -1;
    } catch (...) {
      return -1;
    }
  }
  if (value->is_exact_integer())
    return value->as_int(0);
  return -1;
}

bool TimestampWithinSkew(int64_t timestamp_ms, int64_t wall_now_ms) {
  constexpr int64_t kMaxFutureSkewMs = 5 * 60 * 1000;
  constexpr int64_t kMaxPastSkewMs = 10LL * 365 * 24 * 60 * 60 * 1000;
  return timestamp_ms > 0 && timestamp_ms <= wall_now_ms + kMaxFutureSkewMs &&
         timestamp_ms >= wall_now_ms - kMaxPastSkewMs;
}

Quote NormalizeUpstoxQuote(const Json& item,
                           const std::string& symbol,
                           const std::string& provider_key,
                           const Instrument* matched) {
  Quote quote;
  quote.symbol = symbol;
  quote.provider_key = provider_key;
  quote.permanent_id = ProvisionalPermanentId(symbol, provider_key);
  // Legacy normalization never assigns canonical identity. Only a verified
  // ResolutionProof may populate it; master-record aliases are not evidence.
  (void)matched;
  quote.canonical_instrument_id.clear();
  ProvisionalVenueIdentity(provider_key, &quote.venue, &quote.listing_id);
  quote.source = Provider::kUpstox;
  // R9-017: provenance stays UNBOUND here. A parsed Json item is not the raw
  // payload bytes, so no capture digest can honestly be claimed at this
  // layer. Trusted ingestion that holds the exact response bytes binds
  // provenance (see FetchQuotes); until then SourceAdmissible fails closed.
  quote.receive_timestamp_ms =
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::steady_clock::now().time_since_epoch())
          .count();
  const Json* last = item.Find("last_price");
  quote.last = last == nullptr ? 0.0 : last->as_double(0.0);
  const Json* volume = item.Find("volume");
  if (volume == nullptr) {
    quote.volume_validity = VolumeValidity::kMissing;
    quote.volume = 0.0;
  } else if (!StrictVolume(*volume, &quote.volume)) {
    quote.volume_validity = VolumeValidity::kInvalid;
    quote.volume = 0.0;
  } else {
    quote.volume_validity = VolumeValidity::kValid;
  }
  // Upstox provides distinct feed-update and last-trade times. Keep both.
  const Json* update = item.Find("timestamp");
  const Json* trade = item.Find("last_trade_time");
  const int64_t wall_now =
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::system_clock::now().time_since_epoch())
          .count();
  // Independent chronology field. The monotonic receive timestamp above is
  // for elapsed-time measurement and is never treated as a UTC event time.
  quote.receive_wall_clock_ms = wall_now;
  quote.provider_timestamp_ms = ParseProviderMillis(update);
  quote.last_trade_timestamp_ms = ParseProviderMillis(trade);
  if (!TimestampWithinSkew(quote.provider_timestamp_ms, wall_now) ||
      !TimestampWithinSkew(quote.last_trade_timestamp_ms, wall_now)) {
    quote.provider_timestamp_ms = 0;
    quote.last_trade_timestamp_ms = 0;
    quote.exchange_timestamp_ms = 0;
    quote.quality = "invalid_timestamp";
  } else {
    quote.exchange_timestamp_ms = quote.last_trade_timestamp_ms;
  }
  if (const Json* ohlc = item.Find("ohlc")) {
    quote.open = ohlc->Find("open") != nullptr
                     ? ohlc->Find("open")->as_double(0.0)
                     : 0.0;
    quote.high = ohlc->Find("high") != nullptr
                     ? ohlc->Find("high")->as_double(0.0)
                     : 0.0;
    quote.low =
        ohlc->Find("low") != nullptr ? ohlc->Find("low")->as_double(0.0) : 0.0;
    quote.close = ohlc->Find("close") != nullptr
                      ? ohlc->Find("close")->as_double(0.0)
                      : 0.0;
  }
  if (const Json* depth = item.Find("depth")) {
    if (const Json* buy = depth->Find("buy");
        buy != nullptr && !buy->array().empty()) {
      quote.bid = buy->array().front().Find("price") != nullptr
                      ? buy->array().front().Find("price")->as_double(0.0)
                      : 0.0;
      quote.bid_qty = buy->array().front().Find("quantity") != nullptr
                          ? buy->array().front().Find("quantity")->as_int(0)
                          : 0;
    }
    if (const Json* sell = depth->Find("sell");
        sell != nullptr && !sell->array().empty()) {
      quote.ask = sell->array().front().Find("price") != nullptr
                      ? sell->array().front().Find("price")->as_double(0.0)
                      : 0.0;
      quote.ask_qty = sell->array().front().Find("quantity") != nullptr
                          ? sell->array().front().Find("quantity")->as_int(0)
                          : 0;
    }
  }
  if (quote.quality == "invalid_timestamp") {
    // Invalid time remains explicit; no depth assessment can repair it.
  } else if (quote.bid <= 0.0 || quote.ask < quote.bid) {
    quote.quality = "missing_depth";
  } else {
    quote.quality = "ok";
  }
  return quote;
}

Quote NormalizeUpstoxQuote(const Json& item,
                           const std::string& symbol,
                           const std::string& provider_key,
                           const ResolutionProof* proof) {
  Quote quote = NormalizeUpstoxQuote(item, symbol, provider_key);
  if (proof != nullptr && proof->resolution_status == "RESOLVED") {
    quote.canonical_instrument_id = proof->canonical_instrument_id;
    quote.venue = proof->exchange;
    quote.listing_id = proof->listing_id;
  } else {
    quote.canonical_instrument_id.clear();
    quote.venue.clear();
    quote.listing_id.clear();
  }
  return quote;
}

double SpreadBps(const Quote& quote) {
  if (!(quote.ask > 0.0) || !(quote.bid > 0.0) || quote.ask < quote.bid) {
    return std::numeric_limits<double>::infinity();
  }
  const double mid = (quote.ask + quote.bid) / 2.0;
  return mid > 0.0 ? (quote.ask - quote.bid) / mid * 10000.0
                   : std::numeric_limits<double>::infinity();
}

bool ProviderFreshnessUnknown(const Quote& quote) {
  return quote.provider_timestamp_ms <= 0;
}

bool TradeFreshnessUnknown(const Quote& quote) {
  return quote.last_trade_timestamp_ms <= 0;
}

bool IsStaleProviderUpdate(const Quote& quote,
                           int64_t now_ms,
                           int max_age_seconds) {
  // Missing provider time is UNKNOWN, never silently inferred from last trade.
  if (ProviderFreshnessUnknown(quote))
    return false;
  return now_ms - quote.provider_timestamp_ms >
         static_cast<int64_t>(max_age_seconds) * 1000;
}

bool IsStaleTrade(const Quote& quote, int64_t now_ms, int max_age_seconds) {
  if (TradeFreshnessUnknown(quote))
    return false;
  return now_ms - quote.last_trade_timestamp_ms >
         static_cast<int64_t>(max_age_seconds) * 1000;
}

bool IsStale(const Quote& quote, int64_t now_ms, int max_age_seconds) {
  return IsStaleProviderUpdate(quote, now_ms, max_age_seconds);
}

std::vector<Instrument> ApplyEligibility(
    std::vector<Instrument> instruments,
    const std::vector<Instrument>& suspended,
    bool status_data_available,
    const Config& config) {
  std::set<std::string> suspended_isins;
  for (const Instrument& instrument : suspended) {
    if (!instrument.isin.empty())
      suspended_isins.insert(instrument.isin);
  }
  for (Instrument& instrument : instruments) {
    std::string reason = "eligible";
    bool eligible = true;
    if (!status_data_available) {
      eligible = false;
      reason =
          "INELIGIBLE_PENDING_VERIFICATION: surveillance status unavailable";
    } else if (instrument.instrument_class != InstrumentClass::kCashEquity) {
      eligible = false;
      reason = "not an ordinary equity";
    } else if (instrument.security_type != "NORMAL") {
      eligible = false;
      reason = "non-normal security type";
    } else if (instrument.symbol.find('&') != std::string::npos) {
      eligible = false;
      reason = "non-standard symbol";
    } else if (!instrument.isin.empty() &&
               suspended_isins.count(instrument.isin) > 0) {
      eligible = false;
      reason = "suspended";
    } else if (!(instrument.tick_size > 0.0)) {
      eligible = false;
      reason = "invalid tick size";
    }
    instrument.eligible = eligible;
    instrument.eligibility_reason = reason;
  }
  (void)config;
  return instruments;
}

// ---------------------------------------------------------------------------
// MarketDataService.
// ---------------------------------------------------------------------------
MarketDataService::MarketDataService(Config config, Journal* journal)
    : config_(std::move(config)), journal_(journal) {
}

std::vector<FeedStatus> MarketDataService::CheckFeeds() const {
  std::vector<FeedStatus> statuses;
  const HttpClient http(config_.http_timeout_seconds);

  FeedStatus upstox;
  upstox.provider = Provider::kUpstox;
  const Secret token = ResolveSecret(config_, "UPSTOX_ANALYTICS_TOKEN");
  if (token.value.empty()) {
    upstox.detail = "credential absent (service name checked only)";
  } else {
    const HttpResponse response =
        http.Get(std::string(kUpstoxBase) + "/market/status/NSE",
                 {{"Authorization", "Bearer " + token.value},
                  {"Accept", "application/json"}});
    upstox.latency_ms = response.elapsed_ms;
    Json root;
    std::string error;
    if (!response.error.empty()) {
      upstox.detail = "transport error: " + response.error;
    } else if (!Json::Parse(response.body, &root, &error)) {
      upstox.detail = "invalid response: " + error;
    } else {
      const Json* status = root.Find("status");
      const Json* data = root.Find("data");
      const Json* market = data == nullptr ? nullptr : data->Find("status");
      if (status != nullptr && status->as_string() == "success" &&
          market != nullptr) {
        upstox.available = true;
        upstox.detail = "read-only analytics token working; NSE status=" +
                        market->as_string();
      } else {
        upstox.detail = "provider rejected token or malformed response";
      }
    }
  }
  statuses.push_back(upstox);

  FeedStatus fyers;
  fyers.provider = Provider::kFyers;
  const Secret app_id = ResolveSecret(config_, "FYERS_APP_ID");
  const Secret access = ResolveSecret(config_, "FYERS_ACCESS_TOKEN");
  if (app_id.value.empty() || access.value.empty()) {
    fyers.detail = "credential absent (service name checked only)";
  } else {
    const HttpResponse response =
        http.Get(std::string(kFyersBase) + "/profile",
                 {{"Authorization", app_id.value + ":" + access.value}});
    fyers.latency_ms = response.elapsed_ms;
    Json root;
    std::string error;
    if (!response.error.empty()) {
      fyers.detail = "transport error: " + response.error;
    } else if (!Json::Parse(response.body, &root, &error)) {
      fyers.detail = "invalid response: " + error;
    } else {
      const Json* status = root.Find("s");
      if (status != nullptr && status->as_string() == "ok") {
        fyers.available = true;
        fyers.detail = "profile reachable";
      } else {
        const Json* code = root.Find("code");
        const Json* message = root.Find("message");
        fyers.detail =
            "token unusable: code=" +
            (code == nullptr ? "?" : std::to_string(code->as_int(0))) +
            " message=" + (message == nullptr ? "?" : message->as_string());
      }
    }
  }
  statuses.push_back(fyers);
  return statuses;
}

UniverseResult MarketDataService::SyncUniverse() const {
  UniverseResult result;
  const HttpClient http(config_.http_timeout_seconds);
  Json instruments_json;
  std::string compressed_bod;
  const bool downloaded =
      DownloadGzipJson(http,
                       std::string(kAssetsBase) + "/NSE.json.gz",
                       &instruments_json,
                       &result.error,
                       &compressed_bod);
  UniverseSourceCapture capture;
  if (!compressed_bod.empty()) {
    const std::filesystem::path raw_directory =
        std::filesystem::path(config_.universe_path).parent_path() /
        "universe-raw";
    capture = PreserveUniverseSourceCapture(
        raw_directory.string(), compressed_bod, &result.error);
    if (capture.sha256.empty())
      return result;
  }
  if (!downloaded)
    return result;
  Json suspended_json;
  std::string suspended_error;
  bool status_data_available = true;
  if (!DownloadGzipJson(
          http,
          std::string(kAssetsBase) + "/suspended-instrument.json.gz",
          &suspended_json,
          &suspended_error)) {
    suspended_json = Json::Array({});
    status_data_available = false;
  }
  result.instruments = ParseInstruments(instruments_json);
  result.total_fetched = instruments_json.type() == Json::Type::kArray
                             ? instruments_json.array().size()
                             : 0;
  std::set<std::string> suspended_keys;
  CollectSuspendedKeys(suspended_json, &suspended_keys);
  result.census = BuildRawUniverseCensus(instruments_json, suspended_keys);
  result.census.raw_capture_sha256 = capture.sha256;
  result.census.raw_capture_path = capture.path;
  result.suspended = ParseInstruments(suspended_json);
  result.instruments = ApplyEligibility(std::move(result.instruments),
                                        result.suspended,
                                        status_data_available,
                                        config_);
  result.source = "Upstox BOD NSE.json.gz (public, refreshed daily ~06:00 IST)";
  const std::string content = UniverseCsvContent(result.instruments);
  const std::string transaction_id =
      "UNIV-" +
      std::to_string(static_cast<uint64_t>(
          std::chrono::duration_cast<std::chrono::milliseconds>(
              std::chrono::system_clock::now().time_since_epoch())
              .count())) +
      "-" + ChecksumHex(content);

  if (!PublishUniverse(config_.universe_path,
                       content,
                       journal_,
                       transaction_id,
                       PublicationFailurePoint::kNone,
                       &result.error))
    return result;
  return result;
}

namespace {

bool StrictNumber(const Json& value, double* out) {
  if (!value.is_exact_integer() && value.type() != Json::Type::kNumber)
    return false;
  const double number = value.as_double(0.0);
  if (!std::isfinite(number))
    return false;
  *out = number;
  return true;
}

// Above 2^53 a double cannot represent every integer. A floating-point token
// is accepted as a count only inside the exactly representable range.
constexpr double kMaxExactDoubleInteger = 9007199254740992.0;
constexpr int64_t kMaxExactVolume = 9007199254740992LL;

// Volume is a non-negative count, not a price. Validate the exact integer
// token before any floating-point conversion. A floating-point token is
// accepted only strictly inside the exactly representable range, so a value
// that would be rounded at 2^53 is rejected rather than silently changed.
bool StrictVolume(const Json& value, double* out) {
  if (out == nullptr)
    return false;
  if (value.type() == Json::Type::kInteger) {
    const int64_t parsed = value.as_int(0);
    if (parsed < 0 || parsed > kMaxExactVolume)
      return false;
    *out = static_cast<double>(parsed);
    return true;
  }
  if (value.type() == Json::Type::kUInteger) {
    uint64_t parsed = 0;
    if (!value.as_uinteger(&parsed) ||
        parsed > static_cast<uint64_t>(kMaxExactVolume))
      return false;
    *out = static_cast<double>(parsed);
    return true;
  }
  if (value.type() == Json::Type::kNumber) {
    const double number = value.as_double(0.0);
    if (!std::isfinite(number) || number < 0.0 ||
        number >= kMaxExactDoubleInteger || number != std::floor(number))
      return false;
    *out = number;
    return true;
  }
  return false;
}

// Open interest is a signed count, not a price. Preserve the exact integer
// token instead of routing it through a double: a JSON UInteger of
// 9007199254740993 would otherwise be rounded to 9007199254740992.
bool StrictOpenInterest(const Json& value, int64_t* out) {
  if (out == nullptr)
    return false;
  if (value.type() == Json::Type::kInteger) {
    const int64_t parsed = value.as_int(0);
    if (parsed < -1)
      return false;
    *out = parsed;
    return true;
  }
  if (value.type() == Json::Type::kUInteger) {
    uint64_t parsed = 0;
    if (!value.as_uinteger(&parsed) ||
        parsed > static_cast<uint64_t>(std::numeric_limits<int64_t>::max()))
      return false;
    *out = static_cast<int64_t>(parsed);
    return true;
  }
  if (value.type() == Json::Type::kNumber) {
    const double number = value.as_double(0.0);
    if (!std::isfinite(number) || number < -1.0 ||
        number >= kMaxExactDoubleInteger || number != std::floor(number))
      return false;
    *out = static_cast<int64_t>(number);
    return true;
  }
  return false;
}

}  // namespace

const char* const kUnverifiedCalendarId = "UNVERIFIED_OBSERVED";

std::string ProvisionalPermanentId(const std::string& symbol,
                                   const std::string& provider_key) {
  // Compatibility alias only. Provider symbols/keys are versioned aliases and
  // are never primary identity; canonical IDs require ResolveQuoteInstrument.
  if (symbol.empty() && provider_key.empty())
    return "";
  const std::string& anchor = provider_key.empty() ? symbol : provider_key;
  std::string out = "PROV";
  for (char c : anchor) {
    const unsigned char byte = static_cast<unsigned char>(c);
    if (std::isalnum(byte) || c == '.' || c == '_' || c == ':' || c == '-')
      out.push_back(c);
    else
      out.push_back('_');
  }
  return out;
}

void ProvisionalVenueIdentity(const std::string& provider_key,
                              std::string* venue,
                              std::string* listing_id) {
  venue->clear();
  listing_id->clear();
  const size_t separator = provider_key.find('|');
  if (separator == std::string::npos || separator == 0)
    return;
  const std::string segment = provider_key.substr(0, separator);
  const size_t underscore = segment.find('_');
  if (underscore == std::string::npos)
    return;
  *venue = segment.substr(0, underscore);
  *listing_id = *venue + "-" + segment.substr(underscore + 1);
}

bool ResolveQuoteInstrument(const RegistryRevision& revision,
                            const std::string& provider,
                            const std::string& provider_key,
                            const std::string& market_date,
                            int64_t known_at_utc_ns,
                            ResolutionProof* out,
                            std::string* error) {
  return ResolveProviderInstrument(revision,
                                   provider,
                                   provider_key,
                                   market_date,
                                   known_at_utc_ns,
                                   out,
                                   error);
}

namespace {

// MarketDataService predates the v2 registry and has no bitemporal inputs in
// its public construction API. Inject one immutable, native resolution context
// rather than deriving a session or knowledge time from clocks or feed data.
// The document shape is {revision, market_date, known_at_utc_ns}.
constexpr const char* kQuoteResolutionContextEnv =
    "NIRNAY_QUOTE_RESOLUTION_CONTEXT";

struct QuoteResolutionContext {
  RegistryRevision revision;
  std::string market_date;
  int64_t known_at_utc_ns = 0;
};

bool LoadQuoteResolutionContext(QuoteResolutionContext* out,
                                std::string* error) {
  auto fail = [error](const std::string& reason) {
    if (error != nullptr)
      *error = reason;
    return false;
  };
  const char* path = std::getenv(kQuoteResolutionContextEnv);
  if (path == nullptr || *path == '\0') {
    return fail(
        std::string("quote identity resolution context is absent; set ") +
        kQuoteResolutionContextEnv);
  }
  std::ifstream input(path, std::ios::binary);
  if (!input.is_open())
    return fail("quote identity resolution context cannot be read");
  const std::string content((std::istreambuf_iterator<char>(input)),
                            std::istreambuf_iterator<char>());
  Json document;
  std::string parse_error;
  if (!Json::Parse(content, &document, &parse_error) ||
      document.type() != Json::Type::kObject) {
    return fail("quote identity resolution context is not valid JSON");
  }
  const Json* revision = document.Find("revision");
  const Json* market_date = document.Find("market_date");
  const Json* known_at = document.Find("known_at_utc_ns");
  int64_t known_at_utc_ns = 0;
  if (revision == nullptr || revision->type() != Json::Type::kObject ||
      market_date == nullptr || market_date->type() != Json::Type::kString ||
      market_date->as_string().empty() || known_at == nullptr ||
      !known_at->as_integer(&known_at_utc_ns) || known_at_utc_ns < 1) {
    return fail("quote identity resolution context is incomplete");
  }
  QuoteResolutionContext parsed;
  if (!ParseRegistryRevision(*revision, &parsed.revision, &parse_error)) {
    return fail("quote identity registry is invalid: " + parse_error);
  }
  parsed.market_date = market_date->as_string();
  parsed.known_at_utc_ns = known_at_utc_ns;
  *out = std::move(parsed);
  return true;
}

}  // namespace

std::string HistoryRequestUrl(const std::string& key,
                              const std::string& to_date,
                              const std::string& from_date) {
  return std::string(kUpstoxHistoryBase) + "/historical-candle/" +
         UrlEncode(key) + "/days/1/" + to_date + "/" + from_date;
}

std::vector<std::pair<std::string, std::string>> HistoryRequestBatches(
    int64_t now_ms, size_t history_days) {
  constexpr size_t kMaxDaysPerRequest = 365;
  constexpr size_t kMaxRequests = 1000;
  constexpr int64_t kSecondsPerDay = 86400;
  std::vector<std::pair<std::string, std::string>> batches;
  if (now_ms <= 0 || history_days == 0 ||
      history_days > kMaxDaysPerRequest * kMaxRequests)
    return batches;
  const int64_t now_seconds = now_ms / 1000;
  const std::time_t now_time = static_cast<std::time_t>(now_seconds);
  if (now_time <= 0 || static_cast<int64_t>(now_time) != now_seconds)
    return batches;
  const std::time_t today = now_time - now_time % kSecondsPerDay;
  const std::time_t first =
      today - static_cast<std::time_t>(history_days - 1) * kSecondsPerDay;
  auto date = [](std::time_t value, std::string* out) {
    std::tm utc{};
    if (gmtime_r(&value, &utc) == nullptr)
      return false;
    std::ostringstream stream;
    stream << std::put_time(&utc, "%Y-%m-%d");
    *out = stream.str();
    return out->size() == 10;
  };
  size_t remaining = history_days;
  std::time_t cursor = first;
  while (remaining > 0) {
    const size_t span = std::min(remaining, kMaxDaysPerRequest);
    const std::time_t last =
        cursor + static_cast<std::time_t>(span - 1) * kSecondsPerDay;
    std::string from_date;
    std::string to_date;
    if (!date(cursor, &from_date) || !date(last, &to_date))
      return {};
    batches.emplace_back(from_date, to_date);
    remaining -= span;
    if (remaining > 0)
      cursor = last + kSecondsPerDay;
  }
  return batches;
}

std::string HistoryRawResponsePath(const std::string& directory,
                                   const std::string& symbol,
                                   const std::string& content) {
  const std::string component = SafeInstrumentIdentity(symbol);
  if (component.empty() || component.find_first_of("/\\") != std::string::npos)
    return "";
  return directory + "/" + component + "_" + Sha256Hex(content) + ".json";
}

UniverseCensus BuildUniverseCensus(const std::vector<Instrument>& instruments) {
  UniverseCensus census;
  census.records_received = instruments.size();
  std::set<std::string> symbols;
  std::set<std::string> identities;
  for (const Instrument& instrument : instruments) {
    if (instrument.symbol.empty() || instrument.provider_key.empty()) {
      ++census.records_unmapped;
      continue;
    }
    ++census.records_parsed;
    if (!symbols.insert(instrument.symbol).second ||
        !identities.insert(instrument.provider_key).second) {
      ++census.records_ambiguous;
      continue;
    }
    if (!std::isfinite(instrument.tick_size) || instrument.tick_size <= 0.0) {
      ++census.records_invalid;
      continue;
    }
    if (instrument.instrument_class != InstrumentClass::kCashEquity ||
        instrument.security_type != "NORMAL" ||
        instrument.symbol.find('&') != std::string::npos) {
      ++census.records_out_of_scope;
      continue;
    }
    if (!instrument.eligible) {
      ++census.records_quarantined;
      continue;
    }
    ++census.records_supported;
  }
  return census;
}

namespace {

const Json* RawString(const Json& item, const char* field) {
  const Json* value = item.Find(field);
  if (value == nullptr || value->type() != Json::Type::kString ||
      value->as_string().empty())
    return nullptr;
  return value;
}

}  // namespace

bool UniverseCensus::ledger_reconciles() const {
  if (dispositions.size() != records_received ||
      disposition_sha256 != UniverseDispositionDigest(*this))
    return false;
  size_t supported = 0;
  size_t unmapped = 0;
  size_t ambiguous = 0;
  size_t invalid = 0;
  size_t out_of_scope = 0;
  size_t quarantined = 0;
  for (size_t index = 0; index < dispositions.size(); ++index) {
    const UniverseDisposition& row = dispositions[index];
    if (row.index != index || row.record_sha256.size() != 64 ||
        !std::all_of(row.record_sha256.begin(),
                     row.record_sha256.end(),
                     [](unsigned char c) { return std::isxdigit(c) != 0; }))
      return false;
    if (row.disposition == "SUPPORTED")
      ++supported;
    else if (row.disposition == "UNMAPPED")
      ++unmapped;
    else if (row.disposition == "AMBIGUOUS")
      ++ambiguous;
    else if (row.disposition == "INVALID")
      ++invalid;
    else if (row.disposition == "OUT_OF_SCOPE")
      ++out_of_scope;
    else if (row.disposition == "QUARANTINED")
      ++quarantined;
    else
      return false;
  }
  return supported == records_supported && unmapped == records_unmapped &&
         ambiguous == records_ambiguous && invalid == records_invalid &&
         out_of_scope == records_out_of_scope &&
         quarantined == records_quarantined;
}

Json UniverseDispositionLedgerJson(const UniverseCensus& census) {
  std::vector<Json> rows;
  rows.reserve(census.dispositions.size());
  for (const UniverseDisposition& disposition : census.dispositions) {
    Json::Object row;
    row["index"] = Json::UInteger(disposition.index);
    row["provider_key"] = Json::String(disposition.provider_key);
    row["trading_symbol"] = Json::String(disposition.trading_symbol);
    row["disposition"] = Json::String(disposition.disposition);
    row["reason"] = Json::String(disposition.reason);
    row["record_sha256"] = Json::String(disposition.record_sha256);
    rows.emplace_back(Json::ObjectValue(std::move(row)));
  }
  return Json::Array(std::move(rows));
}

std::string UniverseDispositionDigest(const UniverseCensus& census) {
  return Sha256Hex(UniverseDispositionLedgerJson(census).Dump());
}

std::string HistorySourceProvenance(const UniverseCensus* raw_census) {
  std::string provenance = "UPSTOX_BOD_DAILY";
  if (raw_census == nullptr)
    return provenance;
  if (!raw_census->raw_capture_sha256.empty())
    provenance += ";raw_capture_sha256=" + raw_census->raw_capture_sha256;
  if (!raw_census->disposition_sha256.empty())
    provenance += ";disposition_sha256=" + raw_census->disposition_sha256;
  return provenance;
}

UniverseSourceCapture PreserveUniverseSourceCapture(
    const std::string& directory,
    const std::string& compressed_bytes,
    std::string* error) {
  UniverseSourceCapture capture;
  if (directory.empty() || compressed_bytes.empty()) {
    if (error != nullptr)
      *error = "raw universe capture requires a directory and compressed bytes";
    return capture;
  }
  std::error_code filesystem_error;
  std::filesystem::create_directories(directory, filesystem_error);
  if (filesystem_error) {
    if (error != nullptr)
      *error = "raw universe capture directory cannot be created";
    return capture;
  }
  capture.sha256 = Sha256Hex(compressed_bytes);
  capture.path = (std::filesystem::path(directory) /
                  ("NSE-" + capture.sha256 + ".json.gz"))
                     .string();
  if (!PublishHistoryFile(capture.path, compressed_bytes, error)) {
    capture.sha256.clear();
    capture.path.clear();
    return capture;
  }
  if (error != nullptr)
    error->clear();
  return capture;
}

UniverseCensus BuildRawUniverseCensus(
    const Json& raw_records, const std::set<std::string>& suspended_keys) {
  UniverseCensus census;
  census.disposition_ledger_required = true;
  if (raw_records.type() != Json::Type::kArray) {
    census.disposition_sha256 = UniverseDispositionDigest(census);
    return census;
  }
  auto append = [&](size_t index,
                    const Json& item,
                    const std::string& disposition,
                    const std::string& reason) {
    UniverseDisposition row;
    row.index = index;
    if (item.type() == Json::Type::kObject) {
      const Json* key = RawString(item, "instrument_key");
      const Json* symbol = RawString(item, "trading_symbol");
      row.provider_key = key == nullptr ? "" : key->as_string();
      row.trading_symbol = symbol == nullptr ? "" : symbol->as_string();
    }
    row.disposition = disposition;
    row.reason = reason;
    row.record_sha256 = Sha256Hex(item.Dump());
    census.dispositions.push_back(std::move(row));
  };
  std::set<std::string> symbols;
  std::set<std::string> keys;
  for (size_t index = 0; index < raw_records.array().size(); ++index) {
    const Json& item = raw_records.array()[index];
    ++census.records_received;
    if (item.type() != Json::Type::kObject) {
      ++census.records_unmapped;
      append(index, item, "UNMAPPED", "raw record is not an object");
      continue;
    }
    const Json* segment = RawString(item, "segment");
    const Json* instrument_type = RawString(item, "instrument_type");
    const Json* symbol = RawString(item, "trading_symbol");
    const Json* key = RawString(item, "instrument_key");
    if (segment == nullptr || instrument_type == nullptr || symbol == nullptr ||
        key == nullptr) {
      ++census.records_unmapped;
      append(index, item, "UNMAPPED", "required provider identity is missing");
      continue;
    }
    ++census.records_parsed;
    // Non-equity segments and instrument types are in scope for the census
    // but out of scope for cash-equity history acquisition.
    if (segment->as_string() != "NSE_EQ" ||
        instrument_type->as_string() != "EQ") {
      ++census.records_out_of_scope;
      append(index, item, "OUT_OF_SCOPE", "not NSE cash equity");
      continue;
    }
    const Json* security_type = item.Find("security_type");
    const std::string security =
        security_type == nullptr ? "" : security_type->as_string();
    if (security != "NORMAL" ||
        symbol->as_string().find('&') != std::string::npos) {
      ++census.records_out_of_scope;
      append(index, item, "OUT_OF_SCOPE", "non-normal security or symbol");
      continue;
    }
    if (!symbols.insert(symbol->as_string()).second ||
        !keys.insert(key->as_string()).second) {
      ++census.records_ambiguous;
      append(index, item, "AMBIGUOUS", "duplicate symbol or provider key");
      continue;
    }
    double tick_size = 0.0;
    const Json* tick = item.Find("tick_size");
    if (tick == nullptr || !StrictNumber(*tick, &tick_size) ||
        !std::isfinite(tick_size) || tick_size <= 0.0) {
      ++census.records_invalid;
      append(index, item, "INVALID", "invalid tick size");
      continue;
    }
    if (suspended_keys.count(key->as_string()) > 0 ||
        suspended_keys.count(symbol->as_string()) > 0) {
      ++census.records_quarantined;
      append(index, item, "QUARANTINED", "suspended provider record");
      continue;
    }
    ++census.records_supported;
    append(index, item, "SUPPORTED", "eligible cash-equity history target");
  }
  census.disposition_sha256 = UniverseDispositionDigest(census);
  return census;
}

std::vector<Instrument> HistoryTargets(
    const std::vector<Instrument>& instruments) {
  std::vector<Instrument> targets;
  for (const Instrument& instrument : instruments) {
    if (IsHistorySupported(instrument))
      targets.push_back(instrument);
  }
  return targets;
}

void PopulateHistoryContractIdentities(
    const std::vector<Instrument>& targets,
    const std::vector<std::string>& index_symbols,
    DatasetExpectations* contract) {
  for (const Instrument& instrument : targets) {
    std::string identity;
    if (instrument.canonical_instrument_id.empty()) {
      identity.clear();
      contract->identity_fallback_reasons[instrument.symbol] =
          "canonical_instrument_id unavailable; dataset not keyable";
      contract->instrument_ids[instrument.symbol] = identity;
      continue;
    }
    identity = SafeInstrumentIdentity(instrument.canonical_instrument_id);
    contract->instrument_ids[instrument.symbol] = identity;
    contract->storage_keys[instrument.symbol] = DatasetStorageKey(identity);
  }
  for (const std::string& symbol : index_symbols) {
    const std::string key = IndexKey(symbol);
    if (key.empty())
      continue;
    contract->identity_fallback_reasons[symbol] =
        "index publication proof unavailable; dataset not keyable";
    contract->instrument_ids[symbol] = "";
  }
  contract->symbols.clear();
  for (const auto& [symbol, identity] : contract->instrument_ids) {
    (void)identity;
    contract->symbols.push_back(symbol);
  }
}

void PopulateResolvedHistoryContractIdentities(
    const QuoteResolutionContext& resolution,
    const std::vector<Instrument>& targets,
    const std::vector<std::string>& index_symbols,
    DatasetExpectations* contract) {
  auto resolve = [&](const std::string& provider_key,
                     const std::string& expected_identity,
                     const std::string& symbol) {
    ResolutionProof proof;
    std::string resolution_error;
    if (provider_key.empty() ||
        !ResolveQuoteInstrument(resolution.revision,
                                "upstox",
                                provider_key,
                                resolution.market_date,
                                resolution.known_at_utc_ns,
                                &proof,
                                &resolution_error) ||
        (!expected_identity.empty() &&
         proof.canonical_instrument_id != expected_identity)) {
      contract->identity_fallback_reasons[symbol] =
          "registry resolution proof unavailable or mismatched; dataset not "
          "keyable";
      contract->instrument_ids[symbol] = "";
      return;
    }
    const std::string identity =
        SafeInstrumentIdentity(proof.canonical_instrument_id);
    contract->instrument_ids[symbol] = identity;
    contract->storage_keys[symbol] = DatasetStorageKey(identity);
  };
  for (const Instrument& instrument : targets) {
    resolve(instrument.provider_key,
            instrument.canonical_instrument_id,
            instrument.symbol);
  }
  for (const std::string& symbol : index_symbols) {
    const std::string key = IndexKey(symbol);
    if (!key.empty())
      resolve(key, "", symbol);
  }
  contract->symbols.clear();
  for (const auto& [symbol, identity] : contract->instrument_ids) {
    (void)identity;
    contract->symbols.push_back(symbol);
  }
}

void ResolveHistoryContractIdentities(
    const RegistryRevision& revision,
    const std::string& market_date,
    int64_t known_at_utc_ns,
    const std::vector<Instrument>& targets,
    const std::vector<std::string>& index_symbols,
    DatasetExpectations* contract) {
  QuoteResolutionContext context;
  context.revision = revision;
  context.market_date = market_date;
  context.known_at_utc_ns = known_at_utc_ns;
  PopulateResolvedHistoryContractIdentities(
      context, targets, index_symbols, contract);
}

const char* HistorySyncStatusName(HistorySyncStatus status) {
  switch (status) {
    case HistorySyncStatus::kComplete:
      return "COMPLETE";
    case HistorySyncStatus::kPartial:
      return "PARTIAL";
    case HistorySyncStatus::kBlocked:
      return "BLOCKED";
    case HistorySyncStatus::kFailed:
      return "FAILED";
  }
  return "FAILED";
}

int HistorySyncExitCode(HistorySyncStatus status) {
  switch (status) {
    case HistorySyncStatus::kComplete:
      return 0;
    case HistorySyncStatus::kPartial:
      return 3;
    case HistorySyncStatus::kBlocked:
    case HistorySyncStatus::kFailed:
      return 2;
  }
  return 2;
}

HistorySyncStatus ResolveHistorySyncStatus(const HistorySyncOutcome& outcome,
                                           std::string* reason) {
  auto explain = [reason](const char* text) {
    if (reason)
      *reason = text;
  };
  if (!outcome.credentials_available) {
    explain("analytics credential absent");
    return HistorySyncStatus::kBlocked;
  }
  if (!outcome.sessions_present) {
    explain("no observed sessions; snapshot contract not publishable");
    return HistorySyncStatus::kFailed;
  }
  if (!outcome.publication_ok) {
    explain("dataset contract, census or manifest not publishable");
    return HistorySyncStatus::kFailed;
  }
  if (outcome.expected == 0) {
    explain("no supported history targets");
    return HistorySyncStatus::kFailed;
  }
  if (outcome.fetched < outcome.expected) {
    explain("some targeted instruments were not fetched");
    return HistorySyncStatus::kPartial;
  }
  if (!outcome.identity_complete) {
    explain(
        "one or more provider mappings lack a verified registry resolution");
    return HistorySyncStatus::kPartial;
  }
  if (!outcome.calendar_verified) {
    explain(
        "calendar UNVERIFIED_OBSERVED; expected sessions are missing, "
        "unexpected, duplicated, or calendar authority is unavailable");
    return HistorySyncStatus::kPartial;
  }
  explain("");
  return HistorySyncStatus::kComplete;
}

HistoryParseResult BuildHistoryCsv(const Json& candles,
                                   const std::string& symbol,
                                   const std::string& requested_from,
                                   const std::string& requested_to) {
  HistoryParseResult result;
  result.csv = "date,open,high,low,close,volume,open_interest\n";
  std::set<std::string> dates;
  std::vector<std::pair<std::string, std::string>> ordered_rows;
  const bool bounded = !requested_from.empty() || !requested_to.empty();
  if (bounded && (!IsCanonicalExchangeDate(requested_from) ||
                  !IsCanonicalExchangeDate(requested_to) ||
                  requested_from > requested_to)) {
    result.errors.push_back(symbol + ": invalid requested history window");
    return result;
  }
  if (candles.type() != Json::Type::kArray || candles.array().empty()) {
    result.errors.push_back(symbol + ": no candles");
    return result;
  }
  for (const Json& row : candles.array()) {
    if (row.type() != Json::Type::kArray ||
        (row.array().size() != 6 && row.array().size() != 7)) {
      result.errors.push_back(symbol + ": row width mismatch");
      return result;
    }
    const Json& date_field = row.array()[0];
    if (date_field.type() != Json::Type::kString) {
      result.errors.push_back(symbol + ": non-string date");
      return result;
    }
    const std::string raw_date = date_field.as_string();
    const std::string date =
        raw_date.size() >= 10 ? raw_date.substr(0, 10) : raw_date;
    if (!IsCanonicalExchangeDate(date)) {
      result.errors.push_back(symbol + ": invalid calendar date " + date);
      return result;
    }
    if (bounded && (date < requested_from || date > requested_to)) {
      result.errors.push_back(symbol + ": candle date " + date +
                              " outside requested window " + requested_from +
                              ".." + requested_to);
      return result;
    }
    if (!dates.insert(date).second) {
      result.errors.push_back(symbol + ": duplicate date " + date);
      return result;
    }
    double values[4] = {};
    for (size_t i = 0; i < 4; ++i) {
      if (!StrictNumber(row.array()[i + 1], &values[i])) {
        result.errors.push_back(symbol + ": non-numeric field");
        return result;
      }
    }
    double volume = 0.0;
    if (!StrictVolume(row.array()[5], &volume)) {
      result.errors.push_back(symbol + ": invalid volume");
      return result;
    }
    int64_t open_interest = -1;
    if (row.array().size() == 7 &&
        !StrictOpenInterest(row.array()[6], &open_interest)) {
      result.errors.push_back(symbol + ": invalid open interest");
      return result;
    }
    const double open = values[0];
    const double high = values[1];
    const double low = values[2];
    const double close = values[3];
    if (low <= 0.0 || close <= 0.0 || low > std::min(open, close) ||
        std::max(open, close) > high) {
      result.errors.push_back(symbol + ": invalid OHLCV relationship");
      return result;
    }
    std::ostringstream line;
    line.imbue(std::locale::classic());
    line << std::setprecision(std::numeric_limits<double>::max_digits10);
    line << date << ',' << open << ',' << high << ',' << low << ',' << close
         << ',' << volume << ',' << open_interest << '\n';
    ordered_rows.emplace_back(date, line.str());
    ++result.accepted;
  }
  std::sort(ordered_rows.begin(),
            ordered_rows.end(),
            [](const auto& left, const auto& right) {
              return left.first < right.first;
            });
  for (const auto& [date, line_text] : ordered_rows) {
    (void)date;
    result.csv += line_text;
  }
  return result;
}

// Reconcile one instrument independently. The observed vector deliberately
// retains duplicates so overlapping provider batches cannot hide them in a set.
bool ReconcileHistorySessions(const ExchangeCalendar& calendar,
                              const std::string& symbol,
                              const std::string& requested_from,
                              const std::string& requested_to,
                              const std::vector<std::string>& observed_dates,
                              std::vector<std::string>* failures) {
  bool reconciled = true;
  auto fail = [&](const std::string& reason) {
    reconciled = false;
    if (failures != nullptr)
      failures->push_back(symbol + ": " + reason);
  };
  if (!IsCanonicalExchangeDate(requested_from) ||
      !IsCanonicalExchangeDate(requested_to) || requested_from > requested_to) {
    fail("invalid requested history window");
    return false;
  }
  if (!calendar.CoversMarketDateRange(requested_from, requested_to)) {
    fail("calendar artifact does not cover requested window " + requested_from +
         ".." + requested_to);
    return false;
  }
  const std::vector<std::string> expected_dates =
      calendar.ExpectedMarketDates(requested_from, requested_to);
  const std::set<std::string> expected(expected_dates.begin(),
                                       expected_dates.end());
  std::set<std::string> observed;
  for (const std::string& date : observed_dates) {
    if (!IsCanonicalExchangeDate(date)) {
      fail("invalid returned session " + date);
      continue;
    }
    if (!observed.insert(date).second)
      fail("duplicate session " + date);
    if (expected.count(date) == 0)
      fail("unexpected returned session " + date);
  }
  for (const std::string& date : expected_dates) {
    if (observed.count(date) == 0)
      fail("missing expected session " + date);
  }
  return reconciled;
}

bool PublishHistoryFile(const std::string& path,
                        const std::string& content,
                        std::string* error) {
  auto fail = [error](const char* reason) {
    if (error)
      *error = reason;
    return false;
  };
  const size_t separator = path.find_last_of('/');
  const std::string directory =
      separator == std::string::npos ? "." : path.substr(0, separator);
  const std::string final_name =
      separator == std::string::npos ? path : path.substr(separator + 1);
  if (final_name.empty())
    return fail("history publication requires a file name");
  const int dir_fd =
      open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (dir_fd < 0)
    return fail("cannot open history publication directory");

  // A stable sidecar lock serializes both same-process and cross-process
  // publishers. It is never renamed or unlinked, so lock ownership cannot be
  // split across different lock inodes.
  const std::string lock_name = "." + final_name + ".publish.lock";
  const int lock_fd =
      openat(dir_fd,
             lock_name.c_str(),
             O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK,
             0600);
  struct stat lock_metadata{};
  if (lock_fd < 0 || fstat(lock_fd, &lock_metadata) != 0 ||
      !S_ISREG(lock_metadata.st_mode)) {
    if (lock_fd >= 0)
      close(lock_fd);
    close(dir_fd);
    return fail("history publication lock is not a regular file");
  }
  int lock_result = 0;
  do {
    lock_result = flock(lock_fd, LOCK_EX);
  } while (lock_result != 0 && errno == EINTR);
  if (lock_result != 0) {
    close(lock_fd);
    close(dir_fd);
    return fail("cannot acquire history publication lock");
  }

  static std::atomic<uint64_t> staging_sequence{0};
  std::string staging_name;
  int staged_fd = -1;
  for (int attempt = 0; attempt < 128; ++attempt) {
    const uint64_t sequence = staging_sequence.fetch_add(1) + 1;
    staging_name = final_name + ".staging." + std::to_string(getpid()) + "." +
                   std::to_string(sequence);
    staged_fd = openat(dir_fd,
                       staging_name.c_str(),
                       O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
                       0600);
    if (staged_fd >= 0 || errno != EEXIST)
      break;
  }
  auto cleanup = [&]() {
    if (staged_fd >= 0) {
      close(staged_fd);
      staged_fd = -1;
    }
    if (!staging_name.empty()) {
      unlinkat(dir_fd, staging_name.c_str(), 0);
      staging_name.clear();
    }
    flock(lock_fd, LOCK_UN);
    close(lock_fd);
    close(dir_fd);
  };
  if (staged_fd < 0) {
    cleanup();
    return fail("exclusive history staging creation failed");
  }
  struct stat staged_metadata{};
  if (fstat(staged_fd, &staged_metadata) != 0 ||
      !S_ISREG(staged_metadata.st_mode)) {
    cleanup();
    return fail("history staging object is not a regular file");
  }
  size_t written = 0;
  while (written < content.size()) {
    const ssize_t count =
        write(staged_fd, content.data() + written, content.size() - written);
    if (count < 0 && errno == EINTR)
      continue;
    if (count <= 0) {
      cleanup();
      return fail("history staged write failed");
    }
    written += static_cast<size_t>(count);
  }
  if (fsync(staged_fd) != 0) {
    cleanup();
    return fail("history staged fsync failed");
  }
  if (close(staged_fd) != 0) {
    staged_fd = -1;
    cleanup();
    return fail("history staged close failed");
  }
  staged_fd = -1;
  // Make the staging directory entry durable before it becomes the published
  // payload, then make the atomic rename itself durable.
  if (fsync(dir_fd) != 0) {
    cleanup();
    return fail("history staging directory synchronization failed");
  }
  if (renameat(dir_fd, staging_name.c_str(), dir_fd, final_name.c_str()) != 0) {
    cleanup();
    return fail("history publication rename failed");
  }
  staging_name.clear();  // The staged inode is now the final published file.
  if (fsync(dir_fd) != 0) {
    cleanup();
    return fail("history publication directory synchronization failed");
  }
  cleanup();
  if (error)
    error->clear();
  return true;
}

HistorySyncResult MarketDataService::SyncHistory(
    const std::vector<Instrument>& instruments,
    std::string* error,
    const UniverseCensus* raw_census) const {
  HistorySyncResult sync;
  // Prefer the census of the raw provider array. The filtered instrument
  // vector alone cannot account for records dropped before eligibility.
  sync.census =
      raw_census == nullptr ? BuildUniverseCensus(instruments) : *raw_census;
  const std::vector<Instrument> targets = HistoryTargets(instruments);
  const Secret token = ResolveSecret(config_, "UPSTOX_ANALYTICS_TOKEN");

  DatasetExpectations contract;
  contract.snapshot_id =
      "SNAP-" +
      std::to_string(std::chrono::duration_cast<std::chrono::milliseconds>(
                         std::chrono::system_clock::now().time_since_epoch())
                         .count());
  contract.calendar_id = kUnverifiedCalendarId;
  contract.calendar_verified = false;
  contract.generated_at_ms =
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::system_clock::now().time_since_epoch())
          .count();
  contract.provenance = HistorySourceProvenance(raw_census);
  contract.csv_schema = "v3";
  contract.min_rows = 1;

  auto publish_census = [&](HistorySyncStatus status) {
    Json::Object report;
    report["schema_version"] = Json::UInteger(1);
    report["source"] = Json::String("UPSTOX_BOD_DAILY");
    report["status"] = Json::String(HistorySyncStatusName(status));
    report["status_reason"] = Json::String(sync.status_reason);
    report["calendar_id"] = Json::String(contract.calendar_id);
    report["calendar_verified"] = Json::Bool(contract.calendar_verified);
    report["sessions_are_observations"] = Json::Bool(true);
    report["records_received"] = Json::UInteger(sync.census.records_received);
    report["records_parsed"] = Json::UInteger(sync.census.records_parsed);
    report["records_supported"] = Json::UInteger(sync.census.records_supported);
    report["records_unmapped"] = Json::UInteger(sync.census.records_unmapped);
    report["records_ambiguous"] = Json::UInteger(sync.census.records_ambiguous);
    report["records_invalid"] = Json::UInteger(sync.census.records_invalid);
    report["records_out_of_scope"] =
        Json::UInteger(sync.census.records_out_of_scope);
    report["records_quarantined"] =
        Json::UInteger(sync.census.records_quarantined);
    report["reconciles"] = Json::Bool(sync.census.reconciles());
    report["disposition_sha256"] = Json::String(sync.census.disposition_sha256);
    report["raw_capture_sha256"] = Json::String(sync.census.raw_capture_sha256);
    report["raw_capture_path"] = Json::String(sync.census.raw_capture_path);
    report["dispositions"] = UniverseDispositionLedgerJson(sync.census);
    std::filesystem::create_directories(config_.report_dir);
    std::string census_error;
    return PublishHistoryFile(config_.report_dir + "/universe-census.json",
                              Json::ObjectValue(report).Dump(),
                              &census_error);
  };

  size_t fetched = 0;
  std::vector<std::string> failures;
  auto finish = [&](HistorySyncStatus status) {
    sync.status = status;
    sync.expected = contract.symbols.size();
    sync.fetched = fetched;
    sync.failed = sync.expected > fetched ? sync.expected - fetched : 0;
    sync.failures = failures;
    publish_census(status);
    if (error && !sync.status_reason.empty())
      *error = sync.status_reason;
    return sync;
  };

  HistorySyncOutcome outcome;
  outcome.credentials_available = !token.value.empty();
  outcome.calendar_verified = contract.calendar_verified;
  if (!outcome.credentials_available) {
    sync.status = ResolveHistorySyncStatus(outcome, &sync.status_reason);
    if (error)
      *error = sync.status_reason;
    publish_census(sync.status);
    return sync;
  }

  QuoteResolutionContext resolution;
  if (!LoadQuoteResolutionContext(&resolution, error)) {
    sync.status = HistorySyncStatus::kBlocked;
    sync.status_reason = "history registry resolution context unavailable";
    return finish(sync.status);
  }
  PopulateResolvedHistoryContractIdentities(
      resolution, targets, config_.index_symbols, &contract);
  outcome.identity_complete =
      std::all_of(contract.symbols.begin(),
                  contract.symbols.end(),
                  [&](const std::string& symbol) {
                    return !contract.instrument_ids.at(symbol).empty() &&
                           contract.storage_keys.find(symbol) !=
                               contract.storage_keys.end();
                  });
  const std::string generation_name =
      contract.snapshot_id + "-" +
      DatasetContractDigest(contract).substr(0, 16);
  const std::string generation_dir =
      config_.history_dir + "/.generations/" + generation_name;
  std::filesystem::create_directories(generation_dir);

  const HttpClient http(config_.http_timeout_seconds);
  const int64_t now_ms =
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::system_clock::now().time_since_epoch())
          .count();
  const auto request_batches =
      HistoryRequestBatches(now_ms, config_.history_days);
  bool calendar_reconciled = config_.exchange_calendar != nullptr &&
                             !config_.exchange_calendar->synthetic();
  std::set<std::string> observed_sessions;
  std::map<std::string, std::string> raw_digests;
  auto processSeries = [&](const std::string& symbol,
                           const std::string& key) -> bool {
    if (request_batches.empty()) {
      failures.push_back(symbol + ": invalid configured history window");
      return false;
    }
    std::vector<Json> candle_rows;
    std::vector<std::string> batch_digests;
    for (const auto& [from_date, to_date] : request_batches) {
      const std::string url = HistoryRequestUrl(key, to_date, from_date);
      const HttpResponse response =
          http.Get(url,
                   {{"Authorization", "Bearer " + token.value},
                    {"Accept", "application/json"}});
      if (!response.error.empty() || response.status != 200) {
        failures.push_back(symbol + ": http");
        return false;
      }
      std::filesystem::create_directories(config_.history_raw_dir);
      std::filesystem::create_directories(generation_dir);
      const std::string raw_path = HistoryRawResponsePath(
          config_.history_raw_dir, symbol, response.body);
      std::string raw_error;
      if (raw_path.empty() ||
          !PublishHistoryFile(raw_path, response.body, &raw_error)) {
        failures.push_back(symbol + ": raw capture failed");
        return false;
      }
      Json root;
      std::string parse_error;
      if (!Json::Parse(response.body, &root, &parse_error)) {
        failures.push_back(symbol + ": response parse failed");
        return false;
      }
      const Json* data = root.Find("data");
      const Json* candles = data == nullptr ? nullptr : data->Find("candles");
      if (candles == nullptr || candles->type() != Json::Type::kArray) {
        failures.push_back(symbol + ": no candles");
        return false;
      }
      const HistoryParseResult batch_parsed =
          BuildHistoryCsv(*candles, symbol, from_date, to_date);
      if (!batch_parsed.errors.empty()) {
        for (const std::string& issue : batch_parsed.errors) {
          failures.push_back(issue + " [provider batch " + from_date + ".." +
                             to_date + "]");
        }
        return false;
      }
      candle_rows.insert(
          candle_rows.end(), candles->array().begin(), candles->array().end());
      batch_digests.push_back(Sha256Hex(response.body));
    }
    const std::string& requested_from = request_batches.front().first;
    const std::string& requested_to = request_batches.back().second;
    HistoryParseResult parsed = BuildHistoryCsv(
        Json::Array(candle_rows), symbol, requested_from, requested_to);
    if (!parsed.errors.empty()) {
      for (const std::string& issue : parsed.errors)
        failures.push_back(issue);
      return false;  // Never publish a partial or coerced series.
    }
    // Provider rows are observations of sessions, not exchange authority.
    // Reconcile every instrument independently against the complete artifact
    // expectation; a mismatch is publishable only as unverified/PARTIAL data.
    std::vector<std::string> sessions;
    sessions.reserve(candle_rows.size());
    for (const Json& row : candle_rows)
      sessions.push_back(row.array()[0].as_string().substr(0, 10));
    if (config_.exchange_calendar != nullptr &&
        !ReconcileHistorySessions(*config_.exchange_calendar,
                                  symbol,
                                  requested_from,
                                  requested_to,
                                  sessions,
                                  &failures)) {
      calendar_reconciled = false;
    }
    const std::string path =
        generation_dir + "/" + contract.storage_keys.at(symbol) + ".csv";
    std::string publish_error;
    if (!PublishHistoryFile(path, parsed.csv, &publish_error)) {
      failures.push_back(symbol + ": " + publish_error);
      return false;
    }
    observed_sessions.insert(sessions.begin(), sessions.end());
    std::string combined_digests;
    for (const std::string& digest : batch_digests)
      combined_digests += digest;
    raw_digests[symbol] = batch_digests.size() == 1
                              ? batch_digests.front()
                              : Sha256Hex(combined_digests);
    return true;
  };

  for (const Instrument& instrument : targets) {
    if (processSeries(instrument.symbol, instrument.provider_key))
      ++fetched;
  }
  for (const std::string& symbol : config_.index_symbols) {
    const std::string key = IndexKey(symbol);
    if (key.empty())
      continue;
    if (processSeries(symbol, key))
      ++fetched;
  }
  contract.sessions.assign(observed_sessions.begin(), observed_sessions.end());
  contract.first_date =
      contract.sessions.empty() ? "" : contract.sessions.front();
  contract.last_date =
      contract.sessions.empty() ? "" : contract.sessions.back();
  outcome.sessions_present = !contract.sessions.empty();
  outcome.fetched = fetched;
  const bool calendar_covered =
      calendar_reconciled && fetched == contract.symbols.size();
  if (calendar_covered) {
    contract.calendar_id = config_.exchange_calendar->calendar_id();
    contract.calendar_verified = true;
  }
  outcome.calendar_verified = contract.calendar_verified;
  outcome.expected = contract.symbols.size();
  if (!outcome.sessions_present) {
    sync.status = ResolveHistorySyncStatus(outcome, &sync.status_reason);
    return finish(sync.status);
  }
  std::string contract_error;
  if (!WriteDatasetContract(generation_dir, contract, &contract_error)) {
    outcome.publication_ok = false;
    sync.status = ResolveHistorySyncStatus(outcome, &sync.status_reason);
    sync.status_reason = "dataset contract not published: " + contract_error;
    return finish(sync.status);
  }
  Json::Object files;
  for (const std::string& symbol : contract.symbols) {
    const std::string path =
        generation_dir + "/" + contract.storage_keys.at(symbol) + ".csv";
    std::ifstream input(path, std::ios::binary);
    if (!input.is_open())
      continue;  // Missing required instruments leave the dataset PARTIAL.
    const std::string bytes((std::istreambuf_iterator<char>(input)),
                            std::istreambuf_iterator<char>());
    std::vector<Candle> candles;
    std::string csv_error;
    if (!ReadCsvCandles(path, &candles, &csv_error))
      continue;
    Json::Object entry;
    entry["digest"] = Json::String(Sha256Hex(bytes));
    entry["rows"] = Json::UInteger(static_cast<uint64_t>(candles.size()));
    entry["first_date"] =
        Json::String(candles.empty() ? "" : candles.front().date);
    entry["last_date"] =
        Json::String(candles.empty() ? "" : candles.back().date);
    entry["instrument_id"] = Json::String(contract.instrument_ids.at(symbol));
    entry["storage_key"] = Json::String(contract.storage_keys.at(symbol));
    entry["raw_digest"] = Json::String(raw_digests[symbol]);
    files[symbol] = Json::ObjectValue(entry);
  }
  Json::Object manifest;
  manifest["schema_version"] = Json::UInteger(2);
  manifest["digest_algorithm"] = Json::String("sha256");
  manifest["contract_digest"] = Json::String(DatasetContractDigest(contract));
  std::ifstream contract_input(generation_dir + "/contract.json",
                               std::ios::binary);
  const std::string contract_bytes(
      (std::istreambuf_iterator<char>(contract_input)),
      std::istreambuf_iterator<char>());
  manifest["contract_sha256"] = Json::String(Sha256Hex(contract_bytes));
  manifest["expectations"] =
      Json::ObjectValue(DatasetExpectationsJson(contract));
  manifest["files"] = Json::ObjectValue(files);
  const std::string manifest_bytes = Json::ObjectValue(manifest).Dump();
  std::string manifest_error;
  if (!PublishHistoryFile(
          generation_dir + "/manifest.json", manifest_bytes, &manifest_error)) {
    outcome.publication_ok = false;
    sync.status = ResolveHistorySyncStatus(outcome, &sync.status_reason);
    sync.status_reason = "history manifest not published: " + manifest_error;
    return finish(sync.status);
  }
  Json::Object current;
  current["schema_version"] = Json::UInteger(1);
  current["generation"] = Json::String(generation_name);
  current["manifest_sha256"] = Json::String(Sha256Hex(manifest_bytes));
  if (!PublishHistoryFile(config_.history_dir + "/CURRENT",
                          Json::ObjectValue(current).Dump(),
                          &manifest_error)) {
    outcome.publication_ok = false;
    sync.status = ResolveHistorySyncStatus(outcome, &sync.status_reason);
    sync.status_reason =
        "active history generation not published: " + manifest_error;
    return finish(sync.status);
  }
  outcome.publication_ok = true;

  sync.expected = contract.symbols.size();
  sync.fetched = fetched;
  sync.failures = failures;
  sync.failed = sync.expected > fetched ? sync.expected - fetched : 0;
  sync.manifest_digest = DatasetContractDigest(contract);
  sync.status = ResolveHistorySyncStatus(outcome, &sync.status_reason);
  publish_census(sync.status);
  if (error) {
    if (sync.status == HistorySyncStatus::kComplete)
      error->clear();
    else
      *error = "fetched=" + std::to_string(fetched) +
               " failed=" + std::to_string(sync.failed) + " " +
               sync.status_reason;
  }
  return sync;
}

bool MarketDataService::FetchQuotes(const std::vector<Instrument>& instruments,
                                    std::vector<Quote>* quotes,
                                    std::string* error) const {
  quotes->clear();
  const Secret token = ResolveSecret(config_, "UPSTOX_ANALYTICS_TOKEN");
  if (token.value.empty()) {
    if (error)
      *error = "Upstox analytics token absent";
    return false;
  }
  if (instruments.empty())
    return true;
  QuoteResolutionContext resolution;
  if (!LoadQuoteResolutionContext(&resolution, error))
    return false;
  const HttpClient http(config_.http_timeout_seconds);
  for (size_t offset = 0; offset < instruments.size(); offset += 400) {
    std::string keys;
    for (size_t i = offset; i < std::min(offset + 400, instruments.size());
         ++i) {
      if (!keys.empty())
        keys += ",";
      keys += UrlEncode(instruments[i].provider_key);
    }
    const HttpResponse response =
        http.Get(std::string(kUpstoxBase) +
                     "/market-quote/quotes?instrument_key=" + keys,
                 {{"Authorization", "Bearer " + token.value},
                  {"Accept", "application/json"}});
    Json root;
    if (!response.error.empty() || response.status != 200 ||
        !Json::Parse(response.body, &root, error)) {
      if (error)
        *error = "quote request failed: " + response.error;
      return false;
    }
    const Json* data = root.Find("data");
    if (data == nullptr || data->type() != Json::Type::kObject)
      continue;
    for (const auto& [key, item] : data->object()) {
      // The response object key and trading symbol are display aliases only.
      // Resolve exclusively through the provider's immutable instrument token.
      std::string symbol = key;
      const size_t colon = symbol.find(':');
      if (colon != std::string::npos)
        symbol = symbol.substr(colon + 1);
      const Json* instrument_token = RawString(item, "instrument_token");
      const std::string provider_key =
          instrument_token == nullptr ? key : instrument_token->as_string();
      ResolutionProof proof;
      const ResolutionProof* resolved = nullptr;
      std::string resolution_error;
      if (instrument_token != nullptr &&
          ResolveQuoteInstrument(resolution.revision,
                                 "upstox",
                                 instrument_token->as_string(),
                                 resolution.market_date,
                                 resolution.known_at_utc_ns,
                                 &proof,
                                 &resolution_error)) {
        resolved = &proof;
      }
      // A failed, ambiguous or stale resolution deliberately stays unknown.
      // There is no Instrument*, symbol, provider-key or ISIN fallback.
      Quote quote = NormalizeUpstoxQuote(item, symbol, provider_key, resolved);
      // R9-017: bind this observation to the exact raw response bytes and
      // the configured entitlement reference. With no entitlement configured
      // the quote stays unbound and inadmissible downstream (fail closed);
      // the digest alone never asserts entitlement validity.
      quote.provenance_capture_sha256 = Sha256Hex(response.body);
      quote.provenance_entitlement_ref = config_.market_data_entitlement_ref;
      quote.provenance_observed_at_ms = quote.receive_wall_clock_ms;
      quotes->push_back(std::move(quote));
    }
  }
  return true;
}

bool MarketDataService::MarketStatus(std::string* status,
                                     std::string* error) const {
  const Secret token = ResolveSecret(config_, "UPSTOX_ANALYTICS_TOKEN");
  if (token.value.empty()) {
    *status = "UNKNOWN";
    if (error)
      *error = "Upstox analytics token absent";
    return false;
  }
  const HttpClient http(config_.http_timeout_seconds);
  const HttpResponse response =
      http.Get(std::string(kUpstoxBase) + "/market/status/NSE",
               {{"Authorization", "Bearer " + token.value},
                {"Accept", "application/json"}});
  Json root;
  if (!Json::Parse(response.body, &root, error) || response.status != 200) {
    *status = "UNKNOWN";
    return false;
  }
  const Json* data = root.Find("data");
  const Json* market = data == nullptr ? nullptr : data->Find("status");
  *status = market == nullptr ? "UNKNOWN" : market->as_string();
  return true;
}

bool MarketDataService::GlobalIndices(std::vector<Quote>* quotes,
                                      std::string* error) const {
  quotes->clear();
  const Secret token = ResolveSecret(config_, "UPSTOX_ANALYTICS_TOKEN");
  if (token.value.empty()) {
    if (error)
      *error = "Upstox analytics token absent";
    return false;
  }
  const HttpClient http(config_.http_timeout_seconds);
  Json global;
  if (!DownloadGzipJson(
          http, std::string(kAssetsBase) + "/global.json.gz", &global, error)) {
    return false;
  }
  std::vector<std::string> keys;
  if (global.type() == Json::Type::kArray) {
    for (const Json& item : global.array()) {
      const Json* key = item.Find("instrument_key");
      if (key == nullptr)
        continue;
      const std::string value = key->as_string();
      if (value.find("GIFT") != std::string::npos ||
          value.find("SGX") != std::string::npos) {
        keys.push_back(value);
      }
    }
  }
  if (keys.empty())
    return true;
  std::string joined;
  for (const std::string& key : keys) {
    if (!joined.empty())
      joined += ",";
    joined += UrlEncode(key);
  }
  const HttpResponse response =
      http.Get(std::string(kUpstoxBase) +
                   "/market-quote/quotes?instrument_key=" + joined,
               {{"Authorization", "Bearer " + token.value},
                {"Accept", "application/json"}});
  Json root;
  if (!Json::Parse(response.body, &root, error))
    return false;
  const Json* data = root.Find("data");
  if (data == nullptr)
    return false;
  for (const auto& [key, item] : data->object()) {
    Quote quote = NormalizeUpstoxQuote(item, "GIFT NIFTY", key);
    quote.provenance_capture_sha256 = Sha256Hex(response.body);
    quote.provenance_entitlement_ref = config_.market_data_entitlement_ref;
    quote.provenance_observed_at_ms = quote.receive_wall_clock_ms;
    quotes->push_back(std::move(quote));
  }
  return true;
}

}  // namespace quant
