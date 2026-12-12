"""Generated from contracts/instrument-identity-v1.schema.json."""

CONTRACT_DIGEST = "ee1a7e5903175c3a9771f746c2475bcf46cf4b012f47b06fe61b70b1cd071421"

CLASS_RULES = {
  "CASH_EQUITY": {
    "definition_fields": [
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "isin",
      "trading_series"
    ],
    "underlier_classes": []
  },
  "COMMODITY_FUTURE": {
    "definition_fields": [
      "quote_convention",
      "delivery_mode",
      "settlement_type",
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "contract_series_id",
      "underlying_reference_class",
      "underlying_reference_id",
      "expiry"
    ],
    "underlier_classes": [
      "COMMODITY"
    ]
  },
  "COMMODITY_OPTION": {
    "definition_fields": [
      "quote_convention",
      "delivery_mode",
      "settlement_type",
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "contract_series_id",
      "underlying_reference_class",
      "underlying_reference_id",
      "expiry",
      "strike",
      "option_type"
    ],
    "underlier_classes": [
      "COMMODITY"
    ]
  },
  "CURRENCY_FUTURE": {
    "definition_fields": [
      "quote_convention",
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "contract_series_id",
      "underlying_reference_class",
      "underlying_reference_id",
      "expiry"
    ],
    "underlier_classes": [
      "CURRENCY_PAIR"
    ]
  },
  "CURRENCY_OPTION": {
    "definition_fields": [
      "quote_convention",
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "contract_series_id",
      "underlying_reference_class",
      "underlying_reference_id",
      "expiry",
      "strike",
      "option_type"
    ],
    "underlier_classes": [
      "CURRENCY_PAIR"
    ]
  },
  "EQUITY_FUTURE": {
    "definition_fields": [
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "contract_series_id",
      "underlying_reference_class",
      "underlying_reference_id",
      "expiry"
    ],
    "underlier_classes": [
      "CASH_EQUITY",
      "ETF",
      "INDEX"
    ]
  },
  "EQUITY_OPTION": {
    "definition_fields": [
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "contract_series_id",
      "underlying_reference_class",
      "underlying_reference_id",
      "expiry",
      "strike",
      "option_type"
    ],
    "underlier_classes": [
      "CASH_EQUITY",
      "ETF",
      "INDEX"
    ]
  },
  "ETF": {
    "definition_fields": [
      "tick_size",
      "lot_size",
      "multiplier"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "isin",
      "series"
    ],
    "underlier_classes": []
  },
  "INDEX": {
    "definition_fields": [],
    "identity_fields": [
      "exchange",
      "segment",
      "index_id",
      "currency"
    ],
    "underlier_classes": []
  },
  "OTHER_APPROVED": {
    "definition_fields": [
      "approval_ref"
    ],
    "identity_fields": [
      "exchange",
      "segment",
      "contract_id",
      "contract_schema_version"
    ],
    "underlier_classes": []
  }
}

REFERENCE_RULES = {
  "COMMODITY": {
    "identity_fields": [
      "exchange",
      "segment",
      "contract_id"
    ]
  },
  "CURRENCY_PAIR": {
    "identity_fields": [
      "exchange",
      "segment",
      "currency"
    ]
  },
  "INDEX": {
    "identity_fields": [
      "exchange",
      "segment",
      "index_id",
      "currency"
    ]
  }
}
