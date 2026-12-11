# Traffic steering of slice 1

The platform is a monitoring system with **one specific actuation**, requested by the user in the normal chat of the web interface: route the traffic of **all UEs of slice 1** of the free5GC core towards the application server `10.10.10.10` through the DNAI `edge-1`, monitor the latency and, when the declared criterion is met, switch **automatically** all UEs to the DNAI `edge-2`. The control lives on the server until it is stopped from the chat. There is no confirmation, approval, operator token, second question or terminal command.

Steering acts on the free5GC core (namespace `free5gc`, gNB and UEs in namespace `ran`). OAI is observed but not steerable.

## Contents

| File | Purpose |
|---|---|
| `catalog.yaml` | the catalogue: AF identity, scope `slice-1`, application servers, paths and DNAIs, topology of the additional UPFs and N6 links, RTT criterion, images |
| `controller/` | `steering-controller`, the only component that calls the NEF (image `ghcr.io/d-avancini/5g-intelligent-monitoring/steering-controller:2.0.9`) |
| `lab/` | `steering-lab`: the test data network `lab-dn` with per-branch taps, the RTT probe next to each UE and the fault injector (image `ghcr.io/d-avancini/5g-intelligent-monitoring/steering-lab:1.4.0`) |
| `patches/` | the patches of the free5GC NEF, PCF, SMF and UPF needed by the steering |
| `steering-fault.py` | operator runner of the fault injector |

The steering components of the core (`upf-iupf`, `upf-edge1`, `upf-edge2`, `lab-dn`, `free5gc-nef`) are rendered by `scripts/render/render-core-steering.py` into `manifests/core-steering.json`; the controller by `scripts/render/render-steering-controller.py` into `manifests/steering-controller.json`. `scripts/start.sh` applies both. The Secrets are created by `scripts/create-secrets.sh` ([Configuration and Secrets](#configuration-and-secrets)).

## Usage from the chat

In the web interface ([services/README.md](../services/README.md#web-interface)) write the command in the question field and press **Send** once:

> For the UEs of slice 1, route traffic to application server 10.10.10.10 through DNAI edge-1. If the latency exceeds 30 ms, evaluate switching to DNAI edge-2.

Equivalent English phrasings are accepted as long as they state every parameter (slice, server address, routing DNAI, backup DNAI, threshold in milliseconds), for example *"Route slice 1 traffic to 10.10.10.10 via edge-1, and fail over to edge-2 if the latency goes above 30 ms."* A missing parameter is never completed by the model: the answer asks for the value. The command is also one of the chat examples (group *Traffic steering (free5GC, slice 1)*); selecting it only fills the field.

| Request | Effect |
|---|---|
| the command above | starts the persistent control of slice 1 (or, when a control with the same parameters is already active, returns it) |
| `What is the state of the traffic steering for slice 1?` | read only: state of the control, members, measurements |
| `Stop the traffic steering for slice 1` | stops the control: removes the routing of every member and verifies the return to the default path |

The answer contains a **Traffic steering** card with the resolved scope, the control identifier (`ctl_…`), the state, the initial per-UE result, the monitoring (RTT windows), the evaluation and outcome of the automatic switch with the measurements before and after, and the stop. The card updates itself until the control reaches a final state. After a reload or in a new page, the panel **Active traffic steering** recovers the active control of the slice. **Cancel request** only interrupts the wait for the answer in the page; it does not stop a control already started on the server.

## Scope and multi-UE semantics

- **Slice 1** is the catalogue alias `slice-1`: S-NSSAI **SST 1 / SD 010203**, DNN `internet`, UE pool `10.62.0.0/16`. The SST alone is never a scope, because both slices of the core have SST 1.
- **Members** are **all** PDU sessions of that S-NSSAI and DNN, from the census of `analytics-service` (`/v1/steering/sessions`: UE contexts from the AMF OAM, PDU address from the SMF OAM, GPSI from the UDM). With the provided RAN they are the sessions of `ue001`–`ue003`.
- **Dynamic membership**: the census runs every 10 s. A new or re-established session joins and receives the **current** path of the control (`edge-1`, or `edge-2` after the switch); a session that disappears leaves (its NEF subscription is deleted); a session re-established with a new address is a new member; an address reused by a different UE never inherits the routing, because members are identified by SUPI, PDU session ID and address.
- **Excluded**: the sessions of the other slice (SST 1 / SD 112233), the traffic of the same UEs towards other destinations (for example `10.10.10.11`, a control server that is never steerable) and internet access.
- **Explicit partial outcome**: when only part of the members reach the path, the outcome is `partial`, with the list of the members not routed and the reason; never a success.

## Topology

Canonical sources: `core/free5gc/config/smfcfg.yaml` (user plane topology of the SMF), `core/free5gc/config/uerouting.yaml` (PFD `steer-lab-server`), `core/free5gc/postrender.py` (addresses of the additional UPFs in the SMF, N6 tunnel of the central UPF), `scripts/render/render-core-steering.py` (NEF, I-UPF, PSA-EDGE1, PSA-EDGE2, test DN, NetworkPolicy of the NEF), `scripts/render/render-ran.py` (RTT probes next to the UEs) and `catalog.yaml` (`catalog_version: 3`). `scripts/start.sh` and the resume create the additional UPFs **one at a time** before the other network functions.

```mermaid
flowchart LR
  subgraph ran[ns ran]
    UE["ue001..ue003\n(2 sessions each)\n+ RTT probe"] -- RLS --> GNB[gnb]
  end
  subgraph core[ns free5gc]
    GNB -- "N3 slice 1/010203" --> IUPF["upf-iupf\nI-UPF (sentinel DNAI transit-iupf)"]
    GNB -- "N3 slice 1/112233" --> UPF
    IUPF -- N9 --> UPF["central UPF (Helm)\ndefault path, internet NAT"]
    IUPF -- N9 --> E1["upf-edge1\nPSA DNAI edge-1"]
    IUPF -- N9 --> E2["upf-edge2\nPSA DNAI edge-2"]
    UPF -- "N6 IPIP 192.0.2.0/30" --> DN["lab-dn\n10.10.10.10 / .11\nper-branch taps"]
    E1 -- "N6 IPIP 192.0.2.4/30" --> DN
    E2 -- "N6 IPIP 192.0.2.8/30" --> DN
    SMF[SMF] -. PFCP .- IUPF & UPF & E1 & E2
    NEF["free5gc-nef"] --> PCF[PCF] --> SMF
  end
```

- The path search of the SMF discards the UPFs that do not serve the S-NSSAI of the session: slice 010203 goes through the I-UPF, slice 112233 stays gNB → UPF.
- **DNAI semantics**: `central` is the default path (default PCC rule without DNAI, central UPF); `edge-1` and `edge-2` are real DNAIs; the sentinel DNAI `transit-iupf` of the I-UPF marks it as a non-anchor and cannot be requested.
- **N6 links**: point-to-point IP-in-IP links over the cluster network between each PSA and `lab-dn`, PSA side `.1`, DN side `.2`: `192.0.2.1/30`–`.2` (central), `192.0.2.5/30`–`.6` (edge-1), `192.0.2.9/30`–`.10` (edge-2). The addresses belong to TEST-NET-1 (RFC 5737). A destination that never answers is `203.0.113.1` (TEST-NET-3).
- **Symmetry**: `lab-dn` answers on the branch on which the packet entered (CONNMARK per branch, routing tables 101–103). The per-branch and per-flow taps provide the evidence of the observed path.
- **NEF** `free5gc-nef` has a deterministic NF instance ID in UUID v4 format (the NRF rejects other versions) and a NetworkPolicy that accepts only the steering controller (namespace `observability`) and the network functions of `free5gc`.

### Core images and patches

| NF | Image | Patches of `steering/patches/` |
|---|---|---|
| NEF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-nef:v4.2.3-steer4` | `nef-forward-gpsi.patch` (the GPSI reaches the PCF), `nef-context-lock-order.patch` (no deadlock between an AF request and an SMF notification), `nef-subscription-consistency.patch` (a `PUT` keeps the `self` link; a `DELETE` whose PCF app session no longer exists removes the subscription instead of answering 404 forever), `nef-af-create-race.patch` (concurrent first requests of an unknown AF share one AF, so no subscription is lost) |
| PCF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-pcf:v4.2.3-otel2-steer1` | `pcf-binding-newest-policy.patch` (the AF session binds to the most recent SM policy association, not to one left over by an SMF restart) |
| SMF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-smf:v4.2.3-nwdaf-oam-otel2-steer5` | `smf-appid-pcc-flow-level.patch` (application-only PCC rules), `smf-shared-qer-release.patch` (session QERs are freed only at release), `smf-oam-usage-anchor-urr.patch` (the OAM view of the usage reports also keeps the post-QoS N9/N6 URR of the PSA behind the I-UPF), `smf-policy-update-state.patch` (an SM policy update notification gives the context back its previous state instead of leaving it in `ModificationPending`) |
| I-UPF, PSA-EDGE1, PSA-EDGE2 | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-upf:v4.2.3-nwdaf-urr-units-steer1` | `upf-n9-downlink-ue-addr.patch` (N9 downlink with gtp5g 0.9.5), on top of `upf-urr-units.patch` |
| central UPF | `ghcr.io/d-avancini/5g-intelligent-monitoring/free5gc-upf:v4.2.3-nwdaf-urr-units` | `upf-urr-units.patch` |

Every patch has a Go test that fails without it. Build:

```bash
./scripts/build/build-steering-nfs.sh nef v4.2.3-steer4
./scripts/build/build-steering-nfs.sh pcf v4.2.3-otel2-steer1
./scripts/build/build-steering-nfs.sh smf v4.2.3-nwdaf-oam-otel2-steer5      # needs the local base image free5gc/smf:v4.2.3-nwdaf-oam
./scripts/build/build-steering-upf.sh v4.2.3-nwdaf-urr-units-steer1
```

The unit tests of the patched packages run before every build. The image references are pinned in `catalog.yaml` (`images`) and in `core/free5gc/otel-images.yaml`.

### Usage reports and UPF throughput

On the path gNB → I-UPF → PSA every packet is measured by a single N6 anchor: the central UPF on the default path, `upf-edge1` or `upf-edge2` on a path routed by the NEF. The SMF (`smf-oam-usage-anchor-urr.patch`) keeps in its OAM view the post-QoS URR of the anchor of each path: N3/N6 with a single UPF (slice 112233), N9/N6 at the PSA behind the I-UPF (slice 010203). The N3/N9 URRs of the I-UPF measure the same packets and are not recorded, so every byte is counted once. The rule `fiveg_upf_uplink_bytes_total{core="free5gc"}` sums `upfgtp` over all UPFs of the core: only the anchor decapsulates on `upfgtp`.

### SM context state after a steering action

Every action of the controller (start, switch, stop, a session joining) reaches the SMF as an SM policy update notification from the PCF. Upstream SMF v4.2.3 sets the context to `ModificationPending` and nothing brings it back to `Active`. The user plane is not affected, but the free5GC NWDAF adapter forwards `QOS_MON` samples only for `Active` sessions. `smf-policy-update-state.patch` gives the context back the state it had before the notification, on every exit path.

## Mechanism

**NEF `3gpp-traffic-influence` per UE** (AF `lab-steering-af`, `gpsi` and `ipv4Addr`, `afAppId` `steer-lab-server`, `trafficRoutes=[{dnai}]`, `dnaiChgType=LATE`) → PCF `Npcf_PolicyAuthorization` → SMF: PCC rule resolved with the static PFD (`uerouting.yaml`, `permit out ip from 10.10.10.10 to 10.62.0.0/16`) → PFCP towards the I-UPF and the PSA. The switch to `edge-2` is a `PUT` of the same subscription; the stop is a `DELETE`. The group path (`anyUeInd`, `externalGroupId`) is not used, because in v4.2.3 its scope would be every UE of the DNN. The SMF notification `UP_PATH_CH` carries no UE identity: it is informational only.

A **2xx answer of the NEF proves only the acceptance** of the request. For every member the controller distinguishes: request accepted (NEF), policy managed (subscription in place), **path observed** (flow towards the server only on the expected branch for 3 s within 30 s, on the taps of `lab-dn`), measurements available (RTT windows) and goal verified.

## Measurements and criterion

The measurements are computed by `analytics-service` (`/v1/steering/*`); the parameters come from the catalogue (`control.rtt`).

- **RTT**: ICMP echo UE → `10.10.10.10` **through the PDU session** (sidecar `probe` of each UE, bound to the interface of the session in pool `10.62.0.0/16`), one sample per second, timeout 1 s. It is a **round-trip time**, not a one-way latency.
- **On-demand probes**: the probes send only while a control is active. The controller takes a lease on every probe of the catalogue before the initial steering (`PUT /v1/demand` on port 9110 with `ttl_s` 60), renews it every 15 s and releases it at the end of the stop; if the controller stops, the lease expires by itself. The lease requires the token of the Secret `steering-probe-demand` (same value in `observability` and `ran`). The first valid windows are available about 20–40 s after the start. Without an active control the slice is silent, so the probes do not distort the usage reports and the NWDAF samples; during a control they can saturate the free5GC ADS ratio, a known and expected effect.
- **Windows** of 20 s aligned to the epoch. A per-UE window is valid with at least 20 echoes sent and at least 18 replies.
- **Slice level**: a slice window is **valid** only when at least half of the expected UEs (rounded up, minimum 1) have a valid window; the **p95** (nearest rank) is computed on the pooled samples of the valid UEs.
- **Trigger**: p95 above the threshold (30 ms in the command) in **3 consecutive valid windows**. Missing, stale or invalid windows give `unknown` and **never trigger** the switch; no missing value becomes zero.
- **After the switch**: the next 2 closed windows must be valid and below the threshold (`goal: met`); otherwise the goal is `not_met` or `unknown` with the reason. There is no automatic failback.
- The incident `USER_PLANE_RTT_DEGRADED` (source `steering`) is handled by the incident engine and the event journal of `analytics-service`; the automatic analyses derived from it are advisory only.

## Persistent control

`steering-controller` (namespace `observability`, one replica, strategy `Recreate`, SQLite schema 3 on the PVC `steering-controller-data`) is the only component that calls the NEF.

```mermaid
stateDiagram-v2
  [*] --> applying: chat request (authorization verified)
  applying --> monitoring: initial result (succeeded / partial / indeterminate / failed / no_members)
  monitoring --> switching: criterion met and edge-2 available (once)
  switching --> monitoring: switch result + measurements after the change
  monitoring --> restoring: stop from the chat
  restoring --> stopped: every member verified on the default path
  restoring --> stop_failed: verification impossible (recovery procedure attached)
```

- **Start**: checks the scope and the catalogue (server, paths, threshold between 5 and 500 ms), the availability of the primary path (UPF in the live SMF topology, connected to the I-UPF, N6 link reachable, tap active) and the readability of the census; then one NEF subscription per member, with at most 4 requests in parallel (the first one alone when the NEF has no subscription of the AF yet), each verified on the path. A member gets at most 2 automatic attempts per target path.
- **Deduplication and conflicts**: the same authorization, or a new request with the same parameters, returns the existing control (`replayed`); different parameters on the same slice return `409 conflict`.
- **Monitoring**: continuous evaluation of the criterion on the current path. At every census the routed members are observed again on the taps: a flow seen on another branch for two consecutive censuses is a drift, and the member is requested again once. No traffic is never a drift.
- **Automatic switch**: when the criterion holds and `edge-2` is available, **all** members switch to `edge-2` (at most one switch per control, no failback). When `edge-2` is not available the switch is `blocked` with the reasons and is evaluated again after at least 60 s.
- **Unknown outcomes**: a NEF request that timed out without an answer is never repeated blindly; the controller looks for the subscription by `afTransId`. When the NEF list cannot be read the member stays `unknown` and is reconciled at the next censuses. A `PUT` on a subscription that the NEF no longer knows (404) becomes a new creation; a 404 on a `DELETE` counts as "already removed" only when the NEF list confirms it.
- **Controller restart**: active controls resume; in-flight requests are reconciled with the NEF list.
- **Stop**: `DELETE` of every subscription and verification of the return to `central` for every member still present; the result is `stopped`, or `stop_failed` with the recovery procedure.
- A wrong model answer, or an answer withheld by the language check, does not lose the operation: the structured state stays in the controller and the agent response still carries the `steering` field.

The function is always available (the rendered profile has the actions enabled, also after restarts and resume); a single control lasts until it is stopped from the chat, with no hidden expiry.

## Authorization

Sending the command intentionally from the chat **is** the authorization of this bounded use case, automatic switch included:

1. the model interprets the request and calls the typed tool `start_traffic_steering` (or `stop_traffic_steering`); the schema offered to the model **does not contain** the field `authorization`;
2. the agent code (`services/llm-agent/steering_command.py`) checks deterministically that **every argument is written in the user question** (slice, IPv4 address of the server, routing DNAI, DNAI in the switch sentence, threshold in ms in a sentence about latency). A different or missing value rejects the call (`arguments_not_in_request`, `request_incomplete`, `scope_not_supported`); an `authorization` written by the model is rejected with `forbidden_argument`; only one action is allowed per request;
3. only then does the code (`services/llm-agent/grant.py`) issue the authorization: HMAC-SHA256 over a canonical JSON bound to the request identifier, the digest of the question, the action, core, scope, server, paths and threshold, with an expiry of 120 s, signed with the key of the Secret `steering-chat-grant`, which only `llm-agent` and the controller hold;
4. `mcp-server` forwards it as an opaque string; the controller verifies it (signature, action, age at most 300 s, identical parameters) and consumes its identifier only once.

The automatic event analyses never receive `start_traffic_steering` or `stop_traffic_steering`. MCP events, logs, traces or model text cannot create an authorization. The agent and the MCP server have no shell, kubeconfig, Kubernetes privileges or backend access; the controller has no Kubernetes credentials and reaches only the NEF, `analytics-service`, the UE probes and DNS.

## API and tools

MCP tools (registered by `mcp-server` when `STEERING_CONTROLLER_URL` is set):

| Tool | Annotations | Effect |
|---|---|---|
| `get_steering_capabilities` | read-only | support per core, scope, servers, paths, threshold range, criterion, membership, authorization mode |
| `get_steering_state` | read-only | sessions of the slice, availability of the paths, active control |
| `start_traffic_steering` | destructive, idempotent | starts the control (`authorization` mandatory, added by the agent code) |
| `stop_traffic_steering` | destructive, idempotent | stops the control of the slice (or the `control_id` given by the user) |
| `get_steering_control` | read-only | one control: members, outcomes, monitoring, switch, stop, events |
| `list_steering_controls` | read-only | recent controls of the slice (`active=true`: only the active one) |

Controller (port 8080; `/v1/steering/*` only with the MCP token of the Secret `steering-controller-auth`): `GET /v1/steering/capabilities`, `GET /v1/steering/state`, `POST /v1/steering/controls` (start), `POST /v1/steering/stop`, `GET /v1/steering/controls[/{id}]`; `POST /v1/callbacks/nef` (reachable only from the NEF, by NetworkPolicy); `GET /health`, `GET /ready`. Refusal codes: `invalid_argument`, `unsupported_core`, `actions_disabled`, `path_unavailable`, `evidence_unavailable`, `conflict`, `not_active`, `grant_invalid`, `grant_expired`, `grant_mismatch`, `grant_used`.

Agent: the field `steering` of the responses (`intent`, `action` with outcome `accepted|replayed|refused|rejected|error|not_requested`, `control`, note), present also when an error occurs after the request was sent; the reads for the card, `GET /v1/steering/controls?active=1` and `GET /v1/steering/controls/{id}`, go through `mcp-server`.

## Configuration and Secrets

`scripts/create-secrets.sh` creates the three Secrets of the steering, never prints their values and keeps existing ones:

| Secret | Namespaces | Key | Holders |
|---|---|---|---|
| `steering-controller-auth` | `observability` | `mcp-token` | `mcp-server` (client) and the controller |
| `steering-chat-grant` | `observability` | `hmac-key` | `llm-agent` (issuer) and the controller |
| `steering-probe-demand` | `observability`, `ran` | `token` | the controller and the UE probes |

`scripts/create-secrets.sh --rotate` regenerates them; the controller, `mcp-server`, `llm-agent` and the UEs of `ran` must then be restarted.

Default profile of the renderers: `STEERING_ACTIONS_ENABLED=1` (controller) and `STEERING_ENABLED=1` (`analytics-service`, `mcp-server`, `llm-agent`). `STEERING_ACTIONS_ENABLED=0` is the administrative switch: every start answers `409 actions_disabled`, while stop and reads keep working. To return to a read-only chat, render `mcp-server` and `llm-agent` with `STEERING_ENABLED=0`.

Build of the controller and of the test data network:

```bash
./scripts/build/build-steering-controller.sh 2.0.9    # refuses a tag different from VERSION in controller/config.py
./scripts/build/build-steering-lab.sh 1.4.0           # refuses a tag different from VERSION in lab/labnet.py
```

## Laboratory fault injection

`steering-fault.py` (operator runner) executes `lab/fault.py` in the `lab-dn` pod; the agent, the MCP server and the controller cannot invoke it. There are two targets, with one effect each, on the downlink direction of the N6 link as seen by the DN:

| Command | Effect | Use |
|---|---|---|
| `steering/steering-fault.py apply --delay-ms 40 --ttl-s 600` | `netem delay` on `n6-edge1` (1–150 ms) | degradation of `edge-1` that satisfies the criterion (+D ms of RTT) |
| `steering/steering-fault.py apply --edge2-unavailable --ttl-s 300` | `netem loss 100%` on `n6-edge2` | `edge-2` unavailable (negative test) |
| `steering/steering-fault.py remove [--branch edge-2]`, `status` | removal, state | |

One fault per branch (the two can coexist), a mandatory TTL of 30–3600 s, a fixed handle `5e57:`, and a qdisc not owned by the injector is never replaced; the guard of `lab/dn_agent.py` removes every fault at expiry even if the runner dies. Manual recovery: `./scripts/kubectl.sh -n free5gc exec deploy/lab-dn -- tc qdisc del dev n6-edge1 root handle 5e57:` (or `n6-edge2`), or `./scripts/kubectl.sh -n free5gc delete pod -l app=lab-dn`.

To see an automatic switch: start the control from the chat, apply a delay of 40 ms on `edge-1`, and follow the card: after three valid windows above 30 ms all members move to `edge-2`. Remove the fault and stop the control from the chat afterwards.

## Manual recovery

1. **Stop from the chat**: `Stop the traffic steering for slice 1`. The card and `get_steering_control` show the per-member outcome.
2. **Controller or agent unavailable**: list the subscriptions of the AF and delete them one by one:
   ```bash
   ./scripts/kubectl.sh -n free5gc port-forward svc/free5gc-nef 18000:8000 &
   curl -s http://127.0.0.1:18000/3gpp-traffic-influence/v1/lab-steering-af/subscriptions
   curl -s -X DELETE http://127.0.0.1:18000/3gpp-traffic-influence/v1/lab-steering-af/subscriptions/<id>
   ```
3. **NEF restarted or blocked** (the subscriptions live in the memory of the NEF, while the PCF keeps the routing): delete the PCF app session of each UE, which brings the flow back to `central`: `POST /npcf-policyauthorization/v1/app-sessions/<supi>-<n>/delete` on the PCF Service (the identifier, for example `imsi-208930000000003-3`, appears in the PCF logs).
4. Verify the path of each UE on the taps with `GET /v1/steering/path?core=free5gc&ue_ip=<ip>&server=10.10.10.10` of `analytics-service`.

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| A UE does not change path although the NEF answers 201; the PCF logs an SM policy notification towards an old `notifUri`, rejected with 400 by the SMF | the AF app session bound to an SM policy association left over by an SMF restart | PCF with `pcf-binding-newest-policy.patch`. Recovery: delete the PCF app session of the UE ([Manual recovery](#manual-recovery)) |
| All NEF requests hang and every UE stays on `edge-1` | NEF deadlock between an AF request and an SMF notification | NEF with `nef-context-lock-order.patch`. Recovery: delete the PCF app session of each UE, then `rollout restart deploy/free5gc-nef` in `free5gc` |
| After the switch to `edge-2` and a controller restart, the members are `unknown` | a `PUT` of the upstream NEF loses the `self` link | NEF with `nef-subscription-consistency.patch`; the controller also matches subscriptions by `afTransId` |
| After a start on a freshly restarted NEF only one member out of three is in the NEF list | concurrent first requests of an unknown AF each create their own AF | NEF with `nef-af-create-race.patch`; the controller sends the first request alone |
| The NEF does not register with the NRF (400) | NRF v4.2.3 accepts only UUID version 4 as NF instance ID | `scripts/render/render-core-steering.py` generates a deterministic identifier in v4 format |
| A steering UPF terminates at start with a nil pointer after `ENOMEM` on the gtp5g device | the gtp5g module requests 8 contiguous blocks of 1 MiB and the host memory is fragmented | create the UPFs one at a time (`scripts/start.sh` and the resume do so) |
| The usage reports of slice 010203 stay at +0 B | an SMF without `smf-oam-usage-anchor-urr.patch` | SMF image of the catalogue (`-steer5`); rollout UPF → SMF → gNB → UEs |
| After a steering action the sessions of slice 010203 remain `ModificationPending` in the SMF OAM | an SMF without `smf-policy-update-state.patch` | SMF image of the catalogue (`-steer5`), rollout SMF → gNB → UEs |
| During a control the RTT stays `unknown` and the control reports a non-empty `probes.not_confirmed` | the probe lease is not confirmed: Secret `steering-probe-demand` missing or different between `observability` and `ran`, or port 9110 of the UEs not reachable | `scripts/create-secrets.sh`, then restart the controller and the UEs of `ran`; check the NetworkPolicy `steering-controller` |
| A stop ends in `stop_failed` | a member does not return to `central` within 30 s (app session left in the PCF, NEF unreachable) | the card and `get_steering_control` show the members and the recovery procedure ([Manual recovery](#manual-recovery)) |
| The chat shows "Network error" for a request that the server completed, with the browser running on the cluster node | every pod start or deletion creates or removes a veth interface on the host; some browsers treat it as a network change and close pending connections | use a browser on another machine through an SSH tunnel; the real state is in the card and in `GET /v1/steering/controls` |

## Limitations

- One use case only: slice 1 of free5GC, catalogued servers, DNAIs `edge-1` and `edge-2`, one automatic switch. OAI is observable but steering is not supported.
- The RTT is measured by probes next to the UE simulators (UERANSIM); real UEs would need another measurement source.
- The notification `UP_PATH_CH` does not identify the UE: per-member success comes only from the taps of the DN.
- The NEF keeps the subscriptions in memory: a NEF restart loses them while the PCF keeps the routing. The controller detects this and requests the members again; without an active controller the manual recovery is required.
- The single counting of the usage reports holds for paths of at most two UPFs (I-UPF → PSA).
- `smf-policy-update-state.patch` corrects only the state left by the SM policy update notification; the other places of SMF v4.2.3 that wait for an answer of the UE are unchanged.
- With `urrThreshold: 1000` B the SMF requests a report every 1000 B. The SMF OAM keeps 256 reports per session and the adapter reads every 15 s: with dense sustained traffic the lost reports are signalled (`fiveg_upf_usage_report_gaps_total`) and the `QOS_MON` forwarding of that session stops, to avoid underestimation.
