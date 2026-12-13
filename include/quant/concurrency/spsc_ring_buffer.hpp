#ifndef NIRNAY_QUANT_CONCURRENCY_SPSC_RING_BUFFER_HPP_
#define NIRNAY_QUANT_CONCURRENCY_SPSC_RING_BUFFER_HPP_

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <type_traits>
#include <utility>

namespace quant::concurrency {

template <typename T, std::size_t Capacity>
class SpscRingBuffer final {
  static_assert(Capacity >= 2);
  static_assert((Capacity & (Capacity - 1)) == 0);
  static_assert(std::is_nothrow_move_constructible_v<T>);

 public:
  SpscRingBuffer() = default;
  SpscRingBuffer(const SpscRingBuffer&) = delete;
  SpscRingBuffer& operator=(const SpscRingBuffer&) = delete;

  [[nodiscard]] bool try_push(const T& value) noexcept
    requires std::is_nothrow_copy_constructible_v<T>
  {
    const std::uint64_t head = head_.value.load(std::memory_order_relaxed);
    const std::uint64_t tail = tail_.value.load(std::memory_order_acquire);
    if (head - tail >= Capacity) {
      return false;
    }
    slots_[static_cast<std::size_t>(head) & mask_].emplace(value);
    head_.value.store(head + 1, std::memory_order_release);
    return true;
  }

  [[nodiscard]] bool try_push(T&& value) noexcept {
    const std::uint64_t head = head_.value.load(std::memory_order_relaxed);
    const std::uint64_t tail = tail_.value.load(std::memory_order_acquire);
    if (head - tail >= Capacity) {
      return false;
    }
    slots_[static_cast<std::size_t>(head) & mask_].emplace(std::move(value));
    head_.value.store(head + 1, std::memory_order_release);
    return true;
  }

  [[nodiscard]] std::optional<T> try_pop() noexcept {
    const std::uint64_t tail = tail_.value.load(std::memory_order_relaxed);
    const std::uint64_t head = head_.value.load(std::memory_order_acquire);
    if (tail == head) {
      return std::nullopt;
    }
    auto& slot = slots_[static_cast<std::size_t>(tail) & mask_];
    std::optional<T> result(std::move(slot));
    slot.reset();
    tail_.value.store(tail + 1, std::memory_order_release);
    return result;
  }

  [[nodiscard]] std::size_t size_approx() const noexcept {
    const std::uint64_t head = head_.value.load(std::memory_order_acquire);
    const std::uint64_t tail = tail_.value.load(std::memory_order_acquire);
    return static_cast<std::size_t>(head - tail);
  }

  [[nodiscard]] static constexpr std::size_t capacity() noexcept {
    return Capacity;
  }

 private:
  struct alignas(64) Counter {
    std::atomic<std::uint64_t> value{0};
  };

  static constexpr std::size_t mask_ = Capacity - 1;
  std::array<std::optional<T>, Capacity> slots_{};
  Counter head_{};
  Counter tail_{};
};

}  // namespace quant::concurrency

#endif  // NIRNAY_QUANT_CONCURRENCY_SPSC_RING_BUFFER_HPP_
