#ifndef NIRNAY_FINANCIAL_LIFECYCLE_HPP_
#define NIRNAY_FINANCIAL_LIFECYCLE_HPP_

#include "accounting.hpp"

#include <cstdint>
#include <string>

namespace nirnay {
namespace financial_lifecycle {

// A reservation is bound to its order by the caller. BUY reserves only cash;
// SELL reserves only instrument quantity. Original amounts are immutable after
// initialization, while remaining amounts track holds not yet consumed or
// released. status is exactly "RESERVED" or "RELEASED".
struct Reservation {
  std::string status;
  int64_t original_cash_paise = 0;
  int64_t remaining_cash_paise = 0;
  int64_t original_quantity = 0;
  int64_t remaining_quantity = 0;
};

// BUY requires positive authorized cash and zero authorized sell quantity.
// SELL requires zero authorized cash and authorized sell quantity exactly equal
// to order_quantity; in particular, a SELL needs no cash reserve.
bool InitialReservation(accounting::BrokerFill::Side side,
                        int64_t order_quantity,
                        int64_t authorized_cash_paise,
                        int64_t authorized_sell_quantity,
                        Reservation* out,
                        std::string* error);

// Validates both the reservation's internal invariants and its binding to the
// supplied side and order quantity. A released reservation retains its original
// amounts but has no remaining cash or quantity hold.
bool ValidateReservation(const Reservation& reservation,
                         accounting::BrokerFill::Side side,
                         int64_t order_quantity,
                         std::string* error);

// previously_filled_quantity is the caller's cumulative filled quantity before
// this fill for the same order. The fill side must match, the cumulative
// quantity cannot exceed order_quantity, and a fill cannot be applied after
// release. SELL also requires remaining_quantity == order_quantity -
// previously_filled_quantity, preventing a mismatched fill history from
// consuming the wrong hold. Partial fills stay RESERVED. The completing fill
// releases every remaining hold, including an unused BUY cash buffer.
bool ApplyFill(const Reservation& reservation,
               accounting::BrokerFill::Side side,
               int64_t order_quantity,
               int64_t previously_filled_quantity,
               const accounting::BrokerFill& fill,
               Reservation* out,
               std::string* error);

// Explicitly releases all remaining holds while preserving original amounts.
// Release is deliberately not idempotent: a second release is rejected so a
// caller cannot mistake a duplicate lifecycle action for the first release.
bool ReleaseReservation(const Reservation& reservation,
                        Reservation* out,
                        std::string* error);

// All operations with an output have a strong output guarantee: out is
// unchanged on failure, and null output pointers are rejected. Successful
// operations clear a non-null error string. These functions perform no fill
// deduplication, persistence, authentication, or order-identity lookup.

}  // namespace financial_lifecycle
}  // namespace nirnay

#endif  // NIRNAY_FINANCIAL_LIFECYCLE_HPP_
