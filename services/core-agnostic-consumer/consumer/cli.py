"""Command line of the core-agnostic consumer (services/README.md).

  python -m consumer.cli --base-url http://127.0.0.1:18080 --core CORE [--window 15m] [--format text|json]
                         [--record DIR | --replay DIR] COMMAND [--nf NF] [--severity S] [--limit N] [--procedure P]

COMMAND: capabilities | nf-health | nf-kpis | log-events | procedures | overview. `overview` reads the capabilities
first and walks the network functions THEY list -- the consumer itself knows no NF of any core.

Exit status: 0 whenever a contract-valid observation was interpreted, including a partial one, an unsupported
capability or an unavailable source (the JSON/text says which); 2 invalid input; 3 analytics-service unreachable;
4 bad response from analytics-service (not JSON, wrong status, or not the observation contract).
"""
import argparse
import json
import re
import sys

from . import __version__
from .client import (OBSERVATION_TYPE, AnalyticsClient, ConsumerError, HttpTransport, RecordingTransport, ReplayTransport,
                     normalize_base_url)
from .interpreter import interpret
from .models import CORES, LOG_SEVERITIES, PROCEDURE_OUTCOMES, PROCEDURES, ContractViolation, parse

COMMANDS = ('capabilities', 'nf-health', 'nf-kpis', 'log-events', 'procedures', 'overview')
_TRACE_ID = re.compile(r'^[0-9a-f]{16,32}$')
EXIT_CODES = {'ok': 0, 'partial_response': 0, 'unsupported_capability': 0, 'source_unavailable': 0,
              'invalid_input': 2, 'analytics_unreachable': 3, 'analytics_bad_response': 4}
_WINDOW = re.compile(r'^[1-9][0-9]{0,3}[smhd]$')
_NF = re.compile(r'^[a-z][a-z0-9]{1,15}$')


def _request(command, core, window, nf, severity, limit, procedure):
    """API parameters of one command: the same names whatever the core."""
    if command == 'capabilities':
        return {'core': core}
    if command in ('nf-health', 'nf-kpis'):
        return {'nf': nf, 'core': core, 'window': window}
    if command == 'log-events':
        return {'core': core, 'window': window, 'network_function': nf, 'severity': severity, 'limit': limit}
    return {'core': core, 'window': window, 'procedure': procedure, 'limit': limit}


def run_command(client, command, core, window=None, nf=None, severity=None, limit=None, procedure=None,
                outcome=None, trace_id=None):
    """One command -> result dict {command, core, request, outcome, rules_evaluated, findings, observation[, error]}.

    For `procedures`, an optional `outcome`/`trace_id` display filter narrows which per-item rows the
    item-level rules list; it never alters the returned `observation` (the full contract answer) nor the
    code path, which stays the same on both cores."""
    request = {k: v for k, v in _request(command, core, window, nf, severity, limit, procedure).items() if v is not None}
    result = {'command': command, 'core': core, 'request': request}
    try:
        doc = client.fetch(command, **request)
        obs = parse(doc, OBSERVATION_TYPE[command], core)
    except ContractViolation as exc:
        return {**result, 'outcome': 'analytics_bad_response', 'error': str(exc), 'rules_evaluated': [], 'findings': [], 'observation': None}
    except ConsumerError as exc:
        return {**result, 'outcome': exc.kind, 'error': exc.detail, 'rules_evaluated': [], 'findings': [], 'observation': None}
    select = {'trace_id': trace_id} if trace_id else ({'outcome': outcome} if outcome else None)
    out = {**result, **interpret(obs, select), 'observation': doc}
    if select:
        out['select'] = select
    return out


def run_overview(client, core, window=None, limit=None):
    """capabilities, then nf-health and nf-kpis of every NF the capabilities list, the core's log events and every
    procedure of the contract."""
    results = [run_command(client, 'capabilities', core)]
    caps = results[0]['observation']
    for nf in (caps['data']['network_functions'] if caps else []):
        results.append(run_command(client, 'nf-health', core, window, nf))
        results.append(run_command(client, 'nf-kpis', core, window, nf))
    results.append(run_command(client, 'log-events', core, window, limit=limit))
    for procedure in PROCEDURES:
        results.append(run_command(client, 'procedures', core, window, limit=limit, procedure=procedure))
    outcomes = sorted({r['outcome'] for r in results})
    errors = [o for o in outcomes if EXIT_CODES[o]]
    return {'command': 'overview', 'core': core, 'request': {'core': core, 'window': window, 'limit': limit},
            'outcome': errors[0] if errors else ('ok' if outcomes == ['ok'] else 'partial_response'),
            'outcomes': outcomes, 'results': results}


def render_json(result):
    return json.dumps({'consumer': {'name': 'core-agnostic-consumer', 'version': __version__}, **result},
                      indent=1, sort_keys=True, ensure_ascii=False) + '\n'


def _render_one(r):
    obs = r.get('observation')
    head = '== %s core=%s %s' % (r['command'], r['core'], ' '.join('%s=%s' % kv for kv in sorted(r['request'].items()) if kv[0] != 'core'))
    lines = [head.rstrip()]
    if obs is None:
        lines.append('outcome %s: %s' % (r['outcome'], r.get('error')))
        return lines
    lines.append('subject %s:%s | status %s | partial %s | outcome %s | observed_at %s' % (
        obs['subject']['kind'], obs['subject']['name'], obs['status'], str(obs['partial']).lower(), r['outcome'], obs['observed_at']))
    lines += ['[%s] %s: %s' % (f['level'], f['rule'], f['message']) for f in r['findings']]
    return lines


def render_text(result):
    if result['command'] == 'overview':
        lines = ['core-agnostic-consumer %s | overview core=%s | outcome %s (%s)' % (
            __version__, result['core'], result['outcome'], ', '.join(result['outcomes']))]
        for r in result['results']:
            lines += [''] + _render_one(r)
    else:
        lines = _render_one(result)
    return '\n'.join(lines) + '\n'


def _invalid(command, core, detail):
    return {'command': command, 'core': core, 'request': {}, 'outcome': 'invalid_input', 'error': detail,
            'rules_evaluated': [], 'findings': [], 'observation': None}


def _check(args):
    if args.core not in CORES:
        return 'core must be one of %s' % ', '.join(CORES)
    if args.window is not None and not _WINDOW.match(args.window):
        return 'window must look like 30s, 15m, 6h or 1d'
    if args.nf is not None and not _NF.match(args.nf):
        return 'nf must be a lower-case network function name'
    if args.command in ('nf-health', 'nf-kpis') and args.nf is None:
        return '%s requires --nf' % args.command
    if args.command in ('capabilities', 'procedures', 'overview') and args.nf is not None:
        return '%s takes no --nf' % args.command
    if args.severity is not None and (args.command != 'log-events' or args.severity not in LOG_SEVERITIES):
        return 'severity applies to log-events only and must be one of %s' % ', '.join(LOG_SEVERITIES)
    if args.command == 'procedures' and args.procedure not in PROCEDURES:
        return 'procedures requires --procedure, one of %s' % ', '.join(PROCEDURES)
    if args.command != 'procedures' and args.procedure is not None:
        return '--procedure applies to the procedures command only'
    if args.limit is not None and not 1 <= args.limit <= 200:
        return 'limit must be between 1 and 200'
    if (args.outcome is not None or args.trace_id is not None) and args.command != 'procedures':
        return '--outcome and --trace-id apply to the procedures command only'
    if args.outcome is not None and args.trace_id is not None:
        return 'use only one of --outcome and --trace-id'
    if args.outcome is not None and args.outcome not in PROCEDURE_OUTCOMES:
        return 'outcome must be one of %s' % ', '.join(PROCEDURE_OUTCOMES)
    if args.trace_id is not None and not _TRACE_ID.match(args.trace_id):
        return 'trace-id must be 16-32 lowercase hex characters'
    return None


def build_parser():
    ap = argparse.ArgumentParser(prog='core-agnostic-consumer', description='Core-agnostic consumer of the analytics-service '
                                 'observation contract: the same commands and rules for every core.')
    ap.add_argument('--base-url', required=True, help='analytics-service base URL, e.g. http://127.0.0.1:18080')
    ap.add_argument('--core', required=True, help='core to observe: %s' % ', '.join(CORES))
    ap.add_argument('--window', default=None, help='observation window, e.g. 15m (default: the service default)')
    ap.add_argument('--format', choices=('text', 'json'), default='text')
    ap.add_argument('--timeout', type=float, default=15.0)
    rec = ap.add_mutually_exclusive_group()
    rec.add_argument('--record', metavar='DIR', help='save every analytics-service answer under DIR')
    rec.add_argument('--replay', metavar='DIR', help='answer from a recording made with --record (no network)')
    ap.add_argument('command', choices=COMMANDS)
    ap.add_argument('--nf', default=None, help='network function (nf-health, nf-kpis; optional filter for log-events)')
    ap.add_argument('--severity', default=None, help='log-events filter: %s' % ', '.join(LOG_SEVERITIES))
    ap.add_argument('--limit', type=int, default=None)
    ap.add_argument('--procedure', default=None, help='procedures: %s' % ', '.join(PROCEDURES))
    ap.add_argument('--outcome', default=None, help='procedures display filter: %s' % ', '.join(PROCEDURE_OUTCOMES))
    ap.add_argument('--trace-id', dest='trace_id', default=None, help='procedures display filter: a single trace id')
    ap.add_argument('--version', action='version', version='core-agnostic-consumer %s' % __version__)
    return ap


def main(argv=None, out=None):
    out = out or sys.stdout
    args = build_parser().parse_args(argv)
    problem = _check(args)
    if problem is None:
        try:
            base = normalize_base_url(args.base_url)
        except ConsumerError as exc:
            problem = exc.detail
    if problem is not None:
        result = _invalid(args.command, args.core, problem)
    else:
        transport = (ReplayTransport(args.replay, base) if args.replay else
                     RecordingTransport(HttpTransport(args.timeout), args.record, base) if args.record else HttpTransport(args.timeout))
        client = AnalyticsClient(base, transport)
        if args.command == 'overview':
            result = run_overview(client, args.core, args.window, args.limit)
        else:
            result = run_command(client, args.command, args.core, args.window, args.nf, args.severity, args.limit,
                                  args.procedure, args.outcome, args.trace_id)
        result['requests'] = [{'endpoint': t, 'parameters': list(p)} for t, p in client.requests]
    out.write(render_json(result) if args.format == 'json' else render_text(result))
    return EXIT_CODES[result['outcome']]


if __name__ == '__main__':
    sys.exit(main())
