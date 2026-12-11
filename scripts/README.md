# Operation scripts

This folder holds the scripts that start, stop, check and rebuild the platform. Every command runs from the root of the repository. The one-time host setup is in [setup/README.md](../setup/README.md).

## Contents

| File | Purpose |
|---|---|
| `start.sh` | starts the whole platform, or resumes it after `stop.sh` |
| `stop.sh` | reversible pause of the whole platform |
| `create-secrets.sh` | creates the Secrets of the platform (model key, MCP token, steering keys) |
| `smoke-test.sh` | read-only check of the whole platform |
| `kubectl.sh` | `kubectl` with the kubeconfig of the project (`.kube/config`) |
| `namespaces.json` | the namespaces of the platform |
| `render/` | render scripts: each one writes a manifest into `manifests/` (git-ignored) |
| `lib/workloads.py`, `lib/oai5gc-workloads.py` | pause and resume of the workloads, used by `start.sh` and `stop.sh` |
| `build/` | image build scripts ([Images](#images)) |

Conventions:

- `./scripts/kubectl.sh` is `kubectl` with the kubeconfig of the project; Helm is `helm --kubeconfig .kube/config`.
- Internal Services can be queried without a port-forward through the API server proxy: `./scripts/kubectl.sh get --raw /api/v1/namespaces/<ns>/services/<svc>:<port>/proxy/<path>`.
- No script deletes namespaces, PVCs, PVs or Helm releases.

## Secrets

`create-secrets.sh` creates the Secrets that the repository never contains. Values are never printed and never passed on a command line; existing Secrets are kept.

```bash
LLM_API_KEY_FILE=<file with the key only> ./scripts/create-secrets.sh      # or LLM_API_KEY=<key> in the environment
./scripts/create-secrets.sh --replace-llm-key                              # replace the model key (with LLM_API_KEY_FILE or LLM_API_KEY)
./scripts/create-secrets.sh --rotate                                       # regenerate the random tokens and keys
```

| Namespace | Secret | Key | Purpose |
|---|---|---|---|
| `observability` | `llm-agent-provider` | `api-key` | API key of the model provider, supplied by whoever installs |
| `observability` | `mcp-server-auth` | `token` | bearer token between `llm-agent` and `mcp-server` (random) |
| `observability` | `steering-controller-auth` | `mcp-token` | bearer token of `mcp-server` towards the steering controller (random) |
| `observability` | `steering-chat-grant` | `hmac-key` | key of the chat authorizations, held only by `llm-agent` and the controller (random) |
| `observability`, `ran` | `steering-probe-demand` | `token` | token of the probe demand lease, the same value in both namespaces (random) |

The namespaces `observability` and `ran` are created if missing. After `--rotate` or `--replace-llm-key` on a running platform, restart the affected workloads: `llm-agent`, `mcp-server`, `steering-controller` (namespace `observability`) and the UEs of `ran`; the script prints the commands when those pods are running. The other Secrets of the cluster are created by the Helm charts (`free5gc-*-tls-secret`, `oai5gc-mysql`, `monitoring-grafana`) and by the RAN renderers (`gnb-config`, `ue00N-config`, `gnb-oai-config`, `ue001-oai-config`, holding the UERANSIM configuration).

## Start

```bash
LLM_PROVIDER=openai-compatible LLM_MODEL=<model> LLM_BASE_URL=https://api.openai.com/v1 ./scripts/start.sh
./scripts/start.sh --plan          # print what would be done and stop
```

`start.sh` handles three groups. A group that `stop.sh` paused (state file in `.state/`) is resumed; otherwise it is installed, or upgraded in place when it already runs:

| Group | Namespaces | Pause state |
|---|---|---|
| free5GC | `free5gc`, `ran`, `nwdaf`, `observability` | `.state/stopped-workloads.json` |
| OAI | `oai5gc`, `ran-oai` | `.state/oai5gc/stopped-workloads.json` |
| OAI NWDAF | `nwdaf-oai` | `.state/nwdaf-oai/stopped-workloads.json` |

Requirements: Helm 3 on the `PATH` (or `HELM=<path>`), Python 3 with PyYAML, the charts fetched by `setup/fetch-charts.sh`, the images, pulled from GHCR ([Images](#images)), the Secrets of `create-secrets.sh`. The model of the agent is chosen with `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL` and the other `LLM_*` variables ([README.md](../README.md#model-provider)); they are required whenever the free5GC group is installed, because the agent manifest is applied with it. `MCP_IMAGE`, `LLM_AGENT_IMAGE`, `STEERING_CONTROLLER_IMAGE` and `ANALYTICS_IMAGE` select another build of the platform services.

Every manifest is first rendered into `manifests/` (git-ignored), then `docker start lab-registry` starts the local registry of the build scripts, if it exists (the platform pulls its images from GHCR). Installation order:

1. **free5GC group**: namespaces and MongoDB; Helm release `free5gc` with `core/free5gc/values.yaml`, the overlay `core/free5gc/otel-images.yaml` and the post-renderer `core/free5gc/postrender.py`; wait for the NRF; the steering UPFs `upf-iupf`, `upf-edge1`, `upf-edge2` one at a time, then `lab-dn` and `free5gc-nef`; when the run has created or replaced a pod of `free5gc`, an ordered restart of `ausf udm udr nssf pcf chf smf amf` so that every NF registers with the NRF; subscriber provisioning; the RAN, with a restart of the gNB and the UEs after that NF restart; the free5GC NWDAF pipeline; Helm releases `monitoring`, `loki` and `alloy` (charts of `observability/charts/`); the ServiceMonitors; Tempo and `alloy-traces`; `analytics-service`.
2. **OAI group**: namespaces; Helm release `oai5gc` with `core/oai/values.yaml`, the overlay `core/oai/otel-images.yaml` and the post-renderer `core/oai/postrender.py`. When the run replaces a pod of any Deployment of `oai5gc`, the whole core is restarted in the order `oai5gc-mysql` → `oai-nrf` → `oai-udr` → `oai-udm` → `oai-ausf` → `oai-smf` → `oai-upf` → `oai-amf`, then the recovery order is applied: `oai-nwdaf-sbi`, then `gnb-oai`, then `ue001-oai`, deregistered right before its restart ([core/oai/README.md](../core/oai/README.md#recovery-after-an-amf-or-smf-restart)). The RAN is applied gNB first; a change of the RAN manifest or a replaced gNB also re-registers the UE in the same way.
3. **OAI NWDAF**: namespace `nwdaf-oai` and its pipeline.
4. When the free5GC group is installed, the components that complete the platform: MongoDB housekeeping of both NWDAF pipelines, derived OAI metrics, `mcp-server`, the agent response policy, `llm-agent`, `steering-controller`.

A run that creates or replaces no pod restarts nothing. `start.sh` compares the `metadata.generation` of every Deployment and StatefulSet of the core before and after Helm and `kubectl apply`: only a created or replaced pod of `free5gc`, or a replaced pod of `oai5gc`, triggers the restarts above. The OAI rule covers MySQL too: the OAI UDR does not reconnect to a restarted MySQL server, and the UE is then rejected with `ILLEGAL_UE` until the UDR restarts.

A **resume** restores the saved replica counts in a safe order: for free5GC `mongodb` → NRF → UPFs (one at a time) → the rest, then a check in the NRF profiles stored in MongoDB that AMF, SMF, AUSF, UDM, UDR, PCF and NSSF are registered, with one restart of each missing NF; for OAI `oai5gc-mysql` → `oai-nrf` → `oai-udr` → `oai-udm` → `oai-ausf` → `oai-smf` → `oai-upf` → `oai-amf` → `gnb-oai` → `ue001-oai`; for `nwdaf-oai` the database first. Helm and `kubectl apply` do not restore the replicas of a paused group, so a paused group is always resumed from its state file.

After a start, wait 5 minutes before comparing Prometheus counts: the series of terminated pods remain until staleness. Then run `./scripts/smoke-test.sh`.

## Stop

```bash
./scripts/stop.sh            # pause nwdaf-oai, then the OAI group, then the free5GC group
./scripts/stop.sh --plan     # print what would be done
```

`stop.sh` scales to zero every Deployment and StatefulSet of the three groups, patches the `Prometheus` custom resource to zero replicas and gives the DaemonSets a non-matching node selector. The replica counts are saved in `.state/`; a group that is already paused is skipped. The script never runs `helm uninstall` and never deletes namespaces, PVCs or PVs: all data is preserved across a stop and start cycle. Do not delete the files of `.state/` while the platform is paused: `start.sh` needs them to resume.

## Smoke test

```bash
./scripts/smoke-test.sh [--out DIR] [--skip-ping] [--skip-agent] [--only CHECK[,CHECK...]]
```

A read-only check of the whole platform: pods of every namespace, UE registration and PDU sessions (`nr-cli`), ping through the PDU sessions, `analytics-service` on both cores, Prometheus series, Tempo, the core-agnostic consumer on both cores, the agent (`/ui`, `/ready` and one real question, whose numbers must appear in the evidence of the answer) and the steering components. It never changes the cluster. `--out DIR` also writes `result.json` and `summary.txt`. Exit code 0 when no check fails (warnings are allowed), 1 otherwise.

## gNB and UEs

```bash
# UE restart (new registration and new PDU sessions)
./scripts/kubectl.sh -n ran rollout restart deployment/ue002
# after a restart of AMF, SMF or UPF: first the gNB, then the UEs
./scripts/kubectl.sh -n ran rollout restart deployment/gnb
./scripts/kubectl.sh -n ran rollout restart deployment/ue001 deployment/ue002 deployment/ue003
```

Workloads: `ran` → `gnb`, `ue001`, `ue002`, `ue003`; `ran-oai` → `gnb-oai`, `ue001-oai`. A free5GC UE scaled to 0 does not deregister: the AMF considers it registered until its timer expires. After a change of the free5GC user plane the restart order is UPF → SMF → gNB → UEs.

SUPIs: `imsi-208930000000001`, `…2`, `…3` (free5GC, `ue001`–`ue003`); `imsi-208930000000001` (OAI, `ue001-oai`).

```bash
# registration state (expected RM-REGISTERED)
./scripts/kubectl.sh -n ran exec deploy/ue002 -- ./nr-cli imsi-208930000000002 -e status
./scripts/kubectl.sh -n ran-oai exec deploy/ue001-oai -- ./nr-cli imsi-208930000000001 -e status
# PDU sessions (free5GC: 2 per UE, PS-ACTIVE; OAI: 1)
./scripts/kubectl.sh -n ran exec deploy/ue002 -- ./nr-cli imsi-208930000000002 -e ps-list
# ping through the tunnels (0% loss expected): uesimtun0 = slice 010203, uesimtun1 = slice 112233
./scripts/kubectl.sh -n ran exec deploy/ue002 -- ping -I uesimtun0 -c 3 -W 2 1.1.1.1
./scripts/kubectl.sh -n ran exec deploy/ue002 -- ping -I uesimtun1 -c 3 -W 2 1.1.1.1
./scripts/kubectl.sh -n ran-oai exec deploy/ue001-oai -- ping -I uesimtun0 -c 3 -W 2 1.1.1.1
```

UE logs: `./scripts/kubectl.sh -n ran logs deploy/ue002 --tail=50` (lines `Initial Registration is successful`, `PDU Session establishment is successful PSI[n]`).

## OAI UE

The OAI UE is never restarted while it is registered. Deregister it first, wait for `RM-DEREGISTERED`, then restart it:

```bash
./scripts/kubectl.sh -n ran-oai exec deploy/ue001-oai -- ./nr-cli imsi-208930000000001 -e 'deregister normal'
./scripts/kubectl.sh -n ran-oai exec deploy/ue001-oai -- ./nr-cli imsi-208930000000001 -e status    # until RM-DEREGISTERED
./scripts/kubectl.sh -n ran-oai rollout restart deployment/ue001-oai
./scripts/kubectl.sh -n ran-oai rollout status deployment/ue001-oai
```

Without the deregistration, the implicit deregistration of the stale context in the OAI AMF after close restarts can release the current PDU session: the UE shows `PS-ACTIVE` but the ping loses 100% and the OAI gNB logs `GTP-U Error Indication`. `scripts/start.sh` and the calibration scripts of `analytics-service` follow this procedure.

After a restart of the OAI core the deregistration cannot be delivered. Before the restart of `gnb-oai` the gNB has lost its NGAP association with the replaced AMF; after it, the UE no longer finds the gNB (`MM-REGISTERED/NO-CELL-AVAILABLE`), because the headless Service `gnb-oai` gave it the IP address of the previous gNB pod at start-up. `deregister normal` is sent but never answered: `scripts/start.sh` waits 20 s for `RM-DEREGISTERED`, then restarts the UE, which registers again within a few seconds. The restart is safe, because the restarted AMF holds no context of the UE and the stale context described above cannot occur.

## Persistent data

| Namespace | PVC | Size | Content |
|---|---|---|---|
| `free5gc` | `data-mongodb-0` | 4Gi | MongoDB of free5GC: subscribers, NRF profiles |
| `oai5gc` | `oai5gc-mysql` | 2Gi | MySQL of OAI CN5G: subscribers |
| `nwdaf` | `oai-nwdaf-database-state` | 4Gi | MongoDB of the free5GC NWDAF (`testing` database) |
| `nwdaf` | `nwdaf-adapter-state`, `nwdaf-exporter-state` | 1Gi each | state of the free5GC adapter and exporter |
| `nwdaf-oai` | `oai-nwdaf-database-state` | 4Gi | MongoDB of the OAI NWDAF |
| `nwdaf-oai` | `nwdaf-adapter-oai-state`, `nwdaf-exporter-oai-state` | 1Gi each | state of the OAI adapter and exporter |
| `observability` | `prometheus-…-prometheus-0` | 8Gi | Prometheus TSDB |
| `observability` | `storage-loki-0` | 4Gi | Loki chunks and index |
| `observability` | `data-tempo-0` | 5Gi | Tempo blocks |
| `observability` | `monitoring-grafana` | 2Gi | Grafana database |
| `observability` | `analytics-service-incidents` | 256Mi | incident history and event journal (SQLite) |
| `observability` | `llm-agent-event-analyses` | 256Mi | automatic event analyses (SQLite) |
| `observability` | `steering-controller-data` | 256Mi | steering controls (SQLite) |

The storage class is `local-path` (node-local).

## Backup and restore

MongoDB of free5GC (subscribers, NRF profiles) and the NWDAF databases are dumped as compressed archives into `backups/` of the repository. The directory is git-ignored and must have permissions 0700 (files 0600): the dumps contain UE identifiers and must never be versioned.

```bash
mkdir -p -m 700 backups && umask 077
./scripts/kubectl.sh -n free5gc exec mongodb-0 -- mongodump --archive --gzip --db free5gc > backups/free5gc-$(date -u +%Y%m%dT%H%M%SZ).archive.gz
./scripts/kubectl.sh -n nwdaf exec oai-nwdaf-database-0 -- mongodump --archive --gzip > backups/nwdaf-$(date -u +%Y%m%dT%H%M%SZ).archive.gz
./scripts/kubectl.sh -n nwdaf-oai exec oai-nwdaf-database-0 -- mongodump --archive --gzip > backups/nwdaf-oai-$(date -u +%Y%m%dT%H%M%SZ).archive.gz
```

Restore: `./scripts/kubectl.sh -n <ns> exec -i <pod> -- mongorestore --archive --gzip --drop < <file>`. A restore of an NWDAF dump also brings back the data that the housekeeping has since removed.

The incident history of `analytics-service`, the automatic analyses of `llm-agent` and the steering controller use SQLite files on their PVCs; the images contain no `sqlite3` client. A consistent copy requires the SQLite backup API (for example `sqlite3.Connection.backup` in Python) or, with the service stopped, a copy of the database file together with its `-wal` and `-shm` files.

The configuration (Helm values, rendered manifests) is reproducible from the repository.

## Render scripts

Each script of `render/` writes one manifest into `manifests/`; `start.sh` runs them all. They can be run alone to inspect or apply one component:

| Script | Manifest | Content |
|---|---|---|
| `render-core-steering.py` | `core-steering.json` | steering UPFs, `lab-dn`, `free5gc-nef` |
| `render-ran.py`, `render-ran-oai.py` | `ran.json`, `ran-oai.json` | UERANSIM gNB and UEs of both cores |
| `render-nwdaf.py`, `render-nwdaf-oai.py` (with `nwdaf_render_lib.py`) | `nwdaf.json`, `nwdaf-oai.json` | the two NWDAF pipelines |
| `render-nwdaf-housekeeping.py` | `nwdaf-housekeeping.json` | MongoDB housekeeping CronJobs |
| `render-tracing.py` | `tracing-backend.json` | Tempo and `alloy-traces` |
| `render-oai-metrics.py` | `oai-metrics.json` | derived OAI metrics and UPF traffic rules |
| `render-analytics-service.py <image>` | `analytics-service.json` | `analytics-service` |
| `render-mcp-server.py <image>` | `mcp-server.json` | `mcp-server` |
| `render-agent-response-policy.py` | `llm-agent-response-policy.json` | response policy of the agent |
| `render-llm-agent.py <image>` | `llm-agent.json` | `llm-agent` (needs the `LLM_*` variables) |
| `render-steering-controller.py <image>` | `steering-controller.json` | `steering-controller` |

To roll back one component, render it with an earlier image tag that is still in the local registry and apply the manifest with `./scripts/kubectl.sh apply -f manifests/<file>`. For the NWDAF pipelines apply only the changed Deployment ([nwdaf/README.md](../nwdaf/README.md#rollback)).

## Images

The images of the platform are published on the GitHub Container Registry (`ghcr.io/d-avancini/5g-intelligent-monitoring/<name>:<tag>`) and pulled by k3s when missing. The scripts of `build/` are needed only to change an image: they fetch the upstream sources at pinned commits, apply the patches of this repository and push the result to the local registry `localhost:5000`; `build/push-images.sh` publishes it on GHCR (owner set by `GHCR_OWNER`), after which the image reference in the repository can be updated. The order, the tags and the indicative build times are in [README.md](../README.md#building-the-images).

| Script | Image |
|---|---|
| `build-free5gc-local-images.sh <amf\|smf\|upf> <tag\|--verify>` | free5GC base images with the local changes ([core/free5gc/README.md](../core/free5gc/README.md#local-base-images)) |
| `build-tracing-images.sh [nf…]` | instrumented free5GC NFs |
| `build-steering-nfs.sh <nef\|pcf\|smf> <tag>`, `build-steering-upf.sh <tag>` | free5GC NFs with the steering patches ([steering/README.md](../steering/README.md#core-images-and-patches)) |
| `build-oai-tracing-images.sh [--prepare-only] [nf…]` | instrumented OAI NFs ([core/oai/README.md](../core/oai/README.md#distributed-tracing)) |
| `build-nwdaf-components.sh`, `build-oai-upf-usage.sh`, `../nwdaf/oai-nwdaf/build.sh` | NWDAF adapter and exporter, OAI UPF usage sidecar, OAI-NWDAF ([nwdaf/README.md](../nwdaf/README.md)) |
| `build-analytics-service.sh`, `build-mcp-server.sh`, `build-llm-agent.sh`, `build-core-agnostic-consumer.sh` | analysis services ([services/README.md](../services/README.md#build-and-rollout)) |
| `build-steering-controller.sh`, `build-steering-lab.sh` | steering controller and test data network |
| `push-images.sh` | copies a list of images to another registry (for a future distribution of prebuilt images) |

Common behaviour (`build/common.sh`): tags `latest` are refused; with `PUSH=1` (default) a tag already in the registry is refused, the image is pushed and its digest appended to `build/images-digests.txt` (git-ignored); `PUSH=0` builds without pushing. The registry container `lab-registry` (`registry:2`, `127.0.0.1:5000`) is started, or created on first use. Builds that compile Go or C++ code run inside containers, so the host needs only Docker, git and network access.

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `start.sh` stops with "run setup/fetch-charts.sh" | the core charts are missing | `./setup/fetch-charts.sh` |
| `start.sh` stops asking for `LLM_PROVIDER` and `LLM_MODEL` | the free5GC group is being installed and the agent needs its model | set the `LLM_*` variables ([README.md](../README.md#model-provider)) |
| Pods in `ErrImagePull` or `ImagePullBackOff` for `ghcr.io/…` | no network access to `ghcr.io`, or the image reference does not exist on GHCR | check the access to `ghcr.io` and the image name ([Images](#images)) |
| NRF pod in `Init:0/1` (`wait-mongo`) after a resume | MongoDB not ready yet | the resume restores `mongodb` first; wait, or check the `mongodb-0` pod |
| gNB and UEs do not re-establish sessions after a restart of AMF, SMF or UPF | NGAP association and PFCP sessions are lost | restart the gNB, then the UEs ([gNB and UEs](#gnb-and-ues)) |
| `ue001-oai` `PS-ACTIVE` but ping at 100% loss | the UE was restarted without deregistration | the [OAI UE](#oai-ue) procedure |
| `stop.sh` prints "already paused" for a group | an earlier `stop.sh` paused it (its state file is in `.state/`) | nothing to do: `start.sh` resumes it |
| Prometheus counts look doubled right after a start | series of terminated pods until staleness | wait 5 minutes |

Failures of the host and the cluster are in [setup/README.md](../setup/README.md#troubleshooting); of each component in the README of its folder.
