"""Authorisation of a chat request (steering/README.md, "Authorization").

The user's intentional chat request IS the authorisation of this bounded use case: no operator approval, no token typed
by a human. The llm-agent's code (never the model) issues it while it serves the request, as an HMAC-SHA256 over a
canonical JSON payload bound to the request and to the exact parameters, with a key that only the llm-agent and this
controller hold (Secret steering-chat-grant; the MCP Server forwards it as an opaque string and cannot mint one):

  {"v": 1, "gid": "grt_<16 hex>", "rid": <agent request id>, "iat": <epoch>, "exp": <epoch>, "act": "start"|"stop",
   "core": "free5gc", "scope": "slice-1", "server": "10.10.10.10", "primary": "edge-1", "fallback": "edge-2",
   "threshold_ms": 30.0, "question_sha256": "<first 16 hex>"}

A grant authorises ONE operation with exactly these parameters, once (its id is consumed in the store), until it expires.
A field invented by the model, a sentence in a log or `approved=true` cannot produce one.
"""
import base64
import hashlib
import hmac
import json
import re

GID_RE = re.compile(r'^grt_[0-9a-f]{16}$')
START_KEYS = ('core', 'scope', 'server', 'primary', 'fallback', 'threshold_ms')


class GrantError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def _unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()


def sign(key, payload):
    """Used by the llm-agent (same code there) and by the tests."""
    raw = canonical(payload)
    return '%s.%s' % (_b64(raw), _b64(hmac.new(key.encode(), raw, hashlib.sha256).digest()))


def verify(key, token, action, now, max_age_s):
    """The payload of a valid, unexpired grant for `action`; GrantError otherwise (never says which part was wrong
    beyond a category: malformed, signature, expired, action)."""
    if not key:
        raise GrantError('grant_not_configured', 'The chat authorisation key is not configured.')
    if not isinstance(token, str) or token.count('.') != 1 or len(token) > 2048:
        raise GrantError('grant_invalid', 'Malformed authorisation.')
    body, sig = token.split('.')
    try:
        raw, got = _unb64(body), _unb64(sig)
    except (ValueError, TypeError):
        raise GrantError('grant_invalid', 'Malformed authorisation.') from None
    want = hmac.new(key.encode(), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(want, got):
        raise GrantError('grant_invalid', 'The authorisation is not valid.')
    try:
        payload = json.loads(raw)
    except ValueError:
        raise GrantError('grant_invalid', 'Malformed authorisation.') from None
    if payload.get('v') != 1 or not GID_RE.match(str(payload.get('gid'))) or payload.get('act') != action:
        raise GrantError('grant_invalid', 'The authorisation does not cover this operation.')
    iat, exp = payload.get('iat'), payload.get('exp')
    if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)) or now > exp or now - iat > max_age_s or iat > now + 30:
        raise GrantError('grant_expired', 'The authorisation has expired: send the request again from the chat.')
    return payload


def matches(payload, params):
    """The request parameters are exactly those the grant was issued for."""
    for k in START_KEYS:
        a, b = payload.get(k), params.get(k)
        if k == 'threshold_ms':
            try:
                if abs(float(a) - float(b)) > 1e-9:
                    return False
            except (TypeError, ValueError):
                return False
        elif a != b:
            return False
    return True
