// Traffic-steering card of the chat (docs/web-interface.md, docs/traffic-steering.md).
//
// A steering request is sent like any other question (POST /v1/query). When the answer carries a `steering` field, the
// result shows this card: scope, operation id, per-UE outcome of the initial steering, monitoring of the latency criterion,
// the automatic switch and its verified outcome, the stop. The card follows the control with GET /v1/steering/controls/<id>
// (read-only, same origin, through the agent and mcp-server) until it reaches a final state. On page load the active control
// of slice 1, if any, is recovered (GET /v1/steering/controls?active=1) and shown in the "Active traffic steering" panel:
// the control runs on the server, not in this page. Nothing here can start, stop or approve anything: only a chat request
// does that. Every value is untrusted and inserted as text only.
(() => {
  'use strict';

  const POLL_MS = 4000;
  const POLL_SLOW_MS = 10000;
  const STOP_COMMAND = 'Stop the traffic steering for slice 1';
  const FINAL = new Set(['stopped', 'stop_failed', 'failed']);
  const ATTRS = new Set(['id', 'type', 'role', 'tabindex', 'title', 'scope']);
  const $ = (id) => document.getElementById(id);
  const text = (v) => (v === undefined || v === null ? '' : String(v));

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
  const time = (epoch) => (typeof epoch === 'number' && epoch > 0 ? new Date(epoch * 1000).toISOString().slice(11, 19) + ' UTC' : '—');
  const ms = (v) => (typeof v === 'number' ? v.toFixed(2) + ' ms' : 'no value');

  const ACTION_LABEL = {
    accepted: ['Request accepted: the control was created', 'ok'],
    replayed: ['Same request already accepted: the existing control is shown', 'ok'],
    refused: ['Refused by the steering controller', 'bad'],
    rejected: ['Not sent: the request did not pass the checks', 'bad'],
    error: ['Outcome unknown or failed', 'bad'],
    not_requested: ['No operation was sent for this request', 'warn'],
  };
  const STATE_LABEL = {
    active: ['active', 'ok'], stopping: ['stopping', 'warn'], stopped: ['stopped', 'muted'], stop_failed: ['stop failed', 'bad'],
    failed: ['failed', 'bad'],
  };
  const PHASE_LABEL = {
    applying: 'Applying the steering to every UE of the slice', monitoring: 'Monitoring the latency criterion',
    switching: 'Switching every UE to the fallback DNAI', restoring: 'Restoring the default path', done: 'Finished',
  };
  const RESULT_CLASS = { succeeded: 'ok', partial: 'warn', indeterminate: 'warn', failed: 'bad', no_members: 'warn', blocked: 'warn',
    switching: 'warn', met: 'ok', not_met: 'bad', unknown: 'warn' };
  const TRIGGER_LABEL = { triggered: ['criterion met', 'bad'], not_triggered: ['criterion not met', 'ok'], unknown: ['unknown', 'warn'] };

  function section(title, ...content) {
    return h('section', { class: 'steer-block' }, h('h4', null, title), content);
  }

  function dl(rows) {
    return h('dl', { class: 'kv' }, rows.filter(Boolean).map(([k, v]) => [h('dt', null, k), h('dd', null, v)]));
  }

  function renderAction(action) {
    if (!action) return null;
    const [label, cls] = ACTION_LABEL[action.outcome] || [text(action.outcome), 'warn'];
    const err = action.error || {};
    return section('Request', h('p', null, badge(label, cls), ' ', h('code', null, text(action.tool))),
      err.code || err.message ? h('p', { class: 'muted' }, text(err.code || err.category), err.message ? ': ' + text(err.message) : '',
        err.fields && err.fields.length ? ' (' + err.fields.map(text).join(', ') + ')' : '') : null,
      action.authorization ? h('p', { class: 'muted' }, 'Authorised by this chat request (request ',
        h('code', null, text(action.authorization.request_id)), '), no approval needed; single use, expires ',
        time(action.authorization.expires_at), '.') : null);
  }

  function renderMembers(members) {
    const current = (members || []).filter((m) => m.current);
    const left = (members || []).filter((m) => !m.current);
    if (!current.length && !left.length) return h('p', { class: 'muted' }, 'No UE session of the slice is known yet.');
    const row = (m) => h('tr', null, h('td', null, text(m.ue_ref || '—')), h('td', null, h('code', null, text(m.ue_ipv4))),
      h('td', null, text(m.requested_path || '—')), h('td', null, text(m.observed_path || '—')),
      h('td', null, badge(text(m.state), m.state === 'steered' || m.state === 'released' ? 'ok'
        : (m.state === 'pending' || m.state === 'requesting' || m.state === 'requested' ? 'warn' : 'bad')),
      m.last_error ? h('span', { class: 'muted' }, ' ', text(m.last_error)) : null));
    return h('div', { class: 'table-wrap' }, h('table', null,
      h('caption', { class: 'muted' }, current.length + ' current UE session(s)' + (left.length ? ', ' + left.length + ' gone' : '')),
      h('thead', null, h('tr', null, ['UE', 'Address', 'Requested path', 'Observed path', 'State'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', null, current.map(row), left.map(row))));
  }

  function renderWindows(windows) {
    if (!windows || !windows.length) return h('p', { class: 'muted' }, 'No closed measurement window yet.');
    return h('div', { class: 'table-wrap' }, h('table', null,
      h('thead', null, h('tr', null, ['Window start', 'RTT p95', 'UEs measured', 'Valid'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', null, windows.map((w) => h('tr', null, h('td', null, time(w.window_start)), h('td', null, ms(w.rtt_p95_ms)),
        h('td', null, text(w.ues_valid) + ' of ' + text(w.ues_expected)),
        h('td', null, w.valid ? 'yes' : 'no' + (w.invalid_reason ? ' (' + text(w.invalid_reason) + ')' : '')))))));
  }

  function renderResult(title, r, path) {
    if (!r) return null;
    const notOn = r.not_on_path || [];
    return section(title, h('p', null, badge(text(r.result), RESULT_CLASS[r.result] || 'warn'), ' ', text(r.on_path), ' of ',
      text(r.members), ' UE session(s) observed on ', h('strong', null, text(path || r.path)), ' (DN taps, per flow).'),
    notOn.length ? h('ul', { class: 'items' }, notOn.map((m) => h('li', null, text(m.ue_ref || m.ue_ipv4), ': ', text(m.state),
      m.last_error ? ' — ' + text(m.last_error) : ''))) : null);
  }

  function renderControl(c) {
    const [stLabel, stCls] = STATE_LABEL[c.state] || [text(c.state), 'warn'];
    const scope = c.scope || {};
    const snssai = scope.snssai || {};
    const crit = c.criterion || {};
    const mon = c.monitoring;
    const fo = c.failover;
    const out = [
      h('p', null, badge(stLabel, stCls), ' ', text(PHASE_LABEL[c.phase] || c.phase), ' · operation ', h('code', null, text(c.control_id))),
      dl([
        ['Scope', [text(scope.alias || 'slice-1'), snssai.sst !== undefined ? ' (SST ' + text(snssai.sst) + ', SD ' + text(snssai.sd) + ', DNN '
          + text(scope.dnn) + ')' : '', ' · all UE sessions of the slice']],
        ['Application server', [text((c.server || {}).name), ' ', h('code', null, text((c.server || {}).ipv4))]],
        ['Paths', ['primary ', h('strong', null, text(c.primary_path)), ', fallback ', h('strong', null, text(c.fallback_path)),
          ' · now requested: ', h('strong', null, text(c.desired_path))]],
        ['Switch criterion', crit.threshold_ms !== undefined ? ['RTT p95 above ', text(crit.threshold_ms), ' ms in ',
          text(crit.consecutive_windows), ' consecutive valid ', text(crit.window_seconds), ' s windows (a window is valid with measures '
          + 'from at least ', Math.round((crit.min_member_coverage || 0.5) * 100) + '% of the UEs); at most ', text(c.max_failovers),
          ' automatic switch, no failback'] : '—'],
        ['Started', time(c.created_at)],
      ]),
      renderResult('Initial steering', c.initial, c.primary_path),
      section('UE sessions', renderMembers(c.members)),
    ];
    if (mon) {
      const [tLabel, tCls] = TRIGGER_LABEL[mon.trigger] || [text(mon.trigger || 'unknown'), 'warn'];
      out.push(section('Monitoring on ' + text(mon.path), h('p', null, badge(tLabel, tCls), mon.trigger_reason ? ' ' + text(mon.trigger_reason) : '',
        mon.stale ? ' · measures stale' : '', ' · evaluated ', time(mon.evaluated_at)), renderWindows(mon.windows)));
    } else if (c.phase !== 'applying' && c.state === 'active') {
      out.push(section('Monitoring', h('p', { class: 'muted' }, 'Waiting for the first evaluation.')));
    }
    if (fo) {
      const goal = fo.goal || {};
      out.push(section('Automatic switch to ' + text(fo.fallback),
        h('p', null, badge(text(fo.result), RESULT_CLASS[fo.result] || 'warn'), ' evaluated ', time(fo.at),
          fo.trigger_reason ? ' · ' + text(fo.trigger_reason) : ''),
        fo.blockers && fo.blockers.length ? h('p', { class: 'muted' }, 'Not switched: ', fo.blockers.map(text).join('; ')) : null,
        fo.windows_before && fo.windows_before.length ? [h('p', { class: 'muted' }, 'Measures before the switch:'), renderWindows(fo.windows_before)] : null,
        fo.result && fo.result !== 'switching' && fo.result !== 'blocked' ? renderResult('Switch result', fo, fo.fallback) : null,
        goal.outcome ? h('p', null, 'Latency after the switch: ', badge(text(goal.outcome), RESULT_CLASS[goal.outcome] || 'warn'),
          goal.reason ? ' ' + text(goal.reason) : '', goal.note ? ' · ' + text(goal.note) : '') : null,
        goal.windows && goal.windows.length ? renderWindows(goal.windows) : null));
    }
    if (c.stop) {
      out.push(section('Stop', h('p', null, text(c.stop.released), ' of ', text(c.stop.members),
        ' UE session(s) verified back on the default path at ', time(c.stop.finished_at), '.'),
      (c.stop.failed || []).length ? h('ul', { class: 'items' }, c.stop.failed.map((m) => h('li', null, text(m.ue_ref || m.ue_ipv4), ': ',
        text(m.state)))) : null));
    } else if (c.state === 'stopping') {
      out.push(section('Stop', h('p', null, 'Stop requested at ', time(c.stop_requested_at), ': restoring the default path.')));
    }
    if (c.error) out.push(section('Error', h('p', null, text(typeof c.error === 'object' ? JSON.stringify(c.error) : c.error))));
    if (c.recovery) out.push(section('Recovery', h('pre', null, text(typeof c.recovery === 'object' ? JSON.stringify(c.recovery, null, 2) : c.recovery))));
    if (c.events && c.events.length) {
      out.push(h('details', null, h('summary', null, 'Control events (' + c.events.length + ')'),
        h('ol', { class: 'items' }, c.events.slice(-30).map((e) => h('li', null, time(e.ts), ' ', h('code', null, text(e.kind)), ' ',
          h('span', { class: 'muted' }, text(JSON.stringify(e.detail || {})).slice(0, 300)))))));
    }
    if (!FINAL.has(c.state)) {
      const copy = h('button', { type: 'button', class: 'steer-copy' }, 'Put the stop command in the question field');
      copy.addEventListener('click', () => {
        const q = $('question');
        if (!q) return;
        q.value = STOP_COMMAND;
        q.focus();
        const status = $('status');
        if (status) status.textContent = 'Stop command copied into the question field: press Send to stop the steering.';
      });
      out.push(h('p', { class: 'help' }, 'This control runs on the server: it keeps running when you close or reload this page. To stop it, '
        + 'send "' + STOP_COMMAND + '" in the chat. Cancel request only stops waiting for an answer in this page; it never stops a steering '
        + 'operation.'), copy);
    }
    return out;
  }

  // ---------------------------------------------------------------------------------------- live card
  const live = new Map();     // control_id -> {nodes:Set, timer, last, failures}

  async function fetchControl(id) {
    const res = await fetch('/v1/steering/controls/' + encodeURIComponent(id), {
      headers: { Accept: 'application/json' }, credentials: 'same-origin', cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer',
      mode: 'same-origin' });
    let body = null;
    try { body = JSON.parse(await res.text()); } catch (_) { body = null; }
    if (!res.ok || !body || !body.data) throw new Error(text(((body || {}).error || {}).code || 'HTTP ' + res.status));
    return body;
  }

  // A card is built (and painted) before the page inserts it: only a card that was shown and then left the page (another
  // answer, a new history entry) is dropped.
  function prune(entry) {
    for (const node of [...entry.nodes]) {
      if (node.isConnected) node.__shown = true;
      else if (node.__shown) entry.nodes.delete(node);
    }
  }

  function paint(entry) {
    prune(entry);
    for (const node of entry.nodes) {
      const body = node.querySelector('.steer-control');
      const upd = node.querySelector('.steer-updated');
      if (entry.last) body.replaceChildren(...renderControl(entry.last));
      upd.textContent = entry.error ? 'Update failed (' + entry.error + '): retrying.'
        : 'Updated ' + new Date().toISOString().slice(11, 19) + ' UTC' + (FINAL.has((entry.last || {}).state) ? ' · final state' : ' · live');
    }
  }

  function announceChange(prev, cur) {
    if (!prev || (prev.state === cur.state && prev.phase === cur.phase && (prev.failover || {}).result === (cur.failover || {}).result)) return;
    const status = $('steer-live');
    if (status) {
      status.textContent = 'Traffic steering ' + text(cur.control_id) + ': ' + text(PHASE_LABEL[cur.phase] || cur.phase) + ' (' + text(cur.state) + ')'
        + ((cur.failover || {}).result ? ', switch ' + text(cur.failover.result) : '') + '.';
    }
  }

  function follow(id, node, initial) {
    let entry = live.get(id);
    if (!entry) {
      entry = { nodes: new Set(), timer: null, last: initial || null, error: null };
      live.set(id, entry);
    }
    entry.nodes.add(node);
    paint(entry);
    const tick = async () => {
      entry.timer = null;
      prune(entry);
      if (!entry.nodes.size) { live.delete(id); return; }
      try {
        const body = await fetchControl(id);
        announceChange(entry.last, body.data);
        entry.last = body.data;
        entry.error = null;
      } catch (err) {
        entry.error = err.message;
      }
      paint(entry);
      if (!FINAL.has((entry.last || {}).state)) {
        entry.timer = setTimeout(tick, document.hidden ? POLL_SLOW_MS : POLL_MS);
      }
    };
    // first read at once when the view has no events yet (an answer or a list carries none), then every POLL_MS until final
    if (!entry.timer) entry.timer = setTimeout(tick, initial && initial.events ? POLL_MS : 0);
  }

  function card(control, action, intro) {
    const node = h('div', { class: 'steer-card', role: 'group', 'aria-label': 'Traffic steering of slice 1' },
      intro ? h('p', { class: 'help' }, intro) : null,
      renderAction(action),
      h('div', { class: 'steer-control' }),
      h('p', { class: 'muted steer-updated' }));
    if (control && control.control_id) follow(control.control_id, node, control);
    else node.querySelector('.steer-control').replaceChildren(h('p', { class: 'muted' }, 'No steering control for this request.'));
    return node;
  }

  // The `steering` field of a chat answer -> the card shown in the result.
  function fromAnswer(steering) {
    if (!steering) return null;
    return card(steering.control, steering.action, steering.note);
  }

  // ---------------------------------------------------------------------------------------- recovery after reload
  async function recover() {
    const panel = $('steering');
    if (!panel) return;
    let body = null;
    try {
      const res = await fetch('/v1/steering/controls?active=1', { headers: { Accept: 'application/json' }, credentials: 'same-origin',
        cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer', mode: 'same-origin' });
      if (res.status === 404) { panel.hidden = true; return; }       // steering not enabled
      body = JSON.parse(await res.text());
      if (!res.ok) throw new Error(text(((body || {}).error || {}).code || res.status));
    } catch (err) {
      panel.hidden = false;
      $('steer-body').replaceChildren(h('p', { class: 'muted' }, 'The state of the traffic steering cannot be read right now (', text(err.message), ').'));
      return;
    }
    const controls = ((body || {}).data || {}).controls || [];
    if (!controls.length) {
      panel.hidden = true;
      $('steer-body').replaceChildren();
      return;
    }
    panel.hidden = false;
    const shown = new Set([...$('steer-body').querySelectorAll('[data-control]')].map((n) => n.getAttribute('data-control')));
    for (const c of controls) {
      if (shown.has(c.control_id)) continue;
      const node = card(c, null, null);
      node.setAttribute('data-control', c.control_id);
      $('steer-body').append(node);
    }
  }

  window.SteeringCard = { fromAnswer, recover, STOP_COMMAND };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', recover);
  else recover();
})();
