#!/usr/bin/env python3
"""Renders services/llm-agent/response-policy.md -> manifests/llm-agent-response-policy.json
(services/README.md, "Response policy"): the ConfigMap llm-agent-response-policy that llm-agent mounts read-only at /app/config. The file is checked
the way the agent loads it (UTF-8, at most 32 KiB, not empty, a "Policy-Version:" line): a file the agent would refuse is
never rendered. Version and sha256 digest are written as annotations; the text is the ConfigMap data, nothing else.

    python3 scripts/render/render-agent-response-policy.py     (then apply it and restart llm-agent, see services/README.md)
"""
import hashlib
import json
import re
import sys
from pathlib import Path

R = Path(__file__).resolve().parents[2]
SRC = R / 'services' / 'llm-agent' / 'response-policy.md'
OUT = R / 'manifests' / 'llm-agent-response-policy.json'
MAX_BYTES = 32 * 1024                     # services/llm-agent/response_policy.py MAX_BYTES
VERSION = re.compile(r'^Policy-Version:\s*([0-9A-Za-z][0-9A-Za-z.+-]{0,31})\s*$', re.M)


def render(src=SRC):
    """(ConfigMap dict, version, digest) for the policy file; SystemExit with the reason if the agent would refuse it."""
    try:
        raw = Path(src).read_bytes()
        text = raw.decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        sys.exit('%s: not readable as UTF-8 (%s)' % (src, exc))
    if not text.strip():
        sys.exit('%s: empty' % src)
    if len(raw) > MAX_BYTES:
        sys.exit('%s: larger than %d bytes' % (src, MAX_BYTES))
    m = VERSION.search(text)
    if not m:
        sys.exit('%s: no "Policy-Version:" line' % src)
    digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
    cm = {'apiVersion': 'v1', 'kind': 'ConfigMap',
          'metadata': {'name': 'llm-agent-response-policy', 'namespace': 'observability',
                       'labels': {'app': 'llm-agent', 'app.kubernetes.io/name': 'llm-agent', 'app.kubernetes.io/part-of': 'phase4-readonly'},
                       'annotations': {'llm-agent/response-policy-version': m.group(1), 'llm-agent/response-policy-digest': digest,
                                       # deployed value kept from the former layout (the file is now services/llm-agent/response-policy.md)
                                       'llm-agent/response-policy-source': 'config/agent-response-policy.md'}},
          'data': {'agent-response-policy.md': text}}
    return cm, m.group(1), digest


def main():
    cm, version, digest = render()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(cm, indent=2, ensure_ascii=False) + '\n')
    print('%s  version=%s  %s' % (OUT.relative_to(R), version, digest))


if __name__ == '__main__':
    main()
