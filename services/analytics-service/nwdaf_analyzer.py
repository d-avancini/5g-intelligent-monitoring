"""Turns the two nwdaf-exporter Prometheus series (nwdaf/README.md) into the five NWDAF analytics as
explicit semantic objects (services/README.md).

Prometheus stays the only backend read here (a design decision, confirmed live): both OAI-NWDAF pipelines
are already normalised by their exporter into `nwdaf_*{core="free5gc"|"oai"}` series, so this module never
talks to MongoDB or the OAI-NWDAF SBI/engine APIs -- those stay read-only diagnostic tools, never a runtime path.

Every analytic value distinguishes four states, in the fixed order this module always checks them in:
  * unknown     -- the pipeline's own "gate" metric (nwdaf_query_success and friends) is absent: never
                   scraped, or scraped so long ago it fell out of Prometheus's staleness window.
  * stale       -- the gate metric exists but its own last sample is older than the freshness window
                   (`window`, if the caller passed one, otherwise cfg.freshness_stale_after_seconds).
  * unavailable -- the gate says the pipeline itself is not currently succeeding (subscription down, the
                   adapter's SBI query failing, ...) -- a real, meaningful state, not an error swallowed.
  * available   -- the gate is fresh and positive AND the analytic's own value series is present.
`status='available'` is the ONLY state that ever carries a `value`; the other three carry `value: None`
(models.nwdaf_analytic_of enforces this) so a caller can never mistake "no data" for a real zero.
"""
import time

from analyzers import parse_window
from catalog import (NWDAF_ANALYTIC_IDS, core_of, q_nwdaf_abnormal_behaviour_gate,
                     q_nwdaf_abnormal_behaviour_notification_timestamp, q_nwdaf_abnormal_behaviour_ratio,
                     q_nwdaf_num_of_ue, q_nwdaf_num_of_ue_gate, q_nwdaf_sess_succ_ratio,
                     q_nwdaf_sess_succ_ratio_gate, q_nwdaf_ue_communication_downlink_bytes,
                     q_nwdaf_ue_communication_downlink_stddev, q_nwdaf_ue_communication_duration_seconds,
                     q_nwdaf_ue_communication_gate, q_nwdaf_ue_communication_uplink_bytes,
                     q_nwdaf_ue_communication_uplink_stddev, q_nwdaf_ue_mobility_gate,
                     q_nwdaf_ue_mobility_locations, q_nwdaf_ue_mobility_timestamps)
from metrics_analyzer import _finite, _try
from models import nwdaf_analytic_of, nwdaf_summary_of, utc_now, utc_ts
from redact import pseudonymize_supi

# ADS ratio = min(|mae - 0.26| / 2, 1) * 100 (nwdaf/README.md): a distance-from-baseline score the shipped
# model produces, never validated as a calibrated probability of an actual anomaly on this lab's traffic.
ADS_CALIBRATED_PROBABILITY = False


def _sample(prom, query, errors):
    """(value, age_seconds) of one instant Prometheus query, using `timestamp()` for the real sample time
    -- not the query-evaluation instant. (None, None) if the series is absent."""
    rows = _try(lambda: prom.query(query), errors, 'prometheus')
    if not rows:
        return None, None
    value = _finite(rows[0]['value'][1])
    ts_rows = _try(lambda: prom.query('timestamp(%s)' % query), errors, 'prometheus')
    ts = _finite(ts_rows[0]['value'][1]) if ts_rows else None
    age = (time.time() - ts) if ts is not None else None
    return value, age


def _status(gate_value, gate_age, stale_after, value_present):
    """The four-state decision, always evaluated in this order so the reason a caller gets is never
    ambiguous: absence beats staleness beats "gate says down" beats "value not yet produced"."""
    if gate_value is None or gate_age is None:
        return 'unknown'
    if gate_age >= stale_after:
        return 'stale'
    if gate_value != 1:
        return 'unavailable'
    if not value_present:
        return 'unknown'
    return 'available'


def _stale_after(window, cfg):
    """A caller's `window` (services/README.md) narrows how recent the sample
    must be to count as fresh; it does NOT change the NWDAF pipeline's own fixed 24h analytics window
    (WINDOW_HOURS, nwdaf/README.md) -- that is a source-side constant this service cannot query around."""
    if window is None:
        return cfg.freshness_stale_after_seconds
    return min(float(parse_window(window)), cfg.freshness_stale_after_seconds * 100)


def num_of_ue(prom, core, cfg, window=None, errors=None):
    errors = errors if errors is not None else []
    stale_after = _stale_after(window, cfg)
    gate, gate_age = _sample(prom, q_nwdaf_num_of_ue_gate(core), errors)
    value, _ = _sample(prom, q_nwdaf_num_of_ue(core), errors)
    status = _status(gate, gate_age, stale_after, value is not None)
    return nwdaf_analytic_of(
        'NUM_OF_UE', core, value, 'ue', 'count', status, window or '24h (fisso lato NWDAF)', utc_now(),
        'nwdaf_network_performance_num_ue',
        'numero di SUPI che la pipeline NWDAF ha osservato come REGISTERED nella sua finestra interna',
        limitations=['non è garanzia dello stato attuale del cluster: dipende dal refresh periodico '
                    'dello stato osservato lato adapter (docs/nwdaf.md §4)'],
        fresh=(status == 'available'))


def sess_succ_ratio(prom, core, cfg, window=None, errors=None):
    errors = errors if errors is not None else []
    stale_after = _stale_after(window, cfg)
    gate, gate_age = _sample(prom, q_nwdaf_sess_succ_ratio_gate(core), errors)
    value, _ = _sample(prom, q_nwdaf_sess_succ_ratio(core), errors)
    status = _status(gate, gate_age, stale_after, value is not None)
    return nwdaf_analytic_of(
        'SESS_SUCC_RATIO', core, value, 'supi_count', 'count', status, window or '24h (fisso lato NWDAF)', utc_now(),
        'nwdaf_network_performance_session_absolute_num',
        'numero di SUPI distinti con almeno un evento PDU_SES_EST osservato nella finestra -- NON una '
        'percentuale di successo e NON il numero di PDU session attive',
        limitations=['non è un rapporto/percentuale nonostante il nome storico', 'non conta i tentativi falliti',
                    'una sessione senza nuovi eventi esce dal conteggio dopo la finestra, anche se ancora attiva'],
        fresh=(status == 'available'))


def ue_mobility(prom, core, cfg, window=None, errors=None):
    errors = errors if errors is not None else []
    stale_after = _stale_after(window, cfg)
    gate, gate_age = _sample(prom, q_nwdaf_ue_mobility_gate(core), errors)
    rows = _try(lambda: prom.query(q_nwdaf_ue_mobility_locations(core)), errors, 'prometheus')
    ts_rows = _try(lambda: prom.query(q_nwdaf_ue_mobility_timestamps(core)), errors, 'prometheus')
    ts_by_supi = {r['metric'].get('supi'): _finite(r['value'][1]) for r in (ts_rows or [])}
    locations = []
    for r in (rows or []):
        m = r['metric']
        supi = m.get('supi')
        loc_ts = ts_by_supi.get(supi)
        # OAI's AMF reports a zero-time default (nwdaf/README.md, section 4: "the AMF location carries a zero
        # timestamp"); a pre-1970 timestamp is that sentinel, never a real observation time.
        has_real_ts = loc_ts is not None and loc_ts > 0
        locations.append({
            'supi_ref': pseudonymize_supi(supi), 'mcc': m.get('mcc'), 'mnc': m.get('mnc'), 'tac': m.get('tac'),
            'nr_cell_id': m.get('nr_cell_id'), 'observed_at': utc_ts(loc_ts) if has_real_ts else None,
            'timestamp_available': has_real_ts,
        })
    status = _status(gate, gate_age, stale_after, bool(rows))
    limitations = ['posizione = ultima cella/TAC riportata dalla pipeline NWDAF, non una traccia di mobilità nel tempo',
                  'SUPI pseudonimizzato (supi_ref): mai il SUPI/IMSI reale']
    if core == 'oai':
        limitations.append('OAI: il timestamp di posizione è un valore sentinella zero-time, non una data reale '
                           '(timestamp_available=false per ogni voce)')
    return nwdaf_analytic_of(
        'UE_MOBILITY', core, locations if status == 'available' else None, 'location_list', 'list', status,
        window or 'istantaneo (ultima posizione nota)', utc_now(), 'nwdaf_ue_mobility_location_info',
        'ultima posizione (PLMN/TAC/NR Cell ID) osservata per ciascun SUPI monitorato dalla pipeline NWDAF',
        limitations=limitations, fresh=(status == 'available'))


def ue_communication(prom, core, cfg, window=None, errors=None):
    errors = errors if errors is not None else []
    stale_after = _stale_after(window, cfg)
    gate, gate_age = _sample(prom, q_nwdaf_ue_communication_gate(core), errors)
    ul, _ = _sample(prom, q_nwdaf_ue_communication_uplink_bytes(core), errors)
    dl, _ = _sample(prom, q_nwdaf_ue_communication_downlink_bytes(core), errors)
    dur, _ = _sample(prom, q_nwdaf_ue_communication_duration_seconds(core), errors)
    ul_std, _ = _sample(prom, q_nwdaf_ue_communication_uplink_stddev(core), errors)
    dl_std, _ = _sample(prom, q_nwdaf_ue_communication_downlink_stddev(core), errors)
    value_present = ul is not None or dl is not None
    status = _status(gate, gate_age, stale_after, value_present)
    value = None
    if status == 'available':
        value = {'uplink_bytes': ul, 'downlink_bytes': dl, 'duration_seconds': dur,
                 'uplink_stddev_bytes': ul_std, 'downlink_stddev_bytes': dl_std}
    return nwdaf_analytic_of(
        'UE_COMMUNICATION', core, value, 'bytes', 'aggregate', status, window or '24h (fisso lato NWDAF)', utc_now(),
        'nwdaf_ue_communication_uplink_bytes,nwdaf_ue_communication_downlink_bytes',
        'traffico UL/DL, durata e deviazione standard aggregati sulla finestra della pipeline NWDAF',
        limitations=['valore aggregato sul core, non attribuibile a un singolo SUPI: il backend non espone '
                    'questa granularità'],
        fresh=(status == 'available'))


def abnormal_behaviour(prom, core, cfg, window=None, errors=None):
    errors = errors if errors is not None else []
    stale_after = _stale_after(window, cfg)
    gate, gate_age = _sample(prom, q_nwdaf_abnormal_behaviour_gate(core), errors)
    ratio, _ = _sample(prom, q_nwdaf_abnormal_behaviour_ratio(core), errors)
    status = _status(gate, gate_age, stale_after, ratio is not None)
    return nwdaf_analytic_of(
        'ABNORMAL_BEHAVIOUR', core, ratio, 'ratio_0_100', 'score', status, window or 'istantaneo (ultima notifica)',
        utc_now(), 'nwdaf_abnormal_behaviour_ratio',
        'ADS ratio del modello UNEXPECTED_LARGE_RATE_FLOW: distanza dalla baseline addestrata, non una '
        'probabilità calibrata di anomalia reale su questo traffico',
        limitations=['modello addestrato su traffico dell\'ordine di decine di byte: il traffico reale del '
                    'laboratorio è fuori distribuzione su entrambi i core (docs/nwdaf.md §4)',
                    'finestra di calcolo globale lato NWDAF (ultimi 12 campioni, non filtrata per SUPI)'],
        fresh=(status == 'available'), calibrated_probability=ADS_CALIBRATED_PROBABILITY)


ANALYTIC_FUNCS = {
    'NUM_OF_UE': num_of_ue, 'SESS_SUCC_RATIO': sess_succ_ratio, 'UE_MOBILITY': ue_mobility,
    'UE_COMMUNICATION': ue_communication, 'ABNORMAL_BEHAVIOUR': abnormal_behaviour,
}


def analytic(prom, analytic_id, core, cfg, window=None, errors=None):
    if analytic_id not in NWDAF_ANALYTIC_IDS:
        raise ValueError('unknown nwdaf analytic_id %r' % (analytic_id,))
    return ANALYTIC_FUNCS[analytic_id](prom, core_of(core), cfg, window, errors)


def all_analytics(prom, core, cfg, window=None, errors=None):
    errors = errors if errors is not None else []
    return [ANALYTIC_FUNCS[a](prom, core_of(core), cfg, window, errors) for a in NWDAF_ANALYTIC_IDS]


def summary(prom, core, cfg, window=None, errors=None):
    errors = errors if errors is not None else []
    analytics = all_analytics(prom, core, cfg, window, errors)
    available = sorted(a['analytic_id'] for a in analytics if a['status'] == 'available')
    missing = sorted(a['analytic_id'] for a in analytics if a['status'] != 'available')
    source_available = bool(available)
    limitations = sorted({lim for a in analytics for lim in a.get('limitations', [])})
    return nwdaf_summary_of(core, source_available, available, missing, limitations)


def capability(prom, cfg):
    """Whether the /v1/capabilities.nwdaf flag should be true: at least one of the two pipelines currently
    reachable and interrogable (not just "the exporter Service exists"), and which one(s)."""
    errors = []
    reachable = {}
    for core in ('free5gc', 'oai'):
        rows = _try(lambda core=core: prom.query('nwdaf_exporter_info{core="%s"}' % core), errors, 'prometheus')
        reachable[core] = bool(rows)
    return {'nwdaf': any(reachable.values()), 'free5gc': reachable['free5gc'], 'oai': reachable['oai'],
            'both': all(reachable.values())}
