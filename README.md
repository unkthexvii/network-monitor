# Network Monitoring System

[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%207%2B-blue)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
[![Release](https://img.shields.io/github/v/release/unkthexvii/network-monitor)](https://github.com/unkthexvii/network-monitor/releases)

Real-time network surveillance tool for Windows. Monitors endpoints via ICMP ping and SNMP telemetry — with a live web dashboard and **full-screen NOC wall display**.

> 🖥️ **Big Screen Ready:** Open `/wall` on any browser for a live NOC wall display — shows offline device count, outage list, and scrolling event feed. Perfect for TV/monitor dashboards in network operations centers.

## Screenshots

![Dashboard](screenshots/dashboard.png)
*Dashboard — summary stats, recent events, offline device list*

![Wall Display](screenshots/wall.png)
*Wall display — full-screen NOC view with outage counter and event feed*

![Device Management](screenshots/device-management.png)
![Discover LAN](screenshots/discover-lan.png)
*Device management and LAN discovery*

![Device Detail](screenshots/device-detail.png)
*Device detail panel with SNMP info and performance charts*

![Network Topology](screenshots/network-topology.png)
*Interactive network topology map*

![Alert History](screenshots/alert-history.png)
*Alert history with filtering*

![Performance Report](screenshots/performance-report.png)
*PDF performance report generation*

## Quick Start

### Option 1: Run from Source (Development)

```batch
:: Requires Python 3.10+ and Administrator privileges
python main.py
```

Open [http://localhost:8000](http://localhost:8000)

### Option 2: Download the EXE (no logo included)

[⬇️ **Download Latest Release**](https://github.com/unkthexvii/network-monitor/releases)

```batch
:: Run as Administrator
NetworkMonitor_Win7.exe
```

Open [http://localhost:8000](http://localhost:8000)

> ⚠️ **Administrator privileges are required** for ICMP ping to work on Windows.
> ℹ️ The release EXE does **not** include any logo file — place your own logo in the `logo/` folder next to the executable for branded PDF reports.

> 💡 After extracting the release EXE, you can also use `run_on_win7.bat` to auto-elevate and launch. Read `docs/README.md` for the full documentation index.

---

## First-Time Setup

### 1. Add Devices
1. Open the web UI at `http://localhost:8000`
2. Go to **Device Management** → **Add Device**
3. Enter IP address and device type
4. Save — monitoring starts immediately

### 2. Auto-Discover (Optional)
1. Go to **Device Management** → **Discover LAN**
2. Select a subnet from the dropdown
3. Click **Start Discovery**
4. Check the boxes for found devices and import them

### 3. Configure SNMP (Optional)
When adding/editing a device:
- **Version:** `v2c` or `v3`
- **v2c:** Enter the community string (e.g., `public`)
- **v3:** Enter username, auth password, and privacy password

SNMP is fetched on demand: open the device's detail panel and click **Refresh** in the **SNMP Details** section. No background SNMP polling runs; each successful refresh replaces the stored snapshot and updates the "Last fetched" timestamp.

For a single click across the whole inventory, use **Device Management** → **Refresh SNMP + LLDP**. It starts one background refresh for every device with SNMP `v2c`/`v3` configured (paused devices included), fetching SNMP first and then LLDP neighbors per device. Only one bulk refresh runs at a time, concurrency is bounded by `MONITOR_BULK_REFRESH_CONCURRENCY` (default 6), and LLDP is skipped for devices whose SNMP query fails. Each device is committed independently so a failure keeps its previous snapshot and never aborts the rest. Progress is reported over SSE at most once per second with a single completion event and one page refresh at the end; the button is hidden in read-only/unauthenticated mode. `GET /api/devices/refresh-all` returns the current/last job state.

### 4. Import APs from WLC (Optional)
1. Go to **Device Management** → **Import APs from WLC**
2. Select a monitored wireless controller from the list (its saved SNMP settings are reused automatically), or choose **Other / new WLC** and enter its IP address and SNMP credentials (v2c community or v3 user/auth/priv)
3. Click **Fetch Access Points** — the controller's associated APs are listed with their current client count, AP group, uptime and reported Ethernet/radio MAC addresses
4. Tick the APs to import or link, optionally set a shared Site/Location/Rack. Already-monitored APs show a **Monitored — will link** badge and can be selected; APs without an IP address or existing devices that cannot be linked (not an Access Point, linked to another WLC, MAC/IP conflict) are disabled with a reason badge
5. Click **Import / Link Selected APs**

Supported controllers: Cisco AireOS (including 4400 series), Cisco Catalyst 9800 (IOS-XE), ArubaOS controllers, and Aruba Instant. The WLC is added (or updated) as a device with the entered SNMP settings (reused settings are kept as-is), and each new AP is added as a ping-only **Access Point** (no SNMP credentials are copied to the APs). When a WLC is deleted, its imported APs stay monitored but become unlinked.

An existing **Access Point** device already monitored at the same IP or MAC as a controller AP is linked to the controller instead of being duplicated. Linking preserves the user-owned settings (name, site, location, rack, remark, enabled state, check interval and SNMP settings) and existing non-blank model/serial, while updating the controller-reported radio/Ethernet MACs, AP group, status snapshot (client count, uptime) and IP address (the device is relocated if the controller reports a different IP). Non-Access-Point devices, APs already linked to another controller, and MAC/IP conflicts are skipped and reported by the preview.

Each imported AP shows an **AP Details via WLC** block in its detail panel with the last known client count and fetch time, the AP group name (IOS-XE site tag) and uptime when reported by the controller, the associated clients (MAC, IP, username and SSID on Cisco WLCs), the controller lookup (radio) MAC, the AP's Ethernet MAC (when reported by the controller), the linked controller's name and IP, and the cached CDP neighbor (name, IP, port, platform, version) reported by the controller. Click **Refresh** there to query the linked controller on demand — nothing is polled in the background. If the controller does not report a value for that AP, it is shown as `—` (never a fake `0`). AP group, uptime, client list and CDP neighbors are fetched on a best-effort basis and vary by controller platform and firmware; client lists and CDP neighbors are fetched from Cisco WLCs only (Aruba controllers show that they are not reported).

A wireless controller's detail panel lists its **Imported Access Points** (name, IP/MAC, status, last known client count, and AP group/uptime when reported). Click any row to open that AP's detail; a **Back to <controller>** button at the top of the panel returns to the WLC. The drill-down history clears when the panel is closed. Only APs imported from or linked to the controller are listed; existing devices that could not be linked are skipped during import.

### 5. LLDP Neighbors (On Demand)

For any device with SNMP v2c/v3 enabled, the detail panel includes an **LLDP Neighbors** section backed by the standard vendor-neutral `LLDP-MIB` (`1.0.8802.1.1.2`). Click **Refresh** to fetch the device's LLDP remote neighbor table on demand — neighbor name, local and remote port, management IP, chassis ID and system description. Opening the panel never queries the device, and devices whose LLDP agent is disabled or unsupported are reported as not exposing LLDP-MIB. A failed query keeps the previous snapshot.

---

## Mute Alerts (Per Device)

Flapping or noisy devices can be muted individually so they stop playing alarm sounds without stopping monitoring or hiding anything:

- **Devices page:** click the speaker icon in a device row to mute/unmute it immediately. Muted devices show a muted-speaker icon next to their name in the table, dashboard offline list and dashboard event feed.
- **Device detail panel:** under the configuration actions, choose a duration (`Mute until unmuted`, `1 hour`, `8 hours`, `24 hours` or `7 days`) and click **Mute Alerts**. While muted, the header shows a **MUTED** badge, the duration selector is hidden, and the button becomes **Unmute Alerts**; timed mutes show the local expiry time below the buttons.
- **What is suppressed:** only the audible alarm for that device (`offline.mp3` / `online.mp3`) in the web UI and the `/wall` display. Other devices keep their normal sounds.
- **What keeps working:** ping monitoring, state transitions, SSE updates, Alert history, dashboard recent events, wall outage list/hero counter/event feed, reports, topology and SNMP/LLDP refreshes all behave as before. Muted devices still appear as offline, still record Alert rows and are marked `MUTED` on the wall (and with a muted-speaker icon in the web UI) so you can see what is happening without being alarmed.
- **Timed mute:** a timed mute expires automatically at `muted_until`; from then on transitions play sound again with no manual step. Expired mutes are reported as unmuted.
- **Permissions:** muting is a mutation — it requires login and is blocked in read-only mode. The `MUTED` badge and icons remain visible to read-only/unauthenticated viewers.
- **API:** `PUT /api/devices/{id}` accepts `"muted": true|false` and optional `"muted_until"` (ISO-8601; naive datetimes are treated as UTC, timezone-aware values are converted to UTC). `"muted": true` without `muted_until` mutes until explicitly unmuted; `"muted": false` always clears the mute and any expiry, as does an expiry already in the past; `"muted": null` and a lone `muted_until` are ignored. Device payloads include `"muted"` and `"muted_until"`; `status_change` SSE events include `"muted"` so clients know whether to skip audio. Saving other device settings never changes the mute state.

---

## Searching

**Device Management search** filters the device table as you type. It matches device name, IP address, AP radio/Ethernet MAC (`ap_mac` / `ap_ethernet_mac`), serial number, model, vendor, site, location, rack, remark and SNMP `sysName`/`sysLocation`. MAC searches ignore separators and case, so `aabb.ccdd.eeff`, `AA-BB-CC-DD-EE-FF`, `aabbccddeeff` and `AA:BB:CC:DD:EE:FF` all find the same device.

---

## Pages

| Page | URL | Description |
|------|-----|-------------|
| **Dashboard** | `/dashboard` | Summary stats, recent events, offline devices |
| **Wall Display** | `/wall` | **Full-screen NOC wall** — hero counter, outage list, scrolling event feed, auto-scroll |
| **Devices** | `/devices` | Device management, add/edit/delete, per-device alarm mute, LAN discovery, import APs from WLC, one-click SNMP + LLDP refresh; search by name/IP/MAC/serial/model |
| **Alerts** | `/alerts` | Alert history with filtering and search |
| **Topology** | `/topology` | Interactive network topology map |
| **Reports** | `/reports` | Performance reports (PDF export) |

---

## Configuration

All settings are in `core/config.py`. Override via environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `MONITOR_PORT` | `8000` | Web server port |
| `MONITOR_PING_COUNT` | `3` | ICMP ping packets per check |
| `MONITOR_PING_TIMEOUT` | `1.0` | Ping timeout in seconds |
| `MONITOR_OFFLINE_THRESHOLD` | `3` | Consecutive failures to declare OFFLINE |
| `MONITOR_ONLINE_THRESHOLD` | `3` | Consecutive successes to declare ONLINE |
| `MONITOR_PING_INTERVAL` | `0.2` | Seconds between ICMP pings |
| `MONITOR_STAT_RETENTION_DAYS` | `7` | Minute stats retention (days) |
| `MONITOR_EVENT_RETENTION_DAYS` | `90` | Alert history retention (days) |
| `MONITOR_ARCHIVE_RETENTION_MONTHS` | `3` | Calendar months of archive DBs to keep (`0` = keep forever) |
| `MONITOR_BACKUP_KEEP` | `3` | Number of automatic pre-cleanup backups to keep |
| `MONITOR_DATABASE_URL` | `sqlite+aiosqlite:///monitor.db` | Database path |
| `MONITOR_DB_POOL_SIZE` | `3` | Connection pool size (SQLite WAL allows concurrent reads) |
| `MONITOR_CACHE_TTL` | `60` | Dashboard/report cache TTL (seconds) |
| `MONITOR_BULK_REFRESH_CONCURRENCY` | `6` | Max devices fetched concurrently by the on-demand bulk SNMP + LLDP refresh |
| `MONITOR_READONLY` | `false` | Global read-only mode (disables all mutations) |
| `MONITOR_DEFAULT_PASSWORD` | *(random)* | Initial admin password override |
| `MONITOR_SESSION_HOURS` | `24` | Auth session lifetime (hours) |

---

## Remote Diagnostics

Diagnostic endpoints accessible without authentication from any machine on the network:

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/diag/health` | App uptime, RSS, DB size, free disk, WAL, integrity status, SSE clients, GC objects |
| GET | `/api/diag/dbstats` | Row counts per table (may be slow on large DBs) |
| GET | `/api/diag/memory` | Memory snapshot + tracemalloc + GC stats |
| GET | `/api/diag/tracemalloc?reset=true` | Top 20 allocations by file:line |
| GET | `/api/diag/cleanup` | Shows rows pending cleanup and integrity check |
| POST | `/api/diag/cleanup` | Create backup, archive old rows, prune archives >3 months, delete |
| GET | `/api/diag/vacuum` | Shows DB page info, wasted space |
| POST | `/api/diag/vacuum` | Physically compact DB (pause scheduler, dispose pool, VACUUM + checkpoint) |
| GET | `/api/diag/checkpoint` | Shows WAL status |
| POST | `/api/diag/checkpoint` | Truncate WAL |

Example — check memory on a remote server:
```powershell
curl http://SERVER:8000/api/diag/health
```

---

## Building from Source

### Modern Windows (10/11)
```batch
build.bat
```
Output: `dist\NetworkMonitor.exe`

### Windows 7
```batch
build_win7.bat
```
Output: `dist\NetworkMonitor_Win7.exe`

The Windows 7 build pins Python 3.8 via `uv` (the last CPython release
with native Windows 7 support; Python 3.10.16+ is also incompatible with the
pinned PyInstaller 5.13.2).

Requires `uv` (Python package manager) — install with:
```powershell
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
```

---

## Database

- **SQLite** with WAL mode for performance
- File: `monitor.db` in the application directory
- Old data is automatically archived to `archives/archive_YYYY_MM.db`
- Only the last **3 calendar months** of archive files are kept automatically (older archive files are deleted; configure with `MONITOR_ARCHIVE_RETENTION_MONTHS`)
- Every cleanup run first creates a verified backup in `backups/` (newest 3 kept; configure with `MONITOR_BACKUP_KEEP`)
- Weekly VACUUM physically shrinks the database; weekly `PRAGMA quick_check` logs integrity status
- Logs use one file per type (`logs/app.log`, `logs/snmp_failures.log`), truncated/rewritten in place — no `.1/.2` rotation copies
- No separate database server required

### Maintenance CLI

Run while the app is stopped:

```batch
NetworkMonitor_Win7.exe --backup
NetworkMonitor_Win7.exe --vacuum
```

- `--backup` creates a verified copy in `backups\`
- `--vacuum` physically compacts `monitor.db` (checkpoint + VACUUM + truncate checkpoint)
- Results are written to `logs\maintenance.log` (overwritten each run)

---

## Project Structure

```
├── main.py              # Application entry point
├── api/                 # REST API routers
├── core/                # Monitoring engines (ICMP, SNMP, scheduler)
├── database/            # SQLAlchemy models and session
├── reporting/           # PDF report generation
├── static/              # Frontend SPA (HTML, JS, CSS)
├── docs/                # Architecture documentation
├── logo/                # Place your logo here (PNG/JPG/SVG)
│   └── .gitkeep
└── dist/                # Packaged executables
```

> **Logo:** Place your company logo in `logo/` (PNG, JPG, or SVG). It will appear in PDF reports and as the favicon. The folder contains a `.gitkeep` to preserve the directory structure — replace it with your own logo file.

---

## Documentation

- [Architecture Overview](docs/overview.md)
- [Backend Details](docs/backend.md)
- [Frontend UI](docs/frontend.md)
- [Documentation Index](docs/README.md)
