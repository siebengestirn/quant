#ifndef NIRNAY_EXECUTION_HPP_
#define NIRNAY_EXECUTION_HPP_

#include "accounting.hpp"
#include "quant/instrument_identity.hpp"
#include "signed_artifacts.hpp"

#include <cstdint>
#include <memory>
#include <optional>
#include <set>
#include <string>
#include <vector>

namespace nirnay {

struct OrderProposal {
  std::string proposal_id;
  std::string client_order_id;
  std::string strategy_artifact_sha256;
  std::string canonical_instrument_id;
  std::string listing_id;
  std::string contract_revision;
  std::string instrument_registry_revision;
  std::string instrument_resolution_proof_sha256;
  // Full deterministic evidence is bound into command V2 and persisted so
  // commit/dispatch can re-authenticate after restart without caller evidence.
  quant::ResolutionProof instrument_resolution_proof;
  std::string provider_instrument_id;
  std::string market_date;
  std::string side;
  std::string order_type;
  std::string product;
  std::string time_in_force;
  std::string currency = "INR";
  int64_t quantity = 0;
  int64_t limit_price_paise = 0;
  int64_t max_notional_paise = 0;
  int64_t created_at_utc_ns = 0;
  int64_t expires_at_utc_ns = 0;
};

struct RoutePermission {
  std::string legal_entity;
  std::string account_id;
  std::string broker;
  std::string venue;
  std::string segment;
  std::string product;
  std::string algorithm_id;
  std::string data_rights_id;
  std::string approval_id;
  std::string approval_bundle_sha256;
  std::string trusted_root_revision;
  std::string status;
  std::vector<std::string> approvers;
  std::set<std::string> instrument_scope;
  std::set<std::string> order_types;
  std::set<std::string> time_in_force;
  int64_t max_notional_paise = 0;
  int64_t valid_from_utc_ns = 0;
  int64_t expires_at_utc_ns = 0;
  uint64_t fencing_epoch = 0;
};

// This remains an order-bound risk decision record, not a production risk
// verifier. Signed issuer/account-state verification is a separate release
// blocker and is not established by this execution-admission contract.
struct RiskAuthorization {
  std::string authorization_id;
  std::string proposal_sha256;
  std::string route_permission_sha256;
  std::string risk_policy_version;
  std::string account_snapshot_version;
  std::string market_data_watermark;
  int64_t expires_at_utc_ns = 0;
  int64_t reservation_cash_paise = -1;
  int64_t reservation_sell_quantity = -1;
  // Complete signed evidence is persisted and rebound on every admission.
  SignedArtifact signed_artifact;
};

struct CommittedOrder {
  std::string proposal_id;
  std::string client_order_id;
  // command_sha256 is the exact canonical OrderProposal digest.
  std::string command_sha256;
  std::string route_permission_sha256;
  std::string risk_authorization_sha256;
  std::string status;
  uint64_t journal_sequence = 0;
  uint64_t fencing_epoch = 0;
  uint64_t dispatch_attempts = 0;
  // Confirmed only for ACKNOWLEDGED orders. External correlation is retained
  // separately and never implies that an ambiguous order was accepted.
  std::string broker_order_id;
  std::string external_correlation_id;
  // Present only in a PreparedDispatch command returned to the attempt owner.
  // recovery_token is never persisted or journaled; only its SHA-256 is stored.
  std::string dispatch_attempt_id;
  std::string recovery_token;
  int64_t lease_expires_at_utc_ns = 0;
  int64_t filled_quantity = 0;
  // Exact rational total gross paise / filled quantity; never rounded.
  std::string average_fill_price_paise;
  // Execution progress is deliberately independent of transport status. A fill
  // must not erase UNKNOWN dispatch ambiguity or authorize another submission.
  std::string execution_status = "UNFILLED";
};

// Every value in this bundle is reconstructed from the locked PostgreSQL order
// row. Callers must not replace it with their original proposal or permission.
struct PreparedDispatch {
  CommittedOrder command;
  OrderProposal proposal;
  RoutePermission permission;
  RiskAuthorization authorization;
};

struct RouteAuthorizationVerifier {
  virtual ~RouteAuthorizationVerifier() = default;
  virtual bool Verify(const RoutePermission& permission,
                      int64_t now_utc_ns,
                      std::string* error) const = 0;
};

struct ActiveAdmissionOrder {
  OrderProposal proposal;
  std::string status;
  int64_t filled_quantity = 0;
  int64_t remaining_cash_paise = 0;
  int64_t remaining_sell_quantity = 0;
};

struct AccountAdmissionState {
  bool has_snapshot = false;
  std::string latest_snapshot_version;
  std::string latest_snapshot_sha256;
  int64_t latest_captured_at_utc_ns = 0;
  int64_t now_utc_ns = 0;
  std::vector<ActiveAdmissionOrder> active_orders;
};

struct AccountSnapshotUpdate {
  std::string snapshot_version;
  std::string snapshot_sha256;
  int64_t captured_at_utc_ns = 0;
};

// PostgreSQL admission requires this extended interface. The legacy Verify
// method alone is deliberately insufficient for commit or dispatch.
class OrderAdmissionVerifier : public RouteAuthorizationVerifier {
 public:
  virtual bool VerifyAdmission(const RoutePermission& permission,
                               const RiskAuthorization& authorization,
                               const OrderProposal& proposal,
                               int64_t now_utc_ns,
                               std::string* error) const = 0;
  virtual bool AuthorizeAccountSnapshot(const AccountAdmissionState& state,
                                        const RoutePermission& permission,
                                        const RiskAuthorization& authorization,
                                        const OrderProposal& proposal,
                                        AccountSnapshotUpdate* update,
                                        std::string* error) const = 0;
};

// The ingestion boundary accepts broker evidence, never a caller-asserted fill.
// Routing fields are untrusted hints used to find the stored order. The
// verifier must authenticate the exact evidence bytes and derive the canonical
// fill.
struct BrokerExecutionEvidence {
  std::string broker;
  std::string execution_id;
  std::string proposal_id;
  std::string raw_evidence_json;
};

struct VerifiedBrokerExecution {
  accounting::BrokerFill fill;
  // Stable identifier for the verification contract, not a caller-selected key.
  std::string verifier_id;
};

class BrokerExecutionVerifier {
 public:
  virtual ~BrokerExecutionVerifier() = default;
  virtual bool Verify(const BrokerExecutionEvidence& evidence,
                      const OrderProposal& proposal,
                      const RoutePermission& permission,
                      VerifiedBrokerExecution* verified,
                      std::string* error) const = 0;
};

struct ExecutionIngestResult {
  accounting::IngestStatus status = accounting::IngestStatus::kInvalid;
  accounting::AccountingEntry entry;
  CommittedOrder order;
};

struct TransportResult {
  enum class Outcome { kAcknowledged, kRejected, kAmbiguous };
  Outcome outcome = Outcome::kAmbiguous;
  std::string broker_order_id;
  std::string external_correlation_id;
  std::string reason_code;
  std::string raw_evidence_json;
  // Optional diagnostic forwarded to the single persistence sanitizer. It is
  // never copied into the journal as unrestricted free-form text.
  std::string transport_diagnostic;
};

class RouteTransport {
 public:
  virtual ~RouteTransport() = default;
  virtual TransportResult Submit(const CommittedOrder& command,
                                 const OrderProposal& proposal,
                                 const RoutePermission& permission,
                                 std::string* error) = 0;
};

class DispatchAuthorizationPolicy {
 public:
  virtual ~DispatchAuthorizationPolicy() = default;
  // Read-only process policy. It must not mutate financial state or call a
  // transport; the gateway invokes it before any dispatch transition.
  virtual bool AuthorizeDispatch(const RoutePermission& permission,
                                 std::string* error) const = 0;
};

class ConfigDispatchAuthorizationPolicy final
    : public DispatchAuthorizationPolicy {
 public:
  ConfigDispatchAuthorizationPolicy(quant::Config config,
                                    quant::ComplianceGateState gate);
  bool AuthorizeDispatch(const RoutePermission& permission,
                         std::string* error) const override;

 private:
  quant::Config config_;
  quant::ComplianceGateState gate_;
};

class ExecutionStore {
 public:
  virtual ~ExecutionStore() = default;
  virtual CommittedOrder CommitAuthorizedOrder(
      const RoutePermission& permission,
      const RiskAuthorization& authorization,
      const OrderProposal& proposal,
      const RouteAuthorizationVerifier& verifier) = 0;
  virtual std::optional<CommittedOrder> QueryCommittedOrder(
      const std::string& proposal_id) = 0;
  virtual PreparedDispatch BeginDispatch(
      const CommittedOrder& command,
      const OrderProposal& proposal,
      const RoutePermission& permission,
      const RouteAuthorizationVerifier& verifier,
      const std::string& worker_id) = 0;
  virtual CommittedOrder CompleteDispatch(const CommittedOrder& command,
                                          const TransportResult& result) = 0;
  virtual CommittedOrder HeartbeatDispatch(const CommittedOrder& command,
                                           const std::string& worker_id) = 0;
  // Lease expiry can only transition an abandoned attempt to UNKNOWN for
  // broker reconciliation. It never starts another transport submission.
  virtual CommittedOrder RecoverAbandonedDispatch(
      const std::string& proposal_id, const std::string& worker_id) = 0;
  // Expiry is terminal only for an order that never reached a transport.
  virtual CommittedOrder ExpireUndispatchedOrder(
      const std::string& proposal_id) = 0;
  virtual ExecutionIngestResult IngestBrokerExecution(
      const BrokerExecutionEvidence& evidence,
      const BrokerExecutionVerifier& verifier) = 0;
  virtual void VerifyProjection() = 0;
};

// One instance owns one PostgreSQL connection and serializes its operations.
// Independent workers require independent stores for connection safety; all
// journal-writing transactions also serialize on the global journal-head lock,
// so independent stores are not a throughput-scaling claim or connection pool.
class PostgresExecutionStore final : public ExecutionStore {
 public:
  explicit PostgresExecutionStore(
      std::string connection_string,
      std::string application_name = "nirnay-execution",
      int64_t dispatch_lease_duration_ns = 30000000000LL);
  ~PostgresExecutionStore() override;
  CommittedOrder CommitAuthorizedOrder(
      const RoutePermission& permission,
      const RiskAuthorization& authorization,
      const OrderProposal& proposal,
      const RouteAuthorizationVerifier& verifier) override;
  std::optional<CommittedOrder> QueryCommittedOrder(
      const std::string& proposal_id) override;
  PreparedDispatch BeginDispatch(const CommittedOrder& command,
                                 const OrderProposal& proposal,
                                 const RoutePermission& permission,
                                 const RouteAuthorizationVerifier& verifier,
                                 const std::string& worker_id) override;
  CommittedOrder CompleteDispatch(const CommittedOrder& command,
                                  const TransportResult& result) override;
  CommittedOrder HeartbeatDispatch(const CommittedOrder& command,
                                   const std::string& worker_id) override;
  CommittedOrder RecoverAbandonedDispatch(
      const std::string& proposal_id, const std::string& worker_id) override;
  CommittedOrder ExpireUndispatchedOrder(
      const std::string& proposal_id) override;
  ExecutionIngestResult IngestBrokerExecution(
      const BrokerExecutionEvidence& evidence,
      const BrokerExecutionVerifier& verifier) override;
  void VerifyProjection() override;

 private:
  struct Impl;
  std::unique_ptr<Impl> impl_;
};

class ExecutionGateway {
 public:
  ExecutionGateway(ExecutionStore& store,
                   const RouteAuthorizationVerifier& verifier,
                   RouteTransport* transport = nullptr,
                   const DispatchAuthorizationPolicy* policy = nullptr);
  CommittedOrder Dispatch(const CommittedOrder& command,
                          const OrderProposal& proposal,
                          const RoutePermission& permission,
                          const std::string& worker_id,
                          std::string* error);

 private:
  ExecutionStore& store_;
  const RouteAuthorizationVerifier& verifier_;
  RouteTransport* transport_;  // No production transport exists by default.
  const DispatchAuthorizationPolicy* policy_;  // Default deny.
};

std::string OrderProposalDigest(const OrderProposal& proposal);
std::string RoutePermissionDigest(const RoutePermission& permission);
std::string RiskAuthorizationDigest(const RiskAuthorization& authorization);

// Independent journal hashing contract. V1 deliberately preserves historical
// serialization; V2 uses length-prefixed fields and big-endian integers.
struct JournalEventEnvelope {
  uint64_t sequence = 0;
  std::string event_id;
  std::string aggregate_id;
  uint64_t aggregate_version = 0;
  std::string event_type;
  std::string payload_json;
  std::string previous_hash;
  int64_t recorded_at_utc_ns = 0;
};
std::string JournalEventIdV1(const std::string& aggregate_id,
                             const std::string& event_type,
                             const std::string& payload_json,
                             int64_t recorded_at_utc_ns);
std::string JournalEventIdV2(const std::string& aggregate_id,
                             const std::string& event_type,
                             const std::string& payload_json,
                             int64_t recorded_at_utc_ns);
std::string JournalEnvelopeBytesV2(const JournalEventEnvelope& envelope);
std::string JournalRecordHashV1(const JournalEventEnvelope& envelope);
std::string JournalRecordHashV2(const JournalEventEnvelope& envelope);

// Offline validation helper. Stored execution operations obtain their own time
// internally; callers cannot supply authorization time to those operations.
void ValidateOrderProposal(const OrderProposal& proposal, int64_t now_utc_ns);

}  // namespace nirnay

#endif  // NIRNAY_EXECUTION_HPP_
