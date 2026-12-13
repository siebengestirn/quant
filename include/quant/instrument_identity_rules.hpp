// Generated from contracts/instrument-identity-v1.schema.json.
#ifndef NIRNAY_QUANT_INSTRUMENT_IDENTITY_RULES_HPP_
#define NIRNAY_QUANT_INSTRUMENT_IDENTITY_RULES_HPP_

#include <map>
#include <string>
#include <vector>

namespace quant::instrument_rules {

inline const std::string& IdentityContractDigest() {
  static const std::string value =
      "ee1a7e5903175c3a9771f746c2475bcf46cf4b012f47b06fe61b70b1cd071421";
  return value;
}

inline const std::map<std::string, std::vector<std::string>>& IdentityFields() {
  static const std::map<std::string, std::vector<std::string>> value = {
      {"CASH_EQUITY", {"exchange", "segment", "isin", "trading_series"}},
      {"COMMODITY_FUTURE",
       {"exchange",
        "segment",
        "contract_series_id",
        "underlying_reference_class",
        "underlying_reference_id",
        "expiry"}},
      {"COMMODITY_OPTION",
       {"exchange",
        "segment",
        "contract_series_id",
        "underlying_reference_class",
        "underlying_reference_id",
        "expiry",
        "strike",
        "option_type"}},
      {"CURRENCY_FUTURE",
       {"exchange",
        "segment",
        "contract_series_id",
        "underlying_reference_class",
        "underlying_reference_id",
        "expiry"}},
      {"CURRENCY_OPTION",
       {"exchange",
        "segment",
        "contract_series_id",
        "underlying_reference_class",
        "underlying_reference_id",
        "expiry",
        "strike",
        "option_type"}},
      {"EQUITY_FUTURE",
       {"exchange",
        "segment",
        "contract_series_id",
        "underlying_reference_class",
        "underlying_reference_id",
        "expiry"}},
      {"EQUITY_OPTION",
       {"exchange",
        "segment",
        "contract_series_id",
        "underlying_reference_class",
        "underlying_reference_id",
        "expiry",
        "strike",
        "option_type"}},
      {"ETF", {"exchange", "segment", "isin", "series"}},
      {"INDEX", {"exchange", "segment", "index_id", "currency"}},
      {"OTHER_APPROVED",
       {"exchange", "segment", "contract_id", "contract_schema_version"}}};
  return value;
}

inline const std::map<std::string, std::vector<std::string>>&
DefinitionFields() {
  static const std::map<std::string, std::vector<std::string>> value = {
      {"CASH_EQUITY", {"tick_size", "lot_size", "multiplier"}},
      {"COMMODITY_FUTURE",
       {"quote_convention",
        "delivery_mode",
        "settlement_type",
        "tick_size",
        "lot_size",
        "multiplier"}},
      {"COMMODITY_OPTION",
       {"quote_convention",
        "delivery_mode",
        "settlement_type",
        "tick_size",
        "lot_size",
        "multiplier"}},
      {"CURRENCY_FUTURE",
       {"quote_convention", "tick_size", "lot_size", "multiplier"}},
      {"CURRENCY_OPTION",
       {"quote_convention", "tick_size", "lot_size", "multiplier"}},
      {"EQUITY_FUTURE", {"tick_size", "lot_size", "multiplier"}},
      {"EQUITY_OPTION", {"tick_size", "lot_size", "multiplier"}},
      {"ETF", {"tick_size", "lot_size", "multiplier"}},
      {"INDEX", {}},
      {"OTHER_APPROVED", {"approval_ref"}}};
  return value;
}

inline const std::map<std::string, std::vector<std::string>>&
UnderlierClasses() {
  static const std::map<std::string, std::vector<std::string>> value = {
      {"CASH_EQUITY", {}},
      {"COMMODITY_FUTURE", {"COMMODITY"}},
      {"COMMODITY_OPTION", {"COMMODITY"}},
      {"CURRENCY_FUTURE", {"CURRENCY_PAIR"}},
      {"CURRENCY_OPTION", {"CURRENCY_PAIR"}},
      {"EQUITY_FUTURE", {"CASH_EQUITY", "ETF", "INDEX"}},
      {"EQUITY_OPTION", {"CASH_EQUITY", "ETF", "INDEX"}},
      {"ETF", {}},
      {"INDEX", {}},
      {"OTHER_APPROVED", {}}};
  return value;
}

inline const std::map<std::string, std::vector<std::string>>&
ReferenceFields() {
  static const std::map<std::string, std::vector<std::string>> value = {
      {"COMMODITY", {"exchange", "segment", "contract_id"}},
      {"CURRENCY_PAIR", {"exchange", "segment", "currency"}},
      {"INDEX", {"exchange", "segment", "index_id", "currency"}}};
  return value;
}

}  // namespace quant::instrument_rules

#endif  // NIRNAY_QUANT_INSTRUMENT_IDENTITY_RULES_HPP_
