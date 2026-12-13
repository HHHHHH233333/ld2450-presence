"""RuView ADR-013 inspired native Windows Wi-Fi RSSI blind-zone sensing."""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import math
import socket
import struct
import subprocess
import time
from typing import Any

WLAN_OPCODE_RSSI = 0x10000102
WLAN_OPCODE_CHANNEL = 8
WLAN_OPCODE_CONNECTION_ATTRS = 7
IP_UNICAST_IF = 31
CREATE_NO_WINDOW = 0x08000000


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def to_str(self) -> str:
        tail = "".join(f"{b:02X}" for b in self.Data4)
        return (
            f"{{{self.Data1:08X}-{self.Data2:04X}-{self.Data3:04X}-"
            f"{tail[:4]}-{tail[4:]}}}"
        )


class _WLAN_INTERFACE_INFO(ctypes.Structure):
    _fields_ = [
        ("InterfaceGuid", _GUID),
        ("strInterfaceDescription", ctypes.c_wchar * 256),
        ("isState", ctypes.c_int),
    ]


class _WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfItems", wintypes.DWORD),
        ("dwIndex", wintypes.DWORD),
        ("InterfaceInfo", _WLAN_INTERFACE_INFO * 1),
    ]


class _DOT11_SSID(ctypes.Structure):
    _fields_ = [
        ("uSSIDLength", wintypes.ULONG),
        ("ucSSID", ctypes.c_ubyte * 32),
    ]


class _WLAN_ASSOCIATION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("dot11Ssid", _DOT11_SSID),
        ("dot11BssType", ctypes.c_int),
        ("dot11Bssid", ctypes.c_ubyte * 6),
        ("dot11PhyType", ctypes.c_int),
        ("uDot11PhyIndex", wintypes.ULONG),
        ("wlanSignalQuality", wintypes.ULONG),
        ("ulRxRate", wintypes.ULONG),
        ("ulTxRate", wintypes.ULONG),
    ]


class _WLAN_SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("bSecurityEnabled", wintypes.BOOL),
        ("bOneXEnabled", wintypes.BOOL),
        ("dot11AuthAlgorithm", ctypes.c_int),
        ("dot11CipherAlgorithm", ctypes.c_int),
    ]


class _WLAN_CONNECTION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("isState", ctypes.c_int),
        ("wlanConnectionMode", ctypes.c_int),
        ("strProfileName", ctypes.c_wchar * 256),
        ("wlanAssociationAttributes", _WLAN_ASSOCIATION_ATTRIBUTES),
        ("wlanSecurityAttributes", _WLAN_SECURITY_ATTRIBUTES),
    ]


@dataclass(slots=True)
class WifiSample:
    """Single Wi-Fi link & RSSI reading from native Windows WLAN API."""

    timestamp: float
    connected: bool
    interface_desc: str = ""
    ssid: str = ""
    bssid: str = ""
    channel: int = 0
    band: str = ""
    rssi_dbm: int = -100
    signal_quality: int = 0
    rx_mbps: float = 0.0
    tx_mbps: float = 0.0


class WindowsWlanCollector:
    """Fast native wlanapi.dll collector with WLAN-pinned UDP radio keepalive."""

    def __init__(self) -> None:
        self._wlanapi: Any = None
        self._handle: wintypes.HANDLE | None = None
        self._cached_guid: str = ""
        self._last_lookup_attempt: float = 0.0
        self._keepalive_sock: socket.socket | None = None
        self._gateway_ip: str = ""

    def _ensure_handle(self) -> bool:
        if self._handle is not None:
            return True
        try:
            self._wlanapi = ctypes.WinDLL("wlanapi.dll")
            neg_ver = wintypes.DWORD()
            handle = wintypes.HANDLE()
            rc = self._wlanapi.WlanOpenHandle(
                2, None, ctypes.byref(neg_ver), ctypes.byref(handle)
            )
            if rc == 0:
                self._handle = handle
                return True
        except Exception:
            self._wlanapi = None
            self._handle = None
        return False

    def _close_keepalive_socket(self) -> None:
        if self._keepalive_sock is not None:
            try:
                self._keepalive_sock.close()
            except Exception:
                pass
            self._keepalive_sock = None
        self._gateway_ip = ""

    def _ensure_keepalive_socket(self, guid_str: str, now_mono: float) -> None:
        if guid_str == self._cached_guid and self._keepalive_sock is not None:
            return
        if (
            guid_str == self._cached_guid
            and now_mono - self._last_lookup_attempt < 30.0
        ):
            return

        self._cached_guid = guid_str
        self._last_lookup_attempt = now_mono
        self._close_keepalive_socket()

        ps_cmd = (
            "$cfg = Get-NetIPConfiguration | Where-Object { $_.NetAdapter.InterfaceGuid -eq '"
            + guid_str
            + "' } | Select-Object -First 1; "
            "if ($cfg -and $cfg.IPv4Address -and $cfg.IPv4DefaultGateway) { "
            "@{ if_index = $cfg.InterfaceIndex; ip = $cfg.IPv4Address[0].IPAddress; "
            "gw = $cfg.IPv4DefaultGateway[0].NextHop } | ConvertTo-Json -Compress }"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=3.0,
                creationflags=CREATE_NO_WINDOW,
            )
            out = res.stdout.strip()
            if not out:
                return
            info = json.loads(out)
            if_index = int(info["if_index"])
            ip = str(info["ip"])
            gw = str(info["gw"])
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind((ip, 0))
            sock.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF, struct.pack(">I", if_index))
            sock.setblocking(False)
            self._keepalive_sock = sock
            self._gateway_ip = gw
        except Exception:
            self._close_keepalive_socket()

    def _query_int32(self, guid: _GUID, opcode: int) -> int | None:
        ds = wintypes.DWORD()
        pd = ctypes.c_void_p()
        vt = ctypes.c_int()
        rc = self._wlanapi.WlanQueryInterface(
            self._handle,
            ctypes.byref(guid),
            opcode,
            None,
            ctypes.byref(ds),
            ctypes.byref(pd),
            ctypes.byref(vt),
        )
        try:
            if rc == 0 and pd.value and ds.value >= 4:
                return int(ctypes.c_long.from_address(pd.value).value)
        finally:
            if pd.value:
                self._wlanapi.WlanFreeMemory(pd)
        return None

    def _query_connection_attrs(
        self, guid: _GUID
    ) -> tuple[str, str, int, float, float] | None:
        ds = wintypes.DWORD()
        pd = ctypes.c_void_p()
        vt = ctypes.c_int()
        rc = self._wlanapi.WlanQueryInterface(
            self._handle,
            ctypes.byref(guid),
            WLAN_OPCODE_CONNECTION_ATTRS,
            None,
            ctypes.byref(ds),
            ctypes.byref(pd),
            ctypes.byref(vt),
        )
        try:
            if (
                rc == 0
                and pd.value
                and ds.value >= ctypes.sizeof(_WLAN_CONNECTION_ATTRIBUTES)
            ):
                attrs = _WLAN_CONNECTION_ATTRIBUTES.from_address(pd.value)
                assoc = attrs.wlanAssociationAttributes
                ssid_len = min(32, int(assoc.dot11Ssid.uSSIDLength))
                ssid = bytes(assoc.dot11Ssid.ucSSID[:ssid_len]).decode(
                    "utf-8", errors="replace"
                )
                bssid = ":".join(f"{b:02x}" for b in assoc.dot11Bssid)
                quality = int(assoc.wlanSignalQuality)
                rx_mbps = round(float(assoc.ulRxRate) / 1000.0, 1)
                tx_mbps = round(float(assoc.ulTxRate) / 1000.0, 1)
                return ssid, bssid, quality, rx_mbps, tx_mbps
        finally:
            if pd.value:
                self._wlanapi.WlanFreeMemory(pd)
        return None

    def collect_once(self, now: float | None = None) -> WifiSample:
        ts = time.time() if now is None else now
        if not self._ensure_handle():
            return WifiSample(timestamp=ts, connected=False)

        p_list = ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)()
        rc = self._wlanapi.WlanEnumInterfaces(
            self._handle, None, ctypes.byref(p_list)
        )
        if rc != 0 or not p_list:
            return WifiSample(timestamp=ts, connected=False)

        try:
            count = int(p_list.contents.dwNumberOfItems)
            arr_type = _WLAN_INTERFACE_INFO * max(1, count)
            base_addr = ctypes.addressof(p_list.contents.InterfaceInfo)
            infos = arr_type.from_address(base_addr)

            connected_info: _WLAN_INTERFACE_INFO | None = None
            for i in range(count):
                if infos[i].isState == 1:
                    connected_info = infos[i]
                    break

            if connected_info is None:
                return WifiSample(timestamp=ts, connected=False)

            guid = connected_info.InterfaceGuid
            guid_str = guid.to_str()
            self._ensure_keepalive_socket(guid_str, time.monotonic())
            if self._keepalive_sock is not None and self._gateway_ip:
                try:
                    self._keepalive_sock.sendto(b"RUVIEW01", (self._gateway_ip, 9))
                except Exception:
                    pass

            rssi = self._query_int32(guid, WLAN_OPCODE_RSSI)
            channel = self._query_int32(guid, WLAN_OPCODE_CHANNEL) or 0
            band = (
                "5 GHz"
                if channel > 14
                else ("2.4 GHz" if channel > 0 else "")
            )
            conn_attrs = self._query_connection_attrs(guid)
            ssid, bssid, quality, rx_mbps, tx_mbps = (
                conn_attrs if conn_attrs is not None else ("", "", 0, 0.0, 0.0)
            )
            if rssi is None:
                return WifiSample(
                    timestamp=ts,
                    connected=False,
                    interface_desc=str(connected_info.strInterfaceDescription),
                )

            return WifiSample(
                timestamp=ts,
                connected=True,
                interface_desc=str(connected_info.strInterfaceDescription),
                ssid=ssid,
                bssid=bssid,
                channel=channel,
                band=band,
                rssi_dbm=rssi,
                signal_quality=quality,
                rx_mbps=rx_mbps,
                tx_mbps=tx_mbps,
            )
        except Exception:
            return WifiSample(timestamp=ts, connected=False)
        finally:
            self._wlanapi.WlanFreeMemory(p_list)

    def close(self) -> None:
        self._close_keepalive_socket()
        if self._handle is not None and self._wlanapi is not None:
            try:
                self._wlanapi.WlanCloseHandle(self._handle, None)
            except Exception:
                pass
            self._handle = None


class RuViewWifiAnalyzer:
    """Rolling statistical & step-energy RSSI analyzer (RuView ADR-013)."""

    def __init__(
        self,
        window_size: int = 15,
        history_size: int = 100,
        latch_seconds: float = 3.5,
    ) -> None:
        self.window_size = window_size
        self.latch_seconds = latch_seconds
        self._window: deque[int] = deque(maxlen=window_size)
        self._history: deque[dict[str, Any]] = deque(maxlen=history_size)
        self.baseline_dbm: float | None = None
        self.last_motion_ts: float = 0.0
        self._sim_start: float = time.monotonic()

    def reset(self) -> None:
        self._window.clear()
        self._history.clear()
        self.baseline_dbm = None
        self.last_motion_ts = 0.0
        self._sim_start = time.monotonic()

    def process_sample(
        self, sample: WifiSample, trigger_db: float = 1.5
    ) -> dict[str, Any]:
        if not sample.connected:
            self._window.clear()
            self.baseline_dbm = None
            self.last_motion_ts = 0.0
            return {
                "connected": False,
                "interface_desc": sample.interface_desc,
                "ssid": "",
                "bssid": "",
                "channel": 0,
                "band": "",
                "rssi_dbm": None,
                "signal_quality": 0,
                "rx_mbps": 0.0,
                "baseline_dbm": None,
                "p2p_db": 0.0,
                "std_db": 0.0,
                "step_activity_db": 0.0,
                "baseline_delta_db": 0.0,
                "motion_score": 0.0,
                "motion_active": False,
                "trigger_db": round(float(trigger_db), 2),
                "history": list(self._history),
            }

        if self.baseline_dbm is None:
            self.baseline_dbm = float(sample.rssi_dbm)

        self._window.append(sample.rssi_dbm)
        self._history.append({"t": round(sample.timestamp, 2), "rssi": sample.rssi_dbm})

        p2p_db = 0.0
        std_db = 0.0
        step_activity_db = 0.0
        baseline_delta_db = abs(float(sample.rssi_dbm) - self.baseline_dbm)
        motion_score = 0.0
        raw_spike = False
        thr = max(0.5, float(trigger_db))

        if len(self._window) >= 4:
            vals = list(self._window)
            mean_v = sum(vals) / len(vals)
            var_v = sum((v - mean_v) ** 2 for v in vals) / len(vals)
            std_db = math.sqrt(var_v)
            p2p_db = float(max(vals) - min(vals))
            step_activity_db = float(
                sum(abs(vals[i] - vals[i - 1]) for i in range(1, len(vals)))
            )
            motion_score = max(
                p2p_db / thr,
                std_db / (0.45 * thr),
                baseline_delta_db / thr,
                step_activity_db / (2.0 * thr),
            )
            raw_spike = motion_score >= 1.0

        if not raw_spike:
            self.baseline_dbm = 0.94 * self.baseline_dbm + 0.06 * float(sample.rssi_dbm)
        else:
            self.last_motion_ts = sample.timestamp
            self.baseline_dbm = 0.992 * self.baseline_dbm + 0.008 * float(sample.rssi_dbm)

        motion_active = (
            self.last_motion_ts > 0.0
            and (sample.timestamp - self.last_motion_ts) <= self.latch_seconds
        )

        return {
            "connected": True,
            "interface_desc": sample.interface_desc,
            "ssid": sample.ssid,
            "bssid": sample.bssid,
            "channel": sample.channel,
            "band": sample.band,
            "rssi_dbm": sample.rssi_dbm,
            "signal_quality": sample.signal_quality,
            "rx_mbps": sample.rx_mbps,
            "baseline_dbm": round(self.baseline_dbm, 1),
            "p2p_db": round(p2p_db, 1),
            "std_db": round(std_db, 2),
            "step_activity_db": round(step_activity_db, 1),
            "baseline_delta_db": round(baseline_delta_db, 1),
            "motion_score": round(motion_score, 2),
            "motion_active": motion_active,
            "trigger_db": round(thr, 2),
            "history": list(self._history),
        }

    def step_simulator(
        self, now: float, trigger_db: float = 1.5
    ) -> dict[str, Any]:
        phase = (time.monotonic() - self._sim_start) % 34.0
        rssi = -32
        if 24.0 <= phase <= 29.5:
            # Blind-zone person movement multipath swing while radar sector is empty
            rssi = int(round(-32 + 2.6 * math.sin(phase * 5.2)))
        sample = WifiSample(
            timestamp=now,
            connected=True,
            interface_desc="Simulator Wi-Fi 5GHz",
            ssid="SIM-5G",
            bssid="00:11:22:33:44:55",
            channel=149,
            band="5 GHz",
            rssi_dbm=rssi,
            signal_quality=98,
            rx_mbps=400.0,
            tx_mbps=400.0,
        )
        return self.process_sample(sample, trigger_db=trigger_db)
