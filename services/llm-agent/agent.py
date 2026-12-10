"""The read-only agent loop (services/README.md, "Agent loop").

question -> deterministic policy (refuse actions/commands/secrets/raw queries) -> scope (core, window: from
the request or unambiguously from the text, otherwise a clarification question) -> bounded loop: model
turn -> allow-listed MCP tool calls (sequential, deduplicated, scope-enforced, budgeted) -> final JSON
answer -> deterministic English check of the visible texts (at most ONE controlled rewrite, re-validated; otherwise
output_language_violation) -> grounding check against the tool results -> response.

Nothing here can act on the network or the cluster except the one bounded steering use case (steering/README.md):
in steering mode, for a user's own request, the model may call start_traffic_steering / stop_traffic_steering; the code
checks the arguments against the user's text (steering_command.py), issues the authorisation of the request (grant.py,
never seen by the model) and the steering controller verifies it. Every other MCP tool is read-only. No state survives a
question (no conversational memory); a started steering control lives in the controller, not here.
"""
import asyncio
import json
import logging
import re
import time
import uuid

from opentelemetry.trace import StatusCode
from pydantic import ValidationError

import confidence as conf_mod
import evidence as ev
import grant
import language
import limitations as lim
import playbook_en
import policy
import prompts
import steering_command
import telemetry
import textnorm
from errors import AgentError
from mcp_client import AGENT_ONLY_ARGS, CORE_AGNOSTIC_TOOLS, STEERING_ACTION_TOOLS, McpGateway
from model_client import build_model_client
from response_policy import ResponsePolicy
from schemas import FinalAnswer

log = logging.getLogger('llm-agent')

DEFAULT_WINDOW = '15m'
_UNIT_SECONDS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
# Input language (metadata only: the answer is always in English, OUTPUT_LANGUAGE -- services/README.md, "Language")
OUTPUT_LANGUAGE = 'en'
# the fixed text of output_language_violation: the withheld answer is never shown, logged or counted
OUTPUT_LANGUAGE_VIOLATION = 'The answer could not be produced in English, so it was withheld. Please ask the question again.'
_WINDOW_TEXT = [
    (re.compile(r'\b(\d{1,4})\s*(s|sec|secondi|secondo|seconds?)\b', re.I), 's'),
    (re.compile(r'\b(\d{1,4})\s*(m|min|minuti|minuto|minutes?)\b', re.I), 'm'),
    (re.compile(r'\b(\d{1,4})\s*(h|ore|ora|hours?)\b', re.I), 'h'),
    (re.compile(r'\b(\d{1,4})\s*(d|giorni|giorno|days?)\b', re.I), 'd'),
]
_WINDOW_WORDS = [
    (re.compile(r"\b(ultim[ao]\s+ora|last\s+hour|past\s+hour)\b", re.I), '1h'),
    (re.compile(r"\b(ultim[oi]\s+giorn[oi]|ultime\s+24\s*ore|last\s+day|past\s+day|last\s+24\s*hours)\b", re.I), '1d'),
    (re.compile(r"\b(ultima\s+settimana|last\s+week|past\s+week)\b", re.I), '7d'),
]
_NEEDS_CORE = re.compile(r'\b(amf|smf|upf|nrf|ausf|udm|udr|pcf|nssf|chf|webui|nf|rete|network|core|stato|status|state|kpi|log|logs|'
                         r'trace|traccia|tracce|procedur\w*|anomal\w*|incident\w*|nwdaf|ue|sessio\w*|registrazion\w*|registration|'
                         r'errori|errors?|latenza|latency|traffico|traffic|salute|health|andando|funziona|performing|throughput)\b', re.I)


# Questions about WHAT the platform can observe (capability matrix: support, handover, persistence) are answered by
# the core-independent get_capabilities for both cores at once: no clarification about the core is needed for them.
_CAPABILITY_QUESTION = re.compile(r'\b(handover|capabilit\w*|supportat[oaie]|supported|support|supporto|persisten\w*|'
                                  r'persist\w*|sopravviv\w*|survive\w*|storico degli incidenti|incident history)\b', re.I)

# An incident id (16 hex) or a trace id (32 hex) in the question names its subject: the incident itself says which
# core it belongs to, so no clarification about the core is needed (services/README.md, "Diagnostic flow").
_INCIDENT_REF = re.compile(r'\b[0-9a-f]{16}\b')
_TRACE_REF = re.compile(r'\b[0-9a-f]{32}\b')
# steering control identifiers (steering/README.md): like trace and incident ids, the model may use only identifiers
# that the question or a previous tool result contains
_STEER_REF = re.compile(r'\bctl_[0-9a-f]{16}\b')
# Diagnostic questions get the controlled multi-tool plan (prompts.DIAGNOSTIC_RULE).
_DIAGNOSTIC = re.compile(r'\b(anomal\w*|incident\w*|diagnos\w*|problem\w*|guast\w*|errori|errors?|perch[eé]|why|suggerisc\w*|'
                         r'consigli\w*|controllar\w*|verificar\w*|evidenz\w*|trace|traccia|tracce|fallit\w*|failure|degrad\w*|'
                         r'latenz\w*|lent[oaie]|sta andando|come va|funziona|salute|health|confidence|confidenza|'
                         r'issues?|suggest\w*|recommend\w*|checks?|verify|evidence|failed|latency|slow|how is|how are|performing)\b', re.I)
# The kind of a question decides which tools its answer needs (confidence.NEEDED); first match wins.
_KIND_RULES = [
    ('suggestion', re.compile(r'\b(suggerisc\w*|suggerisci|consigli\w*|cosa (devo |posso |si può |dovrei )?(controllare|verificare|fare)|'
                              r'what should|recommend\w*|suggest\w*|manual checks?|what (can|could) I check)\b', re.I)),
    ('incident', re.compile(r'\bincident\w*\b', re.I)),
    ('trace', re.compile(r'\b(trace|traccia|tracce)\b', re.I)),
    ('anomalies', re.compile(r'\banomal\w*\b', re.I)),
    ('nf_status', re.compile(r'\b(sta andando|come va|stato|status|health|salute|funziona|how is|how are|performing|doing|state)\b', re.I)),
]
_NF_NAME = re.compile(r'\b(amf|smf|upf|nrf|ausf|udm|udr|pcf|nssf|chf|webui)\b', re.I)


def question_kind(question):
    for kind, rx in _KIND_RULES:
        if rx.search(question or ''):
            return kind
    return 'other'


def is_diagnostic(question):
    return bool(_DIAGNOSTIC.search(question or ''))


def named_network_function(question):
    m = _NF_NAME.search(question or '')
    return m.group(1).lower() if m else None


def referenced_ids(text):
    low = (text or '').lower()
    return set(_TRACE_REF.findall(low)) | set(_INCIDENT_REF.findall(low)) | set(_STEER_REF.findall(low))



def resolve_scope(question, core=None, window=None):
    """Returns (scope, clarification_message_or_None). Core and window come from the request or, only when
    unambiguous, from the text; the agent never picks a core on its own."""
    q = question or ''
    mentions = set()
    if re.search(r'free\s*5\s*gc', q, re.I):
        mentions.add('free5gc')
    if re.search(r'\boai\b|open\s*air\s*interface|oai[- ]cn5g', q, re.I):
        mentions.add('oai')
    scope = {'core': None, 'core_source': 'unspecified', 'window': DEFAULT_WINDOW, 'window_source': 'default'}
    if core:
        if mentions and core != 'all' and mentions != {core}:
            return scope, 'core_conflict'
        scope.update(core=core, core_source='request')
    elif len(mentions) == 1:
        scope.update(core=mentions.pop(), core_source='question')
    elif len(mentions) == 2:
        scope.update(core='all', core_source='question')
    if window:
        scope.update(window=window, window_source='request')
    else:
        found = _window_from_text(q)
        if found == 'invalid':
            return scope, 'window_out_of_range'
        if found:
            scope.update(window=found, window_source='question')
    # a request for suggestions names no subject of its own ("Cosa suggerisci di controllare?"): it needs a core too
    needs_core = _NEEDS_CORE.search(q) or question_kind(q) == 'suggestion'
    if scope['core'] is None and needs_core and not _CAPABILITY_QUESTION.search(q) and not referenced_ids(q):
        return scope, 'core_required'
    return scope, None


def _window_from_text(q):
    for rx, value in _WINDOW_WORDS:
        if rx.search(q):
            return value
    for rx, unit in _WINDOW_TEXT:
        m = rx.search(q)
        if m:
            seconds = int(m.group(1)) * _UNIT_SECONDS[unit]
            if not 30 <= seconds <= 7 * 86400:
                return 'invalid'
            return '%d%s' % (int(m.group(1)), unit)
    return None


# Written by the code, before any model: always English (services/README.md, "Language")
CLARIFY = {'core_required': 'Which core should I analyse: free5GC or OAI? The two cores are independent and never mixed.',
           'core_conflict': 'The question names a different core from the "core" field: which core should I analyse, free5GC or OAI?',
           'window_out_of_range': 'The time window must be between 30 seconds and 7 days: which window should I use?'}


class Agent:
    def __init__(self, cfg, model=None, gateway=None, semaphore=None, response_policy=None):
        self.cfg = cfg
        self._model = model
        self.gateway = gateway or McpGateway(cfg)
        self.semaphore = semaphore or asyncio.Semaphore(2)
        # read once at start-up (services/README.md, "Response policy"); only version, digest and outcome are logged
        self.response_policy = response_policy or ResponsePolicy.load(cfg.response_policy_path)
        info = self.response_policy.public()
        (log.info if self.response_policy.ok else log.error)(json.dumps({'event': 'response_policy', **info}))

    def model(self):
        return self._model if self._model is not None else build_model_client(self.cfg)

    # ------------------------------------------------------------------------------------ public
    async def answer(self, question, core=None, window=None, trigger='user'):
        """`trigger='event'` (automatic event analysis): the steering start and stop are never offered."""
        request_id = uuid.uuid4().hex
        started = time.monotonic()
        lang = policy.question_language(question)
        if not self.response_policy.ok:
            raise AgentError('policy_unavailable', 'response policy not loaded (%s): %s' % (self.response_policy.path, self.response_policy.error))
        steering = bool(getattr(self.cfg, 'steering_enabled', False)) and policy.steering_intent(question)
        steer = new_steering(question, trigger) if steering else None
        with telemetry.tracer.start_as_current_span('agent.query', attributes={'agent.request_id': request_id}) as span:
            # English only since 1.8.0 (services/README.md, "Language"): a question in another language is refused first
            refusal = policy.LANGUAGE_CATEGORY if lang != 'en' else policy.check(question, steering=steering)
            if refusal:
                telemetry.POLICY_REFUSALS.labels(category=refusal).inc()
                resp = await self._refusal(question, core, window, lang, request_id, refusal)
                return self._finish(span, resp, started)
            scope, clarify = resolve_scope(question, core, window)
            if steering and scope['core'] is None and clarify in (None, 'core_required'):
                # steering exists only for free5GC (OAI: unsupported): the scope is declared, not guessed
                scope.update(core='free5gc', core_source='steering-default')
                clarify = None
            if clarify:
                resp = self._simple('clarification_needed', CLARIFY[clarify], lang, request_id, scope,
                                    limitations=['No tool was called: the question is ambiguous (%s).' % clarify])
                if steer is not None:
                    resp['steering'] = steering_public(steer)
                return self._finish(span, resp, started)
            async with self.semaphore:
                try:
                    resp = await asyncio.wait_for(self._run(question, scope, lang, request_id, steering=steering,
                                                            allow_actions=trigger == 'user', steer=steer),
                                                  timeout=self.cfg.total_timeout_seconds)
                except asyncio.TimeoutError:
                    raise self._with_steering(AgentError('timeout', 'the question was not answered within %.0fs'
                                                         % self.cfg.total_timeout_seconds), steer) from None
                except AgentError as err:
                    raise self._with_steering(err, steer) from None
                except BaseExceptionGroup as group:
                    raise self._with_steering(_unwrap(group), steer) from None
            if steer is not None:
                resp['steering'] = steering_public(steer)
            if is_diagnostic(question):
                telemetry.DIAGNOSTIC_FLOWS.labels(outcome=resp['status']).inc()
                telemetry.DIAGNOSTIC_TOOL_STEPS.observe(sum(1 for t in resp['tools_used'] if t['outcome'] in ('ok', 'partial', 'error')))
            return self._finish(span, resp, started)

    @staticmethod
    def _with_steering(err, steer):
        """An error after a start/stop was sent still tells the user what happened to it (the UI keeps following the control)."""
        if steer is not None:
            err.steering = steering_public(steer)
        return err

    async def _refusal(self, question, core, window, lang, request_id, category):
        """Deterministic refusal, before any model. For a request to act (restart, scale, automatic execution) the
        answer adds, when the core is known, only the MANUAL steps of the applicable playbook, read through MCP
        (get_incidents + get_operational_guidance): nothing is executed, nothing is generated by a model."""
        scope = {'core': core, 'core_source': 'request' if core else 'unspecified', 'window': window or DEFAULT_WINDOW,
                 'window_source': 'request' if window else 'default'}
        notes = [('Read-only agent: no action, command, free-form query or credential.', 'agent')]
        answer = policy.message(category)
        if category not in ('action_request', 'automation_request'):
            return self._simple('refused', answer, lang, request_id, scope, limitations=[n for n, _ in notes], policy_category=category)
        resolved, _ = resolve_scope(question, core, window)
        nf = named_network_function(question)
        recs, tools_used, outcomes = [], [], {}
        if resolved['core'] in ('free5gc', 'oai'):
            scope = resolved
            try:
                async with self.semaphore:
                    recs, tools_used, outcomes = await asyncio.wait_for(self._manual_guidance(resolved, nf, request_id),
                                                                        timeout=self.cfg.total_timeout_seconds)
            except (AgentError, asyncio.TimeoutError, BaseExceptionGroup):
                notes.append(('Manual playbook steps unavailable: the MCP Server or the semantic layer did not answer.', 'agent'))
            if recs:
                answer += ' The manual checks and steps of the applicable playbook follow: none is executed by the platform.'
                notes.append(('PLAYBOOK_MANUAL', 'agent'))
                if _untranslated(recs):
                    notes.append(('PLAYBOOK_UNTRANSLATED', 'agent'))
            elif outcomes:
                answer += ' No applicable manual step was returned by the playbooks.'
        else:
            answer += (' Which core should I analyse: free5GC or OAI? With the core and the network function I report the manual checks '
                       'of the applicable playbook.')
        unavailable = sorted({u for o in outcomes.values() for u in o.unavailable_sources})
        if unavailable:
            notes.append(('SOURCES_UNAVAILABLE', 'agent'))
        detail = lim.canonical(notes, sources=unavailable, window=scope['window'])
        evidence = [self._evidence_row(t, outcomes[t['call_id']]) for t in tools_used if t['call_id'] in outcomes]
        resp = self._response('refused', answer, lang, scope, 'low', [], [], evidence, unavailable, [d['text'] for d in detail], tools_used,
                              request_id, None, None, recommendations=recs, limitations_detail=detail)
        resp['policy'] = {'refused': True, 'category': category}
        return resp

    async def _manual_guidance(self, scope, nf, request_id):
        tools_used, outcomes = [], {}
        async with self.gateway.session(request_id) as mcp:
            incident_id = None
            o = await self._policy_call(mcp, 'get_incidents', {'core': scope['core'], 'window': scope['window']}, tools_used, outcomes)
            if o.ok:
                for i in (o.structured.get('data') or {}).get('incidents') or []:
                    if i.get('state', i.get('status')) in ('pending', 'active', 'recovering', 'unknown') and \
                            (nf is None or nf in (i.get('affected_network_functions') or [])):
                        incident_id = i.get('incident_id')
                        break
            args = {'incident_id': incident_id} if incident_id else {'core': scope['core'], **({'network_function': nf} if nf else {})}
            await self._policy_call(mcp, 'get_operational_guidance', args, tools_used, outcomes)
        recs = derive_recommendations(outcomes)
        telemetry.RECOMMENDATIONS.labels(outcome='derived').inc(len(recs))
        return recs, tools_used, outcomes

    @staticmethod
    async def _policy_call(mcp, name, args, tools_used, outcomes):
        cid = 'policy_%d' % (len(tools_used) + 1)
        outcome = await mcp.call_tool(name, args)
        outcomes[cid] = outcome
        tools_used.append({'call_id': cid, 'name': name, 'arguments': args,
                           'outcome': ('partial' if outcome.partial else 'ok') if outcome.ok else 'error',
                           'error_category': None if outcome.ok else (outcome.error or {}).get('error', {}).get('category'),
                           'duration_ms': round(outcome.duration_ms, 1)})
        telemetry.TOOL_CALLS.labels(tool=name, outcome=tools_used[-1]['outcome']).inc()
        return outcome

    def _finish(self, span, resp, started):
        telemetry.QUERIES.labels(outcome=resp['status']).inc()
        telemetry.QUERY_DURATION.observe(time.monotonic() - started)
        span.set_attributes({'agent.status': resp['status'], 'agent.tool_calls': len(resp['tools_used']), 'agent.confidence': resp['confidence']})
        return resp

    # ------------------------------------------------------------------------------------ loop
    async def _run(self, question, scope, lang, request_id, steering=False, allow_actions=True, steer=None):
        system = prompts.system_prompt(scope, self.cfg.max_tool_steps,
                                       capability_question=bool(_CAPABILITY_QUESTION.search(question or '')),
                                       diagnostic=is_diagnostic(question) and not steering,
                                       incident_reference=scope['core'] is None and bool(referenced_ids(question)),
                                       policy=self.response_policy, steering=steering, allow_actions=allow_actions)
        transcript = [{'role': 'user', 'text': prompts.user_message(question, scope)}]
        outcomes, tools_used, seen = {}, [], {}
        known_ids = referenced_ids(question)
        executed = 0
        stalled = False
        final_text = None
        async with self.gateway.session(request_id) as mcp:
            # MCP first: an unreachable MCP server is reported as such even when no model is configured.
            tools = (await mcp.list_tools(steering=steering, allow_actions=allow_actions) if steering
                     else await mcp.list_tools())
            model = self.model()
            if scope['core'] is None:
                tools = [t for t in tools if t['name'] in CORE_AGNOSTIC_TOOLS]
            names = {t['name'] for t in tools}
            for turn_no in range(self.cfg.max_tool_steps + 2):
                budget_out = executed >= self.cfg.max_tool_steps or turn_no == self.cfg.max_tool_steps + 1
                force = budget_out or stalled
                if force:
                    transcript.append({'role': 'user', 'text': prompts.FINAL_NOW if budget_out else prompts.FINAL_REPEAT})
                turn = await self._model_turn(model, system, transcript, tools, force)
                if not turn.tool_calls or force:
                    final_text = turn.text
                    break
                transcript.append({'role': 'assistant', 'text': turn.text, 'tool_calls': turn.tool_calls})
                results = []
                for call in turn.tool_calls:   # sequential: never parallel
                    payload = await self._tool_call(mcp, call, names, scope, seen, outcomes, tools_used, executed, known_ids,
                                                    steer=steer, question=question, request_id=request_id)
                    if tools_used and tools_used[-1]['call_id'] == call.id and tools_used[-1]['outcome'] not in ('rejected', 'deduplicated'):
                        executed += 1
                    results.append({'id': call.id, 'name': call.name,
                                    'content': prompts.tool_result_block(call.id, call.name, payload, result_budget(call.name, self.cfg))})
                transcript.append({'role': 'tool', 'results': results})
                # a turn that only repeats calls already executed makes no progress (seen live once with gpt-6-luna: the same
                # get_operational_guidance six times): the next turn answers from the results already returned
                stalled = all(t['outcome'] == 'deduplicated' for t in tools_used[-len(turn.tool_calls):])
            final = await self._parse_final(model, system, transcript, tools, final_text)
        final = await self._ensure_english(model, final, question, scope, outcomes, tools_used, request_id)
        return self._build(question, scope, lang, request_id, final, outcomes, tools_used, model)

    # ------------------------------------------------------------------------------------ output language
    async def _ensure_english(self, model, final, question, scope, outcomes, tools_used, request_id):
        """Every text the user reads must be English (services/README.md, "Language"). English at
        the first attempt: returned as is (no further model request, no tool). Otherwise ONE controlled rewrite; if it
        does not pass the same checks, the answer is withheld (output_language_violation, request_id kept). Logs and
        metrics carry outcomes, field paths and language codes only, never a text."""
        found = language.violations(visible_texts(final))
        if not found:
            telemetry.LANGUAGE_CHECKS.labels(result='pass').inc()
            return final
        log.warning(json.dumps({'event': 'output_language', 'request_id': request_id, 'result': 'non_english',
                                'fields': [v['field'] for v in found][:12], 'languages': sorted({x for v in found for x in v['languages']})}))
        rewritten, reason = await self._rewrite_english(model, final, question, scope, outcomes, tools_used)
        if rewritten is None:
            telemetry.LANGUAGE_REWRITES.labels(result='failure').inc()
            telemetry.LANGUAGE_CHECKS.labels(result='reject').inc()
            log.warning(json.dumps({'event': 'output_language', 'request_id': request_id, 'result': 'reject', 'reason': reason}))
            raise AgentError('output_language_violation', OUTPUT_LANGUAGE_VIOLATION, request_id=request_id)
        telemetry.LANGUAGE_REWRITES.labels(result='success').inc()
        telemetry.LANGUAGE_CHECKS.labels(result='rewrite').inc()
        log.info(json.dumps({'event': 'output_language', 'request_id': request_id, 'result': 'rewrite'}))
        return rewritten

    async def _rewrite_english(self, model, final, question, scope, outcomes, tools_used):
        """The one rewrite: a new model request with NO tools, NO tool results and NO question -- only the answer. Accepted only
        if it is the same answer in English: schema, structure, numbers, identifiers and tool_call_ids of every text,
        grounding no worse than the original, English everywhere. Returns (FinalAnswer, None) or (None, reason)."""
        transcript = [{'role': 'user', 'text': prompts.rewrite_message(final.model_dump_json())}]
        try:
            turn = await self._model_turn(model, prompts.REWRITE_SYSTEM, transcript, [], True)
        except AgentError as err:
            return None, 'model_' + err.category
        if turn.tool_calls:
            return None, 'tool_call'
        new = _parse_json(turn.text)
        if new is None:
            return None, 'schema'
        if _structure(new) != _structure(final):
            return None, 'structure'
        # every text, also empty ones and canonical limitations: equal structure means equal paths, and a field that is
        # canonical or empty in one language only is never a reason to reject
        before, after = dict(visible_texts(final, every=True)), dict(visible_texts(new, every=True))
        if before.keys() != after.keys() or any(language.invariants(before[k]) != language.invariants(after[k]) for k in before):
            return None, 'numbers_or_identifiers'
        g0, g1 = (self._grounding(question, scope, f, outcomes, tools_used) for f in (final, new))
        for key in ('unverified_numbers', 'unverified_identifiers', 'unverified_network_functions'):
            if not set(map(str, g1.get(key) or [])) <= set(map(str, g0.get(key) or [])):
                return None, 'grounding'
        if language.violations(visible_texts(new)):
            return None, 'language'
        return new, None

    def _grounding_inputs(self, scope, outcomes, tools_used):
        ok_ids = list(dict.fromkeys(t['call_id'] for t in tools_used if t['call_id'] in outcomes and outcomes[t['call_id']].ok))
        # a failed call is data too: the model saw its typed error (category, http_status, message), e.g. "not found (404)"
        err_ids = list(dict.fromkeys(t['call_id'] for t in tools_used if t['call_id'] in outcomes and not outcomes[t['call_id']].ok))
        payloads = [outcomes[cid].structured for cid in ok_ids] + [outcomes[cid].for_model() for cid in err_ids]
        windows = [scope['window']] + [(t['arguments'] or {}).get('window') for t in tools_used
                                       if t['outcome'] in ('ok', 'partial') and isinstance(t['arguments'], dict)]
        return ok_ids, ok_ids + err_ids, payloads, [w for w in windows if w]

    def _grounding(self, question, scope, final, outcomes, tools_used):
        """Grounding of the raw model texts (used to compare an answer with its rewrite)."""
        _, ids, payloads, windows = self._grounding_inputs(scope, outcomes, tools_used)
        texts = [final.answer] + [f.statement for f in final.observed_facts] + [h.statement for h in final.hypotheses] + \
                [r.statement for r in final.recommendations]
        return ev.grounding(texts, payloads, [question, scope['window'], scope.get('core') or ''], windows=windows, payload_ids=ids)

    async def _model_turn(self, model, system, transcript, tools, force):
        provider = getattr(model, 'provider', 'unknown')
        with telemetry.tracer.start_as_current_span('agent.model', attributes={'gen_ai.system': provider, 'agent.force_final': force}) as span:
            try:
                turn = await model.complete(system, transcript, tools, force_final=force)
            except AgentError as err:
                telemetry.MODEL_REQUESTS.labels(provider=provider, outcome=err.category).inc()
                span.set_status(StatusCode.ERROR)
                raise
            telemetry.MODEL_REQUESTS.labels(provider=provider, outcome='ok').inc()
            for direction in ('input_tokens', 'output_tokens'):
                if turn.usage.get(direction):
                    telemetry.MODEL_TOKENS.labels(provider=provider, direction=direction.split('_')[0]).inc(turn.usage[direction])
            span.set_attribute('agent.tool_calls_requested', len(turn.tool_calls))
            return turn

    async def _tool_call(self, mcp, call, names, scope, seen, outcomes, tools_used, executed, known_ids=None, steer=None, question='',
                         request_id=None):
        record = {'call_id': call.id, 'name': call.name, 'arguments': call.arguments, 'outcome': None, 'error_category': None,
                  'duration_ms': 0.0}
        tools_used.append(record)
        if call.name not in names:
            record.update(outcome='rejected', error_category='tool_not_available')
            telemetry.TOOL_CALLS.labels(tool='not_available', outcome='rejected').inc()
            return {'error': {'category': 'tool_not_available', 'message': 'this tool is not available; only the listed read-only tools exist'}}
        if executed >= self.cfg.max_tool_steps:
            record.update(outcome='rejected', error_category='tool_budget_exhausted')
            telemetry.TOOL_CALLS.labels(tool=call.name, outcome='rejected').inc()
            return {'error': {'category': 'tool_budget_exhausted', 'message': 'no more tool calls allowed for this question'}}
        args, problem = enforce_scope(call.name, call.arguments, scope)
        record['arguments'] = args
        if problem:
            record.update(outcome='rejected', error_category=problem)
            telemetry.TOOL_CALLS.labels(tool=call.name, outcome='rejected').inc()
            return {'error': {'category': problem, 'message': SCOPE_ERRORS[problem]}}
        ident = IDENTIFIER_ARGS.get(call.name)
        if known_ids is not None and ident and args.get(ident) and str(args[ident]).lower() not in known_ids:
            record.update(outcome='rejected', error_category='unseen_identifier')
            telemetry.TOOL_CALLS.labels(tool=call.name, outcome='rejected').inc()
            return {'error': {'category': 'unseen_identifier', 'message': SCOPE_ERRORS['unseen_identifier']}}
        key = (call.name, json.dumps(args, sort_keys=True))
        if key in seen:
            record.update(outcome='deduplicated', duplicate_of=seen[key])
            telemetry.TOOL_CALLS.labels(tool=call.name, outcome='deduplicated').inc()
            return {'deduplicated': True, 'duplicate_of': seen[key],
                    'note': 'identical call already executed: its result is the tool_result with call_id %s above. Repeating it '
                            'returns nothing new; use that result or answer.' % seen[key]}
        seen[key] = call.id
        if call.name in STEERING_ACTION_TOOLS:
            return await self._steering_action(mcp, call, args, record, question, request_id, steer, outcomes, tools_used, known_ids)
        outcome = await mcp.call_tool(call.name, args)
        if outcome.ok and call.name == 'get_procedures':
            ev.add_procedure_digest(outcome.structured)
        outcomes[call.id] = outcome
        if outcome.ok and known_ids is not None:
            known_ids.update(referenced_ids(json.dumps(outcome.structured, ensure_ascii=False)))
        record['duration_ms'] = round(outcome.duration_ms, 1)
        if outcome.ok:
            record['outcome'] = 'partial' if outcome.partial else 'ok'
        else:
            record.update(outcome='error', error_category=(outcome.error or {}).get('error', {}).get('category'))
        telemetry.TOOL_CALLS.labels(tool=call.name, outcome=record['outcome']).inc()
        return outcome.for_model()

    async def _steering_action(self, mcp, call, args, record, question, request_id, steer, outcomes, tools_used, known_ids):
        """start_traffic_steering / stop_traffic_steering requested by the model (steering/README.md, "API and tools"). Sent only
        for a user's own request, once per question, with no authorization written by the model, with arguments equal to
        what the user's text states (steering_command); then the code issues the authorisation of THIS request and adds it to
        the MCP call. The tools_used record never contains it. After the call the control is followed (get_steering_control)
        until its initial phase ends or STEERING_INITIAL_WAIT_SECONDS elapse, so the answer reports what was observed."""
        act = 'start' if call.name == 'start_traffic_steering' else 'stop'

        def reject(code, message, fields=()):
            record.update(outcome='rejected', error_category=code)
            telemetry.TOOL_CALLS.labels(tool=call.name, outcome='rejected').inc()
            telemetry.STEERING_ACTIONS.labels(action=act, outcome=code).inc()
            if steer is not None and steer['action'] is None:
                steer['action'] = {'tool': call.name, 'act': act, 'outcome': 'rejected',
                                   'error': {'code': code, 'message': message, 'fields': list(fields)}}
            return {'error': {'category': code, 'message': message, 'fields': list(fields)}}

        if steer is None or not steer['actions_offered']:
            return reject('tool_not_available', 'this tool is not available here')
        if any(k in (call.arguments or {}) for k in AGENT_ONLY_ARGS):
            return reject('forbidden_argument', 'the authorization is added by the application for the user\'s request; never write it')
        if steer['sent']:
            return reject('action_already_requested', 'one start or stop per request, already sent: read get_steering_control')
        check = steering_command.check_start if act == 'start' else steering_command.check_stop
        params, problem = check(question, args)
        if problem:
            return reject(problem['code'], problem['message'], problem['fields'])
        try:
            token, issued = grant.issue(self.cfg.steering_grant_key_file, self.cfg.steering_grant_ttl_seconds, act, request_id, question,
                                        params)
        except grant.GrantUnavailable as exc:
            return reject('authorization_unavailable', str(exc))
        steer['sent'] = True
        sent_args = {k: v for k, v in params.items() if v is not None}
        record['arguments'] = dict(sent_args)
        outcome = await mcp.call_tool(call.name, dict(sent_args, authorization=token))
        del token
        outcomes[call.id] = outcome
        record['duration_ms'] = round(outcome.duration_ms, 1)
        action = {'tool': call.name, 'act': act, 'authorization': issued, 'arguments': sent_args}
        if outcome.ok:
            record['outcome'] = 'partial' if outcome.partial else 'ok'
            control = (outcome.structured or {}).get('data') or {}
            action['outcome'] = 'replayed' if control.get('replayed') else 'accepted'
            steer['control'] = control
            if known_ids is not None:
                known_ids.update(referenced_ids(json.dumps(outcome.structured, ensure_ascii=False)))
        else:
            record.update(outcome='error', error_category=(outcome.error or {}).get('error', {}).get('category'))
            err = (outcome.error or {}).get('error') or {}
            action['outcome'] = 'refused' if err.get('category') == 'controller_rejected' else 'error'
            action['error'] = {k: err.get(k) for k in ('category', 'code', 'message', 'http_status') if err.get(k) is not None}
        steer['action'] = action
        telemetry.TOOL_CALLS.labels(tool=call.name, outcome=record['outcome']).inc()
        telemetry.STEERING_ACTIONS.labels(action=act, outcome=action['outcome']).inc()
        log.info(json.dumps({'event': 'steering_action', 'request_id': request_id, 'action': act, 'outcome': action['outcome'],
                             'grant_id': issued['grant_id'], 'control_id': (steer.get('control') or {}).get('control_id')}))
        payload = {'result': outcome.for_model()}
        followed = await self._follow_control(mcp, call, steer, outcomes, tools_used) if outcome.ok else None
        if followed is not None:
            payload['control_after_wait'] = followed
            payload['note'] = ('control_after_wait is the state read after the request (tool_call_id %s-follow); the control keeps '
                               'running server-side after this answer.' % call.id)
        return payload

    async def _follow_control(self, mcp, call, steer, outcomes, tools_used):
        control_id = (steer.get('control') or {}).get('control_id')
        if not control_id or self.cfg.steering_initial_wait_seconds <= 0:
            return None
        deadline = time.monotonic() + self.cfg.steering_initial_wait_seconds
        last = None
        while True:
            control = (last.structured or {}).get('data') if last is not None and last.ok else steer['control']
            if control and control.get('phase') not in ('applying', 'restoring') and control.get('state') != 'stopping':
                break
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(3)
            last = await mcp.call_tool('get_steering_control', {'control_id': control_id})
        if last is None:
            return None
        cid = call.id + '-follow'
        outcomes[cid] = last
        tools_used.append({'call_id': cid, 'name': 'get_steering_control', 'arguments': {'control_id': control_id},
                           'outcome': ('partial' if last.partial else 'ok') if last.ok else 'error',
                           'error_category': None if last.ok else (last.error or {}).get('error', {}).get('category'),
                           'duration_ms': round(last.duration_ms, 1), 'source': 'agent'})
        if last.ok:
            steer['control'] = (last.structured or {}).get('data') or steer['control']
        return last.for_model()

    async def _parse_final(self, model, system, transcript, tools, text):
        parsed = _parse_json(text)
        if parsed is None:
            transcript = transcript + [{'role': 'assistant', 'text': text or '', 'tool_calls': []},
                                       {'role': 'user', 'text': prompts.REPAIR_JSON}]
            turn = await self._model_turn(model, system, transcript, tools, True)
            parsed = _parse_json(turn.text)
            text = turn.text if parsed is None else text
        if parsed is None:
            clean = _strip_reasoning(text or '').strip()
            return FinalAnswer(answer=clean or '(no structured answer from the model)', confidence='low',
                               limitations=['The model did not return the required structured answer: its text is shown as is.'])
        return parsed

    # ------------------------------------------------------------------------------------ response
    def _build(self, question, scope, lang, request_id, final, outcomes, tools_used, model):
        ok_ids, ground_ids, ground_payloads, windows = self._grounding_inputs(scope, outcomes, tools_used)
        answer, removed = policy.sanitize_output(final.answer)
        answer = textnorm.normalize(answer)
        facts = []
        known_ids = {t['call_id'] for t in tools_used}
        for f in final.observed_facts[:30]:
            statement, r2 = policy.sanitize_output(f.statement)
            removed = removed or r2
            facts.append({'statement': textnorm.normalize(statement), 'tool_call_ids': [i for i in f.tool_call_ids if i in known_ids]})
        interp = []
        for i in final.interpretation[:15]:
            statement, r3 = policy.sanitize_output(i.statement)
            removed = removed or r3
            interp.append({'statement': textnorm.normalize(statement), 'basis': textnorm.normalize(i.basis)})
        hypotheses = []
        for h in final.hypotheses[:6]:
            statement, r4 = policy.sanitize_output(h.statement)
            removed = removed or r4
            hypotheses.append({'statement': textnorm.normalize(statement), 'confidence': h.confidence,
                               'supporting_evidence': [textnorm.normalize(x)[:200] for x in h.supporting_evidence[:6]],
                               'contradicting_evidence': [textnorm.normalize(x)[:200] for x in h.contradicting_evidence[:6]],
                               'missing_evidence': [textnorm.normalize(x)[:200] for x in h.missing_evidence[:6]]})
        recommendations, dropped = validate_recommendations(final.recommendations, outcomes)
        texts = [answer] + [f['statement'] for f in facts] + [h['statement'] for h in hypotheses] + [r['statement'] for r in recommendations
                                                                                                     if r['source'] == 'model']
        grounding = ev.grounding(texts, ground_payloads, [question, scope['window'], scope.get('core') or ''],
                                 windows=windows, payload_ids=ground_ids)
        for kind, key in (('numbers', 'unverified_numbers'), ('identifiers', 'unverified_identifiers'),
                          ('network_functions', 'unverified_network_functions')):
            if grounding[key]:
                telemetry.GROUNDING_FAILURES.labels(kind=kind).inc()
        unavailable = set()
        for o in outcomes.values():
            unavailable.update(o.unavailable_sources)
        unavailable.update(s for s in final.unavailable_sources if _SOURCE_NAME.fullmatch(s or ''))
        executed = [(t['name'], outcomes[t['call_id']]) for t in tools_used if t['call_id'] in outcomes]
        assessment = conf_mod.assess(question_kind(question), executed, outcomes, grounding, sorted(unavailable), final.confidence)
        confidence = assessment['confidence']
        for h in hypotheses:          # a hypothesis is never more certain than the answer it belongs to
            if conf_mod.ORDER[h['confidence']] > conf_mod.ORDER[confidence]:
                h['confidence'] = confidence
        notes = []
        if assessment['diagnosis'] == 'unknown':
            notes.append(('INSUFFICIENT_EVIDENCE', 'agent'))
        if not grounding['ok']:
            notes.append(('GROUNDING_UNVERIFIED', 'agent'))
        if unavailable:
            notes.append(('SOURCES_UNAVAILABLE', 'agent'))
        if any(o.partial for o in outcomes.values()):
            notes.append(('PARTIAL_RESULTS', 'agent'))
        if removed:
            notes.append(('COMMANDS_REMOVED', 'agent'))
        if dropped:
            notes.append(('RECOMMENDATIONS_DROPPED', 'agent'))
        if recommendations:
            notes.append(('PLAYBOOK_MANUAL', 'agent'))
        if _untranslated(recommendations):
            notes.append(('PLAYBOOK_UNTRANSLATED', 'agent'))
        if re.search(r'\bla causa (è|e)\b|\bè causat[oa] da\b|\bthe cause is\b', answer, re.I):
            notes.append(('CORRELATION_NOT_CAUSE', 'agent'))
        if final.confidence and conf_mod.ORDER.get(final.confidence, 0) > conf_mod.ORDER[confidence]:
            notes.append(('Confidence computed deterministically: %s (the model proposed %s). Reasons: %s.'
                          % (confidence, final.confidence, '; '.join(assessment['reasons'])), 'agent'))
        notes += [(textnorm.normalize(n), 'model') for n in final.limitations]
        for cid in ok_ids:
            notes += [(n, 'tool') for n in (outcomes[cid].structured.get('limitations') or [])]
        if scope['window_source'] == 'default':
            notes.append(('DEFAULT_WINDOW', 'agent'))
        detail = lim.canonical(notes, sources=sorted(unavailable), window=scope['window'])[:12]
        status = 'clarification_needed' if final.needs_clarification else 'answered'
        if final.needs_clarification and final.clarification_question:
            answer = textnorm.normalize(policy.sanitize_output(final.clarification_question)[0])
        evidence = [self._evidence_row(t, outcomes[t['call_id']]) for t in tools_used if t['call_id'] in outcomes]
        return self._response(status, answer, lang, scope, confidence, facts, interp, evidence[:self.cfg.max_evidence_items],
                              sorted(unavailable), [d['text'] for d in detail], tools_used, request_id, grounding, model,
                              hypotheses=hypotheses, recommendations=recommendations, assessment=assessment, limitations_detail=detail)

    @staticmethod
    def _evidence_row(t, o):
        sc = o.structured or {}
        return {'call_id': t['call_id'], 'tool': t['name'], 'arguments': t['arguments'], 'ok': o.ok,
                'status': sc.get('status') if o.ok else 'error', 'partial': o.partial, 'unavailable_sources': o.unavailable_sources,
                'endpoints': [e.get('endpoint') for e in sc.get('evidence') or []], 'observed_at': sc.get('observed_at'),
                'mcp_request_id': sc.get('request_id'), 'truncated': sc.get('truncated'),
                'key_values': ev.summarize(t['name'], sc) if o.ok else {'error': (o.error or {}).get('error')}}

    def _simple(self, status, answer, lang, request_id, scope, limitations=(), policy_category=None):
        detail = lim.canonical([(n, 'agent') for n in limitations], window=(scope or {}).get('window') or DEFAULT_WINDOW)
        resp = self._response(status, answer, lang, scope, 'low', [], [], [], [], [d['text'] for d in detail], [], request_id, None, None,
                              limitations_detail=detail)
        if policy_category:
            resp['policy'] = {'refused': True, 'category': policy_category}
        return resp

    def _response(self, status, answer, lang, scope, confidence, facts, interp, evidence, unavailable, limitations, tools_used,
                  request_id, grounding, model, error=None, hypotheses=(), recommendations=(), assessment=None, limitations_detail=()):
        """`lang` is the language detected in the question (input_language); every text written for the user is in
        OUTPUT_LANGUAGE, also kept in `language` (the language of `answer`) for existing clients."""
        return {'status': status, 'answer': answer, 'language': OUTPUT_LANGUAGE, 'input_language': lang, 'output_language': OUTPUT_LANGUAGE,
                'scope': scope, 'confidence': confidence,
                'observed_facts': facts, 'interpretation': interp, 'hypotheses': list(hypotheses), 'evidence': evidence,
                'unavailable_sources': unavailable, 'limitations': limitations, 'limitations_detail': list(limitations_detail),
                'recommendations': list(recommendations), 'assessment': assessment, 'tools_used': tools_used, 'grounding': grounding,
                'model': {'provider': getattr(model, 'provider', None), 'name': self.cfg.model} if model is not None else None,
                'error': error, 'request_id': request_id, 'generated_at': _utc_now()}

    def error_response(self, err, question=''):
        lang = policy.question_language(question)
        resp = self._response('error', None, lang, None, 'low', [], [], [], [], [], [], getattr(err, 'request_id', None) or uuid.uuid4().hex,
                              None, None, error={'category': err.category, 'message': err.message})
        if getattr(err, 'steering', None) is not None:
            resp['steering'] = err.steering
        return resp


# ---- traffic steering (steering/README.md) -----------------------------------------------------------------------
STEERING_NOTE = ('The steering control runs server-side in the steering controller: it continues after this answer, when the page '
                 'is closed or reloaded and after restarts, until it is stopped from the chat ("Stop the traffic steering for slice 1").')
# the control fields the response carries (the UI follows the rest through /v1/steering/controls/<id>)
CONTROL_KEYS = ('control_id', 'state', 'phase', 'core', 'scope', 'server', 'primary_path', 'fallback_path', 'desired_path', 'criterion',
                'created_at', 'updated_at', 'stop_requested_at', 'initial', 'monitoring', 'failover', 'failovers_used', 'max_failovers',
                'stop', 'error', 'recovery', 'members', 'limitations')


def new_steering(question, trigger):
    return {'intent': steering_command.intent(question) if trigger == 'user' else None, 'actions_offered': trigger == 'user',
            'sent': False, 'action': None, 'control': None}


def steering_public(steer):
    """The structured `steering` field of a response, present in steering mode also when the request failed."""
    control = steer.get('control')
    action = steer.get('action')
    if action is None and steer.get('intent') in ('start', 'stop'):
        action = {'tool': '%s_traffic_steering' % steer['intent'], 'act': steer['intent'], 'outcome': 'not_requested',
                  'error': {'code': 'not_requested', 'message': 'no %s was sent for this request' % steer['intent']}}
    return {'mode': True, 'intent': steer.get('intent'), 'actions_offered': steer.get('actions_offered', False), 'action': action,
            'control': {k: control.get(k) for k in CONTROL_KEYS if k in control} if isinstance(control, dict) and control.get('control_id')
            else None, 'note': STEERING_NOTE}


def _guidance_items(outcomes):
    """(playbook_id, item_id) -> guidance item, for every get_operational_guidance result of this question."""
    items = {}
    for o in outcomes.values():
        if o.ok and (o.structured or {}).get('tool') == 'get_operational_guidance':
            d = o.structured.get('data') or {}
            for key in ('recommended_checks', 'recommended_actions'):
                for i in d.get(key) or []:
                    if i.get('manual') is True and i.get('automatic_execution') is False:
                        items[(i.get('playbook_id'), i.get('item_id'))] = i
    return items


def _recommendation(item, statement, source):
    """The authoritative fields come from the playbook item, never from the model: manual is always True. Texts are in
    English (playbook_en): the playbook's own text for a derived suggestion, the model's English paraphrase otherwise."""
    text_en, verification, reason, translated = playbook_en.item(item)
    rec = {'statement': text_en if source == 'playbook' else statement, 'playbook_id': item['playbook_id'],
           'playbook_version': item['playbook_version'], 'item_id': item['item_id'], 'kind': item.get('kind'),
           'priority': item.get('priority'), 'risk': item.get('risk'), 'manual': True, 'automatic_execution': False,
           'applicability_reason': reason, 'verification': verification, 'evidence_required': item.get('evidence_required') or [],
           'reference': item.get('reference'), 'source': source}
    if not translated:
        rec['_untranslated'] = True
    return rec


def _untranslated(recs):
    """True when a suggestion kept a playbook text the English catalog does not have (the internal mark is removed)."""
    return bool([r.pop('_untranslated') for r in recs if '_untranslated' in r])


def derive_recommendations(outcomes, limit=8):
    items = sorted(_guidance_items(outcomes).values(), key=lambda i: (i.get('priority', 9), i.get('kind') != 'read_only_check',
                                                                       i['playbook_id'], i['item_id']))
    return [_recommendation(i, textnorm.normalize(i.get('text') or ''), 'playbook') for i in items[:limit]]


def validate_recommendations(proposed, outcomes):
    """Keeps a model suggestion only when it names a playbook item this question's guidance returned (same id and
    version) and contains no command; otherwise it is dropped. With guidance and no valid suggestion from the
    model, the guidance items themselves are used. Returns (recommendations, dropped_count)."""
    items = _guidance_items(outcomes)
    out, dropped, used = [], 0, set()
    for r in proposed[:10]:
        item = items.get((r.playbook_id, r.item_id))
        if item is None or (r.playbook_version is not None and r.playbook_version != item['playbook_version']):
            dropped += 1
            continue
        statement, removed = policy.sanitize_output(r.statement)
        if removed or (r.playbook_id, r.item_id) in used:
            dropped += 1
            continue
        used.add((r.playbook_id, r.item_id))
        out.append(_recommendation(item, textnorm.normalize(statement), 'model'))
    telemetry.RECOMMENDATIONS.labels(outcome='accepted').inc(len(out))
    telemetry.RECOMMENDATIONS.labels(outcome='dropped').inc(dropped)
    if not out and items:
        out = derive_recommendations(outcomes)
        telemetry.RECOMMENDATIONS.labels(outcome='derived').inc(len(out))
    return out, dropped


# The capability matrix is a contract the model must read WHOLE (a truncated matrix reads as "capability not
# listed"): get_capabilities gets its own, larger budget; every other tool keeps AGENT_MAX_TOOL_RESULT_CHARS.
CONTRACT_RESULT_CHARS = {'get_capabilities': 30000, 'get_steering_state': 24000, 'get_steering_control': 24000,
                         'start_traffic_steering': 40000, 'stop_traffic_steering': 40000, 'list_steering_controls': 16000,
                         'get_steering_capabilities': 16000}


def result_budget(tool, cfg):
    return max(cfg.max_tool_result_chars, CONTRACT_RESULT_CHARS.get(tool, 0))


SCOPE_ERRORS = {
    'core_out_of_scope': 'the user asked about a different core: use the core given in the scope',
    'core_not_specified': 'the user did not specify a core: ask which core to analyse instead of choosing one',
    'window_out_of_scope': 'the user asked for a specific window: use it',
    'invalid_arguments': 'tool arguments were not a valid JSON object',
    'unseen_identifier': ('use only an incident_id, trace_id or control_id that a previous tool result returned or that the '
                          'question contains'),
}
# tools whose identifier argument must come from the data or the question, never from the model's imagination
IDENTIFIER_ARGS = {'get_trace': 'trace_id', 'get_incident_evidence': 'incident_id', 'get_operational_guidance': 'incident_id',
                   'get_steering_control': 'control_id', 'stop_traffic_steering': 'control_id'}


def enforce_scope(tool, arguments, scope):
    """Deterministic scope enforcement on the model's arguments. The model may not pick a core the user did
    not ask for, nor change a window the user asked for."""
    if not isinstance(arguments, dict) or arguments.get('__invalid_json__'):
        return {}, 'invalid_arguments'
    args = dict(arguments)
    core = args.get('core')
    if core is not None:
        if scope['core'] is None:
            return args, 'core_not_specified'
        if scope['core'] != 'all' and core != scope['core']:
            return args, 'core_out_of_scope'
    if scope['window_source'] != 'default' and 'window' in args and args['window'] != scope['window']:
        args['window'] = scope['window']
    if scope['window_source'] != 'default' and 'window' not in args and tool in WINDOWED_TOOLS:
        args['window'] = scope['window']
    return args, None


WINDOWED_TOOLS = ('get_network_summary', 'get_nf_health', 'get_kpis', 'get_log_events', 'get_procedures', 'get_anomalies', 'get_incidents')


_SOURCE_NAME = re.compile(r'[a-z0-9-]{2,40}')


def visible_texts(final, every=False):
    """[(path, text)] of every text of a model answer the user reads (identifiers inside them are masked by `language`). A
    model limitation that maps onto a canonical one is shown in its canonical English text, so it is not judged. With
    `every`, all text paths of the answer, also empty ones and canonical limitations (to compare an answer with its rewrite)."""
    out = [('answer', final.answer)]
    if final.clarification_question or every:
        out.append(('clarification_question', final.clarification_question))
    for i, f in enumerate(final.observed_facts):
        out.append(('observed_facts.%d' % i, f.statement))
    for i, x in enumerate(final.interpretation):
        out += [('interpretation.%d.statement' % i, x.statement), ('interpretation.%d.basis' % i, x.basis)]
    for i, h in enumerate(final.hypotheses):
        out.append(('hypotheses.%d.statement' % i, h.statement))
        for key in ('supporting_evidence', 'contradicting_evidence', 'missing_evidence'):
            out += [('hypotheses.%d.%s.%d' % (i, key, j), t) for j, t in enumerate(getattr(h, key))]
    for i, r in enumerate(final.recommendations):
        out.append(('recommendations.%d' % i, r.statement))
    for i, t in enumerate(final.limitations):
        if every or lim.classify(t) is None:
            out.append(('limitations.%d' % i, t))
    if every:
        return [(p, t or '') for p, t in out]
    return [(p, t) for p, t in out if t]


def _structure(final):
    """Everything a rewrite into English must leave unchanged except the wording."""
    return {'confidence': final.confidence, 'needs_clarification': final.needs_clarification,
            'clarification_question': bool(final.clarification_question),
            # only the source names the response shows (`_build`): a free sentence the model put there is never shown and
            # may be translated (seen live with the real model, 2026-10-13)
            'unavailable_sources': sorted(s for s in final.unavailable_sources if _SOURCE_NAME.fullmatch(s or '')),
            'facts': [f.tool_call_ids for f in final.observed_facts], 'interpretation': len(final.interpretation),
            'hypotheses': [(h.confidence, len(h.supporting_evidence), len(h.contradicting_evidence), len(h.missing_evidence))
                           for h in final.hypotheses],
            'recommendations': [(r.playbook_id, r.playbook_version, r.item_id) for r in final.recommendations],
            'limitations': len(final.limitations)}


def _strip_reasoning(text):
    return re.sub(r'<think>.*?</think>', '', text or '', flags=re.S | re.I)


def _parse_json(text):
    if not text:
        return None
    t = _strip_reasoning(text).strip()
    t = re.sub(r'^```(?:json)?\s*|\s*```$', '', t)
    start, end = t.find('{'), t.rfind('}')
    if start < 0 or end <= start:
        return None
    try:
        return FinalAnswer.model_validate(json.loads(t[start:end + 1]))
    except (ValueError, ValidationError):
        return None


def _unwrap(group):
    for exc in group.exceptions:
        if isinstance(exc, BaseExceptionGroup):
            return _unwrap(exc)
        if isinstance(exc, AgentError):
            return exc
    return AgentError('internal', 'unexpected failure (%s)' % type(group.exceptions[0]).__name__)


def _utc_now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
