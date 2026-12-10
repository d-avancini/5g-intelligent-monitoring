"""Runtime OAM input collector; no analytics or database access."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import time
from urllib.parse import quote

import requests


class SmfCollector:
    def __init__(self, amf_url, smf_url, nwdaf_sbi_url, state_file, unknown_ref_recheck_seconds=None, clock=time.time):
        self.amf_url = amf_url.rstrip("/")
        self.smf_url = smf_url.rstrip("/")
        self.sbi_url = nwdaf_sbi_url.rstrip("/")
        self.state_file = Path(state_file)
        self.forwarded = None
        self.usage_sessions = []
        self.usage_state_file = self.state_file.with_name("smf-usage-forwarded.json")
        self.usage_cursors = None
        # SmContextRefs the AMF still lists but the SMF answered 404 for: the SMF has no such SM context
        # (e.g. the SMF pod was recreated and lost its in-memory contexts while AMF/UE/UPF kept theirs).
        # A 404 for a ref is definitive -- a ref is never reused -- so it is not re-queried at every poll
        # (that made this observability component the source of a third of the SMF's SBI errors); it is
        # rechecked once per interval instead, and dropped as soon as the AMF stops listing it.
        if unknown_ref_recheck_seconds is None:
            unknown_ref_recheck_seconds = float(os.getenv("SMF_UNKNOWN_REF_RECHECK_SECONDS", "900"))
        self.unknown_ref_recheck_seconds = unknown_ref_recheck_seconds
        self.unknown_refs = {}
        self.clock = clock

    def load_state(self):
        if self.forwarded is not None:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if self.state_file.exists():
            data = json.loads(self.state_file.read_text())
            version = data.get("version")
            if version == 2:
                if not isinstance(data.get("forwarded"), dict):
                    raise ValueError("Invalid SMF deduplication state; refusing to replay")
                self.forwarded = data["forwarded"]
            elif version == 1:
                # Pre-lifecycle-fix schema: dedup keys were a hash of the
                # report's static attributes (supi/IP/dnn/pduSeId/...) alone,
                # with no session-instance discriminator, so an old key
                # cannot be mapped to any particular SmContextRef -- there is
                # no way to know which (if any) currently active session it
                # used to correspond to. Carrying old suppression forward
                # would risk perpetuating exactly the bug being fixed here
                # (an old key that still matches a session's *current* static
                # attributes after IP/pduSeId reuse). Starting empty instead
                # means at most one PDU_SES_EST is re-announced per currently
                # active session on the first poll after upgrade -- a
                # one-time, self-correcting side effect of the migration,
                # not a recurring issue -- and no manual state deletion is
                # ever required.
                if not isinstance(data.get("forwarded"), dict):
                    raise ValueError("Invalid SMF deduplication state; refusing to replay")
                print("[SMF] migrating dedup state v1 -> v2 (session-instance aware); "
                      "currently active sessions will be re-announced once", flush=True)
                self.forwarded = {}
                self.save_state()
            else:
                raise ValueError("Invalid SMF deduplication state; refusing to replay")
        else:
            self.forwarded = {}
            self.save_state()

    def save_state(self):
        temporary = self.state_file.with_suffix(".tmp")
        with temporary.open("w") as stream:
            json.dump({"version": 2, "forwarded": self.forwarded}, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.state_file)

    @staticmethod
    def get(url):
        response = requests.get(url, timeout=10)
        response.raise_for_status()
        return response.json()

    def collect_reports(self):
        self.usage_sessions = []
        self.usage_read_ok, self.listed_refs = False, set()   # set only by a complete AMF read (usage_metrics.py)
        contexts = self.get(self.amf_url + "/namf-oam/v1/registered-ue-context")
        if contexts is None:
            return []
        if not isinstance(contexts, list):
            raise ValueError("Invalid AMF OAM snapshot")
        reports = []
        listed = set()
        now = self.clock()
        for ue in contexts:
            for session in ue.get("PduSessions") or []:
                ref = session["SmContextRef"].rsplit("/", 1)[-1]
                listed.add(ref)
                unknown = self.unknown_refs.get(ref)
                if unknown is not None and now < unknown["next_check"]:
                    continue
                try:
                    info = self.get(self.smf_url + "/nsmf-oam/v1/ue-pdu-session-info/" + quote(ref, safe=""))
                except requests.HTTPError as exc:
                    if exc.response is not None and exc.response.status_code == 404:
                        self.mark_unknown(ref, ue.get("Supi"), session.get("PduSessionId"), now)
                    else:
                        print(f"[SMF] session {ref} collection error: {exc}", flush=True)
                    continue
                except Exception as exc:   # timeout, connection error, malformed body: transient, retried next poll
                    print(f"[SMF] session {ref} collection error: {exc}", flush=True)
                    continue
                if self.unknown_refs.pop(ref, None) is not None:
                    print(f"[SMF] session {ref} is known to the SMF again", flush=True)
                try:
                    if info["Supi"] != ue["Supi"] or int(info["PDUSessionID"]) != int(session["PduSessionId"]):
                        raise ValueError("OAM context identity mismatch")
                    pdu_type = info["PduSessionType"]
                    if pdu_type not in ("IPV4", "IPV4V6"):
                        raise ValueError("Session type has no supported IPv4 report")
                    ip = str(ipaddress.IPv4Address(info["PDUAddress"]))
                    sid, sst = int(info["PDUSessionID"]), int(info["Sst"])
                    sd = info.get("Sd", "").lower()
                    if not 1 <= sid <= 255 or not 0 <= sst <= 255 or not info["Dnn"]:
                        raise ValueError("Invalid session identifiers")
                    if sd and (len(sd) != 6 or any(c not in "0123456789abcdef" for c in sd)):
                        raise ValueError("Invalid SD")
                    snssai = {"sst": sst}
                    if sd:
                        snssai["sd"] = sd
                    report = {"event": "PDU_SES_EST", "supi": info["Supi"],
                              "adIpv4Addr": ip, "dnn": info["Dnn"], "pduSeId": sid,
                              "pduSessType": pdu_type, "snssai": snssai}
                    # Charging can retain PFCPModification after an established session's
                    # usage report. Read its observed PFCP cache, without relaxing PDU discovery.
                    if info.get("UpCnxState") == "ACTIVATED" and info.get("SMContextState") in ("Active", "PFCPModification"):
                        self.usage_sessions.append(info)
                    if info.get("SMContextState") != "Active" or info.get("UpCnxState") != "ACTIVATED":
                        print(f"[SMF] session {ref} not confirmed Active/ACTIVATED, skipping PDU_SES_EST", flush=True)
                        continue
                    print(f"[SMF] discovered session {info['Supi']} id={sid} dnn={info['Dnn']} slice={snssai} ip={ip}", flush=True)
                    # `ref` (SmContextRef) is the SMF's own resource identifier for
                    # this SM context: a fresh one is minted by CreateSMContext at
                    # every new PDU Session Establishment, even when the reused
                    # SUPI/IP/pduSeId/DNN/slice tuple is otherwise identical to a
                    # long-gone earlier session. It is the real session-instance
                    # discriminator dedup must key on -- see poll().
                    reports.append((report, ref))
                except Exception as exc:
                    print(f"[SMF] session {ref} collection error: {exc}", flush=True)
        self.usage_read_ok, self.listed_refs = True, set(listed)
        for ref in [r for r in self.unknown_refs if r not in listed]:
            del self.unknown_refs[ref]
            print(f"[SMF] session {ref} no longer listed by the AMF; unknown-ref entry dropped", flush=True)
        if self.unknown_refs:
            print(f"[SMF] {len(self.unknown_refs)} AMF-listed session(s) unknown to the SMF (HTTP 404), "
                  f"rechecked every {self.unknown_ref_recheck_seconds:.0f}s", flush=True)
        return reports

    def mark_unknown(self, ref, supi, pdu_session_id, now):
        entry = self.unknown_refs.get(ref)
        if entry is None:
            print(f"[SMF] session {ref} (supi={supi} psi={pdu_session_id}) is listed by the AMF but unknown to the SMF "
                  f"(HTTP 404): AMF/SMF state diverged; no PDU_SES_EST, next check in "
                  f"{self.unknown_ref_recheck_seconds:.0f}s", flush=True)
            entry = {"first_seen": now, "checks": 0}
        entry["checks"] += 1
        entry["next_check"] = now + self.unknown_ref_recheck_seconds
        self.unknown_refs[ref] = entry

    @staticmethod
    def dedup_key(supi, pdu_se_id, ref):
        """Identity of a specific PDU session *instance*: which SmContextRef
        (never a logical/static attribute alone, see collect_reports) this
        supi+pduSeId currently resolves to. Answers "have I already emitted
        an event for THIS session instance?", not "have I ever seen this
        supi/IP/pduSeId tuple before?" -- a tuple can be reused across
        unrelated sessions once free5GC's IP pool or pduSeId numbering
        recycles it; a fresh SmContextRef cannot.
        """
        identity = {"supi": supi, "pduSeId": pdu_se_id, "smContextRef": ref}
        return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def forward(self, notification, key):
        payload = {"notifId": "nwdaf-adapter-smf-" + key, "eventNotifs": [notification]}
        print("[SMF] forwarding PDU_SES_EST " + json.dumps(payload), flush=True)
        response = requests.post(self.sbi_url + "/test/smf", json=payload, timeout=10)
        print(f"[SMF] OAI NWDAF response {response.status_code}", flush=True)
        response.raise_for_status()

    def poll(self):
        self.load_state()
        # Retry any failed disk write before allowing further SBI requests.
        self.save_state()
        active_refs = set()
        for report, ref in self.collect_reports():
            active_refs.add(ref)
            key = self.dedup_key(report["supi"], report["pduSeId"], ref)
            if key in self.forwarded:
                print(f"[SMF] already forwarded, skipping {report['supi']} session={report['pduSeId']}", flush=True)
                continue
            print(f"[SMF] new PDU session {report['supi']} session={report['pduSeId']} instance={ref}", flush=True)
            notification = dict(report, timeStamp=str(int(time.time())))
            self.forward(notification, key)
            self.forwarded[key] = {"ref": ref, "notification": notification}
            self.save_state()
        # A session whose SmContextRef is no longer reported by the AMF has
        # ended; its dedup entry can never legitimately match again (a new
        # establishment always gets a new SmContextRef), so it is safe --
        # and necessary, to keep the state file bounded -- to prune it here
        # rather than remembering every tuple ever seen forever.
        stale_keys = [k for k, v in self.forwarded.items() if v.get("ref") not in active_refs]
        if stale_keys:
            for k in stale_keys:
                del self.forwarded[k]
            print(f"[SMF] pruned {len(stale_keys)} dedup entries for sessions no longer active", flush=True)
            self.save_state()


    @staticmethod
    def normalize_usage(session, sample):
        """PFCP delta -> OAI sample. Duration is measured report interval, including idle."""
        def integer(name, limit):
            value = sample[name]
            if type(value) is not int or not 0 <= value <= limit:
                raise ValueError(f"Invalid usage {name}")
            return value
        start = integer("StartTime", 2**63-1)
        end = integer("EndTime", 2**63-1)
        duration = end - start
        if start == 0 or not 0 <= duration <= 2**31-1:
            raise ValueError("Invalid PFCP measurement interval")
        ul = integer("UplinkVolume", 2**63-1)
        dl = integer("DownlinkVolume", 2**63-1)
        total = integer("TotalVolume", 2**63-1)
        if total != ul + dl:
            raise ValueError("Inconsistent PFCP UL/DL/total volume")
        report = {
            "event": "QOS_MON", "supi": session["Supi"],
            "pduSeId": int(session["PDUSessionID"]), "dnn": session["Dnn"],
            "snssai": {"sst": int(session["Sst"])}, "timeStamp": str(end),
            "customized_data": {"Usage Report": {
                "Duration": duration,
                "Volume": {"Uplink": ul, "Downlink": dl, "Total": total},
            }},
        }
        if session.get("Sd"):
            report["snssai"]["sd"] = session["Sd"].lower()
        return report

    def save_usage_state(self):
        self.usage_state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.usage_state_file.with_suffix(".tmp")
        with temporary.open("w") as stream:
            json.dump({"version": 1, "sessions": self.usage_cursors}, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.usage_state_file)

    def poll_usage(self):
        if self.usage_cursors is None:
            if self.usage_state_file.exists():
                data = json.loads(self.usage_state_file.read_text())
                if data.get("version") != 1 or not isinstance(data.get("sessions"), dict):
                    raise ValueError("Invalid SMF usage state; refusing replay")
                self.usage_cursors = data["sessions"]
            else:
                self.usage_cursors = {}
        self.save_usage_state()
        for session in self.usage_sessions:
            try:
                self.forward_usage_session(session)
            except Exception as exc:
                print(f"[SMF QOS_MON] session {session.get('SmContextRef')} error: {exc}", flush=True)

    def forward_usage_session(self, session):
        ref = session["SmContextRef"]
        samples = session["UsageReports"] or []
        cursor = self.usage_cursors.get(ref, {}).get("index", 0)
        if type(cursor) is not int or cursor < 0:
            raise ValueError("Invalid usage cursor")
        if not samples:
            return
        if samples[0]["Index"] > cursor + 1:
            raise RuntimeError("PFCP OAM cache gap: reports lost; refusing silent undercount")
        new = [raw for raw in samples if raw["Index"] > cursor]
        if not new:
            print(f"[SMF QOS_MON] already forwarded, skipping {ref} through index={cursor}", flush=True)
        for raw in new:
            if raw["Index"] != cursor + 1:
                raise RuntimeError("Non-contiguous PFCP OAM report index")
            notification = self.normalize_usage(session, raw)
            identity = [ref, raw["UPF"], raw["URRID"], raw["URSEQN"], raw["StartTime"], raw["EndTime"]]
            key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            payload = {"notifId": "nwdaf-adapter-qos-" + key, "eventNotifs": [notification]}
            print("[SMF QOS_MON] raw=" + json.dumps(raw) + " normalized=" + json.dumps(payload), flush=True)
            response = requests.post(self.sbi_url + "/test/smf", json=payload, timeout=10)
            print(f"[SMF QOS_MON] OAI NWDAF response {response.status_code}", flush=True)
            response.raise_for_status()
            cursor = raw["Index"]
            self.usage_cursors[ref] = {"index": cursor, "last_raw": raw, "last_notif_id": payload["notifId"]}
            self.save_usage_state()
