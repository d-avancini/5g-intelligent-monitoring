#!/usr/bin/env bash
# Raises fs.inotify.max_user_instances to 1024 (setup/README.md).
#   sudo ./setup/fix-inotify-limits.sh
# Root cause: fs.inotify.max_user_instances is
# the Linux stock default of 128, shared host-wide across every container on this
# single-node cluster. A simultaneous restart of the free5GC/RAN stack (each NF
# binary opens its own inotify watcher for config hot-reload, plus kubelet/Alloy
# watchers) briefly exceeds 128 concurrent instances, so some NF processes log
# "failed to create fsnotify watcher: too many open files" during that burst. In
# steady state usage stays well under the limit (observed ~44/128); the fix is a
# one-time capacity increase, not a per-component misconfiguration -- no NF or
# controller code creates or leaks watchers.
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run with sudo'; exit 1; }
FILE=/etc/sysctl.d/99-k8s-inotify.conf
DESIRED='fs.inotify.max_user_instances = 1024'
if [[ -f "$FILE" ]] && [[ "$(cat "$FILE")" != "$DESIRED" ]]; then
  echo "STOP: $FILE already exists with a different content"; cat "$FILE"; exit 1
fi
echo "$DESIRED" > "$FILE"
sysctl -p "$FILE"
printf 'fs.inotify.max_user_instances set to 1024; effective immediately, no pod or node restart needed.\n'
