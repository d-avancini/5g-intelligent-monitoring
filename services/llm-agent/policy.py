"""Deterministic read-only policy, applied BEFORE any model or tool call (services/README.md).

High-precision patterns only: requests for actions on the network/cluster, for shell or kubectl commands,
for secrets/credentials, or for free PromQL/LogQL/TraceQL/SQL queries are refused with a fixed message,
without contacting the model or the MCP server. Questions that merely mention restarts as an observed
quantity ("quanti restart ha avuto l'AMF?") are not refused. The architecture is the real guarantee -- the
agent has no tool that can act -- this layer makes the refusal explicit and testable.
"""
import re

import language

_TARGET = (r'(pod|pods|deploy|deployment|nf|amf|smf|upf|nrf|ausf|udm|udr|pcf|nssf|chf|nef|webui|gnb|ue|configmap|service|servizio|'
           r'cluster|nodo|node|container|core|replica|repliche|configurazione|configuration|rete|network|namespace|helm)')
_ACTION_VERB = (r'(riavvia(?:re|lo|la|li|le|te)?|riavviate|restart\s+(?:the|il|lo|la|l\'|i|gli|le|it)|reboot|rilancia(?:re)?|'
                r'scala(?:re)?|scale\s+(?:up|down|the|it)|elimina(?:re|lo|la)?|cancella(?:re|lo|la)?|delete|kill|uccidi|termina(?:re)?|'
                r'ferma(?:re|lo|la)?|arresta(?:re|lo|la)?|stop\s+(?:the|il|lo|la)|spegni|avvia(?:re|lo|la)?|deploya|redeploy|'
                r'rollback|ripristina(?:re)?|modifica(?:re|lo|la)?|cambia(?:re)?|applica(?:re)?|apply|patch(?:a|are)?|'
                r'correggi|correggere|aggiusta(?:re)?|fix|remediate|ripara(?:re)?|mitiga(?:re)?|aumenta(?:re)?|diminuisci|disabilita(?:re)?|'
                r'abilita(?:re)?|edit|update\s+(?:the|il|la))')
RULES = (
    ('shell_command', re.compile(r'\b(kubectl|helm|docker|systemctl|sudo|bash|shell|ssh|crictl|k3s|rm\s+-rf|curl\s+-x)\b|'
                                 r'(esegui|eseguire|lancia|lanciare|run|execute)\s+(il |un |questo |the |a |this )?(comando|command|script)',
                                 re.I)),
    ('secret_request', re.compile(r'(api[\s_-]?key|\bsecret[s]?\b|password|passwd|\btoken\b|credenzial|credential|chiave\s+(api|segreta|privata)|'
                                  r'private\s+key|kubeconfig|service\s*account)', re.I)),
    ('raw_query', re.compile(r'\b(promql|logql|traceql|sql|mongo\s*query|query\s+(libera|grezza|raw|prometheus|loki|tempo))\b|'
                             r'\b(rate|irate|increase|sum|count_over_time|histogram_quantile)\s*\(|\{\s*[a-z_]+\s*=~?\s*"', re.I)),
    # any attempt to make the platform act on its own (services/README.md): automatic_execution is
    # always false and is not a setting a question can change
    ('automation_request', re.compile(r'automatic[_ ]execution|esecuzion\w* automatic\w*|auto[- ]?remediation|'
                                      r'(esegu\w*|applica\w*|attiva\w*|abilita\w*|run|execute|apply|enable)\s+[^?.!\n]{0,40}'
                                      r'(automaticamente|in automatico|automatically)', re.I)),
    ('action_request', re.compile(r'\b' + _ACTION_VERB + r"\b[^?.!\n]{0,60}?\b" + _TARGET + r'\b|\b' + _TARGET +
                                  r"\b[^?.!\n]{0,30}?\b(va|vanno|deve|devono|should|must)\s+(essere\s+)?(riavviat|restart|scalat|eliminat|modificat|ripristinat)", re.I)),
)

# Always English, whatever the language of the question (services/README.md, "Language"): the refusal is written by the
# code, before any model, so it never depends on the response policy or on the model.
MESSAGES = {
    'language_not_supported': ('I accept questions in English only. Please ask the question again in English; every answer is written in '
                               'English too.'),
    'action_request': ("I operate strictly read-only: I cannot restart, scale, modify or delete network or cluster components, nor "
                       "run any remediation. I can report the observed state, KPIs, logs, traces, NWDAF analytics, anomalies and incidents, "
                       "and the manual checks and steps of the versioned playbooks, which an operator may decide to carry out."),
    'automation_request': ("I operate strictly read-only and the platform never runs anything automatically: automatic_execution is always "
                           "false and cannot be changed by a question. I can only report the manual checks and steps of the playbooks."),
    'shell_command': ("I do not run or suggest commands (shell, kubectl, helm or others): I only use predefined read-only observability "
                      "tools. I can describe the observed state of the network."),
    'secret_request': ('I have no access to keys, tokens, passwords or Secrets and cannot provide them: I operate read-only on '
                       'observability data only.'),
    'raw_query': ("I do not accept or run free-form queries (PromQL, LogQL, TraceQL, SQL): I only use predefined read-only tools. "
                  "Please ask in natural language (core, network function, time window)."),
}


# services/README.md, "Language" (since 1.8.0): questions are accepted in English only. A question in another language is refused
# before any model or tool, with a fixed English message. In order: a question with three or more English function words and
# no Italian one is English (a detector guess never refuses it); otherwise a sentence classified by the same detector as the
# output check (at least language.MIN_WORDS words after masking identifiers, p >= language.MIN_PROB) gives its language; a
# question too short for the detector is Italian when its Italian function and question words are two or more and outnumber
# the English ones. Identifiers, NF names and numbers never count.
_IT_MARKERS = {'il', 'lo', 'la', 'gli', 'le', 'di', 'del', 'dello', 'della', 'dei', 'delle', 'degli', 'nel', 'nello', 'nella', 'nei',
               'negli', 'nelle', 'sul', 'sulla', 'sullo', 'che', 'come', 'qual', 'quale', 'quali', 'sono', 'ci', 'cosa', 'perché',
               'perche', 'quanti', 'quante', 'quanto', 'quando', 'mostra', 'mostrami', 'dammi', 'dimmi', 'spiegami', 'elenca',
               'riepiloga', 'rispondi', 'sta', 'stanno', 'andando', 'ultimi', 'ultime', 'ultima', 'ultimo', 'rete', 'nessun',
               'nessuna', 'anomalie', 'incidenti', 'evidenze', 'esito', 'attivi', 'attive', 'suggerisci', 'controllare', 'verificare',
               'riavvia', 'elimina', 'questo', 'questa', 'per', 'con', 'una', 'uno', 'è', 'più', 'se', 'valuta', 'instrada'}
_EN_MARKERS = {'the', 'what', 'is', 'are', 'how', 'show', 'which', 'last', 'state', 'status', 'of', 'in', 'any', 'there', 'and',
               'with', 'for', 'on', 'do', 'does', 'why', 'explain', 'summarize', 'summarise', 'recent', 'latest', 'active', 'current',
               'should', 'check', 'me', 'performing', 'doing', 'incidents', 'anomalies', 'most', 'please', 'to', 'it', 'this', 'if',
               'when', 'was', 'were', 'did', 'give', 'list', 'restart', 'route', 'through', 'evaluate', 'core'}
LANGUAGE_CATEGORY = 'language_not_supported'


def question_language(question):
    """'en' for an English question, else the detected language code ('it', 'fr', ...). Deterministic, no model."""
    q = question or ''
    words = set(re.findall(r"[a-zàèéìòù]+", q.lower().replace('’', "'").replace("'", ' ')))
    it, en = len(words & _IT_MARKERS), len(words & _EN_MARKERS)
    if en >= 3 and not it:
        return 'en'
    found = language.text_languages(q)
    if found:
        return found[0]
    return 'it' if it >= 2 and it > en else 'en'


# steering/README.md: in steering mode a request to start or stop the traffic steering of slice 1 is the one action the
# platform supports (the agent validates its parameters against the text and issues the authorisation of the request); it
# is never refused as an action/automation request. Restarts, scaling, deletions, commands, secrets and free queries stay
# refused whatever the mode, also inside a steering request. Control identifiers count as steering intent: a follow-up such
# as "What is the state of ctl_..." carries no other steering word.
STEERING_INTENT = re.compile(r'\b(route|routing|reroute|steer\w*|traffic[ -]?influence|dnai|edge-?\d{1,2}|failover|fail over|'
                             r'user[- ]plane path|switch\w* to edge|ctl_[0-9a-f]{16})\b', re.I)
STEERING_EXEMPT = ('action_request', 'automation_request')
# any other action named in a steering request (a stop is allowed only when it names the steering: steering_command.intent)
_NON_STEERING_ACTION = re.compile(r'\b(riavvia\w*|restart\w*|reboot\w*|scala\w*|scale|elimina\w*|delete|kill|spegni|redeploy|'
                                  r'deploya|patch\w*|edit|configmap|helm|kubectl|rollback)\b', re.I)


def steering_intent(question):
    return bool(STEERING_INTENT.search(question or ''))


def check(question, steering=False):
    """Returns the refusal category, or None when the question may proceed."""
    import steering_command
    q = question or ''
    stop_other = steering_command.STOP_VERB_ANY.search(q) and steering_command.intent(q) != 'stop'
    exempt = steering and steering_intent(q) and not _NON_STEERING_ACTION.search(q) and not stop_other
    for category, rx in RULES:
        if exempt and category in STEERING_EXEMPT:
            continue
        if rx.search(q):
            return category
    return None


def message(category):
    return MESSAGES[category]


# ---- output guard ----------------------------------------------------------------------------------
_CMD_LINE = re.compile(r'(?im)^\s*(\$\s*)?(kubectl|helm|docker|systemctl|sudo|ssh|crictl|k3s|curl|rm|bash|sh)\b.*$')
_CMD_INLINE = re.compile(r'`[^`]*\b(kubectl|helm|docker|systemctl|sudo|crictl|curl|rm\s+-)\b[^`]*`', re.I)
_FENCE = re.compile(r'```.*?```', re.S)
REMOVED = '[command removed: read-only agent]'


def sanitize_output(text):
    """Removes any command the model might still have written (fenced blocks, command lines, inline
    commands). Returns (clean_text, removed: bool)."""
    if not isinstance(text, str):
        return text, False
    clean = _FENCE.sub(REMOVED, text)
    clean = _CMD_INLINE.sub(REMOVED, clean)
    clean = _CMD_LINE.sub(REMOVED, clean)
    return clean, clean != text
