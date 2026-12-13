#include "quant.hpp"

#include <curl/curl.h>
#include <zlib.h>

#include <array>
#include <chrono>
#include <limits>

namespace quant {
namespace {

// Transport boundary (TD-053): the HTTP client and gzip decoding live
// here, outside the core engine translation unit. Header values are
// credentials: they are never logged or returned in errors.

constexpr size_t kMaxHttpResponseBytes = 8u * 1024u * 1024u;
constexpr size_t kMaxDecompressedBytes = 64u * 1024u * 1024u;

struct CurlResponseSink {
  std::string* body = nullptr;
  size_t received = 0;
  bool exceeded = false;
};

size_t CurlWrite(void* contents, size_t size, size_t nmemb, void* userdata) {
  auto* sink = static_cast<CurlResponseSink*>(userdata);
  if (sink == nullptr || sink->body == nullptr ||
      (size != 0 && nmemb > std::numeric_limits<size_t>::max() / size)) {
    return 0;
  }
  const size_t bytes = size * nmemb;
  if (bytes >
      kMaxHttpResponseBytes - std::min(sink->received, kMaxHttpResponseBytes)) {
    sink->exceeded = true;
    return 0;
  }
  sink->body->append(static_cast<const char*>(contents), bytes);
  sink->received += bytes;
  return bytes;
}


}  // namespace

HttpResponse HttpClient::Get(
    const std::string& url,
    const std::vector<std::pair<std::string, std::string>>& headers) const {
  HttpResponse response;
  CURL* curl = curl_easy_init();
  if (curl == nullptr) {
    response.error = "curl initialisation failed";
    return response;
  }
  curl_slist* header_list = nullptr;
  for (const auto& [name, value] : headers) {
    header_list = curl_slist_append(header_list, (name + ": " + value).c_str());
  }
  CurlResponseSink sink{&response.body};
  const auto started = std::chrono::steady_clock::now();
  curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
  curl_easy_setopt(curl, CURLOPT_HTTPHEADER, header_list);
  curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, CurlWrite);
  curl_easy_setopt(curl, CURLOPT_WRITEDATA, &sink);
  curl_easy_setopt(curl, CURLOPT_TIMEOUT, timeout_seconds_);
  curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, 10L);
  curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);
  curl_easy_setopt(curl, CURLOPT_MAXREDIRS, 0L);
  curl_easy_setopt(curl, CURLOPT_USERAGENT, "quant/0.1 research");
  const CURLcode code = curl_easy_perform(curl);
  response.elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                            std::chrono::steady_clock::now() - started)
                            .count();
  if (sink.exceeded) {
    response.body.clear();
    response.error = "HTTP response exceeds 8388608-byte limit";
  } else if (code != CURLE_OK) {
    response.error = curl_easy_strerror(code);  // Never contains header values.
  } else {
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &response.status);
  }
  curl_slist_free_all(header_list);
  curl_easy_cleanup(curl);
  return response;
}

HttpResponse HttpClient::Post(
    const std::string& url,
    const std::vector<std::pair<std::string, std::string>>& headers,
    const std::string& body) const {
  HttpResponse response;
  CURL* curl = curl_easy_init();
  if (curl == nullptr) {
    response.error = "curl initialisation failed";
    return response;
  }
  curl_slist* header_list = nullptr;
  for (const auto& [name, value] : headers) {
    header_list = curl_slist_append(header_list, (name + ": " + value).c_str());
  }
  CurlResponseSink sink{&response.body};
  const auto started = std::chrono::steady_clock::now();
  curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
  curl_easy_setopt(curl, CURLOPT_HTTPHEADER, header_list);
  curl_easy_setopt(curl, CURLOPT_POSTFIELDS, body.c_str());
  curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE, static_cast<long>(body.size()));
  curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, CurlWrite);
  curl_easy_setopt(curl, CURLOPT_WRITEDATA, &sink);
  curl_easy_setopt(curl, CURLOPT_TIMEOUT, timeout_seconds_);
  curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, 10L);
  curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);
  curl_easy_setopt(curl, CURLOPT_MAXREDIRS, 0L);
  curl_easy_setopt(curl, CURLOPT_USERAGENT, "quant/0.1 research");
  const CURLcode code = curl_easy_perform(curl);
  response.elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                            std::chrono::steady_clock::now() - started)
                            .count();
  if (sink.exceeded) {
    response.body.clear();
    response.error = "HTTP response exceeds 8388608-byte limit";
  } else if (code != CURLE_OK) {
    response.error = curl_easy_strerror(code);
  } else {
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &response.status);
  }
  curl_slist_free_all(header_list);
  curl_easy_cleanup(curl);
  return response;
}

std::vector<uint8_t> Gunzip(const std::vector<uint8_t>& input,
                            std::string* error) {
  std::vector<uint8_t> output;
  if (input.size() > kMaxHttpResponseBytes) {
    if (error)
      *error = "gzip input exceeds 8388608-byte limit";
    return {};
  }
  z_stream stream{};
  if (inflateInit2(&stream, 15 + 32) != Z_OK) {
    if (error)
      *error = "zlib initialisation failed";
    return output;
  }
  stream.next_in = const_cast<Bytef*>(input.data());
  stream.avail_in = static_cast<uInt>(input.size());
  std::array<uint8_t, 32768> buffer{};
  int status = Z_OK;
  bool exceeded = false;
  while (status == Z_OK) {
    stream.next_out = buffer.data();
    stream.avail_out = static_cast<uInt>(buffer.size());
    status = inflate(&stream, Z_NO_FLUSH);
    const size_t produced = buffer.size() - stream.avail_out;
    if (produced > kMaxDecompressedBytes - output.size()) {
      exceeded = true;
      break;
    }
    output.insert(output.end(), buffer.begin(), buffer.begin() + produced);
    if (status == Z_STREAM_END)
      break;
    if (status != Z_OK && status != Z_BUF_ERROR)
      break;
  }
  inflateEnd(&stream);
  if (exceeded) {
    if (error)
      *error = "gzip decompressed data exceeds 67108864-byte limit";
    return {};
  }
  if (status != Z_STREAM_END) {
    if (error)
      *error = "gzip decompression failed";
    return {};
  }
  if (error)
    error->clear();
  return output;
}

}  // namespace quant
