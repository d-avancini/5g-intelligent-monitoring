"""CoreProvider abstraction: adapter.py only ever calls poll() on whatever
provider CORE_PROVIDER selects. It never imports a collector or talks to a
core NF API directly, so a second core (e.g. a future OAIProvider) can be
added without touching adapter.py's main loop.
"""
from abc import ABC, abstractmethod


class CoreProvider(ABC):
    @abstractmethod
    def poll(self):
        """Run one collection+forward cycle against this core.

        Expected/transient per-NF failures (a core NF unreachable this cycle,
        a malformed report, ...) must be caught and logged inside poll(),
        exactly as the pre-abstraction code did -- they are not evidence the
        adapter itself is broken, and must never stop the polling loop. Only
        let an exception escape poll() for a genuinely fatal condition.
        """
        ...
