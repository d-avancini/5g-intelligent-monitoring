# Analysis services

This folder holds the services that turn the telemetry of the two cores into answers: `analytics-service` (the semantic layer over Prometheus, Loki and Tempo), `mcp-server` (the Model Context Protocol server used by the agent), `llm-agent` (the agent and its web interface) and `core-agnostic-consumer` (a deterministic client of the observation contract). The traffic steering controller, which these services drive from the chat, is in [steering/README.md](../steering/README.md).

## Contents

| Folder | Image | Role |
|---|---|---|
| `analytics-service/` | `ghcr.io/d-avancini/5g-intelligent-monitoring/analytics-service:2.10.3` | semantic layer, anomaly detection, incidents and playbooks, event journal, observation contract, steering measurements |
| `analytics-service/calibration/` | — | baseline collection and rule generation for the anomaly detection |
| `mcp-server/` | `ghcr.io/d-avancini/5g-intelligent-monitoring/mcp-server:1.5.1` | MCP tools and resources over `analytics-service`, and the steering tools |
| `llm-agent/` | `ghcr.io/d-avancini/5g-intelligent-monitoring/llm-agent:1.9.7` | agent, web interface (`ui/`), automatic event analyses, response policy (`response-policy.md`) |
| `core-agnostic-consumer/` | `ghcr.io/d-avancini/5g-intelligent-monitoring/core-agnostic-consumer:1.1.0` | command-line consumer of the observation contract, run on demand |

All services run in the namespace `observability`. They are rendered by `scripts/render/render-analytics-service.py`, `render-mcp-server.py`, `render-agent-response-policy.py` and `render-llm-agent.py`, and applied by `scripts/start.sh`.

```
Browser ──▶ llm-agent :8080 (web UI, /v1/query) ──▶ mcp-server :8080 (/mcp) ──▶ analytics-service :8080 ──▶ Prometheus, Loki, Tempo
                │                                        └──▶ steering-controller :8080 ──▶ free5GC NEF   (traffic steering only)
                └──▶ model provider (HTTPS)
```

The analysis path is read-only: no component of it writes to the network or the cluster. The only network action is the traffic steering of slice 1, executed and supervised by `steering-controller` on an explicit command written in the chat.

## analytics-service

`analytics-service` is the single semantic layer over **Tempo** (traces), **Prometheus** (metrics and NWDAF analytics) and **Loki** (logs). It queries the backends with internal parameterised queries, turns technical data into 5G domain objects, correlates them, detects anomalies, keeps a persistent incident history with operational playbooks, exposes a core-agnostic observation contract and provides the measurements used by the traffic steering control. It is the only data source of the MCP server. It modifies nothing in the cluster.

```
Prometheus ──→ metrics_analyzer (NF status, KPIs) ─────┐
Loki ────────→ log_analyzer (events, redaction) ───────┼─→ correlation, anomaly engine, incident store ──→ API /v1/*
Tempo ───────→ traces.py + semantics.py ───────────────┤
Prometheus ──→ nwdaf_analyzer (five NWDAF analytics) ──┤
AMF/SMF OAM, UDM, UE probes, lab-dn taps ──→ steering ─┘
```

`catalog.py` is the only source of query text: every function takes validated parameters (`core`, an NF from an allow-list, a window in the form `30s|5m|2h|1d`) and returns a complete PromQL or LogQL string. No endpoint accepts a free query from the caller.

### Deployment

| Item | Value |
|---|---|
| Manifest | `manifests/analytics-service.json`: ConfigMaps `analytics-service-config`, `analytics-service-anomaly-rules` (from `services/analytics-service/config/anomaly-rules.yaml`) and `analytics-service-playbooks` (from `services/analytics-service/config/operational-playbooks.yaml`), the steering catalogue mounted at `/app/steering`, PVC `analytics-service-incidents` (256 MiB), Deployment with one replica and strategy `Recreate`, Service, ServiceMonitor |
| Runtime | Service `analytics-service:8080` (ClusterIP); requests 25m CPU and 64 MiB, memory limit 256 MiB |

Main settings of `analytics-service-config`: backend URLs and independent timeouts (Prometheus and Loki 8 s, Tempo 10 s); `PROMETHEUS_MAX_POINTS` 2000 and `LOKI_MAX_ENTRIES` 500 (beyond them the response reports `truncated`); `DEFAULT_WINDOW` `5m` and `MAX_WINDOW` 7 days; `MAX_RESULTS` 200; `CACHE_TTL_SECONDS` 5; the incident store (`INCIDENT_DB_PATH`, evaluation every 60 s on `15m`, retention 30 days); the steering measurements (`STEERING_ENABLED=1`, RTT window 20 s, p95, trigger 30 ms over 3 windows, recovery 25 ms over 3 windows). Code defaults of the metrics analyzer: `METRICS_RESTART_DEGRADED_THRESHOLD=1`, `METRICS_SBI_ERROR_RATE_WARNING=0.05`, `METRICS_SBI_ERROR_RATE_CRITICAL=0.20`, `METRICS_SBI_LATENCY_P95_WARNING_MS=500`, `METRICS_SBI_LATENCY_P95_CRITICAL_MS=2000`, `METRICS_FRESHNESS_STALE_AFTER_SECONDS=120`.

### Semantic model

- **Evidence**: `{source: prometheus|loki|tempo, source_type?, core, evidence_type: metric|log|trace, timestamp, network_function, severity, summary, attributes, references}`; `source_type=nwdaf` marks NWDAF evidence.
- **KPI**: `{name, core, network_function, value, unit, window, status: normal|warning|critical|unknown, source, origin, observed_at, fresh, threshold}`. `origin` declares where the value comes from: `native`, `kube-state`, `spanmetrics`, `runtime-exporter`, `nwdaf-exporter`, `kernel-netdev` or `pfcp-usage-report`.
- **NF health**: `{core, network_function, status: up|down|degraded|unknown, reasons[], kpis[], checked_at, platform_state?, telemetry_state?}`.
- **Log event** (a group of lines): `{fingerprint, core, category, severity, network_function, namespace, pod, container, first_seen, last_seen, occurrences, example, attributes}`.
- **Incident**: `{incident_id, core, type, status, severity, started_at, ended_at, affected_network_functions, summary, correlation: {type: strong|temporal, confidence: high|medium|low}, evidence: {metrics[], logs[], traces[], nwdaf[]}}` plus the persistence fields.
- Every response that depends on a backend that can be missing is wrapped in `{partial, unavailable_sources, data}`. A series that does not exist is never read as zero.

For free5GC the NF status combines the scrape state (`telemetry_state`) and the Kubernetes readiness (`platform_state`): an NF whose scrape fails while its container is ready is `unknown` with the incident `TELEMETRY_UNAVAILABLE`, never `NF_UNAVAILABLE`. For OAI a single signal exists (`fiveg_nf_up`, the container readiness). Log lines are classified into categories (`REGISTRATION_EVENT`, `AUTHENTICATION_EVENT`, `PDU_SESSION_EVENT`, `PFCP_EVENT`, `SBI_ERROR`, `NF_STARTUP`, `NF_UNAVAILABLE`, `DATABASE_ERROR`, `TELEMETRY_ERROR`, `UNKNOWN_EVENT`), redacted (SUPI and IMSI become a stable, non-reversible pseudonym; tokens and passwords are removed) and grouped by fingerprint.

### HTTP API

`core` is mandatory wherever a response could mix the two cores (422 `core_required`). No endpoint accepts PromQL or LogQL, none accesses Kubernetes and none performs actions.

| Endpoint | Content |
|---|---|
| `GET /v1/health`, `/v1/capabilities` | backend status; capability flags and the [capability matrix](#capability-matrix) |
| `GET /v1/network-summary`, `/v1/network-functions`, `/v1/network-functions/{nf}/health`, `/v1/kpis` | network KPIs, NFs, NF status, KPIs with `unavailable_kpis[]` |
| `GET /v1/log-events`, `/v1/procedures`, `/v1/traces/{trace_id}` | grouped log events; classified procedures (`kind=registration` returns registrations rebuilt from the AMF logs); one normalised trace |
| `GET /v1/nwdaf/analytics`, `/v1/nwdaf/analytics/{analytic_id}`, `/v1/nwdaf/summary` | the [NWDAF semantic layer](#nwdaf-semantic-layer) |
| `GET /v1/anomalies`, `/v1/anomaly-rules`, `/v1/baselines` | [anomaly detection](#anomaly-detection) |
| `GET /v1/incidents`, `/v1/incidents/{id}`, `/evidence`, `/timeline`, `/guidance`, `/v1/incident-history`, `/v1/guidance` | [incidents and playbooks](#incidents-and-operational-playbooks) |
| `GET /v1/events`, `/v1/events/{event_id}` | [event journal](#event-journal) |
| `GET /v1/observations/*` | [core-agnostic observation contract](#core-agnostic-observation-contract) |
| `GET /v1/steering/scope`, `/sessions`, `/measurements`, `/slice-rtt`, `/path`, `/topology` | traffic steering observations ([steering/README.md](../steering/README.md#measurements-and-criterion)); 503 `steering_disabled` with `STEERING_ENABLED=0` |
| `GET /health`, `/traces/{trace_id}`, `/procedures/*`, `/network-summary` | legacy endpoints (default core `free5gc`) |
| `GET /metrics` | internal Prometheus metrics |

A PDU session establishment is `success` or `failure` only from an observed HTTP code (server span first, client span only if it received a response) and `unknown` otherwise; an attempt whose response is never observed is found through a second TraceQL query on the client span. `has_error=true` alone never means `failure`.

### Capability matrix

`capabilities.py` declares, for each core, 30 capabilities. Each entry has `id`, `core`, `support` (`supported`, `partial`, `unsupported`), `source`, `origin`, `scope`, `freshness`, `reason` (mandatory when not `supported`) and a live `availability` (`present`, `no_sample`, `incomplete`, `backend_unavailable`, `event_based`, `not_applicable`). No entry carries a value and `unsupported` is never zero.

| Capability | free5GC | OAI |
|---|---|---|
| `NF_HEALTH`, `AUTHENTICATION`, `PDU_SESSION_ESTABLISHMENT`, `SBI_REQUEST_RATE`, `SBI_ERROR_RATE`, `SBI_LATENCY_P95` | supported | supported (SBI metrics from spanmetrics) |
| `NF_PLATFORM_STATE`, `NF_RESTART_COUNT`, `LOG_EVENTS` | supported | supported |
| `NF_NATIVE_TELEMETRY` | partial (NRF, UPF and WebUI have no metrics endpoint) | unsupported |
| `UE_REGISTRATION` | supported (AMF GMM logs with `amf_ue_ngap_id`) | partial (5GMM lines without a UE identifier) |
| `UPF_UPLINK_THROUGHPUT` | supported (`kernel-netdev`) | supported (`runtime-exporter`) |
| `UPF_DOWNLINK_THROUGHPUT` | partial (`pfcp-usage-report`, SMF buffer limit) | supported (`runtime-exporter`) |
| `REGISTERED_UE_COUNT`, `ACTIVE_PDU_SESSION_COUNT` | supported (native AMF metrics) | unsupported |
| `MOBILITY_INFORMATION` | partial (last NWDAF location only) | partial |
| `HANDOVER` | unsupported (one gNB) | unsupported (one gNB) |
| `QOS_5QI`, `QOS_QFI`, `QOS_FLOW`, `QOS_GBR`, `QOS_MBR`, `PACKET_LOSS`, `JITTER`, `USER_PLANE_LATENCY` | unsupported | unsupported |
| `INCIDENT_CURRENT_STATE`, `INCIDENT_HISTORY`, `INCIDENT_RESTART_PERSISTENCE` | supported | supported |
| `STEERING_UE_RTT`, `STEERING_UP_PATH` | partial (slice 1 only, during a steering control) | unsupported |

A NAS registration produces no single trace (NGAP over SCTP carries no `traceparent`), so `registration.py` rebuilds each registration from the AMF logs in Loki: free5GC GMM lines carry the NGAP identifier of the UE; OAI 5GMM transitions carry none and are matched in sequence, so overlapping OAI registrations are `unknown`.

### NWDAF semantic layer

The five NWDAF analytics of both cores ([nwdaf/README.md](../nwdaf/README.md#analytics)) are read only from the `nwdaf_*` series of Prometheus, never from MongoDB or the OAI-NWDAF APIs. `nwdaf_analyzer.py` computes each analytic in four steps: the gate series of the analytic absent → `unknown`; older than the freshness limit → `stale`; fresh with value 0 → `unavailable`; fresh with value 1 but no value series → `unknown`; otherwise `available`, the only status that carries a `value`. A real zero (`available`, `value=0`) is always distinct from an absence.

| `analytic_id` | Unit / `semantic_type` | Interpretation |
|---|---|---|
| `NUM_OF_UE` | `ue` / `count` | SUPIs observed as REGISTERED in the 24-hour window of the pipeline |
| `SESS_SUCC_RATIO` | `supi_count` / `count` | distinct SUPIs with at least one `PDU_SES_EST` in the window; neither a percentage nor active sessions |
| `UE_MOBILITY` | `location_list` / `list` | last known location per UE; the SUPI is replaced by a pseudonym `supi_ref` |
| `UE_COMMUNICATION` | `bytes` / `aggregate` | UL and DL traffic, duration and standard deviation, per core |
| `ABNORMAL_BEHAVIOUR` | `ratio_0_100` / `score` | ADS ratio; `calibrated_probability: false` always |

`core` is mandatory (`free5gc`, `oai` or `all`; `all` returns two separate entries, never a merged value). When the AMF of a core has an incident, the current `NUM_OF_UE` of the same core is attached as context; an NWDAF analytic `unavailable` or `stale` raises `NWDAF_PIPELINE_DEGRADED`.

### Incidents and operational playbooks

- **Correlation**: `strong` (the same `trace_id`, confidence `high`) or `temporal` (the same core and NF within 120 s, confidence `medium` with two independent sources, `low` with one). Never across cores. Incident types: `NF_UNAVAILABLE`, `NF_DEGRADATION`, `TELEMETRY_UNAVAILABLE`, `PROCEDURE_FAILURE`, `PROCEDURE_UNKNOWN`, `NWDAF_PIPELINE_DEGRADED`, `USER_PLANE_RTT_DEGRADED`.
- **Store**: SQLite in WAL mode at `/var/lib/analytics/incidents.db` on the PVC `analytics-service-incidents`, versioned schema, single writer, 30-day retention of resolved occurrences.
- **Lifecycle** per fingerprint (type, core, and NF, NWDAF analytic or trace) and occurrence (`incident_id` of 16 hexadecimal digits): `pending` → `active` after two evaluations at least 20 seconds apart → `recovering` → `resolved` after two evaluations; a required source unavailable → `unknown`, never `resolved`. A background evaluator runs every 60 seconds on the window `15m`.
- **Playbooks** (`services/analytics-service/config/operational-playbooks.yaml`): 14 versioned playbooks per incident type, per unavailable backend and per situation (`no-anomaly-detected`, `insufficient-data`, `nwdaf-abnormal-uncalibrated`). Each item is a `read_only_check`, `zero_risk`, `manual_mitigation` or `disruptive` action with its risk, verification and rollback; every item carries `manual: true` and `automatic_execution: false`. The loader rejects a catalogue with shell commands, unknown fields or automatic items. Selection is deterministic; excluded actions are returned in `withheld_actions` with their reason.

### Operational playbooks

The playbook catalogue is the only source of suggestions shown to the user. `GET /v1/incidents/{id}/guidance` returns the selected playbooks, manual checks and actions, withheld actions, verifications, risks and limitations for an incident; `GET /v1/guidance?core=&network_function=` covers the cases without an incident. Increase `catalog_version` on every change, and the version of a playbook when its content changes. Some texts of the catalogue are written in Italian; the agent presents them in English from `llm-agent/playbook_text_en.json`, keyed by playbook identifier, version and item.

### Event journal

Each real opening and resolution of an incident occurrence is recorded in the table `incident_events` of the incident database, in the same transaction as the transition: `incident.opened` at the first activation and `incident.resolved` only for an opened occurrence. `GET /v1/events?after_sequence=&limit=` returns the events after a cursor with `latest_sequence`, `has_more`, `gap` and `cursor_ahead`. The MCP server reads the journal to notify its subscribers ([Listener and automatic analyses](#listener-and-automatic-analyses)).

### Anomaly detection

The anomaly detection evaluates the declarative rules of `services/analytics-service/config/anomaly-rules.yaml` (schema `anomaly-rules.schema.json` in the same folder), whose thresholds are derived from a real baseline, with hysteresis and cooldown per rule.

| Rule kind | Signals |
|---|---|
| `deterministic` | `NF_AVAILABILITY`, `NF_RESTARTS`, `PROCEDURE_FAILURE_COUNT` |
| `static_threshold` | `SBI_ERROR_RATE` (warning and critical) |
| `statistical_baseline` | `SBI_INBOUND_REQUEST_RATE`, `UPF_UPLINK_THROUGHPUT`, `UPF_DOWNLINK_THROUGHPUT`, `SBI_INBOUND_LATENCY_P95`, `PROCEDURE_DURATION_P95_MS` |
| `nwdaf` | `ABNORMAL_BEHAVIOUR_RATIO`, severity `info`, never a root cause |

The current file has 100 rules (21 calibrated, 62 static, 17 uncalibrated and disabled). Each rule moves through `normal`, `pending`, `active`, `recovering` and `unknown`: the configured number of consecutive violations activates it, values below the recovery threshold recover it, and an absent or stale value makes it `unknown`. The state is kept in memory and is reset when the pod restarts; the rules are files and survive restarts.

### Anomaly calibration

The thresholds of the statistical rules are

```
upper_threshold = max(static_floor, median + k × MAD, p99)        k = 3.0
```

A rule with fewer than 20 real samples is written with `calibration_status: uncalibrated` and `enabled: false`. The scripts of `analytics-service/calibration/` collect a new baseline from the running platform and regenerate the rules:

```bash
./services/analytics-service/calibration/collect-anomaly-baseline.sh          # about one hour
python3 services/analytics-service/calibration/collect-anomaly-baseline-nwdaf.py   # 15 minutes, both cores
python3 services/analytics-service/calibration/generate-anomaly-rules.py --k 3.0   # writes services/analytics-service/config/anomaly-rules.yaml
python3 scripts/render/render-analytics-service.py ghcr.io/d-avancini/5g-intelligent-monitoring/analytics-service:2.10.3
./scripts/kubectl.sh apply -f manifests/analytics-service.json
./scripts/kubectl.sh -n observability rollout restart deployment/analytics-service
```

The collector polls every 20 seconds through the API server proxy and runs four phases: warm-up, `idle`, `steady_traffic` (pings through `uesimtun0` of the connected UEs) and `procedure_activity` (controlled restarts of `ue002` on free5GC and of `ue001-oai` on OAI, the latter with the [OAI UE](../scripts/README.md#oai-ue) procedure). It interrupts the sessions of those UEs. The results are written to `baselines/anomaly-baseline/<UTC>/` and `baselines/anomaly-baseline-nwdaf/<UTC>/` (git-ignored). The generator validates its output with the same loader that the service uses at start, so it can never write a file that the service would reject. The `baseline_reference` field of the committed rule file names the run from which it was generated.

### Core-agnostic observation contract

`GET /v1/observations/schema`, `/capabilities`, `/network-functions/{nf}/health`, `/network-functions/{nf}/kpis`, `/log-events` and `/procedures` project the `/v1` results into one closed schema (`contract/observation-v1.schema.json`, version 1.0) with the same fields and JSON types for both cores. Every observation has the same envelope (`schema_version`, `observation_type`, `core`, `subject`, `window`, `status` `complete|partial|unavailable|unsupported`, `partial`, `observed_at`, `unavailable_sources`, `limitations`, `evidence`), an explicit availability for every signal and a single NF verdict rule; a missing value always states why it is missing. The contract reuses the computations of `/v1` and issues no new backend query.

## Deterministic consumer

`core-agnostic-consumer/` is a small Python library with a command-line interface that reads only the observation contract and interprets it with 26 deterministic rules. The core is a parameter, never a branch of the code: the same command with `--core free5gc` or `--core oai` executes the same path. It uses no model and no MCP, performs no network action and reaches only `analytics-service`.

```bash
./scripts/kubectl.sh -n observability port-forward svc/analytics-service 18080:8080 &
C="docker run --rm --network host ghcr.io/d-avancini/5g-intelligent-monitoring/core-agnostic-consumer:1.1.0 --base-url http://127.0.0.1:18080"
for core in free5gc oai; do $C --core $core --window 15m nf-health --nf upf; done
$C --core oai capabilities
$C --core free5gc --window 15m nf-kpis --nf amf --format json
$C --core oai --window 15m --limit 20 log-events
$C --core free5gc --window 24h procedures --procedure PDU_SESSION_ESTABLISHMENT
$C --core oai --window 15m overview
```

Without the image, from `services/core-agnostic-consumer/`: `python3 -m consumer --base-url … --core … COMMAND` (requires `jsonschema`). Commands: `capabilities`, `nf-health --nf NF`, `nf-kpis --nf NF`, `log-events [--nf NF] [--severity S] [--limit N]`, `procedures --procedure P [--limit N] [--outcome success|failure|unknown | --trace-id HEX]` and `overview`, which walks the NFs listed by the capabilities. Global options: `--window`, `--format text|json`, `--timeout`, `--record DIR` and `--replay DIR` (with the same responses the output is byte-identical).

| `outcome` | When | Exit code |
|---|---|---|
| `ok`, `partial_response`, `unsupported_capability`, `source_unavailable` | the observation is complete, partial, unsupported or has lost a source | 0 |
| `invalid_input` | invalid parameters or a 422 from `analytics-service` | 2 |
| `analytics_unreachable` | connection error, timeout, HTTP 502/503/504 | 3 |
| `analytics_bad_response` | other HTTP status, non-JSON body, response that violates the contract | 4 |

Every sentence of the output is a fixed English template filled with contract values; log text, which is untrusted, is never repeated. `consumer/contract/observation-v1.schema.json` is a byte-identical copy of the schema of `analytics-service`.

## MCP server

`mcp-server` exposes `analytics-service` as a catalogue of typed MCP tools and resources, and gives the agent the traffic steering tools of the steering controller. Its only client is `llm-agent`.

| Item | Value |
|---|---|
| SDK and protocol | MCP Python SDK `mcp==2.3.0`, protocol revision `2026-07-28`; older handshake revisions down to `2024-11-05` are negotiated |
| Transport | Streamable HTTP, stateless, JSON responses, `POST /mcp`; plus `GET /health`, `GET /ready`, `GET /metrics` |
| Manifest | `manifests/mcp-server.json`: ServiceAccount, ConfigMap `mcp-server-config`, Deployment, Service, ServiceMonitor, NetworkPolicy |
| Runtime | Service `mcp-server` (ClusterIP) on 8080 (MCP) and 9464 (metrics) |

### Tools

The 15 read-only tools are `get_capabilities`, `get_network_summary`, `get_network_functions`, `get_nf_health`, `get_kpis`, `get_log_events`, `get_procedures`, `get_trace`, `get_nwdaf_analytics`, `get_anomalies`, `get_incidents`, `get_incident_evidence`, `get_operational_guidance`, `get_anomaly_rules` and `get_baselines`. Every argument is an enumeration, a bounded integer or a token with a strict pattern; there is no free-text argument and an undeclared argument is rejected (`unknown_argument`). Window: `^[1-9][0-9]{0,3}[smhd]$`, between 30 seconds and 7 days, default `15m`; `limit` 1 to 100. `get_operational_guidance` rejects any answer with `automatic_execution` other than `false` or an item without playbook identifier and version.

With `STEERING_CONTROLLER_URL` configured (the default), the server also registers `get_steering_capabilities`, `get_steering_state`, `get_steering_control`, `list_steering_controls`, `start_traffic_steering` and `stop_traffic_steering` ([steering/README.md](../steering/README.md#api-and-tools)). The two action tools require an `authorization` that the agent code adds after verifying the user request; the MCP server forwards it as an opaque string and can neither create nor read it.

Every tool returns `structuredContent` with `tool`, `read_only`, `core`, `window`, `status`, `partial`, `unavailable_sources`, `truncated`, `data`, `evidence`, `limitations`, `observed_at` and `request_id`. Errors carry a category: `invalid_argument`, `unknown_argument`, `not_found`, `analytics_unavailable`, `analytics_timeout`, `analytics_circuit_open`, `analytics_bad_response`, `analytics_response_too_large`, `analytics_rejected`, `backend_unavailable`, `internal`.

Resources: `5g://architecture/overview`, `5g://capabilities`, `5g://semantics/status-values`, `5g://semantics/kpis`, `5g://semantics/nwdaf`, `5g://limitations` (versioned content in `mcp-server/resources/`), and the subscribable event resources `5g://network/events`, `5g://network/events?after_sequence={sequence}` and `5g://network/events/{event_id}`.

### Security

- ClusterIP Service only; ServiceAccount without RBAC and with `automountServiceAccountToken: false`; non-root pod (uid 10001), read-only filesystem, all capabilities dropped, seccomp `RuntimeDefault`.
- NetworkPolicy: ingress only from `llm-agent` on 8080 and from Prometheus on 9464; egress only to `analytics-service:8080`, `steering-controller:8080` and DNS.
- `analytics_client.py` is the only network code towards `analytics-service`: `GET` only, allow-listed paths, timeouts, retries only for transient errors, circuit breaker, responses limited to 2 MiB.
- Bearer authentication: when the Secret `mcp-server-auth` (key `token`) exists, the server requires `Authorization: Bearer` and the agent sends it. `scripts/create-secrets.sh` creates the Secret, so authentication is on by default.
- `Host` header allow-list (DNS rebinding protection); maximum request body 256 KiB.

### Audit

One JSON record per tool call, accepted or rejected, on the logger `mcp-server.audit`, with exactly these fields: `ts`, `event`, `request_id`, `client_id`, `authenticated`, `tool`, `core`, `window`, `outcome` (`ok`, `partial`, `error`, `rejected`), `duration_ms`, `partial`, `items`, `error_category`. Tokens, Secrets, prompts, payloads, log lines, SUPIs and rejected values are never logged.

### Observability

Metrics on port 9464 with bounded labels: `mcp_requests_total`, `mcp_tool_calls_total`, `mcp_tool_errors_total`, `mcp_tool_duration_seconds`, `mcp_analytics_requests_total`, `mcp_analytics_errors_total`, `mcp_analytics_request_duration_seconds`, `mcp_circuit_breaker_state`, `mcp_auth_failures_total`, `mcp_supi_scrubbed_total` and the subscription metrics (`mcp_subscriptions_active`, `mcp_subscription_notifications_total`, `mcp_events_polls_total`, …). The server is instrumented with OpenTelemetry, but no exporter is configured, so its spans do not mix with the 5G traces in Tempo.

## LLM agent

`llm-agent` answers natural-language questions about the 5G network using only the MCP tools. It never calls `analytics-service`, Prometheus, Loki, Tempo or Kubernetes directly and keeps no memory between questions. It serves the [web interface](#web-interface), analyses incident events automatically and, on an explicit user command, starts or stops the traffic steering of slice 1.

| Decided by the model | Enforced deterministically by the agent code |
|---|---|
| which read-only tools to call, with which arguments within the scope | refusal of operational requests, credentials and free queries before any model call (`policy.py`) |
| the wording of the answer, facts, interpretations and hypotheses | language of the question (English only) and of every output text (`language.py`) |
| mapping an explicit steering command to the start or stop tool | scope (core and window), allow-list of tools, budget of steps, grounding (`evidence.py`), confidence (`confidence.py`), canonical limitations (`limitations.py`), suggestions only from playbook items, verification of every steering argument against the user text (`steering_command.py`), the steering authorization (`grant.py`) |

| Item | Value |
|---|---|
| Manifests | `manifests/llm-agent.json` (ServiceAccount, ConfigMap `llm-agent-config`, Deployment with strategy `Recreate`, Service, ServiceMonitor, NetworkPolicy, PVC `llm-agent-event-analyses`); `manifests/llm-agent-response-policy.json` (ConfigMap `llm-agent-response-policy`) |
| Runtime | Service `llm-agent` (ClusterIP) on 8080 (API and UI) and 9464 (metrics) |
| Libraries | `mcp==2.3.0`, `openai==3.24.0`, `anthropic==1.11.0`, `langid==1.1.6` |

### API

| Method and path | Content |
|---|---|
| `GET /` | redirect to `/ui` |
| `GET /ui`, `GET /ui/assets/{name}` | static web interface |
| `GET /health`, `GET /ready` | liveness; readiness with the non-secret configuration (`version`, `read_only`, `steering`, `provider`, `model`, `model_configured`, `api_key_configured`, `mcp_auth`, `response_policy`); `503 not_ready` without the response policy |
| `POST /v1/query` | `{"question": str, "core"?: "free5gc"\|"oai"\|"all", "window"?: "15m"}`; unknown fields return 422; browser requests from another origin return `403 forbidden_origin` |
| `GET /v1/event-analyses`, `/v1/event-analyses/{event_id}`, `/v1/event-analyses/stream`, `/v1/subscription/status` | automatic event analyses |
| `GET /v1/steering/controls?active=1`, `/v1/steering/controls/{id}` | state of steering controls for the chat card, read through `mcp-server` |
| `GET /metrics` | Prometheus metrics |

The response of `/v1/query` has the same form for every outcome: `status` (`answered`, `clarification_needed`, `refused`, `error`), `answer`, `language`, `scope`, `confidence`, `observed_facts`, `interpretation`, `hypotheses`, `evidence`, `unavailable_sources`, `limitations`, `operational_guidance`, `tools_used`, `grounding`, `assessment`, `policy`, `model`, `error`, `request_id`, `generated_at`, and `steering` in steering mode. Errors never contain an invented answer: `503 model_not_configured`, `502 model_auth_failed`, `502 model_quota_exceeded`, `503 model_rate_limited`, `502 model_not_found`, `502 model_request_rejected`, `503 model_unavailable`, `504 model_timeout`, `502 model_bad_response`, `503 mcp_unavailable`, `503 policy_unavailable`, `502 output_language_violation`.

### Agent loop

1. **Deterministic policy**, before any model or tool: requests to act on the network or the cluster, shell or kubectl commands, Secrets or credentials, and free PromQL, LogQL, TraceQL or SQL queries are refused. A steering request (route or steer, DNAI, `edge-N`, failover, `ctl_…`) and stop requests are admitted; restarts, scaling, deletions, commands, Secrets and free queries remain refused inside a steering request.
2. **Scope**: `core` and `window` come from the request or, only when unambiguous, from the text. A question about an NF or the network without a core gets `clarification_needed` without tools and without the model.
3. **MCP session**, stateless, opened before the model. The offered tools are the allow-list intersected with the tools declared by the server.
4. **Model turns** with at most `LLM_MAX_TOOL_STEPS` executed calls (10), sequential and deduplicated; arguments are bound to the scope. Tool results reach the model inside `<tool_result … untrusted="true">` blocks, compacted when long (procedures carry `data.agent_digest`).
5. **Final answer** in JSON, then the language check, the command filter, text normalisation (`textnorm.py`) and the grounding check. The total request timeout is 150 seconds.

### Diagnostic flow

For diagnostic questions (anomalies, incidents, problems, errors, causes, suggestions, failed procedures, degradations) the system prompt prescribes a plan within the same budget: `get_anomalies` and `get_incidents` of the core; `get_nf_health` and `get_kpis` of the NF; `get_incident_evidence`; `get_procedures` and `get_trace` when procedures matter; `get_log_events` when logs are relevant; `get_nwdaf_analytics` only as complementary evidence; `get_operational_guidance`; then the answer. An `incident_id` or `trace_id` passed to a tool must appear in the question or in a previous result of the same question (`unseen_identifier`).

Observed facts, interpretation, hypotheses and suggestions are separate. A possible explanation is a hypothesis with `statement`, `confidence`, `supporting_evidence`, `contradicting_evidence` and `missing_evidence`. A suggestion can only cite an item returned by `get_operational_guidance` in the same question; the authoritative fields always come from the playbook, never from the model. Requests to act are refused before the model; with a known core the refusal carries only the manual indications of the applicable playbook.

### Grounding, confidence and limitations

**Grounding.** Every number, duration, identifier and NF cited in the answer, facts, hypotheses and suggestions receives an origin in `grounding.claims`: `tool`, `derived` (documented deterministic conversion), `scope`, `question`, `request_parameter` or `unverified`. A single unverified value makes `grounding.ok` false. Numbers must appear in the tool data with a small tolerance and the usual conversions (ratio and percentage, ms and s, bytes and KiB/MiB); durations must be declared by the tools; request parameters such as `limit=20` do not verify a count; timestamps are not compared. "Verified" means that no invented value was found, not that the answer is necessarily correct.

**Confidence.** The model proposes a confidence (kept in `assessment.model_proposed`); the agent computes it from these factors, each reported in `assessment.factors`: `sources` (every tool answered), `complete` (the tools required by the question type were called, no partial response), `fresh`, `concordant` (no contradiction between sources), `known` (the central status is not `unknown`), `grounded` and `incident_confidence`. `high` requires every factor; `low` means stale data, contradictory sources, unverified grounding, unknown central status or a `low` incident.

**Limitations.** Every limitation is mapped to a canonical identifier (`INSUFFICIENT_EVIDENCE`, `GROUNDING_UNVERIFIED`, `SOURCES_UNAVAILABLE`, `PARTIAL_RESULTS`, `COMMANDS_REMOVED`, `RECOMMENDATIONS_DROPPED`, `UNKNOWN_SEMANTICS`, `ABSENT_KPI`, `CORRELATION_NOT_CAUSE`, `TRACE_OUTCOME`, `TELEMETRY_NOT_NF`, `NWDAF_UNCALIBRATED`, `NWDAF_WINDOW`, `UNTRUSTED_TEXT`, `PLAYBOOK_MANUAL`, `INCIDENT_PERSISTENCE`, `RULE_WINDOWS`, `KPI_ORIGIN`, `DEFAULT_WINDOW`; otherwise `OTHER-<hash>`), deduplicated and ordered by relevance. Fixed notes of `mcp-server` are rendered in English through `limitations.TOOL_TEXT_EN`.

### Language

Questions are accepted in English only. A question in another language is refused deterministically before any other rule, model or tool (`policy.category: "language_not_supported"`). Every user-facing text is English: texts written by the code are English by construction; text written by the model is classified with `langid` after masking identifiers, names, numbers and routes, and, if a text is not English, the model is asked once, without tools, to rewrite the JSON answer in English. The rewrite is accepted only if it keeps the schema, the structure, the numbers, the identifiers and the grounding; otherwise the answer is withheld with `502 output_language_violation`. Names of NFs and KPIs, identifiers and enumerations are never translated.

### Response policy

The style of the answers is defined by `llm-agent/response-policy.md` (`Policy-Version: 1.0.3`), distributed as the ConfigMap `llm-agent-response-policy` and mounted read-only at `/app/config/agent-response-policy.md`; the file is not in the image. It is loaded once at start (UTF-8, at most 32 KiB, not empty, with a `Policy-Version:` line; HTML comments are notes for the operator) and appended to the system prompt after the code rules, which always prevail. `/ready` reports its version and digest. A missing, unreadable, empty or unversioned file makes `/ready` answer `503 not_ready` and every question `503 policy_unavailable`.

To change the policy without rebuilding the image, edit the file, increase `Policy-Version`, then:

```bash
python3 scripts/render/render-agent-response-policy.py      # refuses a file that the agent would not load
./scripts/kubectl.sh apply -f manifests/llm-agent-response-policy.json
./scripts/kubectl.sh -n observability rollout restart deployment/llm-agent
./scripts/kubectl.sh -n observability rollout status deployment/llm-agent
```

### Model provider

`ModelClient` has two implementations: `OpenAICompatibleClient` (any endpoint compatible with Chat Completions and function calling) and `AnthropicClient`. The provider, the model and their options are set with environment variables when `scripts/start.sh` renders the agent ([README.md](../README.md#model-provider)); the API key comes only from the Secret `llm-agent-provider` (key `api-key`), created by `scripts/create-secrets.sh` ([scripts/README.md](../scripts/README.md#secrets)) and passed to the container as `LLM_API_KEY` through `secretKeyRef`.

The NetworkPolicy of the agent allows egress only to `mcp-server:8080`, the cluster DNS and TCP 443 (`LLM_EGRESS_PORT`) towards the address ranges of the configured provider, chosen by `scripts/render/render-llm-agent.py`: `LLM_EGRESS_CIDR` when set; the IPv4 ranges of the CDN that serves `api.openai.com` when `LLM_BASE_URL` is the OpenAI API (if the provider moves off these ranges the agent fails closed with `503 model_unavailable`); otherwise `0.0.0.0/0` minus the cluster, node, link-local and loopback ranges. When the cluster DNS cannot resolve external names, `LLM_DNS_UPSTREAM=<resolver IP>` gives the agent pod a `dnsConfig` with that resolver.

### Listener and automatic analyses

`event_listener.py` keeps a persistent MCP subscription to `5g://network/events` (`subscriptions/listen`). After the acknowledgement it reads the events after its cursor page by page, then again at each notification, and reconnects with exponential backoff. Delivery is at least once; each event is stored `queued` with `event_id` as primary key, processed one at a time after an atomic claim, retried for transient errors (MCP, provider, timeout) and recorded as `failed` for permanent ones. An event older than 24 hours is `discarded`.

The question is a fixed English template built by `event_prompt.py` from nine validated event fields (`event_id`, `event_type`, `incident_id`, `core`, `network_function`, `severity`, `status`, `previous_status`, `observed_at`); no log, trace attribute or free text enters it. The answer is produced by the same agent loop as a manual question and carries `trigger_source: mcp_subscription` and `automatic_execution: false`. Analyses are stored by `event_store.py` in SQLite at `/var/lib/llm-agent/event-analyses.db` (PVC `llm-agent-event-analyses`, retention 30 days) and streamed to the web interface over Server-Sent Events. The steering action tools are never offered to an automatic analysis.

The start order does not matter: each component waits and reconnects, and the agent catches up from its cursor with the events that arrived while it was stopped. The automatic analyses consume the same provider quota as manual questions.

### Security and network

ServiceAccount `llm-agent` without RBAC and with `automountServiceAccountToken: false`; non-root pod, read-only filesystem, capabilities dropped. Ingress only from Prometheus on 9464; users reach 8080 through `kubectl port-forward`. Logs are structured JSON with `request_id`, outcome, tools and categories; they never contain the question, the answer, the API key or the authorization. Log lines, error messages and every other telemetry value reach the model only as untrusted data; independently of the model, there is no action tool for the analysis path, commands are removed from the answers, keys never enter the model context, and the grounding rejects values that do not appear in the tool evidence.

## Web interface

The web interface is the browser front end of `llm-agent`, served by the agent container itself from `llm-agent/ui/` (static HTML, CSS and JavaScript without build step, framework or CDN). It lets an operator ask questions about the free5GC and OAI cores, read the automatic analyses of incidents, and start, follow or stop the traffic steering of slice 1 of free5GC from the chat.

### Access

The Service is ClusterIP and is not exposed outside the cluster. On the host:

```bash
./scripts/kubectl.sh -n observability port-forward service/llm-agent 18083:8080 --address 127.0.0.1
```

Then open `http://127.0.0.1:18083/ui`. From another computer, forward the port over SSH (`ssh -N -L 18083:127.0.0.1:18083 <user>@<host>`) and open the same URL locally. A `kubectl port-forward` is bound to the target pod: restart it after a rollout of `llm-agent`.

### Usage

1. Write a question in English (3 to 2000 characters) and press **Send** or <kbd>Ctrl</kbd>+<kbd>Enter</kbd>.
2. Optionally choose the **Core** (`From the question`, free5GC, OAI, `Both (separately)`) and the **Time window** (default 15 minutes).
3. When the core cannot be derived from the question, the agent answers with a clarification and the page shows **Analyse free5GC**, **Analyse OAI** and **Both cores**.
4. **Show example questions** contains 25 examples in seven groups (network status, network functions and KPIs, anomalies and incidents, procedures and traces, NWDAF analytics, traffic steering, operational guidance). Selecting an example fills the question field; it never sends it.

The answer view shows the answer, the scope, the confidence with the reason of every downgrade, the observed facts with the tool calls they come from, interpretations, hypotheses (with evidence for, against and missing), manual playbook suggestions, the evidence per tool call, the tools used, unavailable sources, limitations, the grounding and the model. `unknown` means that the evidence is not sufficient to decide: neither working nor failed. A missing KPI is not zero.

### Automatic event analyses

A bell in the header shows the number of unread analyses and opens the side panel **Automatic event analyses**, with one card per incident occurrence (`Queued`, `Analyzing`, `Analysis ready`, `Failed`, `Discarded`, `Resolved`) and the timeline `Incident opened`, `Analysis completed`, `Incident resolved`, `Resolution analysis completed`. **Ask about this incident** fills the question field without sending it. The panel's footer shows the subscription state.

### Traffic steering from the chat

The only action the page can start is the traffic steering of slice 1 of free5GC, and only as an ordinary question: the operator writes the English command and presses **Send** once. The answer carries a traffic steering card (outcome, control identifier `ctl_…`, state and phase, paths, criterion, UEs, monitoring, failover, stop, errors) that refreshes every 4 seconds until the control reaches a final state; after a reload the panel **Active traffic steering** shows the active control. To stop the control, send `Stop the traffic steering for slice 1`. Commands, authorization and the control are described in [steering/README.md](../steering/README.md).

### Security

- Everything that comes from the model, the tools, the logs or the user is inserted into the page only as text; the code contains no `innerHTML`, `eval` or equivalent sink.
- Content Security Policy on every response: `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'; require-trusted-types-for 'script'`; plus `nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, same-origin opener and resource policies.
- A browser request to `/v1/query` from another origin is refused with `403 forbidden_origin`, so a website visited by the operator cannot use the agent through the tunnel.
- The chat stores nothing in the browser; the panel of automatic analyses keeps only the identifiers of the analyses already read (`localStorage` key `5gim.event-analyses.read.v1`).
- The model key never appears in the page, in `/ready`, in responses or logs.

## Build and rollout

Each service has a build script that refuses `latest`, tags already in the registry and, for `mcp-server` and `llm-agent`, a tag different from `VERSION` in the source:

```bash
./scripts/build/build-analytics-service.sh 2.10.3
./scripts/build/build-mcp-server.sh 1.5.1
./scripts/build/build-llm-agent.sh 1.9.7
./scripts/build/build-core-agnostic-consumer.sh 1.1.0
```

`scripts/start.sh` deploys the images named by `ANALYTICS_IMAGE`, `MCP_IMAGE` and `LLM_AGENT_IMAGE` (defaults: the tags above). To roll out or roll back one service, render it with a complete image reference and apply it, for example `python3 scripts/render/render-mcp-server.py ghcr.io/d-avancini/5g-intelligent-monitoring/mcp-server:<tag>` and `./scripts/kubectl.sh apply -f manifests/mcp-server.json`. The incident store schema is versioned: an `analytics-service` image older than the event journal refuses a database with a newer schema.

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| A question receives `refused` with *"I accept questions in English only..."* | the agent accepts questions in English only | rewrite the question in English |
| `502 output_language_violation` on an answer that looks English | false positive of the output language check on a short technical fragment | ask again; the check splits sentences only at `.`, `!`, `?` or a line break and requires at least 6 words |
| `model_quota_exceeded` or `model_rate_limited` on every question; automatic analyses `Failed` | the model provider refuses the requests | restore the quota with the provider |
| `503 model_not_configured` or `api_key_configured: false` in `/ready` | the Secret `llm-agent-provider` is missing or empty | `scripts/create-secrets.sh` with the key ([scripts/README.md](../scripts/README.md#secrets)), then restart `llm-agent` |
| `503 model_unavailable` | the provider cannot be reached: DNS, NetworkPolicy or proxy | check `LLM_BASE_URL`; set `LLM_DNS_UPSTREAM` when the cluster DNS cannot resolve external names ([setup/README.md](../setup/README.md#troubleshooting)) |
| `503 mcp_unavailable` | `mcp-server` not ready, or its bearer token differs from the agent's | check both pods; after `create-secrets.sh --rotate`, restart `mcp-server` and `llm-agent` |
| `503 policy_unavailable` | the response policy ConfigMap is missing or invalid | render and apply it ([Response policy](#response-policy)) |
| An incident created by an experiment stays open | procedures without an observed outcome keep an incident open for at least the 15-minute window | wait until `GET /v1/incidents?core=<core>&state=active` no longer lists it |

## Limitations

- OAI KPIs are derived, never native; there is no OAI count of registered UEs or active PDU sessions.
- The NWDAF analytics follow the fixed 24-hour window of the pipeline; `SESS_SUCC_RATIO` is a SUPI count; the ADS ratio is not a calibrated probability.
- Log classification relies on known text patterns; new kinds of lines remain `UNKNOWN_EVENT`.
- The incident store has a single writer and no high availability; the hysteresis state of the anomaly rules is kept in memory.
- The baseline covers about one hour of a small deployment (three free5GC UEs and one OAI UE): the procedure duration rules and the latency rules of low-traffic NFs stay uncalibrated and disabled.
- The model chooses the tools and writes the text; the grounding intercepts invented values but cannot prove that a sentence is correct.
- The deterministic policy uses high-precision patterns; the question language detection is a heuristic.
- There is no conversational memory.
- The web interface has no authentication of its own: whoever can reach the port-forward can query the agent and start or stop the traffic steering of slice 1.
- Some descriptive texts of `analytics-service` and some fixed notes of `mcp-server` are written in Italian; every text that `llm-agent` shows to the user is in English.
