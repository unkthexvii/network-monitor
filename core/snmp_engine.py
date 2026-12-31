from __future__ import annotations
import asyncio
import ipaddress
import logging
import json
import re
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
# ── Per-AP tables (Import APs from WLC / on-demand AP client counts) ──
# Cisco AireOS: AIRESPACE-WIRELESS-MIB bsnAPTable (entry 2.2.1.1, indexed by
# bsnAPDot3MacAddress = radio/base MAC) and bsnAPIfLoadParametersTable
# (entry 2.2.13.1, index MAC + slot; bsnAPIfLoadParametersTable ::= { bsnAP 13 }).
# The row index is the controller lookup key; bsnAPEthernetMacAddress is the
# AP's wired Ethernet MAC (a separate column, entry .33).
SNMP_OID_AIREOS_AP_NAME = "1.3.6.1.4.1.14179.2.2.1.1.3"
SNMP_OID_AIREOS_AP_OPER_STATUS = SNMP_OID_WLC_CISCO_AP_STATUS  # ...2.2.1.1.6
SNMP_OID_AIREOS_AP_MODEL = "1.3.6.1.4.1.14179.2.2.1.1.16"
SNMP_OID_AIREOS_AP_SERIAL = "1.3.6.1.4.1.14179.2.2.1.1.17"
SNMP_OID_AIREOS_AP_IP = "1.3.6.1.4.1.14179.2.2.1.1.19"
SNMP_OID_AIREOS_AP_ETHERNET_MAC = "1.3.6.1.4.1.14179.2.2.1.1.33"
SNMP_OID_AIREOS_AP_LOAD_CLIENTS = "1.3.6.1.4.1.14179.2.2.13.1.4"
# bsnAPGroupVlanName (bsnAPEntry 30): AP group name; empty means no override.
SNMP_OID_AIREOS_AP_GROUP = "1.3.6.1.4.1.14179.2.2.1.1.30"
# AireOS has no AP uptime in AIRESPACE-WIRELESS-MIB, but some controllers
# expose CISCO-LWAPP-AP-MIB cLApUpTime (indexed by the AP radio MAC); older
# or unsupported agents simply return no rows for this column.
SNMP_OID_AIREOS_AP_UPTIME = "1.3.6.1.4.1.9.9.513.1.1.1.1.6"
# Cisco Catalyst 9800 (IOS-XE): CISCO-LWAPP-AP-MIB cLApTable (entry 9.9.513.1.1.1.1)
# and cLApExtTable (entry 9.9.513.1.1.10.1). cLApTable is indexed by
# cLApSysMacAddress (radio MAC); cLApIfMacAddress is the AP Ethernet MAC.
SNMP_OID_IOSXE_AP_NAME = "1.3.6.1.4.1.9.9.513.1.1.1.1.5"
SNMP_OID_IOSXE_AP_IF_MAC = "1.3.6.1.4.1.9.9.513.1.1.1.1.2"
SNMP_OID_IOSXE_AP_ACTIVE_CLIENTS = "1.3.6.1.4.1.9.9.513.1.1.1.1.72"
SNMP_OID_IOSXE_AP_INET_TYPE = "1.3.6.1.4.1.9.9.513.1.1.10.1.3"
SNMP_OID_IOSXE_AP_INET_ADDR = "1.3.6.1.4.1.9.9.513.1.1.10.1.4"
# cLApUpTime (cLApEntry 6): TimeTicks since the AP rebooted. Absent on older
# IOS-XE releases (graceful no-rows result).
SNMP_OID_IOSXE_AP_UPTIME = "1.3.6.1.4.1.9.9.513.1.1.1.1.6"
# cLApSiteTagName (cLApEntry 104): site tag name, the 9800 equivalent of an
# AireOS AP group. Not exposed by older IOS-XE releases.
SNMP_OID_IOSXE_AP_GROUP = "1.3.6.1.4.1.9.9.513.1.1.1.1.104"
# Cisco AireOS mobile-station (client) table: AIRESPACE-WIRELESS-MIB
# bsnMobileStationTable (bsnEss 4 = 1.3.6.1.4.1.14179.2.1.4), indexed by client
# MAC (bsnMobileStationMacAddress). bsnMobileStationAPMacAddr names the radio
# MAC of the AP the client is associated with.
SNMP_OID_AIREOS_CLIENT_IP = "1.3.6.1.4.1.14179.2.1.4.1.2"
SNMP_OID_AIREOS_CLIENT_USERNAME = "1.3.6.1.4.1.14179.2.1.4.1.3"
SNMP_OID_AIREOS_CLIENT_AP_MAC = "1.3.6.1.4.1.14179.2.1.4.1.4"
SNMP_OID_AIREOS_CLIENT_SSID = "1.3.6.1.4.1.14179.2.1.4.1.7"
# Cisco Catalyst 9800 (IOS-XE): CISCO-LWAPP-DOT11-CLIENT-MIB cldcClientTable
# (1.3.6.1.4.1.9.9.599.1.3.1), indexed by client MAC
# (cldcClientMacAddress); cldcApMacAddress holds the AP radio MAC.
SNMP_OID_IOSXE_CLIENT_AP_MAC = "1.3.6.1.4.1.9.9.599.1.3.1.1.8"
SNMP_OID_IOSXE_CLIENT_IP = "1.3.6.1.4.1.9.9.599.1.3.1.1.10"
SNMP_OID_IOSXE_CLIENT_USERNAME = "1.3.6.1.4.1.9.9.599.1.3.1.1.27"
SNMP_OID_IOSXE_CLIENT_SSID = "1.3.6.1.4.1.9.9.599.1.3.1.1.28"
# Cisco WLC AP CDP cache: CISCO-LWAPP-CDP-MIB clcCdpApCacheTable
# (1.3.6.1.4.1.9.9.623.1.3.1.1), indexed by cLApSysMacAddress + device index.
# Used on demand for AP detail; unsupported controllers/agents simply return
# no rows for these columns.
SNMP_OID_CDP_AP_CACHE_LOCAL_INTERFACE = "1.3.6.1.4.1.9.9.623.1.3.1.1.5"
SNMP_OID_CDP_AP_CACHE_NEIGH_NAME = "1.3.6.1.4.1.9.9.623.1.3.1.1.6"
SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR_TYPE = "1.3.6.1.4.1.9.9.623.1.3.1.1.7"
SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR = "1.3.6.1.4.1.9.9.623.1.3.1.1.8"
SNMP_OID_CDP_AP_CACHE_NEIGH_INTERFACE = "1.3.6.1.4.1.9.9.623.1.3.1.1.9"
SNMP_OID_CDP_AP_CACHE_NEIGH_VERSION = "1.3.6.1.4.1.9.9.623.1.3.1.1.10"
SNMP_OID_CDP_AP_CACHE_PLATFORM = "1.3.6.1.4.1.9.9.623.1.3.1.1.12"
# ArubaOS controller: WLSX-WLAN-MIB wlsxWlanAPTable (entry 5.2.1.4.1) and
# wlsxWlanRadioTable (entry 5.2.1.5.1, index MAC + radio number).
SNMP_OID_ARUBAOS_AP_IP = "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.2"
SNMP_OID_ARUBAOS_AP_NAME = "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.3"
SNMP_OID_ARUBAOS_AP_GROUP = "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.4"
SNMP_OID_ARUBAOS_AP_SERIAL = "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.6"
SNMP_OID_ARUBAOS_AP_UPTIME = "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.12"
SNMP_OID_ARUBAOS_AP_MODEL_NAME = "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.13"
SNMP_OID_ARUBAOS_AP_STATUS = "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.19"
SNMP_OID_ARUBAOS_AP_RADIO_CLIENTS = "1.3.6.1.4.1.14823.2.2.1.5.2.1.5.1.7"
# Aruba Instant: AI-AP-MIB aiAccessPointTable (entry 2.3.3.1.2.1.1) and
# aiRadioTable (entry 2.3.3.1.2.2.1, index MAC + radio index).
SNMP_OID_ARUBA_IAP_AP_IP = "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.3"
SNMP_OID_ARUBA_IAP_AP_SERIAL = "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.4"
SNMP_OID_ARUBA_IAP_AP_MODEL_NAME = "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.6"
SNMP_OID_ARUBA_IAP_AP_UPTIME = "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.9"
SNMP_OID_ARUBA_IAP_AP_STATUS = "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.11"
SNMP_OID_ARUBA_IAP_RADIO_CLIENTS = "1.3.6.1.4.1.14823.2.3.3.1.2.2.1.21"
# Standard IEEE 802.1AB LLDP-MIB (vendor neutral: switches, routers,
# controllers, APs and servers with an LLDP agent). The remote table is
# indexed by lldpRemTimeMark + lldpRemLocalPortNum + lldpRemIndex; the
# management-address table extends that index with the address subtype and
# address octets so a neighbor's IPv4/IPv6 address can be derived from the OID.
SNMP_OID_LLDP_LOC_CHASSIS_ID = "1.0.8802.1.1.2.1.3.2.0"
SNMP_OID_LLDP_LOC_PORT_ID_SUBTYPE = "1.0.8802.1.1.2.1.3.7.1.2"
SNMP_OID_LLDP_LOC_PORT_ID = "1.0.8802.1.1.2.1.3.7.1.3"
SNMP_OID_LLDP_LOC_PORT_DESC = "1.0.8802.1.1.2.1.3.7.1.4"
SNMP_OID_LLDP_REM_CHASSIS_ID_SUBTYPE = "1.0.8802.1.1.2.1.4.1.1.4"
SNMP_OID_LLDP_REM_CHASSIS_ID = "1.0.8802.1.1.2.1.4.1.1.5"
SNMP_OID_LLDP_REM_PORT_ID_SUBTYPE = "1.0.8802.1.1.2.1.4.1.1.6"
SNMP_OID_LLDP_REM_PORT_ID = "1.0.8802.1.1.2.1.4.1.1.7"
SNMP_OID_LLDP_REM_PORT_DESC = "1.0.8802.1.1.2.1.4.1.1.8"
SNMP_OID_LLDP_REM_SYS_NAME = "1.0.8802.1.1.2.1.4.1.1.9"
SNMP_OID_LLDP_REM_SYS_DESC = "1.0.8802.1.1.2.1.4.1.1.10"
# lldpRemManAddrTable column .1 (lldpRemManAddrIfSubtype): walked only to
# enumerate row indexes, which carry the remote management address.
SNMP_OID_LLDP_REM_MAN_ADDR_IF_SUBTYPE = "1.0.8802.1.1.2.1.4.2.1.1"
# Standard bridge MIBs (vendor neutral: switches/bridges) for the on-demand
# switch port MAC table. Q-BRIDGE-MIB (per-VLAN FDB) is tried first, BRIDGE-MIB
# is the fallback for agents without Q-BRIDGE.
# dot1dBaseNumPorts.0: present when BRIDGE-MIB is implemented.
SNMP_OID_DOT1D_BASE_NUM_PORTS = "1.3.6.1.2.1.17.1.2.0"
# dot1dBasePortTable column 2 (dot1dBasePortIfIndex): dot1dBasePort -> ifIndex.
SNMP_OID_DOT1D_BASE_PORT_IFINDEX = "1.3.6.1.2.1.17.1.4.1.2"
# Q-BRIDGE-MIB dot1qTpFdbTable column 2 (dot1qTpFdbPort); index is
# dot1qFdbId + 6-octet MAC. The value is a dot1dBasePort number.
SNMP_OID_DOT1Q_TP_FDB_PORT = "1.3.6.1.2.1.17.7.1.2.2.1.2"
# BRIDGE-MIB dot1dTpFdbTable column 2 (dot1dTpFdbPort); index is 6-octet MAC.
SNMP_OID_DOT1D_TP_FDB_PORT = "1.3.6.1.2.1.17.4.3.1.2"
# IF-MIB interface description/name/alias/operational status, keyed by ifIndex.
SNMP_OID_IF_DESCR = "1.3.6.1.2.1.2.2.1.2"
SNMP_OID_IF_OPER_STATUS = "1.3.6.1.2.1.2.2.1.8"
SNMP_OID_IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"
SNMP_OID_IF_ALIAS = "1.3.6.1.2.1.31.1.1.1.18"
# IP-MIB ipNetToMediaTable column 2 (ipNetToMediaPhysAddress): ARP cache,
# index ifIndex + 4-octet IPv4 address, used to add IPs to learned MACs.
SNMP_OID_IP_NET_TO_MEDIA_PHYS_ADDRESS = "1.3.6.1.2.1.4.22.1.2"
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
SNMP_MAX_LLDP_ROWS = 1024
SNMP_MAX_FDB_ROWS = 4096
SNMP_MAX_ARP_ROWS = 2048
SNMP_SWITCH_PORT_MAX_MACS = 128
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


class WlcSnmpError(Exception):
    """User-facing error raised when an on-demand WLC SNMP query fails."""


class LldpSnmpError(Exception):
    """User-facing error raised when an on-demand LLDP SNMP query fails."""


class SwitchPortsSnmpError(Exception):
    """User-facing error raised when an on-demand bridge FDB query fails."""


def normalize_mac_address(value):
    """Normalize a MAC address to uppercase colon form (AA:BB:CC:DD:EE:FF).

    Accepts colon/dash/dot separated hex, bare 12-digit hex, and the dotted
    decimal form used in SNMP table indexes. Returns None when invalid.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if "." in text:
        parts = text.split(".")
        if len(parts) == 6 and all(part.isdigit() for part in parts):
            octets = [int(part) for part in parts]
            if all(0 <= octet <= 255 for octet in octets):
                return ":".join(f"{octet:02X}" for octet in octets)
            return None
    if not re.fullmatch(r"[0-9A-Fa-f:.\-]+", text):
        return None
    hex_digits = re.sub(r"[^0-9A-Fa-f]", "", text)
    if len(hex_digits) != 12:
        return None
    return ":".join(hex_digits[i:i + 2].upper() for i in range(0, 12, 2))


def _snmp_mac_to_str(value):
    """Format an SNMP MacAddress value as AA:BB:CC:DD:EE:FF, or None.

    PySNMP MacAddress.prettyPrint() returns colon-separated hex, while a plain
    OctetString may print as 0x...; fall back to the raw six octets in that
    case. All-zero MACs are rejected as "not reported".
    """
    if value is None:
        return None
    try:
        text = str(value.prettyPrint()).strip()
    except Exception:
        text = str(value).strip()
    norm = normalize_mac_address(text)
    if norm and norm != "00:00:00:00:00:00":
        return norm
    as_octets = getattr(value, "asOctets", None)
    if callable(as_octets):
        try:
            raw = bytes(as_octets())
        except Exception:
            raw = None
        if raw is not None and len(raw) == 6:
            norm = normalize_mac_address(raw.hex())
            if norm and norm != "00:00:00:00:00:00":
                return norm
    return None


def _mac_from_suffix(suffix):
    """Derive a normalized MAC from the leading 6 octets of an SNMP OID index."""
    if not suffix or len(suffix) < 6:
        return None
    octets = suffix[:6]
    if any(not (0 <= int(octet) <= 255) for octet in octets):
        return None
    return ":".join(f"{int(octet):02X}" for octet in octets)


def _mac_to_index_suffix(mac):
    """Dotted-decimal OID index suffix for a normalized or raw MAC string."""
    norm = normalize_mac_address(mac)
    if not norm:
        return None
    return ".".join(str(int(part, 16)) for part in norm.split(":"))


def _is_ipv4_text(text):
    parts = text.split(".")
    if len(parts) != 4:
        return False
    return all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def _snmp_ip_to_str(value):
    """Format an SNMP IpAddress / InetAddress value as dotted-quad IPv4, or None.

    _snmp_value_to_str() is unsuitable here: PySNMP IpAddress subclasses
    OctetString, so decoding its raw 4 octets as text would produce garbage.
    """
    text = ""
    try:
        text = str(value.prettyPrint()).strip()
    except Exception:
        text = ""
    if _is_ipv4_text(text):
        return text
    as_octets = getattr(value, "asOctets", None)
    if callable(as_octets):
        try:
            raw = bytes(as_octets())
        except Exception:
            raw = None
        if raw is not None and len(raw) == 4:
            return ".".join(str(b) for b in raw)
    return None


def _clean_ap_ip(ip_address):
    if not ip_address or ip_address == "0.0.0.0":
        return None
    return ip_address


def _snmp_int_value(value):
    if value is None:
        return None
    return _safe_int(_snmp_value_to_str(value))


def _text_or_none(value):
    if value is None:
        return None
    text = _snmp_value_to_str(value).strip()
    return text or None


def _format_ticks_uptime(value):
    """Format an SNMP TimeTicks value (hundredths of a second) as Xd HH:MM:SS."""
    ticks = _snmp_int_value(value)
    if ticks is None or ticks < 0:
        return None
    seconds = ticks // 100
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}:{minutes:02d}:{seconds:02d}"


def _rows_to_map(rows):
    return {suffix: val for suffix, val in rows}


def _text_values_by_mac(rows):
    """Map normalized row-index MACs to non-empty text values in a column."""
    result = {}
    for suffix, val in rows:
        mac = _mac_from_suffix(suffix)
        text = _text_or_none(val)
        if mac and text:
            result[mac] = text
    return result


def _uptimes_by_mac(rows):
    """Map normalized row-index MACs to formatted TimeTicks uptime strings."""
    result = {}
    for suffix, val in rows:
        mac = _mac_from_suffix(suffix)
        uptime = _format_ticks_uptime(val)
        if mac and uptime:
            result[mac] = uptime
    return result


def _sum_clients_by_mac(rows):
    """Sum client-count rows into per-AP totals keyed by normalized MAC.

    Works for per-radio tables (index MAC + radio, summed per AP) and for
    single-row-per-AP columns. APs without any client row are absent so
    callers can distinguish "unavailable" from a real zero.
    """
    totals = {}
    for suffix, val in rows:
        mac = _mac_from_suffix(suffix)
        count = _snmp_int_value(val)
        if not mac or count is None or count < 0:
            continue
        totals[mac] = totals.get(mac, 0) + count
    return totals


def _is_ap_up_status(val_str) -> bool:
    """True for Aruba AP status values meaning up(1)."""
    text = str(val_str).strip().lower()
    return text == "1" or text == "up" or text.startswith("up(")


def _mac_values_by_mac(rows):
    """Map normalized row-index MACs to normalized MAC values in a column."""
    result = {}
    for suffix, val in rows:
        mac = _mac_from_suffix(suffix)
        value_mac = _snmp_mac_to_str(val)
        if mac and value_mac:
            result[mac] = value_mac
    return result


def _make_ap_record(mac, name, ip_address, model, serial_number, client_count,
                    ethernet_mac=None, ap_group=None, ap_uptime=None):
    return {
        "mac": mac,
        "ethernet_mac": ethernet_mac,
        "name": (name or mac).strip(),
        "ip_address": _clean_ap_ip(ip_address),
        "model": (model or "").strip() or None,
        "serial_number": (serial_number or "").strip() or None,
        "client_count": client_count,
        "ap_group": (ap_group or "").strip() or None,
        "ap_uptime": ap_uptime,
    }


def _build_ap_records(primary_rows, ip_map, model_map, serial_map, clients_by_mac,
                      status_map=None, status_check=None, ethernet_by_mac=None,
                      mac_is_ethernet=False, group_by_mac=None, uptime_by_mac=None,
                      include_inactive=False):
    """Build AP dicts from walked table columns.

    primary_rows enumerates the table via a readable column; its OID index
    suffix is the controller lookup MAC (radio/base MAC on Cisco, Ethernet
    MAC on Aruba). The AP's wired Ethernet MAC comes from a separate column on
    Cisco controllers; on Aruba the table index itself is the Ethernet MAC.
    Down/disassociated APs are dropped unless include_inactive is set (used
    when refreshing one already-linked AP so a down AP still resolves).
    """
    aps = []
    for suffix, raw_name in primary_rows:
        mac = _mac_from_suffix(suffix)
        if not mac:
            continue
        if not include_inactive and status_map is not None and status_check is not None:
            raw_status = status_map.get(suffix)
            if raw_status is not None:
                status_text = _snmp_value_to_str(raw_status).strip()
                if status_text and not status_check(status_text):
                    continue
        raw_ip = ip_map.get(suffix) if ip_map else None
        if mac_is_ethernet:
            ethernet_mac = mac
        else:
            ethernet_mac = (ethernet_by_mac or {}).get(mac)
        aps.append(_make_ap_record(
            mac=mac,
            ethernet_mac=ethernet_mac,
            name=_text_or_none(raw_name),
            ip_address=_snmp_ip_to_str(raw_ip) if raw_ip is not None else None,
            model=_text_or_none(model_map.get(suffix)) if model_map else None,
            serial_number=_text_or_none(serial_map.get(suffix)) if serial_map else None,
            client_count=clients_by_mac.get(mac),
            ap_group=(group_by_mac or {}).get(mac),
            ap_uptime=(uptime_by_mac or {}).get(mac),
        ))
    return aps


def _build_snmp_auth_data(device_ip, snmp_version, community=None, v3_user=None, v3_auth=None, v3_priv=None):
    """Build PySNMP auth data for v2c/v3, or None when credentials are incomplete."""
    if snmp_version == "v2c" and community:
        return CommunityData(community, mpModel=1)
    if snmp_version == "v3" and v3_user:
        auth_proto = usmHMACSHAAuthProtocol if v3_auth else None
        priv_proto = usmAesCfb128Protocol if v3_priv else None
        return UsmUserData(
            userName=v3_user,
            authKey=v3_auth if v3_auth else None,
            privKey=v3_priv if v3_priv else None,
            authProtocol=auth_proto,
            privProtocol=priv_proto,
        )
    logger.warning(f"SNMP SKIP {device_ip}: snmp_version={snmp_version} community={'SET' if community else 'EMPTY'}")
    return None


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


def _detect_wlc_platform(sys_descr, sys_name=None):
    """Hint which per-AP SNMP table family a controller is likely to expose."""
    text = f"{sys_descr or ''} {sys_name or ''}".lower()
    if "aruba" in text:
        if any(token in text for token in ("instant", "iap-", "iap ", "iap_")):
            return "aruba_instant"
        return "arubaos"
    if any(token in text for token in ("aireos", "airespace", "cisco controller")):
        return "aireos"
    if any(token in text for token in ("ios xe", "ios-xe", "ios software", "c9800", "9800", "catalyst")):
        return "iosxe"
    return None


def _is_ap_associated_status(val_str) -> bool:
    """True for bsnAPOperationStatus values meaning 'associated' (1)."""
    text = str(val_str).strip().lower()
    return text == "1" or text == "associated" or text.startswith("associated(")


async def _walk_snmp_column(engine, auth_data, device_ip, column,
                            max_rows=SNMP_MAX_WLC_TABLE_ROWS, start_suffix=None,
                            raise_errors=False):
    """Walk one SNMP table column via GETBULK.

    Returns a list of (index_suffix_tuple, raw_value) pairs, where the index
    suffix is the OID portion after the column OID. Stops when the walk leaves
    the column, hits an SNMP exception/transport error, or reaches max_rows.
    With raise_errors=True transport errors are re-raised instead of returning
    the rows collected so far (callers that must distinguish "no rows" from
    "device stopped answering").

    start_suffix optionally scopes the walk to one index sub-tree: the first
    GETBULK starts at ``column.<start_suffix>`` and the walk stops as soon as
    the agent moves past rows whose index starts with that prefix (used to
    read one AP's rows instead of walking the whole table).
    """
    prefix = column + "."
    start_suffix_text = str(start_suffix).strip(".") if start_suffix else ""
    start_tuple = None
    if start_suffix_text:
        current_oid = prefix + start_suffix_text
        try:
            start_tuple = tuple(int(part) for part in start_suffix_text.split("."))
        except ValueError:
            return []
    else:
        current_oid = column
    current_tuple = _oid_tuple(current_oid)
    rows = []
    try:
        target = UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES)
        while len(rows) < max_rows:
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
            if errorIndication or errorStatus:
                if raise_errors:
                    if errorIndication:
                        if isinstance(errorIndication, BaseException):
                            raise errorIndication
                        raise RuntimeError(str(errorIndication))
                    status_text = getattr(errorStatus, "prettyPrint", lambda: str(errorStatus))()
                    # noSuchName means "this column does not exist" (end of
                    # table); any other error is a real failure.
                    if not str(status_text).strip().lower().startswith("nosuchname"):
                        raise RuntimeError(f"SNMP error {status_text}")
                break
            if not var_bind_table:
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
                if not oid.startswith(prefix):
                    done = True
                    break
                suffix_text = oid[len(prefix):]
                try:
                    suffix = tuple(int(part) for part in suffix_text.split("."))
                except ValueError:
                    done = True
                    break
                oid_tuple = _oid_tuple(oid)
                if (not suffix or oid_tuple is None or current_tuple is None
                        or oid_tuple <= current_tuple):
                    done = True
                    break
                if start_tuple is not None and suffix[:len(start_tuple)] != start_tuple:
                    # Left the requested index prefix: later rows belong to
                    # other table entries, so stop instead of walking them.
                    done = True
                    break
                rows.append((suffix, val))
                current_oid = oid
                current_tuple = oid_tuple
                if len(rows) >= max_rows:
                    done = True
                    break
            if done:
                break
    except Exception as e:
        if raise_errors:
            raise
        logger.debug(f"SNMP WLC column walk failed for {device_ip} ({column}): {e}")
    return rows


async def _walk_wlc_table_count(engine, auth_data, device_ip, column,
                                match_value=None, max_rows=SNMP_MAX_WLC_TABLE_ROWS):
    """Count table rows in a WLC column using GETBULK, stopping at column end.

    Returns the row count (or matching-row count when match_value is given),
    or None when the column produced no rows / could not be read.
    """
    rows = await _walk_snmp_column(engine, auth_data, device_ip, column, max_rows=max_rows)
    if not rows:
        return None
    if match_value is None:
        return len(rows)
    return sum(1 for _suffix, val in rows if match_value(_snmp_value_to_str(val)))


# ── Per-AP table readers (Import APs from WLC / on-demand AP client counts) ──
# Each builder returns a list of AP dicts, or None when its primary table
# column did not respond (so the next controller family can be tried).

async def _fetch_wlc_aps_aireos(engine, auth_data, device_ip, include_inactive=False):
    """Cisco AireOS: bsnAPTable + bsnAPIfLoadParametersTable."""
    primary = await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_NAME)
    if not primary:
        return None
    ips = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_IP))
    models = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_MODEL))
    serials = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_SERIAL))
    ethernet_macs = _mac_values_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_ETHERNET_MAC)
    )
    statuses = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_OPER_STATUS))
    clients = _sum_clients_by_mac(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_LOAD_CLIENTS))
    groups = _text_values_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_GROUP)
    )
    uptimes = _uptimes_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_AIREOS_AP_UPTIME)
    )
    return _build_ap_records(primary, ips, models, serials, clients,
                             status_map=statuses, status_check=_is_ap_associated_status,
                             ethernet_by_mac=ethernet_macs,
                             group_by_mac=groups, uptime_by_mac=uptimes,
                             include_inactive=include_inactive)


async def _fetch_wlc_aps_iosxe(engine, auth_data, device_ip, include_inactive=False):
    """Cisco Catalyst 9800 (IOS-XE): cLApTable + cLApExtTable."""
    primary = await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_IOSXE_AP_NAME)
    if not primary:
        return None
    raw_types = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_IOSXE_AP_INET_TYPE))
    raw_addrs = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_IOSXE_AP_INET_ADDR))
    ethernet_macs = _mac_values_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_IOSXE_AP_IF_MAC)
    )
    clients = _sum_clients_by_mac(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_IOSXE_AP_ACTIVE_CLIENTS))
    ip_map = {}
    for suffix, raw_addr in raw_addrs.items():
        raw_type = raw_types.get(suffix)
        addr_type = _snmp_int_value(raw_type) if raw_type is not None else None
        # INET-ADDRESS-MIB InetAddressType: ipv4(1), ipv6(2). Unknown types are
        # still passed through; _snmp_ip_to_str rejects anything not 4 bytes.
        if addr_type is None or addr_type == 1:
            ip_map[suffix] = raw_addr
    groups = _text_values_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_IOSXE_AP_GROUP)
    )
    uptimes = _uptimes_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_IOSXE_AP_UPTIME)
    )
    return _build_ap_records(primary, ip_map, None, None, clients,
                             ethernet_by_mac=ethernet_macs,
                             group_by_mac=groups, uptime_by_mac=uptimes)


async def _fetch_wlc_aps_arubaos(engine, auth_data, device_ip, include_inactive=False):
    """ArubaOS controller: wlsxWlanAPTable + wlsxWlanRadioTable."""
    primary = await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_NAME)
    if not primary:
        return None
    ips = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_IP))
    models = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_MODEL_NAME))
    serials = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_SERIAL))
    statuses = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_STATUS))
    clients = _sum_clients_by_mac(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_RADIO_CLIENTS))
    groups = _text_values_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_GROUP)
    )
    uptimes = _uptimes_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBAOS_AP_UPTIME)
    )
    return _build_ap_records(primary, ips, models, serials, clients,
                             status_map=statuses, status_check=_is_ap_up_status,
                             mac_is_ethernet=True,
                             group_by_mac=groups, uptime_by_mac=uptimes,
                             include_inactive=include_inactive)


async def _fetch_wlc_aps_aruba_instant(engine, auth_data, device_ip, include_inactive=False):
    """Aruba Instant: aiAccessPointTable + aiRadioTable."""
    primary = await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_WLC_ARUBA_IAP_AP_NAME)
    if not primary:
        return None
    ips = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBA_IAP_AP_IP))
    models = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBA_IAP_AP_MODEL_NAME))
    serials = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBA_IAP_AP_SERIAL))
    statuses = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBA_IAP_AP_STATUS))
    clients = _sum_clients_by_mac(await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBA_IAP_RADIO_CLIENTS))
    uptimes = _uptimes_by_mac(
        await _walk_snmp_column(engine, auth_data, device_ip, SNMP_OID_ARUBA_IAP_AP_UPTIME)
    )
    return _build_ap_records(primary, ips, models, serials, clients,
                             status_map=statuses, status_check=_is_ap_up_status,
                             mac_is_ethernet=True, uptime_by_mac=uptimes,
                             include_inactive=include_inactive)


def _extract_scalar(var_binds, oid):
    """Return one scalar value from a GET response as text, or None."""
    for var_bind in (var_binds or []):
        if var_bind[0].prettyPrint() == oid and not _is_snmp_exception(var_bind[1]):
            return _snmp_value_to_str(var_bind[1])
    return None


async def _get_wlc_identity(engine, auth_data, device_ip):
    """Return (sys_descr, sys_name) from a WLC using single-OID GETs.

    Older AireOS controllers (e.g. 4400 series) can be unreliable with
    multi-OID GET batches, so probe sysDescr and sysName separately. Failing
    to read sysDescr is fatal; sysName is optional and only a platform hint.
    """
    try:
        _result = await getCmd(
            engine,
            auth_data,
            UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES),
            ContextData(),
            ObjectType(ObjectIdentity(SNMP_OID_SYSDESCR)),
            lookupMib=False,
        )
        errorIndication, errorStatus, _errorIndex, varBinds = await _result
    except Exception as e:
        logger.warning(f"WLC AP SNMP query exception for {device_ip}: {e}")
        raise WlcSnmpError(
            f"WLC did not respond to SNMP ({e}) — check IP, credentials and SNMP access"
        )
    if errorIndication:
        logger.info(f"WLC AP SNMP query failed for {device_ip}: {errorIndication}")
        raise WlcSnmpError(
            f"WLC did not respond to SNMP ({errorIndication}) — check IP, credentials and SNMP access"
        )
    if errorStatus:
        status_text = getattr(errorStatus, "prettyPrint", lambda: str(errorStatus))()
        logger.info(f"WLC AP SNMP query rejected for {device_ip}: {status_text}")
        raise WlcSnmpError(f"WLC rejected the SNMP request ({status_text}) — check credentials and SNMP access")
    sys_descr = _extract_scalar(varBinds, SNMP_OID_SYSDESCR)

    sys_name = None
    try:
        _name_result = await getCmd(
            engine,
            auth_data,
            UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES),
            ContextData(),
            ObjectType(ObjectIdentity(SNMP_OID_SYSNAME)),
            lookupMib=False,
        )
        name_indication, name_status, _name_index, name_binds = await _name_result
        if name_indication or name_status:
            logger.debug(f"WLC AP SNMP sysName query failed for {device_ip}: {name_indication or name_status}")
        else:
            sys_name = _extract_scalar(name_binds, SNMP_OID_SYSNAME)
    except Exception as e:
        logger.debug(f"WLC AP SNMP sysName query exception for {device_ip}: {e}")
    return sys_descr, sys_name


_WLC_AP_BUILDERS = (
    ("aireos", _fetch_wlc_aps_aireos),
    ("iosxe", _fetch_wlc_aps_iosxe),
    ("arubaos", _fetch_wlc_aps_arubaos),
    ("aruba_instant", _fetch_wlc_aps_aruba_instant),
)

# Client tables per platform: (AP radio MAC column, IP, username, SSID).
# Each table is indexed by the client's MAC address.
_WLC_CLIENT_COLUMNS = {
    "aireos": (
        SNMP_OID_AIREOS_CLIENT_AP_MAC,
        SNMP_OID_AIREOS_CLIENT_IP,
        SNMP_OID_AIREOS_CLIENT_USERNAME,
        SNMP_OID_AIREOS_CLIENT_SSID,
    ),
    "iosxe": (
        SNMP_OID_IOSXE_CLIENT_AP_MAC,
        SNMP_OID_IOSXE_CLIENT_IP,
        SNMP_OID_IOSXE_CLIENT_USERNAME,
        SNMP_OID_IOSXE_CLIENT_SSID,
    ),
}


async def _fetch_wlc_clients(engine, auth_data, device_ip, target_mac, platform):
    """List clients associated to one AP on a Cisco WLC.

    target_mac may be a single normalized MAC or an iterable of MACs (the AP's
    controller/radio MAC and, when reported, its Ethernet MAC) so controllers
    that key client rows by either MAC still match. The client table is
    indexed by client MAC; a column identifies the AP MAC. Returns a list of
    {mac, ip_address, username, ssid} sorted by MAC. An absent/empty table
    yields [], so a refresh never fails because the client table is
    unavailable.
    """
    columns = _WLC_CLIENT_COLUMNS.get(platform)
    if not columns:
        return []
    ap_mac_oid, ip_oid, username_oid, ssid_oid = columns

    if isinstance(target_mac, str):
        targets = {target_mac}
    else:
        targets = {mac for mac in (target_mac or []) if mac}
    if not targets:
        return []

    primary = await _walk_snmp_column(engine, auth_data, device_ip, ap_mac_oid)
    matched = []
    for suffix, raw_ap_mac in primary:
        if _snmp_mac_to_str(raw_ap_mac) not in targets:
            continue
        client_mac = _mac_from_suffix(suffix)
        if client_mac:
            matched.append((suffix, client_mac))
    if not matched:
        return []

    ips = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, ip_oid))
    usernames = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, username_oid))
    ssids = _rows_to_map(await _walk_snmp_column(engine, auth_data, device_ip, ssid_oid))

    clients = []
    for suffix, client_mac in matched:
        raw_ip = ips.get(suffix)
        ip_address = _clean_ap_ip(_snmp_ip_to_str(raw_ip)) if raw_ip is not None else None
        clients.append({
            "mac": client_mac,
            "ip_address": ip_address,
            "username": _text_or_none(usernames.get(suffix)),
            "ssid": _text_or_none(ssids.get(suffix)),
        })
    clients.sort(key=lambda item: item["mac"])
    return clients


async def _fetch_wlc_cdp_neighbors(engine, auth_data, device_ip, target_mac=None):
    """Read cached CDP neighbors learned by APs via CISCO-LWAPP-CDP-MIB.

    When target_mac is given only that AP's neighbor rows are read: every
    column walk starts at the AP's radio-MAC index prefix so a large
    controller's cache table is never walked in full. An absent/unsupported
    table yields an empty list, so client-count refreshes never fail just
    because CDP is unavailable.
    """
    target = normalize_mac_address(target_mac) if target_mac else None
    scope = _mac_to_index_suffix(target) if target else None
    if target_mac and not scope:
        return []

    primary = await _walk_snmp_column(
        engine, auth_data, device_ip, SNMP_OID_CDP_AP_CACHE_NEIGH_NAME,
        start_suffix=scope,
    )
    if target:
        primary = [
            (suffix, val) for suffix, val in primary
            if _mac_from_suffix(suffix) == target
        ]
    if not primary:
        return []

    async def _column(oid):
        return _rows_to_map(await _walk_snmp_column(
            engine, auth_data, device_ip, oid, start_suffix=scope,
        ))

    local_interfaces = await _column(SNMP_OID_CDP_AP_CACHE_LOCAL_INTERFACE)
    addr_types = await _column(SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR_TYPE)
    addrs = await _column(SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR)
    ports = await _column(SNMP_OID_CDP_AP_CACHE_NEIGH_INTERFACE)
    platforms = await _column(SNMP_OID_CDP_AP_CACHE_PLATFORM)
    versions = await _column(SNMP_OID_CDP_AP_CACHE_NEIGH_VERSION)

    neighbors = []
    for suffix, raw_name in primary:
        raw_type = addr_types.get(suffix)
        addr_type = _snmp_int_value(raw_type) if raw_type is not None else None
        raw_addr = addrs.get(suffix)
        ip_address = None
        if raw_addr is not None and (addr_type is None or addr_type == 1):
            ip_address = _snmp_ip_to_str(raw_addr)
        local_if = _snmp_int_value(local_interfaces.get(suffix)) if suffix in local_interfaces else None
        neighbors.append({
            "name": _text_or_none(raw_name),
            "ip_address": ip_address,
            "port": _text_or_none(ports.get(suffix)),
            "platform": _text_or_none(platforms.get(suffix)),
            "version": _text_or_none(versions.get(suffix)),
            "local_interface": local_if if local_if and local_if > 0 else None,
        })
    return neighbors


async def _fetch_wlc_aps_with_platform(engine, auth_data, device_ip, include_inactive=False):
    """Probe identity, try controller families, return (platform, ap_list)."""
    sys_descr, sys_name = await _get_wlc_identity(engine, auth_data, device_ip)

    platform = _detect_wlc_platform(sys_descr, sys_name)
    builders = list(_WLC_AP_BUILDERS)
    if platform:
        builders.sort(key=lambda item: 0 if item[0] == platform else 1)

    for name, builder in builders:
        aps = await builder(engine, auth_data, device_ip, include_inactive=include_inactive)
        if aps is not None:
            return name, aps

    raise WlcSnmpError(
        "No supported WLC access-point table responded — check the controller vendor/firmware and SNMP view access"
    )


async def fetch_wlc_access_points(device_ip, snmp_version, community=None, v3_user=None,
                                  v3_auth=None, v3_priv=None, engine=None):
    """Read associated APs (with per-AP client counts, group and uptime) from a WLC.

    Tries the supported controller families in turn, hinting the likely one
    from sysDescr/sysName. Returns a list of AP dicts (empty list is never
    returned; an unreadable/unsupported controller raises WlcSnmpError).
    Per-AP group/uptime are best effort: platforms or firmware that do not
    expose those columns yield None for those fields.
    """
    auth_data = _build_snmp_auth_data(device_ip, snmp_version, community, v3_user, v3_auth, v3_priv)
    if auth_data is None:
        raise WlcSnmpError("SNMP is not enabled or credentials are incomplete")
    if engine is None:
        engine = await get_snmp_engine()

    _platform, aps = await _fetch_wlc_aps_with_platform(engine, auth_data, device_ip)
    return aps


async def fetch_wlc_ap_details(device_ip, snmp_version, ap_mac, community=None,
                               v3_user=None, v3_auth=None, v3_priv=None, engine=None):
    """Fetch one AP's client list/count, group, uptime, Ethernet MAC and CDP neighbors.

    Returns a dict with mac (controller lookup key), ethernet_mac, client_count,
    ap_group, ap_uptime, clients_supported, clients, cdp_supported and
    cdp_neighbors, or None when the controller does not list that AP. Raises
    WlcSnmpError when the controller cannot be queried at all. Client-list and
    CDP details are best-effort and only queried on Cisco controllers.
    """
    target_mac = normalize_mac_address(ap_mac)
    if not target_mac:
        return None
    auth_data = _build_snmp_auth_data(device_ip, snmp_version, community, v3_user, v3_auth, v3_priv)
    if auth_data is None:
        raise WlcSnmpError("SNMP is not enabled or credentials are incomplete")
    if engine is None:
        engine = await get_snmp_engine()

    # include_inactive: a linked AP that is currently down/disassociated is
    # still listed in the controller's AP table and must resolve here rather
    # than failing as "WLC did not report this AP".
    platform, aps = await _fetch_wlc_aps_with_platform(
        engine, auth_data, device_ip, include_inactive=True,
    )
    match = next((ap for ap in aps if ap.get("mac") == target_mac), None)
    if match is None:
        return None

    clients_supported = platform in _WLC_CLIENT_COLUMNS
    clients = []
    if clients_supported:
        # Match the controller lookup MAC and, when the controller reports a
        # separate Ethernet MAC, that too: some agents key the client table by
        # one or the other.
        client_targets = {target_mac}
        ethernet_mac = normalize_mac_address(match.get("ethernet_mac")) if match.get("ethernet_mac") else None
        if ethernet_mac:
            client_targets.add(ethernet_mac)
        clients = await _fetch_wlc_clients(
            engine, auth_data, device_ip, client_targets, platform,
        )

    cdp_supported = platform in ("aireos", "iosxe")
    cdp_neighbors = []
    if cdp_supported:
        cdp_neighbors = await _fetch_wlc_cdp_neighbors(
            engine, auth_data, device_ip, target_mac=target_mac,
        )
    return {
        "mac": match["mac"],
        "ethernet_mac": match.get("ethernet_mac"),
        "client_count": match.get("client_count"),
        "ap_group": match.get("ap_group"),
        "ap_uptime": match.get("ap_uptime"),
        "clients_supported": clients_supported,
        "clients": clients,
        "cdp_supported": cdp_supported,
        "cdp_neighbors": cdp_neighbors,
    }


async def fetch_wlc_ap_client_count(device_ip, snmp_version, ap_mac, community=None,
                                    v3_user=None, v3_auth=None, v3_priv=None, engine=None):
    """Fetch one AP's wireless client count through its controller.

    Returns the current client count (0 is a real value), or None when the
    controller does not list the AP or exposes no client-count column.
    Raises WlcSnmpError when the controller cannot be queried at all.
    """
    target_mac = normalize_mac_address(ap_mac)
    if not target_mac:
        return None
    aps = await fetch_wlc_access_points(
        device_ip, snmp_version, community=community,
        v3_user=v3_user, v3_auth=v3_auth, v3_priv=v3_priv, engine=engine,
    )
    for ap in aps:
        if ap.get("mac") == target_mac:
            return ap.get("client_count")
    return None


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
    auth_data = _build_snmp_auth_data(device_ip, snmp_version, community, v3_user, v3_auth, v3_priv)
    if auth_data is None:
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


# ── LLDP-MIB neighbors (on-demand, vendor neutral) ──────────────────────────

def _lldp_network_address_text(raw_value):
    """Decode an LldpChassisId/LldpPortId networkAddress identifier.

    LLDP encodes the identifier as one IANA AddressFamilyNumbers octet
    (1 = IPv4, 2 = IPv6) followed by the address octets. Some agents return a
    bare address instead, which is accepted too; anything else is undecodable.
    """
    if raw_value is None:
        return None
    as_octets = getattr(raw_value, "asOctets", None)
    raw = None
    if callable(as_octets):
        try:
            raw = bytes(as_octets())
        except Exception:
            raw = None
    if raw is not None:
        if len(raw) == 5 and raw[0] == 1:
            return ".".join(str(b) for b in raw[1:])
        if len(raw) == 17 and raw[0] == 2:
            return str(ipaddress.IPv6Address(raw[1:]))
        if len(raw) == 4:
            return ".".join(str(b) for b in raw)
        if len(raw) == 16:
            return str(ipaddress.IPv6Address(raw))
        return None
    return _snmp_ip_to_str(raw_value)


def _lldp_identifier_text(subtype, raw_value, mac_subtype, network_subtype):
    """Decode an LldpChassisId / LldpPortId value using its subtype.

    macAddress and networkAddress identifiers are binary, so they are
    formatted from raw octets (MAC / IPv4 / IPv6); all other subtypes are
    text identifiers. Undecodable binary identifiers return None instead of
    leaking raw bytes as text.
    """
    if raw_value is None or subtype is None:
        return None
    if subtype == mac_subtype:
        return _snmp_mac_to_str(raw_value)
    if subtype == network_subtype:
        return _lldp_network_address_text(raw_value)
    return _text_or_none(raw_value)


def _lldp_man_addr_from_suffix(suffix):
    """Extract a remote management address from an lldpRemManAddrTable index.

    Index layout: timeMark.localPortNum.remIndex.manAddrSubtype.manAddr...
    (the manAddr octet string is a length-prefixed table index, so the octet
    length is stripped when present). Supports IPv4 (subtype 1), IPv6
    (subtype 2) and MAC (subtype 6); other address families return None.
    """
    if not suffix or len(suffix) < 5:
        return None
    subtype = suffix[3]
    rest = list(suffix[4:])
    if subtype == 1:
        if len(rest) == 5 and rest[0] == 4:
            rest = rest[1:]
        if len(rest) == 4:
            return ".".join(str(b) for b in rest)
        return None
    if subtype == 2:
        if len(rest) == 17 and rest[0] == 16:
            rest = rest[1:]
        if len(rest) == 16:
            return str(ipaddress.IPv6Address(bytes(rest)))
        return None
    if subtype == 6:
        if len(rest) == 7 and rest[0] == 6:
            rest = rest[1:]
        if len(rest) == 6:
            return ":".join(f"{b:02X}" for b in rest)
    return None


def _pick_man_addr(addresses):
    """Pick one management address per neighbor, preferring IPv4."""
    if not addresses:
        return None
    for addr in addresses:
        if _is_ipv4_text(addr):
            return addr
    return addresses[0]


async def fetch_lldp_neighbors(device_ip, snmp_version, community=None, v3_user=None,
                               v3_auth=None, v3_priv=None, engine=None):
    """Read the standard LLDP-MIB remote neighbor table from any SNMP device.

    Returns {"supported": bool, "neighbors": [...]} where every neighbor is
    {local_port, local_port_num, name, ip_address, port, port_description,
    chassis_id, description}. "supported" is False when the agent does not
    expose LLDP-MIB at all (enabling the UI to say so); a supported agent
    with no neighbors returns supported=True and an empty list. Raises
    LldpSnmpError when the device cannot be queried (timeout/auth error).
    """
    auth_data = _build_snmp_auth_data(device_ip, snmp_version, community, v3_user, v3_auth, v3_priv)
    if auth_data is None:
        raise LldpSnmpError("SNMP is not enabled or credentials are incomplete")
    if engine is None:
        engine = await get_snmp_engine()

    target = UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES)
    try:
        _result = await getCmd(
            engine,
            auth_data,
            target,
            ContextData(),
            ObjectType(ObjectIdentity(SNMP_OID_LLDP_LOC_CHASSIS_ID)),
            lookupMib=False,
        )
        errorIndication, errorStatus, _errorIndex, varBinds = await _result
    except Exception as e:
        logger.info(f"LLDP probe failed for {device_ip}: {e}")
        raise LldpSnmpError(
            f"Device did not respond to SNMP ({e}) — check IP, credentials and SNMP access"
        )
    if errorIndication:
        logger.info(f"LLDP probe failed for {device_ip}: {errorIndication}")
        raise LldpSnmpError(
            f"Device did not respond to SNMP ({errorIndication}) — check IP, credentials and SNMP access"
        )
    no_such_name_error = False
    if errorStatus:
        status_text = getattr(errorStatus, "prettyPrint", lambda: str(errorStatus))()
        if str(status_text).strip().lower().startswith("nosuchname"):
            # SNMPv1-style answer for an object the agent does not implement.
            no_such_name_error = True
        else:
            logger.info(f"LLDP probe rejected for {device_ip}: {status_text}")
            raise LldpSnmpError(
                f"Device rejected the SNMP request ({status_text}) — check credentials and SNMP access"
            )

    async def _walk(oid, **kwargs):
        """Walk for LLDP, turning transport failures into a user-facing error.

        A failed walk must not look like "no neighbors": that would silently
        replace a previously fetched snapshot with an empty list.
        """
        try:
            return await _walk_snmp_column(
                engine, auth_data, device_ip, oid, raise_errors=True, **kwargs,
            )
        except Exception as e:
            logger.info(f"LLDP walk failed for {device_ip} ({oid}): {e}")
            raise LldpSnmpError(
                f"Device did not complete the SNMP query ({e}) — check IP, credentials and SNMP access"
            )

    supported = (not no_such_name_error) and any(
        vb[0].prettyPrint() == SNMP_OID_LLDP_LOC_CHASSIS_ID and not _is_snmp_exception(vb[1])
        for vb in (varBinds or [])
    )
    async def _column(oid):
        rows = await _walk(oid, max_rows=SNMP_MAX_LLDP_ROWS)
        return _rows_to_map(rows)

    sys_names = None
    if not supported:
        # No LLDP local chassis object: confirm the remote table is absent too
        # (some agents only implement parts of the MIB). The rows read here
        # double as the remote neighbor list when the table does exist.
        sys_names = await _walk(SNMP_OID_LLDP_REM_SYS_NAME, max_rows=SNMP_MAX_LLDP_ROWS)
        if not sys_names:
            return {"supported": False, "neighbors": []}
    if sys_names is None:
        sys_names = await _walk(SNMP_OID_LLDP_REM_SYS_NAME, max_rows=SNMP_MAX_LLDP_ROWS)
        if not sys_names:
            return {"supported": True, "neighbors": []}

    chassis_subtypes = await _column(SNMP_OID_LLDP_REM_CHASSIS_ID_SUBTYPE)
    chassis_ids = await _column(SNMP_OID_LLDP_REM_CHASSIS_ID)
    port_subtypes = await _column(SNMP_OID_LLDP_REM_PORT_ID_SUBTYPE)
    port_ids = await _column(SNMP_OID_LLDP_REM_PORT_ID)
    port_descs = await _column(SNMP_OID_LLDP_REM_PORT_DESC)
    sys_descs = await _column(SNMP_OID_LLDP_REM_SYS_DESC)

    # Local port number -> human-readable local interface (description first).
    local_port_descs = await _column(SNMP_OID_LLDP_LOC_PORT_DESC)
    local_port_subtypes = await _column(SNMP_OID_LLDP_LOC_PORT_ID_SUBTYPE)
    local_port_ids = await _column(SNMP_OID_LLDP_LOC_PORT_ID)
    local_ports = {}
    for suffix, raw_desc in local_port_descs.items():
        if not suffix:
            continue
        text = _text_or_none(raw_desc)
        if text:
            local_ports[suffix[0]] = text
    for suffix, raw_id in local_port_ids.items():
        if not suffix or suffix[0] in local_ports:
            continue
        subtype = _snmp_int_value(local_port_subtypes.get(suffix))
        text = _lldp_identifier_text(
            subtype, raw_id, mac_subtype=3, network_subtype=4,
        )
        if text:
            local_ports[suffix[0]] = text

    # Remote management addresses, keyed by the first 3 index components.
    man_addrs = {}
    man_rows = await _walk(
        SNMP_OID_LLDP_REM_MAN_ADDR_IF_SUBTYPE, max_rows=SNMP_MAX_LLDP_ROWS,
    )
    for suffix, _raw in man_rows:
        if len(suffix) < 5:
            continue
        addr = _lldp_man_addr_from_suffix(suffix)
        if addr:
            man_addrs.setdefault(tuple(suffix[:3]), []).append(addr)

    neighbors = []
    for suffix, raw_name in sys_names:
        if len(suffix) < 3:
            continue
        time_mark, local_port_num, rem_index = suffix[0], suffix[1], suffix[2]
        key = (time_mark, local_port_num, rem_index)
        chassis_subtype = _snmp_int_value(chassis_subtypes.get(suffix))
        port_subtype = _snmp_int_value(port_subtypes.get(suffix))
        chassis_id = _lldp_identifier_text(
            chassis_subtype, chassis_ids.get(suffix), mac_subtype=4, network_subtype=5,
        )
        port_id = _lldp_identifier_text(
            port_subtype, port_ids.get(suffix), mac_subtype=3, network_subtype=4,
        )
        port_desc = _text_or_none(port_descs.get(suffix))
        sys_desc = _text_or_none(sys_descs.get(suffix))
        ip_address = _pick_man_addr(man_addrs.get(key))
        local_port = local_ports.get(local_port_num)
        neighbors.append({
            "local_port": local_port or f"Port {local_port_num}",
            "local_port_num": local_port_num,
            "name": _text_or_none(raw_name) or ip_address or chassis_id or f"Neighbor {rem_index}",
            "ip_address": ip_address,
            "port": port_desc or port_id,
            "port_description": port_desc,
            "chassis_id": chassis_id,
            "description": sys_desc,
        })

    neighbors.sort(key=lambda n: (
        str(n["local_port"]).lower(),
        (n["name"] or "").lower(),
        n["local_port_num"],
    ))
    return {"supported": True, "neighbors": neighbors}

# ── Switch port MAC table (BRIDGE-MIB / Q-BRIDGE-MIB, on demand) ────────────

_IF_OPER_STATUS_TEXT = {
    1: "up",
    2: "down",
    3: "testing",
    4: "unknown",
    5: "dormant",
    6: "notPresent",
    7: "lowerLayerDown",
}


def _natural_port_key(text):
    """Natural sort key so Gi1/0/2 sorts before Gi1/0/12."""
    parts = re.split(r"(\d+)", str(text or "").lower())
    return [(1, int(part)) if part.isdigit() else (0, part) for part in parts]


def _mac_from_trailing_octets(suffix):
    """Normalized unicast MAC from the last 6 octets of an OID index suffix.

    Works for BRIDGE-MIB dot1dTpFdbTable (index = 6-octet MAC) and Q-BRIDGE-MIB
    dot1qTpFdbTable (index = dot1qFdbId + 6-octet MAC). All-zero and multicast
    addresses (not endpoint devices) return None.
    """
    if not suffix or len(suffix) < 6:
        return None
    octets = suffix[-6:]
    if any(not (0 <= int(octet) <= 255) for octet in octets):
        return None
    mac = ":".join(f"{int(octet):02X}" for octet in octets)
    if mac == "00:00:00:00:00:00" or (int(mac[:2], 16) & 1):
        return None
    return mac


def _ipv4_from_trailing_octets(suffix):
    """IPv4 address from the last 4 octets of an OID index suffix."""
    if not suffix or len(suffix) < 4:
        return None
    octets = suffix[-4:]
    if any(not (0 <= int(octet) <= 255) for octet in octets):
        return None
    return _clean_ap_ip(".".join(str(int(octet)) for octet in octets))


def _pick_ipv4(addresses):
    """Deterministically pick one IPv4 address (lowest numeric value)."""
    if not addresses:
        return None
    return min(addresses, key=lambda ip: tuple(int(part) for part in ip.split(".")))


def _group_fdb_rows(rows, base_port_map):
    """Group FDB rows into learned per-port MAC sets.

    Rows with port 0 (self/management addresses in bridge MIBs) and multicast
    MACs are dropped. Rows are de-duplicated per (interface, MAC) so the same
    MAC learned in several VLANs (e.g. a trunk) is listed once per port.
    base_port_map maps dot1dBasePort -> ifIndex; ports missing from it keep
    if_index None rather than guessing that the bridge port number is an
    ifIndex.
    """
    grouped = {}
    for suffix, raw_port in rows:
        port_num = _snmp_int_value(raw_port)
        if port_num is None or port_num <= 0:
            continue
        mac = _mac_from_trailing_octets(suffix)
        if not mac:
            continue
        if base_port_map is not None:
            # Only trust ifIndex values reported by dot1dBasePortIfIndex; a
            # bridge port number is not an ifIndex when the map is missing.
            if_index = base_port_map.get(port_num)
        else:
            if_index = port_num
        key = ("if", if_index) if if_index is not None else ("port", port_num)
        entry = grouped.get(key)
        if entry is None:
            entry = {"if_index": if_index, "port_num": port_num, "macs": set()}
            grouped[key] = entry
        entry["macs"].add(mac)
    return grouped


async def fetch_switch_port_macs(device_ip, snmp_version, community=None, v3_user=None,
                                 v3_auth=None, v3_priv=None, engine=None):
    """Read learned endpoint MACs per bridge port from any SNMP switch.

    Uses Q-BRIDGE-MIB dot1qTpFdbTable first and falls back to BRIDGE-MIB
    dot1dTpFdbTable. Returns {"supported": bool, "source": "qbridge"|"bridge"|
    None, "total_macs": int, "truncated": bool, "ports": [{if_index, name,
    description, oper_status, mac_count, macs_truncated, macs: [{mac,
    ip_address}]}]} sorted naturally by port name. MACs are the addresses
    learned on each port (uplinks list everything behind them); ARP entries
    enrich MACs with IPv4 addresses. "supported" is False when the agent
    exposes neither bridge MIB (e.g. it is not a switch). Raises
    SwitchPortsSnmpError when the device cannot be queried or an FDB walk
    fails, so a failed refresh never overwrites a stored snapshot.
    """
    auth_data = _build_snmp_auth_data(device_ip, snmp_version, community, v3_user, v3_auth, v3_priv)
    if auth_data is None:
        raise SwitchPortsSnmpError("SNMP is not enabled or credentials are incomplete")
    if engine is None:
        engine = await get_snmp_engine()

    target = UdpTransportTarget((device_ip, 161), timeout=SNMP_TIMEOUT, retries=SNMP_RETRIES)
    try:
        _result = await getCmd(
            engine,
            auth_data,
            target,
            ContextData(),
            ObjectType(ObjectIdentity(SNMP_OID_DOT1D_BASE_NUM_PORTS)),
            lookupMib=False,
        )
        errorIndication, errorStatus, _errorIndex, varBinds = await _result
    except Exception as e:
        logger.info(f"Switch ports probe failed for {device_ip}: {e}")
        raise SwitchPortsSnmpError(
            f"Device did not respond to SNMP ({e}) — check IP, credentials and SNMP access"
        )
    if errorIndication:
        logger.info(f"Switch ports probe failed for {device_ip}: {errorIndication}")
        raise SwitchPortsSnmpError(
            f"Device did not respond to SNMP ({errorIndication}) — check IP, credentials and SNMP access"
        )
    no_such_name_error = False
    if errorStatus:
        status_text = getattr(errorStatus, "prettyPrint", lambda: str(errorStatus))()
        if str(status_text).strip().lower().startswith("nosuchname"):
            no_such_name_error = True
        else:
            logger.info(f"Switch ports probe rejected for {device_ip}: {status_text}")
            raise SwitchPortsSnmpError(
                f"Device rejected the SNMP request ({status_text}) — check credentials and SNMP access"
            )
    bridge_present = (not no_such_name_error) and any(
        vb[0].prettyPrint() == SNMP_OID_DOT1D_BASE_NUM_PORTS and not _is_snmp_exception(vb[1])
        for vb in (varBinds or [])
    )

    async def _walk(oid, **kwargs):
        """Walk for switch ports, turning transport failures into an error.

        A failed walk must not look like "no MACs learned": that would silently
        replace a previously fetched snapshot with an empty table.
        """
        try:
            return await _walk_snmp_column(
                engine, auth_data, device_ip, oid, raise_errors=True, **kwargs,
            )
        except Exception as e:
            logger.info(f"Switch ports walk failed for {device_ip} ({oid}): {e}")
            raise SwitchPortsSnmpError(
                f"Device did not complete the SNMP query ({e}) — check IP, credentials and SNMP access"
            )

    base_map = None

    async def _base_port_map():
        nonlocal base_map
        if base_map is None:
            rows = await _walk(SNMP_OID_DOT1D_BASE_PORT_IFINDEX, max_rows=SNMP_MAX_WLC_TABLE_ROWS)
            base_map = {}
            for suffix, raw_index in rows:
                if not suffix:
                    continue
                if_index = _snmp_int_value(raw_index)
                if if_index is not None and if_index > 0:
                    base_map[suffix[0]] = if_index
        return base_map

    # Prefer the per-VLAN Q-BRIDGE FDB; fall back to BRIDGE-MIB when Q-BRIDGE
    # is absent or only contains entries that are not learned on a port.
    selected = {}
    source = None
    source_rows = []
    q_rows = await _walk(SNMP_OID_DOT1Q_TP_FDB_PORT, max_rows=SNMP_MAX_FDB_ROWS)
    if q_rows:
        selected = _group_fdb_rows(q_rows, await _base_port_map())
        if selected:
            source = "qbridge"
            source_rows = q_rows
    d_rows = []
    if not selected:
        d_rows = await _walk(SNMP_OID_DOT1D_TP_FDB_PORT, max_rows=SNMP_MAX_FDB_ROWS)
        if d_rows:
            grouped = _group_fdb_rows(d_rows, await _base_port_map())
            if grouped:
                selected = grouped
                source = "bridge"
                source_rows = d_rows

    if not selected:
        supported = bool(bridge_present or q_rows or d_rows or base_map)
        return {
            "supported": supported,
            "source": None,
            "total_macs": 0,
            "truncated": False,
            "ports": [],
        }

    async def _walk_best_effort(oid, **kwargs):
        """Read an enrichment column; names/ARP are nice-to-have, not fatal.

        The FDB snapshot itself is already loaded, so a timeout or
        unimplemented column here degrades the labels/IPs instead of failing
        the whole refresh.
        """
        try:
            return await _walk_snmp_column(
                engine, auth_data, device_ip, oid, raise_errors=True, **kwargs,
            )
        except Exception as e:
            logger.info(f"Switch ports enrichment walk skipped for {device_ip} ({oid}): {e}")
            return []

    if_name_rows = await _walk_best_effort(SNMP_OID_IF_NAME, max_rows=SNMP_MAX_WLC_TABLE_ROWS)
    if_descr_rows = await _walk_best_effort(SNMP_OID_IF_DESCR, max_rows=SNMP_MAX_WLC_TABLE_ROWS)
    if_alias_rows = await _walk_best_effort(SNMP_OID_IF_ALIAS, max_rows=SNMP_MAX_WLC_TABLE_ROWS)
    if_oper_rows = await _walk_best_effort(SNMP_OID_IF_OPER_STATUS, max_rows=SNMP_MAX_WLC_TABLE_ROWS)
    arp_rows = await _walk_best_effort(SNMP_OID_IP_NET_TO_MEDIA_PHYS_ADDRESS, max_rows=SNMP_MAX_ARP_ROWS)

    def _if_text_map(rows):
        result = {}
        for suffix, val in rows:
            if not suffix:
                continue
            text = _text_or_none(val)
            if text:
                result[suffix[0]] = text
        return result

    if_names = _if_text_map(if_name_rows)
    if_descrs = _if_text_map(if_descr_rows)
    if_aliases = _if_text_map(if_alias_rows)
    if_oper = {}
    for suffix, val in if_oper_rows:
        if not suffix:
            continue
        code = _snmp_int_value(val)
        if code is not None:
            if_oper[suffix[0]] = _IF_OPER_STATUS_TEXT.get(code)

    arp_by_iface_mac = {}
    arp_by_mac = {}
    for suffix, raw_mac in arp_rows:
        if len(suffix) < 5:
            continue
        ip = _ipv4_from_trailing_octets(suffix)
        mac = _snmp_mac_to_str(raw_mac)
        if not ip or not mac or (int(mac[:2], 16) & 1):
            continue
        if_index = int(suffix[0])
        arp_by_iface_mac.setdefault((if_index, mac), set()).add(ip)
        arp_by_mac.setdefault(mac, set()).add(ip)

    ports = []
    total_macs = 0
    truncated = len(source_rows) >= SNMP_MAX_FDB_ROWS
    for entry in selected.values():
        if_index = entry["if_index"]
        macs = sorted(entry["macs"])
        total_macs += len(macs)
        mac_items = []
        for mac in macs[:SNMP_SWITCH_PORT_MAX_MACS]:
            ip_address = None
            if if_index is not None:
                ip_address = _pick_ipv4(arp_by_iface_mac.get((if_index, mac)))
            if ip_address is None:
                ip_address = _pick_ipv4(arp_by_mac.get(mac))
            mac_items.append({"mac": mac, "ip_address": ip_address})
        macs_truncated = len(macs) > SNMP_SWITCH_PORT_MAX_MACS
        if macs_truncated:
            truncated = True
        if if_index is not None:
            name = if_names.get(if_index) or if_descrs.get(if_index) or f"Port {entry['port_num']}"
            description = if_aliases.get(if_index)
            oper_status = if_oper.get(if_index)
        else:
            name = f"Port {entry['port_num']}"
            description = None
            oper_status = None
        ports.append({
            "if_index": if_index,
            "name": name,
            "description": description,
            "oper_status": oper_status,
            "mac_count": len(macs),
            "macs_truncated": macs_truncated,
            "macs": mac_items,
        })

    ports.sort(key=lambda p: (_natural_port_key(p["name"]), p["if_index"] or 0))
    return {
        "supported": True,
        "source": source,
        "total_macs": total_macs,
        "truncated": truncated,
        "ports": ports,
    }
