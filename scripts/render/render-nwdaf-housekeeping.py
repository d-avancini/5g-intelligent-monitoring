#!/usr/bin/env python3
"""CronJob that bounds the arrays OAI-NWDAF appends to forever (manifests/nwdaf-housekeeping.json).

OAI-NWDAF stores every SMF/AMF notification as an array element inside ONE Mongo document per SUPI
(collection `smf`: qosmonlist, pdusesestlist, ...; `amf`: rminfolist, locationlist, ...). The adapters
forward a QOS_MON sample per session every poll (15 s), so `smf` documents grow by ~5.7k entries per
session per day until they reach MongoDB's 16 MB document limit; from then on EVERY update of that SUPI is
refused (SBI answers 400 "error in updating the SMF collection"), no new PDU_SES_EST is stored and
SESS_SUCC_RATIO stays at 0 (free5GC pipeline hit the limit on 2026-09-21).

The job only removes entries older than a retention that is longer than the analytics window
(WINDOW_HOURS=24 in the exporters), so the analytics results are unchanged. Every array the SBI appends to must have
a retention: the render refuses otherwise (missing_retention()). The arrays are the frozen list SBI_PUSHED, taken from
the OAI-NWDAF sources the images are built from (commit 48ffc68 + nwdaf/oai-nwdaf/oai-nwdaf-sbi-local-fixes.patch);
nwdaf/oai-nwdaf/build.sh runs `render-nwdaf-housekeeping.py --verify-sources <tree>` on the patched tree and stops the
build if the sources append to an array that is not in the list. Idempotent; runs in both NWDAF namespaces (free5GC
pipeline `nwdaf`, OAI pipeline `nwdaf-oai`), each against its own database.

  render-nwdaf-housekeeping.py                          render manifests/nwdaf-housekeeping.json
  render-nwdaf-housekeeping.py --verify-sources <tree>  compare the $push arrays of an OAI-NWDAF tree with SBI_PUSHED
"""
import json
import re
import sys
from pathlib import Path

R = Path(__file__).resolve().parents[2]
QOS_RETENTION_HOURS = 36      # qosmonlist (high volume): analytics window 24h + 12h margin (72h let the OAI document reach ~11.6 MiB)
EVENT_RETENTION_HOURS = 168   # pdusesestlist / ueipchlist / dddslist / rminfolist / locationlist / lossofconnectreasonlist
# Every array the OAI-NWDAF SBI appends to ($push in components/oai-nwdaf-sbi/internal/sbi/*_service.go) needs a retention:
# ueipchlist and dddslist (UE_IP_CH / DDDS notifications of the OAI SMF) had none and are read by no component (engine,
# engine-ads, nbi, adapters, analytics-service), so the OAI smf document grew from 2026-09-12 to 8.5 MiB (2026-10-12).
RETENTION = {'smf': {'qosmonlist': QOS_RETENTION_HOURS, 'pdusesestlist': EVENT_RETENTION_HOURS,
                     'ueipchlist': EVENT_RETENTION_HOURS, 'dddslist': EVENT_RETENTION_HOURS},
             'amf': {'rminfolist': EVENT_RETENTION_HOURS, 'locationlist': EVENT_RETENTION_HOURS,
                     'lossofconnectreasonlist': EVENT_RETENTION_HOURS}}
# Arrays the SBI appends to in OAI-NWDAF 48ffc68 + oai-nwdaf-sbi-local-fixes.patch (checked by --verify-sources).
SBI_PUSHED = {'smf': {'qosmonlist', 'pdusesestlist', 'ueipchlist', 'dddslist'},
              'amf': {'rminfolist', 'locationlist', 'lossofconnectreasonlist'}}
# paths inside the OAI-NWDAF source tree
SBI_SOURCES = {'smf': 'components/oai-nwdaf-sbi/internal/sbi/smf_service.go',
               'amf': 'components/oai-nwdaf-sbi/internal/sbi/amf_service.go'}


def pushed_fields(tree):
    """{collection: {array field}} the OAI-NWDAF SBI appends to, read from the sources of an OAI-NWDAF tree."""
    out = {}
    for coll, rel in SBI_SOURCES.items():
        src = (Path(tree) / rel).read_text()
        out[coll] = set(re.findall(r'"\$push",\s*bson\.M\{\s*"([a-z]+list)"', src))
    return out


def missing_retention(retention=RETENTION, pushed=None):
    """['coll.field'] appended to by the SBI without a retention in `retention` ([] when every array is bounded)."""
    pushed = SBI_PUSHED if pushed is None else pushed
    return sorted('%s.%s' % (c, f) for c, fields in pushed.items() for f in fields if f not in retention.get(c, {}))


def js_spec(retention=RETENTION):
    return '{' + ', '.join('%s: {%s}' % (c, ', '.join('%s: %d' % (f, h) for f, h in fields.items())) for c, fields in retention.items()) + '}'


JS = r'''
const now = Math.floor(Date.now() / 1000);
const spec = %s;
for (const coll of Object.keys(spec)) {
  for (const field of Object.keys(spec[coll])) {
    const cutoff = now - spec[coll][field] * 3600;
    const res = db.getCollection(coll).updateMany({[field]: {$exists: true}}, {$pull: {[field]: {timestamp: {$lt: cutoff}}}});
    print(JSON.stringify({coll, field, cutoff_epoch: cutoff, matched: res.matchedCount, modified: res.modifiedCount}));
  }
}
db.smf.aggregate([{$project: {n: {$size: {$ifNull: ['$qosmonlist', []]}}}}]).forEach(d => print(JSON.stringify({smf_doc: d._id, qosmon_entries: d.n})));
''' % js_spec()

items = []
for ns in ('nwdaf', 'nwdaf-oai'):
    items.append({
        'apiVersion': 'batch/v1', 'kind': 'CronJob',
        'metadata': {'name': 'nwdaf-db-housekeeping', 'namespace': ns},
        'spec': {
            'schedule': '*/30 * * * *', 'concurrencyPolicy': 'Forbid',
            'successfulJobsHistoryLimit': 1, 'failedJobsHistoryLimit': 3,
            'jobTemplate': {'spec': {'backoffLimit': 1, 'activeDeadlineSeconds': 600, 'template': {'spec': {
                'restartPolicy': 'Never',
                'containers': [{
                    'name': 'housekeeping', 'image': 'mongo:7.0.40', 'imagePullPolicy': 'IfNotPresent',
                    'command': ['mongosh', '--quiet', 'mongodb://oai-nwdaf-database:27017/testing', '--eval', JS],
                    'resources': {'requests': {'cpu': '10m', 'memory': '64Mi'}, 'limits': {'memory': '512Mi'}},
                    'securityContext': {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}},
                }],
            }}}},
        },
    })
if __name__ == '__main__':
    if sys.argv[1:2] == ['--verify-sources']:
        if len(sys.argv) != 3:
            sys.exit('usage: render-nwdaf-housekeeping.py --verify-sources <oai-nwdaf-tree>')
        found = pushed_fields(sys.argv[2])
        if found != SBI_PUSHED:
            sys.exit('the OAI-NWDAF sources append to %s, SBI_PUSHED lists %s: update SBI_PUSHED and RETENTION'
                     % ({c: sorted(f) for c, f in found.items()}, {c: sorted(f) for c, f in SBI_PUSHED.items()}))
        if missing_retention(pushed=found):
            sys.exit('arrays appended to by the OAI-NWDAF SBI without a retention: %s' % missing_retention(pushed=found))
        print('OAI-NWDAF $push arrays match SBI_PUSHED; every array has a retention')
        sys.exit(0)
    if missing_retention():
        sys.exit('arrays appended to by the OAI-NWDAF SBI without a retention: %s' % missing_retention())
    (R / 'manifests/nwdaf-housekeeping.json').write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': items}, indent=2))
