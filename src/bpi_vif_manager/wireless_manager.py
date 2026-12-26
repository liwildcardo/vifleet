"""VIF lifecycle management via ubus/UCI."""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Callable
from subprocess import TimeoutExpired
from time import monotonic, sleep
from typing import Any

from bpi_vif_manager.lan_ip import format_lan_ipaddr
from bpi_vif_manager.models import ApInfo, RadioInfo, VifConfig, VifStatus
from bpi_vif_manager.policy_routing import commit_and_reload, stage_metric, stage_policy_route
from bpi_vif_manager.ssh_utils import ssh_exec
from bpi_vif_manager.sta_compat import StaProfileError, sta_profile_command
from bpi_vif_manager.ubus_client import UbusClient, UbusError
from bpi_vif_manager.webapp.report_model import ClientIdentity, ConfiguredInventory

_DEFAULT_MAX_STAS = 19
_STA_PROFILE_RESTORE_BUDGET_S = 12
_SCAN_RETRY_WINDOW_S = 8.0
_SCAN_RETRY_INTERVAL_S = 0.5
_logger = logging.getLogger(__name__)

_VIF_NET_RE = re.compile(r"^vif(\d+)_net$")


def _is_uci_not_found(error: BaseException) -> bool:
    return (isinstance(error, UbusError) and error.status_code == 4) or (
        "not found" in str(error).lower()
    )


# Policy-routing table base: VIF N uses table/priority/metric _TABLE_BASE + N
# (virtual wired clients use 1000 + N; the two ranges never collide).
_TABLE_BASE = 2000

# ubus `system info` reports load averages as Q16 fixed point on the target
# firmware — measured on hardware: {"load": [39840, 43616, 38240]} while
# /proc/loadavg read "0.61 0.67 0.58" (39840 / 65536 = 0.608). Values at or
# below the threshold are already raw load averages and pass through.
_LOAD_Q16_SCALE = 65536.0
_LOAD_Q16_MIN = 100


def normalize_system_info(info: dict) -> dict:
    """Normalize an ubus `system info` payload in place for consumers.

    Only `load` is touched: Q16 fixed point → raw load-average floats,
    the contract every display path (SystemTab, web rail meter) formats from.
    """
    load = info.get("load")
    if (
        isinstance(load, list)
        and load
        and all(isinstance(v, (int, float)) for v in load)
        and max(load) > _LOAD_Q16_MIN
    ):
        info["load"] = [v / _LOAD_Q16_SCALE for v in load]
    return info


class WirelessManager:
    """Orchestrates VIF creation, deletion, scanning, and status queries."""

    def __init__(self, client: UbusClient, username: str = "root"):
        self._client = client
        self._ssh_username = username
        self._cached_max_stas: int | None = None
        self._sta_profiles: dict[int, VifConfig] = {}
        self._confirmed_identities: dict[int, ClientIdentity] | None = None
        self._pending_config_change = False
        self._operation_confirmed: dict[int, ClientIdentity] = {}
        self._operation_deleted: set[int] = set()
        self._wireless_apply_pending = False

    @property
    def client(self) -> UbusClient:
        """The underlying ubus client (read-only)."""
        return self._client

    def _get_wireless_config(self) -> dict:
        """Get full wireless UCI config."""
        result = self._client.uci_get("wireless")
        return result.get("values", {}) if isinstance(result, dict) else {}

    def get_configured_clients(self) -> ConfiguredInventory | None:
        """Project configured VIF identities, distinguishing failure from an empty inventory."""
        try:
            result = self._client.uci_get("wireless")
        except Exception:
            return None
        if not isinstance(result, dict) or not isinstance(result.get("values"), dict):
            return None
        values = result["values"]
        identities: list[ClientIdentity] = []
        inventory_complete = True
        for key, entry in values.items():
            if not isinstance(entry, dict):
                inventory_complete = False
                continue
            name = str(entry.get(".name", key))
            if entry.get(".type") != "wifi-iface":
                if name.startswith("vif_"):
                    inventory_complete = False
                continue
            if not name.startswith("vif_"):
                continue
            match = re.fullmatch(r"vif_(\d+)", name)
            if match is None:
                inventory_complete = False
                continue
            identity = ClientIdentity(
                int(match.group(1)),
                entry.get("macaddr", ""),
                radio=entry.get("device", ""),
                ssid=entry.get("ssid", ""),
                bssid=entry.get("bssid", ""),
            )
            identities.append(identity)
            if not identity.is_complete:
                inventory_complete = False
        by_index = {identity.index: identity for identity in identities if identity.is_complete}
        if self._pending_config_change:
            allowed = dict(self._confirmed_identities or {})
            for index in self._operation_deleted:
                allowed.pop(index, None)
            allowed.update(self._operation_confirmed)
            confirmed = []
            confirmed_indices: set[int] = set()
            for index, identity in sorted(allowed.items()):
                if index in by_index and by_index[index].mac == identity.mac:
                    confirmed.append(by_index[index])
                    confirmed_indices.add(index)
                else:
                    confirmed.append(identity)
                    if index in self._operation_confirmed:
                        confirmed_indices.add(index)
            return ConfiguredInventory(
                confirmed, complete=False, confirmed_indices=frozenset(confirmed_indices)
            )
        if inventory_complete:
            self._confirmed_identities = by_index
        return ConfiguredInventory(identities, complete=inventory_complete)

    def _begin_config_change(self) -> None:
        self._pending_config_change = True
        self._operation_confirmed = {}
        self._operation_deleted = set()

    def _finish_config_change(self) -> None:
        if self._confirmed_identities is not None:
            for index in self._operation_deleted:
                self._confirmed_identities.pop(index, None)
            self._confirmed_identities.update(self._operation_confirmed)
        self._pending_config_change = False
        self._operation_confirmed = {}
        self._operation_deleted = set()

    def _abort_config_change(self) -> None:
        """Release operation state without confirming an unverified device change."""
        self._pending_config_change = False
        self._wireless_apply_pending = False
        self._operation_confirmed = {}
        self._operation_deleted = set()

    def get_radios(self) -> list[RadioInfo]:
        """Query radio configuration from UCI wireless config."""
        config = self._get_wireless_config()
        radios: list[RadioInfo] = []
        for key in sorted(config.keys()):
            entry = config[key]
            if entry.get(".type") != "wifi-device":
                continue
            radios.append(
                RadioInfo(
                    name=entry.get(".name", key),
                    band=entry.get("band", "unknown"),
                    channel=int(entry.get("channel", 0)),
                    htmode=entry.get("htmode", ""),
                    device_path=entry.get("path", ""),
                )
            )
        return radios

    def _get_phy_name(self, radio_name: str) -> str:
        """Resolve radio config name to phy name.

        radio0 → phy0, radio1 → phy1 (standard OpenWrt naming).
        """
        # Extract index from radio name (e.g. "radio0" → 0)
        try:
            idx = int(radio_name.replace("radio", ""))
        except ValueError:
            return radio_name
        return f"phy{idx}"

    def scan(self, radio_name: str) -> list[ApInfo]:
        """Scan for APs using the specified radio. Returns list of ApInfo."""
        phy_name = self._get_phy_name(radio_name)
        self._wait_for_wireless_apply()
        deadline = monotonic() + _SCAN_RETRY_WINDOW_S
        valid_empty = False
        last_error: Exception | None = None
        while True:
            try:
                result = self._client.call("iwinfo", "scan", {"device": phy_name})
                if not isinstance(result, dict) or not isinstance(result.get("results"), list):
                    raise RuntimeError("invalid iwinfo scan response")
                entries = result["results"]
                if entries:
                    aps: list[ApInfo] = []
                    for entry in entries:
                        enc = entry.get("encryption", {})
                        enc_str = self._format_encryption(enc)
                        uci_enc = self._encryption_to_uci(enc)
                        aps.append(
                            ApInfo(
                                ssid=entry.get("ssid", ""),
                                bssid=entry.get("bssid", ""),
                                channel=entry.get("channel", 0),
                                signal=entry.get("signal", 0),
                                encryption=enc_str,
                                frequency=entry.get("mhz") or entry.get("frequency", 0),
                                uci_encryption=uci_enc,
                            )
                        )
                    return aps
                valid_empty = True
                last_error = None
            except Exception as error:
                valid_empty = False
                last_error = error

            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(_SCAN_RETRY_INTERVAL_S, remaining))

        if valid_empty:
            return []
        raise RuntimeError("wireless scan returned no usable data") from last_error

    def _wait_for_wireless_apply(self) -> bool:
        """Wait for netifd's pending flag after wireless/network changes."""
        if not self._wireless_apply_pending:
            return True
        deadline = monotonic() + _SCAN_RETRY_WINDOW_S
        while True:
            try:
                dump = self._client.call("network.interface", "dump", {})
            except Exception:
                self._wireless_apply_pending = False
                return False
            interfaces = dump.get("interface") if isinstance(dump, dict) else None
            if not isinstance(interfaces, list):
                self._wireless_apply_pending = False
                return False
            pending = any(
                isinstance(entry, dict)
                and _VIF_NET_RE.match(str(entry.get("interface", "")))
                and bool(entry.get("pending"))
                for entry in interfaces
            )
            if not pending:
                self._wireless_apply_pending = False
                return True
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            sleep(min(_SCAN_RETRY_INTERVAL_S, remaining))

    def _restart_wireless(self) -> bool:
        """Apply wireless config through the device's supported reload path."""
        try:
            result = ssh_exec(
                self._client.host,
                self._ssh_username,
                "wifi reload",
                timeout=30,
            )
        except Exception as error:
            _logger.warning("wifi reload was not confirmed on %s: %s", self._client.host, error)
            return False
        if result.returncode == 0:
            return True
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        _logger.warning("wifi reload was not confirmed on %s: %s", self._client.host, detail)
        command_missing = result.returncode == 127 or "not found" in detail.lower()
        if not command_missing:
            return False
        try:
            self._client.call("rc", "init", {"name": "wireless", "action": "restart"})
            return True
        except Exception as error:
            _logger.warning("wireless init fallback failed on %s: %s", self._client.host, error)
            return False

    def supports_runtime_sta_profile(self) -> bool:
        """Check for the existing firmware tools before creating a VIF."""
        try:
            result = ssh_exec(
                self._client.host,
                self._ssh_username,
                "command -v iw >/dev/null && command -v jsonfilter >/dev/null && "
                "ubus -t 2 list wpa_supplicant | grep -qx wpa_supplicant",
                timeout=8,
            )
            return result.returncode == 0
        except (OSError, TimeoutExpired):
            return False

    def _apply_sta_profile(self, config: VifConfig, *, timeout: float = 45) -> None:
        command = sta_profile_command(config)
        deadline = monotonic() + timeout
        detail = f"SSH unavailable or timed out for {config.network_name}"
        for limit in (30, 15):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                result = ssh_exec(
                    self._client.host,
                    self._ssh_username,
                    "sh -s",
                    timeout=min(limit, remaining),
                    script=command + "\n",
                )
            except TimeoutExpired:
                continue
            except OSError:
                break
            if result.returncode == 0:
                return
            if result.stderr.strip():
                detail = result.stderr.strip()
            # The command checks the current settings before writing on retry.
            if result.returncode != 255:
                break
        raise StaProfileError(detail)

    def _restore_sta_profiles(self) -> None:
        deadline = monotonic() + _STA_PROFILE_RESTORE_BUDGET_S
        for tried, config in enumerate(self._sta_profiles.values()):
            remaining = deadline - monotonic()
            if remaining <= 0:
                _logger.warning(
                    "20 MHz restore timed out on %s before checking %d existing VIFs",
                    self._client.host,
                    len(self._sta_profiles) - tried,
                )
                break
            try:
                self._apply_sta_profile(config, timeout=remaining)
            except StaProfileError as exc:
                _logger.warning("Could not restore 20 MHz on %s: %s", config.network_name, exc)

    def _configure_vif(self, config: VifConfig) -> None:
        """Add UCI configs for a single VIF (no commit/restart)."""
        # 1. Add wifi-iface
        self._client.uci_add(
            "wireless",
            "wifi-iface",
            config.section_name,
            {
                "device": config.radio_name,
                "mode": "sta",
                "network": config.network_name,
                "ssid": config.ssid,
                "bssid": config.bssid,
                "encryption": config.encryption,
                "key": config.key,
                "macaddr": config.macaddr,
                "disabled": "0",
            },
        )

        # 2. Add network interface
        self._client.uci_add(
            "network",
            "interface",
            config.network_name,
            {
                "proto": "dhcp",
                "metric": str(_TABLE_BASE + config.index),
                **({"broadcast": "1"} if config.compat_frequency is not None else {}),
            },
        )

        # 3. Add firewall zone
        zone_name = config.firewall_zone_name
        self._client.uci_add(
            "firewall",
            "zone",
            f"{zone_name}_cfg",
            {
                "name": zone_name.replace("_zone", ""),
                "network": config.network_name,
                "input": "REJECT",
                "output": "ACCEPT",
                "forward": "REJECT",
            },
        )

        # 4. Add firewall forwarding (VIF -> WAN)
        self._client.uci_add(
            "firewall",
            "forwarding",
            f"{zone_name}_fwd",
            {"src": zone_name.replace("_zone", ""), "dest": "wan"},
        )

    def create_vif(self, config: VifConfig) -> None:
        """Create one VIF and apply its requested runtime mode."""
        self.create_vifs([config])

    def create_vifs(self, configs: list[VifConfig]) -> None:
        """Create multiple VIFs: configure all, then commit + restart once."""
        self._begin_config_change()
        completed = False
        try:
            for cfg in configs:
                self._configure_vif(cfg)

            def confirmed_wireless_commit() -> None:
                for cfg in configs:
                    self._operation_confirmed[cfg.index] = ClientIdentity(
                        cfg.index,
                        cfg.macaddr,
                        radio=cfg.radio_name,
                        ssid=cfg.ssid,
                        bssid=cfg.bssid,
                    )
                    self._operation_deleted.discard(cfg.index)

            self._commit_and_restart(
                on_wireless_commit=confirmed_wireless_commit,
                on_restart_unconfirmed=lambda: self._confirm_created_vifs(configs),
            )
            try:
                for cfg in configs:
                    if cfg.compat_frequency is not None:
                        self._apply_sta_profile(cfg)
                        self._sta_profiles[cfg.index] = cfg
            except StaProfileError as profile_error:
                try:
                    self.delete_vifs([cfg.index for cfg in configs])
                except Exception as rollback_error:
                    raise StaProfileError(
                        f"{profile_error}; rollback failed: {rollback_error}"
                    ) from profile_error
                raise
            completed = True
        finally:
            if completed:
                self._finish_config_change()
            else:
                self._abort_config_change()

    def _confirm_created_vifs(self, configs: list[VifConfig]) -> bool:
        """Confirm provisioning independently of the wireless reload exit status."""
        try:
            config = self._get_wireless_config()
        except Exception as error:
            _logger.warning(
                "could not confirm created VIF configuration on %s: %s",
                self._client.host,
                error,
            )
            return False
        section_names = {cfg.section_name for cfg in configs}
        entries = [
            entry
            for key, entry in config.items()
            if isinstance(entry, dict) and str(entry.get(".name", key)) in section_names
        ]
        if not all(
            any(self._vif_config_matches(cfg, entry) for entry in entries) for cfg in configs
        ):
            return False

        try:
            netdevs = self.get_vif_netdevs()
        except Exception:
            netdevs = {}
        runtime_present = all(
            cfg.index in netdevs and self._netdev_mac_matches(netdevs[cfg.index], cfg.macaddr)
            for cfg in configs
        )
        if runtime_present:
            _logger.warning(
                "wireless reload was not confirmed on %s, but VIF creation was confirmed "
                "in UCI and runtime",
                self._client.host,
            )
        else:
            _logger.warning(
                "wireless reload was not confirmed on %s, but VIF creation was confirmed "
                "in UCI; continuing with association checks",
                self._client.host,
            )
        return True

    @staticmethod
    def _vif_config_matches(config: VifConfig, entry: dict) -> bool:
        return (
            entry.get(".type") == "wifi-iface"
            and str(entry.get("device", "")) == config.radio_name
            and entry.get("mode") == "sta"
            and entry.get("network") == config.network_name
            and str(entry.get("ssid", "")) == config.ssid
            and str(entry.get("bssid", "")).lower() == config.bssid.lower()
            and str(entry.get("encryption", "")) == config.encryption
            and str(entry.get("macaddr", "")).lower() == config.macaddr.lower()
            and str(entry.get("disabled", "0")).lower() in ("0", "false")
        )

    def _netdev_mac_matches(self, netdev: str, expected: str) -> bool:
        if re.fullmatch(r"[A-Za-z0-9_.:-]+", netdev) is None:
            return False
        try:
            result = ssh_exec(
                self._client.host,
                self._ssh_username,
                f"cat /sys/class/net/{shlex.quote(netdev)}/address",
                timeout=5,
            )
        except Exception:
            return False
        return (
            getattr(result, "returncode", 1) == 0
            and result.stdout.strip().lower() == expected.lower()
        )

    def cleanup_all_vifs(self) -> None:
        """Remove all VIF configs and restart wireless. Used on exit."""
        indices = [index for group in self.discover_existing_vifs().values() for index in group]
        if indices:
            self.delete_vifs(indices)
        self._sta_profiles.clear()

    def discover_existing_vifs(self) -> dict[str, list[int]]:
        """Scan UCI for residual VIF configs from previous sessions.

        Returns a dict mapping radio_name -> list of VIF indices.
        """
        config = self._get_wireless_config()
        result: dict[str, list[int]] = {}
        for _key, entry in config.items():
            if entry.get(".type") != "wifi-iface":
                continue
            name = entry.get(".name", "")
            if not name.startswith("vif_"):
                continue
            try:
                index = int(name.replace("vif_", ""))
            except ValueError:
                continue
            device = entry.get("device", "")
            result.setdefault(device, []).append(index)
        return result

    def get_vif_bindings(self) -> dict[int, dict]:
        """Return DHCP bindings from the network.interface dump.

        Maps VIF index -> {"ip": str, "gateway": str} for interfaces with
        an IPv4 address and a default-route nexthop; unbound VIFs are absent.
        """
        dump = self._client.call("network.interface", "dump", {})
        interfaces = dump.get("interface", []) if isinstance(dump, dict) else []
        out: dict[int, dict] = {}
        for entry in interfaces:
            if not isinstance(entry, dict):
                continue
            match = _VIF_NET_RE.match(entry.get("interface", ""))
            if not match:
                continue
            addresses = entry.get("ipv4-address") or []
            ip = ""
            if addresses and isinstance(addresses[0], dict):
                ip = addresses[0].get("address", "")
            gateway = ""
            for route in entry.get("route") or []:
                if (
                    isinstance(route, dict)
                    and route.get("target") == "0.0.0.0"
                    and route.get("mask") == 0
                ):
                    gateway = route.get("nexthop", "")
                    break
            if ip and gateway:
                out[int(match.group(1))] = {"ip": ip, "gateway": gateway}
        return out

    def get_vif_netdevs(self) -> dict[int, str]:
        """Map VIF index to the real netdev from the network.interface dump.

        ``vifN_net`` is only the logical interface name; RX counters need the
        actual kernel device (``phy1-sta0`` …). ``l3_device`` is absent until
        the lease binds, so ``device`` is the fallback; entries with neither
        are left out.
        """
        dump: Any = self._client.call("network.interface", "dump", {})
        interfaces: Any = dump.get("interface", []) if isinstance(dump, dict) else []
        out: dict[int, str] = {}
        for item in interfaces:
            if not isinstance(item, dict):
                continue
            entry: dict[str, Any] = item
            match = _VIF_NET_RE.match(entry.get("interface", ""))
            if not match:
                continue
            netdev = entry.get("l3_device") or entry.get("device") or ""
            if netdev:
                out[int(match.group(1))] = netdev
        return out

    def ensure_policy_routes(
        self, *, bindings: dict[int, dict] | None = None, force_commit: bool = False
    ) -> bool:
        """Stage per-VIF metric/rule/route UCI so every VIF routes through
        its own table and interface; commit+reload once on change or an
        explicitly requested repair checkpoint.

        Idempotent: clean sections are left untouched. VIFs without a DHCP
        binding only get their metric backfilled. True means commit+reload
        completed, not merely that the desired UCI values were already seen.
        ``force_commit`` lets connection/reconnection flush pending repairs
        that ubus uci/get already exposes. (Named like
        WiredManager.ensure_policy_routes; both feed the same hooks.)
        """
        if bindings is None:
            bindings = self.get_vif_bindings()
        indices = sorted(i for group in self.discover_existing_vifs().values() for i in group)
        changed = False
        for index in indices:
            net = f"vif{index}_net"
            if stage_metric(self._client, net, _TABLE_BASE + index):
                changed = True
            binding = bindings.get(index)
            if binding and stage_policy_route(
                self._client,
                net_section=net,
                rule_name=f"vif{index}_rule",
                route_name=f"vif{index}_rt",
                table_id=_TABLE_BASE + index,
                ip=binding["ip"],
                gateway=binding["gateway"],
            ):
                changed = True
        if changed or force_commit:
            self._wireless_apply_pending = True
            commit_and_reload(self._client)
            return True
        return False

    def get_max_stas(self) -> int:
        """Detect max STA interfaces from ``iw list`` output.

        Parses the ``#{ managed } <= N`` line.  Caches the result so
        subsequent calls are free.  Falls back to _DEFAULT_MAX_STAS on
        any failure.
        """
        if self._cached_max_stas is not None:
            return self._cached_max_stas
        try:
            out = ssh_exec(self._client.host, self._ssh_username, "iw list", timeout=10).stdout
            match = re.search(r"#\{\s*managed\s*\}\s*<=\s*(\d+)", out)
            if match:
                self._cached_max_stas = int(match.group(1))
                return self._cached_max_stas
        except Exception:
            pass
        self._cached_max_stas = _DEFAULT_MAX_STAS
        return self._cached_max_stas

    def max_stas_per_radio(self) -> int:
        """Hardware limit: max STA interfaces per radio."""
        return self.get_max_stas()

    def get_system_info(self) -> dict:
        """Get system info via ubus (CPU load, memory, uptime)."""
        try:
            board = self._client.call("system", "board", {})
            info = self._client.call("system", "info", {})
            return {"board": board, "info": normalize_system_info(info)}
        except Exception:
            return {}

    def has_fan_hardware(self) -> bool:
        """Check whether PWM fan hardware is present.

        Returns True if ``/sys/class/hwmon/hwmon1/pwm1_enable`` exists on
        the remote host.
        """
        try:
            ssh_exec(
                self._client.host,
                self._ssh_username,
                "test -f /sys/class/hwmon/hwmon1/pwm1_enable",
                timeout=10,
            )
            return True
        except Exception:
            return False

    def get_temperatures(self) -> dict[str, float]:
        """Get temperature readings via SSH (sysfs not accessible via ubus)."""

        result: dict[str, float] = {}
        try:
            out = ssh_exec(
                self._client.host,
                self._ssh_username,
                "cat /sys/class/hwmon/hwmon0/temp1_input "
                "/sys/class/hwmon/hwmon2/temp1_input "
                "/sys/class/hwmon/hwmon3/temp1_input 2>/dev/null",
                timeout=10,
            ).stdout
            lines = out.strip().split("\n")
            labels = ["cpu", "wifi_2g", "wifi_5g"]
            for i, line in enumerate(lines):
                try:
                    result[labels[i]] = int(line.strip()) / 1000.0
                except (ValueError, IndexError):
                    pass
        except Exception:
            pass
        return result

    def set_fan_mode(self, mode: str) -> bool:
        """Set fan mode: 'auto', 'off', or 'on' (manual max).

        PWM polarity on BPi-R3 Mini is inverted:
        pwm1=0 → full speed, pwm1=255 → stopped.

        When switching to auto, reset pwm1 to 255 first so the thermal
        governor starts from a clean state (fan off). Without this, the
        kernel retains the previous manual pwm1 value and won't update
        it until a temperature threshold is crossed.
        """
        pwm_en = "/sys/class/hwmon/hwmon1/pwm1_enable"
        pwm_val = "/sys/class/hwmon/hwmon1/pwm1"
        if mode == "auto":
            # Reset pwm1 to stopped before handing control to the governor
            cmd = f"echo 255 > {pwm_val} && echo 1 > {pwm_en}"
        elif mode == "off":
            # pwm1=255 = stopped (inverted polarity)
            cmd = f"echo 2 > {pwm_en} && echo 255 > {pwm_val}"
        elif mode == "on":
            # pwm1=0 = full speed (inverted polarity)
            cmd = f"echo 2 > {pwm_en} && echo 0 > {pwm_val}"
        else:
            return False
        try:
            ssh_exec(self._client.host, self._ssh_username, cmd, timeout=10)
            return True
        except Exception:
            return False

    def get_fan_status(self) -> dict:
        """Get fan PWM status via SSH."""
        try:
            out = ssh_exec(
                self._client.host,
                self._ssh_username,
                "cat /sys/class/hwmon/hwmon1/pwm1_enable /sys/class/hwmon/hwmon1/pwm1 2>/dev/null",
                timeout=10,
            ).stdout
            lines = out.strip().split("\n")
            enable = int(lines[0].strip()) if len(lines) > 0 else 1
            pwm = int(lines[1].strip()) if len(lines) > 1 else 0
            return {"enable": enable, "pwm": pwm}
        except Exception:
            return {"enable": 1, "pwm": 0}

    def get_interface_statuses(self) -> dict[str, dict[str, Any]]:
        """Get network interface statuses via network.interface.dump.

        Returns dict mapping interface name -> {up: bool, ip: str}.
        """
        try:
            result = self._client.call("network.interface", "dump", {})
        except Exception:
            return {}
        ifaces = result.get("interface", []) if isinstance(result, dict) else []
        out: dict[str, dict[str, Any]] = {}
        for iface in ifaces:
            name = iface.get("interface", "")
            up = iface.get("up", False)
            addrs = iface.get("ipv4-address", [])
            ip = addrs[0].get("address", "") if addrs else ""
            out[name] = {"up": up, "ip": ip}
        return out

    def get_vif_network_name(self, index: int) -> str:
        """Get the UCI network interface name for a VIF."""
        return f"vif{index}_net"

    def get_associated_states(self, indices: list[int]) -> dict[int, bool]:
        """RF association truth per VIF, from iwinfo assoclist.

        Unlike the network-interface state, this reflects the actual wireless
        link: a STA kicked off the AP (deauth/interference) has an empty
        assoclist even while its old interface/IP linger. The netdev name comes
        from network.interface dump: the network.wireless ubus object is not
        accessible over ubus-rpc on this device.

        netifd only emits ``l3_device`` once the interface reached IFS_UP
        (dhcp lease bound), so a STA that is associated but has no lease yet
        would have no l3_device — fall back to ``device``, which is present in
        every dump entry. Without the fallback that state reads as
        "not associated" and the client shows 未关联 while the AP lists it.
        """
        out: dict[int, bool] = {idx: False for idx in indices}
        try:
            dump = self._client.call("network.interface", "dump", {})
        except Exception:
            return out
        netdev_by_net: dict[str, str] = {}
        if isinstance(dump, dict):
            for iface in dump.get("interface", []):
                name = iface.get("interface", "")
                dev = iface.get("l3_device") or iface.get("device", "")
                if name and dev:
                    netdev_by_net[name] = dev
        for idx in indices:
            netdev = netdev_by_net.get(self.get_vif_network_name(idx))
            if not netdev:
                continue
            try:
                result = self._client.call("iwinfo", "assoclist", {"device": netdev})
            except Exception:
                continue
            entries = result.get("results", []) if isinstance(result, dict) else []
            out[idx] = bool(entries)
        return out

    def renew_dhcp(self, network_name: str) -> bool:
        """Trigger DHCP renew for a network interface."""
        try:
            self._client.call("network.interface", "renew", {"interface": network_name})
            return True
        except Exception:
            return False

    def restart_interface(self, network_name: str) -> bool:
        """Bounce a network interface via SSH to force re-association + DHCP.

        ifdown/ifup is the canonical netifd path for a STA link: it tears the
        wireless association and the DHCP lease down together, then re-associates
        and runs DHCP again on the way up.
        """
        self._wireless_apply_pending = True
        try:
            result = ssh_exec(
                self._client.host,
                self._ssh_username,
                f"ifdown {network_name} && ifup {network_name}",
                timeout=30,
            )
            if result.returncode != 0:
                return False
        except Exception:
            return False
        match = _VIF_NET_RE.fullmatch(network_name)
        if match and (config := self._sta_profiles.get(int(match.group(1)))):
            self._apply_sta_profile(config)
        return True

    def set_lan_ip(self, ip: str) -> None:
        """Set the LAN IPv4 address, preserving the current prefix (CIDR).

        The lan section stores `list ipaddr '192.168.1.1/24'` (as LuCI edits
        it); writing a bare IP drops the prefix and netifd ends up without a
        usable subnet. Writes the value back in the same list form. Pending
        until network reload.
        """
        current = self._lan_uci_value("ipaddr")
        netmask = self._lan_uci_value("netmask")
        value = format_lan_ipaddr(ip, current, netmask)
        self._client.uci_set("network", "lan", {"ipaddr": [value]})
        self._client.uci_commit("network")

    def _lan_uci_value(self, option: str) -> str | list | None:
        """Read one lan option value; missing options are simply None."""
        try:
            return self._client.uci_get("network", "lan", option).get("value")
        except Exception:
            return None

    def _remove_vif_sections(self, index: int) -> None:
        """Remove all UCI sections belonging to one VIF (no commit/restart)."""
        section = f"vif_{index}"
        network = f"vif{index}_net"
        zone_cfg = f"vif{index}_zone_cfg"
        zone_fwd = f"vif{index}_zone_fwd"

        # Delete in reverse order of creation
        for config_name, section_name in [
            ("firewall", zone_fwd),
            ("firewall", zone_cfg),
            ("network", f"vif{index}_rt"),
            ("network", f"vif{index}_rule"),
            ("network", network),
            ("wireless", section),
        ]:
            try:
                self._client.uci_delete(config_name, section_name)
            except Exception as error:
                if not _is_uci_not_found(error):
                    raise  # Real delete failures must reach the operation result.

    def _commit_and_restart(
        self,
        on_wireless_commit: Callable[[], None] | None = None,
        on_restart_unconfirmed: Callable[[], bool] | None = None,
    ) -> bool:
        self._wireless_apply_pending = True
        self._client.uci_commit("wireless")
        if on_wireless_commit is not None:
            on_wireless_commit()
        self._client.uci_commit("network")
        self._client.uci_commit("firewall")
        restart_confirmed = self._restart_wireless()
        if not restart_confirmed and (
            on_restart_unconfirmed is None or not on_restart_unconfirmed()
        ):
            raise RuntimeError("wireless restart did not complete")
        self._restore_sta_profiles()
        return restart_confirmed

    def delete_vif(self, index: int) -> None:
        """Delete a VIF by index, removing all related UCI configs."""
        self.delete_vifs([index])

    def delete_vifs(self, indices: list[int]) -> None:
        """Delete VIFs in one batch: one commit + one wireless restart."""
        self._begin_config_change()
        for index in indices:
            self._remove_vif_sections(index)
            self._sta_profiles.pop(index, None)

        def confirmed_wireless_commit() -> None:
            self._operation_deleted.update(indices)
            for index in indices:
                self._operation_confirmed.pop(index, None)

        self._commit_and_restart(on_wireless_commit=confirmed_wireless_commit)
        self._finish_config_change()

    def get_vif_status(self, index: int) -> VifStatus | None:
        """Get VIF config status from UCI (no live runtime status)."""
        section = f"vif_{index}"
        config = self._get_wireless_config()

        for key, entry in config.items():
            if entry.get(".type") != "wifi-iface":
                continue
            if entry.get(".name") == section:
                device = entry.get("device", "")
                return VifStatus(
                    index=index,
                    radio_name=device,
                    ssid=entry.get("ssid", ""),
                    bssid=entry.get("bssid", ""),
                    ip_address="",  # not available via UCI
                    state="configured" if entry.get("disabled", "0") == "0" else "disabled",
                    macaddr=entry.get("macaddr", ""),
                )
        return None

    @staticmethod
    def _format_encryption(enc: dict) -> str:
        """Convert iwinfo encryption dict to a human-readable label."""
        if not enc.get("enabled", False):
            return "open"
        wpa_versions = enc.get("wpa", [])
        auth = enc.get("authentication", [])
        if enc.get("wep"):
            return "WEP"
        if not wpa_versions:
            return "WPA"
        has_sae = "sae" in auth
        has_psk = "psk" in auth
        versions = set(wpa_versions)
        if has_sae and 3 in versions:
            if has_psk:
                return "WPA2/WPA3-SAE"
            return "WPA3-SAE"
        if has_psk:
            if versions == {2}:
                return "WPA2-PSK"
            if 1 in versions and 2 in versions:
                return "WPA/WPA2-PSK"
            if 1 in versions:
                return "WPA-PSK"
        return "WPA"

    @staticmethod
    def _encryption_to_uci(enc: dict) -> str:
        """Convert iwinfo encryption dict to OpenWrt UCI encryption value."""
        if not enc.get("enabled", False):
            return "none"
        if enc.get("wep"):
            return "wep"
        wpa_versions = set(enc.get("wpa", []))
        auth = set(enc.get("authentication", []))
        if not wpa_versions:
            return "none"
        has_sae = "sae" in auth
        has_psk = "psk" in auth
        if has_sae:
            if has_psk:
                return "sae-mixed"
            return "sae"
        if has_psk:
            if wpa_versions == {2}:
                return "psk2"
            if wpa_versions == {1, 2}:
                return "psk-mixed"
            if wpa_versions == {1}:
                return "psk"
        return "psk2"
