# OAI CN5G v2.2.1

The OpenAirInterface 5G core runs in the namespace `oai5gc` with a separate UERANSIM RAN in `ran-oai`, isolated from free5GC on the same cluster ([core/free5gc/README.md](../free5gc/README.md)). It is the second core of the platform: it serves one slice and one UE and is observed through the same pipelines as free5GC.

## Contents

| File | Purpose |
|---|---|
| `values.yaml` | Helm values of the release `oai5gc` |
| `otel-images.yaml` | values overlay that selects the OpenTelemetry-instrumented NF images (only `nfimage` of NRF, UDR, UDM, AUSF, SMF and AMF) |
| `postrender.py` | Helm post-renderer: adapts the chart output to k3s; the chart templates are not modified |
| `chart.patch` | the two changes applied to the upstream chart by `setup/fetch-charts.sh` |
| `images/` | the OpenTelemetry instrumentation of the OAI NFs: `apply_oai_otel.py`, `make_nf_dockerfile.py`, and the shared library `liboai_otel.so` in `otel/` |

## Deployment

| Item | Value |
|---|---|
| Release | <https://github.com/OPENAIRINTERFACE/oai-cn5g-fed> tag `v2.2.1`, fetched into `charts/oai-cn5g-fed` by `setup/fetch-charts.sh` ([setup/README.md](../../setup/README.md#helm-charts-of-the-cores)) |
| Method | official Helm umbrella chart `ci-scripts/charts/oai-5g-basic` (`mysql`, `oai-nrf`, `oai-udr`, `oai-udm`, `oai-ausf`, `oai-amf`, `oai-smf`, `oai-upf`) |
| Helm release | `oai5gc` in the namespace `oai5gc` (chart `oai-5g-basic-v2.1.0`) |
| Values | `values.yaml` plus the overlay `otel-images.yaml` |
| Post-renderer | `postrender.py` |
| Lifecycle | `scripts/start.sh` and `scripts/stop.sh` ([scripts/README.md](../../scripts/README.md)) |

`scripts/start.sh` installs the release with the overlay directly, so the instrumented images are in use from the first start. A resume after `scripts/stop.sh` restores the saved replica counts in the order MySQL → NRF → UDR → UDM → AUSF → SMF → UPF → AMF → gNB → UE.

| Component | Image |
|---|---|
| AMF, SMF, AUSF, UDM, UDR, NRF | `ghcr.io/d-avancini/5g-intelligent-monitoring/oai-<nf>:v2.2.1-otel1` (OpenTelemetry instrumentation) |
| UPF | `oaisoftwarealliance/oai-upf:v2.2.1` (Docker Hub) |
| UPF usage sidecar `oai-upf-usage` | `ghcr.io/d-avancini/5g-intelligent-monitoring/oai-upf-usage:1.1.0` ([nwdaf/README.md](../../nwdaf/README.md#oai-upf-usage)) |
| Database | `mysql:9.6.0` (Deployment `oai5gc-mysql`, Service `mysql`, PVC `oai5gc-mysql` of 2 GiB) |

All images use `imagePullPolicy: IfNotPresent`.

## Chart patch

Two files inside the upstream chart are changed by `chart.patch`, because the chart reads them with `.Files.Glob` and values cannot override them. Both start with an explanatory comment:

- `ci-scripts/charts/oai-5g-basic/config.yaml`, the configuration shared by all NFs: interface `eth0` instead of `net1` for N2, N3 and N6; PLMN 208/93; a single DNN `internet` with the pool `10.70.0.0/16`; the S-NSSAI SD `010203` declared also in `smf.smf_info`, `smf.local_subscription_infos` and `upf.upf_info` (with SST only, SMF selection fails with `no SMF candidate is available`); `enable_usage_reporting: yes`, which the OAI UPF does not implement.
- `ci-scripts/charts/mysql/initialization/oai_db-basic.sql`: three subscribers `imsi-208930000000001`, `imsi-208930000000002` and `imsi-208930000000003` (PLMN 208/93, DNN `internet`, SD `010203`, dynamic address) with the upstream test key and OPc.

`values.yaml` sets `kubernetesType: Vanilla` for every subchart (no OpenShift Route or SCC), `persistent.sharedvolume: false`, `start.tcpdump: false` with the init and sidecar images `busybox:1.32.0` and `curlimages/curl:8.7.1` instead of the private OAI helper images, `mysql.nodeSelector: null` (an empty map would not remove the base selector because of the Helm merge semantics), `multus.create: false`, and CPU requests and limits of 10m/20m for the idle `tcpdump` sidecar of every NF.

The post-renderer converts the NRF Service from `LoadBalancer` to `ClusterIP`, adds the N2 port (`oai-amf`, SCTP 38412) and the N3 port (`oai-upf`, UDP 2152) to the Services because there is no Multus, replaces the image of the idle `tcpdump` sidecar of the UPF pod with `oai-upf-usage` (passive GTP-U capture exposed on Service `oai-upf-usage:9999`), and adds the OpenTelemetry variables (`OTEL_SERVICE_NAME=oai-<nf>`, `OTEL_RESOURCE_ATTRIBUTES=core=oai`, endpoint `alloy-traces:4318`) to the NFs that run an instrumented image.

## Distributed tracing

The pristine OAI v2.2.1 sources are cloned from the tags of `https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-<nf>.git` into `build/oai-src/oai-cn5g-<nf>` (git-ignored). `images/apply_oai_otel.py` applies the instrumentation to a copy in `build/oai-tracing/oai-cn5g-<nf>` and fails unless every edit point matches exactly; the resulting diff is written to `build/oai-tracing/<nf>.patch` for review.

- **`liboai_otel.so`** (`images/otel/`) is a shared library that embeds the OpenTelemetry C++ SDK v1.16.1 and the OTLP/HTTP exporter; the NFs include only `oai_otel_api.hpp`. It links `libcurl-gnutls.so.4`, the same flavour as the NF images, and ships `libprotobuf.so.23`. If initialisation fails or `OTEL_SDK_DISABLED=true`, the NF starts without tracing and logs `[oai-otel] tracing disabled: …`; on success it logs `[oai-otel] tracing enabled service.name=oai-<nf>`.
- **SBI server** (nghttp2-asio): `oai::otel::traced_handle` creates the SERVER span from the `traceparent` header and ends it with the real status (5xx sets `Error`); every `request.on_data` callback attaches the span to its thread.
- **SBI client**: one instrumentation point, `http_client::send_http_request` (cpr/libcurl, HTTP/2 prior knowledge), creates the CLIENT span and injects `traceparent`, `tracestate` and `baggage`.
- **ITTI tasks (AMF, SMF)**: `itti_msg::otel_traceparent` carries the context from the sending to the receiving thread; messages that originate from SCTP, NGAP or timers have no context, so the SBI call they trigger is a root.
- **PFCP (SMF)**: the span `pfcp.session_establishment` lasts from `pfcp_l4_stack::send_request` to the response (`smf_n4::handle_receive_session_establishment_response`) or the timeout; the asynchronous continuation (N1N2MessageTransfer towards the AMF) stays in the same trace.
- Only the nghttp2 HTTP/2 servers are instrumented; TLS is not used.

Build:

```bash
./scripts/build/build-oai-tracing-images.sh [--prepare-only] [nf ...]   # default: udr udm ausf nrf smf amf
```

Per NF the script copies the pristine clone, applies the instrumentation, writes the patch and a derived Dockerfile (`images/make_nf_dockerfile.py`), builds and pushes `localhost:5000/oai/<nf>:v2.2.1-<rev>` (`OAI_OTEL_IMAGE_REV`, default `otel1`). `--prepare-only` stops after the build context, the patch and the Dockerfile. The first build compiles the OpenTelemetry C++ SDK (`images/otel/Dockerfile.sdk`) and takes most of the time.

The span model shared with free5GC, the reference traces and the search across both cores are described in [observability/README.md](../../observability/README.md#distributed-tracing).

## Network and workloads

- Deployments `oai-nrf`, `oai-udr`, `oai-udm`, `oai-ausf`, `oai-smf`, `oai-upf`, `oai-amf` and `oai5gc-mysql`, all with `strategy: Recreate`.
- Services: `oai-amf` 80, 8080 and SCTP 38412; `oai-smf`, `oai-nrf`, `oai-udm`, `oai-udr`, `oai-ausf` 80 and 8080; `oai-upf` UDP 8805, 80 and UDP 2152; `oai-upf-usage` 9999; `mysql` 3306.
- N2 gNB → `oai-amf` (SCTP 38412); N3 gNB → `oai-upf` (GTP-U, UDP 2152); N4 `oai-smf` ↔ `oai-upf` (PFCP, UDP 8805, heartbeats in both directions); N6 through the UPF `simpleswitch` with source NAT (`enable_snat: yes`). The privileged init container of the UPF sets `net.ipv4.ip_forward=1` in its own network namespace.
- PDU pool `10.70.0.0/16`. The SBI uses HTTP/2 cleartext (`http_version: 2`); the NRF management API uses HTTP/2 with prior knowledge.

## RAN and UE

`scripts/render/render-ran-oai.py` renders `manifests/ran-oai.json` (Secret, Deployments, headless Service) from `core/ueransim/oai/` ([core/ueransim/README.md](../ueransim/README.md)):

| Workload | Configuration |
|---|---|
| `gnb-oai` | `core/ueransim/oai/gnbcfg.yaml`: AMF `oai-amf.oai5gc.svc.cluster.local:38412`, TAC 1, SST 1 / SD `0x010203`, NCI distinct from the free5GC gNB |
| `ue001-oai` | `core/ueransim/oai/ue001.yaml`: `imsi-208930000000001`, one PDU session `internet` / SST 1 / SD `010203` on `uesimtun0` |

The database already contains all three subscribers; additional UEs require only new `core/ueransim/oai/ueNNN.yaml` files listed in `scripts/render/render-ran-oai.py`.

The OAI UE is never restarted while it is registered: it is deregistered first (`nr-cli … -e 'deregister normal'`), then restarted ([scripts/README.md](../../scripts/README.md#oai-ue)).

## Recovery after an AMF or SMF restart

The NGAP association and the NWDAF event subscriptions are held in memory by the AMF and the SMF. After a restart of either NF, restart in this order:

1. `oai-nwdaf-sbi` in the namespace `nwdaf-oai`, which subscribes again to the AMF and SMF events;
2. `gnb-oai` in `ran-oai`;
3. `ue001-oai`, with the [OAI UE](../../scripts/README.md#oai-ue) procedure.

```bash
./scripts/kubectl.sh -n nwdaf-oai rollout restart deployment/oai-nwdaf-sbi
./scripts/kubectl.sh -n nwdaf-oai rollout status deployment/oai-nwdaf-sbi
./scripts/kubectl.sh -n ran-oai rollout restart deployment/gnb-oai
./scripts/kubectl.sh -n ran-oai rollout status deployment/gnb-oai
# then deregister and restart ue001-oai (scripts/README.md, "OAI UE")
```

`scripts/start.sh` performs this sequence by itself when a run replaces a pod of any Deployment of `oai5gc`: it first restarts the whole core in the order `oai5gc-mysql` → `oai-nrf` → `oai-udr` → `oai-udm` → `oai-ausf` → `oai-smf` → `oai-upf` → `oai-amf`, then applies the three steps above; a run that changes nothing restarts nothing ([scripts/README.md](../../scripts/README.md#start)).

After a restart of the core the deregistration of the UE cannot be delivered and the UE is restarted without it, which is safe because the new AMF holds no context of the UE ([scripts/README.md](../../scripts/README.md#oai-ue)). For some minutes afterwards `analytics-service` reports `udm` and `udr` as `degraded` ([Troubleshooting](#troubleshooting)).

## Differences from free5GC

The two cores share the cluster, the PLMN, the observability backend, the NWDAF software, the analytics service and the agent. The effective differences are:

| Aspect | free5GC | OAI CN5G |
|---|---|---|
| Slices and UEs | two slices (SD `010203` and `112233`), three UEs with two sessions each | one slice (SD `010203`), one UE with one session |
| Subscriber store | MongoDB, provisioned through the WebUI API | MySQL, initialised by the chart SQL file |
| NFs deployed | AMF, SMF, AUSF, UDM, UDR, PCF, NRF, NSSF, CHF, WebUI, NEF, four UPFs | AMF, SMF, AUSF, UDM, UDR, NRF, one UPF |
| Prometheus metrics | native on port 9091 for eight NFs | none native; derived `fiveg_*` series ([observability/README.md](../../observability/README.md#oai-metrics)) |
| Tracing | Go module `otelbootstrap` in AMF, SMF, AUSF, UDM, UDR, PCF | C++ library `liboai_otel.so` in AMF, SMF, AUSF, UDM, UDR, NRF |
| NWDAF data source | adapter polling the AMF and SMF OAM APIs | native `Namf_EventExposure` and `Nsmf_EventExposure` subscriptions, plus the adapter for usage data |
| UPF usage data | PFCP usage reports of the UPF read from the SMF OAM API | passive GTP-U capture by the `oai-upf-usage` sidecar |
| Registration procedure in logs | GMM logs of the AMF | 5GMM logs of the AMF |
| Traffic steering | supported (slice 1) | not supported |

The analytics service exposes these differences explicitly in its capability matrix, where every signal is `supported`, `partial` or `unsupported` for each core ([services/README.md](../../services/README.md#capability-matrix)).

## Observability and NWDAF

Logs carry the label `core=oai` (namespaces `oai5gc` and `ran-oai`); the spans of the instrumented NFs carry `core=oai`; the NWDAF analytics of this core are produced in the namespace `nwdaf-oai` ([nwdaf/README.md](../../nwdaf/README.md)).

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `mysql` `Pending` | OpenShift `nodeSelector` (`node-role.kubernetes.io/ran-build`) not present on the node | `mysql.nodeSelector: null` in the values (`{}` does not clear the base map) |
| PDU session retransmitted on `T3580`, AMF log `S-NSSAI is not matched for SMF profile` | SMF and UPF declared `sst: 1` without `sd` | `sd: 0x010203` in the NSSAI lists of `config.yaml` (applied by `chart.patch`) |
| Scheduling blocked (99% of the CPU requests of the node) | the idle `tcpdump` sidecar of every NF reserved CPU | `requests`/`limits` 10m/20m for `tcpdump` in `values.yaml` |
| An instrumented OAI NF does not start (`libcurl.so.4`) | `liboai_otel.so` linked against the wrong libcurl flavour | built against `libcurl-gnutls.so.4`, like the NF images |
| After a restart of AMF or SMF: no new events in `nwdaf-oai`, gNB disconnected | the NGAP association and the NWDAF subscriptions live in memory | [Recovery after an AMF or SMF restart](#recovery-after-an-amf-or-smf-restart) |
| `ue001-oai` does not register (T3510 expires at every attempt); the OAI AMF repeatedly logs `Cannot get response when calling http://oai-nrf:80/...` | the OAI NRF keeps in memory the subscriptions of restarted SMFs (old pod addresses): at every registration it notifies all of them, each one waits for the timeout, the NRF saturates and the AMF times out | restart in the order NRF → UDR → UDM → AUSF → SMF → UPF → AMF, then the [recovery](#recovery-after-an-amf-or-smf-restart); wait 5 minutes before running `scripts/smoke-test.sh` |
| `ue001-oai` rejected with `ILLEGAL_UE` (then `NO-SUPI`, no further attempt) after a restart of `oai5gc-mysql` | the OAI UDR retries the MySQL connection only at start-up and does not reconnect after the server restarted | restart the core in the order `oai5gc-mysql` → `oai-nrf` → `oai-udr` → `oai-udm` → `oai-ausf` → `oai-smf` → `oai-upf` → `oai-amf`, then the [recovery](#recovery-after-an-amf-or-smf-restart); `scripts/start.sh` does it when it replaces a pod of the core |
| `udm` and `udr` `degraded` in the NF health of `analytics-service` after a restart of the core (reason `SBI inbound error ratio … (>= 5% threshold)`) | the registration of the UE, not a fault: the subscriber database of this lab has no access and mobility data, so the UDR answers `404` to `GET …/provisioned-data/am-data` (log `No data available for Access and Mobility Subscription Data`) and the UDM answers `404` to `GET /nudm-sdm/v1/{supi}/nssai`. One `404` among the few inbound requests of a registration gives 25% on the UDM and 16.7% on the UDR; a long-running core receives no inbound requests between registrations and reports `up` | none: the status returns to `up` when the registration leaves the query window (15 minutes in `scripts/smoke-test.sh`, whose check fails only on `down`) |
| NWDAF callback `Cannot get response when calling http://oai-nwdaf-sbi:8080/test/amf` | the short name does not resolve across namespaces | `EVENT_NOTIFY_URI` with the FQDN `oai-nwdaf-sbi.nwdaf-oai.svc.cluster.local:8080` (set by `scripts/render/render-nwdaf-oai.py`) |

## Limitations

- The OAI UPF is not instrumented for tracing and has no HTTP or OAM interface; it does not produce PFCP usage reports, which the `oai-upf-usage` sidecar replaces with a passive capture.
- The platform runs one OAI UE; the other two subscribers of the database are not used.
