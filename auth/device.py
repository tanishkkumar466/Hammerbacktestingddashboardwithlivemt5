"""This computer's identity, sent with every login so the admin can approve or block it.

hardware_id is derived only from the OS machine id (Windows MachineGuid, macOS
IOPlatformUUID, Linux /etc/machine-id), so it stays the same when Wi-Fi/VPN/network
adapters change. MACs and IPs are reported for the admin to see, not used for matching.
"""

from __future__ import annotations

import getpass
import hashlib
import platform
import re
import socket
import subprocess
import sys
import uuid
from functools import lru_cache
from typing import List


def _windows_machine_guid() -> str:
    import winreg

    for flags in (winreg.KEY_READ | winreg.KEY_WOW64_64KEY, winreg.KEY_READ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, flags) as key:
                return str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except OSError:
            continue
    return ""


def _mac_platform_uuid() -> str:
    out = subprocess.run(
        ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True, timeout=5
    ).stdout
    match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
    return match.group(1) if match else ""


def _linux_machine_id() -> str:
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path, encoding="ascii") as fh:
                value = fh.read().strip()
            if value:
                return value
        except OSError:
            continue
    return ""


def machine_id() -> str:
    try:
        if sys.platform.startswith("win"):
            return _windows_machine_guid()
        if sys.platform == "darwin":
            return _mac_platform_uuid()
        return _linux_machine_id()
    except Exception:
        return ""


def _network() -> tuple:
    macs: List[str] = []
    ips: List[str] = []
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if addr.family == psutil.AF_LINK:
                    mac = (addr.address or "").replace("-", ":").upper()
                    if mac and mac.strip("0:") and mac not in macs:
                        macs.append(mac)
                elif addr.family == socket.AF_INET and not addr.address.startswith("127."):
                    if addr.address not in ips:
                        ips.append(addr.address)
    except Exception:
        node = uuid.getnode()
        if not (node >> 40) & 1:
            macs.append(":".join(f"{(node >> s) & 0xFF:02X}" for s in range(40, -1, -8)))
    return macs, ips


@lru_cache(maxsize=1)
def device_info() -> dict:
    mid = machine_id()
    hostname = socket.gethostname()
    macs, ips = _network()
    basis = mid or f"{hostname}|{macs[0] if macs else ''}"
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    return {
        "hardware_id": hashlib.sha256(f"hammer-hw:{basis}".encode("utf-8")).hexdigest()[:32],
        "machine_id": mid,
        "hostname": hostname,
        "os_user": user,
        "os": platform.platform(),
        "macs": macs,
        "local_ips": ips,
    }
