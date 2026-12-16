#include "database_clock.hpp"

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

using nirnay::ExecutionClockAuthority;
using nirnay::ExecutionClockSample;
using nirnay::ExecutionClockValidator;
using nirnay::ParsePostgresTimestampUtcNs;
using nirnay::PostgresExecutionClock;

int checks = 0;
int failures = 0;
constexpr int64_t kMinimum = std::numeric_limits<int64_t>::min();
constexpr int64_t kMaximum = std::numeric_limits<int64_t>::max();

void Check(bool condition, const std::string& message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

void ExpectTimestamp(std::string_view text,
                     int64_t expected,
                     const std::string& message) {
  int64_t actual = 77;
  Check(ParsePostgresTimestampUtcNs(text, &actual) && actual == expected,
        message);
}

void ExpectMalformed(std::string_view text, const std::string& message) {
  int64_t actual = 77;
  Check(!ParsePostgresTimestampUtcNs(text, &actual) && actual == 0,
        message + " rejected without stale output");
}

int64_t SystemUtcNs() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

void TestEpochAndFractions() {
  ExpectTimestamp("1970-01-01 00:00:00", 0, "Unix epoch second is exact");
  ExpectTimestamp(
      "1970-01-01T00:00:00Z", 0, "ISO separator and UTC designator are exact");
  ExpectTimestamp("1970-01-01 00:00:00.1",
                  100000000LL,
                  "one fractional digit is scaled without floating point");
  ExpectTimestamp("1970-01-01 00:00:00.000001",
                  1000LL,
                  "PostgreSQL microseconds convert exactly");
  ExpectTimestamp(
      "1970-01-01 00:00:00.000000001", 1LL, "one nanosecond is preserved");
  ExpectTimestamp("1970-01-01 00:00:00.123456789",
                  123456789LL,
                  "nine fractional digits are preserved exactly");
  ExpectTimestamp("1969-12-31 23:59:59.5",
                  -500000000LL,
                  "negative epoch fraction uses floor-second arithmetic");
  ExpectTimestamp("1969-12-31 23:59:59.999999999",
                  -1LL,
                  "negative one nanosecond is exact");
  ExpectTimestamp("2000-02-29 00:00:00",
                  951782400000000000LL,
                  "Gregorian leap-day conversion is exact");
  ExpectTimestamp("1900-03-01 00:00:00",
                  -2203891200000000000LL,
                  "century non-leap-year conversion is exact");
  ExpectTimestamp("2024-02-29 12:34:56.123456",
                  1709210096123456000LL,
                  "date time and microseconds combine exactly");
}

void TestOffsets() {
  ExpectTimestamp(
      "1970-01-01 00:00:00+00", 0, "PostgreSQL positive zero offset accepted");
  ExpectTimestamp("1970-01-01 00:00:00-00:00",
                  0,
                  "PostgreSQL negative zero offset accepted");
  ExpectTimestamp("1970-01-01 01:00:00+01",
                  0,
                  "positive whole-hour offset converts to UTC");
  ExpectTimestamp("1969-12-31 19:00:00-05",
                  0,
                  "negative whole-hour offset converts to UTC");
  ExpectTimestamp(
      "1970-01-01 01:02:03+01:02:03", 0, "offset seconds convert exactly");
  ExpectTimestamp("1970-01-01 00:00:00.000000001-00:00:01",
                  1000000001LL,
                  "offset and fractional nanoseconds combine exactly");
  ExpectTimestamp("1970-01-01 00:00:00+15:59:59",
                  -57599000000000LL,
                  "PostgreSQL maximum offset is applied exactly");
}

void TestInt64Boundaries() {
  ExpectTimestamp("2262-04-11 23:47:16.854775807",
                  kMaximum,
                  "maximum int64 UTC nanosecond accepted exactly");
  ExpectTimestamp("1677-09-21 00:12:43.145224192",
                  kMinimum,
                  "minimum int64 UTC nanosecond accepted exactly");
  ExpectTimestamp("1677-09-21 00:12:43.145224193",
                  kMinimum + 1,
                  "minimum adjacent nanosecond accepted exactly");
  ExpectMalformed("2262-04-11 23:47:16.854775808",
                  "one nanosecond above int64 maximum");
  ExpectMalformed("1677-09-21 00:12:43.145224191",
                  "one nanosecond below int64 minimum");
  ExpectMalformed("2262-04-11 23:47:17", "whole second above int64 maximum");
  ExpectMalformed("1677-09-21 00:12:42.999999999",
                  "whole second below int64 minimum");
  ExpectMalformed("9999-12-31 23:59:59.999999999",
                  "large PostgreSQL timestamp outside int64 range");
  ExpectMalformed("0001-01-01 00:00:00",
                  "small PostgreSQL timestamp outside int64 range");
  ExpectMalformed("2262-04-11 23:47:16.854775807-01",
                  "timezone adjustment above int64 maximum");
  ExpectMalformed("1677-09-21 00:12:43.145224192+01",
                  "timezone adjustment below int64 minimum");
}

void TestMalformedValues() {
  const std::vector<std::string_view> malformed = {
      "",
      " ",
      "1970-01-01",
      "1970-01-01 00:00",
      "1970-1-01 00:00:00",
      "1970-01-1 00:00:00",
      "+1970-01-01 00:00:00",
      "10000-01-01 00:00:00",
      "0000-01-01 00:00:00",
      "1970-00-01 00:00:00",
      "1970-13-01 00:00:00",
      "1970-01-00 00:00:00",
      "1970-01-32 00:00:00",
      "1900-02-29 00:00:00",
      "2023-02-29 00:00:00",
      "1970-01-01 24:00:00",
      "1970-01-01 00:60:00",
      "1970-01-01 00:00:60",
      "1970-01-01 00:00:00.",
      "1970-01-01 00:00:00.a",
      "1970-01-01 00:00:00.1a",
      "1970-01-01 00:00:00.1234567890",
      "1970-01-01 00:00:00,1",
      " 1970-01-01 00:00:00",
      "1970-01-01 00:00:00 ",
      "1970-01-01 00:00:00 UTC",
      "1970-01-01 00:00:00 BC",
      "infinity",
      "-infinity",
      "1970/01/01 00:00:00",
      "1970-01-01X00:00:00",
      "1970-01-01 00-00-00",
      "1970-01-01 00:00:00+",
      "1970-01-01 00:00:00+1",
      "1970-01-01 00:00:00+0100",
      "1970-01-01 00:00:00+01:",
      "1970-01-01 00:00:00+01:0",
      "1970-01-01 00:00:00+16",
      "1970-01-01 00:00:00+01:60",
      "1970-01-01 00:00:00+01:00:60",
      "1970-01-01 00:00:00Zjunk",
      "1970-01-01 00:00:00+00junk"};
  for (std::size_t index = 0; index < malformed.size(); ++index) {
    ExpectMalformed(malformed[index],
                    "malformed timestamp " + std::to_string(index));
  }
  const char embedded_nul[] = "1970-01-01 00:00:00\0junk";
  ExpectMalformed(std::string_view(embedded_nul, sizeof(embedded_nul) - 1),
                  "embedded NUL and trailing bytes");
  Check(!ParsePostgresTimestampUtcNs("1970-01-01 00:00:00", nullptr),
        "null parser output is rejected without dereference");
}

void TestRegressionUsesValidator() {
  int64_t baseline = 0;
  int64_t regressed = 0;
  Check(
      ParsePostgresTimestampUtcNs("2026-01-01 00:00:00.000000001", &baseline) &&
          ParsePostgresTimestampUtcNs("2026-01-01 00:00:00.000000000",
                                      &regressed),
      "regression fixture timestamps parsed");
  ExecutionClockValidator validator(0);
  int64_t authoritative = -1;
  std::string error;
  Check(validator.Validate(ExecutionClockSample{baseline, baseline, 1},
                           &authoritative,
                           &error) &&
            authoritative == baseline,
        "parsed baseline accepted by existing validator");
  Check(!validator.Validate(ExecutionClockSample{baseline, regressed, 2},
                            &authoritative,
                            &error) &&
            authoritative == 0 && validator.failed() &&
            error.find("database UTC regressed") != std::string::npos,
        "parsed database regression is rejected and latched by validator");
}

void TestFailuresAreLatchedAndRedacted() {
  const std::string secret = "database-clock-test-secret";
  const std::string dsn = "nirnay_invalid_clock_option=true password=" + secret;
  bool raw_threw = false;
  try {
    PostgresExecutionClock clock(dsn);
    (void)clock.Read();
  } catch (const std::exception& error) {
    const std::string message = error.what();
    raw_threw = message.find(secret) == std::string::npos &&
                message.find(dsn) == std::string::npos;
  }
  Check(raw_threw,
        "connection failure throws without exposing DSN or password");

  PostgresExecutionClock clock(dsn);
  ExecutionClockAuthority authority(clock, 0);
  int64_t authoritative = -1;
  std::string error;
  Check(!authority.Read(&authoritative, &error) && authoritative == 0 &&
            authority.failed() && error.find(secret) == std::string::npos &&
            error.find(dsn) == std::string::npos,
        "authority latches connection failure without system fallback or leak");
  const std::string latched = error;
  Check(!authority.Read(&authoritative, &error) && authoritative == 0 &&
            error == latched,
        "latched clock read failure remains stable");
}

void TestRealPostgresReads(const std::string& dsn) {
  try {
    PostgresExecutionClock clock(dsn);
    const int64_t system_before = SystemUtcNs();
    const ExecutionClockSample first = clock.Read();
    const int64_t system_after = SystemUtcNs();
    Check(first.system_utc_ns >= system_before &&
              first.system_utc_ns <= system_after,
          "real clock system UTC is health evidence sampled around DB read");
    Check(first.database_utc_ns > 0 && first.monotonic_ns >= 0,
          "real clock returns positive DB UTC and monotonic evidence");
    Check(first.database_utc_ns >= system_before - 5000000000LL &&
              first.database_utc_ns <= system_after + 5000000000LL,
          "real PostgreSQL UTC agrees with local health evidence");

    const ExecutionClockSample second = clock.Read();
    Check(second.database_utc_ns >= first.database_utc_ns &&
              second.monotonic_ns >= first.monotonic_ns,
          "real disposable PostgreSQL reads are nondecreasing");

    ExecutionClockAuthority authority(clock, 5000000000LL);
    int64_t first_authoritative = 0;
    int64_t second_authoritative = 0;
    std::string error;
    Check(authority.Read(&first_authoritative, &error) &&
              first_authoritative > 0 && error.empty(),
          "authority accepts a real PostgreSQL clock sample");
    Check(authority.Read(&second_authoritative, &error) &&
              second_authoritative >= first_authoritative &&
              !authority.failed(),
          "authority accepts successive real PostgreSQL reads");
  } catch (const std::exception&) {
    Check(false, "configured disposable PostgreSQL clock reads succeed");
  }
}

}

int main() {
  TestEpochAndFractions();
  TestOffsets();
  TestInt64Boundaries();
  TestMalformedValues();
  TestRegressionUsesValidator();
  TestFailuresAreLatchedAndRedacted();

  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  const bool postgres_observed = dsn != nullptr && *dsn != '\0';
  if (postgres_observed) {
    TestRealPostgresReads(dsn);
  }

  std::cout << "database_clock_tests: " << checks << " checks, " << failures
            << " failures\n";
  if (failures != 0) {
    return 1;
  }
  if (!postgres_observed) {
    std::cout << "POSTGRESQL_DATABASE_CLOCK: NOT_OBSERVED (dedicated DSN not "
                 "configured)\n";
    return 77;
  }
  return 0;
}
