"""Coordinates the existing AmfCollector/SmfCollector against a free5GC core.
Behavior is unchanged from before the CoreProvider abstraction was
introduced: same env vars, same collector classes, same poll order, same
per-collector error handling.
"""
import os

from collectors.amf import AmfCollector
from collectors.smf import SmfCollector
from collectors.usage_metrics import UsageCounters, serve
from .base import CoreProvider


class Free5GCProvider(CoreProvider):
    def __init__(self):
        amf_url = os.getenv("AMF_URL", "http://amf.free5gc.org:8000")
        nwdaf_sbi_url = os.getenv("NWDAF_SBI_URL", "http://oai-nwdaf-sbi:8080")
        smf_url = os.getenv("SMF_URL", "http://smf.free5gc.org:8000")
        supis = os.getenv("UE_SUPIS", os.getenv("UE_SUPI", "")).split(",")
        smf_state_file = os.getenv("SMF_STATE_FILE", "/data/smf-forwarded.json")

        self.amf = AmfCollector(amf_url, nwdaf_sbi_url, supis)
        self.smf = SmfCollector(amf_url, smf_url, nwdaf_sbi_url, smf_state_file)
        # Aggregate UPF usage-report counters (services/README.md Milestone 3): served only when
        # METRICS_PORT is set, so a deployment without it behaves exactly as before.
        self.usage = UsageCounters()
        port = int(os.getenv("METRICS_PORT", "0") or 0)
        if port:
            serve(self.usage, port)
            print(f"[usage-metrics] serving aggregate PFCP usage counters on :{port}/metrics", flush=True)

    def poll(self):
        try:
            reports = self.amf.collect_reports()
            print(f"AMF reports collected: {len(reports)}", flush=True)

            changed_reports = self.amf.filter_changes(reports)
            print(f"AMF changes: {len(changed_reports)}", flush=True)

            self.amf.forward_reports(changed_reports)
        except Exception as exc:
            print(f"AMF collection error: {exc}", flush=True)

        try:
            self.smf.poll()
        except Exception as exc:
            print(f"[SMF] collection error: {exc}", flush=True)

        # counted before (and independently of) forwarding to NWDAF; skipped when the AMF/SMF read failed
        if getattr(self.smf, "usage_read_ok", False):
            self.usage.observe(self.smf.usage_sessions, self.smf.listed_refs)

        try:
            self.smf.poll_usage()
        except Exception as exc:
            print(f"[SMF QOS_MON] collection error: {exc}", flush=True)
