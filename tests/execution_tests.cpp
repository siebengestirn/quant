#include "execution.hpp"

#include <libpq-fe.h>

#include <cstdlib>
#include <iostream>
#include <stdexcept>

namespace {

using nirnay::CommittedOrder;
using nirnay::ExecutionGateway;
using nirnay::OrderProposal;
using nirnay::PostgresExecutionStore;
using nirnay::RiskAuthorization;
using nirnay::RoutePermission;
using nirnay::RouteTransport;
using nirnay::TransportResult;

int checks = 0;
int failures = 0;
constexpr int64_t kNow = 1800000000000000000LL;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

class FixtureVerifier final : public nirnay::RouteAuthorizationVerifier {
 public:
  bool Verify(const RoutePermission& permission,
              int64_t now_utc_ns,
              std::string* error) const override {
    const bool valid =
        permission.approval_bundle_sha256 == std::string(64, 'a') &&
        permission.valid_from_utc_ns <= now_utc_ns &&
        permission.expires_at_utc_ns > now_utc_ns;
    if (!valid && error != nullptr)
      *error = "offline route fixture rejected";
    return valid;
  }
};

class ScriptedTransport final : public RouteTransport {
 public:
  explicit ScriptedTransport(PostgresExecutionStore& store,
                             TransportResult::Outcome outcome)
      : store_(store), outcome_(outcome) {
  }

  TransportResult Submit(const CommittedOrder& command,
                         const OrderProposal& proposal,
                         const RoutePermission& permission,
                         std::string* error) override {
    (void)proposal;
    (void)permission;
    (void)error;
    ++calls;
    const auto persisted = store_.QueryCommittedOrder(command.proposal_id);
    durable_before_call = persisted.has_value() &&
                          persisted->status == "DISPATCHING" &&
                          persisted->dispatch_attempts == 1;
    TransportResult result;
    result.outcome = outcome_;
    result.broker_order_id = "broker-offline-contract";
    result.reason_code = outcome_ == TransportResult::Outcome::kAmbiguous
                             ? "timeout_after_possible_send"
                             : "typed_contract_outcome";
    result.raw_evidence_json = "{\"fixture\":\"scripted_protocol_only\"}";
    return result;
  }

  int calls = 0;
  bool durable_before_call = false;

 private:
  PostgresExecutionStore& store_;
  TransportResult::Outcome outcome_;
};

RoutePermission Permission() {
  RoutePermission permission;
  permission.legal_entity = "offline-legal-entity";
  permission.account_id = "offline-account";
  permission.broker = "upstox";
  permission.venue = "NSE";
  permission.segment = "NSE_EQ";
  permission.product = "D";
  permission.algorithm_id = "offline-algo-registration";
  permission.data_rights_id = "offline-data-rights";
  permission.approval_id = "offline-approval";
  permission.approval_bundle_sha256 = std::string(64, 'a');
  permission.trusted_root_revision = "offline-root-v1";
  permission.status = "LIVE_AUTHORISED";
  permission.approvers = {"offline-risk", "offline-operations"};
  permission.instrument_scope = {"NSE-CASH-14cfc95d85251914eae612536c350312"};
  permission.order_types = {"LIMIT", "MARKET"};
  permission.time_in_force = {"DAY", "IOC"};
  permission.max_notional_paise = 1000000;
  permission.valid_from_utc_ns = kNow - 1000;
  permission.expires_at_utc_ns = kNow + 1000000;
  permission.fencing_epoch = 7;
  return permission;
}

OrderProposal Proposal(const std::string& suffix = "1") {
  OrderProposal proposal;
  proposal.proposal_id = "proposal-" + suffix;
  proposal.client_order_id = "client-" + suffix;
  proposal.strategy_artifact_sha256 = std::string(64, 'b');
  proposal.canonical_instrument_id =
      "NSE-CASH-14cfc95d85251914eae612536c350312";
  proposal.listing_id = "NSE-CASH-LISTING-TEST";
  proposal.contract_revision = "offline-contract-v1";
  proposal.side = "BUY";
  proposal.order_type = "LIMIT";
  proposal.product = "D";
  proposal.time_in_force = "DAY";
  proposal.quantity = 1;
  proposal.limit_price_paise = 10000;
  proposal.max_notional_paise = 10000;
  proposal.created_at_utc_ns = kNow - 10;
  proposal.expires_at_utc_ns = kNow + 10000;
  return proposal;
}

RiskAuthorization Authorization(const OrderProposal& proposal,
                                const RoutePermission& permission,
                                const std::string& suffix = "1") {
  RiskAuthorization authorization;
  authorization.authorization_id = "authorization-" + suffix;
  authorization.proposal_sha256 = nirnay::OrderProposalDigest(proposal);
  authorization.route_permission_sha256 =
      nirnay::RoutePermissionDigest(permission);
  authorization.risk_policy_version = "offline-risk-v1";
  authorization.account_snapshot_version = "offline-account-snapshot-v1";
  authorization.market_data_watermark = "offline-market-event-7";
  authorization.expires_at_utc_ns = kNow + 10000;
  return authorization;
}

void Reset(PostgresExecutionStore& store) {
  (void)store;
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  PGconn* connection = PQconnectdb(dsn);
  if (PQstatus(connection) != CONNECTION_OK) {
    PQfinish(connection);
    throw std::runtime_error("test database connection failed");
  }
  PGresult* result = PQexec(
      connection,
      "TRUNCATE execution.journal_events,execution.execution_ids,"
      "execution.ledger_postings,execution.reservations,execution.outbox,"
      "execution.orders RESTART IDENTITY CASCADE");
  if (PQresultStatus(result) != PGRES_COMMAND_OK) {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("test database reset failed");
  }
  PQclear(result);
  PQfinish(connection);
}

int64_t Scalar(const std::string& sql, const std::string& argument) {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  PGconn* connection = PQconnectdb(dsn);
  if (PQstatus(connection) != CONNECTION_OK) {
    PQfinish(connection);
    throw std::runtime_error("test database scalar connection failed");
  }
  const char* values[] = {argument.c_str()};
  PGresult* result = PQexecParams(connection,
                                  sql.c_str(),
                                  argument.empty() ? 0 : 1,
                                  nullptr,
                                  values,
                                  nullptr,
                                  nullptr,
                                  0);
  if (PQresultStatus(result) != PGRES_TUPLES_OK || PQntuples(result) != 1) {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("test database scalar query failed");
  }
  const int64_t value = std::stoll(PQgetvalue(result, 0, 0));
  PQclear(result);
  PQfinish(connection);
  return value;
}

void RunIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal();
  const RiskAuthorization authorization = Authorization(proposal, permission);
  const CommittedOrder committed = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier, kNow);
  Check(committed.status == "COMMITTED" && committed.journal_sequence == 1,
        "reservation/order/journal/outbox commit is durable");
  const CommittedOrder exact = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier, kNow + 1);
  Check(exact.journal_sequence == committed.journal_sequence,
        "exact commit retry is idempotent");

  ExecutionGateway disabled(store, verifier);
  std::string error;
  const CommittedOrder blocked = disabled.Dispatch(
      committed, proposal, permission, "worker-0", kNow + 2, &error);
  Check(blocked.status == "COMMITTED" &&
            error.find("DISABLED") != std::string::npos,
        "no transport means no external order path");

  ScriptedTransport acknowledged_transport(
      store, TransportResult::Outcome::kAcknowledged);
  ExecutionGateway acknowledged_gateway(
      store, verifier, &acknowledged_transport);
  const CommittedOrder acknowledged = acknowledged_gateway.Dispatch(
      committed, proposal, permission, "worker-1", kNow + 3, &error);
  Check(acknowledged.status == "ACKNOWLEDGED" &&
            acknowledged_transport.durable_before_call,
        "dispatching state is durable before the transport call");
  Check(acknowledged_transport.calls == 1,
        "acknowledged command reaches transport exactly once");
  bool duplicate_rejected = false;
  try {
    (void)acknowledged_gateway.Dispatch(
        acknowledged, proposal, permission, "worker-1", kNow + 4, &error);
  } catch (const std::exception&) {
    duplicate_rejected = true;
  }
  Check(duplicate_rejected && acknowledged_transport.calls == 1,
        "acknowledged command cannot be dispatched twice");

  const OrderProposal ambiguous_proposal = Proposal("2");
  const CommittedOrder ambiguous_commit = store.CommitAuthorizedOrder(
      permission,
      Authorization(ambiguous_proposal, permission, "2"),
      ambiguous_proposal,
      verifier,
      kNow + 5);
  ScriptedTransport ambiguous_transport(store,
                                        TransportResult::Outcome::kAmbiguous);
  ExecutionGateway ambiguous_gateway(store, verifier, &ambiguous_transport);
  const CommittedOrder unknown = ambiguous_gateway.Dispatch(ambiguous_commit,
                                                            ambiguous_proposal,
                                                            permission,
                                                            "worker-2",
                                                            kNow + 6,
                                                            &error);
  Check(unknown.status == "UNKNOWN" && ambiguous_transport.calls == 1,
        "ambiguous transport outcome becomes UNKNOWN without retry");
  Check(
      Scalar("SELECT COUNT(*) FROM execution.reservations WHERE proposal_id=$1 "
             "AND status='RESERVED'",
             ambiguous_proposal.proposal_id) == 1,
      "unknown order retains its reservation");
  Check(
      Scalar("SELECT COUNT(*) FROM execution.reservations WHERE proposal_id=$1 "
             "AND status='RELEASED'",
             ambiguous_proposal.proposal_id) == 0,
      "unknown reservation is not released");
  bool unknown_retry_rejected = false;
  try {
    (void)ambiguous_gateway.Dispatch(
        unknown, ambiguous_proposal, permission, "worker-2", kNow + 7, &error);
  } catch (const std::exception&) {
    unknown_retry_rejected = true;
  }
  Check(unknown_retry_rejected && ambiguous_transport.calls == 1,
        "unknown command is never blindly resubmitted");
  store.VerifyProjection();
  Check(Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 6,
        "journal contains exact commit and dispatch event counts");

  const OrderProposal invalid = Proposal("expired");
  RoutePermission expired = permission;
  expired.expires_at_utc_ns = kNow - 1;
  bool expired_rejected = false;
  try {
    (void)store.CommitAuthorizedOrder(
        expired,
        Authorization(invalid, expired, "expired"),
        invalid,
        verifier,
        kNow + 8);
  } catch (const std::exception&) {
    expired_rejected = true;
  }
  Check(expired_rejected &&
            !store.QueryCommittedOrder(invalid.proposal_id).has_value(),
        "expired route permission cannot commit an order");

  Reset(store);
  const CommittedOrder corruptible = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier, kNow + 9);
  (void)corruptible;
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  PGconn* connection = PQconnectdb(dsn);
  PGresult* update =
      PQexec(connection, "UPDATE execution.outbox SET status='ACKNOWLEDGED'");
  Check(PQresultStatus(update) == PGRES_COMMAND_OK,
        "projection corruption fixture applied");
  PQclear(update);
  PQfinish(connection);
  bool corruption_detected = false;
  try {
    store.VerifyProjection();
  } catch (const std::exception&) {
    corruption_detected = true;
  }
  Check(corruption_detected,
        "projection mismatch is detected independently of event presence");
}

}  // namespace

int main() {
  try {
    const OrderProposal proposal = Proposal("unit");
    nirnay::ValidateOrderProposal(proposal, kNow);
    Check(true, "valid proposal passes offline validation");
    OrderProposal invalid = proposal;
    invalid.quantity = 0;
    bool rejected = false;
    try {
      nirnay::ValidateOrderProposal(invalid, kNow);
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected, "invalid proposal is rejected before persistence");
    const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
    const char* reset = std::getenv("NIRNAY_TEST_POSTGRESQL_ALLOW_RESET");
    if (dsn == nullptr || reset == nullptr || std::string(reset) != "1") {
      std::cout << "POSTGRESQL_INTEGRATION: NOT_OBSERVED (dedicated DSN/reset "
                   "not configured)\n";
      return 77;
    }
    RunIntegration();
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: integration exception: " << error.what() << "\n";
  }
  std::cout << "execution_checks=" << checks << " failures=" << failures
            << "\n";
  return failures == 0 ? 0 : 1;
}
