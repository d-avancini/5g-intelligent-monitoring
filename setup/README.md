# Host and cluster setup

This folder prepares a single x86_64 Linux host to run the platform: the single-node k3s cluster, the `gtp5g` kernel module used by the free5GC UPFs, two host fixes, and the upstream Helm charts of the two 5G cores. Every script here is run once, before the first `scripts/start.sh`. The scripts that need root say so in their header and are run with `sudo` from the normal user account.

## Contents

| File | Purpose |
|---|---|
| `install-k3s.sh` | installs k3s `v1.36.4+k3s1` with `k3s-config.yaml` and the pinned installer `k3s-installer.sh`; copies the kubeconfig to `.kube/config` of the repository |
| `k3s-config.yaml` | k3s configuration, copied to `/etc/rancher/k3s/config.yaml` |
| `k3s-installer.sh` | the upstream k3s installer script, pinned and checksummed by `install-k3s.sh` |
| `fix-k3s-dns.sh` | gives k3s a dedicated resolver file, so that pods do not inherit the LAN search domain of the host |
| `fix-inotify-limits.sh` | raises `fs.inotify.max_user_instances` to 1024 |
| `build-gtp5g.sh` | builds the `gtp5g` kernel module for the running kernel (it never installs or loads it) |
| `gtp5g/` | compatibility patches for gtp5g 0.9.5 on recent kernels |
| `fetch-charts.sh` | fetches the free5GC and OAI Helm charts into `charts/` (git-ignored) and applies `core/oai/chart.patch` |

## Order of execution

```bash
sudo ./setup/install-k3s.sh          # k3s, kubeconfig in .kube/config
sudo ./setup/fix-k3s-dns.sh          # only if pods cannot resolve names (see Troubleshooting)
sudo ./setup/fix-inotify-limits.sh   # fs.inotify.max_user_instances = 1024
./setup/build-gtp5g.sh               # then run, as root, the install command it prints
./setup/fetch-charts.sh              # Helm charts of the two cores into charts/
```

Every command on the cluster then goes through `scripts/kubectl.sh`, which sets `KUBECONFIG` to `.kube/config` of the repository. The kubeconfig is git-ignored and must never be shared.

## Cluster

| Item | Value |
|---|---|
| Distribution | k3s `v1.36.4+k3s1`, one node; reference host 8 CPU, 32 GB RAM |
| Runtime, CNI, DNS | containerd, flannel (vxlan), CoreDNS, local-path-provisioner, metrics-server |
| Networks | pods `10.240.0.0/16`, Services `10.241.0.0/16`, cluster DNS `10.241.0.10` |
| Disabled components | Traefik and ServiceLB: Services are ClusterIP or NodePort, there is no Ingress |
| Storage | StorageClass `local-path` |
| Helm | Helm 3 from the `PATH` (or `HELM=<path>`); the observability charts are stored in `observability/charts/`, the core charts are fetched by `fetch-charts.sh` |

`k3s-config.yaml` sets:

- the pod, Service and DNS addresses above;
- `bind-address: 0.0.0.0`, so that the `kubernetes` Service points to the node address and system pods reach the API server;
- `write-kubeconfig-mode: "0600"`;
- the node label `5g-upf=true`, used as `nodeSelector` by the free5GC UPFs;
- the kubelet arguments `fail-swap-on=false` and `allowed-unsafe-sysctls=net.ipv4.ip_forward` (the free5GC UPF container sets this sysctl; without the allowance the kubelet rejects the pod with `SysctlForbidden`).

`install-k3s.sh` stops without changes when an existing k3s installation or configuration differs, when the cluster address ranges overlap a host route, or when port 6443 is already in use. It never uninstalls anything. Its log and the before/after snapshots of Docker, firewall and routes are written to `.state/install-k3s/<UTC timestamp>/` (git-ignored).

## Host prerequisites

- The kernel module `gtp5g` 0.9.5, built for the running kernel (its `vermagic` must equal `uname -r`). Every free5GC UPF creates gtp5g devices; without the module the UPFs fail at start-up (see [gtp5g kernel module](#gtp5g-kernel-module)).
- The kubelet allows the sysctl `net.ipv4.ip_forward` (set by `k3s-config.yaml`).
- The node carries the label `5g-upf=true` (set by `k3s-config.yaml`).
- `fs.inotify.max_user_instances` is at least 1024 (set by `fix-inotify-limits.sh`). The default of 128 is shared by every container of the node and is exhausted when many network functions and the Alloy log tailers start at the same time.
- Docker, used by the smoke test and the deterministic consumer, and by the build scripts with their local registry `lab-registry` (`localhost:5000`), needed only to rebuild the images. The cluster pulls the platform images from GHCR.
- Free disk space: keep the root disk below 80%. Above 85% the kubelet deletes the container images that are not in use, and a network function that is stopped at that moment cannot start again until its image is pulled again.

## gtp5g kernel module

The free5GC UPFs use the host kernel module `gtp5g` 0.9.5 from <https://github.com/free5gc/gtp5g> (tag `v0.9.5`, commit `973d001b25832c5a8e8d34f6381eb0c705fb523d`). Recent kernels need two compatibility patches, stored in `gtp5g/` and applied in this order:

| Patch | Changes |
|---|---|
| `gtp5g/gtp5g-v0.9.5-kernel-7.0-compat.patch` | the Makefile uses `ccflags-y` instead of `EXTRA_CFLAGS`, which kbuild no longer reads; `NETIF_F_LLTX` is defined as 0 where the kernel removed it; source adaptations selected by `LINUX_VERSION_CODE` for kernels ≥ 6.15 (`newlink` with `rtnl_newlink_params`), ≥ 6.17 (extra argument of the UDP tunnel transmit functions), ≥ 6.18 (`flowi4_dscp` and `flowi4_scope`) and ≥ 7.0 (`sockaddr_unsized` in `connect`) |
| `gtp5g/gtp5g-v0.9.5-kernel-7.0.0-42-compat.patch` | `setup_udp_tunnel_sock()` takes a `struct sock *` in kernels that include the corresponding upstream change (Ubuntu 7.0.0-42 and later). Because `LINUX_VERSION_CODE` is 7.0.0 for every 7.0 kernel, the Makefile detects the signature in `include/net/udp_tunnel.h` of the kernel headers and defines `GTP5G_UDP_TUNNEL_SOCK_TAKES_SK`; `src/gtpu/encap.c` then passes `sock->sk`. Kernels with the old signature are not affected |

With both patches the module builds for the Ubuntu kernels 7.0.0-30, 7.0.0-31 and 7.0.0-42. The patches are specific to gtp5g 0.9.5 and must be checked again for another gtp5g version or kernel series.

The module must be rebuilt after every kernel update. The symptom of a missing or mismatched module is that every free5GC UPF enters `CrashLoopBackOff` with `UPF Cli Run Error: open Gtp5g: open link: create: operation not supported`.

1. Build as the normal user: `./setup/build-gtp5g.sh [kernel release]` (default: the running kernel). The script clones the tag, verifies the commit, applies the patches, builds in `build/gtp5g/<kernel>/gtp5g-v0.9.5` (git-ignored), prints `vermagic` and `srcversion` and compares them with the loaded module. It never installs or loads anything. It needs the kernel headers of the target kernel, `make` and a C compiler.
2. Install as root with the command printed by the script, `sudo make -C build/gtp5g/<kernel>/gtp5g-v0.9.5 install`. It copies the module to `/lib/modules/<kernel>/kernel/drivers/net`, runs `depmod` and `modprobe`, and writes `/etc/modules-load.d/gtp5g.conf`. A module that is already loaded is replaced only after the UPFs are stopped and the module is reloaded.
3. Check that `modinfo -F vermagic gtp5g` matches `uname -r`, then restart the user plane in order (see [Troubleshooting](#troubleshooting)).

Equivalent manual application:

```bash
git clone --depth 1 --branch v0.9.5 https://github.com/free5gc/gtp5g.git && cd gtp5g
patch -p1 < <repository>/setup/gtp5g/gtp5g-v0.9.5-kernel-7.0-compat.patch
patch -p1 < <repository>/setup/gtp5g/gtp5g-v0.9.5-kernel-7.0.0-42-compat.patch
make            # then, as root: sudo make install
```

## Helm charts of the cores

`fetch-charts.sh` clones the two upstream chart repositories into `charts/` (git-ignored). `scripts/start.sh` stops with a message when they are missing.

| Tree | Origin | Local changes |
|---|---|---|
| `charts/free5gc-helm` | <https://github.com/free5gc/free5gc-helm>, commit `6f67ec11512e8c6b4eb6b3237f46e71fec5bdda2` | none; the deployment differences are in `core/free5gc/values.yaml` and in the post-renderer `core/free5gc/postrender.py` |
| `charts/oai-cn5g-fed` | <https://github.com/OPENAIRINTERFACE/oai-cn5g-fed>, tag `v2.2.1` (commit `3beb7e3582ada946f230bf4271673733eb1c4818`) | `core/oai/chart.patch`: `ci-scripts/charts/oai-5g-basic/config.yaml` (PLMN, DNN and SD of the platform, `enable_usage_reporting: yes`) and `ci-scripts/charts/mysql/initialization/oai_db-basic.sql` (three subscribers); then `helm dependency update` of `oai-5g-basic`, which packages its local subcharts |

A tree that is already at the expected commit and carries only the expected changes is kept; any other tree is fetched again. The script needs `git`, Helm 3 and network access to GitHub.

## Docker on the host

The platform runs on Kubernetes. Docker is used for two things:

| Use | Detail |
|---|---|
| Container `lab-registry` (`registry:2`, bound to `127.0.0.1:5000`, volume `lab-registry-data`) | local registry of the images built by `scripts/build/` (`localhost:5000/…`), used only when rebuilding images; the platform pulls its images from GHCR. `scripts/start.sh` runs `docker start lab-registry` if it exists; the build scripts create the container when it does not exist |
| Image builds | every script in `scripts/build/` and `nwdaf/oai-nwdaf/build.sh`; builds that compile Go or C++ code run inside containers, so the host needs only Docker |

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| All free5GC UPFs (`free5gc-free5gc-upf-upf`, `upf-iupf`, `upf-edge1`, `upf-edge2`) in `CrashLoopBackOff` with `UPF Cli Run Error: open Gtp5g: open link: create: operation not supported`; the free5GC SMF restarted repeatedly by its liveness probe; `lab-dn` not ready; free5GC user plane and traffic steering down | the host booted a kernel for which no `gtp5g` module is installed (the module is built per kernel release) | 1) rebuild and install the module ([gtp5g kernel module](#gtp5g-kernel-module)) and check that `modinfo -F vermagic gtp5g` matches `uname -r`. 2) Restart in order: the UPFs one at a time (`rollout restart` of `free5gc-free5gc-upf-upf`, `upf-iupf`, `upf-edge1`, `upf-edge2` in the namespace `free5gc`, waiting for `Forwarder started` and `UPF started` in the logs), then the SMF (PFCP associations accepted for the four UPF addresses), then the gNB and the UEs ([scripts/README.md](../scripts/README.md#gnb-and-ues)). 3) Run `scripts/smoke-test.sh` |
| A network function does not restart, pod in `ErrImageNeverPull` or `ImagePullBackOff`; node events `FreeDiskSpaceFailed` | the root disk is above the image garbage collection threshold (85%): the kubelet deleted the images of the k3s containerd that were not in use | 1) free space below 80% without touching images and data, for example `docker builder prune -a -f` (Docker build cache, regenerable); 2) for a `ghcr.io/…` image, delete the failing pod: the image is pulled again from GHCR; for an image that exists only in Docker, import it again as root with `docker save <image> \| sudo k3s ctr -n k8s.io images import -`; 3) check `df -h /` before long test runs |
| System pods (CoreDNS, local-path provisioner, metrics-server) with `connection refused` towards `10.241.0.1:443` | the API server listens on loopback only | `bind-address: 0.0.0.0` in `/etc/rancher/k3s/config.yaml` (as in `k3s-config.yaml`), then `sudo systemctl restart k3s` |
| Names without a trailing dot do not resolve in pods (BusyBox, Python) | pods inherited the LAN search domain of the host resolver | `sudo ./setup/fix-k3s-dns.sh`; run it again when the host network changes |
| free5GC UPF rejected with `SysctlForbidden net.ipv4.ip_forward` | the kubelet does not allow the pod sysctl | add `allowed-unsafe-sysctls=net.ipv4.ip_forward` to `kubelet-arg` (as in `k3s-config.yaml`) and restart k3s. The kubelet rejects such pods without deleting them: the ReplicaSet keeps creating new ones and they remain `Failed`. Delete only the `Failed` pods, by name |
| `fs.inotify` errors, or `failed to create fsnotify watcher: too many open files` lines in Loki | the inotify instances of the node (`max_user_instances` 128 by default) are exhausted during mass restarts | `sudo ./setup/fix-inotify-limits.sh` (raises the limit to 1024 with immediate effect) |
| After `scripts/start.sh` the Prometheus counts (UEs, PDU sessions) look doubled | terminated pods remain `Terminating` and their series stay until staleness (5 minutes) | wait for staleness; check per UE with `nr-cli` ([scripts/README.md](../scripts/README.md#gnb-and-ues)) |
| A steering UPF terminates at start with a nil pointer after `ENOMEM` on the gtp5g device | the gtp5g module requests 8 contiguous blocks of 1 MiB and the host memory is fragmented | create the UPFs one at a time (`scripts/start.sh` and the resume do so) |
