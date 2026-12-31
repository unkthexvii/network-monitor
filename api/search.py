"""Global search across devices, AP clients, switch port MAC tables and neighbors.

One query string is matched against:
  * devices           (name, IP, MACs, serial, model, vendor, remark, ...)
  * AP clients        (clients stored per AP by the WLC client refresh)
  * switch port MACs  (bridge FDB snapshots stored per switch)
  * LLDP/CDP neighbors (neighbor snapshots stored per device)

All matching is read-only and done against snapshots already in the database;
no SNMP traffic is sent by a search.
"""
from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.devices import build_device_search_clause, compact_mac_query, _escape_like
from core.snmp_engine import normalize_mac_address
from database.models import Device, DeviceStatus
from database.session import get_db

router = APIRouter()

_JSON_COLUMNS = ("ap_clients_data", "lldp_data", "ap_cdp_data", "switch_ports_data")


def _safe_json_loads(value):
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _json_prefilter_clause(column, query: str):
    """SQL prefilter for a JSON snapshot column: plain substring or MAC-fragment.

    The Python pass below does the authoritative per-field matching; this only
    narrows which rows need to be parsed. For MAC-like queries the JSON text
    is compacted the same way stored MACs are (separators stripped) so
    'aabb.ccdd.eeff' finds a stored 'AA:BB:CC:DD:EE:FF'.
    """
    pattern = f"%{_escape_like(query.lower())}%"
    text_match = func.lower(func.coalesce(column, "")).like(pattern, escape="\\")
    fragment = compact_mac_query(query)
    if not fragment:
        return text_match
    mac_expr = func.lower(func.coalesce(column, ""))
    for sep in (":", "-", ".", " "):
        mac_expr = func.replace(mac_expr, sep, "")
    return text_match | mac_expr.like(f"%{fragment}%", escape="\\")


def _matches(value, query_lower: str, mac_fragment: Optional[str]) -> bool:
    """Case-insensitive field match, separator-insensitive for MAC values."""
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    if query_lower in text.lower():
        return True
    if mac_fragment:
        normalized = normalize_mac_address(text)
        if normalized and mac_fragment in normalized.replace(":", "").lower():
            return True
    return False


def _matches_any(item: dict, keys, query_lower: str, mac_fragment: Optional[str]) -> bool:
    return any(_matches(item.get(key), query_lower, mac_fragment) for key in keys)


def _device_ref(device_id, device_name, device_ip) -> dict:
    return {"device_id": device_id, "device_name": device_name, "device_ip": device_ip}


def _search_clients(device, blob, query_lower, mac_fragment):
    data = _safe_json_loads(blob)
    if not isinstance(data, dict) or not data.get("supported"):
        return []
    clients = data.get("clients")
    if not isinstance(clients, list):
        return []
    results = []
    for client in clients:
        if not isinstance(client, dict):
            continue
        if not _matches_any(client, ("mac", "ip_address", "username", "ssid"), query_lower, mac_fragment):
            continue
        item = {
            "mac": client.get("mac"),
            "ip_address": client.get("ip_address"),
            "username": client.get("username"),
            "ssid": client.get("ssid"),
            "wlc_device_id": device.wlc_device_id,
        }
        item.update(_device_ref(device.id, device.name, device.ip_address))
        results.append(item)
    return results


def _search_switch_ports(device, blob, query_lower, mac_fragment):
    data = _safe_json_loads(blob)
    if not isinstance(data, dict) or not data.get("supported"):
        return []
    ports = data.get("ports")
    if not isinstance(ports, list):
        return []
    results = []
    for port in ports:
        if not isinstance(port, dict):
            continue
        port_matches = _matches_any(port, ("name", "description"), query_lower, mac_fragment)
        macs = port.get("macs")
        if not isinstance(macs, list):
            continue
        for entry in macs:
            if not isinstance(entry, dict):
                continue
            if not (port_matches or _matches_any(entry, ("mac", "ip_address"), query_lower, mac_fragment)):
                continue
            item = {
                "mac": entry.get("mac"),
                "ip_address": entry.get("ip_address"),
                "port": port.get("name"),
                "port_description": port.get("description"),
                "oper_status": port.get("oper_status"),
            }
            item.update(_device_ref(device.id, device.name, device.ip_address))
            results.append(item)
    return results


def _search_lldp(device, blob, query_lower, mac_fragment):
    data = _safe_json_loads(blob)
    if not isinstance(data, dict) or not data.get("supported"):
        return []
    neighbors = data.get("neighbors")
    if not isinstance(neighbors, list):
        return []
    results = []
    for neighbor in neighbors:
        if not isinstance(neighbor, dict):
            continue
        keys = (
            "name", "ip_address", "local_port", "port", "port_description",
            "chassis_id", "description",
        )
        if not _matches_any(neighbor, keys, query_lower, mac_fragment):
            continue
        item = {
            "protocol": "LLDP",
            "name": neighbor.get("name"),
            "ip_address": neighbor.get("ip_address"),
            "local_port": neighbor.get("local_port"),
            "port": neighbor.get("port"),
            "port_description": neighbor.get("port_description"),
            "chassis_id": neighbor.get("chassis_id"),
            "description": neighbor.get("description"),
        }
        item.update(_device_ref(device.id, device.name, device.ip_address))
        results.append(item)
    return results


def _search_cdp(device, blob, query_lower, mac_fragment):
    data = _safe_json_loads(blob)
    if not isinstance(data, dict) or not data.get("supported"):
        return []
    neighbors = data.get("neighbors")
    if not isinstance(neighbors, list):
        return []
    results = []
    for neighbor in neighbors:
        if not isinstance(neighbor, dict):
            continue
        keys = ("name", "ip_address", "port", "platform", "version")
        if not _matches_any(neighbor, keys, query_lower, mac_fragment):
            continue
        local_if = neighbor.get("local_interface")
        item = {
            "protocol": "CDP",
            "name": neighbor.get("name"),
            "ip_address": neighbor.get("ip_address"),
            "local_port": f"Interface {local_if}" if local_if is not None else None,
            "port": neighbor.get("port"),
            "port_description": None,
            "chassis_id": None,
            "description": neighbor.get("platform"),
        }
        item.update(_device_ref(device.id, device.name, device.ip_address))
        results.append(item)
    return results


@router.get("/api/search")
async def global_search(
    q: str = Query("", max_length=128, description="Search text (name, IP, MAC, serial, ...)"),
    limit: int = Query(50, ge=1, le=200, description="Maximum results per category"),
    session: AsyncSession = Depends(get_db),
):
    """Search devices, AP clients, switch port MAC tables and neighbors at once."""
    cleaned = (q or "").strip()
    totals = {"devices": 0, "clients": 0, "switch_ports": 0, "neighbors": 0}
    if not cleaned:
        return {
            "query": cleaned, "limit": limit, "devices": [], "clients": [],
            "switch_ports": [], "neighbors": [], "totals": totals,
        }

    query_lower = cleaned.lower()
    mac_fragment = compact_mac_query(cleaned)

    # ── Devices: same matching rules as the device list search ──────────
    device_clause = build_device_search_clause(cleaned)
    device_results = []
    if device_clause is not None:
        count_stmt = select(func.count()).select_from(Device).outerjoin(
            DeviceStatus, Device.id == DeviceStatus.device_id
        ).where(device_clause)
        totals["devices"] = int((await session.execute(count_stmt)).scalar() or 0)
        rows = await session.execute(
            select(Device, DeviceStatus)
            .outerjoin(DeviceStatus, Device.id == DeviceStatus.device_id)
            .where(device_clause)
            .order_by(func.lower(Device.name), Device.id)
            .limit(limit)
        )
        for device, status_rec in rows:
            device_results.append({
                "id": device.id,
                "name": device.name,
                "ip_address": device.ip_address,
                "device_type": device.device_type,
                "enabled": device.enabled,
                "status": status_rec.status if status_rec else "UNKNOWN",
                "vendor": device.vendor,
                "model": device.model,
                "site": device.site,
                "location": device.location,
                "sys_name": status_rec.sys_name if status_rec else None,
                "serial_number": status_rec.serial_number if status_rec else None,
                "ap_mac": device.ap_mac,
                "ap_ethernet_mac": device.ap_ethernet_mac,
                "wlc_device_id": device.wlc_device_id,
            })

    # ── Snapshot categories: prefilter in SQL, match precisely in Python ─
    json_clauses = [_json_prefilter_clause(getattr(DeviceStatus, name), cleaned) for name in _JSON_COLUMNS]
    candidates = await session.execute(
        select(Device, *[getattr(DeviceStatus, name) for name in _JSON_COLUMNS])
        .join(DeviceStatus, Device.id == DeviceStatus.device_id)
        .where(or_(*json_clauses))
        .order_by(func.lower(Device.name), Device.id)
    )
    clients, switch_ports, neighbors = [], [], []
    for row in candidates:
        device = row[0]
        clients_blob, lldp_blob, cdp_blob, switch_blob = row[1], row[2], row[3], row[4]
        if clients_blob:
            clients.extend(_search_clients(device, clients_blob, query_lower, mac_fragment))
        if lldp_blob:
            neighbors.extend(_search_lldp(device, lldp_blob, query_lower, mac_fragment))
        if cdp_blob:
            neighbors.extend(_search_cdp(device, cdp_blob, query_lower, mac_fragment))
        if switch_blob:
            switch_ports.extend(_search_switch_ports(device, switch_blob, query_lower, mac_fragment))

    totals["clients"] = len(clients)
    totals["switch_ports"] = len(switch_ports)
    totals["neighbors"] = len(neighbors)

    return {
        "query": cleaned,
        "limit": limit,
        "devices": device_results,
        "clients": clients[:limit],
        "switch_ports": switch_ports[:limit],
        "neighbors": neighbors[:limit],
        "totals": totals,
    }
