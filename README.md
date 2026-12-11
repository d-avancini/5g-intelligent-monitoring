# 5G Intelligent Monitoring

5G Intelligent Monitoring is a laboratory platform that runs two 5G standalone cores side by side on a single-node k3s cluster, observes both through one common pipeline (metrics, logs, traces and NWDAF analytics) and answers questions about the network through an LLM agent grounded on that evidence. From the same chat the agent can start one bounded network action: the traffic steering of a slice of the free5GC core between edge anchors.

| Area | Components | Folder |
|---|---|---|
| 5G cores and RAN | free5GC v4.2.3 with UERANSIM (one gNB, three UEs, slices 1/010203 and 1/112233, an intermediate UPF and two edge anchors for slice 1/010203); OAI CN5G v2.2.1 with UERANSIM (one gNB, one UE) | [core/](core/free5gc/README.md) |
| Network data analytics | one OAI-NWDAF instance per core, fed by adapters and exported to Prometheus with the label `core` | [nwdaf/](nwdaf/README.md) |
| Observability | Prometheus, Grafana, Alloy, Loki and Tempo; OpenTelemetry instrumentation of the NFs of both cores | [observability/](observability/README.md) |
| Semantic analysis | `analytics-service`: NF state, KPIs, grouped logs, procedures, NWDAF semantics, calibrated anomaly rules, persistent incidents, operational playbooks and a core-agnostic observation contract | [services/](services/README.md) |
| Agent | `mcp-server` (Model Context Protocol tools over `analytics-service`), `llm-agent` with a browser interface, the deterministic `core-agnostic-consumer` | [services/](services/README.md) |
| Network action | `steering-controller`: traffic steering of slice 1/010203 of free5GC between the central anchor and the edge anchors, requested in the chat | [steering/](steering/README.md) |

The analysis path is read-only: `analytics-service`, the read-only tools of `mcp-server` and the agent never change the network or the cluster. The traffic steering of slice 1 is the only network action.

```mermaid
flowchart LR
  ran[UERANSIM gNB and UEs] --> cores[free5GC and OAI CN5G]
  cores --> nwdaf[OAI-NWDAF per core]
  cores --> obs[Prometheus, Loki, Tempo]
  nwdaf --> obs
  obs --> analytics[analytics-service]
  analytics --> mcp[mcp-server]
  mcp --> agent[llm-agent and web interface]
  mcp --> steering[steering-controller]
  steering --> cores
```

## Architecture

- **Two isolated 5G cores on one cluster.** free5GC runs in the namespaces `free5gc` and `ran`, OAI CN5G in `oai5gc` and `ran-oai`. Both use PLMN 208/93 with distinct PDU address pools (`10.62.0.0/16` and `10.63.0.0/16` for free5GC, `10.70.0.0/16` for OAI). free5GC is the main core: it carries two slices and is the only core with traffic steering.
- **One NWDAF pipeline per core.** `nwdaf` serves free5GC and `nwdaf-oai` serves OAI; the two pipelines share no state.
- **One shared observability backend.** Prometheus, Loki and Tempo in `observability` receive the signals of both cores. Every signal carries the core identity (`core` label or `resource.core` attribute) and the two cores are never aggregated together.
- **Standard Kubernetes networking.** No Multus and no `hostNetwork`: N2 (SCTP 38412) and N4 (PFCP, UDP 8805) use ClusterIP Services, N3 (GTP-U, UDP 2152) is pod-to-pod traffic.
- **Read-only analysis, one bounded network action** executed by a dedicated controller after an explicit request in the chat.

## Requirements

- **Host**: one x86_64 (amd64) Linux machine; the images are published for `linux/amd64` only. Reference: 8 CPUs, 32 GB of RAM, Ubuntu with a 7.0 kernel. Plan for about 100 GB of free disk for the images, the build trees and the persistent volumes.
- **Kernel module `gtp5g` 0.9.5**, used by the free5GC UPFs, built for the running kernel with the compatibility patches of this repository ([setup/](setup/README.md#gtp5g-kernel-module)). It must be rebuilt after every kernel update. Kernel headers and `sudo` are needed.
- **k3s** `v1.36.4+k3s1`, installed by [setup/install-k3s.sh](setup/install-k3s.sh).
- **Docker** on the host, for the smoke test and the deterministic consumer, and to rebuild the images (Go and C++ code is compiled inside containers).
- **Tools**: `git`, `patch`, `curl`, `make`, Helm 3 on the `PATH`, Python 3 with PyYAML.
- **Network access** to `ghcr.io` and Docker Hub to pull the images; to rebuild them, also to GitHub, gitlab.eurecom.fr, the Go module proxy and PyPI.
- **A key of an LLM provider** (an OpenAI-compatible endpoint or Anthropic) for the agent. The key is stored only in a Kubernetes Secret; without it the platform runs and the agent answers `503 model_not_configured`.

## Installation

The images of the platform are published on the GitHub Container Registry (`ghcr.io/d-avancini/5g-intelligent-monitoring/<name>:<tag>`) and pulled by k3s when missing: nothing has to be built to run the platform. Images of upstream projects (MongoDB, Kong, UERANSIM, OAI CN5G, the Grafana stack) are pulled from Docker Hub and other public registries, pinned by tag or digest.

```bash
# 1. Host and cluster (once)
sudo ./setup/install-k3s.sh               # k3s with setup/k3s-config.yaml; kubeconfig in .kube/config
sudo ./setup/fix-inotify-limits.sh        # fs.inotify.max_user_instances = 1024
sudo ./setup/fix-k3s-dns.sh               # only if pods cannot resolve external names
./setup/build-gtp5g.sh                    # builds gtp5g for the running kernel, prints the install command
sudo make -C build/gtp5g/$(uname -r)/gtp5g-v0.9.5 install
./setup/fetch-charts.sh                   # free5GC and OAI Helm charts into charts/

# 2. Images: nothing to do, they are pulled from GHCR (to change one, see "Building the images")

# 3. Secrets and start
LLM_API_KEY_FILE=<file holding only the key> ./scripts/create-secrets.sh
export LLM_PROVIDER=openai-compatible LLM_MODEL=<model> LLM_BASE_URL=https://api.openai.com/v1
./scripts/start.sh                        # renders manifests/ and installs everything
./scripts/smoke-test.sh                   # read-only check of the whole platform
```

### Building the images

Needed only to change an image. Every script pushes to the local registry `localhost:5000`; publish the result with `scripts/build/push-images.sh` (`GHCR_OWNER` selects the owner) and update the image reference in the repository.

Run the build scripts in this order: the AMF and SMF images are built on top of the base images of the first step. Every script pushes to `localhost:5000` and starts the registry container on first use; `PUSH=0` builds without pushing. The tags below are the ones the manifests reference. Indicative times on the reference host with a warm Docker cache are given in brackets; the first build of each toolchain image takes longer.

```bash
B=./scripts/build
$B/build-free5gc-local-images.sh amf v4.2.3-metricsfix         # base of the instrumented AMF   [~3 min]
$B/build-free5gc-local-images.sh smf v4.2.3-nwdaf-oam          # base of the instrumented SMF   [~3 min]
$B/build-free5gc-local-images.sh upf v4.2.3-nwdaf-urr-units    # central UPF                    [~3 min]
OTEL_IMAGE_REV=otel5 $B/build-tracing-images.sh amf            # instrumented AMF               [~1 min]
OTEL_IMAGE_REV=otel2 $B/build-tracing-images.sh ausf udm udr   # instrumented AUSF, UDM, UDR    [~1 min]
$B/build-steering-nfs.sh nef v4.2.3-steer4                     # NEF with the steering patches  [~3 min]
$B/build-steering-nfs.sh pcf v4.2.3-otel2-steer1               # PCF: tracing + steering        [~3 min]
$B/build-steering-nfs.sh smf v4.2.3-nwdaf-oam-otel2-steer5     # SMF: nwdaf-oam + tracing + steering [~4 min]
$B/build-steering-upf.sh v4.2.3-nwdaf-urr-units-steer1         # UPF of the steering anchors    [~3 min]
$B/build-oai-tracing-images.sh                                 # instrumented OAI NFs (6 images, C++) [~60 min]
./nwdaf/oai-nwdaf/build.sh                                     # the six OAI-NWDAF images       [~5 min]
$B/build-nwdaf-components.sh                                   # NWDAF adapter and exporter     [~2 min]
$B/build-oai-upf-usage.sh                                      # OAI UPF usage sidecar          [~1 min]
$B/build-analytics-service.sh 2.10.3                           # Python services: ~1 min each
$B/build-mcp-server.sh 1.5.1
$B/build-llm-agent.sh 1.9.7
$B/build-steering-controller.sh 2.0.9
$B/build-steering-lab.sh 1.4.0
$B/build-core-agnostic-consumer.sh 1.1.0
```

In total the builds take about one and a half hours, most of it for the OpenTelemetry C++ SDK and the OAI NFs. The digests of the pushed images are appended to `build/images-digests.txt`. Details on each image are in the README of its folder.

### Model provider

The agent is configured with environment variables read by `scripts/start.sh` (through `scripts/render/render-llm-agent.py`); the key itself is read only from the Secret `llm-agent-provider`, created by `scripts/create-secrets.sh` from `LLM_API_KEY_FILE` or `LLM_API_KEY` and never printed.

| Variable | Meaning | Default |
|---|---|---|
| `LLM_PROVIDER` | `openai-compatible` (Chat Completions with function calling) or `anthropic` | required |
| `LLM_MODEL` | model name | required |
| `LLM_BASE_URL` | base URL of the provider API, for example `https://api.openai.com/v1` | provider default |
| `LLM_MAX_TOKENS_PARAM` | `max_tokens` or `max_completion_tokens` (newer OpenAI models) | `max_tokens` |
| `LLM_REASONING_EFFORT` | reasoning effort sent to the provider (`none`, `low`, …); empty sends nothing | empty |
| `LLM_TEMPERATURE`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_MAX_TOOL_STEPS` | sampling temperature, answer size, tool calls per question | `0`, `2500`, `10` |
| `LLM_EGRESS_CIDR`, `LLM_EGRESS_PORT` | egress allowed to the provider by the NetworkPolicy of the agent (`api.openai.com` gets the Cloudflare ranges) | `0.0.0.0/0` minus cluster and node ranges, `443` |
| `LLM_DNS_UPSTREAM` | extra resolver of the agent pod, when the cluster DNS cannot resolve external names | none |
| `STEERING_ENABLED` | `0` renders the read-only agent without steering tools | `1` |

## Usage

All Kubernetes commands go through `./scripts/kubectl.sh`, which uses the kubeconfig of the repository.

- **Web interface of the agent.** The Service `llm-agent` is ClusterIP only. On the host run `./scripts/kubectl.sh -n observability port-forward service/llm-agent 18083:8080 --address 127.0.0.1` and open `http://127.0.0.1:18083/ui`; from another computer, add an SSH tunnel (`ssh -N -L 28083:127.0.0.1:18083 <user>@<host>`, then `http://127.0.0.1:28083/ui`). Questions are asked in English, for example *"What is the state of the AMF on free5GC in the last 15 minutes?"* ([services/](services/README.md#web-interface)).
- **Deterministic consumer.** The same command on both cores, without LLM: `./scripts/kubectl.sh -n observability port-forward svc/analytics-service 18080:8080`, then `docker run --rm --network host ghcr.io/d-avancini/5g-intelligent-monitoring/core-agnostic-consumer:1.1.0 --base-url http://127.0.0.1:18080 --core oai overview` ([services/](services/README.md#deterministic-consumer)).
- **Traffic steering.** In the chat: *"For the UEs of slice 1, route traffic to application server 10.10.10.10 through DNAI edge-1. If the latency exceeds 30 ms, evaluate switching to DNAI edge-2."*; then *"What is the state of the traffic steering for slice 1?"* and *"Stop the traffic steering for slice 1"* ([steering/](steering/README.md)).
- **Grafana.** `http://<node address>:30301` (Service `monitoring-grafana`, NodePort), user `admin`, password generated by the chart in the Secret `monitoring-grafana` ([observability/](observability/README.md#grafana)).
- **Stop and start.** `./scripts/stop.sh` pauses every workload (persistent volumes are kept) and `./scripts/start.sh` resumes from the saved state ([scripts/](scripts/README.md)).

## Repository layout

| Folder | Content |
|---|---|
| [setup/](setup/README.md) | one-time preparation of the host: k3s, `gtp5g`, kernel limits, Helm charts |
| [core/free5gc/](core/free5gc/README.md) | Helm values, post-renderer, NF configuration, MongoDB, subscriber provisioning, patches and OpenTelemetry module of free5GC |
| [core/oai/](core/oai/README.md) | Helm values, post-renderer, chart patch and OpenTelemetry instrumentation of OAI CN5G |
| [core/ueransim/](core/ueransim/README.md) | configuration of the simulated gNBs and UEs |
| [nwdaf/](nwdaf/README.md) | NWDAF adapter and exporter, OAI UPF usage sidecar, OAI-NWDAF patch and build |
| [observability/](observability/README.md) | Helm charts and values of Prometheus, Loki and Alloy; Tempo and traces collector; ServiceMonitors |
| [services/](services/README.md) | `analytics-service`, `mcp-server`, `llm-agent`, `core-agnostic-consumer` |
| [steering/](steering/README.md) | steering catalogue, controller, laboratory data network and probes, NF patches, fault injector |
| [scripts/](scripts/README.md) | start, stop, Secrets, smoke test, render and build scripts |

Generated and local folders, ignored by Git: `manifests/` (rendered manifests), `charts/` (fetched charts), `build/` (build trees and image digests), `.state/` (pause state and install logs), `baselines/` (anomaly baselines), `.kube/` (kubeconfig).

## Limitations

- Single-node laboratory without high availability; the RAN is simulated with UERANSIM.
- x86_64 only; the `gtp5g` patches target the Ubuntu 7.0 kernels and the module must be rebuilt after every kernel update.
- The two cores are isolated and never aggregated: every signal carries its core.
- OAI CN5G exposes no native Prometheus metrics; its KPIs are derived from Kubernetes state, spans and a UPF traffic sidecar, and some KPIs are not available for it.
- The NWDAF anomaly score is not a calibrated probability; the anomaly thresholds are calibrated on the traffic of the reference laboratory.
- The answers of the agent depend on an external model provider; confidence, limitations and suggestions are computed deterministically by the agent code.
- Traffic steering covers slice 1 of free5GC only; OAI is observed but not steerable.

## Licenses

This repository is licensed under the [Apache License 2.0](LICENSE). It contains patches to, and configuration for, upstream projects that keep their own licenses. Their sources are fetched at build time, never redistributed here:

| Project | Use | License |
|---|---|---|
| [free5GC](https://github.com/free5gc/free5gc) NFs and [free5gc-helm](https://github.com/free5gc/free5gc-helm) | core, chart, patches in `core/free5gc/patches/` and `steering/patches/` | Apache-2.0 |
| [gtp5g](https://github.com/free5gc/gtp5g) | kernel module, patches in `setup/gtp5g/` | GPL-2.0 |
| [OAI CN5G](https://gitlab.eurecom.fr/oai/cn5g) and [oai-cn5g-fed](https://github.com/OPENAIRINTERFACE/oai-cn5g-fed) | core, chart patch `core/oai/chart.patch`, tracing instrumentation applied at build time | OAI Collaborative Standards Software License v1.0 (CSSL) |
| [OAI-NWDAF](https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-nwdaf) | NWDAF, patch and compose file in `nwdaf/oai-nwdaf/` | OAI CSSL v1.0 |
| [UERANSIM](https://github.com/aligungr/UERANSIM) v3.3.0 | gNB and UE simulator (image `free5gc/ueransim`) | GPL-3.0 |
| [k3s](https://github.com/k3s-io/k3s) | cluster, installer `setup/k3s-installer.sh` | Apache-2.0 |
| [kube-prometheus-stack](https://github.com/prometheus-community/helm-charts), [Loki](https://github.com/grafana/loki), [Alloy](https://github.com/grafana/alloy), [Tempo](https://github.com/grafana/tempo) | observability charts and images | Apache-2.0 and AGPL-3.0 (Grafana Labs components) |
| [OpenTelemetry C++ SDK](https://github.com/open-telemetry/opentelemetry-cpp) and Go SDK | tracing of the NFs | Apache-2.0 |
