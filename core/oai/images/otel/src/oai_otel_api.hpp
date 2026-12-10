// Thin C++ API used by the OAI CN5G network functions to emit OpenTelemetry traces.
// The NF sources only include THIS header: the OpenTelemetry C++ SDK (OTLP/HTTP exporter, W3C trace
// context + baggage propagation, explicit TracerProvider) lives inside liboai_otel.so.
// Configuration comes from the standard OTEL_* environment variables (OTEL_SERVICE_NAME,
// OTEL_RESOURCE_ATTRIBUTES, OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_TRACES_SAMPLER, ...).
#pragma once

#include <cstdint>
#include <map>
#include <memory>
#include <string>

namespace oai::otel {

// Creates the TracerProvider. Returns false (tracing disabled, every call below becomes a no-op)
// when OTEL_SDK_DISABLED=true or the exporter cannot be created: the NF must keep working.
bool init(const std::string& default_service_name);
// Flushes pending spans and stops the provider.
void shutdown();
bool enabled();

// ---------------------------------------------------------------------------------------------
// Client spans (outbound SBI request). The active span of the calling thread is the parent.
struct client_span {
  std::shared_ptr<void> impl;
};
// Starts a client span and returns the W3C headers (traceparent[, tracestate, baggage]) to add to
// the request. url is the full request URL.
client_span client_begin(
    const std::string& method, const std::string& url,
    std::map<std::string, std::string>& propagation_headers);
// status_code <= 0 means "no HTTP response" (transport error).
void client_end(
    client_span& span, int status_code, const std::string& error = "");

// ---------------------------------------------------------------------------------------------
// Server spans (inbound SBI request). key identifies the HTTP/2 stream (address of the request).
// traceparent/tracestate/baggage are the values of the incoming headers ("" if absent).
void server_begin(
    const void* key, const std::string& method, const std::string& path,
    const std::string& traceparent, const std::string& tracestate,
    const std::string& baggage);
void server_end(const void* key, int status_code);

// Attaches the span registered for key to the current thread for the lifetime of the object.
class server_scope {
 public:
  explicit server_scope(const void* key);
  ~server_scope();
  server_scope(const server_scope&)            = delete;
  server_scope& operator=(const server_scope&) = delete;

 private:
  std::shared_ptr<void> m_token;
};

// ---------------------------------------------------------------------------------------------
// Propagation across threads/tasks (ITTI messages, promises, timers): capture the active span
// context on one thread as a W3C traceparent string, re-attach it on another one.
std::string current_traceparent();
class remote_scope {
 public:
  explicit remote_scope(const std::string& traceparent);
  ~remote_scope();
  remote_scope(const remote_scope&)            = delete;
  remote_scope& operator=(const remote_scope&) = delete;

 private:
  std::shared_ptr<void> m_token;
};

// Task loops that process unrelated messages on one thread (ITTI): replaces the ambient context of
// the CURRENT thread by traceparent ("" = no context). The context set by the previous call is
// detached first, so the context of one message can never leak into the next one.
void thread_context_set(const std::string& traceparent);

// ---------------------------------------------------------------------------------------------
// PFCP transactions (SMF -> UPF over UDP). The request is sent by one thread and the response
// arrives on the UDP receive thread, so the span is kept in a registry keyed by the PFCP sequence
// number: begin when the request is sent, end when the response (or the final timeout) is seen.
// pfcp_transaction_begin() creates a client span "pfcp.<message_type>" ONLY if the calling thread
// has a valid parent context; otherwise nothing is recorded (no artificial root trace).
// peer is "address:port" of the UPF.
void pfcp_transaction_begin(
    uint32_t sequence_number, const std::string& message_type,
    const std::string& peer);
// outcome: "accepted" | "rejected" | "error". Returns the traceparent of the PARENT of the
// transaction ("" if it was not traced) so the receive thread can continue in the caller's trace.
std::string pfcp_transaction_end(
    uint32_t sequence_number, const std::string& outcome,
    const std::string& detail = "");
// Parent traceparent of a still-open transaction ("" if unknown).
std::string pfcp_transaction_parent(uint32_t sequence_number);

}  // namespace oai::otel
