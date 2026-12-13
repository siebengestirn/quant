#include "execution_clock.hpp"
#include "execution.hpp"

#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace {

using nirnay::ExecutionClock;
using nirnay::ExecutionClockAuthority;
using nirnay::ExecutionClockSample;
using nirnay::ExecutionClockValidator;

int checks = 0;
int failures = 0;
constexpr int64_t kMin = std::numeric_limits<int64_t>::min();
constexpr int64_t kMax = std::numeric_limits<int64_t>::max();

void Check(bool condition, const std::string& message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

ExecutionClockSample Sample(int64_t system_utc_ns,
                            int64_t database_utc_ns,
                            int64_t monotonic_ns) {
  return ExecutionClockSample{system_utc_ns, database_utc_ns, monotonic_ns};
}

void ExpectAccepted(const ExecutionClockSample& sample,
                    int64_t max_skew_ns,
                    const std::string& message) {
  ExecutionClockValidator validator(max_skew_ns);
  int64_t authoritative_utc_ns = -1;
  std::string error = "stale error";
  Check(validator.Validate(sample, &authoritative_utc_ns, &error) &&
            !validator.failed(),
        message + ": accepted and healthy");
  Check(authoritative_utc_ns == sample.database_utc_ns,
        message + ": exact database UTC selected");
  Check(error.empty() && validator.failure_reason().empty(),
        message + ": success clears error and has no latched reason");
}

void ExpectRejected(const ExecutionClockSample& sample,
                    int64_t max_skew_ns,
                    const std::string& reason_fragment,
                    const std::string& message) {
  ExecutionClockValidator validator(max_skew_ns);
  int64_t authoritative_utc_ns = -1;
  std::string error;
  Check(!validator.Validate(sample, &authoritative_utc_ns, &error) &&
            validator.failed(),
        message + ": rejected and latched");
  Check(authoritative_utc_ns == 0,
        message + ": failure has no authoritative timestamp");
  Check(error.find(reason_fragment) != std::string::npos &&
            validator.failure_reason() == error,
        message + ": explicit reason is latched");
}

void ExpectRegression(const ExecutionClockSample& first,
                      const ExecutionClockSample& second,
                      int64_t max_skew_ns,
                      const std::string& reason_fragment,
                      const std::string& message) {
  ExecutionClockValidator validator(max_skew_ns);
  int64_t authoritative_utc_ns = -1;
  std::string error;
  Check(validator.Validate(first, &authoritative_utc_ns, &error) &&
            authoritative_utc_ns == first.database_utc_ns,
        message + ": baseline accepted");
  authoritative_utc_ns = -1;
  Check(!validator.Validate(second, &authoritative_utc_ns, &error) &&
            validator.failed(),
        message + ": backward jump rejected and latched");
  Check(authoritative_utc_ns == 0,
        message + ": regression is not clamped to a prior or system time");
  Check(error.find(reason_fragment) != std::string::npos &&
            validator.failure_reason() == error,
        message + ": regression reason identifies the affected series");
}

void TestDatabaseSelectionAndNondecreasingSamples() {
  ExecutionClockValidator validator(5);
  int64_t authoritative_utc_ns = -1;
  std::string error = "stale error";
  Check(
      validator.Validate(Sample(1000, 1004, 0), &authoritative_utc_ns, &error),
      "valid initial sample accepted with zero monotonic timestamp");
  Check(authoritative_utc_ns == 1004 && error.empty(),
        "database UTC ahead of system UTC is returned exactly");
  Check(
      validator.Validate(Sample(1000, 1004, 0), &authoritative_utc_ns, &error),
      "equal values in all three series are not regressions");
  Check(authoritative_utc_ns == 1004,
        "equal sample still selects database UTC");
  Check(
      validator.Validate(Sample(1001, 1005, 1), &authoritative_utc_ns, &error),
      "nondecreasing forward sample accepted");
  Check(authoritative_utc_ns == 1005 && !validator.failed() &&
            validator.failure_reason().empty(),
        "successful progress preserves a healthy validator");

  ExpectAccepted(
      Sample(1005, 1000, 7), 5, "database UTC behind system UTC within skew");
  ExpectAccepted(
      Sample(9000, 9003, kMax), 3, "monotonic value never substitutes for UTC");
  ExpectAccepted(
      Sample(5000, 5000, 0), 0, "zero skew bound accepts equal UTC values");

  ExecutionClockValidator null_error_validator(0);
  authoritative_utc_ns = -1;
  Check(null_error_validator.Validate(
            Sample(10, 10, 0), &authoritative_utc_ns, nullptr) &&
            authoritative_utc_ns == 10,
        "null error output does not change successful DB time selection");
}

void TestSampleDomains() {
  for (const int64_t value : {int64_t{0}, int64_t{-1}, kMin}) {
    ExpectRejected(Sample(value, 100, 0),
                   0,
                   "system UTC must be positive",
                   "non-positive system UTC " + std::to_string(value));
    ExpectRejected(Sample(100, value, 0),
                   0,
                   "database UTC must be positive",
                   "non-positive database UTC " + std::to_string(value));
  }
  ExpectRejected(Sample(100, 100, -1),
                 0,
                 "monotonic time must be nonnegative",
                 "negative monotonic timestamp");
  ExpectRejected(Sample(100, 100, kMin),
                 0,
                 "monotonic time must be nonnegative",
                 "minimum int64 monotonic timestamp");
}

void TestSkewBoundariesAndExtremeValues() {
  ExpectAccepted(
      Sample(10000, 10100, 0), 100, "positive skew exactly at bound");
  ExpectRejected(Sample(10000, 10101, 1),
                 100,
                 "skew exceeds bound",
                 "positive skew one nanosecond above bound");
  ExpectAccepted(
      Sample(10100, 10000, 0), 100, "negative skew exactly at bound");
  ExpectRejected(Sample(10101, 10000, 1),
                 100,
                 "skew exceeds bound",
                 "negative skew one nanosecond above bound");
  ExpectRejected(Sample(10000, 10001, 0),
                 0,
                 "skew exceeds bound",
                 "zero bound rejects positive one-nanosecond skew");
  ExpectRejected(Sample(10001, 10000, 0),
                 0,
                 "skew exceeds bound",
                 "zero bound rejects negative one-nanosecond skew");

  ExpectAccepted(Sample(1, kMax, kMax),
                 kMax,
                 "maximum positive UTC values across full valid skew range");
  ExpectAccepted(Sample(kMax, 1, kMax),
                 kMax,
                 "opposite full valid skew range without signed overflow");
  ExpectAccepted(
      Sample(kMax, kMax, kMax), 0, "maximum int64 values at exact zero skew");
  ExpectRejected(Sample(kMax, kMax - 2, kMax),
                 1,
                 "skew exceeds bound",
                 "extreme positive UTC skew outside a small bound");
  ExpectRejected(Sample(kMax - 1, kMax, 0),
                 0,
                 "skew exceeds bound",
                 "extreme adjacent UTC values preserve exact skew arithmetic");

  bool negative_bound_rejected = false;
  try {
    ExecutionClockValidator invalid(-1);
    (void)invalid;
  } catch (const std::invalid_argument&) {
    negative_bound_rejected = true;
  }
  Check(negative_bound_rejected,
        "negative maximum skew configuration rejected");
}

void TestBackwardJumpInEachSeries() {
  ExpectRegression(Sample(1000, 1000, 1000),
                   Sample(999, 1000, 1000),
                   10,
                   "system UTC regressed",
                   "system UTC backward jump");
  ExpectRegression(Sample(1000, 1000, 1000),
                   Sample(1000, 999, 1000),
                   10,
                   "database UTC regressed",
                   "database UTC backward jump");
  ExpectRegression(Sample(1000, 1000, 1000),
                   Sample(1000, 1000, 999),
                   10,
                   "monotonic time regressed",
                   "monotonic backward jump");

  ExpectRegression(Sample(kMax, kMax, kMax),
                   Sample(kMax - 1, kMax, kMax),
                   kMax,
                   "system UTC regressed",
                   "system UTC regression near int64 maximum");
  ExpectRegression(Sample(kMax, kMax, kMax),
                   Sample(kMax, kMax - 1, kMax),
                   kMax,
                   "database UTC regressed",
                   "database UTC regression near int64 maximum");
  ExpectRegression(Sample(kMax, kMax, kMax),
                   Sample(kMax, kMax, kMax - 1),
                   kMax,
                   "monotonic time regressed",
                   "monotonic regression near int64 maximum");
}

void TestFailureLatch() {
  ExecutionClockValidator validator(10);
  int64_t authoritative_utc_ns = -1;
  std::string error;
  Check(validator.Validate(
            Sample(1000, 1000, 1000), &authoritative_utc_ns, &error),
        "latch fixture baseline accepted");
  Check(!validator.Validate(
            Sample(1001, 1020, 1001), &authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0 && validator.failed(),
        "out-of-bound skew latches failure with no timestamp");
  const std::string first_reason = error;
  Check(first_reason.find("skew exceeds bound") != std::string::npos,
        "latched reason records the first skew failure");

  Check(!validator.Validate(
            Sample(1002, 1002, 1002), &authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0,
        "later fully valid sample cannot recover a latched validator");
  Check(error == first_reason && validator.failure_reason() == first_reason,
        "later valid sample preserves the original failure reason");
  Check(!validator.Validate(
            Sample(0, 1003, 1003), &authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0 && error == first_reason,
        "later different invalid sample cannot replace the first failure");

  ExecutionClockValidator initially_invalid(0);
  Check(!initially_invalid.Validate(
            Sample(0, 10, 0), &authoritative_utc_ns, &error),
        "invalid first sample rejected without establishing a baseline");
  Check(!initially_invalid.Validate(
            Sample(10, 10, 0), &authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0 && initially_invalid.failed(),
        "failure on the first sample also latches permanently");
}

void TestRestartUsesANewBaselineAndLatch() {
  ExecutionClockValidator before_restart(10);
  int64_t authoritative_utc_ns = -1;
  std::string error;
  Check(before_restart.Validate(
            Sample(5000, 5000, 5000), &authoritative_utc_ns, &error),
        "pre-restart baseline accepted");
  Check(!before_restart.Validate(
            Sample(4999, 5000, 5001), &authoritative_utc_ns, &error) &&
            before_restart.failed(),
        "pre-restart regression latched");
  const std::string old_reason = before_restart.failure_reason();

  ExecutionClockValidator after_restart(10);
  authoritative_utc_ns = -1;
  error = "stale error";
  Check(after_restart.Validate(
            Sample(100, 102, 0), &authoritative_utc_ns, &error),
        "new validator accepts a fresh lower baseline after restart");
  Check(authoritative_utc_ns == 102 && error.empty() &&
            !after_restart.failed() && after_restart.failure_reason().empty(),
        "new validator neither inherits the old latch nor substitutes system "
        "UTC");
  Check(
      before_restart.failed() && before_restart.failure_reason() == old_reason,
      "constructing a fresh validator does not clear the old instance");
}

class ScriptedClock final : public ExecutionClock {
 public:
  explicit ScriptedClock(std::vector<ExecutionClockSample> samples)
      : samples_(std::move(samples)) {
  }

  ExecutionClockSample Read() override {
    ++calls;
    if (next_ == samples_.size()) {
      throw std::runtime_error("script exhausted");
    }
    return samples_.at(next_++);
  }

  int calls = 0;

 private:
  std::vector<ExecutionClockSample> samples_;
  std::size_t next_ = 0;
};

class ThrowingClock final : public ExecutionClock {
 public:
  ExecutionClockSample Read() override {
    ++calls;
    if (should_throw) {
      throw std::runtime_error("fixture read failure");
    }
    return Sample(100, 100, 0);
  }

  bool should_throw = true;
  int calls = 0;
};

void TestClockAuthority() {
  ScriptedClock clock({Sample(1000, 1003, 10),
                       Sample(1001, 1004, 11),
                       Sample(1002, 1011, 12),
                       Sample(1003, 1004, 13)});
  ExecutionClockAuthority authority(clock, 5);
  int64_t authoritative_utc_ns = -1;
  std::string error = "stale error";
  Check(authority.Read(&authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 1003 && error.empty(),
        "authority reads ExecutionClock and selects exact database UTC");
  Check(authority.Read(&authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 1004,
        "authority preserves nondecreasing state across reads");
  Check(!authority.Read(&authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0 && authority.failed(),
        "authority latches a validation failure");
  const std::string first_reason = error;
  Check(!authority.Read(&authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0 && error == first_reason &&
            clock.calls == 3,
        "latched authority fails without reading or accepting a later sample");

  ThrowingClock throwing_clock;
  ExecutionClockAuthority throwing_authority(throwing_clock, 0);
  Check(!throwing_authority.Read(&authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0 && throwing_authority.failed() &&
            error.find("execution clock read failed") != std::string::npos,
        "ExecutionClock read exception is explicit and latched");
  const std::string read_reason = error;
  throwing_clock.should_throw = false;
  Check(!throwing_authority.Read(&authoritative_utc_ns, &error) &&
            authoritative_utc_ns == 0 && error == read_reason &&
            throwing_clock.calls == 1,
        "read-failure latch prevents a later successful raw clock read");
}

}

int64_t NowNs() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

class StubAdmissionVerifier final : public nirnay::OrderAdmissionVerifier {
 public:
  bool Verify(const nirnay::RoutePermission&,
              int64_t,
              std::string* error) const override {
    if (error != nullptr)
      *error = "stub verifier";
    return false;
  }
  bool VerifyAdmission(const nirnay::RoutePermission&,
                       const nirnay::RiskAuthorization&,
                       const nirnay::OrderProposal&,
                       int64_t,
                       std::string* error) const override {
    if (error != nullptr)
      *error = "stub verifier";
    return false;
  }
  bool AuthorizeAccountSnapshot(const nirnay::AccountAdmissionState&,
                                const nirnay::RoutePermission&,
                                const nirnay::RiskAuthorization&,
                                const nirnay::OrderProposal&,
                                nirnay::AccountSnapshotUpdate*,
                                std::string* error) const override {
    if (error != nullptr)
      *error = "stub verifier";
    return false;
  }
};

void TestStoreClockAuthority() {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  if (dsn == nullptr || *dsn == '\0') {
    std::cout << "POSTGRESQL_CLOCK: NOT_OBSERVED (dedicated DSN not "
                 "configured)\n";
    return;
  }
  const int64_t t0 = NowNs();
  {
    ScriptedClock skewed({Sample(t0, t0 + 6000000000LL, 0)});
    bool rejected = false;
    try {
      nirnay::PostgresExecutionStore store(
          dsn, "nirnay-clock-test", 30000000000LL, &skewed, 5000000000LL);
    } catch (const std::exception& exception) {
      rejected = std::string(exception.what()).find("execution clock") !=
                 std::string::npos;
    }
    Check(rejected,
          "skew-violating injected clock rejected at store construction");
  }
  {
    ScriptedClock healthy({Sample(t0, t0, 0),
                           Sample(t0 + 1000000, t0 + 1000000, 1),
                           Sample(t0 + 2000000, t0 + 2000000, 2)});
    bool constructed = false;
    bool commit_clock_rejected = false;
    try {
      nirnay::PostgresExecutionStore store(
          dsn, "nirnay-clock-test", 30000000000LL, &healthy, 5000000000LL);
      constructed = true;
      StubAdmissionVerifier verifier;
      nirnay::RoutePermission permission;
      nirnay::RiskAuthorization authorization;
      nirnay::OrderProposal proposal;
      try {
        (void)store.CommitAuthorizedOrder(
            permission, authorization, proposal, verifier);
      } catch (const std::exception& exception) {
        commit_clock_rejected =
            std::string(exception.what()).find("execution clock") !=
            std::string::npos;
      }
    } catch (const std::exception&) {
      constructed = false;
    }
    Check(constructed, "healthy injected clock constructs the store");
    Check(!commit_clock_rejected,
          "healthy clock reads pass through to normal commit validation");
  }
  {
    ScriptedClock regressing({Sample(t0, t0, 0), Sample(t0, t0 - 1000, 1)});
    nirnay::PostgresExecutionStore store(
        dsn, "nirnay-clock-test", 30000000000LL, &regressing, 5000000000LL);
    StubAdmissionVerifier verifier;
    nirnay::RoutePermission permission;
    nirnay::RiskAuthorization authorization;
    nirnay::OrderProposal proposal;
    bool rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(
          permission, authorization, proposal, verifier);
    } catch (const std::exception& exception) {
      rejected = std::string(exception.what()).find("execution clock") !=
                 std::string::npos;
    }
    Check(rejected,
          "regressing injected clock fails closed on the next store read");
  }
}

int main() {
  TestDatabaseSelectionAndNondecreasingSamples();
  TestSampleDomains();
  TestSkewBoundariesAndExtremeValues();
  TestBackwardJumpInEachSeries();
  TestFailureLatch();
  TestRestartUsesANewBaselineAndLatch();
  TestClockAuthority();
  TestStoreClockAuthority();
  std::cout << "execution_clock_tests: " << checks << " checks, " << failures
            << " failures\n";
  return failures == 0 ? 0 : 1;
}
