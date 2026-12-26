"""Tests for the goodbye/hello shutdown guard (grace timer + client count)."""

from __future__ import annotations

import time
from threading import Event

from bpi_vif_manager.webapp.shutdown_guard import ShutdownGuard


def test_goodbye_fires_after_grace():
    calls: list[int] = []
    fired = Event()

    def on_shutdown() -> None:
        calls.append(1)
        fired.set()

    guard = ShutdownGuard(on_shutdown, grace=0.05)
    guard.schedule()

    assert fired.wait(timeout=1.0)
    time.sleep(0.15)
    assert len(calls) == 1


def test_cancel_prevents_fire():
    fired = Event()
    guard = ShutdownGuard(fired.set, grace=0.05)

    guard.schedule()
    guard.cancel()

    assert not fired.wait(timeout=0.2)


def test_client_connect_cancels_pending():
    fired = Event()
    guard = ShutdownGuard(fired.set, grace=0.05)

    guard.schedule()
    guard.client_connected()

    assert not fired.wait(timeout=0.2)
    assert guard.active_clients == 1


def test_active_client_blocks_fire():
    fired = Event()
    guard = ShutdownGuard(fired.set, grace=0.05)

    guard.client_connected()
    guard.schedule()

    assert not fired.wait(timeout=0.2)

    guard.client_disconnected()
    guard.schedule()

    assert fired.wait(timeout=1.0)


def test_clients_floor_at_zero():
    guard = ShutdownGuard(lambda: None, grace=0.05)

    guard.client_disconnected()
    guard.client_disconnected()

    assert guard.active_clients == 0


def test_stopping_state_after_begin_stopping():
    guard = ShutdownGuard(lambda: None, grace=0.05)

    assert guard.stopping is False

    guard.begin_stopping()

    assert guard.stopping is True


def test_begin_stopping_claims_once_and_cancels_timer():
    calls: list[int] = []
    fired = Event()
    guard = ShutdownGuard(lambda: (calls.append(1), fired.set()), grace=0.05)
    guard.schedule()

    first_claim = guard.begin_stopping()
    second_claim = guard.begin_stopping()

    try:
        assert not fired.wait(timeout=0.2), "grace callback ran after shutdown was claimed"
    finally:
        guard.cancel()

    assert first_claim is True
    assert second_claim is False
    assert calls == []
    assert guard.stopping is True


def test_auto_shutdown_is_claimed_before_callback():
    observed = []
    callback_called = Event()
    guard = None

    def on_shutdown():
        observed.append((guard.active_clients, guard.stopping))
        callback_called.set()

    guard = ShutdownGuard(on_shutdown, grace=0.05)
    guard.schedule()

    assert callback_called.wait(timeout=1.0)
    assert observed == [(0, True)]


def test_active_work_defers_auto_shutdown_and_rechecks():
    fired = Event()
    active = [True]
    guard = ShutdownGuard(
        fired.set,
        grace=0.03,
        can_auto_shutdown=lambda: not active[0],
    )

    guard.schedule()

    assert not fired.wait(timeout=0.12)
    assert guard.stopping is False
    active[0] = False
    assert fired.wait(timeout=1.0)


def test_auto_shutdown_predicate_failure_defers_cleanup():
    fired = Event()

    def broken_predicate():
        raise RuntimeError("activity state unavailable")

    guard = ShutdownGuard(fired.set, grace=0.03, can_auto_shutdown=broken_predicate)
    guard.schedule()

    assert not fired.wait(timeout=0.12)
    assert guard.stopping is False
