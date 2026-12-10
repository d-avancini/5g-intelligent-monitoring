"""Authorisation of a user's chat request for the traffic steering (steering/README.md, "Authorization").

Issued by THIS code while it serves the user's request, never by the model (which never sees it): an HMAC-SHA256 over a
canonical JSON payload bound to the request (request id, digest of the question) and to the exact parameters the agent
validated against the user's text (steering_command.py), with the key of the Secret steering-chat-grant that only the
llm-agent and the steering controller hold. mcp-server forwards it as an opaque string; the controller verifies it,
refuses it after `exp` and consumes its id once. Same format as services/steering-controller/grant.py.
"""
import base64
import hashlib
import hmac
import json
import secrets
import time


class GrantUnavailable(Exception):
    pass


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()


def sign(key, payload):
    raw = canonical(payload)
    return '%s.%s' % (_b64(raw), _b64(hmac.new(key.encode(), raw, hashlib.sha256).digest()))


def read_key(path):
    """The key, read at each issue (a rotated Secret is picked up without a restart); GrantUnavailable when absent."""
    try:
        with open(path, encoding='utf-8') as fh:
            key = fh.read().strip()
    except (OSError, TypeError, UnicodeDecodeError):
        key = ''
    if len(key) < 32:
        raise GrantUnavailable('the steering authorisation key is not configured on the agent')
    return key


def issue(key_path, ttl_s, action, request_id, question, params, now=None):
    """(token, public) for `action` ('start'|'stop') with the validated `params`; `public` is what may be logged or shown
    (grant id, action, request id, times): never the token."""
    now = time.time() if now is None else now
    payload = {'v': 1, 'gid': 'grt_' + secrets.token_hex(8), 'rid': request_id, 'iat': int(now), 'exp': int(now + ttl_s), 'act': action,
               'core': params['core'], 'scope': params['scope'],
               'question_sha256': hashlib.sha256((question or '').encode()).hexdigest()[:16]}
    if action == 'start':
        payload.update({'server': params['server_ipv4'], 'primary': params['primary_path'], 'fallback': params['fallback_path'],
                        'threshold_ms': float(params['latency_threshold_ms'])})
    token = sign(read_key(key_path), payload)
    return token, {'grant_id': payload['gid'], 'action': action, 'request_id': request_id, 'issued_at': payload['iat'],
                   'expires_at': payload['exp']}
