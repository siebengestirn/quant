#include "admission.hpp"
#include "trust_root.hpp"

#include <libpq-fe.h>

#include <cstdlib>
#include <fstream>
#include <iostream>
#include <memory>
#include <stdexcept>

namespace {

using nirnay::ArtifactType;
using nirnay::OrderProposal;
using nirnay::RiskAuthorization;
using nirnay::RoutePermission;
using nirnay::SignedArtifact;
using quant::Json;
using quant::ResolutionProof;

int checks = 0;
int failures = 0;
int postgres_checks = 0;

void Check(bool condition, const char* message, bool postgres = false) {
  ++checks;
  if (postgres)
    ++postgres_checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

std::string Text(const Json& object, const char* key) {
  const auto& fields = object.object();
  const auto found = fields.find(key);
  return found == fields.end() ? "" : found->second.as_string();
}

int64_t Integer(const Json& object, const char* key) {
  const auto& fields = object.object();
  const auto found = fields.find(key);
  int64_t result = 0;
  if (found == fields.end() || !found->second.as_integer(&result))
    throw std::runtime_error(std::string("missing integer: ") + key);
  return result;
}

uint64_t UInteger(const Json& object, const char* key) {
  const int64_t result = Integer(object, key);
  if (result < 0)
    throw std::runtime_error("negative unsigned integer");
  return static_cast<uint64_t>(result);
}

Json Load(const std::string& path) {
  std::ifstream input(path);
  Json document;
  std::string error;
  if (!Json::Parse(std::string(std::istreambuf_iterator<char>(input),
                               std::istreambuf_iterator<char>()),
                   &document,
                   &error))
    throw std::runtime_error("cannot parse " + path + ": " + error);
  return document;
}

std::string BytesFromHex(const std::string& value) {
  if (value.size() % 2 != 0)
    throw std::runtime_error("invalid hex byte count");
  std::string out;
  out.reserve(value.size() / 2);
  for (size_t i = 0; i < value.size(); i += 2)
    out.push_back(
        static_cast<char>(std::stoi(value.substr(i, 2), nullptr, 16)));
  return out;
}

const Json& Vector(const Json& document, const std::string& name) {
  for (const auto& candidate : document.object().at("vectors").array())
    if (Text(candidate, "name") == name)
      return candidate;
  throw std::runtime_error("missing signed vector: " + name);
}

SignedArtifact Artifact(const Json& document, const std::string& name) {
  const Json& value = *Vector(document, name).Find("artifact");
  SignedArtifact artifact;
  const std::string type = Text(value, "artifact_type");
  if (type == "ROUTE_PERMISSION")
    artifact.type = ArtifactType::kRoutePermission;
  else if (type == "INSTRUMENT_REGISTRY_RELEASE")
    artifact.type = ArtifactType::kInstrumentRegistryRelease;
  else if (type == "RISK_AUTHORIZATION")
    artifact.type = ArtifactType::kRiskAuthorization;
  else
    throw std::runtime_error("admission test vector has wrong type");
  artifact.schema_version = UInteger(value, "schema_version");
  artifact.issuer = Text(value, "issuer");
  artifact.key_id = Text(value, "key_id");
  artifact.audience = Text(value, "audience");
  artifact.issued_at_ns = Integer(value, "issued_at_ns");
  artifact.not_before_ns = Integer(value, "not_before_ns");
  artifact.expires_at_ns = Integer(value, "expires_at_ns");
  artifact.nonce = BytesFromHex(Text(value, "nonce_hex"));
  artifact.policy_revision = Text(value, "policy_revision");
  artifact.revocation_epoch = UInteger(value, "revocation_epoch");
  artifact.payload = value.Find("payload")->object();
  artifact.signature_hex = Text(value, "signature_hex");
  return artifact;
}

nirnay::ArtifactVerificationContext Context(
    const nirnay::TrustedSnapshot& snapshot,
    const Json& vector,
    ArtifactType type) {
  const Json& source = *vector.Find("context");
  return nirnay::TrustVerificationContext(
      snapshot,
      type,
      Text(source, "expected_issuer"),
      Text(source, "expected_audience"),
      Text(source, "expected_policy_revision"),
      Integer(source, "now_utc_ns"),
      UInteger(source, "max_validity_ns"),
      Text(source, "expected_payload_sha256"));
}

std::unique_ptr<nirnay::SignedOrderAdmissionVerifier> Admission(
    const Json& vectors, const nirnay::TrustedSnapshot& snapshot) {
  auto risk_context = Context(snapshot,
                              Vector(vectors, "valid_risk_authorization"),
                              ArtifactType::kRiskAuthorization);
  // Production order-specific risk payloads are verified by signature and
  // semantic recomputation, not pinned to one test order's payload hash.
  risk_context.expected_payload_sha256.clear();
  return std::make_unique<nirnay::SignedOrderAdmissionVerifier>(
      Artifact(vectors, "valid_route_permission"),
      Context(snapshot,
              Vector(vectors, "valid_route_permission"),
              ArtifactType::kRoutePermission),
      Artifact(vectors, "valid_registry_release"),
      Context(snapshot,
              Vector(vectors, "valid_registry_release"),
              ArtifactType::kInstrumentRegistryRelease),
      risk_context);
}

OrderProposal Proposal(const ResolutionProof& proof,
                       const std::string& suffix,
                       int64_t expires_at) {
  OrderProposal proposal;
  proposal.proposal_id = "signed-admission-" + suffix;
  proposal.client_order_id = ("signed-" + suffix).substr(0, 20);
  proposal.strategy_artifact_sha256 = std::string(64, 'a');
  proposal.canonical_instrument_id = proof.canonical_instrument_id;
  proposal.listing_id = proof.listing_id;
  proposal.contract_revision = quant::kInstrumentContractVersion;
  proposal.instrument_registry_revision = proof.registry_revision_digest;
  proposal.instrument_resolution_proof_sha256 =
      proof.identity_resolution_digest;
  proposal.instrument_resolution_proof = proof;
  proposal.provider_instrument_id = proof.provider_instrument_id;
  proposal.market_date = proof.market_date;
  proposal.side = "BUY";
  proposal.order_type = "LIMIT";
  proposal.product = "D";
  proposal.time_in_force = "DAY";
  proposal.quantity = 1;
  proposal.limit_price_paise = 10000;
  proposal.max_notional_paise = 10000;
  proposal.created_at_utc_ns = proof.known_at_utc_ns;
  proposal.expires_at_utc_ns = expires_at;
  return proposal;
}

RiskAuthorization Authorization(const Json& vectors,
                                const OrderProposal& proposal,
                                const RoutePermission& permission,
                                const std::string& suffix,
                                const std::string& variant = "") {
  (void)proposal;
  (void)permission;
  std::string vector_name = "valid_risk_authorization";
  if (suffix == "stored-2")
    vector_name = "valid_risk_authorization_second";
  if (suffix == "stored-3" || suffix == "legacy-3")
    vector_name = "replayed_nonce_risk_authorization";
  if (variant == "stale")
    vector_name = "stale_snapshot_risk_authorization";
  if (variant == "missing")
    vector_name = "missing_census_risk_authorization";
  RiskAuthorization authorization;
  authorization.signed_artifact = Artifact(vectors, vector_name);
  const Json& payload =
      *Vector(vectors, vector_name).Find("artifact")->Find("payload");
  authorization.authorization_id = Text(payload, "authorization_id");
  authorization.proposal_sha256 = Text(payload, "proposal_sha256");
  authorization.route_permission_sha256 =
      Text(payload, "route_permission_sha256");
  authorization.risk_policy_version = Text(payload, "risk_policy_version");
  authorization.account_snapshot_version =
      Text(*payload.Find("account_snapshot"), "snapshot_version");
  authorization.market_data_watermark = Text(payload, "market_data_watermark");
  authorization.expires_at_utc_ns =
      Integer(payload, "authorization_expires_at_utc_ns");
  authorization.reservation_cash_paise =
      Integer(payload, "reservation_cash_paise");
  authorization.reservation_sell_quantity =
      Integer(payload, "reservation_sell_quantity");
  return authorization;
}

class LegacyVerifier final : public nirnay::RouteAuthorizationVerifier {
 public:
  bool Verify(const RoutePermission&, int64_t, std::string*) const override {
    return true;
  }
};

void Reset(nirnay::PostgresExecutionStore& store) {
  (void)store;
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  PGconn* connection = PQconnectdb(dsn);
  if (connection == nullptr || PQstatus(connection) != CONNECTION_OK)
    throw std::runtime_error("admission test database connection failed");
  PGresult* result = PQexec(
      connection,
      "TRUNCATE execution.journal_events,execution.aggregate_heads,"
      "execution.account_snapshots,execution.risk_authorization_consumptions,"
      "execution.broker_execution_evidence,execution.accounting_postings,"
      "execution.execution_ids,execution.accounting_entries,execution."
      "reservations,"
      "execution.outbox,execution.orders RESTART IDENTITY CASCADE");
  if (PQresultStatus(result) != PGRES_COMMAND_OK) {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("admission test reset failed");
  }
  PQclear(result);
  result = PQexec(connection,
                  "UPDATE execution.journal_heads SET last_sequence=0,"
                  "last_record_hash=repeat('0',64),last_hash_version=1,"
                  "updated_at_utc_ns=0 WHERE stream_id='execution'");
  if (PQresultStatus(result) != PGRES_COMMAND_OK) {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("admission journal reset failed");
  }
  PQclear(result);
  PQfinish(connection);
}

void ExpireLease(const std::string& proposal_id) {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  PGconn* connection = PQconnectdb(dsn);
  if (connection == nullptr || PQstatus(connection) != CONNECTION_OK)
    throw std::runtime_error("lease-test database connection failed");
  const char* values[] = {proposal_id.c_str()};
  PGresult* result =
      PQexecParams(connection,
                   "UPDATE execution.outbox SET "
                   "lease_expires_at_utc_ns=1,heartbeat_at_utc_ns=1 "
                   "WHERE proposal_id=$1 AND status='DISPATCHING'",
                   1,
                   nullptr,
                   values,
                   nullptr,
                   nullptr,
                   0);
  if (PQresultStatus(result) != PGRES_COMMAND_OK ||
      std::string(PQcmdTuples(result)) != "1") {
    PQclear(result);
    PQfinish(connection);
    throw std::runtime_error("lease-test expiry fixture failed");
  }
  PQclear(result);
  PQfinish(connection);
}

void PostgresChecks(const Json& vectors,
                    const nirnay::TrustedSnapshot& snapshot,
                    const nirnay::TrustedSnapshot& revoked,
                    const RoutePermission& permission,
                    const ResolutionProof& proof) {
  const char* dsn = std::getenv("NIRNAY_TEST_POSTGRESQL_DSN");
  const char* allow = std::getenv("NIRNAY_TEST_POSTGRESQL_ALLOW_RESET");
  if (dsn == nullptr || *dsn == '\0' || allow == nullptr ||
      std::string(allow) != "1") {
    std::cout << "admission_postgresql=NOT_OBSERVED\n";
    return;
  }
  nirnay::PostgresExecutionStore store(dsn, "nirnay-admission-test");
  Reset(store);
  const int64_t expires = permission.expires_at_utc_ns;
  const auto first = Proposal(proof, "stored-1", expires);
  const auto second = Proposal(proof, "stored-2", expires);
  const auto verifier = Admission(vectors, snapshot);
  const auto first_committed = store.CommitAuthorizedOrder(
      permission,
      Authorization(vectors, first, permission, "stored-1"),
      first,
      *verifier);
  Check(
      first_committed.status == "COMMITTED" &&
          first_committed.command_sha256 == nirnay::OrderProposalDigest(first),
      "signed route registry and command V2 commit succeeds",
      true);
  const auto exact = store.CommitAuthorizedOrder(
      permission,
      Authorization(vectors, first, permission, "stored-1"),
      first,
      *verifier);
  Check(exact.journal_sequence == first_committed.journal_sequence &&
            exact.risk_authorization_sha256 ==
                first_committed.risk_authorization_sha256,
        "exact signed retry reuses the original atomic consumption",
        true);
  const auto second_committed = store.CommitAuthorizedOrder(
      permission,
      Authorization(vectors, second, permission, "stored-2"),
      second,
      *verifier);
  Check(second_committed.status == "COMMITTED",
        "second signed order commits for revocation-at-dispatch test",
        true);
  const auto replayed = Proposal(proof, "stored-3", expires);
  bool stale_rejected = false;
  try {
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(vectors, replayed, permission, "stored-3", "stale"),
        replayed,
        *verifier);
  } catch (const std::exception&) {
    stale_rejected = true;
  }
  Check(stale_rejected &&
            !store.QueryCommittedOrder(replayed.proposal_id).has_value(),
        "stale signed account snapshot cannot commit after a newer state",
        true);
  bool missing_rejected = false;
  try {
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(vectors, replayed, permission, "stored-3", "missing"),
        replayed,
        *verifier);
  } catch (const std::exception&) {
    missing_rejected = true;
  }
  Check(missing_rejected &&
            !store.QueryCommittedOrder(replayed.proposal_id).has_value(),
        "signed census omitting an active database order rolls back",
        true);
  bool replay_rejected = false;
  try {
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(vectors, replayed, permission, "stored-3"),
        replayed,
        *verifier);
  } catch (const std::exception&) {
    replay_rejected = true;
  }
  Check(replay_rejected &&
            !store.QueryCommittedOrder(replayed.proposal_id).has_value(),
        "different order with a consumed risk nonce rolls back completely",
        true);
  const auto prepared = store.BeginDispatch(
      first_committed, first, permission, *verifier, "signed-worker-1");
  Check(
      prepared.proposal.instrument_resolution_proof
                  .identity_resolution_digest ==
              proof.identity_resolution_digest &&
          prepared.proposal.provider_instrument_id ==
              proof.provider_instrument_id &&
          prepared.proposal.market_date == proof.market_date,
      "locked PostgreSQL row reconstructs complete signed resolution evidence",
      true);
  Check(prepared.command.status == "DISPATCHING" &&
            prepared.proposal.instrument_resolution_proof
                    .registry_revision_digest == proof.registry_revision_digest,
        "stored proof is rebound at dispatch without caller evidence",
        true);
  Check(!prepared.command.dispatch_attempt_id.empty() &&
            !prepared.command.recovery_token.empty() &&
            prepared.command.lease_expires_at_utc_ns > 0,
        "dispatch attempt has owner-only recovery material and a lease",
        true);
  auto wrong_token = prepared.command;
  wrong_token.recovery_token = "recovery-" + std::string(64, '0');
  nirnay::TransportResult ambiguous;
  ambiguous.outcome = nirnay::TransportResult::Outcome::kAmbiguous;
  ambiguous.reason_code = "recovery_test";
  ambiguous.raw_evidence_json = "{\"fixture\":\"recovery\"}";
  bool wrong_token_rejected = false;
  try {
    (void)store.CompleteDispatch(wrong_token, ambiguous);
  } catch (const std::exception&) {
    wrong_token_rejected = true;
  }
  Check(wrong_token_rejected,
        "wrong recovery token cannot complete an attempt",
        true);
  bool wrong_worker_rejected = false;
  try {
    (void)store.HeartbeatDispatch(prepared.command, "wrong-worker");
  } catch (const std::exception&) {
    wrong_worker_rejected = true;
  }
  Check(wrong_worker_rejected, "wrong worker cannot heartbeat the lease", true);
  const auto renewed =
      store.HeartbeatDispatch(prepared.command, "signed-worker-1");
  Check(renewed.lease_expires_at_utc_ns >
            prepared.command.lease_expires_at_utc_ns,
        "valid owner heartbeat renews the same attempt lease",
        true);
  bool early_recovery_rejected = false;
  try {
    (void)store.RecoverAbandonedDispatch(first.proposal_id, "recovery-worker");
  } catch (const std::exception&) {
    early_recovery_rejected = true;
  }
  Check(early_recovery_rejected,
        "unexpired dispatch cannot be recovered as abandoned",
        true);
  ExpireLease(first.proposal_id);
  const auto recovered =
      store.RecoverAbandonedDispatch(first.proposal_id, "recovery-worker");
  Check(recovered.status == "UNKNOWN" && recovered.dispatch_attempts == 1 &&
            recovered.recovery_token.empty(),
        "expired lease becomes UNKNOWN without blind resubmission",
        true);
  bool repeat_recovery_rejected = false;
  try {
    (void)store.RecoverAbandonedDispatch(first.proposal_id,
                                         "recovery-worker-2");
  } catch (const std::exception&) {
    repeat_recovery_rejected = true;
  }
  Check(repeat_recovery_rejected,
        "UNKNOWN order cannot be recovered as another attempt",
        true);
  bool stale_completion_rejected = false;
  try {
    (void)store.CompleteDispatch(renewed, ambiguous);
  } catch (const std::exception&) {
    stale_completion_rejected = true;
  }
  Check(stale_completion_rejected,
        "original worker remains fenced after abandoned recovery",
        true);
  const auto unknown_projection = store.QueryCommittedOrder(first.proposal_id);
  Check(
      unknown_projection.has_value() && unknown_projection->status == "UNKNOWN",
      "recovered UNKNOWN state and retained reservation are queryable",
      true);
  auto revoked_verifier = Admission(vectors, revoked);
  bool revoked_rejected = false;
  try {
    (void)store.BeginDispatch(second_committed,
                              second,
                              permission,
                              *revoked_verifier,
                              "signed-worker-2");
  } catch (const std::exception&) {
    revoked_rejected = true;
  }
  Check(revoked_rejected,
        "revocation between commit and dispatch fails closed",
        true);
  const auto after_revocation = store.QueryCommittedOrder(second.proposal_id);
  Check(after_revocation.has_value() &&
            after_revocation->status == "COMMITTED" &&
            after_revocation->dispatch_attempts == 0,
        "revoked dispatch leaves committed order untouched and unsent",
        true);
  store.VerifyProjection();
  Check(true,
        "journal and reservations verify after signed admission transitions",
        true);

  const auto legacy_proposal = Proposal(proof, "legacy-3", expires);
  const LegacyVerifier legacy;
  bool legacy_rejected = false;
  try {
    (void)store.CommitAuthorizedOrder(
        permission,
        Authorization(vectors, legacy_proposal, permission, "legacy-3"),
        legacy_proposal,
        legacy);
  } catch (const std::exception&) {
    legacy_rejected = true;
  }
  Check(legacy_rejected &&
            !store.QueryCommittedOrder(legacy_proposal.proposal_id).has_value(),
        "legacy route-only verifier cannot create any stored order",
        true);
}

}  // namespace

int main() {
  try {
    const Json vectors =
        Load("tests/fixtures/signed-artifacts/vectors-v1.json");
    const auto snapshot = nirnay::ReadTrustedSnapshot(
        Load("tests/fixtures/trust-root/snapshot-v5.json"), std::nullopt);
    const auto revoked = nirnay::ReadTrustedSnapshot(
        Load("tests/fixtures/trust-root/snapshot-v7-revoked.json"),
        snapshot.epoch);
    const auto route_artifact = Artifact(vectors, "valid_route_permission");
    const auto route_context =
        Context(snapshot,
                Vector(vectors, "valid_route_permission"),
                ArtifactType::kRoutePermission);
    RoutePermission permission;
    std::string error;
    Check(nirnay::ReadSignedRoutePermission(route_artifact,
                                            route_context,
                                            route_context.now_utc_ns,
                                            &permission,
                                            &error),
          "signed route decodes for composed admission");
    nirnay::AuthenticatedInstrumentRegistry registry;
    Check(nirnay::AuthenticatedInstrumentRegistry::VerifyRelease(
              Artifact(vectors, "valid_registry_release"),
              Context(snapshot,
                      Vector(vectors, "valid_registry_release"),
                      ArtifactType::kInstrumentRegistryRelease),
              &registry,
              &error),
          "signed registry verifies for composed admission");
    ResolutionProof proof;
    Check(registry.Resolve("upstox",
                           "TEST_KEY",
                           "2026-06-01",
                           1700000002000000000LL,
                           &proof,
                           &error),
          "authenticated registry resolves composed proof");
    const auto verifier = Admission(vectors, snapshot);
    const auto proposal =
        Proposal(proof, "stored-1", permission.expires_at_utc_ns);
    const auto authorization =
        Authorization(vectors, proposal, permission, "stored-1");
    Check(verifier->VerifyAdmission(permission,
                                    authorization,
                                    proposal,
                                    route_context.now_utc_ns,
                                    &error),
          "composed signed route registry risk and proof admission verifies");
    auto changed = proposal;
    changed.strategy_artifact_sha256 = std::string(64, 'b');
    Check(!verifier->VerifyAdmission(permission,
                                     authorization,
                                     changed,
                                     route_context.now_utc_ns,
                                     &error),
          "composed admission rejects strategy substitution");
    changed = proposal;
    changed.instrument_resolution_proof.identity_definition_digest =
        std::string(64, '0');
    Check(!verifier->VerifyAdmission(permission,
                                     authorization,
                                     changed,
                                     route_context.now_utc_ns,
                                     &error),
          "composed admission rejects full-proof substitution");
    bool epoch_rejected = false;
    try {
      auto bad_registry_context =
          Context(snapshot,
                  Vector(vectors, "valid_registry_release"),
                  ArtifactType::kInstrumentRegistryRelease);
      bad_registry_context.current_revocation_epoch = 6;
      nirnay::SignedOrderAdmissionVerifier invalid(
          route_artifact,
          route_context,
          Artifact(vectors, "valid_registry_release"),
          bad_registry_context,
          Context(snapshot,
                  Vector(vectors, "valid_risk_authorization"),
                  ArtifactType::kRiskAuthorization));
      (void)invalid;
    } catch (const std::invalid_argument&) {
      epoch_rejected = true;
    }
    Check(epoch_rejected, "route and registry trust epochs cannot disagree");
    Check(nirnay::OrderProposalDigest(proposal) !=
              nirnay::OrderProposalDigest(changed),
          "command V2 digest binds every full-proof field");

    // The signed vector's working order has quantity 1 and cash 10000. Model a
    // two-unit order after its first fill: those values are the remaining hold,
    // not the original full-order reservation.
    auto partial_proposal = proposal;
    partial_proposal.quantity = 2;
    partial_proposal.max_notional_paise = 20000;
    nirnay::ActiveAdmissionOrder active;
    active.proposal = partial_proposal;
    active.status = "ACKNOWLEDGED";
    active.filled_quantity = 1;
    active.remaining_cash_paise = 10000;
    active.remaining_sell_quantity = 0;
    nirnay::AccountAdmissionState account_state;
    account_state.now_utc_ns = route_context.now_utc_ns;
    account_state.active_orders = {active};
    const auto second =
        Proposal(proof, "stored-2", permission.expires_at_utc_ns);
    const auto second_authorization =
        Authorization(vectors, second, permission, "stored-2");
    nirnay::AccountSnapshotUpdate snapshot_update;
    Check(verifier->AuthorizeAccountSnapshot(account_state,
                                             permission,
                                             second_authorization,
                                             second,
                                             &snapshot_update,
                                             &error),
          "partial BUY admission binds remaining quantity and remaining cash");
    account_state.active_orders[0].remaining_cash_paise = 20000;
    Check(!verifier->AuthorizeAccountSnapshot(account_state,
                                              permission,
                                              second_authorization,
                                              second,
                                              &snapshot_update,
                                              &error),
          "partial BUY cannot reuse its original full cash reservation");
    account_state.active_orders[0].remaining_cash_paise = 10000;
    account_state.active_orders[0].remaining_sell_quantity = 1;
    Check(!verifier->AuthorizeAccountSnapshot(account_state,
                                              permission,
                                              second_authorization,
                                              second,
                                              &snapshot_update,
                                              &error),
          "BUY active census cannot invent a quantity reservation");
    PostgresChecks(vectors, snapshot, revoked, permission, proof);
  } catch (const std::exception& error) {
    ++failures;
    std::cout << "FAIL: admission test exception: " << error.what() << "\n";
  }
  std::cout << "admission_checks=" << checks << " failures=" << failures
            << " postgresql_checks=" << postgres_checks << "\n";
  return failures == 0 ? 0 : 1;
}
