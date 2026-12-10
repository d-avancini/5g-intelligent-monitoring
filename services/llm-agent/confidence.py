"""Deterministic confidence of an answer (services/README.md, "Grounding, confidence and limitations").

The model may explain a confidence but never chooses it: the agent computes it from what the tools actually
returned. Factors (each reported in `assessment.factors`, each downgrade explained in `assessment.reasons`):

  sources      every executed tool answered and no source was declared unavailable
  complete     the tools a question of this kind needs were called and answered, nothing partial
  fresh        no stale sample in the evidence
  concordant   no contradiction between sources (e.g. NF health 'up' while NF_AVAILABILITY is 0, or while
               an NF_UNAVAILABLE incident for the same NF is open)
  known        the central status is not 'unknown' (NF health, incident state)
  grounded     every number/identifier/NF of the answer is supported by the data (evidence.grounding)
  incident     the correlation confidence of the incidents the answer rests on (high/medium/low)

  high    sources, complete, fresh, concordant, known and grounded all hold, incident confidence not lower
  medium  sufficient evidence with non-critical limits: partial/unavailable source, a missing needed tool, some
          stale or unknown data outside the central status, incident confidence medium
  low     scarce, mostly stale, contradictory or partly unverified evidence, central status unknown,
          incident confidence low
  diagnosis 'unknown' (confidence low) when no tool returned any data at all.
"""
ORDER = {'high': 3, 'medium': 2, 'low': 1}
# tools a question of each kind needs: ('all', {...}) every one of them, ('any', {...}) at least one
NEEDED = {'nf_status': ('all', {'get_nf_health', 'get_kpis'}), 'anomalies': ('all', {'get_anomalies'}),
          'incident': ('any', {'get_incident_evidence', 'get_operational_guidance'}),
          'suggestion': ('all', {'get_operational_guidance'}), 'trace': ('any', {'get_trace', 'get_procedures'})}


def missing_tools(question_kind, called):
    mode, tools = NEEDED.get(question_kind, ('all', set()))
    if mode == 'any':
        return [] if tools & set(called) else ['|'.join(sorted(tools))]
    return sorted(tools - set(called))


def _cap(level, cap):
    return cap if ORDER[cap] < ORDER[level] else level


def _walk(value, out):
    """Collects freshness and status markers anywhere in one tool payload."""
    if isinstance(value, dict):
        if value.get('fresh') is False:
            out['stale'] += 1
        if value.get('fresh') is True:
            out['fresh'] += 1
        if value.get('status') == 'stale' or value.get('telemetry_state') == 'stale':
            out['stale'] += 1
        if value.get('status') == 'unknown':
            out['unknown'] += 1
        for v in value.values():
            _walk(v, out)
    elif isinstance(value, list):
        for v in value:
            _walk(v, out)


def _contradictions(by_tool):
    out = []
    healths = [d for d in by_tool.get('get_nf_health', []) if isinstance(d, dict)]
    open_unavailable = {}
    for d in by_tool.get('get_incidents', []):
        for i in (d or {}).get('incidents') or []:
            if i.get('type') == 'NF_UNAVAILABLE' and i.get('state', i.get('status')) in ('pending', 'active'):
                for nf in i.get('affected_network_functions') or []:
                    open_unavailable[(i.get('core'), nf)] = i.get('incident_id')
    for h in healths:
        kpis = {k.get('name'): k.get('value') for k in h.get('kpis') or [] if isinstance(k, dict)}
        avail = kpis.get('NF_AVAILABILITY')
        if h.get('status') == 'up' and avail == 0:
            out.append('%s is up but NF_AVAILABILITY is 0' % h.get('network_function'))
        if h.get('status') == 'down' and avail == 1:
            out.append('%s is down but NF_AVAILABILITY is 1' % h.get('network_function'))
        key = (h.get('core'), h.get('network_function'))
        if h.get('status') == 'up' and key in open_unavailable:
            out.append('%s is up but the NF_UNAVAILABLE incident %s is open' % (key[1], open_unavailable[key]))
    return out


def _incident_confidence(by_tool):
    levels = []
    for d in by_tool.get('get_operational_guidance', []):
        c = ((d or {}).get('correlation') or {}).get('confidence')
        if c in ORDER:
            levels.append(c)
    for d in by_tool.get('get_incidents', []):
        for i in (d or {}).get('incidents') or []:
            c = (i.get('correlation') or {}).get('confidence')
            if c in ORDER and i.get('state', i.get('status')) != 'resolved':
                levels.append(c)
    return min(levels, key=lambda x: ORDER[x]) if levels else None


def assess(question_kind, executed, outcomes, grounding, unavailable, model_confidence=None):
    """executed: [(tool_name, outcome)] for the calls that ran; outcomes expose .ok, .partial, .structured.
    Returns {'confidence', 'diagnosis', 'factors', 'reasons', 'model_proposed'}."""
    ok = [(name, o) for name, o in executed if o.ok]
    by_tool = {}
    for name, o in ok:
        by_tool.setdefault(name, []).append((o.structured or {}).get('data'))
    marks = {'stale': 0, 'fresh': 0, 'unknown': 0}
    for _, o in ok:
        _walk((o.structured or {}).get('data'), marks)
    healths = [d for d in by_tool.get('get_nf_health', []) if isinstance(d, dict)]
    guidance = [d for d in by_tool.get('get_operational_guidance', []) if isinstance(d, dict)]
    central_unknown = any(h.get('status') == 'unknown' for h in healths) or any(g.get('state') == 'unknown' for g in guidance)
    missing = missing_tools(question_kind, by_tool)
    contradictions = _contradictions(by_tool)
    inc_conf = _incident_confidence(by_tool)
    errors = [name for name, o in executed if not o.ok]
    partial = any(o.partial for _, o in ok)
    factors = {
        'sources': not errors and not unavailable,
        'complete': not missing and not partial,
        'fresh': marks['stale'] == 0,
        'concordant': not contradictions,
        'known': not central_unknown,
        'grounded': bool((grounding or {}).get('ok', False)),
        'incident_confidence': inc_conf,
    }
    reasons = []
    if not ok:
        return {'confidence': 'low', 'diagnosis': 'unknown', 'factors': factors, 'model_proposed': model_confidence,
                'reasons': ['no tool returned data: insufficient evidence, no diagnosis']}
    level = 'high'
    if errors:
        level = _cap(level, 'medium')
        reasons.append('tools in error: %s' % ', '.join(sorted(set(errors))))
    if unavailable:
        level = _cap(level, 'medium')
        reasons.append('unavailable sources: %s' % ', '.join(sorted(unavailable)))
    if partial:
        level = _cap(level, 'medium')
        reasons.append('partial results')
    if missing:
        level = _cap(level, 'medium')
        reasons.append('needed tools not used: %s' % ', '.join(missing))
    if marks['stale']:
        stale_majority = marks['stale'] >= max(1, marks['fresh'])
        level = _cap(level, 'low' if stale_majority else 'medium')
        reasons.append('stale data (%d samples)%s' % (marks['stale'], ', mostly stale' if stale_majority else ''))
    if marks['unknown'] and not central_unknown:
        level = _cap(level, 'medium')
        reasons.append('unknown evaluations present (%d)' % marks['unknown'])
    if central_unknown:
        level = _cap(level, 'low')
        reasons.append('the central state is unknown: insufficient evidence for a diagnosis')
    if contradictions:
        level = _cap(level, 'low')
        reasons.append('contradictory sources: %s' % '; '.join(contradictions))
    if not factors['grounded']:
        level = _cap(level, 'low')
        reasons.append('claims not verified by grounding')
    if inc_conf in ('medium', 'low'):
        level = _cap(level, inc_conf)
        reasons.append('correlation confidence of the incident: %s' % inc_conf)
    if not reasons:
        reasons.append('complete, fresh and concordant sources; grounding complete')
    return {'confidence': level, 'diagnosis': 'unknown' if central_unknown else 'available', 'factors': factors,
            'reasons': reasons, 'model_proposed': model_confidence}
