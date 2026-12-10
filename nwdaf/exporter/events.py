"""OAI periodic Events subscription; ratio is an uncalibrated stock ADS score."""
import json
import math
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import requests
from prometheus_client import Gauge

EXCEPTION = "UNEXPECTED_LARGE_RATE_FLOW"
ROUTE = "/nnwdaf-eventssubscription/v1/subscriptions"
# core=CORE_ID is this pipeline's logical identity, stable across restarts;
# unlike pod/instance it never changes just because the exporter Pod did.
CORE_ID = os.getenv("CORE_ID", "free5gc")
# Capability flag, not a per-core branch: some NWDAF backends (e.g. OAI Core
# v2.2.1, which never emits the QOS_MON data oai-nwdaf-engine-ads needs) have
# no working ABNORMAL_BEHAVIOUR pipeline yet. Rather than special-casing a
# CORE_ID here, the deployment simply tells this exact same exporter/events
# code whether the capability is available. When disabled, no subscription
# is ever attempted and no metric series are created for this core at all
# (not even at 0/NaN) -- an absent series reads as "not applicable" in
# Prometheus/Grafana, not as a false DOWN.
ENABLE_ABNORMAL_BEHAVIOUR = os.getenv("ENABLE_ABNORMAL_BEHAVIOUR", "true").strip().lower() in ("1", "true", "yes")
# M3.6.5: was a bare hardcoded "http://nwdaf-exporter:19106/notification" --
# harmless only by coincidence while this code ever ran under that one exact
# Service name in one namespace (nwdaf). Running the identical image as
# nwdaf-exporter-oai in namespace nwdaf-oai exposed it: oai-nwdaf-nbi-events
# (also in nwdaf-oai) tried to resolve the free5GC pipeline's own Service
# name and failed ("no such host"). A configurable URI, not a CORE_ID
# branch, so any pipeline can tell this same code its own real address.
NOTIFICATION_URI = os.getenv("EVENTS_NOTIFICATION_URI", "http://nwdaf-exporter:19106/notification")
ratio = Gauge("nwdaf_abnormal_behaviour_ratio", "Latest OAI ADS ratio (0..100), not a calibrated probability", ["core", "exception"])
received = Gauge("nwdaf_abnormal_behaviour_notification_timestamp_seconds", "Local UNIX time of latest valid OAI callback", ["core", "exception"])
up = Gauge("nwdaf_abnormal_behaviour_subscription_up", "Subscription available and callbacks not stale", ["core"])
if ENABLE_ABNORMAL_BEHAVIOUR:
    ratio.labels(CORE_ID, EXCEPTION).set(float("nan"))
    received.labels(CORE_ID, EXCEPTION).set(0)


class Events:
    def __init__(self, base, stop):
        self.base = base.rstrip("/")
        self.stop = stop
        self.state = Path(os.getenv("EVENTS_STATE_FILE", "/data/abnormal-subscription.json"))
        self.location = None
        self.last_received = 0
        self.headers = {"Host": "oai-nwdaf-nbi-gateway"}

    def receive(self, payload):
        if not isinstance(payload, dict) or payload.get("event") != "ABNORMAL_BEHAVIOUR":
            raise ValueError("Expected ABNORMAL_BEHAVIOUR")
        entries = payload.get("abnorBehavrs")
        if not isinstance(entries, list):
            raise ValueError("Expected abnorBehavrs array")
        values = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("excep"), dict):
                continue
            if entry["excep"].get("excepId") != EXCEPTION:
                continue
            value = entry.get("ratio")
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
                raise ValueError("Invalid ratio")
            values.append(value)
        if not values:
            raise ValueError("No supported exception")
        now = time.time()
        ratio.labels(CORE_ID, EXCEPTION).set(values[-1])
        received.labels(CORE_ID, EXCEPTION).set(now)
        self.last_received = time.monotonic()
        print(f"[Events] callback exception={EXCEPTION} ratio={values[-1]} received_at={now}", flush=True)

    def delete(self):
        if not self.location:
            return
        path = urlsplit(self.location).path
        if not path.startswith(ROUTE + "/"):
            raise ValueError("Invalid saved subscription Location")
        response = requests.delete(self.base + path, headers=self.headers, timeout=3)
        # NBI-events keeps its subscription store in memory only, so any restart of
        # that pod invalidates subscriptions we still remember on our own PVC. It
        # answers with 400 (not 404) for an id it no longer knows about; treat any
        # 4xx the same way (already gone) and only a 5xx/network failure as fatal,
        # so we can move on to creating a fresh subscription instead of retrying
        # this same failing delete forever. See scripts/README.md for detail.
        if response.status_code >= 500:
            response.raise_for_status()
        print(f"[Events] DELETE {path} HTTP {response.status_code}", flush=True)
        self.location = None
        self.state.unlink(missing_ok=True)

    def run(self):
        if not ENABLE_ABNORMAL_BEHAVIOUR:
            print("[Events] ABNORMAL_BEHAVIOUR capability disabled for this pipeline; not subscribing", flush=True)
            return
        server = None
        try:
            owner = self

            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    if self.path != "/notification":
                        self.send_error(404)
                        return
                    try:
                        self.connection.settimeout(3)
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 262144:
                            raise ValueError("Invalid payload size")
                        owner.receive(json.loads(self.rfile.read(size)))
                    except (ValueError, OSError):
                        self.send_error(400)
                        return
                    self.send_response(204)
                    self.end_headers()

                def log_message(self, *args):
                    pass

            server = ThreadingHTTPServer(("0.0.0.0", 19106), Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            print("[Events] callback listening on :19106/notification", flush=True)
            self.state.parent.mkdir(parents=True, exist_ok=True)
            if self.state.exists():
                self.location = json.loads(self.state.read_text())["location"]
            while not self.stop.is_set():
                try:
                    up.labels(CORE_ID).set(0)
                    # Never create another subscription while deletion is uncertain.
                    self.delete()
                    payload = {"notificationURI": NOTIFICATION_URI, "eventSubscriptions": [{"event": "ABNORMAL_BEHAVIOUR", "excepRequs": [{"excepId": EXCEPTION}], "notificationMethod": "PERIODIC", "repetitionPeriod": 10}]}
                    response = requests.post(self.base + ROUTE, json=payload, headers=self.headers, timeout=3)
                    response.raise_for_status()
                    self.location = response.headers["Location"]
                    temporary = self.state.with_suffix(".tmp")
                    temporary.write_text(json.dumps({"location": self.location}) + "\n")
                    temporary.replace(self.state)
                    print(f"[Events] created {self.location} HTTP {response.status_code}", flush=True)
                    created = time.monotonic()
                    up.labels(CORE_ID).set(1)
                    while not self.stop.wait(1):
                        if time.monotonic() - max(created, self.last_received) > 40:
                            up.labels(CORE_ID).set(0)
                            print("[Events] callbacks stale; renewing subscription", flush=True)
                            break
                except Exception as exc:
                    up.labels(CORE_ID).set(0)
                    print(f"[Events] subscription unavailable: {exc}; retry in 30s", flush=True)
                    self.stop.wait(30)
        except Exception as exc:
            print(f"[Events] initialization failed: {exc}", flush=True)
        finally:
            up.labels(CORE_ID).set(0)
            try:
                self.delete()
            except Exception as exc:
                print(f"[Events] cleanup deferred to next startup: {exc}", flush=True)
            if server:
                server.shutdown()
                server.server_close()
