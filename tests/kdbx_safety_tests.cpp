#include "quant.hpp"

#include <cstdlib>
#include <iostream>
#include <string>

namespace {

bool RejectedBeforeReset(quant::KdbxClient& client,
                         bool benchmark,
                         std::string* detail) {
  std::string report;
  std::string error;
  const bool accepted = benchmark ? client.Benchmark(&report, &error)
                                  : client.SelfTest(&report, &error);
  *detail = error;
  return !accepted &&
         error.find("test-only q mode requires an isolated q instance") !=
             std::string::npos;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 3)
    return 2;
  const long port = std::strtol(argv[1], nullptr, 10);
  if (port < 1 || port > 65535)
    return 2;

  quant::KdbxConfig config;
  config.enabled = true;
  config.host = "127.0.0.1";
  config.port = static_cast<int>(port);
  config.timeout_ms = 2000;
  config.username = "quant";
  const std::string auth_path = argv[2];
  constexpr const char* suffix = ".auth";
  const std::string suffix_text = suffix;
  if (auth_path.size() <= suffix_text.size() ||
      auth_path.compare(auth_path.size() - suffix_text.size(),
                        suffix_text.size(),
                        suffix_text) != 0)
    return 2;
  config.log_path = auth_path.substr(0, auth_path.size() - suffix_text.size());

  quant::KdbxClient self_test(config);
  std::string detail;
  if (!RejectedBeforeReset(self_test, false, &detail)) {
    std::cerr << "SelfTest isolation failure: " << detail << "\n";
    return 1;
  }
  quant::KdbxClient benchmark(config);
  if (!RejectedBeforeReset(benchmark, true, &detail)) {
    std::cerr << "Benchmark isolation failure: " << detail << "\n";
    return 1;
  }
  std::cout << "rejected_before_reset\n";
  return 0;
}
