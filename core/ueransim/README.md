# UERANSIM configuration

This folder holds the configuration of the simulated RAN of both cores: one gNB and the UEs, simulated by UERANSIM. The files are read by the RAN render scripts and stored in the cluster as Secrets; they are not changed at deployment time except for the address substitutions described below.

## Contents

| File | Used by | Content |
|---|---|---|
| `free5gc/gnbcfg.yaml` | `ran/gnb` | PLMN 208/93, TAC 1, NCI `0x000000010`, the two slices SST 1 / SD `010203` and SST 1 / SD `112233` |
| `free5gc/ue001.yaml`, `ue002.yaml`, `ue003.yaml` | `ran/ue001` … `ran/ue003` | SUPI `imsi-20893000000000N`, two PDU sessions (DNN `internet`, one per slice) |
| `oai/gnbcfg.yaml` | `ran-oai/gnb-oai` | PLMN 208/93, TAC 1, SST 1 / SD `0x010203`, NCI distinct from the free5GC gNB |
| `oai/ue001.yaml` | `ran-oai/ue001-oai` | SUPI `imsi-208930000000001`, one PDU session (DNN `internet`, SD `010203`) |

The UE files contain the public test subscription keys and OPc values of the upstream examples (those of free5GC and UERANSIM in `free5gc/`, the one of the OAI CN5G tutorials in `oai/`). They are not secrets: they authenticate simulated UEs against the subscribers that the platform provisions in its own cores (`core/free5gc/provision-ues.py` for free5GC, the SQL file patched by `core/oai/chart.patch` for OAI).

## Rendering

| Render script | Manifest | Namespace |
|---|---|---|
| `scripts/render/render-ran.py` | `manifests/ran.json` | `ran` |
| `scripts/render/render-ran-oai.py` | `manifests/ran-oai.json` | `ran-oai` |

Each script creates, for every file, a Secret `<name>-config`, a Deployment with strategy `Recreate` and one replica, and a headless Service for the gNB (`gnb` or `gnb-oai`, UDP 4997 for the radio link simulation). At start the container replaces `POD_IP_ADDR` with the pod address. For free5GC the render replaces the host names of the upstream example files: the gNB binds to its pod address and reaches the AMF at `free5gc-free5gc-amf-amf-n2.free5gc.svc.cluster.local`, and the UEs find the gNB at `gnb.ran.svc.cluster.local`. The UE containers create `/dev/net/tun` and run with `NET_ADMIN`; each free5GC UE pod also runs the RTT probe sidecar of the traffic steering ([steering/README.md](../../steering/README.md#measurements-and-criterion)).

`scripts/start.sh` renders and applies both manifests. To add a UE, add `ueNNN.yaml` with a new SUPI, provision the subscriber, and add the name to the list in the render script.

## Image

Both RANs use the same image, pinned by digest:

```
free5gc/ueransim@sha256:9590ceca5410934093028dbae23bee6f21a34d1e0e729f2d6903f020747605df
```

It is the build that the free5GC project published on Docker Hub as `free5gc/ueransim:latest`; it contains UERANSIM `v3.3.0` (`nr-gnb --version`) in `/ueransim`. The digest pins the content: a later push of `latest` does not change what the platform runs. The image is pulled from Docker Hub on first use (`imagePullPolicy: IfNotPresent`).

## Source and license

UERANSIM is developed at <https://github.com/aligungr/UERANSIM> and released under the GNU General Public License v3.0. The binaries in the image correspond to the tag `v3.3.0` of that repository, where the complete corresponding source code is available. This repository contains no UERANSIM code: only the configuration files above and the reference to the upstream image.

## Operation

- free5GC: after a restart of the AMF, SMF or UPFs, restart the gNB, then the UEs ([scripts/README.md](../../scripts/README.md#gnb-and-ues)).
- OAI: the UE is always deregistered before a restart ([scripts/README.md](../../scripts/README.md#oai-ue)).
- `nr-cli` inside the UE pods shows the registration state and the PDU sessions; `uesimtun0` and `uesimtun1` are the interfaces of the PDU sessions.
