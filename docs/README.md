# Network Monitoring System Documentation

Welcome to the documentation for the Network Monitoring System. This system monitors local network endpoints using asynchronous ICMP pinging and SNMP telemetry, storing performance metrics and alerting on status changes.

---

## Documentation Index

- **[Quick Start / Setup Guide](../README.md)** — Getting started, configuration, and building
- [1. Architecture Overview](overview.md)
  - Broad system architecture and directory layouts.
  - Inter-process communication logic (REST and SSE streams).
  - Main application lifespan events and Windows startup checks.
  - **Mermaid architecture diagrams** showing component relationships.

- [2. Frontend UI Documentation](frontend.md)
  - HTML structure and dark NOC style system.
  - SPA controller logic (`app.js`), page routing, and SSE listener.
  - Dashboard analytics, interactive topology map, and sound alarm systems.
  - Details panel showing the on-demand SNMP snapshot with manual Refresh (last fetched time, WLC client/AP counts, serial number, formatted device metrics), an on-demand LLDP Neighbors section (LLDP-MIB snapshot with manual Refresh for any SNMP v2c/v3 device), a read-only-safe Imported Access Points list on WLC devices (click-through to each AP, with AP group/uptime when reported), and a read-only-safe AP Details via WLC block for APs imported from/linked to a WLC (associated client count and client list with MAC/IP/username/SSID, AP group, uptime, radio and Ethernet MAC, linked controller name/IP, cached CDP neighbor, on-demand refresh), an on-demand Switch Ports MAC table section (Q-BRIDGE/BRIDGE FDB with ARP IP enrichment, per-port collapsible MAC lists, manual Refresh, previous snapshot kept on failure), and the global Search page (devices, AP clients, switch port MACs, LLDP/CDP neighbors; click any result to open its device).
  - "Import APs from WLC" modal (preview associated APs with client count, AP group, uptime and MAC addresses; select and import new APs or link existing Access Point devices, with ineligible existing devices disabled and labelled with the skip reason).

- [3. Backend Core Documentation](backend.md)
  - Initialization flows, elevation guards, and port conflicts checks.
  - Database schema models and performance-tuned SQLite WAL configs.
  - ICMP background worker threads and an on-demand SNMP query engine.
  - Anti-flapping alert state debouncer.
  - API routers and ReportLab PDF compilation module.
