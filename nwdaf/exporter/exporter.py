import json
import math
import os
import signal
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from prometheus_client import Gauge, start_http_server
from events import Events


NWDAF_URL = os.getenv(
    "NWDAF_URL",
    "http://oai-nwdaf-nbi-gateway:8000",
)

POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "15"))
WINDOW_HOURS = int(os.getenv("WINDOW_HOURS", "24"))

UE_SUPIS = tuple(dict.fromkeys(s.strip() for s in os.getenv("UE_SUPIS", os.getenv("UE_SUPI", "")).split(",") if s.strip()))
if not UE_SUPIS:
    raise ValueError("Configure UE_SUPIS (or UE_SUPI) explicitly")

# Exporter has no core-specific branching -- it only ever talks to NWDAF_URL
# above -- but every metric it exports carries core=CORE_ID as its logical
# pipeline identity, so a future second pipeline (e.g. an OAI core) can be
# told apart in Prometheus/Grafana without relying on ephemeral Kubernetes
# labels like pod/instance.
CORE_PROVIDER = os.getenv("CORE_PROVIDER", "free5gc")
CORE_ID = os.getenv("CORE_ID", "free5gc")
NWDAF_PROVIDER = os.getenv("NWDAF_PROVIDER", "oai")


exporter_info = Gauge(
    "nwdaf_exporter_info",
    "Static identity of this exporter instance/pipeline",
    ["core", "nwdaf_provider"],
)

num_ue = Gauge(
    "nwdaf_network_performance_num_ue",
    "Number of UEs reported by NWDAF NETWORK_PERFORMANCE analytics",
    ["core"],
)

session_absolute_num = Gauge(
    "nwdaf_network_performance_session_absolute_num",
    "OAI SESS_SUCC_RATIO absoluteNum: matching SUPI documents in the query window, not session count or percentage",
    ["core"],
)

smf_query_success = Gauge(
    "nwdaf_smf_query_success",
    "Whether the last NWDAF SESS_SUCC_RATIO query returned a valid absoluteNum",
    ["core"],
)

query_success = Gauge(
    "nwdaf_query_success",
    "Whether all NWDAF analytics queries in the last polling cycle succeeded",
    ["core"],
)

ue_mobility_query_success = Gauge(
    "nwdaf_ue_mobility_query_success",
    "Whether the last NWDAF UE_MOBILITY query succeeded",
    ["core"],
)

ue_mobility_location = Gauge(
    "nwdaf_ue_mobility_location_info",
    "Current UE location reported by NWDAF UE_MOBILITY analytics",
    [
        "core",
        "supi",
        "mcc",
        "mnc",
        "tac",
        "nr_cell_id",
    ],
)

ue_mobility_location_timestamp = Gauge(
    "nwdaf_ue_mobility_location_timestamp_seconds",
    "Timestamp of the current UE location reported by NWDAF",
    ["core", "supi"],
)


communication_metrics = {
    "duration": Gauge("nwdaf_ue_communication_duration_seconds",
                      "OAI UE_COMMUNICATION sum of PFCP measurement intervals, including idle and concurrent sessions, in query window",
                      ["core"]),
    "uplink": Gauge("nwdaf_ue_communication_uplink_bytes", "OAI UE_COMMUNICATION aggregate uplink volume in query window", ["core"]),
    "downlink": Gauge("nwdaf_ue_communication_downlink_bytes", "OAI UE_COMMUNICATION aggregate downlink volume in query window", ["core"]),
    "uplink_stddev": Gauge("nwdaf_ue_communication_uplink_standard_deviation_bytes",
                           "OAI ulVolVariance: population standard deviation of sample volumes in bytes", ["core"]),
    "downlink_stddev": Gauge("nwdaf_ue_communication_downlink_standard_deviation_bytes",
                             "OAI dlVolVariance: population standard deviation of sample volumes in bytes", ["core"]),
}
communication_query_success = Gauge("nwdaf_ue_communication_query_success",
                                    "Whether the last OAI UE_COMMUNICATION query returned all required values", ["core"])


def query_ue_communication():
    end = datetime.now(timezone.utc)
    data = nwdaf_get({
        "event-id": "UE_COMMUNICATION",
        "ana-req": json.dumps({"startTs": iso_z(end - timedelta(hours=WINDOW_HOURS)), "endTs": iso_z(end)}),
        "event-filter": "{}", "supported-features": "{}", "tgt-ue": "{}",
    })
    entries = data.get("ueComms", [])
    if len(entries) != 1:
        raise RuntimeError("Expected one global OAI UE_COMMUNICATION aggregate")
    comm = entries[0]
    traffic = comm.get("trafChar", {})
    values = {"duration": comm.get("commDur"), "uplink": traffic.get("ulVol"),
              "downlink": traffic.get("dlVol"), "uplink_stddev": traffic.get("ulVolVariance"),
              "downlink_stddev": traffic.get("dlVolVariance")}
    for name, value in values.items():
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise RuntimeError(f"Invalid UE_COMMUNICATION {name}")
    return values


def iso_z(dt):
    return dt.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def nwdaf_get(params):
    response = requests.get(
        f"{NWDAF_URL}/nnwdaf-analyticsinfo/v1/analytics",
        params=params,
        headers={
            "Host": "oai-nwdaf-nbi-gateway",
        },
        timeout=10,
    )

    response.raise_for_status()

    return response.json()


def query_num_ue():
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=WINDOW_HOURS)

    params = {
        "event-id": "NETWORK_PERFORMANCE",
        "ana-req": json.dumps(
            {
                "startTs": iso_z(start),
                "endTs": iso_z(end),
            }
        ),
        "event-filter": json.dumps(
            {
                "nwPerfTypes": ["NUM_OF_UE"],
            }
        ),
        "supported-features": json.dumps({}),
        "tgt-ue": json.dumps({}),
    }

    data = nwdaf_get(params)

    for perf in data.get("nwPerfs", []):
        if perf.get("nwPerfType") == "NUM_OF_UE":
            return float(perf.get("absoluteNum", 0))

    raise RuntimeError(
        "NUM_OF_UE not found in NWDAF response"
    )


def query_session_absolute_num():
    end = datetime.now(timezone.utc)
    data = nwdaf_get({
        "event-id": "NETWORK_PERFORMANCE",
        "ana-req": json.dumps({
            "startTs": iso_z(end - timedelta(hours=WINDOW_HOURS)),
            "endTs": iso_z(end),
        }),
        "event-filter": json.dumps({"nwPerfTypes": ["SESS_SUCC_RATIO"]}),
        "supported-features": "{}",
        "tgt-ue": "{}",
    })
    for perf in data.get("nwPerfs", []):
        if perf.get("nwPerfType") == "SESS_SUCC_RATIO":
            value = perf.get("absoluteNum")
            if type(value) is not int or value < 0:
                raise RuntimeError("Invalid or missing SESS_SUCC_RATIO absoluteNum")
            return value
    raise RuntimeError("SESS_SUCC_RATIO not found in NWDAF response")


def query_ue_mobility(supi):
    params = {
        "event-id": "UE_MOBILITY",
        "ana-req": json.dumps({}),
        "event-filter": json.dumps({}),
        "supported-features": json.dumps({}),
        "tgt-ue": json.dumps(
            {
                "supis": [supi],
            }
        ),
    }

    data = nwdaf_get(params)

    for ue_mobility in data.get("ueMobs", []):
        for loc_info in ue_mobility.get("locInfos", []):
            location = loc_info.get("loc", {})
            nr_location = location.get("nrLocation", {})

            tai = nr_location.get("tai", {})
            tai_plmn = tai.get("plmnId", {})

            ncgi = nr_location.get("ncgi", {})
            ncgi_plmn = ncgi.get("plmnId", {})

            mcc = tai_plmn.get("mcc") or ncgi_plmn.get("mcc")
            mnc = tai_plmn.get("mnc") or ncgi_plmn.get("mnc")
            tac = tai.get("tac")
            nr_cell_id = ncgi.get("nrCellId")

            if not any(
                [
                    mcc,
                    mnc,
                    tac,
                    nr_cell_id,
                ]
            ):
                continue

            location_timestamp = nr_location.get(
                "ueLocationTimestamp"
            )

            timestamp_seconds = None

            if location_timestamp:
                dt = datetime.fromisoformat(
                    location_timestamp.replace(
                        "Z",
                        "+00:00",
                    )
                )

                timestamp_seconds = dt.timestamp()

            return {
                "supi": supi,
                "mcc": mcc or "",
                "mnc": mnc or "",
                "tac": tac or "",
                "nr_cell_id": nr_cell_id or "",
                "timestamp": timestamp_seconds,
            }

    raise RuntimeError(
        "NR location not found in UE_MOBILITY response"
    )


def poll_ue_mobility(previous_location_labels):
    all_ok = True
    for supi in UE_SUPIS:
        try:
            location = query_ue_mobility(supi)
            labels = tuple(location[k] for k in ("supi", "mcc", "mnc", "tac", "nr_cell_id"))
            full_labels = (CORE_ID,) + labels
            old = previous_location_labels.get(supi)
            if old and old != full_labels:
                ue_mobility_location.remove(*old)
            ue_mobility_location.labels(*full_labels).set(1)
            previous_location_labels[supi] = full_labels
            ue_mobility_location_timestamp.labels(CORE_ID, supi).set(
                location["timestamp"] if location["timestamp"] is not None else float("nan"))
            print(f"NWDAF UE_MOBILITY {supi} location={labels[1:]}", flush=True)
        except Exception as exc:
            all_ok = False
            old = previous_location_labels.pop(supi, None)
            if old:
                ue_mobility_location.remove(*old)
                ue_mobility_location_timestamp.remove(CORE_ID, supi)
            print(f"NWDAF UE_MOBILITY {supi} query failed: {exc}", flush=True)
    ue_mobility_query_success.labels(CORE_ID).set(int(all_ok))
    return all_ok


def main():
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    events = threading.Thread(target=Events(NWDAF_URL, stop).run, daemon=True)
    events.start()
    start_http_server(9105)

    print(
        "NWDAF exporter listening on :9105",
        flush=True,
    )

    print(
        f"NWDAF URL: {NWDAF_URL}",
        flush=True,
    )

    print(
        f"UE SUPIs: {UE_SUPIS}",
        flush=True,
    )

    print(
        f"Core provider: {CORE_PROVIDER} (core_id={CORE_ID})",
        flush=True,
    )

    exporter_info.labels(CORE_ID, NWDAF_PROVIDER).set(1)

    previous_location_labels = {}

    while not stop.is_set():
        num_ue_ok = False
        mobility_ok = False
        smf_ok = False
        communication_ok = False

        try:
            value = query_num_ue()

            num_ue.labels(CORE_ID).set(value)
            num_ue_ok = True

            print(
                f"NWDAF NUM_OF_UE={value}",
                flush=True,
            )

        except Exception as exc:
            print(
                f"NWDAF NUM_OF_UE query failed: {exc}",
                flush=True,
            )

        mobility_ok = poll_ue_mobility(previous_location_labels)

        try:
            value = query_session_absolute_num()
            session_absolute_num.labels(CORE_ID).set(value)
            smf_query_success.labels(CORE_ID).set(1)
            smf_ok = True
            print(f"NWDAF SESS_SUCC_RATIO absoluteNum={value} (matching SUPI documents)", flush=True)
        except Exception as exc:
            smf_query_success.labels(CORE_ID).set(0)
            session_absolute_num.labels(CORE_ID).set(float("nan"))
            print(f"NWDAF SESS_SUCC_RATIO query failed: {exc}", flush=True)

        try:
            values = query_ue_communication()
            for name, value in values.items():
                communication_metrics[name].labels(CORE_ID).set(value)
            communication_query_success.labels(CORE_ID).set(1)
            communication_ok = True
            print("NWDAF UE_COMMUNICATION " + json.dumps(values), flush=True)
        except Exception as exc:
            communication_query_success.labels(CORE_ID).set(0)
            for metric in communication_metrics.values():
                metric.labels(CORE_ID).set(float("nan"))
            print(f"NWDAF UE_COMMUNICATION query failed: {exc}", flush=True)

        query_success.labels(CORE_ID).set(
            1 if num_ue_ok and mobility_ok and smf_ok and communication_ok else 0
        )

        stop.wait(POLL_INTERVAL)

    events.join(timeout=7)


if __name__ == "__main__":
    main()
