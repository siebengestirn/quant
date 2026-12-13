#ifndef NIRNAY_QUANT_INSTRUMENT_IDENTITY_HPP_
#define NIRNAY_QUANT_INSTRUMENT_IDENTITY_HPP_

#include "quant.hpp"

namespace quant {

inline constexpr const char* kInstrumentContractVersion = "v1";
inline constexpr const char* kInstrumentRegistryVersion =
    "instrument-registry-v2";
inline constexpr const char* kInstrumentResolverVersion =
    "instrument-resolver-v1";

struct RegistryRecord {
  std::string record_kind;
  std::string record_id;
  std::string family_id;
  Json::Object payload;
  std::string payload_digest;
  std::string valid_from;
  std::string valid_to;
  int64_t observed_at_utc_ns = 0;
  int64_t ingested_at_utc_ns = 0;
  std::string source_digest;
  std::string supersedes;
  bool tombstone = false;
  std::string registry_version = kInstrumentRegistryVersion;
};

struct RegistryRevision {
  std::vector<RegistryRecord> records;
  std::string identity_contract_digest;
  std::string registry_revision_digest;
  std::string resolver_algorithm_version = kInstrumentResolverVersion;
  std::string registry_version = kInstrumentRegistryVersion;
};

struct ResolutionProof {
  std::string canonical_instrument_id;
  std::string exchange;
  std::string segment;
  std::string instrument_class;
  std::string identity_contract_digest;
  std::string identity_definition_digest;
  std::string listing_id;
  std::string listing_observation_digest;
  std::string provider;
  std::string provider_instrument_id;
  std::string provider_mapping_observation_digest;
  std::string registry_revision_digest;
  std::string identity_resolution_digest;
  std::string market_date;
  int64_t known_at_utc_ns = 0;
  std::string resolution_status = "RESOLVED";
};

std::string InstrumentCanonicalJson(const Json& value);
std::string InstrumentContractDigest();
std::string InstrumentIdentityPreimage(const std::string& instrument_class,
                                       const std::string& exchange,
                                       const std::string& segment,
                                       const Json::Object& fields);
std::string DeriveInstrumentId(const std::string& instrument_class,
                               const std::string& exchange,
                               const std::string& segment,
                               const Json::Object& fields,
                               std::string* error);
std::string InstrumentDefinitionDigest(const std::string& instrument_class,
                                       const std::string& exchange,
                                       const std::string& segment,
                                       const Json::Object& fields,
                                       std::string* error);
bool VerifyInstrumentDefinition(const std::string& instrument_class,
                                const std::string& exchange,
                                const std::string& segment,
                                const std::string& canonical_instrument_id,
                                const std::string& identity_definition_digest,
                                const Json::Object& fields,
                                std::string* error);
bool VerifyInstrumentDefinitionDocument(const Json& document,
                                        std::string* error);
std::string DeriveReferenceAssetId(const std::string& reference_class,
                                   const Json::Object& fields,
                                   std::string* error);
bool ParseRegistryRevision(const Json& document,
                           RegistryRevision* out,
                           std::string* error);
bool ValidateRegistryRevision(const RegistryRevision& revision,
                              std::string* error);
bool ResolveProviderInstrument(const RegistryRevision& revision,
                               const std::string& provider,
                               const std::string& provider_instrument_id,
                               const std::string& market_date,
                               int64_t known_at_utc_ns,
                               ResolutionProof* out,
                               std::string* error);
bool VerifyResolutionProof(const ResolutionProof& proof,
                           const RegistryRevision& revision,
                           std::string* error);
bool ParseResolutionProof(const Json& document,
                          ResolutionProof* out,
                          std::string* error);
Json::Object RegistryRecordJson(const RegistryRecord& record);
Json::Object RegistryRevisionJson(const RegistryRevision& revision,
                                  bool include_revision_digest = true);
Json::Object ResolutionProofJson(const ResolutionProof& proof);

}  // namespace quant

#endif  // NIRNAY_QUANT_INSTRUMENT_IDENTITY_HPP_
