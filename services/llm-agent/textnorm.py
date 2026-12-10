"""Deterministic normalisation of the model's final text (services/README.md, "Agent loop").

The answer is shown as plain text (API clients, the web interface renders it with textContent), so Markdown
emphasis and inline-code markers are removed, keeping the words apart; a status value glued to the verb in
front of it ("risultanonormal", observed with gpt-6-luna) is split again. Only these narrow, testable repairs:
the grammatical quality of a model's text cannot be guaranteed deterministically and is not attempted.
Identifiers (ABNORMAL_BEHAVIOUR, SESS_SUCC_RATIO, trace ids) are never touched.
"""
import re

STATUS_WORDS = ('normal', 'unknown', 'up', 'down', 'degraded', 'partial', 'available', 'unavailable', 'ready', 'active',
                'inactive', 'resolved', 'insufficient_data', 'not_ready', 'complete')
_VERBS = ('risulta', 'risultano', 'risultava', 'risultavano', 'appare', 'appaiono', 'resta', 'restano', 'rimane', 'rimangono',
          'è', 'sono', 'era', 'erano', 'stato', 'stati', 'status', 'state', 'is', 'are', 'was', 'were')
_GLUED = re.compile(r'\b(%s)(%s)\b' % ('|'.join(_VERBS), '|'.join(sorted(STATUS_WORDS, key=len, reverse=True))), re.I)
_BOLD = re.compile(r'\*\*(?=\S)(.+?)(?<=\S)\*\*|(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)', re.S)
_CODE = re.compile(r'`([^`\n]{1,120})`')


def _code(m):
    s, e, text = m.start(), m.end(), m.string
    before = text[s - 1] if s > 0 else ' '
    after = text[e] if e < len(text) else ' '
    out = m.group(1)
    if before.isalnum():
        out = ' ' + out
    if after.isalnum():
        out = out + ' '
    return out


def normalize(text):
    """Plain-text answer: no Markdown emphasis or inline-code markers, status values separated from the verb."""
    if not isinstance(text, str) or not text:
        return text
    out = _BOLD.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), text)
    out = _CODE.sub(_code, out)
    out = _GLUED.sub(r'\1 \2', out)
    return out
