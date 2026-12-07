#ifndef NIRNAY_UPSTOX_READONLY_HPP_
#define NIRNAY_UPSTOX_READONLY_HPP_

#include "quant.hpp"

namespace nirnay {

struct UpstoxReadOnlySnapshot {
  bool read_ok = false;
  bool profile_active = false;
  bool nse_entitled = false;
  bool delivery_product_enabled = false;
  bool intraday_product_enabled = false;
  bool market_and_limit_enabled = false;
  bool nse_eq_segment_active = false;
  bool nse_eq_kill_switch_enabled = true;
  bool funds_available = false;
  int registered_ip_count = 0;
  std::string profile_sha256;
  std::string static_ip_sha256;
  std::string kill_switch_sha256;
  std::string funds_sha256;
  std::string detail;
};

class UpstoxReadOnlyGateway {
 public:
  explicit UpstoxReadOnlyGateway(quant::Config config);
  UpstoxReadOnlySnapshot Check() const;

 private:
  quant::Config config_;
};

// Offline parsers for documented provider response contracts. These functions
// do not establish network provenance or order permission.
bool ParseUpstoxProfileReadOnly(const quant::Json& data,
                                UpstoxReadOnlySnapshot* snapshot);
bool ParseUpstoxStaticIpsReadOnly(const quant::Json& data,
                                  UpstoxReadOnlySnapshot* snapshot);
bool ParseUpstoxKillSwitchReadOnly(const quant::Json& data,
                                   UpstoxReadOnlySnapshot* snapshot);
bool ParseUpstoxFundsReadOnly(const quant::Json& data,
                              UpstoxReadOnlySnapshot* snapshot);

}  // namespace nirnay

#endif  // NIRNAY_UPSTOX_READONLY_HPP_
