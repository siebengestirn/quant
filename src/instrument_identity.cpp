#include "quant/instrument_identity.hpp"

#include <ranges>

#include "quant/instrument_identity_rules.hpp"

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <map>
#include <set>
#include <sstream>
#include <stdexcept>
#include <tuple>

namespace quant {
namespace {

constexpr char kDomainSeparator[] = "NIRNAY-INSTRUMENT-IDENTITY-v1\0";
constexpr size_t kDomainSeparatorLength = sizeof(kDomainSeparator) - 1;

bool Fail(std::string* error, const std::string& message) {
  if (error != nullptr)
    *error = message;
  return false;
}

bool ValidUtf8AndEscape(const std::string& input, std::string* out) {
  static constexpr char kHex[] = "0123456789abcdef";
  std::ostringstream escaped;
  for (size_t i = 0; i < input.size();) {
    const unsigned char c = static_cast<unsigned char>(input[i]);
    if (c < 0x20) {
      escaped << "\\u00" << kHex[(c >> 4) & 0xf] << kHex[c & 0xf];
      ++i;
      continue;
    }
    if (c < 0x80) {
      if (c == '"' || c == '\\')
        escaped << '\\';
      escaped << static_cast<char>(c);
      ++i;
      continue;
    }
    size_t length = 0;
    uint32_t codepoint = 0;
    uint32_t minimum = 0;
    if ((c & 0xe0) == 0xc0) {
      length = 2;
      codepoint = c & 0x1f;
      minimum = 0x80;
    } else if ((c & 0xf0) == 0xe0) {
      length = 3;
      codepoint = c & 0x0f;
      minimum = 0x800;
    } else if ((c & 0xf8) == 0xf0) {
      length = 4;
      codepoint = c & 0x07;
      minimum = 0x10000;
    } else {
      return false;
    }
    if (i + length > input.size())
      return false;
    for (size_t j = 1; j < length; ++j) {
      const unsigned char continuation =
          static_cast<unsigned char>(input[i + j]);
      if ((continuation & 0xc0) != 0x80)
        return false;
      codepoint = (codepoint << 6) | (continuation & 0x3f);
    }
    if (codepoint < minimum || codepoint > 0x10ffff ||
        (codepoint >= 0xd800 && codepoint <= 0xdfff))
      return false;
    escaped << input.substr(i, length);
    i += length;
  }
  *out = escaped.str();
  return true;
}

std::string EscapeString(const std::string& input) {
  std::string escaped;
  if (!ValidUtf8AndEscape(input, &escaped))
    throw std::runtime_error("invalid UTF-8 in canonical identity JSON");
  return "\"" + escaped + "\"";
}

}

std::string InstrumentCanonicalJson(const Json& value) {
  switch (value.type()) {
    case Json::Type::kNull:
      return "null";
    case Json::Type::kBool:
      return value.as_bool() ? "true" : "false";
    case Json::Type::kInteger:
      if (value.as_int() < 0)
        throw std::runtime_error(
            "negative integers are forbidden in identity JSON");
      return std::to_string(value.as_int());
    case Json::Type::kUInteger: {
      uint64_t parsed = 0;
      if (!value.as_uinteger(&parsed))
        throw std::runtime_error("invalid unsigned integer in identity JSON");
      return std::to_string(parsed);
    }
    case Json::Type::kString:
      return EscapeString(value.as_string());
    case Json::Type::kArray: {
      std::string out = "[";
      bool first = true;
      for (const Json& item : value.array()) {
        if (!first)
          out.push_back(',');
        first = false;
        out += InstrumentCanonicalJson(item);
      }
      return out + "]";
    }
    case Json::Type::kObject: {
      std::string out = "{";
      bool first = true;
      for (const auto& [key, item] : value.object()) {
        if (!first)
          out.push_back(',');
        first = false;
        out += EscapeString(key) + ":" + InstrumentCanonicalJson(item);
      }
      return out + "}";
    }
    case Json::Type::kNumber:
      break;
  }
  throw std::runtime_error(
      "binary floating point is forbidden in identity JSON");
}

namespace {

bool Token(const std::string& value) {
  return !value.empty() &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return c >= 0x21 && c <= 0x7e;
         });
}

bool LowerHexDigest(const std::string& value) {
  return value.size() == 64 &&
         std::all_of(value.begin(), value.end(), [](unsigned char c) {
           return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
         });
}

bool Isin(const std::string& value) {
  if (value.size() != 12)
    return false;
  for (size_t i = 0; i < value.size(); ++i) {
    const unsigned char c = value[i];
    if (i < 2 && (c < 'A' || c > 'Z'))
      return false;
    if (i >= 2 && i < 11 && (c < 'A' || c > 'Z') && (c < '0' || c > '9'))
      return false;
    if (i == 11 && (c < '0' || c > '9'))
      return false;
  }
  return true;
}

bool HashId(const std::string& value, const std::string& prefix) {
  if (value.size() != prefix.size() + 32 || value.rfind(prefix, 0) != 0)
    return false;
  return std::all_of(
      value.begin() + static_cast<std::ptrdiff_t>(prefix.size()),
      value.end(),
      [](char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'); });
}

bool UnderlierId(const std::string& reference_class, const std::string& value) {
  if (reference_class == "CASH_EQUITY")
    return HashId(value, "NSE-CASH-");
  if (reference_class == "ETF")
    return HashId(value, "NIRNAY-ETF-");
  if (reference_class == "INDEX")
    return HashId(value, "NIRNAY-INDEX-") || HashId(value, "REFERENCE-INDEX-");
  if (reference_class == "CURRENCY_PAIR")
    return HashId(value, "REFERENCE-CURRENCY_PAIR-");
  if (reference_class == "COMMODITY")
    return HashId(value, "REFERENCE-COMMODITY-");
  return false;
}

bool ExactKeys(const Json::Object& object, const std::set<std::string>& keys) {
  if (object.size() != keys.size())
    return false;
  return std::ranges::all_of(object, [&keys](const auto& entry) {
    return keys.contains(entry.first);
  });
}

bool StringMember(const Json::Object& object, const std::string& name) {
  const auto value = object.find(name);
  return value != object.end() && value->second.type() == Json::Type::kString;
}

bool NullableStringMember(const Json::Object& object, const std::string& name) {
  const auto value = object.find(name);
  return value != object.end() && (value->second.is_null() ||
                                   value->second.type() == Json::Type::kString);
}

bool DateValue(const std::string& value) {
  if (value.size() != 10 || value[4] != '-' || value[7] != '-')
    return false;
  for (size_t i = 0; i < value.size(); ++i) {
    if (i == 4 || i == 7)
      continue;
    if (!std::isdigit(static_cast<unsigned char>(value[i])))
      return false;
  }
  const int year = std::stoi(value.substr(0, 4));
  const int month = std::stoi(value.substr(5, 2));
  const int day = std::stoi(value.substr(8, 2));
  if (year < 1 || month < 1 || month > 12 || day < 1)
    return false;
  static constexpr int kDays[] = {
      31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  const bool leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0;
  return day <= kDays[month - 1] + (month == 2 && leap ? 1 : 0);
}

bool Decimal(const std::string& input, std::string* normalized) {
  if (input.empty() || input.size() > 260)
    return false;
  const size_t dot = input.find('.');
  if (dot != std::string::npos && input.find('.', dot + 1) != std::string::npos)
    return false;
  const std::string integer = input.substr(0, dot);
  const std::string fraction =
      dot == std::string::npos ? "" : input.substr(dot + 1);
  if (integer.empty() || (dot != std::string::npos && fraction.empty()))
    return false;
  if (integer.size() > 1 && integer.front() == '0')
    return false;
  if (integer.front() == '+' || integer.front() == '-')
    return false;
  const auto digits = [](const std::string& part) {
    return std::all_of(part.begin(), part.end(), [](unsigned char c) {
      return std::isdigit(c);
    });
  };
  if (!digits(integer) || !digits(fraction))
    return false;
  if (integer.size() + fraction.size() > 128)
    return false;
  std::string trimmed = fraction;
  while (!trimmed.empty() && trimmed.back() == '0')
    trimmed.pop_back();
  bool nonzero = integer != "0";
  if (nonzero)
    *normalized = integer;
  else
    *normalized = "0";
  if (!trimmed.empty()) {
    *normalized += "." + trimmed;
    nonzero = true;
  }
  return nonzero;
}

bool AllowedField(const std::string& instrument_class,
                  const std::string& name,
                  bool reference_asset) {
  if (reference_asset) {
    const auto& rules = instrument_rules::ReferenceFields();
    const auto rule = rules.find(instrument_class);
    return rule != rules.end() &&
           std::find(rule->second.begin(), rule->second.end(), name) !=
               rule->second.end();
  }
  if (name == "exchange" || name == "segment")
    return false;
  if (name == "ets")
    return instrument_class == "ETF";
  const auto& identities = instrument_rules::IdentityFields();
  const auto identity = identities.find(instrument_class);
  if (identity != identities.end() &&
      std::find(identity->second.begin(), identity->second.end(), name) !=
          identity->second.end())
    return true;
  const auto& definitions = instrument_rules::DefinitionFields();
  const auto definition = definitions.find(instrument_class);
  return definition != definitions.end() &&
         std::find(definition->second.begin(),
                   definition->second.end(),
                   name) != definition->second.end();
}

bool NormalizeFields(const std::string& instrument_class,
                     const Json::Object& input,
                     Json::Object* output,
                     std::string* error,
                     bool reference_asset = false) {
  Json::Object fields = input;
  for (const auto& [name, value] : fields) {
    if (!AllowedField(instrument_class, name, reference_asset))
      return Fail(error, "unsupported identity field: " + name);
    if (value.type() != Json::Type::kString)
      return Fail(error, "identity fields must be decimal or text strings");
  }
  const auto series_alias = fields.find("ets");
  if (series_alias != fields.end()) {
    const auto series = fields.find("series");
    if (series != fields.end() &&
        series->second.as_string() != series_alias->second.as_string())
      return Fail(error, "series and ets must not conflict");
    fields["series"] = series_alias->second;
    fields.erase(series_alias);
  }
  const auto option = fields.find("option_type");
  if (option != fields.end()) {
    std::string value = option->second.as_string();
    std::transform(
        value.begin(), value.end(), value.begin(), [](unsigned char c) {
          return static_cast<char>(std::toupper(c));
        });
    if (value == "CALL")
      value = "CE";
    if (value == "PUT")
      value = "PE";
    if (value != "CE" && value != "PE")
      return Fail(error, "option_type must be CE, PE, CALL or PUT");
    option->second = Json::String(value);
  }
  if (const auto expiry = fields.find("expiry");
      expiry != fields.end() && !DateValue(expiry->second.as_string()))
    return Fail(error, "invalid expiry: expected an exchange calendar date");
  for (const char* name : {"lot_size", "tick_size", "multiplier", "strike"}) {
    const auto item = fields.find(name);
    if (item == fields.end())
      continue;
    std::string normalized;
    if (!Decimal(item->second.as_string(), &normalized))
      return Fail(error,
                  std::string("invalid ") + name +
                      ": expected positive decimal string");
    item->second = Json::String(normalized);
  }
  static const std::set<std::string> kTokens = {"exchange",
                                                "segment",
                                                "contract_series_id",
                                                "underlying_reference_id",
                                                "underlying_reference_class",
                                                "contract_id",
                                                "contract_schema_version",
                                                "approval_ref",
                                                "index_id",
                                                "currency",
                                                "isin",
                                                "trading_series",
                                                "series",
                                                "quote_convention",
                                                "delivery_mode",
                                                "settlement_type"};
  for (const auto& [name, value] : fields) {
    if (kTokens.contains(name) && !Token(value.as_string()))
      return Fail(error, "invalid " + name + ": expected visible ASCII token");
  }
  const auto isin = fields.find("isin");
  if (isin != fields.end() && !Isin(isin->second.as_string()))
    return Fail(error, "invalid isin");
  const auto underlier = fields.find("underlying_reference_class");
  if (underlier != fields.end()) {
    const auto& rules = instrument_rules::UnderlierClasses();
    const auto rule = rules.find(instrument_class);
    if (rule == rules.end())
      return Fail(error, "unknown instrument class: " + instrument_class);
    const auto& allowed = rule->second;
    if (std::find(allowed.begin(),
                  allowed.end(),
                  underlier->second.as_string()) == allowed.end())
      return Fail(error,
                  "underlying reference class is not permitted for " +
                      instrument_class);
    const auto reference_id = fields.find("underlying_reference_id");
    if (reference_id != fields.end() &&
        !UnderlierId(underlier->second.as_string(),
                     reference_id->second.as_string()))
      return Fail(error, "underlying reference ID does not match its class");
  }
  *output = std::move(fields);
  return true;
}

bool Definition(const std::string& instrument_class,
                const std::string& exchange,
                const std::string& segment,
                const Json::Object& input,
                Json::Object* out,
                std::string* error) {
  const auto& rules = instrument_rules::IdentityFields();
  const auto rule = rules.find(instrument_class);
  if (rule == rules.end())
    return Fail(error, "unknown instrument class: " + instrument_class);
  if (!Token(exchange) || !Token(segment))
    return Fail(error, "exchange and segment must be visible ASCII tokens");
  if (instrument_class == "CASH_EQUITY" &&
      (exchange != "NSE" || segment != "NSE_EQ"))
    return Fail(error, "legacy cash identity is restricted to NSE/NSE_EQ");
  Json::Object fields;
  if (!NormalizeFields(instrument_class, input, &fields, error))
    return false;
  for (const auto& name : rule->second) {
    if (name == "exchange" || name == "segment")
      continue;
    if (!fields.contains(name))
      return Fail(error, "missing required field: " + name);
  }
  if (instrument_class == "OTHER_APPROVED" && !fields.contains("approval_ref"))
    return Fail(error, "missing required field: approval_ref");
  *out = {{"exchange", Json::String(exchange)},
          {"fields", Json::ObjectValue(fields)},
          {"identity_schema_version", Json::String(kInstrumentContractVersion)},
          {"instrument_class", Json::String(instrument_class)},
          {"segment", Json::String(segment)}};
  return true;
}

Json::Object UnsignedRevision(const RegistryRevision& revision) {
  return RegistryRevisionJson(revision, false);
}

bool IntervalContains(const RegistryRecord& record,
                      const std::string& market_date) {
  if (!record.valid_from.empty() && market_date < record.valid_from)
    return false;
  return record.valid_to.empty() || market_date < record.valid_to;
}

bool SelectVisibleFamily(const std::pair<std::string, std::string>& family,
                         const std::vector<RegistryRecord>& rows,
                         RegistryRecord* selected,
                         std::string* error) {
  std::map<std::string, RegistryRecord> by_id;
  for (const auto& row : rows) {
    const auto [existing, inserted] = by_id.emplace(row.record_id, row);
    if (!inserted &&
        InstrumentCanonicalJson(
            Json::ObjectValue(RegistryRecordJson(existing->second))) !=
            InstrumentCanonicalJson(Json::ObjectValue(RegistryRecordJson(row))))
      return Fail(error,
                  "conflicting duplicate record in " + family.first + "/" +
                      family.second);
  }
  std::set<std::string> superseded;
  for (const auto& [id, row] : by_id) {
    if (!row.supersedes.empty()) {
      superseded.insert(row.supersedes);
      if (!by_id.contains(row.supersedes))
        return Fail(error,
                    "missing superseded parent in " + family.first + "/" +
                        family.second);
    }
  }
  std::vector<RegistryRecord> heads;
  for (const auto& [id, row] : by_id) {
    if (!superseded.contains(row.record_id))
      heads.push_back(row);
  }
  if (heads.size() != 1)
    return Fail(error,
                "multiple or missing visible heads in " + family.first + "/" +
                    family.second);
  RegistryRecord current = heads.front();
  std::set<std::string> seen;
  while (!current.supersedes.empty()) {
    if (!seen.insert(current.record_id).second)
      return Fail(
          error, "supersession cycle in " + family.first + "/" + family.second);
    current = by_id[current.supersedes];
  }
  *selected = heads.front();
  return true;
}

void VisibleRecords(const RegistryRevision& revision,
                    std::map<std::string, RegistryRecord>* visible,
                    std::map<std::string, std::string>* errors) {
  std::map<std::pair<std::string, std::string>, std::vector<RegistryRecord>>
      groups;
  std::map<std::string, RegistryRecord> envelopes;
  for (const auto& record : revision.records) {
    const auto family = std::make_pair(record.record_kind, record.family_id);
    groups[family].push_back(record);
    const auto previous = envelopes.find(record.record_id);
    if (previous != envelopes.end() &&
        InstrumentCanonicalJson(
            Json::ObjectValue(RegistryRecordJson(previous->second))) !=
            InstrumentCanonicalJson(
                Json::ObjectValue(RegistryRecordJson(record)))) {
      const std::string message =
          "conflicting duplicate record ID in registry revision: " +
          record.record_id;
      (*errors)[previous->second.record_kind + ":" +
                previous->second.family_id] = message;
      (*errors)[record.record_kind + ":" + record.family_id] = message;
    } else {
      envelopes[record.record_id] = record;
    }
  }
  for (const auto& [family, rows] : groups) {
    const std::string key = family.first + ":" + family.second;
    if (errors->count(key))
      continue;
    RegistryRecord selected;
    std::string error;
    if (SelectVisibleFamily(family, rows, &selected, &error))
      (*visible)[key] = selected;
    else
      (*errors)[key] = error;
  }
}

const RegistryRecord* RequiredVisible(
    const std::map<std::string, RegistryRecord>& visible,
    const std::map<std::string, std::string>& errors,
    const std::string& key,
    const std::string& label,
    std::string* error) {
  const auto failure = errors.find(key);
  if (failure != errors.end()) {
    Fail(error, failure->second);
    return nullptr;
  }
  const auto record = visible.find(key);
  if (record == visible.end()) {
    Fail(error, label + " is unresolved");
    return nullptr;
  }
  return &record->second;
}

bool KnownActive(const RegistryRecord& record,
                 const std::string& market_date,
                 int64_t known_at_utc_ns,
                 const std::string& label,
                 std::string* error) {
  if (record.tombstone)
    return Fail(error, label + " is unresolved");
  if (!IntervalContains(record, market_date))
    return Fail(error, label + " is outside its validity interval");
  if (record.observed_at_utc_ns > known_at_utc_ns ||
      record.ingested_at_utc_ns > known_at_utc_ns)
    return Fail(error, label + " is outside knowledge time");
  return true;
}

}

std::string InstrumentContractDigest() {
  return instrument_rules::IdentityContractDigest();
}

std::string InstrumentIdentityPreimage(const std::string& instrument_class,
                                       const std::string& exchange,
                                       const std::string& segment,
                                       const Json::Object& fields) {
  Json::Object definition;
  std::string error;
  if (!Definition(
          instrument_class, exchange, segment, fields, &definition, &error))
    throw std::runtime_error(error);
  const auto& rules = instrument_rules::IdentityFields();
  const auto& required = rules.at(instrument_class);
  Json::Object filtered;
  for (const auto& name : required) {
    if (name != "exchange" && name != "segment")
      filtered[name] = definition["fields"].object().at(name);
  }
  definition["fields"] = Json::ObjectValue(filtered);
  return std::string(kDomainSeparator, kDomainSeparatorLength) +
         InstrumentCanonicalJson(Json::ObjectValue(definition));
}

std::string DeriveInstrumentId(const std::string& instrument_class,
                               const std::string& exchange,
                               const std::string& segment,
                               const Json::Object& fields,
                               std::string* error) {
  Json::Object definition;
  if (!Definition(
          instrument_class, exchange, segment, fields, &definition, error))
    return "";
  if (instrument_class == "CASH_EQUITY") {
    const std::string components =
        std::string(kInstrumentContractVersion) + '\x1f' + exchange + '\x1f' +
        segment + '\x1f' +
        definition["fields"].object().at("isin").as_string() + '\x1f' +
        definition["fields"].object().at("trading_series").as_string();
    return "NSE-CASH-" + Sha256Hex(components).substr(0, 32);
  }
  const std::string digest = Sha256Hex(
      InstrumentIdentityPreimage(instrument_class, exchange, segment, fields));
  return "NIRNAY-" + instrument_class + "-" + digest.substr(0, 32);
}

std::string InstrumentDefinitionDigest(const std::string& instrument_class,
                                       const std::string& exchange,
                                       const std::string& segment,
                                       const Json::Object& fields,
                                       std::string* error) {
  Json::Object definition;
  if (!Definition(
          instrument_class, exchange, segment, fields, &definition, error))
    return "";
  return Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(definition)));
}

bool VerifyInstrumentDefinition(const std::string& instrument_class,
                                const std::string& exchange,
                                const std::string& segment,
                                const std::string& canonical_instrument_id,
                                const std::string& identity_definition_digest,
                                const Json::Object& fields,
                                std::string* error) {
  const std::string expected_id =
      DeriveInstrumentId(instrument_class, exchange, segment, fields, error);
  if (expected_id.empty())
    return false;
  if (canonical_instrument_id != expected_id)
    return Fail(error, "canonical instrument ID does not match definition");
  const std::string expected_digest = InstrumentDefinitionDigest(
      instrument_class, exchange, segment, fields, error);
  if (expected_digest.empty())
    return false;
  if (identity_definition_digest != expected_digest)
    return Fail(error, "identity definition digest mismatch");
  return true;
}

bool VerifyInstrumentDefinitionDocument(const Json& document,
                                        std::string* error) {
  static const std::set<std::string> required = {"canonical_instrument_id",
                                                 "exchange",
                                                 "fields",
                                                 "identity_definition_digest",
                                                 "identity_schema_version",
                                                 "instrument_class",
                                                 "segment"};
  if (document.type() != Json::Type::kObject ||
      !ExactKeys(document.object(), required))
    return Fail(error,
                "instrument definition envelope is incomplete or has extras");
  const auto& object = document.object();
  for (const auto& name : required) {
    if (name != "fields" && !StringMember(object, name))
      return Fail(error, "instrument definition members must be strings");
  }
  const auto fields = object.find("fields");
  const auto version = object.find("identity_schema_version");
  if (fields->second.type() != Json::Type::kObject)
    return Fail(error, "instrument definition fields must be an object");
  if (fields->second.object().contains("ets"))
    return Fail(error,
                "canonical definition documents require series, not ets");
  const auto option = fields->second.object().find("option_type");
  if (option != fields->second.object().end() &&
      (option->second.type() != Json::Type::kString ||
       (option->second.as_string() != "CE" &&
        option->second.as_string() != "PE")))
    return Fail(error, "canonical definition documents require CE or PE");
  if (version->second.as_string() != kInstrumentContractVersion)
    return Fail(error, "unsupported identity schema version");
  return VerifyInstrumentDefinition(
      object.at("instrument_class").as_string(),
      object.at("exchange").as_string(),
      object.at("segment").as_string(),
      object.at("canonical_instrument_id").as_string(),
      object.at("identity_definition_digest").as_string(),
      fields->second.object(),
      error);
}

std::string DeriveReferenceAssetId(const std::string& reference_class,
                                   const Json::Object& fields,
                                   std::string* error) {
  const auto& required = instrument_rules::ReferenceFields();
  const auto rule = required.find(reference_class);
  if (rule == required.end()) {
    if (error != nullptr)
      *error = "unsupported reference-asset class";
    return "";
  }
  Json::Object normalized;
  if (!NormalizeFields(reference_class, fields, &normalized, error, true))
    return "";
  Json::Object selected;
  for (const auto& name : rule->second) {
    const auto item = normalized.find(name);
    if (item == normalized.end()) {
      if (error != nullptr)
        *error = "missing required field: " + name;
      return "";
    }
    selected[name] = item->second;
  }
  const Json::Object payload = {
      {"fields", Json::ObjectValue(selected)},
      {"reference_class", Json::String(reference_class)},
      {"reference_schema_version", Json::String(kInstrumentContractVersion)}};
  const std::string digest =
      Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(payload)));
  return "REFERENCE-" + reference_class + "-" + digest.substr(0, 32);
}

Json::Object RegistryRecordJson(const RegistryRecord& record) {
  return {
      {"family_id", Json::String(record.family_id)},
      {"ingested_at_utc_ns", Json::UInteger(record.ingested_at_utc_ns)},
      {"observed_at_utc_ns", Json::UInteger(record.observed_at_utc_ns)},
      {"payload", Json::ObjectValue(record.payload)},
      {"payload_digest", Json::String(record.payload_digest)},
      {"record_id", Json::String(record.record_id)},
      {"record_kind", Json::String(record.record_kind)},
      {"registry_version", Json::String(record.registry_version)},
      {"source_digest", Json::String(record.source_digest)},
      {"supersedes",
       record.supersedes.empty() ? Json::Null()
                                 : Json::String(record.supersedes)},
      {"tombstone", Json::Bool(record.tombstone)},
      {"valid_from",
       record.valid_from.empty() ? Json::Null()
                                 : Json::String(record.valid_from)},
      {"valid_to",
       record.valid_to.empty() ? Json::Null() : Json::String(record.valid_to)}};
}

Json::Object RegistryRevisionJson(const RegistryRevision& revision,
                                  bool include_revision_digest) {
  std::vector<Json> records;
  records.reserve(revision.records.size());
  for (const auto& record : revision.records)
    records.push_back(Json::ObjectValue(RegistryRecordJson(record)));
  Json::Object result = {
      {"identity_contract_digest",
       Json::String(revision.identity_contract_digest)},
      {"records", Json::Array(records)},
      {"registry_version", Json::String(revision.registry_version)},
      {"resolver_algorithm_version",
       Json::String(revision.resolver_algorithm_version)}};
  if (include_revision_digest) {
    result["registry_revision_digest"] =
        Json::String(revision.registry_revision_digest);
  }
  return result;
}

Json::Object ResolutionProofJson(const ResolutionProof& proof) {
  return {
      {"canonical_instrument_id", Json::String(proof.canonical_instrument_id)},
      {"exchange", Json::String(proof.exchange)},
      {"identity_contract_digest",
       Json::String(proof.identity_contract_digest)},
      {"identity_definition_digest",
       Json::String(proof.identity_definition_digest)},
      {"identity_resolution_digest",
       Json::String(proof.identity_resolution_digest)},
      {"instrument_class", Json::String(proof.instrument_class)},
      {"known_at_utc_ns", Json::UInteger(proof.known_at_utc_ns)},
      {"listing_id", Json::String(proof.listing_id)},
      {"listing_observation_digest",
       Json::String(proof.listing_observation_digest)},
      {"market_date", Json::String(proof.market_date)},
      {"provider", Json::String(proof.provider)},
      {"provider_instrument_id", Json::String(proof.provider_instrument_id)},
      {"provider_mapping_observation_digest",
       Json::String(proof.provider_mapping_observation_digest)},
      {"registry_revision_digest",
       Json::String(proof.registry_revision_digest)},
      {"resolution_status", Json::String(proof.resolution_status)},
      {"segment", Json::String(proof.segment)}};
}

bool ParseResolutionProof(const Json& document,
                          ResolutionProof* out,
                          std::string* error) {
  static const std::set<std::string> keys = {
      "canonical_instrument_id",
      "exchange",
      "identity_contract_digest",
      "identity_definition_digest",
      "identity_resolution_digest",
      "instrument_class",
      "known_at_utc_ns",
      "listing_id",
      "listing_observation_digest",
      "market_date",
      "provider",
      "provider_instrument_id",
      "provider_mapping_observation_digest",
      "registry_revision_digest",
      "resolution_status",
      "segment"};
  if (out == nullptr)
    return Fail(error, "resolution proof output is required");
  if (document.type() != Json::Type::kObject ||
      !ExactKeys(document.object(), keys))
    return Fail(error, "resolution proof is incomplete or has extras");
  const auto& object = document.object();
  for (const auto& [name, value] : object) {
    if (name == "known_at_utc_ns")
      continue;
    if (!StringMember(object, name) || !Token(value.as_string()))
      return Fail(error, "resolution proof text member is invalid");
  }
  for (const char* name : {"identity_contract_digest",
                           "identity_definition_digest",
                           "identity_resolution_digest",
                           "listing_observation_digest",
                           "provider_mapping_observation_digest",
                           "registry_revision_digest"}) {
    if (!LowerHexDigest(object.at(name).as_string()))
      return Fail(error, "resolution proof digest member is invalid");
  }
  if (!DateValue(object.at("market_date").as_string()))
    return Fail(error, "resolution proof market date is invalid");
  int64_t known_at = 0;
  if (!object.at("known_at_utc_ns").as_integer(&known_at) || known_at <= 0)
    return Fail(error, "resolution proof knowledge time is invalid");
  ResolutionProof parsed;
  parsed.canonical_instrument_id =
      object.at("canonical_instrument_id").as_string();
  parsed.exchange = object.at("exchange").as_string();
  parsed.identity_contract_digest =
      object.at("identity_contract_digest").as_string();
  parsed.identity_definition_digest =
      object.at("identity_definition_digest").as_string();
  parsed.identity_resolution_digest =
      object.at("identity_resolution_digest").as_string();
  parsed.instrument_class = object.at("instrument_class").as_string();
  parsed.known_at_utc_ns = known_at;
  parsed.listing_id = object.at("listing_id").as_string();
  parsed.listing_observation_digest =
      object.at("listing_observation_digest").as_string();
  parsed.market_date = object.at("market_date").as_string();
  parsed.provider = object.at("provider").as_string();
  parsed.provider_instrument_id =
      object.at("provider_instrument_id").as_string();
  parsed.provider_mapping_observation_digest =
      object.at("provider_mapping_observation_digest").as_string();
  parsed.registry_revision_digest =
      object.at("registry_revision_digest").as_string();
  parsed.resolution_status = object.at("resolution_status").as_string();
  parsed.segment = object.at("segment").as_string();
  if (parsed.resolution_status != "RESOLVED")
    return Fail(error, "resolution proof is not resolved");
  *out = std::move(parsed);
  return true;
}

bool ParseRegistryRevision(const Json& document,
                           RegistryRevision* out,
                           std::string* error) {
  static const std::set<std::string> revision_keys = {
      "identity_contract_digest",
      "records",
      "registry_revision_digest",
      "registry_version",
      "resolver_algorithm_version"};
  static const std::set<std::string> record_keys = {"family_id",
                                                    "ingested_at_utc_ns",
                                                    "observed_at_utc_ns",
                                                    "payload",
                                                    "payload_digest",
                                                    "record_id",
                                                    "record_kind",
                                                    "registry_version",
                                                    "source_digest",
                                                    "supersedes",
                                                    "tombstone",
                                                    "valid_from",
                                                    "valid_to"};
  if (out == nullptr)
    return Fail(error, "registry revision output is required");
  if (document.type() != Json::Type::kObject ||
      !ExactKeys(document.object(), revision_keys))
    return Fail(error, "registry revision is incomplete or has extras");
  const auto& object = document.object();
  for (const char* name : {"identity_contract_digest",
                           "registry_revision_digest",
                           "registry_version",
                           "resolver_algorithm_version"}) {
    if (!StringMember(object, name))
      return Fail(error, "registry revision members must be strings");
  }
  const auto records = object.find("records");
  if (records->second.type() != Json::Type::kArray)
    return Fail(error, "registry records must be an array");
  RegistryRevision parsed;
  parsed.identity_contract_digest =
      object.at("identity_contract_digest").as_string();
  parsed.registry_revision_digest =
      object.at("registry_revision_digest").as_string();
  parsed.resolver_algorithm_version =
      object.at("resolver_algorithm_version").as_string();
  parsed.registry_version = object.at("registry_version").as_string();
  for (const Json& value : records->second.array()) {
    if (value.type() != Json::Type::kObject ||
        !ExactKeys(value.object(), record_keys))
      return Fail(error, "registry record is incomplete or has extras");
    const auto& row = value.object();
    for (const char* name : {"family_id",
                             "payload_digest",
                             "record_id",
                             "record_kind",
                             "registry_version",
                             "source_digest"}) {
      if (!StringMember(row, name))
        return Fail(error, "registry record members must be strings");
    }
    for (const char* name : {"valid_from", "valid_to", "supersedes"}) {
      if (!NullableStringMember(row, name))
        return Fail(error,
                    "registry dates and supersedes must be strings or null");
    }
    const auto payload = row.find("payload");
    const auto tombstone = row.find("tombstone");
    if (payload->second.type() != Json::Type::kObject ||
        tombstone->second.type() != Json::Type::kBool)
      return Fail(error, "invalid registry payload or tombstone type");
    int64_t observed = 0;
    int64_t ingested = 0;
    if (!row.at("observed_at_utc_ns").as_integer(&observed) ||
        !row.at("ingested_at_utc_ns").as_integer(&ingested) || observed < 1 ||
        ingested < 1)
      return Fail(error,
                  "registry timestamps must be positive signed integers");
    RegistryRecord record;
    record.record_kind = row.at("record_kind").as_string();
    record.record_id = row.at("record_id").as_string();
    record.family_id = row.at("family_id").as_string();
    record.payload = payload->second.object();
    record.payload_digest = row.at("payload_digest").as_string();
    record.valid_from =
        row.at("valid_from").is_null() ? "" : row.at("valid_from").as_string();
    record.valid_to =
        row.at("valid_to").is_null() ? "" : row.at("valid_to").as_string();
    record.observed_at_utc_ns = observed;
    record.ingested_at_utc_ns = ingested;
    record.source_digest = row.at("source_digest").as_string();
    record.supersedes =
        row.at("supersedes").is_null() ? "" : row.at("supersedes").as_string();
    record.tombstone = tombstone->second.as_bool();
    record.registry_version = row.at("registry_version").as_string();
    parsed.records.push_back(std::move(record));
  }
  *out = std::move(parsed);
  return ValidateRegistryRevision(*out, error);
}

bool ValidateRegistryRevision(const RegistryRevision& revision,
                              std::string* error) {
  try {
    if (revision.registry_version != kInstrumentRegistryVersion)
      return Fail(error, "unsupported registry version");
    if (revision.resolver_algorithm_version != kInstrumentResolverVersion)
      return Fail(error, "unsupported resolver algorithm");
    if (revision.identity_contract_digest != InstrumentContractDigest())
      return Fail(error, "identity contract digest mismatch");
    std::vector<RegistryRecord> ordered = revision.records;
    std::sort(
        ordered.begin(),
        ordered.end(),
        [](const auto& left, const auto& right) {
          return std::tie(left.record_kind, left.family_id, left.record_id) <
                 std::tie(right.record_kind, right.family_id, right.record_id);
        });
    if (ordered.size() != revision.records.size())
      return Fail(error, "registry records are not in canonical order");
    for (size_t i = 0; i < ordered.size(); ++i) {
      if (ordered[i].record_id != revision.records[i].record_id ||
          ordered[i].record_kind != revision.records[i].record_kind ||
          ordered[i].family_id != revision.records[i].family_id)
        return Fail(error, "registry records are not in canonical order");
    }
    static const std::set<std::string> kinds = {"INSTRUMENT_DEFINITION",
                                                "LISTING",
                                                "PROVIDER_MAPPING",
                                                "REFERENCE_ASSET"};
    for (const auto& row : ordered) {
      if (!kinds.contains(row.record_kind))
        return Fail(error, "unsupported registry record kind");
      if (!Token(row.record_id) || !Token(row.family_id))
        return Fail(error,
                    "record and family IDs must be visible ASCII tokens");
      if (row.registry_version != kInstrumentRegistryVersion)
        return Fail(error, "foreign registry record version");
      if (row.observed_at_utc_ns < 1 || row.ingested_at_utc_ns < 1)
        return Fail(error, "observed and ingested times must be positive");
      if (row.ingested_at_utc_ns < row.observed_at_utc_ns)
        return Fail(error, "ingested time precedes observed time");
      if (!LowerHexDigest(row.payload_digest))
        return Fail(error, "invalid payload digest format");
      if (Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(row.payload))) !=
          row.payload_digest)
        return Fail(error, "payload digest mismatch");
      if (!LowerHexDigest(row.source_digest))
        return Fail(error, "invalid source digest");
      if (!row.valid_from.empty() && !DateValue(row.valid_from))
        return Fail(error, "invalid valid_from date");
      if (!row.valid_to.empty() && !DateValue(row.valid_to))
        return Fail(error, "invalid valid_to date");
      if (!row.valid_from.empty() && !row.valid_to.empty() &&
          row.valid_from >= row.valid_to)
        return Fail(error, "valid_from must precede valid_to");
    }
    const std::string expected = Sha256Hex(
        InstrumentCanonicalJson(Json::ObjectValue(UnsignedRevision(revision))));
    if (!LowerHexDigest(revision.registry_revision_digest) ||
        expected != revision.registry_revision_digest)
      return Fail(error, "registry revision digest mismatch");
    return true;
  } catch (const std::exception& exception) {
    return Fail(
        error,
        std::string("invalid registry canonical JSON: ") + exception.what());
  }
}

namespace {

bool ResolveUnderlier(const std::map<std::string, RegistryRecord>& visible,
                      const std::map<std::string, std::string>& errors,
                      const std::string& instrument_class,
                      const Json::Object& fields,
                      const std::string& market_date,
                      int64_t known_at_utc_ns,
                      std::string* error) {
  static const std::set<std::string> derivative_classes = {"EQUITY_FUTURE",
                                                           "EQUITY_OPTION",
                                                           "CURRENCY_FUTURE",
                                                           "CURRENCY_OPTION",
                                                           "COMMODITY_FUTURE",
                                                           "COMMODITY_OPTION"};
  if (!derivative_classes.contains(instrument_class))
    return true;
  const std::string reference_class =
      fields.at("underlying_reference_class").as_string();
  const std::string reference_id =
      fields.at("underlying_reference_id").as_string();
  if (reference_id.rfind("REFERENCE-", 0) == 0) {
    static const std::set<std::string> required = {"fields",
                                                   "reference_asset_id",
                                                   "reference_class",
                                                   "reference_schema_version"};
    const RegistryRecord* reference =
        RequiredVisible(visible,
                        errors,
                        "REFERENCE_ASSET:" + reference_id,
                        "reference asset",
                        error);
    if (reference == nullptr ||
        !KnownActive(
            *reference, market_date, known_at_utc_ns, "reference asset", error))
      return false;
    if (!ExactKeys(reference->payload, required))
      return Fail(error,
                  "reference asset envelope is incomplete or has extras");
    for (const char* name : {"reference_asset_id",
                             "reference_class",
                             "reference_schema_version"}) {
      if (!StringMember(reference->payload, name))
        return Fail(error, "reference asset envelope fields must be strings");
    }
    const auto reference_fields = reference->payload.find("fields");
    if (reference_fields->second.type() != Json::Type::kObject)
      return Fail(error, "reference asset fields must be an object");
    if (reference->payload.at("reference_schema_version").as_string() !=
        kInstrumentContractVersion)
      return Fail(error, "unsupported reference schema version");
    if (reference->payload.at("reference_class").as_string() != reference_class)
      return Fail(error, "reference asset class mismatch");
    if (reference->payload.at("reference_asset_id").as_string() != reference_id)
      return Fail(error, "reference asset identity mismatch");
    const std::string expected = DeriveReferenceAssetId(
        reference_class, reference_fields->second.object(), error);
    if (expected.empty())
      return false;
    return expected == reference_id
               ? true
               : Fail(error, "reference asset identity mismatch");
  }
  const RegistryRecord* definition =
      RequiredVisible(visible,
                      errors,
                      "INSTRUMENT_DEFINITION:" + reference_id,
                      "underlier definition",
                      error);
  if (definition == nullptr || !KnownActive(*definition,
                                            market_date,
                                            known_at_utc_ns,
                                            "underlier definition",
                                            error))
    return false;
  if (!VerifyInstrumentDefinitionDocument(
          Json::ObjectValue(definition->payload), error))
    return false;
  if (definition->payload.at("instrument_class").as_string() != reference_class)
    return Fail(error, "underlier definition class mismatch");
  if (definition->payload.at("canonical_instrument_id").as_string() !=
      reference_id)
    return Fail(error, "underlier definition identity mismatch");
  return true;
}

}

bool ResolveProviderInstrument(const RegistryRevision& revision,
                               const std::string& provider,
                               const std::string& provider_instrument_id,
                               const std::string& market_date,
                               int64_t known_at_utc_ns,
                               ResolutionProof* out,
                               std::string* error) {
  if (out == nullptr)
    return Fail(error, "resolution output is required");
  if (!Token(provider) || !Token(provider_instrument_id))
    return Fail(error, "provider and provider instrument ID must be tokens");
  if (!DateValue(market_date))
    return Fail(error, "invalid market_date");
  if (known_at_utc_ns < 1)
    return Fail(error, "known_at_utc_ns must be positive");
  if (!ValidateRegistryRevision(revision, error))
    return false;
  std::map<std::string, RegistryRecord> visible;
  std::map<std::string, std::string> lifecycle_errors;
  VisibleRecords(revision, &visible, &lifecycle_errors);
  const RegistryRecord* mapping = RequiredVisible(
      visible,
      lifecycle_errors,
      "PROVIDER_MAPPING:" + provider + ":" + provider_instrument_id,
      "provider mapping",
      error);
  if (mapping == nullptr ||
      !KnownActive(
          *mapping, market_date, known_at_utc_ns, "provider mapping", error))
    return false;
  static const std::set<std::string> mapping_keys = {
      "listing_id", "provider", "provider_instrument_id"};
  if (!ExactKeys(mapping->payload, mapping_keys) ||
      !StringMember(mapping->payload, "listing_id") ||
      !StringMember(mapping->payload, "provider") ||
      !StringMember(mapping->payload, "provider_instrument_id") ||
      mapping->payload.at("provider").as_string() != provider ||
      mapping->payload.at("provider_instrument_id").as_string() !=
          provider_instrument_id)
    return Fail(error, "provider mapping payload mismatch");
  const std::string listing_id = mapping->payload.at("listing_id").as_string();
  if (!Token(listing_id))
    return Fail(error, "invalid listing ID");
  const RegistryRecord* listing = RequiredVisible(
      visible, lifecycle_errors, "LISTING:" + listing_id, "listing", error);
  if (listing == nullptr ||
      !KnownActive(*listing, market_date, known_at_utc_ns, "listing", error))
    return false;
  static const std::set<std::string> listing_keys = {
      "canonical_instrument_id", "listing_id", "trading_symbol"};
  if (!ExactKeys(listing->payload, listing_keys) ||
      !StringMember(listing->payload, "canonical_instrument_id") ||
      !StringMember(listing->payload, "listing_id") ||
      !StringMember(listing->payload, "trading_symbol") ||
      listing->payload.at("listing_id").as_string() != listing_id)
    return Fail(error, "listing payload mismatch");
  const std::string canonical_id =
      listing->payload.at("canonical_instrument_id").as_string();
  if (!Token(canonical_id))
    return Fail(error, "invalid canonical instrument ID");
  const RegistryRecord* definition =
      RequiredVisible(visible,
                      lifecycle_errors,
                      "INSTRUMENT_DEFINITION:" + canonical_id,
                      "instrument definition",
                      error);
  if (definition == nullptr || !KnownActive(*definition,
                                            market_date,
                                            known_at_utc_ns,
                                            "instrument definition",
                                            error))
    return false;
  if (!VerifyInstrumentDefinitionDocument(
          Json::ObjectValue(definition->payload), error))
    return false;
  if (definition->payload.at("canonical_instrument_id").as_string() !=
      canonical_id)
    return Fail(error, "definition identity mismatch");

  std::set<std::string> candidate_families;
  for (const auto& row : revision.records) {
    const auto candidate = row.payload.find("canonical_instrument_id");
    if (row.record_kind == "LISTING" && candidate != row.payload.end() &&
        candidate->second.type() == Json::Type::kString &&
        candidate->second.as_string() == canonical_id)
      candidate_families.insert(row.family_id);
  }
  std::vector<const RegistryRecord*> active_listings;
  for (const auto& family : candidate_families) {
    const std::string key = "LISTING:" + family;
    const auto failure = lifecycle_errors.find(key);
    if (failure != lifecycle_errors.end())
      return Fail(error, failure->second);
    const auto candidate = visible.find(key);
    if (candidate == visible.end())
      continue;
    const auto candidate_id =
        candidate->second.payload.find("canonical_instrument_id");
    if (!candidate->second.tombstone &&
        IntervalContains(candidate->second, market_date) &&
        candidate->second.observed_at_utc_ns <= known_at_utc_ns &&
        candidate->second.ingested_at_utc_ns <= known_at_utc_ns &&
        candidate_id != candidate->second.payload.end() &&
        candidate_id->second.type() == Json::Type::kString &&
        candidate_id->second.as_string() == canonical_id)
      active_listings.push_back(&candidate->second);
  }
  if (active_listings.size() != 1 ||
      active_listings.front()->record_id != listing->record_id ||
      active_listings.front()->family_id != listing->family_id)
    return Fail(error, "exactly one active listing is required");

  const std::string& instrument_class =
      definition->payload.at("instrument_class").as_string();
  if (!ResolveUnderlier(visible,
                        lifecycle_errors,
                        instrument_class,
                        definition->payload.at("fields").object(),
                        market_date,
                        known_at_utc_ns,
                        error))
    return false;
  const std::string& exchange = definition->payload.at("exchange").as_string();
  const std::string& segment = definition->payload.at("segment").as_string();
  const std::string& digest =
      definition->payload.at("identity_definition_digest").as_string();
  ResolutionProof proof;
  proof.canonical_instrument_id = canonical_id;
  proof.exchange = exchange;
  proof.segment = segment;
  proof.instrument_class = instrument_class;
  proof.identity_contract_digest = revision.identity_contract_digest;
  proof.identity_definition_digest = digest;
  proof.listing_id = listing_id;
  proof.listing_observation_digest = listing->payload_digest;
  proof.provider = provider;
  proof.provider_instrument_id = provider_instrument_id;
  proof.provider_mapping_observation_digest = mapping->payload_digest;
  proof.registry_revision_digest = revision.registry_revision_digest;
  proof.market_date = market_date;
  proof.known_at_utc_ns = known_at_utc_ns;
  Json::Object unsigned_proof = ResolutionProofJson(proof);
  unsigned_proof.erase("identity_resolution_digest");
  proof.identity_resolution_digest =
      Sha256Hex(InstrumentCanonicalJson(Json::ObjectValue(unsigned_proof)));
  *out = std::move(proof);
  return true;
}

bool VerifyResolutionProof(const ResolutionProof& proof,
                           const RegistryRevision& revision,
                           std::string* error) {
  ResolutionProof expected;
  if (!ResolveProviderInstrument(revision,
                                 proof.provider,
                                 proof.provider_instrument_id,
                                 proof.market_date,
                                 proof.known_at_utc_ns,
                                 &expected,
                                 error))
    return false;
  return InstrumentCanonicalJson(
             Json::ObjectValue(ResolutionProofJson(expected))) ==
                 InstrumentCanonicalJson(
                     Json::ObjectValue(ResolutionProofJson(proof)))
             ? true
             : Fail(error, "identity resolution proof mismatch");
}

}
