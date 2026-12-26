"""FleetManager tests: registry, scope, bounded fan-out, removal cleanup, lifeline.

The first seven tests are the plan's Task 2 smoke cases; the rest pin the rules
stated in the brief (online caching, bounded concurrency, scope/fleet events,
jobs' device_id, cleanup error mapping and the reconnect state machine).
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

import bpi_vif_manager.webapp.fleet as fleet_mod
import bpi_vif_manager.webapp.jobs as jobs_mod
from bpi_vif_manager.simulation import DownloadTarget
from bpi_vif_manager.webapp import i18n
from bpi_vif_manager.webapp import session as session_mod
from bpi_vif_manager.webapp.devices import DeviceStore
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.fleet import DeviceNotFound, FleetError, FleetManager
from bpi_vif_manager.webapp.jobs import Job, JobCancelledError, JobManager, UserError
from bpi_vif_manager.webapp.session import DeviceSession, SessionError
from tests.test_web_simulation import FakeSsh
from tests.web_fakes import FakeUbusClient, FakeWiredManager, FakeWirelessManager

# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------


def wait_done(job: Job, timeout: float = 5.0) -> Job:
    """Poll until the background job reaches a terminal state (5 s budget)."""
    deadline = time.time() + timeout
    while job.state not in ("done", "error") and time.time() < deadline:
        time.sleep(0.01)
    assert job.state in ("done", "error"), f"job stuck in {job.state}"
    return job


def wait_for(predicate, timeout: float = 5.0) -> bool:
    """Poll until *predicate* holds; used for events emitted right after state."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def make_store(tmp_path) -> DeviceStore:
    """A DeviceStore with trivial reversible encryption (no DPAPI dependency)."""
    return DeviceStore(
        path=tmp_path / "devices.json",
        encrypt=lambda password: "enc:" + password,
        decrypt=lambda cipher: cipher.removeprefix("enc:"),
    )


class FakeSession:
    """Synchronous DeviceSession stand-in (no SSH, no background jobs).

    ``connect()`` sets ``manager`` on success or leaves it ``None`` on failure;
    ``hold_connect`` returns a still-running job without touching ``manager``.
    """

    def __init__(self, events, jobs, device_id: str = "") -> None:
        self.events = events
        self.jobs = jobs
        self.device_id = device_id
        self.language = "en"
        self.manager = None
        self.connect_calls = 0
        self.connect_args: list[tuple[str, str, str]] = []
        self.connect_fails = False
        self.hold_connect = False
        self.last_connect_job: Job | None = None
        self.cleaned = False
        self.cleanup_calls = 0
        self.cleanup_fails = False
        self.ever_connected = False
        self.disconnect_calls = 0
        self.shutdown_called = False
        self.report_store = None

    def connect(self, host: str, username: str, password: str) -> Job:
        self.connect_calls += 1
        self.connect_args.append((host, username, password))
        job = Job("connect", device_id=self.device_id)
        self.last_connect_job = job
        if self.hold_connect:
            job.state = "running"
            return job
        if self.connect_fails:
            job.state = "error"
            job.error = {"message": "connect failed"}
            return job
        self.manager = object()
        self.ever_connected = True
        job.state = "done"
        return job

    def cleanup_for_removal(self) -> None:
        self.cleanup_calls += 1
        if self.manager is None:
            raise SessionError("Not connected to a BPi device.")
        if self.cleanup_fails:
            raise SessionError("Cleanup failed: device unreachable")
        self.cleaned = True

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.manager = None

    def shutdown(self) -> None:
        self.shutdown_called = True

    def state_snapshot(self) -> dict:
        return {
            "connected": self.manager is not None,
            "device_id": self.device_id,
            "host": "",
            "language": self.language,
        }

    def set_language(self, lang: str) -> None:
        self.language = lang

    def set_report_store(self, store) -> None:
        self.report_store = store


class World:
    """The brief's free variables (fleet, store, a, b, fake_session, fakes)."""

    events: EventBus
    jobs: JobManager
    store: DeviceStore
    fleet: FleetManager
    a: str
    b: str
    fake_a: FakeSession
    created: list[FakeSession]
    published: list[dict]
    probe_calls: list[str]
    probe_result: dict[str, bool]


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path, monkeypatch):
    """Never read/write the real ~/.bpi-vif-manager.json from these tests."""
    monkeypatch.setattr(i18n, "config_path", lambda: tmp_path / "bpi-vif-manager.json")


@pytest.fixture
def world(monkeypatch, tmp_path) -> World:
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw-a", name="alpha").id
    b = store.add("10.0.0.2", "root", "pw-b", name="beta").id

    created: list[FakeSession] = []

    class TrackingFakeSession(FakeSession):
        def __init__(self, events, jobs, device_id: str = "") -> None:
            super().__init__(events, jobs, device_id)
            created.append(self)

    monkeypatch.setattr(fleet_mod, "DeviceSession", TrackingFakeSession)

    published: list[dict] = []
    original_publish = events.publish

    def recording_publish(event: dict) -> None:
        published.append(event)
        original_publish(event)

    monkeypatch.setattr(events, "publish", recording_publish)

    probe_calls: list[str] = []
    probe_result = {"online": True}

    def probe(host: str) -> bool:
        probe_calls.append(host)
        return probe_result["online"]

    fleet = FleetManager(events, jobs, store, probe=probe)

    w = World()
    w.events = events
    w.jobs = jobs
    w.store = store
    w.fleet = fleet
    w.a = a
    w.b = b
    w.fake_a = fleet.session(a)
    w.created = created
    w.published = published
    w.probe_calls = probe_calls
    w.probe_result = probe_result
    return w


def job_events(world: World, job: Job) -> list[dict]:
    return [e for e in world.published if e["type"] == "job" and e["job_id"] == job.id]


def make_real_session(monkeypatch, device_id: str = "dev01") -> DeviceSession:
    """Real DeviceSession wired to the fake device managers."""
    events = EventBus()
    session = DeviceSession(events, JobManager(events), device_id=device_id)
    session.language = "en"
    monkeypatch.setattr(session_mod, "WirelessManager", FakeWirelessManager)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    return session


# ---------------------------------------------------------------------------
# Brief smoke tests (Step 1)
# ---------------------------------------------------------------------------


def test_session_log_events_carry_device_id():
    events = EventBus()
    jobs = JobManager(events)
    s = DeviceSession(events, jobs, device_id="dev01")
    s.log("INFO", "disconnected_log")
    log = [e for e in events.history() if e["type"] == "log"][-1]
    assert log["device_id"] == "dev01"
    assert s.state_snapshot()["device_id"] == "dev01"


def test_fanout_partial_failure_is_per_device(world):
    fleet, a, b = world.fleet, world.a, world.b

    def fn(s):
        if s.device_id == a:
            return 42
        raise RuntimeError("boom")

    job = fleet.fanout("probe_fan", fn)
    wait_done(job)
    assert job.state == "done"
    pd = job.result["per_device"]
    assert job.result["total"] == 2 and job.result["done"] == 2
    assert (
        pd[a]["state"] == "done"
        and pd[a]["result"] == 42
        and isinstance(pd[a]["started_at"], float)
    )
    assert pd[b]["state"] == "error" and "boom" in pd[b]["error"]
    assert pd[a]["error"] is None and pd[b]["result"] is None


def test_set_scope_filters_unknown_ids(world):
    fleet, a = world.fleet, world.a
    got = fleet.set_scope([a, "ghost"])
    assert got == [a] and fleet.scope() == [a]


def test_remove_device_cleans_then_removes(world):
    fleet, store, a, fake_session = world.fleet, world.store, world.a, world.fake_a
    fleet.connect_device(a)  # a connected device has residuals to clean up
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "done"
    assert fake_session.cleaned is True
    assert store.get(a) is None and a not in fleet.scope()


def test_active_or_pending_simulation_includes_retired_teardown(world):
    fleet, session = world.fleet, world.fake_a
    assert fleet.has_active_or_pending_simulation() is False
    session.simulations = {"wired": type("Sim", (), {"active": True, "running": False})()}
    assert fleet.has_active_or_pending_simulation() is True
    session.simulations = {}
    session._retired_simulations = {type("Sim", (), {"active": True, "running": False})()}
    assert fleet.has_active_or_pending_simulation() is True
    session._retired_simulations.clear()
    assert fleet.has_active_or_pending_simulation() is False


def test_remove_device_keeps_record_when_cleanup_fails(world):
    fleet, store, a, fake_session = world.fleet, world.store, world.a, world.fake_a
    fleet.connect_device(a)
    fake_session.cleanup_fails = True
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "error" and store.get(a) is not None


def test_remove_device_never_connected_skips_cleanup_and_removes(world):
    """Never connected → nothing on the device to clean → remove directly."""
    fleet, store, a, fake_session = world.fleet, world.store, world.a, world.fake_a
    assert fake_session.manager is None and fake_session.ever_connected is False
    world.published.clear()
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "done" and job.result == {"removed": a}
    assert fake_session.cleanup_calls == 0 and fake_session.cleaned is False
    assert store.get(a) is None and a not in fleet.scope()
    assert wait_for(lambda: any(e.get("type") == "fleet" for e in world.published))


def test_remove_device_previously_connected_but_dropped_keeps_record(world):
    """A device that WAS connected must be cleanable; manager None → not_connected."""
    fleet, store, a, fake_session = world.fleet, world.store, world.a, world.fake_a
    fleet.lifeline_tick(now=100.0)  # auto-connect succeeds
    assert fake_session.ever_connected is True and fake_session.manager is not None
    world.probe_result["online"] = False
    fleet.lifeline_tick(now=110.0)  # probe-offline drop clears the manager
    assert fake_session.manager is None
    world.published.clear()
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "error"
    assert "Not connected" in job.error["message"]
    assert fake_session.cleanup_calls == 1 and fake_session.cleaned is False
    assert store.get(a) is not None and a in fleet.scope()
    assert fleet.session(a) is fake_session


def test_shutdown_all_calls_shutdown_on_every_session(world):
    fleet = world.fleet
    fake_b = fleet.session(world.b)
    fakes = [world.fake_a, fake_b]
    fleet.shutdown_all()
    assert all(s.shutdown_called for s in fakes)


def test_lifeline_reconnects_after_drop_and_gives_up_after_five(world):
    fleet, fake_session = world.fleet, world.fake_a
    fleet.lifeline_tick(now=100.0)  # 首次：标记曾在线 / 尝试重连
    assert fake_session.connect_calls == 1
    assert fake_session.manager is not None
    fake_session.manager = None  # 掉线
    fake_session.connect_fails = True
    for t in (105, 115, 125, 135, 145):
        fleet.lifeline_tick(now=float(t))  # 每次 connect 都失败（仍 manager=None）
    fleet.lifeline_tick(now=300.0)
    assert fake_session.connect_calls == 6  # 首次 + 5 次重试后放弃，不再增长
    assert fake_session.manager is None


# ---------------------------------------------------------------------------
# Error types / registry
# ---------------------------------------------------------------------------


def test_fleet_error_types():
    assert issubclass(FleetError, UserError)
    assert issubclass(DeviceNotFound, FleetError)


def test_get_and_session_unknown_raise_device_not_found(world):
    with pytest.raises(DeviceNotFound):
        world.fleet.get("ghost")
    with pytest.raises(DeviceNotFound):
        world.fleet.session("ghost")


def test_default_scope_is_every_record_in_order(world):
    assert [r.id for r in world.fleet.records()] == [world.a, world.b]
    assert world.fleet.scope() == [world.a, world.b]


def test_session_is_lazy_created_once_and_cached(world):
    fleet = world.fleet
    assert world.created == [world.fake_a]
    assert fleet.session(world.a) is world.fake_a
    assert fleet.session(world.a) is world.fake_a
    assert len(world.created) == 1
    fake_b = fleet.session(world.b)
    assert fake_b.device_id == world.b
    assert world.created == [world.fake_a, fake_b]


def test_custom_session_factory_receives_device_id_events_and_jobs(monkeypatch, tmp_path):
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.9", "root", "pw", name="x").id
    sentinel = FakeSession(events, jobs, device_id=a)
    seen: list[tuple] = []

    def factory(device_id, ev, jb):
        seen.append((device_id, ev, jb))
        return sentinel

    fleet = FleetManager(events, jobs, store, probe=lambda host: False, session_factory=factory)
    assert fleet.session(a) is sentinel
    assert fleet.session(a) is sentinel
    assert seen == [(a, events, jobs)]


# ---------------------------------------------------------------------------
# Scope / language / state
# ---------------------------------------------------------------------------


def test_set_scope_publishes_cleaned_ids_and_dedupes(world):
    fleet, a, b = world.fleet, world.a, world.b
    world.published.clear()
    got = fleet.set_scope([b, a, b, "ghost"])
    assert got == [b, a] and fleet.scope() == [b, a]
    assert world.published == [{"type": "scope", "ids": [b, a]}]
    # scope() returns a copy: mutating it must not corrupt the mirror
    fleet.scope().append("rogue")
    assert fleet.scope() == [b, a]


def test_add_device_persists_appends_scope_and_publishes_fleet(world):
    fleet, store = world.fleet, world.store
    world.published.clear()
    rec = fleet.add_device(" 10.0.0.3 ", "root", "s3cret", name="gamma")
    assert rec.host == "10.0.0.3" and rec.name == "gamma" and rec.username == "root"
    assert store.get(rec.id) == rec
    assert store.password_of(rec) == "s3cret"
    assert fleet.scope() == [world.a, world.b, rec.id]
    assert world.published == [{"type": "fleet"}]
    # The plaintext password never reaches SSE events or the log history.
    assert "s3cret" not in str(world.published)
    assert "s3cret" not in str(world.events.history())


def test_add_device_after_narrowed_scope_is_added_to_scope(world):
    fleet = world.fleet
    fleet.set_scope([world.a])
    rec = fleet.add_device("10.0.0.4", "root", "pw", name="delta")
    assert fleet.scope() == [world.a, rec.id]


def test_update_device_updates_record_invalidates_online_and_publishes_fleet(world):
    fleet, store, a = world.fleet, world.store, world.a
    assert fleet.online(a) is True
    assert world.probe_calls == ["10.0.0.1"]
    world.published.clear()
    updated = fleet.update_device(a, name="renamed", host="10.0.0.99", password="new-pw")
    assert updated.name == "renamed" and updated.host == "10.0.0.99"
    assert store.get(a).host == "10.0.0.99"
    assert store.password_of(store.get(a)) == "new-pw"
    assert fleet.session(a) is world.fake_a  # editing keeps the live session
    assert world.published == [{"type": "fleet"}]
    # The online cache was invalidated: the next probe targets the new host.
    assert fleet.online(a) is True
    assert world.probe_calls == ["10.0.0.1", "10.0.0.99"]
    assert "new-pw" not in str(world.published)


def test_update_device_unknown_raises_device_not_found(world):
    with pytest.raises(DeviceNotFound):
        world.fleet.update_device("ghost", name="x")


def test_connect_device_uses_stored_credentials(world):
    fleet, fake_a = world.fleet, world.fake_a
    job = fleet.connect_device(world.a)
    assert isinstance(job, Job) and job.state == "done"
    assert job.kind == "connect" and job.device_id == world.a
    assert fake_a.connect_args == [("10.0.0.1", "root", "pw-a")]
    assert fake_a.manager is not None
    # Rotated credentials are read fresh from the store on the next connect.
    fleet.update_device(world.a, username="admin", password="pw-new")
    fleet.connect_device(world.a)
    assert fake_a.connect_args[-1] == ("10.0.0.1", "admin", "pw-new")


def test_connect_device_unknown_raises_device_not_found(world):
    with pytest.raises(DeviceNotFound):
        world.fleet.connect_device("ghost")


def test_connect_device_never_leaks_password_into_events_or_state(world):
    fleet, a = world.fleet, world.a
    fleet.connect_device(a)
    fleet.state_snapshot()
    assert "pw-a" not in str(world.published)
    assert "pw-a" not in str(world.events.history())
    assert "pw-a" not in str(fleet.state_snapshot())


def test_state_snapshot_merges_fleet_fields_over_session_snapshot(world):
    fleet = world.fleet
    fleet.refresh_online()  # fills the cache; state_snapshot itself never probes
    assert sorted(world.probe_calls) == ["10.0.0.1", "10.0.0.2"]
    snap = fleet.state_snapshot()
    assert set(snap) == {"devices", "scope", "language"}
    assert snap["scope"] == [world.a, world.b]
    assert snap["language"] == "en"
    rows = snap["devices"]
    assert [r["id"] for r in rows] == [world.a, world.b]
    row_a, row_b = rows
    assert row_a["name"] == "alpha" and row_a["host"] == "10.0.0.1"
    assert row_a["online"] is True and row_a["connected"] is False
    assert row_a["device_id"] == world.a and row_a["language"] == "en"
    assert row_b["name"] == "beta" and row_b["host"] == "10.0.0.2"
    assert row_b["online"] is True
    # state_snapshot only reads the cache: no extra probes, even on repeat calls.
    assert sorted(world.probe_calls) == ["10.0.0.1", "10.0.0.2"]
    fleet.state_snapshot()
    assert sorted(world.probe_calls) == ["10.0.0.1", "10.0.0.2"]
    # state_snapshot lazily creates the missing session for device b.
    assert [s.device_id for s in world.created] == [world.a, world.b]


def test_state_snapshot_reports_offline_devices(world):
    world.probe_result["online"] = False
    world.fleet.refresh_online()
    rows = world.fleet.state_snapshot()["devices"]
    assert [r["online"] for r in rows] == [False, False]


def test_state_snapshot_uses_inventory_username(world):
    """The inventory record's username wins over the session snapshot.

    A freshly added / never-connected device has ``session.username == ""``
    (the real DeviceSession default) until ``_on_connected``; a connected
    session can also keep the previous login name after the stored username
    changes. The Devices UI prefills Edit/Test from this snapshot, so the
    canonical record username must always be the one exposed.
    """
    fleet = world.fleet
    rec = fleet.add_device("10.0.0.3", "admin", "pw-admin", name="gamma")
    session = fleet.session(rec.id)
    assert session.manager is None  # never connected
    original = session.state_snapshot
    session.state_snapshot = lambda: {**original(), "username": "stale-session-user"}  # type: ignore[method-assign]

    row = next(r for r in fleet.state_snapshot()["devices"] if r["id"] == rec.id)
    assert row["username"] == "admin"

    # Rotating the stored username shows up immediately, before any reconnect.
    fleet.update_device(rec.id, username="operator")
    row = next(r for r in fleet.state_snapshot()["devices"] if r["id"] == rec.id)
    assert row["username"] == "operator"


def test_state_snapshot_cold_cache_never_probes_and_returns_promptly(world):
    fleet = world.fleet
    assert world.probe_calls == []
    started = time.perf_counter()
    snap = fleet.state_snapshot()
    elapsed = time.perf_counter() - started
    assert world.probe_calls == []  # cold cache: no synchronous probes at all
    assert [r["online"] for r in snap["devices"]] == [False, False]
    assert elapsed < 1.0  # nothing waited on a socket
    # refresh_online() fills the cache; the next snapshot uses it without probing.
    fleet.refresh_online()
    assert sorted(world.probe_calls) == ["10.0.0.1", "10.0.0.2"]
    snap = fleet.state_snapshot()
    assert [r["online"] for r in snap["devices"]] == [True, True]
    assert sorted(world.probe_calls) == ["10.0.0.1", "10.0.0.2"]


def test_online_cached_reads_cache_without_probing(world):
    fleet = world.fleet
    assert fleet.online_cached(world.a) is False  # default False on a cold cache
    assert fleet.online_cached("ghost") is False
    assert world.probe_calls == []
    fleet.refresh_online()
    assert fleet.online_cached(world.a) is True
    assert fleet.online_cached(world.b) is True
    assert world.probe_calls and len(world.probe_calls) == 2
    world.probe_result["online"] = False
    assert fleet.online_cached(world.a) is True  # last known until refresh_online
    fleet.refresh_online()
    assert fleet.online_cached(world.a) is False


def test_state_snapshot_skips_device_removed_mid_snapshot(world):
    fleet, store = world.fleet, world.store
    stale = [store.get(world.a), store.get(world.b)]
    store.remove(world.a)
    fleet.set_scope([world.b])
    fleet.records = lambda: list(stale)  # type: ignore[method-assign]
    snap = fleet.state_snapshot()
    assert [row["id"] for row in snap["devices"]] == [world.b]
    assert snap["scope"] == [world.b]


def test_set_language_updates_fleet_sessions_and_snapshot(world):
    fleet = world.fleet
    fake_b = fleet.session(world.b)
    fleet.set_language("zh")
    assert fleet.language == "zh"
    assert world.fake_a.language == "zh" and fake_b.language == "zh"
    assert fleet.state_snapshot()["language"] == "zh"
    assert i18n.load_language() == "zh"
    fleet.set_language("bogus")  # ignored, like DeviceSession.set_language
    assert fleet.language == "zh"


# ---------------------------------------------------------------------------
# Online probe / cache / bounded refresh
# ---------------------------------------------------------------------------


def test_online_caches_probe_result_for_ten_seconds(world):
    fleet = world.fleet
    now = [1000.0]
    fleet._clock = lambda: now[0]  # noqa: SLF001
    fleet._probe = (  # noqa: SLF001
        lambda host: world.probe_calls.append(host) or host == "10.0.0.1"
    )
    assert fleet.online(world.a) is True
    assert fleet.online(world.a) is True
    assert world.probe_calls == ["10.0.0.1"]
    now[0] = 1009.5
    assert fleet.online(world.a) is True
    assert world.probe_calls == ["10.0.0.1"]
    now[0] = 1010.0  # TTL elapsed: probe again
    assert fleet.online(world.a) is True
    assert world.probe_calls == ["10.0.0.1", "10.0.0.1"]
    assert fleet.online(world.b) is False
    assert world.probe_calls[-1] == "10.0.0.2"
    with pytest.raises(DeviceNotFound):
        fleet.online("ghost")


def test_online_probe_exception_is_offline(world):
    fleet = world.fleet

    def broken(host: str) -> bool:
        raise OSError("no route to host")

    fleet._probe = broken  # noqa: SLF001
    assert fleet.online(world.a) is False


def test_default_probe_tests_tcp_port_22_with_one_second_timeout(monkeypatch, tmp_path):
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.9.9.9", "root", "pw").id
    calls: list[tuple] = []

    class FakeConn:
        def __init__(self) -> None:
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.closed = True
            return False

    conn = FakeConn()

    def create_connection(addr, timeout):
        calls.append((addr, timeout))
        return conn

    monkeypatch.setattr(fleet_mod.socket, "create_connection", create_connection)
    fleet = FleetManager(events, jobs, store)  # default probe
    assert fleet.online(a) is True
    assert calls == [(("10.9.9.9", 22), 1.0)]
    assert conn.closed is True

    def unreachable(addr, timeout):
        raise OSError("no route to host")

    monkeypatch.setattr(fleet_mod.socket, "create_connection", unreachable)
    fleet.refresh_online()
    assert fleet.online(a) is False


def test_refresh_online_probes_with_at_most_four_workers(world):
    fleet, store = world.fleet, world.store
    for i in range(6):
        store.add(f"10.0.1.{i + 1}", "root", "pw", name=f"n{i}")
    hosts = [rec.host for rec in fleet.records()]
    assert len(hosts) == 8
    state = {"active": 0, "max": 0, "seen": []}
    lock = threading.Lock()

    def probe(host: str) -> bool:
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            state["seen"].append(host)
        time.sleep(0.03)
        with lock:
            state["active"] -= 1
        return host != "10.0.1.6"

    fleet._probe = probe  # noqa: SLF001
    fleet.refresh_online()
    assert sorted(state["seen"]) == sorted(hosts)
    assert 2 <= state["max"] <= 4  # parallel, but bounded at four
    assert fleet.online(world.a) is True
    id_by_host = {rec.host: rec.id for rec in fleet.records()}
    assert fleet.online(id_by_host["10.0.1.6"]) is False
    assert len(state["seen"]) == 8  # all results were cached by refresh_online


# ---------------------------------------------------------------------------
# Fan-out
# ---------------------------------------------------------------------------


def test_fanout_defaults_to_current_scope(world):
    fleet, a, b = world.fleet, world.a, world.b
    fleet.set_scope([b])
    job = fleet.fanout("scoped", lambda s: s.device_id)
    wait_done(job)
    assert job.state == "done" and job.kind == "scoped"
    assert job.result["total"] == 1 and job.result["done"] == 1
    assert list(job.result["per_device"]) == [b]
    assert job.result["per_device"][b]["state"] == "done"
    assert job.result["per_device"][b]["result"] == b
    assert a not in job.result["per_device"]


def test_fanout_explicit_device_ids_override_scope(world):
    fleet, a, b = world.fleet, world.a, world.b
    fleet.set_scope([a])
    job = fleet.fanout("subset", lambda s: s.device_id, [b])
    wait_done(job)
    assert job.state == "done"
    assert list(job.result["per_device"]) == [b]
    assert job.result["total"] == 1 and job.result["done"] == 1


def test_fanout_unknown_device_is_rejected(world):
    with pytest.raises(DeviceNotFound):
        world.fleet.fanout("bad", lambda s: None, ["ghost"])


def test_fanout_empty_selection_is_done_noop(world):
    fleet = world.fleet
    fleet.set_scope([])
    job = fleet.fanout("nothing", lambda s: 1)
    wait_done(job)
    assert job.state == "done"
    assert job.result == {"done": 0, "total": 0, "per_device": {}}


def test_fanout_runs_at_most_four_devices_at_once(world):
    fleet, store = world.fleet, world.store
    for i in range(6):
        store.add(f"10.0.2.{i + 1}", "root", "pw", name=f"n{i}")
    ids = [rec.id for rec in fleet.records()]
    assert len(ids) == 8
    fleet.set_scope(ids)
    state = {"active": 0, "max": 0}
    lock = threading.Lock()

    def fn(s):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.03)
        with lock:
            state["active"] -= 1
        return s.device_id

    job = fleet.fanout("bounded", fn)
    wait_done(job)
    assert job.state == "done"
    assert job.result["total"] == 8 and job.result["done"] == 8
    assert list(job.result["per_device"]) == ids
    assert all(e["state"] == "done" for e in job.result["per_device"].values())
    assert 2 <= state["max"] <= 4  # concurrency is bounded at four


# ---------------------------------------------------------------------------
# Removal cleanup
# ---------------------------------------------------------------------------


def test_remove_device_publishes_scope_and_fleet_and_drops_session(world):
    fleet, store, a, b, fake_session = (
        world.fleet,
        world.store,
        world.a,
        world.b,
        world.fake_a,
    )
    fleet.connect_device(a)  # cleanup only runs for a device that was connected
    world.published.clear()
    job = fleet.remove_device(a)
    wait_done(job)
    assert wait_for(
        lambda: any(
            e.get("type") == "job" and e.get("job_id") == job.id and e.get("state") == "done"
            for e in world.published
        )
    )
    assert job.state == "done" and job.result == {"removed": a}
    assert job.kind == "remove_device" and job.device_id == a
    events = job_events(world, job)
    assert len(events) == 3  # queued, running, done
    assert all(e["device_id"] == a for e in events)
    scope_events = [e for e in world.published if e["type"] == "scope"]
    assert scope_events == [{"type": "scope", "ids": [b]}]
    assert [e for e in world.published if e["type"] == "fleet"] == [{"type": "fleet"}]
    assert store.get(a) is None and a not in fleet.scope()
    assert fake_session.cleaned is True and fake_session.shutdown_called is False
    with pytest.raises(DeviceNotFound):
        fleet.session(a)
    with pytest.raises(DeviceNotFound):
        fleet.get(a)


def test_remove_device_cleanup_failure_keeps_scope_and_session(world):
    fleet, store, a, fake_session = world.fleet, world.store, world.a, world.fake_a
    fleet.connect_device(a)
    fake_session.cleanup_fails = True
    world.published.clear()
    job = fleet.remove_device(a)
    wait_done(job)
    assert wait_for(
        lambda: any(
            e.get("type") == "job" and e.get("job_id") == job.id and e.get("state") == "error"
            for e in world.published
        )
    )
    assert job.state == "error" and "device unreachable" in job.error["message"]
    assert store.get(a) is not None and a in fleet.scope()
    assert fleet.session(a) is fake_session
    events = job_events(world, job)
    assert all(e["device_id"] == a for e in events)
    assert not any(e["type"] in ("scope", "fleet") for e in world.published)


def test_remove_device_unknown_raises_device_not_found(world):
    with pytest.raises(DeviceNotFound):
        world.fleet.remove_device("ghost")


def test_remove_device_real_session_never_connected_removes(tmp_path):
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    fleet = FleetManager(events, jobs, store, probe=lambda host: False)
    session = fleet.session(a)
    assert isinstance(session, DeviceSession)
    assert session.manager is None and session.ever_connected is False
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "done" and job.result == {"removed": a}
    assert store.get(a) is None and fleet.scope() == []


def test_remove_device_real_session_connected_before_keeps_record(monkeypatch, tmp_path):
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    monkeypatch.setattr(session_mod, "WirelessManager", FakeWirelessManager)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    fleet = FleetManager(events, jobs, store, probe=lambda host: False)
    session = fleet.session(a)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    session._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    assert session.ever_connected is True
    session.disconnect()  # previously connected, manager now None
    assert session.manager is None and session.ever_connected is True
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "error" and "Not connected" in job.error["message"]
    assert store.get(a) is not None and a in fleet.scope()
    assert fleet.session(a) is session


def test_remove_device_tracks_ever_connected_at_fleet_level(tmp_path):
    """A minimal session fake without ever_connected still counts as connected before."""
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id

    class MinimalSession:
        def __init__(self, device_id: str) -> None:
            self.device_id = device_id
            self.manager = None
            self.cleaned = False

        def connect(self, host, username, password):
            self.manager = object()
            job = Job("connect", device_id=self.device_id)
            job.state = "done"
            return job

        def cleanup_for_removal(self) -> None:
            if self.manager is None:
                raise SessionError("Not connected to a BPi device.")
            self.cleaned = True

        def state_snapshot(self) -> dict:
            return {"device_id": self.device_id, "connected": self.manager is not None}

    fleet = FleetManager(
        events,
        jobs,
        store,
        probe=lambda host: False,
        session_factory=lambda device_id, ev, jb: MinimalSession(device_id),
    )
    session = fleet.session(a)
    job = fleet.connect_device(a)
    wait_done(job)
    assert session.manager is not None and session.cleaned is False
    session.manager = None  # dropped; the fake has no ever_connected attribute
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "error" and "Not connected" in job.error["message"]
    assert store.get(a) is not None and a in fleet.scope()


def test_remove_device_waits_for_in_flight_connect_and_cleans_up(tmp_path, monkeypatch):
    """Connect in flight + remove: wait for it to settle, then clean before removing."""
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    started = threading.Event()
    release = threading.Event()
    pollers: list = []

    class BlockingUbusClient:
        def __init__(self, host: str, port: int = 80) -> None:
            self.host = host
            self.port = port

        def login(self, username: str, password: str) -> bool:
            started.set()
            assert release.wait(5.0)
            return True

    class ResidualWireless(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.residuals = {"radio0": [0]}  # residual VIF → cleanup must run

    class RecordingPoller(session_mod._VifPoller):
        def __init__(self, session, indices) -> None:
            super().__init__(session, indices)
            pollers.append(self)

    monkeypatch.setattr(session_mod, "UbusClient", BlockingUbusClient)
    monkeypatch.setattr(session_mod, "WirelessManager", ResidualWireless)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "_VifPoller", RecordingPoller)
    fleet = FleetManager(events, jobs, store, probe=lambda host: True)
    session = fleet.session(a)

    connect_job = fleet.connect_device(a)
    assert started.wait(2.0), "connect job never reached login"
    assert connect_job.state in ("queued", "running")
    assert session.manager is None

    remove_job = fleet.remove_device(a)
    assert wait_for(lambda: remove_job.state == "running", timeout=2.0)
    time.sleep(0.05)
    assert remove_job.state == "running"  # waits for the in-flight connect to settle
    assert store.get(a) is not None and fleet.scope() == [a]

    release.set()
    wait_done(connect_job)
    wait_done(remove_job)
    assert connect_job.state == "done"
    assert remove_job.state == "done" and remove_job.result == {"removed": a}
    # The late connect became a real session; it was cleaned up and torn down
    # before the record was dropped — no orphan session/poller/residuals remain.
    manager = session.manager
    assert manager is not None
    assert manager.cleanup_calls == 1
    assert session.wired_manager is not None and session.wired_manager.cleanup_calls == 1
    assert len(pollers) == 1 and not pollers[0].is_alive()
    assert session._poller is None and session._wired_poller is None
    assert session.wired_simulation is None or session.wired_simulation.running is False
    assert store.get(a) is None and fleet.scope() == []
    with pytest.raises(DeviceNotFound):
        fleet.session(a)
    fleet.lifeline_tick(now=100.0)  # nothing tracked → no reconnect, no new session
    with pytest.raises(DeviceNotFound):
        fleet.session(a)


def test_remove_device_waits_for_in_flight_connect_failure_then_removes(tmp_path, monkeypatch):
    """Connect in flight + remove; connect fails → never connected → remove directly."""
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    started = threading.Event()
    release = threading.Event()
    managers: list = []

    class BlockingFailClient:
        def __init__(self, host: str, port: int = 80) -> None:
            self.host = host
            self.port = port

        def login(self, username: str, password: str) -> bool:
            started.set()
            assert release.wait(5.0)
            return False

    class RecordingWireless(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            managers.append(self)

    monkeypatch.setattr(session_mod, "UbusClient", BlockingFailClient)
    monkeypatch.setattr(session_mod, "WirelessManager", RecordingWireless)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    fleet = FleetManager(events, jobs, store, probe=lambda host: True)
    session = fleet.session(a)

    connect_job = fleet.connect_device(a)
    assert started.wait(2.0), "connect job never reached login"
    remove_job = fleet.remove_device(a)
    assert wait_for(lambda: remove_job.state == "running", timeout=2.0)
    time.sleep(0.05)
    assert remove_job.state == "running"  # still waiting for the connect to settle
    assert store.get(a) is not None

    release.set()
    wait_done(connect_job)
    wait_done(remove_job)
    assert connect_job.state == "error"
    assert "Authentication failed" in connect_job.error["message"]
    # The connect failed and the device was never connected: remove directly,
    # without any device cleanup (no manager was ever attached).
    assert remove_job.state == "done" and remove_job.result == {"removed": a}
    assert managers == []
    assert session.manager is None and session.ever_connected is False
    assert store.get(a) is None and fleet.scope() == []
    with pytest.raises(DeviceNotFound):
        fleet.session(a)


def test_remove_refuses_while_connect_does_not_settle_then_succeeds(world, monkeypatch):
    """Bounded wait: still-running connect → clear error, record kept; later retry works."""
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.hold_connect = True
    connect_job = fleet.connect_device(world.a)
    assert connect_job.state == "running"
    monkeypatch.setattr(fleet_mod, "CONNECT_SETTLE_TIMEOUT_S", 0.05)
    remove_job = fleet.remove_device(world.a)
    wait_done(remove_job)
    assert remove_job.state == "error"
    assert "still connecting" in remove_job.error["message"]
    assert world.store.get(world.a) is not None and world.a in fleet.scope()
    assert fleet.session(world.a) is fake_session  # still tracked, nothing orphaned
    # The connect later fails (still never connected): a retried removal succeeds
    # directly, with no cleanup call.
    connect_job.state = "error"
    connect_job.error = {"message": "connect failed"}
    remove_job = fleet.remove_device(world.a)
    wait_done(remove_job)
    assert remove_job.state == "done" and remove_job.result == {"removed": world.a}
    assert fake_session.cleanup_calls == 0
    assert world.store.get(world.a) is None and world.a not in fleet.scope()


def test_lifeline_does_not_start_new_connect_while_removal_waits(world):
    """Lifeline auto-connect + remove: no competing reconnect while removal waits."""
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.hold_connect = True
    fleet.lifeline_tick(now=100.0)  # lifeline auto-connect job in flight; retry due 105
    connect_job = fake_session.last_connect_job
    assert connect_job is not None and connect_job.state == "running"
    remove_job = fleet.remove_device(world.a)
    assert wait_for(lambda: remove_job.state == "running", timeout=2.0)
    time.sleep(0.05)  # let the remove job enter its wait and mark the device removing
    connect_job.state = "error"  # auto-connect fails; the retry would be due at 105
    fleet.lifeline_tick(now=105.0)  # removal is in progress → no new auto-connect
    assert fake_session.connect_calls == 1
    wait_done(remove_job)  # never connected → remove directly, no cleanup
    assert remove_job.state == "done" and remove_job.result == {"removed": world.a}
    assert fake_session.cleanup_calls == 0
    assert world.store.get(world.a) is None and fleet.scope() == [world.b]
    with pytest.raises(DeviceNotFound):
        fleet.session(world.a)


def test_remove_device_allows_lan_change_without_residuals(monkeypatch, tmp_path):
    """LAN-IP-in-flight only blocks removal when there are residuals to clean."""
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    monkeypatch.setattr(session_mod, "WirelessManager", FakeWirelessManager)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    fleet = FleetManager(events, jobs, store, probe=lambda host: False)
    session = fleet.session(a)
    manager = FakeWirelessManager()  # no residuals: nothing to clean
    session._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    session._lan_ip_active = True
    job = fleet.remove_device(a)
    wait_done(job)
    assert job.state == "done" and job.result == {"removed": a}
    assert manager.cleanup_calls == 0
    assert session.wired_manager is not None and session.wired_manager.cleanup_calls == 0
    assert store.get(a) is None and fleet.scope() == []


def test_connect_device_refuses_while_device_is_being_removed(world):
    """A connect arriving during removal must not start a new connect/cleanup race."""
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.hold_connect = True
    connect_job = fleet.connect_device(world.a)
    assert connect_job.state == "running"

    remove_job = fleet.remove_device(world.a)
    assert wait_for(lambda: remove_job.state == "running", timeout=2.0)
    deadline = time.time() + 2.0
    while world.a not in fleet._removing and time.time() < deadline:
        time.sleep(0.005)
    assert world.a in fleet._removing

    calls_before = fake_session.connect_calls
    with pytest.raises(FleetError, match="being removed"):
        fleet.connect_device(world.a)
    # Refused before any connect job/session work: no second connect, manual-off
    # state untouched, and the removal still owns the device.
    assert fake_session.connect_calls == calls_before
    assert world.a in fleet._removing
    assert fleet._connect_jobs.get(world.a) is connect_job

    # The original in-flight connect fails; the removal then completes directly.
    connect_job.state = "error"
    connect_job.error = {"message": "connect failed"}
    wait_done(remove_job)
    assert remove_job.state == "done" and remove_job.result == {"removed": world.a}
    assert world.store.get(world.a) is None
    assert world.a not in fleet.scope()


# ---------------------------------------------------------------------------
# Lifeline (spec §5.4): bounded reconnect with exponential backoff
# ---------------------------------------------------------------------------


def test_lifeline_does_not_connect_offline_devices(world):
    fleet, fake_session = world.fleet, world.fake_a
    world.probe_result["online"] = False
    fleet.lifeline_tick(now=100.0)
    fleet.lifeline_tick(now=105.0)
    assert fake_session.connect_calls == 0
    assert fake_session.manager is None


def test_lifeline_skips_devices_without_a_session(world):
    fleet, fake_session = world.fleet, world.fake_a
    fleet.lifeline_tick(now=100.0)
    assert fake_session.connect_calls == 1
    # Device b has no session yet: the lifeline must not create one.
    assert world.created == [world.fake_a]
    assert fleet.session(world.b).connect_calls == 0


def test_lifeline_backoff_spacing_and_gives_up_after_five_failures(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.connect_fails = True
    # Failures at 100, 105, 115, 135, 175 = waits of 5, 10, 20, 40 seconds.
    for t in (100.0, 105.0, 115.0, 135.0, 175.0):
        fleet.lifeline_tick(now=t)
    assert fake_session.connect_calls == 5
    fleet.lifeline_tick(now=234.0)  # before the (unused) 60 s slot: no new attempt
    fleet.lifeline_tick(now=235.0)
    fleet.lifeline_tick(now=1000.0)  # gave up after five consecutive failures
    assert fake_session.connect_calls == 5
    assert fake_session.manager is None


def test_lifeline_waits_for_in_flight_connect_job(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.hold_connect = True
    fleet.lifeline_tick(now=100.0)
    assert fake_session.connect_calls == 1
    job = fake_session.last_connect_job
    assert job is not None and job.state == "running"
    fleet.lifeline_tick(now=105.0)
    fleet.lifeline_tick(now=110.0)
    assert fake_session.connect_calls == 1  # still running: no duplicate connect
    job.state = "error"
    job.error = {"message": "connect failed"}
    fleet.lifeline_tick(now=115.0)
    assert fake_session.connect_calls == 2  # finished without manager: retry (due 105)


def test_lifeline_does_not_stack_on_in_flight_manual_connect(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.connect_fails = True
    fleet.lifeline_tick(now=100.0)  # automatic attempt fails; retry due at 105
    assert fake_session.connect_calls == 1
    fake_session.hold_connect = True
    manual_job = fleet.connect_device(world.a)  # user clicks "retry connect"
    assert fake_session.connect_calls == 2 and manual_job.state == "running"
    fleet.lifeline_tick(now=105.0)
    fleet.lifeline_tick(now=115.0)
    assert fake_session.connect_calls == 2  # in-flight manual connect: no auto attempt
    # The manual connect succeeds and the device drops again before the next tick.
    manual_job.state = "done"
    fake_session.hold_connect = False
    fleet.lifeline_tick(now=120.0)
    assert fake_session.connect_calls == 3  # success reset the counter: retry allowed


def test_manual_connect_job_success_resets_exhausted_counter(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.connect_fails = True
    for t in (100.0, 105.0, 115.0, 135.0, 175.0):
        fleet.lifeline_tick(now=float(t))
    assert fake_session.connect_calls == 5  # automatic retries exhausted
    fleet.lifeline_tick(now=200.0)
    assert fake_session.connect_calls == 5  # gave up: only a manual retry can connect
    fake_session.hold_connect = True
    manual_job = fleet.connect_device(world.a)  # manual retry is still available
    assert fake_session.connect_calls == 6 and manual_job.state == "running"
    # The manual job succeeds, then the device drops again before the next tick.
    manual_job.state = "done"
    fake_session.hold_connect = False
    fleet.lifeline_tick(now=210.0)
    assert fake_session.connect_calls == 7  # success reset the counter: auto retry resumes


def test_lifeline_auto_reconnect_success_resets_counter(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.connect_fails = True
    fleet.lifeline_tick(now=100.0)
    fleet.lifeline_tick(now=105.0)
    assert fake_session.connect_calls == 2
    fake_session.connect_fails = False
    fleet.lifeline_tick(now=115.0)
    assert fake_session.connect_calls == 3
    assert fake_session.manager is not None
    # Drop again: the success reset the counter, so a retry is due immediately.
    fake_session.manager = None
    fake_session.connect_fails = True
    fleet.lifeline_tick(now=120.0)
    assert fake_session.connect_calls == 4


def test_manual_connect_success_resets_reconnect_counter(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.connect_fails = True
    for t in (100.0, 105.0, 115.0):
        fleet.lifeline_tick(now=t)
    assert fake_session.connect_calls == 3  # three automatic failures
    # A manual retry from the UI succeeds and resets the consecutive-failure count.
    fake_session.connect_fails = False
    job = fleet.connect_device(world.a)
    wait_done(job)
    assert fake_session.manager is not None
    assert fake_session.connect_calls == 4
    # Drop again: the full five-attempt budget is available from scratch.
    fake_session.manager = None
    fake_session.connect_fails = True
    for t in (200.0, 205.0, 215.0, 235.0, 275.0):
        fleet.lifeline_tick(now=float(t))
    assert fake_session.connect_calls == 9  # manual connect + five fresh retries
    fleet.lifeline_tick(now=500.0)
    assert fake_session.connect_calls == 9


def test_start_lifeline_ticks_in_daemon_thread_and_stops(world, monkeypatch):
    fleet = world.fleet
    ticked = threading.Event()
    calls: list = []

    def fake_tick(now=None):
        calls.append(now)
        ticked.set()

    monkeypatch.setattr(fleet, "lifeline_tick", fake_tick)
    fleet.start_lifeline()
    assert ticked.wait(2.0), "lifeline thread never ran a tick"
    fleet.start_lifeline()  # idempotent while the loop is alive
    fleet.stop_lifeline()
    assert not any(t.name == "fleet-lifeline" and t.is_alive() for t in threading.enumerate())
    count = len(calls)
    time.sleep(0.05)
    assert len(calls) == count
    assert count == 1


def test_shutdown_all_stops_lifeline_and_shuts_down_every_session(world, monkeypatch):
    fleet = world.fleet
    started = threading.Event()
    monkeypatch.setattr(fleet, "lifeline_tick", lambda now=None: started.set())
    fleet.start_lifeline()
    assert started.wait(2.0), "lifeline thread never ran a tick"
    fake_b = fleet.session(world.b)
    fleet.shutdown_all()
    assert world.fake_a.shutdown_called and fake_b.shutdown_called
    assert not any(t.name == "fleet-lifeline" and t.is_alive() for t in threading.enumerate())


def test_lifeline_tick_after_shutdown_does_not_reconnect(world):
    fleet, fake_session = world.fleet, world.fake_a
    fleet.shutdown_all()
    assert fake_session.shutdown_called is True
    fleet.lifeline_tick(now=100.0)
    fleet.lifeline_tick(now=105.0)
    assert fake_session.connect_calls == 0


def test_lifeline_detects_drop_via_offline_probe_and_reconnects(world):
    """A connected session whose probe goes offline is a drop (real trigger)."""
    fleet, fake_session = world.fleet, world.fake_a
    fleet.lifeline_tick(now=100.0)
    assert fake_session.connect_calls == 1 and fake_session.manager is not None
    assert fake_session.disconnect_calls == 0
    # Link lost: pollers swallow errors, so manager is still set.
    world.probe_result["online"] = False
    fleet.lifeline_tick(now=110.0)
    assert fake_session.manager is None  # dropped through the normal disconnect path
    assert fake_session.disconnect_calls == 1
    assert fake_session.connect_calls == 1  # nothing to reconnect to while offline
    world.probe_result["online"] = True
    fleet.lifeline_tick(now=114.0)  # first backoff slot is 5 s: not due yet
    assert fake_session.connect_calls == 1
    fleet.lifeline_tick(now=115.0)  # 110 + 5 = 115
    assert fake_session.connect_calls == 2
    assert fake_session.manager is not None


def test_lifeline_drop_starts_a_fresh_five_attempt_cycle(world):
    fleet, fake_session = world.fleet, world.fake_a
    fleet.lifeline_tick(now=100.0)  # connect succeeds
    world.probe_result["online"] = False
    fleet.lifeline_tick(now=110.0)  # probe-offline drop
    world.probe_result["online"] = True
    fake_session.connect_fails = True
    for t in (115.0, 125.0, 135.0, 155.0, 195.0):
        fleet.lifeline_tick(now=t)
    assert fake_session.connect_calls == 6  # initial connect + 5 failed retries
    fleet.lifeline_tick(now=500.0)
    assert fake_session.connect_calls == 6  # gave up after five consecutive failures
    assert fake_session.manager is None


def test_manual_disconnect_stays_disconnected_across_ticks(world):
    fleet, fake_session = world.fleet, world.fake_a
    fleet.lifeline_tick(now=100.0)
    assert fake_session.manager is not None
    fleet.disconnect_device(world.a)
    assert fake_session.manager is None and fake_session.disconnect_calls == 1
    for t in (105.0, 115.0, 125.0, 200.0, 1000.0):
        fleet.lifeline_tick(now=float(t))
    assert fake_session.connect_calls == 1  # manual disconnect is never auto-undone
    assert fake_session.manager is None


def test_disconnect_device_without_session_marks_manual_off(world):
    fleet, b = world.fleet, world.b
    fleet.disconnect_device(b)
    assert [s.device_id for s in world.created] == [world.a]  # no session created
    fake_b = fleet.session(b)
    for t in (100.0, 105.0, 115.0):
        fleet.lifeline_tick(now=float(t))
    assert fake_b.connect_calls == 0
    assert fake_b.manager is None


def test_disconnect_device_unknown_raises_device_not_found(world):
    with pytest.raises(DeviceNotFound):
        world.fleet.disconnect_device("ghost")


def test_explicit_connect_reenables_auto_reconnect_after_manual_disconnect(world):
    fleet, fake_session = world.fleet, world.fake_a
    fleet.lifeline_tick(now=100.0)
    fleet.disconnect_device(world.a)
    fleet.lifeline_tick(now=110.0)
    assert fake_session.connect_calls == 1
    job = fleet.connect_device(world.a)  # explicit connect clears the manual-off mark
    wait_done(job)
    assert fake_session.connect_calls == 2 and fake_session.manager is not None
    # A later drop is auto-reconnected again (manual-off was cleared).
    world.probe_result["online"] = False
    fleet.lifeline_tick(now=120.0)
    assert fake_session.manager is None
    world.probe_result["online"] = True
    fleet.lifeline_tick(now=125.0)
    assert fake_session.connect_calls == 3
    assert fake_session.manager is not None


def test_manual_disconnect_wins_over_in_flight_connect_job(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.hold_connect = True
    fleet.lifeline_tick(now=100.0)  # auto connect job is still running
    job = fake_session.last_connect_job
    assert job is not None and job.state == "running" and fake_session.manager is None
    fleet.disconnect_device(world.a)
    assert fake_session.connect_calls == 1
    assert job.cancelled is True  # the in-flight connect is cancelled immediately
    # The in-flight connect completes after the user disconnected: the lifeline
    # enforces manual-off instead of leaving the device connected.
    job.state = "done"
    fake_session.manager = object()
    fake_session.hold_connect = False
    fleet.lifeline_tick(now=110.0)
    assert fake_session.manager is None
    assert fake_session.disconnect_calls >= 1
    assert fake_session.connect_calls == 1
    fleet.lifeline_tick(now=200.0)
    assert fake_session.connect_calls == 1


def test_manual_disconnect_cancels_in_flight_connect_without_waiting_for_tick(world):
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.hold_connect = True
    fleet.lifeline_tick(now=100.0)  # auto-connect job is in flight
    job = fake_session.last_connect_job
    assert job is not None and job.state == "running" and job.cancelled is False
    fleet.disconnect_device(world.a)
    assert job.cancelled is True  # cancelled immediately; no lifeline tick needed
    assert fake_session.manager is None
    # JobManager maps a cancelled connect to state "done"; the late settle must
    # not attach a connection nor be mistaken for a successful connect.
    job.state = "done"
    fleet.lifeline_tick(now=105.0)
    assert fake_session.connect_calls == 1
    assert fake_session.manager is None


# ---------------------------------------------------------------------------
# test_connection (same flow/messages as the old _job_connect)
# ---------------------------------------------------------------------------


def test_test_connection_returns_radio_count(world, monkeypatch):
    monkeypatch.setattr(fleet_mod, "UbusClient", FakeUbusClient)
    monkeypatch.setattr(fleet_mod, "WirelessManager", FakeWirelessManager)
    job = world.fleet.test_connection(" 10.5.5.5 ", "root", "s3cret")
    wait_done(job)
    assert job.state == "done" and job.result == {"radios": 2}
    assert job.kind == "test_connection" and job.device_id == ""
    assert "s3cret" not in str(world.published) and "s3cret" not in str(job.snapshot())
    assert world.fleet.scope() == [world.a, world.b]  # a test never adds a device


def test_test_connection_auth_failure_uses_old_message(world, monkeypatch):
    class NoLogin(FakeUbusClient):
        def login(self, username: str, password: str) -> bool:
            return False

    monkeypatch.setattr(fleet_mod, "UbusClient", NoLogin)
    monkeypatch.setattr(fleet_mod, "WirelessManager", FakeWirelessManager)
    job = world.fleet.test_connection("10.5.5.5", "root", "bad")
    wait_done(job)
    assert job.state == "error"
    assert "Authentication failed" in job.error["message"]


def test_test_connection_transport_failure_uses_old_message(world, monkeypatch):
    class DeadClient(FakeUbusClient):
        def login(self, username: str, password: str) -> bool:
            raise OSError("No route to host")

    monkeypatch.setattr(fleet_mod, "UbusClient", DeadClient)
    monkeypatch.setattr(fleet_mod, "WirelessManager", FakeWirelessManager)
    job = world.fleet.test_connection("10.5.5.5", "root", "pw")
    wait_done(job)
    assert job.state == "error"
    assert "Connection failed" in job.error["message"]
    assert "No route to host" in job.error["message"]


# ---------------------------------------------------------------------------
# jobs.py: device_id on Job, submit(), snapshot() and emitted job events
# ---------------------------------------------------------------------------


def test_job_device_id_defaults_to_empty_and_snapshot_and_events_carry_it():
    events = EventBus()
    jobs = JobManager(events)
    seen: list[dict] = []
    original = events.publish

    def recording(event: dict) -> None:
        seen.append(event)
        original(event)

    events.publish = recording  # type: ignore[method-assign]
    job = jobs.submit("demo", lambda j: {"ok": 1}, device_id="dev01")
    wait_done(job)
    assert wait_for(
        lambda: any(
            e["type"] == "job" and e["job_id"] == job.id and e["state"] == "done" for e in seen
        )
    )
    assert job.device_id == "dev01" and job.snapshot()["device_id"] == "dev01"
    emitted = [e for e in seen if e["type"] == "job" and e["job_id"] == job.id]
    assert [e["state"] for e in emitted] == ["queued", "running", "done"]
    assert all(e["device_id"] == "dev01" for e in emitted)

    other = jobs.submit("demo2", lambda j: None)
    wait_done(other)
    assert other.device_id == "" and other.snapshot()["device_id"] == ""
    emitted_other = [e for e in seen if e["type"] == "job" and e["job_id"] == other.id]
    assert emitted_other and all(e["device_id"] == "" for e in emitted_other)

    bare = Job("bare")
    assert bare.device_id == "" and bare.snapshot()["device_id"] == ""


# ---------------------------------------------------------------------------
# DeviceSession: every submit carries device_id; logs/state carry it; cleanup
# ---------------------------------------------------------------------------


def test_session_device_id_defaults_to_empty():
    events = EventBus()
    s = DeviceSession(events, JobManager(events))
    assert s.device_id == ""
    s.log("INFO", "disconnected_log")
    assert events.history()[-1]["device_id"] == ""
    assert s.state_snapshot()["device_id"] == ""


def test_session_jobs_and_logs_carry_device_id(monkeypatch):
    events = EventBus()
    jobs = JobManager(events)
    seen: list[dict] = []
    original = events.publish

    def recording(event: dict) -> None:
        seen.append(event)
        original(event)

    events.publish = recording  # type: ignore[method-assign]
    s = DeviceSession(events, jobs, device_id="dev02")
    s.language = "en"
    monkeypatch.setattr(session_mod, "WirelessManager", FakeWirelessManager)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    job = s.connect("192.168.1.1", "root", "s3cret")
    wait_done(job)
    assert job.state == "done" and job.device_id == "dev02"
    assert job.snapshot()["device_id"] == "dev02"
    emitted = [e for e in seen if e["type"] == "job" and e["job_id"] == job.id]
    assert emitted and all(e["device_id"] == "dev02" for e in emitted)
    logs = [e for e in events.history() if e["type"] == "log"]
    assert logs and all(e["device_id"] == "dev02" for e in logs)
    assert "s3cret" not in str(seen) and "s3cret" not in str(job.snapshot())


def test_session_connect_job_aborts_when_cancelled(monkeypatch):
    """A cancelled connect must not attach a manager/poller after the user disconnected."""
    s = make_real_session(monkeypatch)
    created: list = []

    class TrackingWireless(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            created.append(self)

    monkeypatch.setattr(session_mod, "WirelessManager", TrackingWireless)
    # Cancelled before any network work: nothing is created or attached.
    job = Job("connect", device_id="dev01")
    job.cancel()
    with pytest.raises(JobCancelledError):
        s._job_connect(job, "h", "root", "pw")
    assert s.manager is None and created == []
    # Cancelled while the login is in flight: the late login success is dropped
    # before _on_connected, so no manager/poller/simulation is attached.
    job2 = Job("connect", device_id="dev01")

    def login_then_cancel(self, username: str, password: str) -> bool:
        job2.cancel()
        return True

    monkeypatch.setattr(session_mod.UbusClient, "login", login_then_cancel)
    with pytest.raises(JobCancelledError):
        s._job_connect(job2, "h", "root", "pw")
    assert s.manager is None and s.ever_connected is False
    assert s.vif_indices == {} and s.simulations == {}
    assert s._poller is None and s._wired_poller is None
    assert len(created) == 1  # the manager object was built but never attached


def test_every_per_device_session_event_type_carries_device_id(monkeypatch):
    """Every per-device SSE event type a DeviceSession publishes has device_id."""
    events = EventBus()
    jobs = JobManager(events)
    seen: list[dict] = []
    original = events.publish

    def recording(event: dict) -> None:
        seen.append(event)
        original(event)

    events.publish = recording  # type: ignore[method-assign]
    s = DeviceSession(events, jobs, device_id="dev07")
    s.language = "en"
    manager = FakeWirelessManager()
    s.manager = manager
    s.radios = manager.get_radios()
    s.vif_indices = {"radio0": [0]}
    s.publish_state()  # state
    s.poll_vif_statuses([0])  # vifs (poller tick)
    s.publish_wired_statuses([])  # wired
    s._on_capture_stats("mon0", "capturing", 3, 100)  # capture-stats
    s._reconcile_vif_statuses()  # vifs (reconcile)
    job = s.scan("radio0")  # scan + job + log
    wait_done(job)
    s.disconnect()  # vifs [] + wired [] + log + state

    types = {e["type"] for e in seen}
    expected = {"log", "state", "vifs", "wired", "scan", "capture-stats", "job"}
    assert expected <= types, f"missing event types: {expected - types}"
    for event in seen:
        assert event.get("device_id") == "dev07", event
    scan_event = [e for e in seen if e["type"] == "scan"][-1]
    assert scan_event["radio"] == "radio0" and scan_event["aps"] == []
    assert [e for e in seen if e["type"] == "vifs"][-1]["items"] == []
    assert [e for e in seen if e["type"] == "wired"][-1]["items"] == []
    capture = [e for e in seen if e["type"] == "capture-stats"][-1]
    assert capture["iface"] == "mon0" and capture["packets"] == 3
    assert [e for e in seen if e["type"] == "state"][-1]["device_id"] == "dev07"


def test_session_simulation_progress_events_carry_device_id(monkeypatch):
    """DeviceSession wires its id into both SimulationSessions' progress events."""
    events = EventBus()
    jobs = JobManager(events)
    seen: list[dict] = []
    original = events.publish

    def recording(event: dict) -> None:
        seen.append(event)
        original(event)

    events.publish = recording  # type: ignore[method-assign]
    s = DeviceSession(events, jobs, device_id="dev08")
    s.language = "en"
    monkeypatch.setattr(session_mod, "WirelessManager", FakeWirelessManager)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    monkeypatch.setattr("bpi_vif_manager.webapp.simulation.ssh_exec", FakeSsh())
    for client_type, iface in (("wired", "wcl0"), ("wireless", "phy1-sta0")):
        sim = s.simulations[client_type]
        assert sim.device_id == "dev08"
        sim.start(
            [DownloadTarget(0, iface, "10.0.0.2", "02:00:00:00:00:01")],
            "http://mirror/f",
            1.0,
        )
        sim.stop()
    progress = [e for e in seen if e["type"] == "sim-progress"]
    assert {e["client_type"] for e in progress} == {"wired", "wireless"}
    assert all(e["device_id"] == "dev08" for e in progress)
    assert all(e["device_id"] == "dev08" for e in seen if e["type"] == "log")


def test_every_session_job_submission_carries_device_id(monkeypatch):
    events = EventBus()
    s = DeviceSession(events, JobManager(events), device_id="dev09")
    s.language = "en"
    recorded: list[tuple[str, str]] = []

    class RecordingJobs:
        def submit(self, kind, fn, device_id=""):
            recorded.append((kind, device_id))
            return Job(kind, device_id=device_id)

    s.jobs = RecordingJobs()  # type: ignore[assignment]
    s.manager = FakeWirelessManager()
    s.wired_manager = FakeWiredManager()
    s.connect("192.168.1.1", "root", "pw")
    s.scan("radio0")
    s.create_vifs("radio0", "ssid", "bssid", "none", "", 1)
    s.delete_vifs([0])
    s.delete_all_vifs()
    s.reconnect_vifs([0])
    s.create_wired(1, "")
    s.delete_wired([0])
    s.delete_all_wired()
    s.apply_lan_ip("192.168.1.2")
    s.install_packages([Path("x.apk")])
    assert [kind for kind, _ in recorded] == [
        "connect",
        "scan",
        "create_vifs",
        "delete_vifs",
        "delete_all_vifs",
        "reconnect_vifs",
        "create_wired",
        "delete_wired",
        "delete_all_wired",
        "lan_ip",
        "install_packages",
    ]
    assert all(device_id == "dev09" for _, device_id in recorded)


def test_cleanup_for_removal_requires_connected_manager(monkeypatch):
    s = make_real_session(monkeypatch)
    with pytest.raises(SessionError, match="Not connected"):
        s.cleanup_for_removal()


def test_cleanup_for_removal_stops_workers_and_cleans_device(monkeypatch):
    s = make_real_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}  # residual VIF → cleanup is needed
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    stopped: list[str] = []

    class FakeSim:
        running = True

        def stop(self) -> None:
            stopped.append("sim")
            self.running = False

    class FakeCapture:
        def cancel(self) -> None:
            stopped.append("capture")

    s.simulations = {"wired": FakeSim(), "wireless": FakeSim()}
    s.captures = {"mon0": FakeCapture()}
    s.cleanup_for_removal()
    assert manager.cleanup_calls == 1
    assert s.wired_manager is not None and s.wired_manager.cleanup_calls == 1
    assert stopped.count("sim") == 2 and stopped.count("capture") == 1
    assert s.captures == {}
    assert all(not sim.running for sim in s.simulations.values())
    assert s.state_snapshot()["device_id"] == "dev01"
    logs = [e for e in s.events.history() if e["type"] == "log"]
    assert any(e["device_id"] == "dev01" for e in logs)


def test_cleanup_for_removal_wraps_vif_cleanup_errors(monkeypatch):
    s = make_real_session(monkeypatch)

    class FailingWireless(FakeWirelessManager):
        def cleanup_all_vifs(self) -> None:
            raise RuntimeError("ssh broken")

    manager = FailingWireless()
    manager.residuals = {"radio0": [0]}  # residual VIF → cleanup runs (and fails)
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    with pytest.raises(SessionError) as excinfo:
        s.cleanup_for_removal()
    assert isinstance(excinfo.value, SessionError)
    assert "ssh broken" in str(excinfo.value)


def test_cleanup_for_removal_wraps_wired_cleanup_errors(monkeypatch):
    s = make_real_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}  # residual VIF → cleanup is needed
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")

    class FailingWired(FakeWiredManager):
        def cleanup_all(self) -> None:
            raise RuntimeError("wired broken")

    s.wired_manager = FailingWired()
    with pytest.raises(SessionError) as excinfo:
        s.cleanup_for_removal()
    assert "wired broken" in str(excinfo.value)
    assert manager.cleanup_calls == 1  # VIF cleanup ran before wired failed


def test_cleanup_for_removal_skips_device_cleanup_without_residuals(monkeypatch):
    """No VIFs / wired clients / WAN marker: no cleanup commands are sent."""
    s = make_real_session(monkeypatch)
    manager = FakeWirelessManager()  # no residuals
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    assert s.vif_indices == {}
    assert s.wired_manager is not None and s.wired_manager.residuals == {}
    s.cleanup_for_removal()  # no error: nothing to clean
    assert manager.cleanup_calls == 0
    assert s.wired_manager.cleanup_calls == 0
    logs = [e for e in s.events.history() if e["type"] == "log"]
    assert not any("Cleaning up VIFs" in e["text"] for e in logs)


def test_shutdown_skips_device_cleanup_without_residuals(monkeypatch):
    """Exit cleanup keeps the same residual guard as removal cleanup."""
    s = make_real_session(monkeypatch)
    manager = FakeWirelessManager()  # no residuals
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.shutdown()
    assert manager.cleanup_calls == 0
    assert s.wired_manager is not None and s.wired_manager.cleanup_calls == 0


def test_cleanup_for_removal_skips_and_errors_during_lan_change(monkeypatch):
    """LAN IP change in flight: cancel/wait, skip cleanup, raise a clear error."""
    s = make_real_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")

    class FakeLanJob:
        def __init__(self) -> None:
            self.state = "running"
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True
            self.state = "done"

    lan_job = FakeLanJob()
    s._lan_ip_active = True
    s._lan_ip_job = lan_job
    with pytest.raises(SessionError, match="LAN IP change") as excinfo:
        s.cleanup_for_removal()
    assert "Skipping VIF cleanup" in str(excinfo.value)
    assert lan_job.cancelled is True  # cancelled and waited for
    assert manager.cleanup_calls == 0  # cleanup skipped
    assert s.wired_manager is not None and s.wired_manager.cleanup_calls == 0
    logs = [e for e in s.events.history() if e["type"] == "log"]
    assert any("Skipping VIF cleanup" in e["text"] for e in logs)


def test_cleanup_for_removal_allows_lan_change_without_residuals(monkeypatch):
    """LAN change in flight + zero residuals → nothing to clean → no error."""
    s = make_real_session(monkeypatch)
    manager = FakeWirelessManager()  # no residuals
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._lan_ip_active = True
    s.cleanup_for_removal()  # no residuals → nothing to skip → no error
    assert manager.cleanup_calls == 0
    assert s.wired_manager is not None and s.wired_manager.cleanup_calls == 0


def test_shutdown_reports_skipped_cleanup_during_lan_change(monkeypatch):
    """Exit cleanup reports a LAN-IP-in-flight skip instead of claiming success."""
    s = make_real_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._lan_ip_active = True
    with pytest.raises(SessionError, match="cleanup skipped during LAN IP change"):
        s.shutdown()
    assert manager.cleanup_calls == 0
    logs = [e for e in s.events.history() if e["type"] == "log"]
    assert any("Skipping VIF cleanup" in e["text"] for e in logs)


def test_cleanup_for_removal_stops_local_workers_even_when_not_connected(monkeypatch):
    s = make_real_session(monkeypatch)
    stopped: list[str] = []

    class FakeSim:
        running = True

        def stop(self) -> None:
            stopped.append("sim")
            self.running = False

    class FakeCapture:
        def cancel(self) -> None:
            stopped.append("capture")

    s.simulations = {"wired": FakeSim()}
    s.captures = {"mon0": FakeCapture()}
    with pytest.raises(SessionError, match="Not connected"):
        s.cleanup_for_removal()
    assert stopped == ["capture", "sim"]
    assert s.captures == {}


# ---------------------------------------------------------------------------
# Round-2 review fixes: B1 (connect/disconnect race), B2/M10 (removal races),
# B5 (online reconciliation), M9 (bounded job registry), M15 (fan-out code)
# ---------------------------------------------------------------------------


class _ResidualWired(FakeWiredManager):
    """Wired manager reporting one residual wcl_* client."""

    def __init__(self, client=None) -> None:
        super().__init__(client)
        self.residuals = {0: {"macaddr": "02:00:00:00:00:02", "vlan_id": None}}


def test_manual_disconnect_during_connect_discovery_leaves_no_zombie(tmp_path, monkeypatch):
    """B1: disconnect while _on_connected blocks must not attach wired/sims/pollers."""
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    entered = threading.Event()
    release = threading.Event()
    pollers: list = []

    class BlockingDiscoveryWireless(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.residuals = {"radio0": [0]}

        def discover_existing_vifs(self) -> dict[str, list[int]]:
            entered.set()
            assert release.wait(5.0)
            return super().discover_existing_vifs()

    class RecordingVifPoller(session_mod._VifPoller):
        def __init__(self, session, indices) -> None:
            super().__init__(session, indices)
            pollers.append(self)

    class RecordingWiredPoller(session_mod._WiredPoller):
        def __init__(self, session) -> None:
            super().__init__(session)
            pollers.append(self)

    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    monkeypatch.setattr(session_mod, "WirelessManager", BlockingDiscoveryWireless)
    monkeypatch.setattr(session_mod, "WiredManager", _ResidualWired)
    monkeypatch.setattr(session_mod, "_VifPoller", RecordingVifPoller)
    monkeypatch.setattr(session_mod, "_WiredPoller", RecordingWiredPoller)
    fleet = FleetManager(events, jobs, store, probe=lambda host: True)
    session = fleet.session(a)

    connect_job = fleet.connect_device(a)
    assert entered.wait(2.0), "connect job never reached discovery"
    assert session.manager is not None  # login succeeded; discovery is in flight

    fleet.disconnect_device(a)
    assert connect_job.cancelled is True
    release.set()
    wait_done(connect_job)

    assert connect_job.state == "done"
    assert session.manager is None and session.wired_manager is None
    assert session.simulations == {}
    assert session._poller is None and session._wired_poller is None
    assert pollers == []
    # The stale attach must not leave discovered VIF indices behind: the
    # snapshot exposes them and the UI client-count fallback would show a
    # phantom client count on an online-but-disconnected row.
    assert session.vif_indices == {}
    assert session.next_vif_index == 0
    assert session.state_snapshot()["vif_indices"] == {}
    # Manual-off survives later lifeline ticks: no reconnect, no zombie.
    for t in (100.0, 110.0, 120.0):
        fleet.lifeline_tick(now=t)
    assert session.manager is None and session.wired_manager is None
    assert session.simulations == {}

    # Removal still follows cleanup-first: it had connected before and the
    # manager is gone, so the record is kept — but no worker was left alive.
    remove_job = fleet.remove_device(a)
    wait_done(remove_job)
    assert remove_job.state == "error"
    assert "Not connected" in remove_job.error["message"]
    assert store.get(a) is not None
    assert session.manager is None and session.simulations == {}
    assert pollers == []


def test_lifeline_drop_during_connect_discovery_leaves_no_zombie(tmp_path, monkeypatch):
    """B1: a lifeline drop that disconnects mid-discovery also invalidates the attach."""
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    entered = threading.Event()
    release = threading.Event()
    pollers: list = []

    class BlockingDiscoveryWireless(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.residuals = {"radio0": [0]}

        def discover_existing_vifs(self) -> dict[str, list[int]]:
            entered.set()
            assert release.wait(5.0)
            return super().discover_existing_vifs()

    class RecordingVifPoller(session_mod._VifPoller):
        def __init__(self, session, indices) -> None:
            super().__init__(session, indices)
            pollers.append(self)

    class RecordingWiredPoller(session_mod._WiredPoller):
        def __init__(self, session) -> None:
            super().__init__(session)
            pollers.append(self)

    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    monkeypatch.setattr(session_mod, "WirelessManager", BlockingDiscoveryWireless)
    monkeypatch.setattr(session_mod, "WiredManager", _ResidualWired)
    monkeypatch.setattr(session_mod, "_VifPoller", RecordingVifPoller)
    monkeypatch.setattr(session_mod, "_WiredPoller", RecordingWiredPoller)
    online = {"ok": True}
    fleet = FleetManager(events, jobs, store, probe=lambda host: online["ok"])
    session = fleet.session(a)

    fleet.lifeline_tick(now=100.0)  # starts an auto-connect that blocks in discovery
    assert entered.wait(2.0), "auto-connect never reached discovery"
    first_job = fleet._connect_jobs[a]
    assert first_job.state == "running" and session.manager is not None

    online["ok"] = False
    fleet.lifeline_tick(110.0)  # drop branch: session.disconnect() mid-discovery
    assert session.manager is None
    release.set()
    wait_done(first_job)

    assert first_job.state == "done"  # late success ignored, not an error
    assert session.manager is None and session.wired_manager is None
    assert session.simulations == {}
    assert session._poller is None and session._wired_poller is None
    assert pollers == []
    # Same as the manual-disconnect case: the aborted attach leaves no stale
    # vif_indices / next_vif_index on the disconnected session.
    assert session.vif_indices == {}
    assert session.next_vif_index == 0
    assert session.state_snapshot()["vif_indices"] == {}

    # When the device comes back the lifeline reconnects cleanly (a fresh
    # connect job captures the new generation).
    online["ok"] = True
    fleet.lifeline_tick(125.0)
    reconnect_job = fleet._connect_jobs.get(a)
    assert reconnect_job is not None and reconnect_job is not first_job
    wait_done(reconnect_job)
    assert session.manager is not None
    assert session.wired_manager is not None
    assert session.simulations != {}
    assert len(pollers) >= 1  # the fresh connect did attach its pollers


def test_disconnect_refused_during_removal_cleanup_wired_still_cleaned(tmp_path, monkeypatch):
    """B2: disconnect during removal cleanup is refused and wired cleanup still runs."""
    events = EventBus()
    jobs = JobManager(events)
    store = make_store(tmp_path)
    a = store.add("10.0.0.1", "root", "pw", name="alpha").id
    entered = threading.Event()
    release = threading.Event()

    class BlockingCleanupWireless(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.residuals = {"radio0": [0]}

        def cleanup_all_vifs(self) -> None:
            entered.set()
            assert release.wait(5.0)
            super().cleanup_all_vifs()

    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    monkeypatch.setattr(session_mod, "WirelessManager", BlockingCleanupWireless)
    monkeypatch.setattr(session_mod, "WiredManager", _ResidualWired)
    fleet = FleetManager(events, jobs, store, probe=lambda host: True)
    session = fleet.session(a)
    manager = BlockingCleanupWireless()
    session._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    wired = session.wired_manager
    assert wired is not None
    assert session.vif_indices == {"radio0": [0]}

    remove_job = fleet.remove_device(a)
    assert entered.wait(2.0), "removal never entered cleanup_all_vifs"
    with pytest.raises(FleetError, match="already being removed"):
        fleet.disconnect_device(a)
    # Refused before touching the session: cleanup still owns the live state.
    assert session.manager is manager and session.wired_manager is wired

    release.set()
    wait_done(remove_job)
    assert remove_job.state == "done", remove_job.error
    assert manager.cleanup_calls == 1
    assert wired.cleanup_calls == 1
    assert store.get(a) is None and a not in fleet.scope()


def test_cleanup_snapshot_still_cleans_wired_after_direct_disconnect(monkeypatch):
    """B2: even a direct state clear mid-cleanup cannot skip the snapshot's wired cleanup."""
    entered = threading.Event()
    release = threading.Event()

    class BlockingCleanupWireless(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.residuals = {"radio0": [0]}

        def cleanup_all_vifs(self) -> None:
            entered.set()
            assert release.wait(5.0)
            super().cleanup_all_vifs()

    s = make_real_session(monkeypatch)
    monkeypatch.setattr(session_mod, "WirelessManager", BlockingCleanupWireless)
    monkeypatch.setattr(session_mod, "WiredManager", _ResidualWired)
    manager = BlockingCleanupWireless()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    wired = s.wired_manager
    assert wired is not None
    errors: list[BaseException] = []

    def run_cleanup() -> None:
        try:
            s.cleanup_for_removal()
        except BaseException as exc:  # noqa: BLE001 - surfaced via assertion below
            errors.append(exc)

    worker = threading.Thread(target=run_cleanup, daemon=True)
    worker.start()
    assert entered.wait(2.0)
    s.disconnect()  # clears manager / wired_manager while cleanup_all_vifs is blocked
    assert s.manager is None and s.wired_manager is None
    release.set()
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert errors == []
    assert manager.cleanup_calls == 1
    assert wired.cleanup_calls == 1


def test_duplicate_remove_is_refused_while_removal_in_progress(world):
    """M10: a second remove while one is in flight is rejected, not double-run."""
    fleet, fake_session = world.fleet, world.fake_a
    fake_session.hold_connect = True
    connect_job = fleet.connect_device(world.a)
    assert connect_job.state == "running"
    remove_job = fleet.remove_device(world.a)
    assert wait_for(lambda: remove_job.state == "running", timeout=2.0)
    # Synchronously marked at submit, so the duplicate is refused immediately.
    assert world.a in fleet._removing
    with pytest.raises(FleetError, match="already being removed"):
        fleet.remove_device(world.a)
    assert world.store.get(world.a) is not None
    assert world.a in fleet._removing

    connect_job.state = "error"
    connect_job.error = {"message": "connect failed"}
    wait_done(remove_job)
    assert remove_job.state == "done" and remove_job.result == {"removed": world.a}
    assert world.a not in fleet._removing
    assert world.store.get(world.a) is None


def test_refresh_online_publishes_fleet_when_online_flag_flips(world):
    """B5: the cache diff emits a fleet event so clients reconcile liveness."""
    fleet, published = world.fleet, world.published
    published.clear()
    fleet.refresh_online()
    # First probe changes unknown (False) -> True for both devices.
    assert [e for e in published if e["type"] == "fleet"] == [{"type": "fleet"}]

    published.clear()
    fleet.refresh_online()  # unchanged -> no event
    assert [e for e in published if e["type"] == "fleet"] == []

    world.probe_result["online"] = False
    fleet.refresh_online()  # True -> False flip
    assert [e for e in published if e["type"] == "fleet"] == [{"type": "fleet"}]

    published.clear()
    fleet.refresh_online()  # still False -> no event
    assert [e for e in published if e["type"] == "fleet"] == []

    world.probe_result["online"] = True
    fleet.refresh_online()  # False -> True flip
    assert [e for e in published if e["type"] == "fleet"] == [{"type": "fleet"}]


def test_job_manager_caps_terminal_jobs_by_completion_order(monkeypatch):
    """M9: terminal history is bounded by completion order; active jobs are never evicted."""
    monkeypatch.setattr(jobs_mod, "MAX_TERMINAL_JOBS", 3)
    events = EventBus()
    manager = JobManager(events)
    gate = threading.Event()
    blocked = manager.submit("blocked", lambda _job: gate.wait(5.0) and "ok")
    assert wait_for(lambda: blocked.state == "running", timeout=2.0)
    fast_jobs = []
    for index in range(6):
        job = manager.submit("fast", lambda _job, index=index: index)
        wait_done(job)
        fast_jobs.append(job)
    # Job.state flips to done just before _prune_terminal runs; wait for it.
    assert wait_for(lambda: len(manager._jobs) == 4, timeout=2.0)
    with manager._lock:
        keys = list(manager._jobs)
    assert len(keys) == 4  # 1 active + 3 newest terminal
    assert blocked.id in keys  # active job never evicted
    assert [job.id for job in fast_jobs[-3:]] == [job_id for job_id in keys if job_id != blocked.id]
    assert fast_jobs[0].id not in keys and manager.get(fast_jobs[0].id) is None

    gate.set()
    wait_done(blocked)
    assert blocked.state == "done"
    assert wait_for(lambda: len(manager._jobs) == 3, timeout=2.0)
    with manager._lock:
        keys = list(manager._jobs)
    assert len(keys) == 3  # all terminal: the earliest-COMPLETED job goes
    # The long-running job was the oldest submission but finished last, so its
    # history entry must survive: a GET /api/jobs/{id} right after completion
    # (or the next prune) still finds it.
    assert blocked.id in keys
    assert manager.get(blocked.id) is blocked
    assert manager.get(blocked.id).snapshot()["state"] == "done"
    assert [job.id for job in fast_jobs[-2:]] == [job_id for job_id in keys if job_id != blocked.id]
    assert fast_jobs[-3].id not in keys and manager.get(fast_jobs[-3].id) is None


def test_fanout_error_entries_include_session_error_code(world):
    """M15: per-device fan-out failures carry the SessionError.code when present."""

    def fn(session):
        if session.device_id == world.b:
            raise SessionError("device is busy", code="busy")
        return "ok"

    job = world.fleet.fanout("probe_fan", fn)
    wait_done(job)
    per_device = job.result["per_device"]
    assert per_device[world.a]["state"] == "done"
    assert per_device[world.a].get("code") is None
    assert per_device[world.b]["state"] == "error"
    assert per_device[world.b]["code"] == "busy"
    assert "device is busy" in per_device[world.b]["error"]


def test_monitor_store_is_installed_on_existing_and_later_sessions(world, tmp_path):
    from bpi_vif_manager.webapp.monitor import MonitorSampler, MonitorStore

    store = MonitorStore(tmp_path / "monitor.sqlite")
    sampler = MonitorSampler(world.fleet, store)
    try:
        existing = world.fake_a
        world.fleet.attach_monitor(store, sampler)
        assert existing.report_store is store
        later = world.fleet.session(world.b)
        assert later.report_store is store
    finally:
        store.close()
