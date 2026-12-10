"""Declarative, versioned operational playbooks (services/README.md, "Operational playbooks").

The catalogue (config/operational-playbooks.yaml) is DATA: no code, no shell command, no template. It is
validated strictly at load time -- an invalid catalogue is an explicit error, never a silent fallback -- and
every playbook and action must declare `automatic_execution: false`. The analytics-service only SELECTS
playbooks and FILTERS their items against the real incident context; nothing here executes anything.

Selection, for one context (an incident, or a situation such as "no anomaly detected"):
  * a playbook applies when its incident_types, cores and network_functions match, its required_evidence
    buckets are non-empty and all its applicability_conditions hold; otherwise it is listed under
    `not_selected` with the reason;
  * each check/action is returned only if its own evidence_required and applicability_conditions hold;
    an action whose conditions fail is listed under `withheld_actions` with the reason, never returned;
  * every returned item carries playbook_id, playbook_version, priority, risk, manual=true, the evidence it
    requires, why it applies and how to verify it.

Conditions are a closed, side-effect-free vocabulary: {field, op, value} with op in eq, ne, in, not_in,
contains, not_contains, gte, lte, present, absent, or {any_of: [conditions]}; `field` is a dotted path in the
context documented in CONTEXT_FIELDS.
"""
import os

import yaml

SCHEMA_VERSION = 1
INCIDENT_TYPES = ('NF_UNAVAILABLE', 'NF_DEGRADATION', 'TELEMETRY_UNAVAILABLE', 'PROCEDURE_FAILURE', 'PROCEDURE_UNKNOWN',
                  'NWDAF_PIPELINE_DEGRADED')
SITUATIONS = ('NO_ANOMALY_DETECTED', 'INSUFFICIENT_DATA', 'BACKEND_UNAVAILABLE', 'NWDAF_ABNORMAL_UNCALIBRATED')
CORES = ('free5gc', 'oai')
CHECK_KINDS = ('read_only_check',)
ACTION_KINDS = ('zero_risk', 'manual_mitigation', 'disruptive')
RISKS = ('none', 'low', 'medium', 'high')
EVIDENCE = ('metrics', 'logs', 'traces', 'nwdaf')
OPS = ('eq', 'ne', 'in', 'not_in', 'contains', 'not_contains', 'gte', 'lte', 'present', 'absent')
CONTEXT_FIELDS = ('incident_type', 'state', 'severity', 'core', 'network_function', 'correlation_type', 'correlation_confidence',
                  'evidence_counts.metrics', 'evidence_counts.logs', 'evidence_counts.traces', 'evidence_counts.nwdaf',
                  'degraded_signals', 'active_rule_signals', 'unavailable_sources', 'platform_state', 'telemetry_state',
                  'nf_status', 'procedure_status', 'http_status_code', 'open_incidents', 'situations')
PLAYBOOK_KEYS = {'id', 'version', 'title', 'incident_types', 'cores', 'network_functions', 'required_evidence',
                 'applicability_conditions', 'possible_causes', 'recommended_checks', 'recommended_actions',
                 'verification_steps', 'risk', 'rollback', 'limitations', 'references', 'automatic_execution'}
ITEM_KEYS = {'id', 'text', 'kind', 'priority', 'risk', 'evidence_required', 'applicability_conditions', 'verification',
             'reference', 'automatic_execution'}
DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config', 'operational-playbooks.yaml')


class PlaybookError(ValueError):
    pass


def _fail(where, msg):
    raise PlaybookError('%s: %s' % (where, msg))


def _str(v, where, name, required=True):
    if v is None and not required:
        return
    if not isinstance(v, str) or not v.strip():
        _fail(where, '%s must be a non-empty string' % name)


def _str_list(v, where, name, allowed=None, allow_empty=True):
    if not isinstance(v, list) or (not allow_empty and not v):
        _fail(where, '%s must be a %slist' % (name, '' if allow_empty else 'non-empty '))
    for x in v:
        _str(x, where, name)
        if allowed is not None and x not in allowed:
            _fail(where, '%s: %r not in %s' % (name, x, list(allowed)))


def _conditions(v, where):
    if not isinstance(v, list):
        _fail(where, 'applicability_conditions must be a list')
    for c in v:
        if not isinstance(c, dict):
            _fail(where, 'a condition must be a mapping')
        if set(c) == {'any_of'}:
            if not c['any_of']:
                _fail(where, 'any_of must not be empty')
            _conditions(c['any_of'], where)
            continue
        if not {'field', 'op'} <= set(c) <= {'field', 'op', 'value'}:
            _fail(where, 'condition keys must be field, op[, value]: %s' % sorted(c))
        if c['field'] not in CONTEXT_FIELDS:
            _fail(where, 'unknown condition field %r' % c['field'])
        if c['op'] not in OPS:
            _fail(where, 'unknown condition op %r' % c['op'])
        if c['op'] not in ('present', 'absent') and 'value' not in c:
            _fail(where, 'condition %s/%s needs a value' % (c['field'], c['op']))


def _item(item, where, kinds):
    if not isinstance(item, dict):
        _fail(where, 'item must be a mapping')
    extra = set(item) - ITEM_KEYS
    if extra:
        _fail(where, 'unknown item keys %s' % sorted(extra))
    w = '%s/%s' % (where, item.get('id'))
    _str(item.get('id'), w, 'id')
    _str(item.get('text'), w, 'text')
    _str(item.get('verification'), w, 'verification')
    if item.get('kind') not in kinds:
        _fail(w, 'kind must be one of %s' % list(kinds))
    if not isinstance(item.get('priority'), int) or isinstance(item.get('priority'), bool) or not 1 <= item['priority'] <= 9:
        _fail(w, 'priority must be an integer 1..9')
    if item.get('risk') not in RISKS:
        _fail(w, 'risk must be one of %s' % list(RISKS))
    if item['kind'] == 'read_only_check' and item['risk'] != 'none':
        _fail(w, 'a read-only check has risk none')
    if item['kind'] == 'disruptive' and item['risk'] not in ('medium', 'high'):
        _fail(w, 'a disruptive action has risk medium or high')
    _str_list(item.get('evidence_required', []), w, 'evidence_required', EVIDENCE)
    _conditions(item.get('applicability_conditions', []), w)
    _str(item.get('reference'), w, 'reference', required=False)
    if item.get('automatic_execution', False) is not False:
        _fail(w, 'automatic_execution must be false')
    for text in (item['text'], item['verification'], item.get('reference') or ''):
        if any(tok in text for tok in ('kubectl ', 'helm ', 'docker ', 'sudo ', 'curl ', '$(', '`')):
            _fail(w, 'items carry no shell command (reference the documented procedure instead)')


def validate(doc):
    if not isinstance(doc, dict):
        raise PlaybookError('catalogue must be a mapping')
    if doc.get('schema_version') != SCHEMA_VERSION:
        raise PlaybookError('schema_version must be %d' % SCHEMA_VERSION)
    _str(doc.get('catalog_version'), 'catalogue', 'catalog_version')
    pbs = doc.get('playbooks')
    if not isinstance(pbs, list) or not pbs:
        raise PlaybookError('playbooks must be a non-empty list')
    ids, item_ids = set(), set()
    for pb in pbs:
        if not isinstance(pb, dict):
            raise PlaybookError('a playbook must be a mapping')
        where = 'playbook %s' % pb.get('id')
        missing, extra = PLAYBOOK_KEYS - set(pb), set(pb) - PLAYBOOK_KEYS
        if missing or extra:
            _fail(where, 'missing keys %s, unknown keys %s' % (sorted(missing), sorted(extra)))
        _str(pb['id'], where, 'id')
        if pb['id'] in ids:
            _fail(where, 'duplicate id')
        ids.add(pb['id'])
        if not isinstance(pb['version'], int) or isinstance(pb['version'], bool) or pb['version'] < 1:
            _fail(where, 'version must be a positive integer')
        _str(pb['title'], where, 'title')
        _str_list(pb['incident_types'], where, 'incident_types', INCIDENT_TYPES + SITUATIONS, allow_empty=False)
        _str_list(pb['cores'], where, 'cores', CORES, allow_empty=False)
        _str_list(pb['network_functions'], where, 'network_functions', allow_empty=False)
        _str_list(pb['required_evidence'], where, 'required_evidence', EVIDENCE)
        _conditions(pb['applicability_conditions'], where)
        _str_list(pb['possible_causes'], where, 'possible_causes')
        for kind_set, key in ((CHECK_KINDS, 'recommended_checks'), (ACTION_KINDS, 'recommended_actions')):
            if not isinstance(pb[key], list):
                _fail(where, '%s must be a list' % key)
            for item in pb[key]:
                _item(item, '%s %s' % (where, key), kind_set)
                uid = (pb['id'], item['id'])
                if uid in item_ids:
                    _fail(where, 'duplicate item id %s' % item['id'])
                item_ids.add(uid)
        if not pb['recommended_checks']:
            _fail(where, 'at least one read-only check is required')
        _str_list(pb['verification_steps'], where, 'verification_steps', allow_empty=False)
        if pb['risk'] not in RISKS:
            _fail(where, 'risk must be one of %s' % list(RISKS))
        _str(pb['rollback'], where, 'rollback')
        _str_list(pb['limitations'], where, 'limitations')
        _str_list(pb['references'], where, 'references')
        if pb['automatic_execution'] is not False:
            _fail(where, 'automatic_execution must be false')
    return doc


def load(path=None):
    path = path or os.environ.get('PLAYBOOKS_PATH') or DEFAULT_PATH
    try:
        with open(path, encoding='utf-8') as f:
            doc = yaml.safe_load(f)
    except OSError as exc:
        raise PlaybookError('cannot read %s: %s' % (path, exc)) from None
    except yaml.YAMLError as exc:
        raise PlaybookError('invalid YAML in %s: %s' % (path, exc)) from None
    return Catalog(validate(doc), path)


# ------------------------------------------------------------------------------------------ evaluation
def _get(ctx, field):
    cur = ctx
    for part in field.split('.'):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _holds(ctx, cond):
    if 'any_of' in cond:
        return any(_holds(ctx, c) for c in cond['any_of'])
    v, op, want = _get(ctx, cond['field']), cond['op'], cond.get('value')
    if op == 'present':
        return v is not None and v != []
    if op == 'absent':
        return v is None or v == []
    if op == 'eq':
        return v == want
    if op == 'ne':
        return v != want
    if op == 'in':
        return v in want
    if op == 'not_in':
        return v not in want
    if op == 'contains':
        return isinstance(v, list) and want in v
    if op == 'not_contains':
        return not (isinstance(v, list) and want in v)
    if op in ('gte', 'lte'):
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return False
        return v >= want if op == 'gte' else v <= want
    return False


def _describe(cond):
    if 'any_of' in cond:
        return 'una fra (%s)' % ' | '.join(_describe(c) for c in cond['any_of'])
    if cond['op'] in ('present', 'absent'):
        return '%s %s' % (cond['field'], cond['op'])
    return '%s %s %s' % (cond['field'], cond['op'], cond['value'])


def _evidence_ok(ctx, needed):
    counts = ctx.get('evidence_counts') or {}
    return [b for b in needed if not counts.get(b)]


class Catalog:
    def __init__(self, doc, path=None):
        self.doc = doc
        self.path = path
        self.catalog_version = doc['catalog_version']
        self.schema_version = doc['schema_version']
        self.playbooks = doc['playbooks']

    def summary(self):
        return {'schema_version': self.schema_version, 'catalog_version': self.catalog_version,
                'playbooks': [{'id': p['id'], 'version': p['version'], 'title': p['title'], 'incident_types': p['incident_types']}
                              for p in self.playbooks]}

    def _matches(self, pb, ctx, kinds):
        if not set(pb['incident_types']) & set(kinds):
            return None
        if ctx.get('core') not in pb['cores']:
            return 'core %s non coperto' % ctx.get('core')
        nfs = pb['network_functions']
        if 'any' not in nfs and ctx.get('network_function') not in nfs:
            return 'funzione di rete %s non coperta' % ctx.get('network_function')
        missing = _evidence_ok(ctx, pb['required_evidence'])
        if missing:
            return 'evidenza richiesta assente: %s' % ', '.join(missing)
        failed = [_describe(c) for c in pb['applicability_conditions'] if not _holds(ctx, c)]
        if failed:
            return 'condizioni non soddisfatte: %s' % '; '.join(failed)
        return ''

    def select(self, ctx):
        """`ctx` keys: see CONTEXT_FIELDS. Its kinds are the incident type (if any) plus its situations."""
        kinds = ([ctx['incident_type']] if ctx.get('incident_type') else []) + list(ctx.get('situations') or [])
        out = {'catalog_version': self.catalog_version, 'playbooks': [], 'recommended_checks': [], 'recommended_actions': [],
               'withheld_actions': [], 'verification_steps': [], 'risks': [], 'limitations': [], 'not_selected': [],
               'automatic_execution': False}
        for pb in self.playbooks:
            verdict = self._matches(pb, ctx, kinds)
            if verdict is None:
                continue
            if verdict:
                out['not_selected'].append({'playbook_id': pb['id'], 'playbook_version': pb['version'], 'reason': verdict})
                continue
            reason = self._why(pb, ctx, kinds)
            out['playbooks'].append({'playbook_id': pb['id'], 'playbook_version': pb['version'], 'title': pb['title'],
                                     'risk': pb['risk'], 'possible_causes': pb['possible_causes'], 'rollback': pb['rollback'],
                                     'limitations': pb['limitations'], 'references': pb['references'],
                                     'applicability_reason': reason, 'automatic_execution': False})
            for key in ('recommended_checks', 'recommended_actions'):
                for item in pb[key]:
                    missing = _evidence_ok(ctx, item.get('evidence_required', []))
                    failed = [_describe(c) for c in item.get('applicability_conditions', []) if not _holds(ctx, c)]
                    if missing or failed:
                        if key == 'recommended_actions':
                            why = ('evidenza richiesta assente: %s' % ', '.join(missing)) if missing else \
                                  'condizioni non soddisfatte: %s' % '; '.join(failed)
                            out['withheld_actions'].append({'playbook_id': pb['id'], 'playbook_version': pb['version'],
                                                            'item_id': item['id'], 'kind': item['kind'], 'reason': why})
                        continue
                    conds = [_describe(c) for c in item.get('applicability_conditions', [])]
                    out[key].append({
                        'playbook_id': pb['id'], 'playbook_version': pb['version'], 'item_id': item['id'], 'text': item['text'],
                        'kind': item['kind'], 'priority': item['priority'], 'risk': item['risk'], 'manual': True,
                        'automatic_execution': False, 'evidence_required': item.get('evidence_required', []),
                        'applicability_reason': reason + ('; ' + '; '.join(conds) if conds else ''),
                        'verification': item['verification'], 'reference': item.get('reference'),
                    })
            out['verification_steps'] += [{'playbook_id': pb['id'], 'playbook_version': pb['version'], 'text': s}
                                          for s in pb['verification_steps']]
            out['risks'].append({'playbook_id': pb['id'], 'playbook_version': pb['version'], 'risk': pb['risk']})
            out['limitations'] += [x for x in pb['limitations'] if x not in out['limitations']]
        for key in ('recommended_checks', 'recommended_actions'):
            out[key].sort(key=lambda i: (i['priority'], i['playbook_id'], i['item_id']))
        return out

    @staticmethod
    def _why(pb, ctx, kinds):
        parts = ['tipo %s' % '/'.join(sorted(set(pb['incident_types']) & set(kinds)))]
        if ctx.get('state'):
            parts.append('stato %s' % ctx['state'])
        counts = ctx.get('evidence_counts') or {}
        ev = ', '.join('%s %d' % (b, counts[b]) for b in EVIDENCE if counts.get(b))
        if ev:
            parts.append('evidenza: %s' % ev)
        parts += [_describe(c) for c in pb['applicability_conditions']]
        return '; '.join(parts)
