#include "nirnay_runtime.hpp"

#include "database_clock.hpp"
#include "execution_migrations.hpp"

#include <stdexcept>
#include <utility>

namespace nirnay {

NirnayRuntime::NirnayRuntime(const NirnayRuntimeConfig& config) {
  if (config.runtime_dsn.empty()) {
    throw std::invalid_argument("runtime database DSN is required");
  }
  if (!config.migration_dsn.empty() &&
      config.migration_dsn == config.runtime_dsn) {
    throw std::invalid_argument(
        "runtime and migration roles must use separate DSNs");
  }
  clock_ = std::make_unique<PostgresExecutionClock>(config.runtime_dsn);
  store_ = std::make_unique<PostgresExecutionStore>(
      config.runtime_dsn,
      config.application_name,
      config.dispatch_lease_duration_ns,
      clock_.get(),
      config.max_clock_skew_ns,
      ExecutionSchemaMode::kVerifyOnly);
  health_.schema_verified = true;
  health_.database_clock_validated = true;
  health_.blocking_reason =
      "production trust distribution, broker transport and independent "
      "approval are unavailable";
}

NirnayRuntime::~NirnayRuntime() = default;

void NirnayRuntime::DeploySchema(const NirnayRuntimeConfig& config) {
  if (config.migration_dsn.empty()) {
    throw std::invalid_argument("migration database DSN is required");
  }
  if (config.runtime_dsn.empty()) {
    throw std::invalid_argument("runtime database DSN is required");
  }
  if (config.migration_dsn == config.runtime_dsn) {
    throw std::invalid_argument(
        "runtime and migration roles must use separate DSNs");
  }
  PostgresExecutionClock clock(config.runtime_dsn);
  ExecutionClockAuthority authority(clock, config.max_clock_skew_ns);
  int64_t authoritative_utc_ns = 0;
  std::string error;
  if (!authority.Read(&authoritative_utc_ns, &error)) {
    throw std::runtime_error("schema deployment clock is unhealthy: " + error);
  }
  MigrateExecutionSchema(config.migration_dsn);
}

const NirnayRuntimeHealth& NirnayRuntime::health() const noexcept {
  return health_;
}

void NirnayRuntime::VerifyProjection() {
  store_->VerifyProjection();
}

}
