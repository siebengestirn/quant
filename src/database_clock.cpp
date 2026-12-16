#include "database_clock.hpp"

#include <libpq-fe.h>

#include <chrono>
#include <cstddef>
#include <limits>
#include <memory>
#include <stdexcept>
#include <utility>

namespace nirnay {
namespace {

constexpr int64_t kNanosecondsPerSecond = 1000000000LL;

bool ReadDigits(std::string_view text,
                std::size_t position,
                std::size_t count,
                int* value) {
  if (value == nullptr || position > text.size() ||
      count > text.size() - position) {
    return false;
  }
  int parsed = 0;
  for (std::size_t index = position; index < position + count; ++index) {
    const char character = text[index];
    if (character < '0' || character > '9') {
      return false;
    }
    parsed = parsed * 10 + (character - '0');
  }
  *value = parsed;
  return true;
}

bool LeapYear(int year) {
  return year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
}

bool ValidDate(int year, int month, int day) {
  if (year < 1 || month < 1 || month > 12 || day < 1) {
    return false;
  }
  constexpr int days[] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  int maximum = days[month - 1];
  if (month == 2 && LeapYear(year)) {
    maximum = 29;
  }
  return day <= maximum;
}

int64_t DaysFromCivil(int year, unsigned month, unsigned day) {
  year -= month <= 2;
  const int era = (year >= 0 ? year : year - 399) / 400;
  const unsigned year_of_era = static_cast<unsigned>(year - era * 400);
  const unsigned shifted_month = month > 2 ? month - 3 : month + 9;
  const unsigned day_of_year = (153 * shifted_month + 2) / 5 + day - 1;
  const unsigned day_of_era =
      year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
  return static_cast<int64_t>(era) * 146097 + static_cast<int64_t>(day_of_era) -
         719468;
}

bool CheckedAdd(int64_t left, int64_t right, int64_t* sum) {
  constexpr int64_t minimum = std::numeric_limits<int64_t>::min();
  constexpr int64_t maximum = std::numeric_limits<int64_t>::max();
  if ((right > 0 && left > maximum - right) ||
      (right < 0 && left < minimum - right)) {
    return false;
  }
  *sum = left + right;
  return true;
}

int64_t SystemUtcNs() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

int64_t MonotonicNs() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

struct ResultDeleter {
  void operator()(PGresult* result) const {
    if (result != nullptr) {
      PQclear(result);
    }
  }
};

struct ConnectionDeleter {
  void operator()(PGconn* connection) const {
    if (connection != nullptr) {
      PQfinish(connection);
    }
  }
};

using Result = std::unique_ptr<PGresult, ResultDeleter>;
using Connection = std::unique_ptr<PGconn, ConnectionDeleter>;

}

struct PostgresExecutionClock::Impl {
  explicit Impl(std::string value) : dsn(std::move(value)) {
  }

  std::string dsn;
  Connection connection;
};

bool ParsePostgresTimestampUtcNs(std::string_view timestamp, int64_t* utc_ns) {
  if (utc_ns == nullptr) {
    return false;
  }
  *utc_ns = 0;
  if (timestamp.size() < 19 || timestamp[4] != '-' || timestamp[7] != '-' ||
      (timestamp[10] != ' ' && timestamp[10] != 'T') || timestamp[13] != ':' ||
      timestamp[16] != ':') {
    return false;
  }

  int year = 0;
  int month = 0;
  int day = 0;
  int hour = 0;
  int minute = 0;
  int second = 0;
  if (!ReadDigits(timestamp, 0, 4, &year) ||
      !ReadDigits(timestamp, 5, 2, &month) ||
      !ReadDigits(timestamp, 8, 2, &day) ||
      !ReadDigits(timestamp, 11, 2, &hour) ||
      !ReadDigits(timestamp, 14, 2, &minute) ||
      !ReadDigits(timestamp, 17, 2, &second) || !ValidDate(year, month, day) ||
      hour > 23 || minute > 59 || second > 59) {
    return false;
  }

  std::size_t position = 19;
  int64_t fraction_ns = 0;
  if (position < timestamp.size() && timestamp[position] == '.') {
    ++position;
    const std::size_t fraction_begin = position;
    while (position < timestamp.size() && timestamp[position] >= '0' &&
           timestamp[position] <= '9') {
      if (position - fraction_begin >= 9) {
        return false;
      }
      fraction_ns = fraction_ns * 10 + (timestamp[position] - '0');
      ++position;
    }
    const std::size_t digits = position - fraction_begin;
    if (digits == 0) {
      return false;
    }
    for (std::size_t index = digits; index < 9; ++index) {
      fraction_ns *= 10;
    }
  }

  int offset_seconds = 0;
  if (position < timestamp.size()) {
    if (timestamp[position] == 'Z') {
      ++position;
    } else {
      const char sign = timestamp[position];
      if (sign != '+' && sign != '-') {
        return false;
      }
      ++position;
      int offset_hour = 0;
      int offset_minute = 0;
      int offset_second = 0;
      if (!ReadDigits(timestamp, position, 2, &offset_hour)) {
        return false;
      }
      position += 2;
      if (position < timestamp.size() && timestamp[position] == ':') {
        ++position;
        if (!ReadDigits(timestamp, position, 2, &offset_minute)) {
          return false;
        }
        position += 2;
        if (position < timestamp.size() && timestamp[position] == ':') {
          ++position;
          if (!ReadDigits(timestamp, position, 2, &offset_second)) {
            return false;
          }
          position += 2;
        }
      }
      if (offset_hour > 15 || offset_minute > 59 || offset_second > 59) {
        return false;
      }
      offset_seconds = offset_hour * 3600 + offset_minute * 60 + offset_second;
      if (sign == '-') {
        offset_seconds = -offset_seconds;
      }
    }
  }
  if (position != timestamp.size()) {
    return false;
  }

  const int64_t days = DaysFromCivil(
      year, static_cast<unsigned>(month), static_cast<unsigned>(day));
  const int64_t whole_seconds = days * int64_t{86400} + int64_t{hour} * 3600 +
                                int64_t{minute} * 60 + second - offset_seconds;
  constexpr int64_t maximum = std::numeric_limits<int64_t>::max();
  constexpr int64_t minimum = std::numeric_limits<int64_t>::min();
  constexpr int64_t maximum_whole_seconds = maximum / kNanosecondsPerSecond;
  constexpr int64_t minimum_whole_seconds = minimum / kNanosecondsPerSecond - 1;
  if (whole_seconds > maximum_whole_seconds ||
      whole_seconds < minimum_whole_seconds) {
    return false;
  }

  int64_t base_ns = 0;
  int64_t adjustment_ns = 0;
  if (whole_seconds >= 0) {
    base_ns = whole_seconds * kNanosecondsPerSecond;
    adjustment_ns = fraction_ns;
  } else {
    base_ns = (whole_seconds + 1) * kNanosecondsPerSecond;
    adjustment_ns = fraction_ns - kNanosecondsPerSecond;
  }
  return CheckedAdd(base_ns, adjustment_ns, utc_ns);
}

PostgresExecutionClock::PostgresExecutionClock(std::string dsn)
    : impl_(std::make_unique<Impl>(std::move(dsn))) {
}

PostgresExecutionClock::~PostgresExecutionClock() = default;

ExecutionClockSample PostgresExecutionClock::Read() {
  if (impl_->connection == nullptr) {
    impl_->connection.reset(PQconnectdb(impl_->dsn.c_str()));
    if (impl_->connection == nullptr ||
        PQstatus(impl_->connection.get()) != CONNECTION_OK) {
      throw std::runtime_error("PostgreSQL execution clock connection failed");
    }
  } else if (PQstatus(impl_->connection.get()) != CONNECTION_OK) {
    throw std::runtime_error(
        "PostgreSQL execution clock connection is unavailable");
  }

  Result result(PQexec(impl_->connection.get(),
                       "SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC',"
                       "'YYYY-MM-DD HH24:MI:SS.US')"));
  if (result == nullptr || PQresultStatus(result.get()) != PGRES_TUPLES_OK ||
      PQstatus(impl_->connection.get()) != CONNECTION_OK) {
    throw std::runtime_error("PostgreSQL execution clock query failed");
  }
  if (PQntuples(result.get()) != 1 || PQnfields(result.get()) != 1 ||
      PQgetisnull(result.get(), 0, 0) != 0 || PQfformat(result.get(), 0) != 0) {
    throw std::runtime_error(
        "PostgreSQL execution clock returned invalid data");
  }

  const char* value = PQgetvalue(result.get(), 0, 0);
  const int length = PQgetlength(result.get(), 0, 0);
  if (value == nullptr || length < 0) {
    throw std::runtime_error(
        "PostgreSQL execution clock returned invalid data");
  }
  const std::string_view timestamp(value, static_cast<std::size_t>(length));
  int64_t database_utc_ns = 0;
  if (!ParsePostgresTimestampUtcNs(timestamp, &database_utc_ns)) {
    throw std::runtime_error(
        "PostgreSQL execution clock timestamp is malformed or out of range");
  }

  ExecutionClockSample sample;
  sample.system_utc_ns = SystemUtcNs();
  sample.database_utc_ns = database_utc_ns;
  sample.monotonic_ns = MonotonicNs();
  return sample;
}

}
