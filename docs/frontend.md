# Network Monitoring System - Frontend UI Documentation

This document describes the structure, style system, and application logic of the frontend Single Page Application (SPA) and the NOC wall display.

---

## 1. UI Structure (`static/index.html`)

The frontend is a fully responsive SPA built with **Bootstrap 5** and **Bootstrap Icons**, designed with a clean, dark network operations center (NOC) aesthetic.

### Navigation Sidebar
- Located on the left side of the screen.
- Allows navigation between major modules: **Dashboard**, **Topology**, **Devices**, **Alerts**, and **Reports**.
- Displays dynamic status summaries (total online/offline counts).
- Shows login/logout button based on authentication state.

### Main Content Panels
The page transitions dynamically using tab panes:

1. **Dashboard:** Displays KPI widgets (Online, Offline, Paused, Total counts), a paginated offline device list, and a paginated recent events feed (24h window).
2. **Search:** Global lookup page (`#page-search`, sidebar magnifier). A single input (`#globalSearchInput`) runs a debounced live `GET /api/search?q=...&limit=50` against saved snapshots (no device queries) and renders grouped sections — **Devices**, **AP Clients**, **Switch Port MACs**, **Neighbors (LLDP / CDP)** — each with a total-count badge and a "(showing first N)" note when the category total exceeds the returned rows. Each result shows the matched MAC/IP plus context (device type/status/model/serial/site for devices; SSID/user/AP for clients with a secondary Controller button when the AP is linked to a different WLC; switch name/port/description/oper status for switch ports; protocol/local port/remote port/chassis/description/seen-by device for neighbors). Clicking a result calls `GET /api/devices/{id}` and opens that device's detail panel (`data-action="search-open-device"`, `window.openDeviceById`). Stale responses are ignored via a request sequence counter; empty, loading, no-results and error states are shown inline.
3. **Topology:** Interactive network topology map using **vis-network** (loaded from CDN). Multi-tab support for locations, search/filter, save layout, toggle physics, and fullscreen. Nodes colored by status, edges colored by latency. Add/delete topology locations and add nodes from device list.
4. **Devices (Device Management):** A searchable, paginated table of all monitored endpoints with server-side filters for search text (matches name, IP, AP/radio and Ethernet MAC with any separator style or case, serial number, model, vendor, site, location, rack, remark, sysName and sysLocation), device type (populated dynamically from all known devices via `/api/devices/names`), subnet, and status (search triggers a debounced reload; dropdown changes reset to page 1). Allows bulk deletion, individual device editing, monitoring toggle, LAN subnet discovery, and importing APs from a wireless controller (`Import APs from WLC`).
5. **Alerts (Alert History):** A filterable, paginated audit log of every connection failure and recovery event. Supports time/status/device filtering with grouped-by-device or per-device views.
6. **Reports (Performance Reports):** Per-device performance report view with uptime percentage, latency heatmap, incident timeline, and PDF export/print. No scheduling or settings UI.

### Modals & Panels
- **Login Modal:** Username/password form shown when session expires, uses `POST /api/auth/login` with session cookie.
- **Change Password Modal:** Current/new/confirm password fields with 12-char minimum validation.
- **Add Device Modal:** Input fields for Name, IP, Type (30+ types in 6 categories: Core Network, Servers & Databases, Infrastructure & Storage, Endpoints & Peripherals, Security/IoT/Other), Check Interval, Site, Location, Rack, Vendor, Model, Remarks, and detailed SNMP version settings (v2c/v3 with community strings/auth protocols/encryption keys).
- **Device Details Slide-out Offcanvas:** Triggered by clicking any device. It reveals:
  - Device status badge (Online/Offline/Paused) and **Ping Stats** (24h/7d/30d averages for latency, packet loss, and availability %, fetched from `/api/devices/{id}/stats`). Ping Stats remain visible and readable in lock/read-only mode (including unauthenticated clients); the panel shows `--` for null values and `Err` when the request fails.
  - On-demand **SNMP Details** panel (shown when SNMP version is `v2c` or `v3`): displays the last fetched timestamp, a Refresh button (`POST /api/devices/{id}/snmp/refresh`), and an empty state until data is fetched. Only populated fields are shown: System Name, collapsible Description, Uptime, Serial Number, Model, Contact/Location (when present), device-type metrics (switch CPU/memory/temperature, UPS battery, printer toner/pages, server CPU/storage), and WLC Clients/Access Points only for wireless controller types. Values are unit-formatted and absent/irrelevant fields are hidden. Legacy snapshots whose text fields were stored as `0x...` hex are decoded for display, so multi-line descriptions show readable text instead of a digit dump. Refresh is hidden in read-only mode; a failed refresh keeps the previous snapshot visible.
  - **LLDP Neighbors section** (`#lldpSection`, shown for SNMP v2c/v3 devices): displays the last stored LLDP-MIB snapshot only (opening the panel never queries the device) — a "Never fetched" timestamp and "No LLDP data fetched yet. Click Refresh to query the device." until fetched, then a "Last fetched" timestamp and a list of neighbors (name, local port, remote port, port description, IP, chassis ID and description), or "This device does not expose LLDP-MIB (LLDP agent disabled or not supported)." / "No LLDP neighbors reported by this device." The Refresh button (`#btnRefreshLldp`, hidden in read-only/unauthenticated mode) calls `POST /api/devices/{id}/lldp/refresh` and re-renders from the returned device dict; failures show a toast and keep the previous snapshot visible.
  - **Switch Ports section** (`#switchPortsSection`, shown for SNMP v2c/v3 devices): displays the last stored bridge FDB snapshot only (`dev.switch_ports_data` / `dev.switch_ports_updated_at`) via `renderSwitchPortsDetails(dev)` — opening the panel never queries the switch. Shows "Never fetched" + "No switch port MAC table fetched yet. Click Refresh to query the switch." until fetched; for a snapshot with `supported: false`, explains that the device does not expose a bridge MIB (BRIDGE-MIB / Q-BRIDGE-MIB) or SNMP view access is restricted; otherwise shows the source (`Q-BRIDGE-MIB` / `BRIDGE-MIB`), total MAC count, a `truncated` marker when capped, and a collapsed `<details>` row per port with interface name, description, operational-status badge, MAC count, and on expansion the mono-spaced MAC rows with optional IPv4 (from ARP) plus a note when the per-port limit was reached. The Refresh button (`#btnRefreshSwitchPorts`, hidden in read-only/unauthenticated mode) calls `POST /api/devices/{id}/switch-ports/refresh`, merges the returned device dict into `window.currentOpenDevice`, re-renders, and triggers a background refresh; failures show a toast and keep the previous snapshot visible.
  - **Imported Access Points block** (`#wlcApsSection`, shown for `Wireless Controller (WLC)` devices): loads `GET /api/devices/{id}/aps` from the local DB when the panel opens (never queries the controller) and lists linked APs with name, IP, Ethernet MAC (falling back to the controller lookup MAC), an extra line with AP group and uptime when reported, status and last known client count, plus a count badge. Rows open that AP's detail panel as a drill-down (`data-detail-push="1"`); a **Back to <device>** button (`#detailBackBar` / `data-action="detail-back"`) at the top of the offcanvas body pops the in-panel history stack and restores the WLC panel. History clears on `hidden.bs.offcanvas`. An empty list shows "No access points imported from this controller yet." Stays visible in read-only/unauthenticated mode.
  - **AP Details via WLC block** (`#apClientsSection`, shown only for APs imported from a WLC, i.e. with `wlc_device_id` + `ap_mac`): shows an **Associated Clients** card with the last stored client count (`—` when unavailable, `0` as a real zero), the "Last fetched" time and the linked WLC name + IP, plus the controller lookup (Radio) MAC and the AP Ethernet MAC (or "not fetched"); an **AP Group / AP Uptime** card (`#detailApGroup`, `#detailApUptime`, `—` when unavailable/not reported by the controller platform/firmware); a **Client MAC Addresses** card (`#detailApClients`, rendered by `renderApClientList(dev)`) listing each associated client's MAC with optional IP, username and SSID from the stored `ap_clients_data` snapshot, with clear empty states ("No client list fetched yet. Refresh to query the linked WLC.", "Client list is only reported by Cisco WLCs.", "No associated clients reported for this AP."); and a **CDP Neighbor** card (`#detailApCdp`) rendered from the stored `ap_cdp_data` snapshot — neighbor name, IP, remote port, AP port index, platform and version — with clear empty states ("No CDP data fetched yet. Refresh to query the linked WLC.", "CDP neighbors are only reported by Cisco WLCs.", "No CDP neighbor reported for this AP."). A Refresh button (`POST /api/devices/{id}/clients/refresh`) fetches client list/count, AP group, uptime, Ethernet MAC and CDP neighbors on demand. Opening the panel never queries the controller; only clicking Refresh does. On failure the previous snapshot stays visible and the error is shown in a toast. The block stays visible in read-only/unauthenticated mode, but the Refresh button is hidden.
  - **Configuration section** (device metadata + SNMP settings + Save Configuration / Pause Monitoring actions): shown only when authenticated and not in read-only mode. In lock/read-only or unauthenticated state the whole section is hidden rather than shown as disabled fields, leaving only the header, Ping Stats, read-only SNMP Details, the LLDP Neighbors and Switch Ports sections (for SNMP devices), the Imported Access Points block (for WLCs), and the read-only AP Details via WLC block (for linked APs) visible.
- **Import APs from WLC Modal** (`#importWlcModal`): two-step flow modeled on Discover LAN. On open Step 1 fetches the device list (forcing a refresh of `window.allDevices`) and populates a **Wireless Controller** dropdown with all monitored `Wireless Controller (WLC)` devices, defaulting to the first one, plus an `Other / new WLC (enter IP manually)` option. Selecting a monitored WLC fills the read-only WLC IP and Name and hides the SNMP fields with a note that its saved SNMP settings are reused; choosing manual entry clears the fields, shows the SNMP section (version `v2c`/`v3`, toggling community vs. v3 user/auth/priv fields) and allows entering a new controller or overriding credentials. Fetching calls `POST /api/devices/wlc/aps` with blank credentials for monitored WLCs so the backend reuses the saved settings; credentials may also be left blank for a manually entered monitored IP, and errors (validation, 401/403, 502 SNMP messages with the transport reason and a saved-credentials hint when applicable) are shown inline without leaking credentials. Step 2 lists the controller's associated APs with checkbox, Name (plus an AP group line when reported), IP, AP MAC / Radio MAC (Ethernet MAC, with the radio MAC shown beneath it when different), Model and Clients (`—` when unavailable, `0` shown as zero, plus an uptime line when reported). New APs without a usable IPv4 address are disabled with a `No IP` badge. Already-monitored APs whose preview entry is `linkable` show a `Monitored — will link` badge (selectable, with the existing device name shown below the AP name) and are included in the selection count; existing devices that cannot be linked are disabled with a reason badge (`Not an Access Point`, `Linked to another WLC`, `MAC conflict`, `IP conflict`). "Select all" and the import payload include selectable linkable APs, the selection note distinguishes existing linked vs. new APs, and the import success response message is shown as a toast. A shared optional Site/Location/Rack row applies to the WLC (when created) and all imported APs; the footer shows the selection count and calls `POST /api/devices/wlc/import` for the selected APs (each item carries `mac`, `ethernet_mac`, `ap_group` and `ap_uptime`). Closing the modal resets the flow and clears credential inputs and in-memory payload; stale in-flight responses are ignored. The toolbar button is hidden in read-only/unauthenticated mode via `updateAuthUI()`.

---

## 2. Design System (`static/style.css`)

The UI enforces a dark, modern NOC dashboard theme.

### Key CSS Variables
- `--bg-base`: Deep charcoal-black (`#0a0a0a`) for page background.
- `--bg-card`: Dark slate-grey (`#161616`) for cards and panels.
- `--text-primary`: Near-white (`#f5f5f5`) for readability.
- `--text-secondary`: Muted grey (`#8c8c8c`) for labels.

### Visual Effects
- **Borders:** Thin `#1f1f1f` / `#2a2a2a` borders replace Bootstrap's default light lines.
- **Sidebar:** Solid `#121212` background, no backdrop blur.
- **Modals & Offcanvas:** Solid `#1e1e1e` backgrounds.
- **Inputs:** Dark transparent forms with crisp, thin borders that glow subtle blue/violet on focus.
- **Tooltips:** Hover-activated tooltips showing remarks on device names and topology nodes.

### Status Indicators
- **`ind-online`:** Green dot with green box-shadow — static, no animation.
- **`ind-offline`:** Red dot with red box-shadow — static, no animation.
- **`ind-attention`:** Yellow dot — steady for paused or warning state.
- **`ind-unknown`:** Grey dot — device status not yet determined.

---

## 3. Shared Module (`static/sse.js`)

A standalone SSE connection manager used by both `app.js` and `wall.js`. Features:
- **Exponential-backoff reconnect** on connection loss.
- **Connection-denial handling:** Shows a "too many tabs" overlay when the backend rejects a new SSE client.
- **Factory API:** `createSSEManager({ url, events, onConnected, onDenied, onError })` returns a manager with `.connect()` and `.disconnect()`. Pending reconnect timers are cleared before a new connection attempt.
- **Reconnect recovery:** `app.js` refreshes the current page after a reconnect so status events missed while offline are reflected; `wall.js` replaces its device map and event rail from the server (so deleted devices disappear and edits are picked up) on reconnect. `wall.js` fallback polling starts only if SSE has not connected, runs an immediate refresh when it starts, and stops once connected (restarting during an outage). While SSE is connected, `wall.js` still reconciles the device list every 60s so deletions/additions are not missed.

---

## 4. Application Logic (`static/app.js`)

`app.js` is the heart of the SPA. It handles page routing, SSE streaming, auth state, and CRUD operations.

### Client-Side State
```javascript
window.pageUpdaters = {};          // Module update callback registry
window.isAuthenticated = false;    // Tracks login state
window.isReadonly = false;         // Tracks global readonly mode
window.sse = null;                 // SSE manager instance
```

### Auth & Read-Only System
- On every page switch, `refreshReadonly()` fetches `/api/readonly` to check auth and readonly status.
- `authFetch()` wrapper: adds `Authorization: Bearer <token>` header for mutating requests; blocks POST/PUT/DELETE in readonly mode with an alert.
- `updateAuthUI()` shows/hides UI elements (login button, change password, admin-only actions) based on auth state.
- Login modal and change-password modal are conditionally rendered.

### Module Breakdown

#### 1. Page Router (`window.showPage`)
- Intercepts clicks on the sidebar, adds the `.active` class to selected tabs, and hides all other panels.
- Triggers the appropriate page updater function registered under `window.pageUpdaters`.

#### 2. Real-Time Stream Engine (`initSse`)
- Uses `createSSEManager` from `sse.js` to connect to `/api/stream`.
- Listens for events:
  - **`status_change`:** Fired when a device transitions (e.g., Online ↔ Offline). Triggers visual alert banners, updates status widgets, adds entries to the alert log, and invokes the sound engine.
  - **`discover_complete`:** Fired when a LAN subnet sweep completes. Populates the discovery results table with found active IPs.
  - **`discover_error`:** Fired when a LAN sweep fails or is skipped. Displays the error reason in the discovery modal.

#### 3. Sound Alarm Engine
- Browser security policies forbid playing audio before a user interacts with the page.
- Sound is unlocked on first user interaction (click/tap).
- Once unlocked, if a device status transitions:
  - Transition to `OFFLINE` plays `static/offline.mp3`.
  - Recovery to `ONLINE` plays `static/online.mp3`.
- Audio plays unconditionally — no toggle to disable.

#### 4. Dashboard KPI Updaters
- Fetches `/api/dashboard/stats` for four counts: Online, Offline, Paused, Total.
- Fetches `/api/dashboard/events?limit=50` for the recent events feed.
- Fetches `/api/devices/paginated?status=OFFLINE` for the offline device list.
- No Chart.js or latency chart rendering on the dashboard.

#### 5. Device Management CRUD
- Handles forms for creating, editing, and deleting devices via `authFetch` POST/PUT/DELETE requests.
- Implements checkboxes for bulk actions (e.g., deleting multiple devices at once).
- Handles conditional SNMP configurations: shows or hides SNMP community strings/v3 security variables depending on whether SNMP version `v2c` or `v3` is selected.
- Renders the details Offcanvas panel, including the on-demand SNMP Details panel: Refresh fetches a fresh snapshot, updates `window.currentOpenDevice`, displays the last-fetched time, hides empty or irrelevant fields, and shows an empty state until SNMP data exists.
- LAN discovery: fetches `/api/devices/subnets` for available subnets, then POSTs to `/api/devices/discover` to start a sweep. Results populate a table with checkboxes for bulk import.
- WLC AP import: the **Import APs from WLC** modal previews controller APs via `POST /api/devices/wlc/aps`, disables already-monitored/no-IP rows, and imports selected APs via `POST /api/devices/wlc/import` (then triggers a refresh). A WLC's detail panel lists its imported APs via `GET /api/devices/{id}/aps` with click-through to each AP's detail; an AP's AP Details via WLC block shows the linked controller name + IP, radio/Ethernet MAC, AP group, uptime, associated client list and cached CDP neighbor, and refreshes its client list/count, AP group, uptime, Ethernet MAC and CDP snapshot on demand via `POST /api/devices/{id}/clients/refresh`, updating `window.currentOpenDevice`. LLDP neighbors render from `dev.lldp_data` / `dev.lldp_updated_at` and refresh on demand via `POST /api/devices/{id}/lldp/refresh` (`#btnRefreshLldp`, handler updates `window.currentOpenDevice` and calls `renderLldpDetails`). Switch port MACs render from `dev.switch_ports_data` / `dev.switch_ports_updated_at` and refresh on demand via `POST /api/devices/{id}/switch-ports/refresh` (`#btnRefreshSwitchPorts`, handler merges `body.device`, calls `renderSwitchPortsDetails` and triggers a background refresh). The import button, client Refresh button, LLDP Refresh button and Switch Ports Refresh button are hidden in read-only/unauthenticated mode (in both `updateAuthUI()` and `openDeviceDetails()`).
- Search inputs:
  - **Search page:** plain live input (`#globalSearchInput`, `runGlobalSearch()`), debounced 300 ms and also triggered on Enter. Queries `GET /api/search` and renders devices, AP clients, switch port MACs and LLDP/CDP neighbors; clicking a result opens that device's detail panel via `window.openDeviceById`. Clear Search clears the input and restores the hint text.
  - **Devices:** plain live table filter with no dropdown list. Typing debounces a `GET /api/devices/paginated?search=...` request (resetting to page 1); clicking a row opens details; Clear Search empties the box and reloads the full table. The box also matches MAC (any separator/case), serial number, model, vendor, site, location, rack, remark and SNMP sysName/sysLocation.
  - **Topology site, Alerts, Reports:** dropdown comboboxes. Opening a dropdown temporarily clears the displayed text to show the full option list without dispatching an `input` event, so active table/page filters are not reset. Dismissing the dropdown without choosing restores the previous display text; selecting an option or using the Clear Search button commits the change and cancels any pending restore. Typing in Topology filters the location options; Alerts and Reports inputs are device selectors whose clearing resets the view to All Devices (Reports requires selecting a device).

#### 6. Topology Visualization
- Uses **vis-network** library (loaded from CDN).
- Renders devices as circular nodes, colored by their current status.
- Renders connection lines between nodes representing physical/logical links. Line color shows latency strength (green for low latency, red for high latency).
- Multi-tab support for organizing topology into locations with search and dropdown.
- Action buttons: Save Layout, Fit Screen, Toggle Physics, Fullscreen.
- Node manipulation (add/edit/delete) enabled only when not in readonly mode.
- Tooltips displaying device remarks on hover.

---

## 5. Wall Display (`static/wall.html` / `static/wall.js` / `static/wall.css`)

A separate full-screen NOC wall display page (accessible at `/wall`), intentionally not part of the SPA. The sidebar TV icon opens it in the **same tab** via normal full-page navigation (`/wall` is excluded from SPA click interception); Ctrl/middle-click or opening `/wall` directly still allows a separate window for TV use. Navigating away closes the previous page's SSE connection, so only one `/api/stream` connection is held per open page/tab. Features:
- **Hero counter:** Large number showing currently offline devices.
- **Outage list:** Scrollable list of offline devices sorted by most recent downtime.
- **Event rail:** Real-time scrolling event feed (capped at 50 items, 24h window).
- **Auto-scroll:** Outage list auto-scrolls with pause-on-hover. The scroll loop backs off to a 500ms timer when a container does not overflow (or the tab is hidden/paused), so an idle TV display is not redrawn at 60fps.
- **Periodic refresh:** Fetches the device list (`GET /api/devices`) and events rail (`GET /api/dashboard/events?limit=50`) on page load. Starts fallback polling after 5 seconds (every 30s) that **stops once SSE connects**; starting the fallback triggers an immediate refresh. On SSE reconnect the page replaces its device map (removing deleted devices, picking up edits and missed status transitions) and reloads the event rail. While SSE is connected, the device list is still reconciled every 60s because device add/edit/delete does not emit `status_change`.
- **SSE integration:** Uses `createSSEManager` from `sse.js` for real-time status changes and reconnects with exponential backoff. Bursts of `status_change` events are coalesced (150ms) into one render, and `INITIALIZED` transitions map to `ONLINE`. `status_change` payloads carry `device_type` and `remark` in addition to `device_id`, `device_name`, `ip_address`, `status`, `message` and `timestamp`; server event items include `device_id` so the rail stays linked to devices.
- **Status bar:** Online/Offline/Paused/Total counts, computed locally from the device map (no `/api/dashboard/stats` request per event).
- **Audio alerts:** Plays offline/online sounds on status transitions.
