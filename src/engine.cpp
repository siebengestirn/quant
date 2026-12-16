#include "quant.hpp"

#include "quant/instrument_identity.hpp"

#include <ranges>

#include <atomic>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cctype>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iterator>
#include <limits>
#include <numeric>
#include <random>
#include <set>
#include <sstream>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

namespace quant {
namespace {

std::string Trim(std::string_view text) {
  size_t begin = 0;
  size_t end = text.size();
  while (begin < end &&
         (text[begin] == ' ' || text[begin] == '\t' || text[begin] == '\r')) {
    ++begin;
  }
  while (end > begin && (text[end - 1] == ' ' || text[end - 1] == '\t' ||
                         text[end - 1] == '\r')) {
    --end;
  }
  return std::string(text.substr(begin, end - begin));
}

std::string StripComment(const std::string& line) {
  const size_t pos = line.find('#');
  return pos == std::string::npos ? line : line.substr(0, pos);
}

const char* InadmissibleProviderReason(Provider source) {
  switch (source) {
    case Provider::kFyers:
    case Provider::kUpstox:
    case Provider::kZerodha:
      return nullptr;
    case Provider::kSynthetic:
      return "synthetic market data source is not admissible";
    case Provider::kUnknown:
      return "market data source is unknown";
  }
  return "market data source is not an allowed provider";
}

}

bool IsolatedTestAdmissibleQuote(const Quote& source) {
  if (source.quality != "SELFTEST")
    return false;
  return source.canonical_instrument_id.rfind("NSE-CASH-SELFTEST", 0) == 0 ||
         source.canonical_instrument_id.rfind("NSE-CASH-BENCHMARK", 0) == 0;
}

namespace {

bool CaptureDigestWellFormed(std::string_view digest) {
  if (digest.size() != 64)
    return false;
  return std::ranges::all_of(digest, [](char c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
  });
}

bool EntitlementRefWellFormed(std::string_view ref) {
  if (ref.empty() || ref.size() > 128)
    return false;
  return std::ranges::all_of(
      ref, [](unsigned char c) { return c > ' ' && c != 127; });
}

}

bool ValidateCaptureProvenance(const std::string& capture_sha256,
                               const std::string& entitlement_ref,
                               int64_t observed_at_ms,
                               bool required,
                               std::string* reason) {
  auto fail = [reason](const std::string& text) {
    if (reason)
      *reason = text;
    return false;
  };
  const bool capture_present = !capture_sha256.empty();
  const bool entitlement_present = !entitlement_ref.empty();
  const bool observed_present = observed_at_ms != 0;
  const bool all_present =
      capture_present && entitlement_present && observed_present;
  const bool any_present =
      capture_present || entitlement_present || observed_present;
  if (!all_present) {
    if (required)
      return fail(
          "market data provenance is unbound: capture digest, "
          "entitlement reference and observed-at time are required");
    if (any_present)
      return fail("partial market data provenance is invalid");
    return true;
  }
  if (!CaptureDigestWellFormed(capture_sha256))
    return fail("provenance capture digest must be a lowercase hex SHA-256");
  if (!EntitlementRefWellFormed(entitlement_ref))
    return fail("provenance entitlement reference is malformed");
  if (!(observed_at_ms > 0))
    return fail("provenance observed-at time must be positive");
  return true;
}

bool SourceAdmissible(const Quote& source,
                      std::string* reason,
                      bool isolated_test_admission) {
  auto fail = [reason](const std::string& text) {
    if (reason)
      *reason = text;
    return false;
  };

  if (source.source == Provider::kSynthetic) {
    if (!isolated_test_admission)
      return fail(
          "synthetic market data source is not admissible outside isolated "
          "test mode");
    if (!IsolatedTestAdmissibleQuote(source))
      return fail(
          "synthetic test fixtures require a SELFTEST marker and test "
          "canonical id");
  } else if (const char* provider_reason =
                 InadmissibleProviderReason(source.source)) {
    return fail(provider_reason);
  }

  {
    const bool isolated_fixture =
        source.source == Provider::kSynthetic && isolated_test_admission;
    std::string provenance_error;
    if (!ValidateCaptureProvenance(source.provenance_capture_sha256,
                                   source.provenance_entitlement_ref,
                                   source.provenance_observed_at_ms,
                                   !isolated_fixture,
                                   &provenance_error))
      return fail(provenance_error);
  }
  if (source.canonical_instrument_id.empty())
    return fail("admissible market data requires a canonical instrument id");
  if (source.volume_validity != VolumeValidity::kValid)
    return fail("admissible market data requires a verified volume count");
  if (!std::isfinite(source.last) || !(source.last > 0.0))
    return fail("last price must be finite and positive");
  if (!std::isfinite(source.bid) || !(source.bid > 0.0))
    return fail("bid price must be finite and positive");
  if (!std::isfinite(source.ask) || !(source.ask > 0.0))
    return fail("ask price must be finite and positive");
  if (!(source.ask >= source.bid))
    return fail("ask price must be at least the bid price");
  if (!std::isfinite(source.volume) || !(source.volume >= 0.0))
    return fail("volume must be finite and non-negative");
  if (!(source.exchange_timestamp_ms > 0))
    return fail(
        "provider freshness unknown: exchange timestamp must be positive");
  if (!(source.provider_timestamp_ms > 0))
    return fail(
        "provider freshness unknown: provider timestamp must be positive");
  if (!(source.receive_timestamp_ms > 0))
    return fail("receive timestamp must be positive");
  return true;
}

namespace {

bool ParseBool(std::string_view text, bool* out) {
  if (text == "true") {
    *out = true;
    return true;
  }
  if (text == "false") {
    *out = false;
    return true;
  }
  return false;
}

bool ParseArray(std::string_view text, std::vector<std::string>* out) {
  const size_t start = text.find('[');
  const size_t end = text.rfind(']');
  if (start == std::string::npos || end == std::string::npos || end <= start) {
    return false;
  }
  std::string_view inner = text.substr(start + 1, end - start - 1);
  size_t pos = 0;
  while (pos < inner.size()) {
    while (pos < inner.size() && (inner[pos] == ',' || inner[pos] == ' ' ||
                                  inner[pos] == '\n' || inner[pos] == '\t')) {
      ++pos;
    }
    if (pos >= inner.size())
      break;
    if (inner[pos] != '"')
      return false;
    const size_t quote_end = inner.find('"', pos + 1);
    if (quote_end == std::string::npos)
      return false;
    out->push_back(std::string(inner.substr(pos + 1, quote_end - pos - 1)));
    pos = quote_end + 1;
  }
  return true;
}

constexpr const char* kRiskRecoveryRequired =
    "risk persistence failure; successful recovery required";

using money_detail::CheckedAdd;
using money_detail::CheckedMultiply;

bool ParseInteger64(const std::string& text, int64_t* out) {
  if (text.empty())
    return false;
  errno = 0;
  char* end = nullptr;
  const long long value = std::strtoll(text.c_str(), &end, 10);
  if (errno == ERANGE || end != text.c_str() + text.size())
    return false;
  *out = static_cast<int64_t>(value);
  return true;
}

bool ParseUnsigned64(const std::string& text, uint64_t* out) {
  if (text.empty() || text.front() == '-')
    return false;
  errno = 0;
  char* end = nullptr;
  const unsigned long long value = std::strtoull(text.c_str(), &end, 10);
  if (errno == ERANGE || end != text.c_str() + text.size())
    return false;
  *out = static_cast<uint64_t>(value);
  return true;
}

bool ParseInteger32(const std::string& text, int32_t* out) {
  int64_t value = 0;
  if (!ParseInteger64(text, &value) ||
      value < std::numeric_limits<int32_t>::min() ||
      value > std::numeric_limits<int32_t>::max()) {
    return false;
  }
  *out = static_cast<int32_t>(value);
  return true;
}

bool ParseFloating(const std::string& text, double* out) {
  if (text.empty())
    return false;
  errno = 0;
  char* end = nullptr;
  const double value = std::strtod(text.c_str(), &end);
  if (errno == ERANGE || end != text.c_str() + text.size())
    return false;
  *out = value;
  return true;
}

bool IsCanonicalUnsignedInteger(std::string_view text) {
  if (text.empty())
    return false;
  if (text == "0")
    return true;
  if (text.front() < '1' || text.front() > '9')
    return false;
  return std::ranges::all_of(text, [](char c) { return c >= '0' && c <= '9'; });
}

int64_t IntegerOr(const std::map<std::string, std::string>& values,
                  const std::string& key,
                  int64_t fallback) {
  const auto it = values.find(key);
  if (it == values.end())
    return fallback;
  int64_t value = 0;
  return ParseInteger64(it->second, &value) ? value : fallback;
}

double DoubleOr(const std::map<std::string, std::string>& values,
                const std::string& key,
                double fallback) {
  const auto it = values.find(key);
  if (it == values.end())
    return fallback;
  double value = 0.0;
  return ParseFloating(it->second, &value) ? value : fallback;
}

std::string StringOr(const std::map<std::string, std::string>& values,
                     const std::string& key,
                     const std::string& fallback) {
  const auto it = values.find(key);
  return it == values.end() ? fallback : it->second;
}

bool BoolOr(const std::map<std::string, std::string>& values,
            const std::string& key,
            bool fallback) {
  const auto it = values.find(key);
  if (it == values.end())
    return fallback;
  bool value = fallback;
  return ParseBool(it->second, &value) ? value : fallback;
}

std::string HexEncode(std::string_view input) {
  static constexpr char kHex[] = "0123456789abcdef";
  std::string out;
  out.reserve(input.size() * 2);
  for (unsigned char c : input) {
    out.push_back(kHex[c >> 4]);
    out.push_back(kHex[c & 0x0f]);
  }
  return out;
}

bool HexDecode(std::string_view input, std::string* out) {
  if (out == nullptr || input.size() % 2 != 0)
    return false;
  auto nibble = [](char c) -> int {
    if (c >= '0' && c <= '9')
      return c - '0';
    if (c >= 'a' && c <= 'f')
      return c - 'a' + 10;
    return -1;
  };
  std::string decoded;
  decoded.reserve(input.size() / 2);
  for (size_t i = 0; i < input.size(); i += 2) {
    const int hi = nibble(input[i]);
    const int lo = nibble(input[i + 1]);
    if (hi < 0 || lo < 0)
      return false;
    decoded.push_back(static_cast<char>((hi << 4) | lo));
  }
  *out = std::move(decoded);
  return true;
}

double Mean(const std::vector<double>& values) {
  if (values.empty())
    return 0.0;
  return std::accumulate(values.begin(), values.end(), 0.0) /
         static_cast<double>(values.size());
}

double StdDev(const std::vector<double>& values) {
  if (values.empty())
    return 0.0;
  const double mean = Mean(values);
  double sum = 0.0;
  for (double value : values) {
    const double delta = value - mean;
    sum += delta * delta;
  }
  return std::sqrt(sum / static_cast<double>(values.size()));
}

double Clamp(double value, double low, double high) {
  return std::max(low, std::min(high, value));
}

}

std::string ChecksumHex(std::string_view text) {
  std::ostringstream oss;
  oss << std::hex << std::setw(16) << std::setfill('0') << Checksum(text);
  return oss.str();
}

bool Money::TryFromRupees(double rupees, Money* out) noexcept {
  if (out == nullptr || !std::isfinite(rupees))
    return false;
  constexpr double kMaxRupees = 9.0e16;
  if (std::abs(rupees) > kMaxRupees)
    return false;
  const long long paise = std::llround(rupees * 100.0);
  if (paise == std::numeric_limits<long long>::min())
    return false;
  *out = FromPaise(static_cast<int64_t>(paise));
  return true;
}

Money Money::FromRupees(double rupees) noexcept {
  Money result;
  if (!TryFromRupees(rupees, &result))
    return Invalid();
  return result;
}

namespace {

bool CheckedMoneyAdd(Money a, Money b, Money* out) {
  if (out == nullptr)
    return false;
  int64_t left = 0;
  int64_t right = 0;
  int64_t sum = 0;
  if (!a.TryPaise(&left) || !b.TryPaise(&right) ||
      !money_detail::CheckedAdd(left, right, &sum))
    return false;
  *out = Money::FromPaise(sum);
  return true;
}

bool CheckedMoneySubtract(Money a, Money b, Money* out) {
  if (out == nullptr)
    return false;
  int64_t left = 0;
  int64_t right = 0;
  int64_t diff = 0;
  if (!a.TryPaise(&left) || !b.TryPaise(&right) ||
      !money_detail::CheckedSubtract(left, right, &diff))
    return false;
  *out = Money::FromPaise(diff);
  return true;
}

bool PositivePaise(Money value, int64_t* out) {
  int64_t raw = 0;
  if (out == nullptr || !value.TryPaise(&raw) || raw <= 0)
    return false;
  *out = raw;
  return true;
}

}

std::string_view ModeName(Mode mode) {
  switch (mode) {
    case Mode::kDisabled:
      return "DISABLED";
    case Mode::kResearch:
      return "RESEARCH";
    case Mode::kReadOnlyBroker:
      return "READ_ONLY_BROKER";
    case Mode::kLive:
      return "LIVE";
  }
  return "UNKNOWN";
}

Mode ParseMode(std::string_view text) {
  if (text == "RESEARCH")
    return Mode::kResearch;
  if (text == "READ_ONLY_BROKER")
    return Mode::kReadOnlyBroker;
  if (text == "LIVE")
    return Mode::kLive;
  return Mode::kDisabled;
}

ConfigResult LoadConfig(const std::string& path) {
  ConfigResult result;
  std::ifstream input(path);
  if (!input.is_open()) {
    result.errors.push_back("cannot open config file: " + path);
    return result;
  }

  std::map<std::string, std::string> values;
  std::string section;
  std::string line;
  std::string pending;
  while (std::getline(input, line)) {
    std::string cleaned = Trim(StripComment(line));
    if (cleaned.empty())
      continue;
    if (!pending.empty()) {
      pending += "\n" + cleaned;
      if (cleaned.find(']') == std::string::npos)
        continue;
      cleaned = pending;
      pending.clear();
    }
    if (cleaned.front() == '[' && cleaned.back() == ']') {
      section = Trim(cleaned.substr(1, cleaned.size() - 2));
      continue;
    }
    const size_t equals = cleaned.find('=');
    if (equals == std::string::npos)
      continue;
    std::string key = Trim(cleaned.substr(0, equals));
    std::string value = Trim(cleaned.substr(equals + 1));
    if (value.find('[') != std::string::npos &&
        value.find(']') == std::string::npos) {
      pending = cleaned;
      continue;
    }
    if (value.size() >= 2 && value.front() == '"' && value.back() == '"') {
      value = value.substr(1, value.size() - 2);
    }
    std::string compound_key = section;
    compound_key += '.';
    compound_key += key;
    values[compound_key] = value;
  }
  if (!pending.empty()) {
    result.errors.push_back("unterminated array in config: " + pending);
    return result;
  }

  Config& c = result.config;
  const std::string m = "mode.";
  const std::string cap = "capital.";
  const std::string dat = "data.";
  const std::string exe = "execution.";
  const std::string uni = "universe.";
  const std::string kdb = "kdbx.";

  c.live_trading_enabled = BoolOr(values, m + "LIVE_TRADING_ENABLED", false);
  c.mode = ParseMode(StringOr(values, m + "EXECUTION_MODE", "DISABLED"));
  c.allow_margin = BoolOr(values, m + "ALLOW_MARGIN", false);
  c.allow_short_selling = BoolOr(values, m + "ALLOW_SHORT_SELLING", false);
  c.allow_withdrawals = BoolOr(values, m + "ALLOW_WITHDRAWALS", false);

  c.initial_capital =
      Money::FromRupees(DoubleOr(values, cap + "INITIAL_CAPITAL_INR", 500.0));
  c.risk_per_trade_fraction =
      DoubleOr(values, cap + "RISK_PER_TRADE_FRACTION", 0.01);
  c.max_daily_loss_fraction =
      DoubleOr(values, cap + "MAX_DAILY_LOSS_FRACTION", 0.02);
  c.max_drawdown_fraction =
      DoubleOr(values, cap + "MAX_DRAWDOWN_FRACTION", 0.10);
  c.max_open_positions =
      static_cast<int>(IntegerOr(values, cap + "MAX_OPEN_POSITIONS", 1));
  c.max_gross_exposure_fraction =
      DoubleOr(values, cap + "MAX_GROSS_EXPOSURE_FRACTION", 0.80);
  c.cash_reserve_fraction =
      DoubleOr(values, cap + "CASH_RESERVE_FRACTION", 0.10);

  c.data_dir = StringOr(values, dat + "DATA_DIR", "data");
  c.journal_path =
      StringOr(values, dat + "JOURNAL_PATH", "data/journal/events.jnl");
  c.universe_path =
      StringOr(values, dat + "UNIVERSE_PATH", "data/cache/universe.csv");
  c.history_dir = StringOr(values, dat + "HISTORY_DIR", "data/cache/history");
  c.report_dir = StringOr(values, dat + "REPORT_DIR", "data/reports");
  c.history_days =
      static_cast<size_t>(IntegerOr(values, dat + "HISTORY_DAYS", 260));
  c.universe_limit =
      static_cast<size_t>(IntegerOr(values, dat + "UNIVERSE_LIMIT", 60));
  c.shortlist_size =
      static_cast<size_t>(IntegerOr(values, dat + "SHORTLIST_SIZE", 8));
  c.stale_quote_seconds =
      static_cast<int>(IntegerOr(values, dat + "STALE_QUOTE_SECONDS", 300));
  c.http_timeout_seconds =
      static_cast<int>(IntegerOr(values, dat + "HTTP_TIMEOUT_SECONDS", 30));
  c.keychain_prefix = StringOr(values, dat + "KEYCHAIN_PREFIX", "NIRNAY_");
  c.exchange_calendar_path =
      StringOr(values, dat + "EXCHANGE_CALENDAR_PATH", "");
  c.exchange_calendar_sha256 =
      StringOr(values, dat + "EXCHANGE_CALENDAR_SHA256", "");
  c.allow_synthetic_exchange_calendar =
      BoolOr(values, dat + "ALLOW_SYNTHETIC_EXCHANGE_CALENDAR", false);
  c.market_data_entitlement_ref =
      StringOr(values, dat + "MARKET_DATA_ENTITLEMENT_REF", "");

  c.max_spread_bps = DoubleOr(values, exe + "MAX_SPREAD_BPS", 35.0);
  c.max_participation_fraction =
      DoubleOr(values, exe + "MAX_PARTICIPATION_FRACTION", 0.01);
  c.stop_loss_fraction = DoubleOr(values, exe + "STOP_LOSS_FRACTION", 0.05);
  c.backtest_delivery = BoolOr(values, exe + "BACKTEST_DELIVERY", true);
  c.execution_delivery = BoolOr(values, exe + "EXECUTION_DELIVERY", true);
  c.terminal_liquidation = BoolOr(values, exe + "TERMINAL_LIQUIDATION", false);
  c.min_traded_value_inr = DoubleOr(values, exe + "MIN_TRADED_VALUE_INR", 5e6);
  c.slippage_bps = DoubleOr(values, exe + "SLIPPAGE_BPS", 10.0);
  c.queue_capacity =
      static_cast<size_t>(IntegerOr(values, exe + "QUEUE_CAPACITY", 4096));

  auto find_array = [&values](const std::string& key) {
    std::vector<std::string> out;
    const auto it = values.find(key);
    if (it != values.end())
      ParseArray(it->second, &out);
    return out;
  };
  c.index_symbols = find_array(uni + "INDEX_SYMBOLS");

  c.kdbx.enabled = BoolOr(values, kdb + "ENABLED", true);
  c.kdbx.host = StringOr(values, kdb + "HOST", "127.0.0.1");
  c.kdbx.port = static_cast<int>(IntegerOr(values, kdb + "PORT", 5001));
  c.kdbx.timeout_ms =
      static_cast<int>(IntegerOr(values, kdb + "TIMEOUT_MS", 2000));
  c.kdbx.username = StringOr(values, kdb + "USERNAME", "quant");
  c.kdbx.script = StringOr(values, kdb + "SCRIPT", "q/quant.q");
  c.kdbx.hdb_dir = StringOr(values, kdb + "HDB_DIR", "data/hdb");
  c.kdbx.log_path = StringOr(values, kdb + "LOG_PATH", "data/db/q.log");
  c.kdbx.pid_path = StringOr(values, kdb + "PID_PATH", "data/db/q.pid");
  c.kdbx.batch_size =
      static_cast<size_t>(IntegerOr(values, kdb + "BATCH_SIZE", 512));

  for (const std::string& error : ValidateConfig(c)) {
    result.errors.push_back(error);
  }
  return result;
}

std::vector<std::string> ValidateConfig(const Config& config) {
  std::vector<std::string> errors;
  int64_t capital = 0;
  if (!config.initial_capital.TryPaise(&capital) || capital <= 0) {
    errors.push_back("INITIAL_CAPITAL_INR must be a valid positive amount");
  }
  auto fraction = [&errors](double value, const char* name) {
    if (value < 0.0 || value > 1.0) {
      errors.push_back(std::string(name) + " must be in [0, 1]");
    }
  };
  fraction(config.risk_per_trade_fraction, "RISK_PER_TRADE_FRACTION");
  fraction(config.max_daily_loss_fraction, "MAX_DAILY_LOSS_FRACTION");
  fraction(config.max_drawdown_fraction, "MAX_DRAWDOWN_FRACTION");
  fraction(config.max_gross_exposure_fraction, "MAX_GROSS_EXPOSURE_FRACTION");
  fraction(config.cash_reserve_fraction, "CASH_RESERVE_FRACTION");
  if (config.max_open_positions < 0) {
    errors.push_back("MAX_OPEN_POSITIONS must be non-negative");
  }
  if (config.history_days == 0 || config.universe_limit == 0 ||
      config.shortlist_size == 0) {
    errors.push_back(
        "history, display cap and shortlist sizes must be positive");
  }

  if (!std::isfinite(config.max_spread_bps) || config.max_spread_bps < 0.0) {
    errors.push_back("MAX_SPREAD_BPS must be finite and non-negative");
  }
  if (!std::isfinite(config.slippage_bps) || config.slippage_bps < 0.0) {
    errors.push_back("SLIPPAGE_BPS must be finite and non-negative");
  }
  if (!std::isfinite(config.stop_loss_fraction) ||
      config.stop_loss_fraction <= 0.0 || config.stop_loss_fraction > 0.5) {
    errors.push_back("STOP_LOSS_FRACTION must be finite and in (0, 0.5]");
  }
  if (!std::isfinite(config.max_participation_fraction) ||
      config.max_participation_fraction <= 0.0 ||
      config.max_participation_fraction > 1.0) {
    errors.push_back("MAX_PARTICIPATION_FRACTION must be finite and in (0, 1]");
  }
  if (!std::isfinite(config.min_traded_value_inr) ||
      config.min_traded_value_inr < 0.0 ||
      config.min_traded_value_inr > 1.0e12) {
    errors.push_back("MIN_TRADED_VALUE_INR must be finite and bounded");
  }
  if (config.queue_capacity == 0 || config.queue_capacity > (1U << 20)) {
    errors.push_back("QUEUE_CAPACITY must be in [1, 1048576]");
  }
  if (config.stale_quote_seconds <= 0 || config.stale_quote_seconds > 86400) {
    errors.push_back("STALE_QUOTE_SECONDS must be in [1, 86400]");
  }
  if (config.http_timeout_seconds <= 0 || config.http_timeout_seconds > 3600) {
    errors.push_back("HTTP_TIMEOUT_SECONDS must be in [1, 3600]");
  }
  if (config.kdbx.timeout_ms <= 0 || config.kdbx.timeout_ms > 3600000) {
    errors.push_back("KDB-X timeout must be in [1, 3600000]");
  }
  if (config.kdbx.batch_size == 0 || config.kdbx.batch_size > (1U << 20)) {
    errors.push_back("KDB-X batch size must be in [1, 1048576]");
  }
  if (config.data_dir.empty() || config.journal_path.empty() ||
      config.report_dir.empty() || config.keychain_prefix.empty()) {
    errors.push_back("storage paths and keychain prefix must be non-empty");
  }
  if (config.exchange_calendar_path.empty() !=
      config.exchange_calendar_sha256.empty()) {
    errors.push_back(
        "exchange calendar path and SHA-256 must be configured together");
  }
  if (!config.market_data_entitlement_ref.empty() &&
      !EntitlementRefWellFormed(config.market_data_entitlement_ref)) {
    errors.push_back("market data entitlement reference is malformed");
  }
  if ((config.live_trading_enabled || config.mode == Mode::kLive) &&
      config.exchange_calendar == nullptr &&
      config.exchange_calendar_path.empty()) {
    errors.push_back("live mode requires a digest-pinned exchange calendar");
  }
  if ((config.live_trading_enabled || config.mode == Mode::kLive) &&
      (config.allow_synthetic_exchange_calendar ||
       (config.exchange_calendar != nullptr &&
        config.exchange_calendar->synthetic()))) {
    errors.push_back("synthetic exchange calendars are forbidden in live mode");
  }
  if (config.allow_margin || config.allow_short_selling) {
    errors.push_back(
        "margin and short selling are forbidden by capital policy");
  }
  if (config.allow_withdrawals) {
    errors.push_back("withdrawals are forbidden by capital policy");
  }
  if (config.kdbx.host != "127.0.0.1" && config.kdbx.host != "localhost" &&
      config.kdbx.host != "::1") {
    errors.push_back("KDB-X IPC host must be loopback");
  }
  if (config.kdbx.port < 1024 || config.kdbx.port > 65535) {
    errors.push_back("KDB-X port must be in [1024, 65535]");
  }
  if (config.live_trading_enabled || config.mode == Mode::kLive) {
    const char* authorization = std::getenv("QUANT_LIVE_AUTHORIZED");
    if (authorization == nullptr || std::string(authorization) != "1") {
      errors.push_back(
          "live mode requires explicit out-of-band authorization "
          "(QUANT_LIVE_AUTHORIZED=1) and compliance review");
    }
  }
  return errors;
}

const char* CalculationStatusName(CalculationStatus status) {
  switch (status) {
    case CalculationStatus::kCalculated:
      return "CALCULATED";
    case CalculationStatus::kEstimated:
      return "ESTIMATED";
    case CalculationStatus::kAssessed:
      return "ASSESSED";
    case CalculationStatus::kUnsupported:
      return "UNSUPPORTED";
    case CalculationStatus::kInvalidInput:
      return "INVALID_INPUT";
    case CalculationStatus::kOverflow:
      return "OVERFLOW";
  }
  return "UNKNOWN";
}

namespace {

bool ScalePaise(int64_t base_paise,
                int64_t numerator,
                int64_t denominator,
                int64_t* out,
                bool round_half_up) {
  if (out == nullptr || denominator <= 0)
    return false;
  int64_t scaled = 0;
  if (!money_detail::CheckedMultiply(base_paise, numerator, &scaled))
    return false;
  if (round_half_up &&
      !money_detail::CheckedAdd(scaled, denominator / 2, &scaled))
    return false;
  *out = scaled / denominator;
  return true;
}

bool RoundedSttPaise(int64_t turnover_paise, int64_t divisor, int64_t* out) {
  int64_t rupees = 0;
  if (!ScalePaise(turnover_paise, 1, divisor, &rupees, true))
    return false;
  return money_detail::CheckedMultiply(rupees, 100, out);
}

}

CostBreakdown EstimateCosts(Money turnover,
                            bool delivery,
                            bool is_buy,
                            double slippage_bps,
                            bool charge_dp) {
  CostBreakdown result;
  if (!turnover.valid() || !std::isfinite(slippage_bps) || slippage_bps < 0.0) {
    result.status = CalculationStatus::kInvalidInput;
    result.brokerage = Money::Invalid();
    result.stt = Money::Invalid();
    result.exchange_fee = Money::Invalid();
    result.gst = Money::Invalid();
    result.sebi = Money::Invalid();
    result.stamp = Money::Invalid();
    result.dp = Money::Invalid();
    result.slippage = Money::Invalid();
    result.total = Money::Invalid();
    return result;
  }
  int64_t value = 0;
  if (!turnover.TryPaise(&value)) {
    result.status = CalculationStatus::kInvalidInput;
    return result;
  }
  if (value < 0) {
    result.status = CalculationStatus::kInvalidInput;
    return result;
  }
  if (value == 0) {
    result.status = CalculationStatus::kEstimated;
    return result;
  }

  result.status = CalculationStatus::kEstimated;

  if (delivery) {
    result.brokerage = Money::FromPaise(0);
  } else {
    int64_t brokerage = 0;
    if (!ScalePaise(value, 3, 10000, &brokerage, false)) {
      result.status = CalculationStatus::kOverflow;
      return result;
    }
    result.brokerage = Money::FromPaise(std::min<int64_t>(brokerage, 2000));
  }

  int64_t stt_divisor = 0;
  if (delivery)
    stt_divisor = 100000;
  else if (!is_buy)
    stt_divisor = 400000;
  int64_t stt = 0;
  if (stt_divisor != 0 && !RoundedSttPaise(value, stt_divisor, &stt)) {
    result.status = CalculationStatus::kOverflow;
    return result;
  }
  result.stt = Money::FromPaise(stt);

  int64_t exchange = 0;
  if (!ScalePaise(value, 307, 10000000, &exchange, false)) {
    result.status = CalculationStatus::kOverflow;
    return result;
  }
  result.exchange_fee = Money::FromPaise(exchange);

  int64_t sebi = 0;
  if (!ScalePaise(value, 1, 1000000, &sebi, true)) {
    result.status = CalculationStatus::kOverflow;
    return result;
  }
  result.sebi = Money::FromPaise(sebi);

  int64_t gst_base = 0;
  int64_t gst = 0;
  if (!money_detail::CheckedAdd(
          result.brokerage.paise(), result.exchange_fee.paise(), &gst_base) ||
      !money_detail::CheckedAdd(gst_base, result.sebi.paise(), &gst_base) ||
      !ScalePaise(gst_base, 18, 100, &gst, false)) {
    result.status = CalculationStatus::kOverflow;
    return result;
  }
  result.gst = Money::FromPaise(gst);

  if (is_buy) {
    int64_t stamp = 0;
    if (!ScalePaise(value, delivery ? 15 : 3, 100000, &stamp, false)) {
      result.status = CalculationStatus::kOverflow;
      return result;
    }
    result.stamp = Money::FromPaise(stamp);
  } else {
    result.stamp = Money::FromPaise(0);
  }

  if (charge_dp && delivery && !is_buy)
    result.dp = Money::FromRupees(15.34);
  else
    result.dp = Money::FromPaise(0);

  result.slippage = Money::FromRupees(static_cast<double>(value) / 100.0 *
                                      slippage_bps / 10000.0);

  int64_t total = 0;
  if (!money_detail::CheckedAdd(total, result.brokerage.paise(), &total) ||
      !money_detail::CheckedAdd(total, result.stt.paise(), &total) ||
      !money_detail::CheckedAdd(total, result.exchange_fee.paise(), &total) ||
      !money_detail::CheckedAdd(total, result.gst.paise(), &total) ||
      !money_detail::CheckedAdd(total, result.sebi.paise(), &total) ||
      !money_detail::CheckedAdd(total, result.stamp.paise(), &total) ||
      !money_detail::CheckedAdd(total, result.dp.paise(), &total) ||
      !money_detail::CheckedAdd(total, result.slippage.paise(), &total)) {
    result.status = CalculationStatus::kOverflow;
    return result;
  }
  if (!result.slippage.valid()) {
    result.status = CalculationStatus::kOverflow;
    return result;
  }
  result.total = Money::FromPaise(total);
  return result;
}

namespace {

const std::vector<std::string> kChargeOrder = {
    "BROKERAGE", "STT", "EXCHANGE", "SEBI", "GST", "STAMP", "DP", "SLIPPAGE"};
const std::set<std::string> kChargeRootKeys = {"schemaVersion",
                                               "scheduleId",
                                               "scheduleVersion",
                                               "scheduleDigest",
                                               "broker",
                                               "exchange",
                                               "segment",
                                               "product",
                                               "currency",
                                               "minorUnit",
                                               "effectiveFrom",
                                               "effectiveTo",
                                               "evidenceQualification",
                                               "sourceEvidence",
                                               "settlementSemantics",
                                               "rules"};
const std::set<std::string> kChargeRuleKeys = {"chargeType",
                                               "side",
                                               "basis",
                                               "baseChargeTypes",
                                               "rateNumerator",
                                               "rateDenominator",
                                               "minimumPaise",
                                               "maximumPaise",
                                               "rounding",
                                               "effectiveFrom",
                                               "effectiveTo",
                                               "evidenceIds"};
const std::set<std::string> kChargeEvidenceKeys = {"evidenceId",
                                                   "sourceType",
                                                   "sourceReference",
                                                   "capturedAtUtc",
                                                   "sourceSha256"};

bool ChargeFailure(const std::string& message, std::string* error) {
  if (error != nullptr)
    *error = message;
  return false;
}

bool ChargeKeys(const Json& value,
                const std::set<std::string>& expected,
                std::string* error) {
  if (value.type() != Json::Type::kObject ||
      value.object().size() != expected.size())
    return ChargeFailure("charge object has missing or unknown members", error);
  for (const auto& [key, unused] : value.object()) {
    (void)unused;
    if (expected.find(key) == expected.end())
      return ChargeFailure("charge object has missing or unknown members",
                           error);
  }
  return true;
}

bool ChargeTokenText(const std::string& text) {
  if (text.empty() || text.size() > 128 ||
      !std::isalnum(static_cast<unsigned char>(text.front())))
    return false;
  return std::all_of(text.begin() + 1, text.end(), [](unsigned char character) {
    return std::isalnum(character) || character == '_' || character == '.' ||
           character == ':' || character == '-';
  });
}

bool ChargeSha256Text(const std::string& text) {
  return text.size() == 64 &&
         std::all_of(text.begin(), text.end(), [](unsigned char character) {
           return (character >= '0' && character <= '9') ||
                  (character >= 'a' && character <= 'f');
         });
}

bool ChargeText(const Json& value, std::string* out, std::string* error) {
  if (value.type() != Json::Type::kString)
    return ChargeFailure("charge text must be a string", error);
  const std::string text = value.as_string();
  if (text.empty() || text.size() > 4096 || text.front() == ' ' ||
      text.back() == ' ')
    return ChargeFailure("charge text is empty, untrimmed or unbounded", error);
  for (unsigned char character : text) {
    if (character < 0x20 || character >= 0x7f)
      return ChargeFailure("charge text must be printable ASCII", error);
  }
  *out = text;
  return true;
}

bool ChargeToken(const Json& value, std::string* out, std::string* error) {
  if (!ChargeText(value, out, error) || !ChargeTokenText(*out))
    return ChargeFailure("charge identity is not a bounded token", error);
  return true;
}

bool ChargeInteger(const Json& value,
                   int64_t minimum,
                   int64_t* out,
                   std::string* error) {
  if (!value.as_integer(out) || *out < minimum)
    return ChargeFailure("charge value must be an in-range exact integer",
                         error);
  return true;
}

bool ChargeDate(const Json& value, std::string* out, std::string* error) {
  if (!ChargeText(value, out, error) || !IsCanonicalExchangeDate(*out))
    return ChargeFailure("charge date must be an ISO calendar date", error);
  return true;
}

bool ChargeSha256(const Json& value, std::string* out, std::string* error) {
  if (!ChargeText(value, out, error) || !ChargeSha256Text(*out)) {
    return ChargeFailure("charge evidence digest must be lowercase SHA-256",
                         error);
  }
  return true;
}

bool ChargeTimestamp(const Json& value, std::string* error) {
  std::string text;
  if (!ChargeText(value, &text, error) || text.size() != 20 ||
      text[10] != 'T' || text[13] != ':' || text[16] != ':' ||
      text.back() != 'Z' || !IsCanonicalExchangeDate(text.substr(0, 10))) {
    return ChargeFailure("charge evidence timestamp is not canonical UTC",
                         error);
  }
  const auto number = [&text](size_t offset) {
    const unsigned char left = text[offset];
    const unsigned char right = text[offset + 1];
    if (!std::isdigit(left) || !std::isdigit(right))
      return -1;
    return (left - '0') * 10 + right - '0';
  };
  const int hour = number(11);
  const int minute = number(14);
  const int second = number(17);
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59 || second < 0 ||
      second > 59) {
    return ChargeFailure("charge evidence timestamp is not canonical UTC",
                         error);
  }
  return true;
}

std::string ChargeDocumentDigest(const Json& document) {
  Json::Object body = document.object();
  body.erase("scheduleDigest");
  return Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(body)));
}

bool ValidateChargeDocument(const Json& document, std::string* error) {
  if (!ChargeKeys(document, kChargeRootKeys, error) ||
      document.Find("schemaVersion")->as_string() !=
          "broker-charge-schedule-v1")
    return ChargeFailure("unsupported charge schedule schema", error);
  std::string token;
  if (!ChargeToken(*document.Find("scheduleId"), &token, error) ||
      token.empty())
    return false;
  int64_t version = 0;
  if (!ChargeInteger(*document.Find("scheduleVersion"), 1, &version, error))
    return false;
  for (const std::string& name : {"broker", "exchange", "segment", "product"}) {
    if (!ChargeToken(*document.Find(name), &token, error))
      return false;
  }
  if (document.Find("broker")->as_string() != "UPSTOX" ||
      document.Find("exchange")->as_string() != "NSE" ||
      document.Find("segment")->as_string() != "CASH_EQUITY" ||
      document.Find("product")->as_string() != "DELIVERY" ||
      document.Find("currency")->as_string() != "INR" ||
      document.Find("minorUnit")->as_string() != "PAISE")
    return ChargeFailure("unsupported charge scope or minor unit", error);
  std::string effective_from;
  std::string effective_to;
  if (!ChargeDate(*document.Find("effectiveFrom"), &effective_from, error) ||
      !ChargeDate(*document.Find("effectiveTo"), &effective_to, error) ||
      effective_from > effective_to)
    return ChargeFailure("charge schedule effectiveness is invalid", error);
  const std::string qualification =
      document.Find("evidenceQualification")->as_string();
  if (qualification != "SYNTHETIC_UNQUALIFIED" &&
      qualification != "QUALIFIED_BROKER_EVIDENCE")
    return ChargeFailure("unknown charge evidence qualification", error);
  const Json* evidence = document.Find("sourceEvidence");
  if (evidence->type() != Json::Type::kArray || evidence->array().empty())
    return ChargeFailure("charge source evidence is required", error);
  std::set<std::string> evidence_ids;
  for (const Json& item : evidence->array()) {
    if (!ChargeKeys(item, kChargeEvidenceKeys, error))
      return false;
    std::string evidence_id;
    if (!ChargeToken(*item.Find("evidenceId"), &evidence_id, error) ||
        !evidence_ids.insert(evidence_id).second)
      return ChargeFailure("duplicate or invalid charge evidence identity",
                           error);
    const std::string expected_type = qualification == "SYNTHETIC_UNQUALIFIED"
                                          ? "SYNTHETIC_FIXTURE"
                                          : "QUALIFIED_BROKER_CHARGE_EVIDENCE";
    if (item.Find("sourceType")->as_string() != expected_type ||
        !ChargeText(*item.Find("sourceReference"), &token, error) ||
        !ChargeTimestamp(*item.Find("capturedAtUtc"), error) ||
        !ChargeSha256(*item.Find("sourceSha256"), &token, error))
      return ChargeFailure("charge source evidence is invalid", error);
  }
  const Json* settlement = document.Find("settlementSemantics");
  if (settlement->type() != Json::Type::kObject ||
      settlement->object().size() != 2 ||
      settlement->Find("dpAggregation") == nullptr ||
      settlement->Find("dpEstimateOnly") == nullptr ||
      settlement->Find("dpAggregation")->as_string() !=
          "FIRST_SELL_PER_SETTLEMENT_DATE_AND_INSTRUMENT" ||
      settlement->Find("dpEstimateOnly")->type() != Json::Type::kBool ||
      (qualification == "SYNTHETIC_UNQUALIFIED" &&
       !settlement->Find("dpEstimateOnly")->as_bool()))
    return ChargeFailure("DP settlement semantics are invalid", error);
  const Json* rules = document.Find("rules");
  if (rules->type() != Json::Type::kArray ||
      rules->array().size() != kChargeOrder.size())
    return ChargeFailure("every charge rule must be present exactly once",
                         error);
  std::set<std::string> seen;
  for (const Json& rule : rules->array()) {
    if (!ChargeKeys(rule, kChargeRuleKeys, error))
      return false;
    const std::string type = rule.Find("chargeType")->as_string();
    if (std::find(kChargeOrder.begin(), kChargeOrder.end(), type) ==
            kChargeOrder.end() ||
        !seen.insert(type).second)
      return ChargeFailure("charge type is unsupported or duplicated", error);
    const std::string side = rule.Find("side")->as_string();
    if (side != "BUY" && side != "SELL" && side != "BOTH")
      return ChargeFailure("charge side is invalid", error);
    const std::string basis = rule.Find("basis")->as_string();
    std::string expected_basis = "TURNOVER";
    if (type == "GST")
      expected_basis = "CHARGE_SUM";
    if (type == "DP")
      expected_basis = "SETTLEMENT_EVENT";
    if (basis != expected_basis)
      return ChargeFailure("charge basis is invalid", error);
    const Json* bases = rule.Find("baseChargeTypes");
    if (type == "GST") {
      if (bases->type() != Json::Type::kArray || bases->array().empty())
        return ChargeFailure("GST base charges are invalid", error);
      std::set<std::string> unique;
      for (const Json& base : bases->array()) {
        const std::string name = base.as_string();
        if (name == "GST" || name == "STAMP" || name == "DP" ||
            name == "SLIPPAGE" ||
            std::find(kChargeOrder.begin(), kChargeOrder.end(), name) ==
                kChargeOrder.end() ||
            !unique.insert(name).second)
          return ChargeFailure("GST base charges are invalid", error);
      }
    } else if (bases->type() != Json::Type::kArray || !bases->array().empty()) {
      return ChargeFailure("base charges are valid only for GST", error);
    }
    int64_t numerator = 0;
    int64_t denominator = 0;
    int64_t minimum = 0;
    int64_t maximum = 0;
    if (!ChargeInteger(*rule.Find("rateNumerator"), 0, &numerator, error) ||
        !ChargeInteger(*rule.Find("rateDenominator"), 1, &denominator, error) ||
        !ChargeInteger(*rule.Find("minimumPaise"), 0, &minimum, error) ||
        !ChargeInteger(*rule.Find("maximumPaise"), 0, &maximum, error) ||
        minimum > maximum)
      return ChargeFailure("charge rate or bounds are invalid", error);
    const std::string rounding = rule.Find("rounding")->as_string();
    if (rounding != "EXACT" && rounding != "FLOOR" && rounding != "HALF_UP" &&
        rounding != "NEAREST_RUPEE_HALF_UP")
      return ChargeFailure("unsupported charge rounding", error);
    std::string rule_from;
    std::string rule_to;
    if (!ChargeDate(*rule.Find("effectiveFrom"), &rule_from, error) ||
        !ChargeDate(*rule.Find("effectiveTo"), &rule_to, error) ||
        rule_from < effective_from || rule_to > effective_to ||
        rule_from > rule_to)
      return ChargeFailure("charge rule effectiveness is invalid", error);
    const Json* ids = rule.Find("evidenceIds");
    if (ids->type() != Json::Type::kArray || ids->array().empty())
      return ChargeFailure("charge rule evidence references are invalid",
                           error);
    std::set<std::string> unique_ids;
    for (const Json& id : ids->array()) {
      const std::string value = id.as_string();
      if (evidence_ids.find(value) == evidence_ids.end() ||
          !unique_ids.insert(value).second)
        return ChargeFailure("charge rule evidence references are invalid",
                             error);
    }
    if ((type == "STT" && rounding != "NEAREST_RUPEE_HALF_UP") ||
        (type == "DP" && side != "SELL") || (type == "STAMP" && side != "BUY"))
      return ChargeFailure("charge side or rounding contract is invalid",
                           error);
  }
  return seen.size() == kChargeOrder.size()
             ? true
             : ChargeFailure("charge type set is incomplete", error);
}

const Json* ChargeRule(const Json& schedule, const std::string& type) {
  for (const Json& rule : schedule.Find("rules")->array()) {
    if (rule.Find("chargeType")->as_string() == type)
      return &rule;
  }
  return nullptr;
}

bool RoundedCharge(int64_t base, const Json& rule, int64_t* out) {
  int64_t numerator = 0;
  int64_t denominator = 0;
  if (!rule.Find("rateNumerator")->as_integer(&numerator) ||
      !rule.Find("rateDenominator")->as_integer(&denominator) ||
      !money_detail::CheckedMultiply(base, numerator, out))
    return false;
  const int64_t quotient = *out / denominator;
  const int64_t remainder = *out % denominator;
  const std::string rounding = rule.Find("rounding")->as_string();
  int64_t rounded = quotient;
  if (rounding == "EXACT" && remainder != 0)
    return false;
  if (rounding == "HALF_UP" &&
      (remainder > denominator / 2 ||
       (denominator % 2 == 0 && remainder == denominator / 2))) {
    if (!money_detail::CheckedAdd(rounded, 1, &rounded))
      return false;
  }
  if (rounding == "NEAREST_RUPEE_HALF_UP") {
    int64_t rupees = rounded / 100;
    const int64_t paise = rounded % 100;
    if (paise >= 50 && !money_detail::CheckedAdd(rupees, 1, &rupees))
      return false;
    if (!money_detail::CheckedMultiply(rupees, 100, &rounded))
      return false;
  }
  const int64_t minimum = rule.Find("minimumPaise")->as_int();
  const int64_t maximum = rule.Find("maximumPaise")->as_int();
  rounded = std::max(rounded, minimum);
  rounded = std::min(rounded, maximum);
  *out = rounded;
  return true;
}

void AssignCharge(CostBreakdown* result,
                  const std::string& type,
                  int64_t amount) {
  if (type == "BROKERAGE")
    result->brokerage = Money::FromPaise(amount);
  else if (type == "STT")
    result->stt = Money::FromPaise(amount);
  else if (type == "EXCHANGE")
    result->exchange_fee = Money::FromPaise(amount);
  else if (type == "GST")
    result->gst = Money::FromPaise(amount);
  else if (type == "SEBI")
    result->sebi = Money::FromPaise(amount);
  else if (type == "STAMP")
    result->stamp = Money::FromPaise(amount);
  else if (type == "DP")
    result->dp = Money::FromPaise(amount);
  else if (type == "SLIPPAGE")
    result->slippage = Money::FromPaise(amount);
}

bool TotalCharges(const CostBreakdown& costs, int64_t* total) {
  *total = 0;
  for (Money value : {costs.brokerage,
                      costs.stt,
                      costs.exchange_fee,
                      costs.gst,
                      costs.sebi,
                      costs.stamp,
                      costs.dp,
                      costs.slippage}) {
    int64_t amount = 0;
    if (!value.TryPaise(&amount) ||
        !money_detail::CheckedAdd(*total, amount, total))
      return false;
  }
  return true;
}

bool LoadScheduleValue(const ChargeSchedule& schedule,
                       Json* out,
                       std::string* error) {
  if (!Json::Parse(schedule.canonical_document, out, error) ||
      !ValidateChargeDocument(*out, error))
    return false;
  const std::string digest = ChargeDocumentDigest(*out);
  if (schedule.schedule_digest != digest ||
      out->Find("scheduleDigest")->as_string() != digest ||
      schedule.schedule_id != out->Find("scheduleId")->as_string() ||
      schedule.schedule_version != out->Find("scheduleVersion")->as_int() ||
      schedule.broker != out->Find("broker")->as_string() ||
      schedule.exchange != out->Find("exchange")->as_string() ||
      schedule.segment != out->Find("segment")->as_string() ||
      schedule.product != out->Find("product")->as_string() ||
      schedule.effective_from != out->Find("effectiveFrom")->as_string() ||
      schedule.effective_to != out->Find("effectiveTo")->as_string() ||
      schedule.evidence_qualification !=
          out->Find("evidenceQualification")->as_string()) {
    return ChargeFailure("charge schedule digest or metadata mismatch", error);
  }
  return true;
}

}

bool LoadChargeSchedule(const std::string& text,
                        const std::string& expected_schedule_digest,
                        ChargeSchedule* out,
                        std::string* error) {
  if (out == nullptr)
    return ChargeFailure("charge schedule output is required", error);
  Json document;
  if (!Json::Parse(text, &document, error) ||
      !ValidateChargeDocument(document, error))
    return false;
  const std::string digest = ChargeDocumentDigest(document);
  if (document.Find("scheduleDigest")->as_string() != digest)
    return ChargeFailure("embedded charge schedule digest mismatch", error);
  if (!expected_schedule_digest.empty() && expected_schedule_digest != digest)
    return ChargeFailure("pinned charge schedule digest mismatch", error);
  out->schedule_id = document.Find("scheduleId")->as_string();
  out->schedule_version = document.Find("scheduleVersion")->as_int();
  out->schedule_digest = digest;
  out->broker = document.Find("broker")->as_string();
  out->exchange = document.Find("exchange")->as_string();
  out->segment = document.Find("segment")->as_string();
  out->product = document.Find("product")->as_string();
  out->effective_from = document.Find("effectiveFrom")->as_string();
  out->effective_to = document.Find("effectiveTo")->as_string();
  out->evidence_qualification =
      document.Find("evidenceQualification")->as_string();
  out->canonical_document = text;
  return true;
}

CostBreakdown EstimateExactCharges(const ChargeSchedule& schedule,
                                   const ChargeContext& context) {
  CostBreakdown result;
  Json document;
  std::string error;
  int64_t turnover = 0;
  if (!LoadScheduleValue(schedule, &document, &error) ||
      !context.turnover.TryPaise(&turnover) || turnover < 0 ||
      (context.side != OrderSide::kBuy && context.side != OrderSide::kSell) ||
      !ChargeTokenText(context.instrument_id) ||
      context.broker != schedule.broker ||
      context.exchange != schedule.exchange ||
      context.segment != schedule.segment ||
      context.product != schedule.product ||
      context.expected_schedule_version != schedule.schedule_version ||
      context.expected_schedule_digest != schedule.schedule_digest ||
      !IsCanonicalExchangeDate(context.trade_date) ||
      context.trade_date < schedule.effective_from ||
      context.trade_date > schedule.effective_to ||
      (!context.settlement_date.empty() &&
       (!IsCanonicalExchangeDate(context.settlement_date) ||
        context.settlement_date < context.trade_date))) {
    result.status = CalculationStatus::kInvalidInput;
    result.error =
        error.empty() ? "charge context or schedule pin is invalid" : error;
    return result;
  }
  result.status = CalculationStatus::kEstimated;
  result.version =
      schedule.schedule_id + "@" + std::to_string(schedule.schedule_version);
  result.schedule_digest = schedule.schedule_digest;
  const std::string side = context.side == OrderSide::kBuy ? "BUY" : "SELL";
  for (const std::string& type : kChargeOrder) {
    const Json* rule = ChargeRule(document, type);
    if (rule == nullptr) {
      result.status = CalculationStatus::kInvalidInput;
      result.error = "charge rule is missing";
      return result;
    }
    const std::string rule_side = rule->Find("side")->as_string();
    if (rule_side != "BOTH" && rule_side != side)
      continue;
    const std::string from = rule->Find("effectiveFrom")->as_string();
    const std::string to = rule->Find("effectiveTo")->as_string();
    if (context.trade_date < from || context.trade_date > to) {
      result.status = CalculationStatus::kInvalidInput;
      result.error = type + " has no effective rule";
      return result;
    }
    if (turnover == 0)
      continue;
    int64_t base = turnover;
    if (type == "DP") {
      if (context.side != OrderSide::kSell || context.dp_already_charged)
        continue;
      const std::string settlement = context.settlement_date.empty()
                                         ? context.trade_date
                                         : context.settlement_date;
      result.settlement_key = settlement + "|" + context.instrument_id;
      base = 1;
    } else if (type == "GST") {
      base = 0;
      for (const Json& base_type : rule->Find("baseChargeTypes")->array()) {
        const std::string name = base_type.as_string();
        int64_t amount = 0;
        if (name == "BROKERAGE")
          amount = result.brokerage.paise();
        else if (name == "STT")
          amount = result.stt.paise();
        else if (name == "EXCHANGE")
          amount = result.exchange_fee.paise();
        else if (name == "SEBI")
          amount = result.sebi.paise();
        else if (name == "STAMP")
          amount = result.stamp.paise();
        if (!money_detail::CheckedAdd(base, amount, &base)) {
          result.status = CalculationStatus::kOverflow;
          return result;
        }
      }
    }
    int64_t amount = 0;
    if (!RoundedCharge(base, *rule, &amount)) {
      result.status = CalculationStatus::kOverflow;
      return result;
    }
    AssignCharge(&result, type, amount);
  }
  int64_t total = 0;
  if (!TotalCharges(result, &total)) {
    result.status = CalculationStatus::kOverflow;
    return result;
  }
  result.total = Money::FromPaise(total);
  return result;
}

CostBreakdown AssessBrokerCharges(
    const ChargeSchedule& schedule,
    const ChargeContext& context,
    const BrokerChargeEvidence& evidence,
    const QualifiedBrokerChargeEvidenceVerifier& verifier) {
  CostBreakdown result;
  Json document;
  std::string error;
  int64_t turnover = 0;
  if (!LoadScheduleValue(schedule, &document, &error) || schedule.synthetic() ||
      !context.turnover.TryPaise(&turnover) || turnover < 0 ||
      (context.side != OrderSide::kBuy && context.side != OrderSide::kSell) ||
      !ChargeTokenText(context.instrument_id) ||
      context.broker != schedule.broker ||
      context.exchange != schedule.exchange ||
      context.segment != schedule.segment ||
      context.product != schedule.product ||
      context.expected_schedule_version != schedule.schedule_version ||
      context.expected_schedule_digest != schedule.schedule_digest ||
      !IsCanonicalExchangeDate(context.trade_date) ||
      context.trade_date < schedule.effective_from ||
      context.trade_date > schedule.effective_to ||
      (!context.settlement_date.empty() &&
       (!IsCanonicalExchangeDate(context.settlement_date) ||
        context.settlement_date < context.trade_date)) ||
      evidence.schedule_id != schedule.schedule_id ||
      evidence.schedule_version != schedule.schedule_version ||
      evidence.schedule_digest != schedule.schedule_digest ||
      !ChargeSha256Text(evidence.raw_evidence_sha256)) {
    result.status = CalculationStatus::kInvalidInput;
    result.error = error.empty() ? "assessed charge binding is invalid" : error;
    return result;
  }
  const std::string side = context.side == OrderSide::kBuy ? "BUY" : "SELL";
  std::set<std::string> expected(std::begin(kChargeOrder),
                                 std::end(kChargeOrder) - 1);
  std::set<std::string> supplied;
  for (const BrokerChargeLine& line : evidence.lines) {
    int64_t amount = 0;
    const Json* rule = ChargeRule(document, line.charge_type);
    if (expected.find(line.charge_type) == expected.end() || rule == nullptr ||
        !supplied.insert(line.charge_type).second ||
        !line.amount.TryPaise(&amount) || amount < 0 ||
        line.source_evidence_sha256 != evidence.raw_evidence_sha256 ||
        (amount != 0 && rule->Find("side")->as_string() != "BOTH" &&
         rule->Find("side")->as_string() != side) ||
        (line.charge_type == "DP" && amount != 0 &&
         context.dp_already_charged)) {
      result.status = CalculationStatus::kInvalidInput;
      result.error = "assessed charge line is invalid";
      return result;
    }
    AssignCharge(&result, line.charge_type, amount);
  }
  if (supplied != expected) {
    result.status = CalculationStatus::kInvalidInput;
    result.error = "assessed charge set is incomplete";
    return result;
  }
  int64_t total = 0;
  if (!TotalCharges(result, &total)) {
    result.status = CalculationStatus::kOverflow;
    result.error = "assessed charge total overflow";
    return result;
  }
  try {
    if (!verifier.Verify(schedule, context, evidence, &error)) {
      result.status = CalculationStatus::kInvalidInput;
      result.error = error.empty() ? "qualified evidence was rejected" : error;
      return result;
    }
  } catch (const std::exception& exception) {
    result.status = CalculationStatus::kInvalidInput;
    result.error = exception.what();
    return result;
  }
  result.total = Money::FromPaise(total);
  result.status = CalculationStatus::kAssessed;
  result.version =
      schedule.schedule_id + "@" + std::to_string(schedule.schedule_version);
  result.schedule_digest = schedule.schedule_digest;
  if (result.dp.paise() != 0) {
    const std::string settlement = context.settlement_date.empty()
                                       ? context.trade_date
                                       : context.settlement_date;
    result.settlement_key = settlement + "|" + context.instrument_id;
  }
  return result;
}

bool FeeInclusiveBuyCash(Money turnover,
                         const CostBreakdown& costs,
                         Money* out,
                         std::string* error) {
  if (out == nullptr) {
    if (error != nullptr)
      *error = "fee-inclusive cash output is required";
    return false;
  }
  int64_t turnover_paise = 0;
  int64_t cost_paise = 0;
  int64_t component_total = 0;
  if (costs.status != CalculationStatus::kEstimated ||
      !ChargeSha256Text(costs.schedule_digest) ||
      !turnover.TryPaise(&turnover_paise) || turnover_paise < 0 ||
      !costs.total.TryPaise(&cost_paise) || cost_paise < 0 ||
      !TotalCharges(costs, &component_total) || component_total != cost_paise) {
    if (error != nullptr)
      *error = "fee-inclusive cash requires one exact estimated schedule";
    return false;
  }
  for (Money component : {costs.brokerage,
                          costs.stt,
                          costs.exchange_fee,
                          costs.gst,
                          costs.sebi,
                          costs.stamp,
                          costs.dp,
                          costs.slippage}) {
    int64_t amount = 0;
    if (!component.TryPaise(&amount) || amount < 0) {
      if (error != nullptr)
        *error = "fee-inclusive charge components must be non-negative";
      return false;
    }
  }
  int64_t required = 0;
  if (!money_detail::CheckedAdd(turnover_paise, cost_paise, &required)) {
    if (error != nullptr)
      *error = "fee-inclusive cash reservation overflow";
    return false;
  }
  *out = Money::FromPaise(required);
  if (error != nullptr)
    error->clear();
  return true;
}

CostBreakdown CostAggregator::Estimate(Money turnover,
                                       bool delivery,
                                       bool is_buy,
                                       double slippage_bps,
                                       const std::string& symbol,
                                       const std::string& session) {
  (void)symbol;
  (void)session;
  return EstimateCosts(turnover, delivery, is_buy, slippage_bps, false);
}

bool CostAggregator::RecognizeExecution(const std::string& symbol,
                                        const std::string& session,
                                        bool delivery,
                                        bool is_buy,
                                        bool* dp_applicable,
                                        std::string* error) {
  if (dp_applicable)
    *dp_applicable = false;
  if (symbol.empty() || session.empty()) {
    if (error)
      *error = "execution requires symbol and session identity";
    return false;
  }
  if (!delivery || is_buy)
    return true;
  const std::string key = session + "|" + symbol;
  if (dp_charged_.find(key) != dp_charged_.end())
    return true;
  dp_charged_.insert(key);
  if (dp_applicable)
    *dp_applicable = true;
  return true;
}

double BreakEvenMoveBps(Money notional,
                        const CostBreakdown& entry,
                        const CostBreakdown& exit_costs) {
  int64_t n = 0;
  int64_t e = 0;
  int64_t x = 0;
  if (!notional.TryPaise(&n) || n <= 0 || !entry.total.TryPaise(&e) ||
      !exit_costs.total.TryPaise(&x))
    return std::numeric_limits<double>::quiet_NaN();
  int64_t sum = 0;
  if (!money_detail::CheckedAdd(e, x, &sum))
    return std::numeric_limits<double>::quiet_NaN();
  return static_cast<double>(sum) / static_cast<double>(n) * 10000.0;
}

std::string FormatCosts(const CostBreakdown& costs) {
  auto field = [](const char* name, Money value) {
    double amount = 0.0;
    std::ostringstream oss;
    oss << name << "=";
    if (value.TryRupees(&amount))
      oss << amount;
    else
      oss << "UNAVAILABLE";
    return oss.str();
  };
  std::ostringstream oss;
  oss << field("brokerage", costs.brokerage) << " " << field("stt", costs.stt)
      << " " << field("exchange", costs.exchange_fee) << " "
      << field("sebi", costs.sebi) << " " << field("gst", costs.gst) << " "
      << field("stamp", costs.stamp) << " " << field("dp", costs.dp) << " "
      << field("slippage", costs.slippage) << " " << field("total", costs.total)
      << " (" << costs.version << "," << CalculationStatusName(costs.status)
      << ")";
  return oss.str();
}

std::string KdbxCheckpointCanonical(const KdbxCheckpoint& checkpoint) {
  std::ostringstream oss;
  oss << checkpoint.version << '|' << checkpoint.journal_watermark << '|'
      << checkpoint.quote_count << '|' << checkpoint.bar_count << '|'
      << checkpoint.feature_count << '|' << (checkpoint.complete ? 1 : 0) << '|'
      << checkpoint.runtime_version << '|' << checkpoint.created_at_ms;
  return oss.str();
}

bool SaveKdbxCheckpoint(const std::string& path,
                        const KdbxCheckpoint& checkpoint,
                        std::string* error) {
  if (path.empty() || checkpoint.version != 1 || !checkpoint.complete) {
    if (error)
      *error = "incomplete or unsupported KDB-X checkpoint";
    return false;
  }
  KdbxCheckpoint committed = checkpoint;
  committed.checksum = ChecksumHex(KdbxCheckpointCanonical(committed));
  const std::string temporary = path + ".tmp";
  const int fd =
      open(temporary.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
  if (fd < 0) {
    if (error)
      *error = "cannot create KDB-X checkpoint";
    return false;
  }
  const std::string payload =
      Json::ObjectValue(
          {{"version", Json::UInteger(committed.version)},
           {"journal_watermark", Json::UInteger(committed.journal_watermark)},
           {"quote_count", Json::UInteger(committed.quote_count)},
           {"bar_count", Json::UInteger(committed.bar_count)},
           {"feature_count", Json::UInteger(committed.feature_count)},
           {"complete", Json::Bool(committed.complete)},
           {"runtime_version", Json::String(committed.runtime_version)},
           {"created_at_ms", Json::Integer(committed.created_at_ms)},
           {"checksum", Json::String(committed.checksum)}})
          .Dump();
  size_t written = 0;
  while (written < payload.size()) {
    const ssize_t count =
        write(fd, payload.data() + written, payload.size() - written);
    if (count < 0 && errno == EINTR)
      continue;
    if (count <= 0) {
      close(fd);
      if (error)
        *error = "KDB-X checkpoint write failed";
      return false;
    }
    written += static_cast<size_t>(count);
  }
  if (fsync(fd) != 0 || close(fd) != 0 ||
      rename(temporary.c_str(), path.c_str()) != 0) {
    close(fd);
    if (error)
      *error = "KDB-X checkpoint commit failed";
    return false;
  }
  if (error)
    error->clear();
  return true;
}

bool LoadKdbxCheckpoint(const std::string& path,
                        KdbxCheckpoint* checkpoint,
                        std::string* error) {
  if (checkpoint == nullptr) {
    if (error)
      *error = "checkpoint output is null";
    return false;
  }
  std::ifstream input(path);
  if (!input.is_open()) {
    if (error)
      *error = "KDB-X checkpoint not found";
    return false;
  }
  const std::string content((std::istreambuf_iterator<char>(input)),
                            std::istreambuf_iterator<char>());
  Json parsed;
  if (!Json::Parse(content, &parsed, error))
    return false;
  auto number = [&parsed](const char* key, uint64_t* out) {
    const Json* value = parsed.Find(key);
    return value != nullptr && value->as_uinteger(out);
  };
  const Json* complete = parsed.Find("complete");
  const Json* version_text = parsed.Find("runtime_version");
  const Json* checksum = parsed.Find("checksum");
  if (complete == nullptr || complete->type() != Json::Type::kBool ||
      version_text == nullptr || version_text->type() != Json::Type::kString ||
      checksum == nullptr || checksum->type() != Json::Type::kString)
    return false;
  KdbxCheckpoint loaded;
  if (!number("version", &loaded.version) ||
      !number("journal_watermark", &loaded.journal_watermark) ||
      !number("quote_count", &loaded.quote_count) ||
      !number("bar_count", &loaded.bar_count) ||
      !number("feature_count", &loaded.feature_count))
    return false;
  loaded.complete = complete->as_bool();
  loaded.runtime_version = version_text->as_string();
  loaded.checksum = checksum->as_string();
  const Json* created = parsed.Find("created_at_ms");
  if (created == nullptr || !created->is_exact_integer())
    return false;
  if (!created->as_integer(&loaded.created_at_ms))
    return false;
  if (loaded.version != 1 || !loaded.complete ||
      loaded.runtime_version.empty() ||
      loaded.checksum != ChecksumHex(KdbxCheckpointCanonical(loaded))) {
    if (error)
      *error = "KDB-X checkpoint failed validation";
    return false;
  }
  *checkpoint = loaded;
  if (error)
    error->clear();
  return true;
}

bool KdbxRecoveryPlan(const KdbxCheckpoint& checkpoint,
                      const std::vector<Event>& journal,
                      std::vector<Event>* replay,
                      std::string* error) {
  if (replay == nullptr) {
    if (error)
      *error = "replay output is null";
    return false;
  }
  replay->clear();
  if (!checkpoint.complete || checkpoint.version != 1) {
    if (error)
      *error = "checkpoint is incomplete";
    return false;
  }
  uint64_t observed = 0;
  for (const Event& event : journal)
    observed = std::max(observed, event.sequence);
  if (checkpoint.journal_watermark > observed) {
    if (error)
      *error = "checkpoint watermark exceeds journalled sequence";
    return false;
  }
  for (const Event& event : journal) {
    if (event.sequence <= checkpoint.journal_watermark)
      continue;
    if (event.type != EventType::kQuote && event.type != EventType::kCandle &&
        event.type != EventType::kSignal)
      continue;
    replay->push_back(event);
  }
  if (error)
    error->clear();
  return true;
}

bool ValidateReferenceInstrument(const ReferenceInstrument& instrument,
                                 std::string* error) {
  auto reject = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  if (instrument.schema_version != 1 || instrument.permanent_id.empty() ||
      instrument.venue.empty() || instrument.isin.empty())
    return reject("permanent identity requires id, venue and ISIN");
  if (!ValidateInstrumentSpec(
          InstrumentSpec{instrument.asset_class,
                         instrument.venue,
                         instrument.calendar_id,
                         instrument.fee_schedule_id,
                         static_cast<double>(instrument.tick_size_minor),
                         static_cast<int>(instrument.lot_size),
                         true},
          error))
    return false;
  if (instrument.currency.size() != 3)
    return reject("currency must be a three-letter code");
  if (instrument.price_scale < 0 || instrument.price_scale > 9 ||
      instrument.quantity_scale < 0 || instrument.quantity_scale > 9)
    return reject("price and quantity scales must be in [0, 9]");
  if (instrument.tick_size_minor <= 0 || instrument.lot_size <= 0 ||
      instrument.contract_multiplier <= 0)
    return reject("tick, lot and multiplier must be positive integers");
  if (instrument.session_model.empty() || instrument.settlement_model.empty() ||
      instrument.margin_model.empty())
    return reject("session, settlement and margin models are required");
  if (instrument.effective_from_ms <= 0 ||
      (instrument.effective_to_ms != 0 &&
       instrument.effective_to_ms < instrument.effective_from_ms))
    return reject("invalid effective interval");
  return true;
}

bool VenueConformanceSupported(const std::string& venue,
                               AssetClass asset_class,
                               const std::string& calendar_id) {
  return venue == "NSE" && asset_class == AssetClass::kCashEquity &&
         calendar_id == "NSE-CALENDAR-v1";
}

bool ValidateInstrumentSpec(const InstrumentSpec& spec, std::string* error) {
  auto reject = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  if (spec.exchange.empty() || spec.calendar_id.empty() ||
      spec.fee_schedule_id.empty())
    return reject(
        "instrument spec requires exchange, calendar and fee schedule");
  if (!std::isfinite(spec.tick_size) || spec.tick_size <= 0.0)
    return reject("instrument tick size must be finite and positive");
  if (spec.lot_size <= 0)
    return reject("instrument lot size must be positive");
  if (!spec.venue_supported)
    return reject("venue is not supported in this build");
  return true;
}

bool ExecutionProfileSupported(ExecutionProfile profile) {
  return profile == ExecutionProfile::kDaily;
}

const char* FieldDispositionName(FieldDisposition disposition) {
  switch (disposition) {
    case FieldDisposition::kSupported:
      return "SUPPORTED";
    case FieldDisposition::kNotApplicable:
      return "NOT_APPLICABLE";
    case FieldDisposition::kNotProvided:
      return "NOT_PROVIDED";
    case FieldDisposition::kNotEntitled:
      return "NOT_ENTITLED";
    case FieldDisposition::kUnknown:
      return "UNKNOWN";
    case FieldDisposition::kInvalid:
      return "INVALID";
  }
  return "UNKNOWN";
}

const char* TaxonomyInstrumentClassName(InstrumentClass instrument_class) {
  switch (instrument_class) {
    case InstrumentClass::kCashEquity:
      return "CASH_EQUITY";
    case InstrumentClass::kEtf:
      return "ETF";
    case InstrumentClass::kIndex:
      return "INDEX";
    case InstrumentClass::kEquityFuture:
      return "EQUITY_FUTURE";
    case InstrumentClass::kEquityOption:
      return "EQUITY_OPTION";
    case InstrumentClass::kCurrencyFuture:
      return "CURRENCY_FUTURE";
    case InstrumentClass::kCurrencyOption:
      return "CURRENCY_OPTION";
    case InstrumentClass::kCommodityFuture:
      return "COMMODITY_FUTURE";
    case InstrumentClass::kCommodityOption:
      return "COMMODITY_OPTION";
    case InstrumentClass::kOtherApproved:
      return "OTHER_APPROVED";
    case InstrumentClass::kReit:
      return "REIT";
    case InstrumentClass::kInvit:
      return "INVIT";
    case InstrumentClass::kDebtGovernment:
      return "DEBT_GOVERNMENT";
    case InstrumentClass::kDebtCorporate:
      return "DEBT_CORPORATE";
    case InstrumentClass::kMutualFund:
      return "MUTUAL_FUND";
    case InstrumentClass::kUnknown:
    case InstrumentClass::kEquity:
    case InstrumentClass::kFund:
    case InstrumentClass::kDerivative:
    case InstrumentClass::kSme:
    case InstrumentClass::kOther:
      return nullptr;
  }
  return nullptr;
}

bool IsTaxonomyAlignedInstrumentClass(InstrumentClass instrument_class) {
  return TaxonomyInstrumentClassName(instrument_class) != nullptr;
}

bool InstrumentClassFromTaxonomyName(std::string_view name,
                                     InstrumentClass* out) {
  if (out == nullptr)
    return false;
  struct Entry {
    const char* name;
    InstrumentClass value;
  };
  static constexpr Entry kEntries[] = {
      {"CASH_EQUITY", InstrumentClass::kCashEquity},
      {"ETF", InstrumentClass::kEtf},
      {"INDEX", InstrumentClass::kIndex},
      {"EQUITY_FUTURE", InstrumentClass::kEquityFuture},
      {"EQUITY_OPTION", InstrumentClass::kEquityOption},
      {"CURRENCY_FUTURE", InstrumentClass::kCurrencyFuture},
      {"CURRENCY_OPTION", InstrumentClass::kCurrencyOption},
      {"COMMODITY_FUTURE", InstrumentClass::kCommodityFuture},
      {"COMMODITY_OPTION", InstrumentClass::kCommodityOption},
      {"OTHER_APPROVED", InstrumentClass::kOtherApproved},
      {"REIT", InstrumentClass::kReit},
      {"INVIT", InstrumentClass::kInvit},
      {"DEBT_GOVERNMENT", InstrumentClass::kDebtGovernment},
      {"DEBT_CORPORATE", InstrumentClass::kDebtCorporate},
      {"MUTUAL_FUND", InstrumentClass::kMutualFund},
  };
  const auto* const found = std::find_if(
      std::begin(kEntries), std::end(kEntries), [&name](const Entry& entry) {
        return name == entry.name;
      });
  if (found == std::end(kEntries))
    return false;
  *out = found->value;
  return true;
}

InstrumentClass MigrateLegacyInstrumentClass(InstrumentClass instrument_class) {
  switch (instrument_class) {
    case InstrumentClass::kEquity:
    case InstrumentClass::kSme:
    case InstrumentClass::kOther:
      return InstrumentClass::kCashEquity;
    default:
      return instrument_class;
  }
}

FieldDisposition ApplicableFieldDisposition(InstrumentClass instrument_class,
                                            std::string_view field) {
  if (!IsTaxonomyAlignedInstrumentClass(instrument_class) ||
      instrument_class == InstrumentClass::kOtherApproved)
    return FieldDisposition::kUnknown;
  const bool is_future = instrument_class == InstrumentClass::kEquityFuture ||
                         instrument_class == InstrumentClass::kCurrencyFuture ||
                         instrument_class == InstrumentClass::kCommodityFuture;
  const bool is_option = instrument_class == InstrumentClass::kEquityOption ||
                         instrument_class == InstrumentClass::kCurrencyOption ||
                         instrument_class == InstrumentClass::kCommodityOption;
  const bool is_derivative = is_future || is_option;
  if (field == "close")
    return FieldDisposition::kSupported;
  if (field == "volume") {
    if (instrument_class == InstrumentClass::kIndex ||
        instrument_class == InstrumentClass::kDebtGovernment ||
        instrument_class == InstrumentClass::kDebtCorporate)
      return FieldDisposition::kUnknown;
    if (instrument_class == InstrumentClass::kMutualFund)
      return FieldDisposition::kNotApplicable;
    return FieldDisposition::kSupported;
  }
  if (field == "open_interest")
    return is_derivative ? FieldDisposition::kSupported
                         : FieldDisposition::kNotApplicable;
  if (field == "delta" || field == "gamma" || field == "theta" ||
      field == "vega" || field == "rho")
    return is_option ? FieldDisposition::kSupported
                     : FieldDisposition::kNotApplicable;
  return FieldDisposition::kUnknown;
}

bool LiveRouteAuthorized(const ComplianceGateState& gate, std::string* error) {
  if (!gate.written_broker_approval || !gate.compliance_signoff ||
      !gate.operational_risk_signoff || !gate.sandbox_certified ||
      gate.approval_ref.empty()) {
    if (error)
      *error =
          "live route requires written broker, compliance, operational "
          "risk and sandbox approval with a recorded reference";
    return false;
  }
  return false;
}

namespace {

bool ValidExchangeDate(std::string_view text) {
  if (text.size() != 10 || text[4] != '-' || text[7] != '-')
    return false;
  for (size_t i = 0; i < text.size(); ++i) {
    if (i == 4 || i == 7)
      continue;
    if (text[i] < '0' || text[i] > '9')
      return false;
  }
  const int year = (text[0] - '0') * 1000 + (text[1] - '0') * 100 +
                   (text[2] - '0') * 10 + (text[3] - '0');
  const int month = (text[5] - '0') * 10 + (text[6] - '0');
  const int day = (text[8] - '0') * 10 + (text[9] - '0');
  if (year < 1900 || year > 2200 || month < 1 || month > 12 || day < 1)
    return false;
  static constexpr int days_in_month[] = {
      31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  const bool leap = (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0);
  const int limit = days_in_month[month - 1] + (month == 2 && leap ? 1 : 0);
  return day <= limit;
}

bool ValidCanonicalBar(const Candle& candle, const std::string& symbol) {
  if (symbol.empty() || !ValidExchangeDate(candle.date))
    return false;
  const double open = candle.open;
  const double high = candle.high;
  const double low = candle.low;
  const double close = candle.close;
  const double volume = candle.volume;
  if (!std::isfinite(open) || !std::isfinite(high) || !std::isfinite(low) ||
      !std::isfinite(close) || !std::isfinite(volume))
    return false;
  return low > 0.0 && low <= std::min(open, close) &&
         std::max(open, close) <= high && close > 0.0 && volume >= 0.0;
}

}

bool IsCanonicalExchangeDate(std::string_view text) {
  return ValidExchangeDate(text);
}

const char* PipelineStatusName(PipelineStatus status) {
  switch (status) {
    case PipelineStatus::kComplete:
      return "COMPLETE";
    case PipelineStatus::kPartial:
      return "PARTIAL";
    case PipelineStatus::kFailed:
      return "FAILED";
    case PipelineStatus::kBlocked:
      return "BLOCKED";
  }
  return "UNKNOWN";
}

MarketDataPipeline::MarketDataPipeline(Journal* journal) : journal_(journal) {
}

bool MarketDataPipeline::IngestQuote(const Quote& quote, std::string* error) {
  if (journal_ == nullptr || !journal_->healthy()) {
    if (error)
      *error = "market-data journal unavailable";
    return false;
  }
  std::string admissibility_error;
  if (!SourceAdmissible(quote, &admissibility_error)) {
    if (error)
      *error = admissibility_error;
    return false;
  }
  if (quote.symbol.empty() || quote.provider_key.empty() ||
      quote.ask_qty <= 0 || quote.bid_qty <= 0) {
    if (error)
      *error = "canonical quote failed validation";
    return false;
  }
  Json::Object payload;
  payload["symbol"] = Json::String(quote.symbol);
  payload["canonical_instrument_id"] =
      Json::String(quote.canonical_instrument_id);
  payload["provider_key"] = Json::String(quote.provider_key);
  payload["source"] = Json::Number(static_cast<int>(quote.source));
  payload["last"] = Json::Number(quote.last);
  payload["bid"] = Json::Number(quote.bid);
  payload["ask"] = Json::Number(quote.ask);
  payload["bid_qty"] = Json::Integer(quote.bid_qty);
  payload["ask_qty"] = Json::Integer(quote.ask_qty);
  payload["volume"] = Json::Number(quote.volume);
  payload["volume_validity"] =
      Json::Integer(static_cast<int64_t>(quote.volume_validity));
  payload["exchange_timestamp_ms"] = Json::Integer(quote.exchange_timestamp_ms);
  payload["provider_timestamp_ms"] = Json::Integer(quote.provider_timestamp_ms);
  payload["last_trade_timestamp_ms"] =
      Json::Integer(quote.last_trade_timestamp_ms);
  payload["receive_timestamp_ms"] = Json::Integer(quote.receive_timestamp_ms);
  payload["receive_wall_clock_ms"] = Json::Integer(quote.receive_wall_clock_ms);
  payload["quality"] = Json::String(quote.quality);
  payload["provenance_capture_sha256"] =
      Json::String(quote.provenance_capture_sha256);
  payload["provenance_entitlement_ref"] =
      Json::String(quote.provenance_entitlement_ref);
  payload["provenance_observed_at_ms"] =
      Json::Integer(quote.provenance_observed_at_ms);
  Event event;
  event.type = EventType::kQuote;
  event.payload = Json::ObjectValue(payload).Dump();
  return journal_->Append(&event, error);
}

bool MarketDataPipeline::IngestBar(const Candle& candle,
                                   const std::string& symbol,
                                   const std::string& canonical_instrument_id,
                                   Provider source,
                                   std::string* error) {
  if (journal_ == nullptr || !journal_->healthy()) {
    if (error)
      *error = "market-data journal unavailable";
    return false;
  }
  if (canonical_instrument_id.empty()) {
    if (error)
      *error = "canonical bar requires a canonical instrument id";
    return false;
  }
  if (!ValidCanonicalBar(candle, symbol)) {
    if (error)
      *error = "canonical bar failed OHLCV validation";
    return false;
  }
  if (candle.dataset_manifest_bytes_sha256.size() != 64 ||
      !std::all_of(candle.dataset_manifest_bytes_sha256.begin(),
                   candle.dataset_manifest_bytes_sha256.end(),
                   [](unsigned char character) {
                     return (character >= '0' && character <= '9') ||
                            (character >= 'a' && character <= 'f');
                   })) {
    if (error)
      *error = "canonical bar lacks dataset manifest byte provenance";
    return false;
  }
  Quote observed;
  observed.canonical_instrument_id = canonical_instrument_id;
  observed.source = source;
  observed.last = candle.close;
  observed.bid = std::min(candle.open, candle.close);
  observed.ask = std::max(candle.open, candle.close);
  observed.volume = candle.volume;
  observed.volume_validity = VolumeValidity::kValid;
  observed.exchange_timestamp_ms = candle.timestamp_ms;
  observed.provider_timestamp_ms = candle.timestamp_ms;
  observed.receive_timestamp_ms = candle.timestamp_ms;
  observed.provenance_capture_sha256 = candle.provenance_capture_sha256;
  observed.provenance_entitlement_ref = candle.provenance_entitlement_ref;
  observed.provenance_observed_at_ms = candle.provenance_observed_at_ms;
  std::string admissibility_error;
  if (!SourceAdmissible(observed, &admissibility_error)) {
    if (error)
      *error = admissibility_error;
    return false;
  }
  Json::Object payload;
  payload["symbol"] = Json::String(symbol);
  payload["canonical_instrument_id"] = Json::String(canonical_instrument_id);
  payload["source"] = Json::Number(static_cast<int>(source));
  payload["provenance_capture_sha256"] =
      Json::String(candle.provenance_capture_sha256);
  payload["provenance_entitlement_ref"] =
      Json::String(candle.provenance_entitlement_ref);
  payload["provenance_observed_at_ms"] =
      Json::Integer(candle.provenance_observed_at_ms);
  payload["date"] = Json::String(candle.date);
  payload["timestamp_ms"] = Json::Integer(candle.timestamp_ms);
  payload["dataset_manifest_bytes_sha256"] =
      Json::String(candle.dataset_manifest_bytes_sha256);
  payload["open"] = Json::Number(candle.open);
  payload["high"] = Json::Number(candle.high);
  payload["low"] = Json::Number(candle.low);
  payload["close"] = Json::Number(candle.close);
  payload["volume"] = Json::Number(candle.volume);
  Event event;
  event.type = EventType::kCandle;
  event.payload = Json::ObjectValue(payload).Dump();
  return journal_->Append(&event, error);
}

PipelineResult MarketDataPipeline::Publish(const KdbxCheckpoint& checkpoint,
                                           MarketDataPublisher* publisher,
                                           std::string* error) {
  PipelineResult result;
  if (publisher == nullptr || journal_ == nullptr) {
    result.status = PipelineStatus::kBlocked;
    result.detail = "publisher or journal unavailable";
    if (error)
      *error = result.detail;
    return result;
  }
  std::string replay_error;
  const std::vector<Event> events = journal_->Replay(&replay_error);
  if (!replay_error.empty()) {
    result.status = PipelineStatus::kFailed;
    result.detail = replay_error;
    if (error)
      *error = replay_error;
    return result;
  }
  for (const Event& event : events) {
    if (event.sequence <= checkpoint.journal_watermark)
      continue;
    if (event.type != EventType::kQuote && event.type != EventType::kCandle) {
      ++result.skipped;
      continue;
    }
    Json payload;
    if (!Json::Parse(event.payload, &payload, error)) {
      result.status = PipelineStatus::kFailed;
      result.detail = "undecodable canonical event";
      return result;
    }
    const Json* canonical = payload.Find("canonical_instrument_id");
    if (canonical == nullptr || canonical->type() != Json::Type::kString ||
        canonical->as_string().empty()) {
      result.status = PipelineStatus::kFailed;
      result.detail = "canonical event lacks a canonical instrument id";
      if (error)
        *error = result.detail;
      return result;
    }
    const std::string canonical_id = canonical->as_string();
    bool ok = false;
    if (event.type == EventType::kQuote) {
      Quote quote;
      quote.canonical_instrument_id = canonical_id;
      const Json* symbol = payload.Find("symbol");
      const Json* key = payload.Find("provider_key");
      quote.symbol = symbol == nullptr ? "" : symbol->as_string();
      quote.provider_key = key == nullptr ? "" : key->as_string();
      const Json* source = payload.Find("source");
      const int64_t unknown_ordinal = static_cast<int64_t>(Provider::kUnknown);
      const int64_t source_ordinal =
          source == nullptr ? unknown_ordinal : source->as_int(unknown_ordinal);

      if (source_ordinal < 0 ||
          source_ordinal > static_cast<int64_t>(Provider::kUnknown)) {
        result.status = PipelineStatus::kFailed;
        result.detail =
            "replayed quote has an inadmissible source: market data "
            "source is not an allowed provider";
        if (error)
          *error = result.detail;
        return result;
      }
      quote.source = static_cast<Provider>(source_ordinal);
      auto number = [&payload](const char* field) {
        const Json* value = payload.Find(field);
        return value == nullptr ? 0.0 : value->as_double(0.0);
      };
      quote.last = number("last");
      quote.bid = number("bid");
      quote.ask = number("ask");
      quote.volume = number("volume");
      const Json* volume_validity = payload.Find("volume_validity");

      quote.volume_validity =
          volume_validity == nullptr
              ? VolumeValidity::kUnknown
              : static_cast<VolumeValidity>(volume_validity->as_int(0));
      quote.exchange_timestamp_ms =
          static_cast<int64_t>(number("exchange_timestamp_ms"));
      quote.provider_timestamp_ms =
          static_cast<int64_t>(number("provider_timestamp_ms"));
      quote.last_trade_timestamp_ms =
          static_cast<int64_t>(number("last_trade_timestamp_ms"));
      quote.receive_timestamp_ms =
          static_cast<int64_t>(number("receive_timestamp_ms"));
      quote.receive_wall_clock_ms =
          static_cast<int64_t>(number("receive_wall_clock_ms"));
      const Json* quality = payload.Find("quality");
      quote.quality = quality == nullptr ? "" : quality->as_string();

      const Json* capture = payload.Find("provenance_capture_sha256");
      quote.provenance_capture_sha256 =
          capture == nullptr ? "" : capture->as_string();
      const Json* entitlement = payload.Find("provenance_entitlement_ref");
      quote.provenance_entitlement_ref =
          entitlement == nullptr ? "" : entitlement->as_string();
      const Json* observed_at = payload.Find("provenance_observed_at_ms");
      quote.provenance_observed_at_ms =
          observed_at == nullptr ? 0 : observed_at->as_int(0);
      std::string admissibility_error;
      if (!SourceAdmissible(quote, &admissibility_error)) {
        result.status = PipelineStatus::kFailed;
        result.detail =
            "replayed quote has an inadmissible source: " + admissibility_error;
        if (error)
          *error = result.detail;
        return result;
      }
      ok = publisher->PublishQuote(quote, event.sequence, event.id, error);
    } else {
      Candle candle;
      const Json* date = payload.Find("date");
      candle.date = date == nullptr ? "" : date->as_string();
      auto number = [&payload](const char* field) {
        const Json* value = payload.Find(field);
        return value == nullptr ? 0.0 : value->as_double(0.0);
      };
      candle.open = number("open");
      candle.high = number("high");
      candle.low = number("low");
      candle.close = number("close");
      candle.volume = number("volume");
      const Json* symbol = payload.Find("symbol");
      const Json* source = payload.Find("source");

      if (source == nullptr || source->is_null()) {
        result.status = PipelineStatus::kFailed;
        result.detail = "replayed candle has no source attribution";
        if (error)
          *error = result.detail;
        return result;
      }

      {
        Quote observed;
        observed.canonical_instrument_id = canonical_id;
        observed.symbol = symbol == nullptr ? "" : symbol->as_string();
        const int64_t raw_source =
            source->as_int(static_cast<int64_t>(Provider::kUnknown));
        if (raw_source < 0 ||
            raw_source > static_cast<int64_t>(Provider::kUnknown)) {
          result.status = PipelineStatus::kFailed;
          result.detail =
              "replayed candle has an inadmissible source: market data "
              "source is not an allowed provider";
          if (error)
            *error = result.detail;
          return result;
        }
        observed.source = static_cast<Provider>(raw_source);
        observed.last = candle.close;
        observed.bid = std::min(candle.open, candle.close);
        observed.ask = std::max(candle.open, candle.close);
        observed.volume = candle.volume;
        observed.volume_validity =
            std::isfinite(candle.volume) && candle.volume >= 0.0
                ? VolumeValidity::kValid
                : VolumeValidity::kUnknown;
        const int64_t recorded_time =
            static_cast<int64_t>(number("timestamp_ms"));
        const int64_t observed_time =
            recorded_time > 0 ? recorded_time : event.timestamp_ms;
        observed.exchange_timestamp_ms = observed_time;
        observed.provider_timestamp_ms = observed_time;
        observed.receive_timestamp_ms = observed_time;
        const Json* capture = payload.Find("provenance_capture_sha256");
        observed.provenance_capture_sha256 =
            capture == nullptr ? "" : capture->as_string();
        const Json* entitlement = payload.Find("provenance_entitlement_ref");
        observed.provenance_entitlement_ref =
            entitlement == nullptr ? "" : entitlement->as_string();
        const Json* observed_at = payload.Find("provenance_observed_at_ms");
        observed.provenance_observed_at_ms =
            observed_at == nullptr ? 0 : observed_at->as_int(0);
        candle.timestamp_ms = observed_time;
        candle.provenance_capture_sha256 = observed.provenance_capture_sha256;
        candle.provenance_entitlement_ref = observed.provenance_entitlement_ref;
        candle.provenance_observed_at_ms = observed.provenance_observed_at_ms;
        candle.journal_sequence = event.sequence;
        candle.journal_event_id = event.id;
        candle.source = observed.source;
        const Json* dataset_digest =
            payload.Find("dataset_manifest_bytes_sha256");
        candle.dataset_manifest_bytes_sha256 =
            dataset_digest == nullptr ||
                    dataset_digest->type() != Json::Type::kString
                ? ""
                : dataset_digest->as_string();
        std::string admissibility_error;
        if (!SourceAdmissible(observed, &admissibility_error)) {
          result.status = PipelineStatus::kFailed;
          result.detail = "replayed candle has an inadmissible source: " +
                          admissibility_error;
          if (error)
            *error = result.detail;
          return result;
        }
      }
      ok = publisher->PublishBar(candle,
                                 symbol == nullptr ? "" : symbol->as_string(),
                                 canonical_id,
                                 error);
    }
    if (!ok) {
      result.status = PipelineStatus::kFailed;
      result.detail =
          "publisher rejected sequence " + std::to_string(event.sequence);
      return result;
    }
    ++result.published;
  }
  result.status = PipelineStatus::kComplete;
  result.detail = "committed events projected";
  if (error)
    error->clear();
  return result;
}

bool ParseFillRecord(const Json& payload, FillRecord* out, std::string* error) {
  auto fail = [error](const char* reason) {
    if (error)
      *error = reason;
    return false;
  };
  if (out == nullptr || payload.type() != Json::Type::kObject)
    return fail("fill record must be an object");
  int64_t parsed_quantity = 0;
  const Json* version = payload.Find("fill_schema_version");
  const Json* id = payload.Find("fill_id");
  const Json* order_id = payload.Find("order_id");
  const Json* symbol = payload.Find("symbol");
  const Json* quantity = payload.Find("fill_quantity");
  const Json* price = payload.Find("fill_price_paise");
  const Json* notional = payload.Find("fill_notional_paise");
  if (version == nullptr || !version->is_exact_integer() ||
      version->as_int(0) != 2 || id == nullptr ||
      id->type() != Json::Type::kString || id->as_string().empty() ||
      order_id == nullptr || order_id->type() != Json::Type::kString ||
      order_id->as_string().empty() || symbol == nullptr ||
      symbol->type() != Json::Type::kString || symbol->as_string().empty() ||
      quantity == nullptr || !quantity->as_integer(&parsed_quantity) ||
      price == nullptr || !price->as_integer(&out->price_paise) ||
      notional == nullptr || !notional->as_integer(&out->notional_paise))
    return fail("malformed fill record");
  if (parsed_quantity <= 0 || parsed_quantity > std::numeric_limits<int>::max())
    return fail("fill quantity out of range");
  out->quantity = static_cast<int>(parsed_quantity);
  out->version = 2;
  out->id = id->as_string();
  out->order_id = order_id->as_string();
  out->symbol = symbol->as_string();
  return true;
}

Json::Object FillRecordJson(const FillRecord& record) {
  Json::Object payload;
  payload["fill_schema_version"] = Json::Integer(record.version);
  payload["fill_id"] = Json::String(record.id);
  payload["order_id"] = Json::String(record.order_id);
  payload["symbol"] = Json::String(record.symbol);
  payload["fill_quantity"] = Json::Integer(record.quantity);
  payload["fill_price_paise"] = Json::Integer(record.price_paise);
  payload["fill_notional_paise"] = Json::Integer(record.notional_paise);
  return payload;
}

bool ValidateFillRecord(const FillRecord& record,
                        const OrderIntent& order,
                        std::string* error) {
  auto fail = [error](const char* reason) {
    if (error)
      *error = reason;
    return false;
  };
  if (record.version != 2 || record.id.empty() || record.order_id != order.id ||
      record.symbol != order.symbol)
    return fail("fill record does not bind to its parent order");
  if (record.quantity <= 0 || record.price_paise <= 0 ||
      record.notional_paise <= 0)
    return fail("fill requires positive quantity and price");
  if (record.quantity > order.quantity - order.filled_quantity)
    return fail("fill quantity exceeds remaining order quantity");
  int64_t expected = 0;
  if (!money_detail::CheckedMultiply(record.price_paise,
                                     static_cast<int64_t>(record.quantity),
                                     &expected) ||
      expected != record.notional_paise)
    return fail("fill notional is not quantity times price");
  for (const OrderIntent::Fill& existing : order.fills) {
    if (existing.id != record.id)
      continue;
    if (existing.quantity != record.quantity ||
        existing.price_paise != record.price_paise ||
        existing.notional_paise != record.notional_paise)
      return fail("conflicting duplicate fill identity");
    return true;
  }
  return true;
}

namespace {
Json::Object CostObject(const CostBreakdown& costs) {
  auto integer = [](int64_t value) { return Json::Integer(value); };
  return Json::Object(
      {{"brokerage", integer(costs.brokerage.paise())},
       {"stt", integer(costs.stt.paise())},
       {"exchange_fee", integer(costs.exchange_fee.paise())},
       {"gst", integer(costs.gst.paise())},
       {"sebi", integer(costs.sebi.paise())},
       {"stamp", integer(costs.stamp.paise())},
       {"dp", integer(costs.dp.paise())},
       {"slippage", integer(costs.slippage.paise())},
       {"total", integer(costs.total.paise())},
       {"status", Json::String(CalculationStatusName(costs.status))},
       {"version", Json::String(costs.version)},
       {"schedule_digest", Json::String(costs.schedule_digest)},
       {"settlement_key", Json::String(costs.settlement_key)}});
}

bool ReadCostObject(const Json& object, CostBreakdown* costs) {
  const Json* source = object.Find("recorded_costs_paise");
  if (source == nullptr || source->type() != Json::Type::kObject)
    return false;
  auto read = [source](const char* field, Money* out) {
    const Json* value = source->Find(field);
    if (value == nullptr)
      return false;
    int64_t paise = 0;
    if (!value->as_integer(&paise))
      return false;
    *out = Money::FromPaise(paise);
    return out->valid();
  };
  if (!read("brokerage", &costs->brokerage) || !read("stt", &costs->stt) ||
      !read("exchange_fee", &costs->exchange_fee) ||
      !read("gst", &costs->gst) || !read("sebi", &costs->sebi) ||
      !read("stamp", &costs->stamp) || !read("dp", &costs->dp) ||
      !read("slippage", &costs->slippage) || !read("total", &costs->total))
    return false;
  costs->status = CalculationStatus::kEstimated;
  costs->version = "LEGACY-UNVERSIONED-ESTIMATED";
  const Json* status = source->Find("status");
  if (status == nullptr)
    return costs->usable();
  const Json* version = source->Find("version");
  const Json* digest = source->Find("schedule_digest");
  const Json* settlement = source->Find("settlement_key");
  if (status->type() != Json::Type::kString || version == nullptr ||
      digest == nullptr || settlement == nullptr ||
      version->type() != Json::Type::kString ||
      digest->type() != Json::Type::kString ||
      settlement->type() != Json::Type::kString)
    return false;
  const std::string name = status->as_string();
  if (name == "ESTIMATED")
    costs->status = CalculationStatus::kEstimated;
  else if (name == "ASSESSED")
    costs->status = CalculationStatus::kAssessed;
  else if (name == "CALCULATED")
    costs->status = CalculationStatus::kCalculated;
  else if (name == "INVALID_INPUT")
    costs->status = CalculationStatus::kInvalidInput;
  else
    return false;
  costs->version = version->as_string();
  costs->schedule_digest = digest->as_string();
  costs->settlement_key = settlement->as_string();
  return costs->status == CalculationStatus::kInvalidInput || costs->usable();
}
}

std::string AccountingPayloadDigest(const AccountingPosting& posting) {
  std::ostringstream canonical;
  canonical << posting.schema_version << '|' << posting.posting_id << '|'
            << posting.order_id << '|' << posting.action << '|'
            << posting.symbol << '|' << posting.quantity << '|'
            << posting.price_paise << '|' << posting.notional_paise << '|'
            << posting.amount_paise << '|' << posting.costs.brokerage.paise()
            << '|' << posting.costs.stt.paise() << '|'
            << posting.costs.exchange_fee.paise() << '|'
            << posting.costs.gst.paise() << '|' << posting.costs.sebi.paise()
            << '|' << posting.costs.stamp.paise() << '|'
            << posting.costs.dp.paise() << '|' << posting.costs.slippage.paise()
            << '|' << posting.costs.total.paise();
  if (posting.schema_version == 2) {
    canonical << '|' << CalculationStatusName(posting.costs.status) << '|'
              << posting.costs.version << '|' << posting.costs.schedule_digest
              << '|' << posting.costs.settlement_key;
  }
  return ChecksumHex(canonical.str());
}

bool ValidateAccountingPosting(const AccountingPosting& posting,
                               std::string* error) {
  auto reject = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  if ((posting.schema_version != 1 && posting.schema_version != 2) ||
      posting.posting_id.empty() || posting.symbol.empty())
    return reject("accounting posting identity invalid");
  const bool schedule_bound =
      !posting.costs.schedule_digest.empty() ||
      posting.costs.version != "LEGACY-UNVERSIONED-ESTIMATED";
  if ((posting.schema_version == 1 && schedule_bound) ||
      (posting.schema_version == 2 && !schedule_bound))
    return reject("accounting posting charge schema mismatch");
  if (posting.action != "BUY" && posting.action != "SELL" &&
      posting.action != "EXPENSE" && posting.action != "FLOW")
    return reject("accounting posting action invalid");
  const bool trade = posting.action == "BUY" || posting.action == "SELL";
  if (trade) {
    if (posting.quantity <= 0 || posting.price_paise <= 0 ||
        posting.notional_paise <= 0)
      return reject("accounting posting trade amounts invalid");
    int64_t expected = 0;
    if (!money_detail::CheckedMultiply(posting.price_paise,
                                       static_cast<int64_t>(posting.quantity),
                                       &expected) ||
        expected != posting.notional_paise)
      return reject("accounting posting notional mismatch");
    if (!posting.costs.usable())
      return reject("accounting posting costs unavailable");
    if (posting.costs.version.empty() ||
        (!posting.costs.schedule_digest.empty() &&
         !ChargeSha256Text(posting.costs.schedule_digest)) ||
        (posting.costs.status == CalculationStatus::kAssessed &&
         (posting.costs.schedule_digest.empty() ||
          posting.costs.slippage.paise() != 0)) ||
        (posting.costs.status == CalculationStatus::kCalculated &&
         !posting.costs.schedule_digest.empty()))
      return reject("accounting posting charge metadata invalid");
    int64_t sum = 0;
    if (!money_detail::CheckedAdd(sum, posting.costs.brokerage.paise(), &sum) ||
        !money_detail::CheckedAdd(sum, posting.costs.stt.paise(), &sum) ||
        !money_detail::CheckedAdd(
            sum, posting.costs.exchange_fee.paise(), &sum) ||
        !money_detail::CheckedAdd(sum, posting.costs.gst.paise(), &sum) ||
        !money_detail::CheckedAdd(sum, posting.costs.sebi.paise(), &sum) ||
        !money_detail::CheckedAdd(sum, posting.costs.stamp.paise(), &sum) ||
        !money_detail::CheckedAdd(sum, posting.costs.dp.paise(), &sum) ||
        !money_detail::CheckedAdd(sum, posting.costs.slippage.paise(), &sum) ||
        sum != posting.costs.total.paise())
      return reject("accounting posting cost total mismatch");
  } else {
    if (posting.amount_paise < 0)
      return reject("accounting posting amount invalid");
  }
  return true;
}

bool RebuildPortfolioFromJournal(Journal* journal,
                                 Money initial_capital,
                                 Portfolio* out,
                                 std::string* error) {
  if (journal == nullptr || out == nullptr) {
    if (error)
      *error = "replay requires a journal and portfolio";
    return false;
  }
  Portfolio portfolio(initial_capital);
  const std::vector<Event> events = journal->Replay(error);
  if (!error->empty())
    return false;
  std::map<std::string, std::string> seen;
  for (const Event& event : events) {
    if (event.type != EventType::kAccounting)
      continue;
    AccountingPosting posting;
    if (!ParseAccountingPosting(event, &posting, error))
      return false;
    const std::string digest = AccountingPayloadDigest(posting);
    const auto prior = seen.find(posting.posting_id);
    if (prior != seen.end()) {
      if (prior->second != digest) {
        if (error)
          *error = "conflicting accounting posting ID at sequence " +
                   std::to_string(event.sequence);
        return false;
      }
      continue;
    }
    seen[posting.posting_id] = digest;
    if (!ApplyAccountingPosting(posting, &portfolio, error)) {
      if (error)
        *error = "accounting replay failed at sequence " +
                 std::to_string(event.sequence) + ": " + *error;
      return false;
    }
  }
  *out = portfolio;
  if (error)
    error->clear();
  return true;
}

bool AppendAccountingPosting(Journal* journal,
                             const AccountingPosting& posting,
                             std::string* error) {
  if (journal == nullptr || !ValidateAccountingPosting(posting, error))
    return false;
  Json::Object payload;
  payload["schema_version"] = Json::UInteger(posting.schema_version);
  payload["posting_id"] = Json::String(posting.posting_id);
  payload["order_id"] = Json::String(posting.order_id);
  payload["action"] = Json::String(posting.action);
  payload["symbol"] = Json::String(posting.symbol);
  payload["qty"] = Json::Integer(posting.quantity);
  payload["price_paise"] = Json::Integer(posting.price_paise);
  payload["notional_paise"] = Json::Integer(posting.notional_paise);
  payload["amount_paise"] = Json::Integer(posting.amount_paise);
  payload["recorded_costs_paise"] =
      Json::ObjectValue(CostObject(posting.costs));
  Event event;
  event.type = EventType::kAccounting;
  event.payload = Json::ObjectValue(payload).Dump();
  return journal->Append(&event, error);
}

bool ParseAccountingPosting(const Event& event,
                            AccountingPosting* posting,
                            std::string* error) {
  if (posting == nullptr) {
    if (error)
      *error = "posting output is null";
    return false;
  }
  Json payload;
  if (!Json::Parse(event.payload, &payload, error))
    return false;
  auto integer = [&payload](const char* key, int64_t* out) {
    const Json* value = payload.Find(key);
    return value != nullptr && value->as_integer(out);
  };
  auto text = [&payload](const char* key, std::string* out) {
    const Json* value = payload.Find(key);
    if (value == nullptr || value->type() != Json::Type::kString)
      return false;
    *out = value->as_string();
    return true;
  };
  AccountingPosting parsed;
  int64_t schema = 0;
  int64_t quantity = 0;
  if (!integer("schema_version", &schema) || (schema != 1 && schema != 2) ||
      !text("posting_id", &parsed.posting_id) ||
      !text("order_id", &parsed.order_id) || !text("action", &parsed.action) ||
      !text("symbol", &parsed.symbol) || !integer("qty", &quantity) ||
      quantity <= 0 || quantity > std::numeric_limits<int>::max() ||
      !integer("price_paise", &parsed.price_paise) ||
      !integer("notional_paise", &parsed.notional_paise) ||
      !integer("amount_paise", &parsed.amount_paise) ||
      !ReadCostObject(payload, &parsed.costs)) {
    if (error)
      *error = "accounting posting schema invalid";
    return false;
  }
  if (parsed.posting_id.empty() || parsed.symbol.empty() ||
      (parsed.action != "BUY" && parsed.action != "SELL" &&
       parsed.action != "EXPENSE" && parsed.action != "FLOW")) {
    if (error)
      *error = "accounting posting fields invalid";
    return false;
  }
  parsed.schema_version = static_cast<uint64_t>(schema);
  parsed.quantity = static_cast<int>(quantity);
  if (parsed.action == "EXPENSE" || parsed.action == "FLOW") {
    parsed.costs.status = CalculationStatus::kEstimated;
    parsed.costs.version = "LEGACY-UNVERSIONED-ESTIMATED";
    parsed.costs.schedule_digest.clear();
    parsed.costs.settlement_key.clear();
  }
  if ((parsed.action == "BUY" || parsed.action == "SELL") &&
      (parsed.price_paise <= 0 || parsed.notional_paise <= 0)) {
    if (error)
      *error = "accounting posting has invalid trade amounts";
    return false;
  }
  if (!ValidateAccountingPosting(parsed, error))
    return false;
  *posting = parsed;
  return true;
}

bool ApplyAccountingPosting(const AccountingPosting& posting,
                            Portfolio* portfolio,
                            std::string* error) {
  if (portfolio == nullptr ||
      (posting.schema_version != 1 && posting.schema_version != 2)) {
    if (error)
      *error = "accounting reducer requires a portfolio and schema 1";
    return false;
  }
  if (posting.action == "BUY") {
    return portfolio->Buy(posting.symbol,
                          posting.quantity,
                          Money::FromPaise(posting.price_paise),
                          posting.costs,
                          error,
                          posting.posting_id);
  }
  if (posting.action == "SELL") {
    return portfolio->Sell(posting.symbol,
                           posting.quantity,
                           Money::FromPaise(posting.price_paise),
                           posting.costs,
                           error,
                           posting.posting_id);
  }
  if (posting.action == "EXPENSE") {
    return portfolio->RecordOperatingExpense(
        Money::FromPaise(posting.amount_paise), error);
  }
  return portfolio->RecordExternalFlow(
      Money::FromPaise(posting.amount_paise), posting.posting_id, error);
}

std::string RiskSnapshotCanonical(const RiskSnapshot& snapshot) {
  std::ostringstream oss;
  oss << snapshot.version << '|' << snapshot.account_id << '|'
      << snapshot.session_id << '|' << snapshot.policy_version << '|'
      << snapshot.journal_sequence << '|' << snapshot.starting_equity_paise
      << '|' << snapshot.current_equity_paise << '|'
      << snapshot.peak_equity_paise << '|' << snapshot.low_equity_paise << '|'
      << snapshot.realized_pnl_paise << '|' << snapshot.unrealized_pnl_paise
      << '|' << (snapshot.halted ? 1 : 0) << '|' << snapshot.halt_reason << '|'
      << snapshot.journal_identity << '|' << snapshot.watermark_event_checksum;
  return oss.str();
}

std::string JournalIdentity(const std::vector<Event>& events,
                            uint64_t through_sequence) {
  std::ostringstream canonical;
  if (through_sequence > 0) {
    for (const Event& event : events) {
      if (event.sequence > through_sequence)
        continue;
      canonical << event.sequence << '|' << event.id << '|'
                << event.timestamp_ms << '|' << event.checksum << ';';
    }
  }
  return ChecksumHex(canonical.str());
}

bool FillRiskCheckpointIdentity(RiskSnapshot* snapshot,
                                const std::vector<Event>& events,
                                std::string* error) {
  if (snapshot == nullptr) {
    if (error)
      *error = "checkpoint output is null";
    return false;
  }
  snapshot->journal_identity =
      JournalIdentity(events, snapshot->journal_sequence);
  snapshot->watermark_event_checksum.clear();
  if (snapshot->journal_sequence == 0)
    return true;
  for (const Event& event : events) {
    if (event.sequence != snapshot->journal_sequence)
      continue;
    snapshot->watermark_event_checksum = event.checksum;
    return true;
  }
  if (error)
    *error = "checkpoint watermark is absent from the journal";
  return false;
}

bool VerifyRiskCheckpointIdentity(const RiskSnapshot& snapshot,
                                  const std::vector<Event>& events,
                                  const std::string& expected_account,
                                  std::string* error) {
  auto reject = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  if (snapshot.journal_identity.empty() ||
      snapshot.journal_identity !=
          JournalIdentity(events, snapshot.journal_sequence))
    return reject("checkpoint journal identity mismatch");
  if (!expected_account.empty() && snapshot.account_id != expected_account)
    return reject("checkpoint account identity mismatch");
  uint64_t highest = 0;
  for (const Event& event : events) {
    highest = std::max(highest, event.sequence);
    if (event.sequence != snapshot.journal_sequence)
      continue;
    if (snapshot.journal_sequence > 0 &&
        snapshot.watermark_event_checksum != event.checksum)
      return reject("checkpoint watermark event checksum mismatch");
  }
  if (snapshot.journal_sequence > highest)
    return reject("checkpoint watermark ahead of journal");
  if (snapshot.journal_sequence > 0 &&
      snapshot.watermark_event_checksum.empty())
    return reject("checkpoint watermark event is absent");
  return true;
}

bool SaveRiskSnapshot(const std::string& path,
                      const RiskSnapshot& snapshot,
                      std::string* error) {
  if (path.empty() || snapshot.version != 1) {
    if (error)
      *error = "invalid risk snapshot identity";
    return false;
  }
  RiskSnapshot committed = snapshot;
  committed.checksum = ChecksumHex(RiskSnapshotCanonical(committed));
  const std::string temporary = path + ".tmp";
  const int fd =
      open(temporary.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
  if (fd < 0) {
    if (error)
      *error = "cannot create risk snapshot";
    return false;
  }
  const std::string payload =
      Json::ObjectValue(
          {{"version", Json::UInteger(committed.version)},
           {"account_id", Json::String(committed.account_id)},
           {"session_id", Json::String(committed.session_id)},
           {"policy_version", Json::String(committed.policy_version)},
           {"journal_sequence", Json::UInteger(committed.journal_sequence)},
           {"starting_equity_paise",
            Json::Integer(committed.starting_equity_paise)},
           {"current_equity_paise",
            Json::Integer(committed.current_equity_paise)},
           {"peak_equity_paise", Json::Integer(committed.peak_equity_paise)},
           {"low_equity_paise", Json::Integer(committed.low_equity_paise)},
           {"realized_pnl_paise", Json::Integer(committed.realized_pnl_paise)},
           {"unrealized_pnl_paise",
            Json::Integer(committed.unrealized_pnl_paise)},
           {"halted", Json::Bool(committed.halted)},
           {"halt_reason", Json::String(committed.halt_reason)},
           {"journal_identity", Json::String(committed.journal_identity)},
           {"watermark_event_checksum",
            Json::String(committed.watermark_event_checksum)},
           {"checksum", Json::String(committed.checksum)}})
          .Dump();
  size_t written = 0;
  while (written < payload.size()) {
    const ssize_t count =
        write(fd, payload.data() + written, payload.size() - written);
    if (count < 0 && errno == EINTR)
      continue;
    if (count <= 0) {
      close(fd);
      if (error)
        *error = "risk snapshot write failed";
      return false;
    }
    written += static_cast<size_t>(count);
  }
  if (fsync(fd) != 0 || close(fd) != 0 ||
      rename(temporary.c_str(), path.c_str()) != 0) {
    close(fd);
    if (error)
      *error = "risk snapshot commit failed";
    return false;
  }
  const size_t slash = path.find_last_of('/');
  const std::string directory =
      slash == std::string::npos ? "." : path.substr(0, slash);
  const int dir_fd =
      open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (dir_fd >= 0) {
    if (fsync(dir_fd) != 0) {
      close(dir_fd);
      if (error)
        *error = "risk snapshot directory synchronization failed";
      return false;
    }
    close(dir_fd);
  }
  if (error)
    error->clear();
  return true;
}

bool LoadRiskSnapshot(const std::string& path,
                      RiskSnapshot* snapshot,
                      std::string* error) {
  if (snapshot == nullptr) {
    if (error)
      *error = "snapshot output is null";
    return false;
  }
  std::ifstream input(path);
  if (!input.is_open()) {
    if (error)
      *error = "risk snapshot not found";
    return false;
  }
  const std::string content((std::istreambuf_iterator<char>(input)),
                            std::istreambuf_iterator<char>());
  Json parsed;
  if (!Json::Parse(content, &parsed, error))
    return false;
  auto integer = [&parsed](const char* key, int64_t* out) {
    const Json* value = parsed.Find(key);
    return value != nullptr && value->as_integer(out);
  };
  auto text = [&parsed](const char* key, std::string* out) {
    const Json* value = parsed.Find(key);
    if (value == nullptr || value->type() != Json::Type::kString)
      return false;
    *out = value->as_string();
    return true;
  };
  RiskSnapshot loaded;
  int64_t sequence = 0;
  if (!integer("version", &sequence) || sequence != 1 ||
      !integer("journal_sequence", &sequence) || sequence < 0)
    return false;
  loaded.journal_sequence = static_cast<uint64_t>(sequence);
  if (!text("account_id", &loaded.account_id) ||
      !text("session_id", &loaded.session_id) ||
      !text("policy_version", &loaded.policy_version) ||
      !text("halt_reason", &loaded.halt_reason) ||
      !text("journal_identity", &loaded.journal_identity) ||
      !text("watermark_event_checksum", &loaded.watermark_event_checksum) ||
      !text("checksum", &loaded.checksum))
    return false;
  if (!integer("starting_equity_paise", &loaded.starting_equity_paise) ||
      !integer("current_equity_paise", &loaded.current_equity_paise) ||
      !integer("peak_equity_paise", &loaded.peak_equity_paise) ||
      !integer("low_equity_paise", &loaded.low_equity_paise) ||
      !integer("realized_pnl_paise", &loaded.realized_pnl_paise) ||
      !integer("unrealized_pnl_paise", &loaded.unrealized_pnl_paise))
    return false;
  const Json* halted = parsed.Find("halted");
  if (halted == nullptr || halted->type() != Json::Type::kBool)
    return false;
  loaded.halted = halted->as_bool();
  if (loaded.account_id.empty() || loaded.session_id.empty() ||
      loaded.policy_version.empty())
    return false;
  if (loaded.checksum != ChecksumHex(RiskSnapshotCanonical(loaded))) {
    if (error)
      *error = "risk snapshot checksum mismatch";
    return false;
  }
  *snapshot = loaded;
  if (error)
    error->clear();
  return true;
}

bool AppendRiskEvent(Journal* journal,
                     const std::string& action,
                     DailyRiskState* state,
                     int64_t now_ms,
                     std::string* error) {
  if (journal == nullptr || state == nullptr || !journal->healthy()) {
    if (error)
      *error = "risk event requires a healthy journal";
    return false;
  }
  static const std::set<std::string> allowed = {"RISK_SESSION_INITIALIZED",
                                                "EQUITY_MARKED",
                                                "KILL_SWITCH_ACTIVATED",
                                                "DAILY_LIMIT_APPROACHED"};
  if (allowed.find(action) == allowed.end()) {
    if (error)
      *error = "unknown risk event action";
    return false;
  }
  Json::Object payload;
  payload["action"] = Json::String(action);
  payload["session_id"] = Json::String(state->date);
  payload["policy_version"] = Json::String(state->policy_version);
  payload["starting_equity_paise"] =
      Json::Integer(state->starting_equity.paise());
  payload["current_equity_paise"] =
      Json::Integer(state->current_equity.paise());
  payload["peak_equity_paise"] = Json::Integer(state->peak_equity.paise());
  payload["low_equity_paise"] = Json::Integer(state->low_equity.paise());
  payload["realized_pnl_paise"] = Json::Integer(state->realized_pnl.paise());
  payload["unrealized_pnl_paise"] =
      Json::Integer(state->unrealized_pnl.paise());
  payload["halted"] = Json::Bool(state->halted);
  payload["halt_reason"] = Json::String(state->halt_reason);
  Event event;
  event.type = EventType::kRiskDecision;
  event.timestamp_ms = now_ms;
  event.payload = Json::ObjectValue(payload).Dump();
  if (!journal->Append(&event, error))
    return false;
  state->journal_sequence = event.sequence;
  return true;
}

bool RecoverRiskState(const std::string& snapshot_path,
                      const std::string& journal_path,
                      DailyRiskState* state,
                      std::string* error) {
  return RecoverRiskState(snapshot_path, journal_path, state, "", error);
}

bool RecoverRiskState(const std::string& snapshot_path,
                      const std::string& journal_path,
                      DailyRiskState* state,
                      const std::string& expected_account,
                      std::string* error) {
  Journal journal;
  if (!journal.Open(journal_path, error))
    return false;
  const bool recovered = RecoverRiskStateFromJournal(
      snapshot_path, &journal, state, expected_account, error);
  journal.Close();
  return recovered;
}

bool RecoverRiskStateFromJournal(const std::string& snapshot_path,
                                 Journal* journal,
                                 DailyRiskState* state,
                                 const std::string& expected_account,
                                 std::string* error) {
  if (state == nullptr || journal == nullptr) {
    if (error)
      *error = "risk recovery requires a journal and output";
    return false;
  }
  state->recovery_verified = false;
  state->halted = true;
  state->halt_reason = kRiskRecoveryRequired;
  RiskSnapshot snapshot;
  bool have_snapshot = LoadRiskSnapshot(snapshot_path, &snapshot, error);
  if (!have_snapshot) {
    if (error)
      error->clear();
    snapshot = RiskSnapshot();
    snapshot.account_id = "PRIMARY";
    snapshot.policy_version = "RISK-2026-11-26-v1";
  }
  std::string replay_error;
  const std::vector<Event> events = journal->Replay(&replay_error);
  if (!replay_error.empty()) {
    if (error)
      *error = "risk recovery journal replay failed: " + replay_error;
    return false;
  }
  if (have_snapshot &&
      !VerifyRiskCheckpointIdentity(snapshot, events, expected_account, error))
    return false;
  DailyRiskState recovered;
  recovered.account_id = snapshot.account_id;
  recovered.policy_version = snapshot.policy_version;
  recovered.journal_sequence = snapshot.journal_sequence;
  int64_t starting = 0;
  int64_t current = 0;
  int64_t peak = 0;
  int64_t low = 0;
  if (have_snapshot) {
    starting = snapshot.starting_equity_paise;
    current = snapshot.current_equity_paise;
    peak = snapshot.peak_equity_paise;
    low = snapshot.low_equity_paise;
    recovered.realized_pnl = Money::FromPaise(snapshot.realized_pnl_paise);
    recovered.unrealized_pnl = Money::FromPaise(snapshot.unrealized_pnl_paise);
    recovered.halted = snapshot.halted;
    recovered.halt_reason = snapshot.halt_reason;
    recovered.date = snapshot.session_id;
  }
  bool applied_risk_event = false;
  for (const Event& event : events) {
    if (event.type != EventType::kRiskDecision ||
        event.sequence <= recovered.journal_sequence)
      continue;
    Json payload;
    if (!Json::Parse(event.payload, &payload, error))
      return false;
    const Json* action = payload.Find("action");
    if (action == nullptr) {
      if (error)
        *error = "risk event missing action";
      return false;
    }
    const std::string name = action->as_string();
    int64_t realized_paise = 0;
    int64_t unrealized_paise = 0;
    const Json* realized_value = payload.Find("realized_pnl_paise");
    const Json* unrealized_value = payload.Find("unrealized_pnl_paise");
    if (realized_value == nullptr || unrealized_value == nullptr ||
        !realized_value->as_integer(&realized_paise) ||
        !unrealized_value->as_integer(&unrealized_paise)) {
      if (error)
        *error =
            "risk event lacks exact realized/unrealized P&L; accounting "
            "rebuild required";
      return false;
    }
    recovered.realized_pnl = Money::FromPaise(realized_paise);
    recovered.unrealized_pnl = Money::FromPaise(unrealized_paise);
    auto paise = [&payload](const char* key, int64_t fallback) {
      const Json* value = payload.Find(key);
      return value == nullptr ? fallback : value->as_int(fallback);
    };
    if (name == "RISK_SESSION_INITIALIZED") {
      recovered.date = payload.Find("session_id") == nullptr
                           ? ""
                           : payload.Find("session_id")->as_string();
      recovered.policy_version =
          payload.Find("policy_version") == nullptr
              ? recovered.policy_version
              : payload.Find("policy_version")->as_string();
      starting = paise("starting_equity_paise", starting);
      current = paise("current_equity_paise", current);
      peak = paise("peak_equity_paise", peak);
      low = paise("low_equity_paise", low);
      recovered.halted = false;
      recovered.halt_reason.clear();
    } else if (name == "EQUITY_MARKED" || name == "DAILY_LIMIT_APPROACHED") {
      current = paise("current_equity_paise", current);
      peak = paise("peak_equity_paise", peak);
      low = paise("low_equity_paise", low);
    } else if (name == "KILL_SWITCH_ACTIVATED") {
      current = paise("current_equity_paise", current);
      low = paise("low_equity_paise", low);
      recovered.halted = true;
      const Json* reason = payload.Find("halt_reason");
      recovered.halt_reason =
          reason == nullptr ? "daily loss limit" : reason->as_string();
    } else {
      if (error)
        *error = "unknown risk event in journal";
      return false;
    }
    recovered.journal_sequence = event.sequence;
    applied_risk_event = true;
  }
  const bool has_risk_history = have_snapshot || applied_risk_event;
  recovered.starting_equity = Money::FromPaise(starting);
  recovered.current_equity = Money::FromPaise(current);
  recovered.peak_equity = Money::FromPaise(peak);
  recovered.low_equity = Money::FromPaise(low);
  recovered.realized_pnl = recovered.realized_pnl.valid()
                               ? recovered.realized_pnl
                               : Money::FromPaise(0);
  recovered.unrealized_pnl = recovered.unrealized_pnl.valid()
                                 ? recovered.unrealized_pnl
                                 : Money::FromPaise(0);
  if (!recovered.starting_equity.valid() ||
      (has_risk_history && starting <= 0) ||
      !recovered.current_equity.valid() || !recovered.peak_equity.valid() ||
      !recovered.low_equity.valid() ||
      recovered.low_equity > recovered.current_equity ||
      recovered.peak_equity < recovered.current_equity ||
      !recovered.realized_pnl.valid() || !recovered.unrealized_pnl.valid()) {
    if (error)
      *error = "reconstructed risk state is inconsistent";
    return false;
  }
  recovered.recovery_verified = true;
  *state = recovered;
  if (error)
    error->clear();
  return true;
}

Portfolio::Transaction::Transaction(Portfolio* owner)
    : owner_(owner),
      prior_ledger_(owner->ledger_),
      prior_positions_(owner->positions_) {
}

Portfolio::Transaction::~Transaction() {
  try {
    if (!committed_ && owner_ != nullptr) {
      owner_->ledger_ = prior_ledger_;
      owner_->positions_ = prior_positions_;
    }
  } catch (...) {
    std::abort();
  }
}

bool Portfolio::Transaction::Commit(std::string* error) {
  if (!owner_->ValidateInvariants(error))
    return false;
  owner_->UpdatePeakEquity();
  committed_ = true;
  return true;
}

bool Portfolio::ValidateInvariants(std::string* error) const {
  auto bad = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  if (!ledger_.initial_capital.valid() || !ledger_.cash.valid() ||
      !ledger_.invested.valid() || !ledger_.realized_pnl.valid() ||
      !ledger_.unrealized_pnl.valid() || !ledger_.brokerage.valid() ||
      !ledger_.statutory.valid() || !ledger_.slippage.valid() ||
      !ledger_.operating.valid() || !ledger_.estimated_tax.valid() ||
      !ledger_.peak_equity.valid() || !ledger_.external_flows.valid())
    return bad("portfolio ledger contains an invalid monetary value");
  int64_t cash = 0;
  int64_t invested = 0;
  int64_t unrealized = 0;
  int64_t peak = 0;
  if (!ledger_.cash.TryPaise(&cash) || cash < 0)
    return bad("portfolio cash is negative or unavailable");
  if (!ledger_.invested.TryPaise(&invested) || invested < 0)
    return bad("cost basis is negative or unavailable");
  if (!ledger_.unrealized_pnl.TryPaise(&unrealized))
    return bad("unrealized P&L is unavailable");
  if (!ledger_.peak_equity.TryPaise(&peak) || peak <= 0)
    return bad("peak equity must be positive");
  if (ledger_.trade_count < 0)
    return bad("trade count is negative");
  int64_t expected_unrealized = 0;
  for (const auto& [symbol, position] : positions_) {
    (void)symbol;
    if (position.quantity <= 0)
      return bad("position quantity must be positive");
    int64_t last = 0;
    int64_t average = 0;
    int64_t contribution = 0;
    if (!position.last_price.TryPaise(&last) || last <= 0 ||
        !position.avg_price.TryPaise(&average) || average <= 0 ||
        !money_detail::CheckedSubtract(last, average, &contribution) ||
        !money_detail::CheckedMultiply(contribution,
                                       static_cast<int64_t>(position.quantity),
                                       &contribution) ||
        !money_detail::CheckedAdd(
            expected_unrealized, contribution, &expected_unrealized))
      return bad("position valuation overflow or invalid price");
  }
  if (expected_unrealized != unrealized)
    return bad("unrealized P&L does not reconcile to open positions");
  if (!equity().valid() || !market_value().valid() || !drawdown().valid())
    return bad("equity, market value or drawdown is invalid");
  return true;
}

Portfolio::Portfolio() : Portfolio(Money::FromRupees(0.0)) {
}

Portfolio::Portfolio(Money initial_capital) {
  ledger_.initial_capital = initial_capital;
  ledger_.cash = initial_capital;
  ledger_.invested = Money::FromPaise(0);
  ledger_.realized_pnl = Money::FromPaise(0);
  ledger_.unrealized_pnl = Money::FromPaise(0);
  ledger_.brokerage = Money::FromPaise(0);
  ledger_.statutory = Money::FromPaise(0);
  ledger_.slippage = Money::FromPaise(0);
  ledger_.operating = Money::FromPaise(0);
  ledger_.estimated_tax = Money::FromPaise(0);
  ledger_.peak_equity = initial_capital;
  ledger_.external_flows = Money::FromPaise(0);
  int64_t opening = 0;
  if (initial_capital.TryPaise(&opening))
    audit_.push_back("INITIAL_CAPITAL " + std::to_string(opening));
}

void Portfolio::UpdatePeakEquity() {
  const Money current = equity();
  if (current.valid() && current > ledger_.peak_equity)
    ledger_.peak_equity = current;
}

bool Portfolio::RecomputeUnrealized() {
  int64_t unrealized = 0;
  for (const auto& [symbol, position] : positions_) {
    (void)symbol;
    int64_t last = 0;
    int64_t average = 0;
    int64_t difference = 0;
    int64_t contribution = 0;
    if (!position.last_price.TryPaise(&last) ||
        !position.avg_price.TryPaise(&average) ||
        !money_detail::CheckedSubtract(last, average, &difference) ||
        !money_detail::CheckedMultiply(difference,
                                       static_cast<int64_t>(position.quantity),
                                       &contribution) ||
        !money_detail::CheckedAdd(unrealized, contribution, &unrealized))
      return false;
  }
  ledger_.unrealized_pnl = Money::FromPaise(unrealized);
  return true;
}

Money Portfolio::market_value() const {
  return ledger_.invested + ledger_.unrealized_pnl;
}

bool Portfolio::Buy(const std::string& symbol,
                    int quantity,
                    Money price,
                    const CostBreakdown& costs,
                    std::string* error,
                    const std::string& audit_tag) {
  auto fail = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  if (quantity <= 0 || symbol.empty())
    return fail("invalid buy quantity or symbol");
  int64_t price_paise = 0;
  if (!PositivePaise(price, &price_paise))
    return fail("invalid buy price");
  if (!costs.usable())
    return fail("invalid or unrecognised cost calculation");

  int64_t notional_paise = 0;
  int64_t required_paise = 0;
  int64_t next_quantity = 0;
  if (!money_detail::CheckedMultiply(
          price_paise, static_cast<int64_t>(quantity), &notional_paise))
    return fail("buy notional overflow");
  int64_t cost_paise = 0;
  if (!costs.total.TryPaise(&cost_paise) ||
      !money_detail::CheckedAdd(notional_paise, cost_paise, &required_paise))
    return fail("buy requirement overflow");
  const Money notional = Money::FromPaise(notional_paise);
  const Money required = Money::FromPaise(required_paise);
  if (!(required <= ledger_.cash))
    return fail("insufficient cash: required exceeds available");

  const auto it = positions_.find(symbol);
  if (it != positions_.end() &&
      (!money_detail::CheckedAdd(static_cast<int64_t>(it->second.quantity),
                                 static_cast<int64_t>(quantity),
                                 &next_quantity) ||
       next_quantity > std::numeric_limits<int>::max()))
    return fail("position quantity overflow");

  Transaction transaction(this);
  Money cash = Money::Invalid();
  Money invested = Money::Invalid();
  Money realized = Money::Invalid();
  Money brokerage = Money::Invalid();
  Money statutory = Money::Invalid();
  Money slippage = Money::Invalid();
  if (!CheckedMoneySubtract(ledger_.cash, required, &cash) ||
      !CheckedMoneyAdd(ledger_.invested, notional, &invested) ||
      !CheckedMoneySubtract(ledger_.realized_pnl, costs.total, &realized) ||
      !CheckedMoneyAdd(ledger_.brokerage, costs.brokerage, &brokerage) ||
      !CheckedMoneyAdd(ledger_.statutory,
                       costs.stt + costs.exchange_fee + costs.gst + costs.sebi +
                           costs.stamp + costs.dp,
                       &statutory) ||
      !CheckedMoneyAdd(ledger_.slippage, costs.slippage, &slippage))
    return fail("buy ledger arithmetic overflow");

  if (it == positions_.end()) {
    Position position;
    position.symbol = symbol;
    position.quantity = quantity;
    position.avg_price = price;
    position.last_price = price;
    positions_[symbol] = position;
  } else {
    int64_t left = 0;
    int64_t right = 0;
    int64_t weighted = 0;
    int64_t average = 0;
    if (!it->second.avg_price.TryPaise(&average) ||
        !money_detail::CheckedMultiply(
            average, static_cast<int64_t>(it->second.quantity), &left) ||
        !money_detail::CheckedMultiply(
            price_paise, static_cast<int64_t>(quantity), &right) ||
        !money_detail::CheckedAdd(left, right, &weighted))
      return fail("weighted cost overflow");
    it->second.avg_price = Money::FromPaise(weighted / next_quantity);
    it->second.quantity = static_cast<int>(next_quantity);
    it->second.last_price = price;
  }
  ledger_.cash = cash;
  ledger_.invested = invested;
  ledger_.realized_pnl = realized;
  ledger_.brokerage = brokerage;
  ledger_.statutory = statutory;
  ledger_.slippage = slippage;
  ++ledger_.trade_count;
  if (!RecomputeUnrealized())
    return fail("buy position-state overflow");
  if (!transaction.Commit(error))
    return false;
  audit_.push_back("BUY " + symbol + " qty=" + std::to_string(quantity) +
                   " price_paise=" + std::to_string(price_paise) +
                   " cost_paise=" + std::to_string(cost_paise));
  if (!audit_tag.empty())
    audit_.push_back("EXEC_TAG " + audit_tag);
  return true;
}

bool Portfolio::Sell(const std::string& symbol,
                     int quantity,
                     Money price,
                     const CostBreakdown& costs,
                     std::string* error,
                     const std::string& audit_tag) {
  auto fail = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  const auto it = positions_.find(symbol);
  if (it == positions_.end() || it->second.quantity < quantity || quantity <= 0)
    return fail("sell quantity exceeds position");
  int64_t price_paise = 0;
  if (!PositivePaise(price, &price_paise))
    return fail("invalid sell price");
  if (!costs.usable())
    return fail("invalid or unrecognised cost calculation");

  int64_t notional_paise = 0;
  int64_t basis_paise = 0;
  int64_t average = 0;
  int64_t cost_paise = 0;
  if (!it->second.avg_price.TryPaise(&average) ||
      !money_detail::CheckedMultiply(
          price_paise, static_cast<int64_t>(quantity), &notional_paise) ||
      !money_detail::CheckedMultiply(
          average, static_cast<int64_t>(quantity), &basis_paise) ||
      !costs.total.TryPaise(&cost_paise))
    return fail("sell notional overflow");
  const Money notional = Money::FromPaise(notional_paise);
  const Money basis = Money::FromPaise(basis_paise);
  Money proceeds = Money::Invalid();
  Money pnl = Money::Invalid();
  if (!CheckedMoneySubtract(notional, costs.total, &proceeds) ||
      !CheckedMoneySubtract(proceeds, basis, &pnl))
    return fail("sell proceeds arithmetic overflow");

  Transaction transaction(this);
  Money cash = Money::Invalid();
  Money invested = Money::Invalid();
  Money realized = Money::Invalid();
  Money brokerage = Money::Invalid();
  Money statutory = Money::Invalid();
  Money slippage = Money::Invalid();
  if (!CheckedMoneyAdd(ledger_.cash, proceeds, &cash) ||
      !CheckedMoneySubtract(ledger_.invested, basis, &invested) ||
      !CheckedMoneyAdd(ledger_.realized_pnl, pnl, &realized) ||
      !CheckedMoneyAdd(ledger_.brokerage, costs.brokerage, &brokerage) ||
      !CheckedMoneyAdd(ledger_.statutory,
                       costs.stt + costs.exchange_fee + costs.gst + costs.sebi +
                           costs.stamp + costs.dp,
                       &statutory) ||
      !CheckedMoneyAdd(ledger_.slippage, costs.slippage, &slippage))
    return fail("sell ledger arithmetic overflow");

  if (quantity == it->second.quantity) {
    positions_.erase(it);
  } else {
    it->second.quantity -= quantity;
    it->second.last_price = price;
  }
  ledger_.cash = cash;
  ledger_.invested = invested;
  ledger_.realized_pnl = realized;
  ledger_.brokerage = brokerage;
  ledger_.statutory = statutory;
  ledger_.slippage = slippage;
  ++ledger_.trade_count;
  if (!RecomputeUnrealized())
    return fail("sell position-state overflow");
  if (!transaction.Commit(error))
    return false;
  audit_.push_back("SELL " + symbol + " qty=" + std::to_string(quantity) +
                   " price_paise=" + std::to_string(price_paise) +
                   " pnl_paise=" + std::to_string(pnl.paise()));
  if (!audit_tag.empty())
    audit_.push_back("EXEC_TAG " + audit_tag);
  return true;
}

bool Portfolio::MarkToMarket(const std::string& symbol,
                             Money price,
                             std::string* error) {
  const auto it = positions_.find(symbol);
  if (it == positions_.end()) {
    if (error)
      *error = "mark-to-market unknown symbol";
    return false;
  }
  int64_t raw = 0;
  if (!PositivePaise(price, &raw)) {
    if (error)
      *error = "mark-to-market price invalid";
    return false;
  }
  Transaction transaction(this);
  it->second.last_price = price;
  if (!RecomputeUnrealized()) {
    if (error)
      *error = "mark-to-market overflow";
    return false;
  }
  return transaction.Commit(error);
}

bool Portfolio::RecordOperatingExpense(Money amount, std::string* error) {
  int64_t raw = 0;
  if (!amount.TryPaise(&raw) || raw < 0) {
    if (error)
      *error = "operating expense must be a valid non-negative amount";
    return false;
  }
  if (!(amount <= ledger_.cash)) {
    if (error)
      *error = "operating expense exceeds available cash";
    return false;
  }
  Transaction transaction(this);
  Money cash = Money::Invalid();
  Money operating = Money::Invalid();
  if (!CheckedMoneySubtract(ledger_.cash, amount, &cash) ||
      !CheckedMoneyAdd(ledger_.operating, amount, &operating)) {
    if (error)
      *error = "operating expense arithmetic overflow";
    return false;
  }
  ledger_.cash = cash;
  ledger_.operating = operating;
  if (!transaction.Commit(error))
    return false;
  audit_.push_back("OPERATING_EXPENSE " + std::to_string(raw));
  return true;
}

bool Portfolio::RecordExternalFlow(Money amount,
                                   const std::string& reason,
                                   std::string* error) {
  int64_t raw = 0;
  if (!amount.TryPaise(&raw) || reason.empty()) {
    if (error)
      *error = "external flow requires a valid amount and reason";
    return false;
  }
  Transaction transaction(this);
  Money cash = Money::Invalid();
  Money flows = Money::Invalid();
  if (!CheckedMoneyAdd(ledger_.cash, amount, &cash) ||
      !CheckedMoneyAdd(ledger_.external_flows, amount, &flows)) {
    if (error)
      *error = "external flow arithmetic overflow";
    return false;
  }
  ledger_.cash = cash;
  ledger_.external_flows = flows;
  if (!transaction.Commit(error))
    return false;
  audit_.push_back("RECONCILIATION_EXCEPTION " + std::to_string(raw) + " " +
                   reason);
  return true;
}

Money Portfolio::equity() const {
  return ledger_.cash + ledger_.invested + ledger_.unrealized_pnl;
}

Money Portfolio::available_cash() const {
  return ledger_.cash;
}

Money Portfolio::drawdown() const {
  const Money current = equity();
  if (!current.valid() || !ledger_.peak_equity.valid())
    return Money::Invalid();
  const Money loss = ledger_.peak_equity - current;
  return loss > Money::FromPaise(0) ? loss : Money::FromPaise(0);
}

double Portfolio::drawdown_fraction() const {
  int64_t peak = 0;
  int64_t loss = 0;
  if (!ledger_.peak_equity.TryPaise(&peak) || peak <= 0 ||
      !drawdown().TryPaise(&loss))
    return std::numeric_limits<double>::quiet_NaN();
  return static_cast<double>(loss) / static_cast<double>(peak);
}

SizingResult SizePosition(const Config& config,
                          const Portfolio& portfolio,
                          const SizingInput& input) {
  SizingResult result;
  result.notional = Money::Invalid();
  auto reject = [&result](const char* reason) {
    result.quantity = 0;
    result.notional = Money::Invalid();
    result.reason = reason;
    return result;
  };

  int64_t price_paise = 0;
  if (!PositivePaise(input.price, &price_paise))
    return reject("invalid price");
  if (!std::isfinite(input.volatility) || input.volatility < 0.0)
    return reject("invalid volatility");
  if (!std::isfinite(input.stop_distance) || input.stop_distance < 0.0)
    return reject("invalid stop distance");
  if (!std::isfinite(input.tick_size) || input.tick_size < 0.0)
    return reject("invalid tick size");
  if (!std::isfinite(input.participation) || input.participation < 0.0 ||
      input.participation > 1.0)
    return reject("invalid participation");
  if (input.available_depth < 0)
    return reject("invalid depth");
  int64_t exposure_paise = 0;
  if (!input.current_exposure.TryPaise(&exposure_paise) || exposure_paise < 0)
    return reject("invalid current exposure");
  if (!std::isfinite(config.risk_per_trade_fraction) ||
      config.risk_per_trade_fraction <= 0.0 ||
      !std::isfinite(config.cash_reserve_fraction) ||
      config.cash_reserve_fraction < 0.0 ||
      !std::isfinite(config.max_gross_exposure_fraction) ||
      config.max_gross_exposure_fraction <= 0.0)
    return reject("invalid risk configuration");
  if (!std::isfinite(config.max_participation_fraction) ||
      config.max_participation_fraction <= 0.0 ||
      !std::isfinite(config.slippage_bps) || config.slippage_bps < 0.0)
    return reject("invalid execution configuration");

  const double price = input.price.rupees();
  if (input.tick_size > 0.0) {
    const double ticks = price / input.tick_size;
    if (!std::isfinite(ticks) || std::abs(ticks - std::round(ticks)) > 1e-6)
      return reject("price violates tick size");
  }

  int64_t equity_paise = 0;
  if (!portfolio.equity().TryPaise(&equity_paise) || equity_paise <= 0)
    return reject("non-positive equity");
  const double drawdown_fraction = portfolio.drawdown_fraction();
  if (!std::isfinite(drawdown_fraction))
    return reject("invalid drawdown");
  const double drawdown_scale = std::max(
      0.0,
      1.0 - drawdown_fraction / std::max(config.max_drawdown_fraction, 0.0001));
  if (!std::isfinite(drawdown_scale) || drawdown_scale <= 0.0)
    return reject("drawdown limit reached");

  const double risk_budget = static_cast<double>(equity_paise) / 100.0 *
                             config.risk_per_trade_fraction * drawdown_scale;
  const double stop_fraction = input.stop_distance > 0.0
                                   ? input.stop_distance
                                   : std::max(input.volatility, 0.005) * 2.0;
  const double risk_per_share = price * stop_fraction;
  if (!std::isfinite(risk_budget) || !std::isfinite(risk_per_share) ||
      risk_budget <= 0.0 || risk_per_share <= 0.0)
    return reject("invalid risk budget or stop distance");

  const Money reserve = Money::FromRupees(static_cast<double>(equity_paise) /
                                          100.0 * config.cash_reserve_fraction);
  Money spendable = Money::Invalid();
  if (!reserve.valid() ||
      !CheckedMoneySubtract(portfolio.available_cash(), reserve, &spendable))
    return reject("cash reserve arithmetic overflow");
  int64_t spendable_paise = 0;
  if (!spendable.TryPaise(&spendable_paise) || spendable_paise <= 0)
    return reject("insufficient cash after reserve");

  const Money exposure_cap =
      Money::FromRupees(static_cast<double>(equity_paise) / 100.0 *
                        config.max_gross_exposure_fraction);
  Money headroom = Money::Invalid();
  if (!exposure_cap.valid() ||
      !CheckedMoneySubtract(exposure_cap, input.current_exposure, &headroom))
    return reject("exposure arithmetic overflow");
  int64_t headroom_paise = 0;
  if (!headroom.TryPaise(&headroom_paise) || headroom_paise <= 0)
    return reject("exposure limit reached");

  if (input.available_depth <= 0 && !input.capacity_estimate)
    return reject("execution depth unavailable");
  const double participation = input.participation > 0.0
                                   ? input.participation
                                   : config.max_participation_fraction;
  const double depth_cap =
      input.available_depth > 0
          ? static_cast<double>(input.available_depth) * participation
          : std::numeric_limits<double>::infinity();

  const double raw_quantity = std::min(
      {risk_budget / risk_per_share,
       static_cast<double>(spendable_paise) / static_cast<double>(price_paise),
       static_cast<double>(headroom_paise) / static_cast<double>(price_paise),
       depth_cap});
  if (!std::isfinite(raw_quantity) || raw_quantity < 1.0)
    return reject("minimum one share violates risk/cash/liquidity budget");
  if (raw_quantity > static_cast<double>(std::numeric_limits<int>::max()))
    return reject("quantity conversion overflow");

  int quantity = static_cast<int>(std::floor(raw_quantity));
  Money approved_notional = Money::Invalid();
  while (quantity > 0) {
    int64_t notional_paise = 0;
    if (!money_detail::CheckedMultiply(
            price_paise, static_cast<int64_t>(quantity), &notional_paise))
      return reject("notional overflow");
    const Money notional = Money::FromPaise(notional_paise);
    const CostBreakdown costs =
        EstimateCosts(notional, input.delivery, true, config.slippage_bps);
    if (!costs.usable())
      return reject("invalid cost estimate");
    Money required = Money::Invalid();
    if (!CheckedMoneyAdd(notional, costs.total, &required))
      return reject("cash requirement overflow");
    if (required <= spendable) {
      approved_notional = notional;
      break;
    }
    --quantity;
  }
  if (quantity < 1 || !approved_notional.valid())
    return reject("minimum one share violates risk/cash/liquidity budget");
  result.quantity = quantity;
  result.notional = approved_notional;
  result.reason = "approved: current-equity sizing within all limits";
  return result;
}

namespace {

std::string EnvelopeDigest(const EventEnvelope& event) {
  std::ostringstream canonical;
  auto field = [&canonical](const std::string& value) {
    canonical << value.size() << ':' << value << '|';
  };
  field(event.event_id);
  field(event.partition_key);
  field(std::to_string(event.source_sequence));
  field(std::to_string(event.replay_offset));
  field(std::to_string(event.event_time_ms));
  field(std::to_string(event.receive_time_ms));
  field(std::to_string(static_cast<int>(event.type)));
  field(event.payload);
  return ChecksumHex(canonical.str());
}

}

EventRuntime::EventRuntime(size_t capacity, QueuePolicy policy)
    : capacity_(capacity), policy_(policy) {
}

bool EventRuntime::Submit(const EventEnvelope& event, std::string* error) {
  if (event.event_id.empty() || event.partition_key.empty() ||
      event.payload.empty()) {
    result_.rejected += 1;
    if (error)
      *error = "event identity, partition and payload are required";
    return false;
  }
  const std::string digest = EnvelopeDigest(event);
  for (const EventEnvelope& queued : queue_) {
    if (queued.event_id != event.event_id)
      continue;
    if (EnvelopeDigest(queued) == digest) {
      result_.duplicates += 1;
      return true;
    }
    result_.conflicts += 1;
    result_.quarantined = true;
    if (error)
      *error = "queued event id reused with a different payload";
    return false;
  }
  const auto prior = digests_.find(event.event_id);
  if (prior != digests_.end()) {
    if (prior->second == digest) {
      result_.duplicates += 1;
      return true;
    }
    result_.conflicts += 1;
    result_.quarantined = true;
    if (error)
      *error = "event id reused with a different payload";
    return false;
  }
  const auto committed = sequences_.find(event.partition_key);
  const auto reserved = accepted_.find(event.partition_key);
  const uint64_t committed_high = committed == sequences_.end()
                                      ? static_cast<uint64_t>(0)
                                      : committed->second;
  const uint64_t reserved_high =
      reserved == accepted_.end() ? static_cast<uint64_t>(0) : reserved->second;
  const uint64_t high = std::max(committed_high, reserved_high);
  if (event.source_sequence <= high) {
    result_.out_of_order += 1;
    result_.rejected += 1;
    if (error)
      *error = "source sequence is not ahead of accepted watermark";
    return false;
  }
  if (queue_.size() >= capacity_) {
    result_.rejected += 1;
    if (error)
      *error = policy_ == QueuePolicy::kRetry
                   ? "bounded queue full: caller must retry"
                   : "bounded queue full: event rejected";
    return false;
  }
  queue_.push_back(event);
  accepted_[event.partition_key] = event.source_sequence;
  result_.received += 1;
  return true;
}

bool EventRuntime::Abort(const std::string& event_id) {
  for (auto it = queue_.begin(); it != queue_.end(); ++it) {
    if (it->event_id != event_id)
      continue;
    const std::string partition = it->partition_key;
    queue_.erase(it);
    uint64_t highest = 0;
    const auto committed = sequences_.find(partition);
    if (committed != sequences_.end())
      highest = committed->second;
    for (const EventEnvelope& pending : queue_)
      if (pending.partition_key == partition)
        highest = std::max(highest, pending.source_sequence);
    accepted_[partition] = highest;
    return true;
  }
  return false;
}

bool EventRuntime::ProcessOne(std::string* error) {
  if (queue_.empty()) {
    if (error)
      *error = "event queue empty";
    return false;
  }

  const EventEnvelope event = queue_.front();
  const auto offset = offsets_.find(event.partition_key);
  const uint64_t committed_offset =
      offset == offsets_.end() ? static_cast<uint64_t>(0) : offset->second;
  if (event.replay_offset < committed_offset) {
    result_.offset_failures += 1;
    result_.quarantined = true;
    if (error)
      *error = "replay offset moved backwards; event retained in queue";
    return false;
  }
  const auto current = sequences_.find(event.partition_key);
  if (current != sequences_.end() && event.source_sequence <= current->second) {
    result_.offset_failures += 1;
    if (error)
      *error = "committed sequence watermark would regress";
    return false;
  }
  ++applied_;
  const std::string digest = EnvelopeDigest(event);
  digests_[event.event_id] = digest;
  sequences_[event.partition_key] = event.source_sequence;
  offsets_[event.partition_key] =
      std::max(committed_offset, event.replay_offset);
  result_.committed += 1;
  queue_.pop_front();
  return true;
}

RuntimeResult EventRuntime::Drain(std::string* error) {
  while (!queue_.empty()) {
    if (!ProcessOne(error))
      break;
  }
  return result_;
}

std::shared_ptr<const ExchangeCalendar> ExchangeCalendar::Load(
    const std::string& path,
    const std::string& expected_sha256,
    bool allow_synthetic,
    std::string* error) {
  auto fail = [error](const std::string& reason) {
    if (error != nullptr)
      *error = reason;
    return std::shared_ptr<const ExchangeCalendar>();
  };
  if (expected_sha256.size() != 64 ||
      !std::all_of(expected_sha256.begin(), expected_sha256.end(), [](char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
      }))
    return fail("calendar digest must be canonical lowercase SHA-256");
  const int fd = open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
  if (fd < 0)
    return fail("calendar artifact cannot be opened safely");
  struct stat status{};
  std::string content;
  bool read_ok = fstat(fd, &status) == 0 && S_ISREG(status.st_mode) &&
                 status.st_size >= 0 && status.st_size <= 16LL * 1024 * 1024 &&
                 (status.st_mode & 0022) == 0;
  char buffer[16384];
  while (read_ok) {
    const ssize_t count = read(fd, buffer, sizeof(buffer));
    if (count < 0 && errno == EINTR)
      continue;
    if (count < 0) {
      read_ok = false;
      break;
    }
    if (count == 0)
      break;
    content.append(buffer, static_cast<size_t>(count));
  }
  if (close(fd) != 0)
    read_ok = false;
  if (!read_ok || content.empty())
    return fail("calendar artifact is not a safe bounded regular file");
  if (Sha256Hex(content) != expected_sha256)
    return fail("calendar artifact digest mismatch");
  Json root;
  std::string parse_error;
  if (!Json::Parse(content, &root, &parse_error) ||
      root.type() != Json::Type::kObject)
    return fail("calendar artifact JSON is invalid");
  const std::set<std::string> required = {"schema_version",
                                          "calendar_id",
                                          "exchange",
                                          "segment",
                                          "timezone",
                                          "source_class",
                                          "sessions"};
  if (root.object().size() != required.size())
    return fail("calendar artifact envelope has missing or unknown fields");
  for (const std::string& key : required) {
    if (root.Find(key) == nullptr)
      return fail("calendar artifact envelope has missing or unknown fields");
  }
  auto text = [&root](const char* key) {
    const Json* value = root.Find(key);
    return value != nullptr && value->type() == Json::Type::kString
               ? value->as_string()
               : std::string();
  };
  const std::string schema = text("schema_version");
  const std::string calendar_id = text("calendar_id");
  const std::string source_class = text("source_class");
  if (schema != "exchange-calendar-v1" || calendar_id.empty() ||
      text("exchange") != "NSE" || text("segment") != "NSE_EQ" ||
      text("timezone") != "Asia/Kolkata" ||
      (source_class != "SYNTHETIC_TEST" && source_class != "EXCHANGE_CAPTURE"))
    return fail("calendar artifact identity or timezone is unsupported");
  const bool synthetic = source_class == "SYNTHETIC_TEST";
  if (synthetic && !allow_synthetic)
    return fail("synthetic calendar requires isolated test admission");
  const Json* sessions = root.Find("sessions");
  if (sessions->type() != Json::Type::kArray || sessions->array().empty())
    return fail("calendar sessions are missing");
  auto calendar = std::shared_ptr<ExchangeCalendar>(new ExchangeCalendar());
  calendar->calendar_id_ = calendar_id;
  calendar->source_sha256_ = expected_sha256;
  calendar->synthetic_ = synthetic;
  std::string previous_date;
  int64_t previous_close = -1;
  for (const Json& value : sessions->array()) {
    if (value.type() != Json::Type::kObject || value.object().size() != 5)
      return fail("calendar session schema is invalid");
    const std::set<std::string> fields = {
        "session_id", "market_date", "open_ms", "close_ms", "status"};
    for (const std::string& key : fields) {
      if (value.Find(key) == nullptr)
        return fail("calendar session schema is invalid");
    }
    const Json* date = value.Find("market_date");
    const Json* id = value.Find("session_id");
    const Json* open = value.Find("open_ms");
    const Json* close = value.Find("close_ms");
    const Json* session_status = value.Find("status");
    ExchangeSession session;
    int64_t open_ms = 0;
    int64_t close_ms = 0;
    if (date->type() != Json::Type::kString ||
        id->type() != Json::Type::kString ||
        session_status->type() != Json::Type::kString ||
        !open->as_integer(&open_ms) || !close->as_integer(&close_ms))
      return fail("calendar session field types are invalid");
    session.calendar_id = calendar_id;
    session.market_date = date->as_string();
    session.session_id = id->as_string();
    session.open_ms = open_ms;
    session.close_ms = close_ms;
    session.status = session_status->as_string();
    if (!IsCanonicalExchangeDate(session.market_date) ||
        session.session_id !=
            "NSE_EQ|" + session.market_date + "|NORMAL_OPEN" ||
        session.status != "NORMAL_OPEN" || open_ms <= 0 ||
        close_ms <= open_ms || session.market_date <= previous_date ||
        open_ms <= previous_close)
      return fail(
          "calendar sessions are noncanonical, duplicated or overlapping");
    previous_date = session.market_date;
    previous_close = close_ms;
    calendar->sessions_.push_back(std::move(session));
  }
  if (error != nullptr)
    error->clear();
  return calendar;
}

bool ExchangeCalendar::SessionAt(int64_t now_ms,
                                 ExchangeSession* session,
                                 std::string* error) const {
  if (session == nullptr || now_ms <= 0) {
    if (error != nullptr)
      *error = "invalid session timestamp or output";
    return false;
  }

  const time_t shifted = static_cast<time_t>((now_ms + 19800000) / 1000);
  std::tm local{};
  gmtime_r(&shifted, &local);
  std::ostringstream date;
  date << std::put_time(&local, "%Y-%m-%d");
  const std::string market_date = date.str();
  const auto found = std::find_if(sessions_.begin(),
                                  sessions_.end(),
                                  [&](const ExchangeSession& candidate) {
                                    return candidate.market_date == market_date;
                                  });
  if (found == sessions_.end()) {
    if (error != nullptr)
      *error = "no verified session covers " + market_date;
    return false;
  }
  *session = *found;
  if (error != nullptr)
    error->clear();
  return true;
}

bool ExchangeCalendar::CoversMarketDate(const std::string& market_date) const {
  return std::any_of(
      sessions_.begin(), sessions_.end(), [&](const ExchangeSession& session) {
        return session.market_date == market_date;
      });
}

bool ExchangeCalendar::CoversMarketDateRange(const std::string& from_date,
                                             const std::string& to_date) const {
  return !sessions_.empty() && IsCanonicalExchangeDate(from_date) &&
         IsCanonicalExchangeDate(to_date) && from_date <= to_date &&
         sessions_.front().market_date <= from_date &&
         to_date <= sessions_.back().market_date;
}

std::vector<std::string> ExchangeCalendar::ExpectedMarketDates(
    const std::string& from_date, const std::string& to_date) const {
  std::vector<std::string> expected;
  if (!CoversMarketDateRange(from_date, to_date))
    return expected;
  const auto first = std::lower_bound(
      sessions_.begin(),
      sessions_.end(),
      from_date,
      [](const ExchangeSession& session, const std::string& date) {
        return session.market_date < date;
      });
  for (auto session = first;
       session != sessions_.end() && session->market_date <= to_date;
       ++session) {
    if (session->status == "NORMAL_OPEN")
      expected.push_back(session->market_date);
  }
  return expected;
}

void RiskEngine::InitializeAuthority() {
  exchange_calendar_ = config_.exchange_calendar;
  if (exchange_calendar_ == nullptr &&
      !config_.exchange_calendar_path.empty()) {
    exchange_calendar_ =
        ExchangeCalendar::Load(config_.exchange_calendar_path,
                               config_.exchange_calendar_sha256,
                               config_.allow_synthetic_exchange_calendar,
                               &exchange_calendar_error_);
  }
  if (journal_ == nullptr) {
    state_->recovery_verified = true;
    return;
  }
  if (state_->recovery_verified)
    return;
  std::string replay_error;
  const std::vector<Event> events = journal_->Replay(&replay_error);
  if (replay_error.empty() && events.empty() && state_->journal_sequence == 0 &&
      state_->date.empty()) {
    state_->recovery_verified = true;
    return;
  }
  state_->recovery_verified = false;
  state_->halted = true;
  state_->halt_reason = kRiskRecoveryRequired;
}

RiskEngine::RiskEngine(Config config)
    : config_(std::move(config)), state_(std::make_shared<DailyRiskState>()) {
  InitializeAuthority();
}

RiskEngine::RiskEngine(Config config, std::shared_ptr<DailyRiskState> state)
    : config_(std::move(config)), state_(std::move(state)) {
  InitializeAuthority();
}

RiskEngine::RiskEngine(Config config,
                       std::shared_ptr<DailyRiskState> state,
                       Journal* journal)
    : config_(std::move(config)), state_(std::move(state)), journal_(journal) {
  InitializeAuthority();
}

RiskDecision RiskEngine::Evaluate(const Signal& signal,
                                  const Quote& quote,
                                  const Portfolio& portfolio,
                                  int64_t now_ms,
                                  OrderSide side) {
  std::lock_guard<std::recursive_mutex> guard(*authority_lock_);
  RiskDecision decision;
  decision.notional = Money::FromRupees(0.0);
  auto reject = [&decision](const std::string& reason) {
    decision.approved = false;
    decision.quantity = 0;
    decision.reason = reason;
    return decision;
  };
  if (!state_->recovery_verified ||
      (state_->halted && state_->halt_reason == kRiskRecoveryRequired))
    return reject(kRiskRecoveryRequired);
  if (exchange_calendar_ == nullptr) {
    return reject(exchange_calendar_error_.empty()
                      ? "verified exchange calendar unavailable"
                      : "verified exchange calendar unavailable: " +
                            exchange_calendar_error_);
  }

  if (signal.symbol.empty() || quote.symbol != signal.symbol ||
      signal.permanent_id.empty() || quote.permanent_id.empty() ||
      signal.permanent_id != quote.permanent_id || signal.venue.empty() ||
      quote.venue.empty() || signal.venue != quote.venue ||
      signal.listing_id.empty() || quote.listing_id.empty() ||
      signal.listing_id != quote.listing_id)
    return reject("signal and quote identity do not match");

  if (signal.canonical_instrument_id.empty() ||
      quote.canonical_instrument_id.empty() ||
      signal.canonical_instrument_id != quote.canonical_instrument_id)
    return reject("canonical instrument identity unknown or does not match");
  std::string source_error;
  if (!SourceAdmissible(quote, &source_error))
    return reject(source_error);
  ExchangeSession exchange_session;
  std::string session_error;
  if (!exchange_calendar_->SessionAt(now_ms, &exchange_session, &session_error))
    return reject("exchange session unavailable: " + session_error);
  const std::string& session = exchange_session.session_id;
  const Money equity = portfolio.equity();
  if (!equity.valid()) {
    state_->halted = true;
    state_->halt_reason = "invalid portfolio equity";
    return reject(state_->halt_reason);
  }

  DailyRiskState candidate = *state_;
  auto persist = [&](const char* action) {
    if (journal_ != nullptr) {
      std::string risk_error;
      if (!AppendRiskEvent(journal_, action, &candidate, now_ms, &risk_error)) {
        state_->recovery_verified = false;
        state_->halted = true;
        state_->halt_reason = kRiskRecoveryRequired;
        decision.reason =
            std::string("risk event persistence failed: ") + risk_error;
        return false;
      }
    }
    *state_ = candidate;
    return true;
  };
  if (candidate.date != session) {
    candidate.date = session;
    candidate.starting_equity = equity;
    candidate.current_equity = equity;
    candidate.peak_equity = equity;
    candidate.low_equity = equity;
    candidate.realized_pnl = portfolio.ledger().realized_pnl;
    candidate.unrealized_pnl = portfolio.ledger().unrealized_pnl;
    candidate.halted = false;
    candidate.halt_reason.clear();
    if (!persist("RISK_SESSION_INITIALIZED")) {
      decision.approved = false;
      decision.quantity = 0;
      return decision;
    }
  } else {
    bool changed = false;
    if (equity != candidate.current_equity) {
      candidate.current_equity = equity;
      changed = true;
    }
    if (equity > candidate.peak_equity) {
      candidate.peak_equity = equity;
      changed = true;
    }
    if (equity < candidate.low_equity) {
      candidate.low_equity = equity;
      changed = true;
    }
    if (candidate.realized_pnl != portfolio.ledger().realized_pnl) {
      candidate.realized_pnl = portfolio.ledger().realized_pnl;
      changed = true;
    }
    if (candidate.unrealized_pnl != portfolio.ledger().unrealized_pnl) {
      candidate.unrealized_pnl = portfolio.ledger().unrealized_pnl;
      changed = true;
    }
    if (changed && !persist("EQUITY_MARKED")) {
      decision.approved = false;
      decision.quantity = 0;
      return decision;
    }
    if (!changed)
      *state_ = candidate;
  }
  if (candidate.halted)
    return reject("daily kill switch active: " + candidate.halt_reason);
  int64_t start = 0;
  int64_t low = 0;
  if (!candidate.starting_equity.TryPaise(&start) ||
      !candidate.low_equity.TryPaise(&low) || start <= 0)
    return reject("invalid risk baseline");
  const double loss_fraction =
      static_cast<double>(start - low) / static_cast<double>(start);
  if (loss_fraction >= config_.max_daily_loss_fraction) {
    candidate.halted = true;
    candidate.halt_reason = "daily loss limit reached";
    if (!persist("KILL_SWITCH_ACTIVATED")) {
      decision.approved = false;
      decision.quantity = 0;
      return decision;
    }
    return reject("daily loss limit reached");
  }

  if (!signal.tradable)
    return reject("signal rejected upstream: " + signal.rejection_reason);
  if (config_.live_trading_enabled && config_.mode != Mode::kLive) {
    return reject("fail-closed: live flag inconsistent with execution mode");
  }
  if (ProviderFreshnessUnknown(quote)) {
    return reject("provider freshness unknown");
  }
  if (IsStaleProviderUpdate(quote, now_ms, config_.stale_quote_seconds)) {
    return reject("stale market data");
  }
  if (SpreadBps(quote) > config_.max_spread_bps) {
    return reject("spread exceeds limit");
  }
  if (portfolio.open_position_count() >= config_.max_open_positions) {
    return reject("maximum open positions reached");
  }
  if (portfolio.drawdown_fraction() >= config_.max_drawdown_fraction) {
    return reject("maximum drawdown reached");
  }

  SizingInput sizing;
  sizing.side = side;
  sizing.price = Money::FromRupees(quote.ask);
  sizing.volatility = signal.features.vol20;
  sizing.stop_distance = config_.stop_loss_fraction;
  sizing.delivery = config_.execution_delivery;
  sizing.available_depth =
      side == OrderSide::kBuy ? quote.ask_qty : quote.bid_qty;
  sizing.current_exposure = portfolio.market_value();
  if (sizing.available_depth <= 0)
    return reject("missing executable ask depth");
  const SizingResult sized = SizePosition(config_, portfolio, sizing);
  if (sized.quantity < 1)
    return reject(sized.reason);

  decision.approved = true;
  decision.quantity = sized.quantity;
  decision.notional = sized.notional;
  decision.reason = sized.reason;
  return decision;
}

namespace {
constexpr const char* kAuthorizationSalt =
    "QUANT-RISK-AUTH-V2-2026-11-26-CAPABILITY-9f2c71ad";

}

std::string RiskAuthorization::ComputeSignature() const {
  std::string canonical;
  auto add = [&canonical](const std::string& field) {
    canonical += field;
    canonical.push_back('\n');
  };
  add("QUANT-RISK-AUTHORIZATION-V2");
  add(kAuthorizationSalt);
  add(order_id_);
  add(account_id_);
  add(instrument_id_);
  add(canonical_instrument_id_);
  add(venue_);
  add(listing_id_);
  add(std::to_string(static_cast<int>(market_data_source_)));
  add(std::to_string(market_data_version_));
  add(market_data_capture_sha256_);
  add(market_data_entitlement_ref_);
  add(std::to_string(market_data_observed_at_ms_));
  add(symbol_);
  add(side_ == OrderSide::kBuy ? "BUY" : "SELL");
  add(std::to_string(quantity_));
  add(std::to_string(limit_price_paise_));
  add(std::to_string(max_notional_paise_));
  add(policy_version_);
  add(std::to_string(state_revision_));
  add(std::to_string(expiry_ms_));
  return Sha256Hex(canonical);
}

bool RiskAuthorization::Verify(const OrderIntent& order,
                               const Config& config,
                               int64_t now_ms,
                               std::string* error) const {
  auto fail = [error](const char* reason) {
    if (error)
      *error = reason;
    return false;
  };
  if (!valid_ || signature_.empty())
    return fail("risk authorization is not valid");
  if (order.id != order_id_ || order.symbol != symbol_ || order.side != side_ ||
      order.quantity != quantity_ ||
      order.limit_price.paise() != limit_price_paise_ ||
      order.instrument_key != instrument_id_ || order.venue != venue_ ||
      order.listing_id != listing_id_)
    return fail("risk authorization is not bound to this order");
  if (config.account_id != account_id_)
    return fail("risk authorization account mismatch");
  if (now_ms > expiry_ms_ || now_ms <= 0)
    return fail("risk authorization expired or has invalid time");
  int64_t expected = 0;
  if (!money_detail::CheckedMultiply(
          limit_price_paise_, static_cast<int64_t>(quantity_), &expected) ||
      expected > max_notional_paise_)
    return fail("risk authorization notional does not cover the order");
  if (ComputeSignature() != signature_)
    return fail("risk authorization signature mismatch");
  return true;
}

bool RiskAuthorization::VerifyMarketDataSnapshot(const Quote& quote,
                                                 std::string* error) const {
  auto fail = [error](const std::string& reason) {
    if (error)
      *error = reason;
    return false;
  };
  if (!valid_)
    return fail("risk authorization is not valid");
  std::string source_error;
  if (!SourceAdmissible(quote, &source_error))
    return fail(source_error);
  if (const char* authorized_reason =
          InadmissibleProviderReason(market_data_source_))
    return fail(authorized_reason);
  if (quote.symbol != symbol_ || quote.permanent_id != instrument_id_ ||
      quote.canonical_instrument_id != canonical_instrument_id_ ||
      quote.venue != venue_ || quote.listing_id != listing_id_ ||
      quote.source != market_data_source_ ||
      quote.sequence != market_data_version_ ||
      quote.provenance_capture_sha256 != market_data_capture_sha256_ ||
      quote.provenance_entitlement_ref != market_data_entitlement_ref_ ||
      quote.provenance_observed_at_ms != market_data_observed_at_ms_)
    return fail("market snapshot does not match authorized data version");
  return true;
}

bool RiskAuthorization::VerifyRiskState(const DailyRiskState& state,
                                        int64_t now_ms,
                                        std::string* error) const {
  auto fail = [error](const char* reason) {
    if (error)
      *error = reason;
    return false;
  };
  if (!valid_)
    return fail("risk authorization is not valid");
  if (now_ms > expiry_ms_ || now_ms <= 0)
    return fail("risk authorization expired or has invalid time");
  if (state.halted)
    return fail("risk kill switch active: authorization revoked");
  if (state.policy_version != policy_version_)
    return fail("risk policy changed: authorization revoked");
  if (state.journal_sequence != state_revision_)
    return fail("risk state revision changed: authorization revoked");
  return true;
}

RiskAuthorization RiskEngine::Authorize(const Signal& signal,
                                        const Quote& quote,
                                        const Portfolio& portfolio,
                                        const OrderIntent& order,
                                        int64_t now_ms) {
  RiskAuthorization auth;
  std::lock_guard<std::recursive_mutex> guard(*authority_lock_);
  if (signal.symbol.empty() || quote.symbol.empty() || order.symbol.empty() ||
      signal.symbol != quote.symbol || signal.symbol != order.symbol ||
      signal.permanent_id.empty() || quote.permanent_id.empty() ||
      order.instrument_key.empty() ||
      signal.permanent_id != quote.permanent_id ||
      signal.permanent_id != order.instrument_key ||
      signal.canonical_instrument_id.empty() ||
      quote.canonical_instrument_id.empty() ||
      signal.canonical_instrument_id != quote.canonical_instrument_id ||
      signal.venue.empty() || quote.venue.empty() || order.venue.empty() ||
      signal.venue != quote.venue || signal.venue != order.venue ||
      signal.listing_id.empty() || quote.listing_id.empty() ||
      order.listing_id.empty() || signal.listing_id != quote.listing_id ||
      signal.listing_id != order.listing_id)
    return auth;
  const RiskDecision decision =
      Evaluate(signal, quote, portfolio, now_ms, order.side);
  if (!decision.approved || decision.quantity < order.quantity ||
      !decision.notional.valid())
    return auth;
  auth.order_id_ = order.id;
  auth.account_id_ = config_.account_id;
  auth.instrument_id_ = order.instrument_key;
  auth.canonical_instrument_id_ = signal.canonical_instrument_id;
  auth.venue_ = order.venue;
  auth.listing_id_ = order.listing_id;
  auth.market_data_source_ = quote.source;
  auth.market_data_version_ = quote.sequence;
  auth.market_data_capture_sha256_ = quote.provenance_capture_sha256;
  auth.market_data_entitlement_ref_ = quote.provenance_entitlement_ref;
  auth.market_data_observed_at_ms_ = quote.provenance_observed_at_ms;
  auth.symbol_ = order.symbol;
  auth.side_ = order.side;
  auth.quantity_ = order.quantity;
  auth.limit_price_paise_ = order.limit_price.paise();
  int64_t notional = 0;
  if (!decision.notional.TryPaise(&notional) || notional <= 0)
    return auth;
  auth.max_notional_paise_ = notional;
  auth.policy_version_ = state_->policy_version;
  auth.state_revision_ = state_->journal_sequence;
  constexpr int64_t kAuthorizationTtlMs = 5LL * 60 * 1000;
  if (!money_detail::CheckedAdd(now_ms, kAuthorizationTtlMs, &auth.expiry_ms_))
    return auth;
  auth.signature_ = auth.ComputeSignature();
  auth.valid_ = true;
  return auth;
}

FeatureSet ComputeFeatures(const std::vector<Candle>& candles) {
  FeatureSet features;
  if (candles.size() < 21)
    return features;
  auto return_over = [&candles](size_t periods) {
    if (candles.size() <= periods)
      return 0.0;
    const double base = candles[candles.size() - 1 - periods].close;
    return base > 0.0 ? candles.back().close / base - 1.0 : 0.0;
  };
  features.ret5 = return_over(5);
  features.ret20 = return_over(20);
  features.ret60 = return_over(60);
  features.ret120 = return_over(120);

  std::vector<double> returns;
  std::vector<double> volumes;
  for (size_t i = candles.size() - 20; i < candles.size(); ++i) {
    if (i > 0 && candles[i - 1].close > 0.0) {
      returns.push_back(candles[i].close / candles[i - 1].close - 1.0);
    }
    volumes.push_back(candles[i].volume);
  }
  features.vol20 = StdDev(returns);
  const double average_volume = Mean(volumes);
  features.volume_surprise =
      average_volume > 0.0 ? volumes.back() / average_volume - 1.0 : 0.0;

  double sma20 = 0.0;
  double sma60 = 0.0;
  double sma120 = 0.0;
  for (size_t i = candles.size() - 20; i < candles.size(); ++i) {
    sma20 += candles[i].close / 20.0;
  }
  if (candles.size() >= 60) {
    for (size_t i = candles.size() - 60; i < candles.size(); ++i) {
      sma60 += candles[i].close / 60.0;
    }
  }
  if (candles.size() >= 120) {
    for (size_t i = candles.size() - 120; i < candles.size(); ++i) {
      sma120 += candles[i].close / 120.0;
    }
  }
  int bullish = 0;
  int checks = 1;
  if (candles.back().close > sma20)
    ++bullish;
  if (candles.size() >= 60) {
    ++checks;
    if (sma20 > sma60)
      ++bullish;
  }
  if (candles.size() >= 120) {
    ++checks;
    if (sma20 > sma120)
      ++bullish;
  }
  features.trend = static_cast<double>(bullish) / static_cast<double>(checks);

  double highest = candles.back().high;
  double lowest = candles.back().low;
  for (size_t i = candles.size() - 20; i < candles.size(); ++i) {
    highest = std::max(highest, candles[i].high);
    lowest = std::min(lowest, candles[i].low);
  }
  const double range = highest - lowest;
  features.breakout =
      range > 0.0
          ? Clamp(
                (candles.back().close - lowest) / range * 2.0 - 1.0, -1.0, 1.0)
          : 0.0;

  double weighted_typical = 0.0;
  double total_volume = 0.0;
  for (size_t i = candles.size() - 20; i < candles.size(); ++i) {
    const double typical =
        (candles[i].high + candles[i].low + candles[i].close) / 3.0;
    weighted_typical += typical * candles[i].volume;
    total_volume += candles[i].volume;
  }
  const double daily_vwap_proxy =
      total_volume > 0.0 ? weighted_typical / total_volume : 0.0;
  features.vwap_dev = daily_vwap_proxy > 0.0
                          ? candles.back().close / daily_vwap_proxy - 1.0
                          : 0.0;
  features.valid = true;
  return features;
}

double CrossSectionalMomentumScore(const FeatureSet& f) {
  if (!f.valid)
    return 0.0;
  const double vol_adjust = 1.0 / std::max(f.vol20, 0.005);
  const double raw =
      0.15 * f.ret5 + 0.25 * f.ret20 + 0.35 * f.ret60 + 0.25 * f.ret120;
  return Clamp(raw * vol_adjust * 0.05, -1.0, 1.0);
}

double TimeSeriesMomentumScore(const FeatureSet& f) {
  if (!f.valid)
    return 0.0;
  return Clamp((f.trend - 0.5) * 2.0 + f.breakout * 0.3, -1.0, 1.0);
}

double VolumeBreakoutScore(const FeatureSet& f) {
  if (!f.valid)
    return 0.0;
  return Clamp(f.breakout * 0.6 + Clamp(f.volume_surprise, -1.0, 2.0) * 0.2 +
                   Clamp(f.vwap_dev * 20.0, -1.0, 1.0) * 0.2,
               -1.0,
               1.0);
}

double RegimeScore(const std::vector<Candle>& index_candles) {
  if (index_candles.size() < 21)
    return 0.0;
  const FeatureSet f = ComputeFeatures(index_candles);
  const double vol_penalty = Clamp(0.02 / std::max(f.vol20, 0.002), 0.25, 1.5);
  return Clamp((0.6 * f.ret20 / std::max(f.vol20, 0.002) * 0.05 +
                0.4 * (f.trend - 0.5) * 2.0) *
                   vol_penalty,
               -1.0,
               1.0);
}

double EnsembleScore(const FeatureSet& f, double regime) {
  const double momentum = CrossSectionalMomentumScore(f);
  const double breakout = TimeSeriesMomentumScore(f);
  const double volume = VolumeBreakoutScore(f);
  const double residual = momentum - 0.5 * regime;
  const double quality = f.valid ? 1.0 : -1.0;
  const double cost = 0.12;
  const double score = 0.30 * momentum + 0.22 * breakout + 0.18 * volume +
                       0.12 * residual + 0.10 * quality - 0.08 * cost;
  return Clamp(score, -1.0, 1.0);
}

std::vector<double> BootstrapSharpeCI(const std::vector<double>& returns,
                                      uint64_t seed,
                                      size_t draws) {
  if (returns.empty() || draws == 0)
    return {0.0, 0.0, 0.0};
  uint64_t state = seed == 0 ? 0x9e3779b97f4a7c15ULL : seed;
  auto next = [&state]() {
    state ^= state << 13;
    state ^= state >> 7;
    state ^= state << 17;
    return state;
  };
  std::vector<double> sharpes;
  sharpes.reserve(draws);
  for (size_t draw = 0; draw < draws; ++draw) {
    std::vector<double> sample;
    sample.reserve(returns.size());
    for (size_t i = 0; i < returns.size(); ++i) {
      sample.push_back(returns[next() % returns.size()]);
    }
    const double mean = Mean(sample);
    const double sigma = StdDev(sample);
    sharpes.push_back(sigma > 0.0 ? mean / sigma * std::sqrt(252.0) : 0.0);
  }
  std::sort(sharpes.begin(), sharpes.end());
  const size_t low = static_cast<size_t>(0.025 * static_cast<double>(draws));
  const size_t high = static_cast<size_t>(0.975 * static_cast<double>(draws));
  return {sharpes[std::min(low, sharpes.size() - 1)],
          sharpes[sharpes.size() / 2],
          sharpes[std::min(high, sharpes.size() - 1)]};
}

double ConservativeSharpeHaircut(double sharpe,
                                 size_t trials,
                                 size_t observations) {
  if (observations < 3)
    return 0.0;
  const double denominator = std::log(static_cast<double>(observations) + 1.0);
  if (denominator <= 0.0)
    return 0.0;
  const double factor = std::sqrt(std::max(
      0.0, 1.0 - std::log(static_cast<double>(trials) + 1.0) / denominator));
  return sharpe * factor;
}

uint64_t Checksum(std::string_view text) {
  uint64_t hash = 0xcbf29ce484222325ULL;
  for (unsigned char c : text) {
    hash ^= c;
    hash *= 0x100000001b3ULL;
  }
  return hash;
}

namespace {

constexpr int32_t kSupportedSchemaVersion = 1;
constexpr size_t kMaxEventPayloadBytes = 1U << 20;

bool ValidateEventFields(const Event& event, std::string* error) {
  auto reject = [error](const char* message) {
    if (error)
      *error = message;
    return false;
  };
  const auto type = static_cast<int32_t>(event.type);
  if (type < 0 || type > static_cast<int32_t>(EventType::kHeartbeat))
    return reject("invalid event type");
  if (event.schema_version != kSupportedSchemaVersion)
    return reject("unsupported schema version");
  if (event.id.empty())
    return reject("empty event id");
  if (event.id.find_first_of("|\r\n") != std::string::npos)
    return reject("unescaped delimiter in event id");
  if (event.timestamp_ms <= 0)
    return reject("invalid event timestamp");
  if (event.payload.size() > kMaxEventPayloadBytes)
    return reject("event payload exceeds limit");
  if (event.payload.find('\r') != std::string::npos ||
      event.payload.find('\n') != std::string::npos)
    return reject("event payload contains a record terminator");
  return true;
}

bool DecodeJournalRecord(const std::string& line,
                         uint64_t expected_sequence,
                         Event* event,
                         std::string* error) {
  std::vector<std::string> fields;
  std::stringstream stream(line);
  std::string field;
  while (std::getline(stream, field, '|'))
    fields.push_back(field);
  if (fields.size() != 7) {
    if (error)
      *error = "malformed journal line";
    return false;
  }
  Event decoded;
  int32_t type = 0;
  int32_t schema = 0;
  if (!ParseUnsigned64(fields[0], &decoded.sequence) ||
      !ParseInteger32(fields[2], &type) ||
      !ParseInteger64(fields[3], &decoded.timestamp_ms) ||
      !ParseInteger32(fields[4], &schema)) {
    if (error)
      *error = "non-numeric journal field";
    return false;
  }
  decoded.type = static_cast<EventType>(type);
  decoded.schema_version = schema;
  decoded.id = fields[1];
  if (!HexDecode(fields[5], &decoded.payload) ||
      HexEncode(decoded.payload) != fields[5]) {
    if (error)
      *error = "noncanonical journal payload hex encoding";
    return false;
  }
  decoded.checksum = fields[6];
  if (!ValidateEventFields(decoded, error))
    return false;
  std::ostringstream canonical;
  canonical << decoded.sequence << '|' << decoded.id << '|'
            << static_cast<int>(decoded.type) << '|' << decoded.timestamp_ms
            << '|' << decoded.schema_version << '|' << decoded.payload;
  if (ChecksumHex(canonical.str()) != decoded.checksum) {
    if (error)
      *error = "journal checksum mismatch at sequence " +
               std::to_string(decoded.sequence);
    return false;
  }
  if (decoded.sequence != expected_sequence) {
    if (error)
      *error = "journal sequence gap at " + std::to_string(decoded.sequence);
    return false;
  }
  *event = decoded;
  return true;
}

bool DecodeCommittedJournal(const std::string& content,
                            std::vector<Event>* events,
                            std::string* error) {
  events->clear();
  if (!content.empty() && content.back() != '\n') {
    if (error)
      *error = "incomplete trailing journal record";
    return false;
  }
  std::istringstream stream(content);
  std::string line;
  uint64_t expected = 1;
  while (std::getline(stream, line)) {
    if (line.empty()) {
      if (error)
        *error = "blank journal record";
      events->clear();
      return false;
    }
    Event event;
    if (!DecodeJournalRecord(line, expected, &event, error)) {
      events->clear();
      return false;
    }
    ++expected;
    events->push_back(event);
  }
  if (error)
    error->clear();
  return true;
}

bool AllDigits(const std::string& value) {
  return std::all_of(value.begin(), value.end(), [](unsigned char c) {
    return c >= '0' && c <= '9';
  });
}

bool AllHex(const std::string& value, bool lowercase_only = false) {
  return std::all_of(value.begin(), value.end(), [&](unsigned char c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
           (!lowercase_only && c >= 'A' && c <= 'F');
  });
}

bool ProvablyIncompleteJournalTail(const std::string& tail,
                                   uint64_t expected_sequence,
                                   std::string* error) {
  std::vector<std::string> fields;
  size_t begin = 0;
  while (true) {
    const size_t delimiter = tail.find('|', begin);
    fields.push_back(tail.substr(begin,
                                 delimiter == std::string::npos
                                     ? std::string::npos
                                     : delimiter - begin));
    if (delimiter == std::string::npos)
      break;
    begin = delimiter + 1;
    if (fields.size() > 7)
      break;
  }
  auto reject = [error](const char* reason) {
    if (error)
      *error = reason;
    return false;
  };
  if (tail.empty() || fields.size() > 7)
    return reject("incomplete journal tail is not a valid record prefix");
  if (fields.size() == 7 && fields[6].size() == 16) {
    Event complete_without_newline;
    return DecodeJournalRecord(
        tail, expected_sequence, &complete_without_newline, error);
  }
  if (error)
    error->clear();

  const std::string expected = std::to_string(expected_sequence);
  if (!AllDigits(fields[0]) || fields[0].empty() ||
      (fields.size() == 1
           ? expected.compare(0, fields[0].size(), fields[0]) != 0
           : fields[0] != expected))
    return reject("incomplete journal tail has an invalid sequence prefix");
  for (size_t index = 1; index < fields.size(); ++index) {
    const std::string& value = fields[index];
    const bool terminated = index + 1 < fields.size();
    switch (index) {
      case 1:
        if ((terminated && value.empty()) ||
            value.find_first_of("\r\n") != std::string::npos)
          return reject("incomplete journal tail has an invalid event id");
        break;
      case 2: {
        if (value.empty() && !terminated)
          break;
        int32_t type = 0;
        if (!AllDigits(value) || value.size() != 1 ||
            !ParseInteger32(value, &type) || type < 0 ||
            type > static_cast<int32_t>(EventType::kHeartbeat))
          return reject("incomplete journal tail has an invalid event type");
        break;
      }
      case 3: {
        if (value.empty() && !terminated)
          break;
        int64_t timestamp = 0;
        if (!AllDigits(value) || !ParseInteger64(value, &timestamp) ||
            (terminated && timestamp <= 0))
          return reject("incomplete journal tail has an invalid timestamp");
        break;
      }
      case 4:
        if (value != "1" && (!value.empty() || terminated))
          return reject("incomplete journal tail has an invalid schema");
        break;
      case 5:
        if (!AllHex(value, true) || value.size() > 2 * kMaxEventPayloadBytes)
          return reject("incomplete journal tail has an invalid payload");
        break;
      case 6:
        if (!AllHex(value, true) || value.size() > 16)
          return reject("incomplete journal tail has an invalid checksum");
        break;
      default:
        return reject("incomplete journal tail has too many fields");
    }
  }
  return true;
}

bool ReadJournalDescriptor(int fd, std::string* content, std::string* error) {
  if (lseek(fd, 0, SEEK_SET) != 0) {
    if (error)
      *error = "cannot seek journal for validation";
    return false;
  }
  content->clear();
  char buffer[16384];
  while (true) {
    const ssize_t count = read(fd, buffer, sizeof(buffer));
    if (count < 0 && errno == EINTR)
      continue;
    if (count < 0) {
      if (error)
        *error = "cannot read journal for validation";
      return false;
    }
    if (count == 0)
      break;
    content->append(buffer, static_cast<size_t>(count));
  }
  return true;
}

bool QuarantineJournalTail(int dir_fd,
                           const std::string& journal_name,
                           const std::string& tail,
                           std::string* error) {
  static std::atomic<uint64_t> quarantine_sequence{0};
  int fd = -1;
  std::string name;
  for (int attempt = 0; attempt < 128; ++attempt) {
    name = journal_name + ".quarantine." + std::to_string(getpid()) + "." +
           std::to_string(quarantine_sequence.fetch_add(1) + 1);
    fd = openat(dir_fd,
                name.c_str(),
                O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
                0600);
    if (fd >= 0 || errno != EEXIST)
      break;
  }
  if (fd < 0) {
    if (error)
      *error = "cannot create journal tail quarantine";
    return false;
  }
  size_t written = 0;
  while (written < tail.size()) {
    const ssize_t count =
        write(fd, tail.data() + written, tail.size() - written);
    if (count < 0 && errno == EINTR)
      continue;
    if (count <= 0) {
      close(fd);
      if (error)
        *error = "journal tail quarantine write failed";
      return false;
    }
    written += static_cast<size_t>(count);
  }
  const bool durable = fsync(fd) == 0;
  const bool closed = close(fd) == 0;
  if (!durable || !closed || fsync(dir_fd) != 0) {
    if (error)
      *error = "journal tail quarantine synchronization failed";
    return false;
  }
  return true;
}

}

std::string EventId(uint64_t sequence, std::string_view payload) {
  std::ostringstream oss;
  oss << "evt-" << std::setfill('0') << std::setw(12) << sequence << "-"
      << std::hex << Checksum(payload);
  return oss.str();
}

bool Journal::Open(const std::string& path, std::string* error) {
  if (healthy_ || locked_ || lock_fd_ >= 0 || dir_fd_ >= 0 || append_fd_ >= 0) {
    if (error)
      *error = "journal already open";
    return false;
  }
  path_ = path;
  healthy_ = false;
  const size_t slash = path_.find_last_of('/');
  std::string directory;
  if (slash == std::string::npos)
    directory = ".";
  else if (slash == 0)
    directory = "/";
  else
    directory = path_.substr(0, slash);
  if (slash != std::string::npos)
    std::filesystem::create_directories(directory);
  journal_name_ = slash == std::string::npos ? path_ : path_.substr(slash + 1);
  if (journal_name_.empty() || journal_name_ == "." || journal_name_ == "..") {
    if (error)
      *error = "journal filename is invalid";
    return false;
  }
  dir_fd_ =
      open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
  struct stat directory_status{};
  if (dir_fd_ < 0 || fstat(dir_fd_, &directory_status) != 0 ||
      !S_ISDIR(directory_status.st_mode) ||
      directory_status.st_uid != getuid() ||
      (directory_status.st_mode & 0022) != 0) {
    if (dir_fd_ >= 0)
      close(dir_fd_);
    dir_fd_ = -1;
    if (error)
      *error =
          "journal directory is not a trusted caller-owned state directory";
    return false;
  }
  lock_fd_ = openat(dir_fd_,
                    (journal_name_ + ".lock").c_str(),
                    O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK,
                    0600);
  struct stat lock_status{};
  if (lock_fd_ < 0 || fstat(lock_fd_, &lock_status) != 0 ||
      !S_ISREG(lock_status.st_mode) || lock_status.st_uid != getuid() ||
      lock_status.st_nlink != 1 || fchmod(lock_fd_, 0600) != 0 ||
      flock(lock_fd_, LOCK_EX | LOCK_NB) != 0) {
    if (lock_fd_ >= 0)
      close(lock_fd_);
    lock_fd_ = -1;
    close(dir_fd_);
    dir_fd_ = -1;
    locked_ = false;
    if (error)
      *error = "journal writer lock unavailable or unsafe";
    return false;
  }
  locked_ = true;
  writer_thread_ = std::this_thread::get_id();
  auto release = [&]() {
    flock(lock_fd_, LOCK_UN);
    close(lock_fd_);
    lock_fd_ = -1;
    locked_ = false;
    writer_thread_ = std::thread::id();
    healthy_ = false;
    if (dir_fd_ >= 0)
      close(dir_fd_);
    dir_fd_ = -1;
  };

  struct stat path_status{};
  const bool existed =
      fstatat(
          dir_fd_, journal_name_.c_str(), &path_status, AT_SYMLINK_NOFOLLOW) ==
      0;
  if (!existed && errno != ENOENT) {
    release();
    if (error)
      *error = "cannot inspect journal file safely";
    return false;
  }
  const int file_fd = openat(dir_fd_,
                             journal_name_.c_str(),
                             (existed ? O_RDWR : O_RDWR | O_CREAT | O_EXCL) |
                                 O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK,
                             0600);
  if (file_fd < 0) {
    release();
    if (error)
      *error = "cannot open journal file";
    return false;
  }
  auto reject = [&](const std::string& reason) {
    close(file_fd);
    release();
    if (error)
      *error = reason;
    return false;
  };
  int file_error = 0;
  struct stat status{};
  if (fstat(file_fd, &status) != 0 || !S_ISREG(status.st_mode) ||
      status.st_uid != getuid() || status.st_nlink != 1 ||
      (((status.st_mode & 0777) != 0600) && fchmod(file_fd, 0600) != 0))
    file_error = errno == 0 ? EINVAL : errno;
  if (file_error == 0 && fsync(file_fd) != 0)
    file_error = errno;
  if (file_error != 0)
    return reject("journal file initialization failed");
  journal_device_ = status.st_dev;
  journal_inode_ = status.st_ino;
  if (!existed && fsync(dir_fd_) != 0)
    return reject("journal directory synchronization failed");

  std::string content;
  if (!ReadJournalDescriptor(file_fd, &content, error)) {
    const std::string reason =
        error == nullptr ? "journal read failed" : *error;
    return reject(reason);
  }
  std::vector<Event> existing;
  std::string validation_error;
  if (!content.empty() && content.back() != '\n') {
    const size_t last_newline = content.rfind('\n');
    const size_t committed_size =
        last_newline == std::string::npos ? 0 : last_newline + 1;
    const std::string tail = content.substr(committed_size);
    const std::string prefix = content.substr(0, committed_size);
    if (!DecodeCommittedJournal(prefix, &existing, &validation_error)) {
      return reject("journal validation failed: " + validation_error);
    }
    const uint64_t expected =
        existing.empty() ? 1 : existing.back().sequence + 1;
    if (!ProvablyIncompleteJournalTail(tail, expected, &validation_error)) {
      return reject("journal validation failed: " + validation_error);
    }
    if (!QuarantineJournalTail(
            dir_fd_, journal_name_, tail, &validation_error)) {
      return reject("journal tail recovery failed: " + validation_error);
    }
    if (ftruncate(file_fd, static_cast<off_t>(committed_size)) != 0 ||
        fsync(file_fd) != 0 || fsync(dir_fd_) != 0) {
      return reject("journal tail truncation or synchronization failed");
    }
  } else if (!DecodeCommittedJournal(content, &existing, &validation_error)) {
    return reject("journal validation failed: " + validation_error);
  }
  if (fcntl(file_fd, F_SETFL, O_APPEND | O_NONBLOCK) != 0)
    return reject("journal append descriptor initialization failed");
  append_fd_ = file_fd;
  size_ = existing.size();
  next_sequence_ = existing.empty() ? 1 : existing.back().sequence + 1;
  healthy_ = true;
  if (error)
    error->clear();
  return true;
}

void Journal::Close() {
  if (append_fd_ >= 0) {
    close(append_fd_);
    append_fd_ = -1;
  }
  if (dir_fd_ >= 0) {
    close(dir_fd_);
    dir_fd_ = -1;
  }
  if (lock_fd_ >= 0) {
    flock(lock_fd_, LOCK_UN);
    close(lock_fd_);
    lock_fd_ = -1;
  }
  locked_ = false;
  healthy_ = false;
  writer_thread_ = std::thread::id();
  journal_device_ = 0;
  journal_inode_ = 0;
}

Journal::~Journal() noexcept {
  try {
    Close();
  } catch (...) {
    std::abort();
  }
}

bool Journal::Append(Event* event, std::string* error) {
  if (!healthy_ || !locked_ || lock_fd_ < 0 || dir_fd_ < 0 || append_fd_ < 0) {
    if (error)
      *error = "journal unhealthy or writer lock not held";
    return false;
  }
  if (std::this_thread::get_id() != writer_thread_) {
    if (error)
      *error = "journal writer ownership is thread-local";
    return false;
  }
  if (event == nullptr) {
    if (error)
      *error = "journal event is null";
    return false;
  }
#ifndef QUANT_LEGACY_MIGRATION_TEST
  if (event->type != EventType::kQuote && event->type != EventType::kCandle &&
      event->type != EventType::kSignal &&
      event->type != EventType::kHeartbeat) {
    if (error)
      *error =
          "financial/order writes require the C++ PostgreSQL execution "
          "authority";
    return false;
  }
#endif
  if (path_.empty()) {
    if (error)
      *error = "journal not opened";
    return false;
  }
  if (next_sequence_ == std::numeric_limits<uint64_t>::max()) {
    if (error)
      *error = "journal sequence exhausted";
    return false;
  }

  Event candidate = *event;
  candidate.sequence = next_sequence_;
  if (candidate.id.empty())
    candidate.id = EventId(candidate.sequence, candidate.payload);
  if (candidate.timestamp_ms == 0)
    candidate.timestamp_ms =
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
            .count();
  if (!ValidateEventFields(candidate, error))
    return false;
  std::ostringstream canonical;
  canonical << candidate.sequence << '|' << candidate.id << '|'
            << static_cast<int>(candidate.type) << '|' << candidate.timestamp_ms
            << '|' << candidate.schema_version << '|' << candidate.payload;
  candidate.checksum = ChecksumHex(canonical.str());

  const std::string record =
      std::to_string(candidate.sequence) + '|' + candidate.id + '|' +
      std::to_string(static_cast<int>(candidate.type)) + '|' +
      std::to_string(candidate.timestamp_ms) + '|' +
      std::to_string(candidate.schema_version) + '|' +
      HexEncode(candidate.payload) + '|' + candidate.checksum + '\n';
  struct stat append_status{};
  struct stat path_status{};
  if (fstat(append_fd_, &append_status) != 0 ||
      !S_ISREG(append_status.st_mode) || append_status.st_nlink != 1 ||
      append_status.st_dev != journal_device_ ||
      append_status.st_ino != journal_inode_ ||
      fstatat(
          dir_fd_, journal_name_.c_str(), &path_status, AT_SYMLINK_NOFOLLOW) !=
          0 ||
      path_status.st_dev != journal_device_ ||
      path_status.st_ino != journal_inode_ ||
      (append_status.st_mode & 0777) != 0600) {
    healthy_ = false;
    if (error)
      *error = "journal append file identity or permissions changed";
    return false;
  }
  const int fd = append_fd_;
  size_t written = 0;
  while (written < record.size()) {
    const ssize_t count =
        write(fd, record.data() + written, record.size() - written);
    if (count < 0 && errno == EINTR)
      continue;
    if (count <= 0) {
      healthy_ = false;
      if (error)
        *error = "journal write failed";
      return false;
    }
    written += static_cast<size_t>(count);
  }
  if (fchmod(fd, 0600) != 0 || fsync(fd) != 0) {
    healthy_ = false;
    if (error)
      *error = "journal synchronization failed";
    return false;
  }
  *event = candidate;
  next_sequence_ = candidate.sequence + 1;
  ++size_;
  if (error)
    error->clear();
  return true;
}

std::vector<Event> Journal::Replay(std::string* error) const {
  std::vector<Event> events;
  int fd = -1;
  if (dir_fd_ >= 0) {
    fd = openat(dir_fd_,
                journal_name_.c_str(),
                O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
  } else if (!path_.empty()) {
    fd = open(path_.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
  }
  if (fd < 0) {
    if (errno != ENOENT && error != nullptr)
      *error = "cannot open journal for replay";
    else if (error != nullptr)
      error->clear();
    return events;
  }
  struct stat status{};
  bool valid = fstat(fd, &status) == 0 && S_ISREG(status.st_mode);
  if (valid && dir_fd_ >= 0) {
    valid = status.st_dev == journal_device_ && status.st_ino == journal_inode_;
  }
  std::string content;
  if (valid)
    valid = ReadJournalDescriptor(fd, &content, error);
  if (close(fd) != 0)
    valid = false;
  if (!valid) {
    if (error != nullptr && error->empty())
      *error = "journal replay file identity or read failed";
    events.clear();
    return events;
  }
  DecodeCommittedJournal(content, &events, error);
  return events;
}

class JsonParser {
 public:
  explicit JsonParser(std::string_view text) : text_(text) {
  }

  bool Parse(Json* out, std::string* error) {
    SkipSpace();
    if (!Value(out)) {
      if (error)
        *error = "JSON parse error at offset " + std::to_string(pos_);
      return false;
    }
    SkipSpace();
    return pos_ == text_.size();
  }

 private:
  void SkipSpace() {
    while (pos_ < text_.size() &&
           (text_[pos_] == ' ' || text_[pos_] == '\n' || text_[pos_] == '\r' ||
            text_[pos_] == '\t')) {
      ++pos_;
    }
  }

  bool Value(Json* out) {
    SkipSpace();
    if (pos_ >= text_.size())
      return false;
    const char c = text_[pos_];
    if (c == '{')
      return Object(out);
    if (c == '[')
      return Array(out);
    if (c == '"') {
      std::string value;
      if (!String(&value))
        return false;
      *out = Json::String(value);
      return true;
    }
    if (text_.substr(pos_, 4) == "true") {
      pos_ += 4;
      *out = Json::Bool(true);
      return true;
    }
    if (text_.substr(pos_, 5) == "false") {
      pos_ += 5;
      *out = Json::Bool(false);
      return true;
    }
    if (text_.substr(pos_, 4) == "null") {
      pos_ += 4;
      *out = Json::Null();
      return true;
    }
    return Number(out);
  }

  bool String(std::string* out) {
    if (text_[pos_] != '"')
      return false;
    ++pos_;
    out->clear();
    while (pos_ < text_.size()) {
      const char c = text_[pos_++];
      if (c == '"')
        return true;
      if (c != '\\') {
        if (static_cast<unsigned char>(c) < 0x20)
          return false;
        out->push_back(c);
        continue;
      }
      if (pos_ >= text_.size())
        return false;
      const char escape = text_[pos_++];
      switch (escape) {
        case 'n':
          out->push_back('\n');
          break;
        case 'r':
          out->push_back('\r');
          break;
        case 't':
          out->push_back('\t');
          break;
        case '"':
          out->push_back('"');
          break;
        case '\\':
          out->push_back('\\');
          break;
        case '/':
          out->push_back('/');
          break;
        case 'u': {
          if (pos_ + 4 > text_.size())
            return false;
          const unsigned code = static_cast<unsigned>(
              std::stoul(std::string(text_.substr(pos_, 4)), nullptr, 16));
          pos_ += 4;
          if (code < 0x80) {
            out->push_back(static_cast<char>(code));
          } else if (code < 0x800) {
            out->push_back(static_cast<char>(0xc0 | (code >> 6)));
            out->push_back(static_cast<char>(0x80 | (code & 0x3f)));
          } else {
            out->push_back(static_cast<char>(0xe0 | (code >> 12)));
            out->push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3f)));
            out->push_back(static_cast<char>(0x80 | (code & 0x3f)));
          }
          break;
        }
        default:
          return false;
      }
    }
    return false;
  }

  bool Number(Json* out) {
    const size_t start = pos_;
    if (pos_ < text_.size() && text_[pos_] == '-')
      ++pos_;
    if (pos_ >= text_.size())
      return false;
    if (text_[pos_] == '0') {
      ++pos_;
      if (pos_ < text_.size() && text_[pos_] >= '0' && text_[pos_] <= '9')
        return false;
    } else if (text_[pos_] >= '1' && text_[pos_] <= '9') {
      while (pos_ < text_.size() && text_[pos_] >= '0' && text_[pos_] <= '9')
        ++pos_;
    } else {
      return false;
    }

    bool fractional = false;
    if (pos_ < text_.size() && text_[pos_] == '.') {
      fractional = true;
      ++pos_;
      const size_t fraction_start = pos_;
      while (pos_ < text_.size() && text_[pos_] >= '0' && text_[pos_] <= '9')
        ++pos_;
      if (pos_ == fraction_start)
        return false;
    }
    if (pos_ < text_.size() && (text_[pos_] == 'e' || text_[pos_] == 'E')) {
      fractional = true;
      ++pos_;
      if (pos_ < text_.size() && (text_[pos_] == '+' || text_[pos_] == '-'))
        ++pos_;
      const size_t exponent_start = pos_;
      while (pos_ < text_.size() && text_[pos_] >= '0' && text_[pos_] <= '9')
        ++pos_;
      if (pos_ == exponent_start)
        return false;
    }

    const std::string token(text_.substr(start, pos_ - start));
    if (!fractional) {
      const char* begin = token.data();
      const char* end = begin + token.size();
      if (token.front() == '-') {
        int64_t signed_value = 0;
        const auto parsed = std::from_chars(begin, end, signed_value, 10);
        if (parsed.ec != std::errc() || parsed.ptr != end)
          return false;
        *out = Json::Integer(signed_value);
        return true;
      }
      uint64_t unsigned_value = 0;
      const auto parsed = std::from_chars(begin, end, unsigned_value, 10);
      if (parsed.ec != std::errc() || parsed.ptr != end)
        return false;
      *out = Json::UInteger(unsigned_value);
      return true;
    }
    double value = 0.0;
    if (!ParseFloating(token, &value))
      return false;
    *out = Json::Number(value);
    return true;
  }

  bool Array(Json* out) {
    ++pos_;
    std::vector<Json> values;
    SkipSpace();
    if (pos_ < text_.size() && text_[pos_] == ']') {
      ++pos_;
      *out = Json::Array(values);
      return true;
    }
    while (pos_ < text_.size()) {
      Json value;
      if (!Value(&value))
        return false;
      values.push_back(value);
      SkipSpace();
      if (pos_ >= text_.size())
        return false;
      if (text_[pos_] == ',') {
        ++pos_;
        continue;
      }
      if (text_[pos_] == ']') {
        ++pos_;
        *out = Json::Array(values);
        return true;
      }
      return false;
    }
    return false;
  }

  bool Object(Json* out) {
    ++pos_;
    Json::Object values;
    SkipSpace();
    if (pos_ < text_.size() && text_[pos_] == '}') {
      ++pos_;
      *out = Json::ObjectValue(values);
      return true;
    }
    while (pos_ < text_.size()) {
      SkipSpace();
      std::string key;
      if (!String(&key))
        return false;
      SkipSpace();
      if (pos_ >= text_.size() || text_[pos_] != ':')
        return false;
      ++pos_;
      if (values.find(key) != values.end())
        return false;
      Json value;
      if (!Value(&value))
        return false;
      values[key] = value;
      SkipSpace();
      if (pos_ >= text_.size())
        return false;
      if (text_[pos_] == ',') {
        ++pos_;
        continue;
      }
      if (text_[pos_] == '}') {
        ++pos_;
        *out = Json::ObjectValue(values);
        return true;
      }
      return false;
    }
    return false;
  }

  std::string_view text_;
  size_t pos_ = 0;
};

Json Json::Null() {
  return Json();
}
Json Json::Bool(bool value) {
  Json json;
  json.type_ = Type::kBool;
  json.bool_ = value;
  return json;
}
Json Json::Number(double value) {
  Json json;
  json.type_ = Type::kNumber;
  json.number_ = value;
  return json;
}
Json Json::Integer(int64_t value) {
  Json json;
  json.type_ = Type::kInteger;
  json.integer_ = value;
  return json;
}
Json Json::UInteger(uint64_t value) {
  Json json;
  json.type_ = Type::kUInteger;
  json.uinteger_ = value;
  return json;
}
Json Json::String(std::string value) {
  Json json;
  json.type_ = Type::kString;
  json.string_ = std::move(value);
  return json;
}
Json Json::Array(std::vector<Json> value) {
  Json json;
  json.type_ = Type::kArray;
  json.array_ = std::move(value);
  return json;
}
Json Json::ObjectValue(Object value) {
  Json json;
  json.type_ = Type::kObject;
  json.object_ = std::move(value);
  return json;
}
bool Json::Parse(std::string_view text, Json* out, std::string* error) {
  return JsonParser(text).Parse(out, error);
}
bool Json::as_bool(bool fallback) const {
  return type_ == Type::kBool ? bool_ : fallback;
}
double Json::as_double(double fallback) const {
  switch (type_) {
    case Type::kNumber:
      return number_;
    case Type::kInteger:
      return static_cast<double>(integer_);
    case Type::kUInteger:
      return static_cast<double>(uinteger_);
    default:
      return fallback;
  }
}
int64_t Json::as_int(int64_t fallback) const {
  int64_t value = 0;
  if (as_integer(&value))
    return value;
  if (type_ == Type::kNumber && std::isfinite(number_) &&
      number_ >= static_cast<double>(std::numeric_limits<int64_t>::min()) &&
      number_ <= static_cast<double>(std::numeric_limits<int64_t>::max()) &&
      std::floor(number_) == number_)
    return static_cast<int64_t>(number_);
  if (type_ == Type::kUInteger &&
      uinteger_ <= static_cast<uint64_t>(std::numeric_limits<int64_t>::max()))
    return static_cast<int64_t>(uinteger_);
  return fallback;
}
bool Json::as_integer(int64_t* out) const {
  if (out == nullptr)
    return false;
  if (type_ == Type::kInteger) {
    *out = integer_;
    return true;
  }
  if (type_ == Type::kUInteger &&
      uinteger_ <= static_cast<uint64_t>(std::numeric_limits<int64_t>::max())) {
    *out = static_cast<int64_t>(uinteger_);
    return true;
  }
  return false;
}
bool Json::as_uinteger(uint64_t* out) const {
  if (out == nullptr)
    return false;
  if (type_ == Type::kUInteger) {
    *out = uinteger_;
    return true;
  }
  if (type_ == Type::kInteger && integer_ >= 0) {
    *out = static_cast<uint64_t>(integer_);
    return true;
  }
  return false;
}
std::string Json::as_string(const std::string& fallback) const {
  return type_ == Type::kString ? string_ : fallback;
}
const Json* Json::Find(std::string_view key) const {
  if (type_ != Type::kObject)
    return nullptr;
  const auto it = object_.find(std::string(key));
  return it == object_.end() ? nullptr : &it->second;
}
std::string Json::Dump() const {
  switch (type_) {
    case Type::kNull:
      return "null";
    case Type::kBool:
      return bool_ ? "true" : "false";
    case Type::kNumber:
      return std::to_string(number_);
    case Type::kInteger:
      return std::to_string(integer_);
    case Type::kUInteger:
      return std::to_string(uinteger_);
    case Type::kString:
      return "\"" + string_ + "\"";
    case Type::kArray: {
      std::string out = "[";
      for (size_t i = 0; i < array_.size(); ++i) {
        if (i > 0)
          out += ",";
        out += array_[i].Dump();
      }
      return out + "]";
    }
    case Type::kObject: {
      std::string out = "{";
      bool first = true;
      for (const auto& [key, value] : object_) {
        if (!first)
          out += ",";
        first = false;
        out += "\"" + key + "\":" + value.Dump();
      }
      return out + "}";
    }
  }
  return "";
}

std::string WriteTextFile(const std::string& path, const std::string& content) {
  const size_t slash = path.find_last_of('/');
  if (slash != std::string::npos) {
    std::filesystem::create_directories(path.substr(0, slash));
  }
  std::ofstream output(path);
  if (!output.is_open())
    return "cannot write " + path;
  output << content;
  return output.good() ? "" : "write failed for " + path;
}

bool ReadCsvText(const std::string& text,
                 std::vector<Candle>* candles,
                 std::string* error,
                 const std::string& csv_schema) {
  candles->clear();
  std::istringstream input(text);
  std::string line;
  const std::string expected_header =
      csv_schema == "v3" ? "date,open,high,low,close,volume,open_interest"
                         : "date,open,high,low,close,volume";
  if (!std::getline(input, line) || line != expected_header) {
    if (error)
      *error = "invalid candle header for " + csv_schema;
    return false;
  }
  std::set<std::string> dates;
  int line_number = 1;
  while (std::getline(input, line)) {
    ++line_number;
    std::vector<std::string> fields;
    std::stringstream ss(line);
    std::string field;
    while (std::getline(ss, field, ','))
      fields.push_back(field);
    const size_t expected_width = csv_schema == "v3" ? 7 : 6;
    if (fields.size() != expected_width) {
      if (error)
        *error =
            "candle row width mismatch at line " + std::to_string(line_number);
      return false;
    }
    if (!IsCanonicalExchangeDate(fields[0])) {
      if (error)
        *error = "invalid calendar date at line " + std::to_string(line_number);
      return false;
    }
    if (!dates.insert(fields[0]).second) {
      if (error)
        *error =
            "duplicate session date at line " + std::to_string(line_number);
      return false;
    }
    Candle candle;
    candle.date = fields[0];
    if (!ParseFloating(fields[1], &candle.open) ||
        !ParseFloating(fields[2], &candle.high) ||
        !ParseFloating(fields[3], &candle.low) ||
        !ParseFloating(fields[4], &candle.close)) {
      if (error)
        *error = "malformed candle row at line " + std::to_string(line_number);
      return false;
    }
    uint64_t exact_volume = 0;
    const auto volume_parsed = std::from_chars(
        fields[5].data(), fields[5].data() + fields[5].size(), exact_volume);
    if (!IsCanonicalUnsignedInteger(fields[5]) ||
        volume_parsed.ec != std::errc() ||
        volume_parsed.ptr != fields[5].data() + fields[5].size() ||
        exact_volume > 9007199254740992ULL) {
      if (error)
        *error = "invalid volume at line " + std::to_string(line_number);
      return false;
    }
    candle.volume = static_cast<double>(exact_volume);

    if (!std::isfinite(candle.open) || !std::isfinite(candle.high) ||
        !std::isfinite(candle.low) || !std::isfinite(candle.close) ||
        !std::isfinite(candle.volume) || candle.low <= 0.0 ||
        candle.close <= 0.0 ||
        candle.low > std::min(candle.open, candle.close) ||
        std::max(candle.open, candle.close) > candle.high ||
        candle.volume < 0.0 || candle.volume > 9007199254740992.0 ||
        candle.volume != std::floor(candle.volume)) {
      if (error)
        *error =
            "invalid OHLCV relationship at line " + std::to_string(line_number);
      return false;
    }
    if (csv_schema == "v3") {
      int64_t open_interest = 0;
      const auto result = std::from_chars(
          fields[6].data(), fields[6].data() + fields[6].size(), open_interest);
      if (result.ec != std::errc() ||
          result.ptr != fields[6].data() + fields[6].size() ||
          open_interest < -1) {
        if (error)
          *error =
              "invalid open interest at line " + std::to_string(line_number);
        return false;
      }
      candle.open_interest = open_interest;
    }
    candles->push_back(candle);
  }
  std::sort(candles->begin(),
            candles->end(),
            [](const Candle& a, const Candle& b) { return a.date < b.date; });
  return true;
}
bool ReadCsvCandles(const std::string& path,
                    std::vector<Candle>* candles,
                    std::string* error) {
  std::ifstream input(path, std::ios::binary);
  if (!input.is_open()) {
    if (error)
      *error = "cannot open " + path;
    return false;
  }
  const std::string bytes((std::istreambuf_iterator<char>(input)),
                          std::istreambuf_iterator<char>());
  return ReadCsvText(bytes, candles, error);
}

std::string RenderReport(const DailyReport& report) {
  std::ostringstream oss;
  oss << "# QUANT daily research report\n\n";
  oss << "- Generated (UTC): " << report.generated_at_utc << "\n";
  oss << "- Market status: " << report.market_status << "\n";
  oss << "- Regime score [ESTIMATED]: " << std::fixed << std::setprecision(3)
      << report.regime << "\n";
  oss << "- Decision: " << report.decision << " — " << report.decision_reason
      << "\n";
  oss << "- Provenance: " << report.data_provenance << "\n\n";
  oss << "## Index observations\n\n";
  for (const std::string& line : report.index_summary)
    oss << "- " << line << "\n";
  oss << "\n## Ranked candidates (if any)\n\n";
  if (report.candidates.empty()) {
    oss << "_No candidate passed all filters._\n\n";
  } else {
    oss << "| Symbol | Last | Spread bps | Score | Qty | Cost INR | Break-even "
           "bps | Strategy |\n";
    oss << "|---|---:|---:|---:|---:|---:|---:|---|\n";
    for (const CandidateReport& c : report.candidates) {
      oss << "| " << c.symbol << " | " << std::setprecision(2) << c.last
          << " | " << std::setprecision(1) << c.spread_bps << " | "
          << std::setprecision(3) << c.score << " | " << c.quantity << " | "
          << std::setprecision(2) << c.total_cost.rupees() << " | "
          << std::setprecision(1) << c.break_even_bps << " | " << c.strategy
          << " |\n";
    }
    oss << "\n";
    for (const CandidateReport& c : report.candidates) {
      oss << "### " << c.symbol << " (" << c.instrument_key << ")\n\n";
      oss << "- Entry: " << c.entry << "\n";
      oss << "- Invalidation: " << c.invalidation << "\n";
      oss << "- Exit: " << c.exit << "\n";
      oss << "- Holding estimate: " << c.holding_sessions << " sessions\n";
      oss << "- Evidence: " << c.rationale << "\n\n";
    }
  }
  oss << "## Rejections\n\n";
  for (const std::string& line : report.rejections)
    oss << "- " << line << "\n";
  oss << "\n## Labels\n\n";
  oss << "VERIFIED = directly observed; ESTIMATED = modelled; SIMULATED = no "
         "real "
         "orders; INCONCLUSIVE = insufficient evidence; NOT IMPLEMENTED = "
         "absent.\n";
  return oss.str();
}

}
