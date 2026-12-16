#ifndef NIRNAY_FINANCIAL_LIFECYCLE_HPP_
#define NIRNAY_FINANCIAL_LIFECYCLE_HPP_

#include "accounting.hpp"

#include <cstdint>
#include <string>

namespace nirnay {
namespace financial_lifecycle {

struct Reservation {
  std::string status;
  int64_t original_cash_paise = 0;
  int64_t remaining_cash_paise = 0;
  int64_t original_quantity = 0;
  int64_t remaining_quantity = 0;
};

bool InitialReservation(accounting::BrokerFill::Side side,
                        int64_t order_quantity,
                        int64_t authorized_cash_paise,
                        int64_t authorized_sell_quantity,
                        Reservation* out,
                        std::string* error);

bool InitialEstimatedBuyReservation(int64_t order_quantity,
                                    quant::Money authorized_turnover,
                                    const quant::CostBreakdown& costs,
                                    Reservation* out,
                                    std::string* error);

bool ValidateReservation(const Reservation& reservation,
                         accounting::BrokerFill::Side side,
                         int64_t order_quantity,
                         std::string* error);

bool ApplyFill(const Reservation& reservation,
               accounting::BrokerFill::Side side,
               int64_t order_quantity,
               int64_t previously_filled_quantity,
               const accounting::BrokerFill& fill,
               Reservation* out,
               std::string* error);

bool ReleaseReservation(const Reservation& reservation,
                        Reservation* out,
                        std::string* error);

}
}

#endif
