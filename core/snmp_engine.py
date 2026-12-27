from __future__ import annotations
import asyncio
import logging
import json
import time
from pysnmp.hlapi.asyncio import (
    SnmpEngine, getCmd, nextCmd, bulkCmd, CommunityData,
    UdpTransportTarget, ContextData, ObjectType, ObjectIdentity,
    UsmUserData, usmHMACMD5AuthProtocol, usmDESPrivProtocol,
    usmHMACSHAAuthProtocol, usmAesCfb128Protocol
)

logger = logging.getLogger("SNMPEngine")

# Pre-resolved numeric OIDs (including scalar instance .0 / row index).
# Using numeric strings bypasses MIB lookups on responses.
# SNMPv2-MIB scalars:
SNMP_OID_SYSNAME = "1.3.6.1.2.1.1.5.0"
SNMP_OID_SYSDESCR = "1.3.6.1.2.1.1.1.0"
SNMP_OID_SYSUPTIME = "1.3.6.1.2.1.1.3.0"
SNMP_OID_SYSCONTACT = "1.3.6.1.2.1.1.4.0"
SNMP_OID_SYSLOCATION = "1.3.6.1.2.1.1.6.0"

# Base asset OIDs for all SNMP devices
SNMP_OID_IFNUMBER = "1.3.6.1.2.1.2.1.0"
SNMP_OID_ENTPHYSICAL_SERIALNUM = "1.3.6.1.2.1.47.1.1.1.1.11.1"
SNMP_OID_ENTPHYSICAL_MODELNAME = "1.3.6.1.2.1.47.1.1.1.1.13.1"
SNMP_OID_ENTPHYSICAL_NAME = "1.3.6.1.2.1.47.1.1.1.1.7.1"

# Device-type specific OIDs
SNMP_OID_CISCO_CPU_5MIN = "1.3.6.1.4.1.9.9.109.1.1.1.1.7.1"
SNMP_OID_CISCO_MEM_USED = "1.3.6.1.4.1.9.9.48.1.1.1.5.1"
SNMP_OID_CISCO_MEM_FREE = "1.3.6.1.4.1.9.9.48.1.1.1.6.1"
SNMP_OID_CISCO_TEMP = "1.3.6.1.4.1.9.9.13.1.3.1.3.1"
# Cisco WLC (AireOS) scalars
SNMP_OID_WLC_CLIENT_COUNT = "1.3.6.1.4.1.9.9.618.1.8.12.0"
SNMP_OID_WLC_AP_COUNT = "1.3.6.1.4.1.9.9.618.1.8.4.0"
# Catalyst 9800 (IOS-XE) AP count scalar (legacy clsSysApConnectCount is absent)
SNMP_OID_WLC_AP_COUNT_9800 = "1.3.6.1.4.1.9.9.513.1.3.35.0"
# Per-WLAN client count table column (walked and summed as fallback)
SNMP_OID_WLC_PER_WLAN_CLIENTS = "1.3.6.1.4.1.14179.2.1.1.1.38"
# AireOS AP table status column (walked and counted as old-AireOS AP fallback)
SNMP_OID_WLC_CISCO_AP_STATUS = "1.3.6.1.4.1.14179.2.2.1.1.6"
# ArubaOS controller scalars (WLSX-WLAN-MIB and WLSX-SWITCH-MIB)
SNMP_OID_WLC_AP_COUNT_ARUBA_WLAN = "1.3.6.1.4.1.14823.2.2.1.5.2.1.1.0"
SNMP_OID_WLC_CLIENT_COUNT_ARUBA_WLAN = "1.3.6.1.4.1.14823.2.2.1.5.2.1.2.0"
SNMP_OID_WLC_AP_COUNT_ARUBA_SWITCH = "1.3.6.1.4.1.14823.2.2.1.1.3.1.0"
SNMP_OID_WLC_CLIENT_COUNT_ARUBA_SWITCH = "1.3.6.1.4.1.14823.2.2.1.1.3.2.0"
# Aruba Instant (IAP) table columns, walked and row-counted on the virtual controller
SNMP_OID_WLC_ARUBA_IAP_AP_NAME = "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.2"
SNMP_OID_WLC_ARUBA_IAP_CLIENT_NAME = "1.3.6.1.4.1.14823.2.3.3.1.2.4.1.5"
SNMP_OID_UPS_BATTERY_STATUS = "1.3.6.1.2.1.33.1.2.1.0"
SNMP_OID_UPS_BATTERY_CHARGE = "1.3.6.1.2.1.33.1.2.4.0"
SNMP_OID_PRINTER_TONER = "1.3.6.1.2.1.43.11.1.1.9.1.1"
SNMP_OID_PRINTER_PAGES = "1.3.6.1.2.1.43.10.2.1.4.1.1"
SNMP_OID_PRINTER_NAME = "1.3.6.1.2.1.43.5.1.1.17.1"
SNMP_OID_SERVER_CPU_LOAD = "1.3.6.1.2.1.25.3.3.1.2.1"
SNMP_OID_SERVER_STORAGE_TOTAL = "1.3.6.1.2.1.25.2.3.1.5.1"
SNMP_OID_SERVER_STORAGE_USED = "1.3.6.1.2.1.25.2.3.1.6.1"
SNMP_OID_SERVER_STORAGE_ALLOC_UNIT = "1.3.6.1.2.1.25.2.3.1.4.1"

SNMP_TIMEOUT = 2
SNMP_RETRIES = 1
SNMP_MAX_WLAN_ROWS = 512
SNMP_MAX_WLC_TABLE_ROWS = 2048
SNMP_WLC_BULK_REPETITIONS = 25
_SNMP_EXCEPTION_CLASSES = ("NoSuchObject", "NoSuchInstance", "EndOfMibView")


# ── Global Singleton SnmpEngine ──
# PySNMP is designed for engine reuse, not create-destroy. Creating a new
# SnmpEngine every SNMP fetch loads core MIB modules each time and
# accumulates unbounded state (nextid.Integer bank, LCD caches, MibBuilder).
# A single shared engine avoids this entirely. Periodic reset via
# reset_snmp_engine() properly releases accumulated state using the
# library's documented cleanup APIs:
#   1. transportDispatcher.closeDispatcher() — closes UDP sockets, cancels tasks
#   2. unregisterTransportDispatcher() — unbinds engine callbacks
#   3. getMibBuilder().unloadModules() — frees MibBuilder cache
#   4. cache.clear() — clears user context (MibViewController, LCD)
#
# The asyncio.Lock prevents concurrent reset + fetch races.
# Concurrent getCmd calls on the shared engine are safe — PySNMP creates
# ad-hoc transport sessions internally.

_snmp_engine: SnmpEngine | None = None
_snmp_engine_lock = asyncio.Lock()


async def get_snmp_engine() -> SnmpEngine:
    """Return the global singleton SnmpEngine, creating it lazily if needed."""
    global _snmp_engine
    if _snmp_engine is None:
        _snmp_engine = SnmpEngine()
        logger.info("SNMP engine created (global singleton)")
    return _snmp_engine


async def reset_snmp_engine():
    """Reset the global SnmpEngine using PySNMP's documented cleanup APIs.

    Frees accumulated state (MibBuilder cache, transport sockets, LCD caches).
    Called by the scheduler's memory cleanup when RSS exceeds the safety
    threshold, and on application shutdown.
    """
    global _snmp_engine
    old = _snmp_engine
    if old is None:
        return

    async with _snmp_engine_lock:
        # Verify old hasn't been replaced by a concurrent reset
        if _snmp_engine is not old:
            return

        # Step 1: Close transport dispatcher (UDP sockets, asyncio tasks)
        try:
            if old.transportDispatcher is not None:
                old.transportDispatcher.closeDispatcher()
                logger.debug("SNMP transport dispatcher closed")
        except Exception as ex:
            logger.warning(f"SNMP closeDispatcher error (non-fatal): {ex}")

        # Step 2: Unbind transport dispatcher from engine
        try:
            old.unregisterTransportDispatcher()
            logger.debug("SNMP transport dispatcher unregistered")
        except Exception as ex:
            logger.warning(f"SNMP unregisterTransportDispatcher error (non-fatal): {ex}")

        # Step 3: Free MibBuilder cache (OidOrderedDict, MibScalarInstance, PLY tables)
        try:
            old.getMibBuilder().unloadModules()
            logger.debug("SNMP MIB modules unloaded (MibBuilder cache freed)")
        except Exception as ex:
            logger.warning(f"SNMP unloadModules error (non-fatal): {ex}")

        # Step 4: Clear user context (MibViewController, LCD configurator caches)
        try:
            old.cache.clear()
            logger.debug("SNMP engine user context cleared")
        except Exception as ex:
            logger.warning(f"SNMP engine cache.clear error (non-fatal): {ex}")

        del old
        _snmp_engine = SnmpEngine()
        logger.info("SNMP engine reset complete — new engine created")


def _safe_int(val_str):
    """Parse an SNMP integer value, returning None if it is not numeric."""
    try:
        return int(val_str)
    except (TypeError, ValueError):
        return None


def _snmp_value_to_str(value):
    """Return a readable string for an SNMP varbind value.

    OctetString.prettyPrint() returns a hex string ("0x...") whenever a value
    contains any byte outside printable ASCII, such as CR/LF in multi-line
    sysDescr or UTF-8 text. Decode raw octet payloads as text instead so
    descriptions stay readable; numeric and other types fall back to
    prettyPrint().
    """
    as_octets = getattr(value, "asOctets", None)
    if callable(as_octets):
        try:
            raw = bytes(as_octets())
        except Exception:
            raw = None
        if raw is not None:
            text = None
            for encoding in ("utf-8", "cp1252", "latin-1"):
                try:
                    text = raw.decode(encoding)
                    break
                except UnicodeDecodeError:
                    continue
            if text is None:
                text = raw.decode("utf-8", "replace")
            return text.replace("\x00", "").strip()
    try:
        return value.prettyPrint()
    except Exception:
        return str(value)


def _oid_tuple(oid):
    """Convert a dotted OID string to a tuple of ints for ordering checks."""
    try:
        return tuple(int(part) for part in oid.split("."))
    except (AttributeError, ValueError):
        return None


def _is_snmp_exception(value) -> bool:
    return value.__class__.__name__ in _SNMP_EXCEPTION_CLASSES


def _format_storage_value(raw_val, alloc_unit):
    """Convert hrStorage allocation-unit counts to bytes when possible.

    Falls back to explicitly labelled allocation units so raw counts are
    never mistaken for bytes.
    """
    try:
        count = int(raw_val)
    except (TypeError, ValueError):
        return raw_val
    if alloc_unit and alloc_unit > 0:
        return str(count * alloc_unit)
    return f"{count} allocation units"


async def _walk_wlc_client_count(engine, auth_data, device_ip):
    """Sum per-WLAN client counts by walking the table column via GETNEXT.

    Fallback for controllers that do not expose the scalar total client OID.
    Returns the summed count, or None when the column is unavailable.
    """
    column = SNMP_OID_WLC_PER_WLAN_CLIENTS
    current_oid = column
    current_tuple = _oid_tuple(column)
    total = 0
    found = False
    try:
        target = UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES)
        for _ in range(SNMP_MAX_WLAN_ROWS):
            result = await nextCmd(
                engine,
                auth_data,
                target,
                ContextData(),
                ObjectType(ObjectIdentity(current_oid)),
                lookupMib=False,
            )
            errorIndication, errorStatus, _errorIndex, var_bind_table = await result
            if errorIndication or errorStatus or not var_bind_table:
                break
            try:
                var_bind = var_bind_table[0][0]
            except (IndexError, TypeError):
                break
            oid = var_bind[0].prettyPrint()
            val = var_bind[1]
            if _is_snmp_exception(val):
                break
            if not oid.startswith(column + "."):
                break

            oid_tuple = _oid_tuple(oid)
            if oid_tuple is not None and current_tuple is not None and oid_tuple <= current_tuple:
                break

            count = _safe_int(_snmp_value_to_str(val))
            if count is not None:
                total += count
                found = True

            current_oid = oid
            current_tuple = oid_tuple
    except Exception as e:
        logger.debug(f"SNMP WLC table walk failed for {device_ip}: {e}")
        return None
    return total if found else None


def _detect_wlc_vendor(sys_descr, sys_name=None):
    """Infer WLC vendor family from sysDescr/sysName to limit extra OIDs."""
    text = f"{sys_descr or ''} {sys_name or ''}".lower()
    if "aruba" in text:
        return "aruba"
    if "cisco" in text or "airespace" in text or "aireos" in text:
        return "cisco"
    return None


def _is_ap_associated_status(val_str) -> bool:
    """True for bsnAPOperationStatus values meaning 'associated' (1)."""
    text = str(val_str).strip().lower()
    return text == "1" or text == "associated" or text.startswith("associated(")


async def _walk_wlc_table_count(engine, auth_data, device_ip, column,
                                match_value=None, max_rows=SNMP_MAX_WLC_TABLE_ROWS):
    """Count table rows in a WLC column using GETBULK, stopping at column end.

    Returns the row count (or matching-row count when match_value is given),
    or None when the column produced no rows / could not be read.
    """
    prefix = column + "."
    current_oid = column
    current_tuple = _oid_tuple(column)
    count = 0
    rows_seen = 0
    try:
        target = UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES)
        while rows_seen < max_rows:
            _result = await bulkCmd(
                engine,
                auth_data,
                target,
                ContextData(),
                0,
                SNMP_WLC_BULK_REPETITIONS,
                ObjectType(ObjectIdentity(current_oid)),
                lookupMib=False,
            )
            errorIndication, errorStatus, _errorIndex, var_bind_table = await _result
            if errorIndication or errorStatus or not var_bind_table:
                break
            done = False
            for row in var_bind_table:
                try:
                    var_bind = row[0]
                except (IndexError, TypeError):
                    done = True
                    break
                oid = var_bind[0].prettyPrint()
                val = var_bind[1]
                if _is_snmp_exception(val):
                    done = True
                    break
                oid_tuple = _oid_tuple(oid)
                if (not oid.startswith(prefix) or oid_tuple is None
                        or current_tuple is None or oid_tuple <= current_tuple):
                    done = True
                    break
                rows_seen += 1
                current_oid = oid
                current_tuple = oid_tuple
                if match_value is None or match_value(_snmp_value_to_str(val)):
                    count += 1
                if rows_seen >= max_rows:
                    done = True
                    break
            if done:
                break
    except Exception as e:
        logger.debug(f"SNMP WLC table walk failed for {device_ip} ({column}): {e}")
        return None
    return count if rows_seen > 0 else None


async def _fetch_extra_varbinds(engine, auth_data, device_ip, oid_strings):
    """Fetch extra OID values, tolerating partially unsupported batches.

    Older agents (e.g. AireOS 7.0) may reject a multi-OID GET with errorStatus
    when one OID is unknown. In that case retry each OID individually so the
    supported metrics (and counts) are still returned.

    Returns (var_binds, transport_failed). transport_failed is True only when
    the batch got no SNMP response at all (timeout/errorIndication/exception).
    """
    target = UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES)
    try:
        _result = await getCmd(
            engine,
            auth_data,
            target,
            ContextData(),
            *[ObjectType(ObjectIdentity(oid)) for oid in oid_strings],
            lookupMib=False,
        )
        e_Ind, e_Stat, _e_Idx, e_Binds = await _result
    except Exception as e:
        logger.debug(f"SNMP extra GET failed for {device_ip}: {e}")
        return [], True

    if e_Ind:
        logger.debug(f"SNMP extra GET error for {device_ip}: {e_Ind}")
        return [], True
    if not e_Stat:
        return list(e_Binds or []), False

    status_text = getattr(e_Stat, "prettyPrint", lambda: str(e_Stat))()
    logger.debug(f"SNMP extra GET rejected for {device_ip} (status={status_text}); retrying OIDs individually")
    binds = []
    for oid in oid_strings:
        try:
            _one = await getCmd(
                engine,
                auth_data,
                UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES),
                ContextData(),
                ObjectType(ObjectIdentity(oid)),
                lookupMib=False,
            )
            i_ind, i_stat, _i_idx, i_binds = await _one
        except Exception as e:
            logger.debug(f"SNMP OID retry failed for {device_ip} {oid}: {e}")
            continue
        if i_ind or i_stat:
            reason = i_ind or getattr(i_stat, "prettyPrint", lambda: i_stat)()
            logger.debug(f"SNMP OID unsupported for {device_ip} {oid}: {reason}")
            continue
        for vb in (i_binds or []):
            binds.append(vb)
    return binds, False


async def fetch_snmp_data(device_ip, snmp_version, community=None, v3_user=None, v3_auth=None, v3_priv=None, device_type=None, device_name=None, engine=None):
    """Fetch SNMP sysInfo and device-type telemetry on demand.

    Returns a dict of parsed values, or None on failure/timeout.
    """
    auth_data = None
    if snmp_version == "v2c" and community:
        auth_data = CommunityData(community, mpModel=1)
    elif snmp_version == "v3" and v3_user:
        auth_proto = usmHMACSHAAuthProtocol if v3_auth else None
        priv_proto = usmAesCfb128Protocol if v3_priv else None

        auth_data = UsmUserData(
            userName=v3_user,
            authKey=v3_auth if v3_auth else None,
            privKey=v3_priv if v3_priv else None,
            authProtocol=auth_proto,
            privProtocol=priv_proto
        )
    else:
        logger.warning(f"SNMP SKIP {device_ip}: snmp_version={snmp_version} community={'SET' if community else 'EMPTY'}")
        return None

    try:
        comm_masked = (community[:2] + "***") if community and len(community) > 2 else ("*" * len(community)) if community else "??"
        logger.debug(f"SNMP TRY {device_ip} v={snmp_version} comm={comm_masked} name={device_name or '-'}")

        t_start = time.monotonic()
        if engine is None:
            engine = await get_snmp_engine()

        _result = await getCmd(
            engine,
            auth_data,
            UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES),
            ContextData(),
            ObjectType(ObjectIdentity(SNMP_OID_SYSNAME)),
            ObjectType(ObjectIdentity(SNMP_OID_SYSDESCR)),
            ObjectType(ObjectIdentity(SNMP_OID_SYSUPTIME)),
            ObjectType(ObjectIdentity(SNMP_OID_SYSCONTACT)),
            ObjectType(ObjectIdentity(SNMP_OID_SYSLOCATION)),
            lookupMib=False,  # Skip MIB resolution on response
        )
        errorIndication, errorStatus, errorIndex, varBinds = await _result
        t_elapsed = time.monotonic() - t_start

        if errorIndication:
            logger.error(f"SNMP FAIL {device_ip} ({t_elapsed:.1f}s) {errorIndication}")
            return None
        elif errorStatus:
            logger.error(f"SNMP FAIL {device_ip} ({t_elapsed:.1f}s) status={errorStatus.prettyPrint()}")
            return None
        else:
            logger.debug(f"SNMP OK {device_ip} ({t_elapsed:.1f}s)")
            result = {}
            sys_field_map = {
                SNMP_OID_SYSNAME: "sys_name",
                SNMP_OID_SYSDESCR: "sys_descr",
                SNMP_OID_SYSCONTACT: "sys_contact",
                SNMP_OID_SYSLOCATION: "sys_location",
            }
            for varBind in varBinds:
                oid = varBind[0].prettyPrint()
                val = varBind[1]
                if _is_snmp_exception(val):
                    continue
                val_str = _snmp_value_to_str(val)
                field = sys_field_map.get(oid)
                if field:
                    result[field] = val_str
                elif oid == SNMP_OID_SYSUPTIME:
                    ticks = _safe_int(val_str)
                    if ticks is None:
                        result["sys_uptime"] = val_str
                    else:
                        seconds = ticks / 100.0
                        m, s = divmod(seconds, 60)
                        h, m = divmod(m, 60)
                        d, h = divmod(h, 24)
                        result["sys_uptime"] = f"{int(d)}d {int(h):02d}:{int(m):02d}:{int(s):02d}"

            # ── Base OIDs for ALL SNMP devices ──
            extra_oids = [
                SNMP_OID_IFNUMBER,
                SNMP_OID_ENTPHYSICAL_SERIALNUM,
                SNMP_OID_ENTPHYSICAL_MODELNAME,
                SNMP_OID_ENTPHYSICAL_NAME,
            ]

            # ── Type-specific OIDs ──
            device_type_clean = (device_type or "").lower()
            is_switch = device_type_clean in ["switch", "router", "gateway", "firewall"]
            is_wlc = device_type_clean in ["wireless controller (wlc)", "controller", "access point"] or (device_name and "WLC" in str(device_name).upper())
            is_ups = device_type_clean == "ups"
            is_printer = device_type_clean == "printer"
            is_server = device_type_clean in ["server", "virtual machine", "hypervisor", "storage/nas", "database"]

            if is_switch:
                extra_oids.extend([
                    SNMP_OID_CISCO_CPU_5MIN,
                    SNMP_OID_CISCO_MEM_USED,
                    SNMP_OID_CISCO_MEM_FREE,
                    SNMP_OID_CISCO_TEMP,
                ])

            wlc_vendor = None
            if is_wlc:
                wlc_vendor = _detect_wlc_vendor(result.get("sys_descr"), result.get("sys_name"))
                if wlc_vendor in (None, "cisco"):
                    extra_oids.extend([
                        SNMP_OID_WLC_CLIENT_COUNT,
                        SNMP_OID_WLC_AP_COUNT,
                        SNMP_OID_WLC_AP_COUNT_9800,
                    ])
                if wlc_vendor in (None, "aruba"):
                    extra_oids.extend([
                        SNMP_OID_WLC_AP_COUNT_ARUBA_WLAN,
                        SNMP_OID_WLC_CLIENT_COUNT_ARUBA_WLAN,
                        SNMP_OID_WLC_AP_COUNT_ARUBA_SWITCH,
                        SNMP_OID_WLC_CLIENT_COUNT_ARUBA_SWITCH,
                    ])

            if is_ups:
                extra_oids.extend([
                    SNMP_OID_UPS_BATTERY_STATUS,
                    SNMP_OID_UPS_BATTERY_CHARGE,
                ])

            if is_printer:
                extra_oids.extend([
                    SNMP_OID_PRINTER_TONER,
                    SNMP_OID_PRINTER_PAGES,
                    SNMP_OID_PRINTER_NAME,
                ])

            if is_server:
                extra_oids.extend([
                    SNMP_OID_SERVER_CPU_LOAD,
                    SNMP_OID_SERVER_STORAGE_TOTAL,
                    SNMP_OID_SERVER_STORAGE_USED,
                    SNMP_OID_SERVER_STORAGE_ALLOC_UNIT,
                ])

            extra_indication = None
            if extra_oids:
                e_Binds, transport_failed = await _fetch_extra_varbinds(
                    engine, auth_data, device_ip, extra_oids,
                )
                if transport_failed:
                    extra_indication = "transport_error"
                if e_Binds:
                    wlc_ap_oids = {
                        SNMP_OID_WLC_AP_COUNT,
                        SNMP_OID_WLC_AP_COUNT_9800,
                        SNMP_OID_WLC_AP_COUNT_ARUBA_WLAN,
                        SNMP_OID_WLC_AP_COUNT_ARUBA_SWITCH,
                    }
                    wlc_client_oids = {
                        SNMP_OID_WLC_CLIENT_COUNT,
                        SNMP_OID_WLC_CLIENT_COUNT_ARUBA_WLAN,
                        SNMP_OID_WLC_CLIENT_COUNT_ARUBA_SWITCH,
                    }
                    custom_data = {}
                    storage_total_raw = None
                    storage_used_raw = None
                    storage_alloc_unit = None
                    for varBind in e_Binds:
                        oid = varBind[0].prettyPrint()
                        val = varBind[1]
                        if _is_snmp_exception(val):
                            logger.debug(f"SNMP OID skipped for {device_ip}: {oid} = {val.__class__.__name__}")
                            continue
                        val_str = _snmp_value_to_str(val)

                        # ── Base OIDs ──
                        if oid == SNMP_OID_IFNUMBER:
                            custom_data['Interfaces'] = val_str
                        elif oid == SNMP_OID_ENTPHYSICAL_SERIALNUM:
                            result['serial_number'] = val_str
                        elif oid == SNMP_OID_ENTPHYSICAL_MODELNAME:
                            custom_data['Model Name'] = val_str
                        elif oid == SNMP_OID_ENTPHYSICAL_NAME:
                            custom_data['Chassis Name'] = val_str
                        # ── WLC scalars ──
                        elif oid in wlc_client_oids:
                            if "client_count" not in result:
                                count = _safe_int(val_str)
                                if count is not None:
                                    result['client_count'] = count
                                else:
                                    logger.debug(f"SNMP parse client_count for {device_ip}: {val_str!r} (oid {oid})")
                        elif oid in wlc_ap_oids:
                            if "ap_count" not in result:
                                count = _safe_int(val_str)
                                if count is not None:
                                    result['ap_count'] = count
                                else:
                                    logger.debug(f"SNMP parse ap_count for {device_ip}: {val_str!r} (oid {oid})")
                        # ── Switch/router (Cisco) ──
                        elif oid == SNMP_OID_CISCO_CPU_5MIN:
                            custom_data['CPU 5min %'] = val_str
                        elif oid == SNMP_OID_CISCO_MEM_USED:
                            custom_data['Mem Used'] = val_str
                        elif oid == SNMP_OID_CISCO_MEM_FREE:
                            custom_data['Mem Free'] = val_str
                        elif oid == SNMP_OID_CISCO_TEMP:
                            custom_data['Temperature'] = val_str
                        # ── UPS ──
                        elif oid == SNMP_OID_UPS_BATTERY_STATUS:
                            status_map = {'1': 'Unknown', '2': 'Normal', '3': 'Low', '4': 'Depleted'}
                            custom_data['Battery Status'] = status_map.get(val_str, f"Code {val_str}")
                        elif oid == SNMP_OID_UPS_BATTERY_CHARGE:
                            custom_data['Battery Level'] = f"{val_str}%"
                        # ── Printer ──
                        elif oid == SNMP_OID_PRINTER_TONER:
                            custom_data['Toner Level'] = f"{val_str}%"
                        elif oid == SNMP_OID_PRINTER_PAGES:
                            custom_data['Pages Printed'] = val_str
                        elif oid == SNMP_OID_PRINTER_NAME:
                            custom_data['Printer Name'] = val_str
                        # ── Server ──
                        elif oid == SNMP_OID_SERVER_CPU_LOAD:
                            custom_data['CPU Load %'] = f"{val_str}%"
                        elif oid == SNMP_OID_SERVER_STORAGE_TOTAL:
                            storage_total_raw = val_str
                        elif oid == SNMP_OID_SERVER_STORAGE_USED:
                            storage_used_raw = val_str
                        elif oid == SNMP_OID_SERVER_STORAGE_ALLOC_UNIT:
                            storage_alloc_unit = _safe_int(val_str)
                        else:
                            logger.debug(f"SNMP unmatched OID for {device_ip}: {oid}")

                    # hrStorageSize/hrStorageUsed are counts of allocation units.
                    # Convert to bytes when the allocation unit is available.
                    if storage_total_raw is not None:
                        custom_data['Storage Total'] = _format_storage_value(storage_total_raw, storage_alloc_unit)
                    if storage_used_raw is not None:
                        custom_data['Storage Used'] = _format_storage_value(storage_used_raw, storage_alloc_unit)

                    if custom_data:
                        result['custom_data'] = json.dumps(custom_data)

            # WLC fallbacks when scalar counts are absent.
            # Skip if the extra GET got no SNMP response at all.
            if is_wlc and not extra_indication:
                if "client_count" not in result:
                    if wlc_vendor in (None, "cisco"):
                        walked_count = await _walk_wlc_client_count(engine, auth_data, device_ip)
                        if walked_count is not None:
                            result['client_count'] = walked_count
                    if "client_count" not in result and wlc_vendor in (None, "aruba"):
                        iap_clients = await _walk_wlc_table_count(
                            engine, auth_data, device_ip, SNMP_OID_WLC_ARUBA_IAP_CLIENT_NAME,
                        )
                        if iap_clients is not None:
                            result['client_count'] = iap_clients
                if "ap_count" not in result:
                    if wlc_vendor in (None, "cisco"):
                        cisco_aps = await _walk_wlc_table_count(
                            engine, auth_data, device_ip, SNMP_OID_WLC_CISCO_AP_STATUS,
                            match_value=_is_ap_associated_status,
                        )
                        if cisco_aps is not None:
                            result['ap_count'] = cisco_aps
                    if "ap_count" not in result and wlc_vendor in (None, "aruba"):
                        iap_aps = await _walk_wlc_table_count(
                            engine, auth_data, device_ip, SNMP_OID_WLC_ARUBA_IAP_AP_NAME,
                        )
                        if iap_aps is not None:
                            result['ap_count'] = iap_aps

            return result
    except Exception as e:
        logger.error(f"SNMP Exception for {device_ip}: {e}", exc_info=True)
        return None
