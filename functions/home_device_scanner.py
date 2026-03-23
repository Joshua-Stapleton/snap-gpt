"""
Home device scanner – probes multiple discovery channels and returns
a unified list of found devices.

Channels:
  1. mDNS / Zeroconf  – finds devices advertising via Bonjour/Avahi
  2. UPnP / SSDP      – finds UPnP-enabled devices (smart TVs, routers, etc.)
  3. Network IP scan  – fast TCP-connect sweep of the local subnet
  4. Bluetooth LE     – scans for nearby BLE advertisements
"""

import asyncio
import ipaddress
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Shared data type
# ---------------------------------------------------------------------------

@dataclass
class DiscoveredDevice:
    channel: str                    # "mdns" | "upnp" | "network" | "bluetooth"
    name: str
    address: str                    # IP, MAC, or BLE address
    extra: dict = field(default_factory=dict)

    def __str__(self):
        extra_str = ", ".join(f"{k}={v}" for k, v in self.extra.items())
        return f"[{self.channel}] {self.name} @ {self.address}" + (f" ({extra_str})" if extra_str else "")


# ---------------------------------------------------------------------------
# 1. mDNS / Zeroconf
# ---------------------------------------------------------------------------

MDNS_SERVICE_TYPES = [
    "_hap._tcp.local.",        # HomeKit Accessory Protocol
    "_googlecast._tcp.local.", # Chromecast / Google Home
    "_http._tcp.local.",       # Generic HTTP devices (Hue bridge, etc.)
    "_smarthome._tcp.local.",  # Generic smart home
    "_matter._tcp.local.",     # Matter / Thread devices
    "_ipp._tcp.local.",        # Printers
    "_airplay._tcp.local.",    # AirPlay speakers/TVs
]


def scan_mdns(timeout: float = 5.0) -> list[DiscoveredDevice]:
    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except ImportError:
        print("[mDNS] zeroconf not installed – skipping (pip install zeroconf)")
        return []

    devices: list[DiscoveredDevice] = []

    class Listener:
        def add_service(self, zc, type_, name):
            info = zc.get_service_info(type_, name)
            if info:
                addresses = [socket.inet_ntoa(a) for a in info.addresses]
                devices.append(DiscoveredDevice(
                    channel="mdns",
                    name=info.name,
                    address=addresses[0] if addresses else "unknown",
                    extra={
                        "type": type_.rstrip("."),
                        "port": info.port,
                        "server": info.server,
                    }
                ))

        def remove_service(self, *_): pass
        def update_service(self, *_): pass

    zc = Zeroconf()
    listener = Listener()
    browsers = [ServiceBrowser(zc, stype, listener) for stype in MDNS_SERVICE_TYPES]
    time.sleep(timeout)
    zc.close()
    return devices


# ---------------------------------------------------------------------------
# 2. UPnP / SSDP
# ---------------------------------------------------------------------------

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
SSDP_MX = 3
SSDP_REQUEST = (
    "M-SEARCH * HTTP/1.1\r\n"
    f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
    "MAN: \"ssdp:discover\"\r\n"
    f"MX: {SSDP_MX}\r\n"
    "ST: ssdp:all\r\n"
    "\r\n"
)


def scan_upnp(timeout: float = 5.0) -> list[DiscoveredDevice]:
    devices: list[DiscoveredDevice] = []
    seen: set[str] = set()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.settimeout(timeout)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)

    try:
        sock.sendto(SSDP_REQUEST.encode(), (SSDP_ADDR, SSDP_PORT))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
                ip = addr[0]
                response = data.decode(errors="replace")

                location = ""
                server = ""
                usn = ""
                for line in response.splitlines():
                    lo = line.lower()
                    if lo.startswith("location:"):
                        location = line.split(":", 1)[1].strip()
                    elif lo.startswith("server:"):
                        server = line.split(":", 1)[1].strip()
                    elif lo.startswith("usn:"):
                        usn = line.split(":", 1)[1].strip()

                key = usn or location or ip
                if key and key not in seen:
                    seen.add(key)
                    devices.append(DiscoveredDevice(
                        channel="upnp",
                        name=server or usn or ip,
                        address=ip,
                        extra={"location": location, "usn": usn},
                    ))
            except socket.timeout:
                break
    finally:
        sock.close()

    return devices


# ---------------------------------------------------------------------------
# 3. Network IP scan (TCP connect to common IoT ports)
# ---------------------------------------------------------------------------

IOT_PORTS = [80, 443, 8080, 8443, 1883, 5683, 8883]  # HTTP, HTTPS, MQTT, CoAP


def _get_local_subnet() -> Optional[str]:
    """Best-effort: return the /24 subnet of the default local IP."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
        net = ipaddress.ip_interface(f"{local_ip}/24").network
        return str(net)
    except Exception:
        return None


def _probe_host(ip: str, ports: list[int], connect_timeout: float = 0.5) -> Optional[DiscoveredDevice]:
    open_ports = []
    for port in ports:
        try:
            with socket.create_connection((ip, port), timeout=connect_timeout):
                open_ports.append(port)
        except (ConnectionRefusedError, OSError):
            pass
    if open_ports:
        try:
            hostname = socket.gethostbyaddr(ip)[0]
        except socket.herror:
            hostname = ip
        return DiscoveredDevice(
            channel="network",
            name=hostname,
            address=ip,
            extra={"open_ports": open_ports},
        )
    return None


def scan_network(subnet: Optional[str] = None, max_workers: int = 64) -> list[DiscoveredDevice]:
    subnet = subnet or _get_local_subnet()
    if not subnet:
        print("[network] Could not determine local subnet – skipping")
        return []

    print(f"[network] Scanning {subnet} on ports {IOT_PORTS} …")
    hosts = [str(h) for h in ipaddress.ip_network(subnet, strict=False).hosts()]
    devices: list[DiscoveredDevice] = []

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(_probe_host, ip, IOT_PORTS): ip for ip in hosts}
        for fut in as_completed(futures):
            result = fut.result()
            if result:
                devices.append(result)

    return devices


# ---------------------------------------------------------------------------
# 4. Bluetooth LE
# ---------------------------------------------------------------------------

async def _ble_scan(duration: float) -> list[DiscoveredDevice]:
    try:
        from bleak import BleakScanner
    except ImportError:
        print("[bluetooth] bleak not installed – skipping (pip install bleak)")
        return []

    devices: list[DiscoveredDevice] = []
    discovered = await BleakScanner.discover(timeout=duration)
    for d in discovered:
        devices.append(DiscoveredDevice(
            channel="bluetooth",
            name=d.name or "Unknown BLE Device",
            address=d.address,
            extra={"rssi": d.rssi},
        ))
    return devices


def scan_bluetooth(duration: float = 5.0) -> list[DiscoveredDevice]:
    try:
        return asyncio.run(_ble_scan(duration))
    except RuntimeError:
        # Already inside an event loop (e.g. Jupyter)
        try:
            loop = asyncio.get_event_loop()
            return loop.run_until_complete(_ble_scan(duration))
        except Exception as e:
            print(f"[bluetooth] Scan failed: {e}")
            return []
    except FileNotFoundError:
        print("[bluetooth] No Bluetooth adapter / D-Bus available – skipping")
        return []
    except Exception as e:
        print(f"[bluetooth] Scan failed: {e}")
        return []


# ---------------------------------------------------------------------------
# Combined scan
# ---------------------------------------------------------------------------

def scan_all(
    mdns_timeout: float = 5.0,
    upnp_timeout: float = 5.0,
    network_subnet: Optional[str] = None,
    ble_duration: float = 5.0,
) -> list[DiscoveredDevice]:
    """
    Run all four discovery channels and return a combined device list.
    Network and BLE scans run in parallel with mDNS/UPnP.
    """
    print("=== Home Device Scan ===\n")

    # Channels that run synchronously but can overlap via threads
    results: list[DiscoveredDevice] = []

    with ThreadPoolExecutor(max_workers=4) as ex:
        fut_mdns = ex.submit(scan_mdns, mdns_timeout)
        fut_upnp = ex.submit(scan_upnp, upnp_timeout)
        fut_net  = ex.submit(scan_network, network_subnet)
        fut_ble  = ex.submit(scan_bluetooth, ble_duration)

        for label, fut in [("mDNS", fut_mdns), ("UPnP", fut_upnp),
                            ("Network", fut_net), ("Bluetooth", fut_ble)]:
            found = fut.result()
            print(f"[{label}] Found {len(found)} device(s)")
            results.extend(found)

    print(f"\nTotal devices discovered: {len(results)}")
    return results
