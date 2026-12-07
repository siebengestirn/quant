#include "quant.hpp"

#include "quant/instrument_identity.hpp"

#include <zlib.h>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>

#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iomanip>
#include <iostream>
#include <iterator>
#include <sstream>
#include <string>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace quant {

// Native test seams implemented beside their production consumers. They remain
// outside the public header so this task does not change the library contract.
std::vector<std::pair<std::string, std::string>> HistoryRequestBatches(
    int64_t now_ms, size_t history_days);
std::string HistoryRawResponsePath(const std::string& directory,
                                   const std::string& symbol,
                                   const std::string& content);

namespace {

int g_failures = 0;
int g_checks = 0;

void Check(bool condition, const std::string& name) {
  ++g_checks;
  if (!condition) {
    ++g_failures;
    std::cout << "FAIL: " << name << "\n";
  }
}

void Near(double actual,
          double expected,
          double tolerance,
          const std::string& name) {
  ++g_checks;
  if (std::abs(actual - expected) > tolerance) {
    ++g_failures;
    std::cout << "FAIL: " << name << " actual=" << actual
              << " expected=" << expected << "\n";
  }
}

std::string TempPath(const std::string& name) {
  static const std::filesystem::path root = [] {
    const std::filesystem::path path =
        std::filesystem::temp_directory_path() /
        ("quant_test_" + std::to_string(getpid()));
    std::filesystem::create_directories(path);
    std::filesystem::permissions(path, std::filesystem::perms::owner_all);
    return path;
  }();
  return (root / name).string();
}

std::string ReadBinaryFile(const std::string& path) {
  std::ifstream input(path, std::ios::binary);
  return std::string((std::istreambuf_iterator<char>(input)),
                     std::istreambuf_iterator<char>());
}

void WriteBinaryFile(const std::string& path, const std::string& content) {
  std::ofstream output(path, std::ios::binary | std::ios::trunc);
  output.write(content.data(), static_cast<std::streamsize>(content.size()));
}

std::string LoopbackResponse(
    const std::string& status,
    const std::string& body,
    const std::vector<std::pair<std::string, std::string>>& headers = {}) {
  std::string response = "HTTP/1.1 " + status + "\r\n";
  for (const auto& [name, value] : headers)
    response += name + ": " + value + "\r\n";
  response += "Content-Length: " + std::to_string(body.size()) +
              "\r\nConnection: close\r\n\r\n";
  response += body;
  return response;
}

class LoopbackHttpServer {
 public:
  using Handler = std::function<std::string(const std::string&)>;

  explicit LoopbackHttpServer(Handler handler) : handler_(std::move(handler)) {
    listen_fd_ = socket(AF_INET, SOCK_STREAM, 0);
    if (listen_fd_ < 0)
      return;
    int reuse = 1;
    setsockopt(listen_fd_, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = 0;
    if (bind(listen_fd_,
             reinterpret_cast<sockaddr*>(&address),
             sizeof(address)) != 0 ||
        listen(listen_fd_, 4) != 0) {
      close(listen_fd_);
      listen_fd_ = -1;
      return;
    }
    socklen_t size = sizeof(address);
    if (getsockname(listen_fd_, reinterpret_cast<sockaddr*>(&address), &size) !=
        0) {
      close(listen_fd_);
      listen_fd_ = -1;
      return;
    }
    port_ = ntohs(address.sin_port);
    worker_ = std::thread([this]() { Run(); });
  }

  ~LoopbackHttpServer() {
    Stop();
  }

  bool valid() const {
    return port_ != 0;
  }
  std::string Url(const std::string& path) const {
    return "http://127.0.0.1:" + std::to_string(port_) + path;
  }
  int request_count() const {
    return requests_.load();
  }
  const std::string& last_request() const {
    return last_request_;
  }
  void Stop() {
    stopping_.store(true);
    if (worker_.joinable())
      worker_.join();
    if (listen_fd_ >= 0) {
      close(listen_fd_);
      listen_fd_ = -1;
    }
  }

 private:
  void Run() {
    while (!stopping_.load()) {
      pollfd descriptor{listen_fd_, POLLIN, 0};
      const int ready = poll(&descriptor, 1, 100);
      if (ready < 0 && errno == EINTR)
        continue;
      if (ready <= 0)
        continue;
      const int client = accept(listen_fd_, nullptr, nullptr);
      if (client < 0)
        continue;
      timeval timeout{5, 0};
      setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
      std::string request;
      char buffer[4096];
      while (request.find("\r\n\r\n") == std::string::npos &&
             request.size() < 16384) {
        const ssize_t count = recv(client, buffer, sizeof(buffer), 0);
        if (count < 0 && errno == EINTR)
          continue;
        if (count <= 0)
          break;
        request.append(buffer, static_cast<size_t>(count));
      }
      ++requests_;
      last_request_ = request;
      const std::string response = handler_(request);
      size_t sent = 0;
      while (sent < response.size()) {
        const ssize_t count = send(client,
                                   response.data() + sent,
                                   response.size() - sent,
                                   MSG_NOSIGNAL);
        if (count < 0 && errno == EINTR)
          continue;
        if (count <= 0)
          break;
        sent += static_cast<size_t>(count);
      }
      close(client);
      return;  // Each fixture needs at most one accepted request.
    }
  }

  Handler handler_;
  int listen_fd_ = -1;
  int port_ = 0;
  std::thread worker_;
  std::atomic<bool> stopping_{false};
  std::atomic<int> requests_{0};
  std::string last_request_;
};

Json ReadIdentityFixtureFile(const std::string& name) {
  std::ifstream input("contracts/fixtures/" + name);
  if (!input.is_open())
    throw std::runtime_error("cannot open identity fixture: " + name);
  const std::string text((std::istreambuf_iterator<char>(input)),
                         std::istreambuf_iterator<char>());
  Json value;
  std::string error;
  if (!Json::Parse(text, &value, &error))
    throw std::runtime_error("invalid identity fixture: " + error);
  return value;
}

RegistryRecord ParseRegistryRecord(const Json& value) {
  RegistryRecord record;
  record.record_kind = value.Find("record_kind")->as_string();
  record.record_id = value.Find("record_id")->as_string();
  record.family_id = value.Find("family_id")->as_string();
  record.payload = value.Find("payload")->object();
  record.payload_digest = value.Find("payload_digest")->as_string();
  record.valid_from = value.Find("valid_from")->is_null()
                          ? ""
                          : value.Find("valid_from")->as_string();
  record.valid_to = value.Find("valid_to")->is_null()
                        ? ""
                        : value.Find("valid_to")->as_string();
  record.observed_at_utc_ns = value.Find("observed_at_utc_ns")->as_int();
  record.ingested_at_utc_ns = value.Find("ingested_at_utc_ns")->as_int();
  record.source_digest = value.Find("source_digest")->as_string();
  record.supersedes = value.Find("supersedes")->is_null()
                          ? ""
                          : value.Find("supersedes")->as_string();
  record.tombstone = value.Find("tombstone")->as_bool();
  record.registry_version = value.Find("registry_version")->as_string();
  return record;
}

RegistryRevision ParseRegistryRevisionDocument(const Json& value) {
  RegistryRevision revision;
  for (const Json& row : value.Find("records")->array())
    revision.records.push_back(ParseRegistryRecord(row));
  revision.identity_contract_digest =
      value.Find("identity_contract_digest")->as_string();
  revision.registry_revision_digest =
      value.Find("registry_revision_digest")->as_string();
  revision.resolver_algorithm_version =
      value.Find("resolver_algorithm_version")->as_string();
  revision.registry_version = value.Find("registry_version")->as_string();
  return revision;
}

std::string HexString(const std::string& input) {
  static constexpr char kHex[] = "0123456789abcdef";
  std::string out;
  for (const unsigned char c : input) {
    out.push_back(kHex[(c >> 4) & 0xf]);
    out.push_back(kHex[c & 0xf]);
  }
  return out;
}

void SetJsonMember(Json* target, const std::string& name, Json value) {
  Json::Object object = target->object();
  object[name] = std::move(value);
  *target = Json::ObjectValue(std::move(object));
}

void EraseJsonMember(Json* target, const std::string& name) {
  Json::Object object = target->object();
  object.erase(name);
  *target = Json::ObjectValue(std::move(object));
}

std::vector<Candle> SyntheticCandles(int count,
                                     double start = 100.0,
                                     double drift = 0.002) {
  std::vector<Candle> candles;
  double price = start;
  for (int i = 0; i < count; ++i) {
    price *= 1.0 + drift + 0.005 * std::sin(i * 0.7);
    Candle candle;
    std::time_t day =
        static_cast<std::time_t>(1704067200) + i * 86400;  // 2024-01-01 UTC.
    std::tm tm{};
    gmtime_r(&day, &tm);
    std::ostringstream date_stream;
    date_stream << std::put_time(&tm, "%Y-%m-%d");
    candle.date = date_stream.str();
    candle.open = price * 0.998;
    candle.high = price * 1.01;
    candle.low = price * 0.99;
    candle.close = price;
    candle.volume = 1000000.0 * (1.0 + 0.2 * std::sin(i * 0.3));
    candles.push_back(candle);
  }
  return candles;
}

int64_t NowMs() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

// Identity values come from the verified reference fixture for these tests.
constexpr const char* kFixtureVenue = "NSE";
constexpr const char* kFixtureListingId = "NSE-EQ";
// Golden W1 identity: fixed tuple ("v1", NSE, NSE_EQ, INE002A01018, EQ).
constexpr const char* kFixtureCanonicalId =
    "NSE-CASH-14cfc95d85251914eae612536c350312";

Quote GoodQuote(double price = 100.0) {
  Quote quote;
  quote.symbol = "TEST";
  quote.permanent_id = "INSTRUMENT-TEST";
  quote.canonical_instrument_id = kFixtureCanonicalId;
  quote.venue = kFixtureVenue;
  quote.listing_id = kFixtureListingId;
  quote.source = Provider::kUpstox;
  quote.last = price;
  quote.bid = price - 0.05;
  quote.ask = price + 0.05;
  quote.bid_qty = 1000;
  quote.ask_qty = 1000;
  const int64_t now = std::chrono::duration_cast<std::chrono::milliseconds>(
                          std::chrono::system_clock::now().time_since_epoch())
                          .count();
  quote.exchange_timestamp_ms = now;
  quote.provider_timestamp_ms = now;
  quote.last_trade_timestamp_ms = now;
  quote.receive_timestamp_ms = now;
  // This helper constructs trusted quote fixtures explicitly.
  quote.volume_validity = VolumeValidity::kValid;
  return quote;
}

Signal GoodSignal(const FeatureSet& features) {
  Signal signal;
  signal.symbol = "TEST";
  signal.permanent_id = "INSTRUMENT-TEST";
  signal.canonical_instrument_id = kFixtureCanonicalId;
  signal.venue = kFixtureVenue;
  signal.listing_id = kFixtureListingId;
  signal.strategy = "unit_test";
  signal.score = 0.8;
  signal.features = features;
  signal.tradable = true;
  return signal;
}

PaperOrder* TestIntent(PaperBroker& broker,
                       const std::string& symbol,
                       OrderSide side,
                       int quantity,
                       Money limit_price,
                       std::string* error) {
  PaperOrder* order =
      broker.CreateIntent(symbol, side, quantity, limit_price, error);
  if (order != nullptr) {
    order->venue = kFixtureVenue;
    order->listing_id = kFixtureListingId;
  }
  return order;
}

std::shared_ptr<const ExchangeCalendar> TestExchangeCalendar() {
  static const std::shared_ptr<const ExchangeCalendar> calendar = [] {
    Json::Object root;
    root["schema_version"] = Json::String("exchange-calendar-v1");
    root["calendar_id"] = Json::String("SYNTHETIC-NSE-CALENDAR-v1");
    root["exchange"] = Json::String("NSE");
    root["segment"] = Json::String("NSE_EQ");
    root["timezone"] = Json::String("Asia/Kolkata");
    root["source_class"] = Json::String("SYNTHETIC_TEST");
    std::vector<Json> sessions;
    const time_t first = static_cast<time_t>(1577836800);  // 2020-01-01 UTC.
    for (int day = 0; day < 366 * 11; ++day) {
      const time_t midnight = first + static_cast<time_t>(day) * 86400;
      std::tm tm{};
      gmtime_r(&midnight, &tm);
      std::ostringstream date;
      date << std::put_time(&tm, "%Y-%m-%d");
      Json::Object session;
      session["session_id"] =
          Json::String("NSE_EQ|" + date.str() + "|NORMAL_OPEN");
      session["market_date"] = Json::String(date.str());
      session["open_ms"] = Json::Integer(
          static_cast<int64_t>(midnight + 3 * 3600 + 45 * 60) * 1000);
      session["close_ms"] =
          Json::Integer(static_cast<int64_t>(midnight + 10 * 3600) * 1000);
      session["status"] = Json::String("NORMAL_OPEN");
      sessions.push_back(Json::ObjectValue(std::move(session)));
    }
    root["sessions"] = Json::Array(std::move(sessions));
    const std::string content = Json::ObjectValue(std::move(root)).Dump();
    const std::string path = TempPath("synthetic_exchange_calendar.json");
    WriteBinaryFile(path, content);
    std::string error;
    auto loaded =
        ExchangeCalendar::Load(path, Sha256Hex(content), true, &error);
    Check(loaded != nullptr, "synthetic exchange calendar loads: " + error);
    return loaded;
  }();
  return calendar;
}

Config TestConfig() {
  Config config;
  config.exchange_calendar = TestExchangeCalendar();
  config.allow_synthetic_exchange_calendar = true;
  config.initial_capital = Money::FromRupees(500.0);
  config.risk_per_trade_fraction = 0.02;
  config.max_open_positions = 1;
  config.slippage_bps = 10.0;
  config.max_spread_bps = 35.0;
  config.stale_quote_seconds = 300;
  config.max_drawdown_fraction = 0.1;
  config.cash_reserve_fraction = 0.1;
  config.max_gross_exposure_fraction = 0.8;
  return config;
}

Quote MarketQuoteFor(const PaperOrder& order) {
  Quote quote = GoodQuote(order.limit_price.rupees());
  quote.symbol = order.symbol;
  quote.permanent_id = order.instrument_key;
  quote.canonical_instrument_id = kFixtureCanonicalId;
  quote.venue = order.venue;
  quote.listing_id = order.listing_id;
  quote.ask = order.limit_price.rupees();
  quote.bid = quote.ask * 0.999;
  quote.last = quote.ask;
  quote.ask_qty = 1000000;
  quote.bid_qty = 1000000;
  quote.sequence = 7;
  return quote;
}

RiskAuthorization ApprovedAuthorization(const PaperOrder& order) {
  Config config = TestConfig();
  config.max_participation_fraction = 1.0;
  config.max_open_positions = 100;
  auto state = std::make_shared<DailyRiskState>();
  RiskEngine authority(config, state);
  Portfolio deep(Money::FromRupees(100000000.0));
  Signal signal;
  signal.symbol = order.symbol;
  signal.permanent_id = order.instrument_key;
  signal.canonical_instrument_id = kFixtureCanonicalId;
  signal.venue = order.venue;
  signal.listing_id = order.listing_id;
  signal.tradable = true;
  return authority.Authorize(
      signal, MarketQuoteFor(order), deep, order, NowMs());
}

void TestCanonicalDateFixture() {
  std::ifstream input("tests/fixtures/canonical_dates.csv");
  Check(input.is_open(), "canonical date fixture opens");
  std::string line;
  std::getline(input, line);  // Header.
  int checked = 0;
  while (std::getline(input, line)) {
    if (line.empty())
      continue;
    const size_t comma = line.find(',');
    if (comma == std::string::npos)
      continue;
    const std::string value = line.substr(0, comma);
    const bool expected = line.substr(comma + 1) == "true";
    Check(IsCanonicalExchangeDate(value) == expected,
          "canonical date fixture: " + value);
    ++checked;
  }
  Check(checked == 14, "all canonical date fixture rows checked");
}

void TestAccountingReplayIntegrity() {
  const std::string path = TempPath("accounting_replay.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "replay journal opens");
  CostBreakdown costs;
  costs.status = CalculationStatus::kCalculated;
  costs.brokerage = Money::FromPaise(0);
  costs.stt = Money::FromPaise(100);
  costs.exchange_fee = Money::FromPaise(31);
  costs.gst = Money::FromPaise(24);
  costs.sebi = Money::FromPaise(1);
  costs.stamp = Money::FromPaise(0);
  costs.dp = Money::FromPaise(0);
  costs.slippage = Money::FromPaise(0);
  costs.total = Money::FromPaise(156);
  AccountingPosting posting;
  posting.posting_id = "P-1";
  posting.order_id = "O-1";
  posting.action = "BUY";
  posting.symbol = "AAA";
  posting.quantity = 2;
  posting.price_paise = 10000;
  posting.notional_paise = 20000;
  posting.costs = costs;
  Check(ValidateAccountingPosting(posting, &error), "valid posting accepted");
  Check(AppendAccountingPosting(&journal, posting, &error), "posting appended");
  Check(AppendAccountingPosting(&journal, posting, &error),
        "identical retry appended");
  Portfolio rebuilt(Money::FromRupees(100000.0));
  Check(RebuildPortfolioFromJournal(
            &journal, Money::FromRupees(100000.0), &rebuilt, &error),
        "identical duplicate replays idempotently");
  Check(rebuilt.open_position_count() == 1,
        "idempotent replay posts exactly one position");
  Check(rebuilt.ledger().trade_count == 1, "trade counted once");

  AccountingPosting conflicting = posting;
  conflicting.quantity = 3;
  conflicting.notional_paise = 30000;
  Check(ValidateAccountingPosting(conflicting, &error),
        "conflict fixture valid");
  Check(AppendAccountingPosting(&journal, conflicting, &error),
        "conflicting event appended to journal");
  Portfolio failed(Money::FromRupees(100000.0));
  Check(!RebuildPortfolioFromJournal(
            &journal, Money::FromRupees(100000.0), &failed, &error),
        "conflicting posting ID halts replay");
  Check(std::string(error).find("conflicting") != std::string::npos,
        "conflict failure is explicit");

  const std::string mismatch_path = TempPath("accounting_mismatch.jnl");
  std::remove(mismatch_path.c_str());
  Journal mismatch_journal;
  Check(mismatch_journal.Open(mismatch_path, &error), "mismatch journal opens");
  AccountingPosting mismatched = posting;
  mismatched.posting_id = "P-2";
  mismatched.notional_paise = 99999;
  Check(!ValidateAccountingPosting(mismatched, &error),
        "notional mismatch rejected by shared validator");
  mismatched = posting;
  mismatched.posting_id = "P-3";
  mismatched.costs.total = Money::FromPaise(999);
  Check(!ValidateAccountingPosting(mismatched, &error),
        "cost total mismatch rejected by shared validator");
  Check(mismatch_journal.Replay(&error).empty(),
        "no invalid posting was journalled");
  mismatch_journal.Close();
  journal.Close();
}

std::string StagingPath(const std::string& target, const std::string& id) {
  return (std::filesystem::path(target).parent_path() / (".staging." + id))
      .string();
}

void TestUniversePublishRecovery() {
  const std::string path = TempPath("universe_publish.csv");
  const std::string journal_path = TempPath("universe_publish.jnl");
  std::remove(path.c_str());
  for (const char* id : {"TX-1", "TX-2", "TX-3", "TX-4"})
    std::remove(StagingPath(path, id).c_str());
  std::remove(journal_path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(journal_path, &error), "publication journal opens");
  std::ofstream initial(path);
  initial << "old\n";
  initial.close();

  Check(!PublishUniverse(path,
                         "new\n",
                         &journal,
                         "TX-1",
                         PublicationFailurePoint::kAfterAuditBeforeRename,
                         &error),
        "injected audit/rename failure reported");
  std::ifstream after_failure(path);
  std::string published((std::istreambuf_iterator<char>(after_failure)),
                        std::istreambuf_iterator<char>());
  after_failure.close();
  Check(published == "old\n", "failed publication leaves prior file intact");
  Check(std::filesystem::exists(StagingPath(path, "TX-1")),
        "audited staging artifact retained for recovery");

  Check(RecoverUniversePublication(path, &journal, nullptr, &error),
        "startup reconciliation completes pending publication");
  std::ifstream recovered(path);
  published.assign(std::istreambuf_iterator<char>(recovered),
                   std::istreambuf_iterator<char>());
  recovered.close();
  Check(published == "new\n", "recovered publication has audited content");
  Check(!std::filesystem::exists(StagingPath(path, "TX-1")),
        "staging artifact consumed by recovery");
  Check(RecoverUniversePublication(path, &journal, nullptr, &error),
        "second reconciliation is idempotent");

  Check(!PublishUniverse(path,
                         "newer\n",
                         &journal,
                         "TX-2",
                         PublicationFailurePoint::kAfterRenameBeforeCommit,
                         &error),
        "injected rename/commit failure reported");
  UniverseRecoveryReport recovery_report;
  Check(RecoverUniversePublication(path, &journal, &recovery_report, &error),
        "post-rename failure reconciles");
  Check(recovery_report.recovered == 1,
        "rename-before-commit transaction is committed on recovery");
  auto commit_count = [&]() {
    size_t count = 0;
    for (const Event& event : journal.Replay(&error)) {
      Json payload;
      if (event.type != EventType::kHeartbeat ||
          !Json::Parse(event.payload, &payload, &error))
        continue;
      const Json* action = payload.Find("action");
      if (action != nullptr && action->as_string() == "UNIVERSE_PUBLISH_COMMIT")
        ++count;
    }
    return count;
  };
  Check(commit_count() == 2,
        "recovery appends exactly one missing commit record");
  std::ifstream final_input(path);
  published.assign(std::istreambuf_iterator<char>(final_input),
                   std::istreambuf_iterator<char>());
  final_input.close();
  Check(published == "newer\n", "committed content is authoritative");

  Check(PublishUniverse(path,
                        "normal\n",
                        &journal,
                        "TX-3",
                        PublicationFailurePoint::kNone,
                        &error),
        "normal publication succeeds");
  Check(!PublishUniverse(path,
                         "no-tx\n",
                         &journal,
                         "",
                         PublicationFailurePoint::kNone,
                         &error),
        "publication without transaction id rejected");

  Check(PublishUniverse(path,
                        "normal\n",
                        &journal,
                        "TX-3",
                        PublicationFailurePoint::kNone,
                        &error),
        "identical retry after commit is idempotent");
  Check(commit_count() == 3,
        "idempotent retry appends no additional commit record");
  Check(!PublishUniverse(path,
                         "different\n",
                         &journal,
                         "TX-3",
                         PublicationFailurePoint::kNone,
                         &error),
        "reused transaction id with different payload rejected");
  std::ifstream after_conflict(path);
  published.assign(std::istreambuf_iterator<char>(after_conflict),
                   std::istreambuf_iterator<char>());
  after_conflict.close();
  Check(published == "normal\n",
        "conflicting retry does not touch committed content");
  Check(!error.empty(), "conflicting retry reports an explicit reason");

  std::ofstream tampered(StagingPath(path, "TX-4"));
  tampered << "tampered\n";
  tampered.close();
  Check(!PublishUniverse(path,
                         "tx4\n",
                         &journal,
                         "TX-4",
                         PublicationFailurePoint::kAfterAuditBeforeRename,
                         &error),
        "pre-existing staging path blocks a new transaction");
  UniverseRecoveryReport mismatch_report;
  std::ifstream after_tamper(path);
  published.assign(std::istreambuf_iterator<char>(after_tamper),
                   std::istreambuf_iterator<char>());
  after_tamper.close();
  Check(published == "normal\n", "tampered staging never published");
  journal.Close();
}

EventEnvelope MakeEnvelope(const std::string& id,
                           const std::string& partition,
                           uint64_t sequence,
                           uint64_t offset) {
  EventEnvelope event;
  event.event_id = id;
  event.partition_key = partition;
  event.source_sequence = sequence;
  event.replay_offset = offset;
  event.event_time_ms = 1000 + static_cast<int64_t>(sequence);
  event.receive_time_ms = 2000 + static_cast<int64_t>(sequence);
  event.payload = "quote|" + id;
  return event;
}

void TestDeterministicEventRuntime() {
  EventRuntime runtime(2, QueuePolicy::kReject);
  std::string error;
  Check(runtime.Submit(MakeEnvelope("E1", "AAA", 1, 10), &error),
        "first event accepted");
  Check(runtime.Submit(MakeEnvelope("E2", "AAA", 2, 11), &error),
        "second event accepted");
  Check(!runtime.Submit(MakeEnvelope("E3", "AAA", 3, 12), &error),
        "bounded queue rejects overflow");
  Check(runtime.queue_depth() == 2, "queue depth bounded at capacity");
  Check(runtime.Submit(MakeEnvelope("E1", "AAA", 1, 10), &error),
        "uncommitted duplicate is idempotent by queued identity");
  Check(runtime.result().committed == 0,
        "submit alone does not commit an event");
  Check(runtime.ProcessOne(&error) && runtime.ProcessOne(&error),
        "queued events committed");
  Check(runtime.Submit(MakeEnvelope("E1", "AAA", 1, 10), &error),
        "identical retry accepted after commit");
  Check(runtime.result().duplicates == 2,
        "duplicate counted for queued and committed retries");
  Check(runtime.queue_depth() == 0, "duplicate did not enqueue");
  EventEnvelope conflicting = MakeEnvelope("E1", "AAA", 1, 10);
  conflicting.payload = "different";
  Check(!runtime.Submit(conflicting, &error), "conflicting id rejected");
  Check(runtime.result().conflicts == 1 && runtime.result().quarantined,
        "conflict quarantines runtime");
  Check(!runtime.Submit(MakeEnvelope("E4", "AAA", 1, 13), &error),
        "non-monotonic source sequence rejected");

  RuntimeResult drained = runtime.Drain(&error);
  Check(drained.committed == 2, "all queued events committed once");
  Check(runtime.queue_depth() == 0, "queue drained");
  Check(runtime.offsets().at("AAA") == 11,
        "partition replay offset is monotonic");
  Check(runtime.sequences().at("AAA") == 2,
        "partition source sequence watermark advanced");
  Check(runtime.ProcessOne(&error) == false, "empty queue has no event");

  EventRuntime ordered(4, QueuePolicy::kReject);
  Check(ordered.Submit(MakeEnvelope("O1", "CCC", 1, 50), &error),
        "ordered fixture accepted");
  Check(ordered.ProcessOne(&error), "ordered fixture committed");
  Check(ordered.Submit(MakeEnvelope("O2", "CCC", 2, 40), &error),
        "backward-offset event accepted into queue");
  const size_t depth_before = ordered.queue_depth();
  Check(!ordered.ProcessOne(&error), "backward offset rejected at commit");
  Check(ordered.queue_depth() == depth_before,
        "backward-offset event retained, not silently lost");
  Check(ordered.Submit(MakeEnvelope("O2", "CCC", 2, 40), &error),
        "retry of queued event is idempotent, not a second enqueue");
  Check(ordered.queue_depth() == depth_before,
        "retry does not add a second queued event");

  EventRuntime replay(8, QueuePolicy::kRetry);
  for (uint64_t i = 1; i <= 5; ++i) {
    Check(replay.Submit(
              MakeEnvelope("R" + std::to_string(i), "BBB", i, i + 100), &error),
          "replay fixture accepted");
  }
  replay.Drain(&error);
  Check(replay.offsets().at("BBB") == 105,
        "replay reconstructs exact partition offset");
  Check(replay.result().committed == 5 && replay.applied() == 5,
        "no replayed event applied twice");
}

void TestPaperRehydration() {
  const std::string path = TempPath("paper_rehydrate.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "rehydration journal opens");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  Config config = TestConfig();
  config.max_participation_fraction = 0.5;
  PaperBroker first(config, &journal, portfolio);
  PaperOrder* order = TestIntent(
      first, "AAA", OrderSide::kBuy, 4, Money::FromRupees(200.0), &error);
  Check(order != nullptr, "order created for rehydration");
  const std::string original_id = order->id;
  Check(first.RiskApprove(order->id,
                          ApprovedAuthorization(*order),
                          MarketQuoteFor(*order),
                          NowMs(),
                          &error) &&
            first.Submit(order->id, &error) &&
            first.Acknowledge(order->id, &error),
        "order advanced for rehydration");
  Quote quote = GoodQuote(100.0);
  quote.symbol = "AAA";
  quote.ask = 100.0;
  quote.ask_qty = 4;
  Check(first.ApplyQuote(order->id, quote, NowMs(), &error),
        "fill created for rehydration");
  Check(first.Reconcile(order->id, &error), "fill reconciled");
  const int64_t notional = order->cumulative_notional_paise;
  Check(notional == 20000, "cumulative notional preserved exactly");

  PaperBroker second(config, &journal, portfolio);
  Check(second.RehydrateFromJournal(&error), "orders rehydrated from journal");
  const PaperOrder* restored = second.Find(original_id);
  Check(restored != nullptr && restored->fills.size() == 1,
        "fill lot rehydrated once");
  Check(restored->cumulative_notional_paise == notional,
        "cumulative notional rehydrated exactly");
  Check(restored->posted_fill_count == 1, "posting state rehydrated");
  Check(second.Reconcile(original_id, &error),
        "reconcile after restart is idempotent");
  Check(portfolio->open_position_count() == 1,
        "restart does not duplicate portfolio posting");

  PaperOrder* fresh = TestIntent(
      second, "BBB", OrderSide::kBuy, 1, Money::FromRupees(10.0), &error);
  Check(fresh != nullptr && fresh->id != original_id,
        "restarted broker does not reuse order ids");

  auto poor = std::make_shared<Portfolio>(Money::FromRupees(1.0));
  PaperBroker preflight(config, &journal, poor);
  Check(preflight.RehydrateFromJournal(&error), "preflight broker rehydrated");
  auto accounting_events = [&]() {
    size_t count = 0;
    for (const Event& event : journal.Replay(&error))
      if (event.type == EventType::kAccounting)
        ++count;
    return count;
  };
  const size_t before = accounting_events();
  PaperOrder* too_big = TestIntent(preflight,
                                   "CCC",
                                   OrderSide::kBuy,
                                   1000,
                                   Money::FromRupees(100.0),
                                   &error);
  Check(too_big != nullptr, "oversized intent accepted for preflight test");
  Check(preflight.RiskApprove(too_big->id,
                              ApprovedAuthorization(*too_big),
                              MarketQuoteFor(*too_big),
                              NowMs(),
                              &error) &&
            preflight.Submit(too_big->id, &error) &&
            preflight.Acknowledge(too_big->id, &error),
        "oversized order advanced");
  Quote affordable = GoodQuote(100.0);
  affordable.symbol = "CCC";
  affordable.ask = 100.0;
  affordable.ask_qty = 1000;
  Check(preflight.ApplyQuote(too_big->id, affordable, NowMs(), &error),
        "oversized fill simulated");
  Check(!preflight.Reconcile(too_big->id, &error),
        "posting rejected by portfolio preflight");
  Check(accounting_events() == before,
        "rejected posting appended no accounting event");
  journal.Close();
}

void TestMixedJournalCompleteReinitialization() {
  const std::string directory = TempPath("mixed_reinitialization");
  std::filesystem::remove_all(directory);
  std::filesystem::create_directories(directory);
  const std::string journal_path = directory + "/app.jnl";
  const std::string snapshot_path = directory + "/risk.snap";
  const std::string universe_path = directory + "/universe.csv";
  std::string error;
  Journal journal;
  Check(journal.Open(journal_path, &error), "mixed journal initially opens");

  DailyRiskState risk;
  risk.date = "2026-12-06";
  risk.starting_equity = Money::FromRupees(100000.0);
  risk.current_equity = risk.starting_equity;
  risk.peak_equity = risk.starting_equity;
  risk.low_equity = risk.starting_equity;
  risk.realized_pnl = Money::FromPaise(0);
  risk.unrealized_pnl = Money::FromPaise(0);
  Check(AppendRiskEvent(
            &journal, "RISK_SESSION_INITIALIZED", &risk, 1000, &error),
        "mixed journal contains durable risk state");

  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  PaperBroker initial(TestConfig(), &journal, portfolio);
  const PaperOrder* order = TestIntent(
      initial, "AAA", OrderSide::kBuy, 2, Money::FromRupees(100.0), &error);
  Check(order != nullptr, "mixed journal contains an actual order transition");
  const std::string order_id = order == nullptr ? "" : order->id;

  Json::Object consumed;
  consumed["action"] = Json::String("RISK_AUTH_CONSUMED");
  consumed["signature"] = Json::String("mixed-authorization-signature");
  consumed["order_id"] = Json::String(order_id);
  Event consumption;
  consumption.type = EventType::kHeartbeat;
  consumption.payload = Json::ObjectValue(consumed).Dump();
  Check(journal.Append(&consumption, &error),
        "mixed journal contains authorization consumption");

  Json::Object conditional;
  conditional["action"] = Json::String("PAPER_ENTRY_CONDITIONAL");
  conditional["symbol"] = Json::String("AAA");
  conditional["qty"] = Json::Number(2.0);
  conditional["price_paise"] = Json::Number(10000.0);
  Event intent;
  intent.type = EventType::kPaperIntent;
  intent.payload = Json::ObjectValue(conditional).Dump();
  Check(journal.Append(&intent, &error),
        "conditional non-order paper intent recorded");

  Json::Object heartbeat;
  heartbeat["action"] = Json::String("APPLICATION_HEARTBEAT");
  heartbeat["status"] = Json::String("OK");
  Event unrelated;
  unrelated.type = EventType::kHeartbeat;
  unrelated.payload = Json::ObjectValue(heartbeat).Dump();
  Check(journal.Append(&unrelated, &error),
        "unrelated structured heartbeat recorded");
  Event plain_quote;
  plain_quote.type = EventType::kQuote;
  plain_quote.payload = "provider payload that is not JSON";
  Check(journal.Append(&plain_quote, &error),
        "unrelated non-JSON event recorded");
  journal.Close();

  // Mirror Initialize's complete startup sequence, not just one reducer.
  Journal reopened;
  Check(reopened.Open(journal_path, &error),
        "mixed journal reopens for complete initialization");
  DailyRiskState recovered;
  Check(RecoverRiskStateFromJournal(
            snapshot_path, &reopened, &recovered, "PRIMARY", &error),
        "mixed journal completes risk recovery");
  Check(recovered.date == risk.date && recovered.journal_sequence == 1,
        "mixed recovery preserves authoritative risk watermark");
  Check(RecoverUniversePublication(universe_path, &reopened, nullptr, &error),
        "universe recovery ignores all unrelated heartbeat actions");
  PaperBroker restarted(TestConfig(), &reopened, portfolio);
  Check(restarted.RehydrateFromJournal(&error),
        "paper recovery ignores conditional and unrelated records");
  Check(restarted.order_count() == 1 && restarted.Find(order_id) != nullptr,
        "complete restart restores exactly the actual order");
  Check(restarted.RehydrateFromJournal(&error),
        "reinitialization rebuilds consumption state without duplication");
  reopened.Close();
  std::filesystem::remove_all(directory);
}

void TestAssetAndComplianceContracts() {
  InstrumentSpec equity;
  equity.exchange = "NSE";
  equity.calendar_id = "NSE-CALENDAR-v1";
  equity.fee_schedule_id = "ZERODHA-EQ-2026-11-25-v1";
  equity.tick_size = 0.05;
  equity.lot_size = 1;
  equity.venue_supported = true;
  std::string error;
  Check(ValidateInstrumentSpec(equity, &error), "equity spec valid");
  InstrumentSpec bad = equity;
  bad.tick_size = 0.0;
  Check(!ValidateInstrumentSpec(bad, &error), "zero tick rejected");
  bad = equity;
  bad.lot_size = -1;
  Check(!ValidateInstrumentSpec(bad, &error), "negative lot rejected");
  bad = equity;
  bad.venue_supported = false;
  Check(!ValidateInstrumentSpec(bad, &error), "unsupported venue rejected");
  Check(ExecutionProfileSupported(ExecutionProfile::kDaily),
        "daily profile available");
  Check(!ExecutionProfileSupported(ExecutionProfile::kIntraday) &&
            !ExecutionProfileSupported(ExecutionProfile::kHft),
        "intraday and HFT profiles are not available");

  ComplianceGateState gate;
  Check(!LiveRouteAuthorized(gate, &error), "empty gate blocks live route");
  gate.written_broker_approval = true;
  gate.compliance_signoff = true;
  gate.operational_risk_signoff = true;
  gate.sandbox_certified = true;
  gate.approval_ref = "SIGN-OFF-1";
  Check(!LiveRouteAuthorized(gate, &error),
        "complete gate still blocks live route in this build");
}

void TestFillAverageArithmetic() {
  const std::string path = TempPath("fill_average.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "average journal opens");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  Config config = TestConfig();
  config.max_participation_fraction = 1.0;
  PaperBroker broker(config, &journal, portfolio);
  PaperOrder* order = TestIntent(
      broker, "AAA", OrderSide::kBuy, 4, Money::FromRupees(110.0), &error);
  Check(order != nullptr, "four-share order created");
  broker.RiskApprove(order->id,
                     ApprovedAuthorization(*order),
                     MarketQuoteFor(*order),
                     NowMs(),
                     &error);
  broker.Submit(order->id, &error);
  broker.Acknowledge(order->id, &error);
  Quote first = GoodQuote(100.0);
  first.symbol = "AAA";
  first.ask = 100.0;
  first.ask_qty = 2;
  Check(broker.ApplyQuote(order->id, first, NowMs(), &error),
        "first partial fill applied");
  Check(order->filled_quantity == 2, "first partial quantity exact");
  Check(order->cumulative_notional_paise == 20000,
        "first partial notional exact");
  Check(order->average_fill == Money::FromPaise(10000),
        "first average fill exact");
  Quote second = GoodQuote(110.0);
  second.symbol = "AAA";
  second.ask = 110.0;
  second.ask_qty = 2;
  Check(broker.ApplyQuote(order->id, second, NowMs(), &error),
        "second partial fill applied");
  Check(order->filled_quantity == 4, "both fills counted");
  Check(order->cumulative_notional_paise == 42000,
        "cumulative notional is 42000 paise");
  Check(order->average_fill == Money::FromPaise(10500),
        "average fill is 10500 paise, not 5500");
  Check(broker.Reconcile(order->id, &error), "fills reconciled");

  PaperBroker restarted(
      config,
      &journal,
      std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  Check(restarted.RehydrateFromJournal(&error),
        "restart rebuilds two-fill order");
  const PaperOrder* restored = restarted.Find(order->id);
  Check(restored != nullptr, "restarted order found");
  Check(restored != nullptr && restored->cumulative_notional_paise == 42000,
        "restarted cumulative notional exact");
  Check(
      restored != nullptr && restored->average_fill == Money::FromPaise(10500),
      "restarted average fill matches in-memory value");
  Check(restored != nullptr && restored->fills.size() == 2,
        "both fill lots preserved");
  journal.Close();
}

void TestReplayFillConflicts() {
  const std::string path = TempPath("replay_conflict.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "conflict journal opens");
  auto append_order = [&](PaperOrderState state) {
    Json::Object payload;
    payload["order_id"] = quant::Json::String("O-1");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String(PaperOrderStateName(state));
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(11000);
    payload["filled_quantity"] = quant::Json::Integer(0);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    payload["schema_version"] = quant::Json::UInteger(1);
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return journal.Append(&event, &error);
  };
  auto append_fill = [&](const char* id, int quantity, int64_t price) {
    FillRecord record;
    record.id = id;
    record.order_id = "O-1";
    record.symbol = "AAA";
    record.quantity = quantity;
    record.price_paise = price;
    if (!money_detail::CheckedMultiply(price, quantity, &record.notional_paise))
      return false;
    Json::Object payload = FillRecordJson(record);
    payload["order_id"] = quant::Json::String("O-1");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String("PARTIALLY_FILLED");
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(11000);
    payload["filled_quantity"] = quant::Json::Integer(2);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    payload["schema_version"] = quant::Json::UInteger(1);
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return journal.Append(&event, &error);
  };
  Check(append_order(PaperOrderState::kIntent), "conflict order intent");
  Check(append_order(PaperOrderState::kRiskApproved), "risk approval");
  Check(append_order(PaperOrderState::kSubmitted), "submission");
  Check(append_order(PaperOrderState::kAcknowledged), "acknowledgement");
  Check(append_fill("F-SAME", 2, 10000), "first fill recorded");
  Check(append_fill("F-SAME", 2, 10000), "identical retry recorded");
  PaperBroker dedup(TestConfig(),
                    &journal,
                    std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  Check(dedup.RehydrateFromJournal(&error),
        "identical duplicate fill id is idempotent");
  Check(dedup.Find("O-1")->fills.size() == 1,
        "duplicate fill applies only once");

  const std::string bad_path = TempPath("replay_conflict_bad.jnl");
  std::remove(bad_path.c_str());
  Journal bad;
  bad.Open(bad_path, &error);
  auto append_bad = [&](const char* id, int quantity, int64_t price) {
    FillRecord record;
    record.id = id;
    record.order_id = "O-1";
    record.symbol = "AAA";
    record.quantity = quantity;
    record.price_paise = price;
    money_detail::CheckedMultiply(price, quantity, &record.notional_paise);
    Json::Object payload = FillRecordJson(record);
    payload["order_id"] = quant::Json::String("O-1");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String("PARTIALLY_FILLED");
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(11000);
    payload["filled_quantity"] = quant::Json::Integer(2);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return bad.Append(&event, &error);
  };
  auto append_bad_order = [&](PaperOrderState state) {
    Json::Object payload;
    payload["order_id"] = quant::Json::String("O-1");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String(PaperOrderStateName(state));
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(11000);
    payload["filled_quantity"] = quant::Json::Integer(2);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    payload["schema_version"] = quant::Json::UInteger(1);
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return bad.Append(&event, &error);
  };
  Check(append_bad_order(PaperOrderState::kIntent), "bad order intent");
  Check(append_bad_order(PaperOrderState::kRiskApproved), "bad risk approval");
  Check(append_bad_order(PaperOrderState::kSubmitted), "bad submission");
  Check(append_bad_order(PaperOrderState::kAcknowledged), "bad ack");
  Check(append_bad("F-CONFLICT", 2, 10000), "conflicting first fill");
  Check(append_bad("F-CONFLICT", 1, 10500), "conflicting duplicate payload");
  PaperBroker strict(TestConfig(),
                     &bad,
                     std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  Check(!strict.RehydrateFromJournal(&error),
        "conflicting duplicate fill id stops replay");
  Check(!error.empty() &&
            (std::string(error).find("fill") != std::string::npos ||
             std::string(error).find("recorded") != std::string::npos),
        "conflict failure is explicit");
  bad.Close();
  journal.Close();
}

void TestPaperOrderReducer() {
  const std::string path = TempPath("paper_reducer.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "reducer journal opens");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  Config config = TestConfig();
  config.max_participation_fraction = 0.5;
  PaperBroker broker(config, &journal, portfolio);
  PaperOrder* order = TestIntent(
      broker, "AAA", OrderSide::kBuy, 4, Money::FromRupees(200.0), &error);
  Check(order != nullptr, "order intent created");
  broker.RiskApprove(order->id,
                     ApprovedAuthorization(*order),
                     MarketQuoteFor(*order),
                     NowMs(),
                     &error);
  broker.Submit(order->id, &error);
  broker.Acknowledge(order->id, &error);
  const size_t events_before = journal.Replay(&error).size();
  Quote quote = GoodQuote(100.0);
  quote.symbol = "AAA";
  quote.ask = 100.0;
  quote.ask_qty = 4;
  Check(broker.ApplyQuote(order->id, quote, NowMs(), &error), "fill applied");
  Check(journal.Replay(&error).size() == events_before + 1,
        "fill and state transition recorded in one event");
  Check(broker.Reconcile(order->id, &error), "fill reconciled");

  PaperBroker restarted(
      config,
      &journal,
      std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  Check(restarted.RehydrateFromJournal(&error), "reducer rehydrates");
  const PaperOrder* restored = restarted.Find(order->id);
  Check(
      restored != nullptr && restored->limit_price == Money::FromRupees(200.0),
      "working order parameters restored");
  Check(restored != nullptr && restored->order_type == "LIMIT" &&
            restored->time_in_force == "DAY",
        "order type and TIF restored");

  Portfolio rebuilt(Money::FromRupees(100000.0));
  for (const Event& event : journal.Replay(&error)) {
    if (event.type != EventType::kAccounting)
      continue;
    AccountingPosting posting;
    Check(ParseAccountingPosting(event, &posting, &error),
          "reducer accounting event parses strictly");
    Check(ApplyAccountingPosting(posting, &rebuilt, &error),
          "reducer posting applies");
  }
  Check(rebuilt.open_position_count() == portfolio->open_position_count() &&
            rebuilt.ledger().cash == portfolio->ledger().cash,
        "fresh portfolio projection matches original ledger");

  const std::string corrupt_path = TempPath("paper_reducer_corrupt.jnl");
  std::remove(corrupt_path.c_str());
  Journal corrupt;
  corrupt.Open(corrupt_path, &error);
  Json::Object payload;
  payload["order_id"] = quant::Json::String("X");
  payload["symbol"] = quant::Json::String("AAA");
  payload["state"] = quant::Json::String("INTENT");
  payload["quantity"] = quant::Json::Integer(1);
  Event bad;
  bad.type = EventType::kPaperIntent;
  bad.payload = Json::ObjectValue(payload).Dump();
  corrupt.Append(&bad, &error);
  PaperBroker strict(config, &corrupt, portfolio);
  Check(!strict.RehydrateFromJournal(&error),
        "incomplete order record fails rehydration closed");
  corrupt.Close();
  journal.Close();
}

Json ValidCandleRow(const std::string& date) {
  return Json::Array({Json::String(date),
                      Json::Number(100.0),
                      Json::Number(103.0),
                      Json::Number(99.0),
                      Json::Number(102.0),
                      Json::Number(1000.0),
                      Json::Number(7.0)});
}

void TestUpstoxQuoteTimestampNormalization() {
  Json::Object item;
  item["last_price"] = Json::Number(100.0);
  item["timestamp"] = Json::String("2026-11-27T10:15:30+05:30");
  item["last_trade_time"] = Json::String("1764219930000");
  Json::Object buy;
  buy["price"] = Json::Number(99.9);
  buy["quantity"] = Json::Number(100.0);
  Json::Object sell;
  sell["price"] = Json::Number(100.1);
  sell["quantity"] = Json::Number(100.0);
  std::vector<Json> buy_levels;
  buy_levels.push_back(Json::ObjectValue(buy));
  std::vector<Json> sell_levels;
  sell_levels.push_back(Json::ObjectValue(sell));
  Json::Object depth;
  depth["buy"] = Json::Array(buy_levels);
  depth["sell"] = Json::Array(sell_levels);
  item["depth"] = Json::ObjectValue(depth);
  const Quote quote =
      NormalizeUpstoxQuote(Json::ObjectValue(item), "AAA", "UPSTOX:AAA");
  Check(quote.provider_timestamp_ms > 0,
        "ISO provider timestamp parsed instead of becoming zero");
  Check(quote.last_trade_timestamp_ms == 1764219930000,
        "last trade millisecond timestamp preserved");
  Check(quote.quality == "ok", "valid timestamp quote accepted");

  Json::Object future = item;
  future["timestamp"] = Json::String("2999-01-01T00:00:00Z");
  const Quote invalid =
      NormalizeUpstoxQuote(Json::ObjectValue(future), "AAA", "UPSTOX:AAA");
  Check(invalid.quality == "invalid_timestamp" &&
            invalid.provider_timestamp_ms == 0,
        "future timestamp quarantined with unknown freshness");

  auto normalized = [&](const Json& value) {
    return NormalizeUpstoxQuote(value, "AAA", "UPSTOX:AAA");
  };
  const int64_t wall_now =
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::system_clock::now().time_since_epoch())
          .count();
  Json::Object missing_update = item;
  missing_update.erase("timestamp");
  Check(normalized(Json::ObjectValue(missing_update)).quality ==
            "invalid_timestamp",
        "missing provider timestamp is explicit");
  Json::Object missing_trade = item;
  missing_trade.erase("last_trade_time");
  Check(normalized(Json::ObjectValue(missing_trade)).quality ==
            "invalid_timestamp",
        "missing trade timestamp is explicit under fail-closed policy");
  Json::Object null_update = item;
  null_update["timestamp"] = Json::Null();
  Check(
      normalized(Json::ObjectValue(null_update)).quality == "invalid_timestamp",
      "null timestamp is rejected");
  Json::Object empty_update = item;
  empty_update["timestamp"] = Json::String("");
  Check(normalized(Json::ObjectValue(empty_update)).quality ==
            "invalid_timestamp",
        "empty timestamp is rejected");
  Json::Object numeric_update = item;
  numeric_update["timestamp"] = Json::Integer(wall_now - 1000);
  Check(normalized(Json::ObjectValue(numeric_update)).quality == "ok",
        "numeric millisecond timestamp accepted");
  Json::Object zulu = item;
  zulu["timestamp"] = Json::String("2026-11-27T04:45:30.123Z");
  Check(normalized(Json::ObjectValue(zulu)).quality == "ok",
        "ISO Z timestamp accepted");
  Json::Object positive_offset = item;
  positive_offset["timestamp"] = Json::String("2026-11-27T10:15:30.123+05:30");
  Check(normalized(Json::ObjectValue(positive_offset)).quality == "ok",
        "positive timezone offset accepted");
  Json::Object negative_offset = item;
  negative_offset["timestamp"] = Json::String("2026-11-26T23:15:30.123-05:00");
  Check(normalized(Json::ObjectValue(negative_offset)).quality == "ok",
        "negative timezone offset accepted");
  Json::Object invalid_day = item;
  invalid_day["timestamp"] = Json::String("2026-02-31T10:15:30Z");
  Check(
      normalized(Json::ObjectValue(invalid_day)).quality == "invalid_timestamp",
      "invalid calendar date rejected");
  Json::Object invalid_offset = item;
  invalid_offset["timestamp"] = Json::String("2026-11-27T10:15:30+99:99");
  Check(normalized(Json::ObjectValue(invalid_offset)).quality ==
            "invalid_timestamp",
        "invalid timezone offset rejected");
  Json::Object excess_fraction = item;
  excess_fraction["timestamp"] =
      Json::String("2026-11-27T10:15:30.123456789+05:30");
  Check(normalized(Json::ObjectValue(excess_fraction)).quality ==
            "invalid_timestamp",
        "excess fractional precision rejected instead of silently truncated");
  Json::Object slight_future = item;
  slight_future["timestamp"] = Json::Integer(wall_now + 60000);
  Check(normalized(Json::ObjectValue(slight_future)).quality == "ok",
        "slightly future timestamp inside tolerance accepted");
  Json::Object outside = item;
  outside["timestamp"] = Json::Integer(wall_now + 600000);
  Check(normalized(Json::ObjectValue(outside)).quality == "invalid_timestamp",
        "timestamp outside future tolerance rejected");
}

void TestIsoTimestampFailClosed() {
  Json::Object item;
  item["last_price"] = Json::Number(100.0);
  item["timestamp"] = Json::String("2026-11-27T04:45:30Z");
  item["last_trade_time"] = Json::String("1795754730000");
  Json::Object buy;
  buy["price"] = Json::Number(99.9);
  buy["quantity"] = Json::Number(100.0);
  Json::Object sell;
  sell["price"] = Json::Number(100.1);
  sell["quantity"] = Json::Number(100.0);
  Json::Object depth;
  depth["buy"] = Json::Array({Json::ObjectValue(buy)});
  depth["sell"] = Json::Array({Json::ObjectValue(sell)});
  item["depth"] = Json::ObjectValue(depth);

  auto normalized = [&](const std::string& timestamp) {
    Json::Object candidate = item;
    candidate["timestamp"] = Json::String(timestamp);
    return NormalizeUpstoxQuote(
        Json::ObjectValue(candidate), "AAA", "UPSTOX:AAA");
  };
  auto expect_rejected = [&](const std::string& timestamp) {
    const Quote quote = normalized(timestamp);
    Check(quote.quality == "invalid_timestamp",
          "malformed timestamp rejected: " + timestamp);
    Check(quote.provider_timestamp_ms == 0 &&
              quote.last_trade_timestamp_ms == 0 &&
              quote.exchange_timestamp_ms == 0,
          "rejected timestamp zeroes market times: " + timestamp);
    Check(ProviderFreshnessUnknown(quote) && TradeFreshnessUnknown(quote),
          "rejected timestamp leaves freshness unknown: " + timestamp);
  };
  auto expect_utc = [&](const std::string& timestamp, int64_t expected_ms) {
    const Quote quote = normalized(timestamp);
    Check(quote.quality == "ok",
          "well-formed timestamp accepted: " + timestamp);
    Check(quote.provider_timestamp_ms == expected_ms,
          "UTC conversion exact: " + timestamp);
  };

  const std::vector<std::string> malformed = {
      "2026-00-10T10:15:30Z",      "2026-13-01T10:15:30Z",
      "2026-xx-01T10:15:30Z",      "2026-11-xxT10:15:30Z",
      "2026-11-27Txx:15:30Z",      "2026-11-27T10:xx:30Z",
      "2026-11-27T10:15:xxZ",      "2026-11-27T10:15:30+05x30",
      "2026-11-27T10:15:30+0530",  "2026-11-27T10:15:30.Z",
      "2026-11-27T10:15:30.1234Z", "2026-02-29T10:15:30Z",
      "2024-02-30T10:15:30Z",      "2026-11-27T10:15:60Z",
      "2026-11-27T24:00:00Z",      "2026-11-27T10:60:00Z",
      "2026-11-27T10:15:30Zjunk",  "2026-11-27t10:15:30Z",
      "2026-11-27T10:15:30",       "1969-12-31T23:59:59Z"};
  for (const std::string& timestamp : malformed)
    expect_rejected(timestamp);

  expect_utc("2026-11-27T04:45:30Z", 1795754730000);
  expect_utc("2026-11-27T10:15:30+05:30", 1795754730000);
  expect_utc("2026-11-26T23:15:30-05:00", 1795752930000);
  expect_utc("2026-11-27T04:45:30.5Z", 1795754730500);
  expect_utc("2026-11-27T04:45:30.12Z", 1795754730120);
  expect_utc("2026-11-27T04:45:30z", 1795754730000);
  expect_utc("2024-02-29T10:15:30Z", 1709201730000);

  const Quote received = normalized("2026-11-27T04:45:30Z");
  const int64_t wall_now =
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::system_clock::now().time_since_epoch())
          .count();
  Check(received.receive_wall_clock_ms > 0 &&
            wall_now - received.receive_wall_clock_ms < 5000 &&
            received.receive_wall_clock_ms - wall_now < 5000,
        "independent wall-clock receipt recorded in UTC milliseconds");
  Check(received.receive_timestamp_ms > 0 &&
            received.receive_timestamp_ms != received.receive_wall_clock_ms,
        "monotonic receipt distinct from wall-clock receipt");
}

void TestQuoteVolumeValidity() {
  Json::Object item;
  item["last_price"] = Json::Number(100.0);
  item["timestamp"] = Json::String("2026-11-27T04:45:30Z");
  item["last_trade_time"] = Json::String("1795754730000");
  Json::Object buy;
  buy["price"] = Json::Number(99.9);
  buy["quantity"] = Json::Number(100.0);
  Json::Object sell;
  sell["price"] = Json::Number(100.1);
  sell["quantity"] = Json::Number(100.0);
  Json::Object depth;
  depth["buy"] = Json::Array({Json::ObjectValue(buy)});
  depth["sell"] = Json::Array({Json::ObjectValue(sell)});
  item["depth"] = Json::ObjectValue(depth);

  auto normalized = [&](bool include, const Json& value) {
    Json::Object candidate = item;
    if (include)
      candidate["volume"] = value;
    else
      candidate.erase("volume");
    return NormalizeUpstoxQuote(
        Json::ObjectValue(candidate), "AAA", "UPSTOX:AAA");
  };
  const Quote missing = normalized(false, Json::Null());
  Check(missing.volume_validity == VolumeValidity::kMissing &&
            missing.volume == 0.0,
        "missing provider volume is explicit, not a genuine zero");
  const Quote string_volume = normalized(true, Json::String("1000"));
  Check(string_volume.volume_validity == VolumeValidity::kInvalid,
        "numeric-string volume rejected");
  const Quote rounded = normalized(true, Json::UInteger(9007199254740993ULL));
  Check(rounded.volume_validity == VolumeValidity::kInvalid &&
            rounded.volume == 0.0,
        "out-of-range provider volume rejected before conversion");
  const Quote valid = normalized(true, Json::Integer(1000));
  Check(
      valid.volume_validity == VolumeValidity::kValid && valid.volume == 1000.0,
      "valid integer volume preserved");
  const Quote boundary = normalized(true, Json::UInteger(9007199254740992ULL));
  Check(boundary.volume_validity == VolumeValidity::kValid &&
            boundary.volume == 9007199254740992.0,
        "exact 2^53 volume boundary preserved");
}

void TestExactIntegerOpenInterest() {
  auto row = [](const Json& oi) {
    return Json::Array({Json::String("2026-01-01"),
                        Json::Number(100.0),
                        Json::Number(103.0),
                        Json::Number(99.0),
                        Json::Number(102.0),
                        Json::Number(1000.0),
                        oi});
  };
  auto converted = [&](const Json& oi) {
    return BuildHistoryCsv(Json::Array({row(oi)}), "AAA");
  };
  const std::pair<uint64_t, const char*> exact[] = {
      {9007199254740991ULL, "9007199254740991"},
      {9007199254740992ULL, "9007199254740992"},
      {9007199254740993ULL, "9007199254740993"},
      {9007199254740994ULL, "9007199254740994"},
      {static_cast<uint64_t>(std::numeric_limits<int64_t>::max()),
       "9223372036854775807"},
  };
  for (const auto& item : exact) {
    const HistoryParseResult result = converted(Json::UInteger(item.first));
    Check(result.errors.empty(),
          std::string("exact integer accepted: ") + item.second);
    Check(result.csv.find(std::string("1000,") + item.second + "\n") !=
              std::string::npos,
          std::string("exact integer preserved: ") + item.second);
  }
  const HistoryParseResult overflow =
      converted(Json::UInteger(9223372036854775808ULL));
  Check(!overflow.errors.empty(),
        "unsigned open interest above INT64_MAX rejected");
  const HistoryParseResult sentinel = converted(Json::Integer(-1));
  Check(sentinel.errors.empty() &&
            sentinel.csv.find("1000,-1\n") != std::string::npos,
        "signed unavailable sentinel preserved");
}

void TestProviderHistoryValidation() {
  std::string error;
  Json valid =
      Json::Array({ValidCandleRow("2026-01-01"), ValidCandleRow("2026-01-02")});
  HistoryParseResult result = BuildHistoryCsv(valid, "AAA");
  Check(result.errors.empty() && result.accepted == 2,
        "valid provider candles accepted");
  Check(result.csv.find("2026-01-01,100") != std::string::npos,
        "valid calendar normalized to CSV");

  HistoryParseResult width =
      BuildHistoryCsv(Json::Array({Json::Array({Json::String("2026-01-01"),
                                                Json::Number(100.0),
                                                Json::Number(103.0),
                                                Json::Number(99.0),
                                                Json::Number(102.0),
                                                Json::Number(1000.0),
                                                Json::Number(7.0),
                                                Json::Number(8.0)})}),
                      "AAA");
  Check(!width.errors.empty() && width.accepted == 0,
        "unexpected eighth field rejected");

  Check(
      result.csv.find("2026-01-01,100,103,99,102,1000,7") != std::string::npos,
      "open interest is preserved in canonical output");
  const HistoryParseResult negative_oi =
      BuildHistoryCsv(Json::Array({Json::Array({Json::String("2026-01-01"),
                                                Json::Number(100.0),
                                                Json::Number(103.0),
                                                Json::Number(99.0),
                                                Json::Number(102.0),
                                                Json::Number(1000.0),
                                                Json::Number(-2.0)})}),
                      "AAA");
  Check(!negative_oi.errors.empty(), "negative open interest rejected");
  const HistoryParseResult string_oi =
      BuildHistoryCsv(Json::Array({Json::Array({Json::String("2026-01-01"),
                                                Json::Number(100.0),
                                                Json::Number(103.0),
                                                Json::Number(99.0),
                                                Json::Number(102.0),
                                                Json::Number(1000.0),
                                                Json::String("7")})}),
                      "AAA");
  Check(!string_oi.errors.empty(), "non-numeric open interest rejected");

  auto with_oi = [](double oi) {
    return Json::Array({Json::Array({Json::String("2026-01-01"),
                                     Json::Number(100.0),
                                     Json::Number(103.0),
                                     Json::Number(99.0),
                                     Json::Number(102.0),
                                     Json::Number(1000.0),
                                     Json::Number(oi)})});
  };
  const HistoryParseResult zero_oi = BuildHistoryCsv(with_oi(0.0), "AAA");
  Check(zero_oi.errors.empty() &&
            zero_oi.csv.find("2026-01-01,100,103,99,102,1000,0\n") !=
                std::string::npos,
        "genuine zero open interest distinct from unavailable sentinel");
  const HistoryParseResult sentinel_oi = BuildHistoryCsv(with_oi(-1.0), "AAA");
  Check(sentinel_oi.errors.empty() &&
            sentinel_oi.csv.find("2026-01-01,100,103,99,102,1000,-1\n") !=
                std::string::npos,
        "unavailable open interest sentinel preserved");
  const HistoryParseResult fractional_oi = BuildHistoryCsv(with_oi(1.5), "AAA");
  Check(!fractional_oi.errors.empty(), "fractional open interest rejected");
  const HistoryParseResult huge_oi = BuildHistoryCsv(with_oi(1.0e300), "AAA");
  Check(!huge_oi.errors.empty(), "out-of-range open interest rejected");
  const HistoryParseResult boundary_oi =
      BuildHistoryCsv(with_oi(9223372036854775808.0), "AAA");
  Check(!boundary_oi.errors.empty(),
        "open interest at 2^63 rejected before integer conversion");
  Json near_max_row = Json::Array({Json::String("2026-01-01"),
                                   Json::Number(100.0),
                                   Json::Number(103.0),
                                   Json::Number(99.0),
                                   Json::Number(102.0),
                                   Json::Number(1000.0),
                                   Json::UInteger(9223372036854774784ULL)});
  const HistoryParseResult near_max_oi =
      BuildHistoryCsv(Json::Array({near_max_row}), "AAA");
  Check(near_max_oi.errors.empty() &&
            near_max_oi.csv.find("9223372036854774784") != std::string::npos,
        "largest exactly representable int64 open interest preserved");
  std::vector<Candle> bounded_candles;
  Check(!ReadCsvText("date,open,high,low,close,volume,open_interest\n"
                     "2026-01-01,100,103,99,102,1000,9223372036854775808\n",
                     &bounded_candles,
                     &error,
                     "v3"),
        "canonical v3 reader rejects out-of-range open interest");
  auto with_volume = [](const Json& volume) {
    return Json::Array({Json::String("2026-01-01"),
                        Json::Number(100.0),
                        Json::Number(103.0),
                        Json::Number(99.0),
                        Json::Number(102.0),
                        volume,
                        Json::Number(7.0)});
  };
  auto convert_volume = [&](const Json& volume) {
    return BuildHistoryCsv(Json::Array({with_volume(volume)}), "AAA");
  };
  auto reject_volume = [&](const Json& volume, const std::string& label) {
    const HistoryParseResult result = convert_volume(volume);
    bool reason = false;
    for (const std::string& issue : result.errors)
      reason = reason || issue.find("invalid volume") != std::string::npos;
    Check(!result.errors.empty() && reason, label);
  };
  const std::pair<uint64_t, const char*> good_volumes[] = {
      {0, "0"},
      {1, "1"},
      {9007199254740991ULL, "9007199254740991"},
      {9007199254740992ULL, "9007199254740992"},
  };
  for (const auto& item : good_volumes) {
    const HistoryParseResult result =
        convert_volume(Json::UInteger(item.first));
    Check(result.errors.empty() &&
              result.csv.find(std::string(",") + item.second + ",7\n") !=
                  std::string::npos,
          std::string("exact volume preserved: ") + item.second);
  }
  reject_volume(Json::Number(1000.5), "fractional volume rejected");
  reject_volume(Json::String("1000"), "numeric-string volume rejected");
  reject_volume(Json::Integer(-1), "negative volume rejected");
  reject_volume(Json::UInteger(9007199254740993ULL),
                "volume at 2^53+1 rejected");
  reject_volume(Json::UInteger(9007199254740994ULL),
                "volume at 2^53+2 rejected");
  reject_volume(Json::Integer(std::numeric_limits<int64_t>::max()),
                "volume at INT64_MAX rejected");
  reject_volume(Json::UInteger(9223372036854775808ULL),
                "volume at 2^63 rejected");
  Check(!ReadCsvText("date,open,high,low,close,volume\n"
                     "2026-01-01,100,103,99,102,1000.5\n",
                     &bounded_candles,
                     &error,
                     "v2"),
        "canonical v2 reader rejects fractional volume");
  Check(!ReadCsvText("date,open,high,low,close,volume\n"
                     "2026-01-01,100,103,99,102,9007199254740993\n",
                     &bounded_candles,
                     &error,
                     "v2"),
        "canonical v2 reader rejects rounded large volume");
  Check(ReadCsvText("date,open,high,low,close,volume\n"
                    "2026-01-01,100,103,99,102,9007199254740992\n",
                    &bounded_candles,
                    &error,
                    "v2") &&
            bounded_candles[0].volume == 9007199254740992.0,
        "canonical v2 reader preserves exact boundary volume");
  for (const char* value : {"0001", "01", "+1", "-0"}) {
    const std::string csv = std::string(
                                "date,open,high,low,close,volume\n"
                                "2026-01-01,100,103,99,102,") +
                            value + "\n";
    Check(
        !ReadCsvText(csv, &bounded_candles, &error, "v2"),
        std::string("canonical reader rejects non-canonical volume: ") + value);
  }

  HistoryParseResult reversed = BuildHistoryCsv(
      Json::Array({ValidCandleRow("2026-01-02"), ValidCandleRow("2026-01-01")}),
      "AAA");
  Check(reversed.errors.empty() && reversed.accepted == 2 &&
            reversed.csv.find("2026-01-01,100") <
                reversed.csv.find("2026-01-02,100"),
        "newest-first provider history normalized to ascending sessions");

  HistoryParseResult missing =
      BuildHistoryCsv(Json::Array({Json::Array({Json::String("2026-01-01"),
                                                Json::Number(100.0),
                                                Json::Number(103.0),
                                                Json::Number(99.0),
                                                Json::Number(102.0)})}),
                      "AAA");
  Check(!missing.errors.empty(), "short provider row rejected");

  HistoryParseResult non_numeric =
      BuildHistoryCsv(Json::Array({Json::Array({Json::String("2026-01-01"),
                                                Json::Number(100.0),
                                                Json::Number(103.0),
                                                Json::Number(99.0),
                                                Json::String("invalid"),
                                                Json::Number(1000.0)})}),
                      "AAA");
  Check(!non_numeric.errors.empty(), "non-numeric price rejected");

  HistoryParseResult impossible =
      BuildHistoryCsv(Json::Array({ValidCandleRow("2026-02-31")}), "AAA");
  Check(!impossible.errors.empty(), "impossible provider date rejected");

  HistoryParseResult duplicate = BuildHistoryCsv(
      Json::Array({ValidCandleRow("2026-01-01"), ValidCandleRow("2026-01-01")}),
      "AAA");
  Check(!duplicate.errors.empty(), "duplicate provider date rejected");

  Json zero_close = Json::Array({Json::String("2026-01-01"),
                                 Json::Number(100.0),
                                 Json::Number(103.0),
                                 Json::Number(99.0),
                                 Json::Number(0.0),
                                 Json::Number(1000.0)});
  HistoryParseResult zero = BuildHistoryCsv(Json::Array({zero_close}), "AAA");
  Check(!zero.errors.empty(), "zero close never coerced to valid data");
}

void TestInstrumentReferenceModel() {
  ReferenceInstrument equity;
  equity.permanent_id = "PERM-INE001A01DD1";
  equity.venue = "NSE";
  equity.isin = "INE001A01DD1";
  equity.currency = "INR";
  equity.price_scale = 2;
  equity.quantity_scale = 0;
  equity.tick_size_minor = 5;
  equity.lot_size = 1;
  equity.contract_multiplier = 1;
  equity.calendar_id = "NSE-CALENDAR-v1";
  equity.session_model = "NSE-CASH-v1";
  equity.settlement_model = "T_PLUS_1";
  equity.margin_model = "CASH_FULL";
  equity.fee_schedule_id = "ZERODHA-EQ-2026-11-25-v1";
  equity.effective_from_ms = 1;
  std::string error;
  Check(ValidateReferenceInstrument(equity, &error), "reference equity valid");
  Check(VenueConformanceSupported(
            "NSE", AssetClass::kCashEquity, "NSE-CALENDAR-v1"),
        "NSE cash equity conformance available");
  Check(!VenueConformanceSupported(
            "NSE", AssetClass::kDerivative, "NSE-CALENDAR-v1"),
        "derivative conformance not claimed");
  Check(!VenueConformanceSupported(
            "BSE", AssetClass::kCashEquity, "NSE-CALENDAR-v1"),
        "BSE conformance not claimed");
  ReferenceInstrument bad = equity;
  bad.price_scale = -1;
  Check(!ValidateReferenceInstrument(bad, &error), "negative scale rejected");
  bad = equity;
  bad.tick_size_minor = 0;
  Check(!ValidateReferenceInstrument(bad, &error), "zero tick rejected");
  bad = equity;
  bad.currency = "RUPEE";
  Check(!ValidateReferenceInstrument(bad, &error), "invalid currency rejected");
  bad = equity;
  bad.permanent_id.clear();
  Check(!ValidateReferenceInstrument(bad, &error),
        "missing permanent identity rejected");
}

DatasetExpectations TestDatasetExpectations(
    const std::vector<std::string>& symbols,
    const std::vector<std::string>& sessions,
    int64_t min_rows = 1) {
  DatasetExpectations expected;
  expected.snapshot_id = "SNAP-UNIT-TEST";
  expected.calendar_id = "NSE_CASH_DAILY_OBSERVED";
  expected.calendar_verified = true;
  expected.generated_at_ms = 1769000000000;
  expected.provenance = "UNIT_TEST_FIXTURE";
  expected.symbols = symbols;
  expected.sessions = sessions;
  expected.first_date = sessions.front();
  expected.last_date = sessions.back();
  expected.min_rows = min_rows;
  for (const std::string& symbol : symbols) {
    expected.instrument_ids[symbol] = "ID-" + symbol;
    expected.storage_keys[symbol] =
        DatasetStorageKey(expected.instrument_ids[symbol]);
  }
  return expected;
}

void TestDatasetManifestContract() {
  const std::string dir = TempPath("dataset_manifest_v2");
  std::filesystem::remove_all(dir);
  const std::string csv =
      "date,open,high,low,close,volume\n"
      "2026-01-01,100,103,99,102,1000\n"
      "2026-01-02,102,105,101,104,1200\n";
  std::filesystem::create_directories(dir);
  const DatasetExpectations expected =
      TestDatasetExpectations({"AAA"}, {"2026-01-01", "2026-01-02"});
  std::ofstream(dir + "/" + expected.storage_keys.at("AAA") + ".csv") << csv;
  std::string error;
  Check(VerifyDataset(dir, &error).status == DatasetStatus::kBlocked,
        "dataset without authoritative expectations is blocked");
  Check(!error.empty(), "blocked dataset carries an explicit reason");
  Check(!VerifyDataset(dir, &expected, &error).errors.empty(),
        "missing manifest is blocked");
  Check(WriteDatasetManifest(dir, expected, &error),
        "complete v2 manifest published");
  DatasetVerification result = VerifyDataset(dir, &expected, &error);
  Check(result.status == DatasetStatus::kComplete,
        "complete v2 manifest verified");
  Check(result.file_digests.at("AAA") == Sha256Hex(csv),
        "manifest uses the SHA-256 digest algorithm");

  // Calendar authority is checked before digests and row counts. An observed
  // session list can never be promoted to a verified exchange calendar.
  {
    std::ifstream input(dir + "/contract.json");
    const std::string contract((std::istreambuf_iterator<char>(input)),
                               std::istreambuf_iterator<char>());
    const std::string calendar_field =
        "\"calendar_id\":\"NSE_CASH_DAILY_OBSERVED\"";
    const size_t at = contract.find(calendar_field);
    Check(at != std::string::npos &&
              contract.find("\"calendar_verified\"") == std::string::npos,
          "verified v2 contract preserves the frozen cross-language grammar");
    std::string altered = contract;
    altered.insert(at + calendar_field.size(), ",\"calendar_verified\":false");
    std::ofstream(dir + "/contract.json") << altered;
    const DatasetVerification unverified =
        VerifyDataset(dir, &expected, &error);
    Check(unverified.status == DatasetStatus::kBlocked &&
              !unverified.errors.empty() &&
              unverified.errors.front().find("calendar") != std::string::npos,
          "unverified calendar fails closed with a precise reason");
    Check(!unverified.calendar_verified,
          "verification reports the unverified calendar disposition");
    std::ofstream(dir + "/contract.json") << contract;
  }
  {
    std::ifstream input(dir + "/contract.json");
    const std::string contract((std::istreambuf_iterator<char>(input)),
                               std::istreambuf_iterator<char>());
    const size_t at =
        contract.find("\"calendar_id\":\"NSE_CASH_DAILY_OBSERVED\"");
    std::string sentinel = contract;
    sentinel.replace(
        at,
        std::string("\"calendar_id\":\"NSE_CASH_DAILY_OBSERVED\"").size(),
        std::string("\"calendar_id\":\"") + kUnverifiedCalendarId + "\"");
    std::ofstream(dir + "/contract.json") << sentinel;
    Check(VerifyDataset(dir, &expected, &error).status ==
                  DatasetStatus::kBlocked &&
              error.find("calendar") != std::string::npos,
          "UNVERIFIED_OBSERVED sentinel calendar fails closed");
    std::ofstream(dir + "/contract.json") << contract;
  }
  DatasetExpectations disagreeing = expected;
  disagreeing.calendar_verified = false;
  Check(VerifyDataset(dir, &disagreeing, &error).status ==
                DatasetStatus::kBlocked &&
            error.find("calendar") != std::string::npos,
        "authoritative expectation must agree on calendar verification");
  Check(
      VerifyDataset(dir, &expected, &error).status == DatasetStatus::kComplete,
      "verified dataset still verifies after negative cases");

  std::ofstream(dir + "/" + expected.storage_keys.at("AAA") + ".csv")
      << "date,open,high,low,close,volume\n";
  result = VerifyDataset(dir, &expected, &error);
  Check(result.status == DatasetStatus::kFailed && !result.errors.empty(),
        "zero-row dataset is rejected");
  std::ofstream(dir + "/" + expected.storage_keys.at("AAA") + ".csv") << csv;

  DatasetExpectations omitted = expected;
  omitted.sessions = {"2026-01-01"};
  omitted.first_date = omitted.last_date = "2026-01-01";
  Check(VerifyDataset(dir, &omitted, &error).status == DatasetStatus::kBlocked,
        "omitted required session is blocked");
  DatasetExpectations extra = expected;
  extra.symbols = {"AAA", "BBB"};
  extra.instrument_ids["BBB"] = "ID-BBB";
  extra.storage_keys["BBB"] = DatasetStorageKey(extra.instrument_ids["BBB"]);
  Check(VerifyDataset(dir, &extra, &error).status == DatasetStatus::kBlocked,
        "omitted required instrument is blocked");
  DatasetExpectations stale = expected;
  stale.generated_at_ms += 1;
  Check(VerifyDataset(dir, &stale, &error).status == DatasetStatus::kBlocked,
        "stale generation is blocked");

  std::ofstream(dir + "/" + extra.storage_keys.at("BBB") + ".csv") << csv;
  Check(WriteDatasetManifest(dir, extra, &error),
        "two-symbol snapshot published");
  std::filesystem::remove(dir + "/" + extra.storage_keys.at("BBB") + ".csv");
  result = VerifyDataset(dir, &extra, &error);
  Check(result.status == DatasetStatus::kPartial,
        "missing required series is PARTIAL, never COMPLETE");
  Check(VerifyDataset(dir, &expected, &error).status == DatasetStatus::kBlocked,
        "unexpected additional instrument is blocked");

  std::ofstream(dir + "/" + extra.storage_keys.at("BBB") + ".csv") << csv;
  std::ifstream manifest_input(dir + "/manifest.json");
  std::string manifest((std::istreambuf_iterator<char>(manifest_input)),
                       std::istreambuf_iterator<char>());
  const size_t rows_at = manifest.find("\"rows\":");
  manifest.replace(rows_at, 9, "\"rows\":99");
  std::ofstream(dir + "/manifest.json") << manifest;
  Check(VerifyDataset(dir, &extra, &error).status == DatasetStatus::kBlocked,
        "malformed manifest type is blocked");
  std::filesystem::remove_all(dir);
}

void TestAtomicHistoryGenerations() {
  const std::string root = TempPath("atomic_history_generations");
  std::filesystem::remove_all(root);
  std::filesystem::create_directories(root);
  std::string error;
  Check(ActiveHistoryDirectory(root) == root,
        "directory without CURRENT uses explicit legacy compatibility");
  const std::string csv =
      "date,open,high,low,close,volume\n"
      "2026-01-01,100,103,99,102,1000\n"
      "2026-01-02,102,105,101,104,1200\n";
  auto publish = [&](const std::string& name, int64_t snapshot) {
    DatasetExpectations expected =
        TestDatasetExpectations({"AAA"}, {"2026-01-01", "2026-01-02"});
    expected.snapshot_id = std::to_string(snapshot);
    const std::string generation = root + "/.generations/" + name;
    std::filesystem::create_directories(generation);
    std::ofstream(generation + "/" + expected.storage_keys.at("AAA") + ".csv")
        << csv;
    Check(WriteDatasetManifest(generation, expected, &error),
          "generation manifest publishes: " + name);
    const std::string manifest = ReadBinaryFile(generation + "/manifest.json");
    Json::Object current;
    current["schema_version"] = Json::UInteger(1);
    current["generation"] = Json::String(name);
    current["manifest_sha256"] = Json::String(Sha256Hex(manifest));
    Check(PublishHistoryFile(
              root + "/CURRENT", Json::ObjectValue(current).Dump(), &error),
          "CURRENT publishes atomically: " + name);
    return expected;
  };
  const DatasetExpectations first = publish("generation-a", 1);
  Check(ActiveHistoryDirectory(root) == root + "/.generations/generation-a",
        "first generation becomes active");
  Check(VerifyDataset(root, &first, &error).status == DatasetStatus::kComplete,
        "first active generation verifies through root");
  const DatasetExpectations second = publish("generation-b", 2);
  Check(ActiveHistoryDirectory(root) == root + "/.generations/generation-b",
        "second generation swaps atomically");
  Check(VerifyDataset(root, &second, &error).status == DatasetStatus::kComplete,
        "second active generation verifies without mixed files");
  Check(VerifyDataset(root, &first, &error).status == DatasetStatus::kBlocked,
        "stale generation expectations cannot validate the new generation");
  Check(VerifyDataset(root + "/.generations/generation-a", &first, &error)
                .status == DatasetStatus::kComplete,
        "prior immutable generation remains independently verifiable");
  std::string pointer = ReadBinaryFile(root + "/CURRENT");
  pointer[pointer.find("manifest_sha256") + 20] = '0';
  WriteBinaryFile(root + "/CURRENT", pointer);
  Check(ActiveHistoryDirectory(root).empty(),
        "tampered CURRENT does not fall back to legacy or older generation");
  Check(VerifyDataset(root, &second, &error).status == DatasetStatus::kBlocked,
        "tampered CURRENT blocks dataset consumers");
}

void TestEventRuntimeOrdering() {
  EventRuntime runtime(8, QueuePolicy::kReject);
  std::string error;
  Check(runtime.Submit(MakeEnvelope("S1", "AAA", 10, 100), &error),
        "higher queued sequence accepted");
  Check(!runtime.Submit(MakeEnvelope("S2", "AAA", 9, 101), &error),
        "lower queued sequence rejected before enqueue");
  Check(runtime.accepted_sequences().at("AAA") == 10,
        "accepted watermark reserved at enqueue");
  Check(runtime.ProcessOne(&error), "queued event commits");
  Check(runtime.sequences().at("AAA") == 10,
        "committed watermark never regresses");
  Check(runtime.Submit(MakeEnvelope("S3", "BBB", 10, 200), &error),
        "same source sequence on another partition accepted");
  Check(runtime.Submit(MakeEnvelope("S4", "AAA", 12, 102), &error),
        "gap accepted into queue");
  Check(runtime.Abort("S4"), "queued event aborted");
  Check(runtime.accepted_sequences().at("AAA") == 10,
        "abort releases sequence reservation");
  Check(runtime.Submit(MakeEnvelope("S5", "AAA", 11, 103), &error),
        "sequence reusable after abort");
}

void TestPublicationFilesystemBoundary() {
  const std::string path = TempPath("publish_boundary.csv");
  const std::string journal_path = TempPath("publish_boundary.jnl");
  std::remove(path.c_str());
  std::remove(journal_path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(journal_path, &error), "boundary journal opens");
  Check(!PublishUniverse(path,
                         "x\n",
                         &journal,
                         "../escape",
                         PublicationFailurePoint::kNone,
                         &error),
        "transaction id with traversal is rejected");
  Check(
      !PublishUniverse(
          path, "x\n", &journal, "A/B", PublicationFailurePoint::kNone, &error),
      "transaction id with separator is rejected");
  Check(
      !PublishUniverse(
          path, "x\n", &journal, "A.B", PublicationFailurePoint::kNone, &error),
      "transaction id with dot segment is rejected");

  const std::string staging = StagingPath(path, "TX-SYM");
  std::filesystem::remove(staging);
  const std::string target = TempPath("publish_symlink_target");
  std::ofstream(target) << "attacker\n";
  std::filesystem::create_symlink(target, staging);
  Check(!PublishUniverse(path,
                         "safe\n",
                         &journal,
                         "TX-SYM",
                         PublicationFailurePoint::kNone,
                         &error),
        "symlink staging replacement is rejected");
  Check(std::filesystem::is_symlink(staging),
        "attacker symlink is left untouched");
  std::filesystem::remove(staging);
  Check(PublishUniverse(path,
                        "safe\n",
                        &journal,
                        "TX-SYM",
                        PublicationFailurePoint::kNone,
                        &error),
        "valid transaction publishes after symlink removal");

  const std::string external = TempPath("publish_external_content");
  std::ofstream(external) << "safe\n";
  const std::string recover_path = TempPath("publish_recover.csv");
  const std::string recover_journal_path = TempPath("publish_recover.jnl");
  std::remove(recover_path.c_str());
  std::remove(recover_journal_path.c_str());
  Journal recover_journal;
  Check(recover_journal.Open(recover_journal_path, &error),
        "recovery journal opens");
  {
    Json::Object payload;
    payload["action"] = quant::Json::String("UNIVERSE_PUBLISH");
    payload["transaction_id"] = quant::Json::String("TX-REC");
    payload["content_digest"] = quant::Json::String(Sha256Hex("safe\n"));
    payload["schema_version"] = quant::Json::UInteger(1);
    payload["records"] = quant::Json::UInteger(5);
    Event event;
    event.type = EventType::kHeartbeat;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    Check(recover_journal.Append(&event, &error), "pending publish recorded");
  }
  const std::string recover_staging = StagingPath(recover_path, "TX-REC");
  std::filesystem::create_symlink(external, recover_staging);
  Check(!RecoverUniversePublication(
            recover_path, &recover_journal, nullptr, &error),
        "staged symlink is rejected during recovery");
  Check(std::filesystem::is_symlink(recover_staging),
        "staged symlink is left intact");
  std::filesystem::remove(recover_staging);
  std::ofstream(recover_staging) << "safe\n";
  Check(!RecoverUniversePublication(
            recover_path,
            &recover_journal,
            nullptr,
            &error,
            PublicationFailurePoint::kAfterRecoveryVerificationBeforeRename),
        "recovery fault before rename is explicit");
  Check(RecoverUniversePublication(
            recover_path, &recover_journal, nullptr, &error),
        "recovery completes after fault is cleared");
  std::ifstream recovered(recover_path);
  std::string recovered_content((std::istreambuf_iterator<char>(recovered)),
                                std::istreambuf_iterator<char>());
  Check(recovered_content == "safe\n", "recovered content exact");
  journal.Close();
  recover_journal.Close();
}

void TestHistoryPublicationFilesystem() {
  const std::string directory = TempPath("history_publication_boundary");
  std::filesystem::remove_all(directory);
  std::filesystem::create_directories(directory);
  const std::string path = directory + "/history.csv";
  const std::string legacy_staging = path + ".staging";
  const std::string external = directory + "/external.txt";
  const std::string unrelated = directory + "/unrelated.bin";
  WriteBinaryFile(external, "external-unchanged");
  WriteBinaryFile(unrelated, "unrelated-unchanged");
  std::string error;

  std::filesystem::create_symlink(external, legacy_staging);
  Check(PublishHistoryFile(path, "symlink-safe\n", &error),
        "legacy staging symlink does not block unique history staging");
  Check(std::filesystem::is_symlink(legacy_staging) &&
            ReadBinaryFile(external) == "external-unchanged" &&
            ReadBinaryFile(path) == "symlink-safe\n",
        "history publication never follows or removes a staging symlink");
  std::filesystem::remove(legacy_staging);

  Check(mkfifo(legacy_staging.c_str(), 0600) == 0,
        "legacy staging FIFO fixture created");
  Check(PublishHistoryFile(path, "fifo-safe\n", &error),
        "legacy staging FIFO cannot block or consume history payload");
  struct stat fifo_metadata{};
  Check(lstat(legacy_staging.c_str(), &fifo_metadata) == 0 &&
            S_ISFIFO(fifo_metadata.st_mode) &&
            ReadBinaryFile(path) == "fifo-safe\n",
        "legacy staging FIFO remains untouched after publication");

  std::filesystem::remove(path);
  std::filesystem::create_symlink(external, path);
  Check(PublishHistoryFile(path, "final-safe\n", &error),
        "final symlink is atomically replaced rather than followed");
  Check(!std::filesystem::is_symlink(path) &&
            ReadBinaryFile(path) == "final-safe\n" &&
            ReadBinaryFile(external) == "external-unchanged",
        "final symlink target remains unchanged");

  const std::string payload_a = "publisher-a\n" + std::string(262144, 'A');
  const std::string payload_b = "publisher-b\n" + std::string(262144, 'B');
  std::atomic<bool> start{false};
  bool published_a = false;
  bool published_b = false;
  std::string error_a;
  std::string error_b;
  std::thread first([&]() {
    while (!start.load())
      std::this_thread::yield();
    published_a = PublishHistoryFile(path, payload_a, &error_a);
  });
  std::thread second([&]() {
    while (!start.load())
      std::this_thread::yield();
    published_b = PublishHistoryFile(path, payload_b, &error_b);
  });
  start.store(true);
  first.join();
  second.join();
  Check(published_a && published_b,
        "concurrent history publishers serialize without shared-file failure");
  const std::string winner = ReadBinaryFile(path);
  Check(winner == payload_a || winner == payload_b,
        "exactly one complete concurrent history payload wins");
  size_t leftover_staging = 0;
  for (const auto& entry : std::filesystem::directory_iterator(directory)) {
    const std::string name = entry.path().filename().string();
    if (name.find("history.csv.staging.") == 0)
      ++leftover_staging;
  }
  Check(leftover_staging == 0,
        "serialized publication cleans every unique staging file");
  Check(lstat(legacy_staging.c_str(), &fifo_metadata) == 0 &&
            S_ISFIFO(fifo_metadata.st_mode) &&
            ReadBinaryFile(unrelated) == "unrelated-unchanged" &&
            ReadBinaryFile(external) == "external-unchanged",
        "concurrent publication leaves unrelated filesystem objects unchanged");
  std::filesystem::remove_all(directory);
}

void TestHistoryRequestAndRawBoundaries() {
  std::tm fixed_tm{};
  fixed_tm.tm_year = 126;
  fixed_tm.tm_mon = 10;
  fixed_tm.tm_mday = 29;
  const int64_t fixed_now_ms =
      static_cast<int64_t>(timegm(&fixed_tm)) * 1000;  // 2026-11-29 UTC.
  const auto one = HistoryRequestBatches(fixed_now_ms, 1);
  Check(one.size() == 1 && one.front().first == "2026-11-29" &&
            one.front().second == "2026-11-29",
        "one configured history day is one inclusive fixed-clock batch");
  const auto full = HistoryRequestBatches(fixed_now_ms, 365);
  Check(full.size() == 1 && full.front().first == "2025-11-30" &&
            full.front().second == "2026-11-29",
        "365 configured history days exactly fill the provider batch limit");
  const auto split = HistoryRequestBatches(fixed_now_ms, 366);
  Check(split.size() == 2 && split[0].first == "2025-11-29" &&
            split[0].second == "2026-11-28" && split[1].first == "2026-11-29" &&
            split[1].second == "2026-11-29",
        "366 days split into non-overlapping 365+1 provider batches");
  const auto leap_window = HistoryRequestBatches(fixed_now_ms, 730);
  Check(leap_window.size() == 2 && leap_window[0].first == "2024-11-30" &&
            leap_window[0].second == "2025-11-29" &&
            leap_window[1].first == "2025-11-30" &&
            leap_window[1].second == "2026-11-29",
        "fixed-clock batching honors configured multi-year lookback exactly");
  Check(HistoryRequestUrl(
            "NSE_EQ|INE002A01018", split[0].second, split[0].first) ==
            "https://api.upstox.com/v3/historical-candle/"
            "NSE_EQ%7CINE002A01018/days/1/2026-11-28/2025-11-29",
        "fixed-clock provider batch URL binds exact from/to dates");
  Check(HistoryRequestBatches(fixed_now_ms, 0).empty() &&
            HistoryRequestBatches(fixed_now_ms, 365001).empty(),
        "invalid or unbounded history windows fail closed");

  const std::string directory = TempPath("history_raw_boundary");
  std::filesystem::remove_all(directory);
  const std::string raw_directory = directory + "/raw";
  std::filesystem::create_directories(raw_directory);
  for (const std::string& symbol :
       {"../../escape", "/tmp/absolute", "A/B", "A\\B", "..", "NIFTY 50"}) {
    const std::string raw =
        HistoryRawResponsePath(raw_directory, symbol, "payload");
    const std::string prefix = raw_directory + "/";
    Check(raw.find(prefix) == 0 &&
              raw.substr(prefix.size()).find_first_of("/\\") ==
                  std::string::npos &&
              std::filesystem::path(raw).parent_path() ==
                  std::filesystem::path(raw_directory),
          "provider symbol cannot escape raw directory: " + symbol);
  }
  const std::string raw_path =
      HistoryRawResponsePath(raw_directory, "../../escape", "safe-payload");
  const std::string external = directory + "/external";
  WriteBinaryFile(external, "unchanged");
  std::filesystem::create_symlink(external, raw_path);
  std::string error;
  Check(PublishHistoryFile(raw_path, "safe-payload", &error) &&
            !std::filesystem::is_symlink(raw_path) &&
            ReadBinaryFile(raw_path) == "safe-payload" &&
            ReadBinaryFile(external) == "unchanged",
        "raw-response symlink is replaced without following its target");
  std::filesystem::remove(raw_path);
  Check(mkfifo(raw_path.c_str(), 0600) == 0,
        "raw-response FIFO fixture created");
  Check(PublishHistoryFile(raw_path, "safe-payload", &error) &&
            ReadBinaryFile(raw_path) == "safe-payload" &&
            ReadBinaryFile(external) == "unchanged",
        "raw-response FIFO cannot redirect or block publication");
  std::filesystem::remove_all(directory);
}

void TestUniverseTransactionConsistency() {
  const std::string path = TempPath("universe_tx.csv");
  const std::string journal_path = TempPath("universe_tx.jnl");
  std::remove(path.c_str());
  std::remove(journal_path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(journal_path, &error), "transaction journal opens");
  auto audit = [&](const char* action,
                   const std::string& id,
                   const std::string& digest,
                   size_t size) {
    Json::Object payload;
    payload["action"] = quant::Json::String(action);
    payload["transaction_id"] = quant::Json::String(id);
    payload["content_digest"] = quant::Json::String(digest);
    payload["schema_version"] = quant::Json::UInteger(1);
    payload["records"] = quant::Json::UInteger(static_cast<uint64_t>(size));
    Event event;
    event.type = EventType::kHeartbeat;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return journal.Append(&event, &error);
  };
  const std::string digest = Sha256Hex("content\n");
  Check(audit("UNIVERSE_PUBLISH", "TX-DUP", digest, 8), "publish recorded");
  Check(audit("UNIVERSE_PUBLISH", "TX-DUP", digest, 8),
        "identical retry recorded");
  std::ofstream(path) << "content\n";
  Check(!RecoverUniversePublication(path, &journal, nullptr, &error),
        "duplicate publish-begin records are rejected");
  Check(std::string(error).find("duplicate publish-begin") != std::string::npos,
        "duplicate publish-begin failure is explicit");

  journal.Close();
  const std::string mismatch_journal_path =
      TempPath("universe_tx_mismatch.jnl");
  std::remove(mismatch_journal_path.c_str());
  Journal mismatch_journal;
  Check(mismatch_journal.Open(mismatch_journal_path, &error),
        "mismatch journal opens");
  auto append_audit = [&](const char* action,
                          const std::string& id,
                          const std::string& value,
                          size_t size) {
    Json::Object payload;
    payload["action"] = quant::Json::String(action);
    payload["transaction_id"] = quant::Json::String(id);
    payload["content_digest"] = quant::Json::String(value);
    payload["schema_version"] = quant::Json::UInteger(1);
    payload["records"] = quant::Json::UInteger(static_cast<uint64_t>(size));
    Event event;
    event.type = EventType::kHeartbeat;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return mismatch_journal.Append(&event, &error);
  };
  Check(append_audit("UNIVERSE_PUBLISH", "TX-BAD", digest, 8),
        "mismatch fixture publish");
  Check(append_audit("UNIVERSE_PUBLISH_COMMIT", "TX-BAD", "wrong", 8),
        "mismatched commit recorded");
  Check(!RecoverUniversePublication(path, &mismatch_journal, nullptr, &error),
        "mismatched commit digest fails recovery");
  Check(std::string(error).find("commit") != std::string::npos ||
            std::string(error).find("mismatch") != std::string::npos,
        "mismatch failure is explicit");
  mismatch_journal.Close();
}

void TestRiskAuthorizationBinding() {
  const std::string path = TempPath("risk_auth.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "risk authorization journal opens");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  PaperBroker broker(TestConfig(), &journal, portfolio);
  PaperOrder* order = TestIntent(
      broker, "AAA", OrderSide::kBuy, 2, Money::FromRupees(100.0), &error);
  Check(order != nullptr, "authorization order created");
  const RiskAuthorization good = ApprovedAuthorization(*order);
  Check(good.valid(), "risk engine produces a valid capability");
  const int64_t now = NowMs();

  PaperOrder* other = TestIntent(
      broker, "BBB", OrderSide::kBuy, 2, Money::FromRupees(100.0), &error);
  Check(other != nullptr, "second order created");
  Check(
      !broker.RiskApprove(other->id, good, MarketQuoteFor(*other), now, &error),
      "authorization bound to another order is rejected");
  Check(
      broker.RiskApprove(order->id, good, MarketQuoteFor(*order), now, &error),
      "authorization accepted for its own order");
  Check(
      !broker.RiskApprove(order->id, good, MarketQuoteFor(*order), now, &error),
      "consumed authorization cannot be replayed");

  PaperOrder* tampered = TestIntent(
      broker, "CCC", OrderSide::kBuy, 2, Money::FromRupees(100.0), &error);
  Check(tampered != nullptr, "tamper fixture created");
  RiskAuthorization for_tampered = ApprovedAuthorization(*tampered);
  tampered->quantity = 3;
  Check(!broker.RiskApprove(
            tampered->id, for_tampered, MarketQuoteFor(*tampered), now, &error),
        "order mutation invalidates the authorization");
  journal.Close();
}

void TestAmbiguousStateRecovery() {
  const std::string path = TempPath("ambiguous_replay.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "ambiguous journal opens");
  auto append = [&](PaperOrderState state, int filled) {
    Json::Object payload;
    payload["order_id"] = quant::Json::String("O-AMB");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String(PaperOrderStateName(state));
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(10000);
    payload["filled_quantity"] = quant::Json::Integer(filled);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    payload["schema_version"] = quant::Json::UInteger(1);
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return journal.Append(&event, &error);
  };
  Check(append(PaperOrderState::kIntent, 0), "ambiguous intent");
  Check(append(PaperOrderState::kRiskApproved, 0), "ambiguous risk approval");
  Check(append(PaperOrderState::kSubmitted, 0), "ambiguous submission");
  Check(append(PaperOrderState::kAcknowledged, 0), "ambiguous ack");
  Check(append(PaperOrderState::kAmbiguous, 0), "ambiguous state recorded");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  PaperBroker broker(TestConfig(), &journal, portfolio);
  Check(broker.RehydrateFromJournal(&error),
        "zero-fill ambiguous order rehydrates");
  const PaperOrder* restored = broker.Find("O-AMB");
  Check(restored != nullptr && restored->state == PaperOrderState::kAmbiguous,
        "ambiguous state is preserved");
  Check(!broker.Submit("O-AMB", &error), "ambiguous order cannot be submitted");
  Check(!broker.Cancel("O-AMB", &error), "ambiguous order cannot be cancelled");
  Check(!broker.Expire("O-AMB", &error), "ambiguous order cannot be expired");
  Check(broker.ResolveAmbiguous("O-AMB",
                                PaperOrderState::kCancelled,
                                "OPERATOR-1",
                                "no broker confirmation",
                                &error),
        "operator resolves ambiguous order");
  Check(broker.Find("O-AMB")->state == PaperOrderState::kCancelled,
        "resolution produces cancelled state");

  const std::string partial_path = TempPath("ambiguous_partial.jnl");
  std::remove(partial_path.c_str());
  Journal partial;
  partial.Open(partial_path, &error);
  auto append_to = [&](Journal* target, PaperOrderState state, int filled) {
    Json::Object payload;
    payload["order_id"] = quant::Json::String("O-AMB2");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String(PaperOrderStateName(state));
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(10000);
    payload["filled_quantity"] = quant::Json::Integer(filled);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    if (filled > 0) {
      FillRecord lot;
      lot.version = 2;
      lot.id = "F-AMB";
      lot.order_id = "O-AMB2";
      lot.symbol = "AAA";
      lot.quantity = filled;
      lot.price_paise = 10000;
      lot.notional_paise = 10000 * filled;
      for (const auto& [key, value] : FillRecordJson(lot))
        payload[key] = value;
    }
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return target->Append(&event, &error);
  };
  Check(append_to(&partial, PaperOrderState::kIntent, 0), "partial intent");
  Check(append_to(&partial, PaperOrderState::kAmbiguous, 2),
        "partially filled ambiguous state");
  PaperBroker partial_broker(
      TestConfig(),
      &partial,
      std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  const bool partial_ok = partial_broker.RehydrateFromJournal(&error);
  Check(partial_ok, "partially filled ambiguous order rehydrates");
  const PaperOrder* amb = partial_broker.Find("O-AMB2");
  Check(amb != nullptr, "ambiguous order exists");
  if (amb == nullptr) {
    journal.Close();
    partial.Close();
    return;
  }
  Check(amb->state == PaperOrderState::kAmbiguous,
        "partial ambiguous state is not upgraded");
  Check(!partial_broker.ApplyQuote("O-AMB2", GoodQuote(100.0), NowMs(), &error),
        "ambiguous order cannot receive fills");
  journal.Close();
  partial.Close();
}

void TestImpossibleFilledStateReplay() {
  const std::string path = TempPath("filled_zero_fills.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "impossible state journal opens");
  auto append = [&](PaperOrderState state, int filled) {
    Json::Object payload;
    payload["order_id"] = quant::Json::String("O-IMPOSSIBLE");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String(PaperOrderStateName(state));
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(10000);
    payload["filled_quantity"] = quant::Json::Integer(filled);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    payload["schema_version"] = quant::Json::UInteger(1);
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return journal.Append(&event, &error);
  };
  Check(append(PaperOrderState::kIntent, 0), "intent recorded");
  Check(append(PaperOrderState::kRiskApproved, 0), "risk approval recorded");
  Check(append(PaperOrderState::kSubmitted, 0), "submission recorded");
  Check(append(PaperOrderState::kAcknowledged, 0), "acknowledgement recorded");
  Check(append(PaperOrderState::kFilled, 4),
        "impossible filled event recorded");
  PaperBroker strict(TestConfig(),
                     &journal,
                     std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  Check(!strict.RehydrateFromJournal(&error),
        "FILLED without executions fails replay");
  Check(!error.empty(), "impossible state rejection has an explicit reason");
  Check(strict.Find("O-IMPOSSIBLE") == nullptr,
        "impossible order is not projected");
  journal.Close();
}

void TestCancelAfterPartialReplay() {
  const std::string path = TempPath("cancel_partial.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "cancel journal opens");
  Config config = TestConfig();
  config.max_participation_fraction = 1.0;
  PaperBroker broker(config,
                     &journal,
                     std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  PaperOrder* order = TestIntent(
      broker, "AAA", OrderSide::kBuy, 4, Money::FromRupees(100.0), &error);
  broker.RiskApprove(order->id,
                     ApprovedAuthorization(*order),
                     MarketQuoteFor(*order),
                     NowMs(),
                     &error);
  broker.Submit(order->id, &error);
  broker.Acknowledge(order->id, &error);
  Quote quote = GoodQuote(100.0);
  quote.symbol = "AAA";
  quote.ask = 100.0;
  quote.ask_qty = 2;
  Check(broker.ApplyQuote(order->id, quote, NowMs(), &error),
        "partial fill before cancel");
  Check(order->state == PaperOrderState::kPartiallyFilled,
        "order is partially filled");
  Check(broker.Cancel(order->id, &error), "partially filled order cancels");

  PaperBroker restarted(
      config,
      &journal,
      std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  Check(restarted.RehydrateFromJournal(&error),
        "cancel-after-partial replay succeeds");
  const PaperOrder* restored = restarted.Find(order->id);
  Check(restored != nullptr, "cancelled order restored");
  Check(restored != nullptr && restored->state == PaperOrderState::kCancelled,
        "cancelled state preserved after restart");
  Check(restored != nullptr && restored->fills.size() == 1,
        "partial fill preserved through cancellation");
  Check(restored != nullptr && restored->cumulative_notional_paise == 20000,
        "partial notional preserved through cancellation");
  journal.Close();
}

void TestMalformedFillReplay() {
  const std::string path = TempPath("malformed_fill.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "malformed journal opens");
  auto append = [&](const Json::Object& payload) {
    Event event;
    event.type = EventType::kPaperIntent;
    event.payload = quant::Json::ObjectValue(payload).Dump();
    return journal.Append(&event, &error);
  };
  auto order_event = [](PaperOrderState state) {
    Json::Object payload;
    payload["order_id"] = quant::Json::String("O-1");
    payload["symbol"] = quant::Json::String("AAA");
    payload["state"] = quant::Json::String(PaperOrderStateName(state));
    payload["side"] = quant::Json::String("BUY");
    payload["quantity"] = quant::Json::Integer(4);
    payload["limit_price_paise"] = quant::Json::Integer(15000);
    payload["filled_quantity"] = quant::Json::Integer(0);
    payload["order_type"] = quant::Json::String("LIMIT");
    payload["time_in_force"] = quant::Json::String("DAY");
    payload["schema_version"] = quant::Json::UInteger(1);
    return payload;
  };
  Check(append(order_event(PaperOrderState::kIntent)), "intent for malformed");
  Check(append(order_event(PaperOrderState::kRiskApproved)), "risk approval");
  Check(append(order_event(PaperOrderState::kSubmitted)), "submission");
  Check(append(order_event(PaperOrderState::kAcknowledged)), "ack");
  FillRecord wrong;
  wrong.id = "F-BAD";
  wrong.order_id = "O-1";
  wrong.symbol = "AAA";
  wrong.quantity = 2;
  wrong.price_paise = 10000;
  wrong.notional_paise = 19999;  // Not equal to quantity times price.
  Json::Object fill = FillRecordJson(wrong);
  fill["order_id"] = quant::Json::String("O-1");
  fill["symbol"] = quant::Json::String("AAA");
  fill["state"] = quant::Json::String("PARTIALLY_FILLED");
  fill["side"] = quant::Json::String("BUY");
  fill["quantity"] = quant::Json::Integer(4);
  fill["limit_price_paise"] = quant::Json::Integer(15000);
  Check(append(fill), "notional mismatch event recorded");
  PaperBroker strict(TestConfig(),
                     &journal,
                     std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  Check(!strict.RehydrateFromJournal(&error), "notional mismatch stops replay");
  Check(!error.empty(), "notional mismatch has an explicit reason");
  journal.Close();
}

void TestRiskAuthorizationContext() {
  const std::string path = TempPath("risk_context.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "risk context journal opens");
  auto state = std::make_shared<DailyRiskState>();
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  PaperBroker broker(TestConfig(), &journal, portfolio, state);
  PaperOrder* order = TestIntent(
      broker, "AAA", OrderSide::kBuy, 2, Money::FromRupees(100.0), &error);
  Check(order != nullptr, "context order created");
  order->instrument_key = "INSTRUMENT-AAA";

  Config config = TestConfig();
  config.max_participation_fraction = 1.0;
  RiskEngine authority(config, state);
  Signal wrong_signal;
  wrong_signal.symbol = "BBB";
  wrong_signal.permanent_id = "INSTRUMENT-BBB";
  wrong_signal.canonical_instrument_id = "NSE-CASH-BBB";
  wrong_signal.venue = kFixtureVenue;
  wrong_signal.listing_id = kFixtureListingId;
  wrong_signal.tradable = true;
  Quote wrong_quote = GoodQuote(100.0);
  wrong_quote.symbol = "BBB";
  wrong_quote.canonical_instrument_id = "NSE-CASH-BBB";
  wrong_quote.provider_key = "INSTRUMENT-BBB";
  const RiskAuthorization mismatched = authority.Authorize(
      wrong_signal, wrong_quote, *portfolio, *order, NowMs());
  Check(!mismatched.valid(),
        "authorization from another instrument is refused at issuance");

  Signal signal;
  signal.symbol = "AAA";
  signal.permanent_id = "INSTRUMENT-AAA";
  signal.canonical_instrument_id = kFixtureCanonicalId;
  signal.venue = kFixtureVenue;
  signal.listing_id = kFixtureListingId;
  signal.tradable = true;
  Quote quote = GoodQuote(100.0);
  quote.symbol = "AAA";
  quote.permanent_id = "INSTRUMENT-AAA";
  quote.canonical_instrument_id = kFixtureCanonicalId;
  quote.provider_key = "INSTRUMENT-AAA";
  quote.ask = 100.0;
  quote.bid = 99.9;
  quote.last = 100.0;
  quote.ask_qty = 1000000;
  quote.bid_qty = 1000000;
  const int64_t now = NowMs();
  const RiskAuthorization valid =
      authority.Authorize(signal, quote, *portfolio, *order, now);
  Check(valid.valid(), "matching context issues authorization");

  state->policy_version = "RISK-POLICY-CHANGED";
  Check(!broker.RiskApprove(order->id, valid, quote, now, &error),
        "policy change revokes outstanding authorization");
  Check(std::string(error).find("policy") != std::string::npos,
        "policy revocation reason is explicit");
  state->policy_version = "RISK-2026-11-26-v1";

  state->journal_sequence += 1;
  Check(!broker.RiskApprove(order->id, valid, quote, now, &error),
        "state revision change revokes outstanding authorization");
  state->journal_sequence -= 1;

  state->halted = true;
  state->halt_reason = "test kill switch";
  Check(!broker.RiskApprove(order->id, valid, quote, now, &error),
        "kill switch revokes outstanding authorization");
  state->halted = false;

  Quote changed = quote;
  changed.sequence = quote.sequence + 1;
  const RiskAuthorization second =
      authority.Authorize(signal, changed, *portfolio, *order, NowMs());
  Check(second.valid(), "second authorization issued");
  Check(broker.RiskApprove(order->id, second, changed, NowMs(), &error),
        "current authorization accepted");

  PaperBroker restarted(TestConfig(), &journal, portfolio, state);
  Check(restarted.RehydrateFromJournal(&error),
        "consumption record survives restart");
  Check(!restarted.RiskApprove(order->id, second, changed, NowMs(), &error),
        "consumed authorization cannot be replayed after restart");

  PaperOrder* venue_order = TestIntent(
      broker, "CCC", OrderSide::kBuy, 1, Money::FromRupees(100.0), &error);
  venue_order->instrument_key = "INSTRUMENT-CCC";
  Quote venue_quote = MarketQuoteFor(*venue_order);
  Signal venue_signal;
  venue_signal.symbol = "CCC";
  venue_signal.permanent_id = "INSTRUMENT-CCC";
  venue_signal.canonical_instrument_id = kFixtureCanonicalId;
  venue_signal.venue = kFixtureVenue;
  venue_signal.listing_id = kFixtureListingId;
  venue_signal.tradable = true;
  const RiskAuthorization venue_auth = authority.Authorize(
      venue_signal, venue_quote, *portfolio, *venue_order, NowMs());
  Check(venue_auth.valid(), "venue-bound authorization issued");
  venue_order->venue = "BSE";
  Check(!broker.RiskApprove(
            venue_order->id, venue_auth, venue_quote, NowMs(), &error),
        "venue mutation after issuance is rejected");
  venue_order->venue = kFixtureVenue;

  Signal missing_signal = venue_signal;
  missing_signal.permanent_id.clear();
  Check(!authority
             .Authorize(
                 missing_signal, venue_quote, *portfolio, *venue_order, NowMs())
             .valid(),
        "missing signal identity fails closed");
  Quote missing_quote = venue_quote;
  missing_quote.permanent_id.clear();
  Check(!authority
             .Authorize(
                 venue_signal, missing_quote, *portfolio, *venue_order, NowMs())
             .valid(),
        "missing quote identity fails closed");
  Check(!broker.RiskApprove(
            venue_order->id, venue_auth, missing_quote, NowMs(), &error),
        "market snapshot with missing identity is rejected");
  journal.Close();
}

void TestPaperRiskAndFreshness() {
  const std::string path = TempPath("paper_fresh.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  journal.Open(path, &error);
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  PaperBroker broker(TestConfig(), &journal, portfolio);
  PaperOrder* order = TestIntent(
      broker, "AAA", OrderSide::kBuy, 2, Money::FromRupees(100.0), &error);
  Check(order != nullptr, "freshness order created");
  Config authority_config = TestConfig();
  authority_config.max_participation_fraction = 1.0;
  auto state = std::make_shared<DailyRiskState>();
  RiskEngine authority(authority_config, state);
  Portfolio deep(Money::FromRupees(100000000.0));
  Signal signal;
  signal.permanent_id = "INSTRUMENT-TEST";
  signal.canonical_instrument_id = kFixtureCanonicalId;
  signal.symbol = "AAA";
  signal.venue = kFixtureVenue;
  signal.listing_id = kFixtureListingId;
  signal.tradable = true;
  Quote quote = GoodQuote(100.0);
  quote.symbol = "AAA";
  quote.ask = 100.0;
  quote.bid = 99.9;
  quote.last = 100.0;
  quote.ask_qty = 1000000;
  quote.bid_qty = 1000000;
  const int64_t now = NowMs();
  const RiskAuthorization expired =
      authority.Authorize(signal, quote, deep, *order, now - 600000);
  Check(!broker.RiskApprove(
            order->id, expired, MarketQuoteFor(*order), now, &error),
        "expired authorization is rejected");
  Check(broker.RiskApprove(order->id,
                           ApprovedAuthorization(*order),
                           MarketQuoteFor(*order),
                           NowMs(),
                           &error),
        "approved risk decision accepted");
  broker.Submit(order->id, &error);
  broker.Acknowledge(order->id, &error);
  Quote stale = GoodQuote(100.0);
  stale.symbol = "AAA";
  stale.provider_timestamp_ms = NowMs() - 600000;
  stale.exchange_timestamp_ms = stale.provider_timestamp_ms;
  stale.last_trade_timestamp_ms = stale.provider_timestamp_ms;
  Check(!broker.ApplyQuote(order->id, stale, NowMs(), &error),
        "stale quote cannot create a fill");

  const std::string bad_path = TempPath("paper_badstate.jnl");
  std::remove(bad_path.c_str());
  Journal bad_journal;
  bad_journal.Open(bad_path, &error);
  Json::Object payload;
  payload["order_id"] = quant::Json::String("X");
  payload["symbol"] = quant::Json::String("AAA");
  payload["state"] = quant::Json::String("UNKNOWN_STATE");
  payload["quantity"] = quant::Json::Integer(1);
  payload["side"] = quant::Json::String("BUY");
  payload["limit_price_paise"] = quant::Json::Integer(10000);
  Event event;
  event.type = EventType::kPaperIntent;
  event.payload = quant::Json::ObjectValue(payload).Dump();
  bad_journal.Append(&event, &error);
  PaperBroker strict(TestConfig(), &bad_journal, portfolio);
  Check(!strict.RehydrateFromJournal(&error),
        "unknown journal state fails rehydration closed");
  bad_journal.Close();
  journal.Close();
}

void TestMoney() {
  Check(Money::FromRupees(500.0).paise() == 50000,
        "money 500 INR -> 50000 paise");
  Check(Money::FromRupees(0.01).paise() == 1, "money 1 paise");
  Check((Money::FromRupees(1.0) + Money::FromRupees(2.0)).paise() == 300,
        "money addition");
  Check((Money::FromRupees(3.0) - Money::FromRupees(1.0)).paise() == 200,
        "money subtraction");
  Check(Money::FromRupees(1.0) < Money::FromRupees(2.0), "money comparison");
}

void TestExchangeCalendarAndPnlRecovery() {
  std::string error;
  const auto calendar = TestExchangeCalendar();
  const time_t boundary =
      static_cast<time_t>(1704133800);  // 2024-01-01 18:30 UTC.
  ExchangeSession session;
  Check(calendar->SessionAt(
            static_cast<int64_t>(boundary) * 1000, &session, &error),
        "calendar resolves session across UTC date boundary: " + error);
  Check(session.market_date == "2024-01-02" &&
            session.session_id == "NSE_EQ|2024-01-02|NORMAL_OPEN",
        "session identity uses exchange date rather than UTC date");

  Config missing_calendar;
  RiskEngine missing_engine(missing_calendar);
  const RiskDecision missing_decision =
      missing_engine.Evaluate(GoodSignal(FeatureSet{}),
                              GoodQuote(),
                              Portfolio(Money::FromRupees(500.0)),
                              NowMs());
  Check(!missing_decision.approved &&
            missing_decision.reason.find("calendar") != std::string::npos,
        "risk evaluation fails closed without exchange calendar");

  const std::string directory = TempPath("risk_pnl_composition");
  std::filesystem::remove_all(directory);
  std::filesystem::create_directories(directory);
  const std::string journal_path = directory + "/events.jnl";
  const std::string snapshot_path = directory + "/risk.snap";
  Journal journal;
  Check(journal.Open(journal_path, &error), "P&L composition journal opens");
  auto state = std::make_shared<DailyRiskState>();
  RiskEngine engine(TestConfig(), state, &journal);
  Portfolio portfolio(Money::FromRupees(500.0));
  const Signal signal = GoodSignal(FeatureSet{});
  const Quote quote = GoodQuote();
  const int64_t now = NowMs();
  (void)engine.Evaluate(signal, quote, portfolio, now);
  Check(state->journal_sequence == 1, "initial risk session is durable");
  CostBreakdown costs;
  costs.status = CalculationStatus::kCalculated;
  costs.brokerage = Money::FromPaise(0);
  costs.stt = Money::FromPaise(0);
  costs.exchange_fee = Money::FromPaise(0);
  costs.gst = Money::FromPaise(0);
  costs.sebi = Money::FromPaise(0);
  costs.stamp = Money::FromPaise(0);
  costs.dp = Money::FromPaise(0);
  costs.slippage = Money::FromPaise(0);
  costs.total = Money::FromPaise(0);
  Check(portfolio.Buy("TEST", 1, Money::FromRupees(100.0), costs, &error),
        "first position opens");
  Check(portfolio.MarkToMarket("TEST", Money::FromRupees(110.0), &error),
        "first position marks profit");
  Check(portfolio.Sell("TEST", 1, Money::FromRupees(110.0), costs, &error),
        "first position realizes profit");
  (void)engine.Evaluate(signal, quote, portfolio, now);
  Check(state->journal_sequence == 2 && state->realized_pnl.paise() == 1000,
        "realized P&L change is persisted");
  Check(portfolio.Buy("TEST", 1, Money::FromRupees(110.0), costs, &error),
        "second position opens");
  Check(portfolio.MarkToMarket("TEST", Money::FromRupees(120.0), &error),
        "second position marks profit");
  Check(portfolio.Sell("TEST", 1, Money::FromRupees(120.0), costs, &error),
        "second position realizes profit");
  Check(portfolio.Buy("TEST", 1, Money::FromRupees(120.0), costs, &error),
        "third position opens");
  Check(portfolio.MarkToMarket("TEST", Money::FromRupees(110.0), &error),
        "third position marks offsetting unrealized loss");
  Check(portfolio.equity().paise() == state->current_equity.paise(),
        "fixture has unchanged total equity before P&L-only update");
  const Money prior_realized = state->realized_pnl;
  const Money prior_unrealized = state->unrealized_pnl;
  (void)engine.Evaluate(signal, quote, portfolio, now);
  Check(state->journal_sequence == 3,
        "P&L-only composition change forces a new durable event");
  Check(state->realized_pnl != prior_realized &&
            state->unrealized_pnl != prior_unrealized,
        "fixture changes both P&L components without changing equity");
  journal.Close();

  DailyRiskState recovered;
  Check(RecoverRiskState(snapshot_path, journal_path, &recovered, &error),
        "P&L-only state reconstructs from journal: " + error);
  Check(recovered.recovery_verified &&
            recovered.realized_pnl == state->realized_pnl &&
            recovered.unrealized_pnl == state->unrealized_pnl &&
            recovered.current_equity == state->current_equity,
        "recovery preserves exact equity and P&L composition");

  Journal restarted;
  Check(restarted.Open(journal_path, &error), "nonempty journal reopens");
  auto unrecovered = std::make_shared<DailyRiskState>();
  RiskEngine blocked(TestConfig(), unrecovered, &restarted);
  const RiskDecision decision = blocked.Evaluate(signal, quote, portfolio, now);
  Check(!decision.approved &&
            decision.reason.find("recovery required") != std::string::npos,
        "nonempty journal cannot authorize exposure without recovery");
  restarted.Close();
}

void TestJournalCanonicalAndFilesystemSafety() {
  std::string error;
  const std::string directory = TempPath("journal_filesystem_safety");
  std::filesystem::remove_all(directory);
  std::filesystem::create_directories(directory);
  const std::string path = directory + "/events.jnl";
  {
    Journal journal;
    Check(journal.Open(path, &error), "canonical safety journal opens");
    Event event;
    event.type = EventType::kHeartbeat;
    event.timestamp_ms = 1;
    event.payload = std::string("\xab", 1);
    Check(journal.Append(&event, &error), "binary payload event appends");
    journal.Close();
  }
  const std::string original = ReadBinaryFile(path);
  const size_t payload_offset = original.find("ab|");
  Check(payload_offset != std::string::npos,
        "binary payload hex fixture is present");
  std::string uppercase = original;
  uppercase.replace(payload_offset, 2, "AB");
  WriteBinaryFile(path, uppercase);
  {
    Journal journal;
    Check(!journal.Open(path, &error) &&
              error.find("noncanonical") != std::string::npos,
          "uppercase noncanonical payload hex is rejected");
  }
  std::string odd = original;
  odd.erase(payload_offset + 1, 1);
  WriteBinaryFile(path, odd);
  {
    Journal journal;
    Check(!journal.Open(path, &error) &&
              error.find("noncanonical") != std::string::npos,
          "odd-length payload hex is rejected");
  }
  std::string invalid = original;
  invalid[payload_offset] = 'g';
  WriteBinaryFile(path, invalid);
  {
    Journal journal;
    Check(!journal.Open(path, &error) &&
              error.find("noncanonical") != std::string::npos,
          "non-hex payload is rejected explicitly");
  }
  WriteBinaryFile(path, original);

  {
    Journal journal;
    Check(journal.Open(path, &error),
          "journal reopens before replacement test");
    const std::string moved = directory + "/moved.jnl";
    Check(std::rename(path.c_str(), moved.c_str()) == 0,
          "journal directory entry is replaced");
    WriteBinaryFile(path, "replacement");
    Event event;
    event.type = EventType::kHeartbeat;
    event.timestamp_ms = 2;
    event.payload = "must-not-append";
    Check(!journal.Append(&event, &error) &&
              error.find("identity") != std::string::npos,
          "append detects journal path substitution");
    Check(ReadBinaryFile(moved) == original,
          "append does not write through substituted directory entry");
    journal.Close();
  }
  const std::string lock_target = directory + "/lock-target";
  WriteBinaryFile(lock_target, "lock");
  const std::string symlink_path = directory + "/symlink.jnl.lock";
  Check(symlink(lock_target.c_str(), symlink_path.c_str()) == 0,
        "unsafe lock symlink fixture created");
  {
    Journal journal;
    Check(!journal.Open(directory + "/symlink.jnl", &error),
          "journal lock symlink is rejected");
  }
}

void TestConfigParsing() {
  const std::string path = TempPath("config.toml");
  const std::string content =
      "[mode]\nLIVE_TRADING_ENABLED = false\nEXECUTION_MODE = \"PAPER\"\n"
      "ALLOW_MARGIN = false\nALLOW_SHORT_SELLING = false\nALLOW_WITHDRAWALS = "
      "false\n"
      "[capital]\nINITIAL_CAPITAL_INR = 500\nRISK_PER_TRADE_FRACTION = 0.01\n"
      "MAX_OPEN_POSITIONS = 1\nMAX_DRAWDOWN_FRACTION = 0.10\n"
      "[data]\nKEYCHAIN_PREFIX = \"NIRNAY_\"\n"
      "[universe]\nINDEX_SYMBOLS = [\"NIFTY 50\"]\n";
  WriteTextFile(path, content);
  const ConfigResult result = LoadConfig(path);
  Check(result.ok(), "config loads");
  if (result.ok()) {
    Check(result.config.mode == Mode::kPaper, "config mode parsed");
    Check(result.config.index_symbols.size() == 1, "config array parsed");
    Check(result.config.initial_capital.paise() == 50000,
          "config capital parsed");
  }
  Config bad = TestConfig();
  bad.allow_margin = true;
  Check(!ValidateConfig(bad).empty(), "config rejects margin");
  bad = TestConfig();
  bad.live_trading_enabled = true;
  Check(!ValidateConfig(bad).empty(), "config rejects unauthorised live");
  Config invalid_numbers = TestConfig();
  invalid_numbers.slippage_bps = std::numeric_limits<double>::quiet_NaN();
  Check(!ValidateConfig(invalid_numbers).empty(), "NaN slippage rejected");
  invalid_numbers = TestConfig();
  invalid_numbers.stop_loss_fraction = 0.0;
  Check(!ValidateConfig(invalid_numbers).empty(), "zero stop rejected");
  invalid_numbers = TestConfig();
  invalid_numbers.queue_capacity = 0;
  Check(!ValidateConfig(invalid_numbers).empty(), "zero queue rejected");
  Config invalid_capital = TestConfig();
  invalid_capital.initial_capital = Money::Invalid();
  Check(!ValidateConfig(invalid_capital).empty(),
        "invalid initial capital rejected");
  Config invalid_sizes = TestConfig();
  invalid_sizes.queue_capacity = (1u << 21);
  Check(!ValidateConfig(invalid_sizes).empty(), "oversized queue rejected");
  invalid_sizes = TestConfig();
  invalid_sizes.http_timeout_seconds = 0;
  Check(!ValidateConfig(invalid_sizes).empty(), "zero HTTP timeout rejected");
  invalid_sizes = TestConfig();
  invalid_sizes.history_days = 0;
  Check(!ValidateConfig(invalid_sizes).empty(), "zero history window rejected");
  invalid_sizes = TestConfig();
  invalid_sizes.kdbx.port = 80;
  Check(!ValidateConfig(invalid_sizes).empty(),
        "non-loopback privileged port rejected");
  Check(ParseMode("LIVE") == Mode::kLive, "mode parse live");
  Check(ModeName(Mode::kDisabled) == "DISABLED", "mode name disabled");
}

void TestCosts() {
  const Money turnover = Money::FromRupees(10000.0);
  const CostBreakdown buy = EstimateCosts(turnover, true, true, 0.0);
  Check(buy.brokerage.paise() == 0, "delivery brokerage zero");
  Near(buy.stt.rupees(), 10.0, 0.01, "delivery STT 0.1% both sides");
  Near(buy.exchange_fee.rupees(), 0.307, 0.01, "NSE transaction charge");
  Near(buy.stamp.rupees(), 1.5, 0.01, "delivery stamp 0.015%");
  const CostBreakdown sell = EstimateCosts(turnover, true, false, 0.0);
  Near(sell.stt.rupees(), 10.0, 0.01, "delivery sell STT");
  Near(sell.dp.rupees(), 15.34, 0.01, "DP charge on delivery sell");
  const CostBreakdown intraday = EstimateCosts(turnover, false, false, 0.0);
  Near(intraday.brokerage.rupees(),
       3.0,
       0.01,
       "intraday brokerage 0.03% below cap");
  const CostBreakdown capped =
      EstimateCosts(Money::FromRupees(100000.0), false, false, 0.0);
  Near(
      capped.brokerage.rupees(), 20.0, 0.01, "intraday brokerage capped at 20");
  Near(intraday.stt.rupees(),
       3.0,
       0.01,
       "intraday sell STT rounds 2.50 up to 3 rupees");
  const CostBreakdown small_delivery =
      EstimateCosts(Money::FromRupees(500.0), true, true, 0.0);
  Near(small_delivery.stt.rupees(),
       1.0,
       0.01,
       "₹500 delivery STT rounds 0.50 up to 1 rupee");
  CostAggregator agg;
  std::string agg_error;
  bool first_dp = false;
  Check(agg.RecognizeExecution("X", "D1", true, false, &first_dp, &agg_error),
        "first execution recognised");
  Check(first_dp, "first delivery sell earns DP entitlement");
  const CostBreakdown committed_first =
      EstimateCosts(Money::FromRupees(1000.0), true, false, 0.0, first_dp);
  Near(committed_first.dp.rupees(),
       15.34,
       0.01,
       "committed first delivery sell incurs DP");
  const CostBreakdown first =
      agg.Estimate(Money::FromRupees(1000.0), true, false, 0.0, "X", "D1");
  const CostBreakdown second =
      agg.Estimate(Money::FromRupees(1000.0), true, false, 0.0, "X", "D1");
  Check(first.dp.paise() == 0 && second.dp.paise() == 0,
        "estimation is pure and never charges DP");
  Check(agg.charged_session_count() == 1,
        "repeated estimation does not mutate settlement state");
  bool second_dp = true;
  Check(agg.RecognizeExecution("X", "D1", true, false, &second_dp, &agg_error),
        "second execution recognised");
  Check(!second_dp, "second same-day sell has no DP charge");
  bool other_symbol_dp = false;
  Check(agg.RecognizeExecution(
            "Y", "D1", true, false, &other_symbol_dp, &agg_error),
        "other scrip recognised");
  Check(other_symbol_dp, "different scrip earns its own DP entitlement");
  Check(intraday.stamp.paise() == 0, "no stamp on intraday sell");
  Check(intraday.dp.paise() == 0, "no DP on intraday sell");
  const CostBreakdown small =
      EstimateCosts(Money::FromRupees(100.0), false, true, 0.0);
  Near(small.brokerage.rupees(), 0.03, 0.001, "intraday brokerage 0.03%");
  const CostBreakdown slipped = EstimateCosts(turnover, false, true, 10.0);
  Near(slipped.slippage.rupees(), 10.0, 0.01, "slippage 10 bps");
  Check(BreakEvenMoveBps(turnover, buy, sell) > 0.0, "break-even positive");
  Check(!FormatCosts(buy).empty(), "cost formatting");
  Check(
      EstimateCosts(Money::FromRupees(0.0), true, true, 0.0).total.paise() == 0,
      "zero turnover costs zero");

  // Explicit calculation status: invalid input is never a valid zero cost.
  const CostBreakdown invalid_turnover =
      EstimateCosts(Money::Invalid(), true, true, 0.0);
  Check(invalid_turnover.status == CalculationStatus::kInvalidInput,
        "invalid turnover reports INVALID_INPUT");
  Check(!invalid_turnover.usable(), "invalid turnover is not usable");
  Check(!invalid_turnover.total.valid(), "invalid turnover has no total");
  Check(EstimateCosts(
            turnover, true, true, std::numeric_limits<double>::quiet_NaN())
                .status == CalculationStatus::kInvalidInput,
        "NaN slippage reports INVALID_INPUT");
  Check(EstimateCosts(Money::FromRupees(-1.0), true, true, 0.0).status ==
            CalculationStatus::kInvalidInput,
        "negative turnover reports INVALID_INPUT");
  Check(EstimateCosts(turnover, true, false, 0.0).status ==
            CalculationStatus::kEstimated,
        "DP component is explicitly ESTIMATED");
  Check(CostBreakdown().status == CalculationStatus::kInvalidInput,
        "default cost breakdown is not a valid zero charge");
  Check(std::string(CalculationStatusName(CalculationStatus::kInvalidInput)) ==
            "INVALID_INPUT",
        "status names are stable");
}

void TestAccounting() {
  Portfolio portfolio(Money::FromRupees(500.0));
  std::string error;
  const Money price = Money::FromRupees(100.0);
  const CostBreakdown entry =
      EstimateCosts(Money::FromPaise(price.paise() * 2), false, true, 0.0);
  Check(portfolio.Buy("X", 2, price, entry, &error), "buy succeeds");
  Check(portfolio.equity() < portfolio.ledger().initial_capital,
        "equity reduced by entry costs");
  Check(portfolio.open_position_count() == 1, "one position open");
  portfolio.MarkToMarket("X", Money::FromRupees(110.0));
  Check(portfolio.ledger().unrealized_pnl.paise() == 2000, "unrealized P&L");
  Check(portfolio.equity() == portfolio.ledger().cash +
                                  portfolio.ledger().invested +
                                  portfolio.ledger().unrealized_pnl,
        "equity identity holds");
  const Money exit_price = Money::FromRupees(110.0);
  const CostBreakdown exit_costs = EstimateCosts(
      Money::FromPaise(exit_price.paise() * 2), false, false, 0.0);
  Check(portfolio.Sell("X", 2, exit_price, exit_costs, &error),
        "sell succeeds");
  Check(portfolio.open_position_count() == 0, "position closed");
  Check(portfolio.ledger().realized_pnl.paise() > 0, "realized P&L positive");
  Check(portfolio.ledger().external_flows.paise() == 0, "no external flows");
  Check(portfolio.equity().rupees() > 500.0, "net profit after costs");

  Portfolio broke(Money::FromRupees(5.0));
  Check(!broke.Buy("X",
                   1,
                   Money::FromRupees(100.0),
                   EstimateCosts(Money::FromRupees(100.0), false, true, 0.0),
                   &error),
        "insufficient funds rejected");
  Portfolio empty(Money::FromRupees(500.0));
  Check(!empty.Sell("X", 1, price, exit_costs, &error), "oversell rejected");

  Portfolio expenses(Money::FromRupees(500.0));
  expenses.RecordExternalFlow(Money::FromRupees(100.0), "test");
  Check(expenses.ledger().external_flows.paise() == 10000,
        "external flow recorded");
  Check(expenses.audit().back().find("RECONCILIATION_EXCEPTION") !=
            std::string::npos,
        "external flow flagged");
  expenses.RecordOperatingExpense(Money::FromRupees(1.0));
  Check(expenses.ledger().operating.paise() == 100,
        "operating expense recorded");

  Portfolio drawdown(Money::FromRupees(500.0));
  drawdown.MarkToMarket("MISSING", Money::FromRupees(1.0));
  Check(drawdown.drawdown_fraction() == 0.0, "no phantom drawdown");
}

void TestRisk() {
  const Config config = TestConfig();
  RiskEngine risk(config);
  const FeatureSet features = ComputeFeatures(SyntheticCandles(150));
  const Signal signal = GoodSignal(features);
  const int64_t now = std::chrono::duration_cast<std::chrono::milliseconds>(
                          std::chrono::system_clock::now().time_since_epoch())
                          .count();
  Portfolio portfolio(config.initial_capital);
  Quote quote = GoodQuote(100.0);
  Check(risk.Evaluate(signal, quote, portfolio, now).approved,
        "valid signal approved");
  Quote stale = quote;
  stale.provider_timestamp_ms = now - 600000;
  Check(!risk.Evaluate(signal, stale, portfolio, now).approved,
        "stale data rejected");
  Quote wide = quote;
  wide.bid = 90.0;
  wide.ask = 110.0;
  Check(!risk.Evaluate(signal, wide, portfolio, now).approved,
        "wide spread rejected");
  Quote no_depth = quote;
  no_depth.bid = 0.0;
  Check(!risk.Evaluate(signal, no_depth, portfolio, now).approved,
        "missing depth rejected");
  Signal not_tradable = signal;
  not_tradable.tradable = false;
  Check(!risk.Evaluate(not_tradable, quote, portfolio, now).approved,
        "upstream rejection respected");

  Portfolio full(config.initial_capital);
  Check(full.Buy("Y",
                 1,
                 Money::FromRupees(100.0),
                 EstimateCosts(Money::FromRupees(100.0), false, true, 0.0),
                 nullptr),
        "seed position for limit test");
  Check(!risk.Evaluate(signal, quote, full, now).approved,
        "max position limit enforced");

  Config big = config;
  big.initial_capital = Money::FromRupees(500.0);
  big.risk_per_trade_fraction = 0.000001;
  Portfolio tiny(Money::FromRupees(500.0));
  const RiskDecision tiny_decision =
      RiskEngine(big).Evaluate(signal, quote, tiny, now);
  Check(!tiny_decision.approved, "sub-one-share risk budget returns NO TRADE");
  Check(tiny_decision.quantity == 0, "no rounded-up quantity");
}

void TestFeatures() {
  const auto candles = SyntheticCandles(180);
  const FeatureSet features = ComputeFeatures(candles);
  Check(features.valid, "features valid with sufficient history");
  Check(features.ret20 > 0.0, "uptrend 20-day return positive");
  Check(features.vol20 > 0.0, "volatility positive");
  Check(features.volume_surprise > -1.0, "volume surprise bounded");
  Check(features.trend >= 0.0 && features.trend <= 1.0, "trend in range");
  Check(features.breakout >= -1.0 && features.breakout <= 1.0,
        "breakout in range");
  Check(!ComputeFeatures(SyntheticCandles(5)).valid, "short history invalid");
  const double momentum = CrossSectionalMomentumScore(features);
  const double trend = TimeSeriesMomentumScore(features);
  const double breakout = VolumeBreakoutScore(features);
  Check(momentum >= -1.0 && momentum <= 1.0, "momentum bounded");
  Check(trend >= -1.0 && trend <= 1.0, "trend score bounded");
  Check(breakout >= -1.0 && breakout <= 1.0, "breakout score bounded");
  Check(EnsembleScore(features, 0.5) >= -1.0, "ensemble lower bound");
  Check(EnsembleScore(features, 0.5) <= 1.0, "ensemble upper bound");
  Check(std::abs(RegimeScore(candles)) <= 1.0, "regime bounded");
  Check(RegimeScore(SyntheticCandles(3)) == 0.0, "short regime zero");
}

void TestJournal() {
  const std::string path = TempPath("journal.jnl");
  std::remove(path.c_str());
  Journal journal;
  std::string error;
  Check(journal.Open(path, &error), "journal opens");
  Check(std::filesystem::exists(path),
        "journal file is created during Open, not deferred to Append");
  for (int i = 0; i < 3; ++i) {
    Event event;
    event.type = EventType::kHeartbeat;
    event.payload = "payload|with|pipes " + std::to_string(i);
    event.timestamp_ms = 1000 + i;
    Check(journal.Append(&event, &error), "journal append");
  }
  const auto events = journal.Replay(&error);
  Check(error.empty(), "journal replay clean");
  Check(events.size() == 3, "journal event count");
  Check(events[1].payload == "payload|with|pipes 1",
        "journal payload roundtrip");
  Check(events[0].sequence == 1 && events[2].sequence == 3,
        "journal sequences");
  journal.Close();
  Journal reopened;
  reopened.Open(path, &error);
  Check(reopened.next_sequence() == 4, "journal resumes sequence");

  std::ifstream input(path);
  std::string line;
  std::getline(input, line);
  input.close();
  auto pos = line.rfind('|');
  std::string corrupted = line.substr(0, pos + 1) + "deadbeef";
  std::ofstream output(path);
  output << corrupted << "\n";
  output.close();
  reopened.Close();
  Journal broken;
  Check(!broken.Open(path, &error), "journal open rejects corrupt history");
  const auto replayed = broken.Replay(&error);
  Check(replayed.empty() && !error.empty(), "checksum mismatch detected");
  Check(Checksum("abc") != Checksum("abd"), "checksum differs");

  const std::string lock_path = TempPath("journal_lock.jnl");
  std::remove(lock_path.c_str());
  Journal first_writer;
  Check(first_writer.Open(lock_path, &error), "first writer acquires lock");
  Journal second_writer;
  Check(!second_writer.Open(lock_path, &error),
        "second writer is rejected by exclusive lock");
  first_writer.Close();

  const std::string tail_path = TempPath("journal_tail.jnl");
  std::remove(tail_path.c_str());
  Journal tail;
  Check(tail.Open(tail_path, &error), "tail journal opens");
  Event committed_tail_prefix;
  committed_tail_prefix.type = EventType::kHeartbeat;
  committed_tail_prefix.payload = "committed";
  committed_tail_prefix.timestamp_ms = 1000;
  Check(tail.Append(&committed_tail_prefix, &error),
        "committed tail prefix appended");
  Event tail_event;
  tail_event.type = EventType::kHeartbeat;
  tail_event.payload = "tail";
  tail_event.timestamp_ms = 2000;
  Check(tail.Append(&tail_event, &error), "tail journal append");
  const std::string complete = ReadBinaryFile(tail_path);
  const size_t committed_size = complete.find('\n') + 1;
  const std::string crashed =
      complete.substr(0, committed_size) +
      complete.substr(committed_size, (complete.size() - committed_size) / 2);
  WriteBinaryFile(tail_path, crashed);
  tail.Close();
  Journal truncated;
  Check(truncated.Open(tail_path, &error),
        "valid prefix plus incomplete uncommitted tail safely recovers");
  Check(ReadBinaryFile(tail_path) == complete.substr(0, committed_size),
        "recovery truncates only the incomplete tail");
  const auto recovered_tail_events = truncated.Replay(&error);
  Check(recovered_tail_events.size() == 1 &&
            recovered_tail_events.front().payload == "committed",
        "acknowledged prefix survives crash-tail recovery");
  Check(truncated.Append(&tail_event, &error) && tail_event.sequence == 2,
        "recovered journal resumes at the acknowledged sequence");
  truncated.Close();

  // Exclusive writer ownership: a closed object must not append after another
  // instance has acquired the journal lock.
  const std::string owner_path = TempPath("journal_owner.jnl");
  std::remove(owner_path.c_str());
  Journal writer_a;
  Check(writer_a.Open(owner_path, &error), "writer A opens");
  Event owned;
  owned.type = EventType::kHeartbeat;
  owned.payload = "owned";
  owned.timestamp_ms = 3000;
  Check(writer_a.Append(&owned, &error), "writer A appends");
  writer_a.Close();
  Journal writer_b;
  Check(writer_b.Open(owner_path, &error), "writer B acquires the lock");
  Event rejected;
  rejected.type = EventType::kHeartbeat;
  rejected.payload = "rejected";
  rejected.timestamp_ms = 4000;
  Check(!writer_a.Append(&rejected, &error),
        "closed writer cannot append while another owns the lock");
  Check(writer_b.Append(&owned, &error), "current writer can append");
  writer_b.Close();

  // Append and Replay enforce one identical event contract.
  const std::string schema_path = TempPath("journal_schema.jnl");
  std::remove(schema_path.c_str());
  Journal schema_journal;
  Check(schema_journal.Open(schema_path, &error), "schema journal opens");
  Check(!schema_journal.Open(schema_path, &error), "repeated open is rejected");
  Event bad_schema;
  bad_schema.type = EventType::kHeartbeat;
  bad_schema.schema_version = 999;
  bad_schema.payload = "{}";
  bad_schema.timestamp_ms = 9000;
  const uint64_t before = schema_journal.next_sequence();
  Check(!schema_journal.Append(&bad_schema, &error),
        "unsupported schema is rejected at append");
  Check(bad_schema.sequence == 0 && bad_schema.id.empty() &&
            bad_schema.checksum.empty(),
        "rejected append does not mutate the caller event");
  Check(std::string(error).find("schema") != std::string::npos,
        "schema rejection is explicit");
  Check(schema_journal.healthy(), "rejection leaves journal healthy");
  Check(schema_journal.next_sequence() == before,
        "rejection does not advance durable sequence");
  Event bad_type;
  bad_type.type = static_cast<EventType>(77);
  bad_type.timestamp_ms = 9001;
  Check(!schema_journal.Append(&bad_type, &error),
        "invalid event type rejected at append");
  Event bad_id;
  bad_id.type = EventType::kHeartbeat;
  bad_id.id = "bad|id";
  bad_id.timestamp_ms = 9002;
  Check(!schema_journal.Append(&bad_id, &error),
        "delimiter in event id rejected at append");
  Event good_event;
  good_event.type = EventType::kHeartbeat;
  good_event.payload = "{}";
  good_event.timestamp_ms = 9003;
  Check(schema_journal.Append(&good_event, &error),
        "valid event appends after rejections");
  schema_journal.Close();
  Journal schema_reopen;
  Check(schema_reopen.Open(schema_path, &error),
        "journal containing only valid events reopens");
  Check(error.empty(), "reopen error is empty");
  Check(schema_reopen.Replay(&error).size() == 1,
        "replay contains exactly the committed event");
  schema_reopen.Close();
}

void TestJournalCrashBoundaries() {
  const std::string directory = TempPath("journal_crash_boundaries");
  std::filesystem::remove_all(directory);
  std::filesystem::create_directories(directory);
  const std::string source_path = directory + "/source.jnl";
  Journal source;
  std::string error;
  Check(source.Open(source_path, &error), "crash-boundary source opens");
  Event committed;
  committed.type = EventType::kHeartbeat;
  committed.payload = "acknowledged-prefix";
  committed.timestamp_ms = 1000;
  Check(source.Append(&committed, &error), "acknowledged prefix written");
  Event uncommitted;
  uncommitted.type = EventType::kHeartbeat;
  uncommitted.payload = "prospective-uncommitted-record";
  uncommitted.timestamp_ms = 2000;
  Check(source.Append(&uncommitted, &error), "crash record fixture written");
  source.Close();
  const std::string complete = ReadBinaryFile(source_path);
  const size_t prefix_size = complete.find('\n') + 1;
  const std::string prefix = complete.substr(0, prefix_size);
  const std::string next_record = complete.substr(prefix_size);

  // Every byte boundary, including a complete record missing only its newline,
  // is a possible crash before Append's fsync/acknowledgement boundary.
  for (size_t cut = 1; cut < next_record.size(); ++cut) {
    const std::string case_directory =
        directory + "/cut-" + std::to_string(cut);
    std::filesystem::create_directories(case_directory);
    const std::string path = case_directory + "/crash.jnl";
    const std::string tail = next_record.substr(0, cut);
    WriteBinaryFile(path, prefix + tail);
    Journal recovered;
    const bool opened = recovered.Open(path, &error);
    Check(opened, "crash byte boundary recovers: " + std::to_string(cut));
    if (opened) {
      const auto events = recovered.Replay(&error);
      Check(events.size() == 1 && events.front().payload == committed.payload &&
                recovered.next_sequence() == 2 &&
                ReadBinaryFile(path) == prefix,
            "crash recovery retains only acknowledged prefix: " +
                std::to_string(cut));
      size_t quarantines = 0;
      std::string quarantined_tail;
      for (const auto& entry :
           std::filesystem::directory_iterator(case_directory)) {
        if (entry.path().filename().string().find("crash.jnl.quarantine.") != 0)
          continue;
        ++quarantines;
        quarantined_tail = ReadBinaryFile(entry.path().string());
      }
      Check(quarantines == 1 && quarantined_tail == tail,
            "discarded crash tail is quarantined byte-for-byte: " +
                std::to_string(cut));
      Event next;
      next.type = EventType::kHeartbeat;
      next.payload = "after-recovery";
      Check(
          recovered.Append(&next, &error) && next.sequence == 2,
          "crash recovery permits durable next append: " + std::to_string(cut));
      recovered.Close();
    }
    std::filesystem::remove_all(case_directory);
  }

  const std::string corrupt_directory = directory + "/corrupt";
  std::filesystem::create_directories(corrupt_directory);
  const std::string corrupt_path = corrupt_directory + "/crash.jnl";
  std::string corrupt_tail = next_record.substr(0, next_record.size() - 1);
  corrupt_tail.back() = corrupt_tail.back() == '0' ? '1' : '0';
  const std::string corrupt_content = prefix + corrupt_tail;
  WriteBinaryFile(corrupt_path, corrupt_content);
  Journal corrupt;
  Check(!corrupt.Open(corrupt_path, &error) &&
            error.find("checksum mismatch") != std::string::npos,
        "complete tail with a checksum mismatch is never truncated");
  Check(ReadBinaryFile(corrupt_path) == corrupt_content,
        "checksum-mismatch rejection leaves every byte unchanged");

  const std::string garbage_content = prefix + "not-a-record-prefix";
  WriteBinaryFile(corrupt_path, garbage_content);
  Journal garbage;
  Check(!garbage.Open(corrupt_path, &error),
        "arbitrary unterminated bytes are not mistaken for a crash tail");
  Check(ReadBinaryFile(corrupt_path) == garbage_content,
        "garbage-tail rejection does not discard the valid prefix");

  std::string corrupt_prefix = prefix;
  corrupt_prefix[corrupt_prefix.size() - 2] =
      corrupt_prefix[corrupt_prefix.size() - 2] == '0' ? '1' : '0';
  const std::string corrupt_prefix_content =
      corrupt_prefix + next_record.substr(0, next_record.size() / 2);
  WriteBinaryFile(corrupt_path, corrupt_prefix_content);
  Journal bad_prefix;
  Check(!bad_prefix.Open(corrupt_path, &error) &&
            error.find("checksum mismatch") != std::string::npos,
        "valid-looking tail cannot hide corruption in the committed prefix");
  Check(ReadBinaryFile(corrupt_path) == corrupt_prefix_content,
        "committed-prefix corruption is never repaired by truncation");
  std::filesystem::remove_all(directory);
}

void TestJson() {
  Json root;
  std::string error;
  const std::string text =
      "{\"status\":\"success\",\"data\":{\"n\":42,\"f\":1.5,"
      "\"b\":true,\"z\":null,\"a\":[1,2,{\"x\":\"y\"}]}}";
  Check(Json::Parse(text, &root, &error), "json parses");
  Check(error.empty(), "json no error");
  Check(root.Find("status")->as_string() == "success", "json string field");
  const Json* data = root.Find("data");
  Check(data != nullptr, "json nested object");
  Check(data->Find("n")->as_int(0) == 42, "json int field");
  Near(data->Find("f")->as_double(0.0), 1.5, 1e-9, "json double field");
  Check(data->Find("b")->as_bool(false), "json bool field");
  Check(data->Find("z")->is_null(), "json null field");
  Check(data->Find("a")->array().size() == 3, "json array size");
  Check(data->Find("a")->array()[2].Find("x")->as_string() == "y",
        "json nested array object");
  Check(!Json::Parse("{\"a\":}", &root, &error), "json malformed rejected");
}

void TestNormalization() {
  Json item;
  std::string error;
  Check(Json::Parse(
            "{\"last_price\":100.5,\"volume\":1234,"
            "\"timestamp\":1795400000000,\"last_trade_time\":1795400000000,"
            "\"ohlc\":{\"open\":99,\"high\":101,\"low\":98,\"close\":100},"
            "\"depth\":{\"buy\":[{\"price\":100.4,\"quantity\":500}],"
            "\"sell\":[{\"price\":100.6,\"quantity\":400}]}}",
            &item,
            &error),
        "quote json parses");
  const Quote quote = NormalizeUpstoxQuote(item, "X", "NSE_EQ|ABC");
  Near(quote.last, 100.5, 1e-9, "normalised last price");
  Check(quote.bid_qty == 500 && quote.ask_qty == 400, "normalised depth");
  Near(SpreadBps(quote), 19.9, 0.1, "spread bps");
  Check(quote.quality == "ok", "quote quality ok");
  Check(!IsStale(quote, 1795400000000, 300), "fresh quote");
  Check(IsStale(quote, 1795400300001, 300), "stale quote");
  Quote empty;
  Check(!std::isfinite(SpreadBps(empty)), "missing spread infinite");

  std::vector<Instrument> instruments(3);
  instruments[0].symbol = "OK";
  instruments[0].security_type = "NORMAL";
  instruments[0].instrument_class = InstrumentClass::kEquity;
  instruments[0].tick_size = 0.05;
  instruments[0].isin = "INE1";
  instruments[1].symbol = "SUSP";
  instruments[1].security_type = "NORMAL";
  instruments[1].instrument_class = InstrumentClass::kEquity;
  instruments[1].tick_size = 0.05;
  instruments[1].isin = "INE2";
  instruments[2].symbol = "SME";
  instruments[2].security_type = "SME";
  instruments[2].instrument_class = InstrumentClass::kSme;
  instruments[2].tick_size = 0.05;
  std::vector<Instrument> suspended(1);
  suspended[0].isin = "INE2";
  const auto result =
      ApplyEligibility(instruments, suspended, true, TestConfig());
  Check(result[0].eligible, "normal instrument eligible");
  Check(!result[1].eligible, "suspended instrument excluded");
  Check(!result[2].eligible, "SME excluded");
  const auto unknown_status =
      ApplyEligibility(instruments, suspended, false, TestConfig());
  Check(unknown_status[0].eligibility_reason.find(
            "INELIGIBLE_PENDING_VERIFICATION") != std::string::npos,
        "missing surveillance data fails closed");
  Check(!unknown_status[0].eligible, "unknown status is not tradable");
  Instrument index;
  index.symbol = "NIFTYBANK";
  index.instrument_class = InstrumentClass::kIndex;
  index.security_type = "NORMAL";
  index.tick_size = 0.05;
  const auto with_index =
      ApplyEligibility(std::vector<Instrument>{index}, {}, true, TestConfig());
  Check(!with_index[0].eligible, "index instrument is not ordinary equity");
}

void TestOrders() {
  OrderStateMachine machine;
  Check(machine.state() == OrderState::kNew, "order starts new");
  Check(machine.Transition(OrderState::kValidated), "new -> validated");
  Check(machine.Transition(OrderState::kSent), "validated -> sent");
  Check(machine.Transition(OrderState::kAmbiguous), "sent -> ambiguous");
  Check(!machine.Transition(OrderState::kFilled),
        "ambiguous cannot auto-resolve to filled");
  Check(!machine.Transition(OrderState::kCancelled),
        "ambiguous cannot auto-cancel");
  OrderStateMachine other;
  Check(!other.Transition(OrderState::kFilled), "new cannot jump to filled");

  const std::string path = TempPath("order.jnl");
  std::remove(path.c_str());
  Journal journal;
  journal.Open(path, nullptr);
  ZerodhaGateway gateway(TestConfig(), &journal);
  OrderRequest request;
  request.symbol = "TEST";
  request.quantity = 1;
  request.client_order_id = "id-1";
  const OrderResult result = gateway.Submit(request);
  Check(!result.accepted && result.status == "LOCKED",
        "live order hard locked");
  Check(!gateway.ComplianceGate().empty(), "compliance gate text present");
  std::string error;
  const auto events = journal.Replay(&error);
  Check(events.size() == 1 && events[0].type == EventType::kOrder,
        "blocked order attempt journaled");
}

void TestBacktest() {
  std::map<std::string, std::vector<Candle>> history;
  history["NIFTY 50"] = SyntheticCandles(200, 20000.0, 0.001);
  history["AAA"] = SyntheticCandles(200, 100.0, 0.003);
  history["BBB"] = SyntheticCandles(200, 200.0, -0.001);
  const BacktestMetrics first = RunBacktest(history, TestConfig());
  const BacktestMetrics second = RunBacktest(history, TestConfig());
  Check(first.trades == second.trades, "backtest deterministic trades");
  Check(first.net_pnl == second.net_pnl, "backtest deterministic pnl");
  Check(first.final_equity > 0.0, "backtest equity positive");
  std::map<std::string, std::vector<Candle>> short_history;
  short_history["AAA"] = SyntheticCandles(10);
  Check(RunBacktest(short_history, TestConfig()).trades == 0,
        "insufficient history yields no trades");
  const auto ci =
      BootstrapSharpeCI({0.01, -0.01, 0.02, -0.005, 0.003}, 42, 100);
  Check(ci[0] <= ci[1] && ci[1] <= ci[2], "bootstrap CI ordered");
  Check(ConservativeSharpeHaircut(2.0, 8, 200) < 2.0,
        "conservative sharpe haircut applied");
  Check(ConservativeSharpeHaircut(2.0, 1, 3) <= 2.0,
        "conservative sharpe haircut bounded");
}

std::vector<uint8_t> GzipCompress(const std::string& input) {
  z_stream stream{};
  deflateInit2(&stream,
               Z_DEFAULT_COMPRESSION,
               Z_DEFLATED,
               15 + 16,
               8,
               Z_DEFAULT_STRATEGY);
  stream.next_in = reinterpret_cast<Bytef*>(const_cast<char*>(input.data()));
  stream.avail_in = static_cast<uInt>(input.size());
  std::vector<uint8_t> out;
  std::array<uint8_t, 32768> buffer{};
  int status = Z_OK;
  while (status == Z_OK) {
    stream.next_out = buffer.data();
    stream.avail_out = static_cast<uInt>(buffer.size());
    status = deflate(&stream, Z_FINISH);
    const size_t produced = buffer.size() - stream.avail_out;
    out.insert(out.end(), buffer.begin(), buffer.begin() + produced);
  }
  deflateEnd(&stream);
  return status == Z_STREAM_END ? out : std::vector<uint8_t>{};
}

void TestGunzip() {
  std::string error;
  const std::vector<uint8_t> compressed = GzipCompress("hello quant evidence");
  const std::vector<uint8_t> decoded = Gunzip(compressed, &error);
  Check(error.empty(), "gunzip no error");
  Check(std::string(decoded.begin(), decoded.end()) == "hello quant evidence",
        "gunzip roundtrip");
  std::vector<uint8_t> bad = compressed;
  bad[0] = 0x00;
  Check(Gunzip(bad, &error).empty(), "invalid gzip rejected");
}

void TestHttpTransportBoundaries() {
  const HttpClient client(3);
  LoopbackHttpServer cross_target([](const std::string&) {
    return LoopbackResponse("200 OK", "cross-host-secret");
  });
  std::string cross_location = cross_target.Url("/cross-host");
  const size_t loopback_host = cross_location.find("127.0.0.1");
  if (loopback_host != std::string::npos)
    cross_location.replace(loopback_host, 9, "localhost");
  LoopbackHttpServer cross_source([&](const std::string&) {
    return LoopbackResponse("302 Found", "", {{"Location", cross_location}});
  });
  Check(cross_target.valid() && cross_source.valid(),
        "cross-host loopback fixtures start");
  const HttpResponse cross = client.Get(
      cross_source.Url("/start"), {{"Authorization", "Bearer do-not-forward"}});
  cross_source.Stop();
  cross_target.Stop();
  Check(cross.status == 302 && cross.body.empty() &&
            cross_target.request_count() == 0,
        "cross-host redirect is returned, never followed");
  Check(
      cross_source.last_request().find(
          "Authorization: Bearer do-not-forward") != std::string::npos,
      "cross-host fixture verifies credentials were confined to first request");

  LoopbackHttpServer downgrade_target([](const std::string&) {
    return LoopbackResponse("200 OK", "downgrade-secret");
  });
  const std::string downgrade_location = downgrade_target.Url("/downgraded");
  LoopbackHttpServer downgrade_source([&](const std::string&) {
    return LoopbackResponse(
        "307 Temporary Redirect", "", {{"Location", downgrade_location}});
  });
  const HttpResponse downgrade =
      client.Post(downgrade_source.Url("/secure-start"),
                  {{"Authorization", "Bearer post-not-forwarded"}},
                  "request-body");
  downgrade_source.Stop();
  downgrade_target.Stop();
  Check(downgrade.status == 307 && downgrade_target.request_count() == 0,
        "POST redirect to an absolute HTTP target is never followed");

  LoopbackHttpServer* loop_pointer = nullptr;
  LoopbackHttpServer loop([&](const std::string&) {
    return LoopbackResponse(
        "302 Found", "", {{"Location", loop_pointer->Url("/loop")}});
  });
  loop_pointer = &loop;
  const HttpResponse looped = client.Get(loop.Url("/loop"), {});
  loop.Stop();
  Check(looped.status == 302 && loop.request_count() == 1,
        "self-redirect does not loop or consume repeated credentials");

  const std::string oversized(8u * 1024u * 1024u + 1, 'X');
  LoopbackHttpServer oversize([&](const std::string&) {
    return LoopbackResponse("200 OK", oversized);
  });
  const HttpResponse too_large = client.Get(oversize.Url("/oversize"), {});
  oversize.Stop();
  Check(!too_large.error.empty() &&
            too_large.error.find("8388608") != std::string::npos &&
            too_large.body.empty(),
        "streamed HTTP response aborts at the explicit byte limit");

  std::string bomb_plaintext(64u * 1024u * 1024u + 1, '\0');
  const std::vector<uint8_t> bomb = GzipCompress(bomb_plaintext);
  bomb_plaintext.clear();
  bomb_plaintext.shrink_to_fit();
  const std::string bomb_body(bomb.begin(), bomb.end());
  LoopbackHttpServer gzip_bomb([&](const std::string&) {
    return LoopbackResponse(
        "200 OK", bomb_body, {{"Content-Encoding", "gzip"}});
  });
  const HttpResponse compressed = client.Get(gzip_bomb.Url("/gzip-bomb"), {});
  gzip_bomb.Stop();
  Check(compressed.error.empty() && compressed.status == 200 &&
            compressed.body.size() < 8u * 1024u * 1024u,
        "small compressed gzip-bomb fixture is received intact");
  std::string gunzip_error;
  const std::vector<uint8_t> bomb_bytes(compressed.body.begin(),
                                        compressed.body.end());
  Check(Gunzip(bomb_bytes, &gunzip_error).empty() &&
            gunzip_error.find("67108864") != std::string::npos,
        "gzip expansion fails closed at the decompressed-size limit");
}

void TestDailyRiskLimit() {
  Config config = TestConfig();
  config.max_daily_loss_fraction = 0.02;
  auto state = std::make_shared<DailyRiskState>();
  RiskEngine first(config, state);
  Signal signal;
  signal.permanent_id = "INSTRUMENT-TEST";
  signal.canonical_instrument_id = kFixtureCanonicalId;
  signal.symbol = "TEST";
  signal.venue = kFixtureVenue;
  signal.listing_id = kFixtureListingId;
  signal.tradable = true;
  Portfolio opening(Money::FromRupees(1000.0));
  const int64_t now = 1795400000000;  // 2026-11-23 UTC.
  Check(first.Evaluate(signal, GoodQuote(50.0), opening, now).approved,
        "daily risk baseline established");
  Check(state->starting_equity.paise() == 100000,
        "daily starting equity recorded");

  Portfolio depleted(Money::FromRupees(970.0));  // 3% daily loss.
  Portfolio same_day(Money::FromRupees(970.0));
  RiskEngine restart(config, state);
  const RiskDecision breach =
      restart.Evaluate(signal, GoodQuote(50.0), same_day, now);
  Check(
      !breach.approved && breach.reason.find("daily loss") != std::string::npos,
      "daily loss limit rejects new decisions");
  Check(state->halted, "daily kill switch latches");

  RiskEngine next_day(config, state);
  Portfolio fresh(Money::FromRupees(970.0));
  Check(next_day.Evaluate(signal, GoodQuote(50.0), fresh, now + 86400000)
            .approved,
        "new session resets daily baseline");
  (void)depleted;
}

void TestFreshnessSemantics() {
  const int64_t now = 1795400000000;
  Quote quote;
  quote.provider_timestamp_ms = now;
  quote.last_trade_timestamp_ms = now - 600000;
  Check(!IsStaleProviderUpdate(quote, now, 300),
        "fresh provider update with old trade is fresh");
  Check(IsStaleTrade(quote, now, 300), "old last trade is stale for trades");

  quote.provider_timestamp_ms = now - 600000;
  quote.last_trade_timestamp_ms = now;
  Check(IsStaleProviderUpdate(quote, now, 300),
        "old provider update is stale even with recent trade");
  Check(!IsStaleTrade(quote, now, 300), "recent trade is fresh for trades");

  quote.provider_timestamp_ms = 0;
  Check(ProviderFreshnessUnknown(quote), "missing provider time is unknown");
  quote.last_trade_timestamp_ms = 0;
  Check(TradeFreshnessUnknown(quote), "missing last trade time is unknown");

  Config config = TestConfig();
  Portfolio portfolio(config.initial_capital);
  Signal signal;
  signal.permanent_id = "INSTRUMENT-TEST";
  signal.canonical_instrument_id = kFixtureCanonicalId;
  signal.symbol = "TEST";
  signal.venue = kFixtureVenue;
  signal.listing_id = kFixtureListingId;
  signal.tradable = true;
  Quote unknown = GoodQuote();
  unknown.provider_timestamp_ms = 0;
  const int64_t risk_now =
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::system_clock::now().time_since_epoch())
          .count();
  const RiskDecision decision =
      RiskEngine(config).Evaluate(signal, unknown, portfolio, risk_now);
  Check(!decision.approved &&
            decision.reason.find("freshness unknown") != std::string::npos,
        "risk rejects unknown feed freshness");
}

void TestMarkedSaleAndCostBoundaries() {
  Portfolio portfolio(Money::FromRupees(500.0));
  std::string error;
  CostBreakdown zero;
  zero.status = CalculationStatus::kCalculated;
  Check(portfolio.Buy("Z", 1, Money::FromRupees(100.0), zero, &error),
        "zero-cost buy");
  Check(portfolio.MarkToMarket("Z", Money::FromRupees(120.0), &error),
        "zero-cost mark");
  Near(portfolio.equity().rupees(), 520.0, 0.01, "marked equity before sale");
  Check(portfolio.Sell("Z", 1, Money::FromRupees(120.0), zero, &error),
        "zero-cost sale");
  Near(portfolio.ledger().cash.rupees(), 520.0, 0.01, "cash after sale");
  Near(portfolio.ledger().invested.rupees(),
       0.0,
       0.01,
       "cost basis after full sale");
  Near(portfolio.ledger().unrealized_pnl.rupees(),
       0.0,
       0.01,
       "unrealized P&L after full sale");
  Near(portfolio.equity().rupees(), 520.0, 0.01, "equity after full sale");
  Near(portfolio.ledger().peak_equity.rupees(),
       520.0,
       0.01,
       "peak after full sale");

  Near(EstimateCosts(Money::FromRupees(10.0), true, true, 0.0).stt.rupees(),
       0.0,
       0.01,
       "raw STT 0.01 rounds to zero");
  Near(EstimateCosts(Money::FromRupees(490.0), true, true, 0.0).stt.rupees(),
       0.0,
       0.01,
       "raw STT 0.49 rounds to zero");
  Near(EstimateCosts(Money::FromRupees(500.0), true, true, 0.0).stt.rupees(),
       1.0,
       0.01,
       "raw STT 0.50 rounds up");
  Near(EstimateCosts(Money::FromRupees(1400.0), true, true, 0.0).stt.rupees(),
       1.0,
       0.01,
       "raw STT 1.40 rounds down");
  Near(EstimateCosts(Money::FromRupees(1500.0), true, true, 0.0).stt.rupees(),
       2.0,
       0.01,
       "raw STT 1.50 rounds up");
  // Exact integer-rational boundaries at large notional (no FP drift).
  Near(EstimateCosts(Money::FromPaise(49999), true, true, 0.0).stt.rupees(),
       0.0,
       0.0,
       "delivery STT 0.49999 rounds to zero rupees");
  Near(EstimateCosts(Money::FromPaise(50000), true, true, 0.0).stt.rupees(),
       1.0,
       0.0,
       "delivery STT 0.50 rounds up to one rupee");
  Near(EstimateCosts(Money::FromPaise(149000), true, true, 0.0).stt.rupees(),
       1.0,
       0.0,
       "delivery STT 1.49 rounds to one rupee");
  Near(EstimateCosts(Money::FromPaise(199999), false, false, 0.0).stt.rupees(),
       0.0,
       0.0,
       "intraday sell STT 0.4999975 rounds to zero");
  Near(EstimateCosts(Money::FromPaise(200000), false, false, 0.0).stt.rupees(),
       1.0,
       0.0,
       "intraday sell STT 0.50 rounds up to one rupee");

  Config config = TestConfig();
  SizingInput missing;
  missing.price = Money::FromRupees(100.0);
  missing.stop_distance = 0.05;
  missing.available_depth = 0;
  const SizingResult rejected = SizePosition(config, portfolio, missing);
  Check(rejected.quantity == 0 &&
            rejected.reason.find("depth") != std::string::npos,
        "missing depth rejects execution sizing");
  missing.capacity_estimate = true;
  const SizingResult capacity = SizePosition(config, portfolio, missing);
  Check(capacity.quantity > 0, "historical capacity mode allowed explicitly");

  Check(!Money::FromRupees(std::numeric_limits<double>::quiet_NaN()).valid(),
        "invalid conversion does not produce valid money");
}

void TestHighWaterAndMoneyBounds() {
  Portfolio portfolio(Money::FromRupees(500.0));
  std::string error;
  Check(portfolio.Buy("X",
                      1,
                      Money::FromRupees(100.0),
                      EstimateCosts(Money::FromRupees(100.0), false, true, 0.0),
                      &error),
        "high-water fixture buy");
  Check(portfolio.MarkToMarket("X", Money::FromRupees(120.0), &error),
        "high-water fixture mark");
  const Money peak_before = portfolio.ledger().peak_equity;
  Check(
      portfolio.Sell("X",
                     1,
                     Money::FromRupees(120.0),
                     EstimateCosts(Money::FromRupees(120.0), false, false, 0.0),
                     &error),
      "high-water fixture profitable close");
  Check(portfolio.ledger().peak_equity >= peak_before,
        "profitable close does not leave peak below equity");
  Check(portfolio.drawdown().paise() >= 0, "drawdown is never negative");

  Money parsed;
  Check(Money::TryFromRupees(123.45, &parsed) && parsed.paise() == 12345,
        "checked rupee conversion");
  Check(
      !Money::TryFromRupees(std::numeric_limits<double>::quiet_NaN(), &parsed),
      "NaN money rejected");
  Check(!Money::TryFromRupees(std::numeric_limits<double>::infinity(), &parsed),
        "infinite money rejected");
  Check(!Money::TryFromRupees(1e20, &parsed), "out-of-range money rejected");
}

void TestDynamicSizing() {
  const Config config = TestConfig();
  SizingInput input;
  input.price = Money::FromRupees(100.0);
  input.volatility = 0.02;
  input.available_depth = 1000;

  Portfolio small(config.initial_capital);
  const SizingResult small_result = SizePosition(config, small, input);
  Check(small_result.quantity >= 1, "₹500 portfolio can size one share");

  Portfolio large(Money::FromRupees(5000.0));
  const SizingResult large_result = SizePosition(config, large, input);
  Check(large_result.quantity > small_result.quantity,
        "sizing uses current equity rather than initial capital");

  Candle down;
  down.date = "2026-11-25";
  down.open = 100.0;
  down.high = 100.0;
  down.low = 80.0;
  down.close = 80.0;
  Check(large.Buy("DD",
                  10,
                  Money::FromRupees(100.0),
                  EstimateCosts(Money::FromRupees(1000.0), false, true, 0.0),
                  nullptr),
        "drawdown fixture position opened");
  large.MarkToMarket("DD", Money::FromRupees(80.0));
  const SizingResult after_drawdown = SizePosition(config, large, input);
  Check(after_drawdown.quantity <= large_result.quantity,
        "drawdown reduces position size");

  Portfolio broke(Money::FromRupees(60.0));
  const SizingResult broke_result = SizePosition(config, broke, input);
  Check(broke_result.quantity == 0, "insufficient cash returns NO TRADE");
  Check(broke_result.reason.find("budget") != std::string::npos,
        "NO TRADE reason is explicit");
}

void TestSizingConstraints() {
  const Config config = TestConfig();
  Portfolio rich(Money::FromRupees(100000.0));
  SizingInput input;
  input.price = Money::FromRupees(80.0);  // Executable ask, not LTP.
  input.stop_distance = 0.05;
  input.available_depth = 500;
  input.current_exposure = Money::FromRupees(0.0);
  const SizingResult deep = SizePosition(config, rich, input);
  Check(deep.quantity == 5, "ask depth participation caps quantity");

  input.available_depth = 100000;
  const SizingResult unrestricted = SizePosition(config, rich, input);
  Check(unrestricted.quantity > deep.quantity,
        "larger executable depth permits more quantity");
  Check(unrestricted.notional.paise() ==
            input.price.paise() * unrestricted.quantity,
        "notional uses intended execution price");

  input.stop_distance = 0.50;
  const SizingResult wide_stop = SizePosition(config, rich, input);
  Check(wide_stop.quantity < unrestricted.quantity,
        "stop distance controls risk-based quantity");

  Portfolio poor(Money::FromRupees(95.0));
  SizingInput reserve_input;
  reserve_input.price = Money::FromRupees(90.0);
  reserve_input.stop_distance = 0.05;
  reserve_input.available_depth = 1000;
  const SizingResult reserved = SizePosition(config, poor, reserve_input);
  Check(reserved.quantity == 0, "cash reserve is preserved after costs");

  SizingInput tick_input = input;
  tick_input.price = Money::FromRupees(80.01);
  tick_input.tick_size = 1.0;
  const SizingResult bad_tick = SizePosition(config, rich, tick_input);
  Check(bad_tick.quantity == 0, "tick-size violation is rejected");

  Portfolio exposed(Money::FromRupees(100000.0));
  SizingInput exposure_input = input;
  exposure_input.available_depth = 100000;
  exposure_input.current_exposure = Money::FromRupees(79900.0);
  const SizingResult capped = SizePosition(config, exposed, exposure_input);
  Check(capped.quantity <= 1, "existing exposure reduces allowance");
}

void TestExecutionSemantics() {
  Candle gap_stop;
  gap_stop.date = "2026-11-25";
  gap_stop.open = 100.0;
  gap_stop.high = 101.0;
  gap_stop.low = 90.0;
  gap_stop.close = 99.0;
  Check(ConservativeStopFill(100.0, gap_stop).paise() == 9500,
        "stop crossing with recovery close fills at stop, not open");

  Candle gap_down;
  gap_down.date = "2026-11-26";
  gap_down.open = 90.0;
  gap_down.high = 92.0;
  gap_down.low = 85.0;
  gap_down.close = 88.0;
  Check(ConservativeStopFill(100.0, gap_down).paise() == 9000,
        "gap-down stop fills at the open");

  std::vector<Candle> series;
  for (const char* date : {"2026-01-01", "2026-01-02", "2026-01-05"}) {
    Candle candle;
    candle.date = date;
    candle.open = 100.0;
    candle.high = 101.0;
    candle.low = 99.0;
    candle.close = 100.0;
    candle.volume = 1000.0;
    series.push_back(candle);
  }
  Check(NextSessionIndex(series, "2026-01-01") == 1,
        "next session uses the instrument's own calendar");
  Check(NextSessionIndex(series, "2026-01-02") == 2,
        "weekend gap is skipped correctly");
  Check(NextSessionIndex(series, "2026-01-05") == series.size(),
        "no session after final date");

  std::vector<Candle> volumes;
  for (int i = 0; i < 30; ++i) {
    Candle candle;
    candle.date = "2026-02-" + std::to_string(i + 1);
    candle.volume = 1000.0;
    volumes.push_back(candle);
  }
  volumes.push_back(volumes[29]);
  volumes[30].volume = 100000000.0;  // Huge volume on the execution day.
  Check(PriorAverageVolume(volumes, 30, 20) == 1000.0,
        "execution-day volume does not leak into the decision");
}

void TestKdbxGate() {
  const KdbxStatus status = KdbxClient::Detect();
  Check(!status.detail.empty(), "kdbx detect returns a status");
  Check(status.detail.size() > 0, "kdbx status explains availability");
  KdbxConfig disabled = KdbxConfig();
  disabled.enabled = false;
  KdbxClient client(disabled);
  std::string error;
  Check(!client.Connect(&error), "disabled kdbx client cannot connect");
  Check(!error.empty(), "disabled kdbx reports why");
  std::string output;
  Check(!client.QueryJson(".quant.countsJson", &output, &error),
        "kdbx query fails closed when disabled");
  Check(!client.IngestQuote(Quote(), 1, "x", &error),
        "kdbx write fails closed when disabled");
  Check(!client.QueryJson("1+1", &output, &error),
        "arbitrary q expressions are not exposed");

  Quote synthetic = GoodQuote();
  synthetic.source = Provider::kSynthetic;
  std::string source_error;
  Check(!client.IngestQuote(synthetic, 2, "synthetic", &source_error) &&
            source_error.find("synthetic") != std::string::npos &&
            !client.connected(),
        "kdbx rejects synthetic source before connecting to q");
  Quote unknown = GoodQuote();
  unknown.source = Provider::kUnknown;
  Check(!client.IngestQuote(unknown, 3, "unknown", &source_error) &&
            source_error.find("unknown") != std::string::npos &&
            !client.connected(),
        "kdbx rejects unknown source before connecting to q");
  Quote out_of_range = GoodQuote();
  out_of_range.source = static_cast<Provider>(99);
  Check(!client.IngestQuote(out_of_range, 4, "out-of-range", &source_error) &&
            source_error.find("not an allowed provider") != std::string::npos &&
            !client.connected(),
        "kdbx rejects out-of-range provider before connecting to q");
  Quote no_identity = GoodQuote();
  no_identity.canonical_instrument_id.clear();
  Check(!client.IngestQuote(no_identity, 5, "no-id", &source_error) &&
            source_error.find("canonical") != std::string::npos &&
            !client.connected(),
        "kdbx rejects missing canonical id before connecting to q");
}

#ifdef QUANT_HAS_KDBX
void TestKdbxIsolatedAdmission() {
  // Compiled regression probe for native KDBX builds. Point QUANT_TEST_Q_PORT
  // (and optionally QUANT_TEST_Q_HOST) at an isolated q instance whose id
  // starts with "quant-test-". Without one, report NOT_OBSERVED rather than
  // claiming a runtime result that portable CI cannot supply.
  const char* port_text = std::getenv("QUANT_TEST_Q_PORT");
  if (port_text == nullptr || std::atoi(port_text) <= 0) {
    std::cout << "KDBX isolated admission probe: NOT_OBSERVED "
                 "(QUANT_TEST_Q_PORT not set)\n";
    return;
  }
  KdbxConfig config;
  const char* host_text = std::getenv("QUANT_TEST_Q_HOST");
  config.host = host_text == nullptr ? "127.0.0.1" : host_text;
  config.port = std::atoi(port_text);
  KdbxClient client(config);
  Quote synthetic = GoodQuote();
  synthetic.source = Provider::kSynthetic;
  synthetic.canonical_instrument_id = "NSE-CASH-SELFTEST";
  synthetic.quality = "SELFTEST";
  std::string error;
  Check(!client.IngestQuote(synthetic, 1, "probe-before", &error) &&
            error.find("synthetic") != std::string::npos,
        "native kdbx refuses synthetic before isolated test mode");
  std::string report;
  Check(client.SelfTest(&report, &error),
        "isolated self-test enables test mode and ingests synthetic fixtures");
  Check(!client.IngestQuote(synthetic, 2, "probe-after", &error) &&
            error.find("synthetic") != std::string::npos,
        "native kdbx refuses synthetic after self-test resets test mode");
}
#endif

void TestCsv() {
  const std::string path = TempPath("candles.csv");
  WriteTextFile(path,
                "date,open,high,low,close,volume\n"
                "2025-01-03,103,105,102,104,1000\n"
                "2025-01-02,101,104,100,103,900\n");
  std::vector<Candle> candles;
  std::string error;
  Check(ReadCsvCandles(path, &candles, &error), "csv reads");
  Check(candles.size() == 2, "csv row count");
  Check(candles[0].date < candles[1].date, "csv sorted by date");
  Near(candles[0].close, 103.0, 1e-9, "csv close value");
}

}  // namespace
}  // namespace quant

using namespace quant;

RiskSnapshot SnapshotFromState(const DailyRiskState& state,
                               const std::string& journal_path) {
  RiskSnapshot snapshot;
  snapshot.account_id = "PRIMARY";
  snapshot.session_id = state.date;
  snapshot.policy_version = state.policy_version;
  snapshot.journal_sequence = state.journal_sequence;
  snapshot.starting_equity_paise = state.starting_equity.paise();
  snapshot.current_equity_paise = state.current_equity.paise();
  snapshot.peak_equity_paise = state.peak_equity.paise();
  snapshot.low_equity_paise = state.low_equity.paise();
  snapshot.realized_pnl_paise = state.realized_pnl.paise();
  snapshot.unrealized_pnl_paise = state.unrealized_pnl.paise();
  snapshot.halted = state.halted;
  snapshot.halt_reason = state.halt_reason;
  std::string identity_error;
  Journal identity_journal;
  if (identity_journal.Open(journal_path, &identity_error)) {
    const auto events = identity_journal.Replay(&identity_error);
    identity_journal.Close();
    FillRiskCheckpointIdentity(&snapshot, events, &identity_error);
  }
  return snapshot;
}

class RecordingPublisher : public MarketDataPublisher {
 public:
  bool PublishQuote(const Quote& quote,
                    uint64_t sequence,
                    const std::string& event_id,
                    std::string* error) override {
    if (fail_after >= 0 && quotes >= static_cast<size_t>(fail_after)) {
      if (error)
        *error = "injected publisher failure";
      return false;
    }
    ++quotes;
    last_sequence = sequence;
    last_event_id = event_id;
    last_symbol = quote.symbol;
    last_quote = quote;
    saw_quote = true;
    return true;
  }
  bool PublishBar(const Candle& candle,
                  const std::string& symbol,
                  const std::string& canonical_instrument_id,
                  std::string* error) override {
    if (fail_after >= 0 && bars >= static_cast<size_t>(fail_after)) {
      if (error)
        *error = "injected publisher failure";
      return false;
    }
    ++bars;
    last_symbol = symbol;
    last_close = candle.close;
    last_bar_canonical_id = canonical_instrument_id;
    return true;
  }
  size_t quotes = 0;
  size_t bars = 0;
  int fail_after = -1;
  uint64_t last_sequence = 0;
  std::string last_event_id;
  std::string last_symbol;
  double last_close = 0.0;
  std::string last_bar_canonical_id;
  Quote last_quote;
  bool saw_quote = false;
};

void TestSourceAdmissibleGate() {
  std::string reason;
  const Quote quote = GoodQuote();
  Check(SourceAdmissible(quote, &reason), "trusted quote is admissible");
  for (Provider source :
       {Provider::kFyers, Provider::kUpstox, Provider::kZerodha}) {
    Quote allowed = quote;
    allowed.source = source;
    Check(SourceAdmissible(allowed, &reason), "allowed provider is admissible");
  }
  Quote synthetic = quote;
  synthetic.source = Provider::kSynthetic;
  Check(!SourceAdmissible(synthetic, &reason) &&
            reason.find("synthetic") != std::string::npos,
        "synthetic source is refused with a precise reason");
  Quote unknown = quote;
  unknown.source = Provider::kUnknown;
  Check(!SourceAdmissible(unknown, &reason) &&
            reason.find("unknown") != std::string::npos,
        "unknown source is refused with a precise reason");
  Quote out_of_range = quote;
  out_of_range.source = static_cast<Provider>(99);
  Check(!SourceAdmissible(out_of_range, &reason) &&
            reason.find("not an allowed provider") != std::string::npos,
        "out-of-range provider enum is refused with a precise reason");
  Quote no_id = quote;
  no_id.canonical_instrument_id.clear();
  Check(!SourceAdmissible(no_id, &reason) &&
            reason.find("canonical") != std::string::npos,
        "missing canonical identity is refused with a precise reason");
  for (VolumeValidity validity : {VolumeValidity::kMissing,
                                  VolumeValidity::kInvalid,
                                  VolumeValidity::kUnknown}) {
    Quote unverified = quote;
    unverified.volume_validity = validity;
    Check(!SourceAdmissible(unverified, &reason) &&
              reason.find("volume") != std::string::npos,
          "unverified volume is refused with a precise reason");
  }
  Quote bad_last = quote;
  bad_last.last = std::numeric_limits<double>::quiet_NaN();
  Check(!SourceAdmissible(bad_last, &reason) &&
            reason.find("last price") != std::string::npos,
        "non-finite last price is refused with a precise reason");
  Quote zero_bid = quote;
  zero_bid.bid = 0.0;
  Check(!SourceAdmissible(zero_bid, &reason) &&
            reason.find("bid price") != std::string::npos,
        "non-positive bid price is refused with a precise reason");
  Quote bad_ask = quote;
  bad_ask.ask = -1.0;
  Check(!SourceAdmissible(bad_ask, &reason) &&
            reason.find("ask price") != std::string::npos,
        "non-positive ask price is refused with a precise reason");
  Quote bad_exchange_time = quote;
  bad_exchange_time.exchange_timestamp_ms = 0;
  Check(!SourceAdmissible(bad_exchange_time, &reason) &&
            reason.find("timestamp") != std::string::npos,
        "missing exchange timestamp is refused with a precise reason");
  Quote bad_provider_time = quote;
  bad_provider_time.provider_timestamp_ms = 0;
  Check(!SourceAdmissible(bad_provider_time, &reason) &&
            reason.find("freshness unknown") != std::string::npos,
        "missing provider timestamp is refused with a precise reason");
  Quote bad_receive_time = quote;
  bad_receive_time.receive_timestamp_ms = 0;
  Check(!SourceAdmissible(bad_receive_time, &reason) &&
            reason.find("receive timestamp") != std::string::npos,
        "missing receive timestamp is refused with a precise reason");
  Quote inverted = quote;
  inverted.ask = inverted.bid - 0.01;
  Check(!SourceAdmissible(inverted, &reason) &&
            reason.find("at least the bid") != std::string::npos,
        "inverted book is refused with a precise reason");
  Quote bad_volume = quote;
  bad_volume.volume = -1.0;
  Check(!SourceAdmissible(bad_volume, &reason) &&
            reason.find("volume") != std::string::npos,
        "negative volume is refused with a precise reason");
  Quote nan_volume = quote;
  nan_volume.volume = std::numeric_limits<double>::quiet_NaN();
  Check(!SourceAdmissible(nan_volume, &reason) &&
            reason.find("volume") != std::string::npos,
        "non-finite volume is refused with a precise reason");

  // Isolated test admission is narrow and never a production relaxation.
  Quote fixture = quote;
  fixture.source = Provider::kSynthetic;
  fixture.canonical_instrument_id = "NSE-CASH-SELFTEST";
  fixture.quality = "SELFTEST";
  Check(!SourceAdmissible(fixture, &reason),
        "SELFTEST-marked synthetic quote is refused by the production gate");
  Check(IsolatedTestAdmissibleQuote(fixture),
        "SELFTEST fixture satisfies the narrow predicate");
  Check(SourceAdmissible(fixture, &reason, true),
        "isolated test mode admits a marked synthetic fixture");
  Quote benchmark_fixture = fixture;
  benchmark_fixture.canonical_instrument_id = "NSE-CASH-BENCHMARK";
  Check(SourceAdmissible(benchmark_fixture, &reason, true),
        "isolated test mode admits a marked benchmark fixture");
  Quote unmarked = fixture;
  unmarked.quality = "ok";
  Check(!SourceAdmissible(unmarked, &reason, true),
        "missing SELFTEST marker defeats isolated admission");
  Quote wrong_id = fixture;
  wrong_id.canonical_instrument_id = kFixtureCanonicalId;
  Check(!SourceAdmissible(wrong_id, &reason, true),
        "production canonical id defeats isolated admission");
  Quote test_unknown = fixture;
  test_unknown.source = Provider::kUnknown;
  Check(!SourceAdmissible(test_unknown, &reason, true),
        "unknown source stays refused in isolated test mode");
  Quote test_out_of_range = fixture;
  test_out_of_range.source = static_cast<Provider>(99);
  Check(!SourceAdmissible(test_out_of_range, &reason, true),
        "invalid provider enum stays refused in isolated test mode");
  Quote test_bad_volume = fixture;
  test_bad_volume.volume = std::numeric_limits<double>::quiet_NaN();
  Check(!SourceAdmissible(test_bad_volume, &reason, true),
        "bad volume stays refused in isolated test mode");
  Quote test_bad_time = fixture;
  test_bad_time.provider_timestamp_ms = 0;
  Check(!SourceAdmissible(test_bad_time, &reason, true),
        "bad timestamp stays refused in isolated test mode");
}

void TestJournalReplaySourceBoundary() {
  const int64_t now = NowMs();
  const auto quote_payload = [now](Provider source,
                                   bool include_source,
                                   bool include_validity = true) {
    Json::Object payload;
    payload["symbol"] = Json::String("AAA");
    payload["canonical_instrument_id"] = Json::String(kFixtureCanonicalId);
    payload["provider_key"] = Json::String("UPSTOX:AAA");
    if (include_source)
      payload["source"] = Json::Number(static_cast<int64_t>(source));
    payload["last"] = Json::Number(100.0);
    payload["bid"] = Json::Number(99.9);
    payload["ask"] = Json::Number(100.1);
    payload["volume"] = Json::Number(1000.0);
    if (include_validity) {
      payload["volume_validity"] =
          Json::Integer(static_cast<int64_t>(VolumeValidity::kValid));
    }
    payload["exchange_timestamp_ms"] = Json::Integer(now - 1000);
    payload["provider_timestamp_ms"] = Json::Integer(now - 900);
    payload["receive_timestamp_ms"] = Json::Integer(now - 800);
    payload["quality"] = Json::String("ok");
    return Json::ObjectValue(payload).Dump();
  };
  const auto candle_payload = [](Provider source, bool include_source = true) {
    Json::Object payload;
    payload["symbol"] = Json::String("AAA");
    payload["canonical_instrument_id"] = Json::String(kFixtureCanonicalId);
    if (include_source)
      payload["source"] = Json::Number(static_cast<int64_t>(source));
    payload["date"] = Json::String("2026-11-26");
    payload["open"] = Json::Number(100.0);
    payload["high"] = Json::Number(102.0);
    payload["low"] = Json::Number(99.0);
    payload["close"] = Json::Number(101.0);
    payload["volume"] = Json::Number(1000.0);
    return Json::ObjectValue(payload).Dump();
  };
  const auto expect_blocked = [](const std::string& label,
                                 const std::string& payload,
                                 EventType type,
                                 int64_t timestamp_ms,
                                 const std::string& reason_fragment) {
    const std::string path = TempPath("replay_boundary_" + label + ".jnl");
    std::remove(path.c_str());
    std::string error;
    Journal journal;
    Check(journal.Open(path, &error), label + " journal opens");
    Event event;
    event.type = type;
    event.timestamp_ms = timestamp_ms;
    event.payload = payload;
    // Bypass IngestQuote here: a hand-appended journal entry must not become
    // publishable by skipping the ingestion boundary.
    Check(journal.Append(&event, &error), label + " event appended directly");
    MarketDataPipeline pipeline(&journal);
    RecordingPublisher publisher;
    const PipelineResult result =
        pipeline.Publish(KdbxCheckpoint(), &publisher, &error);
    Check(result.status == PipelineStatus::kFailed && publisher.quotes == 0 &&
              publisher.bars == 0 && !publisher.saw_quote &&
              error.find(reason_fragment) != std::string::npos,
          label + " refused before reaching the publisher");
    journal.Close();
    std::remove(path.c_str());
  };
  expect_blocked("quote_synthetic",
                 quote_payload(Provider::kSynthetic, true),
                 EventType::kQuote,
                 now,
                 "synthetic");
  expect_blocked("quote_unknown",
                 quote_payload(Provider::kUnknown, true),
                 EventType::kQuote,
                 now,
                 "unknown");
  expect_blocked("quote_out_of_range",
                 quote_payload(static_cast<Provider>(99), true),
                 EventType::kQuote,
                 now,
                 "not an allowed provider");
  expect_blocked("quote_missing_source",
                 quote_payload(Provider::kUnknown, false),
                 EventType::kQuote,
                 now,
                 "unknown");
  expect_blocked("quote_missing_volume_validity",
                 quote_payload(Provider::kUpstox, true, false),
                 EventType::kQuote,
                 now,
                 "volume");
  expect_blocked("candle_synthetic",
                 candle_payload(Provider::kSynthetic),
                 EventType::kCandle,
                 now,
                 "synthetic");
  expect_blocked("candle_unknown",
                 candle_payload(Provider::kUnknown),
                 EventType::kCandle,
                 now,
                 "unknown");
  expect_blocked("candle_missing_source",
                 candle_payload(Provider::kUpstox, false),
                 EventType::kCandle,
                 now,
                 "no source attribution");
}

void TestMarketDataPipeline() {
  const std::string path = TempPath("market_pipeline.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "pipeline journal opens");
  MarketDataPipeline pipeline(&journal);

  Quote invalid = GoodQuote(100.0);
  invalid.bid = 0.0;
  Check(!pipeline.IngestQuote(invalid, &error),
        "canonical quote rejects missing depth");
  Quote quote = GoodQuote(100.0);
  quote.symbol = "AAA";
  quote.provider_key = "UPSTOX:AAA";
  quote.exchange_timestamp_ms = 1000;
  quote.provider_timestamp_ms = 1001;
  quote.receive_timestamp_ms = 1002;
  Check(pipeline.IngestQuote(quote, &error), "canonical quote journalled");
  Quote bad_volume = quote;
  bad_volume.volume = std::numeric_limits<double>::quiet_NaN();
  Check(!pipeline.IngestQuote(bad_volume, &error),
        "non-finite quote volume rejected");
  Quote unknown_volume = quote;
  unknown_volume.volume_validity = VolumeValidity::kUnknown;
  Check(!pipeline.IngestQuote(unknown_volume, &error),
        "unknown volume cannot enter the durable pipeline");
  Candle candle;
  candle.date = "2026-11-26";
  candle.open = 100.0;
  candle.high = 102.0;
  candle.low = 99.0;
  candle.close = 101.0;
  candle.volume = 1000.0;
  candle.timestamp_ms = 1795754730000;
  Check(pipeline.IngestBar(
            candle, "AAA", kFixtureCanonicalId, Provider::kUpstox, &error),
        "canonical bar journalled");
  Candle bad_open = candle;
  bad_open.open = 90.0;  // below low of 99.
  Check(!pipeline.IngestBar(
            bad_open, "AAA", kFixtureCanonicalId, Provider::kUpstox, &error),
        "open outside high/low range rejected");
  Candle bad_date = candle;
  bad_date.date = "26/11/2026";
  Check(!pipeline.IngestBar(
            bad_date, "AAA", kFixtureCanonicalId, Provider::kUpstox, &error),
        "non-exchange date rejected");
  Candle impossible_date = candle;
  impossible_date.date = "2026-02-31";
  Check(!pipeline.IngestBar(impossible_date,
                            "AAA",
                            kFixtureCanonicalId,
                            Provider::kUpstox,
                            &error),
        "impossible calendar date rejected");
  Candle leap_date = candle;
  leap_date.date = "2024-02-29";
  Check(pipeline.IngestBar(
            leap_date, "AAA", kFixtureCanonicalId, Provider::kUpstox, &error),
        "leap day accepted");
  Candle synthetic_bar = candle;
  Check(!pipeline.IngestBar(synthetic_bar,
                            "AAA",
                            kFixtureCanonicalId,
                            Provider::kSynthetic,
                            &error),
        "synthetic source cannot enter the durable bar pipeline");

  Check(journal.Replay(&error).size() == 3,
        "journal holds exactly the committed market events");

  KdbxCheckpoint checkpoint;
  checkpoint.journal_watermark = 0;
  RecordingPublisher publisher;
  const PipelineResult first = pipeline.Publish(checkpoint, &publisher, &error);
  Check(first.status == PipelineStatus::kComplete,
        "pipeline publishes committed events");
  Check(publisher.quotes == 1 && publisher.bars == 2,
        "one quote and two bars projected");
  Check(publisher.last_sequence == 1 && !publisher.last_event_id.empty(),
        "event identity and sequence survive projection");
  Check(publisher.last_quote.canonical_instrument_id == kFixtureCanonicalId,
        "replayed quote keeps the exact canonical id");
  Check(publisher.last_bar_canonical_id == kFixtureCanonicalId,
        "replayed bar keeps the exact canonical id");

  Quote unidentified = quote;
  unidentified.canonical_instrument_id.clear();
  Check(!pipeline.IngestQuote(unidentified, &error) &&
            error.find("canonical") != std::string::npos,
        "quote without a canonical id is rejected at ingestion");
  Check(!pipeline.IngestBar(candle, "AAA", "", Provider::kUpstox, &error) &&
            error.find("canonical") != std::string::npos,
        "bar without a canonical id is rejected at ingestion");

  checkpoint.journal_watermark = 3;
  RecordingPublisher second_publisher;
  const PipelineResult second =
      pipeline.Publish(checkpoint, &second_publisher, &error);
  Check(second.status == PipelineStatus::kComplete && second.published == 0,
        "checkpoint watermark prevents duplicate publication");

  RecordingPublisher failing;
  failing.fail_after = 0;
  const PipelineResult failed =
      pipeline.Publish(KdbxCheckpoint(), &failing, &error);
  Check(failed.status == PipelineStatus::kFailed,
        "publisher failure propagates as FAILED");
  Check(std::string(PipelineStatusName(PipelineStatus::kFailed)) == "FAILED",
        "pipeline status names are stable");
  journal.Close();
}

void TestWallClockJournalReplay() {
  const std::string path = TempPath("wall_clock_replay.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "wall clock journal opens");
  MarketDataPipeline pipeline(&journal);
  Quote quote = GoodQuote(100.0);
  quote.symbol = "AAA";
  quote.provider_key = "UPSTOX:AAA";
  quote.exchange_timestamp_ms = 1795754730000;
  quote.provider_timestamp_ms = 1795754731000;
  quote.last_trade_timestamp_ms = 1795754730000;
  quote.receive_timestamp_ms = 4242;
  quote.receive_wall_clock_ms = 1795754730123;
  Check(pipeline.IngestQuote(quote, &error),
        "quote with wall clock receipt journalled");
  journal.Close();

  Journal reopened;
  Check(reopened.Open(path, &error), "journal reopened after close");
  MarketDataPipeline replay(&reopened);
  RecordingPublisher publisher;
  const PipelineResult result =
      replay.Publish(KdbxCheckpoint(), &publisher, &error);
  Check(result.status == PipelineStatus::kComplete && publisher.saw_quote,
        "quote replayed after journal reopen");
  const Quote& restored = publisher.last_quote;
  Check(restored.receive_wall_clock_ms == 1795754730123,
        "wall clock receipt survives journal round trip");
  Check(restored.provider_timestamp_ms == 1795754731000 &&
            restored.exchange_timestamp_ms == 1795754730000 &&
            restored.last_trade_timestamp_ms == 1795754730000,
        "market event timestamps unchanged by replay");
  Check(restored.receive_timestamp_ms == 4242 &&
            restored.receive_timestamp_ms != restored.receive_wall_clock_ms,
        "monotonic receipt preserved and not presented as UTC");
  Check(restored.volume_validity == VolumeValidity::kValid,
        "volume validity state survives journal replay");
  reopened.Close();

  const std::string legacy_path = TempPath("wall_clock_legacy.jnl");
  std::remove(legacy_path.c_str());
  Journal legacy;
  Check(legacy.Open(legacy_path, &error), "legacy journal opens");
  Json::Object payload;
  payload["symbol"] = Json::String("AAA");
  payload["canonical_instrument_id"] = Json::String(kFixtureCanonicalId);
  payload["provider_key"] = Json::String("UPSTOX:AAA");
  payload["source"] = Json::Number(static_cast<int>(Provider::kUpstox));
  payload["last"] = Json::Number(100.0);
  payload["bid"] = Json::Number(99.9);
  payload["ask"] = Json::Number(100.1);
  payload["bid_qty"] = Json::Integer(1000);
  payload["ask_qty"] = Json::Integer(1000);
  // A legacy zero count is only replayable when the payload explicitly marks
  // the count verified; missing validity is refused at publication.
  payload["volume"] = Json::Number(0.0);
  payload["volume_validity"] =
      Json::Integer(static_cast<int64_t>(VolumeValidity::kValid));
  payload["exchange_timestamp_ms"] = Json::Integer(1795754730000);
  payload["provider_timestamp_ms"] = Json::Integer(1795754731000);
  payload["last_trade_timestamp_ms"] = Json::Integer(1795754730000);
  payload["receive_timestamp_ms"] = Json::Integer(4242);
  payload["quality"] = Json::String("ok");
  Event legacy_event;
  legacy_event.type = EventType::kQuote;
  legacy_event.payload = Json::ObjectValue(payload).Dump();
  Check(legacy.Append(&legacy_event, &error),
        "legacy quote without wall clock appended");
  legacy.Close();
  Journal legacy_reopened;
  Check(legacy_reopened.Open(legacy_path, &error), "legacy journal reopens");
  MarketDataPipeline legacy_replay(&legacy_reopened);
  RecordingPublisher legacy_publisher;
  const PipelineResult legacy_result =
      legacy_replay.Publish(KdbxCheckpoint(), &legacy_publisher, &error);
  Check(legacy_result.status == PipelineStatus::kComplete &&
            legacy_publisher.saw_quote,
        "legacy quote still replays");
  Check(legacy_publisher.last_quote.receive_wall_clock_ms == 0,
        "legacy event restores unknown wall clock as zero");
  Check(legacy_publisher.last_quote.volume_validity == VolumeValidity::kValid &&
            legacy_publisher.last_quote.volume == 0.0,
        "explicitly verified zero volume survives replay unchanged");
  Check(legacy_publisher.last_quote.last == 100.0 &&
            legacy_publisher.last_quote.bid == 99.9,
        "legacy price information survives replay");
  Check(legacy_publisher.last_quote.source == Provider::kUpstox,
        "legacy replay retains the recorded provider source");
  Check(legacy_publisher.last_quote.canonical_instrument_id ==
            kFixtureCanonicalId,
        "legacy event canonical identity survives replay");

  Json::Object unidentified_payload;
  for (const auto& [field, value] : payload) {
    if (field != "canonical_instrument_id")
      unidentified_payload[field] = value;
  }
  Event unidentified;
  unidentified.type = EventType::kQuote;
  unidentified.payload = Json::ObjectValue(unidentified_payload).Dump();
  Journal missing_id;
  Check(missing_id.Open(TempPath("missing_canonical_id.jnl"), &error),
        "missing-identity journal opens");
  Check(missing_id.Append(&unidentified, &error),
        "event without canonical identity is journalled for replay rejection");
  MarketDataPipeline missing_replay(&missing_id);
  RecordingPublisher missing_publisher;
  const PipelineResult rejected =
      missing_replay.Publish(KdbxCheckpoint(), &missing_publisher, &error);
  Check(rejected.status == PipelineStatus::kFailed &&
            !missing_publisher.saw_quote &&
            error.find("canonical") != std::string::npos,
        "canonical event without a canonical id fails closed on replay");
  missing_id.Close();
  legacy_reopened.Close();
}

void TestMarketDataSourceAdmissibility() {
  const Config config = TestConfig();
  const FeatureSet features = ComputeFeatures(SyntheticCandles(150));
  const Signal signal = GoodSignal(features);
  const int64_t now = NowMs();
  Portfolio portfolio(config.initial_capital);
  const Quote verified = GoodQuote(100.0);
  RiskEngine risk(config);
  Check(risk.Evaluate(signal, verified, portfolio, now).approved,
        "explicit provider source is admissible");

  Quote synthetic = verified;
  synthetic.source = Provider::kSynthetic;
  synthetic.provider_key = "UPSTOX:TEST";
  synthetic.receive_timestamp_ms = 1000;
  const RiskDecision synthetic_decision =
      risk.Evaluate(signal, synthetic, portfolio, now);
  Check(!synthetic_decision.approved &&
            synthetic_decision.reason.find("synthetic") != std::string::npos,
        "synthetic quote is rejected with an explicit reason");
  Quote unknown = verified;
  unknown.source = Provider::kUnknown;
  unknown.provider_key = "UPSTOX:TEST";
  unknown.receive_timestamp_ms = 1000;
  const RiskDecision unknown_decision =
      risk.Evaluate(signal, unknown, portfolio, now);
  Check(!unknown_decision.approved &&
            unknown_decision.reason.find("unknown") != std::string::npos,
        "unattributed quote is rejected with an explicit reason");

  const std::string path = TempPath("source_admissibility.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "source admissibility journal opens");
  PaperBroker broker(config,
                     &journal,
                     std::make_shared<Portfolio>(Money::FromRupees(100000.0)));
  PaperOrder* order = TestIntent(
      broker, "TEST", OrderSide::kBuy, 1, Money::FromRupees(100.0), &error);
  Check(order != nullptr, "source admissibility order created");
  order->instrument_key = "INSTRUMENT-TEST";
  Config authority_config = config;
  authority_config.max_participation_fraction = 1.0;
  RiskEngine authority(authority_config, std::make_shared<DailyRiskState>());
  Portfolio deep(Money::FromRupees(1000000.0));
  const RiskAuthorization approved =
      authority.Authorize(signal, verified, deep, *order, now);
  Check(approved.valid(), "provider-sourced quote issues authorization");
  std::string snapshot_error;
  Check(approved.VerifyMarketDataSnapshot(verified, &snapshot_error),
        "authorized market snapshot still verifies");
  Check(!approved.VerifyMarketDataSnapshot(synthetic, &snapshot_error) &&
            snapshot_error.find("synthetic") != std::string::npos,
        "synthetic market snapshot cannot satisfy authorization");
  Check(!authority.Authorize(signal, synthetic, deep, *order, now).valid(),
        "authorization built from a synthetic quote is refused");

  MarketDataPipeline pipeline(&journal);
  Check(!pipeline.IngestQuote(synthetic, &error) &&
            error.find("synthetic") != std::string::npos,
        "synthetic quote cannot enter the durable pipeline");
  Check(!pipeline.IngestQuote(unknown, &error) &&
            error.find("unknown") != std::string::npos,
        "unattributed quote cannot enter the durable pipeline");
  Quote fyers = verified;
  fyers.source = Provider::kFyers;
  fyers.provider_key = "FYERS:TEST";
  fyers.receive_timestamp_ms = 1000;
  Check(pipeline.IngestQuote(fyers, &error),
        "provider-labelled quote is journalled");
  journal.Close();

  Journal replay_journal;
  Check(replay_journal.Open(path, &error), "source journal reopens");
  MarketDataPipeline replay(&replay_journal);
  RecordingPublisher publisher;
  const PipelineResult result =
      replay.Publish(KdbxCheckpoint(), &publisher, &error);
  Check(result.status == PipelineStatus::kComplete && publisher.saw_quote,
        "provider-labelled quote replays");
  Check(publisher.last_quote.source == Provider::kFyers,
        "journal replay retains the recorded source");
  replay_journal.Close();
}

void TestRawUniverseCensus() {
  std::vector<Json> raw;
  auto add = [&raw](const std::string& segment,
                    const std::string& instrument_type,
                    const std::string& symbol,
                    const std::string& key,
                    const std::string& security_type,
                    double tick_size) {
    Json::Object item;
    item["segment"] = Json::String(segment);
    item["instrument_type"] = Json::String(instrument_type);
    item["trading_symbol"] = Json::String(symbol);
    item["instrument_key"] = Json::String(key);
    item["security_type"] = Json::String(security_type);
    item["tick_size"] = Json::Number(tick_size);
    raw.push_back(Json::ObjectValue(item));
  };
  add("NSE_EQ", "EQ", "SUP", "NSE_EQ|ISUP", "NORMAL", 0.05);
  add("NSE_EQ", "EQ", "SUSP", "NSE_EQ|ISUSP", "NORMAL", 0.05);
  add("NSE_FNO", "OPT", "OPT", "NSE_FNO|IOPT", "NORMAL", 0.05);
  add("NSE_INDEX", "INDEX", "IDX", "NSE_INDEX|IIDX", "NORMAL", 0.05);
  add("NSE_EQ", "EQ", "DUP", "NSE_EQ|IDUP", "NORMAL", 0.05);
  add("NSE_EQ", "EQ", "DUP", "NSE_EQ|IDUP2", "NORMAL", 0.05);
  add("NSE_EQ", "EQ", "BAD", "NSE_EQ|IBAD", "NORMAL", 0.0);
  add("NSE_EQ", "EQ", "SME", "NSE_EQ|ISME", "SME", 0.05);
  Json::Object no_key;
  no_key["segment"] = Json::String("NSE_EQ");
  no_key["instrument_type"] = Json::String("EQ");
  no_key["trading_symbol"] = Json::String("NOKEY");
  raw.push_back(Json::ObjectValue(no_key));
  raw.push_back(Json::String("unparseable"));

  const Json raw_json = Json::Array(raw);
  const UniverseCensus census =
      BuildRawUniverseCensus(raw_json, {"NSE_EQ|ISUSP"});
  Check(census.reconciles(), "raw census reconciles to every record received");
  Check(census.records_received == 10 && census.records_parsed == 8,
        "raw census counts received and parsed records exactly");
  Check(census.records_supported == 2 && census.records_ambiguous == 1 &&
            census.records_invalid == 1 && census.records_quarantined == 1 &&
            census.records_unmapped == 2,
        "raw census assigns one exact disposition per record");
  Check(census.records_out_of_scope == 3,
        "non-equity records are out_of_scope, never silently dropped");
  Check(census.records_supported + census.records_ambiguous +
                census.records_invalid + census.records_out_of_scope +
                census.records_quarantined + census.records_unmapped ==
            census.records_received,
        "raw dispositions sum to records_received");
}

void TestFullUniverseHistory() {
  Config config = TestConfig();
  config.universe_limit = 2;
  std::vector<Instrument> instruments;
  for (int i = 0; i < 5; ++i) {
    Instrument instrument;
    instrument.symbol = "EQ" + std::to_string(i);
    instrument.provider_key = "NSE_EQ|INE00" + std::to_string(i);
    instrument.isin = "INE00" + std::to_string(i);
    instrument.exchange = "NSE";
    instrument.security_type = "NORMAL";
    instrument.instrument_class = InstrumentClass::kEquity;
    instrument.tick_size = 0.05;
    instrument.eligible = true;
    instruments.push_back(instrument);
  }
  const std::vector<Instrument> targets = HistoryTargets(instruments);
  Check(targets.size() == instruments.size(),
        "full eligible universe is targeted beyond the display cap");
  const UniverseCensus census = BuildUniverseCensus(instruments);
  Check(census.reconciles(), "census reconciles to input");
  Check(census.records_received == instruments.size() &&
            census.records_parsed == instruments.size() &&
            census.records_supported == instruments.size(),
        "all eligible equities are supported records");
  Check(census.records_unmapped == 0 && census.records_ambiguous == 0 &&
            census.records_invalid == 0 && census.records_out_of_scope == 0 &&
            census.records_quarantined == 0,
        "no adverse census dispositions");

  std::vector<Instrument> mixed = instruments;
  Instrument unmapped = instruments[0];
  unmapped.symbol = "NOKEY";
  unmapped.provider_key.clear();
  mixed.push_back(unmapped);
  Instrument ambiguous = instruments[0];
  ambiguous.symbol = "AMBIG";
  mixed.push_back(ambiguous);
  Instrument invalid = instruments[0];
  invalid.symbol = "BADTICK";
  invalid.provider_key = "NSE_EQ|BADTICK";
  invalid.tick_size = 0.0;
  mixed.push_back(invalid);
  Instrument out_of_scope = instruments[0];
  out_of_scope.symbol = "INDEX";
  out_of_scope.provider_key = "NSE_INDEX|Nifty 50";
  out_of_scope.instrument_class = InstrumentClass::kIndex;
  mixed.push_back(out_of_scope);
  Instrument quarantined = instruments[0];
  quarantined.symbol = "SUSP";
  quarantined.provider_key = "NSE_EQ|SUSP";
  quarantined.eligible = false;
  mixed.push_back(quarantined);
  const UniverseCensus mixed_census = BuildUniverseCensus(mixed);
  Check(mixed_census.reconciles(), "mixed census reconciles");
  Check(mixed_census.records_received == mixed.size(),
        "mixed census counts every input record");
  Check(mixed_census.records_unmapped == 1 &&
            mixed_census.records_ambiguous == 1 &&
            mixed_census.records_invalid == 1 &&
            mixed_census.records_out_of_scope == 1 &&
            mixed_census.records_quarantined == 1 &&
            mixed_census.records_supported == instruments.size(),
        "each adverse record has an explicit disposition");

  config.index_symbols.push_back("NIFTY 50");
  DatasetExpectations contract;
  PopulateHistoryContractIdentities(targets, config.index_symbols, &contract);
  Check(contract.symbols.size() == targets.size() + config.index_symbols.size(),
        "contract covers every target and configured index");
  bool keys_ok = true;
  for (const Instrument& instrument : targets) {
    const auto identity = contract.instrument_ids.find(instrument.symbol);
    const auto key = contract.storage_keys.find(instrument.symbol);
    if (identity->second.empty()) {
      keys_ok =
          keys_ok && key == contract.storage_keys.end() &&
          contract.identity_fallback_reasons.count(instrument.symbol) == 1;
    } else {
      keys_ok = keys_ok && key != contract.storage_keys.end() &&
                key->second == DatasetStorageKey(identity->second);
    }
  }
  Check(keys_ok, "every target has a storage key derived from its identity");
  Check(CanonicalInstrumentId("NSE", "NSE_EQ", "INE002A01018", "EQ") ==
            kFixtureCanonicalId,
        "canonical id matches the verified cross-language fixture");

  std::vector<Instrument> identified{targets.front()};
  identified[0].canonical_instrument_id = "NSE-CASH-TESTCANONICAL";
  identified[0].isin = "INE00999999";
  DatasetExpectations canonical_contract =
      TestDatasetExpectations({}, {"2026-01-01", "2026-01-02"});
  PopulateHistoryContractIdentities(identified, {}, &canonical_contract);
  Check(canonical_contract.instrument_ids.at(identified[0].symbol) ==
            identified[0].canonical_instrument_id,
        "canonical id, not ISIN, is the dataset identity");
  Check(canonical_contract.storage_keys.at(identified[0].symbol) ==
            DatasetStorageKey(identified[0].canonical_instrument_id),
        "dataset storage key is derived from the canonical id");
  Check(
      canonical_contract.identity_fallback_reasons.find(identified[0].symbol) ==
          canonical_contract.identity_fallback_reasons.end(),
      "canonical identity needs no fallback reason");
  Check(contract.identity_fallback_reasons.find(targets[1].symbol) !=
            contract.identity_fallback_reasons.end(),
        "missing canonical identity has an explicit rejection reason");
  Check(contract.storage_keys.find(targets[1].symbol) ==
            contract.storage_keys.end(),
        "missing canonical identity is not replaced by ISIN");
  Check(contract.identity_fallback_reasons.at("NIFTY 50") ==
            "index publication proof unavailable; dataset not keyable",
        "index publication lacks an admissible dataset identity");
  Check(contract.storage_keys.find("NIFTY 50") == contract.storage_keys.end(),
        "index alias is not used as a dataset storage key");
  std::string contract_error;
  Check(
      WriteDatasetContract(
          TempPath("canonical_contract"), canonical_contract, &contract_error),
      "contract with canonical identities is publishable: " + contract_error);

  const std::string url =
      HistoryRequestUrl("NSE_EQ|INE002A01018", "2026-11-29", "2024-11-29");
  Check(url ==
            "https://api.upstox.com/v3/historical-candle/"
            "NSE_EQ%7CINE002A01018/days/1/2026-11-29/2024-11-29",
        "history uses the documented V3 days/1 path");
  Check(std::string(kUnverifiedCalendarId) == "UNVERIFIED_OBSERVED",
        "calendar disposition is explicitly unverified");
  DatasetExpectations unverified;
  Check(!unverified.calendar_verified,
        "dataset expectations default the calendar to unverified");

  HistorySyncOutcome complete;
  complete.credentials_available = true;
  complete.sessions_present = true;
  complete.publication_ok = true;
  complete.calendar_verified = true;
  complete.expected = 3;
  complete.fetched = 3;
  std::string reason = "stale";
  Check(ResolveHistorySyncStatus(complete, &reason) ==
                HistorySyncStatus::kComplete &&
            reason.empty(),
        "fully fetched verified calendar is complete");
  HistorySyncOutcome unverified_calendar = complete;
  unverified_calendar.calendar_verified = false;
  Check(ResolveHistorySyncStatus(unverified_calendar, &reason) ==
                HistorySyncStatus::kPartial &&
            reason.find("UNVERIFIED") != std::string::npos,
        "unverified calendar caps success at partial with a reason");
  HistorySyncOutcome partial = unverified_calendar;
  partial.fetched = 2;
  Check(
      ResolveHistorySyncStatus(partial, &reason) == HistorySyncStatus::kPartial,
      "partial fetch is partial");
  HistorySyncOutcome failed = partial;
  failed.publication_ok = false;
  Check(ResolveHistorySyncStatus(failed, &reason) == HistorySyncStatus::kFailed,
        "publication failure is failed");
  HistorySyncOutcome no_sessions = complete;
  no_sessions.sessions_present = false;
  Check(ResolveHistorySyncStatus(no_sessions, &reason) ==
            HistorySyncStatus::kFailed,
        "missing sessions is failed");
  HistorySyncOutcome blocked;
  Check(
      ResolveHistorySyncStatus(blocked, &reason) == HistorySyncStatus::kBlocked,
      "missing credential is blocked");
  Check(std::string(HistorySyncStatusName(HistorySyncStatus::kPartial)) ==
            "PARTIAL",
        "history status names are stable");
  Check(HistorySyncExitCode(HistorySyncStatus::kComplete) == 0,
        "complete sync exits zero");
  Check(HistorySyncExitCode(HistorySyncStatus::kPartial) == 3,
        "partial sync exits three, never zero");
  Check(HistorySyncExitCode(HistorySyncStatus::kBlocked) == 2 &&
            HistorySyncExitCode(HistorySyncStatus::kFailed) == 2,
        "blocked and failed sync exit two");

  Config census_config = TestConfig();
  census_config.keychain_prefix =
      "QUANT_ABSENT_" + std::to_string(NowMs()) + "_";
  census_config.report_dir = TempPath("census_reports");
  std::filesystem::remove_all(census_config.report_dir);
  MarketDataService service(census_config, nullptr);
  std::string sync_error;
  const HistorySyncResult blocked_sync = service.SyncHistory({}, &sync_error);
  Check(blocked_sync.status == HistorySyncStatus::kBlocked,
        "history sync blocks without an analytics credential");
  std::ifstream census_input(census_config.report_dir +
                             "/universe-census.json");
  const std::string census_json((std::istreambuf_iterator<char>(census_input)),
                                std::istreambuf_iterator<char>());
  Json parsed_census;
  Check(Json::Parse(census_json, &parsed_census, &sync_error),
        "census report is parseable canonical JSON");
  if (parsed_census.type() == Json::Type::kObject) {
    const Json* status = parsed_census.Find("status");
    const Json* verified = parsed_census.Find("calendar_verified");
    const Json* received = parsed_census.Find("records_received");
    const Json* reconciles = parsed_census.Find("reconciles");
    const Json* calendar = parsed_census.Find("calendar_id");
    Check(status != nullptr && status->as_string() == "BLOCKED" &&
              verified != nullptr && !verified->as_bool(true) &&
              received != nullptr && received->as_int(-1) == 0 &&
              reconciles != nullptr && reconciles->as_bool(false) &&
              calendar != nullptr &&
              calendar->as_string() == kUnverifiedCalendarId,
          "census report records status and calendar disposition");
    Check(parsed_census.Find("digest") == nullptr &&
              parsed_census.Find("snapshot_id") == nullptr,
          "census report carries no volatile digests or snapshot IDs");
  }
  UniverseCensus supplied;
  supplied.records_received = 9;
  supplied.records_parsed = 7;
  supplied.records_supported = 4;
  supplied.records_out_of_scope = 3;
  supplied.records_unmapped = 2;
  const HistorySyncResult raw_sync =
      service.SyncHistory({}, &sync_error, &supplied);
  Check(raw_sync.census.records_received == 9 &&
            raw_sync.census.records_supported == 4 &&
            raw_sync.census.records_out_of_scope == 3 &&
            raw_sync.census.reconciles(),
        "sync result carries the raw-provider census, not a filtered view");
  std::ifstream raw_census_input(census_config.report_dir +
                                 "/universe-census.json");
  const std::string raw_census_json(
      (std::istreambuf_iterator<char>(raw_census_input)),
      std::istreambuf_iterator<char>());
  Json persisted;
  const bool persisted_ok =
      Json::Parse(raw_census_json, &persisted, &sync_error);
  const Json* persisted_received = persisted.Find("records_received");
  const Json* persisted_scope = persisted.Find("records_out_of_scope");
  Check(persisted_ok && persisted_received != nullptr &&
            persisted_scope != nullptr && persisted_received->as_int(-1) == 9 &&
            persisted_scope->as_int(-1) == 3,
        "persisted report reflects the raw census passed to sync");

  Json::Object item;
  item["last_price"] = Json::Number(100.0);
  const Quote quote = NormalizeUpstoxQuote(
      Json::ObjectValue(item), "TEST", "NSE_EQ|INE002A01018");
  Check(quote.permanent_id ==
            ProvisionalPermanentId("TEST", "NSE_EQ|INE002A01018"),
        "quote carries the shared provisional identity");
  Check(quote.venue == "NSE" && quote.listing_id == "NSE-EQ",
        "quote venue and listing come from the provider key");
  Instrument signal_instrument;
  signal_instrument.symbol = "TEST";
  signal_instrument.provider_key = "NSE_EQ|INE002A01018";
  signal_instrument.canonical_instrument_id = kFixtureCanonicalId;
  Check(quote.permanent_id ==
            ProvisionalPermanentId(signal_instrument.symbol,
                                   signal_instrument.provider_key),
        "signal and quote identity use the compatibility alias helper");
  const RegistryRevision revision = ParseRegistryRevisionDocument(
      *ReadIdentityFixtureFile("instrument-registry-revision.json")
           .Find("revision"));
  ResolutionProof resolved;
  std::string resolution_error;
  Check(ResolveQuoteInstrument(revision,
                               "upstox",
                               "TEST_KEY",
                               "2026-06-01",
                               1700000002000000000,
                               &resolved,
                               &resolution_error) &&
            resolved.canonical_instrument_id == kFixtureCanonicalId,
        "provider key resolves to its instrument master record");
  const Quote attributed = NormalizeUpstoxQuote(
      Json::ObjectValue(item), "TEST", "NSE_EQ|INE002A01018", &resolved);
  Check(attributed.canonical_instrument_id == kFixtureCanonicalId,
        "quote copies canonical identity only from a structured proof");
  const Quote unknown = NormalizeUpstoxQuote(Json::ObjectValue(item),
                                             "TEST",
                                             "NSE_EQ|INE002A01018",
                                             &signal_instrument);
  Check(unknown.canonical_instrument_id.empty(),
        "legacy master aliases never assign quote canonical identity");
  std::vector<Quote> service_quotes(1, attributed);
  Check(
      !service.FetchQuotes({signal_instrument}, &service_quotes, &sync_error) &&
          service_quotes.empty(),
      "quote service fails closed without emitting master-alias identities");
}

void TestCanonicalIdentityContract() {
  // Golden literal produced by python.instrument_master.derive_canonical_id.
  Check(CanonicalInstrumentId("NSE", "NSE_EQ", "INE002A01018", "EQ") ==
            kFixtureCanonicalId,
        "C++ W1 derivation matches the Python golden literal");
  Check(CanonicalInstrumentId("BSE", "NSE_EQ", "INE002A01018", "EQ").empty(),
        "non-NSE exchange stays unknown");
  Check(CanonicalInstrumentId("NSE", "NSE_FO", "INE002A01018", "EQ").empty(),
        "non-cash segment stays unknown and is not re-used");
  Check(CanonicalInstrumentId("NSE", "NSE_EQ", "", "EQ").empty(),
        "missing ISIN fails closed");
  Check(CanonicalInstrumentId("NSE", "NSE_EQ", "INE002A01018", "").empty(),
        "missing trading series fails closed");

  // Runtime chain: master record -> matched quote -> signal -> risk engine.
  Instrument instrument;
  instrument.symbol = "TEST";
  instrument.exchange = "NSE";
  instrument.isin = "INE002A01018";
  instrument.provider_key = "NSE_EQ|INE002A01018";
  instrument.canonical_instrument_id =
      CanonicalInstrumentId("NSE", "NSE_EQ", "INE002A01018", "EQ");
  Check(instrument.canonical_instrument_id == kFixtureCanonicalId,
        "instrument master carries the W1 identity");
  const int64_t now = NowMs();
  Json::Object item;
  item["last_price"] = Json::Number(100.0);
  item["volume"] = Json::UInteger(1000);
  item["timestamp"] = Json::UInteger(static_cast<uint64_t>(now));
  item["last_trade_time"] = Json::UInteger(static_cast<uint64_t>(now));
  Json::Object buy;
  buy["price"] = Json::Number(99.9);
  buy["quantity"] = Json::Integer(1000);
  Json::Object sell;
  sell["price"] = Json::Number(100.1);
  sell["quantity"] = Json::Integer(1000);
  Json::Object depth;
  depth["buy"] = Json::Array({Json::ObjectValue(buy)});
  depth["sell"] = Json::Array({Json::ObjectValue(sell)});
  item["depth"] = Json::ObjectValue(depth);
  const RegistryRevision revision = ParseRegistryRevisionDocument(
      *ReadIdentityFixtureFile("instrument-registry-revision.json")
           .Find("revision"));
  ResolutionProof proof;
  std::string resolution_error;
  Check(ResolveQuoteInstrument(revision,
                               "upstox",
                               "TEST_KEY",
                               "2026-06-01",
                               1700000002000000000,
                               &proof,
                               &resolution_error),
        "runtime chain resolves a native registry proof");
  const Quote quote = NormalizeUpstoxQuote(Json::ObjectValue(item),
                                           instrument.symbol,
                                           instrument.provider_key,
                                           &proof);
  Check(quote.canonical_instrument_id == kFixtureCanonicalId &&
            quote.volume_validity == VolumeValidity::kValid,
        "proof-resolved quote carries canonical identity and verified volume");
  Signal signal;
  signal.symbol = instrument.symbol;
  signal.canonical_instrument_id = instrument.canonical_instrument_id;
  signal.permanent_id =
      ProvisionalPermanentId(instrument.symbol, instrument.provider_key);
  signal.venue = quote.venue;
  signal.listing_id = quote.listing_id;
  signal.tradable = true;
  Config config = TestConfig();
  config.max_participation_fraction = 1.0;
  config.max_open_positions = 100;
  Portfolio deep(Money::FromRupees(100000.0));
  RiskEngine risk(config);
  Check(risk.Evaluate(signal, quote, deep, now).approved,
        "runtime report identity chain is approved");

  Quote no_id = quote;
  no_id.canonical_instrument_id.clear();
  const RiskDecision unknown_quote = risk.Evaluate(signal, no_id, deep, now);
  Check(!unknown_quote.approved &&
            unknown_quote.reason.find("canonical") != std::string::npos,
        "empty quote canonical ID is rejected");
  Signal no_signal_id = signal;
  no_signal_id.canonical_instrument_id.clear();
  const RiskDecision unknown_signal =
      risk.Evaluate(no_signal_id, quote, deep, now);
  Check(!unknown_signal.approved &&
            unknown_signal.reason.find("canonical") != std::string::npos,
        "empty signal canonical ID is rejected");
  Quote wrong_id = quote;
  wrong_id.canonical_instrument_id = "NSE-CASH-OTHER";
  const RiskDecision mismatched = risk.Evaluate(signal, wrong_id, deep, now);
  Check(!mismatched.approved &&
            mismatched.reason.find("canonical") != std::string::npos,
        "mismatched canonical ID is rejected");

  std::string error;
  Journal auth_journal;
  const std::string path = TempPath("canonical_auth.jnl");
  std::remove(path.c_str());
  Check(auth_journal.Open(path, &error), "canonical auth journal opens");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  PaperBroker broker(TestConfig(), &auth_journal, portfolio);
  PaperOrder* order = TestIntent(
      broker, "TEST", OrderSide::kBuy, 1, Money::FromRupees(100.0), &error);
  Check(order != nullptr, "canonical auth order created");
  const RiskAuthorization authorization = ApprovedAuthorization(*order);
  Check(authorization.valid() &&
            authorization.canonical_instrument_id() == kFixtureCanonicalId,
        "authorization binds the canonical ID");
  Quote snapshot = MarketQuoteFor(*order);
  Check(authorization.VerifyMarketDataSnapshot(snapshot, &error),
        "authorized snapshot verifies with the canonical ID");
  snapshot.canonical_instrument_id.clear();
  Check(!authorization.VerifyMarketDataSnapshot(snapshot, &error),
        "snapshot with unknown canonical ID cannot satisfy authorization");
  auth_journal.Close();
}

void TestPaperPartialAndReplay() {
  const std::string path = TempPath("paper_partial.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "partial paper journal opens");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  Config config = TestConfig();
  config.max_participation_fraction = 0.5;
  PaperBroker broker(config, &journal, portfolio);

  PaperOrder* order = TestIntent(
      broker, "AAA", OrderSide::kBuy, 4, Money::FromRupees(200.0), &error);
  Check(order != nullptr, "partial-fill order created");
  Check(broker.RiskApprove(order->id,
                           ApprovedAuthorization(*order),
                           MarketQuoteFor(*order),
                           NowMs(),
                           &error) &&
            broker.Submit(order->id, &error) &&
            broker.Acknowledge(order->id, &error),
        "partial-fill order working");
  Quote first = GoodQuote(100.0);
  first.symbol = "AAA";
  first.ask = 100.0;
  first.ask_qty = 4;
  Check(broker.ApplyQuote(order->id, first, NowMs(), &error),
        "first partial fill processed");
  Check(order->filled_quantity == 2 && order->fills.size() == 1,
        "first fill lot is two shares");
  Check(broker.Reconcile(order->id, &error), "first partial fill reconciled");
  Check(portfolio->positions().at("AAA").quantity == 2,
        "two shares posted after first reconcile");

  Quote second = first;
  second.last = 110.0;
  second.ask = 110.0;
  second.ask_qty = 4;
  Check(broker.ApplyQuote(order->id, second, NowMs(), &error),
        "second partial fill processed");
  Check(order->filled_quantity == 4 && order->fills.size() == 2,
        "second fill lot recorded separately");
  Check(order->fills[1].notional_paise == 22000,
        "second fill notional is exact, not average-derived");
  Check(broker.Reconcile(order->id, &error), "second partial fill reconciled");
  const auto position = portfolio->positions().at("AAA");
  Check(position.quantity == 4, "all four shares posted");
  Check(position.avg_price == Money::FromPaise(10500),
        "combined average price is 105 rupees");
  int64_t invested = 0;
  Check(portfolio->ledger().invested.TryPaise(&invested) && invested == 42000,
        "combined notional is exactly 420 rupees");
  const Ledger before_retry = portfolio->ledger();
  Check(broker.Reconcile(order->id, &error), "repeated reconcile succeeds");
  Check(portfolio->ledger().cash == before_retry.cash &&
            portfolio->ledger().invested == before_retry.invested,
        "repeated reconcile does not mutate the portfolio");

  // The accounting events produced above must be consumable by the canonical
  // reducer after a restart.
  const auto events = journal.Replay(&error);
  Check(error.empty(), "paper journal replays cleanly");
  Portfolio rebuilt(Money::FromRupees(100000.0));
  std::set<std::string> applied;
  int postings = 0;
  for (const Event& event : events) {
    if (event.type != EventType::kAccounting)
      continue;
    AccountingPosting posting;
    Check(ParseAccountingPosting(event, &posting, &error),
          "paper accounting event matches canonical schema");
    if (!applied.insert(posting.posting_id).second)
      continue;
    Check(ApplyAccountingPosting(posting, &rebuilt, &error),
          "canonical reducer applies paper posting");
    ++postings;
  }
  Check(postings == 2, "two fill postings replayed");
  Check(rebuilt.ledger().cash == portfolio->ledger().cash &&
            rebuilt.ledger().invested == portfolio->ledger().invested &&
            rebuilt.ledger().realized_pnl == portfolio->ledger().realized_pnl &&
            rebuilt.positions().size() == portfolio->positions().size() &&
            rebuilt.positions().at("AAA").quantity ==
                portfolio->positions().at("AAA").quantity &&
            rebuilt.positions().at("AAA").avg_price ==
                portfolio->positions().at("AAA").avg_price,
        "rebuilt portfolio matches pre-restart state exactly");
  journal.Close();
}

void TestPaperExecution() {
  const std::string path = TempPath("paper_orders.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "paper journal opens");
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
  Config config = TestConfig();
  config.max_participation_fraction = 0.5;
  PaperBroker broker(config, &journal, portfolio);

  PaperOrder* intent = TestIntent(
      broker, "AAA", OrderSide::kBuy, 4, Money::FromRupees(100.0), &error);
  Check(intent != nullptr, "paper intent created");
  Check(intent->state == PaperOrderState::kIntent, "intent starts at INTENT");
  Check(broker.Submit(intent->id, &error) == false,
        "unapproved intent cannot be submitted");
  Check(broker.RiskApprove(intent->id,
                           ApprovedAuthorization(*intent),
                           MarketQuoteFor(*intent),
                           NowMs(),
                           &error),
        "risk approves intent");
  Check(broker.Submit(intent->id, &error), "approved order submitted");
  Check(broker.Acknowledge(intent->id, &error), "submission acknowledged");

  Quote above_limit = GoodQuote(100.0);
  above_limit.symbol = "AAA";
  above_limit.ask = 105.0;
  Check(broker.ApplyQuote(intent->id, above_limit, NowMs(), &error),
        "quote above limit is accepted without fill");
  Check(intent->filled_quantity == 0, "no fill above limit");
  Quote no_depth = above_limit;
  no_depth.ask = 100.0;
  no_depth.ask_qty = 0;
  Check(broker.ApplyQuote(intent->id, no_depth, NowMs(), &error),
        "touch without depth accepted");
  Check(intent->filled_quantity == 0, "limit touch without depth is no fill");

  Quote executable = no_depth;
  executable.ask_qty = 6;
  Check(broker.ApplyQuote(intent->id, executable, NowMs(), &error),
        "executable quote processed");
  Check(
      intent->filled_quantity > 0 && intent->filled_quantity < intent->quantity,
      "depth-capped partial fill");
  Check(intent->state == PaperOrderState::kPartiallyFilled,
        "partial fill state recorded");
  Check(portfolio->open_position_count() == 0,
        "fills are not posted before reconciliation");
  Check(broker.ApplyQuote(intent->id, executable, NowMs(), &error),
        "second quote processed");
  Check(intent->state == PaperOrderState::kFilled, "order fully filled");
  Check(broker.Reconcile(intent->id, &error), "fill reconciled to portfolio");
  Check(portfolio->open_position_count() == 1,
        "reconciliation posts one position");
  const Money cash_after_reconcile = portfolio->available_cash();
  Check(broker.Reconcile(intent->id, &error),
        "repeated reconciliation succeeds without mutation");
  Check(portfolio->available_cash() == cash_after_reconcile &&
            portfolio->open_position_count() == 1,
        "repeated reconciliation cannot duplicate a fill");
  Check(!broker.RiskApprove(intent->id,
                            ApprovedAuthorization(*intent),
                            MarketQuoteFor(*intent),
                            NowMs(),
                            &error),
        "filled order cannot return to an earlier state");
  Check(!broker.Cancel(intent->id, &error), "filled order cannot be cancelled");

  PaperOrder* rejected = TestIntent(
      broker, "BBB", OrderSide::kBuy, 1, Money::FromRupees(10.0), &error);
  Check(rejected != nullptr, "second intent created");
  Check(broker.Reject(rejected->id, "test rejection", &error),
        "order rejected");
  Check(rejected->state == PaperOrderState::kRejected,
        "rejected state recorded");
  Check(broker.Submit(rejected->id, &error) == false,
        "rejected order is terminal");

  PaperOrder* cancelled = TestIntent(
      broker, "BBB", OrderSide::kBuy, 1, Money::FromRupees(10.0), &error);
  Check(broker.RiskApprove(cancelled->id,
                           ApprovedAuthorization(*cancelled),
                           MarketQuoteFor(*cancelled),
                           NowMs(),
                           &error) &&
            broker.Submit(cancelled->id, &error) &&
            broker.Acknowledge(cancelled->id, &error),
        "cancel fixture working");
  Check(broker.Cancel(cancelled->id, &error), "working order cancelled");
  Check(cancelled->state == PaperOrderState::kCancelled,
        "cancelled state recorded");

  PaperOrder* ambiguous = TestIntent(
      broker, "BBB", OrderSide::kBuy, 1, Money::FromRupees(10.0), &error);
  Check(broker.RiskApprove(ambiguous->id,
                           ApprovedAuthorization(*ambiguous),
                           MarketQuoteFor(*ambiguous),
                           NowMs(),
                           &error) &&
            broker.Submit(ambiguous->id, &error) &&
            broker.Acknowledge(ambiguous->id, &error),
        "ambiguous fixture working");
  Check(broker.MarkAmbiguous(ambiguous->id, &error),
        "ambiguous outcome recorded");
  Check(!broker.Reconcile(ambiguous->id, &error),
        "ambiguous order cannot be auto-reconciled");
  PaperOrder* expiring = TestIntent(
      broker, "BBB", OrderSide::kBuy, 1, Money::FromRupees(10.0), &error);
  Check(broker.RiskApprove(expiring->id,
                           ApprovedAuthorization(*expiring),
                           MarketQuoteFor(*expiring),
                           NowMs(),
                           &error) &&
            broker.Submit(expiring->id, &error) &&
            broker.Acknowledge(expiring->id, &error),
        "expiry fixture working");
  Check(broker.Expire(expiring->id, &error), "expiry transition recorded");
  Check(broker.order_count() == 5, "all paper orders retained");
  Check(std::string(PaperOrderStateName(PaperOrderState::kAmbiguous)) ==
            "AMBIGUOUS",
        "state names are stable");
  journal.Close();
}

void TestExactIntegerPersistence() {
  const int64_t values[] = {
      (1LL << 53) - 1,
      (1LL << 53),
      (1LL << 53) + 1,
      std::numeric_limits<int64_t>::min(),
      std::numeric_limits<int64_t>::max(),
  };
  for (int64_t value : values) {
    Json encoded = Json::Integer(value);
    Json parsed;
    std::string error;
    Check(Json::Parse(encoded.Dump(), &parsed, &error),
          "exact integer JSON parses");
    int64_t decoded = 0;
    Check(parsed.as_integer(&decoded) && decoded == value,
          "exact integer survives JSON round trip");
    Check(parsed.is_exact_integer(), "integer type is explicit, not a double");
  }
  const uint64_t unsigned_values[] = {
      static_cast<uint64_t>(1ULL << 53) - 1,
      1ULL << 53,
      (1ULL << 53) + 1,
      std::numeric_limits<uint64_t>::max(),
  };
  for (uint64_t value : unsigned_values) {
    Json parsed;
    std::string error;
    Check(Json::Parse(Json::UInteger(value).Dump(), &parsed, &error),
          "unsigned integer JSON parses");
    uint64_t decoded = 0;
    Check(parsed.as_uinteger(&decoded) && decoded == value,
          "unsigned integer survives JSON round trip");
  }
  const std::string path = TempPath("risk_large.snap");
  std::remove(path.c_str());
  RiskSnapshot snapshot;
  snapshot.account_id = "PRIMARY";
  snapshot.session_id = "2026-11-26";
  snapshot.policy_version = "RISK-2026-11-26-v1";
  snapshot.journal_sequence = (1ULL << 53) + 1;
  snapshot.starting_equity_paise = std::numeric_limits<int64_t>::max() / 2;
  snapshot.current_equity_paise = snapshot.starting_equity_paise;
  snapshot.peak_equity_paise = snapshot.starting_equity_paise;
  snapshot.low_equity_paise = snapshot.starting_equity_paise;
  snapshot.halted = true;
  snapshot.halt_reason = "boundary fixture";
  snapshot.journal_identity = JournalIdentity({});
  std::string error;
  Check(SaveRiskSnapshot(path, snapshot, &error),
        "large-integer risk snapshot saves");
  RiskSnapshot loaded;
  Check(LoadRiskSnapshot(path, &loaded, &error),
        "large-integer risk snapshot loads");
  Check(loaded.journal_sequence == snapshot.journal_sequence &&
            loaded.starting_equity_paise == snapshot.starting_equity_paise,
        "large integers round trip without precision loss");
  std::remove(path.c_str());
}

void TestKdbxCheckpointContract() {
  const std::string path = TempPath("kdbx_checkpoint.json");
  std::remove(path.c_str());
  std::string error;
  KdbxCheckpoint checkpoint;
  checkpoint.journal_watermark = 7;
  checkpoint.quote_count = 12;
  checkpoint.bar_count = 3;
  checkpoint.feature_count = 2;
  checkpoint.complete = true;
  checkpoint.runtime_version = "q-4.2.0";
  checkpoint.created_at_ms = 1000;
  Check(SaveKdbxCheckpoint(path, checkpoint, &error),
        "complete checkpoint saved");
  KdbxCheckpoint loaded;
  Check(LoadKdbxCheckpoint(path, &loaded, &error),
        "checkpoint loads with valid checksum");
  Check(loaded.journal_watermark == 7 && loaded.quote_count == 12,
        "checkpoint fields round trip");
  std::vector<Event> journal;
  for (uint64_t sequence = 1; sequence <= 10; ++sequence) {
    Event event;
    event.sequence = sequence;
    event.type = sequence % 2 == 0 ? EventType::kQuote : EventType::kCandle;
    journal.push_back(event);
  }
  std::vector<Event> replay;
  Check(KdbxRecoveryPlan(loaded, journal, &replay, &error),
        "recovery plan built from checkpoint watermark");
  Check(replay.size() == 3 && replay.front().sequence == 8,
        "only post-watermark events are replayed");
  KdbxCheckpoint ahead = loaded;
  ahead.journal_watermark = 11;
  Check(!KdbxRecoveryPlan(ahead, journal, &replay, &error),
        "watermark beyond journal is rejected");
  KdbxCheckpoint incomplete = loaded;
  incomplete.complete = false;
  Check(!SaveKdbxCheckpoint(path, incomplete, &error),
        "incomplete checkpoint is never committed");
  std::ofstream corrupt(path, std::ios::trunc);
  corrupt << "garbage";
  corrupt.close();
  Check(!LoadKdbxCheckpoint(path, &loaded, &error),
        "corrupt checkpoint is rejected");
  std::remove(path.c_str());
}

void TestRiskPersistence() {
  const std::string journal_path = TempPath("risk_state.jnl");
  const std::string snapshot_path = TempPath("risk_state.snap");
  std::remove(journal_path.c_str());
  std::remove(snapshot_path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(journal_path, &error), "risk journal opens");
  DailyRiskState original;
  original.date = "2026-11-26";
  original.starting_equity = Money::FromRupees(500.0);
  original.current_equity = original.starting_equity;
  original.peak_equity = original.starting_equity;
  original.low_equity = original.starting_equity;
  original.realized_pnl = Money::FromPaise(0);
  original.unrealized_pnl = Money::FromPaise(0);
  Check(AppendRiskEvent(
            &journal, "RISK_SESSION_INITIALIZED", &original, 1000, &error),
        "session initialised durably");
  original.current_equity = Money::FromRupees(480.0);
  original.low_equity = original.current_equity;
  Check(AppendRiskEvent(&journal, "EQUITY_MARKED", &original, 2000, &error),
        "equity mark durably recorded");
  original.halted = true;
  original.halt_reason = "daily loss limit reached";
  Check(AppendRiskEvent(
            &journal, "KILL_SWITCH_ACTIVATED", &original, 3000, &error),
        "kill switch durably recorded");
  journal.Close();

  DailyRiskState recovered;
  Check(RecoverRiskState(snapshot_path, journal_path, &recovered, &error),
        "risk state rebuilt from journal without snapshot");
  Check(recovered.halted, "breached kill switch survives recovery");
  Check(recovered.halt_reason == "daily loss limit reached",
        "halt reason survives recovery");
  Check(recovered.low_equity == Money::FromRupees(480.0),
        "session low survives recovery");
  Check(recovered.journal_sequence == 3, "journal watermark restored");

  Check(SaveRiskSnapshot(
            snapshot_path, SnapshotFromState(recovered, journal_path), &error),
        "checkpoint saved atomically");
  Journal later;
  Check(later.Open(journal_path, &error), "journal reopens for new events");
  DailyRiskState after = recovered;
  after.current_equity = Money::FromRupees(470.0);
  after.low_equity = after.current_equity;
  Check(AppendRiskEvent(&later, "EQUITY_MARKED", &after, 4000, &error),
        "post-checkpoint event recorded");
  later.Close();
  DailyRiskState replayed;
  Check(RecoverRiskState(snapshot_path, journal_path, &replayed, &error),
        "recovery replays events after the checkpoint");
  Check(replayed.low_equity == Money::FromRupees(470.0),
        "post-checkpoint equity applied");
  Check(replayed.halted && replayed.journal_sequence == 4,
        "kill switch and sequence remain intact after replay");

  std::ofstream corrupt(snapshot_path, std::ios::trunc);
  corrupt << "not a snapshot";
  corrupt.close();
  DailyRiskState rebuilt;
  Check(RecoverRiskState(snapshot_path, journal_path, &rebuilt, &error),
        "corrupt snapshot is rebuilt from the journal");
  Check(rebuilt.halted && rebuilt.low_equity == Money::FromRupees(470.0),
        "rebuild reproduces authoritative risk state");

  RiskSnapshot inconsistent = SnapshotFromState(rebuilt, journal_path);
  inconsistent.low_equity_paise = 999999;  // above current equity.
  Check(SaveRiskSnapshot(snapshot_path, inconsistent, &error),
        "inconsistent checkpoint written for rejection test");
  DailyRiskState rejected;
  Check(!RecoverRiskState(snapshot_path, journal_path, &rejected, &error),
        "inconsistent reconstructed state is rejected");
  Check(error.find("inconsistent") != std::string::npos,
        "inconsistency is explicit");

  RiskSnapshot foreign = SnapshotFromState(rebuilt, journal_path);
  Check(SaveRiskSnapshot(snapshot_path, foreign, &error),
        "foreign-account checkpoint saved");
  Check(!RecoverRiskState(
            snapshot_path, journal_path, &rejected, "OTHER", &error),
        "checkpoint from another account is rejected");
  Check(error.find("account") != std::string::npos,
        "account mismatch is explicit");

  RiskSnapshot ahead = SnapshotFromState(rebuilt, journal_path);
  ahead.journal_sequence = 9999;
  Check(SaveRiskSnapshot(snapshot_path, ahead, &error),
        "ahead-watermark checkpoint saved");
  Check(!RecoverRiskState(snapshot_path, journal_path, &rejected, &error),
        "watermark beyond journal is rejected");
  Check(error.find("ahead") != std::string::npos,
        "watermark rejection is explicit");

  RiskSnapshot forged = SnapshotFromState(rebuilt, journal_path);
  forged.journal_identity = "not-the-journal";
  Check(SaveRiskSnapshot(snapshot_path, forged, &error),
        "forged identity checkpoint saved");
  Check(!RecoverRiskState(snapshot_path, journal_path, &rejected, &error),
        "checkpoint that does not belong to the journal is rejected");
  std::remove(snapshot_path.c_str());

  DailyRiskState fresh;
  const Config config = TestConfig();
  Journal decision_journal;
  Check(decision_journal.Open(journal_path, &error),
        "journal opens for engine persistence test");
  auto shared = std::make_shared<DailyRiskState>(fresh);
  Check(RecoverRiskStateFromJournal(
            snapshot_path, &decision_journal, shared.get(), "PRIMARY", &error),
        "engine persistence fixture explicitly recovers existing journal");
  RiskEngine engine(config, shared, &decision_journal);
  Signal signal;
  signal.permanent_id = "INSTRUMENT-TEST";
  signal.canonical_instrument_id = kFixtureCanonicalId;
  signal.symbol = "AAA";
  signal.venue = kFixtureVenue;
  signal.listing_id = kFixtureListingId;
  signal.tradable = false;
  signal.rejection_reason = "test";
  Quote quote;
  quote.symbol = "AAA";
  quote.permanent_id = "INSTRUMENT-TEST";
  quote.canonical_instrument_id = kFixtureCanonicalId;
  quote.venue = kFixtureVenue;
  quote.listing_id = kFixtureListingId;
  quote.source = Provider::kUpstox;
  quote.last = 100.0;
  quote.bid = 99.9;
  quote.ask = 100.1;
  quote.bid_qty = 1000;
  quote.ask_qty = 1000;
  quote.exchange_timestamp_ms = 100000;
  quote.provider_timestamp_ms = 100000;
  quote.receive_timestamp_ms = 100000;
  quote.volume_validity = VolumeValidity::kValid;
  quote.quality = "ok";
  Portfolio portfolio(Money::FromRupees(500.0));
  (void)engine.Evaluate(signal, quote, portfolio, NowMs());
  Check(shared->journal_sequence == 5,
        "risk engine persists a session event before decisions");
  decision_journal.Close();
}

void TestRiskPersistenceFailurePoisonsAuthority() {
  const std::string directory = TempPath("risk_failure_poison");
  std::filesystem::remove_all(directory);
  std::filesystem::create_directories(directory);
  const std::string snapshot = directory + "/risk.snap";
  const int64_t now = NowMs();
  const Signal signal = GoodSignal(FeatureSet{});
  const Quote quote = GoodQuote();
  const Portfolio portfolio(Money::FromRupees(100000.0));
  Config config = TestConfig();
  config.max_participation_fraction = 1.0;

  const std::string first_path = directory + "/first-session.jnl";
  Journal first_journal;
  std::string error;
  Check(first_journal.Open(first_path, &error),
        "first-session fault journal opens");
  auto first_state = std::make_shared<DailyRiskState>();
  RiskEngine first_engine(config, first_state, &first_journal);
  first_journal.Close();  // Deterministically fail the first durable append.
  const RiskDecision failed_initialization =
      first_engine.Evaluate(signal, quote, portfolio, now);
  Check(!failed_initialization.approved &&
            failed_initialization.reason.find("persistence failed") !=
                std::string::npos,
        "first-session persistence failure rejects evaluation");
  Check(first_state->date.empty(),
        "failed first-session candidate is not published");
  Check(first_state->halted && first_state->halt_reason.find(
                                   "recovery required") != std::string::npos,
        "first-session failure poisons shared authority");
  const RiskDecision second_without_recovery =
      first_engine.Evaluate(signal, quote, portfolio, now);
  Check(!second_without_recovery.approved &&
            second_without_recovery.reason.find("recovery required") !=
                std::string::npos,
        "second evaluation cannot approve after first-session failure");
  Check(first_state->date.empty(),
        "poisoned retry cannot republish an undurable session candidate");

  Check(first_journal.Open(first_path, &error),
        "first-session journal reopens for explicit recovery");
  Check(RecoverRiskStateFromJournal(
            snapshot, &first_journal, first_state.get(), "PRIMARY", &error),
        "explicit recovery clears first-session persistence poison");
  Check(first_engine.Evaluate(signal, quote, portfolio, now).approved,
        "authority resumes only after successful recovery and durable append");
  first_journal.Close();

  const std::string marks_path = directory + "/equity-marks.jnl";
  Journal marks_journal;
  Check(marks_journal.Open(marks_path, &error), "equity-mark journal opens");
  auto marks_state = std::make_shared<DailyRiskState>();
  RiskEngine marks_engine(config, marks_state, &marks_journal);
  Check(marks_engine.Evaluate(signal, quote, portfolio, now).approved,
        "equity-mark fixture durably initializes");
  const Money durable_equity = marks_state->current_equity;
  const Portfolio marked_up(Money::FromRupees(101000.0));
  marks_journal.Close();
  Check(!marks_engine.Evaluate(signal, quote, marked_up, now).approved,
        "equity-mark persistence failure rejects evaluation");
  Check(marks_state->current_equity == durable_equity,
        "failed equity mark does not leak into authoritative state");
  Check(!marks_engine.Evaluate(signal, quote, portfolio, now).approved &&
            marks_state->halt_reason.find("recovery required") !=
                std::string::npos,
        "equity-mark failure also blocks every later approval");
  Check(marks_journal.Open(marks_path, &error),
        "equity-mark journal reopens for recovery");
  Check(RecoverRiskStateFromJournal(
            snapshot, &marks_journal, marks_state.get(), "PRIMARY", &error),
        "equity-mark authority explicitly recovers");
  Check(marks_engine.Evaluate(signal, quote, portfolio, now).approved,
        "recovered equity-mark authority can approve again");
  marks_journal.Close();
  std::filesystem::remove_all(directory);
}

void TestFeatureCrossLanguage() {
  // Independent reference values produced by python/research.py on this exact
  // unequal-volume fixture. Tolerance-based equivalence is required.
  std::vector<Candle> candles;
  for (int i = 0; i < 25; ++i) {
    const double close = 100.0 + 0.7 * i + 2.0 * std::sin(i);
    Candle candle;
    candle.date = "D" + std::to_string(i);
    candle.open = close;
    candle.high = close + 3.0;
    candle.low = close - 2.0;
    candle.close = close;
    candle.volume = 1000.0 + 37.0 * i;
    candles.push_back(candle);
  }
  const FeatureSet features = ComputeFeatures(candles);
  Check(features.valid, "cross-language fixture warms up");
  Near(features.ret5, 0.012227921299313493, 1e-12, "ret5 matches Python");
  Near(features.ret20, 0.13528419355169152, 1e-12, "ret20 matches Python");
  Near(features.vol20,
       0.012173429881693497,
       1e-12,
       "population vol20 matches Python");
  Near(features.volume_surprise,
       0.22876667751383017,
       1e-12,
       "volume surprise matches Python");
  Near(features.vwap_dev,
       0.03664852280982922,
       1e-12,
       "volume-weighted typical-price proxy matches Python");
  Near(features.trend, 1.0, 1e-12, "trend matches Python");
  Near(features.breakout, 0.5569266238518116, 1e-12, "breakout matches Python");
  Check(!ComputeFeatures(
             std::vector<Candle>(candles.begin(), candles.begin() + 20))
             .valid,
        "short warm-up is invalid rather than a valid zero");
}

// Independent reference ledger for property-based accounting checks.
struct ReferenceLedger {
  int64_t cash = 0;
  int64_t invested = 0;
  int64_t realized = 0;
  int64_t operating = 0;
  int64_t peak = 0;
  struct RefPosition {
    int quantity = 0;
    int64_t average = 0;
    int64_t last = 0;
  };
  std::map<std::string, RefPosition> positions;

  int64_t unrealized() const {
    int64_t total = 0;
    for (const auto& [symbol, position] : positions) {
      (void)symbol;
      total += static_cast<int64_t>(position.quantity) *
               (position.last - position.average);
    }
    return total;
  }
  int64_t equity() const {
    return cash + invested + unrealized();
  }
  void mark_peak() {
    peak = std::max(peak, equity());
  }
  int64_t drawdown() const {
    return std::max<int64_t>(0, peak - equity());
  }
};

void TestMoneyAdversarial() {
  const Money invalid = Money::Invalid();
  const Money zero = Money::FromPaise(0);
  Check(!(invalid <= zero), "invalid is not less-or-equal to zero");
  Check(!(invalid >= zero), "invalid is not greater-or-equal to zero");
  Check(!(invalid < zero) && !(invalid > zero),
        "invalid is unordered against zero");
  Check(!(invalid == zero) && !(invalid == invalid),
        "invalid never compares equal");
  int64_t extracted = -1;
  double rupees = -1.0;
  Check(!invalid.TryPaise(&extracted) && extracted == -1,
        "invalid paise extraction fails explicitly");
  Check(!invalid.TryRupees(&rupees) && rupees == -1.0,
        "invalid rupee extraction fails explicitly");
  Check(zero.TryPaise(&extracted) && extracted == 0,
        "valid zero extracts normally");
  Check(!(invalid + Money::FromPaise(100)).valid(),
        "invalid plus valid propagates invalid");
  Check(!(Money::FromPaise(100) - invalid).valid(),
        "valid minus invalid propagates invalid");
  const int64_t minimum = std::numeric_limits<int64_t>::min();
  const int64_t maximum = std::numeric_limits<int64_t>::max();
  Check(!(zero - Money::FromPaise(minimum)).valid(),
        "zero minus INT64_MIN is rejected without UB");
  Check((Money::FromPaise(minimum) - Money::FromPaise(minimum)).valid(),
        "INT64_MIN minus itself is zero");
  Check(!(Money::FromPaise(maximum) - Money::FromPaise(-1)).valid(),
        "INT64_MAX minus negative one overflows");
  Check((Money::FromPaise(-5) - Money::FromPaise(-3)) == Money::FromPaise(-2),
        "negative subtraction is exact");
  Check((Money::FromPaise(maximum) + Money::FromPaise(1)).valid() == false,
        "addition overflow is invalid");
  int64_t product = 0;
  Check(!money_detail::CheckedMultiply(minimum, -1, &product),
        "INT64_MIN times minus one is rejected");
  Check(money_detail::CheckedMultiply(-3, 7, &product) && product == -21,
        "signed multiplication is exact");
}

void TestPortfolioProperty() {
  uint64_t state = 0x9e3779b97f4a7c15ULL;
  auto next = [&state]() {
    state ^= state << 13;
    state ^= state >> 7;
    state ^= state << 17;
    return state;
  };
  CostBreakdown zero_costs;
  zero_costs.status = CalculationStatus::kCalculated;
  const std::vector<std::string> symbols = {"AAA", "BBB", "CCC"};
  for (int run = 0; run < 40; ++run) {
    Portfolio portfolio(Money::FromRupees(100000.0));
    ReferenceLedger reference;
    reference.cash = 10000000;
    reference.peak = 10000000;
    std::string error;
    for (int step = 0; step < 60; ++step) {
      const std::string& symbol = symbols[next() % symbols.size()];
      const int operation = static_cast<int>(next() % 10);
      const int quantity = 1 + static_cast<int>(next() % 5);
      const int64_t price = (100 + static_cast<int>(next() % 200)) * 100;
      if (operation < 4) {
        const bool ok = portfolio.Buy(
            symbol, quantity, Money::FromPaise(price), zero_costs, &error);
        auto it = reference.positions.find(symbol);
        bool expected = it == reference.positions.end() ||
                        price * quantity <= reference.cash;
        Check(ok == expected, "property buy acceptance");
        if (ok) {
          if (it == reference.positions.end()) {
            ReferenceLedger::RefPosition position;
            position.quantity = quantity;
            position.average = price;
            position.last = price;
            reference.positions[symbol] = position;
          } else {
            const int total = it->second.quantity + quantity;
            it->second.average =
                (it->second.average * it->second.quantity + price * quantity) /
                total;
            it->second.quantity = total;
            it->second.last = price;
          }
          reference.cash -= price * quantity;
          reference.invested += price * quantity;
        }
      } else if (operation < 7) {
        const bool ok = portfolio.Sell(
            symbol, quantity, Money::FromPaise(price), zero_costs, &error);
        auto it = reference.positions.find(symbol);
        bool expected =
            it != reference.positions.end() && it->second.quantity >= quantity;
        Check(ok == expected, "property sell acceptance");
        if (ok) {
          reference.cash += price * quantity;
          reference.invested -= it->second.average * quantity;
          reference.realized += (price - it->second.average) * quantity;
          it->second.quantity -= quantity;
          if (it->second.quantity == 0)
            reference.positions.erase(it);
          else
            it->second.last = price;
        }
      } else if (operation < 9) {
        const bool ok =
            portfolio.MarkToMarket(symbol, Money::FromPaise(price), &error);
        auto it = reference.positions.find(symbol);
        Check(ok == (it != reference.positions.end()),
              "property mark acceptance");
        if (ok)
          it->second.last = price;
      } else {
        const int64_t amount = (1 + static_cast<int>(next() % 50)) * 100;
        const bool ok =
            portfolio.RecordOperatingExpense(Money::FromPaise(amount), &error);
        Check(ok == (amount <= reference.cash), "property expense acceptance");
        if (ok) {
          reference.cash -= amount;
          reference.operating += amount;
        }
      }
      reference.mark_peak();
      const auto ledger = portfolio.ledger();
      int64_t actual_cash = 0;
      int64_t actual_invested = 0;
      int64_t actual_realized = 0;
      int64_t actual_operating = 0;
      int64_t actual_peak = 0;
      Check(ledger.cash.TryPaise(&actual_cash) &&
                ledger.invested.TryPaise(&actual_invested) &&
                ledger.realized_pnl.TryPaise(&actual_realized) &&
                ledger.operating.TryPaise(&actual_operating) &&
                ledger.peak_equity.TryPaise(&actual_peak),
            "property ledger values are valid");
      if (actual_cash != reference.cash ||
          actual_invested != reference.invested ||
          actual_realized != reference.realized ||
          actual_operating != reference.operating ||
          actual_peak != reference.peak) {
        Check(false, "property ledger reconciliation");
        break;
      }
      int64_t actual_drawdown = 0;
      Check(portfolio.drawdown().TryPaise(&actual_drawdown) &&
                actual_drawdown == reference.drawdown(),
            "property drawdown reconciliation");
      for (const auto& [symbol_name, position] : portfolio.positions()) {
        auto it = reference.positions.find(symbol_name);
        int64_t price_paise = 0;
        Check(it != reference.positions.end() &&
                  position.last_price.TryPaise(&price_paise) &&
                  price_paise == it->second.last,
              "property position mark reconciliation");
      }
    }
  }
}

void TestTerminalAccounting() {
  std::map<std::string, std::vector<Candle>> history;
  history["NIFTY 50"] = SyntheticCandles(200, 20000.0, 0.001);
  history["AAA"] = SyntheticCandles(200, 100.0, 0.003);
  Config config = TestConfig();
  config.terminal_liquidation = true;
  const BacktestMetrics liquidated = RunBacktest(history, config);
  Check(liquidated.terminal_liquidation_requested,
        "terminal liquidation requested is reported");
  Check(!liquidated.terminal_liquidation_failed,
        "valid prices do not fail terminal liquidation");
  Check(liquidated.terminal_open_positions == liquidated.open_positions,
        "terminal residual matches final open positions");
  if (liquidated.terminal_open_positions == 0) {
    Check(liquidated.terminal_liquidation_completed,
          "zero residual positions complete liquidation");
  }
  Config no_liquidation = TestConfig();
  no_liquidation.terminal_liquidation = false;
  const BacktestMetrics marked = RunBacktest(history, no_liquidation);
  Check(!marked.terminal_liquidation_requested,
        "terminal liquidation not requested when disabled");
  Check(!marked.terminal_liquidation_completed,
        "disabled liquidation is never reported as completed");
}

void TestInstrumentIdentityGoldenContracts() {
  const Json fixture =
      ReadIdentityFixtureFile("instrument-identity-valid.json");
  for (const Json& expected : fixture.Find("identities")->array()) {
    const std::string instrument_class =
        expected.Find("instrument_class")->as_string();
    const std::string exchange = expected.Find("exchange")->as_string();
    const std::string segment = expected.Find("segment")->as_string();
    const Json::Object fields = expected.Find("fields")->object();
    std::string error;
    const std::string id =
        DeriveInstrumentId(instrument_class, exchange, segment, fields, &error);
    Check(id == expected.Find("canonical_instrument_id")->as_string(),
          instrument_class + " canonical ID");
    const std::string digest = InstrumentDefinitionDigest(
        instrument_class, exchange, segment, fields, &error);
    Check(digest == expected.Find("identity_definition_digest")->as_string(),
          instrument_class + " definition digest");
    if (instrument_class != "CASH_EQUITY") {
      Check(HexString(InstrumentIdentityPreimage(
                instrument_class, exchange, segment, fields)) ==
                expected.Find("canonical_preimage_hex")->as_string(),
            instrument_class + " canonical preimage");
    }
    Check(VerifyInstrumentDefinition(
              instrument_class,
              exchange,
              segment,
              expected.Find("canonical_instrument_id")->as_string(),
              expected.Find("identity_definition_digest")->as_string(),
              fields,
              &error),
          instrument_class + " definition verification");
  }
  std::string error;
  Check(
      DeriveInstrumentId("CASH_EQUITY",
                         "NSE",
                         "NSE_EQ",
                         {{"isin", Json::String("INE002A01018")},
                          {"trading_series", Json::String("EQ")}},
                         &error) == "NSE-CASH-14cfc95d85251914eae612536c350312",
      "legacy cash literal");
}

void TestInstrumentIdentityCorrectionsAndUnderliers() {
  const Json::Object fields = {
      {"contract_series_id", Json::String("NIFTY26DECFUT")},
      {"underlying_reference_class", Json::String("CASH_EQUITY")},
      {"underlying_reference_id",
       Json::String("NSE-CASH-14cfc95d85251914eae612536c350312")},
      {"expiry", Json::String("2026-12-31")}};
  std::string error;
  const std::string original =
      DeriveInstrumentId("EQUITY_FUTURE", "NSE", "NSE_FO", fields, &error);
  Json::Object effective = fields;
  effective["tick_size"] = Json::String("0.05");
  Check(DeriveInstrumentId(
            "EQUITY_FUTURE", "NSE", "NSE_FO", effective, &error) == original,
        "effective correction preserves CID");
  Check(InstrumentDefinitionDigest(
            "EQUITY_FUTURE", "NSE", "NSE_FO", fields, &error) !=
            InstrumentDefinitionDigest(
                "EQUITY_FUTURE", "NSE", "NSE_FO", effective, &error),
        "effective correction changes definition digest");
  Json::Object changed = fields;
  changed["underlying_reference_id"] =
      Json::String("NSE-CASH-00000000000000000000000000000000");
  Check(DeriveInstrumentId("EQUITY_FUTURE", "NSE", "NSE_FO", changed, &error) !=
            original,
        "immutable correction changes CID");
  Json::Object wrong = fields;
  wrong["underlying_reference_class"] = Json::String("CURRENCY_PAIR");
  Check(DeriveInstrumentId("EQUITY_FUTURE", "NSE", "NSE_FO", wrong, &error)
            .empty(),
        "unsupported underlier class rejected");
  Check(!DeriveReferenceAssetId("CURRENCY_PAIR",
                                {{"exchange", Json::String("NSE")},
                                 {"segment", Json::String("NSE_CD")},
                                 {"currency", Json::String("USDINR")}},
                                &error)
             .empty(),
        "typed reference asset derives");
}

void TestInstrumentRegistryProofs() {
  const Json fixture =
      ReadIdentityFixtureFile("instrument-registry-revision.json");
  const RegistryRevision revision =
      ParseRegistryRevisionDocument(*fixture.Find("revision"));
  std::string error;
  Check(ValidateRegistryRevision(revision, &error),
        "registry revision validates");
  ResolutionProof proof;
  Check(ResolveProviderInstrument(revision,
                                  "upstox",
                                  "TEST_KEY",
                                  "2026-06-01",
                                  1700000002000000000,
                                  &proof,
                                  &error),
        "provider instrument resolves");
  Check(
      InstrumentCanonicalJson(Json::ObjectValue(ResolutionProofJson(proof))) ==
          InstrumentCanonicalJson(*fixture.Find("expected_proof")),
      "resolution proof matches golden bytes");
  Check(VerifyResolutionProof(proof, revision, &error),
        "resolution proof verifies");
  const std::string sidecar_dir = TempPath("dataset_identity_sidecar");
  std::filesystem::remove_all(sidecar_dir);
  std::filesystem::create_directories(sidecar_dir);
  const DatasetExpectations expected =
      TestDatasetExpectations({"TEST"}, {"2026-01-01", "2026-01-02"});
  std::ofstream(sidecar_dir + "/" + expected.storage_keys.at("TEST") + ".csv")
      << "date,open,high,low,close,volume\n"
         "2026-01-01,100,103,99,102,1000\n"
         "2026-01-02,102,105,101,104,1200\n";
  Check(WriteDatasetContractWithIdentity(
            sidecar_dir, expected, proof, revision, &error),
        "dataset identity sidecar written");
  Check(VerifyDatasetIdentitySidecar(sidecar_dir, proof, revision, &error),
        "dataset identity sidecar verifies");
  std::ofstream(sidecar_dir + "/manifest.json", std::ios::app) << "tampered";
  Check(!VerifyDatasetIdentitySidecar(sidecar_dir, proof, revision, &error),
        "manifest tampering invalidates identity sidecar");
  std::ifstream sidecar_input(sidecar_dir + "/identity.json");
  const std::string sidecar_bytes(
      (std::istreambuf_iterator<char>(sidecar_input)),
      std::istreambuf_iterator<char>());
  const Json invalid =
      ReadIdentityFixtureFile("instrument-registry-invalid.json");
  for (const Json& row : invalid.Find("payload_number_cases")->array()) {
    Json sidecar;
    Check(Json::Parse(sidecar_bytes, &sidecar, &error),
          "identity sidecar fixture parses for numeric rejection");
    SetJsonMember(&sidecar, "bad", *row.Find("value"));
    std::ofstream(sidecar_dir + "/identity.json", std::ios::trunc)
        << sidecar.Dump();
    Check(!VerifyDatasetIdentitySidecar(sidecar_dir, proof, revision, &error) &&
              !error.empty(),
          "numeric identity sidecar payload rejects cleanly");
  }
  RegistryRevision advanced = revision;
  advanced.registry_revision_digest = std::string(64, '0');
  Check(!ValidateRegistryRevision(advanced, &error),
        "registry revision digest mismatch rejected");
  Check(!ResolveProviderInstrument(
            revision, "upstox", "TEST_KEY", "2026-06-01", 1, &proof, &error),
        "knowledge-time cutoff rejects");
  RegistryRevision foreign = revision;
  foreign.registry_version = "instrument-registry-v1";
  Check(!ValidateRegistryRevision(foreign, &error),
        "foreign registry version rejected");
}

void RefreshRevisionDigest(RegistryRevision* revision) {
  revision->registry_revision_digest = Sha256Hex(InstrumentCanonicalJson(
      Json::ObjectValue(RegistryRevisionJson(*revision, false))));
}

void SortAndRefreshRevision(RegistryRevision* revision) {
  std::sort(
      revision->records.begin(),
      revision->records.end(),
      [](const RegistryRecord& left, const RegistryRecord& right) {
        return std::tie(left.record_kind, left.family_id, left.record_id) <
               std::tie(right.record_kind, right.family_id, right.record_id);
      });
  RefreshRevisionDigest(revision);
}

RegistryRecord MakeRegistryRecord(const std::string& kind,
                                  const std::string& family,
                                  const std::string& id,
                                  const Json::Object& payload) {
  RegistryRecord record;
  record.record_kind = kind;
  record.family_id = family;
  record.record_id = id;
  record.payload = payload;
  record.payload_digest =
      Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(payload)));
  record.valid_from = "2026-01-01";
  record.observed_at_utc_ns = 1700000000000000000;
  record.ingested_at_utc_ns = 1700000001000000000;
  record.source_digest =
      "33d05db39c4419595553028ca8c24cd68f5ff950c4367cd58e2c2f3f29a430a0";
  return record;
}

bool ResolveTestInstrument(const RegistryRevision& revision,
                           const std::string& provider_key,
                           ResolutionProof* proof,
                           std::string* error) {
  return ResolveProviderInstrument(revision,
                                   "upstox",
                                   provider_key,
                                   "2026-06-01",
                                   1700000002000000000,
                                   proof,
                                   error);
}

std::string AddInstrumentRecords(RegistryRevision* revision,
                                 const std::string& instrument_class,
                                 const std::string& exchange,
                                 const std::string& segment,
                                 const Json::Object& fields,
                                 const std::string& listing_id,
                                 const std::string& provider_key) {
  std::string error;
  const std::string canonical_id =
      DeriveInstrumentId(instrument_class, exchange, segment, fields, &error);
  const Json::Object definition = {
      {"canonical_instrument_id", Json::String(canonical_id)},
      {"exchange", Json::String(exchange)},
      {"fields", Json::ObjectValue(fields)},
      {"identity_definition_digest",
       Json::String(InstrumentDefinitionDigest(
           instrument_class, exchange, segment, fields, &error))},
      {"identity_schema_version", Json::String("v1")},
      {"instrument_class", Json::String(instrument_class)},
      {"segment", Json::String(segment)}};
  const Json::Object listing = {
      {"canonical_instrument_id", Json::String(canonical_id)},
      {"listing_id", Json::String(listing_id)},
      {"trading_symbol", Json::String(provider_key)}};
  const Json::Object mapping = {
      {"listing_id", Json::String(listing_id)},
      {"provider", Json::String("upstox")},
      {"provider_instrument_id", Json::String(provider_key)}};
  revision->records.push_back(MakeRegistryRecord("INSTRUMENT_DEFINITION",
                                                 canonical_id,
                                                 "definition-" + provider_key,
                                                 definition));
  revision->records.push_back(MakeRegistryRecord(
      "LISTING", listing_id, "listing-" + provider_key, listing));
  revision->records.push_back(MakeRegistryRecord("PROVIDER_MAPPING",
                                                 "upstox:" + provider_key,
                                                 "mapping-" + provider_key,
                                                 mapping));
  return canonical_id;
}

void TestHistoryIdentityResolution() {
  const Json fixture =
      ReadIdentityFixtureFile("instrument-registry-revision.json");
  RegistryRevision revision =
      ParseRegistryRevisionDocument(*fixture.Find("revision"));
  Json::Object second_fields = {{"isin", Json::String("INE003A01018")},
                                {"trading_series", Json::String("EQ")}};
  const std::string second_id = AddInstrumentRecords(&revision,
                                                     "CASH_EQUITY",
                                                     "NSE",
                                                     "NSE_EQ",
                                                     second_fields,
                                                     "NSE-CASH-LISTING-SECOND",
                                                     "SECOND_KEY");
  SortAndRefreshRevision(&revision);
  std::string registry_error;
  Check(ValidateRegistryRevision(revision, &registry_error),
        "history registry revision validates: " + registry_error);
  ResolutionProof registry_probe;
  Check(ResolveTestInstrument(
            revision, "TEST_KEY", &registry_probe, &registry_error),
        "history base mapping resolves: " + registry_error);
  std::vector<Instrument> targets(2);
  targets[0].symbol = "TEST";
  targets[0].provider_key = "TEST_KEY";
  targets[0].canonical_instrument_id = kFixtureCanonicalId;
  targets[1].symbol = "SECOND";
  targets[1].provider_key = "SECOND_KEY";
  targets[1].canonical_instrument_id = second_id;
  DatasetExpectations contract;
  ResolveHistoryContractIdentities(revision,
                                   "2026-06-01",
                                   1700000002000000000,
                                   targets,
                                   {"NIFTY 50"},
                                   &contract);
  Check(
      contract.symbols.size() == 3 &&
          contract.instrument_ids.at("TEST") == kFixtureCanonicalId &&
          contract.instrument_ids.at("SECOND") == second_id &&
          contract.instrument_ids.at("NIFTY 50").empty(),
      "cash identities resolve while whitespace index aliases stay unresolved");
  Check(contract.storage_keys.at("TEST") != contract.storage_keys.at("SECOND"),
        "resolved instruments receive distinct dataset storage identities");
  targets[1].canonical_instrument_id = kFixtureCanonicalId;
  DatasetExpectations mismatched;
  ResolveHistoryContractIdentities(revision,
                                   "2026-06-01",
                                   1700000002000000000,
                                   targets,
                                   {"NIFTY 50"},
                                   &mismatched);
  Check(mismatched.instrument_ids.at("SECOND").empty() &&
            mismatched.identity_fallback_reasons.at("SECOND").find(
                "mismatched") != std::string::npos,
        "cached identity mismatch is not allowed into a history manifest");
}

void TestInstrumentRegistryLifecycleFailures() {
  const Json fixture =
      ReadIdentityFixtureFile("instrument-registry-revision.json");
  const RegistryRevision revision =
      ParseRegistryRevisionDocument(*fixture.Find("revision"));
  RegistryRecord duplicate = revision.records.front();
  duplicate.record_id = "definition-zz";
  RegistryRevision multiple = revision;
  multiple.records.insert(multiple.records.begin() + 1, duplicate);
  RefreshRevisionDigest(&multiple);
  std::string error;
  Check(ValidateRegistryRevision(multiple, &error),
        "multiple visible heads retain a valid immutable envelope");
  ResolutionProof multiple_proof;
  Check(!ResolveProviderInstrument(multiple,
                                   "upstox",
                                   "TEST_KEY",
                                   "2026-06-01",
                                   1700000002000000000,
                                   &multiple_proof,
                                   &error),
        "multiple visible heads reject affected resolution");
  RegistryRecord conflicting = revision.records.front();
  conflicting.payload["exchange"] = Json::String("BSE");
  conflicting.payload_digest = Sha256Hex(
      InstrumentCanonicalJson(Json::ObjectValue(conflicting.payload)));
  RegistryRevision conflicted = revision;
  conflicted.records.insert(conflicted.records.begin() + 1, conflicting);
  RefreshRevisionDigest(&conflicted);
  Check(ValidateRegistryRevision(conflicted, &error),
        "conflicting duplicate retains a valid immutable envelope");
  ResolutionProof conflicted_proof;
  Check(!ResolveProviderInstrument(conflicted,
                                   "upstox",
                                   "TEST_KEY",
                                   "2026-06-01",
                                   1700000002000000000,
                                   &conflicted_proof,
                                   &error),
        "conflicting duplicate rejects affected resolution");
  RegistryRecord tombstone = revision.records.back();
  tombstone.record_id = "mapping-v2";
  tombstone.supersedes = "mapping-v1";
  tombstone.tombstone = true;
  RegistryRevision retracted = revision;
  retracted.records.push_back(tombstone);
  RefreshRevisionDigest(&retracted);
  ResolutionProof proof;
  Check(!ResolveProviderInstrument(retracted,
                                   "upstox",
                                   "TEST_KEY",
                                   "2026-06-01",
                                   1700000002000000000,
                                   &proof,
                                   &error),
        "tombstoned mapping does not fall back to parent");
  RegistryRevision retried = revision;
  RegistryRecord child = revision.records.back();
  child.record_id = "mapping-v2";
  child.supersedes = "mapping-v1";
  retried.records.push_back(child);
  retried.records.push_back(revision.records.back());
  SortAndRefreshRevision(&retried);
  Check(ValidateRegistryRevision(retried, &error) &&
            ResolveTestInstrument(retried, "TEST_KEY", &proof, &error),
        "identical retry in a supersession chain is idempotent");

  RegistryRevision unrelated = revision;
  RegistryRecord other = revision.records.back();
  other.family_id = "other:KEY";
  other.record_id = "other-mapping-v1";
  other.payload["provider"] = Json::String("other");
  other.payload["provider_instrument_id"] = Json::String("KEY");
  other.payload_digest =
      Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(other.payload)));
  RegistryRecord second = other;
  second.record_id = "other-mapping-v2";
  unrelated.records.push_back(other);
  unrelated.records.push_back(second);
  SortAndRefreshRevision(&unrelated);
  Check(ResolveTestInstrument(unrelated, "TEST_KEY", &proof, &error),
        "unrelated lifecycle failure does not block valid resolution");
  Check(!ResolveProviderInstrument(unrelated,
                                   "other",
                                   "KEY",
                                   "2026-06-01",
                                   1700000002000000000,
                                   &proof,
                                   &error),
        "unrelated malformed family still rejects its own resolution");
}

void TestInstrumentCanonicalBoundariesAndStrictDocuments() {
  std::string error;
  const Json invalid =
      ReadIdentityFixtureFile("instrument-identity-invalid.json");
  for (const Json& row : invalid.Find("cases")->array()) {
    const std::string exchange = row.Find("exchange") == nullptr
                                     ? "NSE"
                                     : row.Find("exchange")->as_string();
    const std::string segment = row.Find("segment") == nullptr
                                    ? "NSE_EQ"
                                    : row.Find("segment")->as_string();
    Check(DeriveInstrumentId(row.Find("class")->as_string(),
                             exchange,
                             segment,
                             row.Find("fields")->object(),
                             &error)
              .empty(),
          "invalid identity golden: " + row.Find("error")->as_string());
  }
  const Json canonical =
      ReadIdentityFixtureFile("instrument-canonical-json.json");
  for (const Json& row : canonical.Find("valid_values")->array()) {
    Check(HexString(InstrumentCanonicalJson(*row.Find("value"))) ==
              row.Find("canonical_hex")->as_string(),
          "canonical JSON golden bytes");
  }
  for (const Json& value : canonical.Find("invalid_values")->array()) {
    bool rejected = false;
    try {
      const std::string ignored = InstrumentCanonicalJson(value);
      (void)ignored;
    } catch (const std::runtime_error&) {
      rejected = true;
    }
    Check(rejected, "non-canonical JSON number rejected");
  }

  Json definition = ReadIdentityFixtureFile("instrument-identity-valid.json")
                        .Find("identities")
                        ->array()
                        .front();
  Check(VerifyInstrumentDefinitionDocument(definition, &error),
        "strict definition document accepts golden");
  Json foreign = definition;
  SetJsonMember(&foreign, "identity_schema_version", Json::String("v2"));
  Check(!VerifyInstrumentDefinitionDocument(foreign, &error),
        "foreign definition version rejected");
  Json extra = definition;
  SetJsonMember(&extra, "unexpected", Json::Bool(true));
  Check(!VerifyInstrumentDefinitionDocument(extra, &error),
        "additional definition property rejected");
  Json missing = definition;
  EraseJsonMember(&missing, "identity_definition_digest");
  Check(!VerifyInstrumentDefinitionDocument(missing, &error),
        "missing definition digest rejected");
  Json wrong_fields = definition;
  SetJsonMember(&wrong_fields, "fields", Json::Array({}));
  Check(!VerifyInstrumentDefinitionDocument(wrong_fields, &error),
        "wrong definition fields type rejected");
  const Json identity_document =
      ReadIdentityFixtureFile("instrument-identity-valid.json");
  Json etf_alias = identity_document.Find("identities")->array()[1];
  EraseJsonMember(&etf_alias, "canonical_preimage_hex");
  Json::Object etf_fields = etf_alias.Find("fields")->object();
  etf_fields["ets"] = etf_fields.at("series");
  etf_fields.erase("series");
  SetJsonMember(&etf_alias, "fields", Json::ObjectValue(etf_fields));
  Check(!VerifyInstrumentDefinitionDocument(etf_alias, &error),
        "definition document rejects ETF input alias");
  Json option_alias = identity_document.Find("identities")->array()[4];
  EraseJsonMember(&option_alias, "canonical_preimage_hex");
  Json::Object option_fields = option_alias.Find("fields")->object();
  option_fields["option_type"] = Json::String("CALL");
  SetJsonMember(&option_alias, "fields", Json::ObjectValue(option_fields));
  Check(!VerifyInstrumentDefinitionDocument(option_alias, &error),
        "definition document rejects option input alias");

  const Json revision =
      *ReadIdentityFixtureFile("instrument-registry-revision.json")
           .Find("revision");
  RegistryRevision parsed;
  Json extra_revision = revision;
  SetJsonMember(&extra_revision, "unexpected", Json::Null());
  Check(!ParseRegistryRevision(extra_revision, &parsed, &error),
        "additional registry revision property rejected");
  Json wrong_record = revision;
  std::vector<Json> records = wrong_record.Find("records")->array();
  SetJsonMember(&records.front(), "tombstone", Json::String("false"));
  SetJsonMember(&wrong_record, "records", Json::Array(records));
  Check(!ParseRegistryRevision(wrong_record, &parsed, &error),
        "wrong registry tombstone type rejected");
  Json extra_record = revision;
  records = extra_record.Find("records")->array();
  SetJsonMember(&records.front(), "unexpected", Json::Null());
  SetJsonMember(&extra_record, "records", Json::Array(records));
  Check(!ParseRegistryRevision(extra_record, &parsed, &error),
        "additional registry record property rejected");
  const Json invalid_registry =
      ReadIdentityFixtureFile("instrument-registry-invalid.json");
  for (const Json& row :
       invalid_registry.Find("payload_number_cases")->array()) {
    Json malformed = revision;
    std::vector<Json> malformed_records = malformed.Find("records")->array();
    Json::Object payload = malformed_records.front().Find("payload")->object();
    payload["bad"] = *row.Find("value");
    SetJsonMember(
        &malformed_records.front(), "payload", Json::ObjectValue(payload));
    SetJsonMember(&malformed, "records", Json::Array(malformed_records));
    Check(!ParseRegistryRevision(malformed, &parsed, &error) && !error.empty(),
          "numeric registry payload rejects cleanly through native parser");
    const RegistryRevision in_memory = ParseRegistryRevisionDocument(malformed);
    Check(!ValidateRegistryRevision(in_memory, &error) && !error.empty(),
          "numeric registry payload rejects cleanly through native validator");
  }
}

void TestInstrumentListingAndUnderlierResolution() {
  const Json fixture =
      ReadIdentityFixtureFile("instrument-registry-revision.json");
  const RegistryRevision revision =
      ParseRegistryRevisionDocument(*fixture.Find("revision"));
  ResolutionProof proof;
  std::string error;
  const Json invalid =
      ReadIdentityFixtureFile("instrument-registry-invalid.json");
  for (const Json& row : invalid.Find("listing_field_cases")->array()) {
    RegistryRevision malformed = revision;
    for (auto& candidate : malformed.records) {
      if (candidate.record_kind == "LISTING") {
        candidate.payload[row.Find("field")->as_string()] = *row.Find("value");
        candidate.payload_digest = Sha256Hex(
            InstrumentCanonicalJson(Json::ObjectValue(candidate.payload)));
      }
    }
    RefreshRevisionDigest(&malformed);
    Check(!ResolveTestInstrument(malformed, "TEST_KEY", &proof, &error),
          "malformed listing field rejects resolution");
  }
  RegistryRevision ambiguous = revision;
  RegistryRecord second = revision.records[1];
  second.family_id = "NSE-CASH-LISTING-SECOND";
  second.record_id = "listing-v2-second";
  second.payload["listing_id"] = Json::String(second.family_id);
  second.payload_digest =
      Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(second.payload)));
  ambiguous.records.push_back(second);
  SortAndRefreshRevision(&ambiguous);
  Check(!ResolveTestInstrument(ambiguous, "TEST_KEY", &proof, &error),
        "overlapping active listings reject resolution");
  for (auto& row : ambiguous.records) {
    if (row.family_id == second.family_id)
      row.valid_to = "2026-06-01";
  }
  RefreshRevisionDigest(&ambiguous);
  Check(ResolveTestInstrument(ambiguous, "TEST_KEY", &proof, &error),
        "non-overlapping listing does not create ambiguity");

  const Json identities =
      ReadIdentityFixtureFile("instrument-identity-valid.json");
  RegistryRevision derivative = revision;
  for (const Json& identity : identities.Find("identities")->array()) {
    if (identity.Find("instrument_class")->as_string() == "EQUITY_FUTURE") {
      AddInstrumentRecords(&derivative,
                           "EQUITY_FUTURE",
                           identity.Find("exchange")->as_string(),
                           identity.Find("segment")->as_string(),
                           identity.Find("fields")->object(),
                           "FUT-LISTING",
                           "FUT_KEY");
      break;
    }
  }
  SortAndRefreshRevision(&derivative);
  Check(ResolveTestInstrument(derivative, "FUT_KEY", &proof, &error) &&
            proof.instrument_class == "EQUITY_FUTURE",
        "derivative resolves with active instrument underlier");

  RegistryRevision referenced = revision;
  Json::Object reference_fields;
  for (const Json& identity : identities.Find("identities")->array()) {
    if (identity.Find("instrument_class")->as_string() == "CURRENCY_FUTURE") {
      AddInstrumentRecords(&referenced,
                           "CURRENCY_FUTURE",
                           identity.Find("exchange")->as_string(),
                           identity.Find("segment")->as_string(),
                           identity.Find("fields")->object(),
                           "CURRENCY-FUT-LISTING",
                           "CURRENCY_FUT_KEY");
      reference_fields = {{"exchange", Json::String("NSE")},
                          {"segment", Json::String("NSE_CD")},
                          {"currency", Json::String("USDINR")}};
      const std::string reference_id = identity.Find("fields")
                                           ->object()
                                           .at("underlying_reference_id")
                                           .as_string();
      const Json::Object reference = {
          {"fields", Json::ObjectValue(reference_fields)},
          {"reference_asset_id", Json::String(reference_id)},
          {"reference_class", Json::String("CURRENCY_PAIR")},
          {"reference_schema_version", Json::String("v1")}};
      referenced.records.push_back(MakeRegistryRecord("REFERENCE_ASSET",
                                                      reference_id,
                                                      "reference-currency-pair",
                                                      reference));
      break;
    }
  }
  SortAndRefreshRevision(&referenced);
  Check(ResolveTestInstrument(referenced, "CURRENCY_FUT_KEY", &proof, &error) &&
            proof.instrument_class == "CURRENCY_FUTURE",
        "derivative resolves with typed reference asset");
  for (auto& row : referenced.records) {
    if (row.record_kind == "REFERENCE_ASSET") {
      SetJsonMember(&row.payload["fields"], "currency", Json::String("EURINR"));
      row.payload_digest =
          Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(row.payload)));
    }
  }
  RefreshRevisionDigest(&referenced);
  Check(!ResolveTestInstrument(referenced, "CURRENCY_FUT_KEY", &proof, &error),
        "mismatched typed reference asset rejects resolution");
  referenced.records.erase(std::remove_if(referenced.records.begin(),
                                          referenced.records.end(),
                                          [](const RegistryRecord& row) {
                                            return row.record_kind ==
                                                   "REFERENCE_ASSET";
                                          }),
                           referenced.records.end());
  RefreshRevisionDigest(&referenced);
  Check(!ResolveTestInstrument(referenced, "CURRENCY_FUT_KEY", &proof, &error),
        "missing typed reference asset rejects resolution");
}

void TestInstrumentContractDigestOutsideSource() {
  const Json fixture =
      ReadIdentityFixtureFile("instrument-registry-revision.json");
  const RegistryRevision revision =
      ParseRegistryRevisionDocument(*fixture.Find("revision"));
  const std::filesystem::path original = std::filesystem::current_path();
  const std::filesystem::path temporary = TempPath("identity_cwd");
  std::filesystem::remove_all(temporary);
  std::filesystem::create_directories(temporary);
  bool resolved = false;
  std::string error;
  ResolutionProof proof;
  try {
    std::filesystem::current_path(temporary);
    resolved = ValidateRegistryRevision(revision, &error) &&
               ResolveTestInstrument(revision, "TEST_KEY", &proof, &error);
    std::filesystem::current_path(original);
  } catch (...) {
    std::filesystem::current_path(original);
    throw;
  }
  std::filesystem::remove_all(temporary);
  Check(resolved, "registry proof does not depend on source working directory");
}

int main() {
  using namespace quant;
  TestMoney();
  TestPaperRiskAndFreshness();
  TestRiskAuthorizationBinding();
  TestRiskAuthorizationContext();
  TestCancelAfterPartialReplay();
  TestImpossibleFilledStateReplay();
  TestAmbiguousStateRecovery();
  TestMalformedFillReplay();
  TestUniverseTransactionConsistency();
  TestPublicationFilesystemBoundary();
  TestHistoryPublicationFilesystem();
  TestHistoryRequestAndRawBoundaries();
  TestEventRuntimeOrdering();
  TestDatasetManifestContract();
  TestAtomicHistoryGenerations();
  TestInstrumentReferenceModel();
  TestProviderHistoryValidation();
  TestExactIntegerOpenInterest();
  TestUpstoxQuoteTimestampNormalization();
  TestIsoTimestampFailClosed();
  TestQuoteVolumeValidity();
  TestPaperOrderReducer();
  TestFillAverageArithmetic();
  TestReplayFillConflicts();
  TestAssetAndComplianceContracts();
  TestPaperRehydration();
  TestMixedJournalCompleteReinitialization();
  TestDeterministicEventRuntime();
  TestUniversePublishRecovery();
  TestAccountingReplayIntegrity();
  TestCanonicalDateFixture();
  TestMoneyAdversarial();
  TestConfigParsing();
  TestCosts();
  TestAccounting();
  TestPortfolioProperty();
  TestRisk();
  TestFeatures();
  TestFeatureCrossLanguage();
  TestJournal();
  TestJournalCrashBoundaries();
  TestJson();
  TestNormalization();
  TestOrders();
  TestBacktest();
  TestTerminalAccounting();
  TestGunzip();
  TestHttpTransportBoundaries();
  TestCsv();
  TestFreshnessSemantics();
  TestDailyRiskLimit();
  TestRiskPersistence();
  TestRiskPersistenceFailurePoisonsAuthority();
  TestExchangeCalendarAndPnlRecovery();
  TestJournalCanonicalAndFilesystemSafety();
  TestMarkedSaleAndCostBoundaries();
  TestHighWaterAndMoneyBounds();
  TestDynamicSizing();
  TestSizingConstraints();
  TestExecutionSemantics();
  TestKdbxGate();
#ifdef QUANT_HAS_KDBX
  TestKdbxIsolatedAdmission();
#endif
  TestKdbxCheckpointContract();
  TestExactIntegerPersistence();
  TestPaperExecution();
  TestPaperPartialAndReplay();
  TestSourceAdmissibleGate();
  TestJournalReplaySourceBoundary();
  TestMarketDataPipeline();
  TestWallClockJournalReplay();
  TestMarketDataSourceAdmissibility();
  TestCanonicalIdentityContract();
  TestRawUniverseCensus();
  TestFullUniverseHistory();
  TestInstrumentIdentityGoldenContracts();
  TestHistoryIdentityResolution();
  TestInstrumentIdentityCorrectionsAndUnderliers();
  TestInstrumentRegistryProofs();
  TestInstrumentRegistryLifecycleFailures();
  TestInstrumentCanonicalBoundariesAndStrictDocuments();
  TestInstrumentListingAndUnderlierResolution();
  TestInstrumentContractDigestOutsideSource();
  std::cout << "checks=" << g_checks << " failures=" << g_failures << "\n";
  return g_failures == 0 ? 0 : 1;
}
