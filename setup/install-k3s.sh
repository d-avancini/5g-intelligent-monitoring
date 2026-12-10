#!/usr/bin/env bash
# Installs k3s v1.36.4+k3s1 (single node) with setup/k3s-config.yaml and the pinned installer setup/k3s-installer.sh
# (setup/README.md). Run with sudo from the normal user account: the kubeconfig is copied to .kube/config of the
# repository, owned by that user. Stops without changes when an existing k3s installation or configuration differs,
# when the cluster CIDRs overlap a host route or when port 6443 is in use. Install log and before/after snapshots of
# Docker, firewall and routes: .state/install-k3s/<UTC timestamp>/ (git-ignored).
#   sudo ./setup/install-k3s.sh
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ $EUID == 0 && -n ${SUDO_UID:-} && $SUDO_UID != 0 ]] || { echo 'Run with sudo from the normal user account.' >&2; exit 1; }
VERSION='v1.36.4+k3s1'
EXPECTED='46177d4c99440b4c0311b67233823a8e8a2fc09693f6c89af1a7161e152fbfad'
[[ $(sha256sum "$ROOT/setup/k3s-installer.sh" | cut -d' ' -f1) == "$EXPECTED" ]] || { echo 'Installer checksum mismatch'; exit 1; }
OUT="$ROOT/.state/install-k3s/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
chmod 700 "$OUT"
# shellcheck disable=SC2153  # SUDO_GID is set by sudo
trap 'chown -R "$SUDO_UID:$SUDO_GID" "$ROOT/.state"' EXIT
exec > >(tee "$OUT/install.log") 2>&1
docker ps -a > "$OUT/docker-before.txt"
iptables-save > "$OUT/firewall-before.txt"
ip route > "$OUT/routes-before.txt"
if [[ -e /etc/rancher/k3s/config.yaml ]]; then
  cmp -s "$ROOT/setup/k3s-config.yaml" /etc/rancher/k3s/config.yaml || { echo 'STOP: existing k3s configuration differs'; exit 1; }
else
  if command -v k3s >/dev/null || [[ -e /var/lib/rancher/k3s/server ]]; then
    echo 'STOP: existing installation requires inspection'; exit 1
  fi
  python3 - <<'PY'
import ipaddress,json,subprocess
nets=[ipaddress.ip_network(n) for n in ('10.240.0.0/16','10.241.0.0/16')]
for route in json.loads(subprocess.check_output(['ip','-j','route','show','table','all'])):
    dst=route.get('dst','default')
    if dst=='default': continue
    actual=ipaddress.ip_network(dst,strict=False)
    if any(actual.overlaps(n) for n in nets): raise SystemExit('STOP: CIDR overlaps '+dst)
PY
  if [[ -n $(ss -H -lnt 'sport = :6443') ]]; then echo 'STOP: port 6443 occupied'; exit 1; fi
  install -d -m 755 /etc/rancher/k3s
  install -m 600 "$ROOT/setup/k3s-config.yaml" /etc/rancher/k3s/config.yaml
fi
if command -v k3s >/dev/null; then
  [[ $(k3s --version | head -1) == "k3s version $VERSION "* ]] || { echo 'STOP: k3s version differs'; exit 1; }
  systemctl start k3s
else
  INSTALL_K3S_VERSION="$VERSION" INSTALL_K3S_EXEC=server sh "$ROOT/setup/k3s-installer.sh"
fi
for ((attempt=0;attempt<60;attempt++)); do
  if k3s kubectl get nodes >/dev/null 2>&1; then break; fi
  sleep 3
done
install -d -o "$SUDO_UID" -g "$SUDO_GID" -m 700 "$ROOT/.kube"
install -o "$SUDO_UID" -g "$SUDO_GID" -m 600 /etc/rancher/k3s/k3s.yaml "$ROOT/.kube/config"
k3s kubectl wait --for=condition=Ready node --all --timeout=180s
k3s kubectl get nodes -o wide > "$OUT/nodes.txt"
k3s kubectl get pods -A -o wide > "$OUT/pods.txt"
k3s kubectl get storageclass > "$OUT/storage.txt"
iptables-save > "$OUT/firewall-after.txt"
ip route > "$OUT/routes-after.txt"
docker ps -a > "$OUT/docker-after.txt"
printf 'Node Ready. Next: setup/fix-k3s-dns.sh if external names do not resolve in pods (setup/README.md). Log: %s\n' "$OUT"
