"""Windows network/firewall diagnostics (via fast winreg + .NET/COM probes) and LAN IP detection."""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
from typing import Any

if sys.platform == "win32":
    import winreg

from tvcast.config import VPN_KEYWORDS
from tvcast.logging_utils import VerboseLogger


VIRTUAL_ADAPTER_KEYWORDS = (
    "vethernet",
    "wsl",
    "hyper-v",
    "vmware",
    "virtualbox",
    "vbox",
    "docker",
    "loopback",
)

_NLM_CATEGORY_MAP = {
    0: "Public",
    1: "Private",
    2: "DomainAuthenticated",
}


def _run_powershell_json(
    script: str, timeout: int = 12, log: VerboseLogger | None = None
) -> dict[str, Any] | None:
    """Execute a PowerShell script via EncodedCommand and parse JSON output."""
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            kwargs["creationflags"] = flags
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-EncodedCommand", encoded],
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as err:
        if log:
            log.debug("NET", f"PowerShell invocation failed: {err!r}")
        return None
    if res.returncode != 0 or not res.stdout.strip():
        if log:
            log.debug("NET", f"PowerShell rc={res.returncode} stderr={res.stderr.strip()!r}")
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as err:
        if log:
            log.debug("NET", f"PowerShell JSON decode failed: {err!r}")
        return None


def rule_covers_profile(rule_profile: str, active_categories: set[str]) -> bool:
    """Return True if a Windows Firewall rule profile string applies to active profiles."""
    if not rule_profile:
        return False
    norm = rule_profile.lower()
    if "any" in norm:
        return True
    for cat in active_categories:
        cat_l = cat.lower()
        if cat_l == "domainauthenticated" and "domain" in norm:
            return True
        if cat_l in norm:
            return True
    return False


def local_port_matches(local_port: Any, target_port: int) -> bool:
    """Return True if a firewall rule LocalPort value ('Any', '8765', '8000-9000', or list) covers target_port."""
    if local_port is None:
        return False
    items = local_port if isinstance(local_port, list) else [local_port]
    for item in items:
        s = str(item).strip()
        if not s:
            continue
        if s.lower() == "any":
            return True
        if "-" in s:
            parts = s.split("-", 1)
            try:
                lo, hi = int(parts[0].strip()), int(parts[1].strip())
                if lo <= target_port <= hi:
                    return True
            except ValueError:
                continue
        else:
            try:
                if int(s) == target_port:
                    return True
            except ValueError:
                continue
    return False


def parse_firewall_registry_rule(name: str, raw_val: str) -> dict[str, Any] | None:
    """Parse a Windows Firewall registry rule string ('v2.33|Action=Allow|Active=TRUE|...') into a dict."""
    if not raw_val or "|" not in raw_val:
        return None
    action = ""
    active = ""
    direction = ""
    protocol = "Any"
    profiles: list[str] = []
    lports: list[str] = []
    app = ""
    app_pkg_id = ""
    svc = ""
    rule_name = name

    for part in raw_val.split("|"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        kl = k.lower()
        if kl == "action":
            action = v
        elif kl == "active":
            active = v
        elif kl == "dir":
            direction = v
        elif kl == "protocol":
            protocol = v
        elif kl == "profile":
            profiles.append(v)
        elif kl == "lport":
            lports.append(v)
        elif kl == "app":
            app = v
        elif kl == "apppkgid":
            app_pkg_id = v
        elif kl == "svc":
            svc = v
        elif kl == "name" and not v.startswith("@"):
            rule_name = v

    if action.lower() != "allow" or active.lower() != "true" or direction.lower() != "in":
        return None
    if protocol not in ("6", "Any", ""):
        return None
    # Skip UWP AppContainer / Windows service-scoped rules when checking Python/port reachability
    if app_pkg_id or (svc and not app):
        return None
    return {
        "DisplayName": rule_name,
        "Profile": ",".join(profiles) if profiles else "Any",
        "LocalPort": lports if lports else ["Any"],
        "Program": app or "Any",
    }


def _read_firewall_registry(log: VerboseLogger) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read Windows Firewall profile defaults and inbound Allow rules directly from registry."""
    fw_profiles: list[dict[str, Any]] = []
    parsed_rules: list[dict[str, Any]] = []
    if sys.platform != "win32":
        return fw_profiles, parsed_rules

    base = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy"
    for pname, sub in (("Domain", "DomainProfile"), ("Private", "StandardProfile"), ("Public", "PublicProfile")):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{base}\\{sub}") as key:
                enabled_val, _ = winreg.QueryValueEx(key, "EnableFirewall")
                try:
                    inbound_val, _ = winreg.QueryValueEx(key, "DefaultInboundAction")
                except FileNotFoundError:
                    inbound_val = 1  # Windows default is Block
                fw_profiles.append({
                    "Name": pname,
                    "Enabled": bool(enabled_val),
                    "DefaultInboundAction": ("Allow" if inbound_val == 0 else "Block"),
                })
        except OSError as err:
            log.debug("NET", f"Registry read failed for {sub}: {err!r}")

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{base}\\FirewallRules") as key:
            _, num_values, _ = winreg.QueryInfoKey(key)
            for idx in range(num_values):
                rname, rval, rtype = winreg.EnumValue(key, idx)
                if rtype == winreg.REG_SZ and isinstance(rval, str):
                    parsed = parse_firewall_registry_rule(rname, rval)
                    if parsed is not None:
                        parsed_rules.append(parsed)
    except OSError as err:
        log.debug("NET", f"Registry read failed for FirewallRules: {err!r}")

    return fw_profiles, parsed_rules


def _is_virtual_interface(alias: str, description: str = "") -> bool:
    hay = f"{alias} {description}".lower()
    return any(kw in hay for kw in VIRTUAL_ADAPTER_KEYWORDS)


def check_windows_networking(port: int, log: VerboseLogger, emit_header: bool = True) -> list[str]:
    """Run fast Windows network profile, firewall (via winreg), and adapter checks."""
    lines: list[str] = []

    def emit(line: str) -> None:
        lines.append(line)
        log.info(line)

    if emit_header:
        emit("\n=== Windows Networking Checks ===")
    if sys.platform != "win32":
        emit("[SKIP] Not running on Windows; skipping Windows Firewall/profile checks.")
        return lines

    # Fast .NET + COM probe (~1-2s total, avoiding slow CIM NetAdapter/NetSecurity cmdlets)
    ps_script = """
$nets = @()
try {
    $nlm = [Activator]::CreateInstance([Type]::GetTypeFromCLSID([Guid]"{DCB00C01-570F-4A9B-8D69-199FDBA5723B}"))
    $nets = @($nlm.GetNetworks(1) | ForEach-Object {
        [PSCustomObject]@{
            Name = $_.GetName()
            Category = [int]$_.GetCategory()
        }
    })
} catch {}

$fwMask = 0
try {
    $fwMask = [int](New-Object -ComObject HNetCfg.FwPolicy2).CurrentProfileTypes
} catch {}

$adapters = @([System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
    Where-Object { $_.OperationalStatus -eq 'Up' } |
    ForEach-Object {
        $nic = $_
        $nic.GetIPProperties().UnicastAddresses |
            Where-Object { $_.Address.AddressFamily -eq 'InterNetwork' } |
            ForEach-Object {
                $ip = $_.Address.ToString()
                if ($ip -ne '127.0.0.1' -and $ip -notlike '169.254.*') {
                    [PSCustomObject]@{
                        InterfaceAlias = $nic.Name
                        IPAddress = $ip
                        Description = $nic.Description
                        Status = 'Up'
                    }
                }
            }
    }
)

[PSCustomObject]@{
    Networks = $nets
    FwProfileMask = $fwMask
    Adapters = $adapters
} | ConvertTo-Json -Depth 4
"""

    data = _run_powershell_json(ps_script, timeout=10, log=log)
    if data is None:
        emit("[FAIL] Could not query Windows network interfaces via PowerShell.")
        return lines

    fw_profiles, parsed_rules = _read_firewall_registry(log)
    log.debug(
        "NET",
        f"Probe data={json.dumps(data)} fw_profiles={fw_profiles} allow_rules={len(parsed_rules)}",
    )

    networks = data.get("Networks") or []
    fw_mask = int(data.get("FwProfileMask") or 0)
    active_categories: set[str] = set()
    public_profiles: list[str] = []
    net_summary_parts: list[str] = []

    for net in networks:
        cat_num = int(net.get("Category", 0))
        cat_name = _NLM_CATEGORY_MAP.get(cat_num, "Public")
        net_name = str(net.get("Name", "Network"))
        active_categories.add(cat_name)
        net_summary_parts.append(f"{net_name}={cat_name}")
        if cat_name == "Public":
            public_profiles.append(net_name)

    if not active_categories and fw_mask:
        if fw_mask & 1:
            active_categories.add("DomainAuthenticated")
        if fw_mask & 2:
            active_categories.add("Private")
        if fw_mask & 4:
            active_categories.add("Public")
            public_profiles.append("Active profile")

    if not active_categories:
        emit("[FAIL] No active network connection profiles detected.")
    elif public_profiles:
        emit("[FAIL] Active network profile is PUBLIC: " + ", ".join(public_profiles))
        emit("       Public profiles often block mDNS device discovery and inbound TV connections.")
        emit("       Recommended: switch your Wi-Fi/network profile to Private in Windows Settings.")
    else:
        emit(f"[PASS] Active network profile(s): {', '.join(net_summary_parts)}")

    if not active_categories:
        active_categories = {"Private", "Public"}

    matching_port_rules = [
        r for r in parsed_rules
        if rule_covers_profile(str(r.get("Profile", "")), active_categories)
        and local_port_matches(r.get("LocalPort"), port)
        and str(r.get("Program") or "Any").lower() in ("any", "")
    ]

    current_py_path = os.path.normcase(os.path.realpath(sys.executable))
    matching_python_rules = [
        r for r in parsed_rules
        if "python" in str(r.get("Program", "")).lower()
        and rule_covers_profile(str(r.get("Profile", "")), active_categories)
        and local_port_matches(r.get("LocalPort", "Any"), port)
        and os.path.normcase(os.path.realpath(os.path.expandvars(str(r.get("Program", ""))))) == current_py_path
    ]

    fw_blocking_profiles: list[str] = []
    for fwp in fw_profiles:
        pname = str(fwp.get("Name", ""))
        enabled = bool(fwp.get("Enabled", True))
        inbound = str(fwp.get("DefaultInboundAction", "Block"))
        if (
            rule_covers_profile(pname, active_categories)
            and enabled
            and inbound.lower() in ("block", "notconfigured")
        ):
            fw_blocking_profiles.append(pname)

    if not fw_blocking_profiles:
        emit(f"[PASS] Windows Firewall is not blocking inbound port {port} on active profiles.")
    elif matching_port_rules:
        names = ", ".join(str(r.get("DisplayName")) for r in matching_port_rules[:3])
        emit(f"[PASS] Windows Firewall allows inbound TCP port {port} (rule: {names}).")
    elif matching_python_rules:
        names = ", ".join(str(r.get("DisplayName")) for r in matching_python_rules[:3])
        emit(
            f"[PASS] Windows Firewall has an inbound Allow rule for Python ({names}); "
            f"port {port} should be reachable."
        )
    else:
        emit(
            f"[FAIL] Windows Firewall will likely block inbound TCP port {port} "
            f"(active profile(s): {', '.join(fw_blocking_profiles)}; default inbound = Block)."
        )
        emit("       To allow it, run this command in an Administrator PowerShell (not run automatically):")
        emit(
            f'       New-NetFirewallRule -DisplayName "Laptop-to-TV Cast (HTTP {port})" '
            f'-Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile Private,Public'
        )

    adapters = data.get("Adapters") or []
    if not adapters:
        emit("[FAIL] No active non-loopback IPv4 network adapters found.")
    else:
        physical = [
            a for a in adapters
            if not _is_virtual_interface(str(a.get("InterfaceAlias", "")), str(a.get("Description", "")))
        ]
        shown = physical or adapters
        ip_list = ", ".join(f"{a.get('InterfaceAlias')}: {a.get('IPAddress')}" for a in shown)
        emit(f"[PASS] Active IPv4 interface(s): {ip_list}")

    vpn_adapters = [
        a for a in adapters
        if any(
            kw in f"{a.get('InterfaceAlias', '')} {a.get('Description', '')}".lower()
            for kw in VPN_KEYWORDS
        )
    ]
    if vpn_adapters:
        vpn_names = ", ".join(str(a.get("InterfaceAlias")) for a in vpn_adapters)
        emit(
            f"[WARN] Possible VPN adapter active ({vpn_names}). "
            "VPNs can block mDNS discovery or misroute local traffic."
        )

    return lines


def get_local_ip_for_target(target_ip: str | None) -> str:
    """Detect the laptop's active LAN IP at runtime (preferring route to target_ip)."""
    probe_targets: list[tuple[str, int]] = []
    if target_ip:
        probe_targets.append((target_ip, 8009))
    probe_targets.extend([("8.8.8.8", 80), ("192.168.1.1", 80)])

    for host, port in probe_targets:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((host, port))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except OSError:
            pass
        finally:
            sock.close()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except OSError:
        pass

    raise RuntimeError(
        "Could not detect an active local LAN IPv4 address. "
        "Ensure Wi-Fi or Hotspot is connected."
    )
