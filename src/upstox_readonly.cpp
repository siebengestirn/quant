#include "upstox_readonly.hpp"

#include <arpa/inet.h>

#include <cmath>
#include <limits>
#include <set>

namespace nirnay {
namespace {

using quant::HttpResponse;
using quant::Json;

bool String(const Json& object, const char* key, std::string* out) {
  const Json* value = object.Find(key);
  if (value == nullptr || value->type() != Json::Type::kString)
    return false;
  *out = value->as_string();
  return !out->empty() && out->find_first_of("\r\n") == std::string::npos;
}

bool Boolean(const Json& object, const char* key, bool* out) {
  const Json* value = object.Find(key);
  if (value == nullptr || value->type() != Json::Type::kBool)
    return false;
  *out = value->as_bool();
  return true;
}

bool StringSet(const Json& object,
               const char* key,
               std::set<std::string>* out) {
  const Json* value = object.Find(key);
  if (value == nullptr || value->type() != Json::Type::kArray)
    return false;
  for (const Json& item : value->array()) {
    if (item.type() != Json::Type::kString || item.as_string().empty() ||
        !out->insert(item.as_string()).second)
      return false;
  }
  return true;
}

bool Envelope(const std::string& raw, Json* data) {
  Json root;
  std::string error;
  if (!Json::Parse(raw, &root, &error) || root.type() != Json::Type::kObject)
    return false;
  const Json* status = root.Find("status");
  const Json* payload = root.Find("data");
  if (status == nullptr || status->type() != Json::Type::kString ||
      status->as_string() != "success" || payload == nullptr)
    return false;
  *data = *payload;
  return true;
}

bool ValidIp(const std::string& value) {
  unsigned char address[16];
  return inet_pton(AF_INET, value.c_str(), address) == 1 ||
         inet_pton(AF_INET6, value.c_str(), address) == 1;
}

}  // namespace

bool ParseUpstoxProfileReadOnly(const Json& data,
                                UpstoxReadOnlySnapshot* snapshot) {
  if (snapshot == nullptr || data.type() != Json::Type::kObject)
    return false;
  std::string user_id;
  bool active = false;
  std::set<std::string> exchanges;
  std::set<std::string> products;
  std::set<std::string> order_types;
  if (!String(data, "user_id", &user_id) ||
      !Boolean(data, "is_active", &active) ||
      !StringSet(data, "exchanges", &exchanges) ||
      !StringSet(data, "products", &products) ||
      !StringSet(data, "order_types", &order_types))
    return false;
  snapshot->profile_active = active;
  snapshot->nse_entitled = exchanges.count("NSE") != 0;
  snapshot->delivery_product_enabled =
      products.count("D") != 0 || products.count("CNC") != 0;
  snapshot->intraday_product_enabled =
      products.count("I") != 0 || products.count("MIS") != 0;
  snapshot->market_and_limit_enabled =
      order_types.count("MARKET") != 0 && order_types.count("LIMIT") != 0;
  return true;
}

bool ParseUpstoxStaticIpsReadOnly(const Json& data,
                                  UpstoxReadOnlySnapshot* snapshot) {
  if (snapshot == nullptr || data.type() != Json::Type::kObject)
    return false;
  std::string primary;
  if (!String(data, "primary_ip", &primary) || !ValidIp(primary))
    return false;
  std::string secondary;
  const Json* optional = data.Find("secondary_ip");
  if (optional != nullptr && !optional->is_null()) {
    if (!String(data, "secondary_ip", &secondary) || !ValidIp(secondary) ||
        secondary == primary)
      return false;
  }
  snapshot->registered_ip_count = secondary.empty() ? 1 : 2;
  return true;
}

bool ParseUpstoxKillSwitchReadOnly(const Json& data,
                                   UpstoxReadOnlySnapshot* snapshot) {
  if (snapshot == nullptr || data.type() != Json::Type::kArray ||
      data.array().empty())
    return false;
  bool found = false;
  std::set<std::string> seen;
  for (const Json& row : data.array()) {
    std::string segment;
    std::string status;
    bool enabled = false;
    if (row.type() != Json::Type::kObject ||
        !String(row, "segment", &segment) ||
        !String(row, "segment_status", &status) ||
        !Boolean(row, "kill_switch_enabled", &enabled) ||
        (status != "ACTIVE" && status != "INACTIVE") ||
        !seen.insert(segment).second)
      return false;
    if (segment == "NSE_EQ") {
      found = true;
      snapshot->nse_eq_segment_active = status == "ACTIVE";
      snapshot->nse_eq_kill_switch_enabled = enabled;
    }
  }
  return found;
}

bool ParseUpstoxFundsReadOnly(const Json& data,
                              UpstoxReadOnlySnapshot* snapshot) {
  if (snapshot == nullptr || data.type() != Json::Type::kObject)
    return false;
  const Json* equity = data.Find("equity");
  const Json* available =
      equity == nullptr ? nullptr : equity->Find("available_margin");
  if (available == nullptr || (available->type() != Json::Type::kNumber &&
                               !available->is_exact_integer()))
    return false;
  const double value =
      available->as_double(std::numeric_limits<double>::quiet_NaN());
  if (!std::isfinite(value))
    return false;
  snapshot->funds_available = value > 0.0;
  return true;
}

UpstoxReadOnlyGateway::UpstoxReadOnlyGateway(quant::Config config)
    : config_(std::move(config)) {
}

UpstoxReadOnlySnapshot UpstoxReadOnlyGateway::Check() const {
  UpstoxReadOnlySnapshot snapshot;
  const quant::Secret token =
      quant::ResolveSecret(config_, "UPSTOX_ANALYTICS_TOKEN");
  if (token.value.empty()) {
    snapshot.detail = "read-only analytics token absent";
    return snapshot;
  }
  const quant::HttpClient http(config_.http_timeout_seconds);
  auto fetch = [&](const std::string& path,
                   auto parser,
                   std::string* digest,
                   const char* stage) {
    const HttpResponse response =
        http.Get("https://api.upstox.com/v2" + path,
                 {{"Authorization", "Bearer " + token.value},
                  {"Accept", "application/json"}});
    if (!response.error.empty() || response.status != 200) {
      snapshot.detail = std::string("read-only request failed: ") + stage +
                        " (http=" + std::to_string(response.status) + ")";
      return false;
    }
    Json data;
    if (!Envelope(response.body, &data) || !parser(data, &snapshot)) {
      snapshot.detail = std::string("read-only payload rejected: ") + stage;
      return false;
    }
    *digest = quant::Sha256Hex(response.body);
    return true;
  };
  if (!fetch("/user/profile",
             ParseUpstoxProfileReadOnly,
             &snapshot.profile_sha256,
             "profile"))
    return snapshot;
  if (!fetch("/user/ip",
             ParseUpstoxStaticIpsReadOnly,
             &snapshot.static_ip_sha256,
             "registered_ip_metadata"))
    return snapshot;
  if (!fetch("/user/kill-switch",
             ParseUpstoxKillSwitchReadOnly,
             &snapshot.kill_switch_sha256,
             "kill_switch"))
    return snapshot;
  if (!fetch("/user/get-funds-and-margin",
             ParseUpstoxFundsReadOnly,
             &snapshot.funds_sha256,
             "funds"))
    return snapshot;
  snapshot.read_ok = true;
  snapshot.detail =
      "read-only account evidence parsed; no order endpoint contacted";
  return snapshot;
}

}  // namespace nirnay
