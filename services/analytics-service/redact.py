"""Redaction/pseudonymization of sensitive identifiers before they leave the service (Phase 5).

Pseudonymization, not masking: the same SUPI always redacts to the same short token within one process,
so two log events about the same subscriber still correlate (Phase 7's contextual correlation can use
`supi_ref`) without ever exposing the digits. The salt is process-local and never persisted or logged, so
a token cannot be reversed to the real SUPI/IMSI even by someone reading the service's own logs.
"""
import hashlib
import os
import re

_SALT = os.urandom(16)
_cache = {}

SUPI_RE = re.compile(r'\b(?:imsi|nai|gci|gli)-[0-9a-zA-Z.@_-]+\b', re.I)
BARE_IMSI_RE = re.compile(r'(?<![\w.-])\d{14,15}(?![\w.-])')
TOKEN_RE = re.compile(r'\b(?:Bearer|Basic)\s+[A-Za-z0-9._-]{8,}\b')
KEY_VALUE_SECRET_RE = re.compile(r'(?i)\b(password|passwd|secret|api[_-]?key|opc|permanentkey)\s*[=:]\s*[^\s,;]{4,}')
IPV4_RE = re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}\b')


def pseudonymize(value):
    """Stable 8-hex-char token for one sensitive string; never reversible (salted, in-memory only)."""
    if value not in _cache:
        _cache[value] = hashlib.sha256(_SALT + value.encode('utf-8', 'replace')).hexdigest()[:8]
    return _cache[value]


def pseudonymize_supi(supi):
    return 'supi-' + pseudonymize(supi) if supi else supi


def redact_text(text, keep_ips=True):
    """Best-effort redaction of a free-text log line: SUPI/IMSI-shaped tokens are pseudonymized (kept
    correlatable), bearer/basic tokens and key=value secrets are dropped outright. IP addresses are kept
    by default (they are operationally needed and are not personal data in this lab), but callers that
    build `example` fields for a wider audience may pass keep_ips=False."""
    if not isinstance(text, str):
        return text
    text = SUPI_RE.sub(lambda m: pseudonymize_supi(m.group(0)), text)
    text = BARE_IMSI_RE.sub(lambda m: 'imsi-' + pseudonymize(m.group(0)), text)
    text = TOKEN_RE.sub('[REDACTED_TOKEN]', text)
    text = KEY_VALUE_SECRET_RE.sub(lambda m: m.group(1) + '=[REDACTED]', text)
    if not keep_ips:
        text = IPV4_RE.sub('[REDACTED_IP]', text)
    return text
