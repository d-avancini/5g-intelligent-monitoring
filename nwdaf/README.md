# NWDAF: two OAI-NWDAF instances, adapters and exporters

Each core feeds its own instance of the OAI Network Data Analytics Function (OAI-NWDAF). An adapter brings the core events into the NWDAF, the NWDAF computes five analytics, and an exporter publishes them to Prometheus with the `core` label. The two pipelines share no state. The semantic layer that reads these analytics is part of `analytics-service` ([services/README.md](../services/README.md#nwdaf-semantic-layer)).

## Contents

| Folder | Content | Image |
|---|---|---|
| `adapter/` | core adapter: providers for free5GC and OAI, collectors of AMF, SMF and usage data | `ghcr.io/d-avancini/5g-intelligent-monitoring/nwdaf-adapter:1.1.7` |
| `exporter/` | Prometheus exporter of the NWDAF analytics | `ghcr.io/d-avancini/5g-intelligent-monitoring/nwdaf-exporter:1.0.0` |
| `oai-upf-usage/` | passive GTP-U usage capture, sidecar of the OAI UPF | `ghcr.io/d-avancini/5g-intelligent-monitoring/oai-upf-usage:1.1.0` |
| `oai-nwdaf/` | the inputs of the OAI-NWDAF build and deployment: `build.sh`, `oai-nwdaf-sbi-local-fixes.patch`, the compose file `docker-compose-nwdaf-free5gc.yaml` and the Kong configuration `kong.yml` | `ghcr.io/d-avancini/5g-intelligent-monitoring/oai-nwdaf-<component>:48ffc68` |

## Topology

| Item | free5GC | OAI CN5G |
|---|---|---|
| NWDAF namespace | `nwdaf` | `nwdaf-oai` |
| Source core | `free5gc` (AMF and SMF of free5GC v4.2.3) | `oai5gc` (AMF and SMF of OAI v2.2.1) |
| Adapter | `nwdaf-adapter` (`CORE_PROVIDER=free5gc`, also serves `:9107/metrics`) | `nwdaf-adapter-oai` (`CORE_PROVIDER=oai`) |
| Exporter | `nwdaf-exporter` (`CORE_ID=free5gc`) | `nwdaf-exporter-oai` (`CORE_ID=oai`) |
| Monitored UEs | `imsi-208930000000001`, `imsi-208930000000002`, `imsi-208930000000003` | `imsi-208930000000001` |
| OAI-NWDAF services | `oai-nwdaf-{engine,engine-ads,nbi-analytics,nbi-events,nbi-ml,sbi}`, `oai-nwdaf-nbi-gateway` (Kong), `oai-nwdaf-database` (MongoDB, StatefulSet with PVC) | identical, in its own namespace |
| Manifest | `manifests/nwdaf.json`, rendered by `scripts/render/render-nwdaf.py` | `manifests/nwdaf-oai.json`, rendered by `scripts/render/render-nwdaf-oai.py` |

Both pipelines use the same adapter and exporter images; only the configuration differs (`CORE_ID`, `CORE_PROVIDER`, `UE_SUPIS`, `EVENTS_NOTIFICATION_URI`). The exporter code has no core-specific branch. Both manifests are produced by the shared renderer `scripts/render/nwdaf_render_lib.py`, which reads the service definitions from `oai-nwdaf/docker-compose-nwdaf-free5gc.yaml` and the gateway configuration from `oai-nwdaf/kong.yml`, maps the image names of the compose file to the deployed images, and sets `metadata.labels.app` on the exporter Service for the ServiceMonitor. `scripts/start.sh` applies both pipelines; `scripts/stop.sh` pauses both.

```mermaid
flowchart LR
  subgraph free5gc[ns free5gc]
    AMF5[free5GC AMF] --- SMF5[free5GC SMF] --- UPF5[free5GC UPF]
  end
  subgraph nwdaf[ns nwdaf]
    AD5[nwdaf-adapter] --> SBI5[oai-nwdaf-sbi] --> DB5[(oai-nwdaf-database)]
    DB5 --> ENG5[engine / engine-ads] --> GW5[oai-nwdaf-nbi-gateway]
    GW5 --> EX5[nwdaf-exporter :9105]
  end
  AMF5 -- OAM polling --> AD5
  SMF5 -- OAM and PFCP usage reports --> AD5
  subgraph oai5gc[ns oai5gc]
    AMFO[oai-amf] --- SMFO[oai-smf] --- UPFO[oai-upf + oai-upf-usage]
  end
  subgraph nwdafoai[ns nwdaf-oai]
    SBIO[oai-nwdaf-sbi] --> DBO[(oai-nwdaf-database)]
    ADO[nwdaf-adapter-oai] --> SBIO
    DBO --> ENGO[engine / engine-ads] --> GWO[oai-nwdaf-nbi-gateway]
    GWO --> EXO[nwdaf-exporter-oai :9105]
  end
  AMFO -- Namf_EventExposure --> SBIO
  SMFO -- Nsmf_EventExposure --> SBIO
  UPFO -- ":9999/counters" --> ADO
  EX5 --> P[(Prometheus)]
  EXO --> P
```

## Adapter

The adapter (`adapter/`) is organised in core providers (`providers/`, map `PROVIDERS`) and polls every `POLL_INTERVAL` seconds (default 15):

- `Free5GCProvider` (`CORE_PROVIDER=free5gc`): free5GC does not implement `Namf_EventExposure` or `Nsmf_EventExposure`. The adapter reads the AMF OAM API (`/namf-oam/v1/registered-ue-context`) and the SMF OAM API (PDU sessions and PFCP usage reports) and posts the notifications `REGISTRATION_STATE_REPORT`, `LOCATION_REPORT`, `PDU_SES_EST` and `QOS_MON` to `oai-nwdaf-sbi`.
- `OAIProvider` (`CORE_PROVIDER=oai`): the OAI AMF and SMF notify `oai-nwdaf-sbi` natively (registration, mobility, sessions). The provider adds only the usage bridge (`collectors/oai_usage.py`), because the OAI SMF never emits `QOS_MON` ([OAI UPF usage](#oai-upf-usage)).

Behaviour of the collectors:

- **Registration refresh.** `NUM_OF_UE` counts registration events within the window, so the free5GC adapter re-announces the observed registration state every `REGISTRATION_REFRESH_SECONDS` (3600) while the AMF reports the UE as registered. An AMF answer `403 UE_NOT_SERVED_BY_AMF` (TS 29.518) means that the UE is not registered and its state is forgotten.
- **Session deduplication.** `SmfCollector` deduplicates `PDU_SES_EST` per session instance with the key `sha256(supi, pduSeId, smContextRef)`; `SmContextRef` is a new `urn:uuid` at every SM context creation, so a reused address or PDU session identifier cannot suppress a new session. The state is persisted in `SMF_STATE_FILE=/data/smf-forwarded.json`, format version 2 (`forwarded[key]={ref, notification}`); entries whose `SmContextRef` is no longer listed by the AMF are pruned.
- **Sessions unknown to the SMF.** A `404` from `/nsmf-oam/v1/ue-pdu-session-info/<ref>` for a reference listed by the AMF means that the SMF no longer knows the session (for example after an SMF restart, because the SMF keeps SM contexts in memory). The adapter logs `AMF/SMF state diverged` once, forwards nothing for that reference and checks it again only every `SMF_UNKNOWN_REF_RECHECK_SECONDS` (900). Every other error (5xx, timeout, connection) is transient and retried at every poll. A reference that the SMF knows again is forwarded normally.
- **Usage reports (free5GC).** `QOS_MON` samples come from the PFCP usage reports that the SMF stores in its OAM view (the last 256 reports per session). When the buffer overflows between two polls, the adapter logs `PFCP OAM cache gap: reports lost; refusing silent undercount` and stops forwarding `QOS_MON` for that session until the session changes; this happens only above about 17 packets per second sustained on one session.
- **UPF usage counters (free5GC).** `collectors/usage_metrics.py` counts every usage report once per session (cursor on the contiguous `Index`; the first observation of a session fixes the base on the most recent report without counting history), independently of the NWDAF forwarding. A non-contiguous index increments `fiveg_upf_usage_report_gaps_total` without extrapolation; malformed reports are discarded and counted. The adapter serves only `GET /metrics` on port 9107 (`METRICS_PORT`) with aggregate series labelled `core="free5gc", origin="pfcp-usage-report", scope="aggregate"`: `fiveg_upf_downlink_bytes_total`, `fiveg_upf_uplink_usage_report_bytes_total`, `fiveg_upf_usage_reports_total`, `fiveg_upf_usage_report_gaps_total`, `fiveg_upf_usage_report_invalid_total`, `fiveg_upf_usage_report_sessions`, `fiveg_upf_usage_report_last_end_timestamp_seconds` and `fiveg_upf_usage_last_poll_timestamp_seconds`.

The adapter has no privileges, no host networking and no capabilities, and never modifies the UPF, the SMF or the forwarding.

## Exporter

The exporter (`exporter/`) queries the NWDAF northbound API through the Kong gateway (`http://oai-nwdaf-nbi-gateway:8000`) every `POLL_INTERVAL` seconds (15) over a window of `WINDOW_HOURS` (24) and serves the series on port 9105.

- Every series carries the `core` label (`free5gc` or `oai`); `nwdaf_exporter_info{core,nwdaf_provider}` is the static identity of the exporter. The labels `pod`, `instance` and `endpoint` come from the ServiceMonitor and carry no meaning.
- `nwdaf_ue_mobility_location_info` and `nwdaf_ue_mobility_location_timestamp_seconds` carry the real SUPI as a label (one series per monitored UE). Consumers that expose the data must pseudonymise it; `analytics-service` does.
- `ABNORMAL_BEHAVIOUR` uses a subscription to `oai-nwdaf-nbi-events` with the callback `EVENTS_NOTIFICATION_URI` (default `http://nwdaf-exporter:19106/notification`; for OAI the URL of its own Service in `nwdaf-oai`); notifications arrive about every 10 seconds. A failed deletion of an unknown subscription (any 4xx) is tolerated.
- `ENABLE_ABNORMAL_BEHAVIOUR=false` disables the subscription and creates no `nwdaf_abnormal_behaviour_*` series (absence means "not applicable", never 0 or `NaN`). It is `true` for both cores.

## Analytics

| Analytic | Main series (label `core`) | Meaning |
|---|---|---|
| `NUM_OF_UE` | `nwdaf_network_performance_num_ue` | SUPIs with a `REGISTERED` registration event in the last 24 hours |
| `SESS_SUCC_RATIO` | `nwdaf_network_performance_session_absolute_num`, `nwdaf_smf_query_success` | distinct SUPIs with at least one `PDU_SES_EST` in the last 24 hours |
| `UE_MOBILITY` | `nwdaf_ue_mobility_location_info`, `nwdaf_ue_mobility_location_timestamp_seconds`, `nwdaf_ue_mobility_query_success` | real PLMN, TAC and NCGI |
| `UE_COMMUNICATION` | five `nwdaf_ue_communication_*` series and `nwdaf_ue_communication_query_success` | UL and DL bytes, duration and their variances |
| `ABNORMAL_BEHAVIOUR` | `nwdaf_abnormal_behaviour_ratio`, `nwdaf_abnormal_behaviour_subscription_up`, `nwdaf_abnormal_behaviour_notification_timestamp_seconds` | anomaly detection score (ADS) |

The five analytics are available for both cores. They are also exposed as semantic objects by `analytics-service` (`GET /v1/nwdaf/analytics`, `/v1/nwdaf/analytics/{analytic_id}`, `/v1/nwdaf/summary`).

Semantics and limitations:

- **`SESS_SUCC_RATIO`** is neither a percentage nor the number of active sessions: `absoluteNum` is the number of SUPI documents with at least one `PDU_SES_EST` within `WINDOW_HOURS`. A long-lived session without new events stops contributing after 24 hours, even if the UE stays registered with active sessions.
- **`NUM_OF_UE`** depends on a recent registration event, hence the refresh of the free5GC adapter.
- **`ABNORMAL_BEHAVIOUR`**: the ADS `ratio` is not a calibrated probability. `ratio = min(|mae − 0.26| / 2, 1) × 100`, where 100 is saturation (mae ≥ 2.26). The upstream model (`hour`, `value_ul`, last 12 samples) was trained on values of a few tens of bytes (scaler mean 18.5, standard deviation 8.57), so real traffic of hundreds or thousands of bytes is out of distribution on both cores. The window is global (`find()` without sorting or SUPI filter, `tail(12)`), an upstream characteristic. The RTT probes of the traffic steering (360 bytes every 10 seconds per session) are enough to saturate it; they run only while a steering control is active ([steering/README.md](../steering/README.md#measurements-and-criterion)), which explains a high free5GC ADS during a control.
- **OAI**: the AMF location carries a zero timestamp; the location itself is valid.

## Integration of the OAI core

- `oai-nwdaf-sbi` in `nwdaf-oai` subscribes to `Namf_EventExposure` (`/namf-evts/v1/subscriptions`) and `Nsmf_EventExposure` (`/nsmf_event-exposure/v1/subscriptions`, events `PDU_SES_EST`, `UE_IP_CH`, `PLMN_CH`, `DDDS`, `PDU_SES_REL`, `QOS_MON`) at `oai-amf.oai5gc.svc.cluster.local` and `oai-smf.oai5gc.svc.cluster.local` on port 80. OAI-NWDAF does not register with the OAI NRF.
- `EVENT_NOTIFY_URI` must be the fully qualified `http://oai-nwdaf-sbi.nwdaf-oai.svc.cluster.local:8080`, because a short name does not resolve from `oai5gc`; `scripts/render/render-nwdaf-oai.py` sets both the port and the name.
- The subscriptions are created once and held in memory by the NFs: after a restart of the AMF, the SMF or `oai-nwdaf-sbi`, recreate `oai-nwdaf-sbi` and restart the gNB and the UE ([core/oai/README.md](../core/oai/README.md#recovery-after-an-amf-or-smf-restart)). A restart of the free5GC AMF needs no action, because the adapter polls.

## OAI UPF usage

The OAI SMF supports `CREATE_URR` and usage reports, but the OAI UPF v2.2.1 never produces volume measurements and has no HTTP, OAM or Prometheus interface, so there is no native `QOS_MON`. The bridge uses real traffic:

```
UE (uesimtun0) → gnb-oai → oai-upf N3 (GTP-U, UDP 2152)
 → sidecar oai-upf-usage (capture.py: AF_PACKET, GTP-U decapsulation, bytes and packets of the inner IP packet, :9999/counters)
 → OAIUsageCollector in nwdaf-adapter-oai (delta against a baseline on its PVC; IP → SUPI/pduSeId from testing.smf.pdusesestlist[].adipv4addr)
 → POST http://oai-nwdaf-sbi:8080/test/smf → Mongo testing.smf.qosmonlist → engine-ads and UE_COMMUNICATION
```

- The sidecar (`oai-upf-usage/`) replaces the idle `tcpdump` container of the UPF pod (already privileged; the replacement is made by `core/oai/postrender.py`) and only counts addresses of the UE pool `UE_POOL_CIDR` (default `10.70.0.0/16`). The same counters feed the derived OAI metrics ([observability/README.md](../observability/README.md#oai-metrics)).
- `QOS_MON` payload: `eventNotifs[0]{event, supi, pduSeId, timeStamp, customized_data."Usage Report"{Duration, Volume{Uplink,Downlink,Total}, NoP{…}}}`; fields without a real source (`SEID`, `UR-SEQN`, `Trigger`) stay empty, as for free5GC.
- An address that cannot be correlated with a SUPI is never forwarded and never attributed to another UE; its baseline still advances.
- **Current sessions only.** `oai-nwdaf-sbi` never stores a release (`PDU_SES_REL` is not implemented), so `pdusesestlist` keeps every address assigned to the SUPI. The collector forwards samples only for current sessions: the session key is (SUPI, PDU session ID, DNN, S-NSSAI SST and SD) and the most recent event of each key wins; an address belongs to one session (the most recent assignment wins). Concurrent sessions with different keys are all current. A session expires when its most recent event is older than `OAI_SESSION_EXPIRY_HOURS` (336) and its address showed no traffic in that period, unless it is the most recent session of its SUPI. A current session not yet seen by the sidecar receives the zero sample of the cycle, so a UE restart leaves no gap.
- Every current session receives one sample per poll, including zero deltas, so an idle UE keeps the 12-sample ADS window filled (240 samples per hour per session).
- A restart of the collector or of the UPF produces no spike: the baseline is reset when the sidecar `since` value changes.

Build: `./scripts/build/build-oai-upf-usage.sh [tag]` (default `1.1.0`).

## OAI-NWDAF images

The six images `ghcr.io/d-avancini/5g-intelligent-monitoring/oai-nwdaf-{sbi,engine,engine-ads,nbi-analytics,nbi-events,nbi-ml}:48ffc68` are built from the upstream sources with a local patch that was never released upstream, so a plain upstream build is not equivalent:

| Input | Content |
|---|---|
| <https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-nwdaf>, commit `48ffc680e531d5346167281abf27646b3db3091f` | upstream sources |
| `oai-nwdaf/oai-nwdaf-sbi-local-fixes.patch` | `internal/sbi/utils.go` of `oai-nwdaf-sbi` calls `amfSubscription.SetAnyUE(true)`; without it the `Namf_EventExposure` subscription covers a single UE and the multi-UE analytics (`NUM_OF_UE`, `UE_MOBILITY`) do not work. `internal/sbi/amf_service.go` stores a registration report with `$push` and `$each`, so that every entry of `RmInfoList` is kept instead of only the last one |
| `oai-nwdaf/docker-compose-nwdaf-free5gc.yaml` | an adapted copy of the upstream `docker-compose-nwdaf-cn-http2.yaml`, copied into `docker-compose/` of the tree; it is also the single source read by `scripts/render/nwdaf_render_lib.py` |

```bash
./nwdaf/oai-nwdaf/build.sh [tag]      # default 48ffc68; PUSH=0 builds without pushing
```

The script fetches the commit into `build/oai-nwdaf` (git-ignored, recreated at every run), applies the patch, copies the compose file, checks the MongoDB retention list against the sources ([MongoDB housekeeping](#mongodb-housekeeping)), and builds each component with the Dockerfile of the OAI-NWDAF project (`components/oai-nwdaf-<component>/docker/Dockerfile.<component>`, target `oai-nwdaf-<component>`), the component folder being the build context. It needs network access to `gitlab.eurecom.fr`, the Go module proxy and PyPI.

The other images of the pipelines come from Docker Hub and are pinned: the gateway `kong` by digest (version 3.9.3, the build published as `kong:latest`) and the database `mongo:7.0.40`.

## Adapter and exporter images

```bash
./scripts/build/build-nwdaf-components.sh [adapter-tag] [exporter-tag]   # defaults 1.1.7 and 1.0.0
```

Both images are pushed to `localhost:5000/lab/`. The adapter tag `1.1.7` serves both pipelines.

## Prometheus

`observability/service-monitors.yaml` defines the ServiceMonitors `nwdaf` and `nwdaf-oai` (selector on the Service labels `app: nwdaf-exporter[-oai]`, port 9105, interval 15 s, remapped `job`). Aggregated instant queries (`max by (core) (…)`, `and on(core)` in joins) avoid duplicated series after an exporter restart.

## MongoDB housekeeping

OAI-NWDAF stores each notification as an element of an array inside one document per SUPI (`smf.qosmonlist`, `pdusesestlist`, `rminfolist`, …). Without pruning, the documents approach the 16 MiB BSON limit; beyond it the SBI rejects updates with HTTP 400 and the analytics drop to zero.

The CronJob `nwdaf-db-housekeeping` runs in `nwdaf` and `nwdaf-oai` (`*/30 * * * *`, image `mongo:7.0.40`, memory limit 512 MiB). It is rendered by `scripts/render/render-nwdaf-housekeeping.py` into `manifests/nwdaf-housekeeping.json` and applied by `scripts/start.sh`. It runs idempotent `$pull` operations: `qosmonlist` elements older than 36 hours (24-hour analytics window plus 12 hours of margin) and `pdusesestlist`, `ueipchlist`, `dddslist`, `rminfolist`, `locationlist` and `lossofconnectreasonlist` elements older than 168 hours. The analytics window is 24 hours, so the results do not change.

Every array that the `oai-nwdaf-sbi` source writes with `$push` must have a retention. The renderer keeps the frozen list of those arrays (`SBI_PUSHED`, taken from the sources the images are built from) and refuses to generate the manifest when one of them has no retention (`missing_retention()`). `nwdaf/oai-nwdaf/build.sh` runs `render-nwdaf-housekeeping.py --verify-sources <tree>` on the patched tree and stops the build if the sources append to an array that is not in the list. Keep the largest NWDAF document of each core below 8 MiB, half of the BSON limit.

Backups of the NWDAF databases are described in [scripts/README.md](../scripts/README.md#backup-and-restore).

## Verification

```bash
./scripts/kubectl.sh -n nwdaf get deploy,statefulset,cronjob
./scripts/kubectl.sh -n nwdaf-oai get deploy,statefulset,cronjob
./scripts/smoke-test.sh
```

User traffic generated just before a check shifts the ADS window for a few minutes and can make the API and Prometheus readings of the ADS differ transiently.

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `SESS_SUCC_RATIO` = 0 with active UEs; adapter log `collection error: 400 … /test/smf` | a per-SUPI Mongo document close to the BSON limit of 16 MiB (`qosmonlist`) | check that the CronJob `nwdaf-db-housekeeping` is active (`./scripts/kubectl.sh -n nwdaf get cronjob`) |
| `NUM_OF_UE` = 0 with UEs registered for more than 24 h | no registration event in the window | the free5GC adapter re-announces the observed registration state every 3600 s; check the adapter image (`./scripts/kubectl.sh -n nwdaf get deploy nwdaf-adapter -o jsonpath='{.spec.template.spec.containers[0].image}'`) |
| A new PDU session after reuse of an IP address does not appear (`already forwarded, skipping`) | deduplication by IP/DNN/slice tuple in an old adapter | the adapter deduplicates by `SmContextRef` ([Adapter](#adapter)) |
| `ABNORMAL_BEHAVIOUR` without data after a restart | the exporter retried the deletion of an unknown subscription | the exporter tolerates any 4xx on deletion (`exporter/events.py`) |
| OAI `qosmonlist` grows by more than 240 samples per hour or beyond 8 MiB | an OAI adapter that emits one sample per historical address of the SUPI | adapter 1.1.4 or later (one sample per current session); retention 36 h |
| ADS `ratio` = 100 with real traffic | saturation of the formula: the model is calibrated on values of tens of bytes | known limitation, not a pipeline defect ([Analytics](#analytics)); during a steering control the RTT probes are the expected cause |
| Duplicated series after an exporter restart | series of the old and new pod coexist until staleness | use aggregated instant queries; wait 5 minutes |
| `engine-ads` log `KeyError: 'qosmonlist'`; `ABNORMAL_BEHAVIOUR` notifications stop | a document in `testing.smf` without `qosmonlist`: no `QOS_MON` sample for that SMF document, typically a SUPI unknown to the usage bridge | check the usage bridge (`oai-upf-usage`, `nwdaf-adapter-oai`; for free5GC the adapter and the SMF OAM usage reports). For a foreign document: list the documents without `qosmonlist` (`db.smf.find({qosmonlist: {$exists: false}}, {_id: 1})` in `oai-nwdaf-database-0`), back them up in Extended JSON and delete only those `_id`; the notifications resume within seconds |
| `oai-nwdaf-engine-ads` with constantly growing memory (GB per hour), host swapping | every failing request (for example `KeyError: 'qosmonlist'`) leaks memory; the Deployment has no memory limit | remove the cause of the error (row above), then `./scripts/kubectl.sh -n nwdaf rollout restart deployment/oai-nwdaf-engine-ads`; watch `container_memory_working_set_bytes{pod=~"oai-nwdaf-engine-ads.*"}` |
| NWDAF callback `Cannot get response when calling http://oai-nwdaf-sbi:8080/test/amf` | the short name does not resolve across namespaces | `EVENT_NOTIFY_URI` with the FQDN (set by `scripts/render/render-nwdaf-oai.py`) |

## Rollback

- Adapter or exporter: set the previous image in `scripts/render/render-nwdaf.py` or `scripts/render/render-nwdaf-oai.py`, render, and apply only the Deployment of the adapter or exporter (applying the whole manifest would also touch the StatefulSet `oai-nwdaf-database`), for example `python3 -c "import json; print(json.dumps(next(i for i in json.load(open('manifests/nwdaf.json'))['items'] if i['kind'] == 'Deployment' and i['metadata']['name'] == 'nwdaf-adapter')))" | ./scripts/kubectl.sh apply -f -`.
- Housekeeping: `./scripts/kubectl.sh delete -f manifests/nwdaf-housekeeping.json`.
