#!/usr/bin/env bash
# Gives k3s a dedicated resolver file (/etc/rancher/k3s/resolv.conf) with the host's non-loopback upstream DNS servers
# and no LAN search domain, then restarts k3s and the kube-system Deployments (setup/README.md). Stops without changes
# when a different resolver setting already exists.
#   sudo ./setup/fix-k3s-dns.sh
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run with sudo'; exit 1; }
python3 - <<'PY'
from pathlib import Path
import ipaddress,time
source=Path('/run/systemd/resolve/resolv.conf').read_text()
servers=[]
for line in source.splitlines():
    words=line.split()
    if len(words)==2 and words[0]=='nameserver':
        address=ipaddress.ip_address(words[1])
        if not address.is_loopback and words[1] not in servers: servers.append(words[1])
if not servers: raise SystemExit('STOP: no non-loopback upstream DNS server')
p=Path('/etc/rancher/k3s/config.yaml'); text=p.read_text()
setting='resolv-conf: /etc/rancher/k3s/resolv.conf'
existing=[l for l in text.splitlines() if l.startswith('resolv-conf:')]
if existing and existing != [setting]: raise SystemExit('STOP: a different resolv-conf setting already exists')
resolver=Path('/etc/rancher/k3s/resolv.conf')
content=''.join('nameserver '+s+'\n' for s in servers)
if resolver.exists() and resolver.read_text()!=content: raise SystemExit('STOP: a different resolver file already exists')
resolver.write_text(content);resolver.chmod(0o644)
if not existing:
    backup=p.with_name('config.yaml.backup-dns-'+str(int(time.time())))
    backup.touch(mode=0o600);backup.write_text(text)
    p.write_text(text.rstrip()+'\n'+setting+'\n')
PY
systemctl restart k3s
for ((i=0;i<30;i++)); do
  if k3s kubectl get nodes >/dev/null 2>&1; then break; fi
  sleep 2
done
k3s kubectl wait --for=condition=Ready node --all --timeout=120s
# Recreate only system deployment pods so they inherit the corrected resolver.
for deployment in coredns local-path-provisioner metrics-server; do
  k3s kubectl rollout restart deployment/"$deployment" -n kube-system
  k3s kubectl rollout status deployment/"$deployment" -n kube-system --timeout=180s
done
printf 'Cluster resolver updated; new pods with dnsPolicy ClusterFirst use it.\n'
