"""Real OAI Core usage bridge (M3.6.5): OAI SMF v2.2.1's own PFCP Usage
Reporting/QOS_MON code is fully wired end-to-end but never fires, because
OAI UPF v2.2.1's dataplane (this vendored commit, either the simpleswitch
build used here or the BPF one) never implements volume_measurement at all
-- confirmed by source inspection (no volume_measurement/URR-report code
anywhere in the UPF source tree) and empirically (enable_usage_reporting:
yes + a real 40-packet/1200-byte ping burst through uesimtun0 produced zero
PFCP Session Report Requests in either SMF's or UPF's logs). See
nwdaf/README.md for the full assessment.

The only real, per-UE-correlatable usage source available is passive GTP-U
capture on the UPF's own N3 interface (nwdaf/oai-upf-usage/capture.py,
running as the UPF pod's tcpdump sidecar, repurposed via
scripts/oai5gc-postrender.py -- same pattern already used for the NRF
Service/AMF-N2/UPF-N3 adaptations there, no vendored chart template
touched). This collector polls that sidecar's raw per-IP byte/packet
counters, correlates each IP to a real SUPI + PDU session ID by reading the
same testing.smf Mongo collection oai-nwdaf-sbi's own native
Namf_EventExposure/Nsmf_EventExposure pipeline already populates (M3.6.3;
read-only, for correlation -- never written to directly, and the QOS_MON
sample itself is always delivered through oai-nwdaf-sbi's own /test/smf
route, exactly like the free5GC SmfCollector.forward_usage_session() bridge
below, never inserted into Mongo directly), and forwards a real,
delta-computed QOS_MON sample in exactly the shape oai-nwdaf-sbi/
oai-nwdaf-engine-ads expect (same "customized_data" -> "Usage Report" ->
"Volume"/"NoP" shape as collectors/smf.py's own normalize_usage()).

If an observed IP cannot be correlated to a real SUPI, its usage is
reported (never dropped from the counters) but never forwarded as a
QOS_MON sample -- fabricating a SUPI association would violate the whole
point of this bridge.

Which IPs are "current" (session-aware correlation, adapter 1.1.3)
-------------------------------------------------------------------
oai-nwdaf-sbi never stores a PDU_SES_REL (getUpdatePDU_SES_REL is "not
implemented" upstream), so pdusesestlist only ever grows: every address a
SUPI has been given in the last 168 h stays in it. Forwarding a sample for
every such address multiplied the samples per cycle by the number of UE
restarts. The collector therefore rebuilds, every cycle, the set of
CURRENT sessions from pdusesestlist alone:

  * logical session key = (SUPI, PDU Session ID, DNN, S-NSSAI sst+sd);
    pdusesestlist carries no smContextRef, state or release marker;
  * per key only the entry with the newest timestamp counts (same key, newer
    establishment = the previous address was superseded); ties keep the later
    list position; list order is irrelevant (out-of-order records are fine);
  * an address maps to exactly one session: if an IP was later assigned to a
    different key/SUPI, only the newest assignment is current (IP reuse);
  * different PDU Session IDs / DNNs / slices of the same SUPI are DIFFERENT
    keys, so concurrent sessions are all kept;
  * malformed records (not a dict, no SUPI, no/invalid pduseid, no valid IPv4,
    no usable timestamp) are ignored, exact duplicates collapse;
  * expiry (no release event exists): a session whose newest establishment is
    older than SESSION_EXPIRY_HOURS (default 336 h) and whose address showed no
    traffic in that time is treated as concluded, unless it is the newest
    session of its SUPI (an idle UE must keep receiving truthful zero samples,
    otherwise the ADS model runs out of its 12-sample window).
Addresses that are not current keep having their baseline advanced but are
never forwarded, and counters of addresses no longer reported by the capture
sidecar are pruned from the persisted state (no unbounded cache).
"""
import json
import os
import time
from pathlib import Path

import requests


class OAIUsageCollector:
    def __init__(self, capture_url, nwdaf_sbi_url, mongo_uri, mongo_db, mongo_smf_collection, state_file, expiry_hours=336):
        self.capture_url = capture_url.rstrip("/")
        self.sbi_url = nwdaf_sbi_url.rstrip("/")
        self.mongo_uri = mongo_uri
        self.mongo_db = mongo_db
        self.mongo_smf_collection = mongo_smf_collection
        self.state_file = Path(state_file)
        self.expiry_seconds = float(expiry_hours) * 3600
        self.state = None
        self._mongo_client = None

    def load_state(self):
        if self.state is not None:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if self.state_file.exists():
            data = json.loads(self.state_file.read_text())
            if data.get("version") != 1 or not isinstance(data.get("counters"), dict):
                raise ValueError("Invalid OAI usage state; refusing to replay")
            data.setdefault("last_traffic", {})   # added in 1.1.3; older state files simply start without it
            self.state = data
        else:
            self.state = {"version": 1, "since": None, "counters": {}, "last_poll": None, "last_traffic": {}}
            self.save_state()

    def save_state(self):
        temporary = self.state_file.with_suffix(".tmp")
        with temporary.open("w") as stream:
            json.dump(self.state, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.state_file)

    def fetch_counters(self):
        response = requests.get(self.capture_url + "/counters", timeout=10)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data.get("counters"), dict) or type(data.get("since")) not in (int, float):
            raise ValueError("Invalid capture sidecar response")
        return data

    def mongo(self):
        if self._mongo_client is None:
            import pymongo
            self._mongo_client = pymongo.MongoClient(self.mongo_uri, serverSelectionTimeoutMS=5000)
        return self._mongo_client[self.mongo_db][self.mongo_smf_collection]

    @staticmethod
    def _timestamp(value):
        """Epoch seconds from an int/float/digit string or a legacy {high, low} Long; None if unusable."""
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value) if value >= 0 else None
        if isinstance(value, str) and value.strip().isdigit():
            return float(value)
        if isinstance(value, dict) and isinstance(value.get("low"), int) and isinstance(value.get("high", 0), int):
            return float(((value.get("high", 0) & 0xFFFFFFFF) << 32) | (value["low"] & 0xFFFFFFFF))
        return None

    @staticmethod
    def _ipv4(value):
        if not isinstance(value, str):
            return None
        parts = value.split(".")
        if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 and (p == "0" or not p.startswith("0")) for p in parts):
            return None
        return value

    @staticmethod
    def _identity(value):
        return value if isinstance(value, (str, int)) and not isinstance(value, bool) else None

    def current_sessions(self, docs, now=None):
        """{ip: (supi, pduSeId)} of the CURRENT PDU sessions (see the module docstring for the rules).

        `docs` are testing.smf documents ({"_id": supi, "pdusesestlist": [...]}). Returns also the session key and
        the newest event time through `self.session_index` (used for the expiry rule and for diagnostics).
        """
        now = time.time() if now is None else now
        latest = {}   # key -> (timestamp, position, ip, supi, pduseid)
        position = 0
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            supi = doc.get("_id")
            if not isinstance(supi, str) or not supi:
                continue
            entries = doc.get("pdusesestlist")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                position += 1
                if not isinstance(entry, dict):
                    continue
                ip = self._ipv4(entry.get("adipv4addr"))
                ts = self._timestamp(entry.get("timestamp"))
                pdu = entry.get("pduseid")
                if ip is None or ts is None or isinstance(pdu, bool) or not isinstance(pdu, (int, str)) or str(pdu) == "":
                    continue
                try:
                    pdu = int(pdu)
                except ValueError:
                    continue
                snssai = entry.get("snssai") if isinstance(entry.get("snssai"), dict) else {}
                key = (supi, pdu, self._identity(entry.get("dnn")), self._identity(snssai.get("sst")), self._identity(snssai.get("sd")))
                if key not in latest or (ts, position) >= (latest[key][0], latest[key][1]):
                    latest[key] = (ts, position, ip, supi, pdu)
        # one address -> one session: the newest assignment of an IP wins (IP reuse across sessions/SUPIs)
        newest_for_ip = {}
        for key, (ts, position, ip, supi, pdu) in latest.items():
            if ip not in newest_for_ip or (ts, position) > (newest_for_ip[ip][0], newest_for_ip[ip][1]):
                newest_for_ip[ip] = (ts, position, key, supi, pdu)
        newest_of_supi = {}
        for ip, (ts, position, key, supi, pdu) in newest_for_ip.items():
            if supi not in newest_of_supi or ts > newest_of_supi[supi]:
                newest_of_supi[supi] = ts
        traffic = (self.state or {}).get("last_traffic", {})
        sessions, self.session_index = {}, {}
        for ip, (ts, position, key, supi, pdu) in newest_for_ip.items():
            expired = (now - ts) > self.expiry_seconds and (now - traffic.get(ip, 0)) > self.expiry_seconds and ts < newest_of_supi[supi]
            self.session_index[ip] = {"key": key, "timestamp": ts, "expired": expired}
            if not expired:
                sessions[ip] = (supi, pdu)
        return sessions

    def load_sessions(self, now=None):
        docs = list(self.mongo().find({}, {"pdusesestlist": 1}))
        return self.current_sessions(docs, now)

    def correlate(self, ip):
        """Real UE IP -> (supi, pduSeId) of the CURRENT session that owns it, else None (never fabricated)."""
        return self.load_sessions().get(ip)

    @staticmethod
    def compute_delta(previous, current):
        delta = {}
        for key in ("ul_bytes", "ul_packets", "dl_bytes", "dl_packets"):
            d = current.get(key, 0) - previous.get(key, 0)
            delta[key] = d if d >= 0 else 0  # counter reset without a `since` bump: treat as 0, never negative
        return delta

    def build_notification(self, supi, pdu_se_id, delta, duration_seconds):
        now = str(int(time.time()))
        ul, dl = delta["ul_bytes"], delta["dl_bytes"]
        ul_p, dl_p = delta["ul_packets"], delta["dl_packets"]
        return {
            "event": "QOS_MON",
            "supi": supi,
            "pduSeId": pdu_se_id,
            "timeStamp": now,
            "customized_data": {
                "Usage Report": {
                    "Duration": max(int(duration_seconds), 0),
                    "Volume": {"Uplink": ul, "Downlink": dl, "Total": ul + dl},
                    "NoP": {"Uplink": ul_p, "Downlink": dl_p, "Total": ul_p + dl_p},
                },
            },
        }

    def forward(self, notification, dedup_key):
        payload = {"notifId": "nwdaf-adapter-oai-usage-" + dedup_key, "eventNotifs": [notification]}
        print("[OAI usage] forwarding QOS_MON " + json.dumps(payload), flush=True)
        response = requests.post(self.sbi_url + "/test/smf", json=payload, timeout=10)
        print(f"[OAI usage] OAI NWDAF response {response.status_code}", flush=True)
        response.raise_for_status()

    def poll(self):
        self.load_state()
        self.save_state()
        fetched = self.fetch_counters()
        now = time.time()

        if self.state["since"] != fetched["since"]:
            # First poll ever, or the capture sidecar restarted (its
            # counters reset to 0 on restart) -- take this snapshot as the
            # new baseline with a zero delta so a restart never produces a
            # false spike, per M3.6.5's explicit counter-semantics rule.
            print(f"[OAI usage] capture sidecar baseline changed ({self.state['since']} -> {fetched['since']}); resetting delta baseline, no forward this cycle", flush=True)
            self.state["since"] = fetched["since"]
            self.state["counters"] = fetched["counters"]
            self.state["last_poll"] = now
            self.save_state()
            return

        previous_counters = self.state["counters"]
        duration = now - (self.state["last_poll"] or now)
        # One Mongo read per cycle. If it fails nothing is forwarded and no baseline moves (the provider logs the error).
        sessions = self.load_sessions(now)
        last_traffic = self.state.setdefault("last_traffic", {})
        # A current session whose address the capture sidecar has not seen yet (freshly re-established, still idle: the sidecar only
        # learns an address from its first GTP-U packet) has, truthfully, zero traffic: it still gets its per-cycle idle sample, so the
        # ADS/UE_COMMUNICATION stream never has a gap after a UE restart.
        observed = dict(fetched["counters"])
        for ip in sessions:
            observed.setdefault(ip, {"ul_bytes": 0, "ul_packets": 0, "dl_bytes": 0, "dl_packets": 0})
        for ip, current in observed.items():
            previous = previous_counters.get(ip, {"ul_bytes": 0, "ul_packets": 0, "dl_bytes": 0, "dl_packets": 0})
            delta = self.compute_delta(previous, current)
            has_traffic = delta["ul_bytes"] != 0 or delta["dl_bytes"] != 0
            if has_traffic:
                last_traffic[ip] = now
            correlation = sessions.get(ip)
            if correlation is None:
                if has_traffic:
                    print(f"[OAI usage] {ip} has new traffic (UL={delta['ul_bytes']}B DL={delta['dl_bytes']}B) but no SUPI correlation available; not forwarding", flush=True)
                # Advance the baseline anyway: this slice of usage cannot be
                # attributed and is dropped for good, rather than kept
                # pending -- if this IP is later correlated (e.g. reassigned
                # to a different UE's new PDU session), an unadvanced
                # baseline would wrongly fold this old, unrelated traffic
                # into that unrelated UE's first report.
                previous_counters[ip] = current
                continue
            supi, pdu_se_id = correlation
            # Forward every cycle for a known, correlatable IP -- including a
            # real, truthful zero delta -- rather than only when there is new
            # traffic. Silently skipping idle cycles (the original behavior)
            # meant this pipeline's Mongo data could never represent "no
            # traffic happened in this interval" the way free5GC's own
            # continuous per-interval reporting already does (confirmed by
            # comparison: free5GC's bridge reports duration/ul=0/dl=0 samples
            # throughout idle periods). Without this, any query landed on the
            # stale tail of whichever traffic burst happened last, no matter
            # how long the UE had actually been idle since -- not a
            # fabricated value, just an accurate report of zero observed
            # bytes for a real measured interval, exactly mirroring what the
            # free5GC bridge already does for the same reason.
            notification = self.build_notification(supi, pdu_se_id, delta, duration)
            dedup_key = f"{ip}-{int(current['ul_bytes'])}-{int(current['dl_bytes'])}-{int(now)}"
            try:
                self.forward(notification, dedup_key)
            except Exception as exc:
                print(f"[OAI usage] failed to forward {ip} ({supi}): {exc}", flush=True)
                continue
            # Only advance this IP's baseline after a confirmed send, so a
            # crash before the POST completes re-attempts the same delta
            # next cycle instead of silently losing it.
            previous_counters[ip] = current
            self.state["last_poll"] = now
            self.save_state()

        # Any IP with no new traffic this cycle still needs its baseline
        # tracked so a later burst computes a correct delta.
        for ip, current in observed.items():
            previous_counters.setdefault(ip, current)
        # Bounded state: forget addresses that are neither reported by the capture sidecar nor a current session.
        for ip in [i for i in previous_counters if i not in observed]:
            del previous_counters[ip]
        for ip in [i for i in last_traffic if i not in observed]:
            del last_traffic[ip]
        self.state["last_poll"] = now
        self.save_state()
