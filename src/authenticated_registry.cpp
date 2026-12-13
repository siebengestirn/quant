#include "authenticated_registry.hpp"

#include <exception>
#include <set>
#include <utility>

namespace nirnay {
namespace {

using quant::Json;

bool Fail(std::string* error, const std::string& reason) {
  if (error != nullptr)
    *error = reason;
  return false;
}

bool ExactPayload(const Json::Object& payload) {
  return payload.size() == 1 && payload.count("registry") == 1 &&
         payload.at("registry").type() == Json::Type::kObject;
}

bool SameProof(const quant::ResolutionProof& left,
               const quant::ResolutionProof& right) {
  return quant::InstrumentCanonicalJson(
             Json::ObjectValue(quant::ResolutionProofJson(left))) ==
         quant::InstrumentCanonicalJson(
             Json::ObjectValue(quant::ResolutionProofJson(right)));
}

}  // namespace

bool AuthenticatedInstrumentRegistry::VerifyRelease(
    const SignedArtifact& artifact,
    const ArtifactVerificationContext& context,
    AuthenticatedInstrumentRegistry* out,
    std::string* error) {
  if (out == nullptr)
    return Fail(error, "authenticated registry output is required");
  try {
    if (!VerifySignedArtifact(artifact, context, error))
      return false;
    if (!ExactPayload(artifact.payload))
      return Fail(error, "registry release payload must contain only registry");
    AuthenticatedInstrumentRegistry candidate;
    if (!quant::ParseRegistryRevision(
            artifact.payload.at("registry"), &candidate.revision_, error))
      return false;
    candidate.release_payload_sha256_ =
        quant::Sha256Hex(CanonicalArtifactPayloadCbor(artifact));
    candidate.release_not_before_utc_ns_ = artifact.not_before_ns;
    candidate.release_expires_at_utc_ns_ = artifact.expires_at_ns;
    candidate.verified_at_utc_ns_ = context.now_utc_ns;
    *out = std::move(candidate);
    return true;
  } catch (const std::exception& exception) {
    if (error != nullptr)
      *error = exception.what();
    return false;
  }
}

bool AuthenticatedInstrumentRegistry::Resolve(
    const std::string& provider,
    const std::string& provider_instrument_id,
    const std::string& market_date,
    int64_t known_at_utc_ns,
    quant::ResolutionProof* out,
    std::string* error) const {
  if (out == nullptr)
    return Fail(error, "resolution proof output is required");
  if (revision_.registry_revision_digest.empty() || verified_at_utc_ns_ <= 0)
    return Fail(error, "registry release has not been authenticated");
  if (known_at_utc_ns < release_not_before_utc_ns_ ||
      known_at_utc_ns >= release_expires_at_utc_ns_)
    return Fail(error, "resolution knowledge time is outside release validity");
  if (known_at_utc_ns > verified_at_utc_ns_)
    return Fail(error, "resolution knowledge time exceeds authentication time");
  quant::ResolutionProof candidate;
  if (!quant::ResolveProviderInstrument(revision_,
                                        provider,
                                        provider_instrument_id,
                                        market_date,
                                        known_at_utc_ns,
                                        &candidate,
                                        error))
    return false;
  if (candidate.registry_revision_digest !=
          revision_.registry_revision_digest ||
      candidate.resolution_status != "RESOLVED")
    return Fail(error, "authenticated resolution revision or status mismatch");
  *out = std::move(candidate);
  return true;
}

bool AuthenticatedInstrumentRegistry::VerifyOrderBinding(
    const quant::ResolutionProof& proof,
    const OrderProposal& proposal,
    const RoutePermission& permission,
    const std::string& provider_instrument_id,
    const std::string& market_date,
    std::string* error) const {
  try {
    quant::ResolutionProof expected;
    if (!Resolve(proof.provider,
                 provider_instrument_id,
                 market_date,
                 proof.known_at_utc_ns,
                 &expected,
                 error))
      return false;
    if (!SameProof(expected, proof))
      return Fail(
          error,
          "execution instrument proof does not match authenticated registry");
    if (permission.broker != "upstox" && permission.broker != "zerodha")
      return Fail(error, "provider has no execution role");
    if (proof.provider != permission.broker)
      return Fail(error, "resolution provider does not match execution broker");
    if (proof.exchange != permission.venue ||
        proof.segment != permission.segment)
      return Fail(error, "resolution venue or segment does not match route");
    if (permission.instrument_scope.count(proof.canonical_instrument_id) == 0)
      return Fail(error, "resolved instrument is outside route scope");
    if (proposal.canonical_instrument_id != proof.canonical_instrument_id ||
        proposal.listing_id != proof.listing_id)
      return Fail(error, "order instrument or listing does not match proof");
    if (proposal.contract_revision != quant::kInstrumentContractVersion)
      return Fail(error, "order identity contract revision mismatch");
    if (proposal.instrument_registry_revision !=
        revision_.registry_revision_digest)
      return Fail(
          error,
          "order registry revision does not match authenticated release");
    if (proposal.instrument_resolution_proof_sha256 !=
        proof.identity_resolution_digest)
      return Fail(error, "order resolution proof digest mismatch");
    if (proposal.created_at_utc_ns != proof.known_at_utc_ns ||
        proposal.created_at_utc_ns < release_not_before_utc_ns_ ||
        proposal.created_at_utc_ns > verified_at_utc_ns_)
      return Fail(error,
                  "order creation is not bound to resolution knowledge time");
    if (proposal.expires_at_utc_ns <= proposal.created_at_utc_ns ||
        proposal.expires_at_utc_ns > release_expires_at_utc_ns_ ||
        proposal.expires_at_utc_ns > permission.expires_at_utc_ns)
      return Fail(error, "order lifetime exceeds registry or route validity");
    return true;
  } catch (const std::exception& exception) {
    if (error != nullptr)
      *error = exception.what();
    return false;
  }
}

}  // namespace nirnay
