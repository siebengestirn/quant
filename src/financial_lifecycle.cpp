#include "financial_lifecycle.hpp"

#include <limits>
#include <utility>

namespace nirnay {
namespace financial_lifecycle {
namespace {

using Side = accounting::BrokerFill::Side;

bool Reject(std::string* error, const std::string& reason) {
  if (error != nullptr) {
    *error = reason;
  }
  return false;
}

bool Accept(std::string* error) {
  if (error != nullptr) {
    error->clear();
  }
  return true;
}

bool IsValidSide(Side side) {
  return side == Side::kBuy || side == Side::kSell;
}

bool CheckedAddNonNegative(int64_t left, int64_t right, int64_t* out) {
  if (left < 0 || right < 0 ||
      left > std::numeric_limits<int64_t>::max() - right) {
    return false;
  }
  if (out != nullptr) {
    *out = left + right;
  }
  return true;
}

bool ValidateShape(const Reservation& reservation,
                   Side* reserve_side,
                   std::string* error) {
  const bool reserved = reservation.status == "RESERVED";
  const bool released = reservation.status == "RELEASED";
  if (!reserved && !released) {
    return Reject(error, "reservation status must be RESERVED or RELEASED");
  }
  if (reservation.original_cash_paise < 0 ||
      reservation.remaining_cash_paise < 0 ||
      reservation.original_quantity < 0 || reservation.remaining_quantity < 0) {
    return Reject(error, "reservation amounts cannot be negative");
  }

  const bool buy =
      reservation.original_cash_paise > 0 && reservation.original_quantity == 0;
  const bool sell =
      reservation.original_cash_paise == 0 && reservation.original_quantity > 0;
  if (buy == sell) {
    return Reject(
        error,
        "reservation originals must describe exactly one BUY or SELL hold");
  }

  if (buy) {
    if (reservation.remaining_quantity != 0) {
      return Reject(error, "BUY reservation cannot hold instrument quantity");
    }
    if (reservation.remaining_cash_paise > reservation.original_cash_paise) {
      return Reject(error, "BUY remaining cash cannot exceed original cash");
    }
  } else {
    if (reservation.remaining_cash_paise != 0) {
      return Reject(error, "SELL reservation cannot hold cash");
    }
    if (reservation.remaining_quantity > reservation.original_quantity) {
      return Reject(error,
                    "SELL remaining quantity cannot exceed original quantity");
    }
    if (reserved && reservation.remaining_quantity == 0) {
      return Reject(
          error,
          "SELL reservation with no remaining quantity must be RELEASED");
    }
  }

  if (released && (reservation.remaining_cash_paise != 0 ||
                   reservation.remaining_quantity != 0)) {
    return Reject(error, "RELEASED reservation cannot retain any hold");
  }
  if (reserve_side != nullptr) {
    *reserve_side = buy ? Side::kBuy : Side::kSell;
  }
  return true;
}

}

bool InitialEstimatedBuyReservation(int64_t order_quantity,
                                    quant::Money authorized_turnover,
                                    const quant::CostBreakdown& costs,
                                    Reservation* out,
                                    std::string* error) {
  quant::Money required;
  if (!quant::FeeInclusiveBuyCash(authorized_turnover, costs, &required, error))
    return false;
  int64_t required_paise = 0;
  if (!required.TryPaise(&required_paise))
    return Reject(error, "fee-inclusive BUY reservation is invalid");
  return InitialReservation(
      Side::kBuy, order_quantity, required_paise, 0, out, error);
}

bool InitialReservation(Side side,
                        int64_t order_quantity,
                        int64_t authorized_cash_paise,
                        int64_t authorized_sell_quantity,
                        Reservation* out,
                        std::string* error) {
  if (out == nullptr) {
    return Reject(error, "reservation output is required");
  }
  if (!IsValidSide(side)) {
    return Reject(error, "reservation side must be BUY or SELL");
  }
  if (order_quantity <= 0) {
    return Reject(error, "order quantity must be positive");
  }

  Reservation candidate;
  candidate.status = "RESERVED";
  if (side == Side::kBuy) {
    if (authorized_cash_paise <= 0) {
      return Reject(error, "BUY authorized cash must be positive paise");
    }
    if (authorized_sell_quantity != 0) {
      return Reject(error, "BUY authorized sell quantity must be zero");
    }
    candidate.original_cash_paise = authorized_cash_paise;
    candidate.remaining_cash_paise = authorized_cash_paise;
  } else {
    if (authorized_cash_paise != 0) {
      return Reject(error, "SELL authorized cash must be zero");
    }
    if (authorized_sell_quantity != order_quantity) {
      return Reject(error,
                    "SELL authorized sell quantity must equal order quantity");
    }
    candidate.original_quantity = order_quantity;
    candidate.remaining_quantity = order_quantity;
  }

  *out = std::move(candidate);
  return Accept(error);
}

bool ValidateReservation(const Reservation& reservation,
                         Side side,
                         int64_t order_quantity,
                         std::string* error) {
  if (!IsValidSide(side)) {
    return Reject(error, "reservation side must be BUY or SELL");
  }
  if (order_quantity <= 0) {
    return Reject(error, "order quantity must be positive");
  }

  Side reserve_side = Side::kBuy;
  if (!ValidateShape(reservation, &reserve_side, error)) {
    return false;
  }
  if (reserve_side != side) {
    return Reject(error, "reservation hold does not match order side");
  }
  if (side == Side::kSell && reservation.original_quantity != order_quantity) {
    return Reject(error, "SELL original quantity must equal order quantity");
  }
  return Accept(error);
}

bool ApplyFill(const Reservation& reservation,
               Side side,
               int64_t order_quantity,
               int64_t previously_filled_quantity,
               const accounting::BrokerFill& fill,
               Reservation* out,
               std::string* error) {
  if (out == nullptr) {
    return Reject(error, "reservation output is required");
  }
  if (!ValidateReservation(reservation, side, order_quantity, error)) {
    return false;
  }
  if (reservation.status != "RESERVED") {
    return Reject(error, "cannot apply a fill to a RELEASED reservation");
  }
  if (previously_filled_quantity < 0 ||
      previously_filled_quantity >= order_quantity) {
    return Reject(error,
                  "previously filled quantity must be in [0, order quantity)");
  }

  accounting::AccountingEntry entry;
  if (!accounting::BuildAccountingEntry(fill, &entry, error)) {
    return false;
  }
  if (fill.side != side) {
    return Reject(error, "fill side does not match reservation side");
  }

  int64_t cumulative_filled_quantity = 0;
  if (!CheckedAddNonNegative(previously_filled_quantity,
                             fill.quantity,
                             &cumulative_filled_quantity)) {
    return Reject(error, "signed 64-bit cumulative filled quantity overflow");
  }
  if (cumulative_filled_quantity > order_quantity) {
    return Reject(error, "fill would overfill the order quantity");
  }

  Reservation candidate = reservation;
  if (side == Side::kBuy) {
    int64_t cash_required_paise = 0;
    if (!CheckedAddNonNegative(
            entry.gross_paise, fill.fees_paise, &cash_required_paise)) {
      return Reject(error, "signed 64-bit fill gross plus fees overflow");
    }
    if (cash_required_paise > reservation.remaining_cash_paise) {
      return Reject(error, "fill gross plus fees exceeds remaining BUY cash");
    }
    candidate.remaining_cash_paise =
        reservation.remaining_cash_paise - cash_required_paise;
  } else {
    const int64_t expected_remaining_quantity =
        order_quantity - previously_filled_quantity;
    if (reservation.remaining_quantity != expected_remaining_quantity) {
      return Reject(
          error, "SELL remaining quantity is inconsistent with filled history");
    }
    if (fill.quantity > reservation.remaining_quantity) {
      return Reject(error, "fill quantity exceeds remaining SELL reserve");
    }
    candidate.remaining_quantity =
        reservation.remaining_quantity - fill.quantity;
  }

  if (cumulative_filled_quantity == order_quantity) {
    candidate.status = "RELEASED";
    candidate.remaining_cash_paise = 0;
    candidate.remaining_quantity = 0;
  }

  *out = std::move(candidate);
  return Accept(error);
}

bool ReleaseReservation(const Reservation& reservation,
                        Reservation* out,
                        std::string* error) {
  if (out == nullptr) {
    return Reject(error, "reservation output is required");
  }
  if (!ValidateShape(reservation, nullptr, error)) {
    return false;
  }
  if (reservation.status == "RELEASED") {
    return Reject(error,
                  "reservation is already RELEASED; release is not idempotent");
  }

  Reservation candidate = reservation;
  candidate.status = "RELEASED";
  candidate.remaining_cash_paise = 0;
  candidate.remaining_quantity = 0;
  *out = std::move(candidate);
  return Accept(error);
}

}
}
