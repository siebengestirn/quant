Read-only Upstox market-data qualification

Watchlist: upstox-qualification-watchlist.txt
Starter universe: 41 NSE cash equities and 17 NSE indices.
Selection snapshot: Upstox NSE BOD master dated 2026-11-26.

This watchlist is historical, not a current registry. Every live run must
supply a freshly downloaded official complete BOD JSON/GZIP master through
--instrument-master. The runner verifies all requested instrument_key values
against that supplied master before Keychain lookup or any authenticated API
request. The output report records the supplied master file's SHA-256 and
record counts. This confirms key presence, not independent origin attestation.

Do not add an access token, API key, API secret or account data to this file.
