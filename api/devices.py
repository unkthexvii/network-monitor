from __future__ import annotations
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel, Field, field_validator
from typing import List, Optional
import asyncio
import logging
import ipaddress
import json
import re
import time

from database.session import get_db
from database.models import Device, DeviceStatus, MinuteStat
from database.repository import get_all_devices, get_device, create_device, update_device, delete_device
from sqlalchemy import select, func
from datetime import datetime, timedelta, timezone
from fastapi.responses import StreamingResponse
import io
import csv
from core.pagination import paginate
from core.utils import get_default_check_interval
from core.device_cache import device_cache
from api.stream import sse_publisher

logger = logging.getLogger(__name__)


def _safe_json_loads(value):
    """Safely parse JSON string, returning None on failure."""
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


router = APIRouter()


def _device_to_dict(device: Device, status_rec: Optional[DeviceStatus]) -> dict:
    """Build the standard JSON dict for a device + its live status.
    Used by both read_devices() and read_devices_paginated()."""
    return {
        "id": device.id,
        "name": device.name,
        "ip_address": device.ip_address,
        "device_type": device.device_type,
        "site": device.site,
        "location": device.location,
        "rack": device.rack,
        "vendor": device.vendor,
        "model": device.model,
        "check_interval": device.check_interval,
        "enabled": device.enabled,
        "remark": device.remark,
        "snmp_version": device.snmp_version,
        "snmp_community": "***" if device.snmp_community else None,
        "sys_name": status_rec.sys_name if status_rec else None,
        "sys_contact": status_rec.sys_contact if status_rec else None,
        "sys_location": status_rec.sys_location if status_rec else None,
        "sys_descr": status_rec.sys_descr if status_rec else None,
        "sys_uptime": status_rec.sys_uptime if status_rec else None,
        "client_count": status_rec.client_count if status_rec else None,
        "ap_count": status_rec.ap_count if status_rec else None,
        "serial_number": status_rec.serial_number if status_rec else None,
        "snmp_custom_data": _safe_json_loads(status_rec.snmp_custom_data) if status_rec else None,
        "snmp_updated_at": status_rec.snmp_updated_at.replace(tzinfo=timezone.utc).isoformat() if status_rec and status_rec.snmp_updated_at else None,
        "wlc_device_id": device.wlc_device_id,
        "ap_mac": device.ap_mac,
        "ap_ethernet_mac": device.ap_ethernet_mac,
        "ap_group": device.ap_group,
        "ap_uptime": status_rec.ap_uptime if status_rec else None,
        "client_count_updated_at": status_rec.client_count_updated_at.replace(tzinfo=timezone.utc).isoformat() if status_rec and status_rec.client_count_updated_at else None,
        "ap_cdp_data": _safe_json_loads(status_rec.ap_cdp_data) if status_rec else None,
        "ap_clients_data": _safe_json_loads(status_rec.ap_clients_data) if status_rec else None,
        "lldp_data": _safe_json_loads(status_rec.lldp_data) if status_rec else None,
        "lldp_updated_at": status_rec.lldp_updated_at.replace(tzinfo=timezone.utc).isoformat() if status_rec and status_rec.lldp_updated_at else None,
        "switch_ports_data": _safe_json_loads(status_rec.switch_ports_data) if status_rec else None,
        "switch_ports_updated_at": status_rec.switch_ports_updated_at.replace(tzinfo=timezone.utc).isoformat() if status_rec and status_rec.switch_ports_updated_at else None,
        "status": status_rec.status if status_rec else "UNKNOWN",
        "latency_ms": status_rec.latency_ms if status_rec else 0,
        "packet_loss": status_rec.packet_loss if status_rec else 0,
        "last_seen": status_rec.last_seen.replace(tzinfo=timezone.utc).isoformat() if status_rec and status_rec.last_seen else None,
        "offline_since": status_rec.offline_since.replace(tzinfo=timezone.utc).isoformat() if status_rec and status_rec.offline_since else None
    }


def _escape_like(text: str) -> str:
    """Escape LIKE wildcards so a search for '%' or '_' matches literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def compact_mac_query(text: Optional[str]) -> Optional[str]:
    """Lowercase hex fragment of a MAC-like search term, or None.

    Accepts colon/dash/dot/space separated or bare hex (e.g. 'aa:bb', 'AABB',
    'aabb.ccdd.eeff'). Returns None for terms shorter than 4 hex digits or
    containing non-MAC characters, so ordinary names/IPs are not treated as
    MAC fragments.
    """
    raw = (text or "").strip().lower()
    if not raw:
        return None
    if any(ch not in "0123456789abcdef:-. " for ch in raw):
        return None
    compact = re.sub(r"[^0-9a-f]", "", raw)
    if len(compact) < 4:
        return None
    if not any(ch in "abcdef" for ch in raw):
        # All-digit terms: an IPv4 address has three dots and must not make
        # '10.0.0.1' match MACs containing '10001'. Short digit runs (port
        # numbers, rack codes) are not MAC fragments either.
        if raw.count(".") == 3:
            return None
        if len(compact) < 6:
            return None
    return compact


def _normalized_mac_sql(column):
    """SQL expression normalizing a stored MAC to lowercase bare hex."""
    expr = func.coalesce(column, "")
    for sep in (":", "-", ".", " "):
        expr = func.replace(expr, sep, "")
    return func.lower(expr)


def build_device_search_clause(search: Optional[str]):
    """WHERE clause matching devices by name, IP, MAC, serial, model and more.

    Matches case-insensitively across device fields (name, IP, AP radio and
    Ethernet MACs, site/location/rack, vendor, model, remark) and status
    fields (sys_name, serial number, sys_location). MAC searches are also
    separator-insensitive, so 'aabb.ccdd.eeff', 'AA-BB-CC-DD-EE-FF' and
    'aabbccddeeff' all find a stored 'AA:BB:CC:DD:EE:FF'.
    """
    cleaned = (search or "").strip()
    if not cleaned:
        return None
    pattern = f"%{_escape_like(cleaned.lower())}%"
    text_columns = (
        Device.name, Device.ip_address, Device.site, Device.location,
        Device.rack, Device.vendor, Device.model, Device.remark,
        Device.ap_mac, Device.ap_ethernet_mac,
        DeviceStatus.sys_name, DeviceStatus.serial_number,
        DeviceStatus.sys_location,
    )
    clauses = [
        func.lower(func.coalesce(column, "")).like(pattern, escape="\\")
        for column in text_columns
    ]
    mac_fragment = compact_mac_query(cleaned)
    if mac_fragment:
        mac_pattern = f"%{mac_fragment}%"
        for column in (Device.ap_mac, Device.ap_ethernet_mac):
            clauses.append(
                _normalized_mac_sql(column).like(mac_pattern, escape="\\")
            )
    return _or_all(clauses)


def _or_all(clauses):
    """OR a non-empty list of SQLAlchemy boolean expressions."""
    combined = clauses[0]
    for clause in clauses[1:]:
        combined = combined | clause
    return combined


class DeviceCreate(BaseModel):
    name: str = ""
    ip_address: str
    device_type: str = "Unknown"
    site: Optional[str] = None
    location: Optional[str] = None
    rack: Optional[str] = None
    vendor: Optional[str] = None
    model: Optional[str] = None
    check_interval: Optional[int] = None
    remark: Optional[str] = None
    snmp_version: Optional[str] = "None"
    snmp_community: Optional[str] = None
    snmp_v3_user: Optional[str] = None
    snmp_v3_auth: Optional[str] = None
    snmp_v3_priv: Optional[str] = None

    @field_validator("ip_address")
    @classmethod
    def validate_ip(cls, v: str) -> str:
        try:
            ipaddress.ip_address(v)
        except ValueError:
            raise ValueError(f"Invalid IP address: {v}")
        return v

    @field_validator("check_interval")
    @classmethod
    def validate_interval(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 10:
            raise ValueError("check_interval must be at least 10 seconds")
        return v

class DeviceUpdate(BaseModel):
    name: Optional[str] = None
    ip_address: Optional[str] = None
    device_type: Optional[str] = None
    site: Optional[str] = None
    location: Optional[str] = None
    rack: Optional[str] = None
    vendor: Optional[str] = None
    model: Optional[str] = None
    check_interval: Optional[int] = None
    enabled: Optional[bool] = None
    remark: Optional[str] = None
    snmp_version: Optional[str] = None
    snmp_community: Optional[str] = None
    snmp_v3_user: Optional[str] = None
    snmp_v3_auth: Optional[str] = None
    snmp_v3_priv: Optional[str] = None

    @field_validator("ip_address")
    @classmethod
    def validate_ip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        try:
            ipaddress.ip_address(v)
        except ValueError:
            raise ValueError(f"Invalid IP address: {v}")
        return v

    @field_validator("check_interval")
    @classmethod
    def validate_interval(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 10:
            raise ValueError("check_interval must be at least 10 seconds")
        return v

@router.get("/api/devices")
async def read_devices(session: AsyncSession = Depends(get_db)):
    """
    Returns all devices combined with their latest status.
    Uses a single JOIN query instead of N+1 queries.
    """
    # Single JOIN query — O(1) instead of O(N) database round-trips
    stmt = select(Device, DeviceStatus).outerjoin(
        DeviceStatus, Device.id == DeviceStatus.device_id
    )
    result = await session.execute(stmt)
    
    devices_list = []
    for device, status_rec in result:
        devices_list.append(_device_to_dict(device, status_rec))
    return devices_list


@router.get("/api/devices/names")
async def read_device_names(session: AsyncSession = Depends(get_db)):
    """Lightweight endpoint returning only id, name, ip_address, device_type.
    ~90% smaller payload than /api/devices — used by search comboboxes."""
    result = await session.execute(
        select(Device.id, Device.name, Device.ip_address, Device.device_type)
    )
    return [
        {"id": r[0], "name": r[1], "ip_address": r[2], "device_type": r[3]}
        for r in result
    ]

@router.get("/api/devices/export/csv")
async def export_devices_csv(session: AsyncSession = Depends(get_db)):
    stmt = select(Device).order_by(Device.id)
    result = await session.execute(stmt)
    devices = result.scalars().all()
    
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["id", "name", "type", "ipaddr", "check interval", "enabled"])
    
    for device in devices:
        writer.writerow([
            device.id,
            device.name,
            device.device_type,
            device.ip_address,
            device.check_interval,
            1 if device.enabled else 0
        ])
    
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=devices_export.csv"}
    )

@router.get("/api/devices/paginated")
async def read_devices_paginated(
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    limit: int = Query(10, ge=1, le=100, description="Items per page (max 100)"),
    status: Optional[str] = None,
    search: Optional[str] = None,
    subnet: Optional[str] = None,
    device_type: Optional[str] = None,
    session: AsyncSession = Depends(get_db)
):
    """
    Returns devices using server-side pagination, with optional status/search/subnet/device_type filters.
    """
    stmt = select(Device, DeviceStatus).outerjoin(
        DeviceStatus, Device.id == DeviceStatus.device_id
    )
    
    if status and status != 'all':
        if status.upper() == "PAUSED":
            stmt = stmt.where(Device.enabled == 0)
        else:
            stmt = stmt.where(Device.enabled != 0)
            if status.upper() == "UNKNOWN":
                stmt = stmt.where((DeviceStatus.status == None) | (DeviceStatus.status == "UNKNOWN"))
            else:
                stmt = stmt.where(DeviceStatus.status == status.upper())
                
    search_clause = build_device_search_clause(search)
    if search_clause is not None:
        stmt = stmt.where(search_clause)

    if device_type and device_type != 'all':
        stmt = stmt.where(Device.device_type == device_type)

    if subnet and subnet != 'all':
        try:
            network = ipaddress.ip_network(subnet, strict=False)
            prefixlen = network.prefixlen
            if prefixlen >= 24:
                # /24 or smaller: match on first 3 octets
                prefix = str(network.network_address).rsplit('.', 1)[0]
                stmt = stmt.where(Device.ip_address.like(f"{prefix}.%"))
            elif prefixlen >= 16:
                # /16 to /23: match on first 2 octets
                prefix = str(network.network_address).rsplit('.', 2)[0]
                stmt = stmt.where(Device.ip_address.like(f"{prefix}.%"))
            elif prefixlen >= 8:
                # /8 to /15: match on first octet
                prefix = str(network.network_address).rsplit('.', 3)[0]
                stmt = stmt.where(Device.ip_address.like(f"{prefix}.%"))
            else:
                # /0 to /7: no effective filtering
                pass
        except ValueError:
            logger.warning(f"Invalid subnet filter value: {subnet}")
        
    if status and status.upper() == "OFFLINE":
        stmt = stmt.order_by(DeviceStatus.offline_since.desc().nullslast())
    else:
        stmt = stmt.order_by(Device.id)

    def transformer(result):
        devices_list = []
        for device, status_rec in result:
            devices_list.append(_device_to_dict(device, status_rec))
        return devices_list

    return await paginate(session, stmt, page, limit, transformer)
@router.post("/api/devices")
async def add_device(device: DeviceCreate, session: AsyncSession = Depends(get_db)):
    device_data = device.model_dump()
    if not device_data.get("name") or not device_data["name"].strip():
        device_data["name"] = device_data["ip_address"]
    if device_data.get("check_interval") is None:
        device_data["check_interval"] = get_default_check_interval(device_data.get("device_type", ""))
    new_device = await create_device(session, device_data)

    await device_cache.refresh_from_db()

    return {"id": new_device.id, "message": "Device created successfully"}

@router.post("/api/devices/bulk")
async def add_devices_bulk(devices: List[DeviceCreate], session: AsyncSession = Depends(get_db)):
    # Limit bulk import to prevent DoS
    MAX_BULK_IMPORT = 500
    if len(devices) > MAX_BULK_IMPORT:
        raise HTTPException(
            status_code=400,
            detail=f"Bulk import limit exceeded. Maximum {MAX_BULK_IMPORT} devices per request."
        )
    added_ids = []
    skipped = 0
    errors = 0

    # Pre-fetch existing IPs to skip duplicates
    result = await session.execute(select(Device.ip_address))
    existing_ips = {row[0] for row in result.fetchall()}

    for device in devices:
        try:
            device_data = device.model_dump()
            ip = device_data.get("ip_address")
            if ip in existing_ips:
                skipped += 1
                continue
            if not device_data.get("name") or not device_data["name"].strip():
                device_data["name"] = ip
            if device_data.get("check_interval") is None:
                device_data["check_interval"] = get_default_check_interval(device_data.get("device_type", ""))
            dev = Device(**device_data)
            session.add(dev)
            await session.flush()
            existing_ips.add(ip)
            status = DeviceStatus(device_id=dev.id, status="UNKNOWN", fail_count=0)
            session.add(status)
            added_ids.append(dev.id)
        except Exception as e:
            logger.warning(f"Bulk import failed for device {device_data.get('ip_address')}: {e}")
            errors += 1
            continue
    
    await session.commit()
    
    await device_cache.refresh_from_db()
    
    return {"added_count": len(added_ids), "skipped": skipped, "errors": errors, "message": f"{len(added_ids)} device(s) created"}

@router.put("/api/devices/{device_id}")
async def edit_device(device_id: int, device: DeviceUpdate, session: AsyncSession = Depends(get_db)):
    old_device = await get_device(session, device_id)
    if not old_device:
        raise HTTPException(status_code=404, detail="Device not found")
        
    old_enabled = old_device.enabled

    updated = await update_device(session, device_id, device.model_dump(exclude_unset=True))
    if not updated:
        raise HTTPException(status_code=404, detail="Device not found")
        
    if old_enabled != updated.enabled:
        from database.models import Alert
        from core.alert_engine import build_alert_message, notify_state_change

        new_status = "PAUSED" if updated.enabled == 0 else "RESUMED"
        old_status = "RESUMED" if updated.enabled == 0 else "PAUSED"
        msg, alert_type = build_alert_message(old_status, new_status, updated)

        alert = Alert(device_id=device_id, alert_type=alert_type, message=msg)
        session.add(alert)
        await session.commit()

        await notify_state_change(old_status, new_status, updated)

    await device_cache.refresh_from_db()
    
    return {"message": "Device updated successfully"}

@router.delete("/api/devices/{device_id}")
async def remove_device(device_id: int, session: AsyncSession = Depends(get_db)):
    await delete_device(session, device_id)
    
    await device_cache.refresh_from_db()
    
    return {"message": "Device deleted successfully"}

@router.get("/api/devices/{device_id}/stats")
async def get_device_stats(device_id: int, timeframe: str = "24h", session: AsyncSession = Depends(get_db)):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if timeframe == "24h":
        start_time = now - timedelta(hours=24)
    elif timeframe == "7d":
        start_time = now - timedelta(days=7)
    elif timeframe == "30d":
        start_time = now - timedelta(days=30)
    else:
        start_time = datetime.min
        
    stmt = select(
        func.avg(MinuteStat.avg_latency).label("avg_latency"),
        func.avg(MinuteStat.packet_loss).label("avg_loss"),
        func.avg(MinuteStat.uptime_percent).label("avg_uptime")
    ).where(MinuteStat.device_id == device_id, MinuteStat.minute >= start_time)
    
    result = await session.execute(stmt)
    row = result.first()
    
    if not row or row.avg_latency is None:
        return {"latency_ms": 0, "packet_loss": 0, "uptime_percent": 0}
        
    return {
        "latency_ms": round(row.avg_latency, 1) if row.avg_latency is not None else 0,
        "packet_loss": round(row.avg_loss, 1) if row.avg_loss is not None else 0,
        "uptime_percent": round(row.avg_uptime, 1) if row.avg_uptime is not None else 100.0
    }

@router.get("/api/devices/subnets")
async def get_detected_subnets():
    """Auto-detect local IPv4 subnets using fast python socket (assuming /24 default)."""
    import socket
    subnets = set()
    try:
        hostname = socket.gethostname()
        ips = socket.gethostbyname_ex(hostname)[2]
        for ip in ips:
            if ip.startswith("169.254.") or ip.startswith("127."):
                continue
            
            # Assume a /24 subnet for rapid detection
            parts = ip.split('.')
            if len(parts) == 4:
                network = f"{parts[0]}.{parts[1]}.{parts[2]}.0/24"
                subnets.add(network)
    except Exception as e:
        logger.warning(f"Error detecting subnets: {e}")
        # Fallback
        subnets.add("192.168.1.0/24")
        subnets.add("10.0.0.0/24")
    
    return {"subnets": list(subnets)}

class DiscoverRequest(BaseModel):
    subnet: str

    @field_validator("subnet")
    @classmethod
    def validate_subnet(cls, v: str) -> str:
        try:
            network = ipaddress.ip_network(v, strict=False)
            if network.prefixlen < 16:
                raise ValueError(f"Subnet {v} is too large (minimum /16)")
        except ValueError as e:
            if "too large" in str(e):
                raise
            raise ValueError(f"Invalid CIDR subnet: {v}")
        return v

async def lan_sweep_worker(subnet: str):
    """
    Background worker to sweep a LAN subnet.
    """
    from core.icmp_engine import ping_devices
    import ipaddress
    
    try:
        network = ipaddress.ip_network(subnet, strict=False)
        # Limit to /24 or smaller to prevent massive sweeps
        if network.prefixlen < 24:
            logger.warning(f"Subnet {subnet} is larger than /24, skipping discovery")
            # Notify frontend that discovery was skipped
            await sse_publisher("discover_error", {"subnet": subnet, "reason": f"Subnet {subnet} is larger than /24, skipping discovery"})
            return
            
        ips = [str(ip) for ip in network.hosts()]
        from core.config import PING_COUNT
        results = await ping_devices(ips, count=PING_COUNT, timeout=1.5)
        
        active_ips = [r["ip_address"] for r in results if r["status"] == "ONLINE"]
        
        # Notify the frontend via SSE that discovery is complete
        await sse_publisher("discover_complete", {"subnet": subnet, "active_ips": active_ips})
        
    except Exception as e:
        logger.error(f"Discovery error for {subnet}: {e}", exc_info=True)
        # Notify frontend of the error so it doesn't hang indefinitely
        try:
            await sse_publisher("discover_error", {"subnet": subnet, "reason": str(e)})
        except Exception:
            pass

@router.post("/api/devices/discover")
async def discover_lan(req: DiscoverRequest, background_tasks: BackgroundTasks):
    background_tasks.add_task(lan_sweep_worker, req.subnet)
    return {"message": "Discovery started"}


@router.post("/api/devices/{device_id}/snmp/refresh")
async def refresh_device_snmp(device_id: int, session: AsyncSession = Depends(get_db)):
    """Fetch SNMP data on demand and save it as the device's current snapshot."""
    from core.snmp_engine import fetch_snmp_data

    device = await get_device(session, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if device.snmp_version not in ("v2c", "v3"):
        raise HTTPException(
            status_code=400,
            detail=f"SNMP is not enabled for this device (version: {device.snmp_version or 'None'})",
        )

    t0 = time.monotonic()
    try:
        data = await fetch_snmp_data(
            device_ip=device.ip_address,
            snmp_version=device.snmp_version,
            community=device.snmp_community,
            v3_user=device.snmp_v3_user,
            v3_auth=device.snmp_v3_auth,
            v3_priv=device.snmp_v3_priv,
            device_type=device.device_type,
            device_name=device.name,
        )
    except Exception as e:
        logger.warning(f"SNMP refresh error for device {device_id} ({device.ip_address}): {e}")
        raise HTTPException(status_code=502, detail="SNMP refresh failed — previous snapshot kept")
    elapsed = round(time.monotonic() - t0, 2)

    if data is None:
        raise HTTPException(status_code=502, detail="SNMP device did not respond — previous snapshot kept")

    status_result = await session.execute(
        select(DeviceStatus).where(DeviceStatus.device_id == device_id)
    )
    status = status_result.scalar_one_or_none()
    if status is None:
        status = DeviceStatus(device_id=device_id, status="UNKNOWN", fail_count=0)
        session.add(status)

    # A successful refresh replaces the whole SNMP snapshot.
    status.sys_name = data.get("sys_name")
    status.sys_contact = data.get("sys_contact")
    status.sys_location = data.get("sys_location")
    status.sys_descr = data.get("sys_descr")
    status.sys_uptime = data.get("sys_uptime")
    status.client_count = data.get("client_count")
    status.ap_count = data.get("ap_count")
    status.serial_number = data.get("serial_number")
    status.snmp_custom_data = data.get("custom_data")
    status.snmp_updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await session.commit()

    return {
        "message": "SNMP snapshot updated",
        "elapsed_s": elapsed,
        "device": _device_to_dict(device, status),
    }


@router.post("/api/devices/{device_id}/lldp/refresh")
async def refresh_device_lldp(device_id: int, session: AsyncSession = Depends(get_db)):
    """Fetch LLDP-MIB remote neighbors on demand and store the snapshot."""
    from core.snmp_engine import LldpSnmpError, fetch_lldp_neighbors

    device = await get_device(session, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if device.snmp_version not in ("v2c", "v3"):
        raise HTTPException(
            status_code=400,
            detail=f"SNMP is not enabled for this device (version: {device.snmp_version or 'None'})",
        )

    t0 = time.monotonic()
    try:
        data = await fetch_lldp_neighbors(
            device_ip=device.ip_address,
            snmp_version=device.snmp_version,
            community=device.snmp_community,
            v3_user=device.snmp_v3_user,
            v3_auth=device.snmp_v3_auth,
            v3_priv=device.snmp_v3_priv,
        )
    except LldpSnmpError as e:
        logger.warning(f"LLDP refresh failed for device {device_id} ({device.ip_address}): {e}")
        raise HTTPException(status_code=502, detail=f"{e} — previous LLDP snapshot kept")
    except Exception as e:
        logger.warning(f"LLDP refresh error for device {device_id} ({device.ip_address}): {e}")
        raise HTTPException(status_code=502, detail="LLDP refresh failed — previous LLDP snapshot kept")
    elapsed = round(time.monotonic() - t0, 2)

    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="LLDP refresh failed — previous LLDP snapshot kept")
    supported = bool(data.get("supported"))
    neighbors = data.get("neighbors")
    if not supported or not isinstance(neighbors, list):
        neighbors = []

    status_result = await session.execute(
        select(DeviceStatus).where(DeviceStatus.device_id == device_id)
    )
    status = status_result.scalar_one_or_none()
    if status is None:
        status = DeviceStatus(device_id=device_id, status="UNKNOWN", fail_count=0)
        session.add(status)
    status.lldp_data = json.dumps({"supported": supported, "neighbors": neighbors})
    status.lldp_updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await session.commit()

    return {
        "message": "LLDP neighbors updated" if supported else "Device does not expose LLDP-MIB",
        "elapsed_s": elapsed,
        "device": _device_to_dict(device, status),
    }


@router.post("/api/devices/{device_id}/switch-ports/refresh")
async def refresh_device_switch_ports(device_id: int, session: AsyncSession = Depends(get_db)):
    """Fetch the bridge forwarding table (MACs per switch port) on demand."""
    from core.snmp_engine import SwitchPortsSnmpError, fetch_switch_port_macs

    device = await get_device(session, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if device.snmp_version not in ("v2c", "v3"):
        raise HTTPException(
            status_code=400,
            detail=f"SNMP is not enabled for this device (version: {device.snmp_version or 'None'})",
        )

    t0 = time.monotonic()
    try:
        data = await fetch_switch_port_macs(
            device_ip=device.ip_address,
            snmp_version=device.snmp_version,
            community=device.snmp_community,
            v3_user=device.snmp_v3_user,
            v3_auth=device.snmp_v3_auth,
            v3_priv=device.snmp_v3_priv,
        )
    except SwitchPortsSnmpError as e:
        logger.warning(f"Switch ports refresh failed for device {device_id} ({device.ip_address}): {e}")
        raise HTTPException(status_code=502, detail=f"{e} — previous switch port snapshot kept")
    except Exception as e:
        logger.warning(f"Switch ports refresh error for device {device_id} ({device.ip_address}): {e}")
        raise HTTPException(status_code=502, detail="Switch port refresh failed — previous switch port snapshot kept")
    elapsed = round(time.monotonic() - t0, 2)

    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="Switch port refresh failed — previous switch port snapshot kept")
    supported = bool(data.get("supported"))
    ports = data.get("ports") if supported else []
    if not isinstance(ports, list):
        ports = []
    source = data.get("source") if supported and data.get("source") in ("qbridge", "bridge") else None
    try:
        total_macs = max(0, int(data.get("total_macs") or 0)) if supported else 0
    except (TypeError, ValueError):
        total_macs = 0
    truncated = bool(data.get("truncated")) if supported else False
    snapshot = {
        "supported": supported,
        "source": source,
        "total_macs": total_macs,
        "truncated": truncated,
        "ports": ports,
    }

    status_result = await session.execute(
        select(DeviceStatus).where(DeviceStatus.device_id == device_id)
    )
    status = status_result.scalar_one_or_none()
    if status is None:
        status = DeviceStatus(device_id=device_id, status="UNKNOWN", fail_count=0)
        session.add(status)
    status.switch_ports_data = json.dumps(snapshot)
    status.switch_ports_updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await session.commit()

    return {
        "message": "Switch port MAC table updated" if supported else "Device does not expose bridge MIB",
        "elapsed_s": elapsed,
        "device": _device_to_dict(device, status),
    }


# ── Import APs from WLC / on-demand AP client counts ──
WLC_DEVICE_TYPE = "Wireless Controller (WLC)"
AP_DEVICE_TYPE = "Access Point"
MAX_WLC_AP_IMPORT = 500


def _build_ap_device_lookup(devices):
    """Index existing devices for matching against controller-reported APs.

    Returns (by_ip, by_radio_mac, by_eth_mac) maps. When an IP or MAC is shared
    by several devices (the schema allows it), an Access Point wins so linking
    targets the AP the user already monitors.
    """
    from core.snmp_engine import normalize_mac_address

    by_ip = {}
    by_radio_mac = {}
    by_eth_mac = {}
    for device in devices:
        prefer = device.device_type == AP_DEVICE_TYPE
        if device.ip_address:
            current = by_ip.get(device.ip_address)
            if current is None or (prefer and current.device_type != AP_DEVICE_TYPE):
                by_ip[device.ip_address] = device
        radio_mac = normalize_mac_address(device.ap_mac) if device.ap_mac else None
        if radio_mac:
            current = by_radio_mac.get(radio_mac)
            if current is None or (prefer and current.device_type != AP_DEVICE_TYPE):
                by_radio_mac[radio_mac] = device
        eth_mac = normalize_mac_address(device.ap_ethernet_mac) if device.ap_ethernet_mac else None
        if eth_mac:
            current = by_eth_mac.get(eth_mac)
            if current is None or (prefer and current.device_type != AP_DEVICE_TYPE):
                by_eth_mac[eth_mac] = device
    return by_ip, by_radio_mac, by_eth_mac


def _find_existing_device_for_ap(mac, ethernet_mac, ip_address, by_ip, by_radio_mac, by_eth_mac):
    """Find the existing device for a controller AP: radio MAC, Ethernet MAC, then IP."""
    if mac and mac in by_radio_mac:
        return by_radio_mac[mac]
    if ethernet_mac and ethernet_mac in by_eth_mac:
        return by_eth_mac[ethernet_mac]
    if ip_address and ip_address in by_ip:
        return by_ip[ip_address]
    return None


def _existing_ap_link_state(device, mac, ethernet_mac, ip_address, wlc_id,
                            by_ip, by_radio_mac, by_eth_mac):
    """Return (linkable, block_reason) for an existing device matching an AP.

    An existing Access Point can be linked to the controller (or refreshed when
    it is already linked to the same controller) instead of being skipped; its
    name, site, monitoring flags and SNMP settings are preserved. Anything else
    (non-AP device, AP owned by another controller, conflicting MAC/IP) is
    blocked so import never steals or overwrites an unrelated device.
    """
    from core.snmp_engine import normalize_mac_address

    if device.device_type != AP_DEVICE_TYPE:
        return False, "not_access_point"
    if device.wlc_device_id is not None and device.wlc_device_id != wlc_id:
        return False, "linked_to_other_wlc"
    existing_radio = normalize_mac_address(device.ap_mac) if device.ap_mac else None
    if existing_radio and existing_radio != mac:
        return False, "mac_conflict"
    existing_eth = normalize_mac_address(device.ap_ethernet_mac) if device.ap_ethernet_mac else None
    if existing_eth and ethernet_mac and existing_eth != ethernet_mac:
        return False, "mac_conflict"
    # Either MAC may already be recorded on another device as its radio MAC
    # or its Ethernet MAC — both are identities and must not be duplicated.
    for candidate_mac in (mac, ethernet_mac):
        if not candidate_mac:
            continue
        for owners in (by_radio_mac, by_eth_mac):
            owner = owners.get(candidate_mac)
            if owner is not None and owner.id != device.id:
                return False, "mac_conflict"
    ip_owner = by_ip.get(ip_address)
    if ip_owner is not None and ip_owner.id != device.id:
        return False, "ip_conflict"
    return True, None


class WlcSnmpRequest(BaseModel):
    wlc_ip: str
    snmp_version: str = "v2c"
    snmp_community: Optional[str] = None
    snmp_v3_user: Optional[str] = None
    snmp_v3_auth: Optional[str] = None
    snmp_v3_priv: Optional[str] = None

    @field_validator("wlc_ip")
    @classmethod
    def validate_ip(cls, v: str) -> str:
        try:
            ipaddress.ip_address(v)
        except ValueError:
            raise ValueError(f"Invalid IP address: {v}")
        return v

    @field_validator("snmp_version")
    @classmethod
    def validate_snmp_version(cls, v: str) -> str:
        if v not in ("v2c", "v3"):
            raise ValueError("snmp_version must be v2c or v3")
        return v

    @field_validator("snmp_community", "snmp_v3_user")
    @classmethod
    def strip_credential_text(cls, v: Optional[str]) -> Optional[str]:
        # Copy/pasted communities and usernames often carry stray whitespace.
        return v.strip() if isinstance(v, str) else v


class WlcApPreviewRequest(WlcSnmpRequest):
    pass


class WlcApImportItem(BaseModel):
    mac: str = Field(max_length=64)
    ethernet_mac: Optional[str] = Field(default=None, max_length=64)
    name: Optional[str] = Field(default=None, max_length=255)
    ip_address: str = Field(max_length=64)
    model: Optional[str] = Field(default=None, max_length=128)
    serial_number: Optional[str] = Field(default=None, max_length=128)
    client_count: Optional[int] = Field(default=None, ge=0, le=1000000)
    ap_group: Optional[str] = Field(default=None, max_length=128)
    ap_uptime: Optional[str] = Field(default=None, max_length=64)

    @field_validator("ip_address")
    @classmethod
    def validate_ip(cls, v: str) -> str:
        try:
            ipaddress.ip_address(v)
        except ValueError:
            raise ValueError(f"Invalid IP address: {v}")
        return v


class WlcApImportRequest(WlcSnmpRequest):
    wlc_name: Optional[str] = Field(default=None, max_length=255)
    site: Optional[str] = Field(default=None, max_length=255)
    location: Optional[str] = Field(default=None, max_length=255)
    rack: Optional[str] = Field(default=None, max_length=255)
    aps: List[WlcApImportItem] = Field(default_factory=list)


def _check_wlc_snmp_credentials(req: WlcSnmpRequest) -> None:
    """Validate that the submitted SNMP credentials are usable (never logged)."""
    if req.snmp_version == "v2c":
        if not req.snmp_community:
            raise HTTPException(status_code=400, detail="Community string is required for SNMP v2c")
    elif req.snmp_version == "v3":
        if not req.snmp_v3_user:
            raise HTTPException(status_code=400, detail="SNMP v3 username is required")
    else:
        raise HTTPException(status_code=400, detail="SNMP version must be v2c or v3")


def _saved_wlc_snmp_credentials(device: Optional[Device]) -> Optional[dict]:
    """Return stored SNMP settings for a monitored device when complete."""
    if device is None:
        return None
    if device.snmp_version == "v2c" and device.snmp_community:
        return {
            "snmp_version": "v2c",
            "community": device.snmp_community,
            "v3_user": None,
            "v3_auth": None,
            "v3_priv": None,
            "from_saved": True,
        }
    if device.snmp_version == "v3" and device.snmp_v3_user:
        return {
            "snmp_version": "v3",
            "community": None,
            "v3_user": device.snmp_v3_user,
            "v3_auth": device.snmp_v3_auth,
            "v3_priv": device.snmp_v3_priv,
            "from_saved": True,
        }
    return None


async def _resolve_wlc_snmp_credentials(req: WlcSnmpRequest, session: AsyncSession) -> dict:
    """Resolve SNMP settings for a WLC preview/import request.

    Blank credentials reuse the stored SNMP settings of the device already
    monitored at that IP (same settings as the device-list SNMP refresh).
    Otherwise the submitted credentials are validated and used.
    """
    submitted = req.snmp_v3_user if req.snmp_version == "v3" else req.snmp_community
    if not submitted:
        result = await session.execute(select(Device).where(Device.ip_address == req.wlc_ip))
        saved = _saved_wlc_snmp_credentials(result.scalars().first())
        if saved is not None:
            return saved
    _check_wlc_snmp_credentials(req)
    return {
        "snmp_version": req.snmp_version,
        "community": req.snmp_community if req.snmp_version == "v2c" else None,
        "v3_user": req.snmp_v3_user if req.snmp_version == "v3" else None,
        "v3_auth": req.snmp_v3_auth if req.snmp_version == "v3" else None,
        "v3_priv": req.snmp_v3_priv if req.snmp_version == "v3" else None,
        "from_saved": False,
    }


@router.post("/api/devices/wlc/aps")
async def preview_wlc_access_points(req: WlcApPreviewRequest, session: AsyncSession = Depends(get_db)):
    """Query a WLC via SNMP for its associated APs and current client counts."""
    from core.snmp_engine import WlcSnmpError, fetch_wlc_access_points, normalize_mac_address

    creds = await _resolve_wlc_snmp_credentials(req, session)
    try:
        aps = await fetch_wlc_access_points(
            device_ip=req.wlc_ip,
            snmp_version=creds["snmp_version"],
            community=creds["community"],
            v3_user=creds["v3_user"],
            v3_auth=creds["v3_auth"],
            v3_priv=creds["v3_priv"],
        )
    except WlcSnmpError as e:
        logger.warning(f"WLC AP preview failed for {req.wlc_ip}: {e}")
        detail = str(e)
        if not creds["from_saved"]:
            existing = (await session.execute(
                select(Device).where(Device.ip_address == req.wlc_ip)
            )).scalars().first()
            if _saved_wlc_snmp_credentials(existing) is not None:
                detail += " — or leave the SNMP credentials blank to reuse the saved settings for this monitored device"
        raise HTTPException(status_code=502, detail=detail)
    except Exception as e:
        logger.warning(f"WLC AP preview error for {req.wlc_ip}: {e}")
        raise HTTPException(status_code=502, detail="WLC AP preview failed — check IP, credentials and SNMP access")

    existing_devices = (await session.execute(select(Device))).scalars().all()
    wlc_existing = next((d for d in existing_devices if d.ip_address == req.wlc_ip), None)
    wlc_id = wlc_existing.id if wlc_existing else None
    by_ip, by_radio_mac, by_eth_mac = _build_ap_device_lookup(existing_devices)

    for ap in aps:
        mac = normalize_mac_address(ap.get("mac")) if ap.get("mac") else None
        ethernet_mac = normalize_mac_address(ap.get("ethernet_mac")) if ap.get("ethernet_mac") else None
        ip_address = ap.get("ip_address")
        match = _find_existing_device_for_ap(
            mac, ethernet_mac, ip_address, by_ip, by_radio_mac, by_eth_mac,
        )
        ap["already_monitored"] = match is not None
        ap["existing_device_id"] = match.id if match else None
        ap["existing_device_name"] = match.name if match else None
        ap["existing_device_type"] = match.device_type if match else None
        if match is None:
            # A new access point: nothing existing to link, it will be created.
            ap["linkable"] = False
            ap["skip_reason"] = None
        else:
            linkable, reason = _existing_ap_link_state(
                match, mac, ethernet_mac, ip_address, wlc_id,
                by_ip, by_radio_mac, by_eth_mac,
            )
            ap["linkable"] = linkable
            ap["skip_reason"] = reason
    return {"aps": aps}


@router.post("/api/devices/wlc/import")
async def import_wlc_access_points(req: WlcApImportRequest, session: AsyncSession = Depends(get_db)):
    """Create/update the WLC device and add selected APs linked to it in one transaction."""
    from core.snmp_engine import normalize_mac_address

    creds = await _resolve_wlc_snmp_credentials(req, session)
    if not req.aps:
        raise HTTPException(status_code=400, detail="Select at least one access point to import")
    if len(req.aps) > MAX_WLC_AP_IMPORT:
        raise HTTPException(
            status_code=400,
            detail=f"Import limit exceeded. Maximum {MAX_WLC_AP_IMPORT} access points per request.",
        )

    # Validate/normalize the selection before touching the database.
    candidates = []
    skipped = 0
    seen_macs = set()
    seen_ips = set()
    for item in req.aps:
        mac = normalize_mac_address(item.mac)
        ip = item.ip_address
        if not mac or ip == req.wlc_ip:
            skipped += 1
            continue
        if mac in seen_macs or ip in seen_ips:
            skipped += 1
            continue
        seen_macs.add(mac)
        seen_ips.add(ip)
        candidates.append((item, mac, ip))

    site = (req.site or "").strip() or None
    location = (req.location or "").strip() or None
    rack = (req.rack or "").strip() or None

    existing_devices = (await session.execute(select(Device))).scalars().all()
    wlc = next((d for d in existing_devices if d.ip_address == req.wlc_ip), None)
    by_ip, by_radio_mac, by_eth_mac = _build_ap_device_lookup(existing_devices)
    ip_counts = {}
    for d in existing_devices:
        if d.ip_address:
            ip_counts[d.ip_address] = ip_counts.get(d.ip_address, 0) + 1
    existing_ips = set(ip_counts)

    wlc_created = False
    if wlc is None:
        wlc = Device(
            name=(req.wlc_name or "").strip() or req.wlc_ip,
            ip_address=req.wlc_ip,
            device_type=WLC_DEVICE_TYPE,
            site=site,
            location=location,
            rack=rack,
            check_interval=get_default_check_interval(WLC_DEVICE_TYPE),
            snmp_version=creds["snmp_version"],
            snmp_community=creds["community"],
            snmp_v3_user=creds["v3_user"],
            snmp_v3_auth=creds["v3_auth"],
            snmp_v3_priv=creds["v3_priv"],
        )
        session.add(wlc)
        await session.flush()
        session.add(DeviceStatus(device_id=wlc.id, status="UNKNOWN", fail_count=0))
        wlc_created = True
    else:
        wlc.device_type = WLC_DEVICE_TYPE
        if not creds["from_saved"]:
            wlc.snmp_version = creds["snmp_version"]
            if creds["snmp_version"] == "v2c":
                wlc.snmp_community = creds["community"]
            else:
                if creds["v3_user"]:
                    wlc.snmp_v3_user = creds["v3_user"]
                if creds["v3_auth"]:
                    wlc.snmp_v3_auth = creds["v3_auth"]
                if creds["v3_priv"]:
                    wlc.snmp_v3_priv = creds["v3_priv"]
        await session.flush()
    existing_ips.add(wlc.ip_address)
    existing_macs = set(by_radio_mac) | set(by_eth_mac)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ap_interval = get_default_check_interval(AP_DEVICE_TYPE)
    existing_status_by_id = {}
    added_count = 0
    linked_count = 0
    for item, mac, ip in candidates:
        ethernet_mac = normalize_mac_address(item.ethernet_mac) if item.ethernet_mac else None
        ap_group = (item.ap_group or "").strip() or None
        ap_uptime = (item.ap_uptime or "").strip() or None
        model = (item.model or "").strip() or None
        serial_number = (item.serial_number or "").strip() or None

        # Resolve each candidate against the live maps so an earlier row that
        # relocated (IP changed) or linked is reflected for later candidates.
        match = _find_existing_device_for_ap(
            mac, ethernet_mac, ip, by_ip, by_radio_mac, by_eth_mac,
        )

        if match is not None:
            linkable, _reason = _existing_ap_link_state(
                match, mac, ethernet_mac, ip, wlc.id,
                by_ip, by_radio_mac, by_eth_mac,
            )
            if not linkable:
                skipped += 1
                continue

            # Link (or refresh the link of) the existing AP. Name, site,
            # location, rack, check interval, enabled flag and SNMP settings
            # belong to the user and are preserved; only controller-reported
            # linkage + snapshot fields are updated.
            old_ip = match.ip_address
            match.wlc_device_id = wlc.id
            match.ap_mac = mac
            if ethernet_mac:
                match.ap_ethernet_mac = ethernet_mac
            if ap_group is not None:
                match.ap_group = ap_group
            if model and not (match.model or "").strip():
                match.model = model
            if ip != old_ip:
                # The controller-reported AP address is authoritative; the
                # link check already confirmed no other device owns it.
                # Other devices may still share the old address, so only
                # release it when this was the last owner.
                if old_ip:
                    remaining = ip_counts.get(old_ip, 1) - 1
                    if remaining <= 0:
                        ip_counts.pop(old_ip, None)
                        existing_ips.discard(old_ip)
                    else:
                        ip_counts[old_ip] = remaining
                    if by_ip.get(old_ip) is match:
                        del by_ip[old_ip]
                match.ip_address = ip
                by_ip[ip] = match
                ip_counts[ip] = ip_counts.get(ip, 0) + 1
                existing_ips.add(ip)

            status = existing_status_by_id.get(match.id)
            if status is None:
                status = (await session.execute(
                    select(DeviceStatus).where(DeviceStatus.device_id == match.id)
                )).scalars().first()
                if status is None:
                    status = DeviceStatus(device_id=match.id, status="UNKNOWN", fail_count=0)
                    session.add(status)
                existing_status_by_id[match.id] = status
            if item.client_count is not None:
                status.client_count = item.client_count
                status.client_count_updated_at = now
            if ap_uptime:
                status.ap_uptime = ap_uptime
                status.client_count_updated_at = now
            if serial_number and not (status.serial_number or "").strip():
                status.serial_number = serial_number

            by_radio_mac[mac] = match
            if ethernet_mac:
                by_eth_mac[ethernet_mac] = match
            existing_macs.add(mac)
            linked_count += 1
            continue

        if ip in existing_ips or mac in existing_macs or (ethernet_mac and ethernet_mac in existing_macs):
            skipped += 1
            continue
        ap = Device(
            name=(item.name or "").strip() or mac,
            ip_address=ip,
            site=site,
            location=location,
            rack=rack,
            device_type=AP_DEVICE_TYPE,
            model=model,
            check_interval=ap_interval,
            enabled=True,
            snmp_version="None",
            wlc_device_id=wlc.id,
            ap_mac=mac,
            ap_ethernet_mac=ethernet_mac,
            ap_group=ap_group,
        )
        session.add(ap)
        await session.flush()
        status = DeviceStatus(device_id=ap.id, status="UNKNOWN", fail_count=0)
        if item.client_count is not None:
            status.client_count = item.client_count
            status.client_count_updated_at = now
        if ap_uptime:
            status.ap_uptime = ap_uptime
            status.client_count_updated_at = now
        if serial_number:
            status.serial_number = serial_number
        session.add(status)
        existing_status_by_id[ap.id] = status
        existing_ips.add(ip)
        ip_counts[ip] = ip_counts.get(ip, 0) + 1
        existing_macs.add(mac)
        if ethernet_mac:
            existing_macs.add(ethernet_mac)
        by_ip[ip] = ap
        by_radio_mac[mac] = ap
        if ethernet_mac:
            by_eth_mac[ethernet_mac] = ap
        added_count += 1

    await session.commit()
    await device_cache.refresh_from_db()

    message = f"{added_count} access point(s) imported"
    if linked_count:
        message += f", {linked_count} existing linked"
    return {
        "message": message,
        "wlc_device_id": wlc.id,
        "wlc_created": wlc_created,
        "added_count": added_count,
        "linked_count": linked_count,
        "skipped_count": skipped,
    }


@router.get("/api/devices/{device_id}/aps")
async def read_device_aps(device_id: int, session: AsyncSession = Depends(get_db)):
    """List the access points imported from (linked to) a wireless controller."""
    device = await get_device(session, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    result = await session.execute(
        select(Device, DeviceStatus)
        .outerjoin(DeviceStatus, Device.id == DeviceStatus.device_id)
        .where(Device.wlc_device_id == device_id)
        .order_by(func.lower(Device.name), Device.id)
    )
    aps = [_device_to_dict(ap, status_rec) for ap, status_rec in result]
    return {"device_id": device_id, "count": len(aps), "aps": aps}


@router.post("/api/devices/{device_id}/clients/refresh")
async def refresh_device_clients(device_id: int, session: AsyncSession = Depends(get_db)):
    """Fetch an imported AP's clients, group, uptime, Ethernet MAC and CDP neighbors on demand."""
    from core.snmp_engine import WlcSnmpError, fetch_wlc_ap_details, normalize_mac_address

    device = await get_device(session, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if not device.wlc_device_id or not device.ap_mac:
        raise HTTPException(status_code=400, detail="This device is not linked to a wireless controller")
    wlc = await get_device(session, device.wlc_device_id)
    if not wlc:
        raise HTTPException(status_code=400, detail="Linked wireless controller no longer exists")
    if wlc.snmp_version not in ("v2c", "v3"):
        raise HTTPException(status_code=400, detail="SNMP is not enabled on the linked wireless controller")

    t0 = time.monotonic()
    try:
        details = await fetch_wlc_ap_details(
            device_ip=wlc.ip_address,
            snmp_version=wlc.snmp_version,
            ap_mac=device.ap_mac,
            community=wlc.snmp_community,
            v3_user=wlc.snmp_v3_user,
            v3_auth=wlc.snmp_v3_auth,
            v3_priv=wlc.snmp_v3_priv,
        )
    except WlcSnmpError as e:
        logger.warning(f"AP detail refresh failed for device {device_id} via WLC {wlc.id}: {e}")
        raise HTTPException(status_code=502, detail=f"{e} — previous AP details kept")
    except Exception as e:
        logger.warning(f"AP detail refresh error for device {device_id} via WLC {wlc.id}: {e}")
        raise HTTPException(status_code=502, detail="AP detail refresh failed — previous AP details kept")
    if details is None:
        raise HTTPException(status_code=502, detail="WLC did not report this AP — previous AP details kept")
    elapsed = round(time.monotonic() - t0, 2)

    ethernet_mac = normalize_mac_address(details.get("ethernet_mac")) if details.get("ethernet_mac") else None
    if ethernet_mac:
        device.ap_ethernet_mac = ethernet_mac
    ap_group = (details.get("ap_group") or "").strip() or None
    if ap_group:
        device.ap_group = ap_group
    ap_uptime = (details.get("ap_uptime") or "").strip() or None
    cdp_supported = bool(details.get("cdp_supported"))
    cdp_neighbors = details.get("cdp_neighbors") if cdp_supported else []
    if not isinstance(cdp_neighbors, list):
        cdp_neighbors = []
    clients_supported = bool(details.get("clients_supported"))
    clients = details.get("clients") if clients_supported else []
    if not isinstance(clients, list):
        clients = []

    status_result = await session.execute(
        select(DeviceStatus).where(DeviceStatus.device_id == device_id)
    )
    status = status_result.scalar_one_or_none()
    if status is None:
        status = DeviceStatus(device_id=device_id, status="UNKNOWN", fail_count=0)
        session.add(status)
    status.client_count = details.get("client_count")
    status.client_count_updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    status.ap_uptime = ap_uptime
    status.ap_cdp_data = json.dumps({"supported": cdp_supported, "neighbors": cdp_neighbors})
    status.ap_clients_data = json.dumps({"supported": clients_supported, "clients": clients})
    await session.commit()

    return {
        "message": "AP details updated",
        "elapsed_s": elapsed,
        "device": _device_to_dict(device, status),
    }


@router.get("/api/devices/{device_id}")
async def read_device(device_id: int, session: AsyncSession = Depends(get_db)):
    """Return one device with its live status (used by global search results)."""
    result = await session.execute(
        select(Device, DeviceStatus)
        .outerjoin(DeviceStatus, Device.id == DeviceStatus.device_id)
        .where(Device.id == device_id)
    )
    row = result.first()
    if row is None:
        raise HTTPException(status_code=404, detail="Device not found")
    device, status_rec = row
    return _device_to_dict(device, status_rec)
