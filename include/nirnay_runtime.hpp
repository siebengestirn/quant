#ifndef NIRNAY_RUNTIME_HPP_
#define NIRNAY_RUNTIME_HPP_

#include "execution.hpp"
#include "execution_clock.hpp"

#include <cstdint>
#include <memory>
#include <string>

namespace nirnay {

class NirnayRuntimeComposition;
struct RuntimeDeploymentInput;

struct NirnayRuntimeConfig {
  std::string runtime_dsn;
  std::string migration_dsn;
  std::string application_name = "nirnay-runtime";
  int64_t dispatch_lease_duration_ns = 30000000000LL;
  int64_t max_clock_skew_ns = 5000000000LL;
  const RuntimeDeploymentInput* deployment = nullptr;
};

struct NirnayRuntimeHealth {
  bool schema_verified = false;
  bool database_clock_validated = false;
  std::string route_disposition = "NO_ROUTE";
  std::string blocking_reason;
};

class NirnayRuntime {
 public:
  explicit NirnayRuntime(const NirnayRuntimeConfig& config);
  ~NirnayRuntime();

  NirnayRuntime(const NirnayRuntime&) = delete;
  NirnayRuntime& operator=(const NirnayRuntime&) = delete;
  NirnayRuntime(NirnayRuntime&&) = delete;
  NirnayRuntime& operator=(NirnayRuntime&&) = delete;

  static void DeploySchema(const NirnayRuntimeConfig& config);

  const NirnayRuntimeHealth& health() const noexcept;
  const NirnayRuntimeComposition* control_plane() const noexcept;
  void VerifyProjection();

 private:
  NirnayRuntimeHealth health_;
  std::unique_ptr<ExecutionClock> clock_;
  std::unique_ptr<ExecutionStore> store_;
  std::unique_ptr<NirnayRuntimeComposition> control_plane_;
};

}

#endif
