#include "quant.hpp"

#include "quant/instrument_identity.hpp"
#include "financial_lifecycle.hpp"
#include "upstox_readonly.hpp"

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

std::vector<std::pair<std::string, std::string>> HistoryRequestBatches(
    int64_t now_ms, size_t history_days);
std::string HistoryRawResponsePath(const std::string& directory,
                                   const std::string& symbol,
                                   const std::string& content);
bool ReconcileHistorySessions(const ExchangeCalendar& calendar,
                              const std::string& symbol,
                              const std::string& requested_from,
                              const std::string& requested_to,
                              const std::vector<std::string>& observed_dates,
                              std::vector<std::string>* failures);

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
      return;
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
    std::time_t day = static_cast<std::time_t>(1704067200) + i * 86400;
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

constexpr const char* kFixtureVenue = "NSE";
constexpr const char* kFixtureListingId = "NSE-EQ";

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

  quote.volume_validity = VolumeValidity::kValid;

  quote.provenance_capture_sha256 = Sha256Hex("TEST-ONLY-QUOTE-FIXTURE");
  quote.provenance_entitlement_ref = "TEST-ONLY-FIXTURE-ENTITLEMENT";
  quote.provenance_observed_at_ms = now;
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

OrderIntent TestIntent(const std::string& symbol,
                       OrderSide side,
                       int quantity,
                       Money limit_price) {
  OrderIntent order;
  order.id = "order-offline-fixture";
  order.symbol = symbol;
  order.side = side;
  order.quantity = quantity;
  order.limit_price = limit_price;
  order.client_order_id = "client-offline-fixture";
  order.instrument_key = "INSTRUMENT-TEST";
  order.venue = kFixtureVenue;
  order.listing_id = kFixtureListingId;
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
    const time_t first = static_cast<time_t>(1577836800);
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

Quote MarketQuoteFor(const OrderIntent& order) {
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

  quote.provenance_capture_sha256 = Sha256Hex("TEST-ONLY-QUOTE-FIXTURE");
  quote.provenance_entitlement_ref = "TEST-ONLY-FIXTURE-ENTITLEMENT";
  quote.provenance_observed_at_ms = 1700000000000LL;
  return quote;
}

RiskAuthorization ApprovedAuthorization(const OrderIntent& order) {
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
  std::getline(input, line);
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
  costs.status = CalculationStatus::kEstimated;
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

  const HistoryParseResult bounded =
      BuildHistoryCsv(valid, "AAA", "2026-01-01", "2026-01-02");
  Check(bounded.errors.empty() && bounded.accepted == 2,
        "inclusive requested history window accepts both boundary dates");
  const HistoryParseResult before_window =
      BuildHistoryCsv(Json::Array({ValidCandleRow("2025-12-31")}),
                      "AAA",
                      "2026-01-01",
                      "2026-01-02");
  Check(!before_window.errors.empty() &&
            before_window.errors.front().find("outside requested window") !=
                std::string::npos,
        "candle before the requested window is rejected");
  const HistoryParseResult after_window =
      BuildHistoryCsv(Json::Array({ValidCandleRow("2026-01-03")}),
                      "AAA",
                      "2026-01-01",
                      "2026-01-02");
  Check(!after_window.errors.empty() &&
            after_window.errors.front().find("outside requested window") !=
                std::string::npos,
        "candle after the requested window is rejected");
  const HistoryParseResult invalid_window =
      BuildHistoryCsv(valid, "AAA", "2026-01-03", "2026-01-02");
  Check(!invalid_window.errors.empty() && invalid_window.accepted == 0,
        "reversed requested history window fails closed");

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

void TestHistoryCalendarReconciliation() {
  const std::vector<std::string> artifact_dates = {
      "2026-01-03", "2026-01-05", "2026-01-07"};
  Json::Object root;
  root["schema_version"] = Json::String("exchange-calendar-v1");
  root["calendar_id"] = Json::String("SPARSE-NSE-CALENDAR-TEST-v1");
  root["exchange"] = Json::String("NSE");
  root["segment"] = Json::String("NSE_EQ");
  root["timezone"] = Json::String("Asia/Kolkata");
  root["source_class"] = Json::String("SYNTHETIC_TEST");
  std::vector<Json> sessions;
  constexpr int64_t first_midnight = 1767225600;
  for (size_t i = 0; i < artifact_dates.size(); ++i) {
    const int64_t midnight =
        first_midnight + static_cast<int64_t>(i * 2) * 86400;
    Json::Object session;
    session["session_id"] =
        Json::String("NSE_EQ|" + artifact_dates[i] + "|NORMAL_OPEN");
    session["market_date"] = Json::String(artifact_dates[i]);
    session["open_ms"] = Json::Integer((midnight + 3 * 3600 + 45 * 60) * 1000);
    session["close_ms"] = Json::Integer((midnight + 10 * 3600) * 1000);
    session["status"] = Json::String("NORMAL_OPEN");
    sessions.push_back(Json::ObjectValue(std::move(session)));
  }
  root["sessions"] = Json::Array(std::move(sessions));
  const std::string content = Json::ObjectValue(std::move(root)).Dump();
  const std::string path = TempPath("sparse_history_calendar.json");
  WriteBinaryFile(path, content);
  std::string error;
  const auto calendar =
      ExchangeCalendar::Load(path, Sha256Hex(content), true, &error);
  Check(calendar != nullptr, "sparse history calendar loads: " + error);
  if (calendar == nullptr)
    return;

  Check(calendar->ExpectedMarketDates("2026-01-03", "2026-01-07") ==
            artifact_dates,
        "expected sessions come only from digest-verified NORMAL_OPEN records");
  Check(calendar->ExpectedMarketDates("2026-01-05", "2026-01-07") ==
            std::vector<std::string>({"2026-01-05", "2026-01-07"}),
        "expected session range includes both requested boundaries");
  Check(calendar->ExpectedMarketDates("2026-01-08", "2026-01-03").empty() &&
            calendar->ExpectedMarketDates("2026-02-31", "2026-03-01").empty(),
        "invalid expected-session ranges return no inferred dates");
  Check(calendar->ExpectedMarketDates("2026-01-01", "2026-01-10").empty() &&
            !calendar->CoversMarketDateRange("2026-01-01", "2026-01-10"),
        "sessions inside an artifact do not prove coverage beyond its bounds");

  auto contains_failure = [](const std::vector<std::string>& failures,
                             const std::string& text) {
    return std::any_of(
        failures.begin(), failures.end(), [&](const std::string& failure) {
          return failure.find(text) != std::string::npos;
        });
  };
  std::vector<std::string> failures;
  const bool outside_artifact = ReconcileHistorySessions(
      *calendar, "AAA", "2026-01-01", "2026-01-10", artifact_dates, &failures);
  Check(
      !outside_artifact &&
          contains_failure(failures,
                           "calendar artifact does not cover requested window"),
      "calendar coverage outside the artifact fails even with known sessions");
  failures.clear();
  const bool aaa_reconciled = ReconcileHistorySessions(
      *calendar, "AAA", "2026-01-03", "2026-01-07", artifact_dates, &failures);
  const bool bbb_reconciled =
      ReconcileHistorySessions(*calendar,
                               "BBB",
                               "2026-01-03",
                               "2026-01-07",
                               {"2026-01-03", "2026-01-07"},
                               &failures);
  Check(aaa_reconciled && !bbb_reconciled &&
            contains_failure(failures,
                             "BBB: missing expected session 2026-01-05"),
        "one instrument cannot satisfy another instrument's missing session");

  failures.clear();
  const bool unexpected = ReconcileHistorySessions(
      *calendar,
      "AAA",
      "2026-01-03",
      "2026-01-07",
      {"2026-01-03", "2026-01-05", "2026-01-06", "2026-01-07"},
      &failures);
  Check(!unexpected && contains_failure(
                           failures, "unexpected returned session 2026-01-06"),
        "returned weekday absent from the artifact is an unexpected session");

  const Json batch_one =
      Json::Array({ValidCandleRow("2026-01-03"), ValidCandleRow("2026-01-05")});
  const Json batch_two =
      Json::Array({ValidCandleRow("2026-01-05"), ValidCandleRow("2026-01-07")});
  const HistoryParseResult first_batch =
      BuildHistoryCsv(batch_one, "AAA", "2026-01-03", "2026-01-05");
  const HistoryParseResult second_batch =
      BuildHistoryCsv(batch_two, "AAA", "2026-01-05", "2026-01-07");
  Check(first_batch.errors.empty() && second_batch.errors.empty(),
        "overlapping provider batches are independently well formed");
  std::vector<Json> aggregate_rows = batch_one.array();
  aggregate_rows.insert(
      aggregate_rows.end(), batch_two.array().begin(), batch_two.array().end());
  const HistoryParseResult aggregate = BuildHistoryCsv(
      Json::Array(aggregate_rows), "AAA", "2026-01-03", "2026-01-07");
  Check(!aggregate.errors.empty() &&
            contains_failure(aggregate.errors, "duplicate date 2026-01-05"),
        "duplicate session across provider batches rejects the aggregate");
  failures.clear();
  const bool duplicates = ReconcileHistorySessions(
      *calendar,
      "AAA",
      "2026-01-03",
      "2026-01-07",
      {"2026-01-03", "2026-01-05", "2026-01-05", "2026-01-07"},
      &failures);
  Check(
      !duplicates && contains_failure(failures, "duplicate session 2026-01-05"),
      "duplicate session across batches prevents calendar reconciliation");

  const HistoryParseResult batch_violation =
      BuildHistoryCsv(Json::Array({ValidCandleRow("2026-01-07")}),
                      "AAA",
                      "2026-01-03",
                      "2026-01-05");
  Check(!batch_violation.errors.empty() &&
            contains_failure(batch_violation.errors,
                             "outside requested window 2026-01-03..2026-01-05"),
        "provider batch is validated against its own inclusive from/to range");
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
  const int64_t fixed_now_ms = static_cast<int64_t>(timegm(&fixed_tm)) * 1000;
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
  for (const std::string symbol :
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
  const time_t boundary = static_cast<time_t>(1704133800);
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
  costs.status = CalculationStatus::kEstimated;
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

void TestRiskAuthorizationBinding() {
  OrderIntent order =
      TestIntent("AAA", OrderSide::kBuy, 2, Money::FromRupees(100.0));
  const RiskAuthorization good = ApprovedAuthorization(order);
  Check(good.valid(), "risk engine produces a valid capability");
  const int64_t now = NowMs();
  const Config config = TestConfig();
  std::string error;
  Check(good.Verify(order, config, now, &error),
        "authorization verifies its exact order contract");
  OrderIntent other = order;
  other.id = "another-order";
  Check(!good.Verify(other, config, now, &error),
        "authorization bound to another order is rejected");
  OrderIntent tampered = order;
  tampered.quantity = 3;
  Check(!good.Verify(tampered, config, now, &error),
        "order mutation invalidates the authorization");
}

void TestRiskAuthorizationContext() {
  OrderIntent order =
      TestIntent("AAA", OrderSide::kBuy, 2, Money::FromRupees(100.0));
  order.instrument_key = "INSTRUMENT-AAA";
  auto state = std::make_shared<DailyRiskState>();
  auto portfolio = std::make_shared<Portfolio>(Money::FromRupees(100000.0));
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
  Check(!authority
             .Authorize(wrong_signal, wrong_quote, *portfolio, order, NowMs())
             .valid(),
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
      authority.Authorize(signal, quote, *portfolio, order, now);
  Check(valid.valid(), "matching context issues authorization");
  std::string error;
  state->policy_version = "RISK-POLICY-CHANGED";
  Check(!valid.VerifyRiskState(*state, now, &error),
        "policy change revokes outstanding authorization");
  state->policy_version = "RISK-2026-11-26-v1";
  state->journal_sequence += 1;
  Check(!valid.VerifyRiskState(*state, now, &error),
        "state revision change revokes outstanding authorization");
  state->journal_sequence -= 1;
  state->halted = true;
  state->halt_reason = "test kill switch";
  Check(!valid.VerifyRiskState(*state, now, &error),
        "kill switch revokes outstanding authorization");
  state->halted = false;

  Quote changed = quote;
  changed.sequence = quote.sequence + 1;
  const RiskAuthorization second =
      authority.Authorize(signal, changed, *portfolio, order, NowMs());
  Check(second.valid() && second.VerifyMarketDataSnapshot(changed, &error),
        "current authorization accepts its current market snapshot");
  OrderIntent venue_order = order;
  venue_order.venue = "BSE";
  Check(!second.Verify(venue_order, config, now, &error),
        "venue mutation after issuance is rejected");
  Signal missing_signal = signal;
  missing_signal.permanent_id.clear();
  Check(!authority.Authorize(missing_signal, quote, *portfolio, order, NowMs())
             .valid(),
        "missing signal identity fails closed");
  Quote missing_quote = quote;
  missing_quote.permanent_id.clear();
  Check(!second.VerifyMarketDataSnapshot(missing_quote, &error),
        "market snapshot with missing identity is rejected");
}

void TestCanonicalIdentityContract() {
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

  Instrument instrument;
  instrument.symbol = "TEST";
  instrument.exchange = "NSE";
  instrument.isin = "INE002A01018";
  instrument.provider_key = "NSE_EQ|INE002A01018";
  instrument.canonical_instrument_id =
      CanonicalInstrumentId("NSE", "NSE_EQ", "INE002A01018", "EQ");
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
  Quote quote = NormalizeUpstoxQuote(Json::ObjectValue(item),
                                     instrument.symbol,
                                     instrument.provider_key,
                                     &proof);

  quote.provenance_capture_sha256 = Sha256Hex(Json::ObjectValue(item).Dump());
  quote.provenance_entitlement_ref = "TEST-ONLY-FIXTURE-ENTITLEMENT";
  quote.provenance_observed_at_ms = now;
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
  Check(!risk.Evaluate(signal, no_id, deep, now).approved,
        "empty quote canonical ID is rejected");
  Signal no_signal_id = signal;
  no_signal_id.canonical_instrument_id.clear();
  Check(!risk.Evaluate(no_signal_id, quote, deep, now).approved,
        "empty signal canonical ID is rejected");
  Quote wrong_id = quote;
  wrong_id.canonical_instrument_id = "NSE-CASH-OTHER";
  Check(!risk.Evaluate(signal, wrong_id, deep, now).approved,
        "mismatched canonical ID is rejected");

  OrderIntent order =
      TestIntent("TEST", OrderSide::kBuy, 1, Money::FromRupees(100.0));
  const RiskAuthorization authorization = ApprovedAuthorization(order);
  Check(authorization.valid() &&
            authorization.canonical_instrument_id() == kFixtureCanonicalId,
        "authorization binds the canonical ID");
  Quote snapshot = MarketQuoteFor(order);
  std::string error;
  Check(authorization.VerifyMarketDataSnapshot(snapshot, &error),
        "authorized snapshot verifies with the canonical ID");
  snapshot.canonical_instrument_id.clear();
  Check(!authorization.VerifyMarketDataSnapshot(snapshot, &error),
        "snapshot with unknown canonical ID cannot satisfy authorization");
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
    if (require_bar_provenance &&
        (!ValidateCaptureProvenance(candle.provenance_capture_sha256,
                                    candle.provenance_entitlement_ref,
                                    candle.provenance_observed_at_ms,
                                    true,
                                    error) ||
         candle.journal_sequence == 0 || candle.journal_event_id.empty() ||
         candle.source == Provider::kUnknown ||
         candle.dataset_manifest_bytes_sha256.size() != 64)) {
      if (error && error->empty())
        *error = "incomplete v4 bar provenance";
      return false;
    }
    ++bars;
    last_symbol = symbol;
    last_close = candle.close;
    last_bar = candle;
    saw_bar = true;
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
  Candle last_bar;
  bool saw_quote = false;
  bool saw_bar = false;
  bool require_bar_provenance = false;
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
  Quote unbound = quote;
  unbound.provenance_capture_sha256.clear();
  Check(!SourceAdmissible(unbound, &reason) &&
            reason.find("provenance is unbound") != std::string::npos,
        "provider label without capture provenance is refused (R9-017)");
  Quote partial_provenance = quote;
  partial_provenance.provenance_entitlement_ref.clear();
  Check(!SourceAdmissible(partial_provenance, &reason) &&
            reason.find("provenance is unbound") != std::string::npos,
        "partial provenance is refused with a precise reason");
  Quote bad_digest = quote;
  bad_digest.provenance_capture_sha256 = "not-a-sha256";
  Check(!SourceAdmissible(bad_digest, &reason) &&
            reason.find("capture digest") != std::string::npos,
        "malformed capture digest is refused with a precise reason");
  Quote bad_entitlement = quote;
  bad_entitlement.provenance_entitlement_ref = "HAS SPACE";
  Check(!SourceAdmissible(bad_entitlement, &reason) &&
            reason.find("entitlement") != std::string::npos,
        "malformed entitlement reference is refused with a precise reason");
  Quote bad_observed = quote;
  bad_observed.provenance_observed_at_ms = -1;
  Check(!SourceAdmissible(bad_observed, &reason) &&
            reason.find("observed-at") != std::string::npos,
        "non-positive provenance observed-at is refused precisely");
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
                                   bool include_validity = true,
                                   bool include_provenance = true) {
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
    if (include_provenance) {
      payload["provenance_capture_sha256"] =
          Json::String(Sha256Hex("TEST-ONLY-REPLAY-FIXTURE"));
      payload["provenance_entitlement_ref"] =
          Json::String("TEST-ONLY-FIXTURE-ENTITLEMENT");
      payload["provenance_observed_at_ms"] = Json::Integer(now - 700);
    }
    return Json::ObjectValue(payload).Dump();
  };
  const auto candle_payload = [now](Provider source,
                                    bool include_source = true,
                                    bool include_provenance = true) {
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
    if (include_provenance) {
      payload["provenance_capture_sha256"] =
          Json::String(Sha256Hex("TEST-ONLY-REPLAY-FIXTURE"));
      payload["provenance_entitlement_ref"] =
          Json::String("TEST-ONLY-FIXTURE-ENTITLEMENT");
      payload["provenance_observed_at_ms"] = Json::Integer(now - 700);
    }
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
  expect_blocked("quote_missing_provenance",
                 quote_payload(Provider::kUpstox, true, true, false),
                 EventType::kQuote,
                 now,
                 "provenance is unbound");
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
  expect_blocked("candle_missing_provenance",
                 candle_payload(Provider::kUpstox, true, false),
                 EventType::kCandle,
                 now,
                 "provenance is unbound");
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
  Check(!risk.Evaluate(signal, synthetic, portfolio, now).approved,
        "synthetic quote is rejected with an explicit reason");
  Quote unknown = verified;
  unknown.source = Provider::kUnknown;
  unknown.provider_key = "UPSTOX:TEST";
  unknown.receive_timestamp_ms = 1000;
  Check(!risk.Evaluate(signal, unknown, portfolio, now).approved,
        "unattributed quote is rejected with an explicit reason");

  OrderIntent order =
      TestIntent("TEST", OrderSide::kBuy, 1, Money::FromRupees(100.0));
  Config authority_config = config;
  authority_config.max_participation_fraction = 1.0;
  RiskEngine authority(authority_config, std::make_shared<DailyRiskState>());
  Portfolio deep(Money::FromRupees(1000000.0));
  const RiskAuthorization approved =
      authority.Authorize(signal, verified, deep, order, now);
  Check(approved.valid(), "provider-sourced quote issues authorization");
  std::string snapshot_error;
  Check(approved.VerifyMarketDataSnapshot(verified, &snapshot_error),
        "authorized market snapshot still verifies");
  Check(!approved.VerifyMarketDataSnapshot(synthetic, &snapshot_error),
        "synthetic market snapshot cannot satisfy authorization");
  Quote unbound_snapshot = verified;
  unbound_snapshot.provenance_entitlement_ref.clear();
  Check(
      !authority.Authorize(signal, unbound_snapshot, deep, order, now).valid(),
      "authorization from unbound-provenance quote is refused (R9-017)");
  Quote tampered_provenance = verified;
  tampered_provenance.provenance_capture_sha256 =
      Sha256Hex("TEST-ONLY-TAMPERED-FIXTURE");
  Check(
      !approved.VerifyMarketDataSnapshot(tampered_provenance, &snapshot_error),
      "tampered capture digest cannot satisfy authorization (R9-017)");
  Quote swapped_entitlement = verified;
  swapped_entitlement.provenance_entitlement_ref = "OTHER-ENTITLEMENT";
  Check(
      !approved.VerifyMarketDataSnapshot(swapped_entitlement, &snapshot_error),
      "swapped entitlement cannot satisfy authorization (R9-017)");
  Check(!authority.Authorize(signal, synthetic, deep, order, now).valid(),
        "authorization built from a synthetic quote is refused");

  const std::string path = TempPath("source_admissibility.jnl");
  std::remove(path.c_str());
  std::string error;
  Journal journal;
  Check(journal.Open(path, &error), "source admissibility journal opens");
  MarketDataPipeline pipeline(&journal);
  Check(!pipeline.IngestQuote(synthetic, &error),
        "synthetic quote cannot enter the durable pipeline");
  Check(!pipeline.IngestQuote(unknown, &error),
        "unattributed quote cannot enter the durable pipeline");
  Quote fyers = verified;
  fyers.source = Provider::kFyers;
  fyers.provider_key = "FYERS:TEST";
  fyers.receive_timestamp_ms = 1000;
  Check(pipeline.IngestQuote(fyers, &error),
        "provenance-bound quote is journalled");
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
        "universe recovery ignores unrelated records");
  reopened.Close();
  std::filesystem::remove_all(directory);
}

void TestUpstoxReadOnlyContracts() {
  using namespace nirnay;
  UpstoxReadOnlySnapshot snapshot;
  Json profile;
  std::string error;
  Check(
      Json::Parse(
          R"({"user_id":"offline-user","is_active":true,"exchanges":["NSE"],"products":["CNC","MIS"],"order_types":["MARKET","LIMIT"]})",
          &profile,
          &error),
      "profile fixture parses");
  Check(ParseUpstoxProfileReadOnly(profile, &snapshot) &&
            snapshot.profile_active && snapshot.nse_entitled &&
            snapshot.delivery_product_enabled &&
            snapshot.intraday_product_enabled &&
            snapshot.market_and_limit_enabled,
        "documented profile capabilities are bound");
  Json ips;
  Check(Json::Parse(
            R"({"primary_ip":"203.0.113.10","secondary_ip":"203.0.113.11"})",
            &ips,
            &error),
        "registered IP fixture parses");
  Check(ParseUpstoxStaticIpsReadOnly(ips, &snapshot) &&
            snapshot.registered_ip_count == 2,
        "registered IP metadata is parsed without asserting egress");
  Json kill_switch;
  Check(
      Json::Parse(
          R"([{"segment":"NSE_FO","segment_status":"ACTIVE","kill_switch_enabled":true},{"segment":"NSE_EQ","segment_status":"ACTIVE","kill_switch_enabled":false}])",
          &kill_switch,
          &error),
      "kill-switch array fixture parses");
  Check(ParseUpstoxKillSwitchReadOnly(kill_switch, &snapshot) &&
            snapshot.nse_eq_segment_active &&
            !snapshot.nse_eq_kill_switch_enabled,
        "per-segment kill-switch state is not inferred from exchange status");
  Json funds;
  Check(Json::Parse(R"({"equity":{"available_margin":0}})", &funds, &error),
        "funds fixture parses");
  Check(ParseUpstoxFundsReadOnly(funds, &snapshot) && !snapshot.funds_available,
        "zero available funds remain zero rather than a risk assumption");

  Json missing;
  Check(Json::Parse("[]", &missing, &error), "empty segment fixture parses");
  Check(!ParseUpstoxKillSwitchReadOnly(missing, &snapshot),
        "missing NSE_EQ segment is rejected");
  Json duplicate;
  Check(
      Json::Parse(
          R"([{"segment":"NSE_EQ","segment_status":"ACTIVE","kill_switch_enabled":false},{"segment":"NSE_EQ","segment_status":"INACTIVE","kill_switch_enabled":true}])",
          &duplicate,
          &error),
      "duplicate segment fixture parses");
  Check(!ParseUpstoxKillSwitchReadOnly(duplicate, &snapshot),
        "duplicate/conflicting segment states are rejected");
  Json bad_ip;
  Check(Json::Parse(R"({"primary_ip":"not-an-ip"})", &bad_ip, &error),
        "invalid IP fixture parses");
  Check(!ParseUpstoxStaticIpsReadOnly(bad_ip, &snapshot),
        "invalid registered IP is rejected");
  Json bad_funds;
  Check(Json::Parse(
            R"({"equity":{"available_margin":null}})", &bad_funds, &error),
        "null funds fixture parses");
  Check(!ParseUpstoxFundsReadOnly(bad_funds, &snapshot),
        "null funds evidence is rejected");
}

void TestConfigParsing() {
  const std::string path = TempPath("config.toml");
  const std::string content =
      "[mode]\nLIVE_TRADING_ENABLED = false\nEXECUTION_MODE = \"RESEARCH\"\n"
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
    Check(result.config.mode == Mode::kResearch, "config mode parsed");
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

ChargeSchedule LoadSyntheticChargeSchedule() {
  const std::string text = ReadBinaryFile(
      "contracts/fixtures/"
      "charge-schedule-upstox-nse-delivery-synthetic-v1.json");
  ChargeSchedule schedule;
  std::string error;
  Check(LoadChargeSchedule(
            text,
            "95d76bee7282a2818caf0edf93346c58f3a6834567137258dac7ba1af22909ad",
            &schedule,
            &error),
        "synthetic charge schedule loads with pinned digest: " + error);
  return schedule;
}

ChargeContext SyntheticChargeContext(OrderSide side) {
  ChargeContext context;
  context.broker = "UPSTOX";
  context.exchange = "NSE";
  context.segment = "CASH_EQUITY";
  context.product = "DELIVERY";
  context.side = side;
  context.trade_date = "2026-06-01";
  context.settlement_date = "2026-06-01";
  context.turnover = Money::FromPaise(1000000);
  context.instrument_id = "NSE-CASH-TEST";
  context.expected_schedule_version = 1;
  context.expected_schedule_digest =
      "95d76bee7282a2818caf0edf93346c58f3a6834567137258dac7ba1af22909ad";
  return context;
}

int64_t GoldenComponent(const CostBreakdown& costs, const std::string& type) {
  if (type == "BROKERAGE")
    return costs.brokerage.paise();
  if (type == "STT")
    return costs.stt.paise();
  if (type == "EXCHANGE")
    return costs.exchange_fee.paise();
  if (type == "SEBI")
    return costs.sebi.paise();
  if (type == "GST")
    return costs.gst.paise();
  if (type == "STAMP")
    return costs.stamp.paise();
  if (type == "DP")
    return costs.dp.paise();
  if (type == "SLIPPAGE")
    return costs.slippage.paise();
  return -1;
}

void TestSharedGoldenChargeVectors(const ChargeSchedule& schedule) {
  Json golden;
  std::string error;
  Check(Json::Parse(ReadBinaryFile("contracts/fixtures/charge-golden-v1.json"),
                    &golden,
                    &error),
        "shared charge golden JSON parses");
  for (const Json& row : golden.Find("cases")->array()) {
    const Json* input = row.Find("context");
    ChargeContext context;
    context.broker = input->Find("broker")->as_string();
    context.exchange = input->Find("exchange")->as_string();
    context.segment = input->Find("segment")->as_string();
    context.product = input->Find("product")->as_string();
    context.side = input->Find("side")->as_string() == "BUY" ? OrderSide::kBuy
                                                             : OrderSide::kSell;
    context.trade_date = input->Find("tradeDate")->as_string();
    context.settlement_date = input->Find("settlementDate")->as_string();
    context.turnover = Money::FromPaise(input->Find("turnoverPaise")->as_int());
    context.instrument_id = input->Find("instrumentId")->as_string();
    context.dp_already_charged = input->Find("dpAlreadyCharged")->as_bool();
    context.expected_schedule_version = schedule.schedule_version;
    context.expected_schedule_digest = schedule.schedule_digest;
    const CostBreakdown actual = EstimateExactCharges(schedule, context);
    const Json* expected = row.Find("expected");
    const std::string case_id = row.Find("caseId")->as_string();
    Check(actual.status == CalculationStatus::kEstimated &&
              actual.total.paise() == expected->Find("totalPaise")->as_int() &&
              actual.version ==
                  expected->Find("scheduleId")->as_string() + "@" +
                      std::to_string(
                          expected->Find("scheduleVersion")->as_int()) &&
              actual.schedule_digest ==
                  expected->Find("scheduleDigest")->as_string(),
          "shared golden identity and total: " + case_id);
    const Json* components = expected->Find("componentsPaise");
    for (const std::string& type : {"BROKERAGE",
                                    "STT",
                                    "EXCHANGE",
                                    "SEBI",
                                    "GST",
                                    "STAMP",
                                    "DP",
                                    "SLIPPAGE"}) {
      Check(GoldenComponent(actual, type) == components->Find(type)->as_int(),
            "shared golden component " + type + ": " + case_id);
    }
    const Json* settlement = expected->Find("settlementKey");
    Check(actual.settlement_key ==
              (settlement->is_null() ? "" : settlement->as_string()),
          "shared golden settlement key: " + case_id);
  }
}

class SyntheticChargeEvidenceVerifier final
    : public QualifiedBrokerChargeEvidenceVerifier {
 public:
  explicit SyntheticChargeEvidenceVerifier(bool accept) : accept_(accept) {
  }
  bool Verify(const ChargeSchedule& schedule,
              const ChargeContext& context,
              const BrokerChargeEvidence& evidence,
              std::string* error) const override {
    (void)schedule;
    (void)context;
    (void)evidence;
    called = true;
    if (!accept_ && error != nullptr)
      *error = "synthetic evidence is not qualified";
    return accept_;
  }

  mutable bool called = false;

 private:
  bool accept_;
};

void TestVersionedCharges() {
  const ChargeSchedule schedule = LoadSyntheticChargeSchedule();
  Check(schedule.synthetic(), "schedule remains explicitly synthetic");
  TestSharedGoldenChargeVectors(schedule);
  const ChargeContext buy_context = SyntheticChargeContext(OrderSide::kBuy);
  const CostBreakdown buy = EstimateExactCharges(schedule, buy_context);
  Check(buy.status == CalculationStatus::kEstimated &&
            buy.schedule_digest == schedule.schedule_digest &&
            buy.brokerage.paise() == 0 && buy.stt.paise() == 1000 &&
            buy.exchange_fee.paise() == 30 && buy.gst.paise() == 5 &&
            buy.sebi.paise() == 1 && buy.stamp.paise() == 150 &&
            buy.dp.paise() == 0 && buy.slippage.paise() == 1000 &&
            buy.total.paise() == 2186,
        "exact BUY golden vector");
  const ChargeContext sell_context = SyntheticChargeContext(OrderSide::kSell);
  const CostBreakdown sell = EstimateExactCharges(schedule, sell_context);
  Check(sell.total.paise() == 3570 && sell.dp.paise() == 1534 &&
            sell.settlement_key == "2026-06-01|NSE-CASH-TEST",
        "exact SELL golden vector with first-settlement DP");
  ChargeContext subsequent = sell_context;
  subsequent.dp_already_charged = true;
  const CostBreakdown no_dp = EstimateExactCharges(schedule, subsequent);
  Check(no_dp.total.paise() == 2036 && no_dp.dp.paise() == 0 &&
            no_dp.settlement_key.empty(),
        "recognized DP settlement is not charged twice");
  ChargeContext expired = buy_context;
  expired.trade_date = "2027-01-01";
  expired.settlement_date = "2027-01-01";
  Check(EstimateExactCharges(schedule, expired).status ==
            CalculationStatus::kInvalidInput,
        "schedule effective date fails closed");
  ChargeContext zero = buy_context;
  zero.turnover = Money::FromPaise(0);
  Check(EstimateExactCharges(schedule, zero).total.paise() == 0,
        "zero turnover has no fixed DP charge");
  ChargeContext overflow = buy_context;
  overflow.turnover = Money::FromPaise(std::numeric_limits<int64_t>::max());
  Check(EstimateExactCharges(schedule, overflow).status ==
            CalculationStatus::kOverflow,
        "exact arithmetic overflow is reported");
  ChargeSchedule wrong = schedule;
  wrong.schedule_digest = std::string(64, '0');
  Check(EstimateExactCharges(wrong, buy_context).status ==
            CalculationStatus::kInvalidInput,
        "schedule digest substitution fails closed");

  ChargeContext small = buy_context;
  small.turnover = Money::FromPaise(50000);
  const CostBreakdown small_buy = EstimateExactCharges(schedule, small);
  Check(small_buy.stt.paise() == 100 && small_buy.total.paise() == 158,
        "STT exact half-rupee rounds up and matches the golden vector");
  small.turnover = Money::FromPaise(150000);
  Check(EstimateExactCharges(schedule, small).stt.paise() == 200,
        "STT one-and-a-half rupees rounds up");
  ChargeContext zero_sell = sell_context;
  zero_sell.turnover = Money::FromPaise(0);
  const CostBreakdown zero_sell_cost =
      EstimateExactCharges(schedule, zero_sell);
  Check(zero_sell_cost.total.paise() == 0 && zero_sell_cost.dp.paise() == 0 &&
            zero_sell_cost.settlement_key.empty(),
        "zero SELL turnover cannot create a DP charge");
  ChargeContext missing_pin = buy_context;
  missing_pin.expected_schedule_version = 0;
  missing_pin.expected_schedule_digest.clear();
  Check(EstimateExactCharges(schedule, missing_pin).status ==
            CalculationStatus::kInvalidInput,
        "exact estimates require version and digest pins");
  ChargeContext wrong_product = buy_context;
  wrong_product.product = "INTRADAY";
  Check(EstimateExactCharges(schedule, wrong_product).status ==
            CalculationStatus::kInvalidInput,
        "wrong product fails closed");
  ChargeContext wrong_side = buy_context;
  wrong_side.side = static_cast<OrderSide>(99);
  Check(EstimateExactCharges(schedule, wrong_side).status ==
            CalculationStatus::kInvalidInput,
        "unknown side fails closed");
  Money required;
  std::string reservation_error;
  Check(FeeInclusiveBuyCash(
            buy_context.turnover, buy, &required, &reservation_error) &&
            required.paise() == 1002186,
        "BUY reservation includes exact scheduled charges");
  nirnay::financial_lifecycle::Reservation reservation;
  Check(nirnay::financial_lifecycle::InitialEstimatedBuyReservation(
            7, buy_context.turnover, buy, &reservation, &reservation_error) &&
            reservation.original_cash_paise == 1002186 &&
            reservation.remaining_cash_paise == 1002186,
        "financial lifecycle uses the same fee-inclusive reservation");
  const CostBreakdown legacy =
      EstimateCosts(buy_context.turnover, true, true, 0.0);
  Check(!FeeInclusiveBuyCash(
            buy_context.turnover, legacy, &required, &reservation_error),
        "legacy unversioned costs cannot authorize exact reservations");

  const std::string journal_path = TempPath("exact-charge-replay.jnl");
  std::filesystem::remove(journal_path);
  Journal exact_journal;
  std::string journal_error;
  Check(exact_journal.Open(journal_path, &journal_error),
        "exact charge replay journal opens");
  AccountingPosting exact_posting;
  exact_posting.schema_version = 2;
  exact_posting.posting_id = "exact-charge-posting";
  exact_posting.order_id = "exact-charge-order";
  exact_posting.action = "BUY";
  exact_posting.symbol = "NSE-CASH-TEST";
  exact_posting.quantity = 100;
  exact_posting.price_paise = 10000;
  exact_posting.notional_paise = 1000000;
  exact_posting.costs = buy;
  Check(AppendAccountingPosting(&exact_journal, exact_posting, &journal_error),
        "exact charge posting appends");
  const std::vector<Event> exact_events = exact_journal.Replay(&journal_error);
  AccountingPosting replayed_posting;
  Check(
      exact_events.size() == 1 &&
          ParseAccountingPosting(
              exact_events.front(), &replayed_posting, &journal_error) &&
          replayed_posting.costs.status == CalculationStatus::kEstimated &&
          replayed_posting.costs.schedule_digest == schedule.schedule_digest &&
          replayed_posting.costs.version == buy.version &&
          AccountingPayloadDigest(replayed_posting) ==
              AccountingPayloadDigest(exact_posting),
      "exact charge replay preserves metadata and deterministic digest");
  exact_posting.schema_version = 1;
  Check(!ValidateAccountingPosting(exact_posting, &journal_error),
        "schedule-bound postings cannot downgrade to accounting schema v1");
  exact_journal.Close();
  std::filesystem::remove(journal_path);

  BrokerChargeEvidence evidence;
  evidence.schedule_id = schedule.schedule_id;
  evidence.schedule_version = schedule.schedule_version;
  evidence.schedule_digest = schedule.schedule_digest;
  evidence.raw_evidence_sha256 = std::string(64, 'b');
  for (const auto& [type, amount] :
       std::map<std::string, int64_t>{{"BROKERAGE", 0},
                                      {"STT", 1000},
                                      {"EXCHANGE", 30},
                                      {"GST", 5},
                                      {"SEBI", 1},
                                      {"STAMP", 0},
                                      {"DP", 1534}}) {
    evidence.lines.push_back(
        {type, Money::FromPaise(amount), std::string(64, 'b')});
  }
  const SyntheticChargeEvidenceVerifier accept(true);
  Check(AssessBrokerCharges(schedule, sell_context, evidence, accept).status ==
                CalculationStatus::kInvalidInput &&
            !accept.called,
        "synthetic schedules cannot manufacture assessed charges");
  const SyntheticChargeEvidenceVerifier reject(false);
  Check(AssessBrokerCharges(schedule, sell_context, evidence, reject).status ==
            CalculationStatus::kInvalidInput,
        "unqualified verifier rejects assessed evidence");
  evidence.lines.push_back(
      {"SLIPPAGE", Money::FromPaise(1), std::string(64, 'b')});
  Check(AssessBrokerCharges(schedule, sell_context, evidence, accept).status ==
            CalculationStatus::kInvalidInput,
        "assessed evidence cannot include estimated slippage");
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
  instruments[0].instrument_class = InstrumentClass::kCashEquity;
  instruments[0].tick_size = 0.05;
  instruments[0].isin = "INE1";
  instruments[1].symbol = "SUSP";
  instruments[1].security_type = "NORMAL";
  instruments[1].instrument_class = InstrumentClass::kCashEquity;
  instruments[1].tick_size = 0.05;
  instruments[1].isin = "INE2";
  instruments[2].symbol = "SME";
  instruments[2].security_type = "SME";
  instruments[2].instrument_class = InstrumentClass::kCashEquity;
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
  const int64_t now = 1795400000000;
  Check(first.Evaluate(signal, GoodQuote(50.0), opening, now).approved,
        "daily risk baseline established");
  Check(state->starting_equity.paise() == 100000,
        "daily starting equity recorded");

  Portfolio depleted(Money::FromRupees(970.0));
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
  zero.status = CalculationStatus::kEstimated;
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
  input.price = Money::FromRupees(80.0);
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
  KdbxMarketDataPublisher publisher(client);
  source_error.clear();
  Check(!publisher.PublishQuote(synthetic, 6, "publisher", &source_error) &&
            source_error.find("synthetic") != std::string::npos &&
            !client.connected(),
        "analytics publisher preserves the pre-connection source boundary");

  Candle bar;
  bar.date = "2026-11-26";
  bar.open = 100.0;
  bar.high = 101.0;
  bar.low = 99.0;
  bar.close = 100.0;
  bar.volume = 1000.0;
  bar.provenance_capture_sha256 = Sha256Hex("KDBX-V4-CAPTURE");
  bar.provenance_entitlement_ref = "TEST-ONLY-V4";
  bar.provenance_observed_at_ms = 1795754730000;
  bar.source = Provider::kUpstox;
  bar.journal_event_id = "v4-event";
  bar.dataset_manifest_bytes_sha256 = Sha256Hex("KDBX-V4-MANIFEST-BYTES");
  source_error.clear();
  Check(!client.IngestBar(bar, "AAA", kFixtureCanonicalId, &source_error) &&
            source_error.find("v4 journal") != std::string::npos &&
            !client.connected(),
        "kdbx rejects missing journal sequence before connecting to q");
  bar.journal_sequence = 7;
  source_error.clear();
  Check(!client.IngestBar(bar, "AAA", kFixtureCanonicalId, &source_error) &&
            source_error.find("v4 journal") == std::string::npos &&
            !client.connected(),
        "complete v4 provenance reaches the disabled connection boundary");
}

#ifdef QUANT_HAS_KDBX
void TestKdbxIsolatedAdmission() {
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

}
}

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
  candle.provenance_capture_sha256 = Sha256Hex("TEST-ONLY-BAR-FIXTURE");
  candle.provenance_entitlement_ref = "TEST-ONLY-FIXTURE-ENTITLEMENT";
  candle.provenance_observed_at_ms = candle.timestamp_ms;
  candle.dataset_manifest_bytes_sha256 = Sha256Hex("TEST-ONLY-MANIFEST-BYTES");
  Candle unbound_bar = candle;
  unbound_bar.provenance_capture_sha256.clear();
  Check(
      !pipeline.IngestBar(
          unbound_bar, "AAA", kFixtureCanonicalId, Provider::kUpstox, &error) &&
          error.find("provenance is unbound") != std::string::npos,
      "bar without bound provenance cannot enter the pipeline (R9-017)");
  Candle unidentified_dataset = candle;
  unidentified_dataset.dataset_manifest_bytes_sha256.clear();
  Check(!pipeline.IngestBar(unidentified_dataset,
                            "AAA",
                            kFixtureCanonicalId,
                            Provider::kUpstox,
                            &error) &&
            error.find("dataset manifest byte provenance") != std::string::npos,
        "bar without dataset manifest byte identity is rejected");
  unidentified_dataset = candle;
  unidentified_dataset.dataset_manifest_bytes_sha256[0] = 'A';
  Check(!pipeline.IngestBar(unidentified_dataset,
                            "AAA",
                            kFixtureCanonicalId,
                            Provider::kUpstox,
                            &error),
        "bar with non-canonical dataset digest is rejected");
  Check(pipeline.IngestBar(
            candle, "AAA", kFixtureCanonicalId, Provider::kUpstox, &error),
        "canonical bar journalled");
  Candle bad_open = candle;
  bad_open.open = 90.0;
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

  const auto journal_events = journal.Replay(&error);
  Check(journal_events.size() == 3,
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
  Check(publisher.saw_bar &&
            publisher.last_bar.provenance_capture_sha256 ==
                candle.provenance_capture_sha256 &&
            publisher.last_bar.provenance_entitlement_ref ==
                candle.provenance_entitlement_ref &&
            publisher.last_bar.provenance_observed_at_ms ==
                candle.provenance_observed_at_ms &&
            publisher.last_bar.timestamp_ms == candle.timestamp_ms &&
            journal_events.size() == 3 &&
            publisher.last_bar.journal_sequence ==
                journal_events.back().sequence &&
            publisher.last_bar.journal_event_id == journal_events.back().id &&
            publisher.last_bar.source == Provider::kUpstox &&
            publisher.last_bar.dataset_manifest_bytes_sha256 ==
                candle.dataset_manifest_bytes_sha256,
        "replayed bar keeps capture, journal, source and dataset provenance");
  RecordingPublisher validating_publisher;
  validating_publisher.require_bar_provenance = true;
  const PipelineResult validated =
      pipeline.Publish(KdbxCheckpoint(), &validating_publisher, &error);
  Check(validated.status == PipelineStatus::kComplete &&
            validating_publisher.bars == 2,
        "replayed bars pass strict provenance validation");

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

  payload["volume"] = Json::Number(0.0);
  payload["volume_validity"] =
      Json::Integer(static_cast<int64_t>(VolumeValidity::kValid));
  payload["exchange_timestamp_ms"] = Json::Integer(1795754730000);
  payload["provider_timestamp_ms"] = Json::Integer(1795754731000);
  payload["last_trade_timestamp_ms"] = Json::Integer(1795754730000);
  payload["receive_timestamp_ms"] = Json::Integer(4242);
  payload["quality"] = Json::String("ok");
  payload["provenance_capture_sha256"] =
      Json::String(Sha256Hex("TEST-ONLY-LEGACY-FIXTURE"));
  payload["provenance_entitlement_ref"] =
      Json::String("TEST-ONLY-FIXTURE-ENTITLEMENT");
  payload["provenance_observed_at_ms"] = Json::Integer(1795754730123);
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

void TestUniverseSourceEvidence() {
  const std::string directory = TempPath("universe_source_evidence");
  std::filesystem::remove_all(directory);
  const std::vector<uint8_t> source = {0x1f, 0x8b, 0x08, 0x00, 0x01, 0x02};
  const std::string compressed(source.begin(), source.end());
  std::string error;
  const UniverseSourceCapture capture =
      PreserveUniverseSourceCapture(directory, compressed, &error);
  Check(capture.sha256 == Sha256Hex(compressed) && error.empty(),
        "compressed universe capture is bound to its exact bytes");
  Check(capture.path.find(capture.sha256) != std::string::npos &&
            std::filesystem::is_regular_file(capture.path),
        "raw universe capture uses a content-addressed regular file");
  std::ifstream input(capture.path, std::ios::binary);
  const std::string persisted((std::istreambuf_iterator<char>(input)),
                              std::istreambuf_iterator<char>());
  Check(persisted == compressed,
        "compressed provider bytes round-trip without decompression");

  const std::vector<uint8_t> changed_source = {0x1f, 0x8b, 0x08, 0x00, 0x03};
  const std::string changed(changed_source.begin(), changed_source.end());
  const UniverseSourceCapture changed_capture =
      PreserveUniverseSourceCapture(directory, changed, &error);
  Check(changed_capture.sha256 != capture.sha256 &&
            changed_capture.path != capture.path &&
            std::filesystem::is_regular_file(capture.path),
        "changed provider bytes create a distinct immutable capture path");
  const UniverseSourceCapture rejected =
      PreserveUniverseSourceCapture(directory, "", &error);
  Check(rejected.sha256.empty() && rejected.path.empty() && !error.empty(),
        "empty raw capture is rejected explicitly");

  UniverseCensus evidence;
  evidence.raw_capture_sha256 = capture.sha256;
  evidence.raw_capture_path = capture.path;
  evidence.disposition_sha256 = UniverseDispositionDigest(evidence);
  const std::string provenance = HistorySourceProvenance(&evidence);
  Check(provenance.find("raw_capture_sha256=" + capture.sha256) !=
                std::string::npos &&
            provenance.find("disposition_sha256=" +
                            evidence.disposition_sha256) != std::string::npos,
        "history provenance binds raw capture and disposition digests");
  Check(HistorySourceProvenance(nullptr) == "UPSTOX_BOD_DAILY",
        "history without raw evidence keeps the unadorned source label");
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
  Check(census.disposition_ledger_required &&
            census.dispositions.size() == census.records_received &&
            census.ledger_reconciles() &&
            census.disposition_sha256 == UniverseDispositionDigest(census),
        "per-record disposition ledger reconciles in both directions");
  bool rows_valid = true;
  for (size_t index = 0; index < census.dispositions.size(); ++index) {
    const UniverseDisposition& row = census.dispositions[index];
    rows_valid = rows_valid && row.index == index &&
                 row.record_sha256.size() == 64 && !row.reason.empty();
  }
  Check(rows_valid && UniverseDispositionLedgerJson(census).array().size() ==
                          census.records_received,
        "each provider entry has an indexed reason and canonical digest");
  UniverseCensus misclassified = census;
  misclassified.dispositions.front().disposition = "UNMAPPED";
  Check(!misclassified.reconciles(),
        "ledger misclassification cannot reconcile with census totals");
  UniverseCensus truncated = census;
  truncated.dispositions.pop_back();
  truncated.disposition_sha256 = UniverseDispositionDigest(truncated);
  Check(!truncated.reconciles(),
        "a missing disposition record fails even with a recomputed digest");
  UniverseCensus reordered = census;
  std::swap(reordered.dispositions[0], reordered.dispositions[1]);
  Check(!reordered.reconciles(),
        "provider disposition order is part of the evidence contract");
}

void TestTaxonomyAlignment() {
  const std::pair<InstrumentClass, const char*> aligned[] = {
      {InstrumentClass::kCashEquity, "CASH_EQUITY"},
      {InstrumentClass::kEtf, "ETF"},
      {InstrumentClass::kIndex, "INDEX"},
      {InstrumentClass::kEquityFuture, "EQUITY_FUTURE"},
      {InstrumentClass::kEquityOption, "EQUITY_OPTION"},
      {InstrumentClass::kCurrencyFuture, "CURRENCY_FUTURE"},
      {InstrumentClass::kCurrencyOption, "CURRENCY_OPTION"},
      {InstrumentClass::kCommodityFuture, "COMMODITY_FUTURE"},
      {InstrumentClass::kCommodityOption, "COMMODITY_OPTION"},
      {InstrumentClass::kOtherApproved, "OTHER_APPROVED"},
      {InstrumentClass::kReit, "REIT"},
      {InstrumentClass::kInvit, "INVIT"},
      {InstrumentClass::kDebtGovernment, "DEBT_GOVERNMENT"},
      {InstrumentClass::kDebtCorporate, "DEBT_CORPORATE"},
      {InstrumentClass::kMutualFund, "MUTUAL_FUND"},
  };
  for (const auto& [value, name] : aligned) {
    Check(IsTaxonomyAlignedInstrumentClass(value),
          std::string("aligned class recognised: ") + name);
    Check(std::string(TaxonomyInstrumentClassName(value)) == name,
          std::string("canonical taxonomy name matches python: ") + name);
    InstrumentClass parsed = InstrumentClass::kUnknown;
    Check(InstrumentClassFromTaxonomyName(name, &parsed) && parsed == value,
          std::string("taxonomy name round-trips: ") + name);
  }
  Check(!IsTaxonomyAlignedInstrumentClass(InstrumentClass::kEquity) &&
            TaxonomyInstrumentClassName(InstrumentClass::kEquity) == nullptr,
        "legacy coarse equity has no taxonomy name");
  Check(!IsTaxonomyAlignedInstrumentClass(InstrumentClass::kDerivative) &&
            !IsTaxonomyAlignedInstrumentClass(InstrumentClass::kUnknown),
        "legacy derivative and unknown are not taxonomy-aligned");
  InstrumentClass parsed = InstrumentClass::kUnknown;
  Check(!InstrumentClassFromTaxonomyName("EQUITY", &parsed),
        "legacy coarse name is not a taxonomy name");
  Check(!InstrumentClassFromTaxonomyName("cash_equity", &parsed),
        "taxonomy names are strict canonical strings");
  Check(MigrateLegacyInstrumentClass(InstrumentClass::kEquity) ==
                InstrumentClass::kCashEquity &&
            MigrateLegacyInstrumentClass(InstrumentClass::kSme) ==
                InstrumentClass::kCashEquity &&
            MigrateLegacyInstrumentClass(InstrumentClass::kOther) ==
                InstrumentClass::kCashEquity,
        "legacy cash buckets migrate to CASH_EQUITY");
  Check(MigrateLegacyInstrumentClass(InstrumentClass::kIndex) ==
                InstrumentClass::kIndex &&
            MigrateLegacyInstrumentClass(InstrumentClass::kCashEquity) ==
                InstrumentClass::kCashEquity &&
            MigrateLegacyInstrumentClass(InstrumentClass::kUnknown) ==
                InstrumentClass::kUnknown,
        "aligned and unknown classes pass migration unchanged");
  Check(static_cast<int>(InstrumentClass::kEquity) == 1 &&
            static_cast<int>(InstrumentClass::kIndex) == 2 &&
            static_cast<int>(InstrumentClass::kOther) == 7 &&
            static_cast<int>(InstrumentClass::kCashEquity) == 8,
        "legacy universe-CSV ordinals are unchanged by aligned append");
  using FD = FieldDisposition;
  Check(ApplicableFieldDisposition(InstrumentClass::kCashEquity, "close") ==
                FD::kSupported &&
            ApplicableFieldDisposition(InstrumentClass::kCashEquity,
                                       "volume") == FD::kSupported &&
            ApplicableFieldDisposition(InstrumentClass::kCashEquity,
                                       "open_interest") == FD::kNotApplicable &&
            ApplicableFieldDisposition(InstrumentClass::kCashEquity, "delta") ==
                FD::kNotApplicable,
        "cash disposition matrix matches python applicable_fields");
  Check(ApplicableFieldDisposition(InstrumentClass::kIndex, "volume") ==
            FD::kUnknown,
        "index volume disposition is UNKNOWN in python taxonomy");
  Check(ApplicableFieldDisposition(InstrumentClass::kEquityFuture,
                                   "open_interest") == FD::kSupported &&
            ApplicableFieldDisposition(InstrumentClass::kEquityFuture,
                                       "delta") == FD::kNotApplicable,
        "future disposition matrix matches python");
  Check(ApplicableFieldDisposition(InstrumentClass::kCommodityOption,
                                   "gamma") == FD::kSupported &&
            ApplicableFieldDisposition(InstrumentClass::kCurrencyOption,
                                       "rho") == FD::kSupported,
        "option Greek dispositions match python");
  Check(ApplicableFieldDisposition(InstrumentClass::kReit, "volume") ==
                FD::kSupported &&
            ApplicableFieldDisposition(InstrumentClass::kInvit, "volume") ==
                FD::kSupported &&
            ApplicableFieldDisposition(InstrumentClass::kDebtGovernment,
                                       "volume") == FD::kUnknown &&
            ApplicableFieldDisposition(InstrumentClass::kDebtCorporate,
                                       "volume") == FD::kUnknown &&
            ApplicableFieldDisposition(InstrumentClass::kMutualFund,
                                       "volume") == FD::kNotApplicable &&
            ApplicableFieldDisposition(InstrumentClass::kMutualFund, "close") ==
                FD::kSupported,
        "expanded universe disposition matrix matches python");
  Check(ApplicableFieldDisposition(InstrumentClass::kOtherApproved, "close") ==
                FD::kUnknown &&
            ApplicableFieldDisposition(InstrumentClass::kEquity, "close") ==
                FD::kUnknown &&
            ApplicableFieldDisposition(InstrumentClass::kCashEquity,
                                       "bogus_field") == FD::kUnknown,
        "unapproved, legacy, and unknown fields fail closed to UNKNOWN");
  Check(std::string(FieldDispositionName(FD::kSupported)) == "SUPPORTED" &&
            std::string(FieldDispositionName(FD::kNotApplicable)) ==
                "NOT_APPLICABLE" &&
            std::string(FieldDispositionName(FD::kUnknown)) == "UNKNOWN",
        "disposition names match python vocabulary");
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
    instrument.instrument_class = InstrumentClass::kCashEquity;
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
  Check(attributed.provenance_capture_sha256.empty() &&
            attributed.provenance_entitlement_ref.empty() &&
            attributed.provenance_observed_at_ms == 0,
        "parsed quote stays provenance-unbound until raw-byte ingestion "
        "binds it (R9-017)");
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
  inconsistent.low_equity_paise = 999999;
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
  quote.provenance_capture_sha256 = Sha256Hex("TEST-ONLY-QUOTE-FIXTURE");
  quote.provenance_entitlement_ref = "TEST-ONLY-FIXTURE-ENTITLEMENT";
  quote.provenance_observed_at_ms = 100000;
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
  first_journal.Close();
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
  zero_costs.status = CalculationStatus::kEstimated;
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

void TestDatasetIdentityV2Admission() {
  const Json fixture =
      ReadIdentityFixtureFile("instrument-registry-revision.json");
  const RegistryRevision revision =
      ParseRegistryRevisionDocument(*fixture.Find("revision"));
  ResolutionProof first_proof;
  std::string error;
  Check(ResolveProviderInstrument(revision,
                                  "upstox",
                                  "TEST_KEY",
                                  "2026-01-01",
                                  1700000002000000000,
                                  &first_proof,
                                  &error),
        "first v2 dataset proof resolves");
  ResolutionProof second_proof;
  Check(ResolveProviderInstrument(revision,
                                  "upstox",
                                  "TEST_KEY",
                                  "2026-01-02",
                                  1700000002000000000,
                                  &second_proof,
                                  &error),
        "second v2 dataset proof resolves");
  const std::vector<ResolutionProof> proofs = {first_proof, second_proof};
  DatasetExpectations expected =
      TestDatasetExpectations({"TEST"}, {"2026-01-01", "2026-01-02"});
  expected.instrument_ids["TEST"] = first_proof.canonical_instrument_id;
  expected.storage_keys["TEST"] =
      DatasetStorageKey(expected.instrument_ids["TEST"]);
  const std::string dir = TempPath("dataset_identity_v2");
  const std::string captures = TempPath("dataset_identity_v2_captures");
  std::filesystem::remove_all(dir);
  std::filesystem::remove_all(captures);
  std::filesystem::create_directories(dir);
  std::filesystem::create_directories(captures);
  const std::string csv =
      "date,open,high,low,close,volume\n"
      "2026-01-01,100,103,99,102,1000\n"
      "2026-01-02,102,105,101,104,1200\n";
  std::ofstream(dir + "/" + expected.storage_keys.at("TEST") + ".csv") << csv;
  Check(WriteDatasetManifest(dir, expected, &error),
        "v2 native snapshot manifest publishes");
  const std::string raw_series = "synthetic-provider-raw-series";
  const std::string raw_series_digest = Sha256Hex(raw_series);
  WriteBinaryFile(captures + "/" + raw_series_digest + ".bin", raw_series);
  Json manifest;
  Check(Json::Parse(ReadBinaryFile(dir + "/manifest.json"), &manifest, &error),
        "native manifest parses for raw binding");
  Json::Object files = manifest.Find("files")->object();
  Json::Object file = files.at("TEST").object();
  file["raw_digest"] = Json::String(raw_series_digest);
  files["TEST"] = Json::ObjectValue(file);
  SetJsonMember(&manifest, "files", Json::ObjectValue(files));
  WriteBinaryFile(dir + "/manifest.json", manifest.Dump() + "\n");

  Json::Object registry_envelope;
  registry_envelope["revision"] =
      Json::ObjectValue(RegistryRevisionJson(revision));
  const std::string registry_bytes =
      InstrumentCanonicalJson(Json::ObjectValue(registry_envelope));
  Json::Object calendar;
  calendar["captured_at"] = Json::String("2026-01-01T00:00:00Z");
  calendar["digest"] = Json::String(std::string(64, 'c'));
  calendar["source_reference"] = Json::String("synthetic-calendar-v1");
  calendar["sessions"] = Json::Array({});
  const std::string calendar_bytes =
      InstrumentCanonicalJson(Json::ObjectValue(calendar));
  Json::Object actions;
  actions["events"] = Json::Array({});
  const std::string action_bytes =
      InstrumentCanonicalJson(Json::ObjectValue(actions));
  const std::string registry_digest = Sha256Hex(registry_bytes);
  const std::string calendar_digest = Sha256Hex(calendar_bytes);
  const std::string action_digest = Sha256Hex(action_bytes);
  WriteBinaryFile(captures + "/" + registry_digest + ".bin", registry_bytes);
  WriteBinaryFile(captures + "/" + calendar_digest + ".bin", calendar_bytes);
  WriteBinaryFile(captures + "/" + action_digest + ".bin", action_bytes);

  auto write_sidecar = [&](const std::vector<ResolutionProof>& selected) {
    std::vector<Json> proof_documents;
    for (const ResolutionProof& proof : selected)
      proof_documents.push_back(Json::ObjectValue(ResolutionProofJson(proof)));
    Json::Object calendar_binding = {
        {"captured_at", Json::String("2026-01-01T00:00:00Z")},
        {"document_digest", Json::String(std::string(64, 'c'))},
        {"source_reference", Json::String("synthetic-calendar-v1")},
        {"source_sha256", Json::String(calendar_digest)}};
    Json::Object action_binding = {
        {"event_count", Json::UInteger(0)},
        {"ledger_digest", Json::String(Sha256Hex("[]"))},
        {"source_sha256", Json::String(action_digest)}};
    Json::Object sidecar = {
        {"schema_version", Json::String("dataset-identity-v2")},
        {"dataset_manifest_bytes_sha256",
         Json::String(Sha256Hex(ReadBinaryFile(dir + "/manifest.json")))},
        {"identity_contract_digest", Json::String(InstrumentContractDigest())},
        {"registry_revision_digest",
         Json::String(revision.registry_revision_digest)},
        {"registry_source_sha256", Json::String(registry_digest)},
        {"identity_resolution_proofs", Json::Array(proof_documents)},
        {"calendar", Json::ObjectValue(calendar_binding)},
        {"corporate_actions", Json::ObjectValue(action_binding)}};
    sidecar["identity_sidecar_digest"] = Json::String(
        Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(sidecar))));
    WriteBinaryFile(dir + "/identity.json",
                    InstrumentCanonicalJson(Json::ObjectValue(sidecar)) + "\n");
  };
  write_sidecar(proofs);
  Check(VerifyDatasetRawCaptures(dir, expected, captures, &error).status ==
            DatasetStatus::kComplete,
        "native raw capture admission verifies exact bytes");
  Check(VerifyDatasetIdentitySidecarV2(
            dir, expected, proofs, revision, captures, &error),
        "native v2 identity covers every instrument and session");
  Check(!VerifyDatasetIdentitySidecarV2(
            dir, expected, {first_proof}, revision, captures, &error),
        "one temporal proof cannot cover a two-session dataset");
  ResolutionProof unrelated;
  Check(ResolveProviderInstrument(revision,
                                  "upstox",
                                  "TEST_KEY",
                                  "2026-06-01",
                                  1700000002000000000,
                                  &unrelated,
                                  &error),
        "unrelated native proof resolves");
  Check(
      !VerifyDatasetIdentitySidecarV2(
          dir, expected, {first_proof, unrelated}, revision, captures, &error),
      "unrelated proof cannot replace required temporal coverage");
  ResolutionProof future_first;
  ResolutionProof future_second;
  Check(ResolveProviderInstrument(revision,
                                  "upstox",
                                  "TEST_KEY",
                                  "2026-01-01",
                                  1794372000000000000,
                                  &future_first,
                                  &error) &&
            ResolveProviderInstrument(revision,
                                      "upstox",
                                      "TEST_KEY",
                                      "2026-01-02",
                                      1794372000000000000,
                                      &future_second,
                                      &error),
        "future native proofs resolve only for the adversarial fixture");
  write_sidecar({future_first, future_second});
  Check(!VerifyDatasetIdentitySidecarV2(dir,
                                        expected,
                                        {future_first, future_second},
                                        revision,
                                        captures,
                                        &error),
        "future-known native identity records are rejected");
  write_sidecar(proofs);

  write_sidecar({first_proof});
  Check(!VerifyDatasetIdentitySidecarV2(
            dir, expected, proofs, revision, captures, &error),
        "adversarial sidecar proof removal is rejected");
  write_sidecar(proofs);
  WriteBinaryFile(captures + "/" + registry_digest + ".bin", "substituted");
  Check(!VerifyDatasetIdentitySidecarV2(
            dir, expected, proofs, revision, captures, &error),
        "registry source substitution is rejected");
  WriteBinaryFile(captures + "/" + registry_digest + ".bin", registry_bytes);
  WriteBinaryFile(captures + "/" + raw_series_digest + ".bin", "substituted");
  Check(VerifyDatasetRawCaptures(dir, expected, captures, &error).status ==
            DatasetStatus::kBlocked,
        "adversarial raw snapshot replacement is rejected");
  WriteBinaryFile(captures + "/" + raw_series_digest + ".bin", raw_series);
  WriteBinaryFile(dir + "/unmanifested.bin", "unexpected");
  Check(VerifyDatasetRawCaptures(dir, expected, captures, &error).status ==
            DatasetStatus::kBlocked,
        "unmanifested native snapshot artifact is rejected");
  std::filesystem::remove(dir + "/unmanifested.bin");
  const std::string outside = captures + "/outside.bin";
  WriteBinaryFile(outside, raw_series);
  std::filesystem::remove(captures + "/" + raw_series_digest + ".bin");
  std::filesystem::create_symlink(outside,
                                  captures + "/" + raw_series_digest + ".bin");
  Check(VerifyDatasetRawCaptures(dir, expected, captures, &error).status ==
            DatasetStatus::kBlocked,
        "raw capture symlink redirection is rejected");
  std::filesystem::remove(captures + "/" + raw_series_digest + ".bin");
  WriteBinaryFile(captures + "/" + raw_series_digest + ".bin", raw_series);
  Check(VerifyDatasetIdentitySidecarV2(
            dir, expected, proofs, revision, captures, &error),
        "native v2 snapshot verifies after adversarial fixtures are restored");
  std::filesystem::remove_all(dir);
  std::filesystem::remove_all(captures);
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
  TestRiskAuthorizationBinding();
  TestRiskAuthorizationContext();
  TestMixedJournalCompleteReinitialization();
  TestUniverseTransactionConsistency();
  TestPublicationFilesystemBoundary();
  TestHistoryPublicationFilesystem();
  TestHistoryRequestAndRawBoundaries();
  TestEventRuntimeOrdering();
  TestDatasetManifestContract();
  TestAtomicHistoryGenerations();
  TestInstrumentReferenceModel();
  TestProviderHistoryValidation();
  TestHistoryCalendarReconciliation();
  TestExactIntegerOpenInterest();
  TestUpstoxQuoteTimestampNormalization();
  TestIsoTimestampFailClosed();
  TestQuoteVolumeValidity();
  TestAssetAndComplianceContracts();
  TestDeterministicEventRuntime();
  TestUniversePublishRecovery();
  TestAccountingReplayIntegrity();
  TestCanonicalDateFixture();
  TestMoneyAdversarial();
  TestUpstoxReadOnlyContracts();
  TestConfigParsing();
  TestCosts();
  TestVersionedCharges();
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
  TestKdbxGate();
#ifdef QUANT_HAS_KDBX
  TestKdbxIsolatedAdmission();
#endif
  TestKdbxCheckpointContract();
  TestExactIntegerPersistence();
  TestSourceAdmissibleGate();
  TestJournalReplaySourceBoundary();
  TestMarketDataPipeline();
  TestWallClockJournalReplay();
  TestMarketDataSourceAdmissibility();
  TestCanonicalIdentityContract();
  TestUniverseSourceEvidence();
  TestRawUniverseCensus();
  TestFullUniverseHistory();
  TestTaxonomyAlignment();
  TestInstrumentIdentityGoldenContracts();
  TestHistoryIdentityResolution();
  TestInstrumentIdentityCorrectionsAndUnderliers();
  TestInstrumentRegistryProofs();
  TestDatasetIdentityV2Admission();
  TestInstrumentRegistryLifecycleFailures();
  TestInstrumentCanonicalBoundariesAndStrictDocuments();
  TestInstrumentListingAndUnderlierResolution();
  TestInstrumentContractDigestOutsideSource();
  std::cout << "checks=" << g_checks << " failures=" << g_failures << "\n";
  return g_failures == 0 ? 0 : 1;
}
