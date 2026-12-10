#!/usr/bin/env bash
# Creates the Secrets of the platform (scripts/README.md). Values are never printed, never versioned and never passed
# on a command line: they are written to a private temporary directory (umask 077) and loaded with --from-file.
#
#   observability  llm-agent-provider        key api-key:   API key of the model provider of the LLM agent, supplied by
#                                                           whoever installs: LLM_API_KEY_FILE=<file> (a file that holds
#                                                           only the key) or LLM_API_KEY=<key> in the environment
#   observability  mcp-server-auth           key token:     bearer token between llm-agent and mcp-server (random)
#   observability  steering-controller-auth  key mcp-token: bearer token held by the steering controller and by
#                                                           mcp-server only (random)
#   observability  steering-chat-grant       key hmac-key:  key of the chat authorisations, held by llm-agent (issues
#                                                           them while serving the user's request) and by the steering
#                                                           controller (verifies them) only -- never by mcp-server, which
#                                                           forwards the authorisation as an opaque string, and never by
#                                                           the model (random)
#   observability, ran  steering-probe-demand  key token:   bearer token of the RTT probes' demand lease, the same value
#                                                           in both namespaces; it can only make a probe send its echoes
#                                                           for a bounded time (random)
#
# Existing Secrets are kept. --rotate replaces the random ones; --replace-llm-key replaces llm-agent-provider with the
# key supplied through LLM_API_KEY_FILE or LLM_API_KEY. The namespaces observability and ran are created if missing.
#
#   LLM_API_KEY_FILE=~/my-provider-key ./scripts/create-secrets.sh [--rotate] [--replace-llm-key]
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
K="$ROOT/scripts/kubectl.sh"
ROTATE=0; REPLACE_LLM=0
for a in "$@"; do
  case $a in
    --rotate) ROTATE=1 ;;
    --replace-llm-key) REPLACE_LLM=1 ;;
    *) echo "unknown option $a (expected --rotate, --replace-llm-key)" >&2; exit 2 ;;
  esac
done
umask 077
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

for ns in observability ran; do
  "$K" get namespace "$ns" -o name >/dev/null 2>&1 || "$K" create namespace "$ns" >/dev/null
done

keys() {  # keys <namespace> <secret>: the key names of a Secret (never the values), or nothing if it does not exist
  # shellcheck disable=SC2016  # a Go template, not a shell expansion
  "$K" -n "$1" get secret "$2" -o go-template='{{range $k, $v := .data}}{{$k}} {{end}}' 2>/dev/null || true
}
random() {  # random <file>: 32 random bytes as 64 hexadecimal characters
  head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$1"
}
put() {  # put <namespace> <secret> <key> <file> [label]: replace the whole Secret with one key loaded from <file>
  "$K" -n "$1" delete secret "$2" --ignore-not-found >/dev/null
  "$K" -n "$1" create secret generic "$2" --from-file="$3=$4" >/dev/null
  if [[ -n ${5:-} ]]; then "$K" -n "$1" label secret "$2" "$5" --overwrite >/dev/null; fi
  echo "$2 written ($1)"
}

# ---- model provider key -----------------------------------------------------------------------------------------
llm_changed=0
have=$(keys observability llm-agent-provider)
if [[ " $have " != *" api-key "* || $REPLACE_LLM == 1 ]]; then
  if [[ -n ${LLM_API_KEY_FILE:-} ]]; then
    [[ -r $LLM_API_KEY_FILE ]] || { echo "LLM_API_KEY_FILE is not a readable file" >&2; exit 1; }
    tr -d '\r\n' < "$LLM_API_KEY_FILE" > "$TMP/api-key"
  elif [[ -n ${LLM_API_KEY:-} ]]; then
    printf '%s' "$LLM_API_KEY" | tr -d '\r\n' > "$TMP/api-key"
  fi
  if [[ -s $TMP/api-key ]]; then
    put observability llm-agent-provider api-key "$TMP/api-key"; llm_changed=1
  elif [[ " $have " == *" api-key "* ]]; then
    echo 'llm-agent-provider kept: --replace-llm-key needs LLM_API_KEY_FILE or LLM_API_KEY' >&2
  else
    echo 'llm-agent-provider NOT created: set LLM_API_KEY_FILE or LLM_API_KEY (the agent answers 503 until it exists)' >&2
  fi
else
  echo 'llm-agent-provider already present (use --replace-llm-key to replace it)'
fi

# ---- MCP bearer token -------------------------------------------------------------------------------------------
mcp_changed=0
if [[ $ROTATE == 1 || " $(keys observability mcp-server-auth) " != *" token "* ]]; then
  random "$TMP/token"; put observability mcp-server-auth token "$TMP/token"; mcp_changed=1
else
  echo 'mcp-server-auth already present (use --rotate to replace it)'
fi

# ---- traffic steering (steering/README.md) ----------------------------------------------------------------------
steer_changed=0
if [[ $ROTATE == 1 || "$(keys observability steering-probe-demand)|$(keys ran steering-probe-demand)" != "token |token " ]]; then
  random "$TMP/probe"
  for ns in observability ran; do
    put "$ns" steering-probe-demand token "$TMP/probe" app.kubernetes.io/part-of=traffic-steering
  done
  steer_changed=1
fi
have=$(keys observability steering-controller-auth)
# No operator token exists any more: an older steering-controller-auth that still carries one is rewritten.
if [[ $ROTATE == 1 || " $have " != *" mcp-token "* || " $have " == *" operator-token "* ]]; then
  random "$TMP/mcp-token"
  put observability steering-controller-auth mcp-token "$TMP/mcp-token" app.kubernetes.io/part-of=traffic-steering
  steer_changed=1
fi
if [[ $ROTATE == 1 || " $(keys observability steering-chat-grant) " != *" hmac-key "* ]]; then
  random "$TMP/hmac-key"
  put observability steering-chat-grant hmac-key "$TMP/hmac-key" app.kubernetes.io/part-of=traffic-steering
  steer_changed=1
fi
[[ $steer_changed == 1 ]] || echo 'steering-controller-auth, steering-chat-grant and steering-probe-demand already present (use --rotate to replace them)'

# Running pods read these values at start-up only.
running() { [[ -n $("$K" -n observability get deployment "$1" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true) ]]; }
if [[ $llm_changed == 1 ]] && running llm-agent; then
  echo 'restart llm-agent to load the new key: ./scripts/kubectl.sh -n observability rollout restart deploy/llm-agent'
fi
if [[ $mcp_changed == 1 ]] && { running mcp-server || running llm-agent; }; then
  echo 'restart mcp-server and llm-agent together to load the new MCP token (one without the other is refused)'
fi
if [[ $steer_changed == 1 ]] && running steering-controller; then
  echo 'restart steering-controller, mcp-server, llm-agent and the UE simulators of ran to load the new values'
fi
