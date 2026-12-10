"""OAI 5G Core provider -- M3.6.5, complementary usage bridge ONLY.

This is NOT a replacement for OAI's own native SBI integrations. AMF
registration/mobility (Namf_EventExposure) and SMF session establishment
(Nsmf_EventExposure) are already native and already flow into NWDAF via
oai-nwdaf-sbi with zero adapter code (validated in M3.6.3/M3.6.4) --
OAIProvider must not and does not duplicate any of that: no NUM_OF_UE,
UE_MOBILITY, SESS_SUCC_RATIO, AMF subscription logic, or PDU-session event
subscription here.

The one real gap OAIProvider closes is usage/QOS_MON: OAI SMF v2.2.1's PFCP
Usage Reporting code is fully wired but never fires because OAI UPF v2.2.1
never implements volume measurement (see nwdaf/README.md for the full
assessment). OAIUsageCollector bridges real, passively-captured GTP-U
traffic (nwdaf/oai-upf-usage/capture.py, running in the UPF pod's own
netns) into a QOS_MON notification sent through oai-nwdaf-sbi's own
/test/smf route -- never a direct Mongo write.
"""
import os

from collectors.oai_usage import OAIUsageCollector
from .base import CoreProvider


class OAIProvider(CoreProvider):
    def __init__(self):
        capture_url = os.getenv("OAI_UPF_USAGE_URL", "http://oai-upf-usage.oai5gc.svc.cluster.local:9999")
        nwdaf_sbi_url = os.getenv("NWDAF_SBI_URL", "http://oai-nwdaf-sbi:8080")
        mongo_uri = os.getenv("OAI_MONGO_URI", "mongodb://oai-nwdaf-database:27017")
        mongo_db = os.getenv("OAI_MONGO_DB", "testing")
        mongo_smf_collection = os.getenv("OAI_MONGO_SMF_COLLECTION", "smf")
        state_file = os.getenv("OAI_USAGE_STATE_FILE", "/data/oai-usage-forwarded.json")
        expiry_hours = float(os.getenv("OAI_SESSION_EXPIRY_HOURS", "336"))
        self.usage = OAIUsageCollector(capture_url, nwdaf_sbi_url, mongo_uri, mongo_db, mongo_smf_collection, state_file, expiry_hours)

    def poll(self):
        try:
            self.usage.poll()
        except Exception as exc:
            print(f"[OAI usage] collection error: {exc}", flush=True)
