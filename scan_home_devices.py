"""
scan_home_devices.py – run a full home device scan and print results.

Usage:
    python scan_home_devices.py
    python scan_home_devices.py --subnet 192.168.1.0/24
    python scan_home_devices.py --channels mdns upnp
"""

import argparse
from functions.home_device_scanner import scan_all, scan_mdns, scan_upnp, scan_network, scan_bluetooth

CHANNEL_MAP = {
    "mdns":      scan_mdns,
    "upnp":      scan_upnp,
    "network":   scan_network,
    "bluetooth": scan_bluetooth,
}


def main():
    parser = argparse.ArgumentParser(description="Scan for home devices")
    parser.add_argument(
        "--channels", nargs="+",
        choices=list(CHANNEL_MAP.keys()),
        default=list(CHANNEL_MAP.keys()),
        help="Which channels to scan (default: all)",
    )
    parser.add_argument(
        "--subnet", default=None,
        help="Override auto-detected subnet for network scan (e.g. 192.168.1.0/24)",
    )
    args = parser.parse_args()

    if set(args.channels) == set(CHANNEL_MAP.keys()):
        devices = scan_all(network_subnet=args.subnet)
    else:
        devices = []
        for ch in args.channels:
            if ch == "network":
                devices += scan_network(args.subnet)
            else:
                devices += CHANNEL_MAP[ch]()

    if not devices:
        print("\nNo devices found.")
        return

    print("\n--- Discovered Devices ---")
    by_channel: dict[str, list] = {}
    for d in devices:
        by_channel.setdefault(d.channel, []).append(d)

    for channel, devs in by_channel.items():
        print(f"\n{channel.upper()} ({len(devs)})")
        for d in sorted(devs, key=lambda x: x.address):
            print(f"  {d}")


if __name__ == "__main__":
    main()
