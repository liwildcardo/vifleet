"""Delayed auto-shutdown for the tab-close lifecycle.

The web UI sends ``POST /api/goodbye`` from ``pagehide`` (the tab is really
going away) and ``POST /api/hello`` when a page (re)loads. The guard starts a
grace timer on goodbye and cancels it on hello / ping / any SSE (re)connect,
so a refresh or another open tab never kills the tool. When the timer fires
with zero connected clients, the shutdown callback runs — the same cleanup +
exit semantics as ``POST /api/shutdown``. A caller-supplied activity predicate
defers this automatic cleanup while simulations are active and rechecks later;
the explicit shutdown route does not use that deferral.
"""

from __future__ import annotations

import threading
from collections.abc import Callable


class ShutdownGuard:
    """Grace-timer shutdown with connected-client counting."""

    def __init__(
        self,
        on_shutdown: Callable[[], None],
        grace: float = 10.0,
        can_auto_shutdown: Callable[[], bool] | None = None,
    ) -> None:
        self._on_shutdown = on_shutdown
        self._grace = grace
        self._can_auto_shutdown = can_auto_shutdown
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._clients = 0
        self._stopping = False
        self._auto_claimed = False
        self._cleanup_dispatched = False

    @property
    def active_clients(self) -> int:
        with self._lock:
            return self._clients

    @property
    def stopping(self) -> bool:
        """True once shutdown has begun: the instance must not be reused."""
        with self._lock:
            return self._stopping

    def begin_stopping(self) -> bool:
        """Claim shutdown ownership, canceling a pending auto-shutdown once.

        The caller receiving ``True`` owns the single cleanup attempt. Later
        callers receive ``False`` and must not start another cleanup.
        """
        with self._lock:
            if self._cleanup_dispatched:
                return False
            if self._stopping and not self._auto_claimed:
                return False
            self._stopping = True
            self._cleanup_dispatched = True
            self._auto_claimed = False
            timer, self._timer = self._timer, None
            if timer is not None:
                timer.cancel()
            return True

    def reset_for_retry(self) -> bool:
        """Release a failed cleanup claim so the user can retry explicit Exit."""
        with self._lock:
            if not self._cleanup_dispatched:
                return False
            self._stopping = False
            self._cleanup_dispatched = False
            self._auto_claimed = False
            return True

    def client_connected(self) -> None:
        with self._lock:
            self._clients += 1
        self.cancel()

    def client_disconnected(self) -> None:
        with self._lock:
            self._clients = max(0, self._clients - 1)

    def schedule(self) -> None:
        """(Re)start the grace countdown toward auto-shutdown."""
        with self._lock:
            if self._stopping:
                return
            if self._timer is not None:
                self._timer.cancel()
            timer = threading.Timer(self._grace, lambda: self._fire(timer))
            timer.daemon = True
            self._timer = timer
        timer.start()

    def cancel(self) -> None:
        """Abort a pending auto-shutdown, if any."""
        with self._lock:
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()

    def _fire(self, timer: threading.Timer) -> None:
        next_timer: threading.Timer | None = None
        with self._lock:
            if self._timer is not timer:
                return  # superseded by a newer schedule() or cancelled
            self._timer = None
            if self._clients > 0 or self._stopping:
                return
            allowed = True
            if self._can_auto_shutdown is not None:
                try:
                    allowed = bool(self._can_auto_shutdown())
                except Exception:  # noqa: BLE001 - unknown activity must not trigger cleanup
                    allowed = False
            if allowed:
                self._stopping = True
                self._auto_claimed = True
            else:
                next_timer = threading.Timer(self._grace, lambda: self._fire(next_timer))
                next_timer.daemon = True
                self._timer = next_timer
        if next_timer is not None:
            next_timer.start()
            return
        self._on_shutdown()
