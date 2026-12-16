#include "execution_migrations.hpp"

#include "quant.hpp"

#include <algorithm>
#include <charconv>
#include <chrono>
#include <cstdint>
#include <map>
#include <memory>
#include <set>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace nirnay {
namespace execution_migrations {
namespace {

using quant::Json;

class ExecutionError : public std::runtime_error {
 public:
  explicit ExecutionError(const std::string& reason,
                          std::string sqlstate = "",
                          bool ambiguous_commit = false,
                          bool quarantined = false)
      : std::runtime_error(reason),
        sqlstate_(std::move(sqlstate)),
        ambiguous_commit_(ambiguous_commit),
        quarantined_(quarantined) {
  }
  bool Retryable() const {
    return !ambiguous_commit_ && !quarantined_ &&
           (sqlstate_ == "40001" || sqlstate_ == "40P01");
  }

 private:
  std::string sqlstate_;
  bool ambiguous_commit_;
  bool quarantined_;
};

[[noreturn]] void Fail(const std::string& reason) {
  throw ExecutionError(reason);
}

struct ResultDeleter {
  void operator()(PGresult* result) const {
    if (result != nullptr)
      PQclear(result);
  }
};
using Result = std::unique_ptr<PGresult, ResultDeleter>;

struct ConnectionDeleter {
  void operator()(PGconn* connection) const {
    if (connection != nullptr)
      PQfinish(connection);
  }
};

enum class ConnectionState {
  kReady,
  kTransactionActive,
  kTransactionAborted,
  kConnectionUnavailable,
  kCommitOutcomeUnknown,
  kQuarantined
};

class Transaction {
 public:
  Transaction(PGconn* connection, ConnectionState* state)
      : connection_(connection), state_(state) {
    if (*state_ != ConnectionState::kReady) {
      connection_ = nullptr;
      throw ExecutionError(
          "transaction creation refused because the store is not READY",
          "",
          true,
          true);
    }
    *state_ = ConnectionState::kTransactionActive;
  }
  ~Transaction() {
    if (connection_ != nullptr)
      (void)CleanupAfterDefiniteFailure();
  }
  void Commit() {
    Result result(PQexec(connection_, "COMMIT"));
    if (result != nullptr && PQresultStatus(result.get()) == PGRES_COMMAND_OK) {
      const std::string command_tag = PQcmdStatus(result.get());
      if (command_tag == "ROLLBACK") {
        const bool clean = CleanupAfterDefiniteFailure();
        connection_ = nullptr;
        throw ExecutionError("COMMIT ended as ROLLBACK", "", false, !clean);
      }
      if (command_tag != "COMMIT") {
        Quarantine(ConnectionState::kCommitOutcomeUnknown,
                   "COMMIT returned an unexpected command tag",
                   "");
      }
      if (PQstatus(connection_) != CONNECTION_OK ||
          PQtransactionStatus(connection_) != PQTRANS_IDLE) {
        Quarantine(ConnectionState::kCommitOutcomeUnknown,
                   "COMMIT succeeded but connection state is unknown",
                   "");
      }
      connection_ = nullptr;
      *state_ = ConnectionState::kReady;
      return;
    }
    const char* sqlstate =
        result == nullptr ? nullptr
                          : PQresultErrorField(result.get(), PG_DIAG_SQLSTATE);
    const bool no_server_outcome =
        result == nullptr || PQstatus(connection_) != CONNECTION_OK ||
        PQtransactionStatus(connection_) == PQTRANS_UNKNOWN;
    if (no_server_outcome) {
      Quarantine(
          ConnectionState::kCommitOutcomeUnknown,
          "database COMMIT outcome is ambiguous; reconciliation required",
          "");
    }

    const bool clean = CleanupAfterDefiniteFailure();
    connection_ = nullptr;
    throw ExecutionError(clean
                             ? "database commit failed"
                             : "database commit failed; connection quarantined",
                         sqlstate == nullptr ? "" : sqlstate,
                         false,
                         !clean);
  }

 private:
  bool CleanupAfterDefiniteFailure() {
    if (PQstatus(connection_) != CONNECTION_OK) {
      *state_ = ConnectionState::kQuarantined;
      return false;
    }
    const PGTransactionStatusType status = PQtransactionStatus(connection_);
    if (status == PQTRANS_UNKNOWN) {
      *state_ = ConnectionState::kQuarantined;
      return false;
    }
    if (status != PQTRANS_IDLE) {
      *state_ = ConnectionState::kTransactionAborted;
      Result rollback(PQexec(connection_, "ROLLBACK"));
      if (rollback == nullptr ||
          PQresultStatus(rollback.get()) != PGRES_COMMAND_OK ||
          PQstatus(connection_) != CONNECTION_OK ||
          PQtransactionStatus(connection_) != PQTRANS_IDLE) {
        *state_ = ConnectionState::kQuarantined;
        return false;
      }
    }
    if (PQtransactionStatus(connection_) != PQTRANS_IDLE) {
      *state_ = ConnectionState::kQuarantined;
      return false;
    }
    *state_ = ConnectionState::kReady;
    return true;
  }

  [[noreturn]] void Quarantine(ConnectionState state,
                               const std::string& reason,
                               const std::string& sqlstate) {
    *state_ = state == ConnectionState::kCommitOutcomeUnknown
                  ? ConnectionState::kCommitOutcomeUnknown
                  : ConnectionState::kQuarantined;
    connection_ = nullptr;
    throw ExecutionError(reason, sqlstate, true, true);
  }

  PGconn* connection_;
  ConnectionState* state_;
};

int64_t NowUtcNs() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

std::string Text(const Json::Object& values) {
  return Json::ObjectValue(values).Dump();
}

Json ParseStoredJson(const std::string& text, const char* what) {
  Json parsed;
  std::string error;
  if (!Json::Parse(text, &parsed, &error) ||
      parsed.type() != Json::Type::kObject)
    Fail(std::string("stored ") + what + " JSON is malformed");
  return parsed;
}

std::string Column(PGresult* result, int row, int column) {
  const char* value = PQgetvalue(result, row, column);
  return value == nullptr ? "" : std::string(value);
}

uint64_t U64(PGresult* result, int row, int column) {
  const std::string value = Column(result, row, column);
  uint64_t parsed = 0;
  const auto conversion =
      std::from_chars(value.data(), value.data() + value.size(), parsed);
  if (value.empty() || conversion.ec != std::errc() ||
      conversion.ptr != value.data() + value.size())
    Fail("database unsigned integer is malformed");
  return parsed;
}

int64_t I64(PGresult* result, int row, int column) {
  const std::string value = Column(result, row, column);
  int64_t parsed = 0;
  const auto conversion =
      std::from_chars(value.data(), value.data() + value.size(), parsed);
  if (value.empty() || conversion.ec != std::errc() ||
      conversion.ptr != value.data() + value.size())
    Fail("database integer is malformed");
  return parsed;
}

class Runner {
 public:
  explicit Runner(PGconn* connection) : connection_(connection) {
  }

  void ConfigureSession(const std::string& application_name) {
    if (application_name.empty() || application_name.size() > 128)
      Fail("PostgreSQL application name is invalid");
    Execute("SELECT set_config('application_name',$1,false)",
            {application_name},
            PGRES_TUPLES_OK);
    Execute("SET synchronous_commit=ON", {}, PGRES_COMMAND_OK);
    Execute("SET default_transaction_isolation='serializable'",
            {},
            PGRES_COMMAND_OK);
    Execute("SET lock_timeout='5s'", {}, PGRES_COMMAND_OK);
    Execute("SET statement_timeout='15s'", {}, PGRES_COMMAND_OK);
    Execute(
        "SET idle_in_transaction_session_timeout='30s'", {}, PGRES_COMMAND_OK);
  }

  void Run(ExecutionSchemaMode mode) {
    switch (mode) {
      case ExecutionSchemaMode::kMigrate:
        Migrate();
        return;
      case ExecutionSchemaMode::kVerifyOnly:
        VerifyCurrent();
        return;
    }
    Fail("PostgreSQL execution schema mode is invalid");
  }

 private:
  PGconn* connection_;
  ConnectionState state_ = ConnectionState::kReady;

  static const std::vector<std::string>& OwnershipStatements() {
    static const std::vector<std::string> statements = [] {
      std::vector<std::string> out;
      for (const char* column : {"account_id TEXT",
                                 "legal_entity TEXT",
                                 "broker TEXT",
                                 "venue TEXT",
                                 "segment TEXT",
                                 "currency TEXT",
                                 "route_permission_sha256 TEXT"}) {
        out.push_back(
            std::string("ALTER TABLE execution.reservations ADD COLUMN IF "
                        "NOT EXISTS ") +
            column);
      }
      return out;
    }();
    return statements;
  }

  static std::string MigrationChecksum(
      const std::vector<std::string>& statements) {
    std::string sql;
    for (const auto& statement : statements)
      sql += statement + ";\n";
    return quant::Sha256Hex(sql);
  }

  static const std::vector<std::string>& IntegrityStatements() {
    static const std::vector<std::string> statements = {
        std::string("ALTER TABLE execution.orders ADD COLUMN IF NOT EXISTS ") +
            "route_permission_sha256 TEXT",
        std::string("ALTER TABLE execution.orders ADD COLUMN IF NOT EXISTS ") +
            "risk_authorization_sha256 TEXT",
        std::string("ALTER TABLE execution.outbox ADD COLUMN IF NOT EXISTS ") +
            "route_permission_sha256 TEXT",
        std::string("ALTER TABLE execution.outbox ADD COLUMN IF NOT EXISTS ") +
            "risk_authorization_sha256 TEXT",
        std::string(
            "ALTER TABLE execution.reservations ADD COLUMN IF NOT EXISTS ") +
            "account_id TEXT",
        std::string(
            "ALTER TABLE execution.reservations ADD COLUMN IF NOT EXISTS ") +
            "legal_entity TEXT",
        std::string(
            "ALTER TABLE execution.reservations ADD COLUMN IF NOT EXISTS ") +
            "broker TEXT",
        std::string(
            "ALTER TABLE execution.reservations ADD COLUMN IF NOT EXISTS ") +
            "venue TEXT",
        std::string(
            "ALTER TABLE execution.reservations ADD COLUMN IF NOT EXISTS ") +
            "segment TEXT",
        std::string(
            "ALTER TABLE execution.reservations ADD COLUMN IF NOT EXISTS ") +
            "currency TEXT",
        std::string(
            "ALTER TABLE execution.reservations ADD COLUMN IF NOT EXISTS ") +
            "route_permission_sha256 TEXT",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_order_fk FOREIGN KEY(proposal_id) REFERENCES " +
            "execution.orders(proposal_id) ON DELETE RESTRICT ON UPDATE "
            "RESTRICT " +
            "NOT VALID",
        std::string(
            "ALTER TABLE execution.outbox ADD CONSTRAINT outbox_order_fk ") +
            "FOREIGN KEY(proposal_id) REFERENCES "
            "execution.orders(proposal_id) " +
            "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID",
        std::string("ALTER TABLE execution.orders ADD CONSTRAINT ") +
            "orders_authorization_digest_format CHECK(command_sha256 ~ " +
            "'^[0-9a-f]{64}$' AND route_permission_sha256 ~ '^[0-9a-f]{64}$' " +
            "AND risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID",
        std::string("ALTER TABLE execution.outbox ADD CONSTRAINT ") +
            "outbox_authorization_digest_format CHECK(command_sha256 ~ " +
            "'^[0-9a-f]{64}$' AND route_permission_sha256 ~ '^[0-9a-f]{64}$' " +
            "AND risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID",
        std::string(
            "ALTER TABLE execution.orders ADD CONSTRAINT orders_state_valid ") +
            "CHECK(status IN " +
            "('COMMITTED','DISPATCHING','ACKNOWLEDGED','REJECTED','UNKNOWN') " +
            "AND fencing_epoch > 0 AND journal_sequence >= 0 AND " +
            "dispatch_attempts >= 0) NOT VALID",
        std::string(
            "ALTER TABLE execution.outbox ADD CONSTRAINT outbox_state_valid ") +
            "CHECK(status IN " +
            "('COMMITTED','DISPATCHING','ACKNOWLEDGED','REJECTED','UNKNOWN') " +
            "AND fencing_epoch > 0 AND journal_sequence >= 0 AND " +
            "dispatch_attempts >= 0) NOT VALID",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_ownership_required CHECK(account_id IS NOT NULL "
            "AND " +
            "legal_entity IS NOT NULL AND broker IS NOT NULL AND venue IS "
            "NOT " +
            "NULL AND segment IS NOT NULL AND currency = 'INR' AND " +
            "route_permission_sha256 ~ '^[0-9a-f]{64}$' AND amount_paise > 0 " +
            "AND expires_at_utc_ns > 0) NOT VALID",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_state_valid CHECK(status IN "
            "('RESERVED','RELEASED')) " +
            "NOT VALID",
    };
    return statements;
  }

  static const std::vector<std::string>& NullSafeStatements() {
    static const std::vector<std::string> statements = {
        "ALTER TABLE execution.orders ADD COLUMN IF NOT EXISTS "
        "external_correlation_id TEXT",
        "ALTER TABLE execution.orders ADD CONSTRAINT "
        "orders_authorization_digest_required CHECK(command_sha256 IS NOT NULL "
        "AND command_sha256 ~ '^[0-9a-f]{64}$' AND route_permission_sha256 IS "
        "NOT NULL AND route_permission_sha256 ~ '^[0-9a-f]{64}$' AND "
        "risk_authorization_sha256 IS NOT NULL AND risk_authorization_sha256 ~ "
        "'^[0-9a-f]{64}$') NOT VALID",
        "ALTER TABLE execution.outbox ADD CONSTRAINT "
        "outbox_authorization_digest_required CHECK(command_sha256 IS NOT NULL "
        "AND command_sha256 ~ '^[0-9a-f]{64}$' AND route_permission_sha256 IS "
        "NOT NULL AND route_permission_sha256 ~ '^[0-9a-f]{64}$' AND "
        "risk_authorization_sha256 IS NOT NULL AND risk_authorization_sha256 ~ "
        "'^[0-9a-f]{64}$') NOT VALID",
        "ALTER TABLE execution.reservations ADD CONSTRAINT "
        "reservations_ownership_nonempty CHECK(currency IS NOT NULL AND "
        "currency = 'INR' AND route_permission_sha256 IS NOT NULL AND "
        "route_permission_sha256 ~ '^[0-9a-f]{64}$' AND authorization_id IS "
        "NOT NULL AND btrim(authorization_id) <> '' AND proposal_id IS NOT "
        "NULL "
        "AND btrim(proposal_id) <> '' AND account_id IS NOT NULL AND "
        "btrim(account_id) <> '' AND legal_entity IS NOT NULL AND "
        "btrim(legal_entity) <> '' AND broker IS NOT NULL AND btrim(broker) <> "
        "'' AND venue IS NOT NULL AND btrim(venue) <> '' AND segment IS NOT "
        "NULL AND btrim(segment) <> '') NOT VALID",
    };
    return statements;
  }

  static const std::vector<std::string>& ConsumptionStatements() {
    static const std::vector<std::string> statements = {
        "CREATE TABLE IF NOT EXISTS execution.risk_authorization_consumptions("
        "replay_scope TEXT PRIMARY KEY,proposal_id TEXT NOT NULL UNIQUE "
        "REFERENCES execution.orders(proposal_id),authorization_id TEXT NOT "
        "NULL,"
        "command_sha256 TEXT NOT NULL,consumed_at_utc_ns BIGINT NOT NULL,"
        "CHECK(length(replay_scope) BETWEEN 1 AND 1024),"
        "CHECK(length(command_sha256)=64),CHECK(consumed_at_utc_ns>0))"};
    return statements;
  }

  static const std::vector<std::string>& AccountSnapshotStatements() {
    static const std::vector<std::string> statements = {
        "CREATE TABLE IF NOT EXISTS execution.account_snapshots("
        "legal_entity TEXT NOT NULL,account_id TEXT NOT NULL,broker TEXT NOT "
        "NULL,"
        "snapshot_version TEXT NOT NULL,snapshot_sha256 TEXT NOT NULL,"
        "captured_at_utc_ns BIGINT NOT NULL,updated_at_utc_ns BIGINT NOT NULL,"
        "PRIMARY KEY(legal_entity,account_id,broker),"
        "CHECK(length(snapshot_version) BETWEEN 1 AND 256),"
        "CHECK(length(snapshot_sha256)=64),CHECK(captured_at_utc_ns>0),"
        "CHECK(updated_at_utc_ns>=captured_at_utc_ns))"};
    return statements;
  }

  static const std::vector<std::string>& RecoveryStatements() {
    static const std::vector<std::string> statements = {
        std::string("ALTER TABLE execution.outbox ADD COLUMN IF NOT EXISTS ") +
            "dispatch_attempt_id TEXT",
        std::string("ALTER TABLE execution.outbox ADD COLUMN IF NOT EXISTS ") +
            "recovery_token_sha256 TEXT",
        std::string("ALTER TABLE execution.outbox ADD COLUMN IF NOT EXISTS ") +
            "lease_expires_at_utc_ns BIGINT",
        std::string("ALTER TABLE execution.outbox ADD COLUMN IF NOT EXISTS ") +
            "heartbeat_at_utc_ns BIGINT",
        std::string("CREATE UNIQUE INDEX IF NOT EXISTS "
                    "outbox_dispatch_attempt_unique ") +
            "ON execution.outbox(dispatch_attempt_id) " +
            "WHERE dispatch_attempt_id IS NOT NULL"};
    return statements;
  }

  static const std::vector<std::string>& LifecycleStatements() {
    static const std::vector<std::string> statements = {
        std::string("DO $$ BEGIN IF to_regclass('execution.ledger_postings') "
                    "IS NOT NULL ") +
            "THEN " +
            "EXECUTE 'SELECT 1 FROM execution.ledger_postings LIMIT 1'; IF "
            "FOUND " +
            "THEN " +
            "RAISE EXCEPTION 'legacy ledger postings require an explicit "
            "audited " +
            "import'; END IF; END IF; END $$",
        "DROP TABLE IF EXISTS execution.ledger_postings",
        std::string(
            "ALTER TABLE execution.reservations DROP CONSTRAINT IF EXISTS ") +
            "reservations_amount_paise_check",
        std::string(
            "ALTER TABLE execution.reservations DROP CONSTRAINT IF EXISTS ") +
            "reservations_amount_nonnegative",
        std::string(
            "ALTER TABLE execution.reservations DROP CONSTRAINT IF EXISTS ") +
            "reservations_ownership_required",
        std::string(
            "ALTER TABLE execution.reservations DROP CONSTRAINT IF EXISTS ") +
            "reservations_ownership_nonempty",
        std::string(
            "ALTER TABLE execution.reservations DROP CONSTRAINT IF EXISTS ") +
            "reservations_state_valid",
        std::string("ALTER TABLE execution.orders DROP CONSTRAINT IF EXISTS ") +
            "orders_state_valid",
        std::string("ALTER TABLE execution.outbox DROP CONSTRAINT IF EXISTS ") +
            "outbox_state_valid",
        std::string("ALTER TABLE execution.reservations RENAME COLUMN "
                    "amount_paise TO ") +
            "reserved_cash_paise",
        std::string("ALTER TABLE execution.reservations ADD COLUMN "
                    "remaining_cash_paise ") +
            "BIGINT",
        std::string("ALTER TABLE execution.reservations ADD COLUMN "
                    "reserved_quantity ") +
            "BIGINT",
        std::string("ALTER TABLE execution.reservations ADD COLUMN "
                    "remaining_quantity ") +
            "BIGINT",
        std::string("UPDATE execution.reservations r SET reserved_quantity=") +
            "(o.authorization_json::jsonb->>'reservation_sell_quantity')::"
            "BIGINT," +
            "remaining_cash_paise=CASE WHEN r.status='RESERVED' THEN " +
            "r.reserved_cash_paise ELSE 0 END,remaining_quantity=CASE WHEN " +
            "r.status='RESERVED' THEN (o.authorization_json::jsonb->>" +
            "'reservation_sell_quantity')::BIGINT ELSE 0 END FROM "
            "execution.orders " +
            "o " + "WHERE o.proposal_id=r.proposal_id",
        std::string("ALTER TABLE execution.reservations ALTER COLUMN "
                    "remaining_cash_paise ") +
            "SET NOT NULL",
        std::string("ALTER TABLE execution.reservations ALTER COLUMN "
                    "reserved_quantity SET ") +
            "NOT NULL",
        std::string("ALTER TABLE execution.reservations ALTER COLUMN "
                    "remaining_quantity ") +
            "SET NOT NULL",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_ownership_valid CHECK(authorization_id IS NOT NULL "
            "AND " +
            "btrim(authorization_id)<>'' AND proposal_id IS NOT NULL AND " +
            "btrim(proposal_id)<>'' AND account_id IS NOT NULL AND " +
            "btrim(account_id)<>'' AND legal_entity IS NOT NULL AND " +
            "btrim(legal_entity)<>'' AND broker IS NOT NULL AND "
            "btrim(broker)<>'' " +
            "AND venue IS NOT NULL AND btrim(venue)<>'' AND segment IS NOT "
            "NULL " +
            "AND " +
            "btrim(segment)<>'' AND currency IS NOT NULL AND currency='INR' "
            "AND " +
            "route_permission_sha256 IS NOT NULL AND route_permission_sha256 "
            "~ " +
            "'^[0-9a-f]{64}$' AND expires_at_utc_ns>0)",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_state_valid CHECK(status IN ('RESERVED','RELEASED'))",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_cash_valid CHECK(reserved_cash_paise>=0 AND " +
            "remaining_cash_paise>=0 AND "
            "remaining_cash_paise<=reserved_cash_paise " +
            "AND (status='RESERVED' OR remaining_cash_paise=0))",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_quantity_valid CHECK(reserved_quantity>=0 AND " +
            "remaining_quantity>=0 AND remaining_quantity<=reserved_quantity "
            "AND " +
            "(status='RESERVED' OR remaining_quantity=0))",
        std::string("ALTER TABLE execution.reservations ADD CONSTRAINT ") +
            "reservations_dimension_valid CHECK((reserved_cash_paise>0 AND " +
            "reserved_quantity=0) OR (reserved_cash_paise=0 AND " +
            "reserved_quantity>0))",
        std::string("ALTER TABLE execution.orders ADD COLUMN execution_status "
                    "TEXT NOT ") +
            "NULL " + "DEFAULT 'UNFILLED'",
        std::string(
            "ALTER TABLE execution.orders ADD CONSTRAINT orders_state_valid ") +
            "CHECK(status IN "
            "('COMMITTED','DISPATCHING','ACKNOWLEDGED','REJECTED'," +
            "'UNKNOWN','EXPIRED') AND execution_status IN " +
            "('UNFILLED','PARTIALLY_FILLED','FILLED') AND fencing_epoch>0 "
            "AND " +
            "journal_sequence>=0 AND dispatch_attempts>=0 AND "
            "filled_quantity>=0 " +
            "AND ((execution_status='UNFILLED' AND filled_quantity=0 AND " +
            "average_fill_price_paise IS NULL) OR (execution_status IN " +
            "('PARTIALLY_FILLED','FILLED') AND filled_quantity>0 AND " +
            "average_fill_price_paise IS NOT NULL)))",
        std::string(
            "ALTER TABLE execution.outbox ADD CONSTRAINT outbox_state_valid ") +
            "CHECK(status IN "
            "('COMMITTED','DISPATCHING','ACKNOWLEDGED','REJECTED'," +
            "'UNKNOWN','EXPIRED') AND fencing_epoch>0 AND journal_sequence>=0 "
            "AND " +
            "dispatch_attempts>=0)",
        std::string(
            "ALTER TABLE execution.execution_ids ADD COLUMN IF NOT EXISTS ") +
            "fill_sha256 TEXT",
        std::string(
            "ALTER TABLE execution.execution_ids ADD COLUMN IF NOT EXISTS ") +
            "entry_id TEXT",
        std::string("ALTER TABLE execution.execution_ids ADD CONSTRAINT ") +
            "execution_ids_evidence_complete CHECK(fill_sha256 IS NOT NULL "
            "AND " +
            "fill_sha256 ~ '^[0-9a-f]{64}$' AND entry_id IS NOT NULL AND " +
            "entry_id ~ '^[0-9a-f]{64}$') NOT VALID",
        std::string("CREATE UNIQUE INDEX IF NOT EXISTS "
                    "execution_accounting_entry_unique ") +
            "ON execution.execution_ids(entry_id) WHERE entry_id IS NOT NULL",
        std::string(
            "CREATE TABLE IF NOT EXISTS execution.accounting_entries(") +
            "entry_id TEXT PRIMARY KEY,broker TEXT NOT NULL,execution_id TEXT "
            "NOT " +
            "NULL," +
            "proposal_id TEXT NOT NULL REFERENCES "
            "execution.orders(proposal_id)," +
            "fill_sha256 TEXT NOT NULL,gross_paise BIGINT NOT NULL," +
            "fill_json TEXT NOT NULL,entry_sha256 TEXT NOT NULL," +
            "created_at_utc_ns BIGINT NOT NULL,UNIQUE(broker,execution_id)," +
            "CHECK(gross_paise>0),CHECK(fill_sha256 ~ '^[0-9a-f]{64}$')," +
            "CHECK(entry_sha256 ~ "
            "'^[0-9a-f]{64}$'),CHECK(created_at_utc_ns>0))",
        std::string("ALTER TABLE execution.execution_ids ADD CONSTRAINT ") +
            "execution_ids_entry_fk " +
            "FOREIGN KEY(broker,execution_id) REFERENCES " +
            "execution.accounting_entries(broker,execution_id) ON DELETE "
            "RESTRICT " +
            "ON UPDATE RESTRICT NOT VALID",
        std::string("ALTER TABLE execution.execution_ids ADD CONSTRAINT ") +
            "execution_ids_order_fk " +
            "FOREIGN KEY(proposal_id) REFERENCES "
            "execution.orders(proposal_id) " +
            "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID",
        std::string("ALTER TABLE execution.execution_ids ADD CONSTRAINT ") +
            "execution_ids_entry_id_fk " + "FOREIGN KEY(entry_id) REFERENCES " +
            "execution.accounting_entries(entry_id) " +
            "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID",
        std::string(
            "CREATE TABLE IF NOT EXISTS execution.accounting_postings(") +
            "entry_id TEXT NOT NULL REFERENCES " +
            "execution.accounting_entries(entry_id) " +
            "ON DELETE RESTRICT ON UPDATE RESTRICT,ordinal BIGINT NOT NULL," +
            "posting_id TEXT NOT NULL UNIQUE,role TEXT NOT NULL,account TEXT "
            "NOT " +
            "NULL," +
            "unit_kind TEXT NOT NULL,unit TEXT NOT NULL,posting_type TEXT NOT "
            "NULL," +
            "amount BIGINT NOT NULL CHECK(amount>0),PRIMARY "
            "KEY(entry_id,ordinal)," +
            "CHECK(ordinal>=0),CHECK(posting_id ~ '^[0-9a-f]{64}$')," +
            "CHECK(unit_kind IN ('CURRENCY','INSTRUMENT_QUANTITY'))," +
            "CHECK(posting_type IN ('DEBIT','CREDIT')))",
        std::string(
            "CREATE TABLE IF NOT EXISTS execution.broker_execution_evidence(") +
            "entry_id TEXT PRIMARY KEY REFERENCES " +
            "execution.accounting_entries(entry_id) " +
            "ON DELETE RESTRICT ON UPDATE RESTRICT,raw_evidence_json TEXT NOT "
            "NULL," +
            "raw_evidence_sha256 TEXT NOT NULL,verifier_id TEXT NOT NULL," +
            "CHECK(length(raw_evidence_json) BETWEEN 2 AND 65536)," +
            "CHECK(raw_evidence_sha256 ~ '^[0-9a-f]{64}$')," +
            "CHECK(length(verifier_id) BETWEEN 1 AND 256))"};
    return statements;
  }

  static const std::vector<std::string>& JournalIntegrityStatements() {
    static const std::vector<std::string> statements = {
        std::string(
            "ALTER TABLE execution.journal_events ADD COLUMN IF NOT EXISTS ") +
            "hash_version BIGINT",
        std::string(
            "UPDATE execution.journal_events SET hash_version=1 WHERE ") +
            "hash_version IS NULL",
        std::string("ALTER TABLE execution.journal_events ALTER COLUMN "
                    "hash_version SET ") +
            "DEFAULT 2",
        std::string("ALTER TABLE execution.journal_events ALTER COLUMN "
                    "hash_version SET ") +
            "NOT NULL",
        std::string("CREATE TABLE execution.journal_heads(stream_id TEXT "
                    "PRIMARY KEY,") +
            "last_sequence BIGINT NOT NULL,last_record_hash TEXT NOT NULL," +
            "last_hash_version BIGINT NOT NULL,updated_at_utc_ns BIGINT NOT "
            "NULL)",
        std::string("CREATE TABLE execution.aggregate_heads(aggregate_id TEXT "
                    "PRIMARY KEY,") +
            "last_aggregate_version BIGINT NOT NULL,last_event_sequence "
            "BIGINT " +
            "NOT NULL)",
        std::string(
            "INSERT INTO execution.journal_heads(stream_id,last_sequence,") +
            "last_record_hash,last_hash_version,updated_at_utc_ns) SELECT " +
            "'execution',COALESCE((SELECT sequence FROM "
            "execution.journal_events " +
            "ORDER BY sequence DESC LIMIT 1),0),COALESCE((SELECT record_hash "
            "FROM " +
            "execution.journal_events ORDER BY sequence DESC LIMIT 1)," +
            "repeat('0',64)),1,COALESCE((SELECT recorded_at_utc_ns FROM " +
            "execution.journal_events ORDER BY sequence DESC LIMIT 1),0)",
        std::string("INSERT INTO execution.aggregate_heads(aggregate_id,") +
            "last_aggregate_version,last_event_sequence) SELECT aggregate_id," +
            "MAX(aggregate_version),MAX(sequence) FROM "
            "execution.journal_events " +
            "GROUP BY aggregate_id",
        std::string("ALTER TABLE execution.journal_heads ADD CONSTRAINT ") +
            "journal_heads_state_valid CHECK(stream_id='execution' AND " +
            "last_sequence >= 0 AND last_record_hash ~ '^[0-9a-f]{64}$' AND " +
            "last_hash_version IN(1,2))",
        std::string("ALTER TABLE execution.aggregate_heads ADD CONSTRAINT ") +
            "aggregate_heads_state_valid CHECK(last_aggregate_version > 0 "
            "AND " +
            "last_event_sequence > 0)",
        std::string("ALTER TABLE execution.journal_events ADD CONSTRAINT ") +
            "journal_hash_version_valid CHECK(hash_version IN(1,2))",
    };
    return statements;
  }

  Result Execute(const std::string& sql,
                 const std::vector<std::string>& parameters,
                 ExecStatusType expected) const {
    std::vector<const char*> values;
    values.reserve(parameters.size());
    for (const auto& value : parameters)
      values.push_back(value.c_str());
    Result result(PQexecParams(connection_,
                               sql.c_str(),
                               static_cast<int>(parameters.size()),
                               nullptr,
                               values.data(),
                               nullptr,
                               nullptr,
                               0));
    if (result == nullptr || PQresultStatus(result.get()) != expected) {
      const char* state =
          result == nullptr
              ? nullptr
              : PQresultErrorField(result.get(), PG_DIAG_SQLSTATE);
      const std::string operation = sql.substr(0, sql.find_first_of("\r\n"));
      throw ExecutionError(
          "PostgreSQL command failed (sqlstate=" +
              std::string(state == nullptr ? "unknown" : state) +
              ", operation=" + operation + ")",
          state == nullptr ? "" : state);
    }
    return result;
  }

  void Migrate() {
    Execute("SELECT pg_advisory_lock(hashtext($1))",
            {"nirnay.execution.schema.migration"},
            PGRES_TUPLES_OK);
    Execute("CREATE SCHEMA IF NOT EXISTS execution", {}, PGRES_COMMAND_OK);
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.schema_migrations("
        "version BIGINT PRIMARY KEY,checksum TEXT NOT NULL,applied_at_utc_ns "
        "BIGINT NOT NULL)",
        {},
        PGRES_COMMAND_OK);
    constexpr const char* checksum = "execution-v1-2026-12-07";
    auto existing = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=1",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(existing.get()) != 0) {
      if (Column(existing.get(), 0, 0) != checksum)
        Fail("PostgreSQL schema migration checksum mismatch");
    } else {
      Execute(
          "INSERT INTO "
          "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
          "VALUES(1,$1,$2)",
          {checksum,
           std::to_string(
               std::chrono::duration_cast<std::chrono::nanoseconds>(
                   std::chrono::system_clock::now().time_since_epoch())
                   .count())},
          PGRES_COMMAND_OK);
    }
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.orders("
        "proposal_id TEXT PRIMARY KEY,client_order_id TEXT NOT NULL UNIQUE,"
        "command_sha256 TEXT NOT NULL UNIQUE,proposal_json TEXT NOT NULL,"
        "permission_json TEXT NOT NULL,authorization_json TEXT NOT NULL,"
        "status TEXT NOT NULL,journal_sequence BIGINT NOT NULL,"
        "fencing_epoch BIGINT NOT NULL,dispatch_attempts BIGINT NOT NULL "
        "DEFAULT 0,"
        "route_permission_sha256 TEXT,risk_authorization_sha256 TEXT,"
        "broker_order_id TEXT,filled_quantity BIGINT NOT NULL DEFAULT 0,"
        "average_fill_price_paise TEXT,updated_at_utc_ns BIGINT NOT NULL)",
        {},
        PGRES_COMMAND_OK);
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.reservations("
        "authorization_id TEXT PRIMARY KEY,proposal_id TEXT NOT NULL UNIQUE,"
        "amount_paise BIGINT NOT NULL CHECK(amount_paise > 0),"
        "status TEXT NOT NULL,expires_at_utc_ns BIGINT NOT NULL,"
        "account_id TEXT,legal_entity TEXT,broker TEXT,venue TEXT,"
        "segment TEXT,currency TEXT,route_permission_sha256 TEXT)",
        {},
        PGRES_COMMAND_OK);
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.outbox("
        "proposal_id TEXT PRIMARY KEY,client_order_id TEXT NOT NULL UNIQUE,"
        "command_sha256 TEXT NOT NULL UNIQUE,journal_sequence BIGINT NOT NULL,"
        "fencing_epoch BIGINT NOT NULL,status TEXT NOT NULL,"
        "dispatch_attempts BIGINT NOT NULL DEFAULT 0,"
        "worker_id TEXT,updated_at_utc_ns BIGINT NOT NULL,"
        "route_permission_sha256 TEXT,risk_authorization_sha256 TEXT)",
        {},
        PGRES_COMMAND_OK);

    for (const char* table : {"execution.orders", "execution.outbox"}) {
      Execute(std::string("ALTER TABLE ") + table +
                  " ADD COLUMN IF NOT EXISTS route_permission_sha256 TEXT",
              {},
              PGRES_COMMAND_OK);
      Execute(std::string("ALTER TABLE ") + table +
                  " ADD COLUMN IF NOT EXISTS risk_authorization_sha256 TEXT",
              {},
              PGRES_COMMAND_OK);
    }

    std::string ownership_sql;
    for (const auto& statement : OwnershipStatements()) {
      Execute(statement, {}, PGRES_COMMAND_OK);
      ownership_sql += statement + ";\n";
    }

    const std::string ownership_checksum = quant::Sha256Hex(ownership_sql);
    auto ownership_migration = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=2",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(ownership_migration.get()) != 0) {
      if (Column(ownership_migration.get(), 0, 0) != ownership_checksum)
        Fail("PostgreSQL ownership migration checksum mismatch");
    } else {
      Execute(
          "INSERT INTO "
          "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
          "VALUES(2,$1,$2)",
          {ownership_checksum, std::to_string(NowUtcNs())},
          PGRES_COMMAND_OK);
    }

    const auto& integrity_statements = IntegrityStatements();
    std::string integrity_sql;
    for (const auto& statement : integrity_statements)
      integrity_sql += statement + ";\n";
    const std::string integrity_checksum = quant::Sha256Hex(integrity_sql);
    auto integrity_migration = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=3",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(integrity_migration.get()) != 0) {
      if (Column(integrity_migration.get(), 0, 0) != integrity_checksum)
        Fail("PostgreSQL integrity migration checksum mismatch");
    } else {
      Transaction migration(connection_, &state_);
      Execute("BEGIN", {}, PGRES_COMMAND_OK);
      for (const auto& statement : integrity_statements)
        Execute(statement, {}, PGRES_COMMAND_OK);
      Execute(
          "INSERT INTO "
          "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
          "VALUES(3,$1,$2)",
          {integrity_checksum, std::to_string(NowUtcNs())},
          PGRES_COMMAND_OK);
      migration.Commit();
    }

    const auto& null_safe_statements = NullSafeStatements();
    std::string null_safe_sql;
    for (const auto& statement : null_safe_statements)
      null_safe_sql += statement + ";\n";
    const std::string null_safe_checksum = quant::Sha256Hex(null_safe_sql);
    auto null_safe_migration = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=4",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(null_safe_migration.get()) != 0) {
      if (Column(null_safe_migration.get(), 0, 0) != null_safe_checksum)
        Fail("PostgreSQL NULL-safety migration checksum mismatch");
    } else {
      Transaction migration(connection_, &state_);
      Execute("BEGIN", {}, PGRES_COMMAND_OK);
      for (const auto& statement : null_safe_statements)
        Execute(statement, {}, PGRES_COMMAND_OK);
      Execute(
          "INSERT INTO "
          "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
          "VALUES(4,$1,$2)",
          {null_safe_checksum, std::to_string(NowUtcNs())},
          PGRES_COMMAND_OK);
      migration.Commit();
    }
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.journal_events("
        "sequence BIGINT PRIMARY KEY,event_id TEXT NOT NULL UNIQUE,"
        "aggregate_id TEXT NOT NULL,aggregate_version BIGINT NOT NULL,"
        "event_type TEXT NOT NULL,payload_json TEXT NOT NULL,"
        "previous_hash TEXT NOT NULL,record_hash TEXT NOT NULL UNIQUE,"
        "recorded_at_utc_ns BIGINT NOT NULL)",
        {},
        PGRES_COMMAND_OK);
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.execution_ids("
        "broker TEXT NOT NULL,execution_id TEXT NOT NULL,proposal_id TEXT NOT "
        "NULL,"
        "created_at_utc_ns BIGINT NOT NULL,PRIMARY KEY(broker,execution_id))",
        {},
        PGRES_COMMAND_OK);
    MigrateJournalIntegrity();
    const auto& consumption_statements = ConsumptionStatements();
    std::string consumption_sql;
    for (const auto& statement : consumption_statements)
      consumption_sql += statement + ";\n";
    const std::string consumption_checksum = quant::Sha256Hex(consumption_sql);
    auto consumption_migration = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=6",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(consumption_migration.get()) != 0) {
      if (Column(consumption_migration.get(), 0, 0) != consumption_checksum)
        Fail("PostgreSQL risk-consumption migration checksum mismatch");
    } else {
      Transaction migration(connection_, &state_);
      Execute("BEGIN", {}, PGRES_COMMAND_OK);
      for (const auto& statement : consumption_statements)
        Execute(statement, {}, PGRES_COMMAND_OK);
      Execute(
          "INSERT INTO "
          "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
          "VALUES(6,$1,$2)",
          {consumption_checksum, std::to_string(NowUtcNs())},
          PGRES_COMMAND_OK);
      migration.Commit();
    }
    const auto& account_snapshot_statements = AccountSnapshotStatements();
    std::string account_snapshot_sql;
    for (const auto& statement : account_snapshot_statements)
      account_snapshot_sql += statement + ";\n";
    const std::string account_snapshot_checksum =
        quant::Sha256Hex(account_snapshot_sql);
    auto account_snapshot_migration = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=7",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(account_snapshot_migration.get()) != 0) {
      if (Column(account_snapshot_migration.get(), 0, 0) !=
          account_snapshot_checksum)
        Fail("PostgreSQL account-snapshot migration checksum mismatch");
    } else {
      Transaction migration(connection_, &state_);
      Execute("BEGIN", {}, PGRES_COMMAND_OK);
      for (const auto& statement : account_snapshot_statements)
        Execute(statement, {}, PGRES_COMMAND_OK);
      Execute(
          "INSERT INTO "
          "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
          "VALUES(7,$1,$2)",
          {account_snapshot_checksum, std::to_string(NowUtcNs())},
          PGRES_COMMAND_OK);
      migration.Commit();
    }
    const auto& recovery_statements = RecoveryStatements();
    std::string recovery_sql;
    for (const auto& statement : recovery_statements)
      recovery_sql += statement + ";\n";
    const std::string recovery_checksum = quant::Sha256Hex(recovery_sql);
    auto recovery_migration = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=8",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(recovery_migration.get()) != 0) {
      if (Column(recovery_migration.get(), 0, 0) != recovery_checksum)
        Fail("PostgreSQL dispatch-recovery migration checksum mismatch");
    } else {
      Transaction migration(connection_, &state_);
      Execute("BEGIN", {}, PGRES_COMMAND_OK);
      for (const auto& statement : recovery_statements)
        Execute(statement, {}, PGRES_COMMAND_OK);
      Execute(std::string("INSERT INTO ") +
                  "execution.schema_migrations(version,checksum,applied_at_utc_"
                  "ns) " +
                  "VALUES(8,$1,$2)",
              {recovery_checksum, std::to_string(NowUtcNs())},
              PGRES_COMMAND_OK);
      migration.Commit();
    }

    auto lifecycle_prior = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=9",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(lifecycle_prior.get()) == 0) {
      auto legacy_orders = Execute(
          std::string("SELECT COUNT(*) FROM execution.orders o JOIN "
                      "execution.reservations ") +
              "r " + "USING(proposal_id) WHERE " + "NOT " +
              "jsonb_exists(o.proposal_json::jsonb,'instrument_resolution_"
              "proof') " +
              "OR NOT " +
              "jsonb_exists(o.proposal_json::jsonb,'provider_instrument_id') " +
              "OR NOT jsonb_exists(o.proposal_json::jsonb,'market_date') " +
              "OR NOT "
              "jsonb_exists(o.authorization_json::jsonb,'signed_artifact') " +
              "OR NOT " +
              "jsonb_exists(o.authorization_json::jsonb,'reservation_cash_"
              "paise') " +
              "OR NOT " +
              "jsonb_exists(o.authorization_json::jsonb,'reservation_sell_"
              "quantity'" +
              ") " + "OR o.route_permission_sha256 IS NULL OR " +
              "o.risk_authorization_sha256 IS NULL OR r.account_id IS NULL "
              "OR " +
              "r.legal_entity IS NULL OR r.broker IS NULL OR r.venue IS NULL "
              "OR " +
              "r.segment IS NULL OR r.currency IS NULL OR " +
              "r.route_permission_sha256 IS NULL",
          {},
          PGRES_TUPLES_OK);
      if (U64(legacy_orders.get(), 0, 0) != 0)
        Fail(std::string(
                 "legacy orders lack audited execution authority; financial ") +
             "migration " + "requires explicit reauthorization");
      auto legacy_executions = Execute(
          "SELECT COUNT(*) FROM execution.execution_ids", {}, PGRES_TUPLES_OK);
      if (U64(legacy_executions.get(), 0, 0) != 0)
        Fail("legacy broker executions require an explicit audited import");
    }

    const auto& lifecycle_statements = LifecycleStatements();
    std::string lifecycle_sql;
    for (const auto& statement : lifecycle_statements)
      lifecycle_sql += statement + ";\n";
    const std::string lifecycle_checksum = quant::Sha256Hex(lifecycle_sql);
    auto lifecycle_migration = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=9",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(lifecycle_migration.get()) != 0) {
      if (Column(lifecycle_migration.get(), 0, 0) != lifecycle_checksum)
        Fail("PostgreSQL financial-lifecycle migration checksum mismatch");
    } else {
      Transaction migration(connection_, &state_);
      Execute("BEGIN", {}, PGRES_COMMAND_OK);
      for (const auto& statement : lifecycle_statements)
        Execute(statement, {}, PGRES_COMMAND_OK);
      Execute(std::string("INSERT INTO ") +
                  "execution.schema_migrations(version,checksum,applied_at_utc_"
                  "ns) " +
                  "VALUES(9,$1,$2)",
              {lifecycle_checksum, std::to_string(NowUtcNs())},
              PGRES_COMMAND_OK);
      migration.Commit();
    }
    Execute("SELECT pg_advisory_unlock(hashtext($1))",
            {"nirnay.execution.schema.migration"},
            PGRES_TUPLES_OK);
  }

  void VerifyLegacyV1JournalForMigration() {
    auto metadata =
        Execute(std::string("SELECT COUNT(*) FROM pg_attribute WHERE ") +
                    "attrelid='execution.journal_events'::regclass AND " +
                    "attname='hash_version' AND attnum>0",
                {},
                PGRES_TUPLES_OK);
    if (U64(metadata.get(), 0, 0) != 0)
      Fail("journal metadata exists without a completed V5 migration");
    auto events = Execute(
        std::string(
            "SELECT "
            "sequence,event_id,aggregate_id,aggregate_version,event_type,") +
            "payload_json,previous_hash,record_hash,recorded_at_utc_ns FROM " +
            "execution.journal_events ORDER BY sequence",
        {},
        PGRES_TUPLES_OK);
    uint64_t expected_sequence = 1;
    std::string previous_hash(64, '0');
    std::map<std::string, uint64_t> aggregate_versions;
    std::set<std::string> event_ids;
    for (int row = 0; row < PQntuples(events.get()); ++row) {
      JournalEventEnvelope envelope;
      envelope.sequence = U64(events.get(), row, 0);
      envelope.event_id = Column(events.get(), row, 1);
      envelope.aggregate_id = Column(events.get(), row, 2);
      envelope.aggregate_version = U64(events.get(), row, 3);
      envelope.event_type = Column(events.get(), row, 4);
      envelope.payload_json = Column(events.get(), row, 5);
      envelope.previous_hash = Column(events.get(), row, 6);
      envelope.recorded_at_utc_ns = I64(events.get(), row, 8);
      const Json payload =
          ParseStoredJson(envelope.payload_json, "legacy event");
      if (envelope.sequence != expected_sequence++ ||
          aggregate_versions[envelope.aggregate_id] + 1 !=
              envelope.aggregate_version ||
          envelope.previous_hash != previous_hash ||
          !event_ids.insert(envelope.event_id).second ||
          Text(payload.object()) != envelope.payload_json ||
          JournalEventIdV1(envelope.aggregate_id,
                           envelope.event_type,
                           envelope.payload_json,
                           envelope.recorded_at_utc_ns) != envelope.event_id ||
          JournalRecordHashV1(envelope) != Column(events.get(), row, 7))
        Fail("historical V1 journal verification failed");
      aggregate_versions[envelope.aggregate_id] = envelope.aggregate_version;
      previous_hash = Column(events.get(), row, 7);
    }
  }

  void MigrateJournalIntegrity() {
    const auto& statements = JournalIntegrityStatements();
    std::string migration_sql;
    for (const auto& statement : statements)
      migration_sql += statement + ";\n";
    const std::string checksum = quant::Sha256Hex(migration_sql);
    auto existing = Execute(
        "SELECT checksum FROM execution.schema_migrations WHERE version=5",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(existing.get()) != 0) {
      if (Column(existing.get(), 0, 0) != checksum)
        Fail("PostgreSQL journal migration checksum mismatch");
      return;
    }
    Transaction migration(connection_, &state_);
    Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    VerifyLegacyV1JournalForMigration();
    for (const auto& statement : statements)
      Execute(statement, {}, PGRES_COMMAND_OK);
    Execute(
        "INSERT INTO "
        "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
        "VALUES(5,$1,$2)",
        {checksum, std::to_string(NowUtcNs())},
        PGRES_COMMAND_OK);
    migration.Commit();
  }

  void VerifyCurrent() {
    struct ExpectedMigration {
      int64_t version;
      std::string checksum;
      const char* mismatch_reason;
    };
    const std::vector<ExpectedMigration> expected = {
        {1,
         "execution-v1-2026-12-07",
         "PostgreSQL schema migration checksum mismatch"},
        {2,
         MigrationChecksum(OwnershipStatements()),
         "PostgreSQL ownership migration checksum mismatch"},
        {3,
         MigrationChecksum(IntegrityStatements()),
         "PostgreSQL integrity migration checksum mismatch"},
        {4,
         MigrationChecksum(NullSafeStatements()),
         "PostgreSQL NULL-safety migration checksum mismatch"},
        {5,
         MigrationChecksum(JournalIntegrityStatements()),
         "PostgreSQL journal migration checksum mismatch"},
        {6,
         MigrationChecksum(ConsumptionStatements()),
         "PostgreSQL risk-consumption migration checksum mismatch"},
        {7,
         MigrationChecksum(AccountSnapshotStatements()),
         "PostgreSQL account-snapshot migration checksum mismatch"},
        {8,
         MigrationChecksum(RecoveryStatements()),
         "PostgreSQL dispatch-recovery migration checksum mismatch"},
        {9,
         MigrationChecksum(LifecycleStatements()),
         "PostgreSQL financial-lifecycle migration checksum mismatch"},
    };
    auto migrations = Execute(
        "SELECT version,checksum FROM execution.schema_migrations "
        "ORDER BY version",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(migrations.get()) != static_cast<int>(expected.size()))
      Fail(
          "PostgreSQL execution schema is absent, old, or from a future "
          "version");
    for (int row = 0; row < PQntuples(migrations.get()); ++row) {
      const auto& migration = expected[static_cast<size_t>(row)];
      if (I64(migrations.get(), row, 0) != migration.version)
        Fail("PostgreSQL execution schema is old or from a future version");
      if (Column(migrations.get(), row, 1) != migration.checksum)
        Fail(migration.mismatch_reason);
    }

    auto shape = Execute(
        "SELECT "
        "(SELECT COUNT(*) FROM pg_catalog.pg_class c JOIN "
        "pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE "
        "n.nspname='execution' AND c.relkind IN('r','p') AND c.relname IN("
        "'schema_migrations','orders','reservations','outbox','journal_events',"
        "'execution_ids','risk_authorization_consumptions','account_snapshots',"
        "'journal_heads','aggregate_heads','accounting_entries',"
        "'accounting_postings','broker_execution_evidence')),"
        "(SELECT COUNT(*) FROM pg_catalog.pg_attribute a JOIN "
        "pg_catalog.pg_class c ON c.oid=a.attrelid JOIN "
        "pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE "
        "n.nspname='execution' AND a.attnum>0 AND NOT a.attisdropped AND "
        "(c.relname,a.attname) IN("
        "('orders','route_permission_sha256'),"
        "('orders','risk_authorization_sha256'),"
        "('orders','external_correlation_id'),('orders','execution_status'),"
        "('outbox','route_permission_sha256'),"
        "('outbox','risk_authorization_sha256'),"
        "('outbox','dispatch_attempt_id'),('outbox','recovery_token_sha256'),"
        "('outbox','lease_expires_at_utc_ns'),('outbox','heartbeat_at_utc_ns'),"
        "('reservations','account_id'),('reservations','legal_entity'),"
        "('reservations','broker'),('reservations','venue'),"
        "('reservations','segment'),('reservations','currency'),"
        "('reservations','route_permission_sha256'),"
        "('reservations','reserved_cash_paise'),"
        "('reservations','remaining_cash_paise'),"
        "('reservations','reserved_quantity'),"
        "('reservations','remaining_quantity'),"
        "('journal_events','hash_version'),('execution_ids','fill_sha256'),"
        "('execution_ids','entry_id'))),"
        "(SELECT COUNT(*) FROM pg_catalog.pg_attribute a JOIN "
        "pg_catalog.pg_class c ON c.oid=a.attrelid JOIN "
        "pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE "
        "n.nspname='execution' AND c.relname='reservations' AND "
        "a.attname='amount_paise' AND a.attnum>0 AND NOT a.attisdropped)",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(shape.get()) != 1 || U64(shape.get(), 0, 0) != 13 ||
        U64(shape.get(), 0, 1) != 24 || U64(shape.get(), 0, 2) != 0)
      Fail("PostgreSQL execution schema does not match the current V9 shape");
  }
};

}

void Configure(PGconn* connection, ExecutionSchemaMode mode) {
  if (connection == nullptr || PQstatus(connection) != CONNECTION_OK)
    throw std::runtime_error("PostgreSQL connection failed");
  Runner runner(connection);
  runner.Run(mode);
}

void Migrate(const std::string& connection_string,
             const std::string& application_name) {
  std::unique_ptr<PGconn, ConnectionDeleter> connection(
      PQconnectdb(connection_string.c_str()));
  if (connection == nullptr || PQstatus(connection.get()) != CONNECTION_OK)
    throw std::runtime_error("PostgreSQL connection failed");
  Runner runner(connection.get());
  runner.ConfigureSession(application_name);
  runner.Run(ExecutionSchemaMode::kMigrate);
}

}

void ConfigureExecutionSchema(PGconn* connection, ExecutionSchemaMode mode) {
  execution_migrations::Configure(connection, mode);
}

void MigrateExecutionSchema(const std::string& connection_string,
                            const std::string& application_name) {
  execution_migrations::Migrate(connection_string, application_name);
}

}
