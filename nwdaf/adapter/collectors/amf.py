from datetime import datetime
import requests
import json
import os
import time


class AmfCollector:
    def __init__(self, amf_url, nwdaf_sbi_url, supis, refresh_seconds=None, clock=time.time):
        self.supis = list(dict.fromkeys(s.strip() for s in supis if s.strip()))
        if not self.supis:
            raise ValueError("Configure UE_SUPIS (or UE_SUPI) explicitly")
        self.last_registration_states = {}
        self.amf_url = amf_url.rstrip("/")
        self.nwdaf_sbi_url = nwdaf_sbi_url.rstrip("/")
        self.last_locations = {}
        # NWDAF NUM_OF_UE counts UEs with a REGISTERED rmInfo whose timestamp falls in the
        # analytics window (WINDOW_HOURS, 24h). Forwarding only state *changes* therefore lets a
        # stably registered UE age out of the window. While the AMF keeps reporting the UE as
        # registered, its current (live) state is re-forwarded every refresh interval.
        # 0 disables the refresh (state-change-only behaviour).
        if refresh_seconds is None:
            refresh_seconds = int(os.getenv("REGISTRATION_REFRESH_SECONDS", "3600"))
        self.refresh_seconds = refresh_seconds
        self.clock = clock
        self.last_registration_forwarded = {}

    def _refresh_due(self, key):
        if self.refresh_seconds <= 0:
            return False
        sent = self.last_registration_forwarded.get(key)
        return sent is not None and self.clock() - sent >= self.refresh_seconds

    def filter_changes(self, reports):
        changed_reports = []
        current_registration_states = {}

        for report in reports:
            report_type = report.get("type")
            supi = report.get("supi")

            if not supi:
                continue

            if report_type == "REGISTRATION_STATE_REPORT":
                changed_rm_info = []

                for rm_info in report.get("rmInfoList", []):
                    access_type = rm_info.get("accessType")
                    rm_state = rm_info.get("rmState")

                    key = (supi, access_type)

                    current_registration_states[key] = rm_state

                    previous_state = self.last_registration_states.get(key)

                    if previous_state != rm_state or self._refresh_due(key):
                        changed_rm_info.append(rm_info)

                if changed_rm_info:
                    changed_report = report.copy()
                    changed_report["rmInfoList"] = changed_rm_info
                    changed_reports.append(changed_report)

            elif report_type == "LOCATION_REPORT":
                location = report.get("location")

                if not location:
                    continue

                location_key = json.dumps(
                    location,
                    sort_keys=True,
                    separators=(",", ":"),
                )

                previous_location = self.last_locations.get(supi)

                if previous_location != location_key:
                    changed_reports.append(report)

        return changed_reports

    def collect_reports(self):
        reports = []
        for supi in self.supis:
            try:
                supi_reports = self.collect_supi(supi)
            except Exception as exc:
                # A failed poll is not evidence of deregistration: keep the known state.
                print(f"[AMF] {supi} collection error: {exc}", flush=True)
                continue
            if not supi_reports:
                # The AMF answered successfully but holds no registration context for this SUPI:
                # the UE is not registered. Forget what was forwarded so that its next registration
                # is a genuine new observation (absent -> REGISTERED) and is forwarded again.
                self.forget(supi)
            reports.extend(supi_reports)
        return reports

    def forget(self, supi):
        for store in (self.last_registration_states, self.last_registration_forwarded):
            for key in [k for k in store if k[0] == supi]:
                del store[key]
        self.last_locations.pop(supi, None)

    def collect_supi(self, supi):
        payload = {
            "subscription": {
                "eventList": [
                    {
                        "type": "REGISTRATION_STATE_REPORT",
                        "immediateFlag": True,
                    },
                    {
                        "type": "LOCATION_REPORT",
                        "immediateFlag": True,
                    },
                ],
                "eventNotifyUri": f"{self.nwdaf_sbi_url}/test/amf",
                "notifyCorrelationId": "nwdaf-adapter",
                "nfId": "nwdaf-adapter",
                "supi": supi,
            }
        }

        response = requests.post(
            f"{self.amf_url}/namf-evts/v1/subscriptions",
            json=payload,
            timeout=10,
        )

        if response.status_code == 403 and "UE_NOT_SERVED_BY_AMF" in response.text:
            # TS 29.518: the AMF answers 403 UE_NOT_SERVED_BY_AMF for a SUPI it holds no
            # registration context for, i.e. the UE is not registered (explicit answer, not a failure).
            return []

        response.raise_for_status()

        data = response.json()

        reports = data.get("reportList", [])
        subscription_id = data.get("subscriptionId")

        if subscription_id:
            try:
                delete_response = requests.delete(
                    f"{self.amf_url}/namf-evts/v1/subscriptions/{subscription_id}",
                    timeout=10,
                )
                delete_response.raise_for_status()

                print(
                    f"AMF temporary subscription {subscription_id} deleted",
                    flush=True,
                )

            except requests.RequestException as exc:
                print(
                    f"Warning: unable to delete AMF subscription "
                    f"{subscription_id}: {exc}",
                    flush=True,
                )

        if any(r.get("supi") != supi for r in reports):
            raise ValueError("AMF report SUPI does not match requested SUPI")
        return reports

    def forward_reports(self, reports):
        if not reports:
            return

        reports = self.normalize_reports(reports)

        payload = {
            "notifyCorrelationId": "nwdaf-adapter",
            "reportList": reports,
        }

        print(
            "Forwarding normalized AMF notification:",
            json.dumps(payload, indent=2),
            flush=True,
        )

        response = requests.post(
            f"{self.nwdaf_sbi_url}/test/amf",
            json=payload,
            timeout=10,
        )

        if not response.ok:
            print(
                f"NWDAF SBI rejected AMF notification: "
                f"status={response.status_code} "
                f"body={response.text!r}",
                flush=True,
            )

        response.raise_for_status()

        # A failed SBI request must remain eligible for retry next poll.
        for report in reports:
            supi = report["supi"]
            if report.get("type") == "REGISTRATION_STATE_REPORT":
                for rm in report.get("rmInfoList", []):
                    self.last_registration_states[(supi, rm["accessType"])] = rm["rmState"]
                    self.last_registration_forwarded[(supi, rm["accessType"])] = self.clock()
            elif report.get("type") == "LOCATION_REPORT":
                self.last_locations[supi] = json.dumps(report["location"], sort_keys=True, separators=(",", ":"))

        print(
            "AMF notification successfully forwarded to NWDAF",
            flush=True,
        )

    def normalize_reports(self, reports):
        normalized = []

        for report in reports:
            report = report.copy()

            timestamp = report.get("timeStamp")

            if isinstance(timestamp, str):
                dt = datetime.fromisoformat(
                    timestamp.replace("Z", "+00:00")
                )

                report["timeStamp"] = int(dt.timestamp())

            normalized.append(report)

        return normalized