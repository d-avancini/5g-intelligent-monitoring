# free5GC v4.2.3

free5GC is the main 5G core of the platform. It runs in the namespace `free5gc` with a simulated RAN (UERANSIM, [core/ueransim/README.md](../ueransim/README.md)) in the namespace `ran`. It serves two network slices and is the only core with traffic steering ([steering/README.md](../../steering/README.md)). The OAI core is described in [core/oai/README.md](../oai/README.md); the two cores are independent.

## Contents

| File | Purpose |
|---|---|
| `values.yaml` | Helm values of the release `free5gc` |
| `otel-images.yaml` | values overlay that selects the OpenTelemetry-instrumented NF images |
| `postrender.py` | Helm post-renderer: adapts the chart objects to the configuration of this folder |
| `config/` | the NF configuration files (`amfcfg.yaml` … `webuicfg.yaml`, `uerouting.yaml`) |
| `mongodb.yaml` | StatefulSet `mongodb`, the database of the core, outside the chart |
| `provision-ues.py` | provisions the subscribers of the UEs through the WebUI API |
| `subscriber-template.json` | subscriber template used by `provision-ues.py` |
| `patches/` | local changes of the base images and the OpenTelemetry instrumentation of the NFs |
| `otelbootstrap/` | Go module shared by the instrumented NFs: an explicit tracer provider, W3C propagation, a Gin middleware and instrumented HTTP/2 clients |
| `images/nf-otel.Dockerfile` | Dockerfile of the instrumented NF images |

## Deployment

| Item | Value |
|---|---|
| Chart | `charts/free5gc-helm/charts/free5gc` (`free5gc-1.1.7`), fetched by `setup/fetch-charts.sh` ([setup/README.md](../../setup/README.md#helm-charts-of-the-cores)) |
| Helm release | `free5gc` in the namespace `free5gc` |
| Values | `values.yaml` (`userPlaneArchitecture: single`, `uesubnet: 10.62.0.0/15`, SBI port 8000, UPF with `nodeSelector 5g-upf: 'true'`; MongoDB, NEF and N3IWF of the chart disabled) plus the overlay `otel-images.yaml` |
| Post-renderer | `postrender.py`: builds the NF ConfigMaps from `core/free5gc/config/*cfg.yaml`, rewrites the hosts to the Kubernetes Services, remaps the PDU pools `10.60.` → `10.62.` and `10.61.` → `10.63.`, sets `bindingIPv4: 0.0.0.0`, wraps the SMF so that it resolves the pod and UPF addresses at start, sets `strategy: Recreate`, adds the OpenTelemetry variables to the instrumented NFs and adds the steering UPFs and their N6 links from `steering/catalog.yaml` to the SMF configuration |
| Steering components | `scripts/render/render-core-steering.py` renders `manifests/core-steering.json` (I-UPF, PSA UPFs, `lab-dn`, NEF) |
| MongoDB | StatefulSet `mongodb` (`mongo:4.4`, `mongodb.yaml`, PVC `data-mongodb-0` of 4 GiB) |
| Start | `scripts/start.sh` ([scripts/README.md](../../scripts/README.md#start)) |

The NRF is the NF registry (OAuth disabled). Every NF runs as a single replica.

`scripts/start.sh` installs the core in this order: namespaces and MongoDB; the Helm release `free5gc` with the overlay and the post-renderer, then a wait for the NRF; the steering UPFs `upf-iupf`, `upf-edge1` and `upf-edge2` one at a time (each gtp5g device needs eight contiguous 1 MiB allocations), then `lab-dn` and `free5gc-nef`; when the run has created or replaced a pod of the namespace, an ordered restart of `ausf udm udr nssf pcf chf smf amf`, so that every NF registers with the NRF; subscriber provisioning; the RAN, with a restart of the gNB and the UEs after that NF restart (a run that changes nothing restarts nothing); the free5GC NWDAF pipeline ([nwdaf/README.md](../../nwdaf/README.md)).

## Images

| NF | Image | Content |
|---|---|---|
| AMF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-amf:v4.2.3-metricsfix-otel5` | business metrics computed from the UE contexts (*metricsfix*) and OpenTelemetry tracing |
| SMF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-smf:v4.2.3-nwdaf-oam-otel2-steer5` | OAM API for the NWDAF adapter (*nwdaf-oam*), tracing and the traffic steering patches |
| AUSF, UDM, UDR | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-<nf>:v4.2.3-otel2` | tracing |
| PCF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-pcf:v4.2.3-otel2-steer1` | tracing and the traffic steering patch |
| NEF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-nef:v4.2.3-steer4` | traffic steering patches |
| central UPF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-upf:v4.2.3-nwdaf-urr-units` | usage reports with the measurement period in seconds (*nwdaf-urr-units*) |
| I-UPF, PSA edge-1, PSA edge-2 | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-upf:v4.2.3-nwdaf-urr-units-steer1` | the same change plus the N9 downlink fix for gtp5g |
| NRF, NSSF, CHF, WebUI | `free5gc/<nf>:v4.2.3` | upstream, pulled from Docker Hub |

All images use `imagePullPolicy: IfNotPresent`. The `ghcr.io/d-avancini/5g-intelligent-monitoring/…` images are published on the GitHub Container Registry; they were built from the upstream commits and the patches of this repository, and can be rebuilt with the scripts of `scripts/build/`, which push to the local registry `localhost:5000`. The tracing changes are described in [observability/README.md](../../observability/README.md#distributed-tracing) and the steering patches in [steering/README.md](../../steering/README.md#core-images-and-patches).

### Upstream sources

| NF | Repository | Commit |
|---|---|---|
| AMF | <https://github.com/free5gc/amf> | `2962b9fd…` (free5GC v4.2.3) |
| SMF | <https://github.com/free5gc/smf> | `796a2de8…` |
| AUSF | <https://github.com/free5gc/ausf> | `b74ee7da…` |
| UDM | <https://github.com/free5gc/udm> | `bdcc8bc3…` |
| UDR | <https://github.com/free5gc/udr> | `b649f90d…` |
| PCF | <https://github.com/free5gc/pcf> | `90d88f15…` |
| NEF | <https://github.com/free5gc/nef> | `6e27bc78…` |
| UPF | <https://github.com/free5gc/go-upf> | `0012cebc…` |

The full commit identifiers are in `scripts/build/common.sh`, which every build script reads.

### Local base images

Three images carry maintained local changes. Each is the upstream image `free5gc/<nf>:v4.2.3` plus one layer containing the NF binary rebuilt from the upstream commit and a patch of `core/free5gc/patches/`:

| Image | Role | Source |
|---|---|---|
| `localhost:5000/free5gc/upf:v4.2.3-nwdaf-urr-units` | central UPF in service | `go-upf` `0012ceb` + `steering/patches/upf-urr-units.patch` + its unit test `core/free5gc/patches/upf-urr-units-test.patch` |
| `free5gc/amf:v4.2.3-metricsfix` | base of the instrumented AMF image, which replaces the binary; kept in the local Docker store only | `amf` `2962b9f` + `core/free5gc/patches/amf-metricsfix.patch` |
| `free5gc/smf:v4.2.3-nwdaf-oam` | base of the instrumented SMF image, which replaces the binary; kept in the local Docker store only | `smf` `796a2de` + `core/free5gc/patches/smf-nwdaf-oam.patch` |

```bash
./scripts/build/build-free5gc-local-images.sh amf v4.2.3-metricsfix
./scripts/build/build-free5gc-local-images.sh smf v4.2.3-nwdaf-oam
./scripts/build/build-free5gc-local-images.sh upf v4.2.3-nwdaf-urr-units   # pushed to localhost:5000
./scripts/build/build-free5gc-local-images.sh upf --verify                 # rebuild and compare; no image is created
```

The script builds with the Go toolchain `golang:1.26.2` inside a container, refuses `latest` and existing tags, and works in `build/free5gc-local/<nf>` (git-ignored, recreated at every run). `--verify` rebuilds the binary with the same toolchain, build path and flags as an existing image (the AMF `-ldflags` are read from the existing binary) and compares it byte for byte with `/free5gc/<nf>` of that image. The UPF and the AMF are reproduced exactly (exit code 0). For the SMF, exit code 2 reports a known difference: the original base image contains a binary compiled from an intermediate revision of `internal/context/oam_usage.go`, while the patch contains the final revision, which is the one used by the SMF in service.

### Instrumented images

The instrumented AMF, AUSF, UDM, UDR, PCF and SMF images replace the binary of a base image with one rebuilt from the upstream commit, the base patch where there is one, the tracing patch `core/free5gc/patches/<nf>-tracing.patch` and the module `otelbootstrap/` (`images/nf-otel.Dockerfile`):

```bash
OTEL_IMAGE_REV=otel5 ./scripts/build/build-tracing-images.sh amf
OTEL_IMAGE_REV=otel2 ./scripts/build/build-tracing-images.sh ausf udm udr
./scripts/build/build-steering-nfs.sh pcf v4.2.3-otel2-steer1             # tracing + steering
./scripts/build/build-steering-nfs.sh smf v4.2.3-nwdaf-oam-otel2-steer5   # nwdaf-oam + tracing + steering
```

The build context contains no `.git` directory, so the Go binaries carry no VCS stamp.

## Workloads and Services

The Deployments are named `free5gc-free5gc-<nf>-<nf>` for `amf`, `ausf`, `chf`, `nrf`, `nssf`, `pcf`, `smf`, `udm`, `udr`, `upf` and `webui`; the steering components are the Deployments `upf-iupf`, `upf-edge1`, `upf-edge2`, `lab-dn` and `free5gc-nef`.

| Service | Ports |
|---|---|
| NF SBI (`free5gc-free5gc-<nf>-service`) | 8000; metrics on 9091 for AMF, AUSF, CHF, NSSF, PCF, SMF, UDM, UDR |
| `nrf-nnrf` | 8000 |
| `free5gc-free5gc-amf-amf-n2` | N2, SCTP 38412 |
| `free5gc-free5gc-upf-upf-service`, `upf-iupf`, `upf-edge1`, `upf-edge2` | N4 PFCP, UDP 8805 |
| `free5gc-nef` | 8000 (Nnef_TrafficInfluence) |
| `lab-dn` | 9120 (control API of the test data network) |
| `webui-service` | NodePort 30500 (container port 5000) |
| `mongodb` | 27017 |

## Network and slices

| Slice | S-NSSAI | DNN | PDU pool | UE interface | User plane |
|---|---|---|---|---|---|
| slice 1 | SST 1, SD `010203` | `internet` | `10.62.0.0/16` | `uesimtun0` | gNB → I-UPF → (N9) central UPF, PSA `edge-1` or PSA `edge-2` |
| slice 2 | SST 1, SD `112233` | `internet` | `10.63.0.0/16` | `uesimtun1` | gNB → central UPF |

PLMN 208/93, TAC 1. N2 uses the Service `free5gc-free5gc-amf-amf-n2`, N4 the UPF Services, N3 and N9 are GTP-U between pods. The anchors reach the test data network `lab-dn` over IPIP links and the internet through NAT in the UPF pod. The UPFs need the host module `gtp5g` ([setup/README.md](../../setup/README.md#gtp5g-kernel-module)). The steering topology, the data network addresses and the path selection are described in [steering/README.md](../../steering/README.md).

## RAN and UEs

`scripts/render/render-ran.py` renders `manifests/ran.json` from `core/ueransim/free5gc/`: a Secret with the UERANSIM configuration, the Deployments and a headless Service `gnb`. The UEs have `NET_ADMIN`.

| Workload | Role | SUPI |
|---|---|---|
| `ran/gnb` | UERANSIM gNB (radio link UDP 4997), AMF `free5gc-free5gc-amf-amf-n2.free5gc.svc.cluster.local` | — |
| `ran/ue001`, `ran/ue002`, `ran/ue003` | UERANSIM UEs, each with two PDU sessions (one per slice) | `imsi-208930000000001`, `imsi-208930000000002`, `imsi-208930000000003` |

Each UE pod also runs the RTT probe sidecar `probe` (`ghcr.io/d-avancini/5g-intelligent-monitoring/steering-lab:1.4.0`, Service `ue00N-probe` on port 9110), which sends ICMP probes from `uesimtun0` only while the steering controller holds a probe lease ([steering/README.md](../../steering/README.md)).

`provision-ues.py` provisions the subscribers (or reuses existing ones) through the WebUI API, using the keys of `core/ueransim/free5gc/ueNNN.yaml` and the template `subscriber-template.json`. `scripts/start.sh` runs it against the cluster address of `webui-service`.

After a restart of the AMF, SMF or UPFs the gNB and the UEs must be restarted (`./scripts/kubectl.sh -n ran rollout restart deployment`) to re-establish NGAP and the PDU sessions ([scripts/README.md](../../scripts/README.md#gnb-and-ues)).

## Observability

- Metrics: ServiceMonitor `free5gc` (port 9091). The AMF gauges of registered UEs (`free5gc_amf_business_ue_gmm_state_count`) and of PDU sessions are computed at every scrape from the UE contexts present in the AMF `UePool`, so a context removed without leaving the `Registered` state cannot leave a stale count. `ue_cm_gmm_state_count` (CM states) remains the upstream event-driven gauge and is not used by any KPI or rule.
- Logs: the namespaces `free5gc` and `ran` carry the label `core=free5gc` ([observability/README.md](../../observability/README.md)).
- Traces: AMF, SMF, AUSF, UDM, UDR and PCF export spans with `core=free5gc` ([observability/README.md](../../observability/README.md#distributed-tracing)).

## NWDAF integration

free5GC does not implement `Namf_EventExposure` or `Nsmf_EventExposure` towards the NWDAF. The adapter `nwdaf-adapter` in the namespace `nwdaf` reads the OAM APIs of the AMF (`/namf-oam/v1/registered-ue-context`) and of the SMF (PDU sessions and PFCP usage reports) and turns them into NWDAF notifications ([nwdaf/README.md](../../nwdaf/README.md)).

## Expected state and verification

In the expected state the three UEs are `RM-REGISTERED`, each with two PDU sessions `PS-ACTIVE`, and `ping` succeeds from `uesimtun0` and `uesimtun1`. `scripts/smoke-test.sh` checks this state without disruption ([scripts/README.md](../../scripts/README.md#smoke-test)).

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| NRF pod in `Init:0/1` (`wait-mongo`) after a resume | restore order: NRF before MongoDB | `scripts/lib/workloads.py` restores `mongodb` → NRF → the remaining NFs explicitly |
| NF `Ready` but not registered in the NRF (discovery fails) | NF started before the NRF was ready | the resume checks the `NfProfile` in MongoDB and restarts a missing NF once; `scripts/start.sh` restarts the NFs in order after the NRF whenever it creates or replaces a pod of the core |
| gNB and UEs do not re-establish sessions after a restart of AMF, SMF or UPF | NGAP association and PFCP sessions are lost (strategy `Recreate`) | `rollout restart` of `gnb`, then of the UEs ([scripts/README.md](../../scripts/README.md#gnb-and-ues)) |
| UE `PS-ACTIVE` but `ping` from `uesimtun0` at 100% loss after a spontaneous restart of `ran/gnb` (`std::out_of_range: readOctetString: out of bounds`, exit 139) | the UERANSIM gNB received a G-PDU with a wrong GTP-U length (gtp5g 0.9.5 with QFI 0, emitted when a PSA PDR had no QER) and terminated; after its restart the UEs perform a Service Request but the user plane does not recover | restart the UEs (`./scripts/kubectl.sh -n ran rollout restart deployment/ue001 deployment/ue002 deployment/ue003`) and check the ping. The trigger is prevented by `smf-shared-qer-release.patch` in the SMF image ([steering/README.md](../../steering/README.md#core-images-and-patches)) |
| `ue_gmm_state_count{state="Registered"}` or `active_pdu_session_current_count` higher than the real UEs or sessions | upstream AMF gauges counted events, so a context deleted without leaving a state left a ghost | the AMF image `v4.2.3-metricsfix-otel5` computes both gauges at scrape time from the UE and SM contexts; compare with the OAM API `/namf-oam/v1/registered-ue-context` |
| Several SMF profiles `REGISTERED` in the NRF for `free5gc-free5gc-smf-service` | every start of the SMF registers a random NF instance ID and NRF v4.2.3 does not expire profiles without heartbeat; all point to the same Service, so discovery works | no action needed |
| free5GC SMF repeatedly logs `Sending PFCP Session Establishment Request error: … retry-out`; the UPF logs thousands of `handleSessionReportRequestTimeout` and `handleSessionDeletionRequest: Sess: invalid lSeid:0`; UEs without sessions | orphan PFCP sessions in the UPF, created while the SMF had already timed out and never deleted (lSeid 0); their usage reports saturate PFCP and the loop feeds itself (typically triggered by host swapping) | restart the central UPF (clears the gtp5g sessions), then SMF, gNB and UEs (`./scripts/kubectl.sh -n free5gc rollout restart deployment/free5gc-free5gc-upf-upf`, then `deployment/free5gc-free5gc-smf-smf`, then [scripts/README.md](../../scripts/README.md#gnb-and-ues)); verify no `retry-out` and 2 sessions per UE |

Failures of the host, of the kernel module and of the cluster are in [setup/README.md](../../setup/README.md#troubleshooting).

## Limitations

- NRF, NSSF, CHF, WebUI and the UPFs are not instrumented for tracing; NRF, UPF and WebUI expose no `/metrics` endpoint.
- The free5GC NRF does not expire the profiles of restarted NFs.
