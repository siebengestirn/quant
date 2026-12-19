#include "quant.hpp"

#include <ranges>

#include "quant/instrument_identity.hpp"

#include <exception>
#include <filesystem>
#include <cctype>
#include <cstdint>
#include <limits>
#include <set>
#include <fstream>
#include <iostream>
#include <iterator>
#include <vector>
#include <string>

namespace {

int Usage() {
  std::cerr << "usage: quant_contract write <dir> <spec.json>\n"
               "       quant_contract verify <dir>\n"
               "       quant_contract validate-intent <intent.json>\n"
               "       quant_contract identity derive <class> <exchange> "
               "<segment> <fields.json>\n"
               "       quant_contract identity validate <definition.json>\n"
               "       quant_contract identity proof <revision.json> "
               "<provider> <provider-id> <market-date> <known-at-ns>\n";
  return 2;
}

std::string Read(const std::string& path, bool* ok) {
  std::ifstream input(path, std::ios::binary);
  if (!input.is_open()) {
    *ok = false;
    return "";
  }
  *ok = true;
  return std::string((std::istreambuf_iterator<char>(input)),
                     std::istreambuf_iterator<char>());
}

bool SafeText(const std::string& value, std::size_t maximum) {
  if (value.empty() || value.size() > maximum)
    return false;
  return std::ranges::all_of(
      value, [](unsigned char c) { return c >= 0x21 && c <= 0x7e; });
}

bool SafeIdentity(const std::string& value,
                  std::size_t minimum,
                  std::size_t maximum,
                  const std::string& allowed) {
  if (value.size() < minimum || value.size() > maximum)
    return false;
  return std::ranges::all_of(value, [&allowed](unsigned char c) {
    const bool alnum = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                       (c >= '0' && c <= '9');
    return alnum || allowed.find(static_cast<char>(c)) != std::string::npos;
  });
}

bool ReadString(const quant::Json& object,
                const char* key,
                std::string* value) {
  const quant::Json* field = object.Find(key);
  if (field == nullptr || field->type() != quant::Json::Type::kString)
    return false;
  *value = field->as_string();
  return true;
}

bool ReadPositiveInteger(const quant::Json& object,
                         const char* key,
                         std::uint64_t* value) {
  const quant::Json* field = object.Find(key);
  return field != nullptr && field->is_exact_integer() &&
         field->as_uinteger(value) && *value > 0;
}

bool ValidSha256(const std::string& value) {
  if (value.size() != 64)
    return false;
  return std::ranges::all_of(value, [](char c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
  });
}

bool ValidateResearchIntent(const quant::Json& payload, std::string* error) {
  const std::set<std::string> expected = {"schema_version",
                                          "kind",
                                          "intent_id",
                                          "strategy_id",
                                          "strategy_version",
                                          "instrument_id",
                                          "venue",
                                          "product",
                                          "side",
                                          "order_type",
                                          "quantity",
                                          "limit_price_paise",
                                          "created_at_ns",
                                          "expires_at_ns",
                                          "dataset_id",
                                          "dataset_sha256",
                                          "experiment_id",
                                          "experiment_sha256",
                                          "strategy_sha256",
                                          "feature_set_sha256",
                                          "research_only"};
  auto fail = [error](const std::string& message) {
    if (error != nullptr)
      *error = message;
    return false;
  };
  if (payload.type() != quant::Json::Type::kObject)
    return fail("research intent must be a JSON object");
  if (payload.object().size() != expected.size())
    return fail("research intent has missing or unknown fields");
  for (const auto& [key, value] : payload.object()) {
    (void)value;
    if (expected.find(key) == expected.end())
      return fail("research intent has missing or unknown fields");
  }

  std::uint64_t number = 0;
  const quant::Json* schema = payload.Find("schema_version");
  if (schema == nullptr || !schema->is_exact_integer() ||
      !schema->as_uinteger(&number) || number != 1)
    return fail("schema_version must be integer 1");

  std::string value;
  if (!ReadString(payload, "kind", &value) || value != "RESEARCH_INTENT")
    return fail("kind must be RESEARCH_INTENT");
  if (!ReadString(payload, "intent_id", &value) ||
      !SafeIdentity(value, 1, 128, "._:-"))
    return fail("intent_id is invalid");
  if (!ReadString(payload, "strategy_id", &value) ||
      !SafeIdentity(value, 1, 128, "._:-"))
    return fail("strategy_id is invalid");
  if (!ReadString(payload, "strategy_version", &value) ||
      !SafeIdentity(value, 1, 64, "._+-"))
    return fail("strategy_version is invalid");
  if (!ReadString(payload, "instrument_id", &value) ||
      !SafeIdentity(value, 3, 128, "._:/|+-"))
    return fail("instrument_id is invalid");

  if (!ReadString(payload, "venue", &value) ||
      (value != "NSE" && value != "BSE"))
    return fail("venue is invalid");
  if (!ReadString(payload, "product", &value) ||
      (value != "CASH" && value != "FUTURES" && value != "OPTIONS"))
    return fail("product is invalid");
  if (!ReadString(payload, "side", &value) ||
      (value != "BUY" && value != "SELL"))
    return fail("side is invalid");
  if (!ReadString(payload, "order_type", &value) || value != "LIMIT")
    return fail("order_type must be LIMIT");

  std::uint64_t quantity = 0;
  std::uint64_t limit_price = 0;
  std::uint64_t created_at = 0;
  std::uint64_t expires_at = 0;
  if (!ReadPositiveInteger(payload, "quantity", &quantity) ||
      quantity > 1000000000ULL)
    return fail("quantity is out of range");
  if (!ReadPositiveInteger(payload, "limit_price_paise", &limit_price) ||
      limit_price > 9000000000000000ULL)
    return fail("limit_price_paise is out of range");
  if (!ReadPositiveInteger(payload, "created_at_ns", &created_at) ||
      created_at >
          static_cast<std::uint64_t>(std::numeric_limits<std::int64_t>::max()))
    return fail("created_at_ns is out of range");
  if (!ReadPositiveInteger(payload, "expires_at_ns", &expires_at) ||
      expires_at > static_cast<std::uint64_t>(
                       std::numeric_limits<std::int64_t>::max()) ||
      expires_at <= created_at)
    return fail("expires_at_ns must be after creation");

  if (!ReadString(payload, "dataset_id", &value) || !SafeText(value, 256))
    return fail("dataset_id is invalid");
  if (!ReadString(payload, "experiment_id", &value) || !SafeText(value, 128))
    return fail("experiment_id is invalid");
  for (const char* key : {"dataset_sha256",
                          "experiment_sha256",
                          "strategy_sha256",
                          "feature_set_sha256"}) {
    if (!ReadString(payload, key, &value) || !ValidSha256(value))
      return fail(std::string(key) + " must be a lowercase SHA-256 digest");
  }
  const quant::Json* research_only = payload.Find("research_only");
  if (research_only == nullptr ||
      research_only->type() != quant::Json::Type::kBool ||
      !research_only->as_bool())
    return fail("research_only must be true");
  return true;
}

}

int RunContractTool(int argc, char** argv) {
  if (argc < 3)
    return Usage();
  const std::string action = argv[1];
  if (action == "validate-intent") {
    if (argc != 3)
      return Usage();
    bool ok = false;
    const std::string contents = Read(argv[2], &ok);
    if (!ok) {
      std::cerr << "cannot read research intent\n";
      return 2;
    }
    quant::Json payload;
    std::string validation_error;
    if (!quant::Json::Parse(contents, &payload, &validation_error)) {
      std::cerr << "invalid JSON\n";
      return 1;
    }
    if (!ValidateResearchIntent(payload, &validation_error)) {
      quant::Json::Object result;
      result["valid"] = quant::Json::Bool(false);
      result["error"] = quant::Json::String(validation_error);
      std::cout << quant::Json::ObjectValue(result).Dump() << "\n";
      return 1;
    }
    quant::Json::Object result;
    result["valid"] = quant::Json::Bool(true);
    result["research_only"] = quant::Json::Bool(true);
    result["schema_version"] = quant::Json::Integer(1);
    std::cout << quant::Json::ObjectValue(result).Dump() << "\n";
    return 0;
  }
  if (action == "identity") {
    if (argc < 4)
      return Usage();
    const std::string operation = argv[2];
    const char* document_path = nullptr;
    if (operation == "derive") {
      if (argc != 7)
        return Usage();
      document_path = argv[6];
    } else if (operation == "validate") {
      if (argc != 4)
        return Usage();
      document_path = argv[3];
    } else if (operation == "proof") {
      if (argc != 8)
        return Usage();
      document_path = argv[3];
    } else {
      return Usage();
    }
    bool ok = false;
    const std::string contents = Read(document_path, &ok);
    if (!ok) {
      std::cerr << "cannot read identity document\n";
      return 2;
    }
    quant::Json document;
    std::string error;
    if (!quant::Json::Parse(contents, &document, &error)) {
      std::cerr << "invalid identity JSON: " << error << "\n";
      return 2;
    }
    if (operation == "derive") {
      if (argc != 7 || document.type() != quant::Json::Type::kObject)
        return Usage();
      const std::string instrument_class = argv[3];
      const std::string exchange = argv[4];
      const std::string segment = argv[5];
      const std::string id = quant::DeriveInstrumentId(
          instrument_class, exchange, segment, document.object(), &error);
      if (id.empty()) {
        std::cerr << error << "\n";
        return 1;
      }
      const std::string digest = quant::InstrumentDefinitionDigest(
          instrument_class, exchange, segment, document.object(), &error);
      if (digest.empty()) {
        std::cerr << error << "\n";
        return 1;
      }
      quant::Json::Object output = {
          {"canonical_instrument_id", quant::Json::String(id)},
          {"identity_definition_digest", quant::Json::String(digest)}};
      std::cout << quant::InstrumentCanonicalJson(
                       quant::Json::ObjectValue(output))
                << "\n";
      return 0;
    }
    if (operation == "validate") {
      if (!quant::VerifyInstrumentDefinitionDocument(document, &error)) {
        std::cerr << error << "\n";
        return 1;
      }
      std::cout << "{\"valid\":true}\n";
      return 0;
    }
    if (operation == "proof") {
      if (argc != 8)
        return Usage();
      quant::RegistryRevision revision;
      if (!quant::ParseRegistryRevision(document, &revision, &error)) {
        std::cerr << error << "\n";
        return 1;
      }
      const std::string provider = argv[4];
      const std::string provider_id = argv[5];
      const std::string market_date = argv[6];
      const std::string known_text = argv[7];
      size_t used = 0;
      long long known_at = 0;
      try {
        known_at = std::stoll(known_text, &used, 10);
      } catch (...) {
        std::cerr << "invalid known-at timestamp\n";
        return 2;
      }
      if (used != known_text.size() || known_at < 1) {
        std::cerr << "invalid known-at timestamp\n";
        return 2;
      }
      quant::ResolutionProof proof;
      if (!quant::ResolveProviderInstrument(revision,
                                            provider,
                                            provider_id,
                                            market_date,
                                            known_at,
                                            &proof,
                                            &error)) {
        std::cerr << error << "\n";
        return 1;
      }
      std::cout << quant::InstrumentCanonicalJson(quant::Json::ObjectValue(
                       quant::ResolutionProofJson(proof)))
                << "\n";
      return 0;
    }
    return Usage();
  }
  if (argc < 3)
    return Usage();
  const std::string directory = argv[2];
  std::string error;
  if (action == "write") {
    if (argc != 4)
      return Usage();
    bool ok = false;
    const std::string spec = Read(argv[3], &ok);
    if (!ok) {
      std::cerr << "cannot read specification\n";
      return 2;
    }
    quant::Json parsed;
    if (!quant::Json::Parse(spec, &parsed, &error)) {
      std::cerr << "invalid specification: " << error << "\n";
      return 2;
    }
    quant::DatasetExpectations expected;
    if (!quant::ParseDatasetExpectations(parsed, &expected, &error)) {
      const auto* keys = parsed.Find("storage_keys");
      std::cerr << "spec parse detail: " << error << "\n";
      if (keys == nullptr || keys->type() != quant::Json::Type::kObject) {
        std::cerr << "invalid specification: " << error << "\n";
        return 2;
      }
      for (const auto& [symbol, key] : keys->object()) {
        (void)key;
        const auto identity = expected.instrument_ids.find(symbol);
        if (identity == expected.instrument_ids.end()) {
          std::cerr << "invalid specification: missing identity\n";
          return 2;
        }
        expected.storage_keys[symbol] =
            quant::DatasetStorageKey(identity->second);
      }
      if (!quant::ValidateDatasetExpectations(expected, &error)) {
        std::cerr << "invalid specification: " << error << "\n";
        return 2;
      }
    }
    if (!quant::WriteDatasetManifest(directory, expected, &error)) {
      std::cerr << "manifest write failed: " << error << "\n";
      return 1;
    }
    std::cout << "written\n";
    return 0;
  }
  if (action == "verify") {
    if (argc != 3)
      return Usage();
    quant::DatasetExpectations expected;
    if (!quant::ReadDatasetExpectations(directory, &expected, &error)) {
      quant::Json::Object output;
      output["status"] = quant::Json::String("BLOCKED");
      output["contract_digest"] = quant::Json::String("");
      output["errors"] = quant::Json::Array({quant::Json::String(error)});
      quant::Json::Object digests;
      output["file_digests"] = quant::Json::ObjectValue(digests);
      std::cout << quant::Json::ObjectValue(output).Dump() << "\n";
      return 2;
    }
    const quant::DatasetVerification result =
        quant::VerifyDataset(directory, &expected, &error);
    const char* status = "FAILED";
    switch (result.status) {
      case quant::DatasetStatus::kComplete:
        status = "COMPLETE";
        break;
      case quant::DatasetStatus::kPartial:
        status = "PARTIAL";
        break;
      case quant::DatasetStatus::kBlocked:
        status = "BLOCKED";
        break;
      case quant::DatasetStatus::kFailed:
        status = "FAILED";
        break;
      default:
        std::cerr << "dataset verification returned an invalid status\n";
        return 2;
    }
    quant::Json::Object output;
    output["status"] = quant::Json::String(status);
    output["contract_digest"] =
        quant::Json::String(quant::DatasetContractDigest(expected));
    std::vector<quant::Json> errors;
    errors.reserve(result.errors.size());
    for (const std::string& item : result.errors)
      errors.push_back(quant::Json::String(item));
    output["errors"] = quant::Json::Array(errors);
    quant::Json::Object digests;
    for (const auto& [symbol, digest] : result.file_digests)
      digests[symbol] = quant::Json::String(digest);
    output["file_digests"] = quant::Json::ObjectValue(digests);
    std::cout << quant::Json::ObjectValue(output).Dump() << "\n";
    return result.status == quant::DatasetStatus::kComplete ? 0 : 1;
  }
  return Usage();
}

int main(int argc, char** argv) {
  try {
    return RunContractTool(argc, argv);
  } catch (const std::exception& exception) {
    std::cerr << "fatal: " << exception.what() << "\n";
    return 1;
  } catch (...) {
    std::cerr << "fatal: unknown exception\n";
    return 1;
  }
}
