/**
 * Translation table for the web UI.
 *
 * Keys cover the whole UI plus backend log strings surfaced in the log
 * panel; every entry is fully bilingual (en/zh).
 */

export type Lang = 'en' | 'zh';

export interface Translations {
  [key: string]: { en: string; zh: string };
}

export const translations: Translations = {
  // ConnectionBar
  bpi_address: { en: 'Device address:', zh: '设备地址:' },
  username: { en: 'Username:', zh: '用户名:' },
  password: { en: 'Password:', zh: '密码:' },
  connect: { en: 'Connect', zh: '连接' },
  disconnect: { en: 'Disconnect', zh: '断开' },
  disconnected: { en: 'Disconnected', zh: '未连接' },
  connected: { en: 'Connected', zh: '已连接' },
  language: { en: 'Language:', zh: '语言:' },
  theme_light: { en: 'Switch to light theme', zh: '切换到白天主题' },
  theme_dark: { en: 'Switch to dark theme', zh: '切换到深色主题' },
  // MainWindow log messages
  connecting_to: { en: 'Connecting to {host}...', zh: '正在连接 {host}...' },
  connected_found_radios: {
    en: 'Connected. Found {count} radio(s).',
    zh: '已连接。发现 {count} 个 Radio。',
  },
  auth_failed: { en: 'Authentication failed. Check password.', zh: '认证失败，请检查密码。' },
  connection_failed: { en: 'Connection failed: {error}', zh: '连接失败: {error}' },
  disconnected_log: { en: 'Disconnected.', zh: '已断开连接。' },
  discovered_existing_vifs: {
    en: 'Discovered {count} existing VIF(s) from previous session.',
    zh: '发现 {count} 个上一次会话残留的 VIF。',
  },
  scanning_on: { en: 'Scanning on {radio}...', zh: '正在 {radio} 上扫描...' },
  scan_complete: {
    en: 'Scan complete. Found {count} AP(s).',
    zh: '扫描完成。发现 {count} 个 AP。',
  },
  scan_failed: { en: 'Scan failed: {error}', zh: '扫描失败: {error}' },
  vif_op_in_progress: {
    en: 'Another VIF operation is in progress.',
    zh: '另一个 VIF 操作正在进行中。',
  },
  creating_vif: {
    en: 'Creating VIF-{index} -> {ssid} ({bssid})...',
    zh: '正在创建 VIF-{index} -> {ssid} ({bssid})...',
  },
  vif_created: { en: 'VIF-{index} created successfully.', zh: 'VIF-{index} 创建成功。' },
  create_vif_failed: { en: 'Create VIF failed: {error}', zh: '创建 VIF 失败: {error}' },
  invalid_vif_psk: {
    en: 'Enter an 8–63 byte Wi-Fi passphrase on one line or a 64-digit hexadecimal PSK.',
    zh: '请输入 8–63 字节的单行 Wi-Fi 密码，或 64 个十六进制字符组成的 PSK。',
  },
  invalid_vif_wep_key: {
    en: 'WEP requires a 5- or 13-character key, or 10/26 hexadecimal digits.',
    zh: 'WEP 需要 5 或 13 字符密钥，或 10/26 位十六进制密钥。',
  },
  invalid_vif_open_key: {
    en: 'Open networks do not accept a Wi-Fi key.',
    zh: '开放网络不应填写 Wi-Fi 密码。',
  },
  invalid_vif_encryption: {
    en: 'Choose a supported wireless security mode.',
    zh: '请选择支持的无线加密模式。',
  },
  deleting_vif: { en: 'Deleting VIF-{index}...', zh: '正在删除 VIF-{index}...' },
  vif_deleted: { en: 'VIF-{index} deleted.', zh: 'VIF-{index} 已删除。' },
  deleting_vifs: {
    en: 'Deleting VIFs: {indices}...',
    zh: '正在删除 VIF：{indices}...',
  },
  vifs_deleted: { en: 'VIFs deleted: {indices}.', zh: 'VIF 已删除：{indices}。' },
  reconnect: { en: 'Reconnect', zh: '重连' },
  reconnecting_vifs: {
    en: 'Reconnecting VIFs: {indices}...',
    zh: '正在重连 VIF：{indices}...',
  },
  vifs_reconnect_done: { en: 'Reconnect finished.', zh: '重连完成。' },
  delete_vif_failed: { en: 'Delete VIF failed: {error}', zh: '删除 VIF 失败: {error}' },
  // ScanPanel
  radio: { en: 'Radio:', zh: 'Radio:' },
  scan: { en: 'Scan', zh: '扫描' },
  associate: { en: 'Associate', zh: '关联' },
  encryption_label: { en: 'Encryption:', zh: '加密方式:' },
  password_label: { en: 'Password:', zh: '密码:' },
  vif_link_mode: { en: 'Link mode', zh: '连接模式' },
  vif_link_mode_auto: { en: 'Auto negotiation', zh: '自动协商' },
  vif_link_mode_compat: { en: '20 MHz compatibility', zh: '20 MHz 兼容模式' },
  create_vif_btn: { en: 'Create Wireless Client', zh: '创建无线客户端' },
  count_label: { en: 'Count:', zh: '数量:' },
  empty_scan: {
    en: 'No results yet. Pick a radio and start a scan.',
    zh: '暂无结果，选择 Radio 后开始扫描。',
  },
  empty_clients: {
    en: 'No wireless clients yet. Scan and create one.',
    zh: '还没有无线客户端，扫描后创建一个。',
  },
  max_vifs_reached: {
    en: 'Cannot create {requested} VIFs: limit is {max}, already have {existing}.',
    zh: '无法创建 {requested} 个 VIF：上限 {max}，已有 {existing} 个。',
  },
  batch_start: {
    en: 'Starting batch: {count} VIF(s) -> {ssid} ({bssid})',
    zh: '开始批量创建：{count} 个 VIF -> {ssid} ({bssid})',
  },
  batch_completed: {
    en: 'Batch creation completed.',
    zh: '批量创建完成。',
  },
  vif_online: { en: 'VIF-{index} online, IP: {ip}', zh: 'VIF-{index} 在线，IP: {ip}' },
  vif_offline: {
    en: 'VIF-{index} associated but no IP (DHCP failed)',
    zh: 'VIF-{index} 已关联但未获取 IP（DHCP 失败）',
  },
  vif_disconnect: {
    en: 'VIF-{index} wireless association failed',
    zh: 'VIF-{index} 无线关联失败',
  },
  cleanup_vifs: {
    en: 'Cleaning up VIFs on the device...',
    zh: '正在清理设备上的 VIF...',
  },
  deleting_all_vifs: {
    en: 'Deleting all VIFs...',
    zh: '正在删除所有 VIF...',
  },
  all_vifs_deleted: {
    en: 'All VIFs deleted.',
    zh: '所有 VIF 已删除。',
  },
  cleanup_skipped_lan_change: {
    en:
      'Skipping VIF cleanup: a LAN IP change is in progress. ' +
      'Residual VIFs will be discovered on next connect.',
    zh: '跳过 VIF 清理：LAN IP 修改进行中。残留 VIF 将在下次连接时自动发现。',
  },
  scan_unavailable: { en: 'Scan Unavailable', zh: '扫描不可用' },
  scan_blocked_max_vifs: {
    en: 'VIF count reached hardware limit ({max}). Scan unavailable. Delete some VIFs first.',
    zh: 'VIF 数量已达硬件上限（{max}），扫描功能不可用。请先删除部分 VIF。',
  },
  table_header_ssid: { en: 'SSID', zh: 'SSID' },
  table_header_bssid: { en: 'BSSID', zh: 'BSSID' },
  table_header_ch: { en: 'Ch', zh: '信道' },
  table_header_signal: { en: 'Signal', zh: '信号' },
  table_header_encryption: { en: 'Encryption', zh: '加密' },
  // VifPanel
  virtual_interfaces: { en: 'Virtual Interfaces', zh: '虚拟接口' },
  table_header_index: { en: 'Index', zh: '序号' },
  table_header_radio: { en: 'Radio', zh: 'Radio' },
  table_header_status: { en: 'Status', zh: '状态' },
  delete_selected: { en: 'Delete Selected', zh: '删除选中' },
  client_export: { en: 'Export', zh: '导出' },
  delete_all: { en: 'Delete All', zh: '全部删除' },
  creating: { en: 'creating...', zh: '创建中...' },
  // ClientPanel
  virtual_clients: { en: 'Virtual Clients', zh: '虚拟客户端' },
  client_interface: { en: 'Interface', zh: '接口名称' },
  client_radio: { en: 'Radio', zh: 'Radio' },
  client_band: { en: 'Band', zh: '频段' },
  client_mac: { en: 'MAC', zh: 'MAC' },
  client_ip: { en: 'IP Address', zh: 'IP 地址' },
  client_status: { en: 'Status', zh: '状态' },
  client_select: { en: 'Select', zh: '选择' },
  status_online: { en: 'online', zh: '在线' },
  status_offline: { en: 'offline', zh: '离线' },
  status_disconnect: { en: 'disconnect', zh: '未关联' },
  // WiredPanel
  tab_wired: { en: 'Virtual Wired Clients', zh: '虚拟有线客户端' },
  wired_group: { en: 'Virtual Wired Clients', zh: '虚拟有线客户端' },
  wired_count: { en: 'Count:', zh: '数量:' },
  wired_vlan: { en: 'VLAN ID (optional):', zh: 'VLAN ID（可选）:' },
  wired_vlan_col: { en: 'VLAN', zh: 'VLAN' },
  wired_vlan_placeholder: { en: '1-4094 or leave empty', zh: '1-4094 或留空' },
  wired_create_btn: { en: 'Create Wired Clients', zh: '创建有线客户端' },
  wired_vlan_invalid: {
    en: 'VLAN ID must be 1-4094 or empty',
    zh: 'VLAN ID 须为 1–4094 的整数或留空',
  },
  wired_no_clients: {
    en: 'No wired clients on the device.',
    zh: '设备上没有虚拟有线客户端。',
  },
  wired_refreshed: {
    en: 'Wired client list refreshed: {count}.',
    zh: '有线客户端列表已刷新：共 {count} 个。',
  },
  wired_created_done: {
    en: 'Created {ok}/{total} wired clients.',
    zh: '创建完成：成功 {ok}/{total} 个。',
  },
  wired_probe_failed: {
    en: 'Wired client probe failed (device unreachable); keeping current view.',
    zh: '有线客户端探测失败（设备不可达），保留当前视图。',
  },
  cleanup_wired: { en: 'Cleaning up wired clients...', zh: '正在清理虚拟有线客户端...' },
  // Tabs
  tab_scan_create: { en: 'Virtual Wireless Clients', zh: '虚拟无线客户端' },
  tab_clients: { en: 'Clients', zh: '客户端' },
  // SystemPanel
  tab_system: { en: 'System', zh: '系统信息' },
  board_info: { en: 'Board Info', zh: '设备信息' },
  model: { en: 'Model', zh: '型号' },
  os: { en: 'OS', zh: '系统' },
  kernel: { en: 'Kernel', zh: '内核' },
  system_stats: { en: 'System Stats', zh: '系统状态' },
  uptime: { en: 'Uptime', zh: '运行时间' },
  cpu_load: { en: 'CPU Load', zh: 'CPU 负载' },
  memory: { en: 'Memory', zh: '内存' },
  storage: { en: 'Storage', zh: '存储' },
  temperature: { en: 'Temperature', zh: '温度' },
  fan_control: { en: 'Fan Control', zh: '风扇控制' },
  fan_auto: { en: 'Auto', zh: '自动' },
  fan_on: { en: 'On', zh: '开启' },
  fan_off: { en: 'Off', zh: '关闭' },
  refresh: { en: 'Refresh', zh: '刷新' },
  refresh_interval: { en: 'Refresh interval:', zh: '刷新间隔:' },
  lan_network: { en: 'LAN Network', zh: 'LAN 网络' },
  current_lan_ip: { en: 'Current LAN IP:', zh: '当前 LAN IP:' },
  new_lan_ip: { en: 'New LAN IP:', zh: '新 LAN IP:' },
  apply: { en: 'Apply', zh: '应用' },
  lan_ip_warning: {
    en: 'Applying will drop the connection and auto-reconnect to the new address.',
    zh: '应用将立即断开连接，并自动重连到新地址。',
  },
  lan_ip_busy: {
    en: 'Stop capture and VIF operations first.',
    zh: '请先停止抓包和 VIF 操作。',
  },
  lan_ip_success: {
    en: 'LAN IP changed to {ip}. Reconnected.',
    zh: 'LAN IP 已改为 {ip}，重连成功。',
  },
  lan_ip_write_error: {
    en: 'Failed to change LAN IP: {error}',
    zh: '修改 LAN IP 失败: {error}',
  },
  lan_ip_reconnect_error: {
    en:
      'LAN IP is now {ip}, but reconnect failed: {error}. ' +
      'Make sure this PC is on the new subnet (Windows: ipconfig /renew, ' +
      'or replug the cable), then enter {ip} in the connection bar and ' +
      'connect manually.',
    zh:
      'LAN IP 已改为 {ip}，但重连失败: {error}。' +
      '请确认 PC 已获取新网段 IP（可执行 ipconfig /renew 或重新插拔网线），' +
      '然后在连接栏输入 {ip} 手动连接。',
  },
  pkg_install: { en: 'Package Install', zh: '软件包安装' },
  pkg_path: { en: 'APK folder:', zh: 'APK 目录:' },
  pkg_browse: { en: 'Browse...', zh: '浏览...' },
  pkg_browse_title: { en: 'Select folder containing .apk files', zh: '选择包含 .apk 的目录' },
  pkg_install_btn: { en: 'Install', zh: '安装' },
  pkg_no_apks: { en: 'No .apk files found in {path}', zh: '{path} 下没有 .apk 文件' },
  pkg_install_ok: { en: 'Packages installed.', zh: '软件包安装完成。' },
  pkg_install_failed: { en: 'Package install failed.', zh: '软件包安装失败。' },
  lan_change_busy_op: {
    en: 'A LAN IP change is in progress. Try again when it finishes.',
    zh: 'LAN IP 修改进行中，请稍后再试。',
  },
  clients_refreshed: {
    en: 'Client list refreshed: {count} on device.',
    zh: '客户端列表已刷新：设备上共有 {count} 个。',
  },
  fan_mode_set: { en: 'Fan mode: {mode}', zh: '风扇模式: {mode}' },
  fan_mode_failed: { en: 'Failed to set fan mode', zh: '设置风扇模式失败' },
  // CapturePanel
  tab_capture: { en: 'Capture', zh: '抓包' },
  cap_config: { en: 'Capture Config', zh: '抓包配置' },
  cap_2g: { en: '2.4G (phy0)', zh: '2.4G (phy0)' },
  cap_5g: { en: '5G (phy1)', zh: '5G (phy1)' },
  cap_channel: { en: 'Channel', zh: '信道' },
  cap_bandwidth: { en: 'Bandwidth', zh: '带宽' },
  cap_follow_radio: { en: 'Follow each router’s active channel', zh: '跟随各路由器当前信道' },
  cap_radio_shared: {
    en: 'A connected virtual Wi-Fi client shares its radio’s channel with capture.',
    zh: '虚拟无线客户端连上 Wi‑Fi 后，同一射频上的抓包只能使用该客户端关联的信道。',
  },
  cap_radio_follow_hint: {
    en: 'Each selected band uses its current channel and bandwidth on each router. If a radio has no active channel, switch to manual settings.',
    zh: '每台路由器的所选频段各自使用当前信道和带宽。如果某个射频没有工作信道，请切换到手动设置。',
  },
  cap_radio_manual_hint: {
    en: 'When a client or access point is using the radio, match its current channel and bandwidth or turn follow mode back on. To capture another channel without interrupting the connection, use another radio or router.',
    zh: '如果该射频有客户端或无线热点在工作，请选择当前信道和带宽，或重新开启跟随模式。想保持连接并抓其他信道，请使用另一块射频或另一台路由器。',
  },
  cap_radio_capacity_hint: {
    en: 'At the Wi-Fi client limit, you can still try capturing on the current channel.',
    zh: '虚拟无线客户端数量达到上限时，仍可尝试在当前信道抓包。',
  },
  cap_save_path: { en: 'Save Path', zh: '保存路径' },
  cap_browse: { en: 'Browse…', zh: '浏览…' },
  cap_start: { en: 'Start Capture', zh: '开始抓包' },
  cap_stop: { en: 'Stop Capture', zh: '停止抓包' },
  cap_status: { en: 'Capture Status', zh: '抓包状态' },
  cap_col_iface: { en: 'Interface', zh: '接口' },
  cap_col_state: { en: 'State', zh: '状态' },
  cap_col_channel: { en: 'Channel', zh: '信道' },
  cap_col_packets: { en: 'Packets', zh: '包数' },
  cap_col_size: { en: 'Size', zh: '大小' },
  cap_capturing: { en: 'Capturing', zh: '抓包中' },
  cap_stopped: { en: 'Stopped', zh: '已停止' },
  cap_idle: { en: 'Idle', zh: '空闲' },

  // ── Web-only keys ──────────────────────────────────────────────
  exit: { en: 'Exit', zh: '退出' },
  exit_confirm_title: { en: 'Confirm Exit', zh: '退出确认' },
  exit_confirm: {
    en: 'Exit stops running simulations and cleans up residual virtual interfaces on the device. Continue?',
    zh: '退出会停止正在运行的仿真，并清理设备上的残留虚拟接口。确定退出吗？',
  },
  exit_started: { en: 'Cleaning up and shutting down...', zh: '正在清理并退出...' },
  exit_done: {
    en: 'Cleanup finished. You can close this browser tab.',
    zh: '清理完成，可以关闭此浏览器标签页。',
  },
  exit_failed: { en: 'Exit failed: {error}', zh: '退出失败: {error}' },
  close_hint: {
    en: 'Closing this tab exits the tool when no simulation is active. Running simulations keep the service alive; reopen the page to stop them. Exit stops simulations and cleans up devices.',
    zh: '没有运行中的仿真时，关闭标签页会退出工具。仿真运行期间服务会继续运行，可重新打开页面停止；点击退出会停止仿真并清理设备。',
  },
  close_hint_ok: { en: 'Got it', zh: '知道了' },
  cancel: { en: 'Cancel', zh: '取消' },
  ok: { en: 'OK', zh: '确定' },
  logs_title: { en: 'Logs', zh: '日志' },
  upload_apks: { en: 'APK files:', zh: 'APK 文件:' },
  select_apk_files: { en: 'Select .apk files', zh: '选择 .apk 文件' },
  pkg_hint: {
    en: 'Dependencies must be included: select every related .apk together — order does not matter, one install resolves them all.',
    zh: '依赖包需一并选择：请把相关 .apk 全部选中——顺序无关，同一次安装会自动解析依赖。',
  },
  pkg_no_files_selected: { en: 'Please select .apk files first.', zh: '请先选择 .apk 文件。' },
  pkg_uploading: { en: 'Uploading and installing packages...', zh: '正在上传并安装软件包...' },
  cap_save_path_placeholder: {
    en: 'Absolute path on this PC, or a path relative to the tool folder; leave empty to use {default_dir}',
    zh: '本机上的绝对路径或相对工具文件夹的路径；留空则使用 {default_dir}',
  },
  cap_stop_iface_hint: {
    en: 'Double-click a row to stop that capture.',
    zh: '双击表格行可停止该接口的抓包。',
  },
  default_save_dir: { en: 'Default: {dir}', zh: '默认：{dir}' },
  resolved_save_dir: { en: 'Saves to: {dir}', zh: '实际保存到：{dir}' },
  cap_browse_title: { en: 'Select Save Folder', zh: '选择保存目录' },
  cap_browse_up: { en: 'Up', zh: '上一级' },
  cap_browse_select: { en: 'Select This Folder', zh: '选择此文件夹' },
  cap_browse_cancel: { en: 'Cancel', zh: '取消' },
  cap_browse_empty: { en: 'No subfolders here', zh: '此目录下没有子目录' },
  cap_browse_loading: { en: 'Loading…', zh: '加载中…' },
  cap_browse_load_failed: { en: 'Failed to list: {error}', zh: '读取目录失败: {error}' },
  cap_browse_roots: { en: 'This PC', zh: '此电脑' },
  busy: { en: 'Busy...', zh: '处理中...' },
  wired_deleted: { en: 'Wired clients deleted.', zh: '有线客户端已删除。' },
  wired_delete_failed: {
    en: 'Delete wired clients failed: {error}',
    zh: '删除有线客户端失败: {error}',
  },
  cap_stopped_ok: { en: 'Capture stopped.', zh: '抓包已停止。' },
  cap_start_failed: { en: 'Start capture failed: {error}', zh: '开始抓包失败: {error}' },
  cap_stop_failed: { en: 'Stop capture failed: {error}', zh: '停止抓包失败: {error}' },
  // Business simulation (download)
  sim_type: { en: 'Type:', zh: '业务类型:' },
  sim_type_download: { en: 'Large File Download', zh: '大文件下载' },
  sim_url: { en: 'Download URL:', zh: '下载链接:' },
  sim_rate_limit: { en: 'Per-client limit (Mbps):', zh: '单客户端限速(Mbps):' },
  sim_status_queued: { en: 'Queued', zh: '排队中' },
  sim_status_running: { en: 'Downloading', zh: '下载中' },
  sim_status_success: { en: 'Success', zh: '下载成功' },
  sim_status_failed: { en: 'Failed', zh: '失败' },
  sim_status_stopped: { en: 'Stopped', zh: '已停止' },
  sim_col_traffic: { en: 'Downloaded', zh: '已下载流量' },
  sim_col_speed: { en: 'Speed', zh: '瞬时速度' },
  sim_col_current_file: { en: 'Current file', zh: '当前文件' },
  sim_col_cycles: { en: 'File cycles', zh: '文件轮次' },
  sim_cycle_counts: { en: '{ok} ok / {failed} failed', zh: '成功 {ok} / 失败 {failed}' },
  sim_delete_row: { en: 'Delete', zh: '删除' },
  sim_delete_row_failed: {
    en: 'Only finished entries can be deleted.',
    zh: '只能删除已结束的条目。',
  },
  sim_preset: { en: 'Preset link:', zh: '预置链接:' },
  sim_preset_placeholder: {
    en: 'Pick a preset (fills the URL box)',
    zh: '选择预置下载链接（自动填入下方）',
  },

  // ── Fleet refactor: K1 channel-console shell ────────────────────
  nav_label: { en: 'Main navigation', zh: '主导航' },
  nav_overview: { en: 'Overview', zh: '集群总览' },
  nav_devices: { en: 'Devices', zh: '设备' },
  nav_wireless: { en: 'Virtual Wireless', zh: '虚拟无线' },
  nav_wired: { en: 'Virtual Wired', zh: '虚拟有线' },
  nav_simulation: { en: 'Simulation', zh: '业务仿真' },
  nav_monitor: { en: 'Monitor', zh: '监控' },
  nav_capture: { en: 'Capture', zh: '抓包' },
  nav_logs: { en: 'Monitoring Report', zh: '监控报告' },
  // Top bar
  top_actions_label: { en: 'Fleet actions', zh: '全群动作' },
  top_sim_start: { en: '▶ Fleet Simulation', zh: '▶ 全群仿真' },
  top_sim_stop: { en: '⏹ Stop', zh: '⏹ 停止' },
  top_export: { en: '⬇ Export Monitor Report', zh: '⬇ 导出监控报告' },
  top_online: { en: '{online}/{total} online', zh: '{online}/{total} 在线' },
  top_go_simulation: { en: 'Open the simulation page', zh: '打开仿真页' },
  top_go_logs: { en: 'Open monitoring reports', zh: '打开监控报告页' },
  top_stop_hint: {
    en: 'No fleet simulation is running',
    zh: '没有运行中的全群仿真',
  },
  // Channel strip (scope is the one global control surface)
  ch_strip_label: { en: 'Device channels', zh: '设备通道' },
  ch_collapse: { en: 'Collapse device strip', zh: '收起设备通道' },
  ch_expand: { en: 'Expand device strip', zh: '展开设备通道' },
  ch_strip_summary: {
    en: '{devices} devices · {scoped} in scope',
    zh: '{devices} 台设备 · 作用域 {scoped} 台',
  },
  ch_master_label: { en: 'Scope controls', zh: '作用域主控' },
  scope_all: { en: 'All', zh: '全部' },
  scope_online: { en: 'Online only', zh: '仅在线' },
  scope_all_hint: { en: 'Put every device in scope', zh: '把全部设备纳入作用域' },
  scope_online_hint: {
    en: 'Put only online devices in scope',
    zh: '只把在线设备纳入作用域',
  },
  ch_solo: { en: 'Solo', zh: '独奏' },
  ch_solo_hint: { en: 'Narrow scope to this device', zh: '把作用域收缩为该设备' },
  ch_restore: { en: 'Restore the previous scope', zh: '恢复原作用域' },
  ch_off: { en: 'Close', zh: '关闭' },
  ch_on: { en: 'Enable', zh: '开启' },
  ch_add: { en: '＋ Add', zh: '＋ 添加' },
  ch_add_hint: { en: 'Add this device back to scope', zh: '把该设备加入作用域' },
  ch_add_device_hint: { en: 'Add a router on the Devices page', zh: '去设备页添加路由器' },
  ch_remove_hint: { en: 'Remove this device from scope', zh: '把该设备移出作用域' },
  ch_retry: { en: 'Retry', zh: '重试连接' },
  ch_offline: { en: 'Offline', zh: '离线' },
  ch_connecting: { en: 'Connecting…', zh: '连接中…' },
  ch_disconnected: { en: 'Disconnected', zh: '未连接' },
  ch_connect: { en: 'Connect', zh: '连接' },
  ch_connect_hint: { en: 'Open a session to this device', zh: '连接该设备' },
  ch_clients: { en: '{count} cli', zh: '{count} 客户端' },
  ch_clients_label: { en: 'Clients', zh: '客户端数' },
  ch_sim_running: { en: 'Online · Sim', zh: '在线 · 仿真中' },
  ch_capturing: { en: 'Online · Capture', zh: '在线 · 抓包中' },
  ch_idle: { en: 'Online · Idle', zh: '在线 · 未启动' },
  ch_last_status: { en: 'Last status', zh: '最后状态' },
  ch_empty: {
    en: 'No routers yet — add your first on the Devices page.',
    zh: '还没有路由器——去设备页添加第一台。',
  },
  // Fleet log console
  flog_global: { en: 'System', zh: '系统' },
  flog_filter_label: { en: 'Log filter', zh: '日志过滤' },
  flog_filter_scope: { en: 'Follow scope', zh: '跟随作用域' },
  flog_filter_all: { en: 'All devices', zh: '全部设备' },
  flog_filter_device: { en: 'Filter logs by device', zh: '按设备过滤日志' },
  flog_clear: { en: 'Clear', zh: '清空' },
  flog_empty: {
    en: 'No log entries for this filter yet.',
    zh: '当前过滤条件下暂无日志。',
  },
  // Page placeholders & empty state
  shell_loading: { en: 'Loading fleet state…', zh: '正在加载设备状态…' },
  shell_load_failed: {
    en: 'Could not load fleet state: {error}',
    zh: '加载设备状态失败：{error}',
  },
  shell_load_failed_short: { en: 'Fleet state unavailable', zh: '设备状态加载失败' },
  empty_no_devices: {
    en: 'No routers yet — add your first one on the Devices page.',
    zh: '还没有路由器——去设备页添加第一台。',
  },
  empty_go_devices: { en: 'Go to Devices', zh: '去设备页' },

  // ── Fleet refactor: Devices page & system details (Task 9) ──────
  dev_add: { en: '＋ Add Router', zh: '＋ 添加路由器' },
  dev_add_title: { en: 'Add Router', zh: '添加路由器' },
  dev_edit_title: { en: 'Edit Router', zh: '编辑路由器' },
  dev_test_title: { en: 'Test Connection', zh: '测试连接' },
  dev_host: { en: 'Host / IP', zh: '主机 / IP' },
  dev_host_placeholder: { en: '192.168.1.1', zh: '192.168.1.1' },
  dev_username: { en: 'Username', zh: '用户名' },
  dev_password: { en: 'Password', zh: '密码' },
  dev_password_hint: {
    en: 'Stored encrypted on this PC; the password is never written to logs.',
    zh: '密码经加密保存在本机，不会写入日志。',
  },
  dev_password_keep: {
    en: 'Leave blank to keep the current password.',
    zh: '留空则保留当前密码。',
  },
  dev_test_password_hint: {
    en: 'Saved passwords are never sent back to the browser — enter it again to test.',
    zh: '已保存的密码不会回传浏览器，请重新输入以测试。',
  },
  dev_edit_hint: {
    en: 'Changes to the host or credentials take effect on the next connection (disconnect, then connect again from the channel strip).',
    zh: '主机或凭据的修改在下次连接时生效（先断开，再在通道条上重新连接）。',
  },
  dev_host_required: { en: 'Enter a host or IP address.', zh: '请填写主机地址或 IP。' },
  dev_username_required: { en: 'Enter a username.', zh: '请填写用户名。' },
  dev_prefill_failed: {
    en: 'Could not load the saved router record: {error}',
    zh: '无法读取已保存的设备记录：{error}',
  },
  dev_prefill_missing: {
    en: 'The router record is no longer in the inventory; refresh and try again.',
    zh: '设备清单中找不到该记录，请刷新后重试。',
  },
  dev_name: { en: 'Name', zh: '名称' },
  dev_name_optional: { en: 'Name (optional)', zh: '备注名（可选）' },
  dev_name_placeholder: { en: 'e.g. Living-room router', zh: '例如：客厅主路由' },
  dev_test: { en: 'Test Connection', zh: '测试连接' },
  dev_testing: { en: 'Testing…', zh: '测试中…' },
  dev_test_ok: {
    en: 'Connection OK — found {count} radio(s).',
    zh: '连接成功——发现 {count} 个 Radio。',
  },
  dev_test_failed: { en: 'Connection test failed: {error}', zh: '测试连接失败：{error}' },
  dev_save: { en: 'Save', zh: '保存' },
  dev_saving: { en: 'Saving…', zh: '保存中…' },
  dev_add_ok: { en: 'Router added: {host}', zh: '已添加路由器：{host}' },
  dev_add_failed: { en: 'Failed to add router: {error}', zh: '添加路由器失败：{error}' },
  dev_edit: { en: 'Edit', zh: '编辑' },
  dev_edit_ok: { en: 'Router updated: {host}', zh: '已更新路由器：{host}' },
  dev_edit_failed: { en: 'Failed to update router: {error}', zh: '更新路由器失败：{error}' },
  dev_detail: { en: 'Details', zh: '详情' },
  dev_detail_hide: { en: 'Hide', zh: '收起' },
  dev_detail_title: { en: 'System details', zh: '系统详情' },
  dev_detail_disconnected: {
    en: 'The session is not connected — system details and maintenance actions are unavailable.',
    zh: '会话未连接——系统信息与维护操作暂不可用。',
  },
  dev_not_found: {
    en: 'This router is no longer in the inventory.',
    zh: '该设备已不在清单中。',
  },
  dev_sys_loading: { en: 'Loading system info…', zh: '正在读取系统信息…' },
  dev_sys_unavailable: {
    en: 'System info unavailable — retrying every 5 s.',
    zh: '系统信息不可用，每 5 秒自动重试。',
  },
  dev_sys_stale: {
    en: 'System info refresh failed — showing the last reading; retrying every 5 s.',
    zh: '系统信息刷新失败——显示上次读数，每 5 秒自动重试。',
  },
  dev_col_clients: { en: 'Clients', zh: '客户端数' },
  dev_col_online: { en: 'Online', zh: '在线' },
  dev_col_actions: { en: 'Actions', zh: '操作' },
  dev_online: { en: 'Online', zh: '在线' },
  dev_offline: { en: 'Offline', zh: '离线' },
  dev_count: { en: '{total} router(s) · {online} online', zh: '{total} 台路由器 · {online} 台在线' },
  dev_remove: { en: 'Remove', zh: '移除' },
  dev_remove_title: { en: 'Remove {target}?', zh: '移除 {target}？' },
  dev_remove_confirm: {
    en: 'All virtual wired/wireless clients on this device will be deleted. This cannot be undone.',
    zh: '将删除该设备上的全部虚拟有线/无线客户端，无法撤销。',
  },
  dev_remove_confirm_extra: {
    en: 'The cleanup job runs first; the router is removed from the inventory only after cleanup succeeds.',
    zh: '先执行清理作业，清理成功后才会从清单中删除该设备记录。',
  },
  dev_remove_ok: { en: 'Router removed.', zh: '路由器已移除。' },
  dev_remove_failed: {
    en: 'Remove failed — the device record was kept: {error}',
    zh: '移除失败——设备记录已保留：{error}',
  },
  dev_removing: { en: 'Removing…', zh: '移除中…' },
  dev_disconnect_ok: { en: 'Disconnected from {target}.', zh: '已断开 {target}。' },
  dev_disconnect_failed: { en: 'Disconnect failed: {error}', zh: '断开失败：{error}' },
  dev_mem_usage: {
    en: '{avail}/{total} MB ({pct}% used)',
    zh: '{avail}/{total} MB（已用 {pct}%）',
  },
  dev_storage_free: { en: '{free}/{total} MB free', zh: '{free}/{total} MB 可用' },
  dev_lan_ip_record_failed: {
    en: 'LAN IP changed to {ip}, but the inventory host could not be updated: {error}. Edit the host manually.',
    zh: 'LAN IP 已改为 {ip}，但未能更新设备清单中的 host：{error}。请手动编辑主机地址。',
  },

  // ── Fleet refactor: Overview page (Task 9; K3 band lands in Task 12) ──
  ov_online_label: { en: 'Online devices', zh: '在线设备' },
  ov_online_hint: { en: 'Reachable routers in the inventory', zh: '清单中可连通的设备' },
  ov_clients_label: { en: 'Total clients', zh: '客户端总数' },
  ov_clients_hint: {
    en: 'Virtual wireless + wired clients across the fleet',
    zh: '全群虚拟无线 + 有线客户端合计',
  },
  ov_sim_label: { en: 'Simulating devices', zh: '仿真中设备' },
  ov_sim_hint: { en: 'Routers with a running simulation', zh: '正在运行业务仿真的路由器' },
  ov_recent_events: { en: 'Recent events', zh: '最近事件' },
  ov_events_meta: { en: '{shown} of {total} shown', zh: '显示 {shown} / 共 {total} 条' },
  ov_events_empty: {
    en: 'No events yet. Device actions and logs will show up here.',
    zh: '暂无事件。设备动作与日志会显示在这里。',
  },
  ov_quick: { en: 'Quick actions', zh: '快捷动作' },
  ov_quick_devices: { en: 'Go to Devices', zh: '去设备页' },
  ov_quick_devices_hint: {
    en: 'Add, edit, test and remove routers; open system details.',
    zh: '添加、编辑、测试、移除路由器，查看系统详情。',
  },
  ov_quick_monitor: { en: 'Go to Monitor', zh: '去监控页' },
  ov_quick_monitor_hint: {
    en: 'Live rates, latency and connectivity health per client.',
    zh: '查看每个客户端的实时速率、时延与连通健康度。',
  },
  ov_band_title: { en: 'Fleet trace band', zh: '全群实时轨迹' },
  ov_band_placeholder: {
    en: 'No monitor data yet — client traces will be drawn here once sampling is connected.',
    zh: '暂无监控数据——接入采样后将在此绘制各客户端轨迹。',
  },

  // ── Fleet refactor: scope-aware wireless / wired pages (Task 10) ──
  clients_col_device: { en: 'Device', zh: '设备' },
  clients_scope_meta: {
    en: '{clients} client(s) · {devices} device(s) in scope',
    zh: '{clients} 个客户端 · 作用域内 {devices} 台设备',
  },
  clients_selected_meta: {
    en: '{selected} selected / {total} total',
    zh: '已选 {selected} / 共 {total} 行',
  },
  clients_scan_create: { en: 'Scan & Create', zh: '扫描与创建' },
  clients_scan_need_solo: {
    en: 'Scanning and creating need a single device in scope. Solo one device first — pick a channel below or use Solo in the channel strip.',
    zh: '扫描与创建需要先独奏一台设备。请点下方通道，或使用通道条中的「独奏」。',
  },
  clients_scope_empty: {
    en: 'No devices are in scope. Pick a device below, or turn one on in the channel strip.',
    zh: '当前作用域为空。请点下方设备，或在通道条中开启一台。',
  },
  clients_selected_action_hint: {
    en: 'Runs on the devices that own the selected rows',
    zh: '在所选行所属的设备上执行',
  },
  clients_deleted_across: {
    en: 'Deleted the selected clients on {devices} device(s).',
    zh: '已在 {devices} 台设备上删除所选客户端。',
  },
  clients_refreshed_across: {
    en: 'Client list refreshed on {devices} device(s): {count} client(s).',
    zh: '已刷新 {devices} 台设备：共 {count} 个客户端。',
  },
  scope_add: { en: 'Add to scope', zh: '加入作用域' },
  scope_action_hint: { en: 'Runs on every device in scope', zh: '在作用域内每台设备上执行' },
  poll_interval: { en: 'Poll interval:', zh: '轮询间隔:' },
  poll_interval_apply_hint: {
    en: 'Set this polling interval on every device in scope',
    zh: '将该轮询间隔下发到作用域内所有设备',
  },
  poll_interval_set: {
    en: 'Polling interval set to {seconds}s on {devices} device(s).',
    zh: '已将 {devices} 台设备的轮询间隔设为 {seconds} 秒。',
  },
  run_summary: { en: '{ok} succeeded / {failed} failed', zh: '成功 {ok} / 失败 {failed}' },
  run_failed_devices: { en: 'Failed devices:', zh: '失败设备：' },
  run_unknown_error: { en: 'Unknown error', zh: '未知错误' },
  run_dismiss: { en: 'Dismiss', zh: '关闭' },
  run_partial_toast: {
    en: '{ok} device(s) succeeded, {failed} failed — see the summary at the top.',
    zh: '成功 {ok} 台，失败 {failed} 台——详见页面顶部汇总。',
  },

  // ── Fleet refactor: simulation & capture pages (Task 11) ──
  // Shared scope metadata
  scope_devices_meta: { en: '{devices} device(s) in scope', zh: '作用域内 {devices} 台设备' },
  // Simulation page
  sim_config_panel: { en: 'Fleet Simulation Config', zh: '全群仿真配置' },
  sim_client_type: { en: 'Client type:', zh: '客户端类型:' },
  sim_client_type_wired: { en: 'Wired', zh: '有线' },
  sim_client_type_wireless: { en: 'Wireless', zh: '无线' },
  sim_url_placeholder: { en: 'Direct download URL', zh: '下载直链地址' },
  sim_start_fleet: { en: '▶ Start Fleet Simulation', zh: '▶ 开始全群仿真' },
  sim_stop_fleet: { en: 'Stop Fleet Simulation', zh: '停止全群仿真' },
  sim_stop_hint: {
    en: 'Stop the selected client type on every device in scope',
    zh: '在作用域内每台设备上停止所选客户端类型的仿真',
  },
  sim_target_hint: {
    en: 'Targets all {type} clients on every device in scope.',
    zh: '目标为作用域内每台设备上的全部{type}客户端。',
  },
  sim_running_hint: {
    en: 'This client type is already simulating on scoped devices — stop it before starting again.',
    zh: '所选客户端类型正在作用域内设备上仿真，请先停止后再开始。',
  },
  sim_url_required: {
    en: 'No verified preset download links are available.',
    zh: '没有可用的预置下载链接。',
  },
  sim_random_pool_hint: {
    en: 'Randomly downloads one of {count} verified preset files, then immediately continues with another until you click Stop.',
    zh: '从 {count} 个已验证预置文件中随机下载一个，完成后立即继续随机下载另一个，直到点击停止。',
  },
  sim_rate_invalid: {
    en: 'Per-client rate must be at least 0.1 Mbps.',
    zh: '单客户端限速至少为 0.1 Mbps。',
  },
  sim_started_ok: {
    en: 'Fleet simulation started on {devices} device(s).',
    zh: '已在 {devices} 台设备上启动全群仿真。',
  },
  sim_started_ok_skipped: {
    en: 'Fleet simulation started on {devices} device(s); {skipped} client(s) skipped.',
    zh: '已在 {devices} 台设备上启动全群仿真；跳过 {skipped} 个客户端。',
  },
  sim_nothing_started: {
    en: 'No clients were eligible to start ({skipped} skipped).',
    zh: '没有可启动的客户端（跳过 {skipped} 个）。',
  },
  sim_start_failed: {
    en: 'Fleet simulation start failed: {error}',
    zh: '全群仿真启动失败: {error}',
  },
  sim_stopped_ok: {
    en: 'Fleet simulation stopped on {devices} device(s).',
    zh: '已在 {devices} 台设备上停止全群仿真。',
  },
  sim_stop_failed: {
    en: 'Fleet simulation stop failed: {error}',
    zh: '停止全群仿真失败: {error}',
  },
  sim_stop_unconfirmed_ui: {
    en: 'Stop not confirmed: {error}. Use Stop to retry.',
    zh: '未确认停止：{error}。可点击停止重试。',
  },
  sim_progress_panel: { en: 'Fleet Simulation Progress', zh: '全群仿真进度' },
  sim_progress_meta: {
    en: '{devices} device(s) · {clients} client(s) · {running} running',
    zh: '{devices} 台设备 · {clients} 个客户端 · {running} 个运行中',
  },
  sim_col_clients: { en: 'Clients', zh: '客户端数' },
  sim_col_status: { en: 'Status', zh: '状态' },
  sim_col_rate_total: { en: 'Speed total', zh: '速率合计' },
  sim_col_started_at: { en: 'Start time', zh: '起跑时间' },
  sim_col_iface: { en: 'Interface', zh: '接口' },
  sim_col_action: { en: 'Action', zh: '操作' },
  sim_device_idle: { en: 'Not started', zh: '未启动' },
  sim_device_started: { en: 'Started', zh: '已启动' },
  sim_device_error: { en: 'Start failed', zh: '启动失败' },
  sim_device_partial: { en: 'Partially failed', zh: '部分失败' },
  sim_count_started: { en: '{count} started', zh: '启动 {count}' },
  sim_count_queued: { en: '{count} queued', zh: '排队 {count}' },
  sim_count_skipped: { en: '{count} skipped', zh: '跳过 {count}' },
  sim_no_rows: { en: 'No simulation has been started yet.', zh: '尚未启动仿真。' },
  sim_rows_empty: {
    en: 'No client progress rows have arrived yet.',
    zh: '尚未收到客户端进度行。',
  },
  // Simulate selected clients (Wireless / Wired selection toolbars)
  sim_selected_action: { en: 'Simulate selected', zh: '仿真所选' },
  sim_selected_title: { en: 'Simulate selected clients', zh: '仿真所选客户端' },
  sim_selected_hint: {
    en: 'Starts a download simulation on the selected {type} clients only: {clients} client(s) on {devices} device(s).',
    zh: '仅在所选{type}客户端上启动下载仿真：{devices} 台设备上的 {clients} 个客户端。',
  },
  sim_selected_started: {
    en: 'Simulation started for {clients} selected client(s) on {devices} device(s).',
    zh: '已为 {devices} 台设备上的 {clients} 个所选客户端启动仿真。',
  },
  // Top bar aggregation (fleet sim buttons)
  top_sim_starting: { en: 'Starting simulation…', zh: '正在启动仿真…' },
  top_sim_stopping: { en: 'Stopping simulation…', zh: '正在停止仿真…' },
  top_sim_agg: {
    en: '{ok}/{total} done · {failed} failed',
    zh: '{ok}/{total} 完成 · {failed} 台失败',
  },
  top_sim_agg_ok: { en: '{ok}/{total} done', zh: '{ok}/{total} 完成' },
  top_sim_agg_label: { en: 'Fleet simulation aggregate progress', zh: '全群仿真聚合进度' },
  top_sim_start_done: {
    en: 'Fleet simulation started: {ok}/{total} device(s) succeeded, {failed} failed.',
    zh: '全群仿真已启动：成功 {ok}/{total} 台，失败 {failed} 台。',
  },
  top_sim_start_done_ok: {
    en: 'Fleet simulation started on {ok} device(s).',
    zh: '全群仿真已在 {ok} 台设备上启动。',
  },
  top_sim_no_scope: {
    en: 'No devices are in scope — nothing was started.',
    zh: '作用域内没有设备，未启动任何仿真。',
  },
  top_sim_start_failed: {
    en: 'Fleet simulation start failed: {error}',
    zh: '全群仿真启动失败: {error}',
  },
  top_sim_stop_failed: {
    en: 'Fleet simulation stop failed: {error}',
    zh: '全群仿真停止失败: {error}',
  },
  top_sim_stopped_ok: { en: 'Fleet simulation stopped.', zh: '全群仿真已停止。' },
  top_start_last_hint: {
    en: 'Start the last fleet simulation config ({type} clients) on the current scope',
    zh: '用上次配置（{type}客户端）在当前作用域上启动全群仿真',
  },
  top_stop_last_hint: {
    en: 'Stop the last fleet simulation ({type} clients)',
    zh: '停止上一次全群仿真（{type}客户端）',
  },
  // Capture page (scope-aware)
  cap_scope_hint: {
    en: 'Runs on every device in scope; the save folder is a shared path on this PC.',
    zh: '在作用域内每台设备上执行；保存目录为本机共用路径。',
  },
  cap_col_action: { en: 'Action', zh: '操作' },
  cap_row_stop: { en: 'Stop', zh: '停止' },
  cap_row_stop_title: {
    en: 'Stop this capture on this device',
    zh: '停止该设备上的此抓包',
  },
  cap_need_band: {
    en: 'Select at least one band (2.4G or 5G) first.',
    zh: '请至少选择一个频段（2.4G 或 5G）。',
  },
  cap_started_across: {
    en: 'Capture started on {devices} device(s).',
    zh: '已在 {devices} 台设备上开始抓包。',
  },
  cap_stopped_across: {
    en: 'Capture stopped on {devices} device(s).',
    zh: '已在 {devices} 台设备上停止抓包。',
  },
  cap_status_meta: {
    en: '{capturing} capturing',
    zh: '{capturing} 个接口抓包中',
  },
  cap_no_rows: { en: 'No capture interfaces to show.', zh: '暂无抓包接口。' },

  // ── Fleet refactor: monitor page + overview K3 trace band (Task 12) ──
  // Monitor page: charts
  mon_charts_aria: { en: 'Monitor charts', zh: '监控图表' },
  mon_chart_wan: { en: 'WAN latency / loss', zh: '公网时延 / 丢包' },
  mon_chart_health: { en: 'Connectivity health', zh: '连通健康度' },
  mon_window_30m: { en: 'Last 30 min', zh: '最近 30 分钟' },
  mon_series_wan_rtt: { en: 'WAN RTT (ms)', zh: '公网 RTT (ms)' },
  mon_series_wan_loss: { en: 'Packet loss (%)', zh: '丢包 (%)' },
  mon_series_dut_rtt: { en: 'DUT RTT (ms)', zh: 'DUT RTT (ms)' },
  mon_series_dut_conn: { en: 'DUT connectivity (%)', zh: 'DUT 连通性 (%)' },
  mon_series_wan_conn: { en: 'WAN connectivity (%)', zh: '公网连通性 (%)' },
  mon_series_dns_conn: { en: 'DNS resolution (%)', zh: 'DNS 解析连通性 (%)' },
  mon_series_http_conn: { en: 'HTTP connectivity (%)', zh: 'HTTP 连通性 (%)' },
  mon_series_rx: { en: 'RX (Mbps)', zh: '下行 RX (Mbps)' },
  mon_series_tx: { en: 'TX (Mbps)', zh: '上行 TX (Mbps)' },
  // Monitor page: health
  mon_health_meta: { en: 'Latest reading', zh: '最新采样' },
  mon_health_ok: { en: 'DUT + WAN OK', zh: 'DUT + 公网均正常' },
  mon_health_dut: { en: 'DUT unreachable only', zh: '仅 DUT 不通' },
  mon_health_wan: { en: 'WAN unreachable', zh: '公网不通' },
  mon_health_unknown: { en: 'No data', zh: '无数据' },
  mon_health_hint: {
    en: 'Health measures how many clients can reach both their gateway (DUT) and the public target. Percentages use available probe results. Gaps indicate missing readings.',
    zh: '能同时连通网关（DUT）和公网目标的客户端计为健康。百分比按有结果的探测计算，曲线空档表示缺测。',
  },
  mon_health_ok_count: {
    en: '{ok}/{measured} measured clients healthy ({measured}/{total} measured)',
    zh: '{ok}/{measured} 个有结果的客户端健康（已测 {measured}/{total}）',
  },
  mon_health_no_clients: { en: 'No clients sampled yet', zh: '暂无客户端采样' },
  mon_health_bar_aria: {
    en: 'Health breakdown: {ok} DUT + WAN OK, {dut} DUT unreachable only, {wan} WAN unreachable, {unknown} no data, of {total} clients',
    zh: '健康度分布：DUT + 公网均正常 {ok}，仅 DUT 不通 {dut}，公网不通 {wan}，无数据 {unknown}，共 {total} 个客户端',
  },
  // Monitor page: client table
  mon_col_client: { en: 'Client', zh: '客户端' },
  mon_col_state: { en: 'State', zh: '状态' },
  mon_col_rate: { en: 'Link rate', zh: '协商速率' },
  mon_col_rssi: { en: 'RSSI', zh: 'RSSI' },
  mon_col_latency: { en: 'Latency', zh: '时延' },
  mon_col_conn: { en: 'Connectivity', zh: '连通性' },
  mon_col_traffic: { en: 'Total traffic', zh: '累计流量' },
  mon_col_spark: { en: '30-min rate', zh: '30 分钟速率' },
  mon_col_expand: { en: 'Expand', zh: '展开' },
  mon_conn_dut: { en: 'DUT', zh: 'DUT' },
  mon_conn_wan: { en: 'WAN', zh: '公网' },
  mon_conn_dns: { en: 'DNS', zh: 'DNS' },
  mon_conn_ok: { en: 'OK', zh: '正常' },
  mon_conn_fail: { en: 'Failed', zh: '失败' },
  mon_conn_unknown: { en: 'No data', zh: '无数据' },
  mon_state_unknown: { en: 'Unknown', zh: '未知' },
  mon_row_expand: {
    en: "Show this client's history charts",
    zh: '展开该客户端历史大图',
  },
  mon_row_collapse: {
    en: "Hide this client's history charts",
    zh: '收起该客户端历史大图',
  },
  mon_stat_dut_rtt: { en: 'DUT RTT', zh: 'DUT 时延' },
  mon_stat_wan_rtt: { en: 'WAN RTT', zh: '公网时延' },
  mon_stat_wan_loss: { en: 'WAN loss', zh: '公网丢包' },
  mon_stat_throughput: { en: 'Current throughput', zh: '当前吞吐' },
  mon_detail_last: { en: 'Last sample {time}', zh: '最近采样 {time}' },
  mon_detail_rx_chart: { en: 'Throughput (Mbps)', zh: '吞吐速率 (Mbps)' },
  mon_detail_latency_chart: { en: 'Latency / loss', zh: '时延 / 丢包' },
  mon_table_title: { en: 'Client details', zh: '客户端明细' },
  mon_table_meta: {
    en: '{clients} client(s) · {devices} device(s) · {samples} samples',
    zh: '{clients} 个客户端 · {devices} 台设备 · {samples} 个采样点',
  },
  mon_head_count: {
    en: '{clients} client(s) · {devices} device(s)',
    zh: '{clients} 个客户端 · {devices} 台设备',
  },
  mon_refresh_hint: {
    en: 'Re-fetch the last 30 minutes of samples for the current scope',
    zh: '重新拉取当前作用域最近 30 分钟的采样',
  },
  // Monitor page: states
  mon_loading: { en: 'Loading monitor data…', zh: '正在载入监控数据…' },
  mon_no_data: { en: 'No monitor data', zh: '暂无监控数据' },
  mon_no_data_hint: {
    en: 'Connected devices in scope are sampled every interval (5 s by default); charts appear after the first round.',
    zh: '已连接且在作用域内的设备会按采样间隔产生数据（默认 5 秒）；首轮采样后即可看到曲线。',
  },
  mon_load_failed: { en: 'Failed to load monitor data: {error}', zh: '监控数据加载失败: {error}' },
  mon_inventory_incomplete: {
    en: 'Some client lists could not load. Samples from those devices may include clients that have since been removed.',
    zh: '部分客户端列表加载失败。这些设备的采样可能包含已移除的客户端。',
  },
  mon_retry: { en: 'Retry', zh: '重试' },
  // Monitor page: settings form
  mon_cfg_title: { en: 'Monitor settings', zh: '监控配置' },
  mon_cfg_meta: { en: 'Fleet-wide · interval {interval}s', zh: '全局生效 · 采样间隔 {interval}s' },
  mon_cfg_unsaved: { en: 'Unsaved changes', zh: '有未保存的修改' },
  mon_cfg_loading: { en: 'Loading monitor settings…', zh: '正在读取监控配置…' },
  mon_cfg_global_hint: {
    en: 'Targets and the sampling interval apply to every device and take effect immediately after saving.',
    zh: '探测目标与采样间隔对所有设备生效，保存后立即应用。',
  },
  mon_cfg_dut: { en: 'DUT target (client gateway)', zh: '目标 DUT（客户端网关）' },
  mon_cfg_dut_placeholder: {
    en: "Empty = each client's gateway",
    zh: '留空 = 使用各客户端网关',
  },
  mon_cfg_wan: { en: 'WAN target', zh: '公网目标' },
  mon_cfg_wan_placeholder: {
    en: 'e.g. 223.5.5.5 (required)',
    zh: '例如 223.5.5.5（不能为空）',
  },
  mon_cfg_dns: { en: 'DNS lookup domain', zh: 'DNS 解析域名' },
  mon_cfg_dns_placeholder: {
    en: 'e.g. www.baidu.com (empty = off)',
    zh: '例如 www.baidu.com（留空 = 不探测）',
  },
  mon_cfg_http: { en: 'HTTP URL', zh: 'HTTP URL' },
  mon_cfg_http_placeholder: {
    en: 'e.g. http://www.baidu.com (empty = off)',
    zh: '例如 http://www.baidu.com（留空 = 不探测）',
  },
  mon_cfg_interval: { en: 'Sampling interval', zh: '采样间隔' },
  mon_cfg_save: { en: 'Save settings', zh: '保存配置' },
  mon_cfg_reset: { en: 'Reset', zh: '还原' },
  mon_cfg_saved: { en: 'Monitor settings saved.', zh: '监控配置已保存。' },
  mon_cfg_save_failed: {
    en: 'Failed to save monitor settings: {error}',
    zh: '保存监控配置失败: {error}',
  },
  mon_cfg_load_failed: {
    en: 'Failed to load monitor settings: {error}',
    zh: '读取监控配置失败: {error}',
  },
  mon_cfg_invalid_interval: {
    en: 'Sampling interval must be a number of at least 1 second.',
    zh: '采样间隔必须是不小于 1 秒的数字。',
  },
  mon_cfg_wan_required: {
    en: 'WAN target is required.',
    zh: '公网目标不能为空。',
  },
  // Overview: K3 trace band
  ov_band_legend: { en: 'Trace legend', zh: '轨迹图例' },
  ov_band_meta: {
    en: 'Last 30 min · {clients} clients · {devices} devices',
    zh: '最近 30 分钟 · {clients} 客户端 · {devices} 台设备',
  },
  ov_band_no_scope: {
    en: 'No devices are in scope — click a device bracket below to add its traces.',
    zh: '当前没有设备在作用域内——点击下方设备括号即可开启该设备的轨迹。',
  },
  ov_band_group_empty: {
    en: 'No traces for this device yet',
    zh: '该设备暂无轨迹数据',
  },
  ov_band_lanes_aria: { en: '{device} client traces', zh: '{device} 客户端轨迹' },
  ov_band_clients: { en: '{count} client(s)', zh: '{count} 客户端' },
  ov_band_in_scope: { en: 'In scope', zh: '作用域内' },
  ov_band_off_scope: { en: 'Out of scope · click to add', zh: '未纳入 · 点击开启' },
  ov_band_bracket_on_title: {
    en: 'Click to remove this device from scope',
    zh: '点击将该设备移出作用域',
  },
  ov_band_bracket_off_title: {
    en: 'Click to add this device to scope',
    zh: '点击将该设备加入作用域',
  },
  ov_band_more: { en: '+{count} more traces', zh: '+{count} 条更多轨迹' },
  ov_band_more_bad: {
    en: '+{count} more · {wan} WAN down · {dut} DUT down',
    zh: '+{count} 更多 · 公网断 {wan} · DUT 断 {dut}',
  },
  ov_band_collapse: { en: 'Collapse', zh: '收起' },
  ov_band_note: {
    en: 'Trace height = client throughput · colour = health at that sample · click a device bracket to toggle scope',
    zh: '轨迹高度 = 客户端吞吐速率 · 颜色 = 采样时健康度 · 点击设备括号切换作用域',
  },

  // ── Lifetime monitoring report page (internal key: logs) ──
  logs_export_title: { en: 'Monitoring Report', zh: '监控报告' },
  logs_scope_hint: {
    en: 'Report scope = current scope. Currently {devices} device(s) are in scope; adjust the scope in the channel strip.',
    zh: '报告范围 = 当前作用域。当前作用域内有 {devices} 台设备，可在通道条中调整。',
  },
  logs_scope_empty_hint: {
    en: 'No devices are in scope — add at least one device to scope to enable report generation.',
    zh: '当前作用域为空——请先将至少一台设备加入作用域后再生成报告。',
  },
  logs_range_mode_label: { en: 'Report range', zh: '报告范围' },
  logs_range_lifetime: {
    en: 'Lifetime (available history)',
    zh: '挂载期间（可用历史）',
  },
  logs_range_custom: { en: 'Custom time range', zh: '自定义时间段' },
  logs_lifetime_hint: {
    en: 'Aggregates all exact-attribution mounts; every created and discovered mount can be selected, including older generations.',
    zh: '聚合全部有精确归属的挂载；每个 created 和 discovered 挂载均可选择，包括旧代次。',
  },
  logs_custom_hint: {
    en: 'Shows every exact-attribution mount in your local range, including discovered mounts and older generations.',
    zh: '展示所选本地范围内所有有精确归属的挂载，包括 discovered 挂载和旧代次。',
  },
  logs_lifetime_detail: {
    en: 'Historical and unassigned evidence is shown separately; charts use exact-attribution samples.',
    zh: '历史和未归属证据单独展示；图表使用有精确归属的样本。',
  },
  logs_presets_label: { en: 'Quick time ranges', zh: '快捷时间范围' },
  logs_preset_30m: { en: 'Last 30 min', zh: '最近 30 分钟' },
  logs_preset_1h: { en: 'Last 1 hour', zh: '最近 1 小时' },
  logs_preset_24h: { en: 'Last 24 hours', zh: '最近 24 小时' },
  logs_preset_7d: { en: 'Last 7 days', zh: '最近 7 天' },
  logs_kind_label: { en: 'Export type', zh: '导出类型' },
  logs_kind_samples: {
    en: 'Sample details (with client summary)',
    zh: '采样明细（含客户端汇总）',
  },
  logs_kind_events: { en: 'Event log', zh: '事件流水' },
  logs_kind_samples_hint: {
    en: 'Writes one sample-detail CSV plus a sibling client-summary CSV. The last 7 days keep 5-second raw resolution; older data is exported from the 1-minute rollup (kept up to 30 days).',
    zh: '生成一份采样明细 CSV，并同时生成一份客户端汇总 CSV。最近 7 天保留 5 秒粒度原始采样，更早的数据使用 1 分钟降采样（最多保留 30 天）。',
  },
  logs_kind_events_hint: {
    en: 'Writes one CSV of log events recorded for the scoped devices.',
    zh: '生成一份作用域内设备日志事件的 CSV。',
  },
  logs_from_label: { en: 'From', zh: '开始时间' },
  logs_to_label: { en: 'To', zh: '结束时间' },
  logs_range_hint: {
    en: 'The range is left-closed and right-open and is clipped to the last 30 days and acceptance time. Data scope follows the selected mode.',
    zh: '时间范围为左闭右开，并裁切至最近 30 天与接受时刻；数据范围遵循所选模式。',
  },
  logs_range_invalid: {
    en: 'Enter a valid start and end time.',
    zh: '请填写有效的开始与结束时间。',
  },
  logs_range_order: {
    en: 'The start time must be earlier than the end time.',
    zh: '开始时间必须早于结束时间。',
  },
  logs_client_type: { en: 'Client type', zh: '客户端类型' },
  logs_client_all: { en: 'All', zh: '全部' },
  logs_client_wired: { en: 'Wired', zh: '有线' },
  logs_client_wireless: { en: 'Wireless', zh: '无线' },
  logs_events_client_hint: {
    en: 'Event exports include all client types; this filter only applies to sample details.',
    zh: '事件流水包含全部客户端类型；该筛选仅对采样明细生效。',
  },
  logs_action_hint: {
    en: 'Generates a white-theme HTML chart report and a UTF-8 Markdown evidence file on this PC.',
    zh: '生成白色主题 HTML 图表报告和 UTF-8 Markdown 证据文件，写入本机。',
  },
  logs_export_btn: { en: 'Generate Report', zh: '生成报告' },
  logs_exporting: { en: 'Generating report…', zh: '正在生成报告…' },
  logs_job_queued: { en: 'Report job queued…', zh: '报告任务已排队…' },
  logs_export_wait: {
    en: 'Report job is running — this can take a moment…',
    zh: '报告任务执行中，请稍候…',
  },
  logs_export_failed: { en: 'Report generation failed: {error}', zh: '报告生成失败：{error}' },
  logs_result_invalid: {
    en: 'The report job finished but returned an incomplete result.',
    zh: '报告任务已完成，但返回结果不完整。',
  },
  logs_result_title: { en: 'Last report', zh: '最近一次报告' },
  logs_result_empty: {
    en: 'No report has run yet. Choose a scope and range to generate a Markdown file here.',
    zh: '尚未生成报告。选择作用域和时间范围后，Markdown 文件会显示在这里。',
  },
  logs_result_at: { en: 'Finished at {time}', zh: '完成于 {time}' },
  logs_result_meta: {
    en: '{mode} · {clients} · {devices} device(s) · {range}',
    zh: '{mode} · {clients} · {devices} 台设备 · {range}',
  },
  logs_result_meta_events: {
    en: '{kind} · {devices} device(s) · {range}',
    zh: '{kind} · {devices} 台设备 · {range}',
  },
  logs_result_mounts: { en: 'Mounts', zh: '挂载数' },
  logs_result_raw: { en: 'Raw samples', zh: '原始样本' },
  logs_result_rollups: { en: 'History minutes', zh: '历史分钟' },
  logs_result_attempts: { en: 'Business attempts', zh: '业务尝试' },
  logs_result_online: { en: 'Association / DHCP online', zh: '关联/DHCP 在线比例' },
  logs_result_dut_success: { en: 'DUT gateway success rate', zh: 'DUT 网关成功率' },
  logs_result_wan_success: { en: 'WAN success rate', zh: 'WAN 公网成功率' },
  logs_result_dns_success: { en: 'DNS success rate', zh: 'DNS 成功率' },
  logs_result_http_reachable: { en: 'HTTP reachable rate', zh: 'HTTP 可达率' },
  logs_result_dut_rtt: { en: 'DUT average RTT', zh: 'DUT 平均 RTT' },
  logs_result_wan_rtt: { en: 'WAN average RTT', zh: 'WAN 平均 RTT' },
  logs_result_dut_loss: { en: 'DUT average loss', zh: 'DUT 平均丢包率' },
  logs_result_wan_loss: { en: 'WAN average loss', zh: 'WAN 平均丢包率' },
  logs_html_file: { en: 'HTML report', zh: 'HTML 报告' },
  logs_open_html: { en: 'Open HTML report', zh: '打开 HTML 报告' },
  logs_copy_html: { en: 'Copy HTML path', zh: '复制 HTML 路径' },
  logs_copy_markdown: { en: 'Copy Markdown path', zh: '复制 Markdown 路径' },
  logs_open_failed: { en: 'Could not open the HTML report: {error}', zh: '无法打开 HTML 报告：{error}' },
  logs_result_verdict: { en: 'DUT verdict', zh: 'DUT 结论' },
  logs_verdict_pass: { en: 'Pass', zh: '通过' },
  logs_verdict_fail: { en: 'Fail', zh: '失败' },
  logs_verdict_inconclusive: { en: 'Inconclusive', zh: '待确认' },
  logs_result_passed: { en: 'Passed clients', zh: '通过客户端' },
  logs_result_failed: { en: 'Failed clients', zh: '失败客户端' },
  logs_result_inconclusive: { en: 'Inconclusive clients', zh: '待确认客户端' },
  logs_result_no_data: {
    en: 'The report was generated with no available monitoring data. The filters are recorded in the file.',
    zh: '报告已生成，暂无可用监控数据。筛选条件已写入文件。',
  },
  logs_result_file: { en: 'Markdown report', zh: 'Markdown 报告' },
  logs_result_summary: { en: 'Client summary', zh: '客户端汇总' },
  logs_result_no_summary: {
    en: 'Event exports do not produce a client summary.',
    zh: '事件流水不生成客户端汇总。',
  },
  logs_result_saved_hint: {
    en: 'The HTML and Markdown files are written on this PC; both paths above are absolute.',
    zh: 'HTML 与 Markdown 文件保存在本机，以上路径为绝对路径。',
  },
  logs_copy: { en: 'Copy', zh: '复制' },
  logs_copied: { en: 'Copied', zh: '已复制' },
  logs_copy_failed: { en: 'Copy failed', zh: '复制失败' },
};
