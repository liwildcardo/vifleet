"""Server-side i18n for the web backend.

Log messages are translated at emit time using the session's current language
and pushed to the frontend as ready-to-display text, so log lines are rendered
in the language active when they were written.

Extra keys cover worker detail lines; all entries are fully bilingual.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from bpi_vif_manager.webapp.localfs import data_dir

_lock = threading.Lock()

TECHNICAL_TERMS = frozenset(
    {
        "SSID",
        "BSSID",
        "VIF",
        "Radio",
        "Encryption",
        "DHCP",
        "AP",
        "STA",
        "Scan",
        "Channel",
        "Signal",
        "HE20",
        "HE40",
        "HE80",
        "HE160",
        "sae-mixed",
        "sae",
        "psk2",
        "psk-mixed",
        "none",
    }
)

# Translations: key -> {"en": ..., "zh": ...}
# Original translation set, extended with worker/web-only keys.
TRANSLATIONS: dict[str, dict[str, str]] = {
    # ConnectionBar
    "bpi_address": {"en": "Device address:", "zh": "设备地址:"},
    "username": {"en": "Username:", "zh": "用户名:"},
    "password": {"en": "Password:", "zh": "密码:"},
    "connect": {"en": "Connect", "zh": "连接"},
    "disconnect": {"en": "Disconnect", "zh": "断开"},
    "disconnected": {"en": "Disconnected", "zh": "未连接"},
    "connected": {"en": "Connected", "zh": "已连接"},
    "language": {"en": "Language:", "zh": "语言:"},
    # MainWindow log messages
    "connecting_to": {"en": "Connecting to {host}...", "zh": "正在连接 {host}..."},
    "connected_found_radios": {
        "en": "Connected. Found {count} radio(s).",
        "zh": "已连接。发现 {count} 个 Radio。",
    },
    "auth_failed": {"en": "Authentication failed. Check password.", "zh": "认证失败，请检查密码。"},
    "connection_failed": {"en": "Connection failed: {error}", "zh": "连接失败: {error}"},
    "disconnected_log": {"en": "Disconnected.", "zh": "已断开连接。"},
    "discovered_existing_vifs": {
        "en": "Discovered {count} existing VIF(s) from previous session.",
        "zh": "发现 {count} 个上一次会话残留的 VIF。",
    },
    "scanning_on": {"en": "Scanning on {radio}...", "zh": "正在 {radio} 上扫描..."},
    "scan_complete": {
        "en": "Scan complete. Found {count} AP(s).",
        "zh": "扫描完成。发现 {count} 个 AP。",
    },
    "scan_failed": {"en": "Scan failed: {error}", "zh": "扫描失败: {error}"},
    "vif_op_in_progress": {
        "en": "Another VIF operation is in progress.",
        "zh": "另一个 VIF 操作正在进行中。",
    },
    "wired_op_in_progress": {
        "en": "Another wired operation is in progress.",
        "zh": "另一个有线操作正在进行中。",
    },
    "creating_vif": {
        "en": "Creating VIF-{index} -> {ssid} ({bssid})...",
        "zh": "正在创建 VIF-{index} -> {ssid} ({bssid})...",
    },
    "vif_created": {"en": "VIF-{index} created successfully.", "zh": "VIF-{index} 创建成功。"},
    "create_vif_failed": {"en": "Create VIF failed: {error}", "zh": "创建 VIF 失败: {error}"},
    "invalid_vif_psk": {
        "en": "Enter an 8–63 byte Wi-Fi passphrase on one line or a 64-digit hexadecimal PSK.",
        "zh": "请输入 8–63 字节的单行 Wi-Fi 密码，或 64 个十六进制字符组成的 PSK。",
    },
    "invalid_vif_wep_key": {
        "en": "WEP requires a 5- or 13-character key, or 10/26 hexadecimal digits.",
        "zh": "WEP 需要 5 或 13 字符密钥，或 10/26 位十六进制密钥。",
    },
    "invalid_vif_open_key": {
        "en": "Open networks do not accept a Wi-Fi key.",
        "zh": "开放网络不应填写 Wi-Fi 密码。",
    },
    "invalid_vif_encryption": {
        "en": "Choose a supported wireless security mode.",
        "zh": "请选择支持的无线加密模式。",
    },
    "vif_compat_invalid_target": {
        "en": "Choose a specific BSSID on a 5 GHz radio to use 20 MHz compatibility.",
        "zh": "请在 5 GHz 射频上选中具体的 BSSID，再使用 20 MHz 兼容模式。",
    },
    "vif_compat_unsupported": {
        "en": "20 MHz compatibility requires SSH and supplicant control on the router.",
        "zh": "20 MHz 兼容模式需要 SSH 可用，且设备固件提供 wpa_supplicant 控制。",
    },
    "vif_compat_failed": {
        "en": "Could not apply 20 MHz compatibility on the router ({error}).",
        "zh": "设备未能应用 20 MHz 兼容模式（{error}）。",
    },
    "deleting_vif": {"en": "Deleting VIF-{index}...", "zh": "正在删除 VIF-{index}..."},
    "vif_deleted": {"en": "VIF-{index} deleted.", "zh": "VIF-{index} 已删除。"},
    "deleting_vifs": {
        "en": "Deleting VIFs: {indices}...",
        "zh": "正在删除 VIF：{indices}...",
    },
    "vifs_deleted": {"en": "VIFs deleted: {indices}.", "zh": "VIF 已删除：{indices}。"},
    "reconnect": {"en": "Reconnect", "zh": "重连"},
    "reconnecting_vifs": {
        "en": "Reconnecting VIFs: {indices}...",
        "zh": "正在重连 VIF：{indices}...",
    },
    "vifs_reconnect_done": {"en": "Reconnect finished.", "zh": "重连完成。"},
    "delete_vif_failed": {"en": "Delete VIF failed: {error}", "zh": "删除 VIF 失败: {error}"},
    # ScanPanel
    "radio": {"en": "Radio:", "zh": "Radio:"},
    "scan": {"en": "Scan", "zh": "扫描"},
    "associate": {"en": "Associate", "zh": "关联"},
    "encryption_label": {"en": "Encryption:", "zh": "加密方式:"},
    "password_label": {"en": "Password:", "zh": "密码:"},
    "create_vif_btn": {"en": "Create Wireless Client", "zh": "创建无线客户端"},
    "count_label": {"en": "Count:", "zh": "数量:"},
    "max_vifs_reached": {
        "en": "Cannot create {requested} VIFs: limit is {max}, already have {existing}.",
        "zh": "无法创建 {requested} 个 VIF：上限 {max}，已有 {existing} 个。",
    },
    "batch_start": {
        "en": "Starting batch: {count} VIF(s) -> {ssid} ({bssid})",
        "zh": "开始批量创建：{count} 个 VIF -> {ssid} ({bssid})",
    },
    "batch_completed": {
        "en": "Batch creation completed.",
        "zh": "批量创建完成。",
    },
    "batch_create_incomplete": {
        "en": "Created {created}/{count} VIFs. See the log for individual failures.",
        "zh": "已创建 {created}/{count} 个 VIF。失败详情见日志。",
    },
    "vif_online": {"en": "VIF-{index} online, IP: {ip}", "zh": "VIF-{index} 在线，IP: {ip}"},
    "vif_offline": {
        "en": "VIF-{index} associated but no IP (DHCP failed)",
        "zh": "VIF-{index} 已关联但未获取 IP（DHCP 失败）",
    },
    "vif_disconnect": {
        "en": "VIF-{index} wireless association failed",
        "zh": "VIF-{index} 无线关联失败",
    },
    "cleanup_vifs": {
        "en": "Cleaning up VIFs on the device...",
        "zh": "正在清理设备上的 VIF...",
    },
    "deleting_all_vifs": {
        "en": "Deleting all VIFs...",
        "zh": "正在删除所有 VIF...",
    },
    "all_vifs_deleted": {
        "en": "All VIFs deleted.",
        "zh": "所有 VIF 已删除。",
    },
    "cleanup_skipped_lan_change": {
        "en": (
            "Skipping VIF cleanup: a LAN IP change is in progress. "
            "Residual VIFs will be discovered on next connect."
        ),
        "zh": "跳过 VIF 清理：LAN IP 修改进行中。残留 VIF 将在下次连接时自动发现。",
    },
    "scan_unavailable": {"en": "Scan Unavailable", "zh": "扫描不可用"},
    "scan_blocked_max_vifs": {
        "en": "VIF count reached hardware limit ({max}). Scan unavailable. Delete some VIFs first.",
        "zh": "VIF 数量已达硬件上限（{max}），扫描功能不可用。请先删除部分 VIF。",
    },
    "table_header_ssid": {"en": "SSID", "zh": "SSID"},
    "table_header_bssid": {"en": "BSSID", "zh": "BSSID"},
    "table_header_ch": {"en": "Ch", "zh": "信道"},
    "table_header_signal": {"en": "Signal", "zh": "信号"},
    "table_header_encryption": {"en": "Encryption", "zh": "加密"},
    # VifPanel
    "virtual_interfaces": {"en": "Virtual Interfaces", "zh": "虚拟接口"},
    "table_header_index": {"en": "Index", "zh": "序号"},
    "table_header_radio": {"en": "Radio", "zh": "Radio"},
    "table_header_status": {"en": "Status", "zh": "状态"},
    "delete_selected": {"en": "Delete Selected", "zh": "删除选中"},
    "delete_all": {"en": "Delete All", "zh": "全部删除"},
    "creating": {"en": "creating...", "zh": "创建中..."},
    # ClientPanel
    "virtual_clients": {"en": "Virtual Clients", "zh": "虚拟客户端"},
    "client_interface": {"en": "Interface", "zh": "接口名称"},
    "client_radio": {"en": "Radio", "zh": "Radio"},
    "client_band": {"en": "Band", "zh": "频段"},
    "client_mac": {"en": "MAC Address", "zh": "MAC 地址"},
    "client_ip": {"en": "IP Address", "zh": "IP 地址"},
    "client_status": {"en": "Status", "zh": "状态"},
    "client_select": {"en": "Select", "zh": "选择"},
    "status_online": {"en": "online", "zh": "在线"},
    "status_offline": {"en": "offline", "zh": "离线"},
    "status_disconnect": {"en": "disconnect", "zh": "未关联"},
    # WiredPanel
    "tab_wired": {"en": "Virtual Wired Clients", "zh": "虚拟有线客户端"},
    "wired_group": {"en": "Virtual Wired Clients", "zh": "虚拟有线客户端"},
    "wired_count": {"en": "Count:", "zh": "数量:"},
    "wired_vlan": {"en": "VLAN ID (optional):", "zh": "VLAN ID（可选）:"},
    "wired_vlan_col": {"en": "VLAN", "zh": "VLAN"},
    "wired_vlan_placeholder": {"en": "1-4094 or leave empty", "zh": "1-4094 或留空"},
    "wired_create_btn": {"en": "Create Wired Clients", "zh": "创建有线客户端"},
    "wired_vlan_invalid": {
        "en": "VLAN ID must be 1-4094 or empty",
        "zh": "VLAN ID 须为 1–4094 的整数或留空",
    },
    "wired_no_clients": {
        "en": "No wired clients on the device.",
        "zh": "设备上没有虚拟有线客户端。",
    },
    "wired_refreshed": {
        "en": "Wired client list refreshed: {count}.",
        "zh": "有线客户端列表已刷新：共 {count} 个。",
    },
    "wired_created_done": {
        "en": "Created {ok}/{total} wired clients.",
        "zh": "创建完成：成功 {ok}/{total} 个。",
    },
    "wired_probe_failed": {
        "en": "Wired client probe failed (device unreachable); keeping current view.",
        "zh": "有线客户端探测失败（设备不可达），保留当前视图。",
    },
    "policy_route_failed": {
        "en": "Failed to provision policy routes: {error}",
        "zh": "策略路由补齐失败：{error}",
    },
    "report_store_failed": {
        "en": "Could not persist monitoring report records: {error}",
        "zh": "无法保存监控报告记录：{error}",
    },
    "report_inventory_failed": {
        "en": "Could not confirm the client inventory for monitoring reports: {error}",
        "zh": "无法确认监控报告的客户端配置清单：{error}",
    },
    "cleanup_wired": {"en": "Cleaning up wired clients...", "zh": "正在清理虚拟有线客户端..."},
    "cleanup_failed": {"en": "Cleanup failed: {error}", "zh": "清理失败：{error}"},
    "device_connecting": {
        "en": "Device {id} is still connecting; retry the removal when it finishes.",
        "zh": "设备 {id} 仍在连接中，请在连接结束后重试移除。",
    },
    "device_removing": {
        "en": "Device {id} is being removed; connect was refused.",
        "zh": "设备 {id} 正在移除中，已拒绝连接。",
    },
    "device_removal_in_progress": {
        "en": "Device {id} is already being removed.",
        "zh": "设备 {id} 正在移除中。",
    },
    "device_removed": {
        "en": "Device {id} has been removed.",
        "zh": "设备 {id} 已移除。",
    },
    # Tabs
    "tab_scan_create": {"en": "Virtual Wireless Clients", "zh": "虚拟无线客户端"},
    "tab_clients": {"en": "Clients", "zh": "客户端"},
    # SystemPanel
    "tab_system": {"en": "System", "zh": "系统信息"},
    "board_info": {"en": "Board Info", "zh": "设备信息"},
    "model": {"en": "Model", "zh": "型号"},
    "os": {"en": "OS", "zh": "系统"},
    "kernel": {"en": "Kernel", "zh": "内核"},
    "system_stats": {"en": "System Stats", "zh": "系统状态"},
    "uptime": {"en": "Uptime", "zh": "运行时间"},
    "cpu_load": {"en": "CPU Load", "zh": "CPU 负载"},
    "memory": {"en": "Memory", "zh": "内存"},
    "storage": {"en": "Storage", "zh": "存储"},
    "temperature": {"en": "Temperature", "zh": "温度"},
    "fan_control": {"en": "Fan Control", "zh": "风扇控制"},
    "fan_auto": {"en": "Auto", "zh": "自动"},
    "fan_on": {"en": "On", "zh": "开启"},
    "fan_off": {"en": "Off", "zh": "关闭"},
    "refresh": {"en": "Refresh", "zh": "刷新"},
    "refresh_interval": {"en": "Refresh interval:", "zh": "刷新间隔:"},
    "lan_network": {"en": "LAN Network", "zh": "LAN 网络"},
    "current_lan_ip": {"en": "Current LAN IP:", "zh": "当前 LAN IP:"},
    "new_lan_ip": {"en": "New LAN IP:", "zh": "新 LAN IP:"},
    "apply": {"en": "Apply", "zh": "应用"},
    "lan_ip_warning": {
        "en": "Applying will drop the connection and auto-reconnect to the new address.",
        "zh": "应用将立即断开连接，并自动重连到新地址。",
    },
    "lan_ip_busy": {
        "en": "Stop capture and VIF operations first.",
        "zh": "请先停止抓包和 VIF 操作。",
    },
    "lan_ip_success": {
        "en": "LAN IP changed to {ip}. Reconnected.",
        "zh": "LAN IP 已改为 {ip}，重连成功。",
    },
    "lan_ip_write_error": {
        "en": "Failed to change LAN IP: {error}",
        "zh": "修改 LAN IP 失败: {error}",
    },
    "lan_ip_reconnect_error": {
        "en": (
            "LAN IP is now {ip}, but reconnect failed: {error}. "
            "Make sure this PC is on the new subnet (Windows: ipconfig /renew, "
            "or replug the cable), then enter {ip} in the connection bar and "
            "connect manually."
        ),
        "zh": (
            "LAN IP 已改为 {ip}，但重连失败: {error}。"
            "请确认 PC 已获取新网段 IP（可执行 ipconfig /renew 或重新插拔网线），"
            "然后在连接栏输入 {ip} 手动连接。"
        ),
    },
    "pkg_install": {"en": "Package Install", "zh": "软件包安装"},
    "pkg_path": {"en": "APK folder:", "zh": "APK 目录:"},
    "pkg_browse": {"en": "Browse...", "zh": "浏览..."},
    "pkg_browse_title": {"en": "Select folder containing .apk files", "zh": "选择包含 .apk 的目录"},
    "pkg_install_btn": {"en": "Install", "zh": "安装"},
    "pkg_no_apks": {"en": "No .apk files found in {path}", "zh": "{path} 下没有 .apk 文件"},
    "pkg_install_ok": {"en": "Packages installed.", "zh": "软件包安装完成。"},
    "pkg_install_failed": {"en": "Package install failed.", "zh": "软件包安装失败。"},
    "lan_change_busy_op": {
        "en": "A LAN IP change is in progress. Try again when it finishes.",
        "zh": "LAN IP 修改进行中，请稍后再试。",
    },
    "clients_refreshed": {
        "en": "Client list refreshed: {count} on device.",
        "zh": "客户端列表已刷新：设备上共有 {count} 个。",
    },
    "fan_mode_set": {"en": "Fan mode: {mode}", "zh": "风扇模式: {mode}"},
    "fan_mode_failed": {"en": "Failed to set fan mode", "zh": "设置风扇模式失败"},
    # CapturePanel
    "tab_capture": {"en": "Capture", "zh": "抓包"},
    "cap_config": {"en": "Capture Config", "zh": "抓包配置"},
    "cap_2g": {"en": "2.4G (phy0)", "zh": "2.4G (phy0)"},
    "cap_5g": {"en": "5G (phy1)", "zh": "5G (phy1)"},
    "cap_channel": {"en": "Channel", "zh": "信道"},
    "cap_bandwidth": {"en": "Bandwidth", "zh": "带宽"},
    "cap_save_path": {"en": "Save Path", "zh": "保存路径"},
    "cap_browse": {"en": "Browse…", "zh": "浏览…"},
    "cap_browse_title": {"en": "Select Save Folder", "zh": "选择保存目录"},
    "cap_browse_up": {"en": "Up", "zh": "上一级"},
    "cap_browse_select": {"en": "Select This Folder", "zh": "选择此文件夹"},
    "cap_browse_cancel": {"en": "Cancel", "zh": "取消"},
    "cap_browse_empty": {"en": "No subfolders here", "zh": "此目录下没有子目录"},
    "cap_browse_loading": {"en": "Loading…", "zh": "加载中…"},
    "cap_browse_load_failed": {"en": "Failed to list: {error}", "zh": "读取目录失败: {error}"},
    "cap_browse_roots": {"en": "This PC", "zh": "此电脑"},
    "resolved_save_dir": {"en": "Saves to: {dir}", "zh": "实际保存到：{dir}"},
    "cap_start": {"en": "Start Capture", "zh": "开始抓包"},
    "cap_stop": {"en": "Stop Capture", "zh": "停止抓包"},
    "cap_status": {"en": "Capture Status", "zh": "抓包状态"},
    "cap_col_iface": {"en": "Interface", "zh": "接口"},
    "cap_col_state": {"en": "State", "zh": "状态"},
    "cap_col_channel": {"en": "Channel", "zh": "信道"},
    "cap_col_packets": {"en": "Packets", "zh": "包数"},
    "cap_col_size": {"en": "Size", "zh": "大小"},
    "cap_capturing": {"en": "Capturing", "zh": "抓包中"},
    "cap_stopped": {"en": "Stopped", "zh": "已停止"},
    "cap_idle": {"en": "Idle", "zh": "空闲"},
    # ---- Web backend additions (worker detail lines, bilingual) ----
    "w_create_step": {
        "en": "[{step}/{total}] Creating VIF-{index} -> {ssid} ({bssid})...",
        "zh": "[{step}/{total}] 正在创建 VIF-{index} -> {ssid} ({bssid})...",
    },
    "w_create_failed": {
        "en": "[{step}/{total}] VIF-{index} creation failed: {error}",
        "zh": "[{step}/{total}] VIF-{index} 创建失败: {error}",
    },
    "w_created_waiting": {
        "en": "[{step}/{total}] VIF-{index} created, waiting for association...",
        "zh": "[{step}/{total}] VIF-{index} 已创建，等待关联...",
    },
    "w_assoc_done": {
        "en": "[{step}/{total}] VIF-{index} associated (after {seconds}s)",
        "zh": "[{step}/{total}] VIF-{index} 已关联（用时 {seconds}s）",
    },
    "w_assoc_timeout": {
        "en": "[{step}/{total}] VIF-{index} association timeout ({timeout}s)",
        "zh": "[{step}/{total}] VIF-{index} 关联超时（{timeout}s）",
    },
    "w_dhcp_start": {
        "en": "[{step}/{total}] VIF-{index} starting DHCP...",
        "zh": "[{step}/{total}] VIF-{index} 开始 DHCP...",
    },
    "w_dhcp_ok": {
        "en": "[{step}/{total}] VIF-{index} DHCP success: {ip}",
        "zh": "[{step}/{total}] VIF-{index} DHCP 成功: {ip}",
    },
    "w_dhcp_attempt": {
        "en": "[{step}/{total}] VIF-{index} DHCP attempt {attempt}/{retries}...",
        "zh": "[{step}/{total}] VIF-{index} DHCP 第 {attempt}/{retries} 次尝试...",
    },
    "w_dhcp_ok_delayed": {
        "en": "[{step}/{total}] VIF-{index} DHCP success (delayed): {ip}",
        "zh": "[{step}/{total}] VIF-{index} DHCP 成功（延迟）: {ip}",
    },
    "w_dhcp_failed": {
        "en": "[{step}/{total}] VIF-{index} DHCP failed after {retries} attempts",
        "zh": "[{step}/{total}] VIF-{index} DHCP 失败（已尝试 {retries} 次）",
    },
    "w_rc_skip_online": {
        "en": "VIF-{index} already online ({ip}), skipped",
        "zh": "VIF-{index} 已在线（{ip}），跳过",
    },
    "w_rc_redo_dhcp": {
        "en": "VIF-{index} associated without IP, redoing DHCP...",
        "zh": "VIF-{index} 已关联但无 IP，重新执行 DHCP...",
    },
    "w_rc_reassoc": {
        "en": "VIF-{index} not associated, re-associating...",
        "zh": "VIF-{index} 未关联，正在重新关联...",
    },
    "w_rc_timeout": {
        "en": "VIF-{index} re-association timeout, skipped",
        "zh": "VIF-{index} 重新关联超时，跳过",
    },
    "w_rc_dhcp_attempt": {
        "en": "VIF-{index} DHCP attempt {attempt}/{retries}...",
        "zh": "VIF-{index} DHCP 第 {attempt}/{retries} 次尝试...",
    },
    "w_rc_dhcp_ok": {
        "en": "VIF-{index} DHCP success: {ip}",
        "zh": "VIF-{index} DHCP 成功: {ip}",
    },
    "w_rc_dhcp_ok_delayed": {
        "en": "VIF-{index} DHCP success (delayed): {ip}",
        "zh": "VIF-{index} DHCP 成功（延迟）: {ip}",
    },
    "w_rc_dhcp_failed": {
        "en": "VIF-{index} DHCP failed after {retries} attempts",
        "zh": "VIF-{index} DHCP 失败（已尝试 {retries} 次）",
    },
    "delete_vifs_error": {
        "en": "Delete VIFs {indices} failed: {error}",
        "zh": "删除 VIF {indices} 失败: {error}",
    },
    "wired_setup_failed": {
        "en": "Wired client setup failed: {error}",
        "zh": "有线客户端准备失败: {error}",
    },
    "wired_step_ok": {
        "en": "[{step}/{total}] Wired client {index} online: {mac} -> {ip}",
        "zh": "[{step}/{total}] 有线客户端 {index} 在线: {mac} -> {ip}",
    },
    "wired_step_offline": {
        "en": "[{step}/{total}] Wired client {index} offline: {mac} (no IP after {timeout}s)",
        "zh": "[{step}/{total}] 有线客户端 {index} 离线: {mac}（{timeout}s 内未获取 IP）",
    },
    "wired_step_failed": {
        "en": "[{step}/{total}] Wired client {index} creation failed: {error}",
        "zh": "[{step}/{total}] 有线客户端 {index} 创建失败: {error}",
    },
    "wired_delete_failed": {
        "en": "Delete wired client {index} failed: {error}",
        "zh": "删除有线客户端 {index} 失败: {error}",
    },
    "wired_apply_failed": {
        "en": "Apply after deletes failed: {error}",
        "zh": "删除后应用配置失败: {error}",
    },
    "lan_changing": {
        "en": "Changing LAN IP to {ip} (writing UCI)...",
        "zh": "正在修改 LAN IP 为 {ip}（写入 UCI）...",
    },
    "lan_reloading": {"en": "Reloading network...", "zh": "正在重载网络..."},
    "lan_reload_closed": {
        "en": "Network reload connection closed ({error}); proceeding to reconnect...",
        "zh": "网络重载连接已断开（{error}），继续重连...",
    },
    "lan_waiting_device": {
        "en": "Waiting for device at {ip}...",
        "zh": "等待设备在 {ip} 上线...",
    },
    "capture_in_progress": {
        "en": "Capture already in progress.",
        "zh": "已有抓包任务进行中。",
    },
    "cap_create_monitor_failed": {
        "en": "Failed to create monitor {iface}",
        "zh": "创建 monitor {iface} 失败",
    },
    "cap_set_channel_failed": {
        "en": "Failed to set capture channel on {iface}: {error}",
        "zh": "设置 {iface} 的抓包信道失败：{error}",
    },
    "cap_run_failed": {
        "en": "Capture run failed on {iface}: {error}",
        "zh": "{iface} 的抓包运行失败：{error}",
    },
    "cap_started_msg": {
        "en": "Capture started: {iface} ch{channel} {bandwidth}",
        "zh": "抓包已开始: {iface} 信道{channel} {bandwidth}",
    },
    "cap_tcpdump_failed": {"en": "Failed to start tcpdump", "zh": "tcpdump 启动失败"},
    "cap_file_error": {"en": "File write error: {error}", "zh": "文件写入错误: {error}"},
    "cap_stopped_msg": {
        "en": "Capture stopped: {iface}. {packets} packets.",
        "zh": "抓包已停止: {iface}。共 {packets} 包。",
    },
    "uploading_file": {"en": "Uploading {name}...", "zh": "正在上传 {name}..."},
    "upload_failed": {"en": "Upload failed: {error}", "zh": "上传失败: {error}"},
    "installing_pkgs": {
        "en": "Installing packages on the device...",
        "zh": "正在设备上安装软件包...",
    },
    "install_failed": {"en": "Install failed: {error}", "zh": "安装失败: {error}"},
    "pkg_missing_deps": {
        "en": "Missing dependency packages: {packages}. Upload their .apk files together "
        "with the selection — order does not matter; one install resolves them all.",
        "zh": "缺少依赖包: {packages}。请把这些 .apk 与所选文件一并上传"
        "——无需讲究顺序，同一次安装会自行解析依赖。",
    },
    "not_connected": {
        "en": "Not connected to a device.",
        "zh": "尚未连接设备。",
    },
    # ---- Business simulation (large-file download) ----
    "sim_started": {
        "en": "Simulation started: {count} client(s) -> {url}",
        "zh": "仿真开始：{count} 个客户端 -> {url}",
    },
    "sim_started_continuous": {
        "en": (
            "Continuous random download started: {count} client(s), "
            "{presets} preset files, until stopped."
        ),
        "zh": "持续随机下载已启动：{count} 个客户端，{presets} 个预置文件，点击停止后结束。",
    },
    "sim_url_required": {
        "en": "A download URL or preset pool is required.",
        "zh": "需要下载链接或预置链接池。",
    },
    "sim_invalid_url": {
        "en": "Invalid download URL: {error}",
        "zh": "下载链接无效：{error}",
    },
    "sim_capacity_exhausted": {
        "en": (
            "Continuous simulation allows {limit} eligible clients per client type; "
            "requested {eligible}, already running {running}."
        ),
        "zh": (
            "持续仿真每类客户端最多 {limit} 个；本次请求 {eligible} 个，已有 {running} 个运行。"
        ),
    },
    "sim_stop_unconfirmed": {
        "en": "Download stop was not confirmed; clients remain running: {error}",
        "zh": "未确认下载已停止，客户端仍保持运行：{error}",
    },
    "sim_start_cancelled": {
        "en": "Simulation start was cancelled by a stop or shutdown request.",
        "zh": "仿真启动已因停止或退出请求取消。",
    },
    "sim_queued": {
        "en": "{count} client(s) queued (concurrency cap {cap}).",
        "zh": "{count} 个客户端排队（并发上限 {cap}）。",
    },
    "sim_stopped": {
        "en": "Simulation stopped ({count} client(s)).",
        "zh": "仿真已停止（{count} 个客户端）。",
    },
    "sim_finished": {
        "en": "Simulation finished: {ok} succeeded, {fail} failed.",
        "zh": "仿真完成：成功 {ok} 个，失败 {fail} 个。",
    },
    "sim_tool_missing": {
        "en": "Device is missing the download tool (curl).",
        "zh": "设备缺少下载工具（curl）。",
    },
    "sim_ssh_unreachable": {
        "en": (
            "Cannot reach the device over SSH (port 22). Start the SSH service on the device first."
        ),
        "zh": "无法通过 SSH 连接设备（22 端口不通），请先在设备上开启 SSH 服务。",
    },
    "sim_busy": {
        "en": "A simulation is already running.",
        "zh": "已有仿真在运行。",
    },
    "sim_unknown_type": {
        "en": "Unknown simulation type: {type}",
        "zh": "未知的业务类型：{type}",
    },
    "sim_launch_failed": {
        "en": "Failed to launch downloads: {error}",
        "zh": "启动下载失败: {error}",
    },
    "sim_stall": {
        "en": "Client {index} has made no progress for 5 minutes (still marked running).",
        "zh": "客户端 {index} 已 5 分钟无进展（仍标记为下载中）。",
    },
    "sim_poll_error": {
        "en": "Simulation poll error: {error}",
        "zh": "仿真轮询错误: {error}",
    },
    "server_stopping": {
        "en": "Shutting down: cleaning up device...",
        "zh": "正在退出：清理设备...",
    },
    "shutdown_done": {"en": "Cleanup finished. Bye!", "zh": "清理完成，再见！"},
}


def tr(key: str, lang: str = "en", **kwargs: object) -> str:
    """Translate *key* into *lang* ('en'|'zh') with ``{placeholder}`` formatting."""
    entry = TRANSLATIONS.get(key)
    if entry is None:
        text = key
    else:
        text = entry.get(lang, entry.get("en", key))
    if kwargs:
        try:
            text = text.format(**kwargs)
        except (KeyError, IndexError):
            pass
    return text


def config_path() -> Path:
    """Config file holding the persisted language / last-host preferences.

    Lives beside the tool (``<tool folder>/data/config.json``), not in the
    user's home directory.
    """
    return data_dir() / "config.json"


def load_language() -> str:
    """Load the persisted language ('en' default)."""
    try:
        with _lock, open(config_path()) as f:
            lang = json.load(f).get("language", "en")
        return lang if lang in ("en", "zh") else "en"
    except (OSError, json.JSONDecodeError):
        return "en"


def _update_config(updates: dict) -> None:
    """Merge key/values into the shared config file (best-effort)."""
    try:
        with _lock:
            data: dict = {}
            try:
                with open(config_path()) as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                pass
            data.update(updates)
            with open(config_path(), "w") as f:
                json.dump(data, f)
    except OSError:
        pass


def save_language(lang: str) -> None:
    """Persist the language, merging into the shared config file."""
    if lang in ("en", "zh"):
        _update_config({"language": lang})


DEFAULT_HOST = "192.168.1.1"


def load_last_host() -> str:
    """Last-entered BPi address (default 192.168.1.1)."""
    try:
        with _lock, open(config_path()) as f:
            host = json.load(f).get("last_host", "")
        return str(host) or DEFAULT_HOST
    except (OSError, json.JSONDecodeError):
        return DEFAULT_HOST


def save_last_host(host: str) -> None:
    """Remember the last-entered BPi address (feedback: no re-typing)."""
    host = (host or "").strip()
    if host:
        _update_config({"last_host": host})
