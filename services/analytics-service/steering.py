"""Traffic-steering observations of the lab's free5GC core (steering/README.md): the semantic layer of the steering
of slice 1/010203 started from the chat.

Read-only, like the rest of the analytics-service. It never steers anything: the steering controller does, and it
reads its evidence from here. Sources (all HTTP GET, no Kubernetes access, no Core database):

  * scope and sessions -- the authorised catalog (ConfigMap traffic-steering-catalog) for the alias, then the free5GC
    AMF OAM (registered UE contexts, PDU sessions with S-NSSAI/DNN), the SMF OAM (PDU address, SM context and UP connection
    state) and, only when the controller asks for identities, the UDM SDM (GPSI of the SUPI, cached for 5 minutes);
  * RTT -- raw ICMP samples of the UE-side probes (sidecar of each RAN UE simulator of the catalog, bound to the PDU session
    of the scope). Windows, validity, loss and the percentiles are computed HERE from the samples, per UE and pooled for
    the slice (a slice window is valid only when enough UEs have a valid window), never taken from the probe;
  * observed path -- per-second packet counters of the DN server taps on the N6 link of each branch, per UE, flow
    and direction: user-plane evidence attributable to one UE and one flow;
  * topology -- the SMF's live user-plane nodes/links (its API does not expose DNAI lists: DNAIs are a rendered
    configuration fact from the catalog) and the per-branch N6 link probes of the DN server.

Missing, stale or insufficient data is reported as unknown/unavailable with a reason, never as zero or normal. OAI is
`unsupported` for every steering observation (no steering exists for OAI): unsupported != unknown.
"""
import json
import math
import os
import time
from urllib.parse import quote

import requests
import yaml

CORE = 'free5gc'
OAI_UNSUPPORTED = ('traffic steering exists only for the free5GC core of this lab (NEF Traffic Influence on slice 1/010203); '
                   'OAI has no steering: unsupported, not unknown')
PERCENTILE_METHOD = 'nearest-rank (rank = ceil(p/100 * n) over the replied samples of the window)'
GPSI_TTL_S = 300


class SteeringUnavailable(Exception):
    """A steering source could not be read (connection, timeout, HTTP error, malformed payload)."""

    def __init__(self, source, detail):
        super().__init__('%s: %s' % (source, detail))
        self.source = source
        self.detail = detail


class SteeringConfig:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        g = env.get
        self.enabled = g('STEERING_ENABLED', '0') == '1'
        self.catalog_path = g('STEERING_CATALOG_PATH', '/app/steering/catalog.yaml')
        self.amf_oam_url = g('STEERING_AMF_OAM_URL', 'http://free5gc-free5gc-amf-service.free5gc.svc.cluster.local:8000').rstrip('/')
        self.smf_url = g('STEERING_SMF_URL', 'http://free5gc-free5gc-smf-service.free5gc.svc.cluster.local:8000').rstrip('/')
        self.udm_url = g('STEERING_UDM_URL', 'http://free5gc-free5gc-udm-service.free5gc.svc.cluster.local:8000').rstrip('/')
        self.dn_url = g('STEERING_DN_URL', 'http://lab-dn.free5gc.svc.cluster.local:9120').rstrip('/')
        self.plmn = {'mcc': g('STEERING_PLMN_MCC', '208'), 'mnc': g('STEERING_PLMN_MNC', '93')}
        self.timeout = float(g('STEERING_HTTP_TIMEOUT_SECONDS', '3'))
        self.window_s = int(g('STEERING_RTT_WINDOW_SECONDS', '20'))
        self.min_sent = int(g('STEERING_RTT_MIN_SENT', '20'))
        self.min_replies = int(g('STEERING_RTT_MIN_REPLIES', '18'))
        self.percentile = float(g('STEERING_RTT_PERCENTILE', '95'))
        self.trigger_ms = float(g('STEERING_RTT_TRIGGER_MS', '30'))
        self.trigger_windows = int(g('STEERING_RTT_TRIGGER_WINDOWS', '3'))
        self.recovery_ms = float(g('STEERING_RTT_RECOVERY_MS', '25'))
        self.recovery_windows = int(g('STEERING_RTT_RECOVERY_WINDOWS', '3'))
        self.min_member_coverage = float(g('STEERING_RTT_MIN_MEMBER_COVERAGE', '0.5'))
        self.reply_timeout_s = float(g('STEERING_RTT_REPLY_TIMEOUT_SECONDS', '1'))
        self.path_recent_s = int(g('STEERING_PATH_RECENT_SECONDS', '5'))
        self.branch_probe_stale_s = float(g('STEERING_BRANCH_PROBE_STALE_SECONDS', '10'))

    def criteria(self):
        return {'metric': 'rtt_p95', 'definition': 'ICMP echo round-trip time UE -> application server through the PDU '
                'session, percentile %g per window' % self.percentile, 'unit': 'ms', 'window_seconds': self.window_s,
                'windows': 'non-overlapping, aligned on the epoch', 'min_sent': self.min_sent, 'min_replies': self.min_replies,
                'percentile': self.percentile, 'percentile_method': PERCENTILE_METHOD,
                'trigger': {'rtt_p95_ms_above': self.trigger_ms, 'consecutive_valid_windows': self.trigger_windows},
                'recovery_informative': {'rtt_p95_ms_below': self.recovery_ms, 'consecutive_valid_windows': self.recovery_windows},
                'note': 'lab thresholds, not a calibrated SLA; not one-way latency, not iperf3 latency'}


def load_catalog(path):
    with open(path) as fh:
        cat = yaml.safe_load(fh)
    if not isinstance(cat, dict) or cat.get('core') != CORE or 'scopes' not in cat:
        raise ValueError('invalid traffic-steering catalog')
    return cat


def mask_supi(supi):
    return supi[:10] + '*' * max(0, len(supi) - 14) + supi[-4:] if supi and len(supi) > 14 else '***'


def ue_ref_of(cat, supi):
    for ue in cat.get('ue_simulators', []):
        if ue['supi'] == supi:
            return ue['ue_ref']
    return None


def probe_url(cat, ue_ref):
    for ue in cat.get('ue_simulators', []):
        if ue['ue_ref'] == ue_ref:
            return 'http://' + ue['probe']
    return None


class Client:
    """The only network code of the steering observations (GET only, bounded timeouts)."""

    def __init__(self, cfg, session=None):
        self.cfg = cfg
        self.http = session or requests.Session()
        self.gpsi_cache = {}

    def gpsi(self, supi, now=None):
        """GPSI of a SUPI from the UDM SDM (am-data), cached GPSI_TTL_S; None when the UDM has none."""
        now = time.time() if now is None else now
        hit = self.gpsi_cache.get(supi)
        if hit and now - hit[1] < GPSI_TTL_S:
            return hit[0]
        am = self.get('udm-sdm', '%s/nudm-sdm/v2/%s/am-data' % (self.cfg.udm_url, quote(supi, safe='')),
                      params={'plmn-id': json.dumps(self.cfg.plmn, separators=(',', ':'))})
        gpsis = [g for g in (am or {}).get('gpsis') or [] if isinstance(g, str) and g.startswith('msisdn-')]
        value = gpsis[0] if gpsis else None
        self.gpsi_cache[supi] = (value, now)
        return value

    def get(self, source, url, params=None):
        try:
            resp = self.http.get(url, params=params, timeout=self.cfg.timeout)
        except requests.RequestException as exc:
            raise SteeringUnavailable(source, type(exc).__name__) from exc
        if resp.status_code != 200:
            raise SteeringUnavailable(source, 'HTTP %d' % resp.status_code)
        try:
            return resp.json()
        except ValueError as exc:
            raise SteeringUnavailable(source, 'malformed JSON') from exc


# ---- scope and sessions -------------------------------------------------------------------------------------
def resolve_scope(cat, alias):
    scope = cat['scopes'].get(alias)
    if scope is None:
        raise KeyError(alias)
    return {'alias': alias, 'snssai': {'sst': int(scope['snssai']['sst']), 'sd': str(scope['snssai']['sd']).lower()},
            'dnn': scope['dnn'], 'ue_pool': scope['ue_pool'], 'membership': scope.get('membership', 'dynamic'),
            'resolution': 'catalog alias -> full S-NSSAI (SST and SD) + DNN; SST alone is never a scope; every PDU session of '
                          'this S-NSSAI and DNN is in scope'}


def sessions(client, cat, alias, now=None, identities=False):
    """Every PDU session of the scope's S-NSSAI/DNN on the core, with its PDU address and state. `identities` adds the full
    SUPI and the GPSI (UDM) for the steering controller; the default answer carries only the masked SUPI."""
    scope = resolve_scope(cat, alias)
    contexts = client.get('amf-oam', client.cfg.amf_oam_url + '/namf-oam/v1/registered-ue-context')
    if not isinstance(contexts, list):
        raise SteeringUnavailable('amf-oam', 'unexpected payload')
    out, errors, other = [], [], 0
    for ue in contexts:
        supi = ue.get('Supi') or ''
        for sess in ue.get('PduSessions') or []:
            try:
                sst, sd, dnn = int(sess.get('Sst')), str(sess.get('Sd') or '').lower(), sess.get('Dnn')
            except (TypeError, ValueError):
                continue
            if sst != scope['snssai']['sst'] or sd != scope['snssai']['sd'] or dnn != scope['dnn']:
                other += 1
                continue
            ref = str(sess.get('SmContextRef') or '').rsplit('/', 1)[-1]
            entry = {'ue_ref': ue_ref_of(cat, supi) or 'unknown-ue', 'supi_masked': mask_supi(supi),
                     'pdu_session_id': int(sess.get('PduSessionId') or 0), 'snssai': {'sst': sst, 'sd': sd}, 'dnn': dnn,
                     'ue_ipv4': None, 'sm_context_state': None, 'up_cnx_state': None, 'rtt_probe': bool(probe_url(cat, ue_ref_of(cat, supi))),
                     'source': 'amf-oam+smf-oam'}
            try:
                info = client.get('smf-oam', client.cfg.smf_url + '/nsmf-oam/v1/ue-pdu-session-info/' + quote(ref, safe=''))
                if info.get('Supi') != supi or str(info.get('PDUSessionID')) != str(sess.get('PduSessionId')):
                    raise SteeringUnavailable('smf-oam', 'session identity mismatch')
                entry.update(ue_ipv4=info.get('PDUAddress'), sm_context_state=info.get('SMContextState'),
                             up_cnx_state=info.get('UpCnxState'))
            except SteeringUnavailable as exc:
                errors.append(exc.source)
                entry['source'] = 'amf-oam only (smf-oam: %s)' % exc.detail
            entry['compatible'] = bool(entry['ue_ipv4']) and entry['up_cnx_state'] == 'ACTIVATED' and \
                entry['sm_context_state'] in ('Active', 'ModificationPending')
            if identities:
                entry['supi'] = supi
                try:
                    entry['gpsi'] = client.gpsi(supi)
                except SteeringUnavailable as exc:
                    errors.append(exc.source)
                    entry['gpsi'] = None
            out.append(entry)
    return {'scope': scope, 'sessions': out, 'observed_at': time.time() if now is None else now, 'other_sessions': other,
            'unavailable_sources': sorted(set(errors)),
            'notes': ['the free5GC v4.2.3 SMF keeps a session in ModificationPending after an SM policy update '
                      'notification; with UP connection ACTIVATED it is still a compatible session',
                      'other_sessions: PDU sessions of the core outside this S-NSSAI/DNN (never in scope)']}


# ---- RTT ----------------------------------------------------------------------------------------------------
def nearest_rank(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[rank - 1]


def windows_from_samples(samples, cfg, since, until, now=None):
    """Closed, epoch-aligned windows over [since, until). A window is closed once its last send is older than the
    reply timeout. Invalid windows carry a reason and no percentile (never a reassuring value from few replies)."""
    now = time.time() if now is None else now
    w = cfg.window_s
    first = int(since // w) * w
    out = []
    by_window = {}
    for s in samples:
        by_window.setdefault(int(s['sent_at'] // w) * w, []).append(s)
    start = first
    while start + w <= until and start + w + cfg.reply_timeout_s <= now:
        group = by_window.get(start, [])
        sent = len(group)
        replies = [s['rtt_ms'] for s in group if s.get('rtt_ms') is not None]
        reason = None
        if sent < cfg.min_sent:
            reason = 'insufficient_samples (%d sent < %d)' % (sent, cfg.min_sent)
        elif len(replies) < cfg.min_replies:
            reason = 'high_loss (%d replies < %d)' % (len(replies), cfg.min_replies)
        valid = reason is None
        ue_ips = sorted({s.get('ue_ip') for s in group if s.get('ue_ip')})
        out.append({'window_start': start, 'window_end': start + w, 'sent': sent, 'replies': len(replies),
                    'lost': sent - len(replies), 'loss_ratio': round((sent - len(replies)) / sent, 4) if sent else None,
                    'valid': valid, 'invalid_reason': reason,
                    'rtt_p95_ms': round(nearest_rank(replies, cfg.percentile), 3) if valid else None,
                    'rtt_min_ms': round(min(replies), 3) if valid else None,
                    'rtt_median_ms': round(nearest_rank(replies, 50), 3) if valid else None,
                    'rtt_max_ms': round(max(replies), 3) if valid else None, 'ue_ips': ue_ips})
        start += w
    return out


def evaluate_trigger(windows, cfg, threshold_ms=None):
    """trigger: last N consecutive windows all valid with p95 > threshold. Anything missing/invalid -> unknown."""
    threshold = cfg.trigger_ms if threshold_ms is None else float(threshold_ms)
    def last(n):
        tail = windows[-n:]
        if len(tail) < n:
            return None, 'fewer than %d closed windows' % n
        for a, b in zip(tail, tail[1:]):
            if b['window_start'] != a['window_end']:
                return None, 'windows not consecutive'
        bad = [x for x in tail if not x['valid']]
        if bad:
            return None, 'invalid window(s): %s' % ', '.join(x['invalid_reason'] for x in bad)
        return tail, None

    trig, why_t = last(cfg.trigger_windows)
    if trig is None:
        trigger_state, trigger_reason = 'unknown', why_t
    elif all(x['rtt_p95_ms'] > threshold for x in trig):
        trigger_state, trigger_reason = 'triggered', 'rtt_p95 > %g ms in the last %d valid windows' % (threshold, cfg.trigger_windows)
    else:
        trigger_state, trigger_reason = 'not_triggered', None
    rec, why_r = last(cfg.recovery_windows)
    if rec is None:
        recovery_state = 'unknown'
    elif all(x['rtt_p95_ms'] < cfg.recovery_ms for x in rec):
        recovery_state = 'recovered'
    else:
        recovery_state = 'not_recovered'
    return {'trigger': trigger_state, 'trigger_reason': trigger_reason,
            'trigger_windows': [x['window_start'] for x in (trig or [])],
            'recovery': recovery_state, 'recovery_reason': why_r}


def _samples(client, cat, ue_ref, since, until):
    url = probe_url(cat, ue_ref)
    if url is None:
        raise SteeringUnavailable('ue-probe', 'no RTT probe for %s' % ue_ref)
    data = client.get('ue-probe', url + '/v1/samples', params={'since': int(since), 'until': int(until)})
    samples = data.get('samples')
    if not isinstance(samples, list):
        raise SteeringUnavailable('ue-probe', 'malformed samples')
    return data, samples


def rtt(client, cat, ue_ref, since, until, now=None):
    data, samples = _samples(client, cat, ue_ref, since, until)
    now = time.time() if now is None else now
    windows = windows_from_samples(samples, client.cfg, since, until, now)
    last_sent = max((s['sent_at'] for s in samples), default=None)
    stale = last_sent is None or now - last_sent > 2 * client.cfg.window_s
    ev = evaluate_trigger(windows, client.cfg) if not stale else {
        'trigger': 'unknown', 'trigger_reason': 'probe samples stale or absent', 'trigger_windows': [],
        'recovery': 'unknown', 'recovery_reason': 'probe samples stale or absent'}
    return {'ue_ref': ue_ref, 'target': data.get('target'), 'iface': data.get('iface'), 'ue_ip': data.get('ue_ip'),
            'criteria': client.cfg.criteria(), 'windows': windows, 'evaluation': ev, 'stale': stale,
            'last_sample_sent_at': last_sent, 'samples_considered': len(samples), 'observed_at': now,
            'source': 'ue-probe (raw samples) -> windows computed by analytics-service'}


def slice_rtt(client, cat, ue_refs, expected, since, until, threshold_ms=None, now=None):
    """Slice-level criterion (steering/README.md, "Measurements and criterion"): per-UE windows from the raw samples of each probe; a slice
    window is valid when at least ceil(expected * min_member_coverage) UEs (and at least one) have a valid window; its p95 is
    the nearest-rank percentile pooled over the replied samples of those valid UE windows. `expected` is the number of UE
    sessions of the scope being steered (the controller's members), so UEs without a probe or with missing samples lower
    the coverage instead of being ignored. Missing, stale or insufficient data never triggers."""
    now = time.time() if now is None else now
    cfg = client.cfg
    w = cfg.window_s
    per_ue, unavailable, by_ue = {}, [], {}
    for ref in ue_refs:
        try:
            _, samples = _samples(client, cat, ref, since, until)
        except SteeringUnavailable as exc:
            unavailable.append('%s: %s' % (ref, exc.detail))
            continue
        groups = {}
        for x in samples:
            groups.setdefault(int(x['sent_at'] // w) * w, []).append(x)
        by_ue[ref] = groups
        wins = windows_from_samples(samples, cfg, since, until, now)
        last = max((x['sent_at'] for x in samples), default=None)
        per_ue[ref] = {'windows': wins[-6:], 'stale': last is None or now - last > 2 * w, 'last_sample_sent_at': last}
    need = max(1, math.ceil(expected * cfg.min_member_coverage))
    first = int(since // w) * w
    if first < since:
        first += w
    windows, start = [], first
    while start + w <= until and start + w + cfg.reply_timeout_s <= now:
        valid_refs, pooled = [], []
        for ref, groups in by_ue.items():
            group = groups.get(start, [])
            replies = [x['rtt_ms'] for x in group if x.get('rtt_ms') is not None]
            if len(group) >= cfg.min_sent and len(replies) >= cfg.min_replies:
                valid_refs.append(ref)
                pooled += replies
        valid = len(valid_refs) >= need
        windows.append({'window_start': start, 'window_end': start + w, 'ues_expected': expected, 'ues_valid': len(valid_refs),
                        'ues_valid_refs': valid_refs, 'coverage_needed': need, 'valid': valid,
                        'invalid_reason': None if valid else 'coverage (%d valid UE windows < %d)' % (len(valid_refs), need),
                        'samples': len(pooled), 'rtt_p95_ms': round(nearest_rank(pooled, cfg.percentile), 3) if valid else None,
                        'rtt_median_ms': round(nearest_rank(pooled, 50), 3) if valid else None,
                        'rtt_max_ms': round(max(pooled), 3) if valid else None})
        start += w
    stale = not by_ue or all(v['stale'] for v in per_ue.values())
    ev = evaluate_trigger(windows, cfg, threshold_ms) if not stale else {
        'trigger': 'unknown', 'trigger_reason': 'probe samples stale or absent', 'trigger_windows': [],
        'recovery': 'unknown', 'recovery_reason': 'probe samples stale or absent'}
    crit = cfg.criteria()
    crit.update(scope='slice', min_member_coverage=cfg.min_member_coverage, pooled='nearest-rank p95 over the replied samples of '
                'the valid UE windows', trigger=dict(crit['trigger'], rtt_p95_ms_above=float(threshold_ms or cfg.trigger_ms)))
    return {'criteria': crit, 'windows': windows, 'evaluation': ev, 'stale': stale, 'per_ue': per_ue, 'ue_refs': list(ue_refs),
            'expected': expected, 'unavailable': unavailable, 'observed_at': now,
            'source': 'ue-probes (raw samples) -> per-UE and slice windows computed by analytics-service'}


# ---- observed path ------------------------------------------------------------------------------------------
def path(client, ue_ip, server, since, until, now=None):
    data = client.get('dn-taps', client.cfg.dn_url + '/v1/path/series', params={'ue_ip': ue_ip, 'since': int(since), 'until': int(until)})
    secs = data.get('seconds')
    if not isinstance(secs, list):
        raise SteeringUnavailable('dn-taps', 'malformed series')
    taps = data.get('tap_running') or {}
    now = time.time() if now is None else now
    per_branch, timeline = {}, []
    for s in secs:
        ul = sorted(b for b, d in s['branches'].items() if server in d.get('ul', {}))
        dl = sorted(b for b, d in s['branches'].items() if server in d.get('dl', {}))
        if ul or dl:
            timeline.append({'t': s['t'], 'ul': ul, 'dl': dl})
        for b, d in s['branches'].items():
            for direction in ('ul', 'dl'):
                for proto, cnt in (d.get(direction, {}).get(server) or {}).items():
                    cur = per_branch.setdefault(b, {}).setdefault(direction, {})
                    cur[proto] = cur.get(proto, 0) + cnt['packets']
    recent = [t for t in timeline if t['t'] >= until - client.cfg.path_recent_s and t['ul']]
    branches_recent = sorted({b for t in recent for b in t['ul']})
    if not all(taps.get(b) for b in data.get('branches', [])):
        current, reason = 'unknown', 'a DN tap is not running: %s' % sorted(b for b in data.get('branches', []) if not taps.get(b))
    elif not recent:
        current, reason = 'none', 'no uplink packet of this flow in the last %d s' % client.cfg.path_recent_s
    elif len(branches_recent) == 1:
        current, reason = branches_recent[0], None
    else:
        current, reason = 'mixed', 'uplink seen on %s in the last %d s' % (branches_recent, client.cfg.path_recent_s)
    return {'ue_ip': ue_ip, 'server': server, 'since': since, 'until': until, 'current_uplink_branch': current,
            'current_reason': reason, 'packets_per_branch': per_branch, 'timeline': timeline[-120:],
            'evidence': 'per-second counters of the DN server taps on each N6 link, matched on UE address and server',
            'observed_at': now, 'tap_running': taps}


# ---- topology -----------------------------------------------------------------------------------------------
def topology(client, cat, now=None):
    now = time.time() if now is None else now
    upi = client.get('smf-upi', client.cfg.smf_url + '/upi/v1/upNodesLinks')
    dn = client.get('dn-taps', client.cfg.dn_url + '/v1/status')
    nodes = (upi or {}).get('upNodes') or {}
    links = [(l.get('A'), l.get('B')) for l in (upi or {}).get('links') or []]
    iupf = cat['topology']['upfs']['iupf']['node']
    branches = {b['name']: b for b in dn.get('branches', [])}
    paths = []
    for name, entry in cat['paths'].items():
        node = entry['upf_node']
        b = branches.get(name) or {}
        probe = b.get('n6_link_probe') or {}
        last_reply = probe.get('last_reply_at')
        live = 'unknown'
        if probe.get('samples'):
            live = 'reachable' if last_reply and now - last_reply <= client.cfg.branch_probe_stale_s else 'unreachable'
        paths.append({'path': name, 'dnai': entry['dnai'], 'role': entry['role'], 'upf_node': node,
                      'node_in_live_smf_topology': node in nodes,
                      'linked_from_iupf': (iupf, node) in links or (node, iupf) in links,
                      'dnai_configured': 'rendered from the catalog (the SMF API does not expose DNAI lists)' if entry['dnai'] else None,
                      'n6_link': live, 'n6_link_last_rtt_ms': probe.get('last_rtt_ms'), 'n6_link_last_reply_at': last_reply,
                      'dn_tap_running': bool(b.get('tap_running')),
                      'availability_note': 'N6 link probe: reachability of the branch, NOT the end-to-end RTT of a UE'})
    return {'core': CORE, 'paths': paths, 'live_upf_nodes': sorted(nodes), 'live_links': links, 'observed_at': now,
            'servers': dn.get('servers'), 'return_routing': dn.get('return_routing')}


def is_scope_address(cat, ip):
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(s['ue_pool']) for s in cat['scopes'].values())


def unsupported(core):
    return {'core': core, 'support': 'unsupported', 'reason': OAI_UNSUPPORTED}
