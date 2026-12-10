// Header-only glue between the nghttp2 asio HTTP/2 server used by every OAI NF and oai_otel_api.hpp.
//   * oai::otel::traced_handle(server, pattern, handler)  replaces server.handle(pattern, handler):
//     a server span is created when the request headers arrive (parent taken from `traceparent`)
//     and ended by response::on_close with the real HTTP status code.
//   * oai::otel::request_scope(request) must be the first statement of every request.on_data()
//     callback: the OAI handlers do their work there (possibly on another asio thread), so the span
//     is attached to the thread while the callback runs and every SBI client call made from it
//     becomes a child span.
#pragma once

#include <nghttp2/asio_http2_server.h>

#include <string>

#include "oai_otel_api.hpp"

namespace oai::otel {

inline std::string header_value(
    const nghttp2::asio_http2::server::request& req, const char* name) {
  const auto& h = req.header();
  auto it       = h.find(name);
  return it == h.end() ? std::string() : it->second.value;
}

inline void begin_server_span(
    const nghttp2::asio_http2::server::request& req,
    const nghttp2::asio_http2::server::response& res) {
  if (!enabled()) return;
  const void* key = &req;
  // the route is normalised (identifiers masked) inside server_begin
  server_begin(
      key, req.method(), req.uri().path, header_value(req, "traceparent"),
      header_value(req, "tracestate"), header_value(req, "baggage"));
  const auto* res_ptr = &res;
  res.on_close([key, res_ptr](uint32_t) {
    server_end(key, static_cast<int>(res_ptr->status_code()));
  });
}

// Attaches the request's span to the current thread (no-op when tracing is disabled/unknown key).
class request_scope {
 public:
  explicit request_scope(const nghttp2::asio_http2::server::request& req)
      : m_scope(&req) {}

 private:
  server_scope m_scope;
};

template <typename Server, typename Handler>
void traced_handle(Server& server, const std::string& pattern, Handler handler) {
  server.handle(
      pattern,
      [handler](
          const nghttp2::asio_http2::server::request& req,
          const nghttp2::asio_http2::server::response& res) {
        begin_server_span(req, res);
        request_scope scope(req);
        handler(req, res);
      });
}

}  // namespace oai::otel
