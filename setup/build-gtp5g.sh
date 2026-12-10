#!/usr/bin/env bash
# Builds the gtp5g kernel module of the free5GC UPFs (setup/README.md, "gtp5g kernel module") from upstream
# https://github.com/free5gc/gtp5g tag v0.9.5 (973d001b) + the compatibility patches of this repository, in this order:
#   setup/gtp5g/gtp5g-v0.9.5-kernel-7.0-compat.patch         kbuild ccflags-y; kernel >= 6.15 newlink, >= 6.17 UDP tunnel
#                                                              xmit, >= 6.18 flowi4 dscp/scope, >= 7.0 sockaddr_unsized;
#                                                              NETIF_F_LLTX defined to 0 where the kernel dropped it
#   setup/gtp5g/gtp5g-v0.9.5-kernel-7.0.0-42-compat.patch    setup_udp_tunnel_sock() taking the struct sock (Ubuntu
#                                                              7.0.0-42 backport, detected from the kernel headers)
# Runs as the normal user and never installs or loads anything: it prints the root command for that.
#   setup/build-gtp5g.sh [kernel release]          default: the running kernel (uname -r)
# Tree: build/gtp5g/<kernel release>/gtp5g-v0.9.5 (git-ignored, recreated at every run). Needs network access to GitHub.
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
KVER=${1:-$(uname -r)}
KDIR=/lib/modules/$KVER/build
TAG=v0.9.5
COMMIT=973d001b25832c5a8e8d34f6381eb0c705fb523d
PATCHES=(gtp5g-v0.9.5-kernel-7.0-compat.patch gtp5g-v0.9.5-kernel-7.0.0-42-compat.patch)
[[ $KVER =~ ^[A-Za-z0-9._+-]+$ ]] || { echo "invalid kernel release: $KVER" >&2; exit 1; }
[[ -d $KDIR ]] || { echo "missing kernel headers $KDIR (package linux-headers-$KVER)" >&2; exit 1; }
[[ $EUID != 0 ]] || { echo 'run as the normal user: only the install needs root' >&2; exit 1; }

W="$ROOT/build/gtp5g/$KVER"
T="$W/gtp5g-$TAG"
rm -rf "$W"
mkdir -p "$W"
git -c advice.detachedHead=false clone -q --depth 1 --branch "$TAG" https://github.com/free5gc/gtp5g.git "$T"
[[ $(git -C "$T" rev-parse HEAD) == "$COMMIT" ]] || { echo "tag $TAG is not commit $COMMIT" >&2; exit 1; }
for P in "${PATCHES[@]}"; do
  patch -s -p1 -d "$T" --no-backup-if-mismatch < "$ROOT/setup/gtp5g/$P"
done
if ! make -C "$T" KVER="$KVER" KDIR="$KDIR" -j"$(nproc)" > "$W/build.log" 2>&1; then
  tail -30 "$W/build.log" >&2; exit 1
fi

KO="$T/gtp5g.ko"
SV=$(modinfo -F srcversion "$KO")
echo "built      $KO"
echo "vermagic   $(modinfo -F vermagic "$KO")"
echo "srcversion $SV"
if [[ -r /sys/module/gtp5g/srcversion ]]; then
  L=$(cat /sys/module/gtp5g/srcversion)
  if [[ $L == "$SV" ]]; then echo "loaded gtp5g: same sources (srcversion $L)"; else echo "loaded gtp5g: DIFFERENT sources (srcversion $L)"; fi
fi
if [[ $KVER == "$(uname -r)" ]]; then
  echo "install (root): sudo make -C $T install"
  echo "  a module that is already loaded is replaced only after the UPFs are stopped and gtp5g is reloaded"
  echo "  (setup/README.md, \"gtp5g kernel module\")"
else
  echo "install for $KVER (root): sudo cp $KO /lib/modules/$KVER/kernel/drivers/net/ && sudo depmod -a $KVER"
fi
