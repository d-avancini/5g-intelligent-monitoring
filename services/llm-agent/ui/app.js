// 5G Intelligent Monitoring -- web interface of llm-agent (docs/web-interface.md): read-only, except the traffic steering of
// slice 1 that a chat request starts or stops (its card is drawn by steering.js).
//
// Everything shown here comes from the model, the tools, the logs or the user and is UNTRUSTED: it is only
// ever put in the page with textContent / text nodes created explicitly (never innerHTML or similar HTML
// sinks). The page talks only to its own origin (POST /v1/query). The history lives only in the memory of
// this page: no localStorage, sessionStorage, IndexedDB or cookies.
(() => {
  'use strict';

  const MAX_CHARS = 2000;
  const CLIENT_TIMEOUT_MS = 200000;
  const STATUS_LABEL = {
    answered: 'Answer', clarification_needed: 'Clarification needed', refused: 'Request refused (read-only)',
    error: 'Error', aborted: 'Cancelled', network: 'Network error',
  };
  const CONFIDENCE_LABEL = { high: 'high', medium: 'medium', low: 'low' };
  const CORE_LABEL = { free5gc: 'free5GC', oai: 'OAI', all: 'free5GC and OAI (separately)' };
  const SOURCE_LABEL = { request: 'chosen in the request', question: 'taken from the question', default: 'default', unspecified: 'not specified' };
  const ERROR_HELP = {
    model_auth_failed: 'The model provider rejected the configured credential: an operator must check the key in the Kubernetes Secret.',
    model_request_rejected: 'The model provider rejected the request: an operator must check the configured credential.',
    model_quota_exceeded: 'The quota or credit of the model provider is exhausted.',
    model_rate_limited: 'The model provider is temporarily limiting requests: try again later.',
    model_not_found: 'The configured model is not available at the provider.',
    model_not_configured: 'No model is configured: questions that need the model cannot be answered.',
    model_unavailable: 'The model provider cannot be reached.',
    model_timeout: 'The model provider did not answer in time.',
    model_bad_response: 'The model provider returned an invalid response.',
    mcp_unavailable: 'The MCP server cannot be reached: no observability data is available.',
    mcp_protocol_error: 'Protocol error with the MCP server.',
    policy_unavailable: 'The response policy of the agent is not loaded: an operator must check the llm-agent-response-policy ConfigMap.',
    output_language_violation: 'The answer could not be produced in English, so it was withheld: ask the question again.',
    timeout: 'The question was not answered within the maximum time of the agent.',
    invalid_request: 'Invalid request: check the length of the question, the core and the window.',
    forbidden_origin: 'Request refused: it comes from a site other than this interface.',
    internal: 'Internal error of the agent.',
  };

  const history = [];        // this page only, in memory
  let controller = null;
  let ticker = null;
  let seq = 0;

  const $ = (id) => document.getElementById(id);

  // Builds an element. Text and children are always inserted as text nodes / nodes; only a fixed set of
  // attributes is accepted, so data can never become markup, a URL or an event handler.
  const ATTRS = new Set(['id', 'type', 'role', 'tabindex', 'title', 'lang', 'scope', 'open']);
  function h(tag, props, ...children) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k.startsWith('aria-') || k.startsWith('data-') || ATTRS.has(k)) el.setAttribute(k, String(v));
      else throw new Error('attribute not allowed: ' + k);
    }
    for (const c of children.flat(Infinity)) {
      if (c === undefined || c === null || c === false) continue;
      el.append(c instanceof Node ? c : String(c));
    }
    return el;
  }

  const text = (v) => (v === undefined || v === null ? '' : String(v));
  const fmtArgs = (args) => (args && typeof args === 'object'
    ? Object.entries(args).map(([k, v]) => k + '=' + (typeof v === 'object' ? JSON.stringify(v) : text(v))).join(', ') : '');

  function setState(state) {
    document.body.setAttribute('data-state', state);
  }

  function announce(msg) {
    $('status').textContent = msg;
  }

  function section(title, ...content) {
    const id = 'sec-' + (++seq);
    return h('section', { class: 'block', 'aria-labelledby': id }, h('h3', { id }, title), content);
  }

  function list(items, render, empty) {
    if (!items || !items.length) return h('p', { class: 'muted' }, empty);
    return h('ul', { class: 'items' }, items.map((x) => h('li', null, render(x))));
  }

  function badge(label, cls) {
    return h('span', { class: 'badge ' + cls }, label);
  }

  // ---------------------------------------------------------------------------------------- rendering
  function renderScope(scope) {
    if (!scope) return h('p', { class: 'muted' }, 'Scope not determined.');
    return h('dl', { class: 'kv' },
      h('dt', null, 'Core'), h('dd', null, scope.core ? (CORE_LABEL[scope.core] || text(scope.core)) : 'not specified',
        ' (', SOURCE_LABEL[scope.core_source] || text(scope.core_source), ')'),
      h('dt', null, 'Window'), h('dd', null, text(scope.window), ' (', SOURCE_LABEL[scope.window_source] || text(scope.window_source), ')'));
  }

  const KIND_LABEL = { read_only_check: 'read-only check', zero_risk: 'no effect', manual_mitigation: 'manual intervention',
    disruptive: 'manual intervention with impact' };
  const RISK_LABEL = { none: 'none', low: 'low', medium: 'medium', high: 'high' };

  // Suggestions come only from versioned playbooks returned by the tools: always manual, never executed.
  function renderRecommendations(recs) {
    return list(recs, (r) => [
      h('p', null, badge('manual', 'warn'), ' ', text(r.statement)),
      h('p', { class: 'muted' }, 'Playbook ', h('code', null, text(r.playbook_id) + ' v' + text(r.playbook_version)), ' · ',
        text(KIND_LABEL[r.kind] || r.kind), ' · priority ', text(r.priority), ' · risk ', text(RISK_LABEL[r.risk] || r.risk)),
      r.applicability_reason ? h('p', { class: 'muted' }, 'Why it applies: ', text(r.applicability_reason)) : null,
      r.verification ? h('p', { class: 'muted' }, 'Verification: ', text(r.verification)) : null,
    ], 'No suggestion: no playbook item was returned for this question.');
  }

  function renderHypotheses(hs) {
    return list(hs, (x) => [
      h('p', null, badge(CONFIDENCE_LABEL[x.confidence] || text(x.confidence), 'conf-' + text(x.confidence)), ' ', text(x.statement)),
      x.supporting_evidence && x.supporting_evidence.length ? h('p', { class: 'muted' }, 'For: ', x.supporting_evidence.map(text).join(', ')) : null,
      x.contradicting_evidence && x.contradicting_evidence.length ? h('p', { class: 'muted' }, 'Against: ', x.contradicting_evidence.map(text).join(', ')) : null,
      x.missing_evidence && x.missing_evidence.length ? h('p', { class: 'muted' }, 'Missing: ', x.missing_evidence.map(text).join(', ')) : null,
    ], 'No hypothesis.');
  }

  function renderAssessment(a, confidence) {
    const head = h('p', null, badge(CONFIDENCE_LABEL[confidence] || text(confidence), 'conf-' + text(confidence)),
      a && a.diagnosis === 'unknown' ? [' ', badge('no diagnosis', 'bad')] : null);
    if (!a) return head;
    return [head, h('p', { class: 'muted' }, 'Computed deterministically from the sources, not chosen by the model',
      a.model_proposed ? ' (model proposal: ' + (CONFIDENCE_LABEL[a.model_proposed] || text(a.model_proposed)) + ')' : '', '.'),
      list(a.reasons, text, 'No reason given.')];
  }

  function renderGrounding(g) {
    if (!g) return h('p', { class: 'muted' }, 'No grounding check (no model answer).');
    const parts = [h('p', null, g.ok ? badge('verified', 'ok') : badge('not verified', 'warn'), ' ',
      g.ok ? 'Every value, identifier and network function cited appears in the retrieved data'
        : 'Some items of the answer do not appear in the retrieved data: treat them as unverified',
      ' (numbers checked: ', text(g.checked_numbers), ').')];
    const rows = [['Unverified numbers', g.unverified_numbers], ['Unverified identifiers', g.unverified_identifiers],
      ['Unverified network functions', g.unverified_network_functions]];
    for (const [label, values] of rows) {
      if (values && values.length) parts.push(h('p', null, label + ': ', values.map(text).join(', ')));
    }
    return parts;
  }

  function renderEvidence(evidence) {
    return list(evidence, (e) => [
      h('p', null, h('strong', null, text(e.tool)), ' ', h('code', null, text(e.call_id)), ' ',
        e.ok ? badge(e.partial ? 'partial' : text(e.status || 'ok'), e.partial ? 'warn' : 'ok') : badge('error', 'bad')),
      h('p', { class: 'muted' }, 'Arguments: ', fmtArgs(e.arguments) || 'none',
        e.observed_at ? ' · observed: ' + text(e.observed_at) : '',
        e.unavailable_sources && e.unavailable_sources.length ? ' · unavailable sources: ' + e.unavailable_sources.map(text).join(', ') : '',
        e.truncated ? ' · truncated result' : ''),
      e.key_values && Object.keys(e.key_values).length
        ? h('details', null, h('summary', null, 'Main returned values'), h('pre', null, JSON.stringify(e.key_values, null, 2)))
        : null,
    ], 'No evidence: no tool returned data.');
  }

  function renderTools(tools) {
    if (!tools || !tools.length) return h('p', { class: 'muted' }, 'No tool used.');
    return h('div', { class: 'table-wrap' }, h('table', null,
      h('thead', null, h('tr', null, ['Call', 'Tool', 'Arguments', 'Outcome', 'Duration'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', null, tools.map((t) => h('tr', null,
        h('td', null, h('code', null, text(t.call_id))), h('td', null, text(t.name)), h('td', null, fmtArgs(t.arguments)),
        h('td', null, text(t.outcome), t.error_category ? ' (' + text(t.error_category) + ')' : '',
          t.duplicate_of ? ' → ' + text(t.duplicate_of) : ''),
        h('td', null, t.duration_ms !== undefined ? text(t.duration_ms) + ' ms' : ''))))));
  }

  function renderClarification(entry) {
    const body = entry.body;
    const wrap = [h('p', { class: 'answer' }, text(body.answer))];
    if (!body.scope || !body.scope.core) {
      const choices = [['free5gc', 'Analyse free5GC'], ['oai', 'Analyse OAI'], ['all', 'Both cores']];
      wrap.push(h('div', { class: 'actions' }, choices.map(([core, label]) => {
        const b = h('button', { type: 'button', 'data-core': core }, label);
        b.addEventListener('click', () => ask(entry.request.question, core, entry.request.window || ''));
        return b;
      })));
    }
    return wrap;
  }

  // The steering card of an answer (steering.js): present in steering mode, also for an error after the request was sent.
  function steeringSection(b) {
    if (!b || !b.steering || !window.SteeringCard) return null;
    return section('Traffic steering', window.SteeringCard.fromAnswer(b.steering));
  }

  function renderBody(entry) {
    const b = entry.body || {};
    const out = [];
    const status = entry.kind || b.status;
    out.push(h('p', { class: 'summary' }, badge(STATUS_LABEL[status] || text(status), status === 'answered' ? 'ok' : (status === 'error' || status === 'network' ? 'bad' : 'warn')),
      entry.httpStatus ? ' HTTP ' + entry.httpStatus : '', ' · question: ', h('q', { lang: b.input_language || null }, text(entry.request.question))));
    if (status === 'aborted' || status === 'network') {
      out.push(h('p', { class: 'answer' }, entry.message));
      return out;
    }
    if (status === 'error') {
      const err = b.error || {};
      out.push(section('Error', h('p', null, 'Category: ', h('code', null, text(err.category || 'unknown'))),
        h('p', null, ERROR_HELP[err.category] || 'Error returned by the service.'),
        err.message ? h('p', { class: 'muted' }, 'Detail: ', text(err.message)) : null,
        h('p', { class: 'muted' }, 'No made-up answer: the answer field is empty.')));
      out.push(steeringSection(b));
      return out;
    }
    if (status === 'clarification_needed') {
      out.push(section('Clarification needed', renderClarification(entry)));
      out.push(steeringSection(b));
      out.push(section('Core and window', renderScope(b.scope)));
      return out;
    }
    if (status === 'refused') {
      out.push(section('Answer', h('p', { class: 'answer' }, text(b.answer))));
      if (b.recommendations && b.recommendations.length) {
        out.push(section('Manual guidance (from playbooks, never executed)', renderRecommendations(b.recommendations)));
      }
      out.push(section('Limitations', list(b.limitations, text, 'None.')));
      return out;
    }
    const partial = (b.unavailable_sources && b.unavailable_sources.length) || (b.evidence || []).some((e) => e.partial || !e.ok);
    if (partial) {
      out.push(h('p', { class: 'notice', role: 'note' }, 'Answer based on partial data: some observability sources did not respond.'));
    }
    out.push(section('Answer', h('p', { class: 'answer' }, text(b.answer))));
    out.push(steeringSection(b));
    out.push(section('Core and window', renderScope(b.scope)));
    out.push(section('Confidence', renderAssessment(b.assessment, b.confidence)));
    out.push(section('Observed facts', list(b.observed_facts, (f) => [text(f.statement),
      f.tool_call_ids && f.tool_call_ids.length ? h('span', { class: 'muted' }, ' [', f.tool_call_ids.map(text).join(', '), ']') : null],
    'No observed fact.')));
    out.push(section('Interpretations', list(b.interpretation, (i) => [text(i.statement),
      i.basis ? h('span', { class: 'muted' }, ' — basis: ', text(i.basis)) : null], 'No interpretation.')));
    out.push(section('Hypotheses', renderHypotheses(b.hypotheses)));
    out.push(section('Suggestions (manual, from playbooks)', renderRecommendations(b.recommendations)));
    out.push(section('Evidence', renderEvidence(b.evidence)));
    out.push(section('Tools used', renderTools(b.tools_used)));
    out.push(section('Unavailable sources', list(b.unavailable_sources, text, 'None: every source queried answered.')));
    out.push(section('Limitations', list(b.limitations, text, 'No limitation declared.')));
    out.push(section('Grounding', renderGrounding(b.grounding)));
    return out;
  }

  function renderMeta(entry) {
    const b = entry.body || {};
    const m = b.model;
    return section('Model and timestamp', h('dl', { class: 'kv' },
      h('dt', null, 'Model'), h('dd', null, m ? text(m.name) + ' (' + text(m.provider) + ')' : 'none (answer without a model)'),
      h('dt', null, 'Generated'), h('dd', null, text(b.generated_at || entry.finishedAt)),
      h('dt', null, 'Request ID'), h('dd', null, h('code', null, text(b.request_id || '—'))),
      h('dt', null, 'Response time'), h('dd', null, (entry.elapsedMs / 1000).toFixed(1) + ' s')));
  }

  function show(entry) {
    const result = $('result');
    result.hidden = false;
    // renderBody leaves a null where an answer has no steering card: replaceChildren(null) would insert the text "null"
    $('result-body').replaceChildren(...renderBody(entry).filter((n) => n), renderMeta(entry));
    result.focus();
  }

  function addHistory(entry) {
    history.push(entry);
    $('history-empty').hidden = true;
    const b = h('button', { type: 'button', class: 'history-item' },
      h('span', { class: 'when' }, entry.finishedAt.slice(11, 19)), ' ', h('span', null, text(entry.request.question)),
      ' ', badge(STATUS_LABEL[entry.kind || (entry.body || {}).status] || '?', 'muted'));
    b.addEventListener('click', () => show(entry));
    $('history').append(h('li', null, b));
  }

  // ---------------------------------------------------------------------------------------- request
  function busy(on) {
    $('send').disabled = on;
    $('cancel').disabled = !on;
    $('question').setAttribute('aria-busy', on ? 'true' : 'false');
    $('result').setAttribute('aria-busy', on ? 'true' : 'false');
  }

  function finish(entry, state, message) {
    clearInterval(ticker);
    ticker = null;
    controller = null;
    busy(false);
    entry.finishedAt = new Date().toISOString();
    entry.elapsedMs = Date.now() - entry.started;
    addHistory(entry);
    show(entry);
    setState(state);
    announce(message);
  }

  async function ask(question, core, windowValue) {
    const q = (question || '').trim();
    if (q.length < 3 || q.length > MAX_CHARS) {
      announce('The question must be between 3 and ' + MAX_CHARS + ' characters.');
      $('question').focus();
      return;
    }
    if (controller) controller.abort('superseded');
    if (ticker) clearInterval(ticker);
    const request = { question: q };
    if (core) request.core = core;
    if (windowValue) request.window = windowValue;
    const entry = { request, started: Date.now() };
    controller = new AbortController();
    const mine = controller;
    const timeout = setTimeout(() => mine.abort('timeout'), CLIENT_TIMEOUT_MS);
    busy(true);
    setState('loading');
    announce('Analysing…');
    ticker = setInterval(() => announce('Analysing… ' + Math.round((Date.now() - entry.started) / 1000) + ' s'), 1000);
    try {
      const res = await fetch('/v1/query', {
        method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' }, body: JSON.stringify(request),
        signal: mine.signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer', mode: 'same-origin',
      });
      let body = null;
      try { body = JSON.parse(await res.text()); } catch (_) { body = null; }
      entry.httpStatus = res.status;
      if (!body || typeof body !== 'object') {
        entry.kind = 'network';
        entry.message = 'Invalid response from the service (HTTP ' + res.status + ').';
        finish(entry, 'error', entry.message);
        return;
      }
      entry.body = body;
      if (!res.ok || body.status === 'error') {
        entry.kind = 'error';
        finish(entry, 'error', 'Error: ' + text((body.error || {}).category || ('HTTP ' + res.status)) + '.');
        return;
      }
      entry.kind = body.status;
      const done = { answered: 'Answer received, confidence ' + (CONFIDENCE_LABEL[body.confidence] || text(body.confidence)) + '.',
        clarification_needed: 'Clarification needed: ' + text(body.answer), refused: 'Request refused: the assistant is read-only.' };
      finish(entry, body.status === 'answered' ? 'done' : body.status, done[body.status] || 'Answer received.');
    } catch (err) {
      if (mine.signal.aborted && mine.signal.reason === 'superseded') return;
      if (mine.signal.aborted) {
        entry.kind = 'aborted';
        entry.message = mine.signal.reason === 'timeout' ? 'No answer within ' + CLIENT_TIMEOUT_MS / 1000 + ' s: request cancelled.'
          : 'Request cancelled by the user.';
        // cancelling stops waiting in this page only: a steering request may already be running on the server
        entry.message += ' This only stops waiting for the answer in this page: it does not stop a traffic steering operation the server'
          + ' may already have started. Its state appears in the "Active traffic steering" panel; to stop it, send "Stop the traffic'
          + ' steering for slice 1".';
        finish(entry, 'aborted', entry.message);
        if (window.SteeringCard) [2000, 15000, 45000].forEach((t) => setTimeout(() => window.SteeringCard.recover(), t));
      } else {
        entry.kind = 'network';
        entry.message = 'The service cannot be reached (network error).';
        finish(entry, 'error', entry.message);
      }
    } finally {
      clearTimeout(timeout);
    }
  }

  // ---------------------------------------------------------------------------------------- examples panel
  // A disclosure (button aria-expanded + aria-controls, region hidden while closed): closed on load, opened and closed
  // in the page without any request. Choosing an example only fills the question field (editable, focused): nothing is
  // sent until the user presses Send or Ctrl+Enter.
  function initExamples(question) {
    const toggle = $('examples-toggle');
    const body = $('examples-body');
    const label = $('examples-toggle-label');
    const setOpen = (open) => {
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      body.hidden = !open;
      label.textContent = open ? 'Hide example questions' : 'Show example questions';
    };
    setOpen(false);
    toggle.addEventListener('click', () => setOpen(toggle.getAttribute('aria-expanded') !== 'true'));
    body.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') {
        setOpen(false);
        toggle.focus();
      }
    });
    for (const b of body.querySelectorAll('button.example')) {
      b.addEventListener('click', () => {
        question.value = b.getAttribute('data-question') || '';
        question.focus();
        question.setSelectionRange(question.value.length, question.value.length);
        announce('Example copied into the question field: edit it if needed, then press Send.');
      });
    }
  }

  function init() {
    const form = $('ask-form');
    const question = $('question');
    form.addEventListener('submit', (ev) => {
      ev.preventDefault();
      ask(question.value, $('core').value, $('window').value);
    });
    question.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) {
        ev.preventDefault();
        form.requestSubmit();
      }
    });
    $('cancel').addEventListener('click', () => { if (controller) controller.abort('user'); });
    initExamples(question);
    setState('ready');
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
