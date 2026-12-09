"""Cast mDNS discovery, fresh Chromecast instance factory, and listener cleanup."""

from __future__ import annotations

import socket
from typing import Any

import pychromecast
from pychromecast.const import SERVICE_TYPE_HOST
from pychromecast.models import CastInfo, ServiceInfo

from tvcast.logging_utils import VerboseLogger
from tvcast.models import CastDeviceInfo


def probe_tv_port(host: str, port: int = 8009, timeout: float = 2.5) -> bool:
    """Fast TCP check to verify whether a Cast receiver is reachable on host:port."""
    try:
        with socket.create_connection((host, port or 8009), timeout=timeout):
            return True
    except OSError:
        return False


def discover_cast_devices(
    tv_ip: str | None, discovery_timeout: float, log: VerboseLogger
) -> tuple[list[CastDeviceInfo], Any]:
    """Discover Cast devices as lightweight CastDeviceInfo descriptors (without pre-starting threads)."""
    if tv_ip:
        info = CastDeviceInfo(
            friendly_name=f"Manual ({tv_ip})",
            model_name="Manual IP",
            host=tv_ip,
            port=8009,
            uuid=None,
            cast_info=None,
        )
        log.debug("DISCOVERY", f"Manual host target={tv_ip}:8009")
        return [info], None

    devices, browser = pychromecast.discover_chromecasts(timeout=discovery_timeout)
    results: list[CastDeviceInfo] = []
    for ci in devices:
        log.debug(
            "DISCOVERY",
            f"name={ci.friendly_name!r} model={ci.model_name!r} "
            f"host={ci.host}:{ci.port} cast_type={ci.cast_type!r} uuid={ci.uuid}",
        )
        results.append(
            CastDeviceInfo(
                friendly_name=ci.friendly_name or "<unnamed>",
                model_name=ci.model_name or "Unknown",
                host=ci.host,
                port=ci.port,
                uuid=ci.uuid,
                cast_info=ci,
            )
        )
    return results, browser


def create_chromecast(device: CastDeviceInfo, browser: Any = None) -> pychromecast.Chromecast:
    """Create a fresh Chromecast instance with an unstarted SocketClient thread."""
    cast_port = device.port or 8009
    if not probe_tv_port(device.host, cast_port, timeout=3.0):
        raise ConnectionError(
            f"Could not reach TV at {device.host}:{cast_port} (timed out/refused)."
        )
    # Bind SocketClient to resolved host/port (SERVICE_TYPE_HOST) with zconf=None rather than
    # browser.zc: later "Discover TVs" calls close old_browser.zc, which would raise
    # zeroconf.NotRunningException on reconnect and spin SocketClient in a 1ms LOST loop.
    cast_type = getattr(device.cast_info, "cast_type", None) if device.cast_info is not None else None
    manufacturer = getattr(device.cast_info, "manufacturer", None) if device.cast_info is not None else None
    host_info = CastInfo(
        [ServiceInfo(SERVICE_TYPE_HOST, (device.host, cast_port))],
        device.uuid,
        device.model_name,
        device.friendly_name,
        device.host,
        cast_port,
        cast_type,
        manufacturer,
    )
    return pychromecast.Chromecast(
        cast_info=host_info,
        tries=2,
        retry_wait=1,
        timeout=4,
    )


def detach_cast_listeners(cast: Any, mc: Any, tracker: Any) -> None:
    """Remove tracker from pychromecast listener lists to avoid accumulation across reloads."""
    for lst in (
        getattr(mc, "_status_listeners", None),
        getattr(getattr(getattr(cast, "socket_client", None), "receiver_controller", None), "_status_listeners", None),
        getattr(getattr(getattr(cast, "socket_client", None), "receiver_controller", None), "_launch_error_listeners", None),
        getattr(getattr(cast, "socket_client", None), "_connection_listeners", None),
    ):
        if isinstance(lst, list) and tracker in lst:
            lst.remove(tracker)


def discover_and_select_cast(
    tv_ip: str | None, discovery_timeout: float, log: VerboseLogger
) -> tuple[pychromecast.Chromecast, Any]:
    """CLI discovery/selection returning a fresh (Chromecast, browser) pair."""
    if tv_ip:
        print(f"\n=== Connecting Directly to TV ({tv_ip}) ===")
        devices, browser = discover_cast_devices(tv_ip, discovery_timeout, log)
        return create_chromecast(devices[0], browser), browser

    print(f"\n=== Discovering Chromecast / Google TV Devices ({discovery_timeout:.0f}s) ===")
    devices, browser = discover_cast_devices(None, discovery_timeout, log)

    if not devices:
        print("[FAIL] No Cast devices found via mDNS.")
        print("\nLikely causes:")
        print("  1. Hotspot / Wi-Fi client isolation (AP isolation) is blocking device-to-device discovery.")
        print("  2. The TV and laptop are on different networks, Wi-Fi bands/guest SSIDs, or subnets.")
        print("  3. A VPN is active on the laptop and intercepting local traffic or multicast.")
        print("  4. The TV / Cast receiver is asleep, powered off, or disconnected from Wi-Fi.")
        print("  5. Windows Firewall or a Public network profile is blocking mDNS (UDP 5353).")
        print("\nManual fallback (if you know the TV's IP from TV Settings -> Network -> IP address):")
        print('  python cast.py "<path-to-video>" --tv-ip 192.168.x.x')
        if browser is not None:
            browser.stop_discovery()
        raise SystemExit(1)

    print("\nDiscovered Cast devices:")
    for idx, dev in enumerate(devices, start=1):
        print(
            f"  {idx}. {dev.friendly_name} "
            f"| Model: {dev.model_name} "
            f"| IP: {dev.host}:{dev.port}"
        )

    if len(devices) == 1:
        selected = devices[0]
        print(f"\nAuto-selected the only device found: {selected.friendly_name} ({selected.host})")
        return create_chromecast(selected, browser), browser

    while True:
        raw = input(f"\nSelect a device [1-{len(devices)}] (or 'q' to quit): ").strip().lower()
        if raw == "q":
            if browser is not None:
                browser.stop_discovery()
            raise SystemExit(0)
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(devices):
                return create_chromecast(devices[idx - 1], browser), browser
        print(f"Please enter a number between 1 and {len(devices)}, or 'q'.")
