"""Editable response policy (services/README.md, "Response policy").

The Markdown file services/llm-agent/response-policy.md of the repository sets only the language, style, tone, level of
detail and organisation of the text written for the user. It reaches the container from the ConfigMap
llm-agent-response-policy, mounted read-only, at AGENT_RESPONSE_POLICY_PATH, and is read once at start-up. It is
appended to the system prompt after the rules: the response schema, grounding, evidence, deterministic confidence,
limitations, playbook-only suggestions, security and read-only behaviour stay in the code and do not depend on it.

A missing, unreadable, empty, oversized or unversioned file is a configuration error: /ready answers 503 and every
question gets the typed error policy_unavailable -- never an answer without the policy. Only the path, the version,
the digest, the size and the outcome are ever logged or exposed, never the text.
"""
import hashlib
import re
from pathlib import Path

DEFAULT_PATH = '/app/config/agent-response-policy.md'
MAX_BYTES = 32 * 1024
_VERSION = re.compile(r'^Policy-Version:\s*([0-9A-Za-z][0-9A-Za-z.+-]{0,31})\s*$', re.M)


class ResponsePolicy:
    def __init__(self, path, text=None, version=None, digest=None, size=None, error=None):
        self.path, self.text, self.version, self.digest, self.size, self.error = path, text, version, digest, size, error

    @property
    def ok(self):
        return self.error is None

    @classmethod
    def load(cls, path):
        def fail(reason):
            return cls(path, error=reason)
        try:
            raw = Path(path).read_bytes()
        except FileNotFoundError:
            return fail('file not found')
        except IsADirectoryError:
            return fail('path is a directory')
        except OSError as exc:
            return fail('file not readable (%s)' % type(exc).__name__)
        if len(raw) > MAX_BYTES:
            return fail('file larger than %d bytes' % MAX_BYTES)
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            return fail('file is not UTF-8')
        if not text.strip():
            return fail('file is empty')
        m = _VERSION.search(text)
        if not m:
            return fail('no "Policy-Version:" line')
        return cls(path, text=text.strip(), version=m.group(1), digest='sha256:' + hashlib.sha256(raw).hexdigest(), size=len(raw))

    def public(self):
        """Non-sensitive description for /ready and the logs: never the text."""
        return {'loaded': self.ok, 'path': self.path, 'version': self.version, 'digest': self.digest, 'bytes': self.size,
                'error': self.error}
