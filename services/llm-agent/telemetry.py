"""Prometheus metrics and OpenTelemetry tracing of the agent. Labels are bounded vocabularies; spans never
carry the question, the answer, tool payloads or keys."""
import os

from opentelemetry import trace
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest  # noqa: F401
from prometheus_client import GC_COLLECTOR, PLATFORM_COLLECTOR, PROCESS_COLLECTOR

REGISTRY = CollectorRegistry(auto_describe=True)
for _c in (PROCESS_COLLECTOR, PLATFORM_COLLECTOR, GC_COLLECTOR):
    try:
        REGISTRY.register(_c)
    except ValueError:
        pass

QUERIES = Counter('llm_agent_queries_total', 'Questions handled, by final status (answered|clarification_needed|refused|error)',
                  ['outcome'], registry=REGISTRY)
QUERY_ERRORS = Counter('llm_agent_query_errors_total', 'Questions that failed, by error category', ['category'], registry=REGISTRY)
QUERY_DURATION = Histogram('llm_agent_query_duration_seconds', 'End-to-end question time', registry=REGISTRY,
                           buckets=(0.05, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 60, 90, 150))
TOOL_CALLS = Counter('llm_agent_tool_calls_total', 'MCP tool calls requested by the model, by tool and outcome',
                     ['tool', 'outcome'], registry=REGISTRY)
MODEL_REQUESTS = Counter('llm_agent_model_requests_total', 'Model provider requests, by provider and outcome',
                         ['provider', 'outcome'], registry=REGISTRY)
MODEL_TOKENS = Counter('llm_agent_model_tokens_total', 'Tokens reported by the provider', ['provider', 'direction'], registry=REGISTRY)
HTTP_RESPONSES = Counter('llm_agent_http_responses_total', 'POST /v1/query responses, by HTTP status class (2xx|4xx|5xx)',
                         ['code_class'], registry=REGISTRY)
POLICY_REFUSALS = Counter('llm_agent_policy_refusals_total', 'Questions refused by the read-only policy', ['category'], registry=REGISTRY)
# steering/README.md: start/stop requested by the model, by outcome (accepted|replayed|refused|error|<rejection code>)
STEERING_ACTIONS = Counter('llm_agent_steering_actions_total', 'Steering start/stop calls requested by the model, by action and outcome',
                           ['action', 'outcome'], registry=REGISTRY)
# Diagnostic flow (services/README.md, "Diagnostic flow"). Labels are closed vocabularies only: never a question,
# an incident id, a trace id or a playbook body.
DIAGNOSTIC_FLOWS = Counter('llm_diagnostic_flows_total', 'Diagnostic questions handled, by final status', ['outcome'], registry=REGISTRY)
DIAGNOSTIC_TOOL_STEPS = Histogram('llm_diagnostic_tool_steps', 'Tool calls executed per diagnostic question', registry=REGISTRY,
                                  buckets=(0, 1, 2, 3, 4, 5, 6, 8, 10, 12))
RECOMMENDATIONS = Counter('llm_recommendations_total', 'Suggestions in answers: accepted (model, matched to a playbook item), '
                          'derived (taken from the guidance), dropped (no playbook item)', ['outcome'], registry=REGISTRY)
# Deterministic English check of the final answer (services/README.md, "Language"): outcomes only,
# never a text, a language guess of a text or a question.
LANGUAGE_CHECKS = Counter('output_language_check_total', 'Final answers by English check outcome: pass (English at the first '
                          'attempt), rewrite (put into English by the one controlled rewrite), reject (withheld)', ['result'],
                          registry=REGISTRY)
LANGUAGE_REWRITES = Counter('output_language_rewrite_total', 'Controlled rewrites into English, by outcome (success|failure)', ['result'],
                            registry=REGISTRY)
for _r in ('pass', 'rewrite', 'reject'):
    LANGUAGE_CHECKS.labels(result=_r)
for _r in ('success', 'failure'):
    LANGUAGE_REWRITES.labels(result=_r)
GROUNDING_FAILURES = Counter('llm_grounding_failures_total', 'Answers whose grounding check found unverified claims, by kind',
                             ['kind'], registry=REGISTRY)
# MCP subscription and automatic event analyses (services/README.md). Closed vocabularies only: never an event id,
# incident id, sequence or text as a label.
SUBSCRIPTION_STATE = Gauge('llm_agent_subscription_state', 'MCP subscription state (1 for the current state)', ['state'], registry=REGISTRY)
SUBSCRIPTION_NOTIFICATIONS = Counter('llm_agent_subscription_notifications_total', 'notifications/resources/updated received',
                                     registry=REGISTRY)
SUBSCRIPTION_RECONNECTS = Counter('llm_agent_subscription_reconnects_total', 'Successful re-connections of the subscription',
                                  registry=REGISTRY)
SUBSCRIPTION_CONNECT_FAILURES = Counter('llm_agent_subscription_failures_total', 'Subscription connections lost or refused, by category',
                                        ['category'], registry=REGISTRY)
EVENTS_RECEIVED = Counter('llm_agent_events_received_total', 'Journal events read, by type and outcome (new|duplicate)',
                          ['event_type', 'outcome'], registry=REGISTRY)
EVENT_ANALYSES = Counter('llm_agent_event_analyses_total', 'Automatic event analyses by type and final status (answered|failed|discarded)',
                         ['event_type', 'outcome'], registry=REGISTRY)
EVENT_ANALYSIS_RETRIES = Counter('llm_agent_event_analysis_retries_total', 'Automatic analyses re-queued after a transient failure',
                                 ['category'], registry=REGISTRY)
EVENT_ANALYSIS_DURATION = Histogram('llm_agent_event_analysis_duration_seconds', 'Automatic analysis time (one attempt)', registry=REGISTRY,
                                    buckets=(0.05, 0.5, 1, 2.5, 5, 10, 20, 40, 60, 90, 150, 180))
EVENT_QUEUE_DEPTH = Gauge('llm_agent_event_queue_depth', 'Events waiting in the in-memory analysis queue', registry=REGISTRY)
EVENT_ANALYSIS_LAG = Gauge('llm_agent_event_analysis_lag_seconds', 'Seconds from the event observation to the end of its last analysis',
                           registry=REGISTRY)
JOURNAL_ANOMALIES = Counter('llm_agent_event_journal_anomalies_total', 'Event journal gaps (retention) and cursor resets', ['kind'],
                            registry=REGISTRY)
SSE_CLIENTS = Gauge('llm_agent_sse_clients', 'Open /v1/event-analyses/stream connections', registry=REGISTRY)


def render():
    return generate_latest(REGISTRY)


_configured = False


def configure_tracing(service_name='llm-agent', version=''):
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
    return True


tracer = trace.get_tracer('llm-agent')
