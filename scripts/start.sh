#!/usr/bin/env bash
# Starts or resumes the whole platform (scripts/README.md). Three groups, each resumed from its pause state when
# scripts/stop.sh left one in .state/, otherwise installed (or upgraded in place):
#   1. free5GC group (free5gc, ran, nwdaf, observability)  state .state/stopped-workloads.json
#   2. OAI group (oai5gc, ran-oai)                          state .state/oai5gc/stopped-workloads.json
#   3. OAI NWDAF (nwdaf-oai)                                state .state/nwdaf-oai/stopped-workloads.json
# When the free5GC group is installed, the components that complete the platform are applied after the groups:
# MongoDB housekeeping of both NWDAF pipelines, derived OAI metrics, MCP server, agent response policy, LLM agent,
# steering controller. Every manifest is first rendered into manifests/ (git-ignored).
#
# Restart rule of an install or in-place upgrade (scripts/README.md, "Start"): a run that creates or replaces no pod
# restarts nothing. When a run replaces a pod of a core (a Deployment or StatefulSet whose metadata.generation changes),
# that core is restarted in its documented order and its RAN recovered: free5GC NFs ausf..amf, then gNB and UEs;
# OAI oai5gc-mysql -> oai-nrf -> ... -> oai-amf, then oai-nwdaf-sbi, gnb-oai and the UE, deregistered first.
#
# Requirements: helm 3 on the PATH, python3 with PyYAML, the charts fetched by setup/fetch-charts.sh, the images in the
# local registry (scripts/build/), the Secrets of scripts/create-secrets.sh. The model of the agent is chosen with
# LLM_PROVIDER, LLM_MODEL, LLM_BASE_URL and the other LLM_* variables (README.md, services/README.md); they are
# required whenever the agent manifest is applied.
#
#   ./scripts/start.sh [--plan]
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
export KUBECONFIG="$ROOT/.kube/config"
K="$ROOT/scripts/kubectl.sh"
H=${HELM:-helm}
RENDER="$ROOT/scripts/render"
M="$ROOT/manifests"
STATE="$ROOT/.state"
# Images of the platform services (local registry, scripts/build/); override to deploy another build.
MCP_IMAGE=${MCP_IMAGE:-ghcr.io/d-avancini/5g-intelligent-monitoring/mcp-server:1.5.1}
LLM_AGENT_IMAGE=${LLM_AGENT_IMAGE:-ghcr.io/d-avancini/5g-intelligent-monitoring/llm-agent:1.9.7}
STEERING_CONTROLLER_IMAGE=${STEERING_CONTROLLER_IMAGE:-ghcr.io/d-avancini/5g-intelligent-monitoring/steering-controller:2.0.9}
ANALYTICS_IMAGE=${ANALYTICS_IMAGE:-ghcr.io/d-avancini/5g-intelligent-monitoring/analytics-service:2.10.3}
FREE5GC_CHART="$ROOT/charts/free5gc-helm/charts/free5gc"
OAI_CHART="$ROOT/charts/oai-cn5g-fed/ci-scripts/charts/oai-5g-basic"
OAI_UE=ue001-oai
OAI_UE_SUPI=imsi-208930000000001

resume_free5gc=0; resume_oai=0; resume_nwdaf_oai=0
[[ -f "$STATE/stopped-workloads.json" ]] && resume_free5gc=1
[[ -f "$STATE/oai5gc/stopped-workloads.json" ]] && resume_oai=1
[[ -f "$STATE/nwdaf-oai/stopped-workloads.json" ]] && resume_nwdaf_oai=1

if [[ ${1:-} == --plan ]]; then
  if [[ $resume_free5gc == 1 ]]; then echo 'free5GC group: resume from .state/stopped-workloads.json'
  else echo 'free5GC group: namespaces, MongoDB, Helm free5gc (+ OpenTelemetry overlay), steering UPFs/NEF/DN, ordered NF restart if a core pod was created or replaced, UE provisioning, RAN (restarted with the NFs), NWDAF, monitoring/loki/alloy, ServiceMonitors, Tempo/alloy-traces, analytics-service'; fi
  if [[ $resume_oai == 1 ]]; then echo 'OAI group: resume from .state/oai5gc/stopped-workloads.json'
  else echo 'OAI group: namespaces, Helm oai5gc (+ OpenTelemetry overlay); if a core pod was replaced, ordered restart of the whole core and recovery of oai-nwdaf-sbi, gNB and UE; RAN (ran-oai), with a controlled UE re-registration if the core or the RAN changed'; fi
  if [[ $resume_nwdaf_oai == 1 ]]; then echo 'nwdaf-oai: resume from .state/nwdaf-oai/stopped-workloads.json'
  else echo 'nwdaf-oai: namespace, OAI NWDAF pipeline'; fi
  [[ $resume_free5gc == 1 ]] || echo 'components: NWDAF housekeeping, OAI metrics, mcp-server, agent response policy, llm-agent, steering-controller'
  exit 0
fi

gen() {  # gen <namespace> <deployment>: metadata.generation, or "none" if the Deployment does not exist
  "$K" -n "$1" get deployment "$2" -o jsonpath='{.metadata.generation}' 2>/dev/null || echo none
}
ready() {  # ready <namespace> <deployment>: number of ready replicas (0 if absent)
  local n
  n=$("$K" -n "$1" get deployment "$2" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)
  echo "${n:-0}"
}
deregister_oai_ue() {  # documented procedure: `deregister normal` before any restart of the OAI UE (scripts/README.md)
  "$K" -n ran-oai exec "deploy/$OAI_UE" -- ./nr-cli "$OAI_UE_SUPI" -e 'deregister normal' >/dev/null 2>&1 || true
  local st
  for _ in $(seq 20); do
    st=$("$K" -n ran-oai exec "deploy/$OAI_UE" -- ./nr-cli "$OAI_UE_SUPI" -e status 2>/dev/null || true)
    if [[ $st == *RM-DEREGISTERED* ]]; then return 0; fi
    sleep 1
  done
  return 0  # a UE that is not registered has nothing to deregister
}
gens() {  # gens <namespace>: "Kind/name=generation" of every Deployment and StatefulSet, sorted
  "$K" -n "$1" get deployments,statefulsets \
    -o jsonpath='{range .items[*]}{.kind}/{.metadata.name}={.metadata.generation}{"\n"}{end}' 2>/dev/null | LC_ALL=C sort
}
same_deployments() {  # same_deployments <gens before> <gens after>: the Deployments whose generation did not change
  LC_ALL=C comm -12 <(printf '%s\n' "$1") <(printf '%s\n' "$2") | sed -n 's|^Deployment/\(.*\)=.*|\1|p'
}
ran_oai_part() {  # ran_oai_part <output> <name>...: the objects of manifests/ran-oai.json with these names
  python3 - "$M/ran-oai.json" "$@" <<'PY'
import json, sys
src, out, names = sys.argv[1], sys.argv[2], set(sys.argv[3:])
doc = json.load(open(src))
doc['items'] = [i for i in doc['items'] if i['metadata']['name'] in names]
json.dump(doc, open(out, 'w'), indent=2)
PY
}

install=$(( resume_free5gc == 0 || resume_oai == 0 || resume_nwdaf_oai == 0 ))
if [[ $install == 1 ]]; then
  command -v "$H" >/dev/null || { echo "helm not found on the PATH (set HELM=/path/to/helm)" >&2; exit 1; }
  [[ -d $FREE5GC_CHART && -d $OAI_CHART/charts ]] || { echo "charts missing: run setup/fetch-charts.sh" >&2; exit 1; }
fi
if [[ $resume_free5gc == 0 && ( -z ${LLM_PROVIDER:-} || -z ${LLM_MODEL:-} ) ]]; then
  echo 'LLM_PROVIDER and LLM_MODEL must be set: the agent manifest is rendered with them (README.md, "Model provider")' >&2
  exit 1
fi
for s in llm-agent-provider steering-chat-grant steering-controller-auth steering-probe-demand; do
  "$K" -n observability get secret "$s" -o name >/dev/null 2>&1 || echo "warning: Secret observability/$s is missing (scripts/create-secrets.sh)" >&2
done

# Render every manifest (manifests/ is git-ignored). The free5GC UE provisioning and the Helm releases render themselves.
python3 "$RENDER/render-core-steering.py" >/dev/null
python3 "$RENDER/render-ran.py" >/dev/null
python3 "$RENDER/render-ran-oai.py" >/dev/null
python3 "$RENDER/render-nwdaf.py" >/dev/null
python3 "$RENDER/render-nwdaf-oai.py" >/dev/null
python3 "$RENDER/render-nwdaf-housekeeping.py" >/dev/null
python3 "$RENDER/render-oai-metrics.py" >/dev/null
python3 "$RENDER/render-tracing.py" >/dev/null
python3 "$RENDER/render-analytics-service.py" "$ANALYTICS_IMAGE" >/dev/null
python3 "$RENDER/render-mcp-server.py" "$MCP_IMAGE" >/dev/null
python3 "$RENDER/render-agent-response-policy.py" >/dev/null
if [[ $resume_free5gc == 0 || -n ${LLM_PROVIDER:-} ]]; then python3 "$RENDER/render-llm-agent.py" "$LLM_AGENT_IMAGE" >/dev/null; fi
python3 "$RENDER/render-steering-controller.py" "$STEERING_CONTROLLER_IMAGE" >/dev/null
echo "manifests rendered in $M"

# Images are pulled from GHCR; the local registry is only used by the build scripts (scripts/build/), if present.
docker start lab-registry >/dev/null 2>&1 || true

# ---- 1. free5GC group -------------------------------------------------------------------------------------------
if [[ $resume_free5gc == 1 ]]; then
  python3 "$ROOT/scripts/lib/workloads.py" resume
else
  f0=$(gens free5gc)
  "$K" apply -f "$ROOT/scripts/namespaces.json"
  "$K" apply -f "$ROOT/core/free5gc/mongodb.yaml"
  "$K" rollout status statefulset/mongodb -n free5gc --timeout=180s
  # The OpenTelemetry-instrumented AMF/SMF/AUSF/UDM/UDR/PCF images come from the overlay core/free5gc/otel-images.yaml
  # (observability/README.md); without `-f core/free5gc/otel-images.yaml` the release uses the base images.
  "$H" upgrade --install free5gc "$FREE5GC_CHART" -n free5gc -f "$ROOT/core/free5gc/values.yaml" \
    -f "$ROOT/core/free5gc/otel-images.yaml" --post-renderer "$ROOT/core/free5gc/postrender.py" --hide-notes
  "$K" rollout status deployment/free5gc-free5gc-nrf-nrf -n free5gc --timeout=180s
  # Traffic-steering components of the core (steering/README.md): the steering UPFs one at a time (each gtp5g device
  # needs 8 contiguous 1 MiB allocations), then the DN test server and the NEF; the SMF restart below resolves the UPFs.
  for c in upf-iupf upf-edge1 upf-edge2; do
    "$K" apply -f "$M/core-steering.json" -l lab.component=$c
    "$K" rollout status deployment/$c -n free5gc --timeout=180s
  done
  "$K" apply -f "$M/core-steering.json"
  # Restart rule: when this run has created or replaced a pod of the core (the NRF among them), re-register the NFs
  # with the NRF in order before bringing up the RAN; a run that changes nothing restarts nothing.
  free5gc_changed=0
  if [[ $(gens free5gc) != "$f0" ]]; then
    free5gc_changed=1
    for nf in ausf udm udr nssf pcf chf smf amf; do
      "$K" rollout restart "deployment/free5gc-free5gc-$nf-$nf" -n free5gc
    done
  fi
  "$K" rollout status deployment -n free5gc --timeout=180s
  # Use the in-cluster WebUI Service through the node route.
  WEBIP=$("$K" get svc webui-service -n free5gc -o jsonpath='{.spec.clusterIP}')
  K8S_WEBUI_URL="http://$WEBIP:5000" python3 "$ROOT/core/free5gc/provision-ues.py"
  r0=$(gens ran)
  "$K" apply -f "$M/ran.json"
  # After the NF restart, reconnect the gNB and the UEs to the re-registered AMF (those the apply has just replaced
  # are already new).
  if [[ $free5gc_changed == 1 ]]; then
    mapfile -t ran_same < <(same_deployments "$r0" "$(gens ran)")
    if [[ ${#ran_same[@]} -gt 0 ]]; then "$K" rollout restart -n ran "${ran_same[@]/#/deployment/}"; fi
  fi
  "$K" rollout status deployment -n ran --timeout=180s
  "$K" apply -f "$M/nwdaf.json"
  "$H" upgrade --install monitoring "$ROOT/observability/charts/kube-prometheus-stack-90.1.0.tgz" -n observability \
    -f "$ROOT/observability/kube-prometheus-stack.yaml" --hide-notes
  # The chart's bundled Grafana dashboards carry no grafana_folder annotation: file them in their own folder.
  # Idempotent; re-run here so a chart reinstall does not drop it.
  "$K" get cm -n observability -l grafana_dashboard=1 -o name | grep -v '^configmap/lab-dashboard-' \
    | xargs -r -I{} "$K" annotate --overwrite -n observability {} grafana_folder=Kubernetes
  "$H" upgrade --install loki "$ROOT/observability/charts/loki-18.12.1.tgz" -n observability \
    -f "$ROOT/observability/loki.yaml" --hide-notes
  "$H" upgrade --install alloy "$ROOT/observability/charts/alloy-1.12.1.tgz" -n observability \
    -f "$ROOT/observability/alloy.yaml" --hide-notes
  "$K" label service/nwdaf-exporter -n nwdaf app=nwdaf-exporter --overwrite
  "$K" apply -f "$ROOT/observability/service-monitors.yaml"
  # Tracing backend (Tempo + alloy-traces) and analytics-service (observability/README.md, services/README.md).
  "$K" apply -f "$M/tracing-backend.json"
  "$K" apply -f "$M/analytics-service.json"
  "$K" rollout status statefulset/tempo -n observability --timeout=180s
  "$K" rollout status deployment/alloy-traces -n observability --timeout=120s
  "$K" rollout status deployment/analytics-service -n observability --timeout=120s
fi

# ---- 2. OAI group -----------------------------------------------------------------------------------------------
core_changed=0; sbi_restarted=0
if [[ $resume_oai == 1 ]]; then
  python3 "$ROOT/scripts/lib/oai5gc-workloads.py" resume --group oai5gc
else
  "$K" create namespace oai5gc --dry-run=client -o yaml | "$K" apply -f -
  "$K" create namespace ran-oai --dry-run=client -o yaml | "$K" apply -f -
  o0=$(gens oai5gc)
  # The OpenTelemetry-instrumented OAI NF images come from the overlay core/oai/otel-images.yaml (core/oai/README.md).
  "$H" upgrade --install oai5gc "$OAI_CHART" -n oai5gc -f "$ROOT/core/oai/values.yaml" -f "$ROOT/core/oai/otel-images.yaml" \
    --post-renderer "$ROOT/core/oai/postrender.py" --timeout 300s
  "$K" rollout status deployment -n oai5gc --timeout=180s
  # Restart rule: when this run has replaced a pod of an existing core (any Deployment of oai5gc), restart the whole
  # core in the documented order (core/oai/README.md, "Recovery after an AMF or SMF restart"). The UDR does not
  # reconnect to a restarted MySQL server and every NF keeps its NRF registrations and peers in memory.
  if [[ -n $o0 && $(gens oai5gc) != "$o0" ]]; then
    core_changed=1
    for d in oai5gc-mysql oai-nrf oai-udr oai-udm oai-ausf oai-smf oai-upf oai-amf; do
      "$K" rollout restart "deployment/$d" -n oai5gc
      "$K" rollout status "deployment/$d" -n oai5gc --timeout=180s
    done
  fi
  # Recovery, in order: oai-nwdaf-sbi subscribes again to the AMF/SMF events of a restarted core; the gNB reconnects
  # to the new AMF (NGAP association); the UE, never restarted without deregistration, is deregistered right before
  # its restart. The UE is re-registered also when the RAN manifest changes or the gNB is replaced.
  if [[ $core_changed == 1 && $(ready nwdaf-oai oai-nwdaf-sbi) -ge 1 ]]; then
    "$K" rollout restart deployment/oai-nwdaf-sbi -n nwdaf-oai
    "$K" rollout status deployment/oai-nwdaf-sbi -n nwdaf-oai --timeout=180s
    sbi_restarted=1
    sleep 10
  fi
  ran_oai_part "$M/ran-oai-gnb.json" gnb-oai-config gnb-oai  # Secret, Deployment and Service
  ran_oai_part "$M/ran-oai-ue.json" "$OAI_UE-config" "$OAI_UE"
  rc=0; "$K" diff -f "$M/ran-oai.json" >/dev/null 2>&1 || rc=$?
  ran_changed=0; if [[ $rc == 1 ]]; then ran_changed=1; fi
  gnb0=$(gen ran-oai gnb-oai); gnb_new=0
  "$K" apply -f "$M/ran-oai-gnb.json"
  if [[ $gnb0 != none && $gnb0 != "$(gen ran-oai gnb-oai)" ]]; then
    gnb_new=1
  elif [[ $gnb0 != none && $core_changed == 1 ]]; then
    "$K" rollout restart deployment/gnb-oai -n ran-oai
    gnb_new=1
  fi
  "$K" rollout status deployment/gnb-oai -n ran-oai --timeout=120s
  if [[ $gnb_new == 1 ]]; then sleep 10; fi
  ue0=$(gen ran-oai $OAI_UE); ue_restart=0
  if [[ $ue0 != none && ( $core_changed == 1 || $gnb_new == 1 || $ran_changed == 1 ) ]]; then
    ue_restart=1
    if [[ $(ready ran-oai $OAI_UE) -ge 1 ]]; then deregister_oai_ue; fi
  fi
  "$K" apply -f "$M/ran-oai-ue.json"
  if [[ $ue_restart == 1 && $ue0 == "$(gen ran-oai $OAI_UE)" ]]; then
    "$K" rollout restart "deployment/$OAI_UE" -n ran-oai
  fi
  "$K" rollout status "deployment/$OAI_UE" -n ran-oai --timeout=180s
fi

# ---- 3. OAI NWDAF (nwdaf-oai) -----------------------------------------------------------------------------------
if [[ $resume_nwdaf_oai == 1 ]]; then
  python3 "$ROOT/scripts/lib/oai5gc-workloads.py" resume --group nwdaf-oai
else
  "$K" create namespace nwdaf-oai --dry-run=client -o yaml | "$K" apply -f -
  sbi_ready=$(ready nwdaf-oai oai-nwdaf-sbi); sbi0=$(gen nwdaf-oai oai-nwdaf-sbi)
  "$K" apply -f "$M/nwdaf-oai.json"
  "$K" rollout status statefulset/oai-nwdaf-database -n nwdaf-oai --timeout=180s
  # A running oai-nwdaf-sbi holds event subscriptions of the previous OAI AMF/SMF: after a resume of the OAI core it
  # subscribes again on restart (unless the apply above has just replaced it).
  if [[ $resume_oai == 1 && $sbi_restarted == 0 && $sbi_ready -ge 1 && $sbi0 == "$(gen nwdaf-oai oai-nwdaf-sbi)" ]]; then
    "$K" rollout restart deployment/oai-nwdaf-sbi -n nwdaf-oai
  fi
  "$K" rollout status deployment -n nwdaf-oai --timeout=240s
fi

# ---- Components of the platform (applied with the free5GC group) ------------------------------------------------
if [[ $resume_free5gc == 0 ]]; then
  "$K" apply -f "$M/nwdaf-housekeeping.json"
  "$K" apply -f "$M/oai-metrics.json"
  "$K" apply -f "$M/mcp-server.json"
  "$K" rollout status deployment/mcp-server -n observability --timeout=120s
  # The response policy before the agent: the agent pod mounts it and does not start without it.
  "$K" apply -f "$M/llm-agent-response-policy.json"
  "$K" apply -f "$M/llm-agent.json"
  "$K" rollout status deployment/llm-agent -n observability --timeout=180s
  "$K" apply -f "$M/steering-controller.json"
  "$K" rollout status deployment/steering-controller -n observability --timeout=120s
fi
echo 'Platform started. Run scripts/smoke-test.sh to check it.'
