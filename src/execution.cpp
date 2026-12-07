#include "execution.hpp"

#include "quant.hpp"

#include <libpq-fe.h>

#include <algorithm>
#include <chrono>
#include <map>
#include <stdexcept>
#include <utility>

namespace nirnay {
namespace {

using quant::Json;

class ExecutionError : public std::runtime_error {
 public:
  using std::runtime_error::runtime_error;
};

[[noreturn]] void Fail(const std::string& reason) {
  throw ExecutionError(reason);
}

std::string Text(const Json::Object& values) {
  return Json::ObjectValue(values).Dump();
}

Json::Object ProposalJson(const OrderProposal& proposal) {
  return {
      {"proposal_id", Json::String(proposal.proposal_id)},
      {"client_order_id", Json::String(proposal.client_order_id)},
      {"strategy_artifact_sha256",
       Json::String(proposal.strategy_artifact_sha256)},
      {"canonical_instrument_id",
       Json::String(proposal.canonical_instrument_id)},
      {"listing_id", Json::String(proposal.listing_id)},
      {"contract_revision", Json::String(proposal.contract_revision)},
      {"side", Json::String(proposal.side)},
      {"order_type", Json::String(proposal.order_type)},
      {"product", Json::String(proposal.product)},
      {"time_in_force", Json::String(proposal.time_in_force)},
      {"currency", Json::String(proposal.currency)},
      {"quantity", Json::Integer(proposal.quantity)},
      {"limit_price_paise", Json::Integer(proposal.limit_price_paise)},
      {"max_notional_paise", Json::Integer(proposal.max_notional_paise)},
      {"created_at_utc_ns", Json::Integer(proposal.created_at_utc_ns)},
      {"expires_at_utc_ns", Json::Integer(proposal.expires_at_utc_ns)},
  };
}

Json::Object PermissionJson(const RoutePermission& permission) {
  std::vector<Json> approvers;
  for (const auto& value : permission.approvers)
    approvers.push_back(Json::String(value));
  std::vector<Json> instruments;
  for (const auto& value : permission.instrument_scope)
    instruments.push_back(Json::String(value));
  std::vector<Json> order_types;
  for (const auto& value : permission.order_types)
    order_types.push_back(Json::String(value));
  std::vector<Json> validity;
  for (const auto& value : permission.time_in_force)
    validity.push_back(Json::String(value));
  return {
      {"legal_entity", Json::String(permission.legal_entity)},
      {"account_id", Json::String(permission.account_id)},
      {"broker", Json::String(permission.broker)},
      {"venue", Json::String(permission.venue)},
      {"segment", Json::String(permission.segment)},
      {"product", Json::String(permission.product)},
      {"algorithm_id", Json::String(permission.algorithm_id)},
      {"data_rights_id", Json::String(permission.data_rights_id)},
      {"approval_id", Json::String(permission.approval_id)},
      {"approval_bundle_sha256",
       Json::String(permission.approval_bundle_sha256)},
      {"trusted_root_revision", Json::String(permission.trusted_root_revision)},
      {"status", Json::String(permission.status)},
      {"approvers", Json::Array(std::move(approvers))},
      {"instrument_scope", Json::Array(std::move(instruments))},
      {"order_types", Json::Array(std::move(order_types))},
      {"time_in_force", Json::Array(std::move(validity))},
      {"max_notional_paise", Json::Integer(permission.max_notional_paise)},
      {"valid_from_utc_ns", Json::Integer(permission.valid_from_utc_ns)},
      {"expires_at_utc_ns", Json::Integer(permission.expires_at_utc_ns)},
      {"fencing_epoch", Json::UInteger(permission.fencing_epoch)},
  };
}

Json::Object AuthorizationJson(const RiskAuthorization& authorization) {
  return {
      {"authorization_id", Json::String(authorization.authorization_id)},
      {"proposal_sha256", Json::String(authorization.proposal_sha256)},
      {"route_permission_sha256",
       Json::String(authorization.route_permission_sha256)},
      {"risk_policy_version", Json::String(authorization.risk_policy_version)},
      {"account_snapshot_version",
       Json::String(authorization.account_snapshot_version)},
      {"market_data_watermark",
       Json::String(authorization.market_data_watermark)},
      {"expires_at_utc_ns", Json::Integer(authorization.expires_at_utc_ns)},
  };
}

bool LowerHex64(const std::string& value) {
  return value.size() == 64 &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
         });
}

void ValidatePermission(const RoutePermission& permission,
                        const OrderProposal& proposal,
                        int64_t now_utc_ns) {
  for (const auto* value : {
           &permission.legal_entity,
           &permission.account_id,
           &permission.broker,
           &permission.venue,
           &permission.segment,
           &permission.product,
           &permission.algorithm_id,
           &permission.data_rights_id,
           &permission.approval_id,
           &permission.trusted_root_revision,
       }) {
    if (value->empty() || value->size() > 256 ||
        value->find_first_of("\r\n\0") != std::string::npos)
      Fail("route permission identity is invalid");
  }
  if (permission.status != "LIVE_AUTHORISED" ||
      permission.approvers.size() < 2 || permission.approvers.size() > 8 ||
      permission.fencing_epoch == 0 ||
      !LowerHex64(permission.approval_bundle_sha256) ||
      permission.valid_from_utc_ns <= 0 ||
      permission.valid_from_utc_ns > now_utc_ns ||
      permission.expires_at_utc_ns <= now_utc_ns ||
      permission.max_notional_paise <= 0 ||
      permission.instrument_scope.empty() || permission.order_types.empty() ||
      permission.time_in_force.empty())
    Fail("route permission is expired, incomplete or not live-authorised");
  if (permission.instrument_scope.count(proposal.canonical_instrument_id) ==
          0 ||
      permission.order_types.count(proposal.order_type) == 0 ||
      permission.time_in_force.count(proposal.time_in_force) == 0 ||
      permission.product != proposal.product ||
      permission.max_notional_paise < proposal.max_notional_paise)
    Fail("order proposal is outside route permission");
}

void ValidateAuthorization(const RiskAuthorization& authorization,
                           const OrderProposal& proposal,
                           const RoutePermission& permission,
                           int64_t now_utc_ns) {
  if (authorization.authorization_id.empty() ||
      authorization.risk_policy_version.empty() ||
      authorization.account_snapshot_version.empty() ||
      authorization.market_data_watermark.empty() ||
      authorization.expires_at_utc_ns <= now_utc_ns ||
      authorization.proposal_sha256 != OrderProposalDigest(proposal) ||
      authorization.route_permission_sha256 !=
          RoutePermissionDigest(permission))
    Fail("risk authorization does not bind the exact order and route");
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

class Transaction {
 public:
  explicit Transaction(PGconn* connection) : connection_(connection) {
  }
  ~Transaction() {
    if (connection_ != nullptr)
      PQexec(connection_, "ROLLBACK");
  }
  void Commit() {
    Result result(PQexec(connection_, "COMMIT"));
    if (result == nullptr || PQresultStatus(result.get()) != PGRES_COMMAND_OK)
      Fail("database commit failed");
    connection_ = nullptr;
  }

 private:
  PGconn* connection_;
};

std::string Column(PGresult* result, int row, int column) {
  const char* value = PQgetvalue(result, row, column);
  return value == nullptr ? "" : std::string(value);
}

uint64_t U64(PGresult* result, int row, int column) {
  const std::string value = Column(result, row, column);
  try {
    size_t consumed = 0;
    const uint64_t parsed = std::stoull(value, &consumed);
    if (consumed != value.size())
      Fail("database integer is malformed");
    return parsed;
  } catch (const std::exception&) {
    Fail("database integer is malformed");
  }
}

CommittedOrder ReadOrder(PGresult* result, int row = 0) {
  CommittedOrder order;
  order.proposal_id = Column(result, row, 0);
  order.client_order_id = Column(result, row, 1);
  order.command_sha256 = Column(result, row, 2);
  order.status = Column(result, row, 3);
  order.journal_sequence = U64(result, row, 4);
  order.fencing_epoch = U64(result, row, 5);
  order.dispatch_attempts = U64(result, row, 6);
  return order;
}

constexpr const char* kOrderColumns =
    "proposal_id,client_order_id,command_sha256,status,journal_sequence,"
    "fencing_epoch,dispatch_attempts";

}  // namespace

std::string OrderProposalDigest(const OrderProposal& proposal) {
  return quant::Sha256Hex("NIRNAY-ORDER-PROPOSAL-V1\x00" +
                          Text(ProposalJson(proposal)));
}

std::string RoutePermissionDigest(const RoutePermission& permission) {
  return quant::Sha256Hex("NIRNAY-ROUTE-PERMISSION-V1\x00" +
                          Text(PermissionJson(permission)));
}

void ValidateOrderProposal(const OrderProposal& proposal, int64_t now_utc_ns) {
  if (proposal.proposal_id.empty() || proposal.client_order_id.empty() ||
      proposal.client_order_id.size() > 20 ||
      !LowerHex64(proposal.strategy_artifact_sha256) ||
      proposal.canonical_instrument_id.empty() || proposal.listing_id.empty() ||
      proposal.contract_revision.empty() || proposal.currency != "INR" ||
      (proposal.side != "BUY" && proposal.side != "SELL") ||
      (proposal.order_type != "MARKET" && proposal.order_type != "LIMIT") ||
      (proposal.product != "D" && proposal.product != "I") ||
      (proposal.time_in_force != "DAY" && proposal.time_in_force != "IOC") ||
      proposal.quantity <= 0 || proposal.max_notional_paise <= 0 ||
      proposal.created_at_utc_ns <= 0 ||
      proposal.created_at_utc_ns > now_utc_ns ||
      proposal.expires_at_utc_ns <= now_utc_ns)
    Fail("order proposal contract is invalid or expired");
  if (proposal.order_type == "MARKET" && proposal.limit_price_paise != 0)
    Fail("market order cannot carry a limit price");
  if (proposal.order_type == "LIMIT" && proposal.limit_price_paise <= 0)
    Fail("limit order requires positive minor-unit price");
}

struct PostgresExecutionStore::Impl {
  std::unique_ptr<PGconn, ConnectionDeleter> connection;

  explicit Impl(const std::string& connection_string)
      : connection(PQconnectdb(connection_string.c_str())) {
    if (connection == nullptr || PQstatus(connection.get()) != CONNECTION_OK)
      Fail("PostgreSQL connection failed");
    Execute("SET application_name='nirnay-execution'", {}, PGRES_COMMAND_OK);
    Execute("SET synchronous_commit=ON", {}, PGRES_COMMAND_OK);
    Execute("SET default_transaction_isolation='serializable'",
            {},
            PGRES_COMMAND_OK);
    Execute("SET lock_timeout='5s'", {}, PGRES_COMMAND_OK);
    Execute("SET statement_timeout='15s'", {}, PGRES_COMMAND_OK);
    Execute(
        "SET idle_in_transaction_session_timeout='30s'", {}, PGRES_COMMAND_OK);
    Migrate();
  }

  Result Execute(const std::string& sql,
                 const std::vector<std::string>& parameters,
                 ExecStatusType expected) const {
    std::vector<const char*> values;
    values.reserve(parameters.size());
    for (const auto& value : parameters)
      values.push_back(value.c_str());
    Result result(PQexecParams(connection.get(),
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
      Fail("PostgreSQL command failed (sqlstate=" +
           std::string(state == nullptr ? "unknown" : state) +
           ", operation=" + operation + ")");
    }
    return result;
  }

  void Migrate() {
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
        "broker_order_id TEXT,filled_quantity BIGINT NOT NULL DEFAULT 0,"
        "average_fill_price_paise TEXT,updated_at_utc_ns BIGINT NOT NULL)",
        {},
        PGRES_COMMAND_OK);
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.reservations("
        "authorization_id TEXT PRIMARY KEY,proposal_id TEXT NOT NULL UNIQUE,"
        "amount_paise BIGINT NOT NULL CHECK(amount_paise > 0),"
        "status TEXT NOT NULL,expires_at_utc_ns BIGINT NOT NULL)",
        {},
        PGRES_COMMAND_OK);
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.outbox("
        "proposal_id TEXT PRIMARY KEY,client_order_id TEXT NOT NULL UNIQUE,"
        "command_sha256 TEXT NOT NULL UNIQUE,journal_sequence BIGINT NOT NULL,"
        "fencing_epoch BIGINT NOT NULL,status TEXT NOT NULL,"
        "dispatch_attempts BIGINT NOT NULL DEFAULT 0,"
        "worker_id TEXT,updated_at_utc_ns BIGINT NOT NULL)",
        {},
        PGRES_COMMAND_OK);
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
        "CREATE TABLE IF NOT EXISTS execution.ledger_postings("
        "posting_group_id TEXT NOT NULL,posting_id TEXT PRIMARY KEY,"
        "execution_id TEXT,account_id TEXT NOT NULL,currency TEXT NOT NULL,"
        "amount_paise BIGINT NOT NULL,created_at_utc_ns BIGINT NOT NULL)",
        {},
        PGRES_COMMAND_OK);
    Execute(
        "CREATE TABLE IF NOT EXISTS execution.execution_ids("
        "broker TEXT NOT NULL,execution_id TEXT NOT NULL,proposal_id TEXT NOT "
        "NULL,"
        "created_at_utc_ns BIGINT NOT NULL,PRIMARY KEY(broker,execution_id))",
        {},
        PGRES_COMMAND_OK);
  }

  void AppendEvent(const std::string& aggregate_id,
                   const std::string& event_type,
                   const Json::Object& payload,
                   int64_t now_utc_ns) {
    auto previous = Execute(
        "SELECT record_hash FROM execution.journal_events ORDER BY sequence "
        "DESC LIMIT 1",
        {},
        PGRES_TUPLES_OK);
    const std::string previous_hash = PQntuples(previous.get()) == 0
                                          ? std::string(64, '0')
                                          : Column(previous.get(), 0, 0);
    const std::string payload_text = Text(payload);
    const std::string event_id =
        quant::Sha256Hex(aggregate_id + "|" + event_type + "|" + payload_text +
                         "|" + std::to_string(now_utc_ns));
    const std::string record_hash =
        quant::Sha256Hex("NIRNAY-EXECUTION-JOURNAL-V1\x00" + previous_hash +
                         event_id + payload_text);
    Execute(
        "INSERT INTO execution.journal_events("
        "sequence,event_id,aggregate_id,aggregate_version,event_type,payload_"
        "json,"
        "previous_hash,record_hash,recorded_at_utc_ns) "
        "SELECT COALESCE((SELECT MAX(sequence)+1 FROM "
        "execution.journal_events),1),"
        "$1,$2,COALESCE((SELECT MAX(aggregate_version)+1 FROM "
        "execution.journal_events "
        "WHERE aggregate_id=$2),1),$3,$4,$5,$6,$7",
        {event_id,
         aggregate_id,
         event_type,
         payload_text,
         previous_hash,
         record_hash,
         std::to_string(now_utc_ns)},
        PGRES_COMMAND_OK);
  }
};

PostgresExecutionStore::PostgresExecutionStore(std::string connection_string)
    : impl_(std::make_unique<Impl>(connection_string)) {
}
PostgresExecutionStore::~PostgresExecutionStore() = default;

CommittedOrder PostgresExecutionStore::CommitAuthorizedOrder(
    const RoutePermission& permission,
    const RiskAuthorization& authorization,
    const OrderProposal& proposal,
    const RouteAuthorizationVerifier& verifier,
    int64_t now_utc_ns) {
  ValidateOrderProposal(proposal, now_utc_ns);
  const std::string command_hash = OrderProposalDigest(proposal);
  Transaction transaction(impl_->connection.get());
  impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
  impl_->Execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                 {permission.legal_entity + "|" + permission.account_id + "|" +
                  permission.broker + "|" + permission.venue},
                 PGRES_TUPLES_OK);
  auto existing =
      impl_->Execute(std::string("SELECT ") + kOrderColumns +
                         " FROM execution.outbox WHERE proposal_id=$1",
                     {proposal.proposal_id},
                     PGRES_TUPLES_OK);
  if (PQntuples(existing.get()) != 0) {
    const CommittedOrder order = ReadOrder(existing.get());
    if (order.command_sha256 != command_hash)
      throw ExecutionError("proposal ID was reused with different content");
    transaction.Commit();
    return order;
  }
  std::string verification_error;
  if (!verifier.Verify(permission, now_utc_ns, &verification_error))
    throw ExecutionError("route authorization verification failed");
  ValidatePermission(permission, proposal, now_utc_ns);
  ValidateAuthorization(authorization, proposal, permission, now_utc_ns);
  const std::string proposal_text = Text(ProposalJson(proposal));
  const std::string permission_text = Text(PermissionJson(permission));
  const std::string authorization_text = Text(AuthorizationJson(authorization));
  const std::string sequence_text = std::to_string(now_utc_ns);
  impl_->Execute(
      "INSERT INTO execution.orders("
      "proposal_id,client_order_id,command_sha256,proposal_json,permission_"
      "json,"
      "authorization_json,status,journal_sequence,fencing_epoch,updated_at_utc_"
      "ns) "
      "VALUES($1,$2,$3,$4,$5,$6,'COMMITTED',0,$7,$8)",
      {proposal.proposal_id,
       proposal.client_order_id,
       command_hash,
       proposal_text,
       permission_text,
       authorization_text,
       std::to_string(permission.fencing_epoch),
       sequence_text},
      PGRES_COMMAND_OK);
  impl_->Execute(
      "INSERT INTO "
      "execution.reservations(authorization_id,proposal_id,amount_paise,status,"
      "expires_at_utc_ns) "
      "VALUES($1,$2,$3,'RESERVED',$4)",
      {authorization.authorization_id,
       proposal.proposal_id,
       std::to_string(proposal.max_notional_paise),
       std::to_string(authorization.expires_at_utc_ns)},
      PGRES_COMMAND_OK);
  impl_->Execute(
      "INSERT INTO execution.outbox(proposal_id,client_order_id,command_sha256,"
      "journal_sequence,fencing_epoch,status,updated_at_utc_ns) "
      "VALUES($1,$2,$3,0,$4,'COMMITTED',$5)",
      {proposal.proposal_id,
       proposal.client_order_id,
       command_hash,
       std::to_string(permission.fencing_epoch),
       sequence_text},
      PGRES_COMMAND_OK);
  Json::Object payload = ProposalJson(proposal);
  payload["permission"] = Json::ObjectValue(PermissionJson(permission));
  payload["authorization"] =
      Json::ObjectValue(AuthorizationJson(authorization));
  payload["command_sha256"] = Json::String(command_hash);
  impl_->AppendEvent(
      proposal.proposal_id, "ORDER_COMMITTED", payload, now_utc_ns);
  auto committed = impl_->Execute(
      "SELECT sequence FROM execution.journal_events WHERE aggregate_id=$1 "
      "ORDER BY sequence DESC LIMIT 1",
      {proposal.proposal_id},
      PGRES_TUPLES_OK);
  const uint64_t sequence = U64(committed.get(), 0, 0);
  impl_->Execute(
      "UPDATE execution.orders SET journal_sequence=$1 WHERE proposal_id=$2",
      {std::to_string(sequence), proposal.proposal_id},
      PGRES_COMMAND_OK);
  impl_->Execute(
      "UPDATE execution.outbox SET journal_sequence=$1 WHERE proposal_id=$2",
      {std::to_string(sequence), proposal.proposal_id},
      PGRES_COMMAND_OK);
  transaction.Commit();
  return CommittedOrder{proposal.proposal_id,
                        proposal.client_order_id,
                        command_hash,
                        "COMMITTED",
                        sequence,
                        permission.fencing_epoch,
                        0};
}

std::optional<CommittedOrder> PostgresExecutionStore::QueryCommittedOrder(
    const std::string& proposal_id) {
  auto result =
      impl_->Execute(std::string("SELECT ") + kOrderColumns +
                         " FROM execution.outbox WHERE proposal_id=$1",
                     {proposal_id},
                     PGRES_TUPLES_OK);
  if (PQntuples(result.get()) == 0)
    return std::nullopt;
  return ReadOrder(result.get());
}

CommittedOrder PostgresExecutionStore::BeginDispatch(
    const CommittedOrder& command,
    const OrderProposal& proposal,
    const RoutePermission& permission,
    const RouteAuthorizationVerifier& verifier,
    const std::string& worker_id,
    int64_t now_utc_ns) {
  if (worker_id.empty())
    throw ExecutionError("dispatch worker identity is required");
  std::string verification_error;
  if (!verifier.Verify(permission, now_utc_ns, &verification_error))
    throw ExecutionError("route authorization verification failed");
  ValidateOrderProposal(proposal, now_utc_ns);
  ValidatePermission(permission, proposal, now_utc_ns);
  if (command.proposal_id != proposal.proposal_id ||
      command.command_sha256 != OrderProposalDigest(proposal) ||
      command.fencing_epoch != permission.fencing_epoch)
    throw ExecutionError("dispatch command identity or fencing epoch mismatch");
  Transaction transaction(impl_->connection.get());
  impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
  auto updated = impl_->Execute(
      "UPDATE execution.outbox SET status='DISPATCHING',"
      "dispatch_attempts=dispatch_attempts+1,worker_id=$1,updated_at_utc_ns=$2 "
      "WHERE proposal_id=$3 AND status='COMMITTED' AND command_sha256=$4 "
      "RETURNING dispatch_attempts",
      {worker_id,
       std::to_string(now_utc_ns),
       command.proposal_id,
       command.command_sha256},
      PGRES_TUPLES_OK);
  if (PQntuples(updated.get()) != 1)
    throw ExecutionError("only a committed command can begin one dispatch");
  const uint64_t attempts = U64(updated.get(), 0, 0);
  impl_->Execute(
      "UPDATE execution.orders SET status='DISPATCHING',dispatch_attempts=$1,"
      "updated_at_utc_ns=$2 WHERE proposal_id=$3",
      {std::to_string(attempts),
       std::to_string(now_utc_ns),
       command.proposal_id},
      PGRES_COMMAND_OK);
  Json::Object payload = ProposalJson(proposal);
  payload["worker_id"] = Json::String(worker_id);
  payload["dispatch_attempt"] = Json::UInteger(attempts);
  payload["fencing_epoch"] = Json::UInteger(permission.fencing_epoch);
  impl_->AppendEvent(
      command.proposal_id, "DISPATCH_STARTED", payload, now_utc_ns);
  transaction.Commit();
  CommittedOrder result = command;
  result.status = "DISPATCHING";
  result.dispatch_attempts = attempts;
  return result;
}

CommittedOrder PostgresExecutionStore::CompleteDispatch(
    const CommittedOrder& command,
    const TransportResult& result,
    int64_t now_utc_ns) {
  std::string status;
  switch (result.outcome) {
    case TransportResult::Outcome::kAcknowledged:
      if (result.broker_order_id.empty())
        throw ExecutionError("broker acknowledgement lacks an order ID");
      status = "ACKNOWLEDGED";
      break;
    case TransportResult::Outcome::kRejected:
      status = "REJECTED";
      break;
    case TransportResult::Outcome::kAmbiguous:
      status = "UNKNOWN";
      break;
  }
  Transaction transaction(impl_->connection.get());
  impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
  auto updated = impl_->Execute(
      "UPDATE execution.outbox SET status=$1,updated_at_utc_ns=$2 "
      "WHERE proposal_id=$3 AND status='DISPATCHING' AND dispatch_attempts=$4",
      {status,
       std::to_string(now_utc_ns),
       command.proposal_id,
       std::to_string(command.dispatch_attempts)},
      PGRES_COMMAND_OK);
  if (std::string(PQcmdTuples(updated.get())) != "1")
    throw ExecutionError("stale dispatch completion was rejected");
  impl_->Execute(
      "UPDATE execution.orders SET "
      "status=$1,broker_order_id=$2,updated_at_utc_ns=$3 "
      "WHERE proposal_id=$4",
      {status,
       result.outcome == TransportResult::Outcome::kAcknowledged
           ? result.broker_order_id
           : "",
       std::to_string(now_utc_ns),
       command.proposal_id},
      PGRES_COMMAND_OK);
  if (result.outcome == TransportResult::Outcome::kRejected) {
    impl_->Execute(
        "UPDATE execution.reservations SET status='RELEASED' WHERE "
        "proposal_id=$1",
        {command.proposal_id},
        PGRES_COMMAND_OK);
  }
  Json::Object payload;
  payload["proposal_id"] = Json::String(command.proposal_id);
  payload["status"] = Json::String(status);
  payload["reason_code"] = Json::String(result.reason_code);
  payload["broker_order_id"] = Json::String(result.broker_order_id);
  payload["raw_evidence"] = Json::String(result.raw_evidence_json);
  payload["dispatch_attempt"] = Json::UInteger(command.dispatch_attempts);
  impl_->AppendEvent(
      command.proposal_id, "DISPATCH_" + status, payload, now_utc_ns);
  transaction.Commit();
  CommittedOrder completed = command;
  completed.status = status;
  return completed;
}

void PostgresExecutionStore::VerifyProjection() {
  auto events = impl_->Execute(
      "SELECT aggregate_id,event_type,payload_json FROM "
      "execution.journal_events "
      "ORDER BY sequence",
      {},
      PGRES_TUPLES_OK);
  std::map<std::string, std::string> expected;
  std::map<std::string, uint64_t> attempts;
  for (int row = 0; row < PQntuples(events.get()); ++row) {
    const std::string id = Column(events.get(), row, 0);
    const std::string type = Column(events.get(), row, 1);
    if (type == "ORDER_COMMITTED")
      expected[id] = "COMMITTED";
    else if (type == "DISPATCH_STARTED") {
      expected[id] = "DISPATCHING";
      ++attempts[id];
    } else if (type.rfind("DISPATCH_", 0) == 0) {
      const std::string status = type.substr(std::string("DISPATCH_").size());
      if (status != "STARTED")
        expected[id] = status;
    } else {
      throw ExecutionError("unknown execution journal event");
    }
  }
  auto orders = impl_->Execute(
      std::string("SELECT ") + kOrderColumns + " FROM execution.outbox",
      {},
      PGRES_TUPLES_OK);
  if (PQntuples(orders.get()) != static_cast<int>(expected.size()))
    throw ExecutionError("outbox projection row count mismatch");
  for (int row = 0; row < PQntuples(orders.get()); ++row) {
    const auto order = ReadOrder(orders.get(), row);
    if (expected[order.proposal_id] != order.status ||
        attempts[order.proposal_id] != order.dispatch_attempts)
      throw ExecutionError("outbox projection status/attempt mismatch");
  }
}

ExecutionGateway::ExecutionGateway(ExecutionStore& store,
                                   const RouteAuthorizationVerifier& verifier,
                                   RouteTransport* transport)
    : store_(store), verifier_(verifier), transport_(transport) {
}

CommittedOrder ExecutionGateway::Dispatch(const CommittedOrder& command,
                                          const OrderProposal& proposal,
                                          const RoutePermission& permission,
                                          const std::string& worker_id,
                                          int64_t now_utc_ns,
                                          std::string* error) {
  if (transport_ == nullptr) {
    if (error != nullptr)
      *error = "LIVE_ROUTE_DISABLED: no independently qualified transport";
    return command;
  }
  const CommittedOrder started = store_.BeginDispatch(
      command, proposal, permission, verifier_, worker_id, now_utc_ns);
  std::string transport_error;
  const TransportResult result =
      transport_->Submit(started, proposal, permission, &transport_error);
  if (!transport_error.empty())
    throw ExecutionError("route transport failed before a typed outcome");
  return store_.CompleteDispatch(started, result, now_utc_ns + 1);
}

}  // namespace nirnay
