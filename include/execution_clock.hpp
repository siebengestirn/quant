#ifndef NIRNAY_EXECUTION_CLOCK_HPP_
#define NIRNAY_EXECUTION_CLOCK_HPP_

#include <cstdint>
#include <string>

namespace nirnay {

// All three observations belong to one caller-supplied clock reading. The
// database timestamp is the only possible authoritative UTC output; the system
// timestamp is a skew cross-check and the monotonic timestamp is never
// converted into UTC.
struct ExecutionClockSample {
  int64_t system_utc_ns = 0;
  int64_t database_utc_ns = 0;
  int64_t monotonic_ns = 0;
};

class ExecutionClock {
 public:
  virtual ~ExecutionClock() = default;
  virtual ExecutionClockSample Read() = 0;
};

// In-process validation only. This does not authenticate a database, establish
// a production trust root, or preserve continuity across validator restarts.
// Calls on one instance must be externally serialized.
class ExecutionClockValidator {
 public:
  explicit ExecutionClockValidator(int64_t max_skew_ns);

  // On success, authoritative_utc_ns is exactly sample.database_utc_ns and any
  // prior error is cleared. On failure, the output is zero, the first failure
  // is latched, and no later sample can recover this instance. Zero is an
  // invalid output sentinel, not a clamped or substitute timestamp.
  bool Validate(const ExecutionClockSample& sample,
                int64_t* authoritative_utc_ns,
                std::string* error);

  bool failed() const noexcept {
    return failed_;
  }
  const std::string& failure_reason() const noexcept {
    return failure_reason_;
  }

 private:
  bool Fail(const std::string& reason, std::string* error);

  int64_t max_skew_ns_;
  bool has_previous_ = false;
  ExecutionClockSample previous_;
  bool failed_ = false;
  std::string failure_reason_;

  friend class ExecutionClockAuthority;
};

// Convenience authority for an ExecutionClock source. Read exceptions are
// failures and latch the same per-instance validator. A new authority/validator
// has a fresh baseline; that restart behavior is not a continuity guarantee.
class ExecutionClockAuthority {
 public:
  ExecutionClockAuthority(ExecutionClock& clock, int64_t max_skew_ns);

  bool Read(int64_t* authoritative_utc_ns, std::string* error);

  bool failed() const noexcept {
    return validator_.failed();
  }
  const std::string& failure_reason() const noexcept {
    return validator_.failure_reason();
  }

 private:
  ExecutionClock& clock_;
  ExecutionClockValidator validator_;
};

}  // namespace nirnay

#endif  // NIRNAY_EXECUTION_CLOCK_HPP_
