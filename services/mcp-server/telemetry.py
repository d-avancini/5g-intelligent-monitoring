"""Prometheus metrics and OpenTelemetry tracing of the MCP Server (services/README.md, "Observability").

Label values are always from bounded vocabularies (tool names, MCP methods, endpoint templates, error
categories, outcomes): never a core/window value, an id, a request id or any caller text. Span attributes
follow the same rule -- tool name, core, window, outcome and counts only, never prompts, answers or payloads.
"""
import logging
import os

from opentelemetry import trace
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client import CONTENT_TYPE_LATEST  # noqa: F401  (re-exported for server.py)
from prometheus_client import GC_COLLECTOR, PLATFORM_COLLECTOR, PROCESS_COLLECTOR  # noqa: F401

REGISTRY = CollectorRegistry(auto_describe=True)
for _collector in (PROCESS_COLLECTOR, PLATFORM_COLLECTOR, GC_COLLECTOR):
    try:
        REGISTRY.register(_collector)
    except ValueError:
        pass

MCP_METHODS = ('server/discover', 'initialize', 'tools/list', 'tools/call', 'resources/list', 'resources/read',
               'resources/templates/list', 'prompts/list', 'ping', 'notifications/initialized', 'subscriptions/listen')

REQUESTS = Counter('mcp_requests_total', 'MCP JSON-RPC messages handled, by method and outcome',
                   ['method', 'outcome'], registry=REGISTRY)
TOOL_CALLS = Counter('mcp_tool_calls_total', 'Tool invocations, by tool and outcome (ok|partial|error|rejected)',
                     ['tool', 'outcome'], registry=REGISTRY)
TOOL_ERRORS = Counter('mcp_tool_errors_total', 'Tool failures, by tool and typed error category',
                      ['tool', 'category'], registry=REGISTRY)
TOOL_DURATION = Histogram('mcp_tool_duration_seconds', 'Tool execution time', ['tool'], registry=REGISTRY,
                          buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60))
ANALYTICS_REQUESTS = Counter('mcp_analytics_requests_total', 'HTTP GETs to analytics-service, by endpoint template and outcome',
                             ['endpoint', 'outcome'], registry=REGISTRY)
ANALYTICS_ERRORS = Counter('mcp_analytics_errors_total', 'Failed analytics-service calls, by endpoint template and category',
                           ['endpoint', 'category'], registry=REGISTRY)
ANALYTICS_DURATION = Histogram('mcp_analytics_request_duration_seconds', 'analytics-service call time (all attempts)',
                               ['endpoint'], registry=REGISTRY, buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 45))
BREAKER_STATE = Gauge('mcp_circuit_breaker_state', 'analytics-service circuit breaker: 0=closed, 1=open, 2=half_open '
                      '(upstream analytics-service: tools and resources; analytics-service-events: the event watcher)',
                      ['upstream'], registry=REGISTRY)
SUPI_SCRUBBED = Counter('mcp_supi_scrubbed_total', 'Raw SUPI/IMSI-shaped strings masked in analytics-service payloads '
                        '(expected to stay 0: analytics-service already pseudonymises)', registry=REGISTRY)
AUTH_FAILURES = Counter('mcp_auth_failures_total', 'Rejected /mcp requests (missing or wrong bearer token)', registry=REGISTRY)
# Event journal resources and subscriptions (services/README.md). No event id, sequence or URI instance as a
# label: `resource` is head|after|one, outcomes are closed vocabularies, the latest sequence is a gauge VALUE.
SUBSCRIPTIONS_ACTIVE = Gauge('mcp_subscriptions_active', 'Open subscriptions/listen streams', registry=REGISTRY)
SUBSCRIPTION_LISTENS = Counter('mcp_subscription_listens_total', 'subscriptions/listen requests (accepted|rejected); a client '
                               'reconnection is a new accepted listen', ['outcome'], registry=REGISTRY)
SUBSCRIPTION_NOTIFICATIONS = Counter('mcp_subscription_notifications_total', 'notifications/resources/updated published for '
                                     '5g://network/events (one per journal increase, fanned out to every open stream)', registry=REGISTRY)
EVENTS_POLLS = Counter('mcp_events_polls_total', 'Event journal checks by the subscription watcher (new_events|empty|baseline|error)',
                       ['outcome'], registry=REGISTRY)
EVENTS_POLL_ERRORS = Counter('mcp_events_poll_errors_total', 'Failed event journal checks, by typed error category',
                             ['category'], registry=REGISTRY)
EVENTS_WATCHER_RECOVERIES = Counter('mcp_events_watcher_recoveries_total', 'Event journal reachable again after failed checks',
                                    registry=REGISTRY)
EVENTS_LATEST_SEQUENCE = Gauge('mcp_events_latest_sequence', 'Latest event journal sequence seen by the watcher', registry=REGISTRY)
EVENTS_READS = Counter('mcp_events_reads_total', 'Reads of the event resources, by resource kind and outcome',
                       ['resource', 'outcome'], registry=REGISTRY)
EVENTS_READ_DURATION = Histogram('mcp_events_read_duration_seconds', 'Event resource read time (analytics-service included)',
                                 ['resource'], registry=REGISTRY, buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25))
SUBSCRIPTIONS_ACTIVE.set(0)

BREAKER_STATE.labels(upstream='analytics-service').set(0)


def method_label(method):
    return method if method in MCP_METHODS else 'other'


def render():
    return generate_latest(REGISTRY)


_configured = False


def configure_tracing(service_name='mcp-server', version=''):
    """Installs an OTLP/HTTP exporter only when OTEL_EXPORTER_OTLP_ENDPOINT is set (alloy-traces in the
    cluster); otherwise the OpenTelemetry API stays a no-op and nothing leaves the pod."""
    global _configured
    if _configured or not os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT'):
        return False
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({'service.name': service_name, 'service.version': version,
                                                        'service.namespace': 'phase4-readonly'}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _configured = True
    logging.getLogger('mcp-server').info('OpenTelemetry tracing enabled (OTLP/HTTP)')
    return True


tracer = trace.get_tracer('mcp-server')
