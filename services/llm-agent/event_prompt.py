"""Deterministic, allow-listed question for an automatic event analysis (services/README.md, "Listener and automatic analyses").

The question the agent answers for a journal event is built from a fixed English template and ONLY these fields,
each re-validated against a closed vocabulary or a strict format: event_id, event_type, incident_id, core,
network_function, severity, status, previous_status, observed_at. Nothing else of the event (and nothing of a log,
a trace attribute, a backend error or any other free text) ever reaches the prompt: the model then gathers the
evidence itself through the same read-only MCP tools, the same system prompt, the same response policy and the same
grounding and confidence rules as a manual question. An event whose allowed fields do not all validate is
discarded (never analysed with a guess).
"""
import re

ALLOWED_FIELDS = ('event_id', 'event_type', 'incident_id', 'core', 'network_function', 'severity', 'status', 'previous_status',
                  'observed_at', 'incident_type')
EVENT_TYPES = ('incident.opened', 'incident.resolved')
CORES = ('free5gc', 'oai')
STATES = ('pending', 'active', 'recovering', 'resolved', 'unknown')
SEVERITIES = ('info', 'warning', 'minor', 'major', 'error', 'critical')
_EVENT_ID = re.compile(r'^evt_[0-9a-f]{16}$')
_HEX16 = re.compile(r'^[0-9a-f]{16}$')
_NF = re.compile(r'^[a-z][a-z0-9-]{0,23}$')
_TS = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
_TYPE = re.compile(r'^[A-Z][A-Z_]{2,40}$')
STEERING_INCIDENT = 'USER_PLANE_RTT_DEGRADED'
WINDOW = '15m'
TRIGGER_SOURCE = 'mcp_subscription'

_CHECKS = {
    'event_id': lambda v: isinstance(v, str) and bool(_EVENT_ID.match(v)),
    'event_type': lambda v: v in EVENT_TYPES,
    'incident_id': lambda v: isinstance(v, str) and bool(_HEX16.match(v)),
    'core': lambda v: v in CORES,
    'network_function': lambda v: v is None or (isinstance(v, str) and bool(_NF.match(v))),
    'severity': lambda v: v in SEVERITIES,
    'status': lambda v: v in STATES,
    'previous_status': lambda v: v is None or v in STATES,
    'observed_at': lambda v: isinstance(v, str) and bool(_TS.match(v)),
    'incident_type': lambda v: v is None or (isinstance(v, str) and bool(_TYPE.match(v))),
}

OPENED = ('Automatic analysis of a network event (trigger: MCP subscription, no user question). The incident event journal recorded '
          'event {event_id}: incident {incident_id} was opened (incident.opened) on core {core}, network function {nf}, severity '
          '{severity}, status {status} (previous status {previous_status}), observed at {observed_at}. '
          'Diagnose this incident: what the data show for {nf} on {core} in the last {window}, which evidence supports the incident, '
          'what is uncertain or not available, and the operational guidance of the applicable playbook for incident {incident_id}.')
RESOLVED = ('Automatic analysis of a network event (trigger: MCP subscription, no user question). The incident event journal recorded '
            'event {event_id}: incident {incident_id} was resolved (incident.resolved) on core {core}, network function {nf}, severity '
            '{severity}, status {status} (previous status {previous_status}), observed at {observed_at}. '
            'Diagnose the resolution of this incident: what the data show now for {nf} on {core} in the last {window}, which evidence '
            'confirms or contradicts the recovery, what is uncertain or not available, and the operational guidance of the applicable '
            'playbook for incident {incident_id}.')


# traffic steering of slice 1 (steering/README.md): the slice-level RTT criterion of a steered slice was met / cleared. The
# analysis only READS the steering state: the automatic switch belongs to the steering control a user started from the chat,
# and an automatic analysis never starts, stops or changes anything (the start and stop tools are not offered to it).
STEERING_OPENED = ('Automatic analysis of a network event (trigger: MCP subscription, no user question). The incident event journal '
                   'recorded event {event_id}: incident {incident_id} of type USER_PLANE_RTT_DEGRADED was opened on core {core}, severity '
                   '{severity}, status {status}, observed at {observed_at}: the declared RTT criterion of a steered slice was met. '
                   'Explain the evidence of incident {incident_id} and read the traffic steering state (UE sessions, observed paths, '
                   'slice RTT windows, the active steering control and its automatic switch). Do not execute anything.')
STEERING_RESOLVED = ('Automatic analysis of a network event (trigger: MCP subscription, no user question). The incident event journal '
                     'recorded event {event_id}: incident {incident_id} of type USER_PLANE_RTT_DEGRADED was resolved on core {core}, '
                     'observed at {observed_at}. Explain what the traffic steering state shows now (UE sessions, observed paths, slice '
                     'RTT windows, the steering control and its verified results). Do not execute anything.')


class InvalidEvent(ValueError):
    """The event cannot be analysed: an allowed field is missing or outside its vocabulary/format."""


def allowed_view(event):
    """The allow-listed fields of `event`, validated. Raises InvalidEvent naming the invalid fields (never their values)."""
    if not isinstance(event, dict):
        raise InvalidEvent('event is not an object')
    bad = [f for f in ALLOWED_FIELDS if f != 'incident_type' and not _CHECKS[f](event.get(f))]
    if bad:
        raise InvalidEvent('invalid or missing fields: %s' % ', '.join(bad))
    view = {f: event.get(f) for f in ALLOWED_FIELDS}
    # incident_type only selects the template (traffic steering): a value outside its format is ignored, never used
    if not _CHECKS['incident_type'](view['incident_type']):
        view['incident_type'] = None
    return view


def build_question(event):
    """(question, core, window) for agent.answer(); deterministic: the same event always gives the same question."""
    v = allowed_view(event)
    if v.get('incident_type') == STEERING_INCIDENT:
        template = STEERING_OPENED if v['event_type'] == 'incident.opened' else STEERING_RESOLVED
    else:
        template = OPENED if v['event_type'] == 'incident.opened' else RESOLVED
    question = template.format(event_id=v['event_id'], incident_id=v['incident_id'], core=v['core'],
                               nf=v['network_function'] or 'not specified', severity=v['severity'], status=v['status'],
                               previous_status=v['previous_status'] or 'none', observed_at=v['observed_at'], window=WINDOW)
    return question, v['core'], WINDOW
