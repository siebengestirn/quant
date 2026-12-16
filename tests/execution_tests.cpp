#include "execution.hpp"
#include "execution_clock.hpp"
#include "execution_migrations.hpp"
#include "quant.hpp"

#include <libpq-fe.h>

#include <atomic>
#include <chrono>
#include <cstdlib>
#include <thread>

#include <arpa/inet.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cstring>
#include <sstream>
#include <iostream>
#include <limits>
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
constexpr int64_t kSecNs = 1000000000LL;

int64_t NowNs() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

class FixtureVerifier final : public nirnay::OrderAdmissionVerifier {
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
  bool VerifyAdmission(const RoutePermission& permission,
                       const RiskAuthorization&,
                       const OrderProposal& proposal,
                       int64_t now_utc_ns,
                       std::string* error) const override {
    const bool proof_valid =
        proposal.instrument_resolution_proof.canonical_instrument_id ==
            proposal.canonical_instrument_id &&
        proposal.instrument_resolution_proof.listing_id ==
            proposal.listing_id &&
        proposal.instrument_resolution_proof.provider == permission.broker &&
        proposal.instrument_resolution_proof.provider_instrument_id ==
            proposal.provider_instrument_id &&
        proposal.instrument_resolution_proof.market_date ==
            proposal.market_date &&
        proposal.instrument_resolution_proof.known_at_utc_ns ==
            proposal.created_at_utc_ns;
    if (!proof_valid && error != nullptr)
      *error = "offline resolution-proof fixture rejected";
    return proof_valid && Verify(permission, now_utc_ns, error);
  }
  bool AuthorizeAccountSnapshot(const nirnay::AccountAdmissionState& state,
                                const RoutePermission&,
                                const RiskAuthorization& authorization,
                                const OrderProposal&,
                                nirnay::AccountSnapshotUpdate* update,
                                std::string*) const override {
    observed_active_orders = state.active_orders;
    if (update == nullptr)
      return false;
    update->snapshot_version = authorization.account_snapshot_version;
    update->snapshot_sha256 = nirnay::RiskAuthorizationDigest(authorization);
    update->captured_at_utc_ns = state.now_utc_ns;
    if (state.has_snapshot &&
        update->captured_at_utc_ns <= state.latest_captured_at_utc_ns)
      update->captured_at_utc_ns = state.latest_captured_at_utc_ns + 1;
    return true;
  }

  mutable std::vector<nirnay::ActiveAdmissionOrder> observed_active_orders;
};

class FixtureDispatchPolicy final : public nirnay::DispatchAuthorizationPolicy {
 public:
  explicit FixtureDispatchPolicy(bool allowed, bool throws = false)
      : allowed(allowed), throws(throws) {
  }

  bool AuthorizeDispatch(const RoutePermission&,
                         std::string* error) const override {
    ++calls;
    if (throws)
      throw std::runtime_error("fixture policy failure");
    if (!allowed && error != nullptr)
      *error = "fixture dispatch policy denied";
    return allowed;
  }

  bool allowed;
  bool throws;
  mutable std::atomic<int> calls{0};
};

FixtureDispatchPolicy allow_dispatch(true);

class BoundaryClock final : public nirnay::ExecutionClock {
 public:
  nirnay::ExecutionClockSample Read() override {
    if (!healthy)
      return {};
    return {now_utc_ns, now_utc_ns, monotonic_ns++};
  }

  int64_t now_utc_ns = 0;
  int64_t monotonic_ns = 0;
  bool healthy = true;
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
    (void)error;
    ++calls;
    seen_client_order_id = command.client_order_id;
    seen_proposal_client_id = proposal.client_order_id;
    seen_account = permission.account_id;
    seen_route_sha = command.route_permission_sha256;
    seen_risk_sha = command.risk_authorization_sha256;
    const auto persisted = store_.QueryCommittedOrder(command.proposal_id);
    durable_before_call = persisted.has_value() &&
                          persisted->status == "DISPATCHING" &&
                          persisted->dispatch_attempts == 1;
    TransportResult result;
    result.outcome = outcome_;
    result.broker_order_id = outcome_ == TransportResult::Outcome::kAcknowledged
                                 ? "broker-offline-contract"
                                 : "";
    result.external_correlation_id =
        outcome_ == TransportResult::Outcome::kAmbiguous
            ? "offline-timeout-correlation"
            : "";
    result.reason_code = outcome_ == TransportResult::Outcome::kAmbiguous
                             ? "timeout_after_possible_send"
                             : "typed_contract_outcome";
    result.raw_evidence_json = "{\"fixture\":\"scripted_protocol_only\"}";
    return result;
  }

  int calls = 0;
  bool durable_before_call = false;
  std::string seen_client_order_id;
  std::string seen_proposal_client_id;
  std::string seen_account;
  std::string seen_route_sha;
  std::string seen_risk_sha;

 private:
  PostgresExecutionStore& store_;
  TransportResult::Outcome outcome_;
};

class ErrorTransport final : public RouteTransport {
 public:
  TransportResult Submit(const CommittedOrder&,
                         const OrderProposal&,
                         const RoutePermission&,
                         std::string* error) override {
    ++calls;
    TransportResult result;
    result.outcome = TransportResult::Outcome::kAmbiguous;
    result.external_correlation_id = "transport-error-correlation";
    result.raw_evidence_json = "{\"fixture\":\"transport_error\"}";
    if (error != nullptr)
      *error = "timeout after possible broker send";
    return result;
  }
  int calls = 0;
};

class ContractTransport final : public RouteTransport {
 public:
  TransportResult supplied;
  std::string transport_error;
  TransportResult Submit(const CommittedOrder&,
                         const OrderProposal&,
                         const RoutePermission&,
                         std::string* error) override {
    ++calls;
    if (error != nullptr)
      *error = transport_error;
    return supplied;
  }
  int calls = 0;
};

class ThrowTransport final : public RouteTransport {
 public:
  TransportResult Submit(const CommittedOrder&,
                         const OrderProposal&,
                         const RoutePermission&,
                         std::string*) override {
    ++calls;
    throw std::runtime_error("broker disconnected with \"uncertain\" result");
  }
  int calls = 0;
};

class UnexpectedDispatchStore final : public nirnay::ExecutionStore {
 public:
  nirnay::CommittedOrder CommitAuthorizedOrder(
      const RoutePermission&,
      const RiskAuthorization&,
      const OrderProposal&,
      const nirnay::RouteAuthorizationVerifier&) override {
    Fail();
  }

  std::optional<nirnay::CommittedOrder> QueryCommittedOrder(
      const std::string&) override {
    return std::nullopt;
  }

  nirnay::PreparedDispatch BeginDispatch(
      const nirnay::CommittedOrder&,
      const OrderProposal&,
      const RoutePermission&,
      const nirnay::RouteAuthorizationVerifier&,
      const std::string&) override {
    ++begin_calls;
    Fail();
  }

  nirnay::CommittedOrder CompleteDispatch(const nirnay::CommittedOrder&,
                                          const TransportResult&) override {
    Fail();
  }

  nirnay::CommittedOrder HeartbeatDispatch(const nirnay::CommittedOrder&,
                                           const std::string&) override {
    Fail();
  }

  nirnay::CommittedOrder RecoverAbandonedDispatch(const std::string&,
                                                  const std::string&) override {
    Fail();
  }

  nirnay::CommittedOrder ExpireUndispatchedOrder(const std::string&) override {
    Fail();
  }

  nirnay::ExecutionIngestResult IngestBrokerExecution(
      const nirnay::BrokerExecutionEvidence&,
      const nirnay::BrokerExecutionVerifier&) override {
    Fail();
  }

  void VerifyProjection() override {
    Fail();
  }

  int begin_calls = 0;

 private:
  [[noreturn]] static void Fail() {
    throw std::logic_error("unexpected dispatch store transition");
  }
};

class FixtureExecutionVerifier final : public nirnay::BrokerExecutionVerifier {
 public:
  bool Verify(const nirnay::BrokerExecutionEvidence& evidence,
              const OrderProposal&,
              const RoutePermission&,
              nirnay::VerifiedBrokerExecution* verified,
              std::string* error) const override {
    ++calls;
    if (!accept || verified == nullptr) {
      if (error != nullptr)
        *error = "fixture evidence rejected";
      return false;
    }
    quant::Json document;
    std::string parse_error;
    if (!quant::Json::Parse(
            evidence.raw_evidence_json, &document, &parse_error) ||
        document.type() != quant::Json::Type::kObject) {
      if (error != nullptr)
        *error = "fixture evidence JSON rejected";
      return false;
    }
    const quant::Json* token = document.Find("fixture_token");
    const quant::Json* fill = document.Find("fill");
    if (token == nullptr || token->type() != quant::Json::Type::kString ||
        token->as_string() != "valid-test-evidence" || fill == nullptr ||
        fill->type() != quant::Json::Type::kObject ||
        document.object().size() != 2) {
      if (error != nullptr)
        *error = "fixture evidence contract rejected";
      return false;
    }
    auto fill_object = fill->object();
    fill_object["raw_evidence_sha256"] =
        quant::Json::String(quant::Sha256Hex(evidence.raw_evidence_json));
    nirnay::accounting::BrokerFill parsed;
    if (!nirnay::accounting::ParseBrokerFill(
            quant::Json::ObjectValue(fill_object), &parsed, &parse_error)) {
      if (error != nullptr)
        *error = parse_error;
      return false;
    }
    verified->fill = std::move(parsed);
    verified->verifier_id = "fixture-execution-verifier-v1";
    return true;
  }

  mutable int calls = 0;
  bool accept = true;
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
  permission.valid_from_utc_ns = NowNs() - 60 * kSecNs;
  permission.expires_at_utc_ns = NowNs() + 3600 * kSecNs;
  permission.fencing_epoch = 7;
  return permission;
}

OrderProposal Proposal(const std::string& suffix = "1") {
  OrderProposal proposal;
  proposal.proposal_id = "proposal-" + suffix;
  proposal.client_order_id = ("client-" + suffix).substr(0, 20);
  proposal.strategy_artifact_sha256 = std::string(64, 'b');
  proposal.canonical_instrument_id =
      "NSE-CASH-14cfc95d85251914eae612536c350312";
  proposal.listing_id = "NSE-CASH-LISTING-TEST";
  proposal.contract_revision = "offline-contract-v1";
  proposal.instrument_registry_revision = std::string(64, 'c');
  proposal.instrument_resolution_proof_sha256 = std::string(64, 'c');
  proposal.side = "BUY";
  proposal.order_type = "LIMIT";
  proposal.product = "D";
  proposal.time_in_force = "DAY";
  proposal.quantity = 1;
  proposal.limit_price_paise = 10000;
  proposal.max_notional_paise = 10000;
  proposal.created_at_utc_ns = NowNs() - 10 * kSecNs;
  proposal.expires_at_utc_ns = NowNs() + 3600 * kSecNs;
  proposal.provider_instrument_id = "TEST_KEY";
  proposal.market_date = "2026-12-10";
  proposal.instrument_resolution_proof.canonical_instrument_id =
      proposal.canonical_instrument_id;
  proposal.instrument_resolution_proof.exchange = "NSE";
  proposal.instrument_resolution_proof.segment = "NSE_EQ";
  proposal.instrument_resolution_proof.instrument_class = "CASH_EQUITY";
  proposal.instrument_resolution_proof.identity_contract_digest =
      std::string(64, '1');
  proposal.instrument_resolution_proof.identity_definition_digest =
      std::string(64, '2');
  proposal.instrument_resolution_proof.identity_resolution_digest =
      proposal.instrument_resolution_proof_sha256;
  proposal.instrument_resolution_proof.listing_id = proposal.listing_id;
  proposal.instrument_resolution_proof.listing_observation_digest =
      std::string(64, '3');
  proposal.instrument_resolution_proof.provider = "upstox";
  proposal.instrument_resolution_proof.provider_instrument_id =
      proposal.provider_instrument_id;
  proposal.instrument_resolution_proof.provider_mapping_observation_digest =
      std::string(64, '4');
  proposal.instrument_resolution_proof.registry_revision_digest =
      proposal.instrument_registry_revision;
  proposal.instrument_resolution_proof.market_date = proposal.market_date;
  proposal.instrument_resolution_proof.known_at_utc_ns =
      proposal.created_at_utc_ns;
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
  authorization.expires_at_utc_ns = NowNs() + 3600 * kSecNs;
  authorization.reservation_cash_paise =
      proposal.side == "BUY" ? proposal.max_notional_paise : 0;
  authorization.reservation_sell_quantity =
      proposal.side == "SELL" ? proposal.quantity : 0;
  authorization.signed_artifact.type = nirnay::ArtifactType::kRiskAuthorization;
  authorization.signed_artifact.schema_version = 1;
  authorization.signed_artifact.issuer = "offline-risk-issuer";
  authorization.signed_artifact.key_id = "offline-risk-key";
  authorization.signed_artifact.audience = "offline-execution-test";
  authorization.signed_artifact.issued_at_ns = NowNs() - 60 * kSecNs;
  authorization.signed_artifact.not_before_ns =
      authorization.signed_artifact.issued_at_ns;
  authorization.signed_artifact.expires_at_ns = authorization.expires_at_utc_ns;
  authorization.signed_artifact.nonce =
      quant::Sha256Hex("offline-risk-nonce-" + suffix).substr(0, 16);
  authorization.signed_artifact.policy_revision =
      authorization.risk_policy_version;
  authorization.signed_artifact.revocation_epoch = 0;
  authorization.signed_artifact.signature_hex = std::string(128, '0');
  return authorization;
}

nirnay::accounting::BrokerFill Fill(const OrderProposal& proposal,
                                    const RoutePermission& permission,
                                    const std::string& execution_id,
                                    int64_t quantity,
                                    int64_t price_paise,
                                    int64_t fees_paise = 0) {
  nirnay::accounting::BrokerFill fill;
  fill.broker = permission.broker;
  fill.execution_id = execution_id;
  fill.proposal_id = proposal.proposal_id;
  fill.legal_entity = permission.legal_entity;
  fill.account_id = permission.account_id;
  fill.canonical_instrument_id = proposal.canonical_instrument_id;
  fill.side = proposal.side == "BUY"
                  ? nirnay::accounting::BrokerFill::Side::kBuy
                  : nirnay::accounting::BrokerFill::Side::kSell;
  fill.quantity = quantity;
  fill.price_paise = price_paise;
  fill.fees_paise = fees_paise;
  fill.occurred_at_utc_ns = NowNs() - 2000000;
  fill.recorded_at_utc_ns = NowNs() - 1000000;
  fill.raw_evidence_sha256 = std::string(64, '0');
  return fill;
}

nirnay::BrokerExecutionEvidence Evidence(
    const nirnay::accounting::BrokerFill& fill) {
  auto fill_json = nirnay::accounting::BrokerFillJson(fill);
  fill_json.erase("raw_evidence_sha256");
  nirnay::BrokerExecutionEvidence evidence;
  evidence.broker = fill.broker;
  evidence.execution_id = fill.execution_id;
  evidence.proposal_id = fill.proposal_id;
  evidence.raw_evidence_json =
      quant::Json::ObjectValue(
          {
              {"fill", quant::Json::ObjectValue(fill_json)},
              {"fixture_token", quant::Json::String("valid-test-evidence")},
          })
          .Dump();
  return evidence;
}

CommittedOrder CompleteRoute(PostgresExecutionStore& store,
                             const FixtureVerifier& verifier,
                             const OrderProposal& proposal,
                             const RoutePermission& permission,
                             const std::string& suffix,
                             bool acknowledged = true) {
  const auto committed =
      store.CommitAuthorizedOrder(permission,
                                  Authorization(proposal, permission, suffix),
                                  proposal,
                                  verifier);
  const auto prepared = store.BeginDispatch(
      committed, proposal, permission, verifier, "worker-fill-" + suffix);
  TransportResult result;
  result.outcome = acknowledged ? TransportResult::Outcome::kAcknowledged
                                : TransportResult::Outcome::kAmbiguous;
  result.broker_order_id = acknowledged ? "broker-fill-" + suffix : "";
  result.external_correlation_id = acknowledged ? "" : "unknown-fill-" + suffix;
  result.reason_code =
      acknowledged ? "typed_contract_outcome" : "timeout_after_possible_send";
  result.raw_evidence_json = "{\"fixture\":\"fill_route\"}";
  return store.CompleteDispatch(prepared.command, result);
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
      "TRUNCATE execution.journal_events,execution.aggregate_heads,"
      "execution.account_snapshots,execution.risk_authorization_consumptions,"
      "execution.broker_execution_evidence,execution.accounting_postings,"
      "execution.execution_ids,execution.accounting_entries,"
      "execution.reservations,execution.outbox,execution.orders "
      "RESTART IDENTITY CASCADE");
  if (PQresultStatus(result) != PGRES_COMMAND_OK) {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("test database reset failed");
  }
  PQclear(result);
  result = PQexec(connection,
                  "UPDATE execution.journal_heads SET last_sequence=0,"
                  "last_record_hash=repeat('0',64),last_hash_version=1,"
                  "updated_at_utc_ns=0 WHERE stream_id='execution'");
  if (PQresultStatus(result) != PGRES_COMMAND_OK ||
      std::string(PQcmdTuples(result)) != "1") {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("test journal-head reset failed");
  }
  PQclear(result);
  result = PQexec(connection,
                  "ALTER TABLE execution.journal_events VALIDATE CONSTRAINT "
                  "journal_hash_version_valid");
  if (PQresultStatus(result) != PGRES_COMMAND_OK) {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("test journal constraint restoration failed");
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

void ExecuteFixture(const std::string& sql, const std::string& argument = "") {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  PGconn* connection = PQconnectdb(dsn);
  const char* values[] = {argument.c_str()};
  PGresult* result = PQexecParams(connection,
                                  sql.c_str(),
                                  argument.empty() ? 0 : 1,
                                  nullptr,
                                  values,
                                  nullptr,
                                  nullptr,
                                  0);
  const bool ok =
      result != nullptr && (PQresultStatus(result) == PGRES_COMMAND_OK ||
                            PQresultStatus(result) == PGRES_TUPLES_OK);
  const std::string detail = ok ? "" : PQerrorMessage(connection);
  PQclear(result);
  PQfinish(connection);
  if (!ok)
    throw std::runtime_error("test database fixture failed: " + detail +
                             " sql=" + sql);
}

std::string TextScalar(const std::string& sql, const std::string& argument) {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  PGconn* connection = PQconnectdb(dsn);
  const char* values[] = {argument.c_str()};
  PGresult* result = PQexecParams(
      connection, sql.c_str(), 1, nullptr, values, nullptr, nullptr, 0);
  if (result == nullptr || PQresultStatus(result) != PGRES_TUPLES_OK ||
      PQntuples(result) != 1) {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("test text scalar query failed");
  }
  const std::string value = PQgetvalue(result, 0, 0);
  PQclear(result);
  PQfinish(connection);
  return value;
}

void ExpectCorruptDispatchRejected(const std::string& suffix,
                                   const std::string& mutation,
                                   const char* message,
                                   bool retry_must_fail = true,
                                   const std::string& drop_constraint = "",
                                   const std::string& restore_constraint = "") {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal(suffix);
  const RiskAuthorization authorization =
      Authorization(proposal, permission, suffix);
  const CommittedOrder committed = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier);
  if (!drop_constraint.empty())
    ExecuteFixture(drop_constraint);
  ExecuteFixture(mutation, proposal.proposal_id);
  if (!restore_constraint.empty())
    ExecuteFixture(restore_constraint);
  const std::string order_status_before =
      TextScalar("SELECT status FROM execution.orders WHERE proposal_id=$1",
                 proposal.proposal_id);
  const std::string outbox_status_before =
      TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                 proposal.proposal_id);
  const int64_t released_before = Scalar(
      "SELECT COUNT(*) FROM execution.reservations WHERE proposal_id=$1 "
      "AND status='RELEASED'",
      proposal.proposal_id);
  ScriptedTransport transport(store, TransportResult::Outcome::kAcknowledged);
  ExecutionGateway gateway(store, verifier, &transport, &allow_dispatch);
  std::string error;
  bool rejected = false;
  try {
    (void)gateway.Dispatch(
        committed, proposal, permission, "worker-corrupt", &error);
  } catch (const std::exception&) {
    rejected = true;
  }
  Check(rejected && transport.calls == 0, message);
  Check(
      TextScalar("SELECT status FROM execution.orders WHERE proposal_id=$1",
                 proposal.proposal_id) == order_status_before &&
          TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                     proposal.proposal_id) == outbox_status_before,
      "rejected dispatch has no partial order/outbox transition");
  Check(
      Scalar("SELECT COUNT(*) FROM execution.reservations WHERE "
             "proposal_id=$1 AND status='RELEASED'",
             proposal.proposal_id) == released_before &&
          Scalar("SELECT COUNT(*) FROM execution.accounting_postings", "") == 0,
      "rejected dispatch causes no reservation release or financial posting");
  if (retry_must_fail) {
    bool retry_rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(
          permission, authorization, proposal, verifier);
    } catch (const std::exception&) {
      retry_rejected = true;
    }
    Check(retry_rejected,
          "exact commit retry cannot hide inconsistent persisted records");
  }
}

void RunCrossRecordIntegration() {
  ExpectCorruptDispatchRejected(
      "missing-reservation",
      "UPDATE execution.reservations SET proposal_id='orphan-'||proposal_id "
      "WHERE proposal_id=$1",
      "missing reservation rejected at dispatch",
      true,
      "ALTER TABLE execution.reservations DROP CONSTRAINT "
      "reservations_order_fk",
      "ALTER TABLE execution.reservations ADD CONSTRAINT reservations_order_fk "
      "FOREIGN KEY(proposal_id) REFERENCES execution.orders(proposal_id) "
      "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID");
  ExpectCorruptDispatchRejected(
      "deleted-reservation",
      "DELETE FROM execution.reservations WHERE proposal_id=$1",
      "deleted reservation rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "wrong-authorization",
      "UPDATE execution.reservations SET "
      "authorization_id='wrong-authorization' "
      "WHERE proposal_id=$1",
      "wrong reservation authorization ID rejected at dispatch");
  ExpectCorruptDispatchRejected("wrong-amount",
                                "UPDATE execution.reservations SET "
                                "reserved_cash_paise=reserved_cash_paise+1 "
                                "WHERE proposal_id=$1",
                                "wrong reserved amount rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "wrong-account",
      "UPDATE execution.reservations SET account_id='wrong-account' "
      "WHERE proposal_id=$1",
      "wrong reservation account rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "wrong-legal-entity",
      "UPDATE execution.reservations SET legal_entity='wrong-portfolio-owner' "
      "WHERE proposal_id=$1",
      "wrong reservation legal-entity ownership rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "expired-reservation",
      "UPDATE execution.reservations SET expires_at_utc_ns=1 "
      "WHERE proposal_id=$1",
      "expired reservation rejected at dispatch",
      false);
  ExpectCorruptDispatchRejected(
      "released-reservation",
      "UPDATE execution.reservations SET status='RELEASED',"
      "remaining_cash_paise=0,remaining_quantity=0 WHERE proposal_id=$1",
      "released reservation rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "consumed-reservation",
      "UPDATE execution.reservations SET status='CONSUMED',"
      "remaining_cash_paise=0,remaining_quantity=0 WHERE proposal_id=$1",
      "consumed reservation rejected at dispatch",
      true,
      "ALTER TABLE execution.reservations DROP CONSTRAINT "
      "reservations_state_valid",
      "ALTER TABLE execution.reservations ADD CONSTRAINT "
      "reservations_state_valid "
      "CHECK(status IN ('RESERVED','RELEASED')) NOT VALID");
  ExpectCorruptDispatchRejected(
      "legacy-reservation",
      "UPDATE execution.reservations SET account_id=NULL,legal_entity=NULL,"
      "broker=NULL,venue=NULL,segment=NULL,currency=NULL,"
      "route_permission_sha256=NULL WHERE proposal_id=$1",
      "legacy reservation without ownership evidence fails closed",
      true,
      "ALTER TABLE execution.reservations DROP CONSTRAINT "
      "reservations_ownership_valid",
      "ALTER TABLE execution.reservations ADD CONSTRAINT "
      "reservations_ownership_valid CHECK(authorization_id IS NOT NULL AND "
      "btrim(authorization_id)<>'' AND proposal_id IS NOT NULL AND "
      "btrim(proposal_id)<>'' AND account_id IS NOT NULL AND "
      "btrim(account_id)<>'' AND legal_entity IS NOT NULL AND "
      "btrim(legal_entity)<>'' AND broker IS NOT NULL AND btrim(broker)<>'' "
      "AND venue IS NOT NULL AND btrim(venue)<>'' AND segment IS NOT NULL AND "
      "btrim(segment)<>'' AND currency IS NOT NULL AND currency='INR' AND "
      "route_permission_sha256 IS NOT NULL AND route_permission_sha256 ~ "
      "'^[0-9a-f]{64}$' AND expires_at_utc_ns>0) NOT VALID");
  ExpectCorruptDispatchRejected(
      "extended-reservation-expiry",
      "UPDATE execution.reservations SET expires_at_utc_ns=expires_at_utc_ns+1 "
      "WHERE proposal_id=$1",
      "reservation expiry later than authorization rejected");
  ExpectCorruptDispatchRejected(
      "shortened-reservation-expiry",
      "UPDATE execution.reservations SET expires_at_utc_ns=expires_at_utc_ns-1 "
      "WHERE proposal_id=$1",
      "reservation expiry earlier than authorization rejected");
  ExpectCorruptDispatchRejected(
      "outbox-route",
      "UPDATE execution.outbox SET route_permission_sha256='corrupt-route' "
      "WHERE proposal_id=$1",
      "outbox route digest mismatch rejected at dispatch",
      true,
      "DO $$ BEGIN ALTER TABLE execution.outbox DROP CONSTRAINT "
      "outbox_authorization_digest_format; ALTER TABLE execution.outbox DROP "
      "CONSTRAINT outbox_authorization_digest_required; END $$",
      "DO $$ BEGIN ALTER TABLE execution.outbox ADD CONSTRAINT "
      "outbox_authorization_digest_format CHECK(command_sha256 ~ "
      "'^[0-9a-f]{64}$' AND route_permission_sha256 ~ '^[0-9a-f]{64}$' AND "
      "risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID; ALTER TABLE "
      "execution.outbox ADD CONSTRAINT outbox_authorization_digest_required "
      "CHECK(command_sha256 IS NOT NULL AND command_sha256 ~ '^[0-9a-f]{64}$' "
      "AND route_permission_sha256 IS NOT NULL AND route_permission_sha256 ~ "
      "'^[0-9a-f]{64}$' AND risk_authorization_sha256 IS NOT NULL AND "
      "risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID; END $$");
  ExpectCorruptDispatchRejected(
      "outbox-risk",
      "UPDATE execution.outbox SET risk_authorization_sha256='corrupt-risk' "
      "WHERE proposal_id=$1",
      "outbox risk digest mismatch rejected at dispatch",
      true,
      "DO $$ BEGIN ALTER TABLE execution.outbox DROP CONSTRAINT "
      "outbox_authorization_digest_format; ALTER TABLE execution.outbox DROP "
      "CONSTRAINT outbox_authorization_digest_required; END $$",
      "DO $$ BEGIN ALTER TABLE execution.outbox ADD CONSTRAINT "
      "outbox_authorization_digest_format CHECK(command_sha256 ~ "
      "'^[0-9a-f]{64}$' AND route_permission_sha256 ~ '^[0-9a-f]{64}$' AND "
      "risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID; ALTER TABLE "
      "execution.outbox ADD CONSTRAINT outbox_authorization_digest_required "
      "CHECK(command_sha256 IS NOT NULL AND command_sha256 ~ '^[0-9a-f]{64}$' "
      "AND route_permission_sha256 IS NOT NULL AND route_permission_sha256 ~ "
      "'^[0-9a-f]{64}$' AND risk_authorization_sha256 IS NOT NULL AND "
      "risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID; END $$");
  ExpectCorruptDispatchRejected(
      "outbox-client",
      "UPDATE execution.outbox SET client_order_id='corrupt-client' "
      "WHERE proposal_id=$1",
      "outbox client-order ID mismatch rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "outbox-fencing",
      "UPDATE execution.outbox SET fencing_epoch=fencing_epoch+1 "
      "WHERE proposal_id=$1",
      "outbox fencing mismatch rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "outbox-sequence",
      "UPDATE execution.outbox SET journal_sequence=journal_sequence+1 "
      "WHERE proposal_id=$1",
      "outbox journal-sequence mismatch rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "outbox-status",
      "UPDATE execution.outbox SET status='ACKNOWLEDGED' WHERE proposal_id=$1",
      "orders/outbox status disagreement rejected at dispatch");
  ExpectCorruptDispatchRejected(
      "outbox-attempts",
      "UPDATE execution.outbox SET dispatch_attempts=dispatch_attempts+1 "
      "WHERE proposal_id=$1",
      "orders/outbox dispatch-attempt disagreement rejected at dispatch");
}

void ExpectCompletionRollback(const std::string& suffix,
                              const std::string& failing_table,
                              TransportResult::Outcome outcome,
                              const char* message) {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal(suffix);
  const CommittedOrder committed =
      store.CommitAuthorizedOrder(permission,
                                  Authorization(proposal, permission, suffix),
                                  proposal,
                                  verifier);
  const auto prepared = store.BeginDispatch(
      committed, proposal, permission, verifier, "worker-completion");
  ExecuteFixture(
      "CREATE OR REPLACE FUNCTION execution.test_fail_update() RETURNS trigger "
      "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'induced update failure'; "
      "END; $$");
  ExecuteFixture("CREATE TRIGGER test_fail_update BEFORE UPDATE ON execution." +
                 failing_table +
                 " FOR EACH ROW EXECUTE FUNCTION execution.test_fail_update()");
  TransportResult result;
  result.outcome = outcome;
  result.broker_order_id = outcome == TransportResult::Outcome::kAcknowledged
                               ? "broker-completion-test"
                               : "";
  bool rejected = false;
  try {
    (void)store.CompleteDispatch(prepared.command, result);
  } catch (const std::exception&) {
    rejected = true;
  }
  ExecuteFixture("DROP TRIGGER test_fail_update ON execution." + failing_table);
  Check(rejected, message);
  Check(
      TextScalar("SELECT status FROM execution.orders WHERE proposal_id=$1",
                 proposal.proposal_id) == "DISPATCHING" &&
          TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                     proposal.proposal_id) == "DISPATCHING" &&
          TextScalar("SELECT status FROM execution.reservations WHERE "
                     "proposal_id=$1",
                     proposal.proposal_id) == "RESERVED" &&
          Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 2,
      "failed completion rolls back every projection and journal update");
}

void RunCompletionIntegration() {
  ExpectCompletionRollback("order-update-failure",
                           "orders",
                           TransportResult::Outcome::kAcknowledged,
                           "failed order projection update rejects completion");
  ExpectCompletionRollback("reservation-update-failure",
                           "reservations",
                           TransportResult::Outcome::kRejected,
                           "failed reservation transition rejects completion");
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal("invalid-outcome");
  const CommittedOrder committed = store.CommitAuthorizedOrder(
      permission,
      Authorization(proposal, permission, "invalid-outcome"),
      proposal,
      verifier);
  const auto prepared = store.BeginDispatch(
      committed, proposal, permission, verifier, "worker-invalid");
  TransportResult invalid;
  invalid.outcome = static_cast<TransportResult::Outcome>(999);
  const CommittedOrder invalid_completed =
      store.CompleteDispatch(prepared.command, invalid);
  Check(invalid_completed.status == "UNKNOWN" &&
            invalid_completed.broker_order_id.empty(),
        "invalid transport outcome enum becomes durable UNKNOWN");
  Reset(store);
  const OrderProposal missing_proposal = Proposal("missing-broker");
  const CommittedOrder missing_commit = store.CommitAuthorizedOrder(
      permission,
      Authorization(missing_proposal, permission, "missing-broker"),
      missing_proposal,
      verifier);
  const auto missing_prepared = store.BeginDispatch(
      missing_commit, missing_proposal, permission, verifier, "worker-missing");
  TransportResult missing_broker;
  missing_broker.outcome = TransportResult::Outcome::kAcknowledged;
  const CommittedOrder missing_completed =
      store.CompleteDispatch(missing_prepared.command, missing_broker);
  Check(missing_completed.status == "UNKNOWN" &&
            missing_completed.broker_order_id.empty() &&
            Scalar("SELECT COUNT(*) FROM execution.reservations WHERE "
                   "proposal_id=$1 AND status='RESERVED'",
                   missing_proposal.proposal_id) == 1,
        "acknowledgment without broker ID becomes UNKNOWN and retains "
        "reservation");
}

void RunExternalIdentifierReadIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  const RoutePermission permission = Permission();
  std::string error;
  Reset(store);
  const OrderProposal rejected_proposal = Proposal("rejected-read");
  const CommittedOrder rejected_commit = store.CommitAuthorizedOrder(
      permission,
      Authorization(rejected_proposal, permission, "rejected-read"),
      rejected_proposal,
      verifier);
  ScriptedTransport rejected_transport(store,
                                       TransportResult::Outcome::kRejected);
  ExecutionGateway rejected_gateway(
      store, verifier, &rejected_transport, &allow_dispatch);
  const CommittedOrder rejected_order =
      rejected_gateway.Dispatch(rejected_commit,
                                rejected_proposal,
                                permission,
                                "worker-rejected",
                                &error);
  const auto queried_rejected =
      store.QueryCommittedOrder(rejected_proposal.proposal_id);
  Check(rejected_order.status == "REJECTED" && queried_rejected.has_value() &&
            queried_rejected->broker_order_id.empty() &&
            queried_rejected->external_correlation_id.empty(),
        "rejected order query does not acquire external order identity");
  store.VerifyProjection();

  Reset(store);
  const OrderProposal corrupt_proposal = Proposal("corrupt-query");
  (void)store.CommitAuthorizedOrder(
      permission,
      Authorization(corrupt_proposal, permission, "corrupt-query"),
      corrupt_proposal,
      verifier);
  ExecuteFixture(
      "UPDATE execution.outbox SET client_order_id='corrupt-query' "
      "WHERE proposal_id=$1",
      corrupt_proposal.proposal_id);
  bool query_rejected = false;
  try {
    (void)store.QueryCommittedOrder(corrupt_proposal.proposal_id);
  } catch (const std::exception&) {
    query_rejected = true;
  }
  Check(query_rejected,
        "corrupted orders/outbox state fails the query API closed");
}

void RunReservationRaceIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal("reservation-race");
  const CommittedOrder committed = store.CommitAuthorizedOrder(
      permission,
      Authorization(proposal, permission, "reservation-race"),
      proposal,
      verifier);

  PostgresExecutionStore thread_store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"),
                                      "nirnay-test-reservation-race");

  PGconn* modifier = PQconnectdb(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  PGresult* result = PQexec(modifier, "BEGIN");
  PQclear(result);
  const char* values[] = {proposal.proposal_id.c_str()};
  result = PQexecParams(modifier,
                        "UPDATE execution.reservations SET "
                        "reserved_cash_paise=reserved_cash_paise+1 "
                        "WHERE proposal_id=$1",
                        1,
                        nullptr,
                        values,
                        nullptr,
                        nullptr,
                        0);
  Check(PQresultStatus(result) == PGRES_COMMAND_OK,
        "concurrent reservation modification fixture holds its row lock");
  PQclear(result);
  std::atomic<int> transport_calls{0};
  std::atomic<bool> dispatched{false};
  std::atomic<bool> worker_finished{false};
  std::thread worker([&]() {
    try {
      struct CountingTransport final : RouteTransport {
        std::atomic<int>* calls;
        TransportResult Submit(const CommittedOrder&,
                               const OrderProposal&,
                               const RoutePermission&,
                               std::string*) override {
          calls->fetch_add(1);
          TransportResult value;
          value.outcome = TransportResult::Outcome::kAcknowledged;
          value.broker_order_id = "broker-race-reservation";
          return value;
        }
      } thread_transport;
      thread_transport.calls = &transport_calls;
      ExecutionGateway gateway(
          thread_store, verifier, &thread_transport, &allow_dispatch);
      std::string error;
      (void)gateway.Dispatch(
          committed, proposal, permission, "worker-lock", &error);
      dispatched.store(true);
    } catch (const std::exception&) {
    }
    worker_finished.store(true);
  });
  PGconn* observer = PQconnectdb(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  const char* application[] = {"nirnay-test-reservation-race"};
  bool lock_wait_observed = false;
  std::string observed_state = "worker produced no observable activity";
  const auto deadline =
      std::chrono::steady_clock::now() + std::chrono::seconds(8);
  while (std::chrono::steady_clock::now() < deadline &&
         !worker_finished.load()) {
    PGresult* observation = PQexecParams(
        observer,
        "SELECT state||':wait='||COALESCE(wait_event_type,'NONE') "
        "FROM pg_stat_activity WHERE application_name=$1 "
        "AND wait_event_type='Lock' AND query LIKE '%execution.reservations%' "
        "AND query LIKE '%FOR UPDATE%'",
        1,
        nullptr,
        application,
        nullptr,
        nullptr,
        0);
    if (observation != nullptr &&
        PQresultStatus(observation) == PGRES_TUPLES_OK &&
        PQntuples(observation) == 1) {
      lock_wait_observed = true;
      observed_state = PQgetvalue(observation, 0, 0);
      PQclear(observation);
      break;
    }
    PQclear(observation);
    std::this_thread::yield();
  }
  if (!lock_wait_observed && !worker_finished.load()) {
    PGresult* activity =
        PQexecParams(observer,
                     "SELECT state||':wait='||COALESCE(wait_event_type,'NONE') "
                     "FROM pg_stat_activity WHERE application_name=$1",
                     1,
                     nullptr,
                     application,
                     nullptr,
                     nullptr,
                     0);
    if (activity != nullptr && PQresultStatus(activity) == PGRES_TUPLES_OK &&
        PQntuples(activity) == 1)
      observed_state = PQgetvalue(activity, 0, 0);
    PQclear(activity);
  }
  Check(
      lock_wait_observed,
      ("reservation lock wait not observed; actual=" + observed_state).c_str());
  result = PQexec(modifier, "ROLLBACK");
  PQclear(result);
  PQfinish(modifier);
  PQfinish(observer);
  worker.join();
  Check(dispatched.load() && transport_calls.load() == 1,
        "concurrent reservation modification cannot corrupt dispatch");
  Check(
      TextScalar("SELECT reserved_cash_paise FROM execution.reservations WHERE "
                 "proposal_id=$1",
                 proposal.proposal_id) == "10000",
      "rolled-back reservation modification leaves approved amount intact");
}

void RunDispatchExpiryContentionIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  auto proposal = Proposal("expiry-lock-race");
  proposal.expires_at_utc_ns = NowNs() + 2 * kSecNs;
  const auto committed = store.CommitAuthorizedOrder(
      permission,
      Authorization(proposal, permission, "expiry-lock-race"),
      proposal,
      verifier);
  PostgresExecutionStore worker_store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"),
                                      "nirnay-test-expiry-race");
  PGconn* modifier = PQconnectdb(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  PGresult* result = PQexec(modifier, "BEGIN");
  PQclear(result);
  const char* values[] = {proposal.proposal_id.c_str()};
  result =
      PQexecParams(modifier,
                   "UPDATE execution.reservations SET remaining_cash_paise="
                   "remaining_cash_paise WHERE proposal_id=$1",
                   1,
                   nullptr,
                   values,
                   nullptr,
                   nullptr,
                   0);
  Check(PQresultStatus(result) == PGRES_COMMAND_OK,
        "expiry contention fixture holds the reservation row lock");
  PQclear(result);
  ScriptedTransport transport(worker_store,
                              TransportResult::Outcome::kAcknowledged);
  ExecutionGateway gateway(worker_store, verifier, &transport, &allow_dispatch);
  std::atomic<bool> dispatched{false};
  std::atomic<bool> finished{false};
  std::string error;
  std::thread worker([&]() {
    try {
      (void)gateway.Dispatch(
          committed, proposal, permission, "worker-expiry-race", &error);
      dispatched.store(true);
    } catch (const std::exception&) {
    }
    finished.store(true);
  });
  PGconn* observer = PQconnectdb(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  const char* application[] = {"nirnay-test-expiry-race"};
  bool lock_wait_observed = false;
  const auto deadline =
      std::chrono::steady_clock::now() + std::chrono::seconds(8);
  while (std::chrono::steady_clock::now() < deadline && !finished.load()) {
    PGresult* activity = PQexecParams(
        observer,
        "SELECT 1 FROM pg_stat_activity WHERE application_name=$1 AND "
        "wait_event_type='Lock' AND query LIKE '%execution.reservations%' "
        "AND query LIKE '%FOR UPDATE%'",
        1,
        nullptr,
        application,
        nullptr,
        nullptr,
        0);
    if (activity != nullptr && PQresultStatus(activity) == PGRES_TUPLES_OK &&
        PQntuples(activity) == 1) {
      lock_wait_observed = true;
      PQclear(activity);
      break;
    }
    PQclear(activity);
    std::this_thread::yield();
  }
  Check(lock_wait_observed,
        "dispatch expiry contention reaches the row-lock wait");
  if (lock_wait_observed)
    std::this_thread::sleep_for(std::chrono::milliseconds(2500));
  result = PQexec(modifier, "ROLLBACK");
  PQclear(result);
  PQfinish(modifier);
  PQfinish(observer);
  worker.join();
  Check(
      !dispatched.load() && transport.calls == 0 &&
          TextScalar("SELECT status FROM execution.orders WHERE proposal_id=$1",
                     proposal.proposal_id) == "COMMITTED",
      "expiry during lock contention prevents any external transport call");
  store.VerifyProjection();
}

void RunDispatchLeaseOverflowIntegration() {
  constexpr int64_t kMaximum = std::numeric_limits<int64_t>::max();
  const FixtureVerifier verifier;
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  {
    BoundaryClock clock;
    clock.now_utc_ns = kMaximum - 1;
    PostgresExecutionStore store(
        dsn, "nirnay-test-begin-lease-overflow", 2 * kSecNs, &clock, 0);
    Reset(store);
    RoutePermission permission = Permission();
    permission.expires_at_utc_ns = kMaximum;
    OrderProposal proposal = Proposal("lease-begin-overflow");
    proposal.expires_at_utc_ns = kMaximum;
    RiskAuthorization authorization =
        Authorization(proposal, permission, "lease-begin-overflow");
    authorization.expires_at_utc_ns = kMaximum;
    authorization.signed_artifact.expires_at_ns = kMaximum;
    const auto committed = store.CommitAuthorizedOrder(
        permission, authorization, proposal, verifier);
    bool rejected = false;
    try {
      (void)store.BeginDispatch(
          committed, proposal, permission, verifier, "worker-lease-overflow");
    } catch (const std::exception&) {
      rejected = true;
    }
    const auto persisted = store.QueryCommittedOrder(proposal.proposal_id);
    Check(rejected && persisted.has_value() &&
              persisted->status == "COMMITTED" &&
              persisted->dispatch_attempts == 0 &&
              Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 1,
          "BeginDispatch rejects lease-expiry overflow without mutation");
  }
  {
    BoundaryClock clock;
    clock.now_utc_ns = kMaximum - 60 * kSecNs;
    PostgresExecutionStore store(
        dsn, "nirnay-test-heartbeat-lease-overflow", 30 * kSecNs, &clock, 0);
    Reset(store);
    RoutePermission permission = Permission();
    permission.expires_at_utc_ns = kMaximum;
    OrderProposal proposal = Proposal("lease-heartbeat-overflow");
    proposal.expires_at_utc_ns = kMaximum;
    RiskAuthorization authorization =
        Authorization(proposal, permission, "lease-heartbeat-overflow");
    authorization.expires_at_utc_ns = kMaximum;
    authorization.signed_artifact.expires_at_ns = kMaximum;
    const auto committed = store.CommitAuthorizedOrder(
        permission, authorization, proposal, verifier);
    const auto prepared = store.BeginDispatch(
        committed, proposal, permission, verifier, "worker-heartbeat-overflow");
    Check(prepared.command.lease_expires_at_utc_ns == kMaximum - 30 * kSecNs,
          "near-int64-maximum dispatch lease remains exact when in range");
    ExecuteFixture("UPDATE execution.outbox SET lease_expires_at_utc_ns=" +
                       std::to_string(kMaximum) + " WHERE proposal_id=$1",
                   proposal.proposal_id);
    clock.now_utc_ns = kMaximum - kSecNs;
    bool rejected = false;
    try {
      (void)store.HeartbeatDispatch(prepared.command,
                                    "worker-heartbeat-overflow");
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected &&
              Scalar("SELECT lease_expires_at_utc_ns FROM execution.outbox "
                     "WHERE proposal_id=$1",
                     proposal.proposal_id) == kMaximum &&
              Scalar("SELECT heartbeat_at_utc_ns FROM execution.outbox WHERE "
                     "proposal_id=$1",
                     proposal.proposal_id) == kMaximum - 60 * kSecNs,
          "HeartbeatDispatch rejects lease-expiry overflow without mutation");
  }
}

bool SqlRejected(const std::string& sql, const std::string& argument = "") {
  PGconn* connection = PQconnectdb(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  const char* values[] = {argument.c_str()};
  PGresult* result = PQexecParams(connection,
                                  sql.c_str(),
                                  argument.empty() ? 0 : 1,
                                  nullptr,
                                  values,
                                  nullptr,
                                  nullptr,
                                  0);
  const bool rejected =
      result == nullptr || (PQresultStatus(result) != PGRES_COMMAND_OK &&
                            PQresultStatus(result) != PGRES_TUPLES_OK);
  PQclear(result);
  PQfinish(connection);
  return rejected;
}

void ExpectVerificationFailure(const std::string& suffix,
                               const std::string& mutation,
                               const char* message,
                               int lifecycle = 0,
                               const std::string& drop_constraint = "",
                               const std::string& restore_constraint = "") {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal(suffix);
  const CommittedOrder committed =
      store.CommitAuthorizedOrder(permission,
                                  Authorization(proposal, permission, suffix),
                                  proposal,
                                  verifier);
  if (lifecycle >= 1) {
    const auto prepared = store.BeginDispatch(
        committed, proposal, permission, verifier, "worker-verify");
    if (lifecycle == 2) {
      TransportResult result;
      result.outcome = TransportResult::Outcome::kAcknowledged;
      result.broker_order_id = "broker-verify";
      result.raw_evidence_json = "{\"fixture\":\"verification\"}";
      (void)store.CompleteDispatch(prepared.command, result);
    }
  }
  if (!drop_constraint.empty())
    ExecuteFixture(drop_constraint);
  ExecuteFixture(mutation, proposal.proposal_id);
  if (!restore_constraint.empty())
    ExecuteFixture(restore_constraint);
  bool rejected = false;
  try {
    store.VerifyProjection();
  } catch (const std::exception&) {
    rejected = true;
  }
  Check(rejected, message);
}

void RunProjectionCorruptionIntegration() {
  ExpectVerificationFailure(
      "verify-missing-reservation",
      "DELETE FROM execution.reservations WHERE proposal_id=$1",
      "verification detects a missing reservation");
  ExpectVerificationFailure(
      "verify-orphan-reservation",
      "INSERT INTO execution.reservations(authorization_id,proposal_id,"
      "reserved_cash_paise,remaining_cash_paise,reserved_quantity,"
      "remaining_quantity,status,expires_at_utc_ns,account_id,legal_entity,"
      "broker,"
      "venue,segment,currency,route_permission_sha256) "
      "SELECT 'orphan-authorization','orphan-reservation',reserved_cash_paise,"
      "remaining_cash_paise,reserved_quantity,remaining_quantity,status,"
      "expires_at_utc_ns,account_id,legal_entity,broker,venue,segment,currency,"
      "route_permission_sha256 FROM execution.reservations WHERE "
      "proposal_id=$1",
      "verification detects an orphan reservation",
      0,
      "ALTER TABLE execution.reservations DROP CONSTRAINT "
      "reservations_order_fk",
      "ALTER TABLE execution.reservations ADD CONSTRAINT reservations_order_fk "
      "FOREIGN KEY(proposal_id) REFERENCES execution.orders(proposal_id) "
      "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID");
  ExpectVerificationFailure(
      "verify-orphan-outbox",
      "INSERT INTO execution.outbox(proposal_id,client_order_id,command_sha256,"
      "journal_sequence,fencing_epoch,status,dispatch_attempts,updated_at_utc_"
      "ns,"
      "route_permission_sha256,risk_authorization_sha256) "
      "SELECT 'orphan-outbox','orphan-client',repeat('a',64),1,fencing_epoch,"
      "'COMMITTED',0,updated_at_utc_ns,route_permission_sha256,"
      "risk_authorization_sha256 FROM execution.outbox WHERE proposal_id=$1",
      "verification detects an orphan outbox record",
      0,
      "ALTER TABLE execution.outbox DROP CONSTRAINT outbox_order_fk",
      "ALTER TABLE execution.outbox ADD CONSTRAINT outbox_order_fk "
      "FOREIGN KEY(proposal_id) REFERENCES execution.orders(proposal_id) "
      "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID");
  ExpectVerificationFailure(
      "verify-missing-order",
      "WITH deleted_consumption AS (DELETE FROM "
      "execution.risk_authorization_consumptions WHERE proposal_id=$1 "
      "RETURNING proposal_id) DELETE FROM execution.orders WHERE "
      "proposal_id=$1",
      "verification detects an outbox/reservation referencing a missing order",
      0,
      "DO $$ BEGIN ALTER TABLE execution.outbox DROP CONSTRAINT "
      "outbox_order_fk; "
      "ALTER TABLE execution.reservations DROP CONSTRAINT "
      "reservations_order_fk; "
      "END $$",
      "DO $$ BEGIN ALTER TABLE execution.outbox ADD CONSTRAINT outbox_order_fk "
      "FOREIGN KEY(proposal_id) REFERENCES execution.orders(proposal_id) "
      "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID; "
      "ALTER TABLE execution.reservations ADD CONSTRAINT reservations_order_fk "
      "FOREIGN KEY(proposal_id) REFERENCES execution.orders(proposal_id) "
      "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID; END $$");
  ExpectVerificationFailure(
      "verify-reservation-account",
      "UPDATE execution.reservations SET account_id='wrong-account' "
      "WHERE proposal_id=$1",
      "verification detects reservation/order ownership disagreement");
  ExpectVerificationFailure(
      "verify-unknown-event",
      "INSERT INTO execution.journal_events(sequence,event_id,aggregate_id,"
      "aggregate_version,event_type,payload_json,previous_hash,record_hash,"
      "recorded_at_utc_ns) SELECT 2,'unknown-event',proposal_id,2,"
      "'DISPATCH_FUTURE','{}','00','unknown-hash',1 FROM execution.orders "
      "WHERE proposal_id=$1",
      "verification rejects an unknown journal event");
  ExpectVerificationFailure(
      "verify-duplicate-commit",
      "INSERT INTO execution.journal_events(sequence,event_id,aggregate_id,"
      "aggregate_version,event_type,payload_json,previous_hash,record_hash,"
      "recorded_at_utc_ns) SELECT "
      "2,'duplicate-commit',aggregate_id,2,event_type,"
      "payload_json,'00','duplicate-commit-hash',1 FROM "
      "execution.journal_events "
      "WHERE aggregate_id=$1",
      "verification rejects a duplicate order commit event");
  ExpectVerificationFailure(
      "verify-post-terminal-start",
      "INSERT INTO execution.journal_events(sequence,event_id,aggregate_id,"
      "aggregate_version,event_type,payload_json,previous_hash,record_hash,"
      "recorded_at_utc_ns) SELECT 4,'post-terminal-start',aggregate_id,4,"
      "'DISPATCH_STARTED',payload_json,'00','post-terminal-hash',1 "
      "FROM execution.journal_events WHERE aggregate_id=$1 AND "
      "event_type='DISPATCH_STARTED'",
      "verification rejects dispatch start after acknowledgment",
      2);
  ExpectVerificationFailure(
      "verify-duplicate-completion",
      "INSERT INTO execution.journal_events(sequence,event_id,aggregate_id,"
      "aggregate_version,event_type,payload_json,previous_hash,record_hash,"
      "recorded_at_utc_ns) SELECT 4,'duplicate-completion',aggregate_id,4,"
      "event_type,payload_json,'00','duplicate-completion-hash',1 "
      "FROM execution.journal_events WHERE aggregate_id=$1 AND "
      "event_type='DISPATCH_ACKNOWLEDGED'",
      "verification rejects duplicate dispatch completion",
      2);
  ExpectVerificationFailure(
      "verify-completion-without-start",
      "INSERT INTO execution.journal_events(sequence,event_id,aggregate_id,"
      "aggregate_version,event_type,payload_json,previous_hash,record_hash,"
      "recorded_at_utc_ns) SELECT 2,'completion-without-start',proposal_id,2,"
      "'DISPATCH_ACKNOWLEDGED',json_build_object('proposal_id',proposal_id,"
      "'status','ACKNOWLEDGED','dispatch_attempt',1)::text,'00',"
      "'completion-without-start-hash',1 FROM execution.orders WHERE "
      "proposal_id=$1",
      "verification rejects completion without dispatch start");
  ExpectVerificationFailure(
      "verify-attempt-number",
      "UPDATE execution.journal_events SET "
      "payload_json=replace(payload_json,'\"dispatch_attempt\":1',"
      "'\"dispatch_attempt\":2') WHERE aggregate_id=$1 AND "
      "event_type='DISPATCH_STARTED'",
      "verification rejects an incorrect dispatch attempt number",
      1);
  ExpectVerificationFailure(
      "verify-sequence-gap",
      "UPDATE execution.journal_events SET sequence=3 WHERE aggregate_id=$1 "
      "AND sequence=2",
      "verification rejects a journal sequence gap",
      1);
  ExpectVerificationFailure(
      "verify-order-corruption",
      "UPDATE execution.orders SET client_order_id='corrupt-order-client' "
      "WHERE proposal_id=$1",
      "verification detects a corrupted order projection");
  ExpectVerificationFailure(
      "verify-outbox-corruption",
      "UPDATE execution.outbox SET route_permission_sha256='corrupt-route' "
      "WHERE proposal_id=$1",
      "verification detects a corrupted outbox projection",
      0,
      "DO $$ BEGIN ALTER TABLE execution.outbox DROP CONSTRAINT "
      "outbox_authorization_digest_format; ALTER TABLE execution.outbox DROP "
      "CONSTRAINT outbox_authorization_digest_required; END $$",
      "DO $$ BEGIN ALTER TABLE execution.outbox ADD CONSTRAINT "
      "outbox_authorization_digest_format CHECK(command_sha256 ~ "
      "'^[0-9a-f]{64}$' AND route_permission_sha256 ~ '^[0-9a-f]{64}$' AND "
      "risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID; ALTER TABLE "
      "execution.outbox ADD CONSTRAINT outbox_authorization_digest_required "
      "CHECK(command_sha256 IS NOT NULL AND command_sha256 ~ '^[0-9a-f]{64}$' "
      "AND route_permission_sha256 IS NOT NULL AND route_permission_sha256 ~ "
      "'^[0-9a-f]{64}$' AND risk_authorization_sha256 IS NOT NULL AND "
      "risk_authorization_sha256 ~ '^[0-9a-f]{64}$') NOT VALID; END $$");
  ExpectVerificationFailure(
      "verify-legacy-ownership",
      "UPDATE execution.reservations SET account_id=NULL WHERE proposal_id=$1",
      "verification rejects legacy incomplete ownership",
      0,
      "ALTER TABLE execution.reservations DROP CONSTRAINT "
      "reservations_ownership_valid",
      "ALTER TABLE execution.reservations ADD CONSTRAINT "
      "reservations_ownership_valid CHECK(authorization_id IS NOT NULL AND "
      "btrim(authorization_id)<>'' AND proposal_id IS NOT NULL AND "
      "btrim(proposal_id)<>'' AND account_id IS NOT NULL AND "
      "btrim(account_id)<>'' AND legal_entity IS NOT NULL AND "
      "btrim(legal_entity)<>'' AND broker IS NOT NULL AND btrim(broker)<>'' "
      "AND venue IS NOT NULL AND btrim(venue)<>'' AND segment IS NOT NULL AND "
      "btrim(segment)<>'' AND currency IS NOT NULL AND currency='INR' AND "
      "route_permission_sha256 IS NOT NULL AND route_permission_sha256 ~ "
      "'^[0-9a-f]{64}$' AND expires_at_utc_ns>0) NOT VALID");

  ExpectVerificationFailure(
      "verify-broker-order-id",
      "UPDATE execution.orders SET broker_order_id='corrupt-broker-id' "
      "WHERE proposal_id=$1",
      "verification detects a corrupted acknowledged broker order ID",
      2);
  ExpectVerificationFailure(
      "verify-active-worker",
      "UPDATE execution.outbox SET worker_id='wrong-worker' WHERE "
      "proposal_id=$1",
      "verification detects an active attempt worker mismatch",
      1);
  ExpectVerificationFailure(
      "verify-active-attempt",
      "UPDATE execution.outbox SET dispatch_attempt_id='wrong-attempt' "
      "WHERE proposal_id=$1",
      "verification detects an active attempt identity mismatch",
      1);
  ExpectVerificationFailure(
      "verify-active-recovery-proof",
      "UPDATE execution.outbox SET recovery_token_sha256=NULL WHERE "
      "proposal_id=$1",
      "verification detects missing active attempt recovery proof",
      1);
  ExpectVerificationFailure("verify-active-lease",
                            "UPDATE execution.outbox SET "
                            "lease_expires_at_utc_ns=NULL WHERE proposal_id=$1",
                            "verification detects a missing active lease",
                            1);
  ExpectVerificationFailure(
      "verify-extended-expiry",
      "UPDATE execution.reservations SET expires_at_utc_ns=expires_at_utc_ns+1 "
      "WHERE proposal_id=$1",
      "verification detects reservation expiry beyond authorization");
  ExpectVerificationFailure(
      "verify-shortened-expiry",
      "UPDATE execution.reservations SET expires_at_utc_ns=expires_at_utc_ns-1 "
      "WHERE proposal_id=$1",
      "verification detects independently shortened reservation expiry");

  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal("constraint-enforcement");
  (void)store.CommitAuthorizedOrder(
      permission,
      Authorization(proposal, permission, "constraint-enforcement"),
      proposal,
      verifier);
  Check(SqlRejected(
            "INSERT INTO execution.reservations(authorization_id,"
            "proposal_id,reserved_cash_paise,remaining_cash_paise,"
            "reserved_quantity,remaining_quantity,status,expires_at_utc_ns) "
            "SELECT 'duplicate-reservation',proposal_id,reserved_cash_paise,"
            "remaining_cash_paise,reserved_quantity,remaining_quantity,"
            "status,expires_at_utc_ns FROM execution.reservations "
            "WHERE proposal_id=$1",
            proposal.proposal_id),
        "database uniqueness prevents duplicate reservations");
  Check(SqlRejected("UPDATE execution.reservations SET account_id=NULL "
                    "WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database ownership check rejects new incomplete writes");
  Check(SqlRejected("UPDATE execution.reservations SET status='CONSUMED' "
                    "WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database state check rejects invalid reservation states");
  Check(SqlRejected("UPDATE execution.reservations SET reserved_cash_paise=0 "
                    "WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database rejects a zero-cash BUY reservation");
  Check(SqlRejected("UPDATE execution.reservations SET reserved_quantity=1 "
                    "WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database rejects a mixed cash-and-quantity reservation");
  Check(SqlRejected("UPDATE execution.reservations SET remaining_cash_paise=-1 "
                    "WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database rejects a negative remaining cash reservation");
  Check(SqlRejected("UPDATE execution.outbox SET "
                    "route_permission_sha256='bad-digest' WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database digest check rejects malformed authorization references");
  Check(
      SqlRejected("INSERT INTO execution.outbox(proposal_id,client_order_id,"
                  "command_sha256,journal_sequence,fencing_epoch,status,"
                  "dispatch_attempts,updated_at_utc_ns,route_permission_sha256,"
                  "risk_authorization_sha256) SELECT 'orphan-enforced',"
                  "'orphan-enforced-client',repeat('a',64),1,fencing_epoch,"
                  "'COMMITTED',0,updated_at_utc_ns,route_permission_sha256,"
                  "risk_authorization_sha256 FROM execution.outbox "
                  "WHERE proposal_id=$1",
                  proposal.proposal_id),
      "database foreign key prevents a new orphan outbox record");
  Check(SqlRejected("DELETE FROM execution.orders WHERE proposal_id=$1",
                    proposal.proposal_id),
        "restrictive foreign keys prevent financial order deletion");
  Check(SqlRejected(
            "INSERT INTO execution.orders(proposal_id,client_order_id,"
            "command_sha256,proposal_json,permission_json,authorization_json,"
            "status,journal_sequence,fencing_epoch,dispatch_attempts,"
            "route_permission_sha256,risk_authorization_sha256,updated_at_utc_"
            "ns) "
            "SELECT 'null-route-order','null-route-client',repeat('b',64),"
            "proposal_json,permission_json,authorization_json,status,"
            "journal_sequence,fencing_epoch,0,NULL,risk_authorization_sha256,"
            "updated_at_utc_ns FROM execution.orders WHERE proposal_id=$1",
            proposal.proposal_id),
        "database rejects an inserted order with NULL route digest");
  Check(SqlRejected(
            "INSERT INTO execution.orders(proposal_id,client_order_id,"
            "command_sha256,proposal_json,permission_json,authorization_json,"
            "status,journal_sequence,fencing_epoch,dispatch_attempts,"
            "route_permission_sha256,risk_authorization_sha256,updated_at_utc_"
            "ns) "
            "SELECT 'null-risk-order','null-risk-client',repeat('c',64),"
            "proposal_json,permission_json,authorization_json,status,"
            "journal_sequence,fencing_epoch,0,route_permission_sha256,NULL,"
            "updated_at_utc_ns FROM execution.orders WHERE proposal_id=$1",
            proposal.proposal_id),
        "database rejects an inserted order with NULL risk digest");
  ExecuteFixture(
      "ALTER TABLE execution.outbox DROP CONSTRAINT outbox_order_fk");
  Check(
      SqlRejected("INSERT INTO execution.outbox(proposal_id,client_order_id,"
                  "command_sha256,journal_sequence,fencing_epoch,status,"
                  "dispatch_attempts,updated_at_utc_ns,route_permission_sha256,"
                  "risk_authorization_sha256) SELECT 'null-route-outbox',"
                  "'null-route-outbox-client',repeat('d',64),journal_sequence,"
                  "fencing_epoch,status,0,updated_at_utc_ns,NULL,"
                  "risk_authorization_sha256 FROM execution.outbox WHERE "
                  "proposal_id=$1",
                  proposal.proposal_id),
      "database rejects an inserted outbox row with NULL route digest");
  Check(SqlRejected(
            "INSERT INTO execution.outbox(proposal_id,client_order_id,"
            "command_sha256,journal_sequence,fencing_epoch,status,"
            "dispatch_attempts,updated_at_utc_ns,route_permission_sha256,"
            "risk_authorization_sha256) SELECT 'null-risk-outbox',"
            "'null-risk-outbox-client',repeat('e',64),journal_sequence,"
            "fencing_epoch,status,0,updated_at_utc_ns,route_permission_sha256,"
            "NULL FROM execution.outbox WHERE proposal_id=$1",
            proposal.proposal_id),
        "database rejects an inserted outbox row with NULL risk digest");
  ExecuteFixture(
      "ALTER TABLE execution.outbox ADD CONSTRAINT outbox_order_fk "
      "FOREIGN KEY(proposal_id) REFERENCES execution.orders(proposal_id) "
      "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID");
  ExecuteFixture(
      "ALTER TABLE execution.reservations DROP CONSTRAINT "
      "reservations_order_fk");
  Check(
      SqlRejected(
          "INSERT INTO execution.reservations(authorization_id,proposal_id,"
          "reserved_cash_paise,remaining_cash_paise,reserved_quantity,"
          "remaining_quantity,status,expires_at_utc_ns,account_id,legal_entity,"
          "broker,venue,segment,currency,route_permission_sha256) "
          "SELECT "
          "'null-currency-auth','null-currency-reservation',reserved_cash_"
          "paise,"
          "remaining_cash_paise,reserved_quantity,remaining_quantity,status,"
          "expires_at_utc_ns,account_id,legal_entity,broker,venue,"
          "segment,NULL,route_permission_sha256 FROM execution.reservations "
          "WHERE proposal_id=$1",
          proposal.proposal_id),
      "database rejects an inserted reservation with NULL currency");
  Check(
      SqlRejected(
          "INSERT INTO execution.reservations(authorization_id,proposal_id,"
          "reserved_cash_paise,remaining_cash_paise,reserved_quantity,"
          "remaining_quantity,status,expires_at_utc_ns,account_id,legal_entity,"
          "broker,venue,segment,currency,route_permission_sha256) "
          "SELECT "
          "'null-route-auth','null-route-reservation',reserved_cash_paise,"
          "remaining_cash_paise,reserved_quantity,remaining_quantity,status,"
          "expires_at_utc_ns,account_id,legal_entity,broker,venue,segment,"
          "currency,NULL FROM execution.reservations WHERE proposal_id=$1",
          proposal.proposal_id),
      "database rejects an inserted reservation with NULL route digest");
  ExecuteFixture(
      "ALTER TABLE execution.reservations ADD CONSTRAINT reservations_order_fk "
      "FOREIGN KEY(proposal_id) REFERENCES execution.orders(proposal_id) "
      "ON DELETE RESTRICT ON UPDATE RESTRICT NOT VALID");
  Check(SqlRejected("UPDATE execution.reservations SET account_id='' "
                    "WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database rejects an empty reservation account identity");
  Check(SqlRejected("UPDATE execution.reservations SET legal_entity='' "
                    "WHERE proposal_id=$1",
                    proposal.proposal_id),
        "database rejects an empty reservation legal-entity identity");
  store.VerifyProjection();
}

void RunMigrationIntegrityIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal("migration-integrity");
  (void)store.CommitAuthorizedOrder(
      permission,
      Authorization(proposal, permission, "migration-integrity"),
      proposal,
      verifier);
  {
    PostgresExecutionStore repeated(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    repeated.VerifyProjection();
    Check(true, "repeated migration is idempotent and preserves verification");
  }
  const std::string checksum = TextScalar(
      "SELECT checksum FROM execution.schema_migrations WHERE version=$1", "3");
  ExecuteFixture(
      "UPDATE execution.schema_migrations SET checksum='incorrect' WHERE "
      "version=3");
  bool checksum_rejected = false;
  try {
    PostgresExecutionStore invalid(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  } catch (const std::exception&) {
    checksum_rejected = true;
  }
  Check(checksum_rejected, "incorrect migration checksum fails closed");
  ExecuteFixture(
      "UPDATE execution.schema_migrations SET checksum=$1 WHERE version=3",
      checksum);

  const std::string lifecycle_checksum = TextScalar(
      "SELECT checksum FROM execution.schema_migrations WHERE version=$1", "9");
  ExecuteFixture(
      "UPDATE execution.schema_migrations SET checksum='incorrect' WHERE "
      "version=9");
  bool lifecycle_checksum_rejected = false;
  try {
    PostgresExecutionStore invalid(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  } catch (const std::exception&) {
    lifecycle_checksum_rejected = true;
  }
  Check(lifecycle_checksum_rejected,
        "incorrect financial-lifecycle checksum fails closed");
  ExecuteFixture(
      "UPDATE execution.schema_migrations SET checksum=$1 WHERE version=9",
      lifecycle_checksum);
  ExecuteFixture(
      "ALTER TABLE execution.reservations VALIDATE CONSTRAINT "
      "reservations_ownership_valid");
  ExecuteFixture(
      "ALTER TABLE execution.reservations VALIDATE CONSTRAINT "
      "reservations_state_valid");

  const std::string original_authorization = TextScalar(
      "SELECT authorization_json FROM execution.orders WHERE proposal_id=$1",
      proposal.proposal_id);
  ExecuteFixture(
      "UPDATE execution.orders SET "
      "authorization_json=authorization_json::jsonb "
      "- 'reservation_sell_quantity' WHERE proposal_id=$1",
      proposal.proposal_id);
  ExecuteFixture("DELETE FROM execution.schema_migrations WHERE version=9");
  bool legacy_rejected = false;
  try {
    PostgresExecutionStore legacy(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  } catch (const std::exception&) {
    legacy_rejected = true;
  }
  Check(legacy_rejected,
        "populated legacy authority is rejected before financial cutover");

  ExecuteFixture("UPDATE execution.orders SET authorization_json=$1",
                 original_authorization);
  ExecuteFixture(
      "INSERT INTO "
      "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
      "VALUES(9,$1,1800000000000000000)",
      lifecycle_checksum);
  Check(Scalar("SELECT COUNT(*) FROM pg_constraint WHERE convalidated AND "
               "conname IN ('orders_state_valid','outbox_state_valid',"
               "'reservations_ownership_valid','reservations_state_valid',"
               "'reservations_cash_valid','reservations_quantity_valid',"
               "'reservations_dimension_valid')",
               "") == 7 &&
            Scalar("SELECT COUNT(*) FROM execution.schema_migrations WHERE "
                   "version=9",
                   "") == 1 &&
            Scalar("SELECT COUNT(*) FROM pg_attribute WHERE attrelid="
                   "'execution.reservations'::regclass AND "
                   "attname='amount_paise' AND attnum>0",
                   "") == 0,
        "consolidated migration has one validated lifecycle schema");
  store.VerifyProjection();
}

void RunSchemaBoundaryIntegration() {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  auto verify_only_rejected = [&]() {
    try {
      PostgresExecutionStore store(dsn,
                                   "nirnay-test-schema-verify-only",
                                   30000000000LL,
                                   nullptr,
                                   5000000000LL,
                                   nirnay::ExecutionSchemaMode::kVerifyOnly);
    } catch (const std::exception&) {
      return true;
    }
    return false;
  };

  Check(!verify_only_rejected(),
        "verify-only accepts the complete current V1-through-V9 schema");
  for (int version = 1; version <= 9; ++version) {
    const std::string argument = std::to_string(version);
    const std::string checksum = TextScalar(
        "SELECT checksum FROM execution.schema_migrations WHERE version=$1",
        argument);
    ExecuteFixture(
        "UPDATE execution.schema_migrations SET checksum='incorrect' WHERE "
        "version=$1",
        argument);
    Check(verify_only_rejected(),
          "verify-only rejects a mismatched migration checksum");
    ExecuteFixture(
        "UPDATE execution.schema_migrations SET checksum=$1 WHERE version=" +
            argument,
        checksum);
  }

  const std::string v4_checksum = TextScalar(
      "SELECT checksum FROM execution.schema_migrations WHERE version=$1", "4");
  ExecuteFixture("DELETE FROM execution.schema_migrations WHERE version=4");
  Check(verify_only_rejected(),
        "verify-only rejects an old migration manifest");
  ExecuteFixture(
      "INSERT INTO "
      "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
      "VALUES(4,$1,1)",
      v4_checksum);

  ExecuteFixture(
      "INSERT INTO "
      "execution.schema_migrations(version,checksum,applied_at_utc_ns) "
      "VALUES(10,'future-schema',1)");
  Check(verify_only_rejected(),
        "verify-only rejects a future migration manifest");
  ExecuteFixture("DELETE FROM execution.schema_migrations WHERE version=10");

  ExecuteFixture(
      "ALTER TABLE execution.schema_migrations RENAME TO "
      "schema_migrations_saved");
  Check(verify_only_rejected(),
        "verify-only rejects an absent schema manifest");
  ExecuteFixture(
      "ALTER TABLE execution.schema_migrations_saved RENAME TO "
      "schema_migrations");

  PGconn* read_only = PQconnectdb(dsn);
  PGresult* session = PQexec(read_only, "SET default_transaction_read_only=on");
  const bool read_only_session =
      session != nullptr && PQresultStatus(session) == PGRES_COMMAND_OK;
  PQclear(session);
  bool read_only_verified = false;
  if (read_only_session) {
    try {
      nirnay::ConfigureExecutionSchema(
          read_only, nirnay::ExecutionSchemaMode::kVerifyOnly);
      read_only_verified = true;
    } catch (const std::exception&) {
    }
  }
  PQfinish(read_only);
  Check(read_only_session && read_only_verified,
        "verify-only succeeds with database writes disabled");

  PGconn* lock_holder = PQconnectdb(dsn);
  PGresult* lock = PQexec(
      lock_holder,
      "SELECT pg_advisory_lock(hashtext('nirnay.execution.schema.migration'))");
  const bool lock_held =
      lock != nullptr && PQresultStatus(lock) == PGRES_TUPLES_OK;
  PQclear(lock);
  bool verified_while_locked = false;
  if (lock_held)
    verified_while_locked = !verify_only_rejected();
  PGresult* unlock = PQexec(
      lock_holder,
      "SELECT "
      "pg_advisory_unlock(hashtext('nirnay.execution.schema.migration'))");
  const bool unlocked = unlock != nullptr &&
                        PQresultStatus(unlock) == PGRES_TUPLES_OK &&
                        std::string(PQgetvalue(unlock, 0, 0)) == "t";
  PQclear(unlock);
  PQfinish(lock_holder);
  Check(lock_held && verified_while_locked && unlocked,
        "verify-only never waits for the migration advisory lock");

  nirnay::MigrateExecutionSchema(dsn, "nirnay-test-deployment-migrations");
  Check(!verify_only_rejected(),
        "deployment migration entry point leaves a verifiable schema");

  ExecuteFixture("DELETE FROM execution.schema_migrations WHERE version=8");
  BoundaryClock unhealthy;
  unhealthy.healthy = false;
  bool clock_rejected = false;
  try {
    PostgresExecutionStore store(dsn,
                                 "nirnay-test-clock-before-migration",
                                 30000000000LL,
                                 &unhealthy,
                                 0);
  } catch (const std::exception&) {
    clock_rejected = true;
  }
  Check(clock_rejected &&
            Scalar("SELECT COUNT(*) FROM execution.schema_migrations WHERE "
                   "version=8",
                   "") == 0,
        "unhealthy injected clock fails before any schema migration");
  PostgresExecutionStore repaired(dsn);
  Check(!verify_only_rejected(),
        "healthy migration repairs the interrupted fixture for later tests");
  repaired.VerifyProjection();
}

void RunConcurrentVerificationIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  std::string error;

  {
    PostgresExecutionStore writer(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    PostgresExecutionStore reader(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(writer);
    std::atomic<bool> start{false};
    std::atomic<int> write_errors{0};
    std::atomic<int> verify_errors{0};
    std::thread write_thread([&]() {
      while (!start.load())
        std::this_thread::yield();
      for (int i = 0; i < 12; ++i) {
        try {
          const std::string suffix = "vc" + std::to_string(i);
          const OrderProposal proposal = Proposal(suffix);
          (void)writer.CommitAuthorizedOrder(
              permission,
              Authorization(proposal, permission, suffix),
              proposal,
              verifier);
        } catch (const std::exception&) {
          write_errors.fetch_add(1);
        }
      }
    });
    std::thread verify_thread([&]() {
      while (!start.load())
        std::this_thread::yield();
      for (int i = 0; i < 30; ++i) {
        try {
          reader.VerifyProjection();
        } catch (const std::exception&) {
          verify_errors.fetch_add(1);
        }
      }
    });
    start.store(true);
    write_thread.join();
    verify_thread.join();
    Check(write_errors.load() == 0 && verify_errors.load() == 0,
          "concurrent order commits never cause false verification failure");
    reader.VerifyProjection();
  }

  {
    PostgresExecutionStore dispatcher(
        std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    PostgresExecutionStore reader(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(dispatcher);
    std::vector<std::pair<CommittedOrder, OrderProposal>> orders;
    for (int i = 0; i < 8; ++i) {
      const std::string suffix = "vd" + std::to_string(i);
      const OrderProposal proposal = Proposal(suffix);
      orders.emplace_back(dispatcher.CommitAuthorizedOrder(
                              permission,
                              Authorization(proposal, permission, suffix),
                              proposal,
                              verifier),
                          proposal);
    }
    ScriptedTransport transport(dispatcher,
                                TransportResult::Outcome::kAcknowledged);
    ExecutionGateway gateway(dispatcher, verifier, &transport, &allow_dispatch);
    std::atomic<bool> start{false};
    std::atomic<int> dispatch_errors{0};
    std::atomic<int> verify_errors{0};
    std::thread dispatch_thread([&]() {
      while (!start.load())
        std::this_thread::yield();
      for (const auto& [command, proposal] : orders) {
        try {
          (void)gateway.Dispatch(
              command, proposal, permission, "worker-verify-live", &error);
        } catch (const std::exception&) {
          dispatch_errors.fetch_add(1);
        }
      }
    });
    std::thread verify_thread([&]() {
      while (!start.load())
        std::this_thread::yield();
      for (int i = 0; i < 40; ++i) {
        try {
          reader.VerifyProjection();
        } catch (const std::exception&) {
          verify_errors.fetch_add(1);
        }
      }
    });
    start.store(true);
    dispatch_thread.join();
    verify_thread.join();
    Check(dispatch_errors.load() == 0 && verify_errors.load() == 0 &&
              transport.calls == 8,
          "concurrent dispatch never exposes partial projections to "
          "verification");
    reader.VerifyProjection();
  }
}

void ExpectJournalVerificationFailure(const std::string& suffix,
                                      const std::string& mutation,
                                      const char* message,
                                      const std::string& before = "",
                                      const std::string& after = "") {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal(suffix);
  (void)store.CommitAuthorizedOrder(permission,
                                    Authorization(proposal, permission, suffix),
                                    proposal,
                                    verifier);
  if (!before.empty())
    ExecuteFixture(before);
  ExecuteFixture(
      mutation,
      mutation.find("$1") == std::string::npos ? "" : proposal.proposal_id);
  if (!after.empty())
    ExecuteFixture(after);
  bool rejected = false;
  try {
    store.VerifyProjection();
  } catch (const std::exception&) {
    rejected = true;
  }
  Check(rejected, message);
}

void RunJournalCorruptionIntegration() {
  ExpectJournalVerificationFailure(
      "journal-sequence",
      "UPDATE execution.journal_events SET sequence=sequence+1 "
      "WHERE aggregate_id=$1",
      "journal verification detects sequence-field tampering");
  ExpectJournalVerificationFailure(
      "journal-aggregate-version",
      "UPDATE execution.journal_events SET "
      "aggregate_version=aggregate_version+1 "
      "WHERE aggregate_id=$1",
      "journal verification detects aggregate-version tampering");
  ExpectJournalVerificationFailure(
      "journal-event-type",
      "UPDATE execution.journal_events SET event_type='DISPATCH_STARTED' "
      "WHERE aggregate_id=$1",
      "journal verification detects event-type tampering");
  ExpectJournalVerificationFailure(
      "journal-timestamp",
      "UPDATE execution.journal_events SET "
      "recorded_at_utc_ns=recorded_at_utc_ns+1 "
      "WHERE aggregate_id=$1",
      "journal verification detects timestamp tampering");
  ExpectJournalVerificationFailure(
      "journal-aggregate-id",
      "UPDATE execution.journal_events SET "
      "aggregate_id='substituted-aggregate' "
      "WHERE aggregate_id=$1",
      "journal verification detects aggregate-ID tampering");
  ExpectJournalVerificationFailure(
      "journal-payload",
      "UPDATE execution.journal_events SET "
      "payload_json=replace(payload_json,'\"side\":\"BUY\"','\"side\":\"SELL\"'"
      ") "
      "WHERE aggregate_id=$1",
      "journal verification detects payload tampering");
  ExpectJournalVerificationFailure(
      "journal-previous-hash",
      "UPDATE execution.journal_events SET previous_hash=repeat('f',64) "
      "WHERE aggregate_id=$1",
      "journal verification detects previous-hash tampering");
  ExpectJournalVerificationFailure(
      "journal-record-hash",
      "UPDATE execution.journal_events SET record_hash=repeat('f',64) "
      "WHERE aggregate_id=$1",
      "journal verification detects record-hash tampering");
  ExpectJournalVerificationFailure(
      "journal-event-id",
      "UPDATE execution.journal_events SET event_id=repeat('e',64) "
      "WHERE aggregate_id=$1",
      "journal verification detects event-ID tampering");
  ExpectJournalVerificationFailure(
      "journal-canonical-json",
      "UPDATE execution.journal_events SET payload_json='{\"a\":1}' "
      "WHERE aggregate_id=$1",
      "journal verification rejects a payload outside the event contract");
  ExpectJournalVerificationFailure(
      "journal-hash-version",
      "UPDATE execution.journal_events SET hash_version=99 WHERE "
      "aggregate_id=$1",
      "journal verification rejects an unknown hash version",
      "ALTER TABLE execution.journal_events DROP CONSTRAINT "
      "journal_hash_version_valid",
      "ALTER TABLE execution.journal_events ADD CONSTRAINT "
      "journal_hash_version_valid CHECK(hash_version IN(1,2)) NOT VALID");
  ExpectJournalVerificationFailure(
      "journal-global-head",
      "UPDATE execution.journal_heads SET last_record_hash=repeat('d',64) "
      "WHERE stream_id='execution'",
      "journal verification detects a corrupted global head");
  ExpectJournalVerificationFailure(
      "journal-aggregate-head",
      "UPDATE execution.aggregate_heads SET last_aggregate_version=99 "
      "WHERE aggregate_id=$1",
      "journal verification detects a corrupted aggregate head");

  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  ExecuteFixture(
      "DELETE FROM execution.journal_heads WHERE stream_id='execution'");
  bool missing_rejected = false;
  try {
    store.VerifyProjection();
  } catch (const std::exception&) {
    missing_rejected = true;
  }
  Check(missing_rejected, "journal verification rejects a missing global head");
  ExecuteFixture(
      "INSERT INTO execution.journal_heads(stream_id,last_sequence,"
      "last_record_hash,last_hash_version,updated_at_utc_ns) "
      "VALUES('execution',0,repeat('0',64),1,0)");
  Check(
      SqlRejected("INSERT INTO execution.journal_heads(stream_id,last_sequence,"
                  "last_record_hash,last_hash_version,updated_at_utc_ns) "
                  "VALUES('execution',0,repeat('0',64),1,0)"),
      "database prevents duplicate global journal heads");
}

void RunJournalMigrationIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  const RoutePermission permission = Permission();
  Reset(store);
  ExecuteFixture("DELETE FROM execution.schema_migrations WHERE version=5");
  ExecuteFixture("DROP TABLE execution.aggregate_heads");
  ExecuteFixture("DROP TABLE execution.journal_heads");
  ExecuteFixture(
      "ALTER TABLE execution.journal_events DROP COLUMN hash_version");
  const std::string v1_id =
      "c5ff2112df1193e9c1a1cb370a166ca7a8e45a3eb392b360d87754ad1620a533";
  const std::string v1_hash =
      "a1939ff3e28ff54a054c901ab669ca79927b8850da6b3658afc28cafee1ca38a";
  ExecuteFixture(
      "INSERT INTO execution.journal_events(sequence,event_id,aggregate_id,"
      "aggregate_version,event_type,payload_json,previous_hash,record_hash,"
      "recorded_at_utc_ns) VALUES(1,'" +
      v1_id +
      "','aggregate-A',1,'ORDER_COMMITTED','{\"a\":1}',repeat('0',64),'" +
      v1_hash + "',1800000000000000000)");
  ExecuteFixture(
      "UPDATE execution.journal_events SET record_hash=repeat('f',64)");
  bool invalid_history_rejected = false;
  try {
    PostgresExecutionStore invalid(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  } catch (const std::exception&) {
    invalid_history_rejected = true;
  }
  Check(invalid_history_rejected,
        "V5 migration rejects an invalid historical V1 hash chain");
  ExecuteFixture("UPDATE execution.journal_events SET record_hash='" + v1_hash +
                 "' WHERE sequence=1");
  ExecuteFixture("CREATE TABLE execution.journal_heads(stream_id TEXT)");
  bool interrupted = false;
  try {
    PostgresExecutionStore partial(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  } catch (const std::exception&) {
    interrupted = true;
  }
  Check(interrupted &&
            Scalar("SELECT COUNT(*) FROM pg_attribute WHERE "
                   "attrelid='execution.journal_events'::regclass AND "
                   "attname='hash_version' AND attnum>0",
                   "") == 0 &&
            Scalar("SELECT COUNT(*) FROM execution.schema_migrations WHERE "
                   "version=5",
                   "") == 0 &&
            Scalar("SELECT COUNT(*) FROM pg_class WHERE "
                   "relname='aggregate_heads' AND relnamespace="
                   "'execution'::regnamespace",
                   "") == 0,
        "interrupted V5 migration rolls back metadata and head structures");
  ExecuteFixture("DROP TABLE execution.journal_heads");
  PostgresExecutionStore migrated(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Check(
      TextScalar("SELECT event_id FROM execution.journal_events WHERE "
                 "sequence=$1",
                 "1") == v1_id &&
          TextScalar("SELECT payload_json FROM execution.journal_events WHERE "
                     "sequence=$1",
                     "1") == "{\"a\":1}" &&
          TextScalar("SELECT record_hash FROM execution.journal_events WHERE "
                     "sequence=$1",
                     "1") == v1_hash &&
          Scalar("SELECT hash_version FROM execution.journal_events WHERE "
                 "sequence=1",
                 "") == 1 &&
          Scalar("SELECT last_sequence FROM execution.journal_heads WHERE "
                 "stream_id='execution'",
                 "") == 1,
      "V5 preserves V1 payload, event ID, hash and initializes verified heads");

  const std::string v5_checksum = TextScalar(
      "SELECT checksum FROM execution.schema_migrations WHERE version=$1", "5");
  ExecuteFixture(
      "UPDATE execution.schema_migrations SET checksum='incorrect' WHERE "
      "version=5");
  bool v5_checksum_rejected = false;
  try {
    PostgresExecutionStore invalid(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  } catch (const std::exception&) {
    v5_checksum_rejected = true;
  }
  Check(v5_checksum_rejected, "incorrect V5 migration checksum fails closed");
  ExecuteFixture(
      "UPDATE execution.schema_migrations SET checksum=$1 WHERE version=5",
      v5_checksum);

  Reset(migrated);
  const OrderProposal legacy_proposal = Proposal("legacy-chain");
  (void)migrated.CommitAuthorizedOrder(
      permission,
      Authorization(legacy_proposal, permission, "legacy-chain"),
      legacy_proposal,
      verifier);
  const std::string payload = TextScalar(
      "SELECT payload_json FROM execution.journal_events WHERE aggregate_id=$1",
      legacy_proposal.proposal_id);
  const int64_t timestamp = Scalar(
      "SELECT recorded_at_utc_ns FROM execution.journal_events WHERE "
      "aggregate_id=$1",
      legacy_proposal.proposal_id);
  nirnay::JournalEventEnvelope legacy;
  legacy.event_id = nirnay::JournalEventIdV1(
      legacy_proposal.proposal_id, "ORDER_COMMITTED", payload, timestamp);
  legacy.previous_hash = std::string(64, '0');
  legacy.payload_json = payload;
  const std::string legacy_hash = nirnay::JournalRecordHashV1(legacy);
  ExecuteFixture("UPDATE execution.journal_events SET event_id='" +
                 legacy.event_id + "',record_hash='" + legacy_hash +
                 "',hash_version=1 WHERE aggregate_id='" +
                 legacy_proposal.proposal_id + "'");
  ExecuteFixture("UPDATE execution.journal_heads SET last_record_hash='" +
                 legacy_hash +
                 "',last_hash_version=1 WHERE stream_id='execution'");
  migrated.VerifyProjection();
  const OrderProposal v2_proposal = Proposal("v2-chain");
  (void)migrated.CommitAuthorizedOrder(
      permission,
      Authorization(v2_proposal, permission, "v2-chain"),
      v2_proposal,
      verifier);
  migrated.VerifyProjection();
  Check(
      TextScalar("SELECT event_id FROM execution.journal_events WHERE "
                 "aggregate_id=$1",
                 legacy_proposal.proposal_id) == legacy.event_id &&
          TextScalar("SELECT payload_json FROM execution.journal_events WHERE "
                     "aggregate_id=$1",
                     legacy_proposal.proposal_id) == payload &&
          TextScalar("SELECT hash_version FROM execution.journal_events WHERE "
                     "aggregate_id=$1",
                     v2_proposal.proposal_id) == "2" &&
          Scalar("SELECT last_sequence FROM execution.journal_heads WHERE "
                 "stream_id='execution'",
                 "") == 2,
      "verified V1 history transitions to V2 without rewriting legacy bytes");
}

void RunJournalConcurrencyIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  std::vector<std::unique_ptr<PostgresExecutionStore>> stores;
  for (int i = 0; i < 4; ++i)
    stores.push_back(std::make_unique<PostgresExecutionStore>(
        std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"),
        "nirnay-journal-writer-" + std::to_string(i)));
  std::atomic<bool> start{false};
  std::atomic<int> errors{0};
  std::vector<std::thread> workers;
  for (int worker = 0; worker < 4; ++worker) {
    workers.emplace_back([&, worker]() {
      while (!start.load())
        std::this_thread::yield();
      RoutePermission permission = Permission();
      permission.account_id = "journal-account-" + std::to_string(worker);
      for (int i = 0; i < 4; ++i) {
        try {
          const std::string suffix =
              "jw" + std::to_string(worker) + "-" + std::to_string(i);
          const OrderProposal proposal = Proposal(suffix);
          (void)stores[worker]->CommitAuthorizedOrder(
              permission,
              Authorization(proposal, permission, suffix),
              proposal,
              verifier);
        } catch (const std::exception& error) {
          std::cout << "concurrent append error: " << error.what() << "\n";
          errors.fetch_add(1);
        }
      }
    });
  }
  start.store(true);
  for (auto& worker : workers)
    worker.join();
  Check(
      errors.load() == 0 &&
          Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 16 &&
          Scalar(
              "SELECT COUNT(DISTINCT sequence) FROM execution.journal_events",
              "") == 16 &&
          Scalar("SELECT MIN(sequence) FROM execution.journal_events", "") ==
              1 &&
          Scalar("SELECT MAX(sequence) FROM execution.journal_events", "") ==
              16 &&
          Scalar("SELECT last_sequence FROM execution.journal_heads WHERE "
                 "stream_id='execution'",
                 "") == 16,
      "concurrent appends produce one unique gap-free global journal sequence");
  store.VerifyProjection();
}

void RunJournalRetryIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  for (const std::string& state :
       {std::string("40001"), std::string("40P01")}) {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    ExecuteFixture("CREATE SEQUENCE execution.test_retry_sequence START 1");
    ExecuteFixture(
        "CREATE FUNCTION execution.test_retry_once() RETURNS trigger LANGUAGE "
        "plpgsql AS $$ BEGIN IF nextval('execution.test_retry_sequence')=1 "
        "THEN "
        "RAISE EXCEPTION SQLSTATE '" +
        state + "'; END IF; RETURN NEW; END; $$");
    ExecuteFixture(
        "CREATE TRIGGER test_retry_once BEFORE INSERT ON execution.orders "
        "FOR EACH ROW EXECUTE FUNCTION execution.test_retry_once()");
    const OrderProposal proposal = Proposal("retry-" + state);
    const CommittedOrder committed = store.CommitAuthorizedOrder(
        permission,
        Authorization(proposal, permission, "retry-" + state),
        proposal,
        verifier);
    ExecuteFixture("DROP TRIGGER test_retry_once ON execution.orders");
    ExecuteFixture("DROP FUNCTION execution.test_retry_once()");
    ExecuteFixture("DROP SEQUENCE execution.test_retry_sequence");
    Check(committed.status == "COMMITTED" &&
              Scalar("SELECT COUNT(*) FROM execution.orders", "") == 1 &&
              Scalar("SELECT last_sequence FROM execution.journal_heads WHERE "
                     "stream_id='execution'",
                     "") == 1,
          ("whole transaction retries exactly once after SQLSTATE " + state)
              .c_str());
    store.VerifyProjection();
  }

  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const OrderProposal proposal = Proposal("head-rollback");
  const CommittedOrder committed = store.CommitAuthorizedOrder(
      permission,
      Authorization(proposal, permission, "head-rollback"),
      proposal,
      verifier);
  ExecuteFixture(
      "CREATE FUNCTION execution.test_fail_aggregate_head() RETURNS trigger "
      "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'aggregate head failure'; "
      "END; $$");
  ExecuteFixture(
      "CREATE TRIGGER test_fail_aggregate_head BEFORE UPDATE ON "
      "execution.aggregate_heads FOR EACH ROW EXECUTE FUNCTION "
      "execution.test_fail_aggregate_head()");
  bool rejected = false;
  try {
    (void)store.BeginDispatch(
        committed, proposal, permission, verifier, "worker-head-rollback");
  } catch (const std::exception&) {
    rejected = true;
  }
  ExecuteFixture(
      "DROP TRIGGER test_fail_aggregate_head ON "
      "execution.aggregate_heads");
  ExecuteFixture("DROP FUNCTION execution.test_fail_aggregate_head()");
  Check(
      rejected &&
          TextScalar("SELECT status FROM execution.orders WHERE proposal_id=$1",
                     proposal.proposal_id) == "COMMITTED" &&
          Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 1 &&
          Scalar("SELECT last_sequence FROM execution.journal_heads WHERE "
                 "stream_id='execution'",
                 "") == 1 &&
          Scalar("SELECT last_aggregate_version FROM "
                 "execution.aggregate_heads WHERE aggregate_id=$1",
                 proposal.proposal_id) == 1,
      "aggregate-head failure rolls back event and global-head atomically");
  (void)store.BeginDispatch(
      committed, proposal, permission, verifier, "worker-head-restart");
  store.VerifyProjection();
}

void RunJournalVersionTransitionIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  auto commit = [&](const std::string& suffix) {
    const OrderProposal proposal = Proposal(suffix);
    return store.CommitAuthorizedOrder(
        permission,
        Authorization(proposal, permission, suffix),
        proposal,
        verifier);
  };
  auto convert_to_v1 = [&](const OrderProposal& proposal,
                           const std::string& previous) {
    const std::string payload = TextScalar(
        "SELECT payload_json FROM execution.journal_events WHERE "
        "aggregate_id=$1",
        proposal.proposal_id);
    const int64_t timestamp = Scalar(
        "SELECT recorded_at_utc_ns FROM execution.journal_events WHERE "
        "aggregate_id=$1",
        proposal.proposal_id);
    nirnay::JournalEventEnvelope event;
    event.event_id = nirnay::JournalEventIdV1(
        proposal.proposal_id, "ORDER_COMMITTED", payload, timestamp);
    event.previous_hash = previous;
    event.payload_json = payload;
    const std::string hash = nirnay::JournalRecordHashV1(event);
    ExecuteFixture(
        "UPDATE execution.journal_events SET event_id='" + event.event_id +
        "',previous_hash='" + previous + "',record_hash='" + hash +
        "',hash_version=1 WHERE aggregate_id='" + proposal.proposal_id + "'");
    return hash;
  };
  auto set_head = [](const std::string& hash, int version) {
    ExecuteFixture("UPDATE execution.journal_heads SET last_record_hash='" +
                   hash + "',last_hash_version=" + std::to_string(version) +
                   " WHERE stream_id='execution'");
  };
  auto expect_rejected = [&](const char* message) {
    bool rejected = false;
    try {
      store.VerifyProjection();
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected, message);
  };

  Reset(store);
  const OrderProposal first = Proposal("version-first");
  const OrderProposal second = Proposal("version-second");
  (void)commit("version-first");
  (void)commit("version-second");
  const std::string first_v1 = convert_to_v1(first, std::string(64, '0'));
  const std::string second_v1 = convert_to_v1(second, first_v1);
  set_head(second_v1, 1);
  store.VerifyProjection();
  Check(true, "an entirely valid V1 history verifies independently");
  (void)commit("version-v2");
  store.VerifyProjection();
  Check(true, "a valid V1 history followed by V2 verifies independently");

  Reset(store);
  (void)commit("downgrade-first");
  const OrderProposal final_v1 = Proposal("downgrade-final");
  (void)commit("downgrade-final");
  const std::string first_v2 = TextScalar(
      "SELECT record_hash FROM execution.journal_events WHERE aggregate_id=$1",
      "proposal-downgrade-first");
  const std::string final_v1_hash = convert_to_v1(final_v1, first_v2);
  set_head(final_v1_hash, 1);
  expect_rejected(
      "V2 followed by otherwise-valid V1 is rejected as a downgrade");

  Reset(store);
  (void)commit("middle-first");
  const OrderProposal middle = Proposal("middle-v1");
  const OrderProposal final_v2 = Proposal("middle-final-v2");
  (void)commit("middle-v1");
  (void)commit("middle-final-v2");
  const std::string middle_previous = TextScalar(
      "SELECT record_hash FROM execution.journal_events WHERE aggregate_id=$1",
      "proposal-middle-first");
  const std::string middle_v1 = convert_to_v1(middle, middle_previous);
  nirnay::JournalEventEnvelope repaired;
  repaired.sequence = 3;
  repaired.event_id = TextScalar(
      "SELECT event_id FROM execution.journal_events WHERE aggregate_id=$1",
      final_v2.proposal_id);
  repaired.aggregate_id = final_v2.proposal_id;
  repaired.aggregate_version = 1;
  repaired.event_type = "ORDER_COMMITTED";
  repaired.payload_json = TextScalar(
      "SELECT payload_json FROM execution.journal_events WHERE aggregate_id=$1",
      final_v2.proposal_id);
  repaired.previous_hash = middle_v1;
  repaired.recorded_at_utc_ns = Scalar(
      "SELECT recorded_at_utc_ns FROM execution.journal_events WHERE "
      "aggregate_id=$1",
      final_v2.proposal_id);
  const std::string repaired_hash = nirnay::JournalRecordHashV2(repaired);
  ExecuteFixture("UPDATE execution.journal_events SET previous_hash='" +
                 middle_v1 + "',record_hash='" + repaired_hash +
                 "' WHERE aggregate_id='" + final_v2.proposal_id + "'");
  set_head(repaired_hash, 2);
  expect_rejected("V2,V1,V2 is rejected solely for version non-monotonicity");
}

void ExpectAppendHeadRejected(const std::string& suffix,
                              const std::string& mutation,
                              bool existing_aggregate,
                              const char* message) {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const OrderProposal original = Proposal(suffix);
  const CommittedOrder committed =
      store.CommitAuthorizedOrder(permission,
                                  Authorization(original, permission, suffix),
                                  original,
                                  verifier);
  ExecuteFixture(mutation);
  const std::string head_before = TextScalar(
      "SELECT "
      "last_sequence||'|'||last_record_hash||'|'||last_hash_version||'|'||"
      "updated_at_utc_ns FROM execution.journal_heads WHERE stream_id=$1",
      "execution");
  bool rejected = false;
  try {
    if (existing_aggregate) {
      (void)store.BeginDispatch(
          committed, original, permission, verifier, "worker-corrupt-head");
    } else {
      const OrderProposal next = Proposal(suffix + "-next");
      (void)store.CommitAuthorizedOrder(
          permission,
          Authorization(next, permission, suffix + "-next"),
          next,
          verifier);
    }
  } catch (const std::exception&) {
    rejected = true;
  }
  const std::string head_after = TextScalar(
      "SELECT "
      "last_sequence||'|'||last_record_hash||'|'||last_hash_version||'|'||"
      "updated_at_utc_ns FROM execution.journal_heads WHERE stream_id=$1",
      "execution");
  Check(
      rejected &&
          Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 1 &&
          Scalar("SELECT COUNT(*) FROM execution.orders", "") == 1 &&
          TextScalar("SELECT status FROM execution.orders WHERE proposal_id=$1",
                     original.proposal_id) == "COMMITTED" &&
          TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                     original.proposal_id) == "COMMITTED" &&
          head_after == head_before,
      message);
}

void RunJournalAppendAdmissionIntegration() {
  ExpectAppendHeadRejected(
      "append-global-sequence",
      "UPDATE execution.journal_heads SET last_sequence=last_sequence+2 "
      "WHERE stream_id='execution'",
      false,
      "append rejects a corrupted global sequence without mutation");
  ExpectAppendHeadRejected(
      "append-global-hash",
      "UPDATE execution.journal_heads SET last_record_hash=repeat('f',64) "
      "WHERE stream_id='execution'",
      false,
      "append rejects a corrupted global hash without mutation");
  ExpectAppendHeadRejected(
      "append-global-version",
      "UPDATE execution.journal_heads SET last_hash_version=1 "
      "WHERE stream_id='execution'",
      false,
      "append rejects a corrupted global hash version");
  ExpectAppendHeadRejected("append-global-timestamp",
                           "UPDATE execution.journal_heads SET "
                           "updated_at_utc_ns=updated_at_utc_ns+1 "
                           "WHERE stream_id='execution'",
                           false,
                           "append rejects a corrupted global timestamp");
  ExpectAppendHeadRejected(
      "append-head-ahead",
      "UPDATE execution.journal_heads SET last_sequence=99 "
      "WHERE stream_id='execution'",
      false,
      "append rejects a global head ahead of the journal tail");
  ExpectAppendHeadRejected(
      "append-tail-ahead",
      "UPDATE execution.journal_heads SET last_sequence=0,"
      "last_record_hash=repeat('0',64),last_hash_version=1,updated_at_utc_ns=0 "
      "WHERE stream_id='execution'",
      false,
      "append rejects a journal tail ahead of the declared head");
  ExpectAppendHeadRejected(
      "append-aggregate-version",
      "UPDATE execution.aggregate_heads SET last_aggregate_version=99",
      true,
      "append rejects a corrupted aggregate version");
  ExpectAppendHeadRejected(
      "append-aggregate-sequence",
      "UPDATE execution.aggregate_heads SET last_event_sequence=99",
      true,
      "append rejects a corrupted aggregate event sequence");
  ExpectAppendHeadRejected(
      "append-aggregate-identity",
      "UPDATE execution.aggregate_heads SET aggregate_id='other-aggregate'",
      true,
      "append rejects an aggregate head pointing to another aggregate");
  ExpectAppendHeadRejected(
      "append-missing-aggregate",
      "DELETE FROM execution.aggregate_heads",
      true,
      "append rejects an existing aggregate event with no head");

  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const OrderProposal proposal = Proposal("reader-lock");
  (void)store.CommitAuthorizedOrder(
      permission,
      Authorization(proposal, permission, "reader-lock"),
      proposal,
      verifier);
  PGconn* writer = PQconnectdb(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  PGresult* result = PQexec(writer, "BEGIN");
  PQclear(result);
  result = PQexec(
      writer, "LOCK TABLE execution.journal_heads IN SHARE ROW EXCLUSIVE MODE");
  Check(PQresultStatus(result) == PGRES_COMMAND_OK,
        "test writer holds the production SHARE ROW EXCLUSIVE head lock");
  PQclear(result);
  PGconn* reader = PQconnectdb(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  result = PQexec(reader, "SET statement_timeout='2s'");
  PQclear(result);
  result = PQexec(reader,
                  "SELECT last_sequence FROM execution.journal_heads WHERE "
                  "stream_id='execution'");
  Check(PQresultStatus(result) == PGRES_TUPLES_OK && PQntuples(result) == 1,
        "ordinary head SELECT remains available during a writer transaction");
  PQclear(result);
  bool verified = true;
  try {
    store.VerifyProjection();
  } catch (const std::exception&) {
    verified = false;
  }
  Check(verified, "read-only journal verification proceeds during writer lock");
  PQfinish(reader);
  result = PQexec(writer, "ROLLBACK");
  PQclear(result);
  PQfinish(writer);
}

int TestUpstreamPort() {
  const std::string dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  const size_t position = dsn.find("port=");
  if (position == std::string::npos)
    throw std::runtime_error("TCP proxy test requires a DSN port");
  return std::stoi(dsn.substr(position + 5));
}

std::string TestProxyDsn(int proxy_port) {
  const std::string dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  std::istringstream input(dsn);
  std::ostringstream output;
  std::string token;
  while (input >> token) {
    if (token.rfind("host=", 0) == 0)
      output << "host=127.0.0.1 ";
    else if (token.rfind("port=", 0) == 0)
      output << "port=" << proxy_port << ' ';
    else
      output << token << ' ';
  }
  return output.str();
}

class TransactionFaultProxy {
 public:
  enum class Mode { kRollbackDisconnect, kCommitResponseDrop };
  TransactionFaultProxy(Mode mode, int upstream_port)
      : mode_(mode), upstream_port_(upstream_port) {
    listen_fd_ = socket(AF_INET, SOCK_STREAM, 0);
    if (listen_fd_ < 0)
      throw std::runtime_error("proxy socket failed");
    int reuse = 1;
    (void)setsockopt(
        listen_fd_, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = 0;
    if (::bind(listen_fd_.load(),
               reinterpret_cast<sockaddr*>(&address),
               sizeof(address)) != 0 ||
        ::listen(listen_fd_.load(), 1) != 0)
      throw std::runtime_error("proxy listen failed");
    socklen_t size = sizeof(address);
    if (::getsockname(listen_fd_.load(),
                      reinterpret_cast<sockaddr*>(&address),
                      &size) != 0)
      throw std::runtime_error("proxy port discovery failed");
    port_ = ntohs(address.sin_port);
    worker_ = std::thread([this]() { Run(); });
  }
  ~TransactionFaultProxy() {
    CloseSocket(&listen_fd_);
    CloseBoth();
    if (worker_.joinable())
      worker_.join();
  }
  int port() const {
    return port_;
  }

 private:
  static void CloseSocket(std::atomic<int>* fd) {
    const int value = fd->exchange(-1);
    if (value >= 0) {
      (void)shutdown(value, SHUT_RDWR);
      (void)close(value);
    }
  }
  void CloseBoth() {
    CloseSocket(&client_fd_);
    CloseSocket(&server_fd_);
  }
  static bool QueryIs(const char* data, size_t size, const char* sql) {
    const size_t length = std::strlen(sql);
    return size >= 5 + length && data[0] == 'Q' &&
           std::memcmp(data + 5, sql, length) == 0;
  }
  static bool SendAll(int fd, const char* data, size_t size) {
    size_t sent = 0;
    while (sent < size) {
      const ssize_t result = send(fd, data + sent, size - sent, MSG_NOSIGNAL);
      if (result <= 0)
        return false;
      sent += static_cast<size_t>(result);
    }
    return true;
  }
  void PumpClient() {
    char buffer[8192];
    while (true) {
      const ssize_t size = recv(client_fd_.load(), buffer, sizeof(buffer), 0);
      if (size <= 0)
        break;
      if (mode_ == Mode::kRollbackDisconnect &&
          QueryIs(buffer, static_cast<size_t>(size), "ROLLBACK")) {
        CloseBoth();
        return;
      }
      if (mode_ == Mode::kCommitResponseDrop &&
          QueryIs(buffer, static_cast<size_t>(size), "COMMIT"))
        commit_sent_.store(true);
      if (!SendAll(server_fd_.load(), buffer, static_cast<size_t>(size)))
        break;
    }
    CloseBoth();
  }
  void PumpServer() {
    char buffer[8192];
    while (true) {
      const ssize_t size = recv(server_fd_.load(), buffer, sizeof(buffer), 0);
      if (size <= 0)
        break;

      if (mode_ == Mode::kCommitResponseDrop && commit_sent_.load()) {
        CloseBoth();
        return;
      }
      if (!SendAll(client_fd_.load(), buffer, static_cast<size_t>(size)))
        break;
    }
    CloseBoth();
  }
  void Run() {
    client_fd_ = ::accept(listen_fd_.load(), nullptr, nullptr);
    if (client_fd_.load() < 0)
      return;
    server_fd_ = socket(AF_INET, SOCK_STREAM, 0);
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(static_cast<uint16_t>(upstream_port_));
    if (server_fd_.load() < 0 ||
        ::connect(server_fd_.load(),
                  reinterpret_cast<sockaddr*>(&address),
                  sizeof(address)) != 0) {
      CloseBoth();
      return;
    }
    std::thread client_pump([this]() { PumpClient(); });
    PumpServer();
    if (client_pump.joinable())
      client_pump.join();
  }

  Mode mode_;
  int upstream_port_;
  int port_ = 0;
  std::atomic<int> listen_fd_{-1};
  std::atomic<int> client_fd_{-1};
  std::atomic<int> server_fd_{-1};
  std::atomic<bool> commit_sent_{false};
  std::thread worker_;
};

void RunRetryCleanupFailureIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  for (const std::string& state :
       {std::string("40001"), std::string("40P01")}) {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    ExecuteFixture(
        "CREATE SEQUENCE execution.rollback_attempt_sequence START 1");
    ExecuteFixture(
        "CREATE FUNCTION execution.fail_before_rollback() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN PERFORM "
        "nextval('execution.rollback_attempt_sequence'); RAISE EXCEPTION "
        "SQLSTATE '" +
        state + "'; END; $$");
    ExecuteFixture(
        "CREATE TRIGGER fail_before_rollback BEFORE INSERT ON execution.orders "
        "FOR EACH ROW EXECUTE FUNCTION execution.fail_before_rollback()");
    TransactionFaultProxy proxy(
        TransactionFaultProxy::Mode::kRollbackDisconnect, TestUpstreamPort());
    PostgresExecutionStore poisoned(TestProxyDsn(proxy.port()));
    const OrderProposal proposal = Proposal("rollback-disconnect");
    bool rejected = false;
    try {
      (void)poisoned.CommitAuthorizedOrder(
          permission,
          Authorization(proposal, permission, "rollback-disconnect"),
          proposal,
          verifier);
    } catch (const std::exception&) {
      rejected = true;
    }
    bool quarantined = false;
    try {
      (void)poisoned.QueryCommittedOrder(proposal.proposal_id);
    } catch (const std::exception&) {
      quarantined = true;
    }
    Check(
        rejected && quarantined &&
            Scalar("SELECT last_value FROM execution.rollback_attempt_sequence",
                   "") == 1,
        (state +
         " plus failed rollback quarantines without a second transaction")
            .c_str());
    ExecuteFixture("DROP TRIGGER fail_before_rollback ON execution.orders");
    ExecuteFixture("DROP FUNCTION execution.fail_before_rollback()");
    ExecuteFixture("DROP SEQUENCE execution.rollback_attempt_sequence");
    const OrderProposal next = Proposal("after-rollback-disconnect");
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(next, permission, "after-rollback-disconnect"),
        next,
        verifier);
    Check(store.QueryCommittedOrder(next.proposal_id).has_value(),
          "independent clean store succeeds after rollback-failure quarantine");
  }

  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    TransactionFaultProxy proxy(
        TransactionFaultProxy::Mode::kCommitResponseDrop, TestUpstreamPort());
    PostgresExecutionStore poisoned(TestProxyDsn(proxy.port()));
    const OrderProposal proposal = Proposal("commit-response-loss");
    const RiskAuthorization authorization =
        Authorization(proposal, permission, "commit-response-loss");
    bool rejected = false;
    try {
      (void)poisoned.CommitAuthorizedOrder(
          permission, authorization, proposal, verifier);
    } catch (const std::exception&) {
      rejected = true;
    }
    bool quarantined = false;
    try {
      (void)poisoned.QueryCommittedOrder(proposal.proposal_id);
    } catch (const std::exception&) {
      quarantined = true;
    }
    const auto persisted = store.QueryCommittedOrder(proposal.proposal_id);
    const CommittedOrder reconciled = store.CommitAuthorizedOrder(
        permission, authorization, proposal, verifier);
    Check(rejected && quarantined && persisted.has_value() &&
              reconciled.proposal_id == proposal.proposal_id &&
              Scalar("SELECT COUNT(*) FROM execution.orders", "") == 1 &&
              Scalar("SELECT COUNT(*) FROM execution.reservations", "") == 1 &&
              Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 1,
          "lost successful COMMIT response reconciles exactly one committed "
          "order");
    store.VerifyProjection();
  }
}

void RunTransactionFinalizationIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();

  for (const std::string& state :
       {std::string("40001"), std::string("40P01")}) {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    ExecuteFixture("CREATE SEQUENCE execution.commit_retry_sequence START 1");
    ExecuteFixture(
        "CREATE FUNCTION execution.commit_retry_once() RETURNS trigger "
        "LANGUAGE "
        "plpgsql AS $$ BEGIN IF nextval('execution.commit_retry_sequence')=1 "
        "THEN RAISE EXCEPTION SQLSTATE '" +
        state + "'; END IF; RETURN NEW; END; $$");
    ExecuteFixture(
        "CREATE CONSTRAINT TRIGGER test_commit_retry AFTER INSERT ON "
        "execution.orders "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION "
        "execution.commit_retry_once()");
    const OrderProposal proposal = Proposal("commit-retry-" + state);
    const CommittedOrder committed = store.CommitAuthorizedOrder(
        permission,
        Authorization(proposal, permission, "commit-retry-" + state),
        proposal,
        verifier);
    ExecuteFixture("DROP TRIGGER test_commit_retry ON execution.orders");
    ExecuteFixture("DROP FUNCTION execution.commit_retry_once()");
    ExecuteFixture("DROP SEQUENCE execution.commit_retry_sequence");
    const OrderProposal next = Proposal("after-commit-" + state);
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(next, permission, "after-commit-" + state),
        next,
        verifier);
    Check(committed.status == "COMMITTED" &&
              Scalar("SELECT COUNT(*) FROM execution.orders", "") == 2,
          "COMMIT-time " + state == "40001"
              ? "serialization failure during COMMIT cleans up and retries"
              : "deadlock failure during COMMIT cleans up and retries");
    store.VerifyProjection();
  }

  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    ExecuteFixture(
        "CREATE FUNCTION execution.commit_nonretry() RETURNS trigger LANGUAGE "
        "plpgsql AS $$ BEGIN RAISE EXCEPTION SQLSTATE '23514'; END; $$");
    ExecuteFixture(
        "CREATE CONSTRAINT TRIGGER test_commit_nonretry AFTER INSERT ON "
        "execution.orders DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE "
        "FUNCTION execution.commit_nonretry()");
    const OrderProposal failed = Proposal("nonretry");
    bool rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(
          permission,
          Authorization(failed, permission, "nonretry"),
          failed,
          verifier);
    } catch (const std::exception&) {
      rejected = true;
    }
    ExecuteFixture("DROP TRIGGER test_commit_nonretry ON execution.orders");
    ExecuteFixture("DROP FUNCTION execution.commit_nonretry()");
    const OrderProposal next = Proposal("after-nonretry");
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(next, permission, "after-nonretry"),
        next,
        verifier);
    Check(rejected &&
              !store.QueryCommittedOrder(failed.proposal_id).has_value() &&
              store.QueryCommittedOrder(next.proposal_id).has_value(),
          "non-retryable COMMIT error cleans up without duplicate command");
    store.VerifyProjection();
  }

  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    ExecuteFixture(
        "CREATE FUNCTION execution.commit_always_40001() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION SQLSTATE '40001'; END; "
        "$$");
    ExecuteFixture(
        "CREATE CONSTRAINT TRIGGER test_commit_exhaustion AFTER INSERT ON "
        "execution.orders DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE "
        "FUNCTION execution.commit_always_40001()");
    const OrderProposal failed = Proposal("retry-exhaustion");
    bool rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(
          permission,
          Authorization(failed, permission, "retry-exhaustion"),
          failed,
          verifier);
    } catch (const std::exception&) {
      rejected = true;
    }
    ExecuteFixture("DROP TRIGGER test_commit_exhaustion ON execution.orders");
    ExecuteFixture("DROP FUNCTION execution.commit_always_40001()");
    const OrderProposal next = Proposal("after-exhaustion");
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(next, permission, "after-exhaustion"),
        next,
        verifier);
    Check(
        rejected && Scalar("SELECT COUNT(*) FROM execution.orders", "") == 1 &&
            !store.QueryCommittedOrder(failed.proposal_id).has_value(),
        "bounded retry exhaustion leaves a clean store and no duplicate order");
    store.VerifyProjection();
  }

  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    ExecuteFixture(
        "CREATE FUNCTION execution.commit_disconnect() RETURNS trigger "
        "LANGUAGE "
        "plpgsql AS $$ BEGIN PERFORM pg_terminate_backend(pg_backend_pid()); "
        "RETURN NEW; END; $$");
    ExecuteFixture(
        "CREATE CONSTRAINT TRIGGER test_commit_disconnect AFTER INSERT ON "
        "execution.orders DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE "
        "FUNCTION execution.commit_disconnect()");
    const OrderProposal ambiguous = Proposal("ambiguous-commit");
    const RiskAuthorization authorization =
        Authorization(ambiguous, permission, "ambiguous-commit");
    bool rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(
          permission, authorization, ambiguous, verifier);
    } catch (const std::exception&) {
      rejected = true;
    }
    bool query_quarantined = false;
    try {
      (void)store.QueryCommittedOrder(ambiguous.proposal_id);
    } catch (const std::exception&) {
      query_quarantined = true;
    }
    bool write_quarantined = false;
    try {
      (void)store.CommitAuthorizedOrder(
          permission, authorization, ambiguous, verifier);
    } catch (const std::exception&) {
      write_quarantined = true;
    }
    Check(
        rejected && query_quarantined && write_quarantined,
        "ambiguous COMMIT quarantines all subsequent operations on that store");
    ExecuteFixture("DROP TRIGGER test_commit_disconnect ON execution.orders");
    ExecuteFixture("DROP FUNCTION execution.commit_disconnect()");
    PostgresExecutionStore replacement(
        std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"),
        "nirnay-reconciliation-test");
    const CommittedOrder reconciled = replacement.CommitAuthorizedOrder(
        permission, authorization, ambiguous, verifier);
    Check(
        reconciled.proposal_id == ambiguous.proposal_id &&
            Scalar("SELECT COUNT(*) FROM execution.orders WHERE proposal_id=$1",
                   ambiguous.proposal_id) == 1 &&
            Scalar("SELECT COUNT(*) FROM execution.journal_events WHERE "
                   "aggregate_id=$1",
                   ambiguous.proposal_id) == 1,
        "independent connection reconciles one logical command exactly once");
    replacement.VerifyProjection();
  }
}

void RunPhaseZeroIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  std::string error;
  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    const OrderProposal proposal = Proposal("transport-error");
    const CommittedOrder committed = store.CommitAuthorizedOrder(
        permission,
        Authorization(proposal, permission, "transport-error"),
        proposal,
        verifier);
    ErrorTransport transport;
    ExecutionGateway gateway(store, verifier, &transport, &allow_dispatch);
    const CommittedOrder unknown = gateway.Dispatch(
        committed, proposal, permission, "worker-transport-error", &error);
    Check(
        unknown.status == "UNKNOWN" && transport.calls == 1 &&
            unknown.external_correlation_id == "transport-error-correlation" &&
            unknown.broker_order_id.empty(),
        "transport error records UNKNOWN with correlation instead of "
        "stranding");
    Check(
        Scalar("SELECT COUNT(*) FROM execution.reservations WHERE "
               "proposal_id=$1 AND status='RESERVED'",
               proposal.proposal_id) == 1,
        "transport error retains the financial reservation for reconciliation");
    store.VerifyProjection();
  }
  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    const OrderProposal proposal = Proposal("transport-throw");
    const CommittedOrder committed = store.CommitAuthorizedOrder(
        permission,
        Authorization(proposal, permission, "transport-throw"),
        proposal,
        verifier);
    ThrowTransport transport;
    ExecutionGateway gateway(store, verifier, &transport, &allow_dispatch);
    const CommittedOrder unknown = gateway.Dispatch(
        committed, proposal, permission, "worker-transport-throw", &error);
    Check(
        unknown.status == "UNKNOWN" && transport.calls == 1 &&
            unknown.external_correlation_id.empty() &&
            TextScalar("SELECT payload_json::jsonb->>'reason_code' FROM "
                       "execution.journal_events WHERE aggregate_id=$1 AND "
                       "event_type='DISPATCH_UNKNOWN'",
                       proposal.proposal_id) == "transport_exception",
        "transport exception records UNKNOWN with sanitized durable evidence");
    bool retry_rejected = false;
    try {
      (void)gateway.Dispatch(
          unknown, proposal, permission, "worker-transport-throw", &error);
    } catch (const std::exception&) {
      retry_rejected = true;
    }
    Check(retry_rejected && transport.calls == 1,
          "transport exception never causes automatic resubmission");
    store.VerifyProjection();
  }
  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    OrderProposal proposal = Proposal("expired-retry");
    proposal.expires_at_utc_ns = NowNs() + 50000000LL;
    const RiskAuthorization authorization =
        Authorization(proposal, permission, "expired-retry");
    const CommittedOrder committed = store.CommitAuthorizedOrder(
        permission, authorization, proposal, verifier);
    std::this_thread::sleep_for(std::chrono::milliseconds(100));
    const CommittedOrder retry = store.CommitAuthorizedOrder(
        permission, authorization, proposal, verifier);
    Check(retry.proposal_id == committed.proposal_id &&
              retry.journal_sequence == committed.journal_sequence,
          "exact retry returns the committed order after proposal expiry");
    ScriptedTransport transport(store, TransportResult::Outcome::kAcknowledged);
    ExecutionGateway gateway(store, verifier, &transport, &allow_dispatch);
    bool dispatch_rejected = false;
    try {
      (void)gateway.Dispatch(
          retry, proposal, permission, "worker-expired", &error);
    } catch (const std::exception&) {
      dispatch_rejected = true;
    }
    Check(dispatch_rejected && transport.calls == 0,
          "expired committed order still cannot begin a new dispatch");
  }
  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    const OrderProposal proposal = Proposal("nul-route");
    RoutePermission invalid_permission = permission;
    invalid_permission.account_id = std::string("bad\0account", 11);
    bool route_rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(
          invalid_permission,
          Authorization(proposal, invalid_permission, "nul-route"),
          proposal,
          verifier);
    } catch (const std::exception&) {
      route_rejected = true;
    }
    Check(route_rejected &&
              !store.QueryCommittedOrder(proposal.proposal_id).has_value(),
          "embedded-NUL route account is rejected before persistence");
    const OrderProposal auth_proposal = Proposal("nul-auth");
    RiskAuthorization invalid_authorization =
        Authorization(auth_proposal, permission, "nul-auth");
    invalid_authorization.authorization_id = std::string("bad\0auth", 8);
    bool authorization_rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(
          permission, invalid_authorization, auth_proposal, verifier);
    } catch (const std::exception&) {
      authorization_rejected = true;
    }
    Check(authorization_rejected &&
              !store.QueryCommittedOrder(auth_proposal.proposal_id).has_value(),
          "embedded-NUL risk authorization identity is rejected");
  }
  {
    PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
    Reset(store);
    const OrderProposal proposal = Proposal("nul-worker");
    const CommittedOrder committed = store.CommitAuthorizedOrder(
        permission,
        Authorization(proposal, permission, "nul-worker"),
        proposal,
        verifier);
    ScriptedTransport transport(store, TransportResult::Outcome::kAcknowledged);
    ExecutionGateway gateway(store, verifier, &transport, &allow_dispatch);
    const std::string nul_worker("bad\0worker", 10);
    bool rejected = false;
    try {
      (void)gateway.Dispatch(
          committed, proposal, permission, nul_worker, &error);
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected && transport.calls == 0 &&
              store.QueryCommittedOrder(proposal.proposal_id)->status ==
                  "COMMITTED",
          "embedded-NUL worker identity is rejected before dispatch");
  }
}

void RunApiEvidenceClosureIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  std::string error;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const OrderProposal query_proposal = Proposal("query-validation");
  (void)store.CommitAuthorizedOrder(
      permission,
      Authorization(query_proposal, permission, "query-validation"),
      query_proposal,
      verifier);
  Check(store.QueryCommittedOrder(query_proposal.proposal_id).has_value(),
        "query API accepts the exact valid proposal identifier");
  const std::vector<std::string> invalid_queries = {
      "",
      std::string(129, 'a'),
      "bad identifier",
      "bad\nidentifier",
      "bad\xC3\xA9",
      query_proposal.proposal_id + '\0' + "suffix"};
  for (const auto& invalid : invalid_queries) {
    bool rejected = false;
    try {
      (void)store.QueryCommittedOrder(invalid);
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected,
          "query API rejects malformed or prefix-aliasing identifiers");
  }
  Check(!store.QueryCommittedOrder(std::string(128, 'z')).has_value() &&
            store.QueryCommittedOrder(query_proposal.proposal_id).has_value(),
        "valid nonexistent query is empty and store remains usable");

  auto dispatch_case = [&](const std::string& suffix,
                           const TransportResult& supplied,
                           const std::string& transport_error) {
    Reset(store);
    const OrderProposal proposal = Proposal(suffix);
    const CommittedOrder committed =
        store.CommitAuthorizedOrder(permission,
                                    Authorization(proposal, permission, suffix),
                                    proposal,
                                    verifier);
    ContractTransport transport;
    transport.supplied = supplied;
    transport.transport_error = transport_error;
    ExecutionGateway gateway(store, verifier, &transport, &allow_dispatch);
    return std::make_pair(
        gateway.Dispatch(
            committed, proposal, permission, "worker-evidence", &error),
        proposal);
  };
  TransportResult input;
  input.outcome = TransportResult::Outcome::kAmbiguous;
  input.reason_code = "transport_error";
  auto [uncorrelated, uncorrelated_proposal] =
      dispatch_case("no-external-correlation", input, "timeout");
  Check(
      uncorrelated.status == "UNKNOWN" &&
          uncorrelated.external_correlation_id.empty() &&
          uncorrelated.client_order_id == uncorrelated_proposal.client_order_id,
      "missing external correlation remains empty while internal ID is "
      "preserved");

  input.reason_code = std::string(5000, 'x');
  input.raw_evidence_json = "{\"provider\":\"fixture\"}";
  auto [normalized, normalized_proposal] =
      dispatch_case("reason-normalization", input, "");
  const std::string normalized_payload = TextScalar(
      "SELECT payload_json FROM execution.journal_events WHERE aggregate_id=$1 "
      "AND event_type='DISPATCH_UNKNOWN'",
      normalized_proposal.proposal_id);
  Check(normalized.status == "UNKNOWN" &&
            normalized_payload.find("provider_unclassified") !=
                std::string::npos &&
            normalized_payload.size() < 5000,
        "arbitrary long reason code is normalized and bounded");

  input.reason_code = "transport_error";
  input.raw_evidence_json = "{not-json";
  auto [malformed, malformed_proposal] =
      dispatch_case("malformed-evidence", input, "");
  Check(malformed.status == "UNKNOWN" &&
            TextScalar(
                "SELECT payload_json::jsonb#>>'{raw_evidence,evidence_status}' "
                "FROM execution.journal_events WHERE aggregate_id=$1 AND "
                "event_type='DISPATCH_UNKNOWN'",
                malformed_proposal.proposal_id) == "raw_evidence_discarded",
        "malformed raw evidence is discarded with an explicit status");

  input.raw_evidence_json = "{\"provider\":\"" + std::string(5000, 'a') + "\"}";
  auto [oversized, oversized_proposal] =
      dispatch_case("oversized-evidence", input, "");
  Check(oversized.status == "UNKNOWN" &&
            TextScalar(
                "SELECT payload_json::jsonb#>>'{raw_evidence,evidence_status}' "
                "FROM execution.journal_events WHERE aggregate_id=$1 AND "
                "event_type='DISPATCH_UNKNOWN'",
                oversized_proposal.proposal_id) == "raw_evidence_discarded",
        "oversized raw evidence is discarded with an explicit status");

  input.raw_evidence_json = "{\"provider_message\":\"api_key=TOPSECRET\"}";
  auto [secret, secret_proposal] =
      dispatch_case("sensitive-evidence",
                    input,
                    "Authorization: Bearer TOPSECRET token=TOPSECRET");
  const std::string secret_payload = TextScalar(
      "SELECT payload_json FROM execution.journal_events WHERE aggregate_id=$1 "
      "AND event_type='DISPATCH_UNKNOWN'",
      secret_proposal.proposal_id);
  Check(secret.status == "UNKNOWN" &&
            error.rfind("transport_error_sha256:", 0) == 0 &&
            secret_payload.find("TOPSECRET") == std::string::npos &&
            secret_payload.find("Bearer") == std::string::npos,
        "sensitive-looking diagnostics are redacted from caller and journal");

  input.raw_evidence_json = "{\"provider\":\"" + std::string(3900, 'a') + "\"}";
  auto [bounded, bounded_proposal] =
      dispatch_case("bounded-evidence", input, std::string(600, 'x'));
  const std::string bounded_payload = TextScalar(
      "SELECT payload_json FROM execution.journal_events WHERE aggregate_id=$1 "
      "AND event_type='DISPATCH_UNKNOWN'",
      bounded_proposal.proposal_id);
  Check(bounded.status == "UNKNOWN" && bounded_payload.size() <= 4096 &&
            error.size() <= 512,
        "merged evidence and caller diagnostics remain within final bounds");
  input.raw_evidence_json = "{}";
  auto [truncated, truncated_proposal] =
      dispatch_case("truncated-diagnostic", input, std::string(5000, 'x'));
  Check(truncated.status == "UNKNOWN" &&
            error.rfind("transport_error_sha256:", 0) == 0 &&
            TextScalar(
                "SELECT "
                "payload_json::jsonb#>'{raw_evidence,diagnostic_truncated}' "
                "FROM execution.journal_events WHERE aggregate_id=$1 AND "
                "event_type='DISPATCH_UNKNOWN'",
                truncated_proposal.proposal_id) == "true",
        "oversized diagnostics are bounded and marked truncated");

  Reset(store);
  const OrderProposal invalid_commit = Proposal("prelookup-invalid");
  OrderProposal malformed_identity = invalid_commit;
  malformed_identity.proposal_id = std::string("bad\0identity", 12);
  bool identity_rejected = false;
  try {
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(malformed_identity, permission, "prelookup-invalid"),
        malformed_identity,
        verifier);
  } catch (const std::exception&) {
    identity_rejected = true;
  }
  Check(identity_rejected &&
            Scalar("SELECT COUNT(*) FROM execution.orders", "") == 0,
        "malformed proposal identity is rejected before commit lookup");
  store.VerifyProjection();
}

void RunMalformedOutcomeIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  auto complete_case = [&](const std::string& suffix,
                           const TransportResult& input) {
    Reset(store);
    const OrderProposal proposal = Proposal(suffix);
    const CommittedOrder committed =
        store.CommitAuthorizedOrder(permission,
                                    Authorization(proposal, permission, suffix),
                                    proposal,
                                    verifier);
    const auto prepared = store.BeginDispatch(
        committed, proposal, permission, verifier, "worker-malformed");
    return std::make_pair(store.CompleteDispatch(prepared.command, input),
                          proposal);
  };
  TransportResult input;
  input.outcome = TransportResult::Outcome::kAcknowledged;
  input.broker_order_id = "bad broker id";
  auto [malformed_id, malformed_proposal] =
      complete_case("malformed-broker-id", input);
  Check(malformed_id.status == "UNKNOWN" &&
            malformed_id.broker_order_id.empty() &&
            TextScalar("SELECT payload_json::jsonb->>'reason_code' FROM "
                       "execution.journal_events WHERE aggregate_id=$1 AND "
                       "event_type='DISPATCH_UNKNOWN'",
                       malformed_proposal.proposal_id) == "invalid_response",
        "malformed broker ID becomes UNKNOWN instead of stranding DISPATCHING");

  input.outcome = TransportResult::Outcome::kRejected;
  input.broker_order_id = "contradictory-id";
  auto [contradictory, contradictory_proposal] =
      complete_case("rejected-contradiction", input);
  Check(contradictory.status == "UNKNOWN" &&
            contradictory.broker_order_id.empty() &&
            Scalar("SELECT COUNT(*) FROM execution.reservations WHERE "
                   "proposal_id=$1 AND status='RESERVED'",
                   contradictory_proposal.proposal_id) == 1,
        "rejection with broker ID becomes UNKNOWN and retains reservation");

  input.outcome = TransportResult::Outcome::kAmbiguous;
  input.broker_order_id = "unconfirmed-id";
  auto [ambiguous, ambiguous_proposal] =
      complete_case("ambiguous-contradiction", input);
  Check(ambiguous.status == "UNKNOWN" && ambiguous.broker_order_id.empty() &&
            Scalar("SELECT COUNT(*) FROM execution.reservations WHERE "
                   "proposal_id=$1 AND status='RESERVED'",
                   ambiguous_proposal.proposal_id) == 1,
        "ambiguous result never retains an unconfirmed broker order ID");

  input.outcome = TransportResult::Outcome::kAcknowledged;
  input.broker_order_id = "valid-broker-id";
  input.raw_evidence_json = "{malformed";
  auto [payload, payload_proposal] =
      complete_case("malformed-provider-payload", input);
  Check(
      payload.status == "UNKNOWN" && payload.broker_order_id.empty(),
      "malformed provider payload becomes UNKNOWN even with a typed broker ID");

  input.outcome = TransportResult::Outcome::kAmbiguous;
  input.broker_order_id.clear();
  input.external_correlation_id = "external-ok";
  input.raw_evidence_json =
      "{\"external_correlation_id\":\"other-id\","
      "\"provider_message\":\"token=JWTSECRET\"}";
  auto [conflict, conflict_proposal] =
      complete_case("identifier-conflict", input);
  const std::string conflict_payload = TextScalar(
      "SELECT payload_json FROM execution.journal_events WHERE aggregate_id=$1 "
      "AND event_type='DISPATCH_UNKNOWN'",
      conflict_proposal.proposal_id);
  Check(conflict.status == "UNKNOWN" &&
            conflict.external_correlation_id == "external-ok" &&
            conflict_payload.find("other-id") == std::string::npos &&
            conflict_payload.find("JWTSECRET") == std::string::npos &&
            conflict_payload.find("identifier_conflict_discarded") !=
                std::string::npos,
        "conflicting identifiers and secret-shaped content are not persisted");
  store.VerifyProjection();
}

void RunEvidenceIntegrityIntegration() {
  const FixtureVerifier verifier;
  const RoutePermission permission = Permission();
  std::string error;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  auto gateway_case = [&](const std::string& suffix,
                          const TransportResult& input,
                          const std::string& diagnostic) {
    Reset(store);
    const OrderProposal proposal = Proposal(suffix);
    const CommittedOrder committed =
        store.CommitAuthorizedOrder(permission,
                                    Authorization(proposal, permission, suffix),
                                    proposal,
                                    verifier);
    ContractTransport transport;
    transport.supplied = input;
    transport.transport_error = diagnostic;
    ExecutionGateway gateway(store, verifier, &transport, &allow_dispatch);
    return std::make_pair(gateway.Dispatch(committed,
                                           proposal,
                                           permission,
                                           "worker-evidence-integrity",
                                           &error),
                          proposal);
  };
  TransportResult input;
  input.outcome = TransportResult::Outcome::kAmbiguous;
  input.external_correlation_id = "external-ok";
  input.raw_evidence_json =
      "{\"external_correlation_id\":\"other-id\",\"unsupported\":\"discard\"}";
  auto [warning, warning_proposal] =
      gateway_case("gateway-warning", input, "provider timeout");
  Check(
      warning.status == "UNKNOWN" &&
          TextScalar(
              "SELECT payload_json::jsonb#>>'{raw_evidence,evidence_status}' "
              "FROM execution.journal_events WHERE aggregate_id=$1 AND "
              "event_type='DISPATCH_UNKNOWN'",
              warning_proposal.proposal_id)
                  .find("identifier_conflict_discarded") != std::string::npos,
      "gateway error preserves evidence warnings through single sanitization");

  input.raw_evidence_json = "{bad-json";
  auto [malformed, malformed_proposal] =
      gateway_case("gateway-malformed-warning", input, "provider exception");
  Check(malformed.status == "UNKNOWN" &&
            TextScalar(
                "SELECT payload_json::jsonb#>>'{raw_evidence,evidence_status}' "
                "FROM execution.journal_events WHERE aggregate_id=$1 AND "
                "event_type='DISPATCH_UNKNOWN'",
                malformed_proposal.proposal_id) == "raw_evidence_discarded",
        "gateway malformed evidence preserves raw-discard warning");

  const std::string asserted_a(64, 'a');
  const std::string asserted_b(64, 'b');
  const std::string asserted_c(64, 'c');
  const std::string asserted_d(64, 'd');
  input.raw_evidence_json =
      "{\"evidence_sha256\":\"" + asserted_a +
      "\",\"transport_error_sha256\":\"" + asserted_b +
      "\",\"transport_error\":\"boom\",\"provider_message\":\"real-message\","
      "\"provider_message_sha256\":\"" +
      asserted_c + "\",\"provider_reason_sha256\":\"" + asserted_d + "\"}";
  input.reason_code = std::string(65, 'x');
  auto [digests, digests_proposal] =
      gateway_case("digest-ownership", input, "");
  const std::string digest_evidence = TextScalar(
      "SELECT payload_json FROM execution.journal_events WHERE aggregate_id=$1 "
      "AND event_type='DISPATCH_UNKNOWN'",
      digests_proposal.proposal_id);
  Check(digests.status == "UNKNOWN" &&
            digest_evidence.find(quant::Sha256Hex(input.raw_evidence_json)) !=
                std::string::npos &&
            digest_evidence.find("provider_asserted_evidence_sha256\":\"" +
                                 asserted_a) != std::string::npos,
        "provider evidence digest cannot replace the independent evidence "
        "digest");
  Check(
      digest_evidence.find(quant::Sha256Hex("boom")) != std::string::npos &&
          digest_evidence.find(quant::Sha256Hex("real-message")) !=
              std::string::npos &&
          digest_evidence.find("provider_asserted_transport_error_sha256\":\"" +
                               asserted_b) != std::string::npos &&
          digest_evidence.find(
              "provider_asserted_provider_message_sha256\":\"" + asserted_c) !=
              std::string::npos,
      "diagnostic and provider-message digests remain independently owned");
  Check(
      digest_evidence.find(quant::Sha256Hex(input.reason_code)) !=
              std::string::npos &&
          digest_evidence.find("provider_asserted_provider_reason_sha256\":\"" +
                               asserted_d) != std::string::npos,
      "provider reason digest substitution is namespaced and independently "
      "hashed");

  input.reason_code = "short-custom-code";
  input.raw_evidence_json = "{}";
  auto [short_reason, short_proposal] =
      gateway_case("short-provider-reason", input, "");
  Check(short_reason.status == "UNKNOWN" &&
            TextScalar(
                "SELECT "
                "payload_json::jsonb#>>'{raw_evidence,provider_reason_code}' "
                "FROM execution.journal_events WHERE aggregate_id=$1 AND "
                "event_type='DISPATCH_UNKNOWN'",
                short_proposal.proposal_id) == "short-custom-code",
        "safe unknown provider reason is retained only as provider "
        "classification");

  input.raw_evidence_json = "{}";
  auto [large, large_proposal] =
      gateway_case("large-diagnostic", input, std::string(5000, 'x'));
  Check(
      large.status == "UNKNOWN" &&
          TextScalar(
              "SELECT "
              "payload_json::jsonb#>'{raw_evidence,diagnostic_original_size}' "
              "FROM execution.journal_events WHERE aggregate_id=$1 AND "
              "event_type='DISPATCH_UNKNOWN'",
              large_proposal.proposal_id) == "5000" &&
          TextScalar(
              "SELECT "
              "payload_json::jsonb#>'{raw_evidence,diagnostic_truncated}' "
              "FROM execution.journal_events WHERE aggregate_id=$1 AND "
              "event_type='DISPATCH_UNKNOWN'",
              large_proposal.proposal_id) == "true" &&
          error == "transport_error_sha256:" +
                       quant::Sha256Hex(std::string(4096, 'x')),
      "large diagnostics are bounded before hashing with exact truncation "
      "metadata");

  input.reason_code = std::string(5000, 'r');
  auto [large_reason, large_reason_proposal] =
      gateway_case("large-provider-reason", input, "");
  Check(
      large_reason.status == "UNKNOWN" &&
          TextScalar(
              "SELECT "
              "payload_json::jsonb#>>'{raw_evidence,provider_reason_sha256}' "
              "FROM execution.journal_events WHERE aggregate_id=$1 AND "
              "event_type='DISPATCH_UNKNOWN'",
              large_reason_proposal.proposal_id) ==
              quant::Sha256Hex(std::string(4096, 'r')) &&
          TextScalar(
              "SELECT "
              "payload_json::jsonb#>'{raw_evidence,provider_reason_truncated}' "
              "FROM execution.journal_events WHERE aggregate_id=$1 AND "
              "event_type='DISPATCH_UNKNOWN'",
              large_reason_proposal.proposal_id) == "true",
      "large provider reason is bounded before hashing and marked truncated");
  store.VerifyProjection();
}

void RunFinancialLifecycleIntegration() {
  const FixtureVerifier admission_verifier;
  const RoutePermission permission = Permission();
  FixtureExecutionVerifier execution_verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));

  Reset(store);
  auto buy = Proposal("financial-buy");
  buy.quantity = 4;
  buy.max_notional_paise = 45000;
  const auto buy_route = CompleteRoute(
      store, admission_verifier, buy, permission, "financial-buy");
  Check(buy_route.status == "ACKNOWLEDGED" &&
            buy_route.execution_status == "UNFILLED",
        "BUY route acknowledgment leaves execution progress unfilled");
  const auto buy_first_fill =
      Fill(buy, permission, "buy-execution-1", 1, 9000, 100);
  const auto buy_first_evidence = Evidence(buy_first_fill);
  const auto buy_first =
      store.IngestBrokerExecution(buy_first_evidence, execution_verifier);
  Check(buy_first.status == nirnay::accounting::IngestStatus::kInserted &&
            buy_first.order.status == "ACKNOWLEDGED" &&
            buy_first.order.execution_status == "PARTIALLY_FILLED" &&
            buy_first.order.filled_quantity == 1 &&
            buy_first.order.average_fill_price_paise == "9000/1",
        "first BUY fill records independent route and execution states");
  Check(
      TextScalar("SELECT reserved_cash_paise||'|'||remaining_cash_paise||'|'||"
                 "reserved_quantity||'|'||remaining_quantity||'|'||status FROM "
                 "execution.reservations WHERE proposal_id=$1",
                 buy.proposal_id) == "45000|35900|0|0|RESERVED" &&
          TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                     buy.proposal_id) == "ACKNOWLEDGED",
      "BUY partial fill consumes gross plus fees from remaining cash only");
  store.VerifyProjection();

  const auto buy_duplicate =
      store.IngestBrokerExecution(buy_first_evidence, execution_verifier);
  Check(buy_duplicate.status == nirnay::accounting::IngestStatus::kDuplicate &&
            buy_duplicate.entry.entry_id == buy_first.entry.entry_id &&
            execution_verifier.calls == 2 &&
            Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 4 &&
            Scalar("SELECT COUNT(*) FROM execution.accounting_entries", "") ==
                1 &&
            Scalar("SELECT COUNT(*) FROM execution.accounting_postings", "") ==
                6 &&
            Scalar("SELECT COUNT(*) FROM execution.broker_execution_evidence",
                   "") == 1,
        "exact duplicate revalidates evidence without duplicating financial "
        "effects");
  execution_verifier.accept = false;
  bool revoked_duplicate_rejected = false;
  try {
    (void)store.IngestBrokerExecution(buy_first_evidence, execution_verifier);
  } catch (const std::exception&) {
    revoked_duplicate_rejected = true;
  }
  Check(revoked_duplicate_rejected && execution_verifier.calls == 3 &&
            Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 4,
        "a duplicate cannot bypass current verifier rejection");
  execution_verifier.accept = true;
  const auto revalidated_duplicate =
      store.IngestBrokerExecution(buy_first_evidence, execution_verifier);
  Check(revalidated_duplicate.status ==
                nirnay::accounting::IngestStatus::kDuplicate &&
            execution_verifier.calls == 4,
        "valid duplicate succeeds again after verifier recovery");

  auto conflicting_fill = buy_first_fill;
  conflicting_fill.fees_paise++;
  bool conflicting_duplicate_rejected = false;
  try {
    (void)store.IngestBrokerExecution(Evidence(conflicting_fill),
                                      execution_verifier);
  } catch (const std::exception&) {
    conflicting_duplicate_rejected = true;
  }
  Check(
      conflicting_duplicate_rejected && execution_verifier.calls == 5 &&
          Scalar("SELECT COUNT(*) FROM execution.accounting_entries", "") == 1,
      "same broker execution ID with changed evidence conflicts without "
      "mutation");

  const auto buy_second = store.IngestBrokerExecution(
      Evidence(Fill(buy, permission, "buy-execution-2", 3, 10000, 200)),
      execution_verifier);
  Check(buy_second.order.status == "ACKNOWLEDGED" &&
            buy_second.order.execution_status == "FILLED" &&
            buy_second.order.filled_quantity == 4 &&
            buy_second.order.average_fill_price_paise == "39000/4" &&
            TextScalar(
                "SELECT remaining_cash_paise||'|'||remaining_quantity||'|'||"
                "status FROM execution.reservations WHERE proposal_id=$1",
                buy.proposal_id) == "0|0|RELEASED",
        "BUY completion preserves route state and releases the unused cash "
        "buffer");
  const auto earlier_duplicate =
      store.IngestBrokerExecution(buy_first_evidence, execution_verifier);
  Check(earlier_duplicate.status ==
                nirnay::accounting::IngestStatus::kDuplicate &&
            earlier_duplicate.order.execution_status == "FILLED" &&
            execution_verifier.calls == 7 &&
            Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 5 &&
            Scalar("SELECT COUNT(*) FROM execution.accounting_entries", "") ==
                2 &&
            Scalar("SELECT COUNT(*) FROM execution.accounting_postings", "") ==
                12,
        "duplicate of an earlier fill revalidates history after later fills");
  bool overfill_rejected = false;
  try {
    (void)store.IngestBrokerExecution(
        Evidence(Fill(buy, permission, "buy-overfill", 1, 10000)),
        execution_verifier);
  } catch (const std::exception&) {
    overfill_rejected = true;
  }
  Check(
      overfill_rejected &&
          Scalar("SELECT COUNT(*) FROM execution.accounting_entries", "") == 2,
      "overfill after completion is rejected without new accounting rows");
  store.VerifyProjection();

  Reset(store);
  auto sell = Proposal("financial-sell");
  sell.side = "SELL";
  sell.quantity = 3;
  sell.max_notional_paise = 30000;
  const auto sell_route = CompleteRoute(
      store, admission_verifier, sell, permission, "financial-sell", false);
  Check(sell_route.status == "UNKNOWN" &&
            TextScalar(
                "SELECT reserved_cash_paise||'|'||remaining_cash_paise||'|'||"
                "reserved_quantity||'|'||remaining_quantity FROM "
                "execution.reservations WHERE proposal_id=$1",
                sell.proposal_id) == "0|0|3|3",
        "zero-cash SELL commits with an explicit quantity-only reservation");
  const auto sell_first_fill =
      Fill(sell, permission, "sell-execution-1", 1, 11000, 10);
  const auto sell_first_evidence = Evidence(sell_first_fill);
  const auto sell_first =
      store.IngestBrokerExecution(sell_first_evidence, execution_verifier);
  Check(
      sell_first.order.status == "UNKNOWN" &&
          sell_first.order.execution_status == "PARTIALLY_FILLED" &&
          TextScalar(
              "SELECT remaining_cash_paise||'|'||remaining_quantity||'|'||"
              "status FROM execution.reservations WHERE proposal_id=$1",
              sell.proposal_id) == "0|2|RESERVED" &&
          TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                     sell.proposal_id) == "UNKNOWN",
      "SELL partial consumes quantity without erasing UNKNOWN route state");
  const auto sell_second = store.IngestBrokerExecution(
      Evidence(Fill(sell, permission, "sell-execution-2", 2, 10500)),
      execution_verifier);
  Check(
      sell_second.order.status == "UNKNOWN" &&
          sell_second.order.execution_status == "FILLED" &&
          sell_second.order.average_fill_price_paise == "32000/3" &&
          TextScalar(
              "SELECT remaining_cash_paise||'|'||remaining_quantity||'|'||"
              "status FROM execution.reservations WHERE proposal_id=$1",
              sell.proposal_id) == "0|0|RELEASED",
      "SELL completion releases quantity and preserves UNKNOWN reconciliation");
  const auto sell_duplicate =
      store.IngestBrokerExecution(sell_first_evidence, execution_verifier);
  Check(sell_duplicate.status == nirnay::accounting::IngestStatus::kDuplicate &&
            sell_duplicate.order.status == "UNKNOWN",
        "SELL duplicate after completion retains route ambiguity");
  store.VerifyProjection();

  Reset(store);
  auto exhausted = Proposal("cash-exhausted");
  exhausted.quantity = 4;
  exhausted.max_notional_paise = 40000;
  (void)CompleteRoute(
      store, admission_verifier, exhausted, permission, "cash-exhausted");
  (void)store.IngestBrokerExecution(
      Evidence(Fill(
          exhausted, permission, "exhausted-execution-1", 1, 10000, 10000)),
      execution_verifier);
  const auto exhausted_partial = store.IngestBrokerExecution(
      Evidence(Fill(
          exhausted, permission, "exhausted-execution-2", 1, 10000, 10000)),
      execution_verifier);
  Check(
      exhausted_partial.order.execution_status == "PARTIALLY_FILLED" &&
          TextScalar("SELECT remaining_cash_paise FROM execution.reservations "
                     "WHERE proposal_id=$1",
                     exhausted.proposal_id) == "0",
      "multi-fill BUY reaches a valid cash-exhausted residual state");
  const auto after_exhausted = Proposal("after-exhausted");
  (void)store.CommitAuthorizedOrder(
      permission,
      Authorization(after_exhausted, permission, "after-exhausted"),
      after_exhausted,
      admission_verifier);
  bool exhausted_census_found = false;
  for (const auto& active : admission_verifier.observed_active_orders) {
    if (active.proposal.proposal_id == exhausted.proposal_id &&
        active.filled_quantity == 2 && active.remaining_cash_paise == 0)
      exhausted_census_found = true;
  }
  Check(exhausted_census_found,
        "cash-exhausted residual BUY remains in the next admission census");

  Reset(store);
  const auto rejected_proposal = Proposal("financial-rejected");
  const auto rejected_commit = store.CommitAuthorizedOrder(
      permission,
      Authorization(rejected_proposal, permission, "financial-rejected"),
      rejected_proposal,
      admission_verifier);
  const auto rejected_prepared =
      store.BeginDispatch(rejected_commit,
                          rejected_proposal,
                          permission,
                          admission_verifier,
                          "worker-financial-rejected");
  TransportResult rejected_result;
  rejected_result.outcome = TransportResult::Outcome::kRejected;
  rejected_result.reason_code = "broker_rejected";
  (void)store.CompleteDispatch(rejected_prepared.command, rejected_result);
  Check(
      TextScalar("SELECT reserved_cash_paise||'|'||remaining_cash_paise||'|'||"
                 "remaining_quantity||'|'||status FROM execution.reservations "
                 "WHERE proposal_id=$1",
                 rejected_proposal.proposal_id) == "10000|0|0|RELEASED",
      "route rejection zeroes remaining holds and preserves authorized cash");
  store.VerifyProjection();

  Reset(store);
  auto expiring = Proposal("financial-expiring");
  expiring.expires_at_utc_ns = NowNs() + 50000000LL;
  const auto expiring_commit = store.CommitAuthorizedOrder(
      permission,
      Authorization(expiring, permission, "financial-expiring"),
      expiring,
      admission_verifier);
  Check(expiring_commit.status == "COMMITTED" &&
            expiring_commit.dispatch_attempts == 0,
        "expiry fixture is committed but never dispatched");
  std::this_thread::sleep_for(std::chrono::milliseconds(100));
  const auto expired = store.ExpireUndispatchedOrder(expiring.proposal_id);
  Check(
      expired.status == "EXPIRED" && expired.execution_status == "UNFILLED" &&
          TextScalar(
              "SELECT reserved_cash_paise||'|'||remaining_cash_paise||'|'||"
              "remaining_quantity||'|'||status FROM execution.reservations "
              "WHERE proposal_id=$1",
              expiring.proposal_id) == "10000|0|0|RELEASED" &&
          TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                     expiring.proposal_id) == "EXPIRED",
      "never-dispatched expiry releases reservation and preserves replay "
      "state");
  bool repeated_expiry_rejected = false;
  try {
    (void)store.ExpireUndispatchedOrder(expiring.proposal_id);
  } catch (const std::exception&) {
    repeated_expiry_rejected = true;
  }
  Check(repeated_expiry_rejected, "terminal order cannot expire twice");
  store.VerifyProjection();

  auto expect_corruption = [&](const std::string& suffix,
                               const std::string& mutation,
                               bool duplicate_must_reject = true) {
    Reset(store);
    auto proposal = Proposal(suffix);
    proposal.quantity = 2;
    proposal.max_notional_paise = 25000;
    (void)CompleteRoute(
        store, admission_verifier, proposal, permission, suffix);
    const auto fill =
        Fill(proposal, permission, suffix + "-execution", 1, 9000, 25);
    const auto evidence = Evidence(fill);
    (void)store.IngestBrokerExecution(evidence, execution_verifier);
    ExecuteFixture(
        mutation,
        mutation.find("$1") == std::string::npos ? "" : proposal.proposal_id);
    bool verification_rejected = false;
    try {
      store.VerifyProjection();
    } catch (const std::exception&) {
      verification_rejected = true;
    }
    if (duplicate_must_reject) {
      bool duplicate_rejected = false;
      try {
        (void)store.IngestBrokerExecution(evidence, execution_verifier);
      } catch (const std::exception&) {
        duplicate_rejected = true;
      }
      Check(duplicate_rejected,
            (suffix + ": duplicate cannot hide persisted financial corruption")
                .c_str());
    }
    Check(verification_rejected,
          (suffix + ": full replay detects persisted financial corruption")
              .c_str());
  };
  expect_corruption(
      "corrupt-fill-json",
      "UPDATE execution.accounting_entries SET fill_json=replace(fill_json,"
      "'\"price_paise\":9000','\"price_paise\":9001')");
  expect_corruption("corrupt-posting-amount",
                    "UPDATE execution.accounting_postings SET amount=amount+1 "
                    "WHERE ordinal=0");
  expect_corruption(
      "corrupt-posting-missing",
      "DELETE FROM execution.accounting_postings WHERE ordinal=0");
  expect_corruption("corrupt-evidence-missing",
                    "DELETE FROM execution.broker_execution_evidence");
  expect_corruption("corrupt-evidence-bytes",
                    "UPDATE execution.broker_execution_evidence SET "
                    "raw_evidence_json='{\"fill\":{}}'");
  expect_corruption("corrupt-verifier",
                    "UPDATE execution.broker_execution_evidence SET "
                    "verifier_id='other-verifier'");
  expect_corruption(
      "corrupt-execution-link",
      "DO $$ BEGIN ALTER TABLE execution.execution_ids DROP CONSTRAINT "
      "execution_ids_order_fk; UPDATE execution.execution_ids SET "
      "proposal_id='other-proposal'; ALTER TABLE execution.execution_ids ADD "
      "CONSTRAINT execution_ids_order_fk FOREIGN KEY(proposal_id) REFERENCES "
      "execution.orders(proposal_id) ON DELETE RESTRICT ON UPDATE RESTRICT NOT "
      "VALID; END $$");
  expect_corruption(
      "corrupt-order-average",
      "UPDATE execution.orders SET average_fill_price_paise='1/1'");
  expect_corruption("corrupt-remaining-cash",
                    "UPDATE execution.reservations SET remaining_cash_paise="
                    "remaining_cash_paise+1");
  expect_corruption("corrupt-fill-journal",
                    "DELETE FROM execution.journal_events WHERE "
                    "event_type='EXECUTION_INGESTED'");
  expect_corruption(
      "corrupt-extra-entry",
      "INSERT INTO execution.accounting_entries(entry_id,broker,execution_id,"
      "proposal_id,fill_sha256,gross_paise,fill_json,entry_sha256,created_at_"
      "utc_ns) "
      "SELECT repeat('f',64),broker,'orphan-execution',proposal_id,fill_sha256,"
      "gross_paise,fill_json,entry_sha256,created_at_utc_ns FROM "
      "execution.accounting_entries LIMIT 1");
  expect_corruption(
      "corrupt-extra-posting",
      "INSERT INTO "
      "execution.accounting_postings(entry_id,ordinal,posting_id,role,"
      "account,unit_kind,unit,posting_type,amount) SELECT "
      "entry_id,99,repeat('e',64),"
      "role,account,unit_kind,unit,posting_type,amount FROM "
      "execution.accounting_postings ORDER BY ordinal LIMIT 1");
  expect_corruption(
      "corrupt-fill-attempt",
      "UPDATE execution.journal_events SET payload_json=replace(payload_json,"
      "'\"dispatch_attempt\":1','\"dispatch_attempt\":2') WHERE "
      "event_type='EXECUTION_INGESTED'");
  expect_corruption("corrupt-route-history",
                    "DELETE FROM execution.journal_events WHERE "
                    "event_type='DISPATCH_ACKNOWLEDGED'");
  expect_corruption(
      "corrupt-attempt-identity",
      "UPDATE execution.outbox SET dispatch_attempt_id='other-attempt'");
  expect_corruption("corrupt-attempt-worker",
                    "UPDATE execution.outbox SET worker_id='other-worker'");
  expect_corruption("corrupt-terminal-lease",
                    "UPDATE execution.outbox SET lease_expires_at_utc_ns=1");

  Reset(store);
  auto non_target = Proposal("corrupt-non-target");
  non_target.quantity = 3;
  non_target.max_notional_paise = 40000;
  (void)CompleteRoute(
      store, admission_verifier, non_target, permission, "corrupt-non-target");
  const auto target_evidence =
      Evidence(Fill(non_target, permission, "target-execution", 1, 9000, 10));
  (void)store.IngestBrokerExecution(target_evidence, execution_verifier);
  (void)store.IngestBrokerExecution(
      Evidence(Fill(non_target, permission, "other-execution", 1, 9100, 10)),
      execution_verifier);
  ExecuteFixture(
      "UPDATE execution.accounting_postings SET amount=amount+1 WHERE entry_id="
      "(SELECT entry_id FROM execution.execution_ids WHERE "
      "execution_id='other-execution') AND ordinal=0");
  bool non_target_duplicate_rejected = false;
  try {
    (void)store.IngestBrokerExecution(target_evidence, execution_verifier);
  } catch (const std::exception&) {
    non_target_duplicate_rejected = true;
  }
  Check(non_target_duplicate_rejected,
        "duplicate replay detects corruption in a non-target fill");

  Reset(store);
  const auto recovery_proposal = Proposal("corrupt-recovery");
  const auto recovery_commit = store.CommitAuthorizedOrder(
      permission,
      Authorization(recovery_proposal, permission, "corrupt-recovery"),
      recovery_proposal,
      admission_verifier);
  (void)store.BeginDispatch(recovery_commit,
                            recovery_proposal,
                            permission,
                            admission_verifier,
                            "worker-corrupt-recovery");
  ExecuteFixture(
      "UPDATE execution.outbox SET "
      "worker_id='wrong-worker',lease_expires_at_utc_ns=0");
  bool corrupt_recovery_rejected = false;
  try {
    (void)store.RecoverAbandonedDispatch(recovery_proposal.proposal_id,
                                         "recovery-worker");
  } catch (const std::exception&) {
    corrupt_recovery_rejected = true;
  }
  Check(
      corrupt_recovery_rejected &&
          TextScalar("SELECT status FROM execution.outbox WHERE proposal_id=$1",
                     recovery_proposal.proposal_id) == "DISPATCHING",
      "recovery cannot append UNKNOWN over corrupted attempt ownership");

  Reset(store);
  auto rollback = Proposal("financial-rollback");
  (void)CompleteRoute(
      store, admission_verifier, rollback, permission, "financial-rollback");
  ExecuteFixture(
      "CREATE FUNCTION execution.test_fail_fill_evidence() RETURNS trigger "
      "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'induced evidence "
      "failure'; "
      "END; $$");
  ExecuteFixture(
      "CREATE TRIGGER test_fail_fill_evidence BEFORE INSERT ON "
      "execution.broker_execution_evidence FOR EACH ROW EXECUTE FUNCTION "
      "execution.test_fail_fill_evidence()");
  bool fill_rollback_rejected = false;
  try {
    (void)store.IngestBrokerExecution(
        Evidence(Fill(rollback, permission, "rollback-execution", 1, 10000)),
        execution_verifier);
  } catch (const std::exception&) {
    fill_rollback_rejected = true;
  }
  ExecuteFixture(
      "DROP TRIGGER test_fail_fill_evidence ON "
      "execution.broker_execution_evidence");
  ExecuteFixture("DROP FUNCTION execution.test_fail_fill_evidence()");
  Check(fill_rollback_rejected &&
            Scalar("SELECT filled_quantity FROM execution.orders WHERE "
                   "proposal_id=$1",
                   rollback.proposal_id) == 0 &&
            Scalar("SELECT COUNT(*) FROM execution.execution_ids", "") == 0 &&
            Scalar("SELECT COUNT(*) FROM execution.accounting_entries", "") ==
                0 &&
            Scalar("SELECT COUNT(*) FROM execution.accounting_postings", "") ==
                0 &&
            Scalar("SELECT COUNT(*) FROM execution.broker_execution_evidence",
                   "") == 0 &&
            Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 3 &&
            Scalar(
                "SELECT remaining_cash_paise FROM execution.reservations WHERE "
                "proposal_id=$1",
                rollback.proposal_id) == 10000,
        "evidence-write failure atomically rolls back the entire fill "
        "transition");
  store.VerifyProjection();
}

void RunDispatchInterlockOffline() {
  FixtureVerifier verifier;
  UnexpectedDispatchStore store;
  ContractTransport transport;
  const OrderProposal proposal = Proposal("dispatch-interlock-offline");
  const RoutePermission permission = Permission();
  CommittedOrder command;
  command.proposal_id = proposal.proposal_id;
  command.status = "COMMITTED";
  std::string error;

  ExecutionGateway missing_policy(store, verifier, &transport);
  const CommittedOrder missing = missing_policy.Dispatch(
      command, proposal, permission, "offline-worker", &error);
  Check(missing.status == "COMMITTED" && store.begin_calls == 0 &&
            transport.calls == 0 &&
            error.find("LIVE_ROUTE_DISABLED") != std::string::npos,
        "missing dispatch policy blocks store and transport side effects");

  FixtureDispatchPolicy denied_policy(false);
  ExecutionGateway denied(store, verifier, &transport, &denied_policy);
  error.clear();
  const CommittedOrder denied_result =
      denied.Dispatch(command, proposal, permission, "offline-worker", &error);
  Check(denied_result.status == "COMMITTED" && store.begin_calls == 0 &&
            transport.calls == 0 && denied_policy.calls == 1 &&
            error.find("LIVE_ROUTE_DISABLED") != std::string::npos,
        "denied dispatch policy blocks store and transport side effects");

  FixtureDispatchPolicy throwing_policy(false, true);
  ExecutionGateway throwing(store, verifier, &transport, &throwing_policy);
  error.clear();
  const CommittedOrder throwing_result = throwing.Dispatch(
      command, proposal, permission, "offline-worker", &error);
  Check(throwing_result.status == "COMMITTED" && store.begin_calls == 0 &&
            transport.calls == 0 && throwing_policy.calls == 1 &&
            error.find("LIVE_ROUTE_DISABLED") != std::string::npos,
        "throwing dispatch policy fails closed before side effects");

  quant::ComplianceGateState gate;
  gate.written_broker_approval = true;
  gate.compliance_signoff = true;
  gate.operational_risk_signoff = true;
  gate.sandbox_certified = true;
  gate.approval_ref = "OFFLINE-SIGN-OFF";
  quant::Config config;
  nirnay::ConfigDispatchAuthorizationPolicy config_policy(config, gate);
  ExecutionGateway config_disabled(store, verifier, &transport, &config_policy);
  error.clear();
  const CommittedOrder config_result = config_disabled.Dispatch(
      command, proposal, permission, "offline-worker", &error);
  Check(config_result.status == "COMMITTED" && store.begin_calls == 0 &&
            transport.calls == 0 &&
            error.find("LIVE_TRADING_ENABLED") != std::string::npos,
        "root disabled flags block an injected transport before side effects");

  config.live_trading_enabled = true;
  config.mode = quant::Mode::kLive;
  nirnay::ConfigDispatchAuthorizationPolicy live_looking_policy(config, gate);
  ExecutionGateway live_looking(
      store, verifier, &transport, &live_looking_policy);
  error.clear();
  const CommittedOrder live_result = live_looking.Dispatch(
      command, proposal, permission, "offline-worker", &error);
  Check(live_result.status == "COMMITTED" && store.begin_calls == 0 &&
            transport.calls == 0 &&
            error.find("LIVE_ROUTE_DISABLED") != std::string::npos,
        "complete live-looking approval remains disabled in this build");

  FixtureDispatchPolicy allowed_policy(true);
  ExecutionGateway allowed(store, verifier, &transport, &allowed_policy);
  bool reached_store = false;
  try {
    (void)allowed.Dispatch(
        command, proposal, permission, "offline-worker", &error);
  } catch (const std::logic_error&) {
    reached_store = true;
  }
  Check(reached_store && store.begin_calls == 1 && transport.calls == 0 &&
            allowed_policy.calls == 1,
        "explicit test policy reaches the store before any transport call");
}

void RunAdversarialAcceptanceIntegration() {
  const FixtureVerifier verifier;
  FixtureExecutionVerifier execution_verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  const RoutePermission permission = Permission();
  auto expect_commit_reject = [&](const RoutePermission& pe,
                                  const RiskAuthorization& au,
                                  const OrderProposal& pr,
                                  const char* message) {
    bool rejected = false;
    try {
      (void)store.CommitAuthorizedOrder(pe, au, pr, verifier);
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected, message);
  };
  auto order_count = [&](const std::string& proposal_id) {
    return Scalar("SELECT COUNT(*) FROM execution.orders WHERE proposal_id=$1",
                  proposal_id);
  };

  Reset(store);
  {
    auto proposal = Proposal("adv-future");
    RoutePermission early = permission;
    early.valid_from_utc_ns = NowNs() + 3600 * kSecNs;
    early.expires_at_utc_ns = early.valid_from_utc_ns + 3600 * kSecNs;
    expect_commit_reject(early,
                         Authorization(proposal, early, "adv-future"),
                         proposal,
                         "not-yet-valid route permission cannot commit");
    Check(order_count(proposal.proposal_id) == 0,
          "not-yet-valid permission leaves no order row");
  }
  Reset(store);
  {
    auto proposal = Proposal("adv-expired-auth");
    auto authorization =
        Authorization(proposal, permission, "adv-expired-auth");
    authorization.expires_at_utc_ns = NowNs() - 1;
    authorization.signed_artifact.expires_at_ns =
        authorization.expires_at_utc_ns;
    expect_commit_reject(permission,
                         authorization,
                         proposal,
                         "expired risk authorization cannot commit");
    Check(order_count(proposal.proposal_id) == 0,
          "expired authorization leaves no order row");
  }
  Reset(store);
  {
    auto proposal = Proposal("adv-mismatch-proposal");
    const auto other = Proposal("adv-other");
    expect_commit_reject(
        permission,
        Authorization(other, permission, "adv-mismatch-proposal"),
        proposal,
        "authorization for a different proposal cannot commit");
    Check(order_count(proposal.proposal_id) == 0,
          "mismatched authorization leaves no order row");
  }
  Reset(store);
  {
    auto proposal = Proposal("adv-mismatch-route");
    RoutePermission other_route = permission;
    other_route.account_id = "other-account";
    expect_commit_reject(
        permission,
        Authorization(proposal, other_route, "adv-mismatch-route"),
        proposal,
        "authorization bound to a different route cannot commit");
    Check(order_count(proposal.proposal_id) == 0,
          "route-mismatched authorization leaves no order row");
  }
  Reset(store);
  {
    auto proposal = Proposal("adv-cash-understated");
    auto authorization =
        Authorization(proposal, permission, "adv-cash-understated");
    authorization.reservation_cash_paise -= 1;
    expect_commit_reject(
        permission,
        authorization,
        proposal,
        "BUY authorization understating reserved cash cannot commit");
    Check(order_count(proposal.proposal_id) == 0,
          "understated authorization leaves no order row");
  }
  Reset(store);
  {
    auto proposal = Proposal("adv-out-of-scope");
    RoutePermission narrow = permission;
    narrow.instrument_scope = {"NSE-CASH-OTHER"};
    expect_commit_reject(narrow,
                         Authorization(proposal, narrow, "adv-out-of-scope"),
                         proposal,
                         "proposal outside route instrument scope rejected");
    Check(order_count(proposal.proposal_id) == 0,
          "out-of-scope proposal leaves no order row");
  }
  Reset(store);
  {
    auto proposal = Proposal("adv-over-route-max");
    proposal.max_notional_paise = permission.max_notional_paise + 1;
    expect_commit_reject(
        permission,
        Authorization(proposal, permission, "adv-over-route-max"),
        proposal,
        "proposal above route max notional cannot commit");
    Check(order_count(proposal.proposal_id) == 0,
          "over-route-max proposal leaves no order row");
  }

  Reset(store);
  {
    auto first = Proposal("adv-replay-a");
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(first, permission, "adv-replay"),
        first,
        verifier);
    auto second = Proposal("adv-replay-b");
    expect_commit_reject(
        permission,
        Authorization(second, permission, "adv-replay"),
        second,
        "replayed risk authorization cannot commit a second proposal");
    Check(order_count(second.proposal_id) == 0 &&
              Scalar("SELECT COUNT(*) FROM "
                     "execution.risk_authorization_consumptions",
                     "") == 1,
          "replay attempt consumes nothing and persists no second order");
    store.VerifyProjection();
  }

  Reset(store);
  {
    auto buy = Proposal("adv-fill");
    buy.quantity = 2;
    buy.max_notional_paise = 20000;
    (void)CompleteRoute(store, verifier, buy, permission, "adv-fill");
    auto expect_ingest_reject = [&](const nirnay::BrokerExecutionEvidence& ev,
                                    const char* message) {
      bool rejected = false;
      try {
        (void)store.IngestBrokerExecution(ev, execution_verifier);
      } catch (const std::exception&) {
        rejected = true;
      }
      Check(rejected &&
                Scalar("SELECT COUNT(*) FROM execution.accounting_entries",
                       "") == 0,
            message);
    };
    const auto fill = Fill(buy, permission, "adv-exec-1", 1, 10000, 0);
    {
      auto evidence = Evidence(fill);
      quant::Json document;
      std::string parse_error;
      Check(quant::Json::Parse(
                evidence.raw_evidence_json, &document, &parse_error),
            "forged-token fixture evidence parses");
      auto object = document.object();
      object["fixture_token"] = quant::Json::String("forged-token");
      evidence.raw_evidence_json = quant::Json::ObjectValue(object).Dump();
      expect_ingest_reject(evidence,
                           "fill with forged evidence token is rejected");
    }
    {
      auto evidence = Evidence(fill);
      quant::Json document;
      std::string parse_error;
      Check(quant::Json::Parse(
                evidence.raw_evidence_json, &document, &parse_error),
            "extra-field fixture evidence parses");
      auto object = document.object();
      object["extra"] = quant::Json::Integer(1);
      evidence.raw_evidence_json = quant::Json::ObjectValue(object).Dump();
      expect_ingest_reject(evidence,
                           "fill evidence with extra field is rejected");
    }
    {
      auto flipped = fill;
      flipped.side = nirnay::accounting::BrokerFill::Side::kSell;
      expect_ingest_reject(Evidence(flipped),
                           "SELL fill on a BUY proposal is rejected");
    }
    {
      auto wrong_order = fill;
      wrong_order.proposal_id = "proposal-adv-other";
      auto evidence = Evidence(wrong_order);
      evidence.proposal_id = buy.proposal_id;
      expect_ingest_reject(evidence,
                           "fill bound to a different proposal is rejected");
    }
    {
      const auto overrun =
          Fill(buy, permission, "adv-exec-overrun", 1, 20001, 0);
      expect_ingest_reject(
          Evidence(overrun),
          "fill whose gross exceeds reserved BUY cash is rejected");
      Check(TextScalar("SELECT remaining_cash_paise FROM "
                       "execution.reservations WHERE proposal_id=$1",
                       buy.proposal_id) == "20000",
            "rejected overrun fill leaves the reservation untouched");
    }
    const auto valid =
        store.IngestBrokerExecution(Evidence(fill), execution_verifier);
    Check(valid.status == nirnay::accounting::IngestStatus::kInserted &&
              TextScalar("SELECT remaining_cash_paise FROM "
                         "execution.reservations WHERE proposal_id=$1",
                         buy.proposal_id) == "10000",
          "valid fill still lands after rejected fabrications");
    store.VerifyProjection();
  }

  Reset(store);
  {
    auto sell = Proposal("adv-recover");
    sell.side = "SELL";
    sell.quantity = 2;
    sell.max_notional_paise = 20000;
    const auto route =
        CompleteRoute(store, verifier, sell, permission, "adv-recover", false);
    Check(route.status == "UNKNOWN",
          "ambiguous route stays UNKNOWN before recovery scenario");
    const auto first_evidence =
        Evidence(Fill(sell, permission, "adv-recover-1", 1, 10000, 0));
    (void)store.IngestBrokerExecution(first_evidence, execution_verifier);
    const int64_t journal_before =
        Scalar("SELECT COUNT(*) FROM execution.journal_events", "");
    {
      PostgresExecutionStore reopened(
          std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
      reopened.VerifyProjection();
      const auto recovered = reopened.QueryCommittedOrder(sell.proposal_id);
      Check(recovered.has_value() && recovered->status == "UNKNOWN" &&
                recovered->execution_status == "PARTIALLY_FILLED" &&
                recovered->filled_quantity == 1,
            "reopened store reconstructs UNKNOWN partial-fill state");
      const auto duplicate =
          reopened.IngestBrokerExecution(first_evidence, execution_verifier);
      Check(duplicate.status == nirnay::accounting::IngestStatus::kDuplicate &&
                Scalar("SELECT COUNT(*) FROM execution.journal_events", "") ==
                    journal_before,
            "duplicate fill after reopen is recognized without new events");
      ScriptedTransport transport(reopened,
                                  TransportResult::Outcome::kAcknowledged);
      ExecutionGateway gateway(reopened, verifier, &transport, &allow_dispatch);
      bool redispatch_rejected = false;
      try {
        (void)gateway.Dispatch(
            *recovered, sell, permission, "worker-reopen", nullptr);
      } catch (const std::exception&) {
        redispatch_rejected = true;
      }
      Check(redispatch_rejected && transport.calls == 0,
            "UNKNOWN order cannot be redispatched after reopen");
      const auto completed = reopened.IngestBrokerExecution(
          Evidence(Fill(sell, permission, "adv-recover-2", 1, 10000, 0)),
          execution_verifier);
      Check(completed.order.execution_status == "FILLED" &&
                completed.order.status == "UNKNOWN" &&
                TextScalar("SELECT remaining_quantity||'|'||status FROM "
                           "execution.reservations WHERE proposal_id=$1",
                           sell.proposal_id) == "0|RELEASED",
            "completion after reopen releases reservation, keeps UNKNOWN");
      reopened.VerifyProjection();
    }
    store.VerifyProjection();
  }
}

void RunIntegration() {
  const FixtureVerifier verifier;
  PostgresExecutionStore store(std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));
  Reset(store);
  const RoutePermission permission = Permission();
  const OrderProposal proposal = Proposal();
  const RiskAuthorization authorization = Authorization(proposal, permission);
  const CommittedOrder committed = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier);
  Check(committed.status == "COMMITTED" && committed.journal_sequence == 1,
        "reservation/order/journal/outbox commit is durable");
  const CommittedOrder exact = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier);
  Check(exact.journal_sequence == committed.journal_sequence,
        "exact commit retry is idempotent");

  ExecutionGateway disabled(store, verifier);
  std::string error;
  const CommittedOrder blocked =
      disabled.Dispatch(committed, proposal, permission, "worker-0", &error);
  Check(blocked.status == "COMMITTED" &&
            error.find("DISABLED") != std::string::npos,
        "no transport means no external order path");

  Check(committed.route_permission_sha256 ==
                nirnay::RoutePermissionDigest(permission) &&
            committed.risk_authorization_sha256 ==
                nirnay::RiskAuthorizationDigest(authorization),
        "committed order persists route and risk authorization digests");

  ScriptedTransport battery_transport(store,
                                      TransportResult::Outcome::kAcknowledged);
  ExecutionGateway battery_gateway(
      store, verifier, &battery_transport, &allow_dispatch);
  auto expect_reject = [&](const CommittedOrder& c,
                           const OrderProposal& pr,
                           const RoutePermission& pe,
                           const char* message) {
    bool rejected = false;
    try {
      (void)battery_gateway.Dispatch(c, pr, pe, "worker-battery", &error);
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected && battery_transport.calls == 0, message);
  };
  {
    RoutePermission m = permission;
    m.account_id = "other-account";
    expect_reject(
        committed, proposal, m, "different account rejected at dispatch");
  }
  {
    RoutePermission m = permission;
    m.broker = "other-broker";
    expect_reject(
        committed, proposal, m, "different broker rejected at dispatch");
  }
  {
    RoutePermission m = permission;
    m.venue = "BSE";
    expect_reject(
        committed, proposal, m, "different exchange rejected at dispatch");
  }
  {
    RoutePermission m = permission;
    m.segment = "NSE_FO";
    expect_reject(
        committed, proposal, m, "different segment rejected at dispatch");
  }
  {
    RoutePermission m = permission;
    m.status = "REVOKED";
    expect_reject(committed,
                  proposal,
                  m,
                  "revoked route permission rejected at dispatch");
  }
  {
    OrderProposal m = proposal;
    m.listing_id = "OTHER-LISTING";
    expect_reject(
        committed, m, permission, "different listing rejected at dispatch");
  }
  {
    OrderProposal m = proposal;
    m.instrument_resolution_proof_sha256 = std::string(64, 'd');
    expect_reject(committed,
                  m,
                  permission,
                  "different instrument resolution rejected at dispatch");
  }
  {
    OrderProposal m = proposal;
    m.instrument_registry_revision = "other-registry";
    expect_reject(committed,
                  m,
                  permission,
                  "different registry revision rejected at dispatch");
  }
  {
    OrderProposal m = proposal;
    m.strategy_artifact_sha256 = std::string(64, 'e');
    expect_reject(committed,
                  m,
                  permission,
                  "different strategy artifact rejected at dispatch");
  }
  {
    OrderProposal m = proposal;
    m.client_order_id = "client-other";
    expect_reject(committed,
                  m,
                  permission,
                  "different proposal client order rejected at dispatch");
  }
  {
    CommittedOrder m = committed;
    m.client_order_id = "client-other";
    expect_reject(m,
                  proposal,
                  permission,
                  "different command client order rejected at dispatch");
  }
  {
    CommittedOrder m = committed;
    m.risk_authorization_sha256 = std::string(64, 'f');
    expect_reject(m,
                  proposal,
                  permission,
                  "different authorization digest rejected at dispatch");
  }
  {
    CommittedOrder m = committed;
    m.route_permission_sha256 = std::string(64, 'f');
    expect_reject(
        m, proposal, permission, "different route digest rejected at dispatch");
  }
  {
    CommittedOrder m = committed;
    m.fencing_epoch += 1;
    expect_reject(
        m, proposal, permission, "stale fencing epoch rejected at dispatch");
  }
  {
    OrderProposal m = proposal;
    m.created_at_utc_ns = NowNs() - 9999 * kSecNs;
    expect_reject(committed,
                  m,
                  permission,
                  "backdated proposal cannot bypass dispatch binding");
  }
  Check(store.QueryCommittedOrder(proposal.proposal_id).has_value() &&
            store.QueryCommittedOrder(proposal.proposal_id)->status ==
                "COMMITTED",
        "rejected substitutions leave committed order untouched");

  ScriptedTransport acknowledged_transport(
      store, TransportResult::Outcome::kAcknowledged);
  ExecutionGateway acknowledged_gateway(
      store, verifier, &acknowledged_transport, &allow_dispatch);
  const CommittedOrder acknowledged = acknowledged_gateway.Dispatch(
      committed, proposal, permission, "worker-1", &error);
  Check(acknowledged.status == "ACKNOWLEDGED" &&
            acknowledged_transport.durable_before_call,
        "dispatching state is durable before the transport call");
  Check(acknowledged_transport.calls == 1,
        "acknowledged command reaches transport exactly once");
  Check(acknowledged.broker_order_id == "broker-offline-contract" &&
            TextScalar("SELECT broker_order_id FROM execution.orders WHERE "
                       "proposal_id=$1",
                       proposal.proposal_id) == "broker-offline-contract",
        "correct acknowledged broker order ID is persisted and returned");
  const auto queried_acknowledged =
      store.QueryCommittedOrder(proposal.proposal_id);
  Check(queried_acknowledged.has_value() &&
            queried_acknowledged->broker_order_id == "broker-offline-contract",
        "query API returns the acknowledged broker order ID");
  const CommittedOrder acknowledged_retry = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier);
  Check(acknowledged_retry.broker_order_id == "broker-offline-contract",
        "exact retry after acknowledgment preserves broker order ID");
  Check(
      acknowledged_transport.seen_client_order_id == proposal.client_order_id &&
          acknowledged_transport.seen_proposal_client_id ==
              proposal.client_order_id &&
          acknowledged_transport.seen_account == permission.account_id &&
          acknowledged_transport.seen_route_sha ==
              committed.route_permission_sha256 &&
          acknowledged_transport.seen_risk_sha ==
              committed.risk_authorization_sha256,
      "transport receives stored committed values, not caller copies");
  bool duplicate_rejected = false;
  try {
    (void)acknowledged_gateway.Dispatch(
        acknowledged, proposal, permission, "worker-1", &error);
  } catch (const std::exception&) {
    duplicate_rejected = true;
  }
  Check(duplicate_rejected && acknowledged_transport.calls == 1,
        "acknowledged command cannot be dispatched twice");

  const OrderProposal ambiguous_proposal = Proposal("2");
  const RiskAuthorization ambiguous_authorization =
      Authorization(ambiguous_proposal, permission, "2");
  const CommittedOrder ambiguous_commit = store.CommitAuthorizedOrder(
      permission, ambiguous_authorization, ambiguous_proposal, verifier);
  ScriptedTransport ambiguous_transport(store,
                                        TransportResult::Outcome::kAmbiguous);
  ExecutionGateway ambiguous_gateway(
      store, verifier, &ambiguous_transport, &allow_dispatch);
  const CommittedOrder unknown = ambiguous_gateway.Dispatch(
      ambiguous_commit, ambiguous_proposal, permission, "worker-2", &error);
  Check(unknown.status == "UNKNOWN" && ambiguous_transport.calls == 1,
        "ambiguous transport outcome becomes UNKNOWN without retry");
  Check(
      unknown.broker_order_id.empty() &&
          unknown.external_correlation_id == "offline-timeout-correlation" &&
          TextScalar("SELECT external_correlation_id FROM execution.orders "
                     "WHERE proposal_id=$1",
                     ambiguous_proposal.proposal_id) ==
              "offline-timeout-correlation" &&
          TextScalar("SELECT payload_json::jsonb->>'external_correlation_id' "
                     "FROM execution.journal_events WHERE aggregate_id=$1 AND "
                     "event_type='DISPATCH_UNKNOWN'",
                     ambiguous_proposal.proposal_id) ==
              "offline-timeout-correlation",
      "UNKNOWN preserves external correlation without a confirmed broker ID");
  const auto queried_unknown =
      store.QueryCommittedOrder(ambiguous_proposal.proposal_id);
  Check(queried_unknown.has_value() &&
            queried_unknown->external_correlation_id ==
                "offline-timeout-correlation" &&
            queried_unknown->broker_order_id.empty(),
        "query API returns UNKNOWN correlation without broker identity");
  const CommittedOrder unknown_retry = store.CommitAuthorizedOrder(
      permission, ambiguous_authorization, ambiguous_proposal, verifier);
  Check(
      unknown_retry.external_correlation_id == "offline-timeout-correlation" &&
          unknown_retry.broker_order_id.empty(),
      "exact retry after UNKNOWN preserves external correlation");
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
        unknown, ambiguous_proposal, permission, "worker-2", &error);
  } catch (const std::exception&) {
    unknown_retry_rejected = true;
  }
  Check(unknown_retry_rejected && ambiguous_transport.calls == 1,
        "unknown command is never blindly resubmitted");
  store.VerifyProjection();
  Check(Scalar("SELECT COUNT(*) FROM execution.journal_events", "") == 6,
        "journal contains exact commit and dispatch event counts");

  {
    const OrderProposal short_proposal = Proposal("short-lived");
    RiskAuthorization short_auth =
        Authorization(short_proposal, permission, "short-lived");
    short_auth.expires_at_utc_ns = NowNs() + 2 * kSecNs;
    const CommittedOrder short_commit = store.CommitAuthorizedOrder(
        permission, short_auth, short_proposal, verifier);
    std::this_thread::sleep_for(std::chrono::seconds(3));
    ScriptedTransport short_transport(store,
                                      TransportResult::Outcome::kAcknowledged);
    ExecutionGateway short_gateway(
        store, verifier, &short_transport, &allow_dispatch);
    bool expired_rejected = false;
    try {
      (void)short_gateway.Dispatch(
          short_commit, short_proposal, permission, "worker-short", &error);
    } catch (const std::exception&) {
      expired_rejected = true;
    }
    Check(expired_rejected && short_transport.calls == 0,
          "expired risk authorization rejected at dispatch");
  }

  {
    const OrderProposal tamper_proposal = Proposal("tamper");
    const CommittedOrder tamper_commit = store.CommitAuthorizedOrder(
        permission,
        Authorization(tamper_proposal, permission, "tamper"),
        tamper_proposal,
        verifier);
    const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
    PGconn* connection = PQconnectdb(dsn);
    const char* values[] = {tamper_proposal.proposal_id.c_str()};
    PGresult* update = PQexecParams(
        connection,
        "UPDATE execution.orders SET permission_json=replace(permission_json,"
        "'offline-account','evil-account') WHERE proposal_id=$1",
        1,
        nullptr,
        values,
        nullptr,
        nullptr,
        0);
    Check(PQresultStatus(update) == PGRES_COMMAND_OK,
          "stored permission tamper fixture applied");
    PQclear(update);
    PQfinish(connection);
    ScriptedTransport tamper_transport(store,
                                       TransportResult::Outcome::kAcknowledged);
    ExecutionGateway tamper_gateway(
        store, verifier, &tamper_transport, &allow_dispatch);
    bool tamper_rejected = false;
    try {
      (void)tamper_gateway.Dispatch(
          tamper_commit, tamper_proposal, permission, "worker-tamper", &error);
    } catch (const std::exception&) {
      tamper_rejected = true;
    }
    Check(tamper_rejected && tamper_transport.calls == 0,
          "tampered stored permission rejected at dispatch");
    ExecuteFixture(
        "UPDATE execution.orders SET permission_json=replace(permission_json,"
        "'evil-account','offline-account') WHERE proposal_id=$1",
        tamper_proposal.proposal_id);
    store.VerifyProjection();
  }

  {
    const OrderProposal race_proposal = Proposal("race");
    const CommittedOrder race_commit = store.CommitAuthorizedOrder(
        permission,
        Authorization(race_proposal, permission, "race"),
        race_proposal,
        verifier);
    std::atomic<int> successes{0};
    std::atomic<int> transport_calls{0};
    auto worker = [&]() {
      try {
        PostgresExecutionStore thread_store(
            std::getenv("NIRNAY_TEST_POSTGRESQL_DSN"));

        struct CountingTransport final : RouteTransport {
          std::atomic<int>* total;
          TransportResult Submit(const CommittedOrder&,
                                 const OrderProposal&,
                                 const RoutePermission&,
                                 std::string*) override {
            total->fetch_add(1);
            TransportResult r;
            r.outcome = TransportResult::Outcome::kAcknowledged;
            r.broker_order_id = "broker-race";
            return r;
          }
        } transport;
        transport.total = &transport_calls;
        ExecutionGateway gateway(
            thread_store, verifier, &transport, &allow_dispatch);
        (void)gateway.Dispatch(
            race_commit, race_proposal, permission, "worker-race", &error);
        successes.fetch_add(1);
      } catch (const std::exception&) {
      }
    };
    std::thread t1(worker);
    std::thread t2(worker);
    t1.join();
    t2.join();
    Check(successes.load() == 1 && transport_calls.load() == 1,
          "concurrent dispatch reaches transport exactly once");
  }

  const OrderProposal invalid = Proposal("expired");
  RoutePermission expired = permission;
  expired.expires_at_utc_ns = NowNs() - 1;
  bool expired_rejected = false;
  try {
    (void)store.CommitAuthorizedOrder(
        expired, Authorization(invalid, expired, "expired"), invalid, verifier);
  } catch (const std::exception&) {
    expired_rejected = true;
  }
  Check(expired_rejected &&
            !store.QueryCommittedOrder(invalid.proposal_id).has_value(),
        "expired route permission cannot commit an order");

  Reset(store);
  const CommittedOrder corruptible = store.CommitAuthorizedOrder(
      permission, authorization, proposal, verifier);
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

}

int main() {
  try {
    RunDispatchInterlockOffline();
    const OrderProposal proposal = Proposal("unit");
    nirnay::ValidateOrderProposal(proposal, NowNs());
    Check(true, "valid proposal passes offline validation");
    OrderProposal invalid = proposal;
    invalid.quantity = 0;
    bool rejected = false;
    try {
      nirnay::ValidateOrderProposal(invalid, NowNs());
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected, "invalid proposal is rejected before persistence");
    OrderProposal nul_proposal = proposal;
    nul_proposal.proposal_id = std::string("bad\0proposal", 12);
    rejected = false;
    try {
      nirnay::ValidateOrderProposal(nul_proposal, NowNs());
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected, "embedded-NUL proposal identity is rejected");
    OrderProposal unproven = proposal;
    unproven.instrument_resolution_proof_sha256.clear();
    rejected = false;
    try {
      nirnay::ValidateOrderProposal(unproven, NowNs());
    } catch (const std::exception&) {
      rejected = true;
    }
    Check(rejected, "proposal without instrument resolution proof rejected");
    const RoutePermission unit_permission = Permission();
    Check(nirnay::RiskAuthorizationDigest(
              Authorization(proposal, unit_permission, "unit")) !=
              nirnay::RoutePermissionDigest(unit_permission),
          "risk authorization digest is distinct from route digest");
    nirnay::JournalEventEnvelope vector;
    vector.sequence = 7;
    vector.aggregate_id = "aggregate-A";
    vector.aggregate_version = 3;
    vector.event_type = "ORDER_COMMITTED";
    vector.payload_json = "{\"a\":1}";
    vector.previous_hash = std::string(64, '0');
    vector.recorded_at_utc_ns = 1800000000000000000LL;
    const std::string v1_id =
        nirnay::JournalEventIdV1(vector.aggregate_id,
                                 vector.event_type,
                                 vector.payload_json,
                                 vector.recorded_at_utc_ns);
    vector.event_id = v1_id;
    Check(v1_id == "c5ff2112df1193e9c1a1cb370a166ca7a8e45a3eb392b360d87754ad162"
                   "0a533" &&
              nirnay::JournalRecordHashV1(vector) ==
                  "a1939ff3e28ff54a054c901ab669ca79927b8850da6b3658afc28cafee1c"
                  "a38a",
          "historical V1 known-answer hash preserves exact legacy bytes");
    vector.event_id = nirnay::JournalEventIdV2(vector.aggregate_id,
                                               vector.event_type,
                                               vector.payload_json,
                                               vector.recorded_at_utc_ns);
    Check(vector.event_id ==
                  "acd0647c099cad6f930fd1a37d0c8a5b15d8de1aeefaf6eca9cf5cded4ad"
                  "7632" &&
              nirnay::JournalRecordHashV2(vector) ==
                  "f1481f6dea980b9b991940c282a38007313c8bbb100bcdef6079713f3b90"
                  "b2ed",
          "V2 domain separator and independent reference hash vector match");
    Check(nirnay::JournalEnvelopeBytesV2(vector).size() == 261 &&
              nirnay::JournalEnvelopeBytesV2(vector) ==
                  nirnay::JournalEnvelopeBytesV2(vector),
          "V2 envelope serialization is deterministic and preserves large "
          "integers");
    quant::Json::Object first{{"a", quant::Json::Integer(1)},
                              {"b", quant::Json::Integer(2)}};
    quant::Json::Object second{{"b", quant::Json::Integer(2)},
                               {"a", quant::Json::Integer(1)}};
    Check(quant::Json::ObjectValue(first).Dump() ==
              quant::Json::ObjectValue(second).Dump(),
          "canonical JSON is independent of equivalent object insertion order");
    const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
    const char* reset = std::getenv("NIRNAY_TEST_POSTGRESQL_ALLOW_RESET");
    if (dsn == nullptr || reset == nullptr || std::string(reset) != "1") {
      std::cout << "POSTGRESQL_INTEGRATION: NOT_OBSERVED (dedicated DSN/reset "
                   "not configured)\n";
      return 77;
    }
    RunIntegration();
    RunCrossRecordIntegration();
    RunCompletionIntegration();
    RunExternalIdentifierReadIntegration();
    RunReservationRaceIntegration();
    RunDispatchExpiryContentionIntegration();
    RunDispatchLeaseOverflowIntegration();
    RunProjectionCorruptionIntegration();
    RunMigrationIntegrityIntegration();
    RunSchemaBoundaryIntegration();
    RunConcurrentVerificationIntegration();
    RunJournalCorruptionIntegration();
    RunJournalMigrationIntegration();
    RunJournalConcurrencyIntegration();
    RunJournalRetryIntegration();
    RunJournalVersionTransitionIntegration();
    RunJournalAppendAdmissionIntegration();
    RunTransactionFinalizationIntegration();
    RunRetryCleanupFailureIntegration();
    RunPhaseZeroIntegration();
    RunApiEvidenceClosureIntegration();
    RunMalformedOutcomeIntegration();
    RunEvidenceIntegrityIntegration();
    RunFinancialLifecycleIntegration();
    RunAdversarialAcceptanceIntegration();
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: integration exception: " << error.what() << "\n";
  }
  std::cout << "execution_checks=" << checks << " failures=" << failures
            << "\n";
  return failures == 0 ? 0 : 1;
}
