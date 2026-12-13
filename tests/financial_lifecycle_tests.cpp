#include "financial_lifecycle.hpp"

#include <cstdint>
#include <exception>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>

namespace {

using nirnay::accounting::BrokerFill;
using nirnay::financial_lifecycle::Reservation;
using Side = BrokerFill::Side;
namespace lifecycle = nirnay::financial_lifecycle;

int checks = 0;
int failures = 0;

void Check(bool condition, const char* message) {
  ++checks;
  if (!condition) {
    ++failures;
    std::cout << "FAIL: " << message << "\n";
  }
}

BrokerFill ValidFill(Side side = Side::kBuy,
                     int64_t quantity = 1,
                     int64_t price_paise = 1000,
                     int64_t fees_paise = 0) {
  BrokerFill fill;
  fill.broker = "upstox";
  fill.execution_id = "execution-0001";
  fill.proposal_id = "proposal-0001";
  fill.legal_entity = "legal-entity";
  fill.account_id = "account-0001";
  fill.canonical_instrument_id = "NSE-CASH-RELIANCE";
  fill.side = side;
  fill.quantity = quantity;
  fill.price_paise = price_paise;
  fill.fees_paise = fees_paise;
  fill.occurred_at_utc_ns = 1750000000000000000LL;
  fill.recorded_at_utc_ns = fill.occurred_at_utc_ns + 1;
  fill.raw_evidence_sha256 = std::string(64, 'a');
  return fill;
}

Reservation Initial(Side side,
                    int64_t order_quantity,
                    int64_t authorized_cash_paise,
                    int64_t authorized_sell_quantity) {
  Reservation reservation;
  std::string error;
  if (!lifecycle::InitialReservation(side,
                                     order_quantity,
                                     authorized_cash_paise,
                                     authorized_sell_quantity,
                                     &reservation,
                                     &error)) {
    throw std::runtime_error("valid test reservation failed: " + error);
  }
  return reservation;
}

bool SameReservation(const Reservation& left, const Reservation& right) {
  return left.status == right.status &&
         left.original_cash_paise == right.original_cash_paise &&
         left.remaining_cash_paise == right.remaining_cash_paise &&
         left.original_quantity == right.original_quantity &&
         left.remaining_quantity == right.remaining_quantity;
}

Reservation Sentinel() {
  Reservation reservation;
  reservation.status = "UNCHANGED";
  reservation.original_cash_paise = 111;
  reservation.remaining_cash_paise = 112;
  reservation.original_quantity = 113;
  reservation.remaining_quantity = 114;
  return reservation;
}

void ExpectInitialFailure(Side side,
                          int64_t order_quantity,
                          int64_t authorized_cash_paise,
                          int64_t authorized_sell_quantity,
                          const char* message) {
  Reservation out = Sentinel();
  const Reservation expected = out;
  std::string error = "stale error";
  Check(!lifecycle::InitialReservation(side,
                                       order_quantity,
                                       authorized_cash_paise,
                                       authorized_sell_quantity,
                                       &out,
                                       &error) &&
            SameReservation(out, expected),
        message);
  Check(!error.empty(), "failed initialization reports a reason");
}

void ExpectApplyFailure(const Reservation& reservation,
                        Side side,
                        int64_t order_quantity,
                        int64_t previously_filled_quantity,
                        const BrokerFill& fill,
                        const char* message) {
  Reservation out = Sentinel();
  const Reservation expected = out;
  std::string error = "stale error";
  Check(!lifecycle::ApplyFill(reservation,
                              side,
                              order_quantity,
                              previously_filled_quantity,
                              fill,
                              &out,
                              &error) &&
            SameReservation(out, expected),
        message);
  Check(!error.empty(), "failed fill application reports a reason");
}

void ExpectReleaseFailure(const Reservation& reservation, const char* message) {
  Reservation out = Sentinel();
  const Reservation expected = out;
  std::string error = "stale error";
  Check(!lifecycle::ReleaseReservation(reservation, &out, &error) &&
            SameReservation(out, expected),
        message);
  Check(!error.empty(), "failed release reports a reason");
}

void TestInitialReservation() {
  std::string error = "stale error";
  Reservation buy = Sentinel();
  Check(lifecycle::InitialReservation(Side::kBuy, 7, 100000, 0, &buy, &error),
        "BUY initialization accepts a positive cash authorization");
  Check(error.empty(), "successful initialization clears a stale error");
  Check(buy.status == "RESERVED" && buy.original_cash_paise == 100000 &&
            buy.remaining_cash_paise == 100000 && buy.original_quantity == 0 &&
            buy.remaining_quantity == 0,
        "BUY initialization reserves only cash");
  Check(lifecycle::ValidateReservation(buy, Side::kBuy, 7, nullptr),
        "BUY initialization permits null error output during validation");

  Reservation sell;
  Check(lifecycle::InitialReservation(Side::kSell, 7, 0, 7, &sell, &error),
        "SELL initialization explicitly accepts zero cash");
  Check(sell.status == "RESERVED" && sell.original_cash_paise == 0 &&
            sell.remaining_cash_paise == 0 && sell.original_quantity == 7 &&
            sell.remaining_quantity == 7,
        "SELL initialization reserves exactly the order quantity");
  Check(lifecycle::ValidateReservation(sell, Side::kSell, 7, &error) &&
            error.empty(),
        "zero-cash SELL reservation validates");

  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  Reservation maximum;
  Check(lifecycle::InitialReservation(
            Side::kBuy, kMax, kMax, 0, &maximum, nullptr) &&
            maximum.remaining_cash_paise == kMax,
        "initialization accepts the exact int64 cash and quantity boundary");

  ExpectInitialFailure(static_cast<Side>(99),
                       7,
                       1000,
                       0,
                       "unknown reservation side is rejected");
  ExpectInitialFailure(
      Side::kBuy, 0, 1000, 0, "zero order quantity is rejected");
  ExpectInitialFailure(
      Side::kSell, -1, 0, -1, "negative order quantity is rejected");
  ExpectInitialFailure(Side::kBuy, 7, 0, 0, "zero-cash BUY is rejected");
  ExpectInitialFailure(Side::kBuy, 7, -1, 0, "negative BUY cash is rejected");
  ExpectInitialFailure(
      Side::kBuy, 7, 1000, -1, "negative BUY sell authorization is rejected");
  ExpectInitialFailure(
      Side::kBuy, 7, 1000, 1, "BUY cannot reserve sell quantity");
  ExpectInitialFailure(Side::kSell, 7, 1, 7, "SELL cannot reserve cash");
  ExpectInitialFailure(
      Side::kSell, 7, -1, 7, "negative SELL cash authorization is rejected");
  ExpectInitialFailure(
      Side::kSell, 7, 0, 0, "zero SELL quantity authorization is rejected");
  ExpectInitialFailure(Side::kSell,
                       7,
                       0,
                       6,
                       "insufficient SELL quantity authorization is rejected");
  ExpectInitialFailure(
      Side::kSell, 7, 0, 8, "excess SELL quantity authorization is rejected");
  ExpectInitialFailure(Side::kSell,
                       7,
                       0,
                       -7,
                       "negative SELL quantity authorization is rejected");

  Check(
      !lifecycle::InitialReservation(Side::kBuy, 7, 1000, 0, nullptr, &error) &&
          !error.empty(),
      "null initialization output is rejected");
}

void TestReservationValidation() {
  Reservation buy = Initial(Side::kBuy, 7, 100000, 0);
  Reservation sell = Initial(Side::kSell, 7, 0, 7);
  std::string error = "stale error";
  Check(lifecycle::ValidateReservation(buy, Side::kBuy, 7, &error) &&
            error.empty(),
        "valid BUY reservation clears stale validation error");
  Check(lifecycle::ValidateReservation(sell, Side::kSell, 7, &error),
        "valid SELL reservation validates");
  Check(!lifecycle::ValidateReservation(buy, Side::kSell, 7, &error),
        "BUY hold cannot validate as a SELL");
  Check(!lifecycle::ValidateReservation(sell, Side::kBuy, 7, &error),
        "SELL hold cannot validate as a BUY");
  Check(!lifecycle::ValidateReservation(buy, static_cast<Side>(99), 7, &error),
        "validation rejects an unknown side");
  Check(!lifecycle::ValidateReservation(buy, Side::kBuy, 0, &error) &&
            !lifecycle::ValidateReservation(buy, Side::kBuy, -1, &error),
        "validation rejects non-positive order quantities");
  Check(!lifecycle::ValidateReservation(sell, Side::kSell, 8, &error),
        "SELL original quantity must match the supplied order");

  Reservation invalid = buy;
  invalid.status.clear();
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "empty reservation status is rejected");
  invalid.status = "reserved";
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "reservation status is case-sensitive and closed");
  invalid = buy;
  invalid.original_cash_paise = -1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "negative original cash is rejected");
  invalid = buy;
  invalid.remaining_cash_paise = -1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "negative remaining cash is rejected");
  invalid = buy;
  invalid.original_quantity = -1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "negative original quantity is rejected");
  invalid = buy;
  invalid.remaining_quantity = -1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "negative remaining quantity is rejected");
  invalid = buy;
  invalid.original_cash_paise = 0;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "BUY must retain positive original cash");
  invalid = buy;
  invalid.original_quantity = 1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "BUY cannot have an original quantity hold");
  invalid = buy;
  invalid.remaining_quantity = 1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "BUY cannot have a remaining quantity hold");
  invalid = buy;
  invalid.remaining_cash_paise = invalid.original_cash_paise + 1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "BUY remaining cash cannot grow beyond its original hold");
  invalid = buy;
  invalid.original_quantity = 7;
  invalid.original_cash_paise = 100000;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "mixed cash and quantity originals are rejected");

  invalid = sell;
  invalid.original_cash_paise = 1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kSell, 7, &error),
        "SELL cannot have original cash");
  invalid = sell;
  invalid.remaining_cash_paise = 1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kSell, 7, &error),
        "SELL cannot have remaining cash");
  invalid = sell;
  invalid.original_quantity = 0;
  Check(!lifecycle::ValidateReservation(invalid, Side::kSell, 7, &error),
        "SELL must retain positive original quantity");
  invalid = sell;
  invalid.remaining_quantity = 8;
  Check(!lifecycle::ValidateReservation(invalid, Side::kSell, 7, &error),
        "SELL remaining quantity cannot exceed its original hold");
  invalid = sell;
  invalid.remaining_quantity = 0;
  Check(!lifecycle::ValidateReservation(invalid, Side::kSell, 7, &error),
        "fully consumed SELL hold cannot remain RESERVED");

  Reservation released_buy;
  Reservation released_sell;
  Check(lifecycle::ReleaseReservation(buy, &released_buy, &error) &&
            lifecycle::ReleaseReservation(sell, &released_sell, &error),
        "valid reservations can be released for validation tests");
  Check(
      lifecycle::ValidateReservation(released_buy, Side::kBuy, 7, &error) &&
          lifecycle::ValidateReservation(released_sell, Side::kSell, 7, &error),
      "released BUY and SELL representations validate");
  invalid = released_buy;
  invalid.remaining_cash_paise = 1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kBuy, 7, &error),
        "released BUY cannot retain cash");
  invalid = released_sell;
  invalid.remaining_quantity = 1;
  Check(!lifecycle::ValidateReservation(invalid, Side::kSell, 7, &error),
        "released SELL cannot retain quantity");
  Check(!lifecycle::ValidateReservation(Reservation{}, Side::kBuy, 1, &error),
        "default-constructed reservation is not implicitly valid");
}

void TestBuyLifecycle() {
  Reservation buy = Initial(Side::kBuy, 7, 100000, 0);
  std::string error = "stale error";
  Reservation partial;
  Check(lifecycle::ApplyFill(buy,
                             Side::kBuy,
                             7,
                             0,
                             ValidFill(Side::kBuy, 3, 1000, 17),
                             &partial,
                             &error),
        "first partial BUY fill succeeds");
  Check(error.empty(), "successful BUY fill clears stale error");
  Check(partial.status == "RESERVED" && partial.original_cash_paise == 100000 &&
            partial.remaining_cash_paise == 96983 &&
            partial.original_quantity == 0 && partial.remaining_quantity == 0,
        "BUY partial fill deducts exact gross plus fees and stays RESERVED");
  Check(lifecycle::ValidateReservation(partial, Side::kBuy, 7, &error),
        "partially consumed BUY reservation validates");

  Reservation complete;
  Check(lifecycle::ApplyFill(partial,
                             Side::kBuy,
                             7,
                             3,
                             ValidFill(Side::kBuy, 4, 1200, 23),
                             &complete,
                             &error),
        "completing BUY fill succeeds");
  Check(
      complete.status == "RELEASED" && complete.original_cash_paise == 100000 &&
          complete.remaining_cash_paise == 0 &&
          complete.original_quantity == 0 && complete.remaining_quantity == 0,
      "BUY completion releases the unused cash buffer and preserves original");
  Check(lifecycle::ValidateReservation(complete, Side::kBuy, 7, &error),
        "automatically released BUY reservation validates");
  ExpectApplyFailure(complete,
                     Side::kBuy,
                     7,
                     7,
                     ValidFill(),
                     "BUY fill after automatic release is rejected");

  Reservation exact = Initial(Side::kBuy, 2, 202, 0);
  Reservation exact_complete;
  Check(lifecycle::ApplyFill(exact,
                             Side::kBuy,
                             2,
                             0,
                             ValidFill(Side::kBuy, 2, 100, 2),
                             &exact_complete,
                             nullptr) &&
            exact_complete.status == "RELEASED" &&
            exact_complete.remaining_cash_paise == 0,
        "BUY accepts exact cash use and null error output");

  Reservation exhausted = Initial(Side::kBuy, 7, 3017, 0);
  Reservation exhausted_partial;
  Check(lifecycle::ApplyFill(exhausted,
                             Side::kBuy,
                             7,
                             0,
                             ValidFill(Side::kBuy, 3, 1000, 17),
                             &exhausted_partial,
                             &error) &&
            exhausted_partial.status == "RESERVED" &&
            exhausted_partial.remaining_cash_paise == 0,
        "partial BUY remains RESERVED even when its cash hold reaches zero");
  ExpectApplyFailure(exhausted_partial,
                     Side::kBuy,
                     7,
                     3,
                     ValidFill(Side::kBuy, 1, 1, 0),
                     "exhausted partial BUY cannot fund another fill");

  Reservation in_place = Initial(Side::kBuy, 3, 1000, 0);
  Check(lifecycle::ApplyFill(in_place,
                             Side::kBuy,
                             3,
                             0,
                             ValidFill(Side::kBuy, 1, 100, 0),
                             &in_place,
                             &error) &&
            in_place.status == "RESERVED" &&
            in_place.original_cash_paise == 1000 &&
            in_place.remaining_cash_paise == 900,
        "successful in-place BUY transition uses a candidate before commit");

  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     0,
                     ValidFill(Side::kBuy, 1, 100001, 0),
                     "BUY gross above remaining reserve is rejected");
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     0,
                     ValidFill(Side::kBuy, 1, 100000, 1),
                     "BUY fees are included in the reserve limit");
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     2,
                     ValidFill(Side::kBuy, 6, 1, 0),
                     "BUY cumulative overfill is rejected");

  Reservation aliased_failure = buy;
  const Reservation before_failure = aliased_failure;
  Check(!lifecycle::ApplyFill(aliased_failure,
                              Side::kBuy,
                              7,
                              0,
                              ValidFill(Side::kBuy, 1, 100001, 0),
                              &aliased_failure,
                              &error) &&
            SameReservation(aliased_failure, before_failure),
        "failed in-place BUY transition preserves its output");

  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  Reservation boundary = Initial(Side::kBuy, kMax, kMax, 0);
  Reservation boundary_partial;
  Check(lifecycle::ApplyFill(boundary,
                             Side::kBuy,
                             kMax,
                             0,
                             ValidFill(Side::kBuy, kMax - 1, 1, 1),
                             &boundary_partial,
                             &error) &&
            boundary_partial.status == "RESERVED" &&
            boundary_partial.remaining_cash_paise == 0,
        "BUY accepts exact int64 gross plus fees without overflow");
  ExpectApplyFailure(boundary,
                     Side::kBuy,
                     kMax,
                     0,
                     ValidFill(Side::kBuy, kMax, 2, 0),
                     "BUY quantity times price overflow is rejected");
  ExpectApplyFailure(boundary,
                     Side::kBuy,
                     kMax,
                     0,
                     ValidFill(Side::kBuy, kMax, 1, 1),
                     "BUY gross plus fees overflow is rejected");
  ExpectApplyFailure(boundary,
                     Side::kBuy,
                     kMax,
                     kMax - 1,
                     ValidFill(Side::kBuy, kMax, 1, 0),
                     "BUY cumulative quantity overflow is rejected");
}

void TestSellLifecycle() {
  Reservation sell = Initial(Side::kSell, 7, 0, 7);
  std::string error;
  Reservation partial;
  Check(lifecycle::ApplyFill(sell,
                             Side::kSell,
                             7,
                             0,
                             ValidFill(Side::kSell, 3, 900, 11),
                             &partial,
                             &error),
        "first zero-cash SELL partial fill succeeds");
  Check(partial.status == "RESERVED" && partial.original_cash_paise == 0 &&
            partial.remaining_cash_paise == 0 &&
            partial.original_quantity == 7 && partial.remaining_quantity == 4,
        "SELL partial consumes quantity only and leaves cash at zero");
  Check(lifecycle::ValidateReservation(partial, Side::kSell, 7, &error),
        "partially consumed SELL reservation validates");

  ExpectApplyFailure(
      partial,
      Side::kSell,
      7,
      0,
      ValidFill(Side::kSell, 1, 900, 0),
      "SELL hold inconsistent with claimed fill history is rejected");
  ExpectApplyFailure(partial,
                     Side::kSell,
                     7,
                     3,
                     ValidFill(Side::kSell, 5, 900, 0),
                     "SELL cumulative overfill is rejected");

  Reservation complete;
  Check(lifecycle::ApplyFill(partial,
                             Side::kSell,
                             7,
                             3,
                             ValidFill(Side::kSell, 4, 950, 13),
                             &complete,
                             &error),
        "completing zero-cash SELL fill succeeds");
  Check(complete.status == "RELEASED" && complete.original_cash_paise == 0 &&
            complete.remaining_cash_paise == 0 &&
            complete.original_quantity == 7 && complete.remaining_quantity == 0,
        "SELL completion releases quantity and preserves original quantity");
  Check(lifecycle::ValidateReservation(complete, Side::kSell, 7, &error),
        "automatically released SELL reservation validates");
  ExpectApplyFailure(complete,
                     Side::kSell,
                     7,
                     7,
                     ValidFill(Side::kSell),
                     "SELL fill after automatic release is rejected");

  Reservation in_place = Initial(Side::kSell, 3, 0, 3);
  Check(lifecycle::ApplyFill(in_place,
                             Side::kSell,
                             3,
                             0,
                             ValidFill(Side::kSell, 1, 100, 0),
                             &in_place,
                             nullptr) &&
            in_place.status == "RESERVED" && in_place.original_quantity == 3 &&
            in_place.remaining_quantity == 2,
        "successful in-place SELL transition preserves original quantity");

  Reservation single = Initial(Side::kSell, 5, 0, 5);
  Reservation single_complete;
  Check(lifecycle::ApplyFill(single,
                             Side::kSell,
                             5,
                             0,
                             ValidFill(Side::kSell, 5, 100, 0),
                             &single_complete,
                             &error) &&
            single_complete.status == "RELEASED" &&
            single_complete.remaining_quantity == 0,
        "single full SELL fill immediately releases the reservation");

  constexpr int64_t kMax = std::numeric_limits<int64_t>::max();
  Reservation boundary = Initial(Side::kSell, kMax, 0, kMax);
  ExpectApplyFailure(boundary,
                     Side::kSell,
                     kMax,
                     0,
                     ValidFill(Side::kSell, kMax, 2, 0),
                     "SELL still rejects fill gross overflow");
  ExpectApplyFailure(boundary,
                     Side::kSell,
                     kMax,
                     0,
                     ValidFill(Side::kSell, kMax, 1, 1),
                     "SELL still rejects gross plus fees overflow");
  ExpectApplyFailure(boundary,
                     Side::kSell,
                     kMax,
                     kMax - 1,
                     ValidFill(Side::kSell, kMax, 1, 0),
                     "SELL cumulative quantity overflow is rejected");
}

void TestInvalidFillApplication() {
  Reservation buy = Initial(Side::kBuy, 7, 100000, 0);
  const BrokerFill valid = ValidFill();
  std::string error;
  Check(!lifecycle::ApplyFill(buy, Side::kBuy, 7, 0, valid, nullptr, &error) &&
            !error.empty(),
        "null fill-transition output is rejected");
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     -1,
                     valid,
                     "negative previously filled quantity is rejected");
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     7,
                     valid,
                     "previously filled quantity equal to order is rejected");
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     8,
                     valid,
                     "previously filled quantity above order is rejected");
  ExpectApplyFailure(buy,
                     static_cast<Side>(99),
                     7,
                     0,
                     valid,
                     "fill application rejects unknown order side");
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     0,
                     0,
                     valid,
                     "fill application rejects zero order quantity");
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     0,
                     ValidFill(Side::kSell),
                     "fill and reservation side mismatch is rejected");

  BrokerFill invalid = valid;
  invalid.side = static_cast<Side>(99);
  ExpectApplyFailure(
      buy, Side::kBuy, 7, 0, invalid, "unknown broker fill side is rejected");
  invalid = valid;
  invalid.quantity = 0;
  ExpectApplyFailure(
      buy, Side::kBuy, 7, 0, invalid, "zero broker fill quantity is rejected");
  invalid.quantity = -1;
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     0,
                     invalid,
                     "negative broker fill quantity is rejected");
  invalid = valid;
  invalid.price_paise = 0;
  ExpectApplyFailure(
      buy, Side::kBuy, 7, 0, invalid, "zero broker fill price is rejected");
  invalid.price_paise = -1;
  ExpectApplyFailure(
      buy, Side::kBuy, 7, 0, invalid, "negative broker fill price is rejected");
  invalid = valid;
  invalid.fees_paise = -1;
  ExpectApplyFailure(
      buy, Side::kBuy, 7, 0, invalid, "negative broker fill fee is rejected");
  invalid = valid;
  invalid.broker.clear();
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     0,
                     invalid,
                     "invalid broker fill identity is propagated");
  invalid = valid;
  invalid.recorded_at_utc_ns = invalid.occurred_at_utc_ns - 1;
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     0,
                     invalid,
                     "invalid broker fill timestamps are propagated");
  invalid = valid;
  invalid.raw_evidence_sha256 = "not-a-digest";
  ExpectApplyFailure(buy,
                     Side::kBuy,
                     7,
                     0,
                     invalid,
                     "invalid broker fill evidence digest is propagated");

  Reservation malformed = buy;
  malformed.remaining_cash_paise = malformed.original_cash_paise + 1;
  ExpectApplyFailure(
      malformed,
      Side::kBuy,
      7,
      0,
      valid,
      "malformed reservation is rejected before applying a fill");
}

void TestExplicitRelease() {
  std::string error = "stale error";
  Reservation buy = Initial(Side::kBuy, 7, 100000, 0);
  Reservation buy_partial;
  Check(lifecycle::ApplyFill(buy,
                             Side::kBuy,
                             7,
                             0,
                             ValidFill(Side::kBuy, 2, 1000, 10),
                             &buy_partial,
                             &error),
        "BUY setup for explicit release succeeds");
  Reservation released_buy;
  Check(lifecycle::ReleaseReservation(buy_partial, &released_buy, &error),
        "explicit BUY release succeeds");
  Check(error.empty(), "successful explicit release clears stale error");
  Check(released_buy.status == "RELEASED" &&
            released_buy.original_cash_paise == 100000 &&
            released_buy.remaining_cash_paise == 0 &&
            released_buy.original_quantity == 0 &&
            released_buy.remaining_quantity == 0,
        "explicit BUY release drops remaining hold and preserves originals");
  Check(lifecycle::ValidateReservation(released_buy, Side::kBuy, 7, &error),
        "explicitly released BUY validates");
  ExpectApplyFailure(released_buy,
                     Side::kBuy,
                     7,
                     2,
                     ValidFill(),
                     "fill after explicit BUY release is rejected");

  Reservation sell = Initial(Side::kSell, 7, 0, 7);
  Reservation sell_partial;
  Check(lifecycle::ApplyFill(sell,
                             Side::kSell,
                             7,
                             0,
                             ValidFill(Side::kSell, 2, 1000, 10),
                             &sell_partial,
                             &error),
        "SELL setup for explicit release succeeds");
  Reservation released_sell = sell_partial;
  Check(lifecycle::ReleaseReservation(released_sell, &released_sell, nullptr) &&
            released_sell.status == "RELEASED" &&
            released_sell.original_cash_paise == 0 &&
            released_sell.remaining_cash_paise == 0 &&
            released_sell.original_quantity == 7 &&
            released_sell.remaining_quantity == 0,
        "in-place SELL release supports null error and preserves originals");

  // Policy: explicit release is intentionally not idempotent.
  ExpectReleaseFailure(released_buy,
                       "second explicit BUY release is rejected by policy");
  ExpectReleaseFailure(released_sell,
                       "second explicit SELL release is rejected by policy");
  const Reservation before_duplicate = released_buy;
  Check(!lifecycle::ReleaseReservation(released_buy, &released_buy, &error) &&
            SameReservation(released_buy, before_duplicate) &&
            error.find("not idempotent") != std::string::npos,
        "duplicate in-place release is unchanged and reports the policy");

  Check(!lifecycle::ReleaseReservation(buy, nullptr, &error) && !error.empty(),
        "null release output is rejected");
  Reservation invalid = buy;
  invalid.status = "UNKNOWN";
  ExpectReleaseFailure(invalid, "release rejects unknown reservation state");
  invalid = buy;
  invalid.remaining_cash_paise = -1;
  ExpectReleaseFailure(invalid, "release rejects negative remaining cash");
  invalid = sell;
  invalid.remaining_quantity = 0;
  ExpectReleaseFailure(
      invalid,
      "release rejects impossible RESERVED SELL with zero remaining quantity");
  ExpectReleaseFailure(Reservation{},
                       "release rejects default-constructed reservation");
}

}  // namespace

int main() {
  try {
    TestInitialReservation();
    TestReservationValidation();
    TestBuyLifecycle();
    TestSellLifecycle();
    TestInvalidFillApplication();
    TestExplicitRelease();
  } catch (const std::exception& exception) {
    ++failures;
    std::cout << "FAIL: financial lifecycle test exception: "
              << exception.what() << "\n";
  }
  std::cout << "financial_lifecycle_checks=" << checks
            << " failures=" << failures << "\n";
  return failures == 0 ? 0 : 1;
}
