#include "execution_clock.hpp"

#include <exception>
#include <limits>
#include <stdexcept>

namespace nirnay {
namespace {

// Checks both signs before evaluating left-right. The additions in the guards
// cannot overflow: min+positive and max+negative remain inside int64_t.
bool CheckedSubtract(int64_t left, int64_t right, int64_t* difference) {
  if (difference == nullptr) {
    return false;
  }
  constexpr int64_t kMin = std::numeric_limits<int64_t>::min();
  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  if ((right > 0 && left < kMin + right) ||
      (right < 0 && left > kMax + right)) {
    return false;
  }
  *difference = left - right;
  return true;
}

// The ordered subtraction produces a nonnegative signed difference, so no
// absolute-value negation (including the INT64_MIN case) is needed.
bool CheckedAbsoluteDifference(int64_t left,
                               int64_t right,
                               uint64_t* difference) {
  if (difference == nullptr) {
    return false;
  }
  int64_t signed_difference = 0;
  const bool calculated =
      left >= right ? CheckedSubtract(left, right, &signed_difference)
                    : CheckedSubtract(right, left, &signed_difference);
  if (!calculated || signed_difference < 0) {
    return false;
  }
  *difference = static_cast<uint64_t>(signed_difference);
  return true;
}

}  // namespace

ExecutionClockValidator::ExecutionClockValidator(int64_t max_skew_ns)
    : max_skew_ns_(max_skew_ns) {
  if (max_skew_ns_ < 0) {
    throw std::invalid_argument("maximum clock skew must be nonnegative");
  }
}

bool ExecutionClockValidator::Fail(const std::string& reason,
                                   std::string* error) {
  if (!failed_) {
    failed_ = true;
    failure_reason_ = reason;
  }
  if (error != nullptr) {
    *error = failure_reason_;
  }
  return false;
}

bool ExecutionClockValidator::Validate(const ExecutionClockSample& sample,
                                       int64_t* authoritative_utc_ns,
                                       std::string* error) {
  if (authoritative_utc_ns != nullptr) {
    *authoritative_utc_ns = 0;
  }
  if (failed_) {
    if (error != nullptr) {
      *error = failure_reason_;
    }
    return false;
  }
  if (authoritative_utc_ns == nullptr) {
    return Fail("authoritative UTC output is required", error);
  }
  if (error != nullptr) {
    error->clear();
  }
  if (sample.system_utc_ns <= 0) {
    return Fail("system UTC must be positive", error);
  }
  if (sample.database_utc_ns <= 0) {
    return Fail("database UTC must be positive", error);
  }
  if (sample.monotonic_ns < 0) {
    return Fail("monotonic time must be nonnegative", error);
  }
  if (has_previous_) {
    if (sample.system_utc_ns < previous_.system_utc_ns) {
      return Fail("system UTC regressed", error);
    }
    if (sample.database_utc_ns < previous_.database_utc_ns) {
      return Fail("database UTC regressed", error);
    }
    if (sample.monotonic_ns < previous_.monotonic_ns) {
      return Fail("monotonic time regressed", error);
    }
  }

  uint64_t skew_ns = 0;
  if (!CheckedAbsoluteDifference(
          sample.database_utc_ns, sample.system_utc_ns, &skew_ns)) {
    return Fail("database/system UTC skew calculation overflowed", error);
  }
  if (skew_ns > static_cast<uint64_t>(max_skew_ns_)) {
    return Fail("database/system UTC skew exceeds bound", error);
  }

  previous_ = sample;
  has_previous_ = true;
  *authoritative_utc_ns = sample.database_utc_ns;
  return true;
}

ExecutionClockAuthority::ExecutionClockAuthority(ExecutionClock& clock,
                                                 int64_t max_skew_ns)
    : clock_(clock), validator_(max_skew_ns) {
}

bool ExecutionClockAuthority::Read(int64_t* authoritative_utc_ns,
                                   std::string* error) {
  if (authoritative_utc_ns != nullptr) {
    *authoritative_utc_ns = 0;
  }
  if (failed()) {
    if (error != nullptr) {
      *error = failure_reason();
    }
    return false;
  }
  if (authoritative_utc_ns == nullptr) {
    return validator_.Fail("authoritative UTC output is required", error);
  }

  ExecutionClockSample sample;
  try {
    sample = clock_.Read();
  } catch (const std::exception& exception) {
    return validator_.Fail(
        std::string("execution clock read failed: ") + exception.what(), error);
  } catch (...) {
    return validator_.Fail("execution clock read failed: unknown exception",
                           error);
  }
  return validator_.Validate(sample, authoritative_utc_ns, error);
}

}  // namespace nirnay
