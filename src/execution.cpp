#include "execution.hpp"
#include "execution_clock.hpp"

#include "financial_lifecycle.hpp"
#include "quant.hpp"

#include <libpq-fe.h>
#include <openssl/rand.h>

#include <algorithm>
#include <charconv>
#include <chrono>
#include <cctype>
#include <limits>
#include <map>
#include <thread>
#include <mutex>
#include <random>
#include <stdexcept>
#include <utility>

namespace nirnay {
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

template <typename Store, typename Operation>
auto WithTransactionRetry(Store& store, Operation&& operation)
    -> decltype(operation()) {
  thread_local std::mt19937_64 jitter_source(std::random_device{}());
  std::uniform_int_distribution<int> jitter_us(0, 16);
  for (int attempt = 0; attempt < 8; ++attempt) {
    store.EnsureUsable();
    try {
      return operation();
    } catch (const ExecutionError& error) {
      if (!error.Retryable() || attempt == 7)
        throw;

      store.EnsureUsable();
      const auto backoff = std::chrono::milliseconds(1 << attempt) +
                           std::chrono::microseconds(jitter_us(jitter_source));
      std::this_thread::sleep_for(backoff);
    }
  }
  Fail("transaction retry control failure");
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
      {"instrument_registry_revision",
       Json::String(proposal.instrument_registry_revision)},
      {"instrument_resolution_proof_sha256",
       Json::String(proposal.instrument_resolution_proof_sha256)},
      {"instrument_resolution_proof",
       Json::ObjectValue(
           quant::ResolutionProofJson(proposal.instrument_resolution_proof))},
      {"provider_instrument_id", Json::String(proposal.provider_instrument_id)},
      {"market_date", Json::String(proposal.market_date)},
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
  approvers.reserve(permission.approvers.size());
  for (const auto& value : permission.approvers)
    approvers.push_back(Json::String(value));
  std::vector<Json> instruments;
  instruments.reserve(permission.instrument_scope.size());
  for (const auto& value : permission.instrument_scope)
    instruments.push_back(Json::String(value));
  std::vector<Json> order_types;
  order_types.reserve(permission.order_types.size());
  for (const auto& value : permission.order_types)
    order_types.push_back(Json::String(value));
  std::vector<Json> validity;
  validity.reserve(permission.time_in_force.size());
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
      {"reservation_cash_paise",
       Json::Integer(authorization.reservation_cash_paise)},
      {"reservation_sell_quantity",
       Json::Integer(authorization.reservation_sell_quantity)},
      {"signed_artifact",
       Json::ObjectValue(SignedArtifactJson(authorization.signed_artifact))},
  };
}

int64_t NowUtcNs() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

std::string RandomHex(size_t byte_count) {
  std::vector<unsigned char> bytes(byte_count);
  if (RAND_bytes(bytes.data(), static_cast<int>(bytes.size())) != 1)
    Fail("cryptographically secure attempt-token generation failed");
  static constexpr char kHex[] = "0123456789abcdef";
  std::string result;
  result.reserve(byte_count * 2);
  for (const unsigned char value : bytes) {
    result.push_back(kHex[(value >> 4) & 0xf]);
    result.push_back(kHex[value & 0xf]);
  }
  return result;
}

void AppendU64Be(uint64_t value, std::string* out) {
  for (int shift = 56; shift >= 0; shift -= 8)
    out->push_back(static_cast<char>((value >> shift) & 0xff));
}

void AppendField(const std::string& value, std::string* out) {
  AppendU64Be(value.size(), out);
  out->append(value);
}

std::string JournalDomain(const std::string& name) {
  return name + std::string(1, '\0');
}

std::string JStr(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  return value == nullptr ? "" : value->as_string();
}

int64_t JInt(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  int64_t out = 0;
  if (value == nullptr || !value->as_integer(&out))
    Fail("stored execution JSON integer is malformed");
  return out;
}

uint64_t JUInt(const Json& object, const char* key) {
  const Json* value = object.Find(key);
  uint64_t out = 0;
  if (value == nullptr || !value->as_uinteger(&out))
    Fail("stored execution JSON unsigned integer is malformed");
  return out;
}

std::vector<std::string> JStrArray(const Json& object, const char* key) {
  std::vector<std::string> out;
  const Json* value = object.Find(key);
  if (value == nullptr)
    return out;
  for (const auto& item : value->array())
    out.push_back(item.as_string());
  return out;
}

Json ParseStoredJson(const std::string& text, const char* what) {
  Json parsed;
  std::string error;
  if (!Json::Parse(text, &parsed, &error) ||
      parsed.type() != Json::Type::kObject)
    Fail(std::string("stored ") + what + " JSON is malformed");
  return parsed;
}

void RequireExactKeys(const Json& object,
                      const std::set<std::string>& expected,
                      const char* what) {
  if (object.type() != Json::Type::kObject ||
      object.object().size() != expected.size())
    Fail(std::string(what) + " is incomplete or has extras");
  for (const auto& [key, value] : object.object()) {
    (void)value;
    if (!expected.contains(key))
      Fail(std::string(what) + " has an unknown field");
  }
}

void ValidateFillAgainstOrder(const accounting::BrokerFill& fill,
                              const OrderProposal& proposal,
                              const RoutePermission& permission) {
  if (fill.broker != permission.broker ||
      fill.proposal_id != proposal.proposal_id ||
      fill.legal_entity != permission.legal_entity ||
      fill.account_id != permission.account_id ||
      fill.canonical_instrument_id != proposal.canonical_instrument_id ||
      accounting::SideName(fill.side) != proposal.side ||
      fill.occurred_at_utc_ns < proposal.created_at_utc_ns ||
      (proposal.order_type == "LIMIT" &&
       ((fill.side == accounting::BrokerFill::Side::kBuy &&
         fill.price_paise > proposal.limit_price_paise) ||
        (fill.side == accounting::BrokerFill::Side::kSell &&
         fill.price_paise < proposal.limit_price_paise)))) {
    Fail("broker fill does not match the stored order or route");
  }
}

OrderProposal ProposalFromJson(const Json& o) {
  OrderProposal p;
  p.proposal_id = JStr(o, "proposal_id");
  p.client_order_id = JStr(o, "client_order_id");
  p.strategy_artifact_sha256 = JStr(o, "strategy_artifact_sha256");
  p.canonical_instrument_id = JStr(o, "canonical_instrument_id");
  p.listing_id = JStr(o, "listing_id");
  p.contract_revision = JStr(o, "contract_revision");
  p.instrument_registry_revision = JStr(o, "instrument_registry_revision");
  p.instrument_resolution_proof_sha256 =
      JStr(o, "instrument_resolution_proof_sha256");
  const Json* proof = o.Find("instrument_resolution_proof");
  std::string proof_error;
  if (proof == nullptr ||
      !quant::ParseResolutionProof(
          *proof, &p.instrument_resolution_proof, &proof_error))
    Fail("stored instrument resolution proof is invalid: " + proof_error);
  p.provider_instrument_id = JStr(o, "provider_instrument_id");
  p.market_date = JStr(o, "market_date");
  p.side = JStr(o, "side");
  p.order_type = JStr(o, "order_type");
  p.product = JStr(o, "product");
  p.time_in_force = JStr(o, "time_in_force");
  p.currency = JStr(o, "currency");
  p.quantity = JInt(o, "quantity");
  p.limit_price_paise = JInt(o, "limit_price_paise");
  p.max_notional_paise = JInt(o, "max_notional_paise");
  p.created_at_utc_ns = JInt(o, "created_at_utc_ns");
  p.expires_at_utc_ns = JInt(o, "expires_at_utc_ns");
  return p;
}

RoutePermission PermissionFromJson(const Json& o) {
  RoutePermission p;
  p.legal_entity = JStr(o, "legal_entity");
  p.account_id = JStr(o, "account_id");
  p.broker = JStr(o, "broker");
  p.venue = JStr(o, "venue");
  p.segment = JStr(o, "segment");
  p.product = JStr(o, "product");
  p.algorithm_id = JStr(o, "algorithm_id");
  p.data_rights_id = JStr(o, "data_rights_id");
  p.approval_id = JStr(o, "approval_id");
  p.approval_bundle_sha256 = JStr(o, "approval_bundle_sha256");
  p.trusted_root_revision = JStr(o, "trusted_root_revision");
  p.status = JStr(o, "status");
  for (const auto& v : JStrArray(o, "approvers"))
    p.approvers.push_back(v);
  for (const auto& v : JStrArray(o, "instrument_scope"))
    p.instrument_scope.insert(v);
  for (const auto& v : JStrArray(o, "order_types"))
    p.order_types.insert(v);
  for (const auto& v : JStrArray(o, "time_in_force"))
    p.time_in_force.insert(v);
  p.max_notional_paise = JInt(o, "max_notional_paise");
  p.valid_from_utc_ns = JInt(o, "valid_from_utc_ns");
  p.expires_at_utc_ns = JInt(o, "expires_at_utc_ns");
  p.fencing_epoch = JUInt(o, "fencing_epoch");
  return p;
}

RiskAuthorization AuthorizationFromJson(const Json& o) {
  RiskAuthorization a;
  a.authorization_id = JStr(o, "authorization_id");
  a.proposal_sha256 = JStr(o, "proposal_sha256");
  a.route_permission_sha256 = JStr(o, "route_permission_sha256");
  a.risk_policy_version = JStr(o, "risk_policy_version");
  a.account_snapshot_version = JStr(o, "account_snapshot_version");
  a.market_data_watermark = JStr(o, "market_data_watermark");
  a.expires_at_utc_ns = JInt(o, "expires_at_utc_ns");
  a.reservation_cash_paise = JInt(o, "reservation_cash_paise");
  a.reservation_sell_quantity = JInt(o, "reservation_sell_quantity");
  const Json* artifact = o.Find("signed_artifact");
  std::string artifact_error;
  if (artifact == nullptr ||
      !ParseSignedArtifact(*artifact, &a.signed_artifact, &artifact_error))
    Fail("stored signed risk artifact is invalid: " + artifact_error);
  return a;
}

bool LowerHex(const std::string& value, size_t size) {
  return value.size() == size &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
         });
}

bool LowerHex64(const std::string& value) {
  return LowerHex(value, 64);
}

bool ValidIdentifier(const std::string& value, size_t maximum_size) {
  if (value.empty() || value.size() > maximum_size)
    return false;
  return std::all_of(value.begin(), value.end(), [](unsigned char c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') ||
           (c >= 'A' && c <= 'Z') || c == '-' || c == '_' || c == '.' ||
           c == ':' || c == '/';
  });
}

bool ValidExternalIdentifier(const std::string& value) {
  return ValidIdentifier(value, 128);
}

bool ValidReasonCode(const std::string& value) {
  static const std::set<std::string> allowed = {"typed_contract_outcome",
                                                "timeout_after_possible_send",
                                                "transport_error",
                                                "transport_exception",
                                                "transport_exception_unknown",
                                                "provider_rejected",
                                                "broker_rejected",
                                                "broker_unavailable",
                                                "invalid_response",
                                                "provider_unclassified"};
  return allowed.contains(value);
}

void NormalizeTransportOutcome(TransportResult* result) {
  bool invalid = false;
  switch (result->outcome) {
    case TransportResult::Outcome::kAcknowledged:
      invalid = !ValidExternalIdentifier(result->broker_order_id);
      break;
    case TransportResult::Outcome::kRejected:
    case TransportResult::Outcome::kAmbiguous:
      invalid = !result->broker_order_id.empty();
      break;
    default:
      invalid = true;
      break;
  }
  if (invalid) {
    result->outcome = TransportResult::Outcome::kAmbiguous;
    result->reason_code = "invalid_response";
    result->broker_order_id.clear();
  }
}

void SanitizeTransportEvidence(TransportResult* result) {
  NormalizeTransportOutcome(result);
  Json supplied;
  std::string parse_error;
  bool accepted = result->raw_evidence_json.size() <= 4096;
  if (!result->raw_evidence_json.empty()) {
    accepted =
        accepted &&
        Json::Parse(result->raw_evidence_json, &supplied, &parse_error) &&
        supplied.type() == Json::Type::kObject;
  }
  if (!accepted && result->outcome != TransportResult::Outcome::kAmbiguous) {
    result->outcome = TransportResult::Outcome::kAmbiguous;
    result->reason_code = "invalid_response";
    result->broker_order_id.clear();
  }
  std::string_view diagnostic = result->transport_diagnostic;
  std::string diagnostic_from_evidence;
  if (accepted && diagnostic.empty()) {
    const Json* existing = supplied.Find("transport_error");
    if (existing != nullptr && existing->type() == Json::Type::kString) {
      diagnostic_from_evidence = existing->as_string();
      diagnostic = diagnostic_from_evidence;
    }
  }
  const std::string_view bounded_diagnostic = diagnostic.substr(0, 4096);
  std::string provider_reason;
  std::string provider_reason_digest;
  bool provider_reason_truncated = false;
  if (!ValidReasonCode(result->reason_code)) {
    if (!result->reason_code.empty()) {
      if (ValidIdentifier(result->reason_code, 64)) {
        provider_reason = result->reason_code;
      } else {
        provider_reason = "";
        provider_reason_digest =
            quant::Sha256Hex(result->reason_code.substr(0, 4096));
        provider_reason_truncated = result->reason_code.size() > 4096;
      }
    }
    result->reason_code = "provider_unclassified";
  } else if (accepted) {
    const Json* existing = supplied.Find("provider_reason_code");
    if (existing != nullptr && existing->type() == Json::Type::kString &&
        ValidIdentifier(existing->as_string(), 64))
      provider_reason = existing->as_string();
  }
  Json::Object evidence;
  std::vector<std::string> warnings;
  if (!accepted && !result->raw_evidence_json.empty())
    warnings.push_back("raw_evidence_discarded");
  if (accepted) {
    for (const auto& [key, value] : supplied.object()) {
      if (key == "broker_order_id" || key == "external_correlation_id") {
        if (value.type() != Json::Type::kString ||
            (key == "broker_order_id" &&
             value.as_string() != result->broker_order_id) ||
            (key == "external_correlation_id" &&
             value.as_string() != result->external_correlation_id))
          warnings.push_back("identifier_conflict_discarded");
        else
          warnings.push_back("identifier_fields_normalized");
        continue;
      }
      if (key == "provider_message") {
        if (value.type() == Json::Type::kString) {
          evidence["provider_message_sha256"] =
              Json::String(quant::Sha256Hex(value.as_string().substr(0, 4096)));
          warnings.push_back("free_form_message_hashed");
        } else {
          warnings.push_back("provider_message_discarded");
        }
        continue;
      }
      if (key == "provider" || key == "request_id" || key == "provider_code") {
        if (value.type() == Json::Type::kString &&
            ValidIdentifier(value.as_string(),
                            key == "provider_code" ? 64 : 128))
          evidence[key] = value;
        else
          warnings.push_back("provider_field_discarded");
        continue;
      }
      if (key == "transport_error_sha256" || key == "provider_message_sha256" ||
          key == "provider_reason_sha256" || key == "evidence_sha256") {
        if (value.type() == Json::Type::kString &&
            LowerHex64(value.as_string()))
          evidence["provider_asserted_" + key] = value;
        else
          warnings.push_back("provider_digest_discarded");
        continue;
      }
      if (key == "diagnostic_truncated" || key == "provider_reason_truncated") {
        if (value.type() == Json::Type::kBool)
          evidence[key] = value;
        else
          warnings.push_back("truncation_metadata_discarded");
        continue;
      }
      if (key == "http_status" && value.is_exact_integer()) {
        evidence[key] = value;
        continue;
      }
      if (key == "retryable" && value.type() == Json::Type::kBool) {
        evidence[key] = value;
        continue;
      }
      if (key != "transport_error" && key != "provider_reason_code" &&
          key != "evidence_status")
        warnings.push_back("unsupported_field_discarded");
    }
  }

  if (!result->raw_evidence_json.empty())
    evidence["evidence_sha256"] = Json::String(
        quant::Sha256Hex(result->raw_evidence_json.substr(0, 4096)));
  if (!bounded_diagnostic.empty()) {
    evidence["transport_error_sha256"] =
        Json::String(quant::Sha256Hex(bounded_diagnostic));
    evidence["diagnostic_original_size"] = Json::UInteger(diagnostic.size());
    if (diagnostic.size() > bounded_diagnostic.size())
      evidence["diagnostic_truncated"] = Json::Bool(true);
  }
  if (!provider_reason.empty())
    evidence["provider_reason_code"] = Json::String(provider_reason);
  if (!provider_reason_digest.empty()) {
    evidence["provider_reason_sha256"] = Json::String(provider_reason_digest);
    if (provider_reason_truncated)
      evidence["provider_reason_truncated"] = Json::Bool(true);
  }
  if (!warnings.empty()) {
    std::string status;
    for (const auto& warning : warnings) {
      if (!status.empty())
        status += ";";
      status += warning;
    }
    evidence["evidence_status"] = Json::String(status);
  }
  if (Text(evidence).size() > 4096) {
    Json::Object compact;
    if (!bounded_diagnostic.empty())
      compact["transport_error_sha256"] =
          Json::String(quant::Sha256Hex(bounded_diagnostic));
    compact["evidence_status"] = Json::String("evidence_compactified");
    evidence = std::move(compact);
  }
  result->raw_evidence_json = Text(evidence);
  result->transport_diagnostic.clear();
  if (!ValidExternalIdentifier(result->external_correlation_id))
    result->external_correlation_id.clear();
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
    if (!ValidIdentifier(*value, 256))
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
  for (const auto& value : permission.approvers)
    if (!ValidIdentifier(value, 256))
      Fail("route approver identity is invalid");
  for (const auto& value : permission.instrument_scope)
    if (!ValidIdentifier(value, 256))
      Fail("route instrument scope is invalid");
  if (!permission.instrument_scope.contains(proposal.canonical_instrument_id) ||
      !permission.order_types.contains(proposal.order_type) ||
      !permission.time_in_force.contains(proposal.time_in_force) ||
      permission.product != proposal.product ||
      permission.max_notional_paise < proposal.max_notional_paise)
    Fail("order proposal is outside route permission");
}

void ValidateAuthorization(const RiskAuthorization& authorization,
                           const OrderProposal& proposal,
                           const RoutePermission& permission,
                           int64_t now_utc_ns) {
  if (!ValidIdentifier(authorization.authorization_id, 128) ||
      !ValidIdentifier(authorization.risk_policy_version, 256) ||
      !ValidIdentifier(authorization.account_snapshot_version, 256) ||
      !ValidIdentifier(authorization.market_data_watermark, 256) ||
      authorization.expires_at_utc_ns <= now_utc_ns ||
      authorization.signed_artifact.type != ArtifactType::kRiskAuthorization ||
      authorization.signed_artifact.schema_version != 1 ||
      authorization.signed_artifact.nonce.size() != 16 ||
      !LowerHex(authorization.signed_artifact.signature_hex, 128) ||
      authorization.signed_artifact.policy_revision !=
          authorization.risk_policy_version ||
      authorization.signed_artifact.expires_at_ns <
          authorization.expires_at_utc_ns ||
      (proposal.side == "BUY" &&
       (authorization.reservation_cash_paise != proposal.max_notional_paise ||
        authorization.reservation_sell_quantity != 0)) ||
      (proposal.side == "SELL" &&
       (authorization.reservation_cash_paise != 0 ||
        authorization.reservation_sell_quantity != proposal.quantity)) ||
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

CommittedOrder ReadOrder(PGresult* result, int row = 0) {
  CommittedOrder order;
  order.proposal_id = Column(result, row, 0);
  order.client_order_id = Column(result, row, 1);
  order.command_sha256 = Column(result, row, 2);
  order.status = Column(result, row, 3);
  order.journal_sequence = U64(result, row, 4);
  order.fencing_epoch = U64(result, row, 5);
  order.dispatch_attempts = U64(result, row, 6);
  order.route_permission_sha256 = Column(result, row, 7);
  order.risk_authorization_sha256 = Column(result, row, 8);
  if (PQnfields(result) > 9)
    order.broker_order_id = Column(result, row, 9);
  if (PQnfields(result) > 10)
    order.external_correlation_id = Column(result, row, 10);
  return order;
}

constexpr const char* kOrderColumns =
    "proposal_id,client_order_id,command_sha256,status,journal_sequence,"
    "fencing_epoch,dispatch_attempts,route_permission_sha256,"
    "risk_authorization_sha256";

}

std::string OrderProposalDigest(const OrderProposal& proposal) {
  return quant::Sha256Hex(std::string("NIRNAY-ORDER-PROPOSAL-V2") +
                          std::string(1, '\0') + Text(ProposalJson(proposal)));
}

std::string RoutePermissionDigest(const RoutePermission& permission) {
  return quant::Sha256Hex("NIRNAY-ROUTE-PERMISSION-V1" +
                          Text(PermissionJson(permission)));
}

std::string RiskAuthorizationDigest(const RiskAuthorization& authorization) {
  return quant::Sha256Hex(std::string("NIRNAY-RISK-AUTHORIZATION-V2") +
                          std::string(1, '\0') +
                          Text(AuthorizationJson(authorization)));
}

std::string JournalEventIdV1(const std::string& aggregate_id,
                             const std::string& event_type,
                             const std::string& payload_json,
                             int64_t recorded_at_utc_ns) {
  return quant::Sha256Hex(aggregate_id + "|" + event_type + "|" + payload_json +
                          "|" + std::to_string(recorded_at_utc_ns));
}

std::string JournalEventIdV2(const std::string& aggregate_id,
                             const std::string& event_type,
                             const std::string& payload_json,
                             int64_t recorded_at_utc_ns) {
  std::string encoded = JournalDomain("NIRNAY-EXECUTION-EVENT-ID-V2");
  AppendField(aggregate_id, &encoded);
  AppendField(event_type, &encoded);
  AppendField(payload_json, &encoded);
  AppendU64Be(static_cast<uint64_t>(recorded_at_utc_ns), &encoded);
  return quant::Sha256Hex(encoded);
}

std::string JournalEnvelopeBytesV2(const JournalEventEnvelope& envelope) {
  std::string encoded = JournalDomain("NIRNAY-EXECUTION-JOURNAL-V2");
  AppendU64Be(2, &encoded);
  AppendU64Be(envelope.sequence, &encoded);
  AppendField(envelope.event_id, &encoded);
  AppendField(envelope.aggregate_id, &encoded);
  AppendU64Be(envelope.aggregate_version, &encoded);
  AppendField(envelope.event_type, &encoded);
  AppendField(envelope.payload_json, &encoded);
  AppendField(envelope.previous_hash, &encoded);
  AppendU64Be(static_cast<uint64_t>(envelope.recorded_at_utc_ns), &encoded);
  return encoded;
}

std::string JournalRecordHashV1(const JournalEventEnvelope& envelope) {
  return quant::Sha256Hex("NIRNAY-EXECUTION-JOURNAL-V1" +
                          envelope.previous_hash + envelope.event_id +
                          envelope.payload_json);
}

std::string JournalRecordHashV2(const JournalEventEnvelope& envelope) {
  return quant::Sha256Hex(JournalEnvelopeBytesV2(envelope));
}

void ValidateProposalIdentity(const OrderProposal& proposal) {
  if (!ValidIdentifier(proposal.proposal_id, 128) ||
      !ValidIdentifier(proposal.client_order_id, 20) ||
      !LowerHex64(proposal.strategy_artifact_sha256) ||
      !ValidIdentifier(proposal.canonical_instrument_id, 256) ||
      !ValidIdentifier(proposal.listing_id, 256) ||
      !ValidIdentifier(proposal.contract_revision, 256) ||
      !ValidIdentifier(proposal.instrument_registry_revision, 256) ||
      !LowerHex64(proposal.instrument_resolution_proof_sha256) ||
      !ValidIdentifier(proposal.provider_instrument_id, 256) ||
      !ValidIdentifier(proposal.market_date, 10) ||
      proposal.instrument_resolution_proof.canonical_instrument_id !=
          proposal.canonical_instrument_id ||
      proposal.instrument_resolution_proof.listing_id != proposal.listing_id ||
      proposal.instrument_resolution_proof.registry_revision_digest !=
          proposal.instrument_registry_revision ||
      proposal.instrument_resolution_proof.identity_resolution_digest !=
          proposal.instrument_resolution_proof_sha256 ||
      proposal.instrument_resolution_proof.provider_instrument_id !=
          proposal.provider_instrument_id ||
      proposal.instrument_resolution_proof.market_date !=
          proposal.market_date ||
      proposal.instrument_resolution_proof.resolution_status != "RESOLVED" ||
      proposal.instrument_resolution_proof.known_at_utc_ns <= 0 ||
      proposal.currency != "INR" ||
      (proposal.side != "BUY" && proposal.side != "SELL") ||
      (proposal.order_type != "MARKET" && proposal.order_type != "LIMIT") ||
      (proposal.product != "D" && proposal.product != "I") ||
      (proposal.time_in_force != "DAY" && proposal.time_in_force != "IOC") ||
      proposal.quantity <= 0 || proposal.max_notional_paise <= 0)
    Fail("order proposal identity or contract is invalid");
  if (proposal.order_type == "MARKET" && proposal.limit_price_paise != 0)
    Fail("market order cannot carry a limit price");
  if (proposal.order_type == "LIMIT" && proposal.limit_price_paise <= 0)
    Fail("limit order requires positive minor-unit price");
}

void ValidateOrderProposal(const OrderProposal& proposal, int64_t now_utc_ns) {
  ValidateProposalIdentity(proposal);
  if (proposal.created_at_utc_ns <= 0 ||
      proposal.created_at_utc_ns > now_utc_ns ||
      proposal.expires_at_utc_ns <= now_utc_ns)
    Fail("order proposal is expired or has invalid timestamps");
}

struct PostgresExecutionStore::Impl {
  ConnectionState state = ConnectionState::kReady;

  std::mutex mutex;
  std::unique_ptr<PGconn, ConnectionDeleter> connection;
  int64_t dispatch_lease_duration_ns;
  std::optional<ExecutionClockAuthority> clock_authority_;

  explicit Impl(const std::string& connection_string,
                const std::string& application_name,
                int64_t lease_duration_ns,
                ExecutionClock* execution_clock,
                int64_t max_clock_skew_ns)
      : connection(PQconnectdb(connection_string.c_str())),
        dispatch_lease_duration_ns(lease_duration_ns) {
    if (connection == nullptr || PQstatus(connection.get()) != CONNECTION_OK)
      Fail("PostgreSQL connection failed");
    if (lease_duration_ns < 1000000000LL || lease_duration_ns > 300000000000LL)
      Fail("dispatch lease duration is outside the supported bounds");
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
    Migrate();
    if (execution_clock != nullptr) {
      if (max_clock_skew_ns < 0)
        Fail("execution clock skew bound must be nonnegative");
      clock_authority_.emplace(*execution_clock, max_clock_skew_ns);
      int64_t authoritative_utc_ns = 0;
      std::string clock_error;
      if (!clock_authority_->Read(&authoritative_utc_ns, &clock_error))
        Fail("execution clock authority unhealthy at construction: " +
             clock_error);
    }
  }

  int64_t AuthoritativeNowUtcNs() {
    if (!clock_authority_.has_value())
      return NowUtcNs();
    int64_t authoritative_utc_ns = 0;
    std::string clock_error;
    if (!clock_authority_->Read(&authoritative_utc_ns, &clock_error))
      Fail("execution clock authority failed: " + clock_error);
    return authoritative_utc_ns;
  }

  void EnsureUsable() const {
    if (state != ConnectionState::kReady)
      throw ExecutionError(
          "execution store is quarantined; a new connection and explicit "
          "reconciliation are required",
          "",
          true,
          true);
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
    for (const char* column : {"account_id TEXT",
                               "legal_entity TEXT",
                               "broker TEXT",
                               "venue TEXT",
                               "segment TEXT",
                               "currency TEXT",
                               "route_permission_sha256 TEXT"}) {
      const std::string statement =
          std::string(
              "ALTER TABLE execution.reservations ADD COLUMN IF "
              "NOT EXISTS ") +
          column;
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

    const std::vector<std::string> integrity_statements = {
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
      Transaction migration(connection.get(), &state);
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

    const std::vector<std::string> null_safe_statements = {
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
      Transaction migration(connection.get(), &state);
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
    const std::vector<std::string> consumption_statements = {
        "CREATE TABLE IF NOT EXISTS execution.risk_authorization_consumptions("
        "replay_scope TEXT PRIMARY KEY,proposal_id TEXT NOT NULL UNIQUE "
        "REFERENCES execution.orders(proposal_id),authorization_id TEXT NOT "
        "NULL,"
        "command_sha256 TEXT NOT NULL,consumed_at_utc_ns BIGINT NOT NULL,"
        "CHECK(length(replay_scope) BETWEEN 1 AND 1024),"
        "CHECK(length(command_sha256)=64),CHECK(consumed_at_utc_ns>0))"};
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
      Transaction migration(connection.get(), &state);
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
    const std::vector<std::string> account_snapshot_statements = {
        "CREATE TABLE IF NOT EXISTS execution.account_snapshots("
        "legal_entity TEXT NOT NULL,account_id TEXT NOT NULL,broker TEXT NOT "
        "NULL,"
        "snapshot_version TEXT NOT NULL,snapshot_sha256 TEXT NOT NULL,"
        "captured_at_utc_ns BIGINT NOT NULL,updated_at_utc_ns BIGINT NOT NULL,"
        "PRIMARY KEY(legal_entity,account_id,broker),"
        "CHECK(length(snapshot_version) BETWEEN 1 AND 256),"
        "CHECK(length(snapshot_sha256)=64),CHECK(captured_at_utc_ns>0),"
        "CHECK(updated_at_utc_ns>=captured_at_utc_ns))"};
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
      Transaction migration(connection.get(), &state);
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
    const std::vector<std::string> recovery_statements = {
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
      Transaction migration(connection.get(), &state);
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

    const std::vector<std::string> lifecycle_statements = {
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
      Transaction migration(connection.get(), &state);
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
    const std::vector<std::string> statements = {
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
    Transaction migration(connection.get(), &state);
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

  uint64_t AppendEvent(const std::string& aggregate_id,
                       const std::string& event_type,
                       const Json::Object& payload,
                       int64_t now_utc_ns) {
    auto global = Execute(
        "SELECT last_sequence,last_record_hash,last_hash_version,"
        "updated_at_utc_ns FROM execution.journal_heads "
        "WHERE stream_id='execution' FOR UPDATE",
        {},
        PGRES_TUPLES_OK);
    if (PQntuples(global.get()) != 1)
      Fail("execution journal head is missing or duplicated");
    const uint64_t last_sequence = U64(global.get(), 0, 0);
    const std::string previous_hash = Column(global.get(), 0, 1);
    const uint64_t last_hash_version = U64(global.get(), 0, 2);
    const int64_t last_recorded_at = I64(global.get(), 0, 3);
    auto tail = Execute(
        "SELECT sequence,record_hash,hash_version,recorded_at_utc_ns FROM "
        "execution.journal_events ORDER BY sequence DESC LIMIT 1",
        {},
        PGRES_TUPLES_OK);
    if (last_sequence == 0) {
      if (PQntuples(tail.get()) != 0 || previous_hash != std::string(64, '0') ||
          last_hash_version != 1 || last_recorded_at != 0)
        Fail("journal genesis state is inconsistent");
    } else if (PQntuples(tail.get()) != 1 ||
               U64(tail.get(), 0, 0) != last_sequence ||
               Column(tail.get(), 0, 1) != previous_hash ||
               U64(tail.get(), 0, 2) != last_hash_version ||
               I64(tail.get(), 0, 3) != last_recorded_at) {
      Fail("global journal head does not match the actual journal tail");
    }
    auto aggregate = Execute(
        "SELECT last_aggregate_version,last_event_sequence FROM "
        "execution.aggregate_heads WHERE aggregate_id=$1 FOR UPDATE",
        {aggregate_id},
        PGRES_TUPLES_OK);
    if (PQntuples(aggregate.get()) > 1)
      Fail("aggregate journal head is duplicated");
    const bool has_aggregate_head = PQntuples(aggregate.get()) == 1;
    const uint64_t last_aggregate_version =
        has_aggregate_head ? U64(aggregate.get(), 0, 0) : 0;
    const uint64_t last_aggregate_event_sequence =
        has_aggregate_head ? U64(aggregate.get(), 0, 1) : 0;
    auto aggregate_tail = Execute(
        "SELECT aggregate_version,sequence FROM execution.journal_events "
        "WHERE aggregate_id=$1 ORDER BY sequence DESC LIMIT 1",
        {aggregate_id},
        PGRES_TUPLES_OK);
    if (has_aggregate_head) {
      if (PQntuples(aggregate_tail.get()) != 1 ||
          U64(aggregate_tail.get(), 0, 0) != last_aggregate_version ||
          U64(aggregate_tail.get(), 0, 1) != last_aggregate_event_sequence ||
          last_aggregate_event_sequence > last_sequence)
        Fail("aggregate journal head does not match its actual event tail");
    } else if (PQntuples(aggregate_tail.get()) != 0) {
      Fail("aggregate has existing events but no authoritative head");
    }
    JournalEventEnvelope envelope;
    envelope.sequence = last_sequence + 1;
    envelope.aggregate_id = aggregate_id;
    envelope.aggregate_version = last_aggregate_version + 1;
    envelope.event_type = event_type;
    envelope.payload_json = Text(payload);
    envelope.previous_hash = previous_hash;
    envelope.recorded_at_utc_ns = now_utc_ns;
    envelope.event_id = JournalEventIdV2(
        aggregate_id, event_type, envelope.payload_json, now_utc_ns);
    const std::string record_hash = JournalRecordHashV2(envelope);
    Execute(
        "INSERT INTO execution.journal_events(sequence,event_id,aggregate_id,"
        "aggregate_version,event_type,payload_json,previous_hash,record_hash,"
        "recorded_at_utc_ns,hash_version) "
        "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,2)",
        {std::to_string(envelope.sequence),
         envelope.event_id,
         aggregate_id,
         std::to_string(envelope.aggregate_version),
         event_type,
         envelope.payload_json,
         previous_hash,
         record_hash,
         std::to_string(now_utc_ns)},
        PGRES_COMMAND_OK);
    auto global_update = Execute(
        "UPDATE execution.journal_heads SET last_sequence=$1,"
        "last_record_hash=$2,last_hash_version=2,updated_at_utc_ns=$3 "
        "WHERE stream_id='execution' AND last_sequence=$4 AND "
        "last_record_hash=$5 AND last_hash_version=$6 AND updated_at_utc_ns=$7",
        {std::to_string(envelope.sequence),
         record_hash,
         std::to_string(now_utc_ns),
         std::to_string(last_sequence),
         previous_hash,
         std::to_string(last_hash_version),
         std::to_string(last_recorded_at)},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(global_update.get())) != "1")
      Fail("journal head update did not affect exactly one row");
    if (last_aggregate_version == 0) {
      Execute(
          "INSERT INTO execution.aggregate_heads(aggregate_id,"
          "last_aggregate_version,last_event_sequence) VALUES($1,1,$2)",
          {aggregate_id, std::to_string(envelope.sequence)},
          PGRES_COMMAND_OK);
    } else {
      auto aggregate_update = Execute(
          "UPDATE execution.aggregate_heads SET last_aggregate_version=$1,"
          "last_event_sequence=$2 WHERE aggregate_id=$3 AND "
          "last_aggregate_version=$4 AND last_event_sequence=$5",
          {std::to_string(envelope.aggregate_version),
           std::to_string(envelope.sequence),
           aggregate_id,
           std::to_string(last_aggregate_version),
           std::to_string(last_aggregate_event_sequence)},
          PGRES_COMMAND_OK);
      if (std::string(PQcmdTuples(aggregate_update.get())) != "1")
        Fail("aggregate head update did not affect exactly one row");
    }
    return envelope.sequence;
  }

  financial_lifecycle::Reservation ReconstructReservation(
      const OrderProposal& proposal,
      const RoutePermission& permission,
      const RiskAuthorization& authorization,
      int64_t* filled_out = nullptr,
      int64_t* gross_out = nullptr) {
    financial_lifecycle::Reservation expected;
    std::string error;
    ValidateProposalIdentity(proposal);
    const auto side = proposal.side == "BUY"
                          ? accounting::BrokerFill::Side::kBuy
                          : accounting::BrokerFill::Side::kSell;
    if (!financial_lifecycle::InitialReservation(
            side,
            proposal.quantity,
            authorization.reservation_cash_paise,
            authorization.reservation_sell_quantity,
            &expected,
            &error))
      Fail("stored reservation authorization is invalid: " + error);
    auto events = Execute(
        "SELECT event_type,payload_json,recorded_at_utc_ns FROM "
        "execution.journal_events WHERE aggregate_id=$1 AND event_type IN "
        "('EXECUTION_INGESTED','DISPATCH_REJECTED','ORDER_EXPIRED') ORDER BY "
        "sequence",
        {proposal.proposal_id},
        PGRES_TUPLES_OK);
    static const std::set<std::string> fill_keys = {"proposal_id",
                                                    "fill",
                                                    "fill_sha256",
                                                    "entry_id",
                                                    "entry_sha256",
                                                    "filled_quantity",
                                                    "total_gross_paise",
                                                    "average_fill_price_paise",
                                                    "execution_status",
                                                    "dispatch_attempt",
                                                    "raw_evidence_sha256",
                                                    "verifier_id"};
    int64_t filled = 0;
    int64_t gross = 0;
    std::set<std::pair<std::string, std::string>> executions;
    for (int row = 0; row < PQntuples(events.get()); ++row) {
      const Json payload =
          ParseStoredJson(Column(events.get(), row, 1), "reservation event");
      financial_lifecycle::Reservation next;
      if (Column(events.get(), row, 0) == "DISPATCH_REJECTED" ||
          Column(events.get(), row, 0) == "ORDER_EXPIRED") {
        if (filled != 0 ||
            !financial_lifecycle::ReleaseReservation(expected, &next, &error))
          Fail("stored rejection has invalid reservation semantics");
      } else {
        RequireExactKeys(payload, fill_keys, "execution fill event");
        const Json* fill_json = payload.Find("fill");
        accounting::BrokerFill fill;
        accounting::AccountingEntry entry;
        if (fill_json == nullptr ||
            !accounting::ParseBrokerFill(*fill_json, &fill, &error) ||
            !accounting::BuildAccountingEntry(fill, &entry, &error) ||
            JStr(payload, "proposal_id") != proposal.proposal_id ||
            JStr(payload, "fill_sha256") != entry.fill_sha256 ||
            JStr(payload, "entry_id") != entry.entry_id ||
            JStr(payload, "entry_sha256") != entry.entry_sha256 ||
            JStr(payload, "raw_evidence_sha256") != fill.raw_evidence_sha256 ||
            !ValidIdentifier(JStr(payload, "verifier_id"), 256) ||
            fill.recorded_at_utc_ns > I64(events.get(), row, 2) ||
            !executions.emplace(fill.broker, fill.execution_id).second)
          Fail("stored fill event identity or evidence is invalid: " + error);
        ValidateFillAgainstOrder(fill, proposal, permission);
        if (fill.quantity > std::numeric_limits<int64_t>::max() - filled ||
            entry.gross_paise > std::numeric_limits<int64_t>::max() - gross)
          Fail("stored fill totals overflow");
        const int64_t next_filled = filled + fill.quantity;
        const int64_t next_gross = gross + entry.gross_paise;
        std::string execution_status;
        if (next_filled == proposal.quantity)
          execution_status = "FILLED";
        else if (next_filled == 0)
          execution_status = "UNFILLED";
        else
          execution_status = "PARTIALLY_FILLED";
        if (JInt(payload, "filled_quantity") != next_filled ||
            JInt(payload, "total_gross_paise") != next_gross ||
            JStr(payload, "average_fill_price_paise") !=
                std::to_string(next_gross) + "/" +
                    std::to_string(next_filled) ||
            JStr(payload, "execution_status") != execution_status ||
            JUInt(payload, "dispatch_attempt") == 0 ||
            !financial_lifecycle::ApplyFill(
                expected, side, proposal.quantity, filled, fill, &next, &error))
          Fail("stored fill has invalid reservation semantics: " + error);
        filled = next_filled;
        gross = next_gross;
      }
      expected = std::move(next);
    }
    if (filled_out != nullptr)
      *filled_out = filled;
    if (gross_out != nullptr)
      *gross_out = gross;
    return expected;
  }

  void LockAndValidateOutboxAndReservation(
      const std::string& proposal_id,
      const std::string& client_id,
      const std::string& command_sha,
      const std::string& route_sha,
      const std::string& risk_sha,
      uint64_t fencing,
      uint64_t journal_seq,
      uint64_t order_attempts,
      const std::string& expected_status,
      const OrderProposal& stored_proposal,
      const RoutePermission& stored_permission,
      const RiskAuthorization& stored_authorization,
      int64_t now_utc_ns,
      bool check_reservation_expiry,
      int reservation_mode) {
    auto outbox = Execute(
        "SELECT client_order_id,command_sha256,route_permission_sha256,"
        "risk_authorization_sha256,status,journal_sequence,fencing_epoch,"
        "dispatch_attempts FROM execution.outbox WHERE proposal_id=$1 "
        "FOR UPDATE",
        {proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(outbox.get()) != 1)
      Fail("outbox record missing for committed order");
    const std::string outbox_status = Column(outbox.get(), 0, 4);
    if (Column(outbox.get(), 0, 0) != client_id ||
        Column(outbox.get(), 0, 1) != command_sha ||
        Column(outbox.get(), 0, 2) != route_sha ||
        Column(outbox.get(), 0, 3) != risk_sha ||
        U64(outbox.get(), 0, 5) != journal_seq ||
        U64(outbox.get(), 0, 6) != fencing ||
        U64(outbox.get(), 0, 7) != order_attempts ||
        (!expected_status.empty() && outbox_status != expected_status))
      Fail("outbox projection disagrees with committed order");
    int64_t expected_filled = 0;
    int64_t expected_gross = 0;
    const auto expected = ReconstructReservation(stored_proposal,
                                                 stored_permission,
                                                 stored_authorization,
                                                 &expected_filled,
                                                 &expected_gross);
    if (reservation_mode == 0 && expected.status != "RESERVED")
      Fail("financial reservation is not active for this transition");
    auto reservation = Execute(
        "SELECT "
        "r.authorization_id,r.reserved_cash_paise,r.remaining_cash_paise,"
        "r.reserved_quantity,r.remaining_quantity,r.status,r.expires_at_utc_ns,"
        "r.account_id,r.legal_entity,r.broker,r.venue,r.segment,r.currency,"
        "r.route_permission_sha256,o.filled_quantity,o.average_fill_price_"
        "paise,"
        "o.execution_status FROM execution.reservations r JOIN "
        "execution.orders o "
        "USING(proposal_id) WHERE r.proposal_id=$1 FOR UPDATE OF r",
        {proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(reservation.get()) != 1)
      Fail("financial reservation missing for committed order");
    const int64_t reservation_expiry = I64(reservation.get(), 0, 6);
    std::string expected_execution_status;
    if (expected_filled == 0)
      expected_execution_status = "UNFILLED";
    else if (expected_filled == stored_proposal.quantity)
      expected_execution_status = "FILLED";
    else
      expected_execution_status = "PARTIALLY_FILLED";
    const std::string expected_average =
        expected_filled == 0 ? ""
                             : std::to_string(expected_gross) + "/" +
                                   std::to_string(expected_filled);
    if (Column(reservation.get(), 0, 0) !=
            stored_authorization.authorization_id ||
        I64(reservation.get(), 0, 1) != expected.original_cash_paise ||
        I64(reservation.get(), 0, 2) != expected.remaining_cash_paise ||
        I64(reservation.get(), 0, 3) != expected.original_quantity ||
        I64(reservation.get(), 0, 4) != expected.remaining_quantity ||
        Column(reservation.get(), 0, 5) != expected.status ||
        (check_reservation_expiry && reservation_expiry <= now_utc_ns) ||
        reservation_expiry != stored_authorization.expires_at_utc_ns ||
        Column(reservation.get(), 0, 7) != stored_permission.account_id ||
        Column(reservation.get(), 0, 8) != stored_permission.legal_entity ||
        Column(reservation.get(), 0, 9) != stored_permission.broker ||
        Column(reservation.get(), 0, 10) != stored_permission.venue ||
        Column(reservation.get(), 0, 11) != stored_permission.segment ||
        Column(reservation.get(), 0, 12) != stored_proposal.currency ||
        Column(reservation.get(), 0, 13) != route_sha ||
        I64(reservation.get(), 0, 14) != expected_filled ||
        Column(reservation.get(), 0, 15) != expected_average ||
        Column(reservation.get(), 0, 16) != expected_execution_status)
      Fail("financial reservation disagrees with committed order");
  }
  void LockAndValidateRiskConsumption(const std::string& proposal_id,
                                      const std::string& command_sha,
                                      const RiskAuthorization& authorization) {
    auto consumption = Execute(
        "SELECT replay_scope,authorization_id,command_sha256 "
        "FROM execution.risk_authorization_consumptions WHERE proposal_id=$1 "
        "FOR UPDATE",
        {proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(consumption.get()) != 1 ||
        Column(consumption.get(), 0, 0) !=
            RiskAuthorizationReplayScope(authorization.signed_artifact) ||
        Column(consumption.get(), 0, 1) != authorization.authorization_id ||
        Column(consumption.get(), 0, 2) != command_sha)
      Fail("signed risk consumption projection is missing or inconsistent");
  }

  struct StoredExecution {
    accounting::AccountingEntry entry;
    BrokerExecutionEvidence evidence;
    std::string verifier_id;
    uint64_t journal_sequence = 0;
  };

  VerifiedBrokerExecution AuthenticateEvidence(
      const BrokerExecutionEvidence& evidence,
      const OrderProposal& proposal,
      const RoutePermission& permission,
      const BrokerExecutionVerifier& verifier) {
    if (!ValidIdentifier(evidence.broker, 256) ||
        !ValidIdentifier(evidence.execution_id, 256) ||
        !ValidIdentifier(evidence.proposal_id, 128) ||
        evidence.raw_evidence_json.size() < 2 ||
        evidence.raw_evidence_json.size() > 65536 ||
        evidence.raw_evidence_json.find('\0') != std::string::npos)
      Fail("broker execution evidence envelope is invalid");
    (void)ParseStoredJson(evidence.raw_evidence_json,
                          "broker execution evidence");
    VerifiedBrokerExecution verified;
    std::string verification_error;
    if (!verifier.Verify(
            evidence, proposal, permission, &verified, &verification_error))
      Fail("broker execution evidence verification failed");
    if (!ValidIdentifier(verified.verifier_id, 256) ||
        evidence.broker != verified.fill.broker ||
        evidence.execution_id != verified.fill.execution_id ||
        evidence.proposal_id != verified.fill.proposal_id)
      Fail("verified broker execution identity is inconsistent");
    const std::string evidence_sha256 =
        quant::Sha256Hex(evidence.raw_evidence_json);
    if (verified.fill.raw_evidence_sha256 != evidence_sha256)
      Fail("verified fill is not bound to the exact evidence bytes");
    std::string fill_error;
    if (!accounting::ValidateBrokerFill(verified.fill, &fill_error))
      Fail("verified broker fill is invalid: " + fill_error);
    ValidateFillAgainstOrder(verified.fill, proposal, permission);
    return verified;
  }

  StoredExecution LoadStoredExecution(const std::string& broker,
                                      const std::string& execution_id,
                                      bool lock_rows = true) {
    auto ids = Execute(
        std::string(
            "SELECT proposal_id,fill_sha256,entry_id,created_at_utc_ns FROM "
            "execution.execution_ids WHERE broker=$1 AND execution_id=$2") +
            (lock_rows ? " FOR UPDATE" : ""),
        {broker, execution_id},
        PGRES_TUPLES_OK);
    if (PQntuples(ids.get()) != 1)
      Fail("stored broker execution identity is missing");
    const std::string proposal_id = Column(ids.get(), 0, 0);
    const std::string entry_id = Column(ids.get(), 0, 2);
    auto stored = Execute(
        std::string(
            "SELECT proposal_id,fill_sha256,gross_paise,fill_json,entry_sha256,"
            "created_at_utc_ns FROM execution.accounting_entries WHERE "
            "entry_id=$1 "
            "AND broker=$2 AND execution_id=$3") +
            (lock_rows ? " FOR UPDATE" : ""),
        {entry_id, broker, execution_id},
        PGRES_TUPLES_OK);
    if (PQntuples(stored.get()) != 1)
      Fail("stored accounting entry is missing");
    StoredExecution result;
    result.entry.entry_id = entry_id;
    result.entry.fill_sha256 = Column(stored.get(), 0, 1);
    result.entry.gross_paise = I64(stored.get(), 0, 2);
    result.entry.entry_sha256 = Column(stored.get(), 0, 4);
    std::string error;
    const Json fill_json =
        ParseStoredJson(Column(stored.get(), 0, 3), "accounting fill");
    if (!accounting::ParseBrokerFill(fill_json, &result.entry.fill, &error) ||
        Column(stored.get(), 0, 3) !=
            Text(accounting::BrokerFillJson(result.entry.fill)) ||
        Column(ids.get(), 0, 0) != Column(stored.get(), 0, 0) ||
        Column(ids.get(), 0, 1) != result.entry.fill_sha256 ||
        Column(ids.get(), 0, 3) != Column(stored.get(), 0, 5) ||
        I64(stored.get(), 0, 5) != result.entry.fill.recorded_at_utc_ns)
      Fail("stored broker execution and accounting entry disagree");
    auto postings = Execute(
        "SELECT ordinal,posting_id,role,account,unit_kind,unit,posting_type,"
        "amount FROM execution.accounting_postings WHERE entry_id=$1 "
        "ORDER BY ordinal",
        {entry_id},
        PGRES_TUPLES_OK);
    for (int row = 0; row < PQntuples(postings.get()); ++row) {
      if (U64(postings.get(), row, 0) != static_cast<uint64_t>(row))
        Fail("stored accounting posting ordinals are not contiguous");
      accounting::Posting posting;
      posting.posting_id = Column(postings.get(), row, 1);
      posting.role = Column(postings.get(), row, 2);
      posting.account = Column(postings.get(), row, 3);
      const std::string unit_kind = Column(postings.get(), row, 4);
      if (unit_kind == "CURRENCY")
        posting.unit_kind = accounting::UnitKind::kCurrency;
      else if (unit_kind == "INSTRUMENT_QUANTITY")
        posting.unit_kind = accounting::UnitKind::kInstrumentQuantity;
      else
        Fail("stored accounting posting unit kind is invalid");
      posting.unit = Column(postings.get(), row, 5);
      const std::string type = Column(postings.get(), row, 6);
      if (type == "DEBIT")
        posting.type = accounting::PostingType::kDebit;
      else if (type == "CREDIT")
        posting.type = accounting::PostingType::kCredit;
      else
        Fail("stored accounting posting type is invalid");
      posting.amount = I64(postings.get(), row, 7);
      result.entry.postings.push_back(std::move(posting));
    }
    if (!accounting::ValidateAccountingEntry(result.entry, &error))
      Fail("stored accounting entry failed canonical validation: " + error);

    auto evidence = Execute(
        std::string(
            "SELECT raw_evidence_json,raw_evidence_sha256,verifier_id FROM "
            "execution.broker_execution_evidence WHERE entry_id=$1") +
            (lock_rows ? " FOR UPDATE" : ""),
        {entry_id},
        PGRES_TUPLES_OK);
    if (PQntuples(evidence.get()) != 1)
      Fail("stored broker execution evidence is missing");
    result.evidence.broker = broker;
    result.evidence.execution_id = execution_id;
    result.evidence.proposal_id = proposal_id;
    result.evidence.raw_evidence_json = Column(evidence.get(), 0, 0);
    result.verifier_id = Column(evidence.get(), 0, 2);
    if (result.evidence.raw_evidence_json.size() < 2 ||
        result.evidence.raw_evidence_json.size() > 65536 ||
        result.evidence.raw_evidence_json.find('\0') != std::string::npos ||
        Column(evidence.get(), 0, 1) !=
            quant::Sha256Hex(result.evidence.raw_evidence_json) ||
        result.entry.fill.raw_evidence_sha256 != Column(evidence.get(), 0, 1) ||
        !ValidIdentifier(result.verifier_id, 256))
      Fail("stored broker execution evidence digest or verifier is invalid");
    (void)ParseStoredJson(result.evidence.raw_evidence_json,
                          "stored broker execution evidence");

    auto journal = Execute(
        "SELECT sequence,payload_json FROM execution.journal_events WHERE "
        "aggregate_id=$1 AND event_type='EXECUTION_INGESTED' AND "
        "payload_json::jsonb->'fill'->>'execution_id'=$2 AND "
        "payload_json::jsonb->'fill'->>'broker'=$3",
        {proposal_id, execution_id, broker},
        PGRES_TUPLES_OK);
    if (PQntuples(journal.get()) != 1)
      Fail("stored broker execution must have exactly one journal event");
    result.journal_sequence = U64(journal.get(), 0, 0);
    const Json payload =
        ParseStoredJson(Column(journal.get(), 0, 1), "execution fill event");
    const Json* event_fill = payload.Find("fill");
    if (event_fill == nullptr ||
        Text(event_fill->object()) !=
            Text(accounting::BrokerFillJson(result.entry.fill)) ||
        JStr(payload, "fill_sha256") != result.entry.fill_sha256 ||
        JStr(payload, "entry_id") != result.entry.entry_id ||
        JStr(payload, "entry_sha256") != result.entry.entry_sha256 ||
        JStr(payload, "raw_evidence_sha256") !=
            result.entry.fill.raw_evidence_sha256 ||
        JStr(payload, "verifier_id") != result.verifier_id)
      Fail("stored execution journal and accounting evidence disagree");
    return result;
  }

  std::optional<CommittedOrder> ReadCommittedOrder(
      const std::string& proposal_id) {
    auto result = Execute(
        "SELECT o.proposal_id,o.client_order_id,o.command_sha256,o.status,"
        "o.journal_sequence,o.fencing_epoch,o.dispatch_attempts,"
        "o.route_permission_sha256,o.risk_authorization_sha256,"
        "o.broker_order_id,o.external_correlation_id,x.proposal_id,"
        "x.client_order_id,x.command_sha256,x.status,x.journal_sequence,"
        "x.fencing_epoch,x.dispatch_attempts,x.route_permission_sha256,"
        "x.risk_authorization_sha256,o.filled_quantity,o.average_fill_price_"
        "paise,"
        "o.execution_status FROM execution.orders o FULL OUTER JOIN "
        "execution.outbox x ON x.proposal_id=o.proposal_id "
        "WHERE o.proposal_id=$1 OR x.proposal_id=$1",
        {proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(result.get()) == 0)
      return std::nullopt;
    if (PQntuples(result.get()) != 1 || PQgetisnull(result.get(), 0, 0) ||
        PQgetisnull(result.get(), 0, 11))
      Fail("orders/outbox query relationship is inconsistent");
    CommittedOrder order = ReadOrder(result.get());
    if (order.client_order_id != Column(result.get(), 0, 12) ||
        order.command_sha256 != Column(result.get(), 0, 13) ||
        order.status != Column(result.get(), 0, 14) ||
        order.journal_sequence != U64(result.get(), 0, 15) ||
        order.fencing_epoch != U64(result.get(), 0, 16) ||
        order.dispatch_attempts != U64(result.get(), 0, 17) ||
        order.route_permission_sha256 != Column(result.get(), 0, 18) ||
        order.risk_authorization_sha256 != Column(result.get(), 0, 19))
      Fail("orders/outbox query projection mismatch");
    order.filled_quantity = I64(result.get(), 0, 20);
    order.average_fill_price_paise = Column(result.get(), 0, 21);
    order.execution_status = Column(result.get(), 0, 22);
    return order;
  }

  void VerifyProjectionInTransaction();
};

PostgresExecutionStore::PostgresExecutionStore(
    const std::string& connection_string,
    const std::string& application_name,
    int64_t dispatch_lease_duration_ns,
    ExecutionClock* execution_clock,
    int64_t max_clock_skew_ns)
    : impl_(std::make_unique<Impl>(connection_string,
                                   application_name,
                                   dispatch_lease_duration_ns,
                                   execution_clock,
                                   max_clock_skew_ns)) {
}
PostgresExecutionStore::~PostgresExecutionStore() = default;

CommittedOrder PostgresExecutionStore::CommitAuthorizedOrder(
    const RoutePermission& permission,
    const RiskAuthorization& authorization,
    const OrderProposal& proposal,
    const RouteAuthorizationVerifier& verifier) {
  const auto* admission =
      dynamic_cast<const OrderAdmissionVerifier*>(&verifier);
  if (admission == nullptr)
    throw ExecutionError("proposal-aware order admission verifier is required");
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  return WithTransactionRetry(*impl_, [&]() -> CommittedOrder {
    int64_t now_utc_ns = impl_->AuthoritativeNowUtcNs();
    const std::string command_hash = OrderProposalDigest(proposal);
    const std::string route_hash = RoutePermissionDigest(permission);
    const std::string risk_hash = RiskAuthorizationDigest(authorization);
    ValidateProposalIdentity(proposal);
    const auto preexisting = impl_->ReadCommittedOrder(proposal.proposal_id);
    if (!preexisting.has_value()) {
      ValidateOrderProposal(proposal, now_utc_ns);
      std::string verification_error;
      if (!admission->VerifyAdmission(permission,
                                      authorization,
                                      proposal,
                                      now_utc_ns,
                                      &verification_error))
        throw ExecutionError("order admission verification failed");
    }
    Transaction transaction(impl_->connection.get(), &impl_->state);
    impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    impl_->Execute(
        "LOCK TABLE execution.journal_heads IN SHARE ROW EXCLUSIVE MODE",
        {},
        PGRES_COMMAND_OK);
    impl_->Execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                   {permission.legal_entity + "|" + permission.account_id +
                    "|" + permission.broker + "|" + permission.venue},
                   PGRES_TUPLES_OK);
    auto existing =
        impl_->Execute(std::string("SELECT ") + kOrderColumns +
                           " FROM execution.outbox WHERE proposal_id=$1",
                       {proposal.proposal_id},
                       PGRES_TUPLES_OK);
    if (PQntuples(existing.get()) != 0) {
      const CommittedOrder order = ReadOrder(existing.get());
      if (order.command_sha256 != command_hash ||
          order.client_order_id != proposal.client_order_id ||
          order.route_permission_sha256 != route_hash ||
          order.risk_authorization_sha256 != risk_hash)
        throw ExecutionError("proposal ID was reused with different content");

      auto stored = impl_->Execute(
          "SELECT proposal_json,permission_json,authorization_json,status,"
          "journal_sequence,fencing_epoch,dispatch_attempts "
          "FROM execution.orders WHERE proposal_id=$1 FOR UPDATE",
          {proposal.proposal_id},
          PGRES_TUPLES_OK);
      if (PQntuples(stored.get()) != 1)
        throw ExecutionError("committed order record missing on exact retry");
      const OrderProposal stored_proposal = ProposalFromJson(
          ParseStoredJson(Column(stored.get(), 0, 0), "proposal"));
      const RoutePermission stored_permission = PermissionFromJson(
          ParseStoredJson(Column(stored.get(), 0, 1), "permission"));
      const RiskAuthorization stored_authorization = AuthorizationFromJson(
          ParseStoredJson(Column(stored.get(), 0, 2), "authorization"));
      if (OrderProposalDigest(stored_proposal) != command_hash ||
          RoutePermissionDigest(stored_permission) != route_hash ||
          RiskAuthorizationDigest(stored_authorization) != risk_hash)
        throw ExecutionError("stored authorization differs on exact retry");
      impl_->LockAndValidateOutboxAndReservation(proposal.proposal_id,
                                                 order.client_order_id,
                                                 command_hash,
                                                 route_hash,
                                                 risk_hash,
                                                 U64(stored.get(), 0, 5),
                                                 U64(stored.get(), 0, 4),
                                                 U64(stored.get(), 0, 6),
                                                 Column(stored.get(), 0, 3),
                                                 stored_proposal,
                                                 stored_permission,
                                                 stored_authorization,
                                                 now_utc_ns,
                                                 false,
                                                 1);
      impl_->LockAndValidateRiskConsumption(
          proposal.proposal_id, command_hash, stored_authorization);
      const auto authoritative =
          impl_->ReadCommittedOrder(proposal.proposal_id);
      if (!authoritative.has_value())
        throw ExecutionError("committed order disappeared during exact retry");
      transaction.Commit();
      return *authoritative;
    }
    ValidatePermission(permission, proposal, now_utc_ns);
    ValidateAuthorization(authorization, proposal, permission, now_utc_ns);
    AccountAdmissionState account_state;
    account_state.now_utc_ns = now_utc_ns;
    auto latest_snapshot = impl_->Execute(
        "SELECT snapshot_version,snapshot_sha256,captured_at_utc_ns "
        "FROM execution.account_snapshots WHERE legal_entity=$1 AND "
        "account_id=$2 "
        "AND broker=$3 FOR UPDATE",
        {permission.legal_entity, permission.account_id, permission.broker},
        PGRES_TUPLES_OK);
    if (PQntuples(latest_snapshot.get()) == 1) {
      account_state.has_snapshot = true;
      account_state.latest_snapshot_version =
          Column(latest_snapshot.get(), 0, 0);
      account_state.latest_snapshot_sha256 =
          Column(latest_snapshot.get(), 0, 1);
      account_state.latest_captured_at_utc_ns =
          I64(latest_snapshot.get(), 0, 2);
    }
    auto active = impl_->Execute(
        "SELECT o.proposal_json,o.status,o.filled_quantity,"
        "r.remaining_cash_paise,r.remaining_quantity FROM execution.orders o "
        "JOIN execution.reservations r USING(proposal_id) "
        "WHERE r.legal_entity=$1 AND r.account_id=$2 AND r.broker=$3 "
        "AND r.status='RESERVED' AND o.status IN "
        "('COMMITTED','DISPATCHING','ACKNOWLEDGED','UNKNOWN') ORDER BY "
        "o.proposal_id",
        {permission.legal_entity, permission.account_id, permission.broker},
        PGRES_TUPLES_OK);
    for (int row = 0; row < PQntuples(active.get()); ++row) {
      ActiveAdmissionOrder order;
      order.proposal = ProposalFromJson(
          ParseStoredJson(Column(active.get(), row, 0), "proposal"));
      order.status = Column(active.get(), row, 1);
      order.filled_quantity = I64(active.get(), row, 2);
      order.remaining_cash_paise = I64(active.get(), row, 3);
      order.remaining_sell_quantity = I64(active.get(), row, 4);
      account_state.active_orders.push_back(std::move(order));
    }
    now_utc_ns = impl_->AuthoritativeNowUtcNs();
    ValidateOrderProposal(proposal, now_utc_ns);
    ValidatePermission(permission, proposal, now_utc_ns);
    ValidateAuthorization(authorization, proposal, permission, now_utc_ns);
    std::string post_lock_error;
    if (!admission->VerifyAdmission(
            permission, authorization, proposal, now_utc_ns, &post_lock_error))
      throw ExecutionError("post-lock order admission verification failed");
    account_state.now_utc_ns = now_utc_ns;
    const std::string sequence_text = std::to_string(now_utc_ns);
    AccountSnapshotUpdate snapshot_update;
    std::string snapshot_error;
    if (!admission->AuthorizeAccountSnapshot(account_state,
                                             permission,
                                             authorization,
                                             proposal,
                                             &snapshot_update,
                                             &snapshot_error))
      throw ExecutionError("account snapshot admission failed");
    auto snapshot_write = impl_->Execute(
        "INSERT INTO "
        "execution.account_snapshots(legal_entity,account_id,broker,"
        "snapshot_version,snapshot_sha256,captured_at_utc_ns,updated_at_utc_ns)"
        " "
        "VALUES($1,$2,$3,$4,$5,$6,$7) ON "
        "CONFLICT(legal_entity,account_id,broker) "
        "DO UPDATE SET snapshot_version=EXCLUDED.snapshot_version,"
        "snapshot_sha256=EXCLUDED.snapshot_sha256,captured_at_utc_ns=EXCLUDED."
        "captured_at_utc_ns,"
        "updated_at_utc_ns=EXCLUDED.updated_at_utc_ns "
        "WHERE "
        "execution.account_snapshots.captured_at_utc_ns<EXCLUDED.captured_at_"
        "utc_ns",
        {permission.legal_entity,
         permission.account_id,
         permission.broker,
         snapshot_update.snapshot_version,
         snapshot_update.snapshot_sha256,
         std::to_string(snapshot_update.captured_at_utc_ns),
         sequence_text},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(snapshot_write.get())) != "1")
      throw ExecutionError("account snapshot transition is stale");
    const std::string proposal_text = Text(ProposalJson(proposal));
    const std::string permission_text = Text(PermissionJson(permission));
    const std::string authorization_text =
        Text(AuthorizationJson(authorization));
    impl_->Execute(
        "INSERT INTO execution.orders("
        "proposal_id,client_order_id,command_sha256,proposal_json,permission_"
        "json,"
        "authorization_json,status,journal_sequence,fencing_epoch,updated_at_"
        "utc_"
        "ns,route_permission_sha256,risk_authorization_sha256) "
        "VALUES($1,$2,$3,$4,$5,$6,'COMMITTED',0,$7,$8,$9,$10)",
        {proposal.proposal_id,
         proposal.client_order_id,
         command_hash,
         proposal_text,
         permission_text,
         authorization_text,
         std::to_string(permission.fencing_epoch),
         sequence_text,
         route_hash,
         risk_hash},
        PGRES_COMMAND_OK);
    impl_->Execute(
        "INSERT INTO "
        "execution.reservations(authorization_id,proposal_id,reserved_cash_"
        "paise,"
        "remaining_cash_paise,reserved_quantity,remaining_quantity,status,"
        "expires_at_utc_ns,account_id,legal_entity,broker,venue,segment,"
        "currency,route_permission_sha256) "
        "VALUES($1,$2,$3,$3,$4,$4,'RESERVED',$5,$6,$7,$8,$9,$10,$11,$12)",
        {authorization.authorization_id,
         proposal.proposal_id,
         std::to_string(authorization.reservation_cash_paise),
         std::to_string(authorization.reservation_sell_quantity),
         std::to_string(authorization.expires_at_utc_ns),
         permission.account_id,
         permission.legal_entity,
         permission.broker,
         permission.venue,
         permission.segment,
         proposal.currency,
         route_hash},
        PGRES_COMMAND_OK);
    impl_->Execute(
        "INSERT INTO execution.risk_authorization_consumptions("
        "replay_scope,proposal_id,authorization_id,command_sha256,consumed_at_"
        "utc_ns) "
        "VALUES($1,$2,$3,$4,$5)",
        {RiskAuthorizationReplayScope(authorization.signed_artifact),
         proposal.proposal_id,
         authorization.authorization_id,
         command_hash,
         sequence_text},
        PGRES_COMMAND_OK);
    impl_->Execute(
        "INSERT INTO "
        "execution.outbox(proposal_id,client_order_id,command_sha256,"
        "journal_sequence,fencing_epoch,status,updated_at_utc_ns,"
        "route_permission_sha256,risk_authorization_sha256) "
        "VALUES($1,$2,$3,0,$4,'COMMITTED',$5,$6,$7)",
        {proposal.proposal_id,
         proposal.client_order_id,
         command_hash,
         std::to_string(permission.fencing_epoch),
         sequence_text,
         route_hash,
         risk_hash},
        PGRES_COMMAND_OK);
    Json::Object payload = ProposalJson(proposal);
    payload["permission"] = Json::ObjectValue(PermissionJson(permission));
    payload["authorization"] =
        Json::ObjectValue(AuthorizationJson(authorization));
    payload["command_sha256"] = Json::String(command_hash);
    const uint64_t sequence = impl_->AppendEvent(
        proposal.proposal_id, "ORDER_COMMITTED", payload, now_utc_ns);
    impl_->Execute(
        "UPDATE execution.orders SET journal_sequence=$1 WHERE proposal_id=$2",
        {std::to_string(sequence), proposal.proposal_id},
        PGRES_COMMAND_OK);
    impl_->Execute(
        "UPDATE execution.outbox SET journal_sequence=$1 WHERE proposal_id=$2",
        {std::to_string(sequence), proposal.proposal_id},
        PGRES_COMMAND_OK);
    impl_->VerifyProjectionInTransaction();
    transaction.Commit();
    return CommittedOrder{proposal.proposal_id,
                          proposal.client_order_id,
                          command_hash,
                          route_hash,
                          risk_hash,
                          "COMMITTED",
                          sequence,
                          permission.fencing_epoch,
                          0,
                          "",
                          "",
                          "",
                          "",
                          0,
                          0,
                          ""};
  });
}

std::optional<CommittedOrder> PostgresExecutionStore::QueryCommittedOrder(
    const std::string& proposal_id) {
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  if (!ValidIdentifier(proposal_id, 128))
    throw ExecutionError("proposal identifier is invalid");
  return impl_->ReadCommittedOrder(proposal_id);
}

PreparedDispatch PostgresExecutionStore::BeginDispatch(
    const CommittedOrder& command,
    const OrderProposal& proposal,
    const RoutePermission& permission,
    const RouteAuthorizationVerifier& verifier,
    const std::string& worker_id) {
  const auto* admission =
      dynamic_cast<const OrderAdmissionVerifier*>(&verifier);
  if (admission == nullptr)
    throw ExecutionError("proposal-aware order admission verifier is required");
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  return WithTransactionRetry(*impl_, [&]() -> PreparedDispatch {
    if (!ValidIdentifier(worker_id, 128))
      throw ExecutionError("dispatch worker identity is invalid");
    int64_t now_utc_ns = impl_->AuthoritativeNowUtcNs();

    Transaction transaction(impl_->connection.get(), &impl_->state);
    impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    impl_->Execute(
        "LOCK TABLE execution.journal_heads IN SHARE ROW EXCLUSIVE MODE",
        {},
        PGRES_COMMAND_OK);

    auto stored = impl_->Execute(
        "SELECT client_order_id,command_sha256,route_permission_sha256,"
        "risk_authorization_sha256,status,fencing_epoch,proposal_json,"
        "permission_json,authorization_json,journal_sequence,dispatch_attempts "
        "FROM execution.orders "
        "WHERE proposal_id=$1 FOR UPDATE",
        {command.proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(stored.get()) != 1)
      throw ExecutionError("committed order not found for dispatch");
    const std::string stored_client_id = Column(stored.get(), 0, 0);
    const std::string stored_command_sha = Column(stored.get(), 0, 1);
    const std::string stored_route_sha = Column(stored.get(), 0, 2);
    const std::string stored_risk_sha = Column(stored.get(), 0, 3);
    const std::string stored_status = Column(stored.get(), 0, 4);
    const uint64_t stored_fencing = U64(stored.get(), 0, 5);
    const OrderProposal stored_proposal = ProposalFromJson(
        ParseStoredJson(Column(stored.get(), 0, 6), "proposal"));
    const RoutePermission stored_permission = PermissionFromJson(
        ParseStoredJson(Column(stored.get(), 0, 7), "permission"));
    const RiskAuthorization stored_authorization = AuthorizationFromJson(
        ParseStoredJson(Column(stored.get(), 0, 8), "authorization"));

    if (stored_route_sha.empty() || stored_risk_sha.empty() ||
        stored_command_sha != OrderProposalDigest(stored_proposal) ||
        stored_route_sha != RoutePermissionDigest(stored_permission) ||
        stored_risk_sha != RiskAuthorizationDigest(stored_authorization) ||
        stored_proposal.proposal_id != command.proposal_id ||
        stored_proposal.client_order_id != stored_client_id ||
        stored_proposal.instrument_resolution_proof_sha256.empty() ||
        stored_permission.legal_entity.empty() ||
        OrderProposalDigest(proposal) != stored_command_sha ||
        RoutePermissionDigest(permission) != stored_route_sha ||
        command.client_order_id != stored_client_id ||
        command.command_sha256 != stored_command_sha ||
        command.route_permission_sha256 != stored_route_sha ||
        command.risk_authorization_sha256 != stored_risk_sha ||
        command.fencing_epoch != stored_fencing ||
        stored_fencing != stored_permission.fencing_epoch ||
        stored_status != "COMMITTED")
      throw ExecutionError(
          "dispatch identity does not match committed order authorization");
    ValidateOrderProposal(stored_proposal, now_utc_ns);
    ValidatePermission(stored_permission, stored_proposal, now_utc_ns);
    ValidateAuthorization(
        stored_authorization, stored_proposal, stored_permission, now_utc_ns);
    std::string verification_error;
    if (!admission->VerifyAdmission(stored_permission,
                                    stored_authorization,
                                    stored_proposal,
                                    now_utc_ns,
                                    &verification_error))
      throw ExecutionError("stored order admission verification failed");
    impl_->LockAndValidateOutboxAndReservation(command.proposal_id,
                                               stored_client_id,
                                               stored_command_sha,
                                               stored_route_sha,
                                               stored_risk_sha,
                                               stored_fencing,
                                               U64(stored.get(), 0, 9),
                                               U64(stored.get(), 0, 10),
                                               "COMMITTED",
                                               stored_proposal,
                                               stored_permission,
                                               stored_authorization,
                                               now_utc_ns,
                                               true,
                                               0);
    impl_->LockAndValidateRiskConsumption(
        command.proposal_id, stored_command_sha, stored_authorization);

    now_utc_ns = impl_->AuthoritativeNowUtcNs();
    ValidateOrderProposal(stored_proposal, now_utc_ns);
    ValidatePermission(stored_permission, stored_proposal, now_utc_ns);
    ValidateAuthorization(
        stored_authorization, stored_proposal, stored_permission, now_utc_ns);
    if (!admission->VerifyAdmission(stored_permission,
                                    stored_authorization,
                                    stored_proposal,
                                    now_utc_ns,
                                    &verification_error))
      throw ExecutionError("post-lock order admission verification failed");
    impl_->LockAndValidateOutboxAndReservation(command.proposal_id,
                                               stored_client_id,
                                               stored_command_sha,
                                               stored_route_sha,
                                               stored_risk_sha,
                                               stored_fencing,
                                               U64(stored.get(), 0, 9),
                                               U64(stored.get(), 0, 10),
                                               "COMMITTED",
                                               stored_proposal,
                                               stored_permission,
                                               stored_authorization,
                                               now_utc_ns,
                                               true,
                                               0);
    const std::string attempt_id = "attempt-" + RandomHex(16);
    const std::string recovery_token = "recovery-" + RandomHex(32);
    const std::string recovery_hash = quant::Sha256Hex(recovery_token);
    const int64_t lease_expiry = now_utc_ns + impl_->dispatch_lease_duration_ns;
    auto updated = impl_->Execute(
        "UPDATE execution.outbox SET status='DISPATCHING',"
        "dispatch_attempts=dispatch_attempts+1,worker_id=$1,updated_at_utc_ns=$"
        "2,"
        "dispatch_attempt_id=$11,recovery_token_sha256=$12,"
        "lease_expires_at_utc_ns=$13,heartbeat_at_utc_ns=$14 "
        "WHERE proposal_id=$3 AND status='COMMITTED' AND command_sha256=$4 "
        "AND route_permission_sha256=$5 AND risk_authorization_sha256=$6 "
        "AND client_order_id=$7 AND fencing_epoch=$8 "
        "AND journal_sequence=$9 AND dispatch_attempts=$10 "
        "RETURNING dispatch_attempts",
        {worker_id,
         std::to_string(now_utc_ns),
         command.proposal_id,
         command.command_sha256,
         stored_route_sha,
         stored_risk_sha,
         stored_client_id,
         std::to_string(stored_fencing),
         std::to_string(U64(stored.get(), 0, 9)),
         std::to_string(U64(stored.get(), 0, 10)),
         attempt_id,
         recovery_hash,
         std::to_string(lease_expiry),
         std::to_string(now_utc_ns)},
        PGRES_TUPLES_OK);
    if (PQntuples(updated.get()) != 1)
      throw ExecutionError("only a committed command can begin one dispatch");
    const uint64_t attempts = U64(updated.get(), 0, 0);
    auto order_updated = impl_->Execute(
        "UPDATE execution.orders SET status='DISPATCHING',dispatch_attempts=$1,"
        "updated_at_utc_ns=$2 WHERE proposal_id=$3 AND status='COMMITTED' "
        "AND command_sha256=$4 AND route_permission_sha256=$5 "
        "AND risk_authorization_sha256=$6 AND client_order_id=$7",
        {std::to_string(attempts),
         std::to_string(now_utc_ns),
         command.proposal_id,
         stored_command_sha,
         stored_route_sha,
         stored_risk_sha,
         stored_client_id},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(order_updated.get())) != "1")
      throw ExecutionError("order projection dispatch transition failed");
    Json::Object payload = ProposalJson(stored_proposal);
    payload["worker_id"] = Json::String(worker_id);
    payload["dispatch_attempt"] = Json::UInteger(attempts);
    payload["dispatch_attempt_id"] = Json::String(attempt_id);
    payload["lease_expires_at_utc_ns"] = Json::Integer(lease_expiry);
    payload["fencing_epoch"] = Json::UInteger(stored_permission.fencing_epoch);
    impl_->AppendEvent(
        command.proposal_id, "DISPATCH_STARTED", payload, now_utc_ns);
    impl_->VerifyProjectionInTransaction();
    transaction.Commit();
    PreparedDispatch prepared;
    prepared.command = CommittedOrder{stored_proposal.proposal_id,
                                      stored_client_id,
                                      stored_command_sha,
                                      stored_route_sha,
                                      stored_risk_sha,
                                      "DISPATCHING",
                                      U64(stored.get(), 0, 9),
                                      stored_fencing,
                                      attempts,
                                      "",
                                      "",
                                      "",
                                      "",
                                      0,
                                      0,
                                      ""};
    prepared.command.dispatch_attempt_id = attempt_id;
    prepared.command.recovery_token = recovery_token;
    prepared.command.lease_expires_at_utc_ns = lease_expiry;
    prepared.proposal = stored_proposal;
    prepared.permission = stored_permission;
    prepared.authorization = stored_authorization;
    return prepared;
  });
}

CommittedOrder PostgresExecutionStore::CompleteDispatch(
    const CommittedOrder& command, const TransportResult& input_result) {
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  return WithTransactionRetry(*impl_, [&]() -> CommittedOrder {
    TransportResult result = input_result;
    SanitizeTransportEvidence(&result);
    int64_t now_utc_ns = impl_->AuthoritativeNowUtcNs();
    std::string status;
    switch (result.outcome) {
      case TransportResult::Outcome::kAcknowledged:
        status = "ACKNOWLEDGED";
        break;
      case TransportResult::Outcome::kRejected:
        status = "REJECTED";
        break;
      case TransportResult::Outcome::kAmbiguous:
        status = "UNKNOWN";
        break;
      default:
        throw ExecutionError("transport outcome normalization failure");
    }
    Json raw_evidence;
    std::string evidence_error;
    if (!Json::Parse(result.raw_evidence_json, &raw_evidence, &evidence_error))
      throw ExecutionError("sanitized transport evidence is invalid");
    Transaction transaction(impl_->connection.get(), &impl_->state);
    impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    impl_->Execute(
        "LOCK TABLE execution.journal_heads IN SHARE ROW EXCLUSIVE MODE",
        {},
        PGRES_COMMAND_OK);

    auto stored = impl_->Execute(
        "SELECT client_order_id,command_sha256,route_permission_sha256,"
        "risk_authorization_sha256,status,fencing_epoch,journal_sequence,"
        "dispatch_attempts,proposal_json,permission_json,authorization_json "
        "FROM execution.orders WHERE proposal_id=$1 FOR UPDATE",
        {command.proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(stored.get()) != 1)
      throw ExecutionError("dispatching order record missing at completion");
    const OrderProposal stored_proposal = ProposalFromJson(
        ParseStoredJson(Column(stored.get(), 0, 8), "proposal"));
    const RoutePermission stored_permission = PermissionFromJson(
        ParseStoredJson(Column(stored.get(), 0, 9), "permission"));
    const RiskAuthorization stored_authorization = AuthorizationFromJson(
        ParseStoredJson(Column(stored.get(), 0, 10), "authorization"));
    if (Column(stored.get(), 0, 0) != command.client_order_id ||
        Column(stored.get(), 0, 1) != command.command_sha256 ||
        Column(stored.get(), 0, 2) != command.route_permission_sha256 ||
        Column(stored.get(), 0, 3) != command.risk_authorization_sha256 ||
        Column(stored.get(), 0, 4) != "DISPATCHING" ||
        U64(stored.get(), 0, 5) != command.fencing_epoch ||
        U64(stored.get(), 0, 6) != command.journal_sequence ||
        U64(stored.get(), 0, 7) != command.dispatch_attempts ||
        command.dispatch_attempts == 0 ||
        OrderProposalDigest(stored_proposal) != command.command_sha256 ||
        RoutePermissionDigest(stored_permission) !=
            command.route_permission_sha256 ||
        RiskAuthorizationDigest(stored_authorization) !=
            command.risk_authorization_sha256)
      throw ExecutionError(
          "completion identity does not match dispatching order");
    impl_->LockAndValidateOutboxAndReservation(
        command.proposal_id,
        command.client_order_id,
        command.command_sha256,
        command.route_permission_sha256,
        command.risk_authorization_sha256,
        command.fencing_epoch,
        command.journal_sequence,
        command.dispatch_attempts,
        "DISPATCHING",
        stored_proposal,
        stored_permission,
        stored_authorization,
        now_utc_ns,
        false,
        0);
    impl_->LockAndValidateRiskConsumption(
        command.proposal_id, command.command_sha256, stored_authorization);

    now_utc_ns = impl_->AuthoritativeNowUtcNs();
    auto lease = impl_->Execute(
        "SELECT "
        "dispatch_attempt_id,recovery_token_sha256,lease_expires_at_utc_ns,"
        "heartbeat_at_utc_ns FROM execution.outbox WHERE proposal_id=$1 FOR "
        "UPDATE",
        {command.proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(lease.get()) != 1 ||
        Column(lease.get(), 0, 0) != command.dispatch_attempt_id ||
        command.dispatch_attempt_id.empty() || command.recovery_token.empty() ||
        Column(lease.get(), 0, 1) != quant::Sha256Hex(command.recovery_token) ||
        I64(lease.get(), 0, 2) <= now_utc_ns ||
        I64(lease.get(), 0, 3) > now_utc_ns)
      throw ExecutionError(
          "dispatch completion is fenced by an invalid or expired lease");
    const std::vector<std::string> identity = {
        command.proposal_id,
        std::to_string(command.dispatch_attempts),
        command.client_order_id,
        command.command_sha256,
        command.route_permission_sha256,
        command.risk_authorization_sha256,
        std::to_string(command.fencing_epoch),
        std::to_string(command.journal_sequence)};
    auto updated = impl_->Execute(
        "UPDATE execution.outbox SET status=$1,updated_at_utc_ns=$2,"
        "recovery_token_sha256=NULL,lease_expires_at_utc_ns=NULL,"
        "heartbeat_at_utc_ns=$2 "
        "WHERE proposal_id=$3 AND status='DISPATCHING' AND "
        "dispatch_attempts=$4 "
        "AND client_order_id=$5 AND command_sha256=$6 "
        "AND route_permission_sha256=$7 AND risk_authorization_sha256=$8 "
        "AND fencing_epoch=$9 AND journal_sequence=$10",
        {status,
         std::to_string(now_utc_ns),
         identity[0],
         identity[1],
         identity[2],
         identity[3],
         identity[4],
         identity[5],
         identity[6],
         identity[7]},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(updated.get())) != "1")
      throw ExecutionError("stale dispatch completion was rejected");
    auto order_updated = impl_->Execute(
        "UPDATE execution.orders SET status=$1,broker_order_id=$2,"
        "external_correlation_id=$3,updated_at_utc_ns=$4 WHERE proposal_id=$5 "
        "AND status='DISPATCHING' AND dispatch_attempts=$6 AND "
        "client_order_id=$7 "
        "AND command_sha256=$8 AND route_permission_sha256=$9 "
        "AND risk_authorization_sha256=$10 AND fencing_epoch=$11 "
        "AND journal_sequence=$12",
        {status,
         result.outcome == TransportResult::Outcome::kAcknowledged
             ? result.broker_order_id
             : "",
         result.external_correlation_id,
         std::to_string(now_utc_ns),
         identity[0],
         identity[1],
         identity[2],
         identity[3],
         identity[4],
         identity[5],
         identity[6],
         identity[7]},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(order_updated.get())) != "1")
      throw ExecutionError("order projection completion transition failed");
    if (result.outcome == TransportResult::Outcome::kRejected) {
      auto released = impl_->Execute(
          "UPDATE execution.reservations SET status='RELEASED',"
          "remaining_cash_paise=0,remaining_quantity=0 "
          "WHERE proposal_id=$1 AND authorization_id=$2 AND status='RESERVED' "
          "AND reserved_cash_paise=$3 AND account_id=$4 AND legal_entity=$5 "
          "AND broker=$6 AND venue=$7 AND segment=$8 AND currency=$9 "
          "AND route_permission_sha256=$10",
          {command.proposal_id,
           stored_authorization.authorization_id,
           std::to_string(stored_authorization.reservation_cash_paise),
           stored_permission.account_id,
           stored_permission.legal_entity,
           stored_permission.broker,
           stored_permission.venue,
           stored_permission.segment,
           stored_proposal.currency,
           command.route_permission_sha256},
          PGRES_COMMAND_OK);
      if (std::string(PQcmdTuples(released.get())) != "1")
        throw ExecutionError("reservation release transition failed");
    }
    Json::Object payload;
    payload["proposal_id"] = Json::String(command.proposal_id);
    payload["status"] = Json::String(status);
    payload["reason_code"] = Json::String(result.reason_code);
    payload["broker_order_id"] = Json::String(result.broker_order_id);
    payload["external_correlation_id"] =
        Json::String(result.external_correlation_id);
    payload["raw_evidence"] = raw_evidence;
    payload["dispatch_attempt"] = Json::UInteger(command.dispatch_attempts);
    payload["dispatch_attempt_id"] = Json::String(command.dispatch_attempt_id);
    impl_->AppendEvent(
        command.proposal_id, "DISPATCH_" + status, payload, now_utc_ns);
    impl_->VerifyProjectionInTransaction();
    transaction.Commit();
    CommittedOrder completed = command;
    completed.status = status;
    completed.broker_order_id =
        status == "ACKNOWLEDGED" ? result.broker_order_id : "";
    completed.external_correlation_id = result.external_correlation_id;
    completed.recovery_token.clear();
    completed.lease_expires_at_utc_ns = 0;
    return completed;
  });
}

CommittedOrder PostgresExecutionStore::HeartbeatDispatch(
    const CommittedOrder& command, const std::string& worker_id) {
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  return WithTransactionRetry(*impl_, [&]() -> CommittedOrder {
    if (!ValidIdentifier(command.proposal_id, 128) ||
        !ValidIdentifier(worker_id, 128) ||
        command.dispatch_attempt_id.empty() || command.recovery_token.empty())
      throw ExecutionError("dispatch heartbeat identity is invalid");
    int64_t now_utc_ns = impl_->AuthoritativeNowUtcNs();
    Transaction transaction(impl_->connection.get(), &impl_->state);
    impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    auto lease = impl_->Execute(
        "SELECT worker_id,dispatch_attempt_id,recovery_token_sha256,"
        "lease_expires_at_utc_ns,heartbeat_at_utc_ns FROM execution.outbox "
        "WHERE proposal_id=$1 AND status='DISPATCHING' FOR UPDATE",
        {command.proposal_id},
        PGRES_TUPLES_OK);
    now_utc_ns = impl_->AuthoritativeNowUtcNs();
    if (PQntuples(lease.get()) != 1 || Column(lease.get(), 0, 0) != worker_id ||
        Column(lease.get(), 0, 1) != command.dispatch_attempt_id ||
        Column(lease.get(), 0, 2) != quant::Sha256Hex(command.recovery_token) ||
        I64(lease.get(), 0, 3) <= now_utc_ns ||
        I64(lease.get(), 0, 4) > now_utc_ns)
      throw ExecutionError(
          "dispatch heartbeat is fenced by an invalid or expired lease");
    const int64_t new_expiry = now_utc_ns + impl_->dispatch_lease_duration_ns;
    auto updated = impl_->Execute(
        "UPDATE execution.outbox SET lease_expires_at_utc_ns=$1,"
        "heartbeat_at_utc_ns=$2,updated_at_utc_ns=$2 WHERE proposal_id=$3 "
        "AND status='DISPATCHING' AND dispatch_attempt_id=$4 "
        "AND recovery_token_sha256=$5 AND worker_id=$6",
        {std::to_string(new_expiry),
         std::to_string(now_utc_ns),
         command.proposal_id,
         command.dispatch_attempt_id,
         quant::Sha256Hex(command.recovery_token),
         worker_id},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(updated.get())) != "1")
      throw ExecutionError("dispatch heartbeat transition failed");
    transaction.Commit();
    CommittedOrder renewed = command;
    renewed.lease_expires_at_utc_ns = new_expiry;
    return renewed;
  });
}

CommittedOrder PostgresExecutionStore::RecoverAbandonedDispatch(
    const std::string& proposal_id, const std::string& worker_id) {
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  return WithTransactionRetry(*impl_, [&]() -> CommittedOrder {
    if (!ValidIdentifier(proposal_id, 128) || !ValidIdentifier(worker_id, 128))
      throw ExecutionError("dispatch recovery identity is invalid");
    int64_t now_utc_ns = impl_->AuthoritativeNowUtcNs();
    Transaction transaction(impl_->connection.get(), &impl_->state);
    impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    impl_->Execute(
        "LOCK TABLE execution.journal_heads IN SHARE ROW EXCLUSIVE MODE",
        {},
        PGRES_COMMAND_OK);
    auto abandoned = impl_->Execute(
        "SELECT "
        "o.status,x.status,x.dispatch_attempts,x.lease_expires_at_utc_ns,"
        "x.worker_id,x.dispatch_attempt_id FROM execution.orders o "
        "JOIN execution.outbox x USING(proposal_id) WHERE proposal_id=$1 FOR "
        "UPDATE",
        {proposal_id},
        PGRES_TUPLES_OK);
    now_utc_ns = impl_->AuthoritativeNowUtcNs();
    if (PQntuples(abandoned.get()) != 1 ||
        Column(abandoned.get(), 0, 0) != "DISPATCHING" ||
        Column(abandoned.get(), 0, 1) != "DISPATCHING" ||
        U64(abandoned.get(), 0, 2) == 0 ||
        I64(abandoned.get(), 0, 3) > now_utc_ns)
      throw ExecutionError(
          "only an expired DISPATCHING lease can be recovered");
    impl_->VerifyProjectionInTransaction();
    const std::string attempt_id = Column(abandoned.get(), 0, 5);
    const uint64_t attempts = U64(abandoned.get(), 0, 2);
    auto outbox_updated = impl_->Execute(
        "UPDATE execution.outbox SET status='UNKNOWN',worker_id=$1,"
        "updated_at_utc_ns=$2,heartbeat_at_utc_ns=$2,recovery_token_sha256="
        "NULL,"
        "lease_expires_at_utc_ns=NULL WHERE proposal_id=$3 AND "
        "status='DISPATCHING' "
        "AND dispatch_attempt_id=$4 AND dispatch_attempts=$5",
        {worker_id,
         std::to_string(now_utc_ns),
         proposal_id,
         attempt_id,
         std::to_string(attempts)},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(outbox_updated.get())) != "1")
      throw ExecutionError("abandoned outbox recovery transition failed");
    auto order_updated = impl_->Execute(
        "UPDATE execution.orders SET status='UNKNOWN',updated_at_utc_ns=$1 "
        "WHERE proposal_id=$2 AND status='DISPATCHING' AND "
        "dispatch_attempts=$3",
        {std::to_string(now_utc_ns), proposal_id, std::to_string(attempts)},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(order_updated.get())) != "1")
      throw ExecutionError("abandoned order recovery transition failed");
    Json::Object payload;
    payload["proposal_id"] = Json::String(proposal_id);
    payload["status"] = Json::String("UNKNOWN");
    payload["reason_code"] =
        Json::String("DISPATCH_LEASE_EXPIRED_RECONCILIATION_REQUIRED");
    payload["broker_order_id"] = Json::String("");
    payload["external_correlation_id"] = Json::String("");
    payload["raw_evidence"] = Json::ObjectValue({
        {"dispatch_attempt_id", Json::String(attempt_id)},
        {"previous_worker_id", Json::String(Column(abandoned.get(), 0, 4))},
        {"recovery", Json::String("lease_expired_no_blind_resubmission")},
        {"recovery_worker_id", Json::String(worker_id)},
    });
    payload["dispatch_attempt"] = Json::UInteger(attempts);
    payload["dispatch_attempt_id"] = Json::String(attempt_id);
    impl_->AppendEvent(proposal_id, "DISPATCH_UNKNOWN", payload, now_utc_ns);
    impl_->VerifyProjectionInTransaction();
    auto recovered = impl_->ReadCommittedOrder(proposal_id);
    if (!recovered.has_value() || recovered->status != "UNKNOWN")
      throw ExecutionError("recovered dispatch projection is inconsistent");
    transaction.Commit();
    return *recovered;
  });
}

CommittedOrder PostgresExecutionStore::ExpireUndispatchedOrder(
    const std::string& proposal_id) {
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  return WithTransactionRetry(*impl_, [&]() -> CommittedOrder {
    if (!ValidIdentifier(proposal_id, 128))
      throw ExecutionError("expiry proposal identifier is invalid");
    Transaction transaction(impl_->connection.get(), &impl_->state);
    impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    impl_->Execute(
        "LOCK TABLE execution.journal_heads IN SHARE ROW EXCLUSIVE MODE",
        {},
        PGRES_COMMAND_OK);
    auto stored = impl_->Execute(
        "SELECT client_order_id,command_sha256,route_permission_sha256,"
        "risk_authorization_sha256,status,execution_status,fencing_epoch,"
        "journal_sequence,dispatch_attempts,proposal_json,permission_json,"
        "authorization_json FROM execution.orders WHERE proposal_id=$1 FOR "
        "UPDATE",
        {proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(stored.get()) != 1)
      throw ExecutionError("committed order not found for expiry");
    const OrderProposal proposal = ProposalFromJson(
        ParseStoredJson(Column(stored.get(), 0, 9), "proposal"));
    const RoutePermission permission = PermissionFromJson(
        ParseStoredJson(Column(stored.get(), 0, 10), "permission"));
    const RiskAuthorization authorization = AuthorizationFromJson(
        ParseStoredJson(Column(stored.get(), 0, 11), "authorization"));
    if (Column(stored.get(), 0, 4) != "COMMITTED" ||
        Column(stored.get(), 0, 5) != "UNFILLED" ||
        U64(stored.get(), 0, 8) != 0 ||
        OrderProposalDigest(proposal) != Column(stored.get(), 0, 1) ||
        RoutePermissionDigest(permission) != Column(stored.get(), 0, 2) ||
        RiskAuthorizationDigest(authorization) != Column(stored.get(), 0, 3))
      throw ExecutionError(
          "only an unfilled never-dispatched order can expire");
    const int64_t now_utc_ns = impl_->AuthoritativeNowUtcNs();
    if (proposal.expires_at_utc_ns > now_utc_ns &&
        permission.expires_at_utc_ns > now_utc_ns &&
        authorization.expires_at_utc_ns > now_utc_ns)
      throw ExecutionError("order and its authorities have not expired");
    impl_->LockAndValidateOutboxAndReservation(proposal_id,
                                               Column(stored.get(), 0, 0),
                                               Column(stored.get(), 0, 1),
                                               Column(stored.get(), 0, 2),
                                               Column(stored.get(), 0, 3),
                                               U64(stored.get(), 0, 6),
                                               U64(stored.get(), 0, 7),
                                               U64(stored.get(), 0, 8),
                                               "COMMITTED",
                                               proposal,
                                               permission,
                                               authorization,
                                               now_utc_ns,
                                               false,
                                               0);
    impl_->LockAndValidateRiskConsumption(
        proposal_id, Column(stored.get(), 0, 1), authorization);
    impl_->VerifyProjectionInTransaction();
    auto outbox_updated = impl_->Execute(
        "UPDATE execution.outbox SET status='EXPIRED',updated_at_utc_ns=$1 "
        "WHERE proposal_id=$2 AND status='COMMITTED' AND dispatch_attempts=0",
        {std::to_string(now_utc_ns), proposal_id},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(outbox_updated.get())) != "1")
      throw ExecutionError("outbox expiry transition failed");
    auto order_updated = impl_->Execute(
        "UPDATE execution.orders SET status='EXPIRED',updated_at_utc_ns=$1 "
        "WHERE proposal_id=$2 AND status='COMMITTED' AND dispatch_attempts=0",
        {std::to_string(now_utc_ns), proposal_id},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(order_updated.get())) != "1")
      throw ExecutionError("order expiry transition failed");
    auto released = impl_->Execute(
        "UPDATE execution.reservations SET status='RELEASED',"
        "remaining_cash_paise=0,remaining_quantity=0 WHERE proposal_id=$1 "
        "AND status='RESERVED'",
        {proposal_id},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(released.get())) != "1")
      throw ExecutionError("expiry reservation release failed");
    Json::Object payload;
    payload["proposal_id"] = Json::String(proposal_id);
    payload["status"] = Json::String("EXPIRED");
    payload["reason_code"] = Json::String("ORDER_OR_AUTHORITY_EXPIRED");
    payload["broker_order_id"] = Json::String("");
    payload["external_correlation_id"] = Json::String("");
    payload["raw_evidence"] = Json::ObjectValue({
        {"transition", Json::String("never_dispatched_expiry")},
    });
    payload["dispatch_attempt"] = Json::UInteger(0);
    payload["dispatch_attempt_id"] = Json::String("");
    impl_->AppendEvent(proposal_id, "ORDER_EXPIRED", payload, now_utc_ns);
    impl_->VerifyProjectionInTransaction();
    auto expired = impl_->ReadCommittedOrder(proposal_id);
    if (!expired.has_value() || expired->status != "EXPIRED" ||
        expired->execution_status != "UNFILLED")
      throw ExecutionError("expiry projection reconstruction failed");
    transaction.Commit();
    return *expired;
  });
}

ExecutionIngestResult PostgresExecutionStore::IngestBrokerExecution(
    const BrokerExecutionEvidence& evidence,
    const BrokerExecutionVerifier& verifier) {
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  return WithTransactionRetry(*impl_, [&]() -> ExecutionIngestResult {
    if (!ValidIdentifier(evidence.broker, 256) ||
        !ValidIdentifier(evidence.execution_id, 256) ||
        !ValidIdentifier(evidence.proposal_id, 128))
      throw ExecutionError("broker execution routing identity is invalid");
    int64_t now_utc_ns = impl_->AuthoritativeNowUtcNs();
    Transaction transaction(impl_->connection.get(), &impl_->state);
    impl_->Execute("BEGIN ISOLATION LEVEL SERIALIZABLE", {}, PGRES_COMMAND_OK);
    impl_->Execute(
        "LOCK TABLE execution.journal_heads IN SHARE ROW EXCLUSIVE MODE",
        {},
        PGRES_COMMAND_OK);
    auto stored = impl_->Execute(
        "SELECT proposal_json,permission_json,authorization_json,status,"
        "execution_status,filled_quantity,average_fill_price_paise,"
        "dispatch_attempts,command_sha256,route_permission_sha256,"
        "risk_authorization_sha256,client_order_id,journal_sequence,fencing_"
        "epoch "
        "FROM execution.orders WHERE proposal_id=$1 FOR UPDATE",
        {evidence.proposal_id},
        PGRES_TUPLES_OK);
    if (PQntuples(stored.get()) != 1)
      throw ExecutionError("broker fill order does not exist");
    const OrderProposal proposal = ProposalFromJson(
        ParseStoredJson(Column(stored.get(), 0, 0), "proposal"));
    const RoutePermission permission = PermissionFromJson(
        ParseStoredJson(Column(stored.get(), 0, 1), "permission"));
    const RiskAuthorization authorization = AuthorizationFromJson(
        ParseStoredJson(Column(stored.get(), 0, 2), "authorization"));
    const std::string route_status = Column(stored.get(), 0, 3);
    if ((route_status != "ACKNOWLEDGED" && route_status != "UNKNOWN") ||
        proposal.proposal_id != evidence.proposal_id ||
        OrderProposalDigest(proposal) != Column(stored.get(), 0, 8) ||
        RoutePermissionDigest(permission) != Column(stored.get(), 0, 9) ||
        RiskAuthorizationDigest(authorization) != Column(stored.get(), 0, 10))
      throw ExecutionError("broker fill is not valid for the stored order");

    impl_->VerifyProjectionInTransaction();
    const auto validate_projections = [&]() {
      impl_->LockAndValidateOutboxAndReservation(evidence.proposal_id,
                                                 Column(stored.get(), 0, 11),
                                                 Column(stored.get(), 0, 8),
                                                 Column(stored.get(), 0, 9),
                                                 Column(stored.get(), 0, 10),
                                                 U64(stored.get(), 0, 13),
                                                 U64(stored.get(), 0, 12),
                                                 U64(stored.get(), 0, 7),
                                                 route_status,
                                                 proposal,
                                                 permission,
                                                 authorization,
                                                 now_utc_ns,
                                                 false,
                                                 1);
      impl_->LockAndValidateRiskConsumption(
          evidence.proposal_id, Column(stored.get(), 0, 8), authorization);
    };

    auto duplicate = impl_->Execute(
        "SELECT COUNT(*) FROM execution.execution_ids WHERE broker=$1 AND "
        "execution_id=$2",
        {evidence.broker, evidence.execution_id},
        PGRES_TUPLES_OK);
    if (U64(duplicate.get(), 0, 0) != 0) {
      auto persisted =
          impl_->LoadStoredExecution(evidence.broker, evidence.execution_id);
      const auto revalidated = impl_->AuthenticateEvidence(
          persisted.evidence, proposal, permission, verifier);
      if (revalidated.verifier_id != persisted.verifier_id ||
          Text(accounting::BrokerFillJson(revalidated.fill)) !=
              Text(accounting::BrokerFillJson(persisted.entry.fill)))
        throw ExecutionError(
            "persisted execution evidence failed revalidation");
      validate_projections();
      if (persisted.evidence.proposal_id != evidence.proposal_id ||
          persisted.evidence.raw_evidence_json != evidence.raw_evidence_json)
        throw ExecutionError(
            "broker execution ID was reused with conflicting evidence");
      auto order = impl_->ReadCommittedOrder(evidence.proposal_id);
      if (!order.has_value())
        throw ExecutionError("duplicate fill has no order projection");
      transaction.Commit();
      return {accounting::IngestStatus::kDuplicate, persisted.entry, *order};
    }

    const auto verified =
        impl_->AuthenticateEvidence(evidence, proposal, permission, verifier);
    const accounting::BrokerFill& fill = verified.fill;
    if (fill.recorded_at_utc_ns > now_utc_ns)
      throw ExecutionError("broker fill recording time is in the future");
    accounting::AccountingEntry entry;
    std::string build_error;
    if (!accounting::BuildAccountingEntry(fill, &entry, &build_error) ||
        !accounting::ValidateAccountingEntry(entry, &build_error))
      throw ExecutionError("verified fill or accounting entry is invalid");
    validate_projections();

    int64_t previous_filled = 0;
    int64_t previous_gross = 0;
    const auto previous_reservation = impl_->ReconstructReservation(
        proposal, permission, authorization, &previous_filled, &previous_gross);
    financial_lifecycle::Reservation next_reservation;
    if (!financial_lifecycle::ApplyFill(previous_reservation,
                                        fill.side,
                                        proposal.quantity,
                                        previous_filled,
                                        fill,
                                        &next_reservation,
                                        &build_error))
      throw ExecutionError("fill violates reservation lifecycle: " +
                           build_error);
    if (fill.quantity > std::numeric_limits<int64_t>::max() - previous_filled ||
        entry.gross_paise >
            std::numeric_limits<int64_t>::max() - previous_gross)
      throw ExecutionError("cumulative fill totals overflow signed 64-bit");
    const int64_t filled = previous_filled + fill.quantity;
    const int64_t total_gross = previous_gross + entry.gross_paise;
    const std::string new_average =
        std::to_string(total_gross) + "/" + std::to_string(filled);
    const std::string new_execution_status =
        filled == proposal.quantity ? "FILLED" : "PARTIALLY_FILLED";

    now_utc_ns = impl_->AuthoritativeNowUtcNs();

    impl_->Execute(
        "INSERT INTO execution.accounting_entries(entry_id,broker,execution_id,"
        "proposal_id,fill_sha256,gross_paise,fill_json,entry_sha256,created_at_"
        "utc_ns) "
        "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
        {entry.entry_id,
         fill.broker,
         fill.execution_id,
         fill.proposal_id,
         entry.fill_sha256,
         std::to_string(entry.gross_paise),
         Text(accounting::BrokerFillJson(fill)),
         entry.entry_sha256,
         std::to_string(fill.recorded_at_utc_ns)},
        PGRES_COMMAND_OK);
    impl_->Execute(
        "INSERT INTO execution.execution_ids(broker,execution_id,proposal_id,"
        "created_at_utc_ns,fill_sha256,entry_id) VALUES($1,$2,$3,$4,$5,$6)",
        {fill.broker,
         fill.execution_id,
         fill.proposal_id,
         std::to_string(fill.recorded_at_utc_ns),
         entry.fill_sha256,
         entry.entry_id},
        PGRES_COMMAND_OK);
    impl_->Execute(
        "INSERT INTO execution.broker_execution_evidence(entry_id,"
        "raw_evidence_json,raw_evidence_sha256,verifier_id) "
        "VALUES($1,$2,$3,$4)",
        {entry.entry_id,
         evidence.raw_evidence_json,
         fill.raw_evidence_sha256,
         verified.verifier_id},
        PGRES_COMMAND_OK);
    for (size_t i = 0; i < entry.postings.size(); ++i) {
      const auto& posting = entry.postings[i];
      impl_->Execute(
          "INSERT INTO "
          "execution.accounting_postings(entry_id,ordinal,posting_id,"
          "role,account,unit_kind,unit,posting_type,amount) "
          "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
          {entry.entry_id,
           std::to_string(i),
           posting.posting_id,
           posting.role,
           posting.account,
           accounting::UnitKindName(posting.unit_kind),
           posting.unit,
           accounting::PostingTypeName(posting.type),
           std::to_string(posting.amount)},
          PGRES_COMMAND_OK);
    }
    auto reservation_updated = impl_->Execute(
        "UPDATE execution.reservations SET remaining_cash_paise=$1,"
        "remaining_quantity=$2,status=$3 WHERE proposal_id=$4 AND "
        "remaining_cash_paise=$5 AND remaining_quantity=$6 AND status=$7",
        {std::to_string(next_reservation.remaining_cash_paise),
         std::to_string(next_reservation.remaining_quantity),
         next_reservation.status,
         fill.proposal_id,
         std::to_string(previous_reservation.remaining_cash_paise),
         std::to_string(previous_reservation.remaining_quantity),
         previous_reservation.status},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(reservation_updated.get())) != "1")
      throw ExecutionError("reservation fill transition failed");
    auto order_updated = impl_->Execute(
        "UPDATE execution.orders SET "
        "filled_quantity=$1,average_fill_price_paise=$2,"
        "execution_status=$3,updated_at_utc_ns=$4 WHERE proposal_id=$5 "
        "AND status IN ('ACKNOWLEDGED','UNKNOWN') AND filled_quantity=$6",
        {std::to_string(filled),
         new_average,
         new_execution_status,
         std::to_string(now_utc_ns),
         fill.proposal_id,
         std::to_string(previous_filled)},
        PGRES_COMMAND_OK);
    if (std::string(PQcmdTuples(order_updated.get())) != "1")
      throw ExecutionError("order fill projection transition failed");

    Json::Object payload;
    payload["proposal_id"] = Json::String(fill.proposal_id);
    payload["fill"] = Json::ObjectValue(accounting::BrokerFillJson(fill));
    payload["fill_sha256"] = Json::String(entry.fill_sha256);
    payload["entry_id"] = Json::String(entry.entry_id);
    payload["entry_sha256"] = Json::String(entry.entry_sha256);
    payload["filled_quantity"] = Json::Integer(filled);
    payload["total_gross_paise"] = Json::Integer(total_gross);
    payload["average_fill_price_paise"] = Json::String(new_average);
    payload["execution_status"] = Json::String(new_execution_status);
    payload["dispatch_attempt"] = Json::UInteger(U64(stored.get(), 0, 7));
    payload["raw_evidence_sha256"] = Json::String(fill.raw_evidence_sha256);
    payload["verifier_id"] = Json::String(verified.verifier_id);
    impl_->AppendEvent(
        fill.proposal_id, "EXECUTION_INGESTED", payload, now_utc_ns);

    (void)impl_->LoadStoredExecution(fill.broker, fill.execution_id);
    validate_projections();
    impl_->VerifyProjectionInTransaction();
    auto order = impl_->ReadCommittedOrder(fill.proposal_id);
    if (!order.has_value() || order->status != route_status ||
        order->execution_status != new_execution_status ||
        order->filled_quantity != filled ||
        order->average_fill_price_paise != new_average)
      throw ExecutionError("fill projection reconstruction failed");
    transaction.Commit();
    return {accounting::IngestStatus::kInserted, entry, *order};
  });
}

void PostgresExecutionStore::Impl::VerifyProjectionInTransaction() {
  Impl* impl_ = this;

  struct Reconstructed {
    CommittedOrder order;
    OrderProposal proposal;
    RoutePermission permission;
    RiskAuthorization authorization;
    financial_lifecycle::Reservation reservation;
    std::string dispatch_attempt_id;
    std::string worker_id;
    int64_t dispatch_lease_expires_at_utc_ns = 0;
    uint64_t aggregate_version = 0;
    int64_t order_quantity = 0;
    int64_t total_gross_paise = 0;
  };
  struct ExpectedExecution {
    std::string proposal_id;
    accounting::AccountingEntry entry;
    std::string verifier_id;
    uint64_t journal_sequence = 0;
  };
  auto events = impl_->Execute(
      "SELECT sequence,aggregate_id,aggregate_version,event_type,payload_json,"
      "event_id,previous_hash,record_hash,recorded_at_utc_ns,hash_version "
      "FROM execution.journal_events ORDER BY sequence",
      {},
      PGRES_TUPLES_OK);
  std::map<std::string, Reconstructed> expected;
  std::map<std::string, std::pair<uint64_t, uint64_t>> aggregate_heads;
  std::set<std::string> event_ids;
  std::map<std::pair<std::string, std::string>, ExpectedExecution>
      expected_executions;
  std::set<std::string> expected_entry_ids;
  uint64_t expected_sequence = 1;
  std::string previous_hash(64, '0');
  uint64_t last_hash_version = 1;
  int64_t last_recorded_at = 0;
  bool v2_started = false;
  for (int row = 0; row < PQntuples(events.get()); ++row) {
    const uint64_t sequence = U64(events.get(), row, 0);
    const std::string id = Column(events.get(), row, 1);
    const uint64_t aggregate_version = U64(events.get(), row, 2);
    const std::string type = Column(events.get(), row, 3);
    const std::string payload_text = Column(events.get(), row, 4);
    const Json payload = ParseStoredJson(payload_text, "event");
    JournalEventEnvelope envelope;
    envelope.sequence = sequence;
    envelope.event_id = Column(events.get(), row, 5);
    envelope.aggregate_id = id;
    envelope.aggregate_version = aggregate_version;
    envelope.event_type = type;
    envelope.payload_json = payload_text;
    envelope.previous_hash = Column(events.get(), row, 6);
    envelope.recorded_at_utc_ns = I64(events.get(), row, 8);
    const uint64_t hash_version = U64(events.get(), row, 9);
    if (sequence != expected_sequence++ ||
        envelope.previous_hash != previous_hash ||
        !event_ids.insert(envelope.event_id).second ||
        Text(payload.object()) != payload_text)
      throw ExecutionError(
          "journal envelope, sequence or canonical JSON mismatch");
    std::string expected_event_id;
    std::string expected_record_hash;
    if (hash_version == 1) {
      if (v2_started)
        throw ExecutionError("journal V1-to-V2 downgrade detected");
      expected_event_id =
          JournalEventIdV1(id, type, payload_text, envelope.recorded_at_utc_ns);
      expected_record_hash = JournalRecordHashV1(envelope);
    } else if (hash_version == 2) {
      v2_started = true;
      expected_event_id =
          JournalEventIdV2(id, type, payload_text, envelope.recorded_at_utc_ns);
      expected_record_hash = JournalRecordHashV2(envelope);
    } else {
      throw ExecutionError("unknown journal hash version");
    }
    if (envelope.event_id != expected_event_id ||
        Column(events.get(), row, 7) != expected_record_hash)
      throw ExecutionError("journal cryptographic hash verification failed");
    previous_hash = expected_record_hash;
    last_hash_version = hash_version;
    last_recorded_at = envelope.recorded_at_utc_ns;
    aggregate_heads[id] = {aggregate_version, sequence};
    auto existing = expected.find(id);
    if (type == "ORDER_COMMITTED") {
      if (existing != expected.end() || aggregate_version != 1)
        throw ExecutionError("duplicate or misplaced order commit event");
      Reconstructed reconstructed;
      reconstructed.order.proposal_id = id;
      const OrderProposal proposal = ProposalFromJson(payload);
      ValidateProposalIdentity(proposal);
      const Json* permission_json = payload.Find("permission");
      const Json* authorization_json = payload.Find("authorization");
      if (permission_json == nullptr || authorization_json == nullptr ||
          permission_json->type() != Json::Type::kObject ||
          authorization_json->type() != Json::Type::kObject)
        throw ExecutionError("order commit authorization payload is missing");
      const RoutePermission permission = PermissionFromJson(*permission_json);
      const RiskAuthorization authorization =
          AuthorizationFromJson(*authorization_json);
      reconstructed.order.client_order_id = proposal.client_order_id;
      reconstructed.order.command_sha256 = OrderProposalDigest(proposal);
      reconstructed.order.route_permission_sha256 =
          RoutePermissionDigest(permission);
      reconstructed.order.risk_authorization_sha256 =
          RiskAuthorizationDigest(authorization);
      reconstructed.order.status = "COMMITTED";
      reconstructed.order.journal_sequence = sequence;
      reconstructed.order.fencing_epoch = permission.fencing_epoch;
      reconstructed.aggregate_version = aggregate_version;
      reconstructed.order_quantity = proposal.quantity;
      reconstructed.proposal = proposal;
      reconstructed.permission = permission;
      reconstructed.authorization = authorization;
      std::string reservation_error;
      if (!financial_lifecycle::InitialReservation(
              proposal.side == "BUY" ? accounting::BrokerFill::Side::kBuy
                                     : accounting::BrokerFill::Side::kSell,
              proposal.quantity,
              authorization.reservation_cash_paise,
              authorization.reservation_sell_quantity,
              &reconstructed.reservation,
              &reservation_error))
        throw ExecutionError("order commit reservation is invalid: " +
                             reservation_error);
      if (proposal.proposal_id != id ||
          JStr(payload, "command_sha256") !=
              reconstructed.order.command_sha256 ||
          authorization.proposal_sha256 != reconstructed.order.command_sha256 ||
          authorization.route_permission_sha256 !=
              reconstructed.order.route_permission_sha256)
        throw ExecutionError("order commit payload identity mismatch");
      expected.emplace(id, std::move(reconstructed));
      continue;
    }
    if (existing == expected.end() ||
        aggregate_version != existing->second.aggregate_version + 1)
      throw ExecutionError("journal aggregate ordering is invalid");
    Reconstructed& reconstructed = existing->second;
    reconstructed.aggregate_version = aggregate_version;
    if (type == "DISPATCH_STARTED") {
      if (reconstructed.order.status != "COMMITTED")
        throw ExecutionError("dispatch start is invalid for order state");
      std::set<std::string> start_keys;
      for (const auto& [key, value] : ProposalJson(reconstructed.proposal)) {
        (void)value;
        start_keys.insert(key);
      }
      start_keys.insert({"worker_id",
                         "dispatch_attempt",
                         "dispatch_attempt_id",
                         "lease_expires_at_utc_ns",
                         "fencing_epoch"});
      RequireExactKeys(payload, start_keys, "dispatch start event");
      ++reconstructed.order.dispatch_attempts;
      if (JUInt(payload, "dispatch_attempt") !=
              reconstructed.order.dispatch_attempts ||
          OrderProposalDigest(ProposalFromJson(payload)) !=
              reconstructed.order.command_sha256 ||
          JUInt(payload, "fencing_epoch") !=
              reconstructed.order.fencing_epoch ||
          !ValidIdentifier(JStr(payload, "worker_id"), 128) ||
          !ValidIdentifier(JStr(payload, "dispatch_attempt_id"), 128) ||
          JInt(payload, "lease_expires_at_utc_ns") <=
              envelope.recorded_at_utc_ns)
        throw ExecutionError("dispatch start payload mismatch");
      reconstructed.worker_id = JStr(payload, "worker_id");
      reconstructed.dispatch_attempt_id = JStr(payload, "dispatch_attempt_id");
      reconstructed.dispatch_lease_expires_at_utc_ns =
          JInt(payload, "lease_expires_at_utc_ns");
      reconstructed.order.status = "DISPATCHING";
      continue;
    }
    if (type == "EXECUTION_INGESTED") {
      if (reconstructed.order.status != "ACKNOWLEDGED" &&
          reconstructed.order.status != "UNKNOWN")
        throw ExecutionError("execution ingestion is invalid for route state");
      static const std::set<std::string> fill_keys = {
          "proposal_id",
          "fill",
          "fill_sha256",
          "entry_id",
          "entry_sha256",
          "filled_quantity",
          "total_gross_paise",
          "average_fill_price_paise",
          "execution_status",
          "dispatch_attempt",
          "raw_evidence_sha256",
          "verifier_id"};
      RequireExactKeys(payload, fill_keys, "execution fill event");
      const Json* fill_json = payload.Find("fill");
      if (fill_json == nullptr)
        throw ExecutionError("execution fill payload is missing");
      accounting::BrokerFill fill;
      std::string fill_error;
      if (!accounting::ParseBrokerFill(*fill_json, &fill, &fill_error))
        throw ExecutionError("execution fill payload is invalid: " +
                             fill_error);
      accounting::AccountingEntry entry;
      if (!accounting::BuildAccountingEntry(fill, &entry, &fill_error) ||
          !accounting::ValidateAccountingEntry(entry, &fill_error) ||
          fill.proposal_id != id || JStr(payload, "proposal_id") != id ||
          JStr(payload, "fill_sha256") != entry.fill_sha256 ||
          JStr(payload, "entry_id") != entry.entry_id ||
          JStr(payload, "entry_sha256") != entry.entry_sha256 ||
          JStr(payload, "raw_evidence_sha256") != fill.raw_evidence_sha256 ||
          !ValidIdentifier(JStr(payload, "verifier_id"), 256) ||
          fill.recorded_at_utc_ns > envelope.recorded_at_utc_ns)
        throw ExecutionError(
            "execution accounting or evidence payload mismatch");
      ValidateFillAgainstOrder(
          fill, reconstructed.proposal, reconstructed.permission);
      const int64_t previous_filled = reconstructed.order.filled_quantity;
      if (previous_filled < 0 ||
          previous_filled > reconstructed.order_quantity ||
          fill.quantity > reconstructed.order_quantity - previous_filled ||
          entry.gross_paise > std::numeric_limits<int64_t>::max() -
                                  reconstructed.total_gross_paise)
        throw ExecutionError(
            "execution fill reconstruction overflows order bounds");
      const int64_t expected_filled = previous_filled + fill.quantity;
      const int64_t expected_gross =
          reconstructed.total_gross_paise + entry.gross_paise;
      const std::string execution_status =
          expected_filled == reconstructed.order_quantity ? "FILLED"
                                                          : "PARTIALLY_FILLED";
      financial_lifecycle::Reservation next_reservation;
      if (JInt(payload, "filled_quantity") != expected_filled ||
          JInt(payload, "total_gross_paise") != expected_gross ||
          JStr(payload, "average_fill_price_paise") !=
              std::to_string(expected_gross) + "/" +
                  std::to_string(expected_filled) ||
          JStr(payload, "execution_status") != execution_status ||
          JUInt(payload, "dispatch_attempt") !=
              reconstructed.order.dispatch_attempts ||
          !financial_lifecycle::ApplyFill(reconstructed.reservation,
                                          fill.side,
                                          reconstructed.order_quantity,
                                          previous_filled,
                                          fill,
                                          &next_reservation,
                                          &fill_error))
        throw ExecutionError("execution fill reconstruction mismatch: " +
                             fill_error);
      ExpectedExecution expected_execution;
      expected_execution.proposal_id = id;
      expected_execution.entry = entry;
      expected_execution.verifier_id = JStr(payload, "verifier_id");
      expected_execution.journal_sequence = sequence;
      if (!expected_executions
               .emplace(std::make_pair(fill.broker, fill.execution_id),
                        std::move(expected_execution))
               .second ||
          !expected_entry_ids.insert(entry.entry_id).second)
        throw ExecutionError(
            "duplicate broker execution or entry ID in journal");
      reconstructed.reservation = std::move(next_reservation);
      reconstructed.order.filled_quantity = expected_filled;
      reconstructed.total_gross_paise = expected_gross;
      reconstructed.order.average_fill_price_paise =
          std::to_string(expected_gross) + "/" +
          std::to_string(expected_filled);
      reconstructed.order.execution_status = execution_status;
      continue;
    }
    std::string completion;
    if (type == "DISPATCH_ACKNOWLEDGED")
      completion = "ACKNOWLEDGED";
    else if (type == "DISPATCH_REJECTED")
      completion = "REJECTED";
    else if (type == "DISPATCH_UNKNOWN")
      completion = "UNKNOWN";
    else if (type == "ORDER_EXPIRED")
      completion = "EXPIRED";
    else
      throw ExecutionError("unknown or invalid execution journal event");
    const bool expiry = completion == "EXPIRED";
    if ((!expiry && reconstructed.order.status != "DISPATCHING") ||
        (expiry && (reconstructed.order.status != "COMMITTED" ||
                    reconstructed.order.dispatch_attempts != 0 ||
                    reconstructed.order.filled_quantity != 0)))
      throw ExecutionError("dispatch completion is invalid for order state");
    if (expiry &&
        reconstructed.proposal.expires_at_utc_ns >
            envelope.recorded_at_utc_ns &&
        reconstructed.permission.expires_at_utc_ns >
            envelope.recorded_at_utc_ns &&
        reconstructed.authorization.expires_at_utc_ns >
            envelope.recorded_at_utc_ns)
      throw ExecutionError("expiry event precedes every authority expiry");
    static const std::set<std::string> completion_keys = {
        "proposal_id",
        "status",
        "reason_code",
        "broker_order_id",
        "external_correlation_id",
        "raw_evidence",
        "dispatch_attempt",
        "dispatch_attempt_id"};
    RequireExactKeys(payload, completion_keys, "dispatch completion event");
    const Json* completion_evidence = payload.Find("raw_evidence");
    if (completion_evidence == nullptr ||
        completion_evidence->type() != Json::Type::kObject ||
        JStr(payload, "dispatch_attempt_id") !=
            (expiry ? "" : reconstructed.dispatch_attempt_id))
      throw ExecutionError("dispatch completion attempt or evidence mismatch");
    if (JStr(payload, "proposal_id") != id ||
        JStr(payload, "status") != completion ||
        JUInt(payload, "dispatch_attempt") !=
            reconstructed.order.dispatch_attempts)
      throw ExecutionError("dispatch completion payload mismatch");
    const std::string broker_order_id = JStr(payload, "broker_order_id");
    const std::string correlation = JStr(payload, "external_correlation_id");
    if (completion == "ACKNOWLEDGED") {
      if (!ValidExternalIdentifier(broker_order_id))
        throw ExecutionError(
            "acknowledged event lacks a valid broker order ID");
      reconstructed.order.broker_order_id = broker_order_id;
    } else if (!broker_order_id.empty()) {
      throw ExecutionError("unconfirmed event carries a broker order ID");
    }
    if (!correlation.empty() && !ValidExternalIdentifier(correlation))
      throw ExecutionError("completion correlation identifier is invalid");
    if (type == "DISPATCH_UNKNOWN") {
      const Json* recovery_worker =
          completion_evidence->Find("recovery_worker_id");
      if (recovery_worker != nullptr) {
        if (recovery_worker->type() != Json::Type::kString ||
            !ValidIdentifier(recovery_worker->as_string(), 128))
          throw ExecutionError("recovery worker identity is invalid");
        reconstructed.worker_id = recovery_worker->as_string();
      }
    }
    reconstructed.order.external_correlation_id = correlation;
    if (completion == "REJECTED" || completion == "EXPIRED") {
      financial_lifecycle::Reservation released;
      std::string release_error;
      if (reconstructed.order.filled_quantity != 0 ||
          !financial_lifecycle::ReleaseReservation(
              reconstructed.reservation, &released, &release_error))
        throw ExecutionError(
            "rejected order has invalid reservation history: " + release_error);
      reconstructed.reservation = std::move(released);
    }
    reconstructed.order.status = completion;
  }
  auto global_head = impl_->Execute(
      "SELECT last_sequence,last_record_hash,last_hash_version,"
      "updated_at_utc_ns FROM execution.journal_heads WHERE "
      "stream_id='execution'",
      {},
      PGRES_TUPLES_OK);
  if (PQntuples(global_head.get()) != 1 ||
      U64(global_head.get(), 0, 0) != expected_sequence - 1 ||
      Column(global_head.get(), 0, 1) != previous_hash ||
      U64(global_head.get(), 0, 2) != last_hash_version ||
      I64(global_head.get(), 0, 3) != last_recorded_at)
    throw ExecutionError("global journal head reconstruction mismatch");
  auto stored_aggregate_heads = impl_->Execute(
      "SELECT aggregate_id,last_aggregate_version,last_event_sequence "
      "FROM execution.aggregate_heads",
      {},
      PGRES_TUPLES_OK);
  if (PQntuples(stored_aggregate_heads.get()) !=
      static_cast<int>(aggregate_heads.size()))
    throw ExecutionError("aggregate journal head count mismatch");
  for (int row = 0; row < PQntuples(stored_aggregate_heads.get()); ++row) {
    const auto reconstructed =
        aggregate_heads.find(Column(stored_aggregate_heads.get(), row, 0));
    if (reconstructed == aggregate_heads.end() ||
        reconstructed->second.first !=
            U64(stored_aggregate_heads.get(), row, 1) ||
        reconstructed->second.second !=
            U64(stored_aggregate_heads.get(), row, 2))
      throw ExecutionError("aggregate journal head reconstruction mismatch");
  }
  auto load = [&](const char* table) {
    const bool authoritative_orders = std::string(table) == "execution.orders";
    auto result = impl_->Execute(
        std::string("SELECT ") + kOrderColumns +
            (authoritative_orders
                 ? ",broker_order_id,external_correlation_id,filled_quantity,"
                   "average_fill_price_paise,execution_status"
                 : "") +
            " FROM " + table + " ORDER BY proposal_id",
        {},
        PGRES_TUPLES_OK);
    std::map<std::string, CommittedOrder> rows;
    for (int row = 0; row < PQntuples(result.get()); ++row) {
      auto order = ReadOrder(result.get(), row);
      if (authoritative_orders) {
        order.filled_quantity = I64(result.get(), row, 11);
        order.average_fill_price_paise = Column(result.get(), row, 12);
        order.execution_status = Column(result.get(), row, 13);
      }
      if (!rows.emplace(order.proposal_id, order).second)
        throw ExecutionError("duplicate execution projection identity");
    }
    if (rows.size() != expected.size())
      throw ExecutionError("execution projection row count mismatch");
    for (const auto& [id, order] : rows) {
      const auto reconstruction = expected.find(id);
      if (reconstruction == expected.end())
        throw ExecutionError("projection record has no committed journal");
      const auto& wanted = reconstruction->second.order;
      if (order.client_order_id != wanted.client_order_id ||
          order.command_sha256 != wanted.command_sha256 ||
          order.route_permission_sha256 != wanted.route_permission_sha256 ||
          order.risk_authorization_sha256 != wanted.risk_authorization_sha256 ||
          order.status != wanted.status ||
          order.journal_sequence != wanted.journal_sequence ||
          order.fencing_epoch != wanted.fencing_epoch ||
          order.dispatch_attempts != wanted.dispatch_attempts ||
          (authoritative_orders &&
           (order.broker_order_id != wanted.broker_order_id ||
            order.external_correlation_id != wanted.external_correlation_id ||
            order.filled_quantity != wanted.filled_quantity ||
            order.average_fill_price_paise != wanted.average_fill_price_paise ||
            order.execution_status != wanted.execution_status)))
        throw ExecutionError("execution projection event mismatch");
    }
    return rows;
  };
  const auto orders = load("execution.orders");
  const auto outbox = load("execution.outbox");
  if (orders.size() != outbox.size())
    throw ExecutionError("orders/outbox relationship is not bidirectional");
  for (const auto& [id, order] : orders) {
    const auto other = outbox.find(id);
    if (other == outbox.end() ||
        order.client_order_id != other->second.client_order_id ||
        order.command_sha256 != other->second.command_sha256 ||
        order.route_permission_sha256 !=
            other->second.route_permission_sha256 ||
        order.risk_authorization_sha256 !=
            other->second.risk_authorization_sha256 ||
        order.status != other->second.status ||
        order.journal_sequence != other->second.journal_sequence ||
        order.fencing_epoch != other->second.fencing_epoch ||
        order.dispatch_attempts != other->second.dispatch_attempts)
      throw ExecutionError("orders/outbox projection disagreement");
  }
  auto attempt_rows = impl_->Execute(
      "SELECT proposal_id,status,worker_id,dispatch_attempt_id,"
      "recovery_token_sha256,lease_expires_at_utc_ns,heartbeat_at_utc_ns "
      "FROM execution.outbox ORDER BY proposal_id",
      {},
      PGRES_TUPLES_OK);
  if (PQntuples(attempt_rows.get()) != static_cast<int>(expected.size()))
    throw ExecutionError("outbox attempt projection count mismatch");
  for (int row = 0; row < PQntuples(attempt_rows.get()); ++row) {
    const auto reconstruction =
        expected.find(Column(attempt_rows.get(), row, 0));
    if (reconstruction == expected.end())
      throw ExecutionError("outbox attempt row has no order history");
    const auto& wanted = reconstruction->second;
    const std::string status = Column(attempt_rows.get(), row, 1);
    const std::string attempt_id = Column(attempt_rows.get(), row, 3);
    const std::string recovery_hash = Column(attempt_rows.get(), row, 4);
    const std::string lease = Column(attempt_rows.get(), row, 5);
    if (wanted.order.dispatch_attempts == 0) {
      if (!attempt_id.empty() || !recovery_hash.empty() || !lease.empty())
        throw ExecutionError("never-attempted outbox has active lease state");
      continue;
    }
    const int64_t heartbeat = I64(attempt_rows.get(), row, 6);
    if (attempt_id != wanted.dispatch_attempt_id || heartbeat <= 0)
      throw ExecutionError("outbox attempt identity or heartbeat mismatch");
    if (status == "DISPATCHING") {
      if (Column(attempt_rows.get(), row, 2) != wanted.worker_id ||
          !LowerHex64(recovery_hash) || lease.empty() ||
          I64(attempt_rows.get(), row, 5) <= 0)
        throw ExecutionError("active outbox lease projection mismatch");
    } else if (!recovery_hash.empty() || !lease.empty() ||
               Column(attempt_rows.get(), row, 2) != wanted.worker_id) {
      throw ExecutionError("terminal outbox attempt state was not fenced");
    }
  }
  auto reservation_count = impl_->Execute(
      "SELECT COUNT(*),COUNT(DISTINCT proposal_id) FROM execution.reservations",
      {},
      PGRES_TUPLES_OK);
  const uint64_t reservation_rows = U64(reservation_count.get(), 0, 0);
  if (reservation_rows != orders.size() ||
      U64(reservation_count.get(), 0, 1) != reservation_rows)
    throw ExecutionError("orphan, missing or duplicate reservation detected");
  auto reservations = impl_->Execute(
      "SELECT r.proposal_id,r.authorization_id,r.reserved_cash_paise,"
      "r.remaining_cash_paise,r.reserved_quantity,r.remaining_quantity,r."
      "status,"
      "r.account_id,r.legal_entity,r.broker,r.venue,r.segment,r.currency,"
      "r.route_permission_sha256,o.proposal_json,o.permission_json,"
      "o.authorization_json,r.expires_at_utc_ns FROM execution.reservations r "
      "JOIN execution.orders o USING(proposal_id)",
      {},
      PGRES_TUPLES_OK);
  if (PQntuples(reservations.get()) != static_cast<int>(orders.size()))
    throw ExecutionError("reservation/order relationship mismatch");
  for (int row = 0; row < PQntuples(reservations.get()); ++row) {
    const OrderProposal proposal = ProposalFromJson(
        ParseStoredJson(Column(reservations.get(), row, 14), "proposal"));
    const RoutePermission permission = PermissionFromJson(
        ParseStoredJson(Column(reservations.get(), row, 15), "permission"));
    const RiskAuthorization authorization = AuthorizationFromJson(
        ParseStoredJson(Column(reservations.get(), row, 16), "authorization"));
    const auto order = orders.find(Column(reservations.get(), row, 0));
    const auto reconstruction =
        expected.find(Column(reservations.get(), row, 0));
    if (order == orders.end() || reconstruction == expected.end() ||
        proposal.proposal_id != order->first ||
        OrderProposalDigest(proposal) != order->second.command_sha256 ||
        RoutePermissionDigest(permission) !=
            order->second.route_permission_sha256 ||
        RiskAuthorizationDigest(authorization) !=
            order->second.risk_authorization_sha256 ||
        Column(reservations.get(), row, 1) != authorization.authorization_id ||
        I64(reservations.get(), row, 2) !=
            reconstruction->second.reservation.original_cash_paise ||
        I64(reservations.get(), row, 3) !=
            reconstruction->second.reservation.remaining_cash_paise ||
        I64(reservations.get(), row, 4) !=
            reconstruction->second.reservation.original_quantity ||
        I64(reservations.get(), row, 5) !=
            reconstruction->second.reservation.remaining_quantity ||
        Column(reservations.get(), row, 6) !=
            reconstruction->second.reservation.status ||
        I64(reservations.get(), row, 17) != authorization.expires_at_utc_ns ||
        Column(reservations.get(), row, 7) != permission.account_id ||
        Column(reservations.get(), row, 8) != permission.legal_entity ||
        Column(reservations.get(), row, 9) != permission.broker ||
        Column(reservations.get(), row, 10) != permission.venue ||
        Column(reservations.get(), row, 11) != permission.segment ||
        Column(reservations.get(), row, 12) != proposal.currency ||
        Column(reservations.get(), row, 13) !=
            order->second.route_permission_sha256)
      throw ExecutionError("reservation/order projection disagreement");
  }
  auto consumption_count = impl_->Execute(
      "SELECT COUNT(*),COUNT(DISTINCT proposal_id),COUNT(DISTINCT "
      "replay_scope) "
      "FROM execution.risk_authorization_consumptions",
      {},
      PGRES_TUPLES_OK);
  if (U64(consumption_count.get(), 0, 0) != orders.size() ||
      U64(consumption_count.get(), 0, 1) != orders.size() ||
      U64(consumption_count.get(), 0, 2) != orders.size())
    throw ExecutionError("risk consumption/order relationship mismatch");
  auto consumptions = impl_->Execute(
      "SELECT c.proposal_id,c.replay_scope,c.authorization_id,c.command_sha256,"
      "o.authorization_json FROM execution.risk_authorization_consumptions c "
      "JOIN execution.orders o USING(proposal_id)",
      {},
      PGRES_TUPLES_OK);
  for (int row = 0; row < PQntuples(consumptions.get()); ++row) {
    const auto order = orders.find(Column(consumptions.get(), row, 0));
    const RiskAuthorization authorization = AuthorizationFromJson(
        ParseStoredJson(Column(consumptions.get(), row, 4), "authorization"));
    if (order == orders.end() ||
        Column(consumptions.get(), row, 1) !=
            RiskAuthorizationReplayScope(authorization.signed_artifact) ||
        Column(consumptions.get(), row, 2) != authorization.authorization_id ||
        Column(consumptions.get(), row, 3) != order->second.command_sha256)
      throw ExecutionError("risk consumption/order projection disagreement");
  }

  uint64_t expected_posting_count = 0;
  for (const auto& [key, execution] : expected_executions) {
    (void)key;
    expected_posting_count += execution.entry.postings.size();
  }
  auto accounting_counts = impl_->Execute(
      "SELECT (SELECT COUNT(*) FROM execution.execution_ids),"
      "(SELECT COUNT(*) FROM execution.accounting_entries),"
      "(SELECT COUNT(*) FROM execution.accounting_postings),"
      "(SELECT COUNT(*) FROM execution.broker_execution_evidence)",
      {},
      PGRES_TUPLES_OK);
  if (U64(accounting_counts.get(), 0, 0) != expected_executions.size() ||
      U64(accounting_counts.get(), 0, 1) != expected_executions.size() ||
      U64(accounting_counts.get(), 0, 2) != expected_posting_count ||
      U64(accounting_counts.get(), 0, 3) != expected_executions.size())
    throw ExecutionError("accounting table/journal row count mismatch");
  auto legacy_ledger = impl_->Execute(
      "SELECT COUNT(*) FROM pg_class WHERE relnamespace="
      "'execution'::regnamespace AND relname='ledger_postings'",
      {},
      PGRES_TUPLES_OK);
  if (U64(legacy_ledger.get(), 0, 0) != 0)
    throw ExecutionError("parallel legacy accounting ledger is not permitted");
  for (const auto& [key, expected_execution] : expected_executions) {
    const auto stored =
        impl_->LoadStoredExecution(key.first, key.second, false);
    const auto& wanted = expected_execution.entry;
    if (stored.entry.entry_id != wanted.entry_id ||
        stored.entry.fill_sha256 != wanted.fill_sha256 ||
        stored.entry.entry_sha256 != wanted.entry_sha256 ||
        stored.entry.gross_paise != wanted.gross_paise ||
        Text(accounting::BrokerFillJson(stored.entry.fill)) !=
            Text(accounting::BrokerFillJson(wanted.fill)) ||
        stored.entry.postings.size() != wanted.postings.size() ||
        stored.verifier_id != expected_execution.verifier_id ||
        stored.journal_sequence != expected_execution.journal_sequence)
      throw ExecutionError("accounting table/journal content mismatch");
    for (size_t i = 0; i < wanted.postings.size(); ++i) {
      const auto& actual = stored.entry.postings[i];
      const auto& posting = wanted.postings[i];
      if (actual.posting_id != posting.posting_id ||
          actual.role != posting.role || actual.account != posting.account ||
          actual.unit_kind != posting.unit_kind ||
          actual.unit != posting.unit || actual.type != posting.type ||
          actual.amount != posting.amount)
        throw ExecutionError("accounting posting/journal content mismatch");
    }
  }
}

void PostgresExecutionStore::VerifyProjection() {
  std::lock_guard<std::mutex> lock(impl_->mutex);
  impl_->EnsureUsable();
  Transaction verification(impl_->connection.get(), &impl_->state);
  impl_->Execute(
      "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY", {}, PGRES_COMMAND_OK);
  impl_->VerifyProjectionInTransaction();
  verification.Commit();
}

ConfigDispatchAuthorizationPolicy::ConfigDispatchAuthorizationPolicy(
    quant::Config config, quant::ComplianceGateState gate)
    : config_(std::move(config)), gate_(std::move(gate)) {
}

bool ConfigDispatchAuthorizationPolicy::AuthorizeDispatch(
    const RoutePermission& permission, std::string* error) const {
  (void)permission;
  if (!config_.live_trading_enabled || config_.mode != quant::Mode::kLive) {
    if (error != nullptr)
      *error = "LIVE_TRADING_ENABLED=false or EXECUTION_MODE is not LIVE";
    return false;
  }

  return quant::LiveRouteAuthorized(gate_, error);
}

ExecutionGateway::ExecutionGateway(ExecutionStore& store,
                                   const RouteAuthorizationVerifier& verifier,
                                   RouteTransport* transport,
                                   const DispatchAuthorizationPolicy* policy)
    : store_(store),
      verifier_(verifier),
      transport_(transport),
      policy_(policy) {
}

CommittedOrder ExecutionGateway::Dispatch(const CommittedOrder& command,
                                          const OrderProposal& proposal,
                                          const RoutePermission& permission,
                                          const std::string& worker_id,
                                          std::string* error) {
  if (transport_ == nullptr) {
    if (error != nullptr)
      *error = "LIVE_ROUTE_DISABLED: no independently qualified transport";
    return command;
  }
  if (policy_ == nullptr) {
    if (error != nullptr)
      *error = "LIVE_ROUTE_DISABLED: no dispatch authorization policy";
    return command;
  }
  bool authorized = false;
  std::string policy_error;
  try {
    authorized = policy_->AuthorizeDispatch(permission, &policy_error);
  } catch (...) {
    if (error != nullptr)
      *error = "LIVE_ROUTE_DISABLED: dispatch authorization policy failure";
    return command;
  }
  if (!authorized) {
    if (error != nullptr) {
      *error = policy_error.empty()
                   ? "LIVE_ROUTE_DISABLED: dispatch authorization rejected"
                   : "LIVE_ROUTE_DISABLED: " + policy_error.substr(0, 256);
    }
    return command;
  }

  const PreparedDispatch prepared =
      store_.BeginDispatch(command, proposal, permission, verifier_, worker_id);
  TransportResult result;
  std::string transport_error;
  try {
    result = transport_->Submit(prepared.command,
                                prepared.proposal,
                                prepared.permission,
                                &transport_error);
  } catch (const std::exception& exception) {
    result.outcome = TransportResult::Outcome::kAmbiguous;
    result.reason_code = "transport_exception";
    transport_error = exception.what();
  } catch (...) {
    result.outcome = TransportResult::Outcome::kAmbiguous;
    result.reason_code = "transport_exception_unknown";
    transport_error = "non-standard transport exception";
  }
  if (!transport_error.empty()) {
    result.outcome = TransportResult::Outcome::kAmbiguous;
    result.broker_order_id.clear();
    if (result.reason_code.empty())
      result.reason_code = "transport_error";
    result.transport_diagnostic = transport_error;
    if (error != nullptr)
      *error = "transport_error_sha256:" +
               quant::Sha256Hex(transport_error.substr(0, 4096));
  }
  return store_.CompleteDispatch(prepared.command, result);
}

}
