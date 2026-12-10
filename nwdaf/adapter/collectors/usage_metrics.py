"""Aggregate free5GC UPF traffic counters from the PFCP Usage Reports the SMF OAM keeps
(services/README.md Milestone 3).

The UPF (gtp5g URR) measures every PDU session's volume and reports it over PFCP to the SMF, which keeps the
last reports per session in its OAM view (`UsageReports`, contiguous `Index`). SmfCollector already reads that
view every poll (read-only GET); this module only COUNTS each report once, independently of whether forwarding
it to NWDAF succeeded -- an NWDAF outage must never look like zero traffic. It invents nothing:

  * a session seen for the first time sets a baseline at its newest report: history is never counted, so the
    counters mean "bytes reported since this process started" (they reset on restart, like any counter);
  * every later report with Index > cursor is added once (UplinkVolume, DownlinkVolume: inner payload bytes as
    measured by the UPF), then the cursor advances;
  * if the oldest report still kept is newer than cursor + 1, reports were lost (the SMF keeps 256 per session):
    `fiveg_upf_usage_report_gaps_total` is incremented -- a consumer must treat the window as incomplete --
    and only the reports still present are added (never extrapolated);
  * a malformed report (non-integer, negative, total != ul + dl) is skipped and counted as invalid.

Only aggregates are exported (no SUPI, IP or per-session label): bounded cardinality, nothing identifying.
"""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CORE = 'free5gc'


class UsageCounters:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.cursors = {}            # SmContextRef -> last counted Index
        self.ul_bytes = 0
        self.dl_bytes = 0
        self.reports = 0
        self.gaps = 0
        self.invalid = 0
        self.sessions = 0
        self.last_end = None         # EndTime (epoch s) of the newest counted report
        self.last_observe = None     # when observe() last ran on a successful SMF read

    @staticmethod
    def _valid(raw):
        try:
            ul, dl, total = raw['UplinkVolume'], raw['DownlinkVolume'], raw['TotalVolume']
            end, idx = raw['EndTime'], raw['Index']
        except (KeyError, TypeError):
            return False
        ints = all(type(v) is int and v >= 0 for v in (ul, dl, total, end, idx))
        return ints and total == ul + dl

    def observe(self, sessions, listed_refs):
        """`sessions`: SMF OAM session views read in this poll (SmfCollector.usage_sessions); `listed_refs`: every
        session the AMF still lists. A listed session whose SMF read failed this poll keeps its cursor (its reports
        are counted next poll, or flagged as a gap if lost); only sessions the AMF no longer lists are forgotten."""
        with self.lock:
            seen = set()
            for s in sessions or []:
                ref = (s.get('SmContextRef') or '').rsplit('/', 1)[-1]
                samples = sorted((r for r in (s.get('UsageReports') or []) if isinstance(r, dict) and type(r.get('Index')) is int),
                                 key=lambda r: r['Index'])
                if not ref:
                    continue
                seen.add(ref)
                if ref not in self.cursors:
                    self.cursors[ref] = samples[-1]['Index'] if samples else 0
                    continue
                cursor = self.cursors[ref]
                new = [r for r in samples if r['Index'] > cursor]
                if new and new[0]['Index'] > cursor + 1:
                    self.gaps += 1
                for r in new:
                    if self._valid(r):
                        self.ul_bytes += r['UplinkVolume']
                        self.dl_bytes += r['DownlinkVolume']
                        self.reports += 1
                        self.last_end = r['EndTime'] if self.last_end is None else max(self.last_end, r['EndTime'])
                    else:
                        self.invalid += 1
                    cursor = r['Index']
                self.cursors[ref] = cursor
            for ref in [r for r in self.cursors if r not in listed_refs]:
                del self.cursors[ref]          # session ended (no longer listed by the AMF): its cursor can never match again
            self.sessions = len(seen)
            self.last_observe = self.clock()

    def render(self):
        with self.lock:
            rows = [
                ('fiveg_upf_uplink_usage_report_bytes_total', 'counter',
                 'Uplink bytes the free5GC UPF reported in PFCP usage reports (inner payload, IP header excluded), summed over sessions.',
                 self.ul_bytes),
                ('fiveg_upf_downlink_bytes_total', 'counter',
                 'Downlink bytes the free5GC UPF reported in PFCP usage reports (inner payload, IP header excluded), summed over sessions.',
                 self.dl_bytes),
                ('fiveg_upf_usage_reports_total', 'counter', 'PFCP usage reports counted (each once).', self.reports),
                ('fiveg_upf_usage_report_gaps_total', 'counter',
                 'Times usage reports were lost between two polls (SMF OAM buffer overflow): the volume of that interval is incomplete.',
                 self.gaps),
                ('fiveg_upf_usage_report_invalid_total', 'counter', 'Malformed usage reports skipped.', self.invalid),
                ('fiveg_upf_usage_report_sessions', 'gauge', 'PDU sessions whose usage reports were read in the last poll.', self.sessions),
            ]
            if self.last_end is not None:
                rows.append(('fiveg_upf_usage_report_last_end_timestamp_seconds', 'gauge',
                             'EndTime of the newest usage report counted (epoch seconds).', self.last_end))
            if self.last_observe is not None:
                rows.append(('fiveg_upf_usage_last_poll_timestamp_seconds', 'gauge',
                             'When the SMF OAM view was last read successfully (epoch seconds).', self.last_observe))
        out = []
        for name, kind, help_, value in rows:
            out += ['# HELP %s %s' % (name, help_), '# TYPE %s %s' % (name, kind),
                    '%s{core="%s",origin="pfcp-usage-report",scope="aggregate"} %s' % (name, CORE, _num(value))]
        return ('\n'.join(out) + '\n').encode()


def _num(v):
    return ('%d' % v) if isinstance(v, int) else ('%.3f' % v)


def serve(counters, port, host='0.0.0.0'):
    """Plain read-only HTTP endpoint: GET /metrics only."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != '/metrics':
                self.send_error(404)
                return
            body = counters.render()
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; version=0.0.4')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
