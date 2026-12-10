"""Structured audit trail of every tool call (services/README.md, "Audit").

One JSON object per line on stdout, logger `mcp-server.audit`. Fields are an explicit allow-list: the
record never contains tokens, Secrets, prompts, raw payloads, log lines or SUPIs -- only the tool name, the
validated scope (core/window, both from closed vocabularies), the outcome and counts.
"""
import json
import logging
import re
import sys
import time

AUDIT_FIELDS = ('ts', 'event', 'request_id', 'client_id', 'authenticated', 'tool', 'core', 'window', 'outcome',
                'duration_ms', 'partial', 'items', 'error_category')
_CLIENT_ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')
_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9-]{8,64}$')
_CORE_VALUES = ('free5gc', 'oai', 'all')
_WINDOW_RE = re.compile(r'^[1-9][0-9]{0,3}[smhd]$')


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = getattr(record, 'audit', None)
        if payload is not None:
            return json.dumps(payload, sort_keys=True)
        return json.dumps({'ts': _now(), 'level': record.levelname, 'logger': record.name, 'message': record.getMessage()})


def _now():
    t = time.time()
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t)) + '.%03dZ' % int((t % 1) * 1000)


def configure_logging(level='INFO'):
    root = logging.getLogger()
    if not any(getattr(h, '_mcp_json', False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_JsonFormatter())
        handler._mcp_json = True
        root.handlers = [handler]
    root.setLevel(level)
    # Request lines of the HTTP clients carry upstream URLs with query strings: not audit material.
    for noisy in ('httpx', 'httpx2', 'httpcore', 'httpcore2'):
        logging.getLogger(noisy).setLevel(logging.WARNING)


logger = logging.getLogger('mcp-server.audit')


def safe_client_id(raw):
    raw = (raw or '').strip().lower()
    return raw if _CLIENT_ID_RE.match(raw) else 'unidentified'


def safe_request_id(raw):
    raw = (raw or '').strip()
    return raw if _REQUEST_ID_RE.match(raw) else None


def record(tool, outcome, duration_ms, request_id=None, client_id='unidentified', authenticated=False, core=None,
           window=None, partial=None, items=None, error_category=None):
    """Emits one audit record. `core`/`window` are dropped unless they are from the closed vocabularies
    (a rejected call may carry arbitrary caller text there, which must not reach the log)."""
    entry = {
        'ts': _now(), 'event': 'mcp_tool_call', 'request_id': safe_request_id(request_id), 'client_id': safe_client_id(client_id),
        'authenticated': bool(authenticated), 'tool': tool, 'core': core if core in _CORE_VALUES else None,
        'window': window if isinstance(window, str) and _WINDOW_RE.match(window) else None, 'outcome': outcome,
        'duration_ms': round(float(duration_ms), 1), 'partial': partial, 'items': items, 'error_category': error_category,
    }
    entry = {k: entry[k] for k in AUDIT_FIELDS}
    logger.info('audit', extra={'audit': entry})
    return entry
