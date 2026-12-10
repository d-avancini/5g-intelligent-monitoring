"""In-memory hysteresis/cooldown state machine (services/README.md). Deliberately
NOT persisted anywhere (the task's persistence constraint is deferred): a process restart creates a fresh,
empty `StateStore` and every rule starts from `unknown` with zero consecutive evaluations -- the state
machine's own design (a single evaluation can only ever reach `pending`, never `active`) already means a
restart never declares an anomaly `active` from one reading, satisfying that requirement without special
casing it.

States: normal -> pending -> active -> recovering -> normal (or recovering -> active again on any single
evaluation that fails the recovery condition -- "oscillazione sopra recovery -> resta active", never a
partial/silent reset of the hysteresis count). `unknown` is entered from anywhere the moment a rule cannot
be evaluated (absent series, stale, too few samples, non-finite value, an uncalibrated rule) and always
resets the consecutive counters, so resuming real data never fast-forwards through the hysteresis.

Cooldown suppresses repeated *notifications* of an already-known `active` state, never the state itself:
`status`/`last_seen`/`observed_value` are updated on every evaluation regardless of cooldown; only the
`notify` flag is briefly False while a cooldown from the same rule's own last transition into `active` is
still running. Because severity is fixed per rule (one rule = one severity), there is no in-rule escalation
a cooldown could hide; a differently-severed rule on the same signal is a distinct rule_id with its own
independent state and cooldown, so it is never suppressed by this one's.
"""
import time

STATUSES = ('normal', 'pending', 'active', 'recovering', 'unknown')

_COMPARATORS = {
    'gte': lambda v, t: v >= t, 'gt': lambda v, t: v > t,
    'lte': lambda v, t: v <= t, 'lt': lambda v, t: v < t,
    'eq': lambda v, t: v == t, 'boolean': lambda v, t: bool(v) == bool(t),
}


def _compare(value, threshold, comparison):
    return _COMPARATORS[comparison or 'gte'](value, threshold)


class RuleState:
    __slots__ = ('status', 'consecutive_trigger', 'consecutive_recovery', 'last_status_change_at',
                 'last_seen', 'last_notified_at', 'cooldown_until', 'last_value', 'last_reason')

    def __init__(self):
        self.status = 'unknown'
        self.consecutive_trigger = 0
        self.consecutive_recovery = 0
        self.last_status_change_at = None
        self.last_seen = None
        self.last_notified_at = None
        self.cooldown_until = None
        self.last_value = None
        self.last_reason = 'never evaluated'

    def _set_status(self, status, now):
        if status != self.status:
            self.status = status
            self.last_status_change_at = now

    def evaluate(self, rule, value, fresh, sample_count, calibrated, now=None):
        """One evaluation. Returns {status, notify, reason, consecutive_trigger, consecutive_recovery,
        cooldown_active}. `value` is None for an absent series -- never a fabricated 0."""
        now = now if now is not None else time.time()
        self.last_seen = now
        self.last_value = value

        unknown_reason = None
        if value is None:
            unknown_reason = 'absent series'
        elif not fresh:
            unknown_reason = 'stale'
        elif not calibrated:
            unknown_reason = 'rule not calibrated (insufficient baseline samples)'
        elif rule.get('minimum_samples') and sample_count is not None and sample_count < rule['minimum_samples']:
            unknown_reason = 'insufficient samples in evaluation window'

        if unknown_reason:
            self.consecutive_trigger = 0
            self.consecutive_recovery = 0
            self.last_reason = unknown_reason
            self._set_status('unknown', now)
            return self._result(now, notify=False)

        trig = rule['trigger']
        rec = rule['recovery']
        trigger_hit = trig.get('threshold') is not None and _compare(value, trig['threshold'], trig.get('comparison', 'gte'))
        recovery_hit = rec.get('threshold') is not None and _compare(value, rec['threshold'], rec.get('comparison', 'lte'))

        notify = False
        if self.status in ('unknown', 'normal'):
            if trigger_hit:
                self.consecutive_trigger += 1
                self.consecutive_recovery = 0
                if self.consecutive_trigger >= trig['consecutive_evaluations']:
                    self._set_status('active', now)
                    notify = self._maybe_notify(rule, now)
                else:
                    self._set_status('pending', now)
                self.last_reason = 'trigger condition met (%d/%d consecutive)' % (self.consecutive_trigger, trig['consecutive_evaluations'])
            else:
                self.consecutive_trigger = 0
                self._set_status('normal', now)
                self.last_reason = 'within normal range'
        elif self.status == 'pending':
            if trigger_hit:
                self.consecutive_trigger += 1
                if self.consecutive_trigger >= trig['consecutive_evaluations']:
                    self._set_status('active', now)
                    notify = self._maybe_notify(rule, now)
                self.last_reason = 'trigger condition met (%d/%d consecutive)' % (self.consecutive_trigger, trig['consecutive_evaluations'])
            else:
                self.consecutive_trigger = 0
                self._set_status('normal', now)
                self.last_reason = 'trigger condition interrupted before confirmation'
        elif self.status == 'active':
            if recovery_hit:
                self.consecutive_recovery = 1
                self._set_status('recovering', now)
                self.last_reason = 'recovery condition met (1/%d consecutive)' % rec['consecutive_evaluations']
            else:
                self.consecutive_recovery = 0
                self.last_reason = 'still violating trigger or not yet meeting recovery condition'
        elif self.status == 'recovering':
            if recovery_hit:
                self.consecutive_recovery += 1
                if self.consecutive_recovery >= rec['consecutive_evaluations']:
                    self._set_status('normal', now)
                    self.consecutive_trigger = 0
                    self.consecutive_recovery = 0
                    self.last_reason = 'recovery confirmed'
                else:
                    self.last_reason = 'recovery condition met (%d/%d consecutive)' % (self.consecutive_recovery, rec['consecutive_evaluations'])
            else:
                # oscillation back above the recovery threshold: revert fully to active, never a partial reset.
                self.consecutive_recovery = 0
                self._set_status('active', now)
                self.last_reason = 'recovery interrupted -- reverted to active'

        return self._result(now, notify=notify)

    def _maybe_notify(self, rule, now):
        cooldown_s = rule.get('_cooldown_seconds', 0)
        in_cooldown = self.cooldown_until is not None and now < self.cooldown_until
        self.cooldown_until = now + cooldown_s
        if in_cooldown:
            return False
        self.last_notified_at = now
        return True

    def _result(self, now, notify):
        return {
            'status': self.status, 'notify': notify, 'reason': self.last_reason,
            'consecutive_trigger': self.consecutive_trigger, 'consecutive_recovery': self.consecutive_recovery,
            'cooldown_active': self.cooldown_until is not None and now < self.cooldown_until,
            'last_status_change_at': self.last_status_change_at, 'last_seen': self.last_seen,
            'observed_value': self.last_value,
        }


class StateStore:
    """Process-local, in-memory only (Fase anomaly-detection: persistenza rinviata). One RuleState per
    rule_id -- rules already encode their own (core, network_function, signal), so rule_id alone is a
    unique, stable key."""

    def __init__(self):
        self._states = {}

    def get(self, rule_id):
        return self._states.setdefault(rule_id, RuleState())

    def snapshot(self):
        return {rid: {'status': s.status, 'consecutive_trigger': s.consecutive_trigger,
                      'consecutive_recovery': s.consecutive_recovery, 'last_seen': s.last_seen,
                      'last_status_change_at': s.last_status_change_at, 'cooldown_active':
                      s.cooldown_until is not None and time.time() < s.cooldown_until}
                for rid, s in self._states.items()}
