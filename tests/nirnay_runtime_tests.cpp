#include "nirnay_runtime.hpp"

#include <libpq-fe.h>

#include <cstdlib>
#include <exception>
#include <iostream>
#include <stdexcept>
#include <string>

namespace {

int checks = 0;
int failures = 0;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

template <typename Callable>
void ExpectThrow(Callable&& callable, const char* message) {
  try {
    callable();
    Check(false, message);
  } catch (const std::exception&) {
    Check(true, message);
  }
}

void TestConfigurationValidation() {
  ExpectThrow(
      [] {
        nirnay::NirnayRuntimeConfig config;
        nirnay::NirnayRuntime runtime(config);
      },
      "runtime requires a database DSN");
  ExpectThrow(
      [] {
        nirnay::NirnayRuntimeConfig config;
        config.runtime_dsn = "dbname=shared";
        config.migration_dsn = config.runtime_dsn;
        nirnay::NirnayRuntime runtime(config);
      },
      "runtime and migration DSNs must be distinct");
  ExpectThrow(
      [] {
        nirnay::NirnayRuntimeConfig config;
        config.runtime_dsn = "dbname=runtime";
        nirnay::NirnayRuntime::DeploySchema(config);
      },
      "deployment requires a migration DSN");
  ExpectThrow(
      [] {
        nirnay::NirnayRuntimeConfig config;
        config.migration_dsn = "dbname=migration";
        nirnay::NirnayRuntime::DeploySchema(config);
      },
      "deployment requires a runtime DSN");
  ExpectThrow(
      [] {
        nirnay::NirnayRuntimeConfig config;
        config.runtime_dsn = "dbname=shared";
        config.migration_dsn = config.runtime_dsn;
        nirnay::NirnayRuntime::DeploySchema(config);
      },
      "deployment refuses shared runtime and migration roles");
  ExpectThrow(
      [] {
        nirnay::NirnayRuntimeConfig config;
        config.runtime_dsn = "nirnay_invalid_clock_option=true";
        config.migration_dsn = "nirnay_invalid_migration_option=true";
        nirnay::NirnayRuntime::DeploySchema(config);
      },
      "deployment validates clock health before migration");
}

void ResetSchema(const char* dsn) {
  PGconn* connection = PQconnectdb(dsn);
  if (connection == nullptr || PQstatus(connection) != CONNECTION_OK) {
    if (connection != nullptr) {
      PQfinish(connection);
    }
    throw std::runtime_error("runtime test database connection failed");
  }
  PGresult* result =
      PQexec(connection, "DROP SCHEMA IF EXISTS execution CASCADE");
  if (result == nullptr || PQresultStatus(result) != PGRES_COMMAND_OK) {
    if (result != nullptr) {
      PQclear(result);
    }
    PQfinish(connection);
    throw std::runtime_error("runtime test schema reset failed");
  }
  PQclear(result);
  PQfinish(connection);
}

void TestDisposablePostgresRuntime() {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  const char* allow_reset = std::getenv("NIRNAY_TEST_POSTGRESQL_ALLOW_RESET");
  if (dsn == nullptr || allow_reset == nullptr ||
      std::string(allow_reset) != "1") {
    return;
  }
  const std::string runtime_dsn =
      std::string(dsn) + " application_name='nirnay-runtime-test'";
  const std::string migration_dsn =
      std::string(dsn) + " application_name='nirnay-migration-test'";
  ResetSchema(dsn);
  nirnay::NirnayRuntimeConfig config;
  config.runtime_dsn = runtime_dsn;
  config.migration_dsn = migration_dsn;
  config.application_name = "nirnay-runtime-test";
  ExpectThrow([&config] { nirnay::NirnayRuntime runtime(config); },
              "runtime refuses an absent schema without creating it");
  nirnay::NirnayRuntime::DeploySchema(config);
  nirnay::NirnayRuntime runtime(config);
  Check(runtime.health().schema_verified &&
            runtime.health().database_clock_validated,
        "runtime verifies migrated schema and database clock health");
  Check(runtime.health().route_disposition == "NO_ROUTE",
        "healthy local runtime remains NO_ROUTE");
  Check(!runtime.health().blocking_reason.empty(),
        "runtime explains why no production route exists");
  runtime.VerifyProjection();
  Check(true, "runtime projection verification completes on migrated schema");
}

}

int main() {
  try {
    TestConfigurationValidation();
    TestDisposablePostgresRuntime();
  } catch (const std::exception& exception) {
    ++failures;
    std::cout << "FAIL: runtime test exception: " << exception.what() << "\n";
  }
  std::cout << "runtime_checks=" << checks << " failures=" << failures << "\n";
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  const char* allow_reset = std::getenv("NIRNAY_TEST_POSTGRESQL_ALLOW_RESET");
  if (dsn == nullptr || allow_reset == nullptr ||
      std::string(allow_reset) != "1") {
    return 77;
  }
  return failures == 0 ? 0 : 1;
}
