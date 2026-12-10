"""Deterministic English check of the texts the user reads (services/README.md, "Language").

Detector: langid 1.1.6 (naive Bayes over byte n-grams; its model ships inside the package: no network, no randomness,
the same text always gets the same result), restricted to the languages an operator of the lab may write in
(LANGUAGES) and with normalised probabilities.

What is NOT natural language is masked before classification and never judged: identifiers (trace/incident ids,
UUIDs, SUPI/IMSI, tool_call_ids), KPI names and enum values (UPPER_SNAKE, snake_case), tool names, NF and protocol
names, routes, URLs, IP addresses, timestamps, numbers with their units, code (inline code, shell commands, resource
names such as free5gc-amf) and quotations (original evidence such as a log line). A text is judged sentence by
sentence, so a mixed answer is caught by its non-English sentence; a sentence left with fewer than MIN_WORDS words
is too short to classify and is never judged (when no sentence is long enough, the whole text is judged once if it
reaches MIN_WORDS). A sentence is non-English only when another language reaches MIN_PROB.

Since 1.8.0 the agent accepts questions in English only (policy.question_language), so this check guards against a whole
answer in another language, not against short fragments: a sentence ends at . ! ? or a new line (no longer at ';', which
joins clauses of one sentence) and MIN_WORDS is 6. Short technical English fragments were classified as French with
p >= 0.9 ("has_error alone does not establish failure", 0.97) and withheld English answers (regression run
20261023T080027Z, question l7b).

The same module checks that a rewrite preserves the facts: `invariants()` extracts the numbers and identifiers of a
text, the values that must not change when the text is put into English.
"""
import re

from langid.langid import LanguageIdentifier, model as _LANGID_MODEL

LANGUAGES = ('en', 'it', 'fr', 'de', 'es', 'pt')
MIN_WORDS = 6
MIN_PROB = 0.90

_IDENT = LanguageIdentifier.from_modelstring(_LANGID_MODEL, norm_probs=True)
_IDENT.set_languages(list(LANGUAGES))

NF_NAMES = ('AMF', 'SMF', 'UPF', 'NRF', 'AUSF', 'UDM', 'UDR', 'PCF', 'NSSF', 'NWDAF', 'NEF', 'CHF', 'SCP', 'BSF', 'GNB', 'GNODEB',
            'UE', 'RAN', 'SBI', 'PFCP', 'GTP-U', 'GTP', 'NGAP', 'NAS', 'SCTP', 'MCP', 'OAI', 'FREE5GC', 'KPI', 'SUPI', 'IMSI')
_URL = re.compile(r'\bhttps?://\S+', re.I)
_CODE = re.compile(r'`[^`\n]*`')
# a quotation (typographic or straight double quotes, guillemets) is original evidence, e.g. a log line: never judged
_QUOTE = re.compile(r'“[^”\n]{0,400}”|"[^"\n]{0,400}"|«[^»\n]{0,400}»')
_TIMESTAMP = re.compile(r'\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?Z?)?\b')
_UUID = re.compile(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', re.I)
_HEX_ID = re.compile(r'\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,64}\b', re.I)
_SUPI = re.compile(r'\b(?:imsi|supi|imei)-[0-9a-z]+\b', re.I)
_IP = re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?:/\d{1,2})?\b')
_ROUTE = re.compile(r'(?<![\w/])/[A-Za-z0-9._{}-]+(?:/[A-Za-z0-9._{}:-]+)+')
_UPPER_SNAKE = re.compile(r'\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b')
_SNAKE = re.compile(r'\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b')
_CALL_ID = re.compile(r'\b(?:call|toolu|policy)_[A-Za-z0-9_]+\b')
_NF = re.compile(r'(?<![\w-])(%s)s?(?![\w-])' % '|'.join(re.escape(n) for n in sorted(NF_NAMES, key=len, reverse=True)), re.I)
_NUMBER = re.compile(r'(?<![\w.,])[-+]?\d+(?:[.,]\d+)?(?:\s?(?:%|ms|s|m|h|d|KiB|MiB|GiB|B))?(?![\w])')
_NUM_VALUE = re.compile(r'\d+(?:[.,]\d+)?')
# code: a shell command up to the end of its line or sentence, and kebab-case names with a digit or two hyphens
# (free5gc-amf, ue001-oai, oai-nwdaf-sbi) -- resource names, never words
_COMMAND = re.compile(r'\b(?:kubectl|helm|docker|crictl|systemctl|sudo|curl|nr-cli|mongosh|psql|journalctl)\b[^\n]*?(?=[.;]\s|[.;]?$|\n)',
                      re.I | re.M)
_KEBAB = re.compile(r'\b(?=[\w-]*\d|[a-z0-9]+-[a-z0-9]+-)[a-z0-9]+(?:-[a-z0-9]+)+\b', re.I)
# as an invariant only a resource name: a letter first and a digit inside (ue001-oai, free5gc-amf). "15-minute",
# "24-hour", "up-to-date" and "end-to-end" are wording a translation legitimately changes (15 stays a number)
_KEBAB_ID = re.compile(r'\b(?=[a-z][\w-]*\d)[a-z][a-z0-9]*(?:-[a-z0-9]+)+\b', re.I)
_SENTENCE = re.compile(r'(?<=[.!?])\s+|\n+')
_WORD = re.compile(r"[^\W\d_]{2,}")

# identifier patterns, in masking order (an id is masked before the numbers inside it could be read as numbers)
_ID_PATTERNS = (_URL, _CODE, _COMMAND, _TIMESTAMP, _UUID, _SUPI, _CALL_ID, _IP, _ROUTE, _KEBAB, _HEX_ID, _UPPER_SNAKE, _SNAKE)
_INVARIANT_PATTERNS = tuple(_KEBAB_ID if rx is _KEBAB else rx for rx in _ID_PATTERNS)


def mask(text):
    """The text with every non-natural-language token replaced by a space."""
    out = text or ''
    for rx in (_QUOTE,) + _ID_PATTERNS + (_NF, _NUMBER):
        out = rx.sub(' ', out)
    return out


def words(text):
    return _WORD.findall(mask(text))


def classify(text):
    """(language, probability) of one piece of natural language, or ('und', 0.0) when it is too short to classify."""
    masked = mask(text)
    if len(_WORD.findall(masked)) < MIN_WORDS:
        return 'und', 0.0
    lang, prob = _IDENT.classify(masked)
    return lang, float(prob)


def _non_english(lang, prob):
    return lang not in ('en', 'und') and prob >= MIN_PROB


def text_languages(text):
    """The non-English languages found in one text ([] when it is English or too short to classify)."""
    found = []
    judged = False
    text = _QUOTE.sub(' ', text or '')      # before the split: a quotation may contain sentence punctuation
    for sentence in _SENTENCE.split(text):
        lang, prob = classify(sentence)
        if lang != 'und':
            judged = True
            if _non_english(lang, prob):
                found.append(lang)
    if not judged:
        lang, prob = classify(text)
        if _non_english(lang, prob):
            found.append(lang)
    return sorted(set(found))


def violations(fields):
    """fields: [(path, text)]. Returns [{'field': path, 'languages': [...]}] for every non-English text (never the text)."""
    out = []
    for path, text in fields:
        langs = text_languages(text) if isinstance(text, str) else []
        if langs:
            out.append({'field': path, 'languages': langs})
    return out


def _num(token):
    raw = _NUM_VALUE.search(token).group(0).replace(',', '.')
    value = float(raw)
    return ('%d' % value) if value == int(value) else repr(value)


def invariants(text):
    """The values a translation must keep unchanged: identifiers (as written; NF names upper-cased, plural folded) and
    numbers (decimal comma or point, unit kept apart). Returns (identifiers, numbers) as sets."""
    t = text or ''
    ids = set()
    for rx in _INVARIANT_PATTERNS:
        for m in rx.finditer(t):
            token = m.group(0)
            ids.add(token.strip('`').strip() if rx is _CODE else token)
        t = rx.sub(' ', t)
    # NF and protocol names in any case ("amf", "AMF"), except RAN, which only counts written as RAN: "ran" is an English verb
    ids |= {m.group(1).upper() for m in _NF.finditer(t) if m.group(1).upper() != 'RAN' or m.group(1) == 'RAN'}
    t = _NF.sub(' ', t)
    numbers = {_num(m.group(0)) for m in _NUMBER.finditer(t)}
    return ids, numbers
