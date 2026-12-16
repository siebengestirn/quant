#ifndef NIRNAY_DATABASE_CLOCK_HPP_
#define NIRNAY_DATABASE_CLOCK_HPP_

#include "execution_clock.hpp"

#include <cstdint>
#include <memory>
#include <string>
#include <string_view>

namespace nirnay {

bool ParsePostgresTimestampUtcNs(std::string_view timestamp, int64_t* utc_ns);

class PostgresExecutionClock final : public ExecutionClock {
 public:
  explicit PostgresExecutionClock(std::string dsn);
  ~PostgresExecutionClock() override;

  PostgresExecutionClock(const PostgresExecutionClock&) = delete;
  PostgresExecutionClock& operator=(const PostgresExecutionClock&) = delete;

  ExecutionClockSample Read() override;

 private:
  struct Impl;
  std::unique_ptr<Impl> impl_;
};

}

#endif
