#include "quant/concurrency/spsc_ring_buffer.hpp"

#include <atomic>
#include <cstdint>
#include <iostream>
#include <memory>
#include <thread>

int main() {
  quant::concurrency::SpscRingBuffer<std::uint64_t, 1024> queue;
  if (queue.size_approx() != 0 || queue.try_pop().has_value()) {
    return 1;
  }
  for (std::uint64_t value = 0; value < 1024; ++value) {
    if (!queue.try_push(value)) {
      return 2;
    }
  }
  std::uint64_t preserved = 1024;
  if (queue.try_push(1024) || queue.try_push(preserved) ||
      preserved != 1024 || queue.size_approx() != 1024) {
    return 3;
  }
  for (std::uint64_t value = 0; value < 1024; ++value) {
    const auto item = queue.try_pop();
    if (!item.has_value() || *item != value) {
      return 4;
    }
  }
  if (queue.try_pop().has_value()) {
    return 5;
  }

  quant::concurrency::SpscRingBuffer<std::unique_ptr<int>, 2> move_only;
  auto first = std::make_unique<int>(7);
  auto second = std::make_unique<int>(8);
  auto rejected = std::make_unique<int>(9);
  if (!move_only.try_push(std::move(first)) || first ||
      !move_only.try_push(std::move(second)) || second ||
      move_only.try_push(std::move(rejected)) || !rejected || *rejected != 9) {
    return 7;
  }
  auto first_value = move_only.try_pop();
  auto second_value = move_only.try_pop();
  if (!first_value || !*first_value || **first_value != 7 ||
      !second_value || !*second_value || **second_value != 8) {
    return 8;
  }

  constexpr std::uint64_t count = 1'000'000;
  quant::concurrency::SpscRingBuffer<std::uint64_t, 4096> concurrent;
  std::atomic<bool> failed{false};
  std::thread producer([&] {
    for (std::uint64_t value = 0; value < count;) {
      if (concurrent.try_push(value)) {
        ++value;
      } else {
        std::this_thread::yield();
      }
    }
  });
  std::thread consumer([&] {
    for (std::uint64_t expected = 0; expected < count;) {
      auto value = concurrent.try_pop();
      if (!value.has_value()) {
        std::this_thread::yield();
        continue;
      }
      if (*value != expected) {
        failed.store(true, std::memory_order_relaxed);
        return;
      }
      ++expected;
    }
  });
  producer.join();
  consumer.join();
  if (failed.load(std::memory_order_relaxed) || concurrent.size_approx() != 0) {
    return 6;
  }
  std::cout << "spsc_queue_checks=passed\n";
  return 0;
}
