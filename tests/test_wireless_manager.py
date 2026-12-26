import json
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from subprocess import CompletedProcess, TimeoutExpired
from threading import Thread
from unittest.mock import MagicMock

import pytest

from bpi_vif_manager.models import VifConfig
from bpi_vif_manager.ubus_client import UbusClient
from bpi_vif_manager.wireless_manager import WirelessManager


class WmUbusHandler(BaseHTTPRequestHandler):
    """Fake ubus with UCI/iwinfo/rc support (ubus HTTP API format)."""

    received_calls: list[tuple[str, dict]] = []  # (obj.method, params)

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        method = body.get("method", "")
        params = body.get("params", [])
        req_id = body["id"]

        if method != "call" or len(params) < 3:
            self._ok(req_id, {})
            return

        obj = params[1]
        obj_method = params[2]
        obj_params = params[3] if len(params) > 3 else {}
        full_method = f"{obj}.{obj_method}"
        WmUbusHandler.received_calls.append((full_method, obj_params))

        if obj == "session" and obj_method == "login":
            self._ok(req_id, {"ubus_rpc_session": "tok_1"})

        elif obj == "uci" and obj_method == "get":
            cfg = obj_params.get("config", "")
            section = obj_params.get("section", "")
            if cfg == "wireless" and not section:
                self._ok(
                    req_id,
                    {
                        "values": {
                            "radio0": {
                                ".name": "radio0",
                                ".type": "wifi-device",
                                "type": "mac80211",
                                "path": "platform/soc/18000000.wifi",
                                "band": "2g",
                                "channel": "1",
                                "htmode": "HE20",
                                "country": "CN",
                            },
                            "default_radio0": {
                                ".name": "default_radio0",
                                ".type": "wifi-iface",
                                "device": "radio0",
                                "mode": "ap",
                                "ssid": "ImmortalWrt",
                            },
                            "radio1": {
                                ".name": "radio1",
                                ".type": "wifi-device",
                                "type": "mac80211",
                                "path": "platform/soc/18000000.wifi+1",
                                "band": "5g",
                                "channel": "36",
                                "htmode": "HE80",
                                "country": "CN",
                            },
                            "default_radio1": {
                                ".name": "default_radio1",
                                ".type": "wifi-iface",
                                "device": "radio1",
                                "mode": "ap",
                                "ssid": "ImmortalWrt",
                            },
                            "vif_0": {
                                ".name": "vif_0",
                                ".type": "wifi-iface",
                                "device": "radio0",
                                "mode": "sta",
                                "ssid": "TestSSID",
                                "bssid": "AA:BB:CC:DD:EE:01",
                                "macaddr": "02:AB:CD:EF:01:02",
                                "disabled": "0",
                            },
                        }
                    },
                )
            else:
                self._ok(req_id, {})

        elif obj == "uci" and obj_method in ("add", "set", "delete", "commit"):
            self._ok(req_id, {})

        elif obj == "iwinfo" and obj_method == "scan":
            self._ok(
                req_id,
                {
                    "results": [
                        {
                            "ssid": "HomeAP",
                            "bssid": "AA:BB:CC:DD:EE:01",
                            "channel": 1,
                            "signal": -45,
                            "encryption": {"enabled": True, "auth_sae": True},
                            "frequency": 2412,
                        },
                        {
                            "ssid": "OfficeAP",
                            "bssid": "AA:BB:CC:DD:EE:02",
                            "channel": 6,
                            "signal": -62,
                            "encryption": {"enabled": True, "auth_sae": True},
                            "mhz": 2437,
                        },
                    ]
                },
            )

        elif obj == "rc" and obj_method == "init":
            self._ok(req_id, {})

        else:
            self._ok(req_id, {})

    def _ok(self, req_id, data):
        resp = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": [0, data]})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(resp.encode())

    def log_message(self, format, *args):
        pass


@pytest.fixture(autouse=True)
def wifi_reload_success(monkeypatch):
    calls: list[str] = []

    def ssh(host, username, cmd, timeout=0, **_kwargs):
        calls.append(cmd)
        return CompletedProcess([], 0, stdout="", stderr="")

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    return calls


@pytest.fixture
def wm_server():
    WmUbusHandler.received_calls.clear()
    server = HTTPServer(("127.0.0.1", 0), WmUbusHandler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture
def manager(wm_server) -> WirelessManager:
    host, port = wm_server.split(":")
    client = UbusClient(host=host, port=int(port))
    client.login("root", "testpass")
    return WirelessManager(client)


class TestGetRadios:
    def test_returns_two_radios(self, manager: WirelessManager):
        radios = manager.get_radios()
        assert len(radios) == 2
        assert radios[0].name == "radio0"
        assert radios[0].band == "2g"
        assert radios[0].channel == 1
        assert radios[1].name == "radio1"
        assert radios[1].band == "5g"


def test_configured_inventory_distinguishes_unavailable_partial_and_empty():
    client = MagicMock()
    client.uci_get.side_effect = [
        {"not_values": {}},
        {
            "values": {
                "vif_0": {
                    ".name": "vif_0",
                    ".type": "wifi-iface",
                    "device": "radio0",
                    "ssid": "lab",
                    "bssid": "AA:BB:CC:DD:EE:FF",
                    "macaddr": "02:00:00:00:00:0A",
                },
                "vif_1": {".name": "vif_1", ".type": "wifi-iface", "device": "radio0"},
            }
        },
        {"values": {}},
    ]
    wm = WirelessManager(client)
    assert wm.get_configured_clients() is None
    partial = wm.get_configured_clients()
    assert [(item.index, item.mac) for item in partial.identities] == [
        (0, "02:00:00:00:00:0a"),
        (1, ""),
    ]
    assert partial.complete is False
    empty = wm.get_configured_clients()
    assert empty.identities == [] and empty.complete is True


class TestScan:
    def test_scan_returns_ap_list(self, manager: WirelessManager):
        aps = manager.scan("radio0")
        assert len(aps) == 2
        assert aps[0].ssid == "HomeAP"
        assert aps[0].bssid == "AA:BB:CC:DD:EE:01"
        assert aps[0].signal == -45
        assert [ap.frequency for ap in aps] == [2412, 2437]


def _install_fast_scan_clock(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.monotonic", lambda: now[0])
    monkeypatch.setattr("bpi_vif_manager.wireless_manager.sleep", sleep, raising=False)
    monkeypatch.setattr("bpi_vif_manager.wireless_manager._SCAN_RETRY_WINDOW_S", 1.0, raising=False)
    monkeypatch.setattr(
        "bpi_vif_manager.wireless_manager._SCAN_RETRY_INTERVAL_S", 0.25, raising=False
    )


def test_scan_retries_transient_empty_results(monkeypatch):
    _install_fast_scan_clock(monkeypatch)
    client = MagicMock()
    client.call.side_effect = [
        {"results": []},
        {
            "results": [
                {
                    "ssid": "RecoveredAP",
                    "bssid": "AA:BB:CC:DD:EE:02",
                    "channel": 6,
                    "signal": -50,
                    "encryption": {"enabled": False},
                }
            ]
        },
    ]
    wm = WirelessManager(client)

    aps = wm.scan("radio0")

    assert [ap.ssid for ap in aps] == ["RecoveredAP"]
    assert client.call.call_count == 2


def test_scan_accepts_persistently_empty_results_after_bounded_retries(monkeypatch):
    _install_fast_scan_clock(monkeypatch)
    client = MagicMock()
    client.call.return_value = {"results": []}
    wm = WirelessManager(client)

    assert wm.scan("radio0") == []
    assert client.call.call_count == 5


@pytest.mark.parametrize("response", [{}, {"results": None}, {"results": {}}, []])
def test_scan_rejects_invalid_responses_instead_of_returning_zero_aps(monkeypatch, response):
    _install_fast_scan_clock(monkeypatch)
    client = MagicMock()
    client.call.return_value = response
    wm = WirelessManager(client)

    with pytest.raises(RuntimeError, match="usable data"):
        wm.scan("radio0")
    assert client.call.call_count == 5


class TestCreateVif:
    def test_create_vif_commits_and_restarts(self, manager: WirelessManager, wifi_reload_success):
        from bpi_vif_manager.models import VifConfig

        WmUbusHandler.received_calls.clear()
        cfg = VifConfig(
            index=0,
            radio_name="radio0",
            ssid="HomeAP",
            bssid="AA:BB:CC:DD:EE:01",
            encryption="sae-mixed",
            key="password",
            macaddr="02:AB:CD:EF:01:02",
        )
        manager.create_vif(cfg)
        methods = [m for m, _ in WmUbusHandler.received_calls]
        assert "uci.add" in methods
        assert "uci.commit" in methods
        assert "rc.init" not in methods
        assert wifi_reload_success == ["wifi reload"]


class TestDeleteVif:
    def test_delete_vif_commits_and_restarts(self, manager: WirelessManager, wifi_reload_success):
        WmUbusHandler.received_calls.clear()
        manager.delete_vif(0)
        methods = [m for m, _ in WmUbusHandler.received_calls]
        assert "uci.delete" in methods
        assert "uci.commit" in methods
        assert "rc.init" not in methods
        assert wifi_reload_success == ["wifi reload"]


def test_delete_vifs_removes_every_index_and_restarts_once(wifi_reload_success):
    client = MagicMock()
    wm = WirelessManager(client)
    wm.delete_vifs([0, 2])
    deleted_sections = [args[1] for args, _kwargs in client.uci_delete.call_args_list]
    assert "vif_0" in deleted_sections
    assert "vif_2" in deleted_sections
    assert "vif_1" not in deleted_sections
    assert client.uci_commit.call_count == 3
    client.call.assert_not_called()
    assert wifi_reload_success == ["wifi reload"]


def test_delete_vifs_removes_every_compatibility_profile(wifi_reload_success):
    client = MagicMock()
    wm = WirelessManager(client)
    wm._sta_profiles = {
        index: VifConfig(
            index=index,
            radio_name="radio1",
            ssid="home",
            bssid="AA:BB:CC:DD:EE:01",
            encryption="sae-mixed",
            key="password",
            macaddr=f"02:00:00:00:00:0{index}",
            compat_frequency=5220,
        )
        for index in (1, 2, 3)
    }

    wm.delete_vifs([1, 2, 3])

    assert wm._sta_profiles == {}


def test_restart_interface_bounces_interface_via_ssh(monkeypatch):
    calls: list[tuple[str, str, str]] = []

    def ssh(host, username, cmd, timeout=0):
        calls.append((host, username, cmd))
        return CompletedProcess([], 0)

    monkeypatch.setattr(
        "bpi_vif_manager.wireless_manager.ssh_exec",
        ssh,
    )
    client = MagicMock()
    client.host = "192.168.1.1"
    wm = WirelessManager(client, username="root")
    assert wm.restart_interface("vif0_net") is True
    assert calls == [("192.168.1.1", "root", "ifdown vif0_net && ifup vif0_net")]


def test_restart_interface_reports_ssh_failure(monkeypatch):
    def boom(host, username, cmd, timeout=0):
        raise RuntimeError("ssh down")

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", boom)
    wm = WirelessManager(MagicMock())
    assert wm.restart_interface("vif0_net") is False


def test_create_vif_uses_wifi_reload_when_wireless_init_service_is_missing(monkeypatch):
    from bpi_vif_manager.ubus_client import UbusError

    calls: list[tuple[str, str, str]] = []

    def ssh(host, username, cmd, timeout=0):
        calls.append((host, username, cmd))
        return CompletedProcess([], 0, stdout="", stderr="")

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    client = MagicMock()
    client.host = "192.168.199.1"
    client.call.side_effect = UbusError(4, "not found")
    wm = WirelessManager(client, username="root")
    cfg = VifConfig(
        index=0,
        radio_name="radio1",
        ssid="MixMesh",
        bssid="8C:86:DD:48:93:FA",
        encryption="sae-mixed",
        key="12345670",
        macaddr="02:00:00:00:00:01",
    )

    wm.create_vif(cfg)

    assert calls == [("192.168.199.1", "root", "wifi reload")]


def test_restart_wireless_falls_back_to_init_when_wifi_is_unavailable(monkeypatch):
    calls: list[str] = []

    def ssh(host, username, cmd, timeout=0):
        calls.append(cmd)
        return CompletedProcess([], 127, stdout="", stderr="wifi: not found")

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    client = MagicMock()
    client.host = "192.168.1.1"
    client.call.return_value = {}
    wm = WirelessManager(client, username="root")

    assert wm._restart_wireless() is True
    assert calls == ["wifi reload"]
    client.call.assert_called_once_with("rc", "init", {"name": "wireless", "action": "restart"})


def test_restart_wireless_does_not_hide_real_reload_failure(monkeypatch):
    def ssh(host, username, cmd, timeout=0):
        return CompletedProcess([], 1, stdout="", stderr="reload failed")

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    client = MagicMock()
    client.host = "192.168.199.1"
    client.call.return_value = {}
    wm = WirelessManager(client, username="root")

    assert wm._restart_wireless() is False
    client.call.assert_not_called()


def test_create_vif_reports_failure_when_reload_actually_fails(monkeypatch):
    from bpi_vif_manager.ubus_client import UbusError

    calls: list[str] = []

    def ssh(host, username, cmd, timeout=0):
        calls.append(cmd)
        return CompletedProcess([], 1, stdout="", stderr="reload failed")

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    client = MagicMock()
    client.host = "192.168.199.1"
    client.call.side_effect = UbusError(4, "not found")
    wm = WirelessManager(client, username="root")
    cfg = VifConfig(
        index=0,
        radio_name="radio1",
        ssid="MixMesh",
        bssid="8C:86:DD:48:93:FA",
        encryption="sae-mixed",
        key="12345670",
        macaddr="02:00:00:00:00:01",
    )

    with pytest.raises(RuntimeError, match="wireless restart did not complete"):
        wm.create_vif(cfg)
    assert calls == ["wifi reload"]
    client.call.assert_not_called()


def _create_confirmation_client(
    *,
    runtime_present: bool,
    config_present: bool = True,
    config_overrides: dict | None = None,
) -> MagicMock:
    client = MagicMock()
    client.host = "192.168.199.1"

    def uci_get(config, *_args):
        if config == "wireless" and config_present:
            entry = {
                ".name": "vif_7",
                ".type": "wifi-iface",
                "device": "radio1",
                "mode": "sta",
                "network": "vif7_net",
                "ssid": "MixMesh",
                "bssid": "8C:86:DD:48:93:FA",
                "encryption": "sae-mixed",
                "macaddr": "02:00:00:00:00:07",
                "disabled": "0",
            }
            entry.update(config_overrides or {})
            return {"values": {"vif_7": entry}}
        if config_present:
            return {"values": {}}
        raise RuntimeError("uci unavailable")

    def call(obj, method, _params=None):
        if (obj, method) != ("network.interface", "dump"):
            raise AssertionError(f"unexpected call: {obj}.{method}")
        interfaces = [{"interface": "vif7_net", "device": "phy1-sta7"}] if runtime_present else []
        return {"interface": interfaces}

    client.uci_get.side_effect = uci_get
    client.call.side_effect = call
    return client


def _confirmation_config() -> VifConfig:
    return VifConfig(
        index=7,
        radio_name="radio1",
        ssid="MixMesh",
        bssid="8C:86:DD:48:93:FA",
        encryption="sae-mixed",
        key="12345670",
        macaddr="02:00:00:00:00:07",
    )


def test_create_vif_accepts_confirmed_config_when_reload_times_out(monkeypatch, caplog):
    def ssh(host, username, cmd, timeout=0):
        if cmd.startswith("cat /sys/class/net/"):
            return CompletedProcess([], 0, stdout="02:00:00:00:00:07\n", stderr="")
        raise TimeoutExpired(cmd, timeout)

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    wm = WirelessManager(_create_confirmation_client(runtime_present=True), username="root")
    caplog.set_level("WARNING")

    wm.create_vif(_confirmation_config())

    assert wm._pending_config_change is False
    assert "creation was confirmed" in caplog.text
    assert "wireless restart did not complete" not in caplog.text


def test_create_vif_accepts_committed_config_before_runtime_netdev_appears(monkeypatch, caplog):
    def ssh(host, username, cmd, timeout=0):
        raise TimeoutExpired(cmd, timeout)

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    wm = WirelessManager(_create_confirmation_client(runtime_present=False), username="root")
    caplog.set_level("WARNING")

    wm.create_vif(_confirmation_config())

    assert wm._pending_config_change is False
    assert "continuing with association" in caplog.text


def test_create_vif_reports_unconfirmed_reload_when_config_cannot_be_read(monkeypatch):
    def ssh(host, username, cmd, timeout=0):
        raise TimeoutExpired(cmd, timeout)

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    wm = WirelessManager(
        _create_confirmation_client(runtime_present=False, config_present=False), username="root"
    )

    with pytest.raises(RuntimeError, match="wireless restart did not complete"):
        wm.create_vif(_confirmation_config())
    assert wm._pending_config_change is False
    assert wm._wireless_apply_pending is False


def test_create_vif_does_not_accept_stale_same_index_identity(monkeypatch):
    def ssh(host, username, cmd, timeout=0):
        raise TimeoutExpired(cmd, timeout)

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    client = _create_confirmation_client(
        runtime_present=True,
        config_overrides={"ssid": "SomeoneElse", "macaddr": "02:00:00:00:00:99"},
    )
    wm = WirelessManager(client, username="root")

    with pytest.raises(RuntimeError, match="wireless restart did not complete"):
        wm.create_vif(_confirmation_config())


def test_create_vif_requires_matching_netdev_mac_for_runtime_confirmation(monkeypatch, caplog):
    def ssh(host, username, cmd, timeout=0):
        if cmd == "wifi reload":
            raise TimeoutExpired(cmd, timeout)
        if cmd.startswith("cat /sys/class/net/"):
            return CompletedProcess([], 0, stdout="02:00:00:00:00:99\n", stderr="")
        raise AssertionError(f"unexpected ssh command: {cmd}")

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)
    wm = WirelessManager(_create_confirmation_client(runtime_present=True), username="root")
    caplog.set_level("WARNING")

    wm.create_vif(_confirmation_config())

    assert "continuing with association" in caplog.text
    assert "UCI and runtime" not in caplog.text


def test_compat_profile_error_survives_failed_rollback(monkeypatch):
    from bpi_vif_manager.sta_compat import StaProfileError

    client = MagicMock()
    wm = WirelessManager(client, username="root")
    cfg = _confirmation_config()
    cfg.compat_frequency = 5220
    monkeypatch.setattr(
        wm,
        "_apply_sta_profile",
        lambda _cfg: (_ for _ in ()).throw(StaProfileError("20 MHz apply failed")),
    )
    monkeypatch.setattr(
        wm,
        "delete_vifs",
        lambda _indices: (_ for _ in ()).throw(RuntimeError("rollback restart failed")),
    )

    with pytest.raises(StaProfileError) as raised:
        wm.create_vif(cfg)

    assert "20 MHz apply failed" in str(raised.value)
    assert "rollback restart failed" in str(raised.value)


def test_successful_create_marks_wireless_apply_pending(manager):
    cfg = VifConfig(
        index=7,
        radio_name="radio0",
        ssid="HomeAP",
        bssid="AA:BB:CC:DD:EE:01",
        encryption="sae-mixed",
        key="password",
        macaddr="02:00:00:00:00:07",
    )

    manager.create_vif(cfg)

    assert manager._wireless_apply_pending is True


def test_scan_waits_for_pending_netifd_apply_before_scanning(monkeypatch):
    _install_fast_scan_clock(monkeypatch)
    calls: list[tuple[str, str]] = []
    dump_count = [0]

    def call(obj, method, _params=None):
        calls.append((obj, method))
        if (obj, method) == ("network.interface", "dump"):
            dump_count[0] += 1
            return {
                "interface": [
                    {
                        "interface": "vif7_net",
                        "device": "phy1-sta7",
                        "pending": dump_count[0] == 1,
                    }
                ]
            }
        if (obj, method) == ("iwinfo", "scan"):
            return {
                "results": [
                    {
                        "ssid": "ReadyAP",
                        "bssid": "AA:BB:CC:DD:EE:07",
                        "channel": 1,
                        "signal": -40,
                        "encryption": {"enabled": False},
                    }
                ]
            }
        raise AssertionError(f"unexpected call: {obj}.{method}")

    client = MagicMock()
    client.call.side_effect = call
    wm = WirelessManager(client)
    wm._wireless_apply_pending = True

    aps = wm.scan("radio0")

    assert [ap.ssid for ap in aps] == ["ReadyAP"]
    assert calls[:3] == [
        ("network.interface", "dump"),
        ("network.interface", "dump"),
        ("iwinfo", "scan"),
    ]
    assert wm._wireless_apply_pending is False


class TestGetVifStatus:
    def test_returns_vif_status_for_existing_vif(self, manager: WirelessManager):
        status = manager.get_vif_status(0)
        assert status is not None
        assert status.index == 0
        assert status.radio_name == "radio0"
        assert status.ssid == "TestSSID"
        assert status.bssid == "AA:BB:CC:DD:EE:01"
        assert status.macaddr == "02:AB:CD:EF:01:02"

    def test_returns_none_for_nonexistent_vif(self, manager: WirelessManager):
        status = manager.get_vif_status(99)
        assert status is None


def test_set_lan_ip_writes_and_commits():
    client = MagicMock()
    client.uci_get.side_effect = [{"value": "192.168.1.1/24"}, {}]
    wm = WirelessManager(client)
    wm.set_lan_ip("192.168.100.1")
    client.uci_set.assert_called_once_with("network", "lan", {"ipaddr": ["192.168.100.1/24"]})
    client.uci_commit.assert_called_once_with("network")


def test_set_lan_ip_survives_missing_netmask():
    from bpi_vif_manager.ubus_client import UbusError

    client = MagicMock()
    client.uci_get.side_effect = [{"value": "192.168.1.1/24"}, UbusError(4, "not found")]
    wm = WirelessManager(client)
    wm.set_lan_ip("192.168.100.1")
    client.uci_set.assert_called_once_with("network", "lan", {"ipaddr": ["192.168.100.1/24"]})


def test_set_lan_ip_propagates_error():
    client = MagicMock()
    client.uci_get.side_effect = [{"value": "192.168.1.1/24"}, {}]
    client.uci_set.side_effect = RuntimeError("ubus rejected")
    wm = WirelessManager(client)
    with pytest.raises(RuntimeError):
        wm.set_lan_ip("192.168.100.1")
    client.uci_commit.assert_not_called()


def test_get_associated_states_uses_iwinfo_assoclist():
    client = MagicMock()

    def call(obj, method, params=None):
        if obj == "network.interface" and method == "dump":
            return {
                "interface": [
                    {"interface": "vif0_net", "l3_device": "phy1-sta0"},
                    {"interface": "vif1_net", "l3_device": "phy1-sta1"},
                ]
            }
        if obj == "iwinfo" and method == "assoclist":
            if params["device"] == "phy1-sta0":
                return {"results": [{"mac": "AA:BB:CC:DD:EE:FF"}]}
            return {"results": []}
        raise AssertionError(f"unexpected call: {obj}.{method}")

    client.call.side_effect = call
    wm = WirelessManager(client)
    assert wm.get_associated_states([0, 1]) == {0: True, 1: False}


def test_get_associated_states_missing_iface_is_false():
    client = MagicMock()

    def call(obj, method, params=None):
        if obj == "network.interface" and method == "dump":
            return {"interface": []}
        raise AssertionError(f"unexpected call: {obj}.{method}")

    client.call.side_effect = call
    wm = WirelessManager(client)
    assert wm.get_associated_states([5]) == {5: False}


def test_get_associated_states_falls_back_to_device_without_l3_device():
    """netifd omits `l3_device` until the iface reaches IFS_UP (no lease yet).

    Regression: a STA that is RF-associated but still waiting for DHCP had no
    l3_device in the dump, so the netdev lookup failed and the client reported
    `disconnect` while the AP listed it as connected (reproduced live on
    device: assoclist returned the AP, tool showed 未关联).
    """
    client = MagicMock()

    def call(obj, method, params=None):
        if obj == "network.interface" and method == "dump":
            # pre-lease dump shape: `device` present, `l3_device` absent
            return {
                "interface": [
                    {"interface": "vif0_net", "device": "phy1-sta0", "up": False},
                ]
            }
        if obj == "iwinfo" and method == "assoclist":
            assert params["device"] == "phy1-sta0"
            return {"results": [{"mac": "8C:86:DD:48:92:C2"}]}
        raise AssertionError(f"unexpected call: {obj}.{method}")

    client.call.side_effect = call
    wm = WirelessManager(client)
    assert wm.get_associated_states([0]) == {0: True}


def test_get_associated_states_no_netdev_at_all_is_false():
    client = MagicMock()

    def call(obj, method, params=None):
        if obj == "network.interface" and method == "dump":
            return {"interface": [{"interface": "vif0_net"}]}  # no device, no l3_device
        raise AssertionError(f"unexpected call: {obj}.{method}")

    client.call.side_effect = call
    wm = WirelessManager(client)
    assert wm.get_associated_states([0]) == {0: False}


def test_get_vif_netdevs_maps_vif_net_to_l3_device():
    dump = [
        {"interface": "vif3_net", "l3_device": "phy1-sta0"},
        {"interface": "vif4_net", "l3_device": "phy1-sta1"},
    ]
    wm = WirelessManager(_policy_client(dump=dump), "root")
    assert wm.get_vif_netdevs() == {3: "phy1-sta0", 4: "phy1-sta1"}


def test_get_vif_netdevs_ignores_non_vif_interfaces():
    dump = [
        {"interface": "lan", "l3_device": "br-lan"},
        {"interface": "wan", "device": "eth0"},
        {"interface": "vif0_net", "l3_device": "phy1-sta0"},
    ]
    wm = WirelessManager(_policy_client(dump=dump), "root")
    assert wm.get_vif_netdevs() == {0: "phy1-sta0"}


def test_get_vif_netdevs_falls_back_to_device_without_l3_device():
    """netifd omits `l3_device` until the lease binds; `device` still names
    the real kernel netdev, so discovery must fall back to it."""
    dump = [{"interface": "vif0_net", "device": "phy1-sta0", "up": False}]
    wm = WirelessManager(_policy_client(dump=dump), "root")
    assert wm.get_vif_netdevs() == {0: "phy1-sta0"}


def test_get_vif_netdevs_skips_entries_without_any_netdev():
    dump = [{"interface": "vif0_net"}]  # neither l3_device nor device
    wm = WirelessManager(_policy_client(dump=dump), "root")
    assert wm.get_vif_netdevs() == {}


def test_client_property_exposes_ubus_client():
    client = MagicMock()
    assert WirelessManager(client).client is client


def test_normalize_system_info_load_from_ubus_q16():
    """ubus `system info` reports load averages as Q16 fixed point on the
    target firmware — measured on the device: {"load": [39840, 43616,
    38240]} while /proc/loadavg read 0.61 0.67 0.58. Consumers (desktop
    SystemPanel, web SystemTab, web rail meter) expect raw load averages."""
    from bpi_vif_manager.wireless_manager import normalize_system_info

    out = normalize_system_info({"uptime": 365415, "load": [39840, 43616, 38240]})
    assert out["load"] == pytest.approx([0.61, 0.67, 0.58], abs=0.01)

    # Already-raw payloads pass through untouched.
    raw = normalize_system_info({"load": [0.61, 0.67, 0.58]})
    assert raw["load"] == [0.61, 0.67, 0.58]

    # Missing / malformed load is left alone.
    assert "load" not in normalize_system_info({"uptime": 1})
    assert normalize_system_info({"load": "n/a"})["load"] == "n/a"


def _policy_client(
    wireless: dict | None = None,
    values: dict | None = None,
    dump: list | None = None,
) -> MagicMock:
    client = MagicMock()

    def call(method, action, args=None):
        if (method, action) == ("uci", "get"):
            if (args or {}).get("config") == "wireless":
                return {"values": wireless or {}}
            return {"values": values or {}}
        if (method, action) == ("network.interface", "dump"):
            return {"interface": dump or []}
        return {}

    client.call.side_effect = call
    client.uci_get.side_effect = lambda config: {"values": wireless or {}}
    return client


def _wifi_iface(index: int) -> dict:
    return {
        ".type": "wifi-iface",
        ".name": f"vif_{index}",
        "device": "radio0",
        "mode": "sta",
    }


def _dump_entry(net: str, ip: str, gateway: str) -> dict:
    entry = {"interface": net, "ipv4-address": [], "route": []}
    if ip:
        entry["ipv4-address"] = [{"address": ip, "mask": 24}]
    if gateway:
        entry["route"] = [
            {"target": "0.0.0.0", "mask": 0, "nexthop": gateway, "source": f"{ip}/32"}
        ]
    return entry


VIF_RULE_VALUES = {"src": "192.168.88.10/32", "lookup": "2003", "priority": "2003"}
VIF_ROUTE_VALUES = {
    "interface": "vif3_net",
    "target": "0.0.0.0/0",
    "gateway": "192.168.88.1",
    "table": "2003",
}


def _vif3_config() -> VifConfig:
    return VifConfig(
        index=3,
        radio_name="radio0",
        ssid="HomeAP",
        bssid="AA:BB:CC:DD:EE:01",
        encryption="sae-mixed",
        key="password",
        macaddr="02:AB:CD:EF:01:02",
    )


def test_create_vif_stages_metric():
    client = _policy_client()
    manager = WirelessManager(client, "root")
    manager.create_vif(_vif3_config())
    client.uci_add.assert_any_call(
        "network", "interface", "vif3_net", {"proto": "dhcp", "metric": "2003"}
    )
    wireless = client.uci_add.call_args_list[0].args[3]
    assert "vifleet_scan_freq" not in wireless


def test_create_vif_applies_profile_without_a_persistent_wireless_option(monkeypatch):
    client = _policy_client()
    config = _vif3_config()
    config.radio_name = "radio1"
    config.compat_frequency = 5220
    manager = WirelessManager(client, "root")
    applied = []
    monkeypatch.setattr(manager, "_apply_sta_profile", applied.append, raising=False)
    manager.create_vif(config)

    wireless = client.uci_add.call_args_list[0].args[3]
    assert "vifleet_scan_freq" not in wireless
    assert applied == [config]
    client.uci_add.assert_any_call(
        "network", "interface", "vif3_net", {"proto": "dhcp", "metric": "2003", "broadcast": "1"}
    )


@pytest.mark.parametrize(
    "first_attempt",
    [TimeoutExpired("ssh", 30), CompletedProcess("ssh", 255, "", "connection lost")],
)
def test_create_vif_rechecks_profile_after_ssh_disconnect(monkeypatch, first_attempt):
    client = _policy_client()
    manager = WirelessManager(client)
    config = _vif3_config()
    config.compat_frequency = 5220
    ssh = MagicMock(
        side_effect=[
            CompletedProcess("wifi", 0, "", ""),
            first_attempt,
            CompletedProcess("ssh", 0, "", ""),
        ]
    )
    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", ssh)

    manager.create_vif(config)

    assert ssh.call_count == 3
    assert ssh.call_args_list[0].args[2] == "wifi reload"
    assert all(call.args[2] == "sh -s" and call.kwargs["script"] for call in ssh.call_args_list[1:])
    client.uci_delete.assert_not_called()


def test_restore_sta_profiles_shares_one_timeout_across_existing_clients(monkeypatch):
    manager = WirelessManager(_policy_client())
    config = _vif3_config()
    config.compat_frequency = 5220
    manager._sta_profiles = {index: replace(config, index=index) for index in range(7)}
    clock = [0.0]
    timeouts = []

    def stalled_ssh(_host, _user, _command, *, timeout, **_kwargs):
        timeouts.append(timeout)
        clock[0] += timeout
        raise TimeoutExpired("ssh", timeout)

    monkeypatch.setattr("bpi_vif_manager.wireless_manager.monotonic", lambda: clock[0])
    monkeypatch.setattr("bpi_vif_manager.wireless_manager.ssh_exec", stalled_ssh)

    manager._restore_sta_profiles()

    assert timeouts == [12]


def test_delete_vif_removes_policy_sections():
    client = _policy_client(wireless={"vif_3": _wifi_iface(3)})
    manager = WirelessManager(client, "root")
    manager.delete_vif(3)
    deleted = [c.args[1] for c in client.uci_delete.call_args_list if c.args[0] == "network"]
    assert "vif3_rule" in deleted and "vif3_rt" in deleted


def test_cleanup_all_vifs_removes_policy_sections():
    client = _policy_client(wireless={"vif_3": _wifi_iface(3)})
    manager = WirelessManager(client, "root")
    manager.cleanup_all_vifs()
    deleted = [c.args[1] for c in client.uci_delete.call_args_list if c.args[0] == "network"]
    assert "vif3_rule" in deleted and "vif3_rt" in deleted


def test_get_vif_bindings_parses_dump():
    dump = [
        _dump_entry("vif3_net", "192.168.88.10", "192.168.88.1"),
        _dump_entry("vif4_net", "", ""),
        {
            "interface": "vif5_net",
            "ipv4-address": [{"address": "192.168.88.12", "mask": 24}],
            "route": [],
        },
    ]
    manager = WirelessManager(_policy_client(dump=dump), "root")
    assert manager.get_vif_bindings() == {3: {"ip": "192.168.88.10", "gateway": "192.168.88.1"}}


def test_ensure_policy_routes_stages_and_commits():
    client = _policy_client(
        wireless={"vif_3": _wifi_iface(3)},
        values={"vif3_net": {"proto": "dhcp"}},
        dump=[_dump_entry("vif3_net", "192.168.88.10", "192.168.88.1")],
    )
    manager = WirelessManager(client, "root")
    assert manager.ensure_policy_routes() is True
    client.uci_set.assert_any_call("network", "vif3_net", {"metric": "2003"})
    client.uci_add.assert_any_call("network", "rule", "vif3_rule", VIF_RULE_VALUES)
    client.uci_add.assert_any_call("network", "route", "vif3_rt", VIF_ROUTE_VALUES)
    client.uci_commit.assert_any_call("network")
    client.call.assert_any_call("rc", "init", {"name": "network", "action": "reload"})


def test_ensure_policy_routes_noop_when_clean():
    client = _policy_client(
        wireless={"vif_3": _wifi_iface(3)},
        values={
            "vif3_net": {"proto": "dhcp", "metric": "2003"},
            "vif3_rule": {".type": "rule", **VIF_RULE_VALUES},
            "vif3_rt": {".type": "route", **VIF_ROUTE_VALUES},
        },
        dump=[_dump_entry("vif3_net", "192.168.88.10", "192.168.88.1")],
    )
    manager = WirelessManager(client, "root")
    assert manager.ensure_policy_routes() is False
    client.uci_set.assert_not_called()
    client.uci_add.assert_not_called()
    client.uci_commit.assert_not_called()
