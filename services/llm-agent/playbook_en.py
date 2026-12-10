"""English presentation of operational playbook items (services/README.md, "Language").

The playbooks of the analytics service are written in Italian and are not changed here: playbook_text_en.json holds
the English text and verification of each item, keyed by playbook id, version and item id, and the applicability
reasons -- built by the analytics service from four fixed prefixes -- are rendered word for word. An item whose
playbook version is not in the catalog keeps its original text and is marked untranslated, so the agent can declare
it (PLAYBOOK_UNTRANSLATED): nothing is guessed.
"""
import json
import re
from pathlib import Path

CATALOG = json.loads((Path(__file__).resolve().parent / 'playbook_text_en.json').read_text(encoding='utf-8'))

# analytics service playbooks._why / _describe: 'tipo X/Y; stato S; evidenza: metrics 2, logs 1; una fra (a | b); field op value'
_REASON_WORDS = [(re.compile(p), r) for p, r in (
    (r'(^|; )tipo ', r'\1type '),
    (r'(^|; )stato ', r'\1state '),
    (r'(^|; )evidenza: ', r'\1evidence: '),
    (r'\buna fra \(', 'one of ('),
)]


def entry(playbook_id, playbook_version, item_id):
    pb = (CATALOG.get('playbooks') or {}).get(playbook_id) or {}
    if pb.get('version') != playbook_version:
        return None
    return (pb.get('items') or {}).get(item_id)


def reason(text):
    if not isinstance(text, str):
        return text
    for rx, repl in _REASON_WORDS:
        text = rx.sub(repl, text)
    return text


def item(it):
    """(text, verification, applicability_reason, translated) of a guidance item, in English when the catalog has it."""
    e = entry(it.get('playbook_id'), it.get('playbook_version'), it.get('item_id'))
    if e is None:
        return it.get('text') or '', it.get('verification'), reason(it.get('applicability_reason')), False
    return e['text'], e['verification'], reason(it.get('applicability_reason')), True
