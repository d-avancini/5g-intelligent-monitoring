// 5G Intelligent Monitoring -- notification drawer of the automatic event analyses (docs/mcp-subscriptions.md, docs/web-interface.md).
//
// Everything shown here (analyses written by the model, event fields, error categories) is UNTRUSTED: it is only put in the
// page as text nodes through h() (never innerHTML or any other HTML sink). The page talks only to its own origin: an
// EventSource on /v1/event-analyses/stream (the browser resumes it with Last-Event-ID) and GET /v1/event-analyses/<event_id>
// for the details. The drawer never opens by itself. The ONLY data kept in the browser is which notifications were read:
// one localStorage key holding event ids (evt_ + 16 hex), nothing else. The chat (app.js) is not changed by this file; "Ask
// about this incident" only fills the question field and focuses it -- it never sends.
(() => {
  'use strict';

  const STREAM_URL = '/v1/event-analyses/stream';
  const DETAIL_URL = '/v1/event-analyses/';
  const STATUS_URL = '/v1/subscription/status';
  const READ_KEY = '5gim.event-analyses.read.v1';
  const MAX_READ = 1000;
  const TOAST_MS = 6000;
  const EVENT_ID = /^evt_[0-9a-f]{16}$/;
  const INCIDENT_ID = /^[0-9a-f]{16}$/;
  const STATE_LABEL = { queued: 'Queued', running: 'Analyzing', answered: 'Analysis ready', failed: 'Failed', discarded: 'Discarded',
    resolved: 'Resolved' };
  const STATE_CLASS = { queued: 'muted', running: 'warn', answered: 'ok', failed: 'bad', discarded: 'muted', resolved: 'ok' };
  const TYPE_LABEL = { 'incident.opened': 'Incident opened', 'incident.resolved': 'Incident resolved' };
  const CORE_LABEL = { free5gc: 'free5GC', oai: 'OAI' };
  const INCIDENT_LABEL = { TELEMETRY_UNAVAILABLE: 'Telemetry unavailable', NF_UNAVAILABLE: 'Network function unavailable',
    NF_DEGRADATION: 'Network function degraded', PROCEDURE_FAILURE: 'Procedure failure', PROCEDURE_UNKNOWN: 'Procedure outcome unknown',
    NWDAF_PIPELINE_DEGRADED: 'NWDAF pipeline degraded' };
  const SUB_LABEL = { connected: 'Connected', connecting: 'Connecting', reconnecting: 'Reconnecting', disabled: 'Disabled', error: 'Error' };
  const CONFIDENCE_LABEL = { high: 'high', medium: 'medium', low: 'low' };

  const analyses = new Map();      // event_id -> card (compact record from the stream)
  let readIds = new Set();
  let ready = false;               // true after the initial cards: later frames are real changes
  let lastFocus = null;
  let toastTimer = null;
  let source = null;
  let lastId = null;               // change sequence of the last frame received: resumes a re-created stream without duplicates
  let retryTimer = null;
  let retries = 0;

  const $ = (id) => document.getElementById(id);
  const text = (v) => (v === undefined || v === null ? '' : String(v));
  const ATTRS = new Set(['id', 'type', 'role', 'tabindex', 'title', 'lang', 'scope', 'datetime']);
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
  const badge = (label, cls) => h('span', { class: 'badge ' + cls }, label);
  const when = (iso) => (iso ? text(iso).replace('T', ' ').replace('Z', ' UTC') : 'not available');

  // ------------------------------------------------------------------------------------------ read state (event ids only)
  function loadRead() {
    try {
      const raw = JSON.parse(window.localStorage.getItem(READ_KEY) || '[]');
      readIds = new Set(Array.isArray(raw) ? raw.filter((x) => typeof x === 'string' && EVENT_ID.test(x)) : []);
    } catch (_) {
      readIds = new Set();      // storage disabled or malformed: unread state kept in memory only
    }
  }
  function saveRead() {
    const ids = Array.from(readIds).filter((x) => EVENT_ID.test(x)).slice(-MAX_READ);
    try { window.localStorage.setItem(READ_KEY, JSON.stringify(ids)); } catch (_) { /* in memory only */ }
  }
  function markRead(ids) {
    for (const id of ids) if (EVENT_ID.test(id)) readIds.add(id);
    saveRead();
    render();
  }

  // ------------------------------------------------------------------------------------------ grouping
  // One card per incident occurrence (incident_id is unique per occurrence: two occurrences are never merged).
  function groups() {
    const byIncident = new Map();
    for (const a of analyses.values()) {
      const key = INCIDENT_ID.test(text(a.incident_id)) ? a.incident_id : a.event_id;
      if (!byIncident.has(key)) byIncident.set(key, []);
      byIncident.get(key).push(a);
    }
    const out = [];
    for (const [key, items] of byIncident) {
      items.sort((x, y) => x.sequence - y.sequence);
      const opened = items.find((x) => x.event_type === 'incident.opened') || null;
      const resolved = items.find((x) => x.event_type === 'incident.resolved') || null;
      const latest = items[items.length - 1];
      const state = resolved && resolved.analysis_status === 'answered' ? 'resolved' : latest.analysis_status;
      out.push({ key, items, opened, resolved, latest, state, unread: items.some((x) => !readIds.has(x.event_id)) });
    }
    out.sort((a, b) => b.latest.sequence - a.latest.sequence);
    return out;
  }

  function title(g) {
    const first = g.items[0];
    const kind = INCIDENT_LABEL[first.incident_type] || 'Incident';
    const nf = first.network_function ? text(first.network_function).toUpperCase() : 'network function not specified';
    return kind + ' · ' + nf + ' (' + (CORE_LABEL[first.core] || text(first.core)) + ')';
  }

  function stepFor(a, label) {
    const done = { answered: ' completed', failed: ' failed', discarded: ' discarded' };
    const steps = [h('li', null, h('span', { class: 'step' }, label), ' ', h('time', { datetime: text(a.event_observed_at) }, when(a.event_observed_at)))];
    const analysisLabel = a.event_type === 'incident.resolved' ? 'Resolution analysis' : 'Analysis';
    if (done[a.analysis_status]) {
      steps.push(h('li', null, h('span', { class: 'step' }, analysisLabel + done[a.analysis_status]), ' ',
        h('time', { datetime: text(a.completed_at) }, when(a.completed_at)),
        a.error_category ? h('span', { class: 'muted' }, ' (' + text(a.error_category) + ')') : null));
    } else {
      steps.push(h('li', null, h('span', { class: 'step' }, analysisLabel + ': ' + STATE_LABEL[a.analysis_status].toLowerCase())));
    }
    return steps;
  }

  // ------------------------------------------------------------------------------------------ rendering
  function filtersOf() {
    return { core: $('notif-f-core').value, severity: $('notif-f-severity').value, state: $('notif-f-state').value,
      type: $('notif-f-type').value, unread: $('notif-f-unread').checked };
  }
  function matches(g, f) {
    const first = g.items[0];
    if (f.core && first.core !== f.core) return false;
    if (f.severity && !g.items.some((x) => x.severity === f.severity)) return false;
    if (f.state && g.state !== f.state) return false;
    if (f.type && !g.items.some((x) => x.event_type === f.type)) return false;
    if (f.unread && !g.unread) return false;
    return true;
  }

  function renderCard(g) {
    const first = g.items[0];
    const timeline = h('ol', { class: 'timeline' }, g.opened ? stepFor(g.opened, 'Incident opened') : null,
      g.resolved ? stepFor(g.resolved, 'Incident resolved') : null);
    const viewable = g.items.some((x) => ['answered', 'failed', 'discarded'].includes(x.analysis_status));
    const view = h('button', { type: 'button', class: 'small', 'data-action': 'view' }, 'View analysis');
    if (!viewable) view.disabled = true;
    view.addEventListener('click', () => showDetail(g));
    const askBtn = h('button', { type: 'button', class: 'small', 'data-action': 'ask' }, 'Ask about this incident');
    askBtn.addEventListener('click', () => askAbout(g));
    const read = h('button', { type: 'button', class: 'small', 'data-action': 'read' }, 'Mark as read');
    if (!g.unread) read.disabled = true;
    read.addEventListener('click', () => markRead(g.items.map((x) => x.event_id)));
    const titleId = 'notif-card-' + text(g.key);
    return h('li', { class: 'notif-card' + (g.unread ? ' unread' : ''), 'data-incident-id': text(first.incident_id), 'aria-labelledby': titleId },
      h('div', { class: 'notif-card-head' },
        h('h3', { id: titleId }, g.unread ? h('span', { class: 'sr-only' }, 'Unread: ') : null, title(g)),
        badge(STATE_LABEL[g.state] || text(g.state), STATE_CLASS[g.state] || 'muted', ),
        g.unread ? badge('Unread', 'unread-badge') : null),
      h('dl', { class: 'kv notif-meta' },
        h('dt', null, 'Core'), h('dd', null, CORE_LABEL[first.core] || text(first.core)),
        h('dt', null, 'Network function'), h('dd', null, first.network_function ? text(first.network_function).toUpperCase() : 'not specified'),
        h('dt', null, 'Severity'), h('dd', null, text(g.latest.severity)),
        h('dt', null, 'Type'), h('dd', null, TYPE_LABEL[g.latest.event_type] || text(g.latest.event_type)),
        h('dt', null, 'Time'), h('dd', null, h('time', { datetime: text(g.latest.event_observed_at) }, when(g.latest.event_observed_at))),
        h('dt', null, 'Incident ID'), h('dd', null, h('code', null, text(first.incident_id)))),
      timeline,
      h('div', { class: 'actions' }, view, askBtn, read));
  }

  function render() {
    const all = groups();
    const unread = all.filter((g) => g.unread).length;
    const badgeEl = $('notif-badge');
    badgeEl.textContent = unread > 99 ? '99+' : String(unread);
    badgeEl.hidden = unread === 0;
    $('notif-toggle').setAttribute('aria-label', 'Automatic event analyses, ' + (unread ? unread + ' unread' : 'no unread notification'));
    const f = filtersOf();
    const shown = all.filter((g) => matches(g, f));
    $('notif-list').replaceChildren(...shown.map(renderCard));
    $('notif-empty').hidden = shown.length > 0;
    $('notif-empty').textContent = all.length ? 'No notification matches the filters.' : 'No automatic analysis yet.';
    $('notif-count').textContent = shown.length + ' of ' + all.length + ' incidents shown, ' + unread + ' unread.';
    $('notif-mark-all').disabled = unread === 0;
  }

  function renderStatus(st) {
    if (!st || typeof st !== 'object') return;
    // through h(): a null child is skipped there, while replaceChildren(null) would insert the text "null"
    $('notif-sub-state').replaceChildren(h('span', null, badge(SUB_LABEL[st.state] || text(st.state), st.state === 'connected' ? 'ok'
      : (st.state === 'error' ? 'bad' : 'warn')), st.last_error_category && st.state !== 'connected'
      ? h('span', { class: 'muted' }, ' (' + text(st.last_error_category) + ')') : null));
    const ev = st.last_event;
    $('notif-sub-event').textContent = ev ? text(ev.event_id) + ' · ' + when(ev.event_observed_at) : 'None';
    $('notif-sub-seq').textContent = st.cursor === null || st.cursor === undefined ? 'None' : text(st.cursor);
    $('notif-sub-delay').textContent = typeof st.last_analysis_delay_seconds === 'number'
      ? st.last_analysis_delay_seconds.toFixed(1) + ' s from the event to its analysis' : 'Not available';
    $('notif-sub-reconnect').textContent = st.last_reconnect_at ? when(st.last_reconnect_at) : 'Never';
  }

  // ------------------------------------------------------------------------------------------ detail
  function list(items, render, empty) {
    if (!items || !items.length) return h('p', { class: 'muted' }, empty);
    return h('ul', { class: 'items' }, items.map((x) => h('li', null, render(x))));
  }

  function renderAnalysis(rec) {
    const label = rec.event_type === 'incident.resolved' ? 'Resolution analysis' : 'Opening analysis';
    const parts = [h('h4', null, label, ' ', badge(STATE_LABEL[rec.analysis_status] || text(rec.analysis_status),
      STATE_CLASS[rec.analysis_status] || 'muted'))];
    parts.push(h('dl', { class: 'kv' },
      h('dt', null, 'Event'), h('dd', null, h('code', null, text(rec.event_id)), ' · ', TYPE_LABEL[rec.event_type] || text(rec.event_type),
        ' · sequence ', text(rec.sequence)),
      h('dt', null, 'Observed'), h('dd', null, when(rec.event_observed_at)),
      h('dt', null, 'Trigger'), h('dd', null, rec.trigger_source === 'mcp_subscription' ? 'MCP subscription (automatic)' : text(rec.trigger_source)),
      h('dt', null, 'Automatic execution'), h('dd', null, rec.automatic_execution === false ? 'No: suggestions are manual only' : 'Unknown'),
      h('dt', null, 'Attempts'), h('dd', null, text(rec.attempt_count))));
    if (rec.analysis_status !== 'answered') {
      parts.push(h('p', { class: 'notice', role: 'note' }, rec.analysis_status === 'discarded'
        ? 'The event was not analysed (' + text(rec.error_category) + ').' : 'The analysis did not produce an answer (' + text(rec.error_category) + ').'));
      return h('section', { class: 'block' }, parts);
    }
    parts.push(h('p', { class: 'answer' }, text(rec.answer)));
    parts.push(h('p', null, 'Confidence: ', badge(CONFIDENCE_LABEL[rec.confidence] || text(rec.confidence), 'conf-' + text(rec.confidence))));
    parts.push(h('h5', null, 'Observed facts'), list(rec.observed_facts, (x) => text(x.statement), 'No observed fact.'));
    parts.push(h('h5', null, 'Interpretations'), list(rec.interpretation, (x) => text(x.statement), 'No interpretation.'));
    parts.push(h('h5', null, 'Suggestions (manual, from playbooks)'), list(rec.operational_guidance, (r) => [badge('manual', 'warn'), ' ',
      text(r.statement), ' ', h('span', { class: 'muted' }, '(' + text(r.playbook_id) + ' v' + text(r.playbook_version) + ')')],
    'No suggestion: no playbook item was returned.'));
    parts.push(h('h5', null, 'Evidence'), list(rec.evidence, (e) => [h('code', null, text(e.tool)), ' ', h('code', null, text(e.call_id)), ' ',
      e.ok ? badge(e.partial ? 'partial' : text(e.status || 'ok'), e.partial ? 'warn' : 'ok') : badge('error', 'bad'),
      e.observed_at ? h('span', { class: 'muted' }, ' observed ' + when(e.observed_at)) : null,
      e.unavailable_sources && e.unavailable_sources.length ? h('span', { class: 'muted' }, ' · unavailable sources: ' + e.unavailable_sources.map(text).join(', ')) : null],
    'No evidence: no tool returned data.'));
    parts.push(h('h5', null, 'Limitations'), list(rec.limitations, text, 'No limitation declared.'));
    parts.push(h('h5', null, 'Unavailable sources'), list(rec.unavailable_sources, text, 'None.'));
    parts.push(h('h5', null, 'Tools used'), list(rec.tools_used, (t) => [h('code', null, text(t.name)), ' ', text(t.outcome)], 'No tool used.'));
    const g = rec.grounding || {};
    parts.push(h('p', null, 'Grounding: ', g.ok ? badge('verified', 'ok') : badge('not verified', 'warn')));
    parts.push(h('p', { class: 'muted' }, 'Model ', text(rec.model || 'none'), ' · request ', h('code', null, text(rec.request_id)),
      ' · completed ', when(rec.completed_at)));
    return h('section', { class: 'block' }, parts);
  }

  async function showDetail(g) {
    $('notif-list-view').hidden = true;
    const detail = $('notif-detail');
    detail.hidden = false;
    $('notif-detail-title').textContent = title(g);
    $('notif-detail-body').replaceChildren(h('p', { class: 'muted' }, 'Loading the analysis…'));
    detail.focus();
    markRead(g.items.map((x) => x.event_id));
    const sections = [];
    for (const item of g.items) {
      if (!EVENT_ID.test(text(item.event_id))) continue;
      try {
        const res = await fetch(DETAIL_URL + encodeURIComponent(item.event_id), { method: 'GET', credentials: 'same-origin', mode: 'same-origin',
          cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer', headers: { Accept: 'application/json' } });
        const rec = res.ok ? await res.json() : null;
        sections.push(rec ? renderAnalysis(rec) : h('p', { class: 'notice' }, 'The analysis of ' + text(item.event_id) + ' is not available (HTTP ' + res.status + ').'));
      } catch (_) {
        sections.push(h('p', { class: 'notice' }, 'The analysis of ' + text(item.event_id) + ' could not be loaded (network error).'));
      }
    }
    $('notif-detail-body').replaceChildren(...sections);
  }

  function hideDetail() {
    $('notif-detail').hidden = true;
    $('notif-list-view').hidden = false;
  }

  // "Ask about this incident": fills the question field of the chat and focuses it. Nothing is sent.
  function askAbout(g) {
    const first = g.items[0];
    const q = $('question');
    const nf = first.network_function ? text(first.network_function).toUpperCase() : 'the network function';
    q.value = 'Explain incident ' + text(first.incident_id) + ' of ' + nf + ' in the ' + (CORE_LABEL[first.core] || text(first.core)) +
      ' core: what do the evidence and the operational guidance show?';
    closeDrawer(false);
    q.focus();
    q.setSelectionRange(q.value.length, q.value.length);
  }

  // ------------------------------------------------------------------------------------------ drawer (dialog)
  function focusables() {
    return Array.from($('notif-drawer').querySelectorAll('button, select, input, [tabindex="0"], [href]'))
      .filter((el) => !el.disabled && !el.closest('[hidden]'));
  }
  function openDrawer() {
    lastFocus = document.activeElement;
    $('notif-overlay').hidden = false;
    $('notif-drawer').hidden = false;
    $('notif-toggle').setAttribute('aria-expanded', 'true');
    document.body.classList.add('drawer-open');
    hideDetail();
    render();
    $('notif-close').focus();
  }
  function closeDrawer(restoreFocus = true) {
    if ($('notif-drawer').hidden) return;
    $('notif-drawer').hidden = true;
    $('notif-overlay').hidden = true;
    $('notif-toggle').setAttribute('aria-expanded', 'false');
    document.body.classList.remove('drawer-open');
    if (restoreFocus) (lastFocus && document.contains(lastFocus) ? lastFocus : $('notif-toggle')).focus();
  }

  // ------------------------------------------------------------------------------------------ toast
  function toast(message) {
    const t = $('notif-toast');
    t.textContent = message;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; t.textContent = ''; }, TOAST_MS);
  }

  // ------------------------------------------------------------------------------------------ stream
  function onAnalysis(ev) {
    if (/^[0-9]{1,15}$/.test(text(ev.lastEventId))) lastId = ev.lastEventId;
    let card;
    try { card = JSON.parse(ev.data); } catch (_) { return; }
    if (!card || !EVENT_ID.test(text(card.event_id))) return;
    const before = analyses.get(card.event_id);
    analyses.set(card.event_id, card);
    if (ready) {
      const g = groups().find((x) => x.items.some((i) => i.event_id === card.event_id));
      const name = g ? title(g) : text(card.event_id);
      if (!before) toast('New event: ' + (TYPE_LABEL[card.event_type] || 'event') + ' · ' + name);
      else if (before.analysis_status !== card.analysis_status && ['answered', 'failed'].includes(card.analysis_status)) {
        toast((card.analysis_status === 'answered' ? 'Analysis ready: ' : 'Analysis failed: ') + name);
      }
    }
    render();
  }

  // the stream was refused (e.g. 503: automatic analyses not configured) or closed for good: show the status the agent reports
  async function refreshStatus() {
    try {
      const res = await fetch(STATUS_URL, { method: 'GET', credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', redirect: 'error',
        referrerPolicy: 'no-referrer', headers: { Accept: 'application/json' } });
      renderStatus(res.ok ? await res.json() : { state: 'error', last_error_category: 'HTTP ' + res.status });
    } catch (_) {
      renderStatus({ state: 'error', last_error_category: 'agent not reachable' });
    }
  }

  // The browser re-connects an EventSource by itself (with Last-Event-ID) after a dropped stream, but it gives up for good when a
  // re-connection is refused or when it closes the stream itself (e.g. a network change): then a new EventSource is created
  // here, with bounded exponential backoff and jitter, resuming after the last change received (?last_event_id=).
  function scheduleReconnect() {
    if (retryTimer) return;
    const delay = Math.min(30000, 1000 * (2 ** Math.min(retries, 5))) * (0.5 + Math.random() / 2);
    retries += 1;
    $('notif-sub-state').replaceChildren(badge('Reconnecting', 'warn'), h('span', { class: 'muted' }, ' (connection to the agent)'));
    retryTimer = setTimeout(() => { retryTimer = null; connect(); }, delay);
  }

  function connect() {
    if (typeof window.EventSource !== 'function') {
      renderStatus({ state: 'error', last_error_category: 'event_stream_not_supported' });
      return;
    }
    const url = lastId !== null && /^[0-9]{1,15}$/.test(text(lastId)) ? STREAM_URL + '?last_event_id=' + lastId : STREAM_URL;
    const es = new EventSource(url);
    source = es;
    es.addEventListener('analysis', onAnalysis);
    es.addEventListener('status', (ev) => {
      retries = 0;
      try { renderStatus(JSON.parse(ev.data)); } catch (_) { /* ignored */ }
    });
    es.addEventListener('ready', (ev) => {
      try {
        const seq = JSON.parse(ev.data).change_seq;
        if (Number.isInteger(seq) && (lastId === null || seq > Number(lastId))) lastId = String(seq);
      } catch (_) { /* ignored */ }
      ready = true;
      render();
    });
    es.addEventListener('error', () => {
      if (es !== source) return;
      if (es.readyState === EventSource.CLOSED) {
        refreshStatus();
        scheduleReconnect();
      } else if (es.readyState !== EventSource.OPEN) {
        $('notif-sub-state').replaceChildren(badge('Reconnecting', 'warn'), h('span', { class: 'muted' }, ' (connection to the agent)'));
      }
    });
  }

  function init() {
    loadRead();
    const toggle = $('notif-toggle');
    toggle.addEventListener('click', () => ($('notif-drawer').hidden ? openDrawer() : closeDrawer()));
    $('notif-close').addEventListener('click', () => closeDrawer());
    $('notif-overlay').addEventListener('click', () => closeDrawer());
    $('notif-back').addEventListener('click', () => { hideDetail(); $('notif-close').focus(); });
    $('notif-mark-all').addEventListener('click', () => markRead(Array.from(analyses.keys())));
    for (const id of ['notif-f-core', 'notif-f-severity', 'notif-f-state', 'notif-f-type', 'notif-f-unread']) {
      $(id).addEventListener('change', render);
    }
    document.addEventListener('keydown', (ev) => {
      if ($('notif-drawer').hidden) return;
      if (ev.key === 'Escape') {
        ev.preventDefault();
        closeDrawer();
      } else if (ev.key === 'Tab') {        // focus stays inside the open dialog
        const items = focusables();
        if (!items.length) return;
        const first = items[0];
        const last = items[items.length - 1];
        if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
        else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
      }
    });
    render();
    connect();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
