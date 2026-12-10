// liboai_otel.so: OpenTelemetry C++ SDK wrapper for the OAI CN5G network functions.
// See oai_otel_api.hpp for the contract.
#include "oai_otel_api.hpp"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <mutex>
#include <regex>
#include <unordered_map>
#include <vector>

#include "opentelemetry/baggage/propagation/baggage_propagator.h"
#include "opentelemetry/context/propagation/composite_propagator.h"
#include "opentelemetry/context/propagation/text_map_propagator.h"
#include "opentelemetry/context/runtime_context.h"
#include "opentelemetry/exporters/otlp/otlp_http_exporter_factory.h"
#include "opentelemetry/exporters/otlp/otlp_http_exporter_options.h"
#include "opentelemetry/sdk/resource/resource.h"
#include "opentelemetry/sdk/resource/resource_detector.h"
#include "opentelemetry/sdk/trace/batch_span_processor_factory.h"
#include "opentelemetry/sdk/trace/batch_span_processor_options.h"
#include "opentelemetry/sdk/trace/samplers/always_off_factory.h"
#include "opentelemetry/sdk/trace/samplers/always_on_factory.h"
#include "opentelemetry/sdk/trace/tracer_provider.h"
#include "opentelemetry/sdk/trace/tracer_provider_factory.h"
#include "opentelemetry/trace/context.h"
#include "opentelemetry/trace/propagation/http_trace_context.h"
#include "opentelemetry/trace/scope.h"
#include "opentelemetry/trace/span.h"
#include "opentelemetry/trace/span_startoptions.h"
#include "opentelemetry/trace/tracer.h"

namespace otel_api    = opentelemetry;
namespace otel_trace  = opentelemetry::trace;
namespace otel_ctx    = opentelemetry::context;
namespace otel_sdk    = opentelemetry::sdk;
namespace otel_prop   = opentelemetry::context::propagation;
namespace nostd       = opentelemetry::nostd;

namespace {

class map_carrier : public otel_prop::TextMapCarrier {
 public:
  explicit map_carrier(std::map<std::string, std::string>* m) : m_map(m) {}
  nostd::string_view Get(nostd::string_view key) const noexcept override {
    auto it = m_map->find(std::string(key));
    return it == m_map->end() ? nostd::string_view() : nostd::string_view(it->second);
  }
  void Set(nostd::string_view key, nostd::string_view value) noexcept override {
    (*m_map)[std::string(key)] = std::string(value);
  }

 private:
  std::map<std::string, std::string>* m_map;
};

struct state_t {
  std::shared_ptr<otel_sdk::trace::TracerProvider> provider;   // explicit, never installed as global
  nostd::shared_ptr<otel_trace::Tracer> tracer;
  std::shared_ptr<otel_prop::TextMapPropagator> propagator;
  bool enabled = false;
};
state_t g_state;
std::mutex g_init_mutex;

struct server_entry {
  nostd::shared_ptr<otel_trace::Span> span;
  otel_ctx::Context ctx;  // extracted context (baggage) + the server span
};
std::mutex g_servers_mutex;
std::unordered_map<const void*, server_entry> g_servers;

std::string getenv_str(const char* name, const char* def = "") {
  const char* v = std::getenv(name);
  return (v && *v) ? std::string(v) : std::string(def);
}

// Low-cardinality path: identifiers are masked so that no SUPI/SUCI/UUID reaches the trace backend.
std::string mask_path(const std::string& path) {
  static const std::regex id_re(
      "^([0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|[0-9a-fA-F]{16,}|(imsi|suci|nai|gci|gli|"
      "msisdn|extid|impu|impi)-.+|[0-9]+)$");
  std::string out;
  size_t pos = 0;
  while (pos <= path.size()) {
    size_t next = path.find('/', pos);
    std::string seg = path.substr(pos, next == std::string::npos ? next : next - pos);
    if (!seg.empty() && std::regex_match(seg, id_re)) seg = ":id";
    out += seg;
    if (next == std::string::npos) break;
    out += '/';
    pos = next + 1;
  }
  return out;
}

// scheme://host[:port]/path (no query, ids masked)
void split_url(const std::string& url, std::string& host, int& port, std::string& path) {
  host.clear();
  path = "/";
  port = 0;
  size_t s = url.find("://");
  size_t start = s == std::string::npos ? 0 : s + 3;
  size_t slash = url.find('/', start);
  std::string authority = url.substr(start, slash == std::string::npos ? std::string::npos : slash - start);
  if (slash != std::string::npos) {
    path = url.substr(slash);
    size_t q = path.find('?');
    if (q != std::string::npos) path = path.substr(0, q);
  }
  size_t colon = authority.rfind(':');
  if (colon != std::string::npos && authority.find(']') == std::string::npos) {
    host = authority.substr(0, colon);
    try { port = std::stoi(authority.substr(colon + 1)); } catch (...) { port = 0; }
  } else {
    host = authority;
  }
}

otel_ctx::Context extract_context(
    const std::string& traceparent, const std::string& tracestate, const std::string& baggage) {
  std::map<std::string, std::string> headers;
  if (!traceparent.empty()) headers["traceparent"] = traceparent;
  if (!tracestate.empty()) headers["tracestate"] = tracestate;
  if (!baggage.empty()) headers["baggage"] = baggage;
  map_carrier carrier(&headers);
  auto current = otel_ctx::RuntimeContext::GetCurrent();
  return g_state.propagator->Extract(carrier, current);
}

thread_local std::shared_ptr<void> t_base_token;   // context set by thread_context_set()

std::shared_ptr<void> attach_context(const otel_ctx::Context& ctx) {
  return std::shared_ptr<void>(
      new nostd::unique_ptr<otel_ctx::Token>(otel_ctx::RuntimeContext::Attach(ctx)),
      [](void* p) { delete static_cast<nostd::unique_ptr<otel_ctx::Token>*>(p); });
}

struct pfcp_entry {
  nostd::shared_ptr<otel_trace::Span> span;
  std::string parent;
  std::chrono::steady_clock::time_point started;
};
std::mutex g_pfcp_mutex;
std::unordered_map<uint32_t, pfcp_entry> g_pfcp;

}  // namespace

namespace oai::otel {

bool enabled() { return g_state.enabled; }

bool init(const std::string& default_service_name) {
  std::lock_guard<std::mutex> lock(g_init_mutex);
  if (g_state.enabled) return true;
  if (getenv_str("OTEL_SDK_DISABLED") == "true") {
    std::fprintf(stderr, "[oai-otel] tracing disabled: OTEL_SDK_DISABLED=true\n");
    return false;
  }
  try {
    otel_api::exporter::otlp::OtlpHttpExporterOptions exp_opts;   // endpoint/headers/timeout from OTEL_EXPORTER_OTLP_*
    auto exporter = otel_api::exporter::otlp::OtlpHttpExporterFactory::Create(exp_opts);
    otel_sdk::trace::BatchSpanProcessorOptions bsp_opts;
    bsp_opts.schedule_delay_millis = std::chrono::milliseconds(2000);
    auto processor = otel_sdk::trace::BatchSpanProcessorFactory::Create(std::move(exporter), bsp_opts);

    std::string service = getenv_str("OTEL_SERVICE_NAME", default_service_name.c_str());
    auto resource = otel_sdk::resource::Resource::Create({{"service.name", service}, {"telemetry.sdk.language", "cpp"}});
    resource = resource.Merge(otel_sdk::resource::OTELResourceDetector().Detect());   // OTEL_RESOURCE_ATTRIBUTES (core=oai)
    resource = resource.Merge(otel_sdk::resource::Resource::Create({{"service.name", service}}));

    std::unique_ptr<otel_sdk::trace::Sampler> sampler;
    std::string sampler_name = getenv_str("OTEL_TRACES_SAMPLER", "always_on");
    if (sampler_name == "always_off") sampler = otel_sdk::trace::AlwaysOffSamplerFactory::Create();
    else sampler = otel_sdk::trace::AlwaysOnSamplerFactory::Create();   // always_on (lab default)

    auto api_provider = otel_sdk::trace::TracerProviderFactory::Create(std::move(processor), resource, std::move(sampler));
    g_state.provider.reset(static_cast<otel_sdk::trace::TracerProvider*>(api_provider.release()));
    g_state.tracer = g_state.provider->GetTracer("oai-otel", "1.0.0");
    std::vector<std::unique_ptr<otel_prop::TextMapPropagator>> props;
    props.emplace_back(new otel_trace::propagation::HttpTraceContext());
    props.emplace_back(new otel_api::baggage::propagation::BaggagePropagator());
    g_state.propagator = std::make_shared<otel_prop::CompositePropagator>(std::move(props));
    g_state.enabled = true;
    std::atexit([] { oai::otel::shutdown(); });   // the NFs leave through exit(0) from their signal handlers
    std::fprintf(stderr, "[oai-otel] tracing enabled service.name=%s endpoint=%s sampler=%s propagators=tracecontext,baggage\n",
                 service.c_str(), getenv_str("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318 (default)").c_str(),
                 sampler_name.c_str());
    return true;
  } catch (const std::exception& e) {
    g_state.enabled = false;
    std::fprintf(stderr, "[oai-otel] tracing disabled: %s\n", e.what());
    return false;
  } catch (...) {
    g_state.enabled = false;
    std::fprintf(stderr, "[oai-otel] tracing disabled: unknown error\n");
    return false;
  }
}

void shutdown() {
  std::lock_guard<std::mutex> lock(g_init_mutex);
  if (!g_state.enabled) return;
  g_state.enabled = false;
  if (g_state.provider) {
    g_state.provider->ForceFlush(std::chrono::seconds(5));
    g_state.provider->Shutdown();
  }
}

// ---- client -------------------------------------------------------------------------------------
client_span client_begin(
    const std::string& method, const std::string& url, std::map<std::string, std::string>& propagation_headers) {
  client_span out;
  if (!g_state.enabled) return out;
  std::string host, path;
  int port = 0;
  split_url(url, host, port, path);
  std::string route = mask_path(path);
  otel_trace::StartSpanOptions opts;
  opts.kind = otel_trace::SpanKind::kClient;
  const std::string full_url =
      (url.compare(0, 5, "https") == 0 ? "https://" : "http://") + host + (port ? ":" + std::to_string(port) : "") + route;
  // Both the stable (http.request.method, url.full, server.*) and the legacy (http.method, http.url,
  // net.peer.*) names are emitted, like OTEL_SEMCONV_STABILITY_OPT_IN=http/dup: the free5GC traces of the
  // same Tempo use the legacy names and the shared TraceQL/analytics queries look for them.
  auto span = g_state.tracer->StartSpan(
      "HTTP " + method,
      {{"http.request.method", method}, {"http.method", method},
       {"url.full", full_url}, {"http.url", full_url},
       {"server.address", host}, {"server.port", static_cast<int64_t>(port)},
       {"net.peer.name", host}, {"net.peer.port", static_cast<int64_t>(port)}},
      opts);
  auto current = otel_ctx::RuntimeContext::GetCurrent();
  auto ctx     = otel_trace::SetSpan(current, span);
  map_carrier carrier(&propagation_headers);
  g_state.propagator->Inject(carrier, ctx);
  out.impl = std::make_shared<nostd::shared_ptr<otel_trace::Span>>(span);
  return out;
}

void client_end(client_span& s, int status_code, const std::string& error) {
  if (!s.impl) return;
  auto span = *static_cast<nostd::shared_ptr<otel_trace::Span>*>(s.impl.get());
  if (status_code > 0) {
    span->SetAttribute("http.response.status_code", static_cast<int64_t>(status_code));
    span->SetAttribute("http.status_code", static_cast<int64_t>(status_code));
  }
  if (status_code <= 0 || status_code >= 400) {
    span->SetAttribute("error.type", status_code > 0 ? std::to_string(status_code) : std::string("no_response"));
    span->SetStatus(otel_trace::StatusCode::kError, error.empty() ? "HTTP " + std::to_string(status_code) : error);
  }
  span->End();
  s.impl.reset();
}

// ---- server -------------------------------------------------------------------------------------
void server_begin(
    const void* key, const std::string& method, const std::string& path, const std::string& traceparent,
    const std::string& tracestate, const std::string& baggage) {
  if (!g_state.enabled) return;
  auto parent_ctx = extract_context(traceparent, tracestate, baggage);
  otel_trace::StartSpanOptions opts;
  opts.kind = otel_trace::SpanKind::kServer;
  auto parent_span = otel_trace::GetSpan(parent_ctx);
  if (parent_span->GetContext().IsValid()) opts.parent = parent_span->GetContext();
  const std::string route = mask_path(path);   // never record SUPI/SUCI/UUID values
  auto span = g_state.tracer->StartSpan(
      method + " " + route,
      {{"http.request.method", method}, {"http.method", method}, {"http.route", route},
       {"url.scheme", "http"}, {"http.scheme", "http"}},
      opts);
  server_entry e{span, otel_trace::SetSpan(parent_ctx, span)};
  std::lock_guard<std::mutex> lock(g_servers_mutex);
  g_servers[key] = std::move(e);
}

void server_end(const void* key, int status_code) {
  server_entry e;
  {
    std::lock_guard<std::mutex> lock(g_servers_mutex);
    auto it = g_servers.find(key);
    if (it == g_servers.end()) return;
    e = std::move(it->second);
    g_servers.erase(it);
  }
  if (status_code > 0) {
    e.span->SetAttribute("http.response.status_code", static_cast<int64_t>(status_code));
    e.span->SetAttribute("http.status_code", static_cast<int64_t>(status_code));
  }
  if (status_code >= 500) {
    e.span->SetAttribute("error.type", std::to_string(status_code));
    e.span->SetStatus(otel_trace::StatusCode::kError, "HTTP " + std::to_string(status_code));
  }
  e.span->End();
}

server_scope::server_scope(const void* key) {
  if (!g_state.enabled) return;
  otel_ctx::Context ctx;
  {
    std::lock_guard<std::mutex> lock(g_servers_mutex);
    auto it = g_servers.find(key);
    if (it == g_servers.end()) return;
    ctx = it->second.ctx;
  }
  m_token = attach_context(ctx);
}
server_scope::~server_scope() { m_token.reset(); }

// ---- cross-thread propagation -------------------------------------------------------------------
std::string current_traceparent() {
  if (!g_state.enabled) return "";
  auto span = otel_trace::GetSpan(otel_ctx::RuntimeContext::GetCurrent());
  if (!span->GetContext().IsValid()) return "";
  std::map<std::string, std::string> headers;
  map_carrier carrier(&headers);
  g_state.propagator->Inject(carrier, otel_ctx::RuntimeContext::GetCurrent());
  return headers["traceparent"];
}

remote_scope::remote_scope(const std::string& traceparent) {
  if (!g_state.enabled || traceparent.empty()) return;
  auto ctx = extract_context(traceparent, "", "");
  if (!otel_trace::GetSpan(ctx)->GetContext().IsValid()) return;
  m_token = attach_context(ctx);
}
remote_scope::~remote_scope() { m_token.reset(); }

void thread_context_set(const std::string& traceparent) {
  t_base_token.reset();   // detaches the context of the previous message
  if (!g_state.enabled || traceparent.empty()) return;
  auto ctx = extract_context(traceparent, "", "");
  if (!otel_trace::GetSpan(ctx)->GetContext().IsValid()) return;
  t_base_token = attach_context(ctx);
}

// ---- PFCP transactions --------------------------------------------------------------------------
void pfcp_transaction_begin(uint32_t sequence_number, const std::string& message_type, const std::string& peer) {
  if (!g_state.enabled) return;
  std::string parent = current_traceparent();
  if (parent.empty()) return;   // no valid parent context: never an artificial root trace
  auto parent_ctx  = extract_context(parent, "", "");
  auto parent_span = otel_trace::GetSpan(parent_ctx);
  otel_trace::StartSpanOptions opts;
  opts.kind   = otel_trace::SpanKind::kClient;
  opts.parent = parent_span->GetContext();
  std::string core = "oai";
  std::string peer_address = peer;
  int64_t peer_port        = 0;
  size_t colon             = peer.rfind(':');
  if (colon != std::string::npos) {
    peer_address = peer.substr(0, colon);
    try { peer_port = std::stoi(peer.substr(colon + 1)); } catch (...) { peer_port = 0; }
  }
  auto span = g_state.tracer->StartSpan(
      "pfcp." + message_type,
      {{"core", core}, {"network.protocol.name", "pfcp"}, {"network.transport", "udp"},
       {"pfcp.message.type", message_type}, {"server.address", peer_address},
       {"server.port", peer_port}, {"pfcp.sequence_number", static_cast<int64_t>(sequence_number)}},
      opts);
  std::vector<nostd::shared_ptr<otel_trace::Span>> stale;
  {
    std::lock_guard<std::mutex> lock(g_pfcp_mutex);
    auto now = std::chrono::steady_clock::now();
    for (auto it = g_pfcp.begin(); it != g_pfcp.end();) {   // transactions whose answer never came
      if (now - it->second.started > std::chrono::seconds(30)) {
        stale.push_back(it->second.span);
        it = g_pfcp.erase(it);
      } else {
        ++it;
      }
    }
    g_pfcp[sequence_number] = pfcp_entry{span, parent, now};
  }
  for (auto& sp : stale) {
    sp->SetAttribute("pfcp.outcome", "error");
    sp->SetStatus(otel_trace::StatusCode::kError, "no PFCP response");
    sp->End();
  }
}

std::string pfcp_transaction_end(uint32_t sequence_number, const std::string& outcome, const std::string& detail) {
  pfcp_entry e;
  {
    std::lock_guard<std::mutex> lock(g_pfcp_mutex);
    auto it = g_pfcp.find(sequence_number);
    if (it == g_pfcp.end()) return "";
    e = std::move(it->second);
    g_pfcp.erase(it);
  }
  e.span->SetAttribute("pfcp.outcome", outcome);
  if (outcome != "accepted") {
    e.span->AddEvent("pfcp.failure", {{"pfcp.failure.detail", detail}});
    e.span->SetStatus(otel_trace::StatusCode::kError, detail.empty() ? outcome : detail);
  }
  e.span->End();
  return e.parent;
}

std::string pfcp_transaction_parent(uint32_t sequence_number) {
  std::lock_guard<std::mutex> lock(g_pfcp_mutex);
  auto it = g_pfcp.find(sequence_number);
  return it == g_pfcp.end() ? std::string() : it->second.parent;
}

}  // namespace oai::otel
