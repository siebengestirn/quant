#ifndef NIRNAY_EXECUTION_CLOCK_HPP_
#define NIRNAY_EXECUTION_CLOCK_HPP_

#include <cstdint>
#include <string>

namespace nirnay {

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

class ExecutionClockValidator {
 public:
  explicit ExecutionClockValidator(int64_t max_skew_ns);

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

}

#endif
