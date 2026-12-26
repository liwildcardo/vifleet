"""Task 3 tests: simulation REST routes, target resolution, log keys."""

from __future__ import annotations

import time

import pytest

from bpi_vif_manager.models import WiredClientStatus
from bpi_vif_manager.webapp.session import SessionError
from tests.test_web_api import make_client as _web_make_client
from tests.test_web_api import wait_job
from tests.test_web_simulation import FakeSsh, poll_output
from tests.web_fakes import FakeWirelessManager

# The device fixed by make_client(); every device-level URL below is built from
# it. Global routes (/api/jobs, /api/events, /api/language, ...) stay unprefixed.
BASE = ""


def make_client(monkeypatch, tmp_path):
    """Wrap test_web_api.make_client and pick up the device id it fixed."""
    global BASE
    client = _web_make_client(monkeypatch, tmp_path)
    BASE = client.base_url_under_test  # type: ignore[attr-defined]
    return client


# Every session that connected during a test is registered here so the
# teardown can kill its simulation poll thread even after monkeypatch
# reverts (otherwise leaked threads run real ssh every 2 s for the rest
# of the suite).
_sessions: list = []


@pytest.fixture(autouse=True)
def _stop_simulations_after_test():
    yield
    for s in _sessions:
        # Both sessions: wired via the compat alias, wireless when present.
        for sim in (s.simulation, getattr(s, "wireless_simulation", None)):
            if sim is not None and sim.running:
                sim._running = False  # bypass ssh: deterministic thread death
                sim._wake.set()
                if sim._thread is not None:
                    sim._thread.join(timeout=5)
    _sessions.clear()


def connect(client) -> None:
    body = client.post(f"{BASE}/connect").json()
    assert body["ok"]
    for _ in range(200):
        if client.get(f"{BASE}/state").json()["data"]["connected"]:
            _sessions.append(client.session_under_test)
            return
        time.sleep(0.01)
    raise AssertionError("not connected")


def use_fake_ssh(monkeypatch):
    fs = FakeSsh()
    monkeypatch.setattr("bpi_vif_manager.webapp.simulation.ssh_exec", fs)
    return fs


def give_wired_clients(client, specs):
    s = client.session_under_test
    s.wired_manager.statuses = [
        WiredClientStatus(index=i, macaddr="02:00:00:00:00:01", vlan_id=None, ip_address=ip)
        for i, ip in specs
    ]


def give_wireless_clients(client, specs):
    """Associate wireless clients: specs = [(index, ip)] with resolvable netdevs."""
    s = client.session_under_test
    s.vif_indices = {"radio0": [i for i, _ in specs]}
    wm = s.manager
    wm.associated = {i: True for i, _ in specs}
    wm.iface_statuses = {f"vif{i}_net": {"up": True, "ip": ip} for i, ip in specs}
    wm.get_vif_netdevs = lambda: {i: f"phy1-sta{i}" for i, _ in specs}  # type: ignore[method-assign]


SIM_URL = "http://mirror/f"


def sim_start(client, **extra):
    payload = {"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"}
    payload.update(extra)
    return client.post(f"{BASE}/simulation/start", json=payload).json()


def test_start_all_resolves_targets(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2"), (1, ""), (2, "10.0.0.4")])
    body = client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    ).json()
    assert body["ok"]
    assert body["data"]["started"] == 2
    assert body["data"]["skipped"] == 1


def test_start_while_running_rejected(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    payload = {"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"}
    assert client.post(f"{BASE}/simulation/start", json=payload).json()["ok"]
    second = client.post(f"{BASE}/simulation/start", json=payload).json()
    assert second["ok"] is False
    assert second["error"]["code"] == "sim_busy"


def test_unknown_type_rejected(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    body = client.post(
        f"{BASE}/simulation/start",
        json={"type": "video", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    ).json()
    assert body["ok"] is False
    assert body["error"]["code"] == "sim_unknown_type"


def test_simulation_status_endpoint(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    status = client.get(f"{BASE}/simulation/status").json()["data"]
    assert status == {"running": False, "rows": [], "stop_error": None}
    client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    )
    status = client.get(f"{BASE}/simulation/status").json()["data"]
    assert status["running"] is True
    row = status["rows"][0]
    assert set(row) == {"index", "iface", "mac", "ip", "state", "bytes", "speed_bps"}
    assert row["iface"] == "wcl0"
    assert row["mac"] == "02:00:00:00:00:01"
    assert row["state"] == "running"
    fake.poll_output = poll_output({"wcl0": 10}, {0: 0})
    client.session_under_test.simulation._tick(now=100.0)
    status = client.get(f"{BASE}/simulation/status").json()["data"]
    assert status["running"] is False
    assert status["rows"][0]["state"] == "success"


def test_sim_started_log_in_history(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    )
    texts = [e["text"] for e in client.session_under_test.events.history()]
    assert any("Simulation started" in t for t in texts)


def test_stop_endpoint(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2"), (1, "10.0.0.3")])
    client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    )
    body = client.post(f"{BASE}/simulation/stop").json()
    assert body["ok"] and body["data"]["stopped"] == 2
    assert any("kill" in c and "/tmp/bpi-sim-wired-pids" in c for c in fake.calls)


def test_internal_error_returns_envelope(monkeypatch, tmp_path):
    """Unexpected SSH failures must not surface as bare HTTP 500."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    fake.fail_launch = True
    give_wired_clients(client, [(0, "10.0.0.2")])
    body = client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    ).json()
    assert body["ok"] is False
    assert body["error"]["message"]


def test_reconnect_stops_running_simulation(monkeypatch, tmp_path):
    """A second _on_connected (LAN-IP-change success path) must stop the old
    simulation before replacing it — otherwise its poll thread and device
    downloads become unstoppable while it keeps publishing phantom progress."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    )
    s = client.session_under_test
    old = s.simulation
    assert old is not None and old.running
    m2 = FakeWirelessManager()
    s._on_connected(m2, m2.get_radios(), "h2", "root", "pw")
    assert old.running is False  # stopped, not orphaned
    assert s.simulation is not old  # replaced by a fresh idle instance
    assert s.simulation.running is False


def test_lan_ip_refused_while_simulation_running(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    )
    s = client.session_under_test
    with pytest.raises(SessionError, match="Stop capture"):
        s.apply_lan_ip("10.9.9.9")


def test_last_host_persisted_and_returned(monkeypatch, tmp_path):
    """The last-entered BPi address is remembered (feedback #1)."""
    from bpi_vif_manager.webapp import i18n as web_i18n

    client = make_client(monkeypatch, tmp_path)
    # Connect uses the stored credentials: point the device record at the new
    # address first, then connect without a request body.
    patched = client.patch(BASE, json={"host": "192.168.199.1"}).json()
    assert patched["ok"], patched
    body = client.post(f"{BASE}/connect").json()
    wait_job(client, body["data"]["job_id"])
    state = client.get(f"{BASE}/state").json()["data"]
    assert state["last_host"] == "192.168.199.1"
    # persisted: a fresh session instance reads it back from the config file
    assert web_i18n.load_last_host() == "192.168.199.1"


def test_delete_finished_row(monkeypatch, tmp_path):
    """Terminal rows can be removed from the progress table (feedback #2)."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    )
    fake.poll_output = poll_output({"wcl0": 10}, {0: 0})
    client.session_under_test.simulation._tick(now=100.0)  # -> success
    body = client.post(f"{BASE}/simulation/row/delete", json={"index": 0}).json()
    assert body["ok"] and body["data"]["deleted"] is True
    assert client.get(f"{BASE}/simulation/status").json()["data"]["rows"] == []


def test_delete_running_row_refused(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    )
    body = client.post(f"{BASE}/simulation/row/delete", json={"index": 0}).json()
    assert body["ok"] and body["data"]["deleted"] is False
    assert len(client.get(f"{BASE}/simulation/status").json()["data"]["rows"]) == 1


def test_simulation_start_ensures_policy_routes(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    body = client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    ).json()
    assert body["ok"]
    s = client.session_under_test
    assert s.wired_manager.policy_route_calls == 1  # wired pre-flight ran
    assert s.manager.policy_route_calls == 0  # wireless pre-flight untouched


def test_simulation_start_survives_policy_route_error(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    wm = client.session_under_test.wired_manager
    wm.policy_route_error = RuntimeError("boom")
    give_wired_clients(client, [(0, "10.0.0.2")])
    body = client.post(
        f"{BASE}/simulation/start",
        json={"type": "download", "url": SIM_URL, "rate_limit_mbps": 1, "indices": "all"},
    ).json()
    assert body["ok"]
    assert wm.policy_route_calls == 1


@pytest.mark.parametrize("client_type", ["wired", "wireless"])
def test_start_with_url_pool_uses_continuous_simulation(monkeypatch, tmp_path, client_type):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    if client_type == "wired":
        give_wired_clients(client, [(0, "10.0.0.2")])
    else:
        give_wireless_clients(client, [(0, "10.0.1.2")])
    urls = ["https://a.test/file-a", "https://b.test/file-b"]

    body = sim_start(client, client_type=client_type, url="", urls=urls)

    assert body["ok"] and body["data"]["started"] == 1
    sim = client.session_under_test.simulations[client_type]
    assert sim._continuous is True
    assert sim._urls == tuple(urls)
    launch = next(call for call in fake.calls if "--interface" in call)
    assert all(url in launch for url in urls)
    assert (
        client.get(f"{BASE}/simulation/status", params={"client_type": client_type}).json()["data"][
            "rows"
        ][0]["completed_downloads"]
        == 0
    )


def test_start_rejects_empty_url_and_pool_without_launching(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])

    body = sim_start(client, url="", urls=[])

    assert body["ok"] is False
    assert body["error"]["code"] == "sim_url_required"
    assert not any("--interface" in call for call in fake.calls)


def test_continuous_capacity_error_is_exposed_to_client(monkeypatch, tmp_path):
    from bpi_vif_manager.webapp import simulation as simulation_module

    monkeypatch.setattr(simulation_module, "MAX_CONCURRENT", 1)
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2"), (1, "10.0.0.3")])

    body = sim_start(client, url="", urls=["https://a.test/file"])

    assert body["ok"] is False
    assert body["error"]["code"] == "sim_capacity_exhausted"
    assert not any("--interface" in call for call in fake.calls)


# ---------------------------------------------------------------------------
# Target resolution (Task 2): wireless eligibility + wired compatibility
# ---------------------------------------------------------------------------


def test_sim_targets_wireless_requires_association_ip_and_netdev(monkeypatch, tmp_path):
    """`sim_targets("wireless", "all")` resolves real payloads only for
    clients that are RF associated, hold a valid IPv4 lease and resolve to
    a netdev. Ineligible clients come back with an empty ``ip`` so the
    runner counts them as skipped (spec §5.2) and never launches them;
    non-existent clients are dropped entirely."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    s = client.session_under_test
    s.vif_indices = {"radio0": [0, 1, 2, 3, 4, 5]}
    wm = s.manager
    wm.associated = {0: True, 1: True, 2: False, 3: True, 4: True, 5: True}
    wm.iface_statuses = {
        "vif0_net": {"up": True, "ip": "10.0.1.2"},  # eligible
        "vif1_net": {"up": True, "ip": ""},  # associated but no lease
        "vif2_net": {"up": True, "ip": "10.0.1.4"},  # has IP but unassociated
        "vif3_net": {"up": True, "ip": "10.0.1.5"},  # associated + IP, no netdev
        "vif4_net": {"up": True, "ip": "not-an-ip"},  # lease value is not IPv4
        "vif5_net": {"up": True, "ip": "10.0.1.6"},  # UCI config gone (status None)
    }
    netdevs = {0: "phy1-sta0", 1: "phy1-sta1", 2: "phy1-sta2", 4: "phy1-sta4", 5: "phy1-sta5"}
    netdev_calls: list[int] = []
    status_calls: list[int] = []

    def fake_netdevs():
        netdev_calls.append(1)
        return dict(netdevs)

    wm.get_vif_netdevs = fake_netdevs  # type: ignore[method-assign]
    real_status = wm.get_vif_status

    def fake_status(idx):
        status_calls.append(idx)
        return None if idx == 5 else real_status(idx)

    wm.get_vif_status = fake_status  # type: ignore[method-assign]

    targets = s.sim_targets("wireless", "all")

    # Eligible client keeps its real ip/mac/netdev; ineligible ones are
    # passed through with an empty ip (counted skipped, never launched);
    # the status-None client (5) is absent entirely.
    assert [(t.index, t.iface, t.ip, t.mac) for t in targets] == [
        (0, "phy1-sta0", "10.0.1.2", "02:00:00:00:00:01"),
        (1, "phy1-sta1", "", ""),
        (2, "phy1-sta2", "", ""),
        (3, "", "", ""),
        (4, "phy1-sta4", "", ""),
    ]
    assert len(netdev_calls) == 1  # one dump per resolution
    # The uncached UCI status RPC runs only for eligible clients: 0 passes
    # the eligibility gate, 5 passes it but has no config left. Ineligible
    # 1-4 must never trigger it.
    assert status_calls == [0, 5]


def test_sim_targets_wireless_explicit_list_filters_by_index(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    s = client.session_under_test
    s.vif_indices = {"radio0": [0, 1]}
    wm = s.manager
    wm.associated = {0: True, 1: True}
    wm.iface_statuses = {
        "vif0_net": {"up": True, "ip": "10.0.1.2"},
        "vif1_net": {"up": True, "ip": ""},  # no lease: passed through with empty ip
    }
    wm.get_vif_netdevs = lambda: {0: "phy1-sta0", 1: "phy1-sta1"}  # type: ignore[method-assign]

    targets = s.sim_targets("wireless", [1, 0])

    assert [(t.index, t.iface, t.ip) for t in targets] == [
        (0, "phy1-sta0", "10.0.1.2"),
        (1, "phy1-sta1", ""),
    ]


def test_sim_targets_wired_resolution_unchanged(monkeypatch, tmp_path):
    """Wired keeps its exact semantics: wclN iface, no-IP clients kept
    (the runner counts them as skipped), list selects by index."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    give_wired_clients(client, [(0, "10.0.0.2"), (1, "")])
    s = client.session_under_test

    all_targets = s.sim_targets("wired", "all")
    assert [(t.index, t.iface, t.ip, t.mac) for t in all_targets] == [
        (0, "wcl0", "10.0.0.2", "02:00:00:00:00:01"),
        (1, "wcl1", "", "02:00:00:00:00:01"),
    ]

    picked = s.sim_targets("wired", [1])
    assert [(t.index, t.iface, t.ip) for t in picked] == [(1, "wcl1", "")]


def test_sim_targets_rejects_unknown_client_type(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    with pytest.raises(SessionError):
        client.session_under_test.sim_targets("wifi", "all")


def test_sim_targets_wireless_requires_connection(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    with pytest.raises(SessionError, match="Not connected"):
        client.session_under_test.sim_targets("wireless", "all")


# ---------------------------------------------------------------------------
# Task 3: independent wired/wireless sessions + client_type-scoped API
# ---------------------------------------------------------------------------


def test_start_defaults_to_wired_session(monkeypatch, tmp_path):
    """An old payload without client_type drives the wired session only."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    give_wireless_clients(client, [(0, "10.0.1.2")])
    body = sim_start(client)
    assert body["ok"] and body["data"]["started"] == 1
    s = client.session_under_test
    assert s.wired_simulation.running is True
    assert s.wireless_simulation.running is False


def test_start_wireless_dispatches_to_wireless_session(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wireless_clients(client, [(0, "10.0.1.2")])
    body = sim_start(client, client_type="wireless")
    assert body["ok"] and body["data"]["started"] == 1
    s = client.session_under_test
    assert s.wireless_simulation.running is True
    assert s.wired_simulation.running is False


def test_stop_is_scoped_to_one_client_type(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    give_wireless_clients(client, [(0, "10.0.1.2")])
    assert sim_start(client, client_type="wired")["ok"]
    assert sim_start(client, client_type="wireless")["ok"]
    s = client.session_under_test
    assert s.wired_simulation.running and s.wireless_simulation.running

    body = client.post(f"{BASE}/simulation/stop", json={"client_type": "wired"}).json()
    assert body["ok"] and body["data"]["stopped"] == 1
    assert s.wired_simulation.running is False
    assert s.wireless_simulation.running is True  # untouched

    body = client.post(f"{BASE}/simulation/stop", json={"client_type": "wireless"}).json()
    assert body["ok"] and body["data"]["stopped"] == 1
    assert s.wireless_simulation.running is False


def test_stop_without_body_stops_wired_only(monkeypatch, tmp_path):
    """Old clients post /api/simulation/stop with no body: default = wired."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    give_wireless_clients(client, [(0, "10.0.1.2")])
    assert sim_start(client, client_type="wired")["ok"]
    assert sim_start(client, client_type="wireless")["ok"]
    s = client.session_under_test
    body = client.post(f"{BASE}/simulation/stop").json()
    assert body["ok"] and body["data"]["stopped"] == 1
    assert s.wired_simulation.running is False
    assert s.wireless_simulation.running is True


def test_status_scoped_by_client_type(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    give_wireless_clients(client, [(0, "10.0.1.2")])
    assert sim_start(client, client_type="wired")["ok"]
    assert sim_start(client, client_type="wireless")["ok"]

    wireless = client.get(f"{BASE}/simulation/status", params={"client_type": "wireless"}).json()[
        "data"
    ]
    assert wireless["running"] is True
    assert {r["iface"] for r in wireless["rows"]} == {"phy1-sta0"}

    wired = client.get(f"{BASE}/simulation/status").json()["data"]  # default = wired
    assert wired["running"] is True
    assert {r["iface"] for r in wired["rows"]} == {"wcl0"}


def test_row_delete_scoped_by_client_type(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    fake = use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    give_wireless_clients(client, [(0, "10.0.1.2")])
    assert sim_start(client, client_type="wired")["ok"]
    assert sim_start(client, client_type="wireless")["ok"]
    s = client.session_under_test
    fake.poll_output = poll_output({"wcl0": 10, "phy1-sta0": 10}, {0: 0})
    s.wired_simulation._tick(now=100.0)  # both runs reach success
    s.wireless_simulation._tick(now=100.0)

    body = client.post(
        f"{BASE}/simulation/row/delete", json={"index": 0, "client_type": "wired"}
    ).json()
    assert body["ok"] and body["data"]["deleted"] is True

    wired = client.get(f"{BASE}/simulation/status", params={"client_type": "wired"}).json()["data"]
    assert wired["rows"] == []
    wireless = client.get(f"{BASE}/simulation/status", params={"client_type": "wireless"}).json()[
        "data"
    ]
    assert [r["iface"] for r in wireless["rows"]] == ["phy1-sta0"]  # untouched


def test_wireless_start_ensures_wireless_policy_routes(monkeypatch, tmp_path):
    """Wireless starts pre-flight the WirelessManager routes (table 2000+N),
    never the wired manager's."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wireless_clients(client, [(0, "10.0.1.2")])
    body = sim_start(client, client_type="wireless")
    assert body["ok"] and body["data"]["started"] == 1
    s = client.session_under_test
    assert s.manager.policy_route_calls == 1
    assert s.wired_manager.policy_route_calls == 0


def test_wireless_start_survives_policy_route_error(monkeypatch, tmp_path):
    """A failing pre-flight only warns: it must never block the start."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    wm = client.session_under_test.manager
    wm.policy_route_error = RuntimeError("boom")
    give_wireless_clients(client, [(0, "10.0.1.2")])
    body = sim_start(client, client_type="wireless")
    assert body["ok"] and body["data"]["started"] == 1
    assert wm.policy_route_calls == 1


def test_sim_progress_events_carry_client_type(monkeypatch, tmp_path):
    """Both sessions publish sim-progress on the shared bus, each event
    tagged with its own client_type (SSE panels filter on it)."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    give_wireless_clients(client, [(0, "10.0.1.2")])
    s = client.session_under_test
    # History replays log events only; sim-progress reaches SSE subscribers
    # through publish — observe exactly what the stream would deliver.
    published: list[dict] = []
    original = s.events.publish

    def spy(event):
        published.append(event)
        return original(event)

    s.events.publish = spy  # type: ignore[method-assign]
    assert sim_start(client, client_type="wired")["ok"]
    assert sim_start(client, client_type="wireless")["ok"]
    progress = [e for e in published if e.get("type") == "sim-progress"]
    assert progress, "both sessions publish progress on the shared event bus"
    wired_events = [e for e in progress if e["client_type"] == "wired"]
    wireless_events = [e for e in progress if e["client_type"] == "wireless"]
    assert wired_events and wireless_events
    assert wired_events[-1]["running"] is True
    assert wireless_events[-1]["running"] is True


def test_reconnect_stops_both_simulations(monkeypatch, tmp_path):
    """A second _on_connected (LAN-IP-change success path) must stop BOTH
    old sessions before replacing them — no orphaned poll thread or
    phantom progress from either client type."""
    client = make_client(monkeypatch, tmp_path)
    connect(client)
    use_fake_ssh(monkeypatch)
    give_wired_clients(client, [(0, "10.0.0.2")])
    give_wireless_clients(client, [(0, "10.0.1.2")])
    assert sim_start(client, client_type="wired")["ok"]
    assert sim_start(client, client_type="wireless")["ok"]
    s = client.session_under_test
    old_wired, old_wireless = s.wired_simulation, s.wireless_simulation
    assert old_wired.running and old_wireless.running
    m2 = FakeWirelessManager()
    s._on_connected(m2, m2.get_radios(), "h2", "root", "pw")
    assert old_wired.running is False
    assert old_wireless.running is False
    assert s.wired_simulation is not old_wired
    assert s.wireless_simulation is not old_wireless
