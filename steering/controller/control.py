"""The persistent control of a chat steering request (steering/README.md, "Persistent control").

One control per scope and application, started by an authorised chat request (grant.py) and kept by this controller,
independently of the chat request, of the browser and of the model:

  applying     census of the scope; one NEF Traffic Influence subscription per UE session towards the PRIMARY DNAI;
               every member verified on the DN taps (its own flow on the target branch); initial result
  monitoring   census every control.census_interval_s (dynamic membership: a new or re-established session of the scope is
               steered onto the current path, a session that disappears is removed and its subscription deleted, an address
               reused by another UE is never inherited); slice-level RTT criterion on the CURRENT path (analytics-service)
  switching    the criterion holds (trigger) and the fallback path is available: every member is moved to the FALLBACK DNAI
               and verified; at most control.max_failovers switches, no automatic failback; monitoring then continues for
               reporting only
  restoring    stop requested from the chat: every managed subscription deleted, every member verified back on the default
               path; the control ends stopped (or stop_failed with the recovery procedure)

The UE RTT probes send only while a control needs measures: the worker leases them before the initial steering, a keeper
thread renews the lease while a control is active or stopping (independently of the worker, whose single steps -- a switch
verifying every member -- can outlast the lease) and the lease is released when the control ends (a crashed controller's
lease expires on its own).

Stages are recorded separately per member: request accepted (NEF 2xx: acceptance only), path observed (DN taps), and per
control: measures available, goal. A NEF outcome that is unknown (timeout) is reconciled through the afTransId or by reading
the subscription back, never repeated blindly; what cannot be evaluated is 'unknown', never success.
"""
import concurrent.futures
import threading
import time
import uuid

import catalog as catalog_mod
from clients import AnalyticsUnavailable, NefError, NefUnknown
from store import TERMINAL_CONTROL_STATES

# the fallback's N6 link must have answered this recently when the switch is decided (the lab-dn probe runs every 2 s)
FALLBACK_FRESH_S = 4.0
ACTIVE_MEMBER_STATES = ('pending', 'requesting', 'requested', 'steered', 'not_observed', 'rejected', 'unknown')


class Refused(Exception):
    """A request refused before any network change (code + English message + details)."""

    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details


def mask_supi(supi):
    return supi[:10] + '*' * max(0, len(supi) - 14) + supi[-4:] if supi and len(supi) > 14 else '***'


def recovery_procedure(cat):
    """Manual recovery when the network keeps a routing the controller no longer manages (steering/README.md)."""
    nef = cat['topology']['nef']['name']
    return {'instructions': [
        'List the NEF subscriptions of the AF: GET http://%s.%s.svc:8000/3gpp-traffic-influence/v1/%s/subscriptions'
        % (nef, cat['topology']['namespace'], cat['af_id']),
        'Delete the subscriptions of the affected UE addresses (DELETE .../subscriptions/<id>); if the NEF no longer knows them '
        '(NEF restart), delete the application sessions on the PCF: POST /npcf-policyauthorization/v1/app-sessions/<id>/delete '
        '(GET /npcf-policyauthorization/v1/app-sessions/<supi>-<n> shows ueIpv4 and the route)',
        'Verify every UE address back on the default path on the DN taps: GET /v1/steering/path (analytics-service)']}


class Engine:
    def __init__(self, cfg, cat, store, nef, analytics, clock=time.time, sleep=time.sleep, start_threads=True, log=None, probes=None):
        self.cfg, self.cat, self.store, self.nef, self.analytics, self.probes = cfg, cat, store, nef, analytics, probes
        self.probe_lock = threading.Lock()
        self.probes_renewed_at = None
        self.clock, self.sleep, self.start_threads = clock, sleep, start_threads
        self.log = log or (lambda *a, **k: None)
        self.ctl = cat['control']
        self.lock = threading.Lock()
        self.workers = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=int(self.ctl['max_parallel_nef_requests']))
        if start_threads and probes is not None:
            threading.Thread(target=self._probe_keeper, daemon=True, name='probe-keeper').start()

    # ---- public: start / stop ------------------------------------------------------------------------------------
    def start(self, params, grant, actor):
        """params: catalog-checked {scope, server, primary, fallback, threshold_ms}; grant: the verified grant payload.
        Returns (control, replayed)."""
        with self.lock:
            existing = self.store.control_by_grant(grant['gid'])
            if existing is not None:
                return existing, True
            active = self.store.active_control(params['scope'])
            if active is not None:
                same = (active['server'], active['primary_path'], active['fallback_path'], float(active['threshold_ms'])) == \
                    (params['server'], params['primary'], params['fallback'], float(params['threshold_ms']))
                if same and active['state'] == 'active':
                    self.store.audit(actor, 'start_deduplicated', control_id=active['control_id'], grant_id=grant['gid'])
                    self.store.event(active['control_id'], 'request_deduplicated', request_id=grant.get('rid'))
                    return active, True
                raise Refused('conflict', 'A steering control with different parameters is already active on this scope: stop it first.',
                              {'control_id': active['control_id'], 'state': active['state']})
            if not self.cfg.actions_enabled:
                raise Refused('actions_disabled', 'Traffic steering actions are disabled by the administrator (STEERING_ACTIONS_ENABLED=0).')
            topo = self._topology()
            blocked = self._path_blockers(topo, params['primary'])
            if blocked:
                raise Refused('path_unavailable', 'The %s path is not available now.' % params['primary'], {'reasons': blocked})
            try:
                census = self._sessions()
            except AnalyticsUnavailable as exc:
                raise Refused('evidence_unavailable', 'The sessions of the scope cannot be read now (%s).' % exc) from None
            if not self.store.consume_grant(grant['gid'], 'start', grant.get('rid')):
                raise Refused('grant_used', 'This authorisation was already used: send the request again from the chat.')
            control_id = 'ctl_' + uuid.uuid4().hex[:16]
            c = {'control_id': control_id, 'grant_id': grant['gid'], 'request_id': grant.get('rid'), 'core': catalog_mod.CORE,
                 'scope': params['scope'], 'server': params['server'], 'primary': params['primary'], 'fallback': params['fallback'],
                 'threshold_ms': float(params['threshold_ms']), 'state': 'active', 'phase': 'applying', 'desired_path': params['primary'],
                 'body': {'authorization': {'kind': 'chat_request', 'grant_id': grant['gid'], 'request_id': grant.get('rid'),
                                            'question_sha256': grant.get('question_sha256'), 'issued_at': grant.get('iat')},
                          'criterion': self._criterion(params['threshold_ms']), 'failovers_used': 0,
                          'scope_resolution': catalog_mod.scope(self.cat, params['scope']),
                          'sessions_at_start': len([s for s in census['sessions'] if s.get('compatible')])}}
            self.store.insert_control(c)
            self.store.bind_grant(grant['gid'], control_id)
            self.store.audit(actor, 'control_started', control_id=control_id, grant_id=grant['gid'], params=params)
            self.store.event(control_id, 'requested', primary=params['primary'], fallback=params['fallback'],
                             threshold_ms=float(params['threshold_ms']), sessions_in_scope=c['body']['sessions_at_start'])
        self._spawn(control_id)
        return self.store.control(control_id), False

    def stop(self, control_id, grant, actor):
        with self.lock:
            c = self.store.control(control_id)
            if c is None:
                raise Refused('not_found', 'Unknown steering control.')
            if c['state'] in TERMINAL_CONTROL_STATES:
                raise Refused('not_active', 'The steering control is already %s.' % c['state'])
            if c['state'] == 'stopping':
                return c, True
            if not self.store.consume_grant(grant['gid'], 'stop', grant.get('rid')):
                raise Refused('grant_used', 'This authorisation was already used: send the request again from the chat.')
            self.store.bind_grant(grant['gid'], control_id)
            c = self.store.update_control(control_id, state='stopping', stop_requested_at=self.clock())
            self.store.audit(actor, 'stop_requested', control_id=control_id, grant_id=grant['gid'])
            self.store.event(control_id, 'stop_requested', request_id=grant.get('rid'))
        self._spawn(control_id)
        return c, False

    # ---- worker ---------------------------------------------------------------------------------------------------
    def _spawn(self, control_id):
        with self.lock:
            t = self.workers.get(control_id)
            if t is not None and t.is_alive():
                return
            if not self.start_threads:
                return
            t = threading.Thread(target=self.run, args=(control_id,), daemon=True, name=control_id)
            self.workers[control_id] = t
        t.start()

    def run(self, control_id):
        try:
            self._run(control_id)
        except Exception as exc:  # noqa: BLE001 -- an unexpected error never leaves a control looking healthy
            self.store.event(control_id, 'error', error=type(exc).__name__)
            self.store.update_control(control_id, state='failed', phase='done',
                                      body={'error': 'internal error: %s' % type(exc).__name__, 'recovery': recovery_procedure(self.cat)})
            self.log('control_failed', control_id=control_id, error=type(exc).__name__)

    def _run(self, control_id):
        c = self.store.control(control_id)
        if c['state'] == 'active':
            self._lease_probes(c)
        if c['state'] == 'active' and c['phase'] == 'applying':
            self._apply_initial(c)
        last_census = self.clock()
        while True:
            c = self.store.control(control_id)
            if c['state'] == 'stopping':
                return self._restore(c)
            if c['state'] != 'active':
                return self._release_probes(c)
            self._lease_probes(c)
            if self.clock() - last_census >= float(self.ctl['census_interval_s']):
                self.census(c)
                last_census = self.clock()
                c = self.store.control(control_id)
            if c['phase'] == 'monitoring':
                self.evaluate(c)
            self.sleep(self.cfg.worker_poll_s)

    def step(self, control_id):
        """One iteration of the worker (tests and start_threads=False)."""
        c = self.store.control(control_id)
        if c['state'] == 'stopping':
            return self._restore(c)
        if c['state'] != 'active':
            return None
        self._lease_probes(c)
        if c['phase'] == 'applying':
            return self._apply_initial(c)
        self.census(c)
        c = self.store.control(control_id)
        if c['phase'] == 'monitoring':
            self.evaluate(c)
        return None

    # ---- RTT probes ----------------------------------------------------------------------------------------------
    def _lease_probes(self, c):
        """Renew the demand lease of the catalog's RTT probes when due (every cfg.probe_renew_s, lease cfg.probe_lease_s)."""
        with self.probe_lock:
            if self.probes_renewed_at is not None and self.clock() - self.probes_renewed_at < self.cfg.probe_renew_s:
                return
            self.probes_renewed_at = self.clock()
        self._probes(c, self.cfg.probe_lease_s)

    def _release_probes(self, c):
        with self.probe_lock:
            self.probes_renewed_at = None
        self._probes(c, 0)

    def keep_probes(self):
        """One pass of the keeper: lease while a control is active or stopping, release once none is (also after a renewal
        that raced with the end of a stop)."""
        live = self.store.controls(active_only=True, limit=10)
        if live:
            self._lease_probes(live[0])
        elif self.probes_renewed_at is not None:
            self._release_probes((self.store.controls(limit=1) or [None])[0])

    def _probe_keeper(self):
        while True:
            try:
                self.keep_probes()
            except Exception as exc:  # noqa: BLE001 -- the keeper never dies: a missed renewal only shortens the measures
                self.log('probe_keeper_error', error=type(exc).__name__)
            self.sleep(self.cfg.worker_poll_s)

    def _probes(self, c, ttl_s):
        """Lease (ttl_s > 0) or release (0) every probe of the catalog's UE simulators. A probe that does not confirm is
        reported in the control, never fatal: its UE has no samples, so its windows are not valid (no trigger)."""
        if self.probes is None:
            return
        sims = [u for u in self.cat.get('ue_simulators') or [] if u.get('probe')]
        confirmed = self._parallel(lambda u: (u['ue_ref'], self.probes.lease(u['probe'], ttl_s)), [(u,) for u in sims])
        state = {'sending': bool(ttl_s), 'not_confirmed': sorted(ref for ref, ok in confirmed if not ok)}
        if c is None:
            return
        cur = self.store.control(c['control_id'])
        if (cur['body'].get('probes') or {}).get('sending') != state['sending'] or \
                (cur['body'].get('probes') or {}).get('not_confirmed') != state['not_confirmed']:
            self.store.update_control(c['control_id'], body={'probes': dict(state, since=self.clock())})
            self.store.event(c['control_id'], 'probes', **state)
            self.log('probes', control_id=c['control_id'], **state)

    # ---- evidence ------------------------------------------------------------------------------------------------
    def _criterion(self, threshold_ms):
        r = self.ctl['rtt']
        return {'metric': 'rtt_p95', 'definition': 'ICMP echo round-trip time UE -> application server through the PDU session, '
                'p95 pooled over the valid per-UE windows of the scope', 'unit': 'ms', 'threshold_ms': float(threshold_ms),
                'window_seconds': r['window_s'], 'consecutive_windows': r['trigger_windows'],
                'min_member_coverage': r['min_member_coverage'],
                'note': 'round-trip time, not one-way latency; missing or stale measures never trigger'}

    def _sessions(self):
        body = self.analytics.get('/v1/steering/sessions', scope='slice-1', identities='1')
        return body['data']

    def _topology(self):
        try:
            return self.analytics.get('/v1/steering/topology')['data']
        except AnalyticsUnavailable as exc:
            return {'unavailable': str(exc), 'paths': []}

    def _path_blockers(self, topo, path, fresh_s=None):
        """Reasons why `path` cannot be used now. With `fresh_s` (the switch decision) the N6 link must also have answered within
        the last `fresh_s` seconds: "reachable" tolerates 10 s without replies, and a fallback that died a few seconds before the
        criterion held would otherwise still look usable (live finding of run 20261027T174933Z)."""
        if topo.get('unavailable'):
            return ['topology unreadable: %s' % topo['unavailable']]
        entry = next((p for p in topo.get('paths') or [] if p.get('path') == path), None)
        if entry is None:
            return ['path not in the live topology']
        reasons = []
        if not entry.get('node_in_live_smf_topology'):
            reasons.append('UPF %s not in the live SMF topology' % entry.get('upf_node'))
        if not entry.get('linked_from_iupf'):
            reasons.append('UPF %s not linked from the I-UPF' % entry.get('upf_node'))
        if entry.get('n6_link') != 'reachable':
            reasons.append('N6 link %s' % entry.get('n6_link'))
        if not entry.get('dn_tap_running'):
            reasons.append('DN tap not running')
        if fresh_s is not None and entry.get('n6_link') == 'reachable':
            last = entry.get('n6_link_last_reply_at')
            if not isinstance(last, (int, float)) or self.clock() - float(last) > fresh_s:
                reasons.append('N6 link: no reply in the last %g s' % fresh_s)
        return reasons

    def _observe(self, c, ue_ipv4):
        try:
            data = self.analytics.get('/v1/steering/path', ue_ip=ue_ipv4, server=self.cat['applications'][c['server']]['server_ipv4'],
                                      window='10s')['data']
            return data.get('current_uplink_branch')
        except AnalyticsUnavailable:
            return 'unknown'

    def _wait_path(self, c, ue_ipv4, want):
        end = self.clock() + self.cfg.convergence_timeout_s
        streak_start, streak, last = None, 0, None
        while self.clock() < end:
            last = self._observe(c, ue_ipv4)
            if last == want:
                streak_start = streak_start or self.clock()
                streak += 1
                if streak >= self.cfg.convergence_stable_s:
                    return streak_start, last
            else:
                streak_start, streak = None, 0
            self.sleep(self.cfg.worker_poll_s)
        return None, last

    # ---- member mutations ----------------------------------------------------------------------------------------
    def _body(self, c, m, path, tag):
        key = '%s-%s-%s' % (m['member_id'], path, tag)
        return key, catalog_mod.ti_subscription(self.cat, c['scope'], m['gpsi'], m['ue_ipv4'], path, c['server'], key, self.cfg.callback_url)

    def _nef_has_no_subscription(self):
        try:
            return not self.nef.list()
        except (NefError, NefUnknown):
            return True

    def _listed(self, m):
        """True when the NEF lists the member's subscription (by id or by afTransId), False when it certainly does not,
        None when the list cannot be read."""
        try:
            subs = self.nef.list()
        except (NefError, NefUnknown):
            return None
        return any(self.nef.sub_id(s.get('self')) == m['sub_id'] or (m['af_trans_id'] and s.get('afTransId') == m['af_trans_id'])
                   for s in subs)

    def _reconcile_create(self, key):
        try:
            for s in self.nef.list():
                if s.get('afTransId') == key:
                    return self.nef.sub_id(s.get('self'))
        except (NefError, NefUnknown):
            return 'unreadable'
        return None

    def apply_member(self, c, m, path):
        """Request `path` for one member (create or replace its subscription) and verify it on the DN taps."""
        attempts = m['attempts'] + 1
        key, body = self._body(c, m, path, attempts)
        m = self.store.update_member(m['member_id'], state='requesting', requested_path=path, attempts=attempts, af_trans_id=key)
        t_req = self.clock()
        op = 'replace' if m['sub_id'] else 'create'
        stage = {'operation': op, 'path': path, 'requested_at': t_req, 'af_trans_id': key}
        sub_id = m['sub_id']
        try:
            if sub_id:
                status, _, _ = self.nef.replace(sub_id, body)
            else:
                status, resp, loc = self.nef.create(body)
                sub_id = self.nef.sub_id((resp or {}).get('self') or loc)
            stage.update(request_accepted={'outcome': 'accepted', 'http_status': status, 'elapsed_ms': round((self.clock() - t_req) * 1000, 1)})
        except NefError as exc:
            if op == 'replace' and exc.status == 404:
                # the NEF no longer holds the subscription (e.g. NEF restart): nothing to replace, create it again
                self.store.update_member(m['member_id'], sub_id=None)
                m = dict(m, sub_id=None, attempts=attempts - 1)
                return self.apply_member(c, m, path)
            stage.update(request_accepted={'outcome': 'rejected', 'http_status': exc.status, 'problem': exc.body})
            return self.store.update_member(m['member_id'], state='rejected', body={'last': stage, 'last_error': 'NEF HTTP %s' % exc.status})
        except NefUnknown as exc:
            if op == 'create':
                found = self._reconcile_create(key)
                if found == 'unreadable' or found is None:
                    outcome = 'unknown' if found == 'unreadable' else 'rejected'
                    stage.update(request_accepted={'outcome': outcome, 'reason': 'timeout (%s); NEF list %s' % (
                        exc, 'unreadable' if found == 'unreadable' else 'has no subscription with this afTransId')})
                    return self.store.update_member(m['member_id'], state='unknown' if outcome == 'unknown' else 'rejected',
                                                    body={'last': stage, 'last_error': 'NEF outcome %s' % outcome})
                sub_id = found
                stage.update(request_accepted={'outcome': 'accepted', 'reconciled': 'found by afTransId after a timeout'})
            else:
                try:
                    held = self.nef.get(sub_id) or {}
                    held_dnai = ((held.get('trafficRoutes') or [{}])[0]).get('dnai')
                except (NefError, NefUnknown):
                    held_dnai = 'unreadable'
                if held_dnai != self.cat['paths'][path]['dnai']:
                    stage.update(request_accepted={'outcome': 'unknown', 'reason': 'timeout; NEF holds %s' % held_dnai})
                    return self.store.update_member(m['member_id'], state='unknown', body={'last': stage, 'last_error': 'NEF outcome unknown'})
                stage.update(request_accepted={'outcome': 'accepted', 'reconciled': 'replace confirmed by reading the subscription'})
        m = self.store.update_member(m['member_id'], state='requested', sub_id=sub_id, body={'last': stage})
        t_obs, last = self._wait_path(c, m['ue_ipv4'], path)
        if t_obs is None:
            stage['path_observed'] = {'outcome': 'not_observed', 'last_observed': last, 'timeout_s': self.cfg.convergence_timeout_s}
            return self.store.update_member(m['member_id'], state='not_observed', observed_path=last,
                                            body={'last': stage, 'last_error': 'path %s not observed (last: %s)' % (path, last)})
        stage['path_observed'] = {'outcome': 'observed', 'branch': path, 'seconds_after_request': round(t_obs - t_req, 2)}
        return self.store.update_member(m['member_id'], state='steered', observed_path=path,
                                        body={'last': stage, 'last_error': None, 'steered_at': t_obs})

    def _verify_members(self, c):
        """Steered members are observed again on the DN taps at every census. A flow seen on another branch at two consecutive
        censuses is a drift (a policy lost in the core, a session re-established with the same address): the member is
        requested again, once (attempts are reset only when it had been stable for 5 minutes, so a persistent drift ends
        not_observed instead of looping). No traffic, or no answer from analytics, is never a drift."""
        for m in self.store.members(c['control_id'], current_only=True):
            if m['state'] != 'steered':
                continue
            seen = self._observe(c, m['ue_ipv4'])
            # 'none': analytics-service saw no uplink packet of the flow (no traffic, e.g. the RTT probes not leased)
            drift = seen not in (None, 'none', 'unknown', c['desired_path'])
            n = int(m['body'].get('drift_checks', 0)) + 1 if drift else 0
            if n != int(m['body'].get('drift_checks', 0)):
                m = self.store.update_member(m['member_id'], body={'drift_checks': n})
            if n < 2:
                continue
            stable = self.clock() - float(m['body'].get('steered_at') or 0) >= 300
            self.store.update_member(m['member_id'], state='not_observed', observed_path=seen, attempts=0 if stable else m['attempts'],
                                     body={'drift_checks': 0, 'last_error': 'path drift: flow observed on %s, requested %s' % (seen, c['desired_path'])})
            self.store.event(c['control_id'], 'member_path_drift', member=m['member_id'], ue_ref=m['ue_ref'], ue_ipv4=m['ue_ipv4'],
                             observed=seen, desired=c['desired_path'])

    def reconcile_member(self, c, m):
        """A member whose NEF outcome is unknown (a create that timed out while the NEF list was unreadable): its subscription is
        looked up by afTransId, never requested again blindly. Found -> verified on the DN taps like a fresh request; certainly
        absent (the NEF list is readable and has no such afTransId) -> pending, so the census requests it again; NEF still
        unreadable -> stays unknown."""
        found = self._reconcile_create(m['af_trans_id']) if m['af_trans_id'] else None
        if found == 'unreadable':
            return m
        if found is None:
            self.store.event(c['control_id'], 'member_reconciled', member=m['member_id'], ue_ref=m['ue_ref'], outcome='absent_in_nef')
            return self.store.update_member(m['member_id'], state='pending', body={'last_error': 'reconciled: the NEF has no '
                                                                                               'subscription for the unknown request'})
        m = self.store.update_member(m['member_id'], state='requested', sub_id=found)
        self.store.event(c['control_id'], 'member_reconciled', member=m['member_id'], ue_ref=m['ue_ref'], outcome='found_in_nef')
        t_obs, last = self._wait_path(c, m['ue_ipv4'], m['requested_path'])
        if t_obs is None:
            return self.store.update_member(m['member_id'], state='not_observed', observed_path=last,
                                            body={'last_error': 'path %s not observed after reconciliation (last: %s)' % (m['requested_path'], last)})
        return self.store.update_member(m['member_id'], state='steered', observed_path=m['requested_path'],
                                        body={'last_error': None, 'steered_at': t_obs})

    def release_member(self, c, m, reason):
        """Delete the member's subscription (default path) and verify the default path when the session still exists."""
        default = catalog_mod.default_path(self.cat)
        detail = {'reason': reason, 'requested_at': self.clock()}
        if not m['sub_id'] and m['state'] == 'unknown' and m['af_trans_id']:
            # an unknown create may exist in the NEF: find it by afTransId before deciding there is nothing to delete
            found = self._reconcile_create(m['af_trans_id'])
            if found == 'unreadable':
                detail['nef'] = 'unknown: the NEF list is unreadable, the request of unknown outcome cannot be checked'
                return self.store.update_member(m['member_id'], state='release_failed', body={'release': detail})
            if found:
                m = self.store.update_member(m['member_id'], sub_id=found)
                detail['reconciled'] = 'subscription found by afTransId'
        if m['sub_id']:
            try:
                self.nef.delete(m['sub_id'])
                detail['nef'] = 'deleted'
            except NefError as exc:
                detail['nef'] = 'HTTP %s' % exc.status
                if exc.status != 404:
                    return self.store.update_member(m['member_id'], state='release_failed', body={'release': detail})
                # a 404 may also be the PCF's answer relayed by the NEF (its app session is gone): gone only if not listed
                if self._listed(m) is not False:
                    detail['nef'] = 'HTTP 404 but the NEF still lists the subscription (or cannot be read): not released'
                    return self.store.update_member(m['member_id'], state='release_failed', body={'release': detail})
                detail['nef'] = 'not found (404): the NEF no longer knows the subscription'
            except NefUnknown as exc:
                detail['nef'] = 'unknown (%s): not repeated' % exc
                return self.store.update_member(m['member_id'], state='release_failed', body={'release': detail})
        if reason in ('session_left', 'session_reestablished'):
            return self.store.update_member(m['member_id'], state='left', left_at=self.clock(), sub_id=None, body={'release': detail})
        t_obs, last = self._wait_path(c, m['ue_ipv4'], default)
        detail['path_observed'] = {'outcome': 'observed' if t_obs else 'not_observed', 'last_observed': last}
        if t_obs is None:
            return self.store.update_member(m['member_id'], state='release_failed', observed_path=last, body={'release': detail})
        return self.store.update_member(m['member_id'], state='released', observed_path=default, sub_id=None, left_at=self.clock(),
                                        body={'release': detail})

    def _parallel(self, fn, items):
        futures = [self.pool.submit(fn, *it) for it in items]
        return [f.result() for f in futures]

    # ---- census -------------------------------------------------------------------------------------------------
    def census(self, c, initial=False):
        """Align the members with the sessions of the scope. Returns the census summary (or None if unreadable)."""
        try:
            data = self._sessions()
        except AnalyticsUnavailable as exc:
            if not c['body'].get('census_unavailable_since'):
                self.store.update_control(c['control_id'], body={'census_unavailable_since': self.clock()})
                self.store.event(c['control_id'], 'census_unavailable', reason=str(exc))
            return None
        if c['body'].get('census_unavailable_since'):
            self.store.update_control(c['control_id'], body={'census_unavailable_since': None})
        sessions = {(s['supi'], int(s['pdu_session_id'])): s for s in data.get('sessions') or [] if s.get('supi')}
        current = self.store.members(c['control_id'], current_only=True)
        by_key = {(m['supi'], m['pdu_session_id']): m for m in current}
        left, changed = [], []
        for key, m in by_key.items():
            s = sessions.get(key)
            if m['state'] == 'release_failed' and (m['body'].get('release') or {}).get('reason') in ('session_left', 'session_reestablished'):
                continue    # already tried and recorded; the stop tries again
            if s is None:
                left.append((c, m, 'session_left'))
            elif s.get('ue_ipv4') and s['ue_ipv4'] != m['ue_ipv4']:
                changed.append((c, m, 'session_reestablished'))
        for args in left + changed:
            self.release_member(*args)
            self.store.event(c['control_id'], args[2], member=args[1]['member_id'], ue_ref=args[1]['ue_ref'], ue_ipv4=args[1]['ue_ipv4'])
        known = {(m['supi'], m['pdu_session_id'], m['ue_ipv4']) for m in self.store.members(c['control_id'], current_only=True)}
        joined = []
        for key, s in sessions.items():
            if not s.get('compatible') or (key[0], key[1], s['ue_ipv4']) in known:
                continue
            if not s.get('gpsi'):
                self.store.event(c['control_id'], 'member_skipped', ue_ref=s.get('ue_ref'), reason='GPSI unknown')
                continue
            m = self.store.insert_member({'control_id': c['control_id'], 'supi': s['supi'], 'gpsi': s['gpsi'], 'ue_ref': s.get('ue_ref'),
                                          'pdu_session_id': int(s['pdu_session_id']), 'ue_ipv4': s['ue_ipv4'], 'state': 'pending'})
            joined.append(m)
            if not initial:
                self.store.event(c['control_id'], 'member_joined', member=m['member_id'], ue_ref=m['ue_ref'], ue_ipv4=m['ue_ipv4'])
        self._verify_members(c)
        # members of unknown outcome are reconciled with the NEF first (never a blind repeat)
        for m in [m for m in self.store.members(c['control_id'], current_only=True) if m['state'] == 'unknown']:
            self.reconcile_member(c, m)
        # new members and members whose outcome is not the desired path (bounded attempts) get the desired path
        todo = [m for m in self.store.members(c['control_id'], current_only=True)
                if m['state'] == 'pending' or (m['state'] in ('not_observed', 'rejected') and m['requested_path'] == c['desired_path']
                                               and m['attempts'] < int(self.ctl['max_member_attempts']))
                or (m['state'] == 'steered' and m['observed_path'] != c['desired_path'])]
        items = [(c, m, c['desired_path']) for m in todo]
        if len(items) > 1 and self._nef_has_no_subscription():
            # first request of the AF to a NEF that does not know it yet (e.g. just restarted): sent alone, then the others in
            # parallel -- a v4.2.3 NEF without nef-af-create-race.patch loses concurrent first subscriptions of an AF
            results = [self.apply_member(*items[0])] + self._parallel(self.apply_member, items[1:])
        else:
            results = self._parallel(self.apply_member, items)
        for m in results:
            if not initial:
                self.store.event(c['control_id'], 'member_%s' % ('steered' if m['state'] == 'steered' else 'not_steered'),
                                 member=m['member_id'], ue_ref=m['ue_ref'], ue_ipv4=m['ue_ipv4'], path=c['desired_path'], state=m['state'])
        return {'sessions': len(sessions), 'joined': len(joined), 'left': len(left) + len(changed), 'applied': len(results),
                'unavailable_sources': data.get('unavailable_sources')}

    # ---- phases --------------------------------------------------------------------------------------------------
    def _summary(self, c, path):
        ms = self.store.members(c['control_id'], current_only=True)
        steered = [m for m in ms if m['state'] == 'steered' and m['observed_path'] == path]
        unknown = [m for m in ms if m['state'] == 'unknown']
        if not ms:
            result = 'no_members'
        elif len(steered) == len(ms):
            result = 'succeeded'
        elif steered:
            result = 'partial'
        elif unknown:
            result = 'indeterminate'
        else:
            result = 'failed'
        return result, {'members': len(ms), 'on_path': len(steered), 'unknown': len(unknown),
                        'not_on_path': [{'ue_ref': m['ue_ref'], 'ue_ipv4': m['ue_ipv4'], 'state': m['state'],
                                         'last_error': m['body'].get('last_error')} for m in ms if m not in steered]}

    def _apply_initial(self, c):
        t0 = self.clock()
        self.store.event(c['control_id'], 'applying', path=c['primary_path'])
        self.census(c, initial=True)
        result, detail = self._summary(c, c['primary_path'])
        steered_at = max([m['body'].get('steered_at') or 0 for m in self.store.members(c['control_id'], current_only=True)] or [0])
        self.store.update_control(c['control_id'], phase='monitoring',
                                  body={'initial': dict(detail, result=result, path=c['primary_path'], started_at=t0, finished_at=self.clock()),
                                        'path_since': steered_at or self.clock(), 'monitoring_since': self.clock()})
        self.store.event(c['control_id'], 'initial_result', result=result, path=c['primary_path'], on_path=detail['on_path'],
                         members=detail['members'])
        self.log('control_initial', control_id=c['control_id'], result=result, on_path=detail['on_path'], members=detail['members'])

    def _slice_rtt(self, c, since):
        ms = [m for m in self.store.members(c['control_id'], current_only=True) if m['state'] == 'steered']
        refs = sorted({m['ue_ref'] for m in ms if m['ue_ref']})
        return self.analytics.get('/v1/steering/slice-rtt', scope=c['scope'], ue_refs=','.join(refs), expected=str(len(ms)),
                                  since=str(int(since)), threshold_ms=str(c['threshold_ms']))['data']

    def evaluate(self, c):
        """Slice-level criterion on the current path; failover when it holds and the fallback is available."""
        body = c['body']
        try:
            data = self._slice_rtt(c, body.get('path_since') or c['created_at'])
        except AnalyticsUnavailable as exc:
            data = {'evaluation': {'trigger': 'unknown', 'trigger_reason': 'analytics-service unavailable: %s' % exc}, 'windows': []}
        ev = data.get('evaluation') or {}
        last = (data.get('windows') or [])[-6:]
        prev = (body.get('monitoring') or {}).get('trigger')
        self.store.update_control(c['control_id'], body={'monitoring': {'path': c['desired_path'], 'trigger': ev.get('trigger'),
                                                                        'trigger_reason': ev.get('trigger_reason'), 'windows': last,
                                                                        'evaluated_at': self.clock(), 'stale': data.get('stale')}})
        if ev.get('trigger') != prev:
            self.store.event(c['control_id'], 'criterion', trigger=ev.get('trigger'), reason=ev.get('trigger_reason'), path=c['desired_path'],
                             last_window=last[-1] if last else None)
        if ev.get('trigger') != 'triggered' or c['desired_path'] != c['primary_path'] or body.get('failovers_used', 0) >= int(self.ctl['max_failovers']):
            return
        blocked_at = body.get('failover_blocked_at') or 0
        if self.clock() - blocked_at < 60:
            return
        blockers = self._path_blockers(self._topology(), c['fallback_path'], fresh_s=FALLBACK_FRESH_S)
        if not [m for m in self.store.members(c['control_id'], current_only=True) if m['state'] == 'steered']:
            blockers.append('no member steered on %s' % c['primary_path'])
        evaluation = {'at': self.clock(), 'trigger_windows': ev.get('trigger_windows'), 'trigger_reason': ev.get('trigger_reason'),
                      'fallback': c['fallback_path'], 'blockers': blockers}
        if blockers:
            n = int(body.get('failover_blocked_count', 0)) + 1
            self.store.update_control(c['control_id'], body={'failover_blocked_at': self.clock(), 'failover_blocked_count': n,
                                                             'failover': dict(evaluation, result='blocked')})
            self.store.event(c['control_id'], 'failover_blocked', reasons=blockers, attempt=n)
            return
        self._failover(c, evaluation, data)

    def _failover(self, c, evaluation, data):
        cid = c['control_id']
        self.store.event(cid, 'failover_started', from_path=c['primary_path'], to_path=c['fallback_path'],
                         trigger_windows=evaluation['trigger_windows'])
        c = self.store.update_control(cid, phase='switching', desired_path=c['fallback_path'],
                                      body={'failovers_used': int(c['body'].get('failovers_used', 0)) + 1,
                                            'failover': dict(evaluation, result='switching', started_at=self.clock(),
                                                             windows_before=(data.get('windows') or [])[-3:])})
        ms = [m for m in self.store.members(cid, current_only=True)]
        self._parallel(self.apply_member, [(c, m, c['fallback_path']) for m in ms])
        result, detail = self._summary(c, c['fallback_path'])
        switched_at = max([m['body'].get('steered_at') or 0 for m in self.store.members(cid, current_only=True)] or [0]) or self.clock()
        goal = self._post_change_goal(c, switched_at) if result in ('succeeded', 'partial') else {'outcome': 'unknown', 'reason': 'not switched'}
        self.store.update_control(cid, phase='monitoring', body={'path_since': switched_at, 'failover': dict(
            evaluation, result=result, goal=goal, finished_at=self.clock(), windows_before=(data.get('windows') or [])[-3:], **detail)})
        self.store.event(cid, 'failover_result', result=result, on_path=detail['on_path'], members=detail['members'], goal=goal.get('outcome'))
        self.log('control_failover', control_id=cid, result=result, goal=goal.get('outcome'))

    def _post_change_goal(self, c, since):
        """The next N closed slice-level windows after the switch: valid and under the threshold = goal met."""
        w = int(self.ctl['rtt']['window_s'])
        first = (int(since // w) + 1) * w
        ready_at = first + w * self.cfg.post_change_windows + 2
        while self.clock() < ready_at:
            if self.store.control(c['control_id'])['state'] != 'active':
                return {'outcome': 'unknown', 'reason': 'stop requested before the post-change measures'}
            self.sleep(min(self.cfg.worker_poll_s * 5, max(0.1, ready_at - self.clock())))
        try:
            data = self._slice_rtt(c, first)
        except AnalyticsUnavailable as exc:
            return {'outcome': 'unknown', 'reason': 'analytics-service unavailable: %s' % exc}
        wins = [x for x in data.get('windows') or [] if x['window_start'] >= first][:self.cfg.post_change_windows]
        if len(wins) < self.cfg.post_change_windows or not all(x['valid'] for x in wins):
            return {'outcome': 'unknown', 'reason': 'post-change windows missing or invalid', 'windows': wins}
        met = all(x['rtt_p95_ms'] <= c['threshold_ms'] for x in wins)
        return {'outcome': 'met' if met else 'not_met', 'threshold_ms': c['threshold_ms'], 'windows': wins,
                'note': None if met else 'no automatic failback: the slice stays on %s' % c['fallback_path']}

    def _restore(self, c):
        cid = c['control_id']
        self.store.update_control(cid, phase='restoring')
        self.store.event(cid, 'restoring', path=catalog_mod.default_path(self.cat))
        ms = [m for m in self.store.members(cid, current_only=True)]
        try:   # a member whose session no longer exists has no flow to verify: released without waiting for it
            present = {(x['supi'], int(x['pdu_session_id']), x['ue_ipv4']) for x in self._sessions().get('sessions') or [] if x.get('supi')}
        except AnalyticsUnavailable:
            present = None
        reason = lambda m: 'stop' if present is None or (m['supi'], m['pdu_session_id'], m['ue_ipv4']) in present else 'session_left'  # noqa: E731
        results = self._parallel(self.release_member, [(c, m, reason(m)) for m in ms])
        failed = [m for m in results if m['state'] not in ('released', 'left')]
        state = 'stopped' if not failed else 'stop_failed'
        body = {'stop': {'finished_at': self.clock(), 'released': len(results) - len(failed), 'members': len(results),
                         'failed': [{'ue_ref': m['ue_ref'], 'ue_ipv4': m['ue_ipv4'], 'state': m['state'],
                                     'release': m['body'].get('release')} for m in failed]}}
        if failed:
            body['recovery'] = recovery_procedure(self.cat)
        self.store.update_control(cid, state=state, phase='done', desired_path=catalog_mod.default_path(self.cat), body=body)
        self.store.event(cid, state, released=len(results) - len(failed), members=len(results))
        self._release_probes(c)
        self.log('control_' + state, control_id=cid, released=len(results) - len(failed), members=len(results))

    # ---- restart reconciliation ------------------------------------------------------------------------------------
    def reconcile_on_start(self):
        """Controls left active by a restart are reconciled with the NEF (never a blind repeat) and resumed."""
        active = self.store.controls(active_only=True, limit=100)
        try:
            subs = self.nef.list()
            listed = {self.nef.sub_id(s.get('self')): s for s in subs}
            trans = {s.get('afTransId') for s in subs}
            readable = True
        except (NefError, NefUnknown):
            listed, trans, readable = {}, set(), False
        for c in active:
            notes = []
            for m in self.store.members(c['control_id'], current_only=True):
                if not readable:
                    continue
                if m['state'] == 'requesting':
                    found = next((sid for sid, s in listed.items() if s.get('afTransId') == m['af_trans_id']), None)
                    self.store.update_member(m['member_id'], state='requested' if found else 'pending', sub_id=found or m['sub_id'])
                    notes.append('%s: in-flight request %s' % (m['member_id'], 'found in the NEF' if found else 'not found: requested again'))
                elif m['sub_id'] and m['sub_id'] not in listed and m['af_trans_id'] not in trans:
                    self.store.update_member(m['member_id'], state='unknown', body={'last_error': 'the NEF no longer knows the subscription '
                                                                                   '(NEF restart?): the PCF may still hold the routing'})
                    notes.append('%s: subscription missing in the NEF' % m['member_id'])
            self.store.event(c['control_id'], 'controller_restarted', nef_readable=readable, notes=notes)
            self._spawn(c['control_id'])
        return len(active)

    # ---- views ---------------------------------------------------------------------------------------------------
    def public(self, c, events=True):
        if c is None:
            return None
        ms = self.store.members(c['control_id'])
        b = c['body']
        out = {'control_id': c['control_id'], 'state': c['state'], 'phase': c['phase'], 'core': c['core'],
               'scope': b.get('scope_resolution') or {'alias': c['scope']}, 'server': {
                   'name': c['server'], 'ipv4': self.cat['applications'][c['server']]['server_ipv4']},
               'primary_path': c['primary_path'], 'fallback_path': c['fallback_path'], 'desired_path': c['desired_path'],
               'criterion': b.get('criterion'), 'created_at': c['created_at'], 'updated_at': c['updated_at'],
               'stop_requested_at': c['stop_requested_at'], 'authorization': {k: v for k, v in (b.get('authorization') or {}).items()
                                                                             if k in ('kind', 'request_id', 'issued_at')},
               'initial': b.get('initial'), 'monitoring': b.get('monitoring'), 'failover': b.get('failover'),
               'failovers_used': b.get('failovers_used', 0), 'max_failovers': int(self.ctl['max_failovers']),
               'stop': b.get('stop'), 'error': b.get('error'), 'recovery': b.get('recovery'), 'probes': b.get('probes'),
               'members': [{'ue_ref': m['ue_ref'], 'supi_masked': mask_supi(m['supi']), 'pdu_session_id': m['pdu_session_id'],
                            'ue_ipv4': m['ue_ipv4'], 'state': m['state'], 'requested_path': m['requested_path'],
                            'observed_path': m['observed_path'], 'last_error': m['body'].get('last_error'),
                            'current': m['left_at'] is None, 'joined_at': m['joined_at'], 'left_at': m['left_at']} for m in ms],
               'limitations': ['A NEF 2xx proves only that the request was accepted; each member is verified on the DN taps.',
                               'The SMF UP-path-change notification carries no UE identity: it is informative only.',
                               'No automatic failback; at most %d automatic switch(es).' % int(self.ctl['max_failovers'])]}
        if events:
            out['events'] = [{'seq': e['seq'], 'ts': e['ts'], 'kind': e['kind'], 'detail': e['detail']} for e in self.store.events(c['control_id'])][-100:]
        return out
