#ifndef NIRNAY_EXECUTION_HPP_
#define NIRNAY_EXECUTION_HPP_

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
};

struct CommittedOrder {
  std::string proposal_id;
  std::string client_order_id;
  std::string command_sha256;
  std::string status;
  uint64_t journal_sequence = 0;
  uint64_t fencing_epoch = 0;
  uint64_t dispatch_attempts = 0;
};

struct RouteAuthorizationVerifier {
  virtual ~RouteAuthorizationVerifier() = default;
  virtual bool Verify(const RoutePermission& permission,
                      int64_t now_utc_ns,
                      std::string* error) const = 0;
};

struct TransportResult {
  enum class Outcome { kAcknowledged, kRejected, kAmbiguous };
  Outcome outcome = Outcome::kAmbiguous;
  std::string broker_order_id;
  std::string reason_code;
  std::string raw_evidence_json;
};

class RouteTransport {
 public:
  virtual ~RouteTransport() = default;
  virtual TransportResult Submit(const CommittedOrder& command,
                                 const OrderProposal& proposal,
                                 const RoutePermission& permission,
                                 std::string* error) = 0;
};

class ExecutionStore {
 public:
  virtual ~ExecutionStore() = default;
  virtual CommittedOrder CommitAuthorizedOrder(
      const RoutePermission& permission,
      const RiskAuthorization& authorization,
      const OrderProposal& proposal,
      const RouteAuthorizationVerifier& verifier,
      int64_t now_utc_ns) = 0;
  virtual std::optional<CommittedOrder> QueryCommittedOrder(
      const std::string& proposal_id) = 0;
  virtual CommittedOrder BeginDispatch(
      const CommittedOrder& command,
      const OrderProposal& proposal,
      const RoutePermission& permission,
      const RouteAuthorizationVerifier& verifier,
      const std::string& worker_id,
      int64_t now_utc_ns) = 0;
  virtual CommittedOrder CompleteDispatch(const CommittedOrder& command,
                                          const TransportResult& result,
                                          int64_t now_utc_ns) = 0;
  virtual void VerifyProjection() = 0;
};

class PostgresExecutionStore final : public ExecutionStore {
 public:
  explicit PostgresExecutionStore(std::string connection_string);
  ~PostgresExecutionStore() override;
  CommittedOrder CommitAuthorizedOrder(
      const RoutePermission& permission,
      const RiskAuthorization& authorization,
      const OrderProposal& proposal,
      const RouteAuthorizationVerifier& verifier,
      int64_t now_utc_ns) override;
  std::optional<CommittedOrder> QueryCommittedOrder(
      const std::string& proposal_id) override;
  CommittedOrder BeginDispatch(const CommittedOrder& command,
                               const OrderProposal& proposal,
                               const RoutePermission& permission,
                               const RouteAuthorizationVerifier& verifier,
                               const std::string& worker_id,
                               int64_t now_utc_ns) override;
  CommittedOrder CompleteDispatch(const CommittedOrder& command,
                                  const TransportResult& result,
                                  int64_t now_utc_ns) override;
  void VerifyProjection() override;

 private:
  struct Impl;
  std::unique_ptr<Impl> impl_;
};

class ExecutionGateway {
 public:
  ExecutionGateway(ExecutionStore& store,
                   const RouteAuthorizationVerifier& verifier,
                   RouteTransport* transport = nullptr);
  CommittedOrder Dispatch(const CommittedOrder& command,
                          const OrderProposal& proposal,
                          const RoutePermission& permission,
                          const std::string& worker_id,
                          int64_t now_utc_ns,
                          std::string* error);

 private:
  ExecutionStore& store_;
  const RouteAuthorizationVerifier& verifier_;
  RouteTransport* transport_;  // No production transport exists by default.
};

std::string OrderProposalDigest(const OrderProposal& proposal);
std::string RoutePermissionDigest(const RoutePermission& permission);
void ValidateOrderProposal(const OrderProposal& proposal, int64_t now_utc_ns);

}  // namespace nirnay

#endif  // NIRNAY_EXECUTION_HPP_
