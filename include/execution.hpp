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

class ExecutionClock;

struct OrderProposal {
  std::string proposal_id;
  std::string client_order_id;
  std::string strategy_artifact_sha256;
  std::string canonical_instrument_id;
  std::string listing_id;
  std::string contract_revision;
  std::string instrument_registry_revision;
  std::string instrument_resolution_proof_sha256;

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

  SignedArtifact signed_artifact;
};

struct CommittedOrder {
  std::string proposal_id;
  std::string client_order_id;

  std::string command_sha256;
  std::string route_permission_sha256;
  std::string risk_authorization_sha256;
  std::string status;
  uint64_t journal_sequence = 0;
  uint64_t fencing_epoch = 0;
  uint64_t dispatch_attempts = 0;

  std::string broker_order_id;
  std::string external_correlation_id;

  std::string dispatch_attempt_id;
  std::string recovery_token;
  int64_t lease_expires_at_utc_ns = 0;
  int64_t filled_quantity = 0;

  std::string average_fill_price_paise;

  std::string execution_status = "UNFILLED";
};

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

struct BrokerExecutionEvidence {
  std::string broker;
  std::string execution_id;
  std::string proposal_id;
  std::string raw_evidence_json;
};

struct VerifiedBrokerExecution {
  accounting::BrokerFill fill;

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

  virtual CommittedOrder RecoverAbandonedDispatch(
      const std::string& proposal_id, const std::string& worker_id) = 0;

  virtual CommittedOrder ExpireUndispatchedOrder(
      const std::string& proposal_id) = 0;
  virtual ExecutionIngestResult IngestBrokerExecution(
      const BrokerExecutionEvidence& evidence,
      const BrokerExecutionVerifier& verifier) = 0;
  virtual void VerifyProjection() = 0;
};

enum class ExecutionSchemaMode { kMigrate, kVerifyOnly };

class PostgresExecutionStore final : public ExecutionStore {
 public:
  explicit PostgresExecutionStore(
      const std::string& connection_string,
      const std::string& application_name = "nirnay-execution",
      int64_t dispatch_lease_duration_ns = 30000000000LL,
      ExecutionClock* execution_clock = nullptr,
      int64_t max_clock_skew_ns = 5000000000LL,
      ExecutionSchemaMode schema_mode = ExecutionSchemaMode::kMigrate);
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
  RouteTransport* transport_;
  const DispatchAuthorizationPolicy* policy_;
};

std::string OrderProposalDigest(const OrderProposal& proposal);
std::string RoutePermissionDigest(const RoutePermission& permission);
std::string RiskAuthorizationDigest(const RiskAuthorization& authorization);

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

void ValidateOrderProposal(const OrderProposal& proposal, int64_t now_utc_ns);

}

#endif
