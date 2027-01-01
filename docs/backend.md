# Network Monitoring System - Backend Core Documentation

This document provides a module-by-module breakdown of the FastAPI backend application.

---

## 1. Application Entrypoint (`main.py`)

The entrypoint initializes the ASGI server and handles environment preparation, security assertions, and runtime configurations.

### Key Capabilities
- **Administrator Elevation Check:** Uses Windows system APIs (`ctypes.windll.shell32.IsUserAnAdmin()`) at boot. Raw ICMP sockets require local administrator permissions on Windows. The application exits immediately with instructions if not elevated.
- **Port Conflicts Buster:** Resolves port locking issues on restart. It scans active ports and automatically issues a `taskkill /F /PID <pid>` command if the target port (default `8000`) is in use by another process.
- **Asset Extraction (PyInstaller compatibility):** When compiled into a single executable, assets (e.g., HTML, CSS, JS, sound files) are bundled into a temporary folder (`sys._MEIPASS`). `main.py` detects if the app is frozen and extracts these files to the local execution directory for modification and persistence.
- **FastAPI Lifespan Context:** Manages startups (initializing database, loading device cache, registering SSE publishers, spinning up workers) and graceful shutdowns (shutting down scheduler threads).
- **CORS & Middleware:** Restricts cross-origin requests to localhost origins only, enforces dynamic GZip compression (skipping SSE streams to prevent buffer chunks hanging), and appends "No-Cache" HTTP headers to APIs and assets.

---

## 2. Database Module (`database/`)

The database is built on **SQLite** using **SQLAlchemy Asyncio** with the `aiosqlite` driver.

### Database Tuning (`database/session.py`)
To prevent database locking and increase write throughput for rapid polling, the connection engine enforces the following PRAGMAs:
- **Write-Ahead Logging (WAL):** Enables concurrent reads and writes.
- **Synchronous Mode = NORMAL:** Reduces disk synchronization cycles.
- **Memory Temp Storage & Cache Tuning:** Caches temporary indexes in RAM (`PRAGMA temp_store=MEMORY`) and maps up to 256MB of memory for fast reads (`PRAGMA mmap_size=268435456`). Cache size is set to 20MB (`PRAGMA cache_size=-20000`). WAL file growth is capped at 64 MB per connection (`PRAGMA journal_size_limit=67108864`). WAL size is **per-connection**; a global cap is not possible with SQLite's connection-level PRAGMAs.
- **Foreign Keys ON:** Ensures referential integrity.
- **Busy Timeout:** 5-second wait before failing on locked DB.
- **Pool Size:** `pool_size=3, max_overflow=1` (configurable via `MONITOR_DB_POOL_SIZE` env var). WAL mode allows concurrent reads, so a small pool prevents connection starvation while keeping write contention minimal.

### Dynamic Auto-Migration
The system checks schema integrity during database initialization. It uses `PRAGMA table_info` to inspect existing columns and dynamically applies `ALTER TABLE ADD COLUMN` statements. This prevents schema drift when upgrading without corrupting user configuration. Covers `created_at`, `updated_at`, `recovery_count`, WLC AP linkage (`wlc_device_id`, `ap_mac`, `ap_ethernet_mac`, `ap_group`), and all SNMP fields including `snmp_updated_at`, `client_count_updated_at`, `ap_uptime`, `ap_cdp_data`, `ap_clients_data`, `ap_cdp_data`, `lldp_data`, and `lldp_updated_at`.

### Data Schema (`database/models.py`)
- **`Device`:** Hardware metadata (IP, name, device type, enabled status, remark, site, location, rack, vendor, model, SNMP authentication, check interval, latency/packet-loss thresholds, timestamps). Also holds WLC AP linkage for access points imported from a controller: `wlc_device_id` (nullable self-referencing FK to `devices.id` with `ON DELETE SET NULL`), `ap_mac` (normalized `AA:BB:CC:DD:EE:FF` controller AP-table index MAC used for SNMP lookups: radio/base MAC on Cisco, Ethernet MAC on Aruba), `ap_ethernet_mac` (the AP's wired Ethernet MAC when the controller reports it separately), and `ap_group` (AP group name on AireOS/ArubaOS, site tag name on IOS-XE, as last reported by the controller).
- **`DeviceStatus`:** Real-time state. Includes latency, packet loss, fail/recovery counts, system information (sys_name, sys_descr, sys_uptime, sys_contact, sys_location), asset tracking (`client_count`, `ap_count`, `serial_number`, `snmp_custom_data`), `snmp_updated_at` (timestamp of the last successful on-demand SNMP refresh), `client_count_updated_at` (timestamp of the last on-demand per-AP refresh), `ap_uptime` (last reported AP uptime formatted as `Xd HH:MM:SS`), `ap_cdp_data` (JSON CDP snapshot `{"supported": bool, "neighbors": [{name, ip_address, port, platform, version, local_interface}]}`), and `ap_clients_data` (JSON associated-client snapshot `{"supported": bool, "clients": [{mac, ip_address, username, ssid}]}`).
- **`Alert`:** Alarm audit log with timestamps and status transitions (`ONLINE`, `OFFLINE`, `INITIALIZED`, `PAUSED`, `RESUMED`).
- **`MinuteStat`:** Per-device minute-level aggregates (avg/min/max latency, packet loss, uptime %).
- **`TopologyTab` / `TopologyNode` / `TopologyLink`:** Interactive topology mapping.
- **`Setting`:** Key-value configuration store.

---

## 3. Core Engine Module (`core/`)

The core engines orchestrate network telemetry, threshold checks, debouncing, and alert creation.

### Authentication (`core/auth.py`)
- PBKDF2-HMAC-SHA256 password hashing with 200,000 iterations and random salt.
- In-memory `SessionStore` for auth tokens: create, validate, revoke, and cleanup of expired sessions.
- `get_token_from_request()` extracts the session token from `auth_token` cookie or `Authorization: Bearer` header.
- Default admin password generated via `secrets.token_urlsafe(12)` if `MONITOR_DEFAULT_PASSWORD` is not set.

### Archive Queries (`core/archive_query.py`)
- Cross-database federation queries for archived monthly databases in `archives/`.
- Validates archive file paths with regex and path traversal checks to prevent SQL injection and arbitrary file reads.
- Provides `get_federated_stats_aggregates()`, `get_federated_incident_count()`, `get_federated_minute_stats()`, and `get_federated_alerts()` for querying both main and archived data.

### Device Cache (`core/device_cache.py`)
- In-memory cache of all devices + their live status (`CachedDevice` dataclass).
- Loaded from DB on startup, refreshed every 30 seconds. Both read only the cache-relevant columns (never the large status text such as `sys_descr`, `snmp_custom_data`, `ap_cdp_data`, or `ap_clients_data`); the 30-second refresh preserves in-memory live status for existing devices and only queries `DeviceStatus` for devices newly discovered in that pass.
- Eliminates per-second DB queries during ping cycles — O(1) lookups.
- Tracks `fail_count`, `recovery_count`, `last_ping_start` for anti-flapping and backpressure.

### Workers & State Machine (`core/workers.py`)
- Coordinates ICMP ping execution in parallel chunks of 50 devices, with a global semaphore limiting concurrent chunks to 10 (500 max concurrent pings).
- Processes ping results through a state machine that applies debounce thresholds:
  - Consecutive failures increment `fail_count`; when reaching `OFFLINE_THRESHOLD` (default 3), declares OFFLINE.
  - Consecutive successes increment `recovery_count`; when reaching `ONLINE_THRESHOLD` (default 3), declares ONLINE.
- Generates Alert records and dispatches SSE events on state transitions.
- Batch-writes status updates to DB (single query, not N+1). Queries are chunked to avoid SQLite's 999-variable limit.
- Tracks `first_fail_time` per streak for accurate `offline_since` timestamps.

### ICMP Ping Engine (`core/icmp_engine.py`)
- Asynchronous ICMP ping using `icmplib` library.
- Configurable count (default 3), interval (0.2s), and timeout (1.0s).
- Returns per-IP status (ONLINE/OFFLINE), latency (ms), and packet loss.
- Windows limitation: `select()` struggles with >100 raw sockets — mitigated by chunking to 50.

### Ping Buffer (`core/ping_buffer.py`)
- Thread-safe in-memory buffer for 1-second ping samples.
- Replaces per-second DB writes — reduces DB writes by ~98%.
- Flushed every 60 seconds by the aggregator into MinuteStat rows.
- Capped at 100 samples per device (prevents unbounded growth, ~1.5 min at 1s intervals).

### SNMP Asset Collector (`core/snmp_engine.py`)
- A PySNMP-based client that queries hardware telemetry **on demand** (no background SNMP polling).
- **Manual Refresh:** `POST /api/devices/{device_id}/snmp/refresh` fetches the device snapshot and stores it in the existing `DeviceStatus` row (`sys_name`, `sys_contact`, `sys_location`, `sys_descr`, `sys_uptime`, `client_count`, `ap_count`, `serial_number`, `snmp_custom_data`, `snmp_updated_at`). A successful refresh replaces the snapshot; a failed refresh returns an error and leaves the previous snapshot/timestamp untouched.
- **Bulk Refresh (on demand):** `core/snmp_refresh.py` implements a single-flight background job for every device with SNMP `v2c`/`v3` enabled (paused devices included). `POST /api/devices/refresh-all` starts it and returns immediately (`{message, started, state}`, or `started: false` when no SNMP devices exist; `409` with the running state if a job is already active). `GET /api/devices/refresh-all` returns the current/last job state (`instance_id`, `job_id`, `running`, `total`, `completed`, `snmp_updated`, `snmp_failed`, `lldp_updated`, `lldp_failed`, `lldp_skipped`, `started_at`, `finished_at`, `duration_s`, `error`). A fixed worker pool bounded by `MONITOR_BULK_REFRESH_CONCURRENCY` (default 6) fetches SNMP then LLDP for each device using the shared singleton `SnmpEngine`; LLDP is skipped when the SNMP query fails. Results are applied one device at a time through one DB session (`DeviceStatus` row auto-created with status `UNKNOWN` when missing), each commit independent; DB errors roll back that device only, and failed fetches keep the previous SNMP/LLDP snapshots and timestamps. Credentials stay in memory for the fetch and are never included in job state, SSE payloads, or logs. SSE emits throttled `snmp_refresh_progress` at most once per second plus one `snmp_refresh_complete` at the end (never per-device `status_change` events), and publish failures are logged without aborting the job. Shutdown cancels the running job before the SNMP engine is reset and the DB pool disposed.
- **Standard SNMP Query:** Retrieves `sysName.0`, `sysDescr.0`, `sysUpTime.0`, `sysContact.0`, and `sysLocation.0` using explicit numeric OIDs with scalar instance `.0`.
- **Base Asset Query:** `ifNumber.0`, `entPhysicalSerialNum.1`, `entPhysicalModelName.1`, and `entPhysicalName.1`.
- **WLC (Wireless Controller) Metrics:** Queries are vendor-gated from `sysDescr`/`sysName` (Cisco vs Aruba; unknown vendors query both families). Cisco AireOS/9800 scalars: `1.3.6.1.4.1.9.9.618.1.8.12.0` total clients, `1.3.6.1.4.1.9.9.618.1.8.4.0` AP count, and `1.3.6.1.4.1.9.9.513.1.3.35.0` (`cLApGlobalAPConnectCount`) Catalyst 9800 AP fallback. ArubaOS controller scalars: `1.3.6.1.4.1.14823.2.2.1.5.2.1.1.0` APs and `...1.5.2.1.2.0` clients (`WLSX-WLAN-MIB`, preferred), with `...1.1.3.1.0` / `...1.1.3.2.0` (`WLSX-SWITCH-MIB`) as fallback. When scalars are absent, table walks fill gaps: Cisco per-WLAN clients (sum of `1.3.6.1.4.1.14179.2.1.1.1.38`) and associated APs (`bsnAPOperationStatus = associated(1)` from `1.3.6.1.4.1.14179.2.2.1.1.6`); Aruba Instant clients/APs counted by GETBULK from `aiClientName` (`1.3.6.1.4.1.14823.2.3.3.1.2.4.1.5`) and `aiAPName` (`1.3.6.1.4.1.14823.2.3.3.1.2.1.1.2`). Missing metrics are hidden in the UI.
- **WLC AP Import & Per-AP Client Counts (on demand):** `fetch_wlc_access_points()` walks per-AP SNMP table columns (GETBULK, one column per walk, capped at 2048 rows) and returns each associated AP's controller lookup MAC, Ethernet MAC (when reported), name, IP, model, serial, current client count, and best-effort AP group and uptime (`ap_group`, `ap_uptime`; `None` when the platform/firmware does not expose them), trying the controller families in turn (hinted by `sysDescr`/`sysName`, falling back to the next family when a primary table does not respond): Cisco AireOS `bsnAPTable` (`1.3.6.1.4.1.14179.2.2.1.1`, columns `.1.3` name, `.1.16` model, `.1.17` serial, `.1.19` IP, `.1.33` Ethernet MAC, `.1.6` status, `.1.30` `bsnAPGroupVlanName` AP group — empty when the AP has no group override; row index = radio/base MAC) with `bsnAPIfLoadParametersTable` column `...2.2.1.13.1.4` summed per AP MAC across slots, plus best-effort uptime from `CISCO-LWAPP-AP-MIB` `cLApUpTime` (`1.3.6.1.4.1.9.9.513.1.1.1.1.6`, same radio-MAC index; firmware without it returns no rows); Cisco Catalyst 9800 `cLApTable` (`1.3.6.1.4.1.9.9.513.1.1.1`, `.1.2` Ethernet MAC, `.1.5` name, `.1.6` `cLApUpTime` uptime TimeTicks, `.1.72` active clients, `.1.104` `cLApSiteTagName` site tag used as the AP group) with `cLApExtTable` (`...9.9.513.1.1.10`, IPv4 addresses only); ArubaOS `wlsxWlanAPTable` (`1.3.6.1.4.1.14823.2.2.1.5.2.1.4`, `.1.3` name, `.1.2` IP, `.1.4` `wlanAPGroupName`, `.1.6` serial, `.1.12` `wlanAPUpTime` uptime TimeTicks, `.1.13` model, `.1.19` up/down status) with `wlsxWlanRadioTable` column `...5.2.1.5.1.7` summed per AP MAC; Aruba Instant `aiAccessPointTable` (`1.3.6.1.4.1.14823.2.3.3.1.2.1`, `.1.2` name, `.1.3` IP, `.1.4` serial, `.1.6` model, `.1.9` `aiAPUptime` uptime TimeTicks, `.1.11` status; no per-AP group column, so `ap_group` stays `None`) with `aiRadioTable` column `...2.3.3.1.2.2.1.21` summed per AP MAC. Uptime TimeTicks values are formatted as `Xd HH:MM:SS` (hundredths of a second, `ticks // 100`; same style as `sys_uptime`). On ArubaOS/Aruba Instant the table index itself is the AP Ethernet MAC, so `ethernet_mac` equals `mac`. APs whose status column reports down are excluded from `fetch_wlc_access_points()` (import preview), while `fetch_wlc_ap_details()` keeps them so a linked AP that is currently down still resolves; `0.0.0.0` / missing IPs and non-IPv4 addresses become `ip_address = None`. IP-typed values are formatted via `prettyPrint()`/raw octets because PySNMP `IpAddress` subclasses `OctetString`. A reported `0` clients is a real zero; an absent column/row yields `None` ("unavailable"), never a fake zero. `fetch_wlc_ap_client_count()` reuses this lookup for one AP MAC. `fetch_wlc_ap_details()` returns one AP's `{mac, ethernet_mac, client_count, ap_group, ap_uptime, clients_supported, clients, cdp_supported, cdp_neighbors}`; on Cisco platforms (`aireos`, `iosxe`) it additionally walks the client table — AireOS `bsnMobileStationTable` (`1.3.6.1.4.1.14179.2.1.4.1`: `.2` IP, `.3` username, `.4` AP radio MAC, `.7` SSID) or IOS-XE `cldcClientTable` (`1.3.6.1.4.1.9.9.599.1.3.1.1`: `.8` AP radio MAC, `.10` IP, `.27` username, `.28` SSID), indexed by client MAC — walking the AP radio MAC column first, keeping only rows whose AP radio MAC matches the target, then skipping the remaining client columns when there is no match; results are `{mac, ip_address, username, ssid}` sorted by MAC, and an absent table yields `clients: []` (never fails the refresh). It also walks `CISCO-LWAPP-CDP-MIB` `clcCdpApCacheTable` (`1.3.6.1.4.1.9.9.623.1.3.1.1`, columns `.5` local interface, `.6` neighbor name, `.7` address type, `.8` address, `.9` remote port, `.10` version, `.12` platform), joining rows to the AP by the leading 6-octet radio MAC of the table index and formatting the neighbor IP only for IPv4 addresses. An absent/unsupported CDP table yields no neighbors (never fails the refresh); Aruba platforms report `clients_supported=False` and `cdp_supported=False` with empty lists. Failures raise `WlcSnmpError` with a user-facing message (no credentials are logged or returned). `_walk_snmp_column()` accepts `start_suffix` to scope a walk to one index sub-tree and stops as soon as rows leave that prefix; CDP neighbor walks use the AP radio MAC prefix so large controller caches are not walked in full. Client-table matching checks both the radio MAC and the reported Ethernet MAC.
- **LLDP-MIB Neighbors (on demand):** `fetch_lldp_neighbors()` is vendor neutral and works for any SNMP v2c/v3 device. It probes `lldpLocChassisId.0` (`1.0.8802.1.1.2.1.3.2.0`) with a single GET; `NoSuchObject`/`NoSuchInstance`/`noSuchName` (or a fallback remote-table walk) yields `{"supported": False, "neighbors": []}` when the agent does not implement LLDP. When supported, it walks `lldpRemSysName` (`.1.4.1.1.9`), `lldpRemChassisIdSubtype`/`lldpRemChassisId` (`.4`/`.5`), `lldpRemPortIdSubtype`/`lldpRemPortId`/`lldpRemPortDesc` (`.6`/`.7`/`.8`), `lldpRemSysDesc` (`.10`), local `lldpLocPortDesc`/`lldpLocPortIdSubtype`/`lldpLocPortId` (local port labels) and `lldpRemManAddrIfSubtype` (`1.0.8802.1.1.2.1.4.2.1.1`; the table index embeds `timeMark.localPortNum.remIndex.manAddrSubtype.manAddr`, from which IPv4/IPv6/MAC management addresses are decoded, preferring IPv4). Each neighbor is `{local_port, local_port_num, name, ip_address, port, port_description, chassis_id, description}`. Binary `macAddress`/`networkAddress` identifiers are decoded from raw octets (IANA address family octet + address, or bare address; undecodable binary data becomes `None`, never raw text). Walks are capped at 1024 rows; a walk transport/SNMP error raises `LldpSnmpError` instead of looking like an empty neighbor list, so a failed refresh never overwrites a stored snapshot. `POST /api/devices/{id}/lldp/refresh` (null for non-SNMP devices; 404 unknown) stores `{supported, neighbors}` as JSON in `DeviceStatus.lldp_data` with `lldp_updated_at` and returns the updated device dict + elapsed time (502 on failure, previous snapshot kept). Standard device dicts include parsed `lldp_data` and `lldp_updated_at`.
- **Partial-Batch Tolerance:** If a multi-OID extra GET fails with an SNMP `errorStatus`, each extra OID is retried individually in request order so supported metrics still come back. Extra OID transport timeouts skip fallback table walks.
- **Device-Specific Metrics:** Cisco switch CPU/memory/temperature, UPS battery status/charge, printer toner/pages/name, and server CPU load/storage size/used. Server storage values are converted from allocation units to bytes when `hrStorageAllocationUnits.1` is available; otherwise they are labelled as allocation units.
- **OID Matching:** Responses are matched by exact numeric OID (including instance suffix) rather than suffix matching; unsupported OIDs (`NoSuchObject`, `NoSuchInstance`, `EndOfMibView`) are ignored.
- **Text Decoding:** OCTET STRING values (including multi-line `sysDescr`, names, contacts, locations, and asset strings) are decoded from their raw bytes as UTF-8 with CP1252/Latin-1 fallback instead of `prettyPrint()`, which would hex-encode any string containing CR/LF or non-ASCII bytes into a `0x...` digit dump.
- **Custom Data:** Extra metrics are stored as JSON in `snmp_custom_data`; only the lightweight aggregate snapshot is kept (no SNMP history, charts, alerts, or interface tables).

### Alert Engine (`core/alert_engine.py`)
- **Now a lightweight callback registry.** The actual state machine and debouncing logic lives in `workers.py:_process_ping_chunk()`.
- Provides `_notify_callback` and `register_notify_callback()` used by `api/devices.py` for pause/resume SSE notifications.

### Scheduler (`core/scheduler.py`)
- Runs background tasks using `APScheduler`.
- **Ping Poller:** Every 1 second, scans the device cache for due devices.
- **Minute Aggregator:** Every 60 seconds, flushes the ping buffer into MinuteStat records.
- **Device Cache Refresh:** Every 30 seconds, re-syncs from DB to pick up adds/removes/edits.
- **WAL Checkpoint:** Every 5 minutes, truncates the SQLite WAL to prevent unbounded growth.
- **Daily Cleanup (2 AM):** Creates a verified backup in `backups/` (keeps newest 3, matching the 3-month archive retention), archives old data (stats >7d, alerts >90d) into monthly databases, prunes archive DBs beyond the 3-month retention window, and ensures report indexes exist on retained archives. Archive queries use parameterized SQL and validated identifiers.
- **Weekly VACUUM (Sun 3 AM):** Pauses scheduler/disposes connection pool, runs VACUUM + `wal_checkpoint(TRUNCATE)` so the physical file shrinks, then resumes.
- **Weekly Integrity Check (Sun 4 AM):** Runs `PRAGMA quick_check(20)` and logs the result (also exposed via `/api/diag/health`).
- **Hourly Log Purge:** Removes stale `crash.log`; app logs are single files rewritten in place (no rotation backups).
- **Session Cleanup:** Every 6 hours, removes expired auth sessions from the in-memory store.
- **Memory Cleanup:** Every 5 minutes, forces garbage collection (`gc.collect()`), cleans stale SSE clients, and resets the SNMP engine if RSS exceeds 300 MB.

### Additional Modules
- **`core/config.py`:** All tunable constants with environment variable overrides.
- **`core/utils.py`:** Timeframe bounds, alert message building (O(N)), default check intervals.
- **`core/pagination.py`:** Reusable server-side pagination for SQLAlchemy queries.
- **`core/cache.py`:** `TTLCache` — bounded (500 entries) in-memory cache with per-key expiry and expired-first eviction.

---

## 4. API Endpoints (`api/`)

FastAPI handles REST requests and streams Server-Sent Events.

- **`devices.py`**: CRUD devices (`GET`, `POST`, `PUT`, `DELETE` `/api/devices`). LAN discovery (`/api/devices/discover`), CSV export, paginated listing with status/search/subnet/device_type filters (`device_type` exact match, `all` ignored; combined with search/status/subnet). The `search` term is a case-insensitive substring match across device `name`, `ip_address`, `site`, `location`, `rack`, `vendor`, `model`, `remark`, `ap_mac`, `ap_ethernet_mac`, `sys_name`, `serial_number` and `sys_location` (LIKE wildcards `%`/`_` are escaped so they match literally); MAC searches are separator- and case-insensitive (`compact_mac_query` strips `:`, `-`, `.` and spaces from hex-looking terms of 4+ chars, but never treats IPv4 addresses, short all-digit runs or non-hex text as MAC fragments). Bulk import (`POST /api/devices/bulk`), lightweight device names for comboboxes and the WLC import picker (`GET /api/devices/names` returning id, name, ip_address, device_type), per-device time-window stats (`GET /api/devices/{device_id}/stats`), linked access points of a wireless controller (`GET /api/devices/{device_id}/aps` → `{device_id, count, aps}` with standard device dicts for APs whose `wlc_device_id` matches, sorted by name; 404 for unknown devices), auto-detected subnets (`GET /api/devices/subnets`). Input validation via Pydantic validators (IP address, check interval, CIDR subnet). On-demand SNMP refresh (`POST /api/devices/{device_id}/snmp/refresh`) persists the snapshot and returns the updated device dict plus elapsed time. Bulk SNMP + LLDP refresh: `POST /api/devices/refresh-all` starts the background single-flight job (`409` with the running state if already active, `started: false` when there are no SNMP-enabled devices) and `GET /api/devices/refresh-all` returns the current/last job state; progress is delivered over SSE via throttled `snmp_refresh_progress` events and one `snmp_refresh_complete`, and failures keep each device's previous snapshot. WLC AP import: `POST /api/devices/wlc/aps` previews the controller's associated APs (with current client counts, Ethernet MAC (`ethernet_mac`), `ap_group`, `ap_uptime` and `already_monitored`/`existing_device_id` flags matched by IP or normalized AP MAC); `POST /api/devices/wlc/import` creates/updates the WLC device and creates the selected APs linked to it in one transaction (max 500 APs, duplicates/own-WLC IP/invalid MACs skipped, shared optional Site/Location/Rack, APs stored as ping-only `Access Point` with `snmp_version="None"` and no copied WLC credentials, initial client-count snapshot, normalized `ap_ethernet_mac`, `ap_group` and `ap_uptime` persisted for new APs). Leaving SNMP credentials blank reuses the stored SNMP settings (v2c community or v3 user/auth/priv) of the device already monitored at that IP — the same settings used by the device-list SNMP refresh; import then leaves those stored settings unchanged. Community strings and v3 usernames are trimmed of surrounding whitespace. The SNMP identity probe reads `sysDescr` and `sysName` with separate single-OID GETs for compatibility with older AireOS controllers (e.g. 4400), and transport failures surface the SNMP error reason (for example `No SNMP response received before timeout`). AireOS per-AP client counts come from `bsnAPIfLoadParametersTable` (`1.3.6.1.4.1.14179.2.2.13.1.4`). On-demand AP details: `POST /api/devices/{device_id}/clients/refresh` queries the linked WLC using its stored SNMP settings (the AP lookup keeps disassociated/down AP rows, so refreshing a linked AP that is currently down still resolves its row; only an AP absent from the controller table returns `None` → 502 `WLC did not report this AP`), stores `client_count` + `client_count_updated_at` (real `0` stored as zero), `ap_uptime` (`None` when not reported), updates `ap_ethernet_mac` and `ap_group` when reported (a stored group is kept when the controller omits the column), stores the CDP snapshot in `ap_cdp_data` (`{"supported": bool, "neighbors": [...]}`) and the associated-client snapshot in `ap_clients_data` (`{"supported": bool, "clients": [{mac, ip_address, username, ssid}]}`), and keeps the previous snapshot on failure. Standard device dicts include `ap_ethernet_mac`, `ap_group`, `ap_uptime`, and the parsed `ap_cdp_data` / `ap_clients_data`. Preview (`POST /api/devices/wlc/aps`) matches controller APs against existing devices by normalized radio MAC, then Ethernet MAC, then IP (an Access Point wins lookup collisions) and adds `existing_device_name`, `existing_device_type`, `linkable` and `skip_reason` (`None` for new APs, else `not_access_point`, `linked_to_other_wlc`, `mac_conflict` or `ip_conflict`). Import links linkable existing `Access Point` devices instead of skipping them — preserving user-owned fields (name, site, location, rack, remark, enabled, check interval, SNMP settings) and existing non-blank model/serial while updating `ap_mac`, `ap_ethernet_mac`, `ap_group`, IP (relocated when different, freeing the old IP for later candidates) and the status snapshot; an existing AP already linked to the same WLC is refreshed, and its MACs must not collide with another device. The import response is `{message, wlc_device_id, wlc_created, added_count, linked_count, skipped_count}` and `message` appends `, N existing linked` when applicable. On-demand LLDP refresh: `POST /api/devices/{device_id}/lldp/refresh` stores the LLDP neighbor snapshot in `DeviceStatus.lldp_data` / `lldp_updated_at` and returns the updated device dict + `elapsed_s` (400 for non-SNMP devices, 404 unknown, 502 on failure with the previous snapshot kept). Deleting a device (`database/repository.py:delete_device`) explicitly nulls `wlc_device_id` on child APs before deleting the WLC, in addition to the FK `ON DELETE SET NULL`.
- **`auth.py`**: Authentication endpoints (`POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/check`, `POST /api/auth/change-password`). Password hashing via PBKDF2-HMAC-SHA256 with 200,000 iterations and random salt, httpOnly cookie session store with configurable TTL. Rate-limited to 5 attempts per IP per minute via `FailedLoginRateLimiter`. Default password set via `MONITOR_DEFAULT_PASSWORD` env var on first run.
- **`dashboard.py`**: Network health statistics (`online`/`offline`/`paused`/`unknown` counts), recent events feed (paginated, 24h window, each event includes `id`, `device_id`, `device_name`, `ip_address`, `remark`, `alert_type`, `message` and UTC `timestamp`; `INITIALIZED` alerts excluded). State-change SSE events from `core/alert_engine.py` include `device_id`, `device_name`, `ip_address`, `device_type`, `remark`, `status`, `message` and `timestamp` so the wall display can update rows and its event rail without an extra fetch.
- **`alerts.py`**: Fetches paginated alert history with time/status/device filtering. Supports grouped-by-device or per-device views.
- **`topology.py`**: CRUD for topology tabs, nodes (positioned devices), and links (connections between devices). Icon type mapping by device category.
- **`reports.py`**: Generate and download performance PDF reports. UI data endpoint for report previews.
- **`stream.py`**: SSE stream for real-time updates. Uses `dict[id, {queue, last_activity, ip}]` for client tracking. Each generator waits up to 120s for queued events and emits a heartbeat on timeout, refreshing its own `last_activity` before stale cleanup so idle live clients stay registered; `_cleanup_stale_clients()` removes entries inactive beyond 300s (5 min). `sse-starlette` also sends keepalive pings every 30s. Limits: `MONITOR_SSE_MAX_TOTAL` (default 50) and `MONITOR_SSE_MAX_PER_IP` (default 10); excess connections receive a `connection_denied` event.

---

## 5. Reports Engine (`reporting/pdf_generator.py`)

Compiles professional-grade network health summaries.

- Uses the **fpdf2** library to build PDF files.
- **Visual Formatting:** Implements dynamic headers, page numbers, clean table layouts, and color-coded cell highlights based on status.
- **Company Branding:** Dynamically searches the `/logo` folder next to the executable. If a company logo is found (e.g. `.png` or `.jpg`), it embeds it into the PDF header automatically.
- **Content:** Includes an executive summary, device inventory table (with serial numbers and WLC client counts), average latency trends, and a complete history of network alerts during the reporting window.

---

## 6. Additional Endpoints

### Logo and Favicon
- **`/api/logo`** (`GET`): Serves the first image file found in the `logo/` directory next to the executable. Supports PNG, JPG, JPEG, GIF, SVG, and WebP formats. Returns 404 if no logo is found.
- **`/favicon.ico`** (`GET`): Serves the logo as a favicon. Returns 404 if no logo is found.

### Read-Only Mode
- **`/api/readonly`** (`GET`): Returns the current readonly status and whether the client is authenticated. No authentication required.
- **`/api/admin/readonly`** (`POST`): Toggles readonly mode. Requires authentication. When enabled, all mutating API requests (POST/PUT/DELETE) return HTTP 403.
- **Public read endpoints:** `/api/readonly`, `/api/devices`, `/api/devices/paginated`, `/api/devices/names`, `/api/devices/subnets`, per-device ping stats (`GET /api/devices/{id}/stats`), WLC-linked AP lists (`GET /api/devices/{id}/aps`), `/api/dashboard/*`, `/api/alerts`, `/api/topology`, `/api/reports/ui_data`, diagnostics, `/api/logo`, and `/favicon.ico` are readable without authentication and stay readable while read-only mode is active. Non-public `/api/` endpoints require authentication (HTTP 401 when unlocked) and mutating endpoints — including SNMP refresh — return HTTP 403 while read-only. The bulk refresh endpoints (`POST` and `GET /api/devices/refresh-all`) are auth-guarded and not in the public read set: both return HTTP 403 while read-only and HTTP 401 when unauthenticated and unlocked.
- **Static paths bypass the guard:** Requests outside `/api/` (pages and static assets) skip the readonly DB lookup and auth check entirely, so the UI and `/wall` stay loadable in read-only mode without extra per-asset database queries.
- **Cache headers:** `/api/` responses and `text/html` documents are `no-store`; `.js`/`.css` assets use `Cache-Control: no-cache` so browsers revalidate them via ETag/Last-Modified (304 when unchanged).
- Readonly mode can be set via the `MONITOR_READONLY` environment variable or via the API.

### Crash Handler
- The application installs a global exception handler (`sys.excepthook`) that writes unhandled exception tracebacks to `crash.log` in the application directory. This file is useful for debugging startup crashes and unhandled exceptions.
