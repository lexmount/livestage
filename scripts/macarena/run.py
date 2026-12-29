"""Run or verify the 49-task MacArena suite on disposable UTM macOS clones."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import http.client
import http.server
import ipaddress
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from livestage import macarena, macarena_results  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULT_TEMPLATE = "LiveStageMacArena"
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
MAX_RESULT_BYTES = 256 * 1024
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_STAGE_FILE_BYTES = 16 * 1024 * 1024
MAX_STAGE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_STAGE_FILES = 1024
MAX_SCREENSHOT_BYTES = 32 * 1024 * 1024
MAX_GRADER_OUTPUT_BYTES = 256 * 1024
MAX_PROXY_REQUEST_BYTES = 32 * 1024 * 1024
PROXY_CLIENT_TIMEOUT_S = 30.0
MAX_GATEWAY_CONCURRENT_CONNS = 32
MAX_PROXY_CONCURRENT_REQS = 8
GRADER_WORK_DIR = "/private/var/run/livestage-grader-cwd"
GRADER_BIN_DIR = "/private/var/run/livestage-grader-bin"
_RLIMIT_TRAMPOLINE = (
    "import os, resource, sys; "
    "n = int(sys.argv[1]); "
    "resource.setrlimit(resource.RLIMIT_FSIZE, (n, n)); "
    "os.execv(sys.argv[2], sys.argv[2:])"
)
_SYSTEM_READ_SUBPATHS = (
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/dev",
    "/Library/Apple",
    "/Library/Developer",
    "/Library/Frameworks",
    "/Library/Preferences/Logging",
    "/Applications/Xcode.app",
    "/opt/homebrew",
    "/usr/local",
    "/private/etc",
    "/private/var/db/timezone",
    "/private/var/select",
    "/private/var/run/mDNSResponder",
)
_SYSTEM_METADATA_LITERALS = (
    "/",
    "/Users",
    "/Volumes",
    "/Library",
    "/Applications",
    "/System",
    "/opt",
    "/private",
    "/private/var",
    "/private/tmp",
    "/var",
    "/tmp",
    "/etc",
)


class InfraBootstrapError(RuntimeError):
    """Raised for VM setup or pre-action provider failures that may be retried on resume."""


_HOST_SHARE_KEYS = frozenset(
    {
        "ShareURL",
        "DirectoryShareUrl",
        "DirectoryShareBookmark",
        "HostPath",
        "MountTag",
        "ShareName",
    }
)
_EXTERNAL_DRIVE_KEYS = frozenset(
    {
        "ImagePath",
        "Path",
        "URL",
        "RawImageURL",
        "Bookmark",
        "ShareURL",
    }
)
DEFAULT_PRIVATE_IPV4_CIDRS = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "255.255.255.255/32",
)
_UTM_LIST_ROW = re.compile(
    r"^\s*([0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})\s+(\S+)\s+(.+?)\s*$"
)


def _check_bundle_tree(bundle_dir: Path) -> Path:
    if bundle_dir.is_symlink() or not bundle_dir.is_dir():
        raise ValueError(f"UTM bundle must be a real non-symlink directory: {bundle_dir}")
    bundle_root = bundle_dir.resolve()
    plist_file = bundle_dir / "config.plist"
    if plist_file.is_symlink() or not plist_file.is_file():
        raise ValueError(f"Missing regular config.plist in UTM bundle: {plist_file}")
    for dirpath, dirnames, filenames in os.walk(bundle_dir, followlinks=False):
        base = Path(dirpath)
        for dname in dirnames:
            dp = base / dname
            st = dp.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"UTM bundle contains symlink or non-directory entry: {dp}")
            if not dp.resolve().is_relative_to(bundle_root):
                raise ValueError(f"UTM bundle directory escapes bundle root: {dp}")
        for fname in filenames:
            fp = base / fname
            st = fp.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise ValueError(f"UTM bundle contains symlink or special file: {fp}")
            if not fp.resolve().is_relative_to(bundle_root):
                raise ValueError(f"UTM bundle file escapes bundle root: {fp}")
    return bundle_root


def _check_no_external_refs(node, *, section: str, allow_clipboard_flag: bool = False) -> None:
    if isinstance(node, dict):
        for raw_k, val in node.items():
            key = str(raw_k)
            if key == "ClipboardSharing":
                if not allow_clipboard_flag and bool(val):
                    raise ValueError(f"UTM template leaves ClipboardSharing enabled in {section}")
                continue
            if key == "DirectoryShareMode":
                if val not in (None, "", "None", 0, False):
                    raise ValueError(
                        f"UTM template enables host directory sharing ({key}={val!r}) in {section}"
                    )
                continue
            if key == "SharedDirectories":
                if not isinstance(val, list) or len(val) > 0:
                    raise ValueError(f"UTM template contains host SharedDirectories in {section}")
                continue
            if key in _HOST_SHARE_KEYS and val not in (None, "", b"", [], {}):
                raise ValueError(f"UTM template contains host share reference {key} in {section}")
            if isinstance(val, bytes) and val:
                raise ValueError(
                    f"UTM template contains opaque bookmark/binary attachment {key} in {section}"
                )
            _check_no_external_refs(
                val,
                section=f"{section}.{key}",
                allow_clipboard_flag=allow_clipboard_flag,
            )
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _check_no_external_refs(
                item,
                section=f"{section}[{idx}]",
                allow_clipboard_flag=allow_clipboard_flag,
            )
    elif isinstance(node, str):
        stripped = node.strip()
        if (
            stripped.startswith(("/", "~"))
            or "://" in stripped
            or ".." in Path(stripped).parts
        ):
            raise ValueError(
                f"UTM template references external host path or URL in {section}: {stripped!r}"
            )


def _validate_drives(cfg: dict, bundle_root: Path) -> None:
    for key in ("Drive", "Drives"):
        if key not in cfg or cfg[key] is None:
            continue
        drives = cfg[key]
        if not isinstance(drives, list):
            raise ValueError(f"Invalid {key} section in UTM config.plist")
        for idx, drv in enumerate(drives):
            if not isinstance(drv, dict):
                raise ValueError(f"Invalid drive entry {key}[{idx}] in UTM config.plist")
            for bad_k in _EXTERNAL_DRIVE_KEYS:
                if drv.get(bad_k) not in (None, "", b""):
                    raise ValueError(
                        f"UTM template drive {key}[{idx}] references external storage via {bad_k}"
                    )
            img_name = drv.get("ImageName")
            img_type = str(drv.get("ImageType") or "")
            if img_name in (None, ""):
                if img_type not in ("", "None"):
                    raise ValueError(
                        f"UTM template drive {key}[{idx}] lacks bundle-local ImageName ({img_type!r})"
                    )
                continue
            if (
                not isinstance(img_name, str)
                or "/" in img_name
                or "\\" in img_name
                or img_name in (".", "..")
                or img_name.startswith("~")
                or "://" in img_name
            ):
                raise ValueError(
                    f"UTM template drive {key}[{idx}] has non-local ImageName: {img_name!r}"
                )
            candidates = [bundle_root / "Data" / img_name, bundle_root / "Images" / img_name]
            matched = [
                c
                for c in candidates
                if not c.is_symlink() and c.is_file() and c.resolve().is_relative_to(bundle_root)
            ]
            if not matched:
                raise ValueError(
                    f"UTM template drive {key}[{idx}] backing file missing inside bundle: {img_name!r}"
                )
            _check_no_external_refs(drv, section=f"{key}[{idx}]")


def _validate_networks(cfg: dict) -> None:
    for key in ("Network", "Networks"):
        if key not in cfg or cfg[key] is None:
            continue
        nics = cfg[key]
        if not isinstance(nics, list):
            raise ValueError(f"Invalid {key} section in UTM config.plist")
        for idx, nic in enumerate(nics):
            if not isinstance(nic, dict):
                raise ValueError(f"Invalid network entry {key}[{idx}] in UTM config.plist")
            for mode_key in ("Mode", "NetworkMode"):
                mode_val = nic.get(mode_key)
                if mode_val not in (None, "", "Shared", "Emulated"):
                    raise ValueError(
                        f"UTM template {key}[{idx}] uses disallowed {mode_key}={mode_val!r} "
                        "(only isolated Shared/Emulated NAT is permitted)"
                    )
            pfw = nic.get("PortForward")
            if pfw not in (None, []):
                raise ValueError(f"UTM template {key}[{idx}] defines host PortForward rules")
            _check_no_external_refs(nic, section=f"{key}[{idx}]")


def _validate_platform_identity(node, *, section: str, allowed_keys: frozenset[str]) -> None:
    if not isinstance(node, dict):
        raise ValueError(f"Expected dictionary in {section}")
    unknown = set(node) - allowed_keys
    if unknown:
        raise ValueError(
            f"Unexpected platform field(s) {sorted(unknown)!r} in {section}"
        )
    for key, val in node.items():
        if not isinstance(val, bytes) or not (1 <= len(val) <= 65536):
            raise ValueError(
                f"Invalid platform identity data for {section}.{key} (expected non-empty bytes)"
            )


def _validate_boot_section(
    boot_cfg, *, section: str, allow_clipboard_flag: bool = False
) -> None:
    if not isinstance(boot_cfg, dict):
        raise ValueError(f"Invalid {section} section in UTM config.plist")
    rest = dict(boot_cfg)
    if "MacPlatform" in rest and rest["MacPlatform"] is not None:
        _validate_platform_identity(
            rest.pop("MacPlatform"),
            section=f"{section}.MacPlatform",
            allowed_keys=frozenset({"HardwareModel", "MachineIdentifier"}),
        )
    if "GenericPlatform" in rest and rest["GenericPlatform"] is not None:
        _validate_platform_identity(
            rest.pop("GenericPlatform"),
            section=f"{section}.GenericPlatform",
            allowed_keys=frozenset({"MachineIdentifier"}),
        )
    _check_no_external_refs(
        rest,
        section=section,
        allow_clipboard_flag=allow_clipboard_flag,
    )


def validate_utm_template(bundle_dir: Path, *, allow_pre_seal_clipboard: bool = False) -> dict:
    """Validate that a UTM bundle has valid identity and zero host shares, bridged NICs or external storage."""
    bundle_root = _check_bundle_tree(bundle_dir)
    raw = (bundle_dir / "config.plist").read_bytes()
    try:
        cfg = plistlib.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Malformed UTM config.plist in {bundle_dir}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ValueError(f"UTM config.plist root must be a dictionary: {bundle_dir}")

    info = cfg.get("Information")
    if not isinstance(info, dict):
        raise ValueError(f"Missing Information section in UTM config.plist: {bundle_dir}")
    raw_uuid = info.get("UUID")
    if not isinstance(raw_uuid, str) or not raw_uuid.strip():
        raise ValueError(f"Missing Information.UUID in UTM config.plist: {bundle_dir}")
    try:
        _ = uuid.UUID(raw_uuid.strip())
    except ValueError as exc:
        raise ValueError(
            f"Malformed Information.UUID {raw_uuid!r} in UTM config.plist: {bundle_dir}"
        ) from exc
    raw_name = info.get("Name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError(f"Missing Information.Name in UTM config.plist: {bundle_dir}")
    if (
        not allow_pre_seal_clipboard
        and bundle_dir.suffix == ".utm"
        and raw_name != bundle_dir.stem
    ):
        raise ValueError(
            f"UTM bundle stem {bundle_dir.stem!r} differs from Information.Name {raw_name!r}"
        )

    qemu = cfg.get("QEMU")
    if isinstance(qemu, dict) and qemu.get("AdditionalArguments"):
        raise ValueError("UTM template cannot specify custom QEMU AdditionalArguments")

    _validate_drives(cfg, bundle_root)
    _validate_networks(cfg)
    for sec in ("Sharing", "QEMU", "Serial", "FileDrives", "SharedDirectories"):
        if sec in cfg and cfg[sec] is not None:
            _check_no_external_refs(
                cfg[sec],
                section=sec,
                allow_clipboard_flag=allow_pre_seal_clipboard,
            )
    if "Virtualization" in cfg and cfg["Virtualization"] is not None:
        virt_cfg = cfg["Virtualization"]
        if not isinstance(virt_cfg, dict):
            raise ValueError("Invalid Virtualization section in UTM config.plist")
        virt_rest = dict(virt_cfg)
        if "MacPlatform" in virt_rest and virt_rest["MacPlatform"] is not None:
            _validate_platform_identity(
                virt_rest.pop("MacPlatform"),
                section="Virtualization.MacPlatform",
                allowed_keys=frozenset({"HardwareModel", "MachineIdentifier"}),
            )
        if "Boot" in virt_rest and virt_rest["Boot"] is not None:
            _validate_boot_section(
                virt_rest.pop("Boot"),
                section="Virtualization.Boot",
                allow_clipboard_flag=allow_pre_seal_clipboard,
            )
        _check_no_external_refs(
            virt_rest,
            section="Virtualization",
            allow_clipboard_flag=allow_pre_seal_clipboard,
        )
    sys_cfg = cfg.get("System")
    if isinstance(sys_cfg, dict):
        if "MacPlatform" in sys_cfg and sys_cfg["MacPlatform"] is not None:
            _validate_platform_identity(
                sys_cfg["MacPlatform"],
                section="System.MacPlatform",
                allowed_keys=frozenset({"HardwareModel", "MachineIdentifier"}),
            )
        if "GenericPlatform" in sys_cfg and sys_cfg["GenericPlatform"] is not None:
            _validate_platform_identity(
                sys_cfg["GenericPlatform"],
                section="System.GenericPlatform",
                allowed_keys=frozenset({"MachineIdentifier"}),
            )
        if "Boot" in sys_cfg and sys_cfg["Boot"] is not None:
            _validate_boot_section(
                sys_cfg["Boot"],
                section="System.Boot",
                allow_clipboard_flag=allow_pre_seal_clipboard,
            )
    return cfg


def sanitize_and_seal_utm_template(
    src_bundle: Path,
    dst_bundle: Path,
    *,
    name: str,
    vm_uuid: str | None = None,
    mac_addr: str | None = None,
) -> str:
    """Validate a source UTM bundle, strip host-facing attachments on dst, and return sealed UUID."""
    validate_utm_template(src_bundle, allow_pre_seal_clipboard=True)
    cfg = plistlib.loads((dst_bundle / "config.plist").read_bytes())
    if not isinstance(cfg, dict):
        raise ValueError("UTM config.plist root must be a dictionary")

    sealed_uuid = str(uuid.UUID(vm_uuid) if vm_uuid else uuid.uuid4()).upper()
    info = dict(cfg.get("Information") or {})
    info["Name"] = name
    info["UUID"] = sealed_uuid
    cfg["Information"] = info

    virt = dict(cfg.get("Virtualization") or {})
    virt["ClipboardSharing"] = False
    virt.pop("SharedDirectories", None)
    virt.pop("DirectoryShareMode", None)
    virt.pop("DirectoryShareReadOnly", None)
    for k in list(virt):
        if k in _HOST_SHARE_KEYS:
            virt.pop(k, None)
    boot_v = virt.get("Boot")
    if isinstance(boot_v, dict):
        boot_v = dict(boot_v)
        boot_v.pop("MACRecoveryIpswURL", None)
        boot_v.pop("IPSWURL", None)
        virt["Boot"] = boot_v
    cfg["Virtualization"] = virt

    if "Sharing" in cfg and isinstance(cfg["Sharing"], dict):
        sharing = dict(cfg["Sharing"])
        sharing["ClipboardSharing"] = False
        sharing["DirectoryShareMode"] = "None"
        sharing["SharedDirectories"] = []
        for k in list(sharing):
            if k in _HOST_SHARE_KEYS or "Bookmark" in k or "Url" in k or "URL" in k:
                sharing.pop(k, None)
        cfg["Sharing"] = sharing

    sys_cfg = cfg.get("System")
    if isinstance(sys_cfg, dict) and isinstance(sys_cfg.get("Boot"), dict):
        sys_cfg = dict(sys_cfg)
        boot_s = dict(sys_cfg["Boot"])
        boot_s.pop("MACRecoveryIpswURL", None)
        boot_s.pop("IPSWURL", None)
        sys_cfg["Boot"] = boot_s
        cfg["System"] = sys_cfg

    displays = cfg.get("Display")
    if isinstance(displays, list) and displays and isinstance(displays[0], dict):
        displays = list(displays)
        d0 = dict(displays[0])
        d0["DynamicResolution"] = False
        displays[0] = d0
        cfg["Display"] = displays

    rand_mac = mac_addr or ("02:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(5)))
    nets = cfg.get("Network")
    if isinstance(nets, list) and nets:
        cleaned_nets = []
        for idx, entry in enumerate(nets):
            if not isinstance(entry, dict):
                raise ValueError(f"Invalid Network[{idx}] entry in UTM config.plist")
            ncopy = dict(entry)
            if idx == 0:
                ncopy["MacAddress"] = rand_mac
            if "NetworkMode" in ncopy:
                ncopy["NetworkMode"] = "Shared"
            else:
                ncopy["Mode"] = "Shared"
            ncopy.pop("PortForward", None)
            cleaned_nets.append(ncopy)
        cfg["Network"] = cleaned_nets

    _atomic_write_bytes(dst_bundle / "config.plist", plistlib.dumps(cfg))
    validate_utm_template(dst_bundle)
    return sealed_uuid


def parse_utmctl_list(output: str) -> list[dict]:
    entries = []
    for line in output.splitlines():
        m = _UTM_LIST_ROW.match(line)
        if not m:
            continue
        entries.append(
            {
                "uuid": str(uuid.UUID(m.group(1))).upper(),
                "status": m.group(2).strip().lower(),
                "name": m.group(3).strip(),
            }
        )
    return entries


def _utm_documents_dir() -> Path:
    return Path.home() / "Library/Containers/com.utmapp.UTM/Data/Documents"


def ensure_utm_name_available(name: str, *, allow_bundle: Path | None = None) -> None:
    """Reject pre-existing UTM registrations or default-container bundles sharing `name`."""
    default_doc = _utm_documents_dir() / f"{name}.utm"
    if (default_doc.exists() or default_doc.is_symlink()) and (
        allow_bundle is None
        or default_doc.is_symlink()
        or default_doc.resolve() != allow_bundle.resolve()
    ):
        raise ValueError(
            f"Conflicting UTM bundle exists at {default_doc}; remove or rename it first"
        )
    entries = parse_utmctl_list(utmctl("list"))
    conflicts = [e for e in entries if e["name"] == name]
    if conflicts:
        raise ValueError(
            f"UTM already has a registered VM named {name!r} ({conflicts[0]['uuid']}); "
            "unregister or choose a distinct template name"
        )


def resolve_registered_vm(
    bundle_dir: Path, *, require_stopped: bool = False
) -> tuple[str, str]:
    """Verify `bundle_dir` and bind unambiguously to its registered UTM UUID."""
    cfg = validate_utm_template(bundle_dir)
    expected_uuid = str(uuid.UUID(cfg["Information"]["UUID"])).upper()
    expected_name = str(cfg["Information"]["Name"])

    default_doc = _utm_documents_dir() / f"{expected_name}.utm"
    if (default_doc.exists() or default_doc.is_symlink()) and (
        default_doc.is_symlink() or default_doc.resolve() != bundle_dir.resolve()
    ):
        raise ValueError(
            f"Ambiguous UTM bundle on disk at {default_doc} conflicts with {bundle_dir}"
        )

    entries = parse_utmctl_list(utmctl("list"))
    uuid_matches = [e for e in entries if e["uuid"] == expected_uuid]
    name_matches = [e for e in entries if e["name"] == expected_name]
    if len(uuid_matches) != 1:
        raise ValueError(
            f"Validated template UUID {expected_uuid} ({bundle_dir}) is not registered in UTM"
        )
    if any(e["uuid"] != expected_uuid for e in name_matches):
        raise ValueError(
            f"Ambiguous UTM registration for {expected_name!r}: multiple VMs share that name"
        )
    entry = uuid_matches[0]
    if entry["name"] != expected_name:
        raise ValueError(
            f"Registered UTM VM {expected_uuid} has name {entry['name']!r}, expected {expected_name!r}"
        )
    if require_stopped and entry["status"] != "stopped":
        raise RuntimeError(
            f"UTM template {expected_uuid} ({expected_name}) must be stopped before cloning "
            f"(found status={entry['status']!r})"
        )
    return expected_uuid, expected_name


def locate_and_validate_clone(
    template_bundle: Path, clone_name: str, template_uuid: str
) -> tuple[str, Path]:
    """Resolve the cloned VM's UUID and validate its on-disk .utm bundle before boot."""
    entries = parse_utmctl_list(utmctl("list"))
    matches = [e for e in entries if e["name"] == clone_name]
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected unique cloned UTM registration for {clone_name!r}, found {len(matches)}"
        )
    clone_uuid = matches[0]["uuid"]
    if clone_uuid == template_uuid:
        raise ValueError(f"Cloned VM {clone_name!r} reused template UUID {template_uuid}")

    search_dirs = [template_bundle.resolve().parent, _utm_documents_dir()]
    found_bundles: list[Path] = []
    seen_resolved: set[Path] = set()
    for sdir in search_dirs:
        cand = sdir / f"{clone_name}.utm"
        if cand.is_symlink():
            raise ValueError(f"Cloned UTM bundle cannot be a symlink: {cand}")
        if not cand.is_dir():
            continue
        rcand = cand.resolve()
        if rcand in seen_resolved:
            continue
        seen_resolved.add(rcand)
        pfile = cand / "config.plist"
        if pfile.is_symlink() or not pfile.is_file():
            continue
        cand_cfg = plistlib.loads(pfile.read_bytes())
        cand_info = cand_cfg.get("Information") if isinstance(cand_cfg, dict) else None
        raw_cu = cand_info.get("UUID") if isinstance(cand_info, dict) else None
        if isinstance(raw_cu, str):
            with contextlib.suppress(ValueError):
                if str(uuid.UUID(raw_cu)).upper() == clone_uuid:
                    found_bundles.append(cand)
    if len(found_bundles) != 1:
        raise ValueError(
            f"Unable to uniquely bind cloned UTM bundle on disk for {clone_name!r} ({clone_uuid})"
        )
    clone_bundle = found_bundles[0]
    validate_utm_template(clone_bundle)
    return clone_uuid, clone_bundle


def discover_host_blocked_cidrs() -> tuple[str, ...]:
    """Discover non-loopback host IPv4 addresses and attached subnets to block from guest egress."""
    cidrs: set[str] = set(DEFAULT_PRIVATE_IPV4_CIDRS)
    for cmd in (["/sbin/ifconfig"], ["ip", "-4", "-o", "addr", "show"]):
        try:
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        for m in re.finditer(
            r"\binet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)(?:/([0-9]{1,2})|\s+netmask\s+(0x[0-9a-fA-F]{8}|[0-9.]+))?",
            out,
        ):
            ip_s, plen_s, mask_s = m.group(1), m.group(2), m.group(3)
            with contextlib.suppress(ValueError):
                addr = ipaddress.IPv4Address(ip_s)
                if addr.is_loopback:
                    continue
                cidrs.add(f"{addr}/32")
                if plen_s is not None:
                    iface = ipaddress.IPv4Interface(f"{ip_s}/{int(plen_s)}")
                elif mask_s and mask_s.lower().startswith("0x"):
                    mask_int = int(mask_s, 16)
                    mask_ip = ipaddress.IPv4Address(mask_int)
                    iface = ipaddress.IPv4Interface(f"{ip_s}/{mask_ip}")
                elif mask_s:
                    iface = ipaddress.IPv4Interface(f"{ip_s}/{mask_s}")
                else:
                    continue
                if iface.network.prefixlen >= 8:
                    cidrs.add(str(iface.network))
        break
    return tuple(sorted(cidrs))


def build_guest_pf_conf(
    *,
    extra_blocked_cidrs: tuple[str, ...] = (),
    dns_servers: tuple[str, ...] = (),
) -> str:
    """Build a macOS pf firewall ruleset isolating the host and LAN from guest-originated traffic."""
    merged_nets: list[str] = []
    for raw in (*DEFAULT_PRIVATE_IPV4_CIDRS, *extra_blocked_cidrs):
        net = ipaddress.IPv4Network(raw.strip(), strict=False)
        s = str(net)
        if s not in merged_nets:
            merged_nets.append(s)
    valid_dns: list[str] = []
    for raw_dns in dns_servers:
        addr = ipaddress.IPv4Address(raw_dns.strip())
        s = str(addr)
        if s not in valid_dns:
            valid_dns.append(s)

    lines = [
        f"table <livestage_private> const {{ {', '.join(merged_nets)} }}",
    ]
    if valid_dns:
        lines.append(f"table <livestage_dns> const {{ {', '.join(valid_dns)} }}")
    lines.extend(
        [
            "pass quick on lo0 all",
            "block return out quick inet6 all",
            "pass in quick inet proto tcp from any to any port { 22, 5000, 9222 } flags S/SA keep state",
            "pass out quick inet proto udp from any port 68 to any port 67 keep state",
        ]
    )
    if valid_dns:
        lines.append(
            "pass out quick inet proto { tcp, udp } from any to <livestage_dns> port 53 keep state"
        )
    lines.extend(
        [
            "block return out quick inet from any to <livestage_private>",
            "pass out quick inet proto { tcp, udp } from any to any keep state",
            "block return out quick all",
        ]
    )
    return "\n".join(lines) + "\n"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
_FORBIDS_CDP = re.compile(
    r"\b(?:do not|don['’]t|never|must not|cannot|without)\b[^.;\n]{0,160}"
    r"\b(?:dev(?:eloper)?[ -]?tools?|devtools|cdp|chrome devtools protocol)\b",
    re.IGNORECASE,
)


@contextlib.contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def guest_http(ip: str, endpoint: str, payload: dict | None = None, timeout: float = 30.0):
    url = f"http://{ip}:5000{endpoint}"
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    with _NO_PROXY.open(req, timeout=timeout) as resp:
        return resp.read()


def upload_guest_file(ip: str, local_file: Path, guest_path: str, timeout: float = 60.0) -> None:
    """Upload a task fixture through the guest server /setup/upload endpoint."""
    if not local_file.is_file():
        raise FileNotFoundError(f"Missing task upload fixture: {local_file}")
    boundary = f"----LiveStageMacArena{os.getpid()}{int(time.time() * 1000)}"
    filename = Path(guest_path).name or local_file.name
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="file_path"\r\n\r\n',
            guest_path.encode("utf-8"),
            f"\r\n--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file_data"; filename="{filename}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n",
            local_file.read_bytes(),
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    req = urllib.request.Request(
        f"http://{ip}:5000/setup/upload",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with _NO_PROXY.open(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Guest file upload failed ({resp.status}) for {guest_path}")


def run_guest_bash(ip: str, script: str, timeout: int = 30) -> dict:
    raw = guest_http(
        ip,
        "/run_bash_script",
        {"script": script, "timeout": timeout, "working_dir": None},
        timeout=float(timeout + 60),
    )
    return json.loads(raw.decode("utf-8", errors="replace"))


def _ssh_base_opts(identity_file: Path) -> list[str]:
    return [
        "-i",
        str(identity_file),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
    ]


def _communicate_bounded(
    proc: subprocess.Popen,
    *,
    input_bytes: bytes | None = None,
    max_stdout: int,
    max_stderr: int,
    timeout: float,
) -> tuple[bytes, bytes, bool, bool]:
    """Communicate with a subprocess while bounding buffered stdout/stderr in memory."""
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_total = 0
    err_total = 0
    out_over = False
    err_over = False

    def reader(pipe, chunks: list[bytes], limit: int, is_err: bool) -> None:
        nonlocal out_total, err_total, out_over, err_over
        if pipe is None:
            return
        try:
            while True:
                piece = pipe.read(32768)
                if not piece:
                    break
                cur = err_total if is_err else out_total
                if cur < limit:
                    take = piece[: limit - cur]
                    chunks.append(take)
                    if len(take) < len(piece):
                        if is_err:
                            err_over = True
                        else:
                            out_over = True
                else:
                    if is_err:
                        err_over = True
                    else:
                        out_over = True
                if is_err:
                    err_total += len(piece)
                else:
                    out_total += len(piece)
        finally:
            with contextlib.suppress(OSError):
                pipe.close()

    t_out = threading.Thread(
        target=reader, args=(proc.stdout, out_chunks, max_stdout, False), daemon=True
    )
    t_err = threading.Thread(
        target=reader, args=(proc.stderr, err_chunks, max_stderr, True), daemon=True
    )
    t_out.start()
    t_err.start()
    if proc.stdin is not None:
        try:
            if input_bytes:
                proc.stdin.write(input_bytes)
            proc.stdin.close()
        except OSError:
            with contextlib.suppress(OSError):
                proc.stdin.close()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        raise
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    return b"".join(out_chunks), b"".join(err_chunks), out_over, err_over


def provision_grader_channel(ip: str, bootstrap_key: Path, grader_dir: Path) -> Path:
    """Install a root-only grading SSH key and revoke admin privilege escalation before trial start."""
    grader_key = grader_dir / "grader_root_ed25519"
    subprocess.run(
        [
            "/usr/bin/ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "livestage-grader",
            "-f",
            str(grader_key),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    grader_key.chmod(0o600)
    pub_line = (grader_dir / "grader_root_ed25519.pub").read_text(encoding="utf-8").strip()
    blocked_cidrs = ", ".join(discover_host_blocked_cidrs())
    lockdown_script = (
        "set -eu\n"
        "umask 077\n"
        "mkdir -p /var/root/.ssh /etc/ssh/sshd_config.d /etc/pf.anchors\n"
        "cat > /var/root/.ssh/authorized_keys <<'EOF_KEY'\n"
        f"{pub_line}\n"
        "EOF_KEY\n"
        "chown -R root:wheel /var/root/.ssh\n"
        "chmod 700 /var/root/.ssh\n"
        "chmod 600 /var/root/.ssh/authorized_keys\n"
        "if [ ! -f /etc/ssh/sshd_config.d/99-livestage-grader.conf ]; then\n"
        "  printf 'PermitRootLogin prohibit-password\\n' > /etc/ssh/sshd_config.d/99-livestage-grader.conf\n"
        "  chmod 644 /etc/ssh/sshd_config.d/99-livestage-grader.conf\n"
        "  launchctl kickstart -k system/com.openssh.sshd 2>/dev/null || true\n"
        "fi\n"
        "DNS_LIST=$(awk '/^nameserver[[:space:]]+[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$/ {print $2}' /etc/resolv.conf 2>/dev/null | paste -sd ',' - | sed 's/,/, /g' || true)\n"
        "{\n"
        f"  printf 'table <livestage_private> const {{ {blocked_cidrs} }}\\n'\n"
        '  if [ -n "$DNS_LIST" ]; then\n'
        '    printf "table <livestage_dns> const { %s }\\n" "$DNS_LIST"\n'
        "  fi\n"
        "  printf 'pass quick on lo0 all\\n'\n"
        "  printf 'block return out quick inet6 all\\n'\n"
        "  printf 'pass in quick inet proto tcp from any to any port { 22, 5000, 9222 } flags S/SA keep state\\n'\n"
        "  printf 'pass out quick inet proto udp from any port 68 to any port 67 keep state\\n'\n"
        '  if [ -n "$DNS_LIST" ]; then\n'
        "    printf 'pass out quick inet proto { tcp, udp } from any to <livestage_dns> port 53 keep state\\n'\n"
        "  fi\n"
        "  printf 'block return out quick inet from any to <livestage_private>\\n'\n"
        "  printf 'pass out quick inet proto { tcp, udp } from any to any keep state\\n'\n"
        "  printf 'block return out quick all\\n'\n"
        "} > /etc/pf.anchors/com.livestage.isolation\n"
        "chown root:wheel /etc/pf.anchors/com.livestage.isolation\n"
        "chmod 600 /etc/pf.anchors/com.livestage.isolation\n"
        "/sbin/pfctl -nf /etc/pf.anchors/com.livestage.isolation\n"
        "/sbin/pfctl -Ef /etc/pf.anchors/com.livestage.isolation >/dev/null 2>&1 || (\n"
        "  /sbin/pfctl -f /etc/pf.anchors/com.livestage.isolation >/dev/null 2>&1\n"
        "  /sbin/pfctl -e >/dev/null 2>&1 || true\n"
        ")\n"
        "/sbin/pfctl -s info 2>/dev/null | grep -qi 'Status: Enabled'\n"
        "/sbin/pfctl -s rules 2>/dev/null | grep -q 'livestage_private'\n"
        "chown -R root:wheel /opt/homebrew /usr/local 2>/dev/null || true\n"
        "chmod -R go-w /opt/homebrew /usr/local 2>/dev/null || true\n"
        "chown root:wheel /Applications 2>/dev/null || true\n"
        "chmod 0755 /Applications 2>/dev/null || true\n"
        f"mkdir -p {GRADER_WORK_DIR} {GRADER_BIN_DIR}\n"
        f"rm -rf {GRADER_WORK_DIR}/* {GRADER_WORK_DIR}/.[!.]* {GRADER_WORK_DIR}/..?* 2>/dev/null || true\n"
        f"cat > {GRADER_BIN_DIR}/python3 <<'EOF_PY'\n"
        "#!/bin/sh\n"
        "for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do\n"
        '  if [ -x "$candidate" ]; then\n'
        '    exec "$candidate" -I "$@"\n'
        "  fi\n"
        "done\n"
        'echo "No root-owned python3 interpreter found" >&2\n'
        "exit 127\n"
        "EOF_PY\n"
        f"cp {GRADER_BIN_DIR}/python3 {GRADER_BIN_DIR}/python\n"
        f"chown -R root:wheel {GRADER_WORK_DIR} {GRADER_BIN_DIR}\n"
        f"chmod 0555 {GRADER_WORK_DIR} {GRADER_BIN_DIR} {GRADER_BIN_DIR}/python3 {GRADER_BIN_DIR}/python\n"
        "printf 'Defaults !lecture\\nroot ALL=(ALL) ALL\\n' > /etc/sudoers.livestage\n"
        "chown root:wheel /etc/sudoers.livestage\n"
        "chmod 440 /etc/sudoers.livestage\n"
        "/usr/sbin/visudo -cf /etc/sudoers.livestage >/dev/null\n"
        "mv /etc/sudoers.livestage /etc/sudoers\n"
        "rm -rf /etc/sudoers.d/*\n"
        "dseditgroup -o edit -d admin -t user admin 2>/dev/null || true\n"
        "dseditgroup -o edit -d admin -t user wheel 2>/dev/null || true\n"
        'RAND_PW=$(head -c 32 /dev/urandom | base64 | tr -d "\\n")\n'
        'dscl . -passwd /Users/admin "$RAND_PW" 2>/dev/null || true\n'
        "ADMIN_UID=$(/usr/bin/id -u admin)\n"
        "/bin/ps -axo pid= > /var/root/.livestage-baseline-pids\n"
        "{\n"
        '  /bin/launchctl asuser "$ADMIN_UID" /bin/launchctl list 2>/dev/null | awk \'NR>1 && NF>=3 {print $3}\'\n'
        '  /bin/launchctl print "gui/$ADMIN_UID" 2>/dev/null | awk \'/^[[:space:]]+(-|[0-9]+)[[:space:]]+-?[0-9]+[[:space:]]+/ {print $3}\'\n'
        '  /bin/launchctl print "user/$ADMIN_UID" 2>/dev/null | awk \'/^[[:space:]]+(-|[0-9]+)[[:space:]]+-?[0-9]+[[:space:]]+/ {print $3}\'\n'
        "} | sort -u > /var/root/.livestage-baseline-launchd || true\n"
        "/usr/bin/touch /var/root/.livestage-trial-start\n"
        "chmod 600 /var/root/.livestage-baseline-pids /var/root/.livestage-baseline-launchd /var/root/.livestage-trial-start\n"
    )
    subprocess.run(
        [
            "/usr/bin/ssh",
            "-T",
            *_ssh_base_opts(bootstrap_key),
            f"admin@{ip}",
            "sudo -n /bin/sh -s",
        ],
        input=lockdown_script,
        text=True,
        capture_output=True,
        check=True,
        timeout=90,
    )
    verify = subprocess.run(
        [
            "/usr/bin/ssh",
            "-T",
            *_ssh_base_opts(grader_key),
            f"root@{ip}",
            (
                'test "$(/usr/bin/id -u)" = 0 '
                "&& ! /usr/bin/sudo -n -u admin /usr/bin/sudo -n true 2>/dev/null "
                "&& /sbin/pfctl -s info 2>/dev/null | /usr/bin/grep -qi 'Status: Enabled' "
                "&& /sbin/pfctl -s rules 2>/dev/null | /usr/bin/grep -q 'livestage_private'"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if verify.returncode != 0:
        raise RuntimeError(
            f"Unable to verify independent root grading channel: {verify.stderr.strip()[:200]}"
        )
    return grader_key


_VERIFIED_APPLE_KEEP_APPS = (
    "/System/Applications/Notes.app/",
    "/System/Applications/Contacts.app/",
    "/System/Applications/Calendar.app/",
    "/System/Applications/Reminders.app/",
    "/System/Applications/Preview.app/",
    "/System/Applications/Calculator.app/",
    "/System/Applications/Clock.app/",
    "/System/Applications/System Settings.app/",
    "/System/Library/CoreServices/Finder.app/",
    "/System/Library/CoreServices/System Events.app/",
)
_APPLE_SYSTEM_SERVICE_PREFIXES = (
    "/System/Library/",
    "/Library/Apple/",
    "/usr/libexec/",
    "/usr/sbin/",
)
_EXECUTION_HOST_MARKERS = (
    "/Terminal.app/",
    "/Script Editor.app/",
    "/Automator.app/",
    "/Shortcuts.app/",
    "Automator",
    "Shortcut",
    "Workflow",
    "ScriptMonitor",
    "scriptrunner",
    "JavaScriptCore.framework",
    "Ruby.framework",
    "WebKit.WebContent",
    "Helper (Plugin)",
    "UI Harness Mac Tools.app",
)
_KILL_BASENAMES = frozenset(
    {
        "sshd",
        "sshd-session",
        "osascript",
        "automator",
        "shortcuts",
        "jsc",
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "csh",
        "tcsh",
        "sleep",
        "nohup",
        "BackgroundShortcutRunner",
        "Automator Runner",
    }
)
_INTERPRETER_PREFIXES = ("python", "ruby", "perl", "php", "lua", "node", "deno", "bun", "tclsh")
_ROOT_JUPYTER_BINS = frozenset({"jupyter", "jupyter-notebook", "jupyter-lab", "jupyter-server"})
_ROOT_BIN_PREFIXES = ("/opt/homebrew/", "/usr/local/")
_ROOT_INTERP_PREFIXES = ("/opt/homebrew/", "/usr/local/", "/Library/")


def _normalize_verified_exe_path(exe_path: str) -> str:
    exe = exe_path.strip()
    if exe.endswith(" (deleted)"):
        exe = exe[: -len(" (deleted)")]
    for prefix in ("/System/Volumes/Preboot/Cryptexes/App", "/System/Volumes/Data"):
        if exe.startswith(prefix + "/"):
            exe = exe[len(prefix) :]
    return exe


def resolve_os_executable_path(pid: int) -> str:
    """Return the OS-kernel-verified executable path for `pid` (immune to argv[0] spoofing)."""
    if pid <= 0:
        return ""
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, AttributeError):
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
            buf = ctypes.create_string_buffer(4096)
            res = libproc.proc_pidpath(ctypes.c_int(pid), buf, ctypes.c_uint32(4096))
            if res > 0:
                return _normalize_verified_exe_path(buf.value.decode("utf-8", errors="replace"))
    proc_exe = Path(f"/proc/{pid}/exe")
    with contextlib.suppress(OSError):
        return _normalize_verified_exe_path(os.readlink(proc_exe))
    return ""


def parse_guest_ps_snapshots(
    ids_output: str, args_output: str
) -> list[tuple[int, int, int, str]]:
    """Join separately keyed `ps -axo uid=,pid=,ppid=` and `ps -axo pid=,args=` outputs cleanly."""
    args_by_pid: dict[int, str] = {}
    for raw in args_output.splitlines():
        parts = raw.strip().split(None, 1)
        if not parts:
            continue
        with contextlib.suppress(ValueError):
            args_by_pid[int(parts[0])] = parts[1] if len(parts) > 1 else ""
    rows: list[tuple[int, int, int, str]] = []
    for raw in ids_output.splitlines():
        parts = raw.split()
        if len(parts) != 3:
            continue
        with contextlib.suppress(ValueError):
            uid, pid, ppid = int(parts[0]), int(parts[1]), int(parts[2])
            rows.append((uid, pid, ppid, args_by_pid.get(pid, "")))
    return rows


def quiesce_action_for_guest_process(
    pid: int,
    exe_path: str,
    args: str,
    *,
    baseline_pids: set[int],
) -> str:
    """Classify an admin-owned guest process via OS-verified `exe_path` into 'kill', 'freeze', or 'keep'."""
    exe = _normalize_verified_exe_path(exe_path)
    if not exe or not exe.startswith("/"):
        return "kill"
    exe_base = os.path.basename(exe)
    exe_base_low = exe_base.lower()
    if (
        "vm_files/server/main.py" in args
        or "ui-harness" in args
        or "ExtensionHost" in args
        or "ipykernel" in args
        or exe_base in _KILL_BASENAMES
        or any(marker in exe for marker in _EXECUTION_HOST_MARKERS)
    ):
        return "kill"

    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()

    # Third-party apps (both baseline and trial-launched, including spaced paths like VS Code):
    # freeze via SIGSTOP so rendered windows persist while zero code/timers can execute.
    if exe.startswith("/Applications/"):
        return "freeze"

    # Root-owned Jupyter HTTP server daemon (both baseline and trial-launched; never kernels or
    # user scripts): freeze via SIGSTOP so zero code runs while remaining visible to pgrep.
    if exe.startswith(_ROOT_INTERP_PREFIXES):
        if "-c" not in tokens and "ipykernel" not in args:
            if exe.startswith(_ROOT_BIN_PREFIXES) and exe_base in _ROOT_JUPYTER_BINS:
                return "freeze"
            if (
                exe_base_low.startswith("python")
                and len(tokens) >= 2
                and tokens[1].startswith(_ROOT_BIN_PREFIXES)
                and os.path.basename(tokens[1]) in _ROOT_JUPYTER_BINS
            ):
                return "freeze"
        return "kill"

    if exe_base_low.startswith(_INTERPRETER_PREFIXES):
        return "kill"

    # Verified Apple PIM / UI apps that do not execute user scripts (needed for AppleEvent grading).
    if exe.startswith(_VERIFIED_APPLE_KEEP_APPS):
        return "keep"
    if exe.startswith("/System/Applications/"):
        return "freeze"

    # Verified non-scripting macOS system services/XPC daemons.
    if exe.startswith(_APPLE_SYSTEM_SERVICE_PREFIXES) and (
        pid in baseline_pids
        or ".xpc/" in exe
        or exe.startswith(
            (
                "/usr/libexec/",
                "/usr/sbin/",
                "/System/Library/Frameworks/",
                "/System/Library/PrivateFrameworks/",
            )
        )
    ):
        return "keep"
    return "kill"


def should_quiesce_guest_process(
    pid: int,
    exe_path: str,
    args: str,
    *,
    baseline_pids: set[int],
) -> bool:
    """Return True if an admin-owned guest process must be halted ('kill' or 'freeze') before grading."""
    return (
        quiesce_action_for_guest_process(
            pid,
            exe_path,
            args,
            baseline_pids=baseline_pids,
        )
        != "keep"
    )


def should_unload_guest_launchd_job(
    label: str,
    print_output: str,
    *,
    baseline_labels: set[str],
) -> bool:
    """Return True if a user launchd job was registered by the trial and must be unloaded."""
    lbl = label.strip()
    if not lbl:
        return False
    low_lbl = lbl.lower()
    if "vm_files" in low_lbl or "ui-harness" in low_lbl or "vm_files" in print_output:
        return True
    if lbl in baseline_labels:
        return False
    # Only genuine GUI apps launched via macOS LaunchServices/runningboardd (no user plist, no
    # KeepAlive/StartInterval respawn policy, and non-script-host .app program) may remain loaded.
    if (
        lbl.startswith("application.")
        and "managed_by = com.apple.runningboard" in print_output
        and "path = (submitted by runningboardd." in print_output
    ):
        prog = ""
        for raw_line in print_output.splitlines():
            s = raw_line.strip()
            if s.startswith("program = "):
                prog = _normalize_verified_exe_path(s[len("program = ") :])
                break
        if (
            prog.startswith(("/Applications/", "/System/Applications/", *_VERIFIED_APPLE_KEEP_APPS))
            and not any(marker in prog for marker in _EXECUTION_HOST_MARKERS)
        ):
            return False
    return True


_GUEST_QUIESCE_PY = """
import ctypes, glob, json, os, re, shlex, signal, subprocess, sys, time

target_uid = int(sys.argv[1])
baseline_path = sys.argv[2] if len(sys.argv) > 2 else "/var/root/.livestage-baseline-pids"
launchd_base_path = sys.argv[3] if len(sys.argv) > 3 else "/var/root/.livestage-baseline-launchd"
exe_map_path = sys.argv[4] if len(sys.argv) > 4 else ""
baseline = set()
if os.path.isfile(baseline_path):
    with open(baseline_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if s.isdigit():
                baseline.add(int(s))
baseline_launchd = set()
if os.path.isfile(launchd_base_path):
    with open(launchd_base_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if s:
                baseline_launchd.add(s)
exe_overrides = {}
if exe_map_path and os.path.isfile(exe_map_path):
    with open(exe_map_path, "r", encoding="utf-8") as fh:
        exe_overrides = {int(k): str(v) for k, v in json.load(fh).items()}

_libproc = None
if sys.platform == "darwin":
    try:
        _libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    except OSError:
        _libproc = None

def normalize_exe(p):
    exe = p.strip()
    if exe.endswith(" (deleted)"):
        exe = exe[:-10]
    for pref in ("/System/Volumes/Preboot/Cryptexes/App", "/System/Volumes/Data"):
        if exe.startswith(pref + "/"):
            exe = exe[len(pref):]
    return exe

def resolve_exe(pid):
    if pid in exe_overrides:
        return normalize_exe(exe_overrides[pid])
    if _libproc is not None:
        buf = ctypes.create_string_buffer(4096)
        n = _libproc.proc_pidpath(ctypes.c_int(pid), buf, ctypes.c_uint32(4096))
        if n > 0:
            return normalize_exe(buf.value.decode("utf-8", "replace"))
    try:
        return normalize_exe(os.readlink("/proc/%d/exe" % pid))
    except OSError:
        return ""

VERIFIED_APPLE_KEEP_APPS = (
    "/System/Applications/Notes.app/",
    "/System/Applications/Contacts.app/",
    "/System/Applications/Calendar.app/",
    "/System/Applications/Reminders.app/",
    "/System/Applications/Preview.app/",
    "/System/Applications/Calculator.app/",
    "/System/Applications/Clock.app/",
    "/System/Applications/System Settings.app/",
    "/System/Library/CoreServices/Finder.app/",
    "/System/Library/CoreServices/System Events.app/",
)
APPLE_SYS_SERVICES = ("/System/Library/", "/Library/Apple/", "/usr/libexec/", "/usr/sbin/")
EXEC_HOSTS = (
    "/Terminal.app/",
    "/Script Editor.app/",
    "/Automator.app/",
    "/Shortcuts.app/",
    "Automator",
    "Shortcut",
    "Workflow",
    "ScriptMonitor",
    "scriptrunner",
    "JavaScriptCore.framework",
    "Ruby.framework",
    "WebKit.WebContent",
    "Helper (Plugin)",
    "UI Harness Mac Tools.app",
)
KILL_BASENAMES = (
    "sshd",
    "sshd-session",
    "osascript",
    "automator",
    "shortcuts",
    "jsc",
    "sh",
    "bash",
    "zsh",
    "dash",
    "ksh",
    "csh",
    "tcsh",
    "sleep",
    "nohup",
    "BackgroundShortcutRunner",
    "Automator Runner",
)
INTERP_PREFIXES = ("python", "ruby", "perl", "php", "lua", "node", "deno", "bun", "tclsh")
ROOT_JUPYTER_BINS = ("jupyter", "jupyter-notebook", "jupyter-lab", "jupyter-server")
ROOT_BIN_PREFIXES = ("/opt/homebrew/", "/usr/local/")
ROOT_INTERP_PREFIXES = ("/opt/homebrew/", "/usr/local/", "/Library/")
SYSTEM_PLIST_PREFIXES = (
    "/System/",
    "/Library/LaunchAgents/",
    "/Library/LaunchDaemons/",
    "/usr/",
    "/bin/",
    "/sbin/",
)

def classify(pid, ppid, exe_path, args, killed_parents):
    if ppid in killed_parents:
        return "kill"
    exe = normalize_exe(exe_path)
    if not exe or not exe.startswith("/"):
        return "kill"
    exe_base = os.path.basename(exe)
    exe_low = exe_base.lower()
    if (
        "vm_files/server/main.py" in args
        or "ui-harness" in args
        or "ExtensionHost" in args
        or "ipykernel" in args
        or exe_base in KILL_BASENAMES
        or any(m in exe for m in EXEC_HOSTS)
    ):
        return "kill"
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    if exe.startswith("/Applications/"):
        return "freeze"
    if exe.startswith(ROOT_INTERP_PREFIXES):
        if "-c" not in tokens and "ipykernel" not in args:
            if exe.startswith(ROOT_BIN_PREFIXES) and exe_base in ROOT_JUPYTER_BINS:
                return "freeze"
            if (
                exe_low.startswith("python")
                and len(tokens) >= 2
                and tokens[1].startswith(ROOT_BIN_PREFIXES)
                and os.path.basename(tokens[1]) in ROOT_JUPYTER_BINS
            ):
                return "freeze"
        return "kill"
    if exe_low.startswith(INTERP_PREFIXES):
        return "kill"
    if exe.startswith(VERIFIED_APPLE_KEEP_APPS):
        return "keep"
    if exe.startswith("/System/Applications/"):
        return "freeze"
    if exe.startswith(APPLE_SYS_SERVICES) and (
        pid in baseline
        or ".xpc/" in exe
        or exe.startswith(
            (
                "/usr/libexec/",
                "/usr/sbin/",
                "/System/Library/Frameworks/",
                "/System/Library/PrivateFrameworks/",
            )
        )
    ):
        return "keep"
    return "kill"

def list_user_launchd_labels():
    labels = set()
    r_list = subprocess.run(
        ["/bin/launchctl", "asuser", str(target_uid), "/bin/launchctl", "list"],
        capture_output=True,
        text=True,
    )
    if r_list.returncode == 0:
        for line in r_list.stdout.splitlines()[1:]:
            cols = line.split("\\t", 2)
            if len(cols) == 3 and cols[2].strip():
                labels.add(cols[2].strip())
            else:
                sp = line.split(None, 2)
                if len(sp) == 3 and sp[2].strip():
                    labels.add(sp[2].strip())
    svc_row = re.compile(r"^\\s*(?:-|[0-9]+)\\s+-?[0-9]+\\s+(\\S+)\\s*$")
    for dom in ("gui/%d" % target_uid, "user/%d" % target_uid):
        r_dom = subprocess.run(["/bin/launchctl", "print", dom], capture_output=True, text=True)
        if r_dom.returncode == 0:
            for line in r_dom.stdout.splitlines():
                m = svc_row.match(line)
                if m:
                    labels.add(m.group(1))
    return labels

def inspect_launchd_label(label):
    chunks = []
    for dom in ("gui/%d/%s" % (target_uid, label), "user/%d/%s" % (target_uid, label)):
        r = subprocess.run(["/bin/launchctl", "print", dom], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout:
            chunks.append(r.stdout)
    return "\\n".join(chunks)

def should_unload_job(label, info):
    lbl = label.strip()
    if not lbl:
        return False
    low = lbl.lower()
    if "vm_files" in low or "ui-harness" in low or "vm_files" in info:
        return True
    if lbl in baseline_launchd:
        return False
    if (
        lbl.startswith("application.")
        and "managed_by = com.apple.runningboard" in info
        and "path = (submitted by runningboardd." in info
    ):
        prog = ""
        for raw_line in info.splitlines():
            s = raw_line.strip()
            if s.startswith("program = "):
                prog = normalize_exe(s[len("program = "):])
                break
        if (
            (
                prog.startswith("/Applications/")
                or prog.startswith("/System/Applications/")
                or prog.startswith(VERIFIED_APPLE_KEEP_APPS)
            )
            and not any(m in prog for m in EXEC_HOSTS)
        ):
            return False
    return True

def find_trial_launchd_jobs():
    found = []
    for lbl in sorted(list_user_launchd_labels()):
        info = inspect_launchd_label(lbl)
        if should_unload_job(lbl, info):
            found.append((lbl, info))
    return found

def unload_and_verify_launchd():
    for p in glob.glob("/Users/admin/Library/LaunchAgents/*.plist"):
        try:
            os.unlink(p)
        except OSError:
            pass
    for lbl, info in find_trial_launchd_jobs():
        plist_paths = []
        for raw_line in info.splitlines():
            s = raw_line.strip()
            if s.startswith("path = /"):
                cand = s[len("path = "):].strip()
                if not cand.startswith(SYSTEM_PLIST_PREFIXES):
                    plist_paths.append(cand)
        for dom in ("gui/%d/%s" % (target_uid, lbl), "user/%d/%s" % (target_uid, lbl)):
            subprocess.run(["/bin/launchctl", "bootout", dom], capture_output=True)
        subprocess.run(
            ["/bin/launchctl", "asuser", str(target_uid), "/bin/launchctl", "remove", lbl],
            capture_output=True,
        )
        for cand in plist_paths:
            try:
                os.unlink(cand)
            except OSError:
                pass
    remaining = [lbl for lbl, _ in find_trial_launchd_jobs()]
    if remaining:
        sys.stderr.write("Retained trial launchd job(s) refused to unload: %s\\n" % ", ".join(remaining))
        sys.exit(1)

me = os.getpid()
killed = set()
frozen = set()

def sweep_processes(kill_now):
    ids_out = subprocess.check_output(["/bin/ps", "-axo", "uid=,pid=,ppid="], text=True)
    args_out = subprocess.check_output(["/bin/ps", "-axo", "pid=,args="], text=True)
    args_by_pid = {}
    for line in args_out.splitlines():
        ap = line.strip().split(None, 1)
        if ap:
            try:
                args_by_pid[int(ap[0])] = ap[1] if len(ap) > 1 else ""
            except ValueError:
                pass
    to_kill = []
    to_freeze = []
    for raw in ids_out.splitlines():
        parts = raw.split()
        if len(parts) != 3:
            continue
        try:
            uid, pid, ppid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if uid != target_uid or pid == me or pid <= 1:
            continue
        args = args_by_pid.get(pid, "")
        exe_path = resolve_exe(pid)
        act = classify(pid, ppid, exe_path, args, killed)
        if act == "kill":
            to_kill.append(pid)
            if kill_now:
                killed.add(pid)
        elif act == "freeze" and pid not in frozen:
            to_freeze.append(pid)
            frozen.add(pid)
    for pid in to_freeze + to_kill:
        try:
            os.kill(pid, signal.SIGSTOP)
        except OSError:
            pass
    if kill_now:
        for pid in to_kill:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return len(to_kill)

# 1) Freeze all active processes first so none can register new launchd jobs during unload.
sweep_processes(kill_now=False)
# 2) Unload all trial-registered launchd jobs (regardless of plist path/mtime) and fail closed
#    if any non-exempt registration remains loaded.
unload_and_verify_launchd()
# 3) SIGSTOP + SIGKILL all trial workers/kernels/shells across sweeps, then re-verify launchd.
for _ in range(3):
    if sweep_processes(kill_now=True) == 0:
        break
    time.sleep(0.1)
unload_and_verify_launchd()
""".strip()


def quiesce_guest_trial(ip: str, grader_key: Path, timeout: float = 30.0) -> None:
    """Stop active admin SSH/server sessions, launchd jobs, and trial commands before grading."""
    quiesce_script = (
        "set -eu\n"
        "rm -f /Users/admin/.ssh/authorized_keys\n"
        "/usr/bin/crontab -u admin -r 2>/dev/null || true\n"
        "ADMIN_UID=$(/usr/bin/id -u admin)\n"
        '/usr/bin/python3 -I - "$ADMIN_UID" /var/root/.livestage-baseline-pids /var/root/.livestage-baseline-launchd <<\'EOF_QUIESCE\'\n'
        f"{_GUEST_QUIESCE_PY}\n"
        "EOF_QUIESCE\n"
    )
    subprocess.run(
        [
            "/usr/bin/ssh",
            "-T",
            *_ssh_base_opts(grader_key),
            f"root@{ip}",
            "/bin/sh -eu",
        ],
        input=quiesce_script,
        text=True,
        capture_output=True,
        check=True,
        timeout=timeout,
    )


def capture_grader_screenshot(ip: str, grader_key: Path, timeout: float = 30.0) -> bytes:
    """Revoke admin SSH access and capture final guest screenshot via the root SSH channel."""
    remote_cmd = (
        "set -eu; umask 077; "
        "rm -f /Users/admin/.ssh/authorized_keys; "
        "ADMIN_UID=$(/usr/bin/id -u admin); "
        "TMP_SHOT=/var/root/.livestage-final-$$.png; "
        'trap "rm -f $TMP_SHOT" EXIT; '
        '/bin/launchctl asuser "$ADMIN_UID" /usr/sbin/screencapture -x "$TMP_SHOT"; '
        '/bin/cat "$TMP_SHOT"'
    )
    proc = subprocess.Popen(
        ["/usr/bin/ssh", "-T", *_ssh_base_opts(grader_key), f"root@{ip}", remote_cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, err, out_over, _ = _communicate_bounded(
            proc,
            max_stdout=MAX_SCREENSHOT_BYTES,
            max_stderr=4096,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Timed out capturing final guest screenshot via root channel") from exc
    if proc.returncode != 0 or not out:
        raise RuntimeError(
            f"Root screenshot capture failed ({proc.returncode}): {err.decode('utf-8', 'replace')[:200]}"
        )
    if out_over:
        raise RuntimeError(f"Guest screenshot exceeded {MAX_SCREENSHOT_BYTES} bytes")
    return out


def run_grader_bash(ip: str, grader_key: Path, script: str, timeout: int = 30) -> dict:
    """Execute a grader script via the root SSH channel from a root-owned non-writable cwd."""
    remote_cmd = (
        "set -eu; umask 022; "
        f"mkdir -p {GRADER_WORK_DIR}; "
        f"/usr/sbin/chown root:wheel {GRADER_WORK_DIR}; "
        f"/bin/chmod 0555 {GRADER_WORK_DIR}; "
        "GRADER_SCRIPT=/private/var/run/.livestage-grader-$$.sh; "
        'trap "rm -f $GRADER_SCRIPT" EXIT; '
        '/bin/cat > "$GRADER_SCRIPT"; '
        '/usr/sbin/chown root:wheel "$GRADER_SCRIPT"; '
        '/bin/chmod 0444 "$GRADER_SCRIPT"; '
        "ADMIN_UID=$(/usr/bin/id -u admin); "
        f"cd {GRADER_WORK_DIR}; "
        '/bin/launchctl asuser "$ADMIN_UID" /usr/bin/sudo -n -u admin /usr/bin/env -i '
        "HOME=/Users/admin USER=admin LOGNAME=admin LANG=en_US.UTF-8 "
        f"PATH={GRADER_BIN_DIR}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin "
        "PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 "
        '/bin/bash --noprofile --norc "$GRADER_SCRIPT"'
    )
    proc = subprocess.Popen(
        ["/usr/bin/ssh", "-T", *_ssh_base_opts(grader_key), f"root@{ip}", remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out_b, err_b, _, _ = _communicate_bounded(
            proc,
            input_bytes=script.encode("utf-8"),
            max_stdout=MAX_GRADER_OUTPUT_BYTES,
            max_stderr=MAX_GRADER_OUTPUT_BYTES,
            timeout=float(timeout + 15),
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "output": "", "error": "timeout", "returncode": -1}
    out_s = out_b.decode("utf-8", errors="replace")
    err_s = err_b.decode("utf-8", errors="replace")
    return {
        "status": "success" if proc.returncode == 0 else "error",
        "output": out_s,
        "error": err_s,
        "returncode": proc.returncode,
    }


def eval_bash_spec(ip: str, grader_key: Path, spec: list) -> tuple[int | None, str | None]:
    """Evaluate a MacArena [[bash_cmd, weight], ...] grader spec via the root grading channel."""
    checks = [item for item in spec if isinstance(item, list) and len(item) >= 2 and item[1] == 100]
    if not checks:
        return 0, "no_100pt_check"
    for command, _ in checks:
        try:
            resp = run_grader_bash(ip, grader_key, str(command), timeout=30)
        except (OSError, ValueError) as exc:
            return None, str(exc)
        status = resp.get("status")
        output = str(resp.get("output") or "")
        error = str(resp.get("error") or "")
        if "SyntaxError" in error or "SyntaxError" in output:
            return None, f"SyntaxError: {(error or output)[:240]}"
        if status != "success":
            if resp.get("returncode", 0) > 0:
                continue
            return None, f"Evaluator error ({status}): {(error or output)[:240]}"
        if "true" in output.strip().lower():
            return 1, None
    return 0, None


def probe_guest_cdp(ip: str, instruction: str) -> str:
    if _FORBIDS_CDP.search(instruction):
        return ""
    try:
        with _NO_PROXY.open(f"http://{ip}:9222/json/version", timeout=2.5) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
                    return f"http://{ip}:9222"
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _nonneg_int(value, *, cap: int | None = None) -> int:
    if type(value) is not int or value < 0:
        return 0
    return min(value, cap) if cap is not None else value


def _group_alive(pgid: int, proc: subprocess.Popen) -> bool:
    proc.poll()
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return proc.poll() is None


def _pids_with_token(token: str) -> set[int]:
    """Locate any lingering local processes still carrying this trial's environment token."""
    found: set[int] = set()
    me = os.getpid()
    needle = f"LIVESTAGE_TRIAL_TOKEN={token}".encode()
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == me:
                continue
            with contextlib.suppress(OSError, ValueError):
                if needle in (entry / "environ").read_bytes():
                    found.add(pid)
    return found


def _terminate_process_group(pgid: int, proc: subprocess.Popen, token: str = "") -> None:
    """Terminate and reap an adapter process group and any token-tagged descendants."""
    extra_pids = _pids_with_token(token) if token else set()
    if not _group_alive(pgid, proc) and not extra_pids:
        with contextlib.suppress(Exception):
            proc.wait(timeout=1.0)
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    for pid in extra_pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
    term_deadline = time.monotonic() + 0.5
    while time.monotonic() < term_deadline and (
        _group_alive(pgid, proc) or (token and _pids_with_token(token))
    ):
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    for pid in (_pids_with_token(token) if token else ()):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.wait(timeout=2.0)
    reap_deadline = time.monotonic() + 1.0
    while time.monotonic() < reap_deadline and (
        _group_alive(pgid, proc) or (token and _pids_with_token(token))
    ):
        for pid in (_pids_with_token(token) if token else ()):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.05)


def _read_bounded_tail(path: Path, max_bytes: int = 4096, max_chars: int = 400) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - max_bytes), os.SEEK_SET)
        return handle.read().decode("utf-8", errors="replace")[-max_chars:]


def _read_bounded_regular_file(path: Path, max_bytes: int) -> tuple[bytes | None, str | None]:
    """Read at most max_bytes from a regular non-symlink file without unbounded allocation."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"Rejected non-regular result file: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "Result path is not a regular file"
        if st.st_size > max_bytes:
            return None, f"Result file exceeds {max_bytes} bytes ({st.st_size})"
        chunks: list[bytes] = []
        total = 0
        while True:
            piece = os.read(fd, min(65536, max_bytes + 1 - total))
            if not piece:
                break
            chunks.append(piece)
            total += len(piece)
            if total > max_bytes:
                return None, f"Result stream exceeds {max_bytes} bytes"
        return b"".join(chunks), None
    finally:
        os.close(fd)


def _restore_staging_permissions(root: Path) -> None:
    """Ensure untrusted mode changes inside staging cannot block TemporaryDirectory cleanup."""
    with contextlib.suppress(OSError):
        if not root.is_symlink():
            root.chmod(0o700)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for dname in dirnames:
            dp = base / dname
            with contextlib.suppress(OSError):
                if not dp.is_symlink():
                    dp.chmod(0o700)
        for fname in filenames:
            fp = base / fname
            with contextlib.suppress(OSError):
                if not fp.is_symlink():
                    fp.chmod(0o600)


def _staging_usage_exceeded(root: Path, max_bytes: int, max_files: int) -> str | None:
    """Check aggregate apparent + allocated bytes and entry count inside the staging directory."""
    total_bytes = 0
    total_files = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        total_files += len(dirnames) + len(filenames)
        if total_files > max_files:
            return f"Staging file count exceeded {max_files}"
        base = Path(dirpath)
        for name in filenames:
            with contextlib.suppress(OSError):
                st = (base / name).lstat()
                blocks_bytes = getattr(st, "st_blocks", 0) * 512
                total_bytes += max(st.st_size, blocks_bytes)
                if total_bytes > max_bytes:
                    return f"Staging storage exceeded {max_bytes} bytes ({total_bytes})"
    return None


def _drain_bounded_log(pipe, dest: Path, max_bytes: int) -> None:
    """Write at most max_bytes from pipe to dest while draining remaining output."""
    written = 0
    try:
        with dest.open("wb") as handle:
            while True:
                chunk = pipe.read(32768)
                if not chunk:
                    break
                if written < max_bytes:
                    take = chunk[: max_bytes - written]
                    handle.write(take)
                    written += len(take)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _sbpl_quote(path: Path) -> str:
    raw = str(path.resolve())
    if any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"Unsupported control character in sandbox path: {raw!r}")
    escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _ancestors(path: Path) -> list[Path]:
    cur = path.resolve()
    items = []
    while cur != cur.parent:
        cur = cur.parent
        items.append(cur)
    return items


def _paths_overlap(left: Path, right: Path) -> bool:
    a, b = left.resolve(), right.resolve()
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


class _TrialGateway:
    """Loopback-only TCP/HTTP forwarder binding a trial solely to its guest VM and provider."""

    def __init__(
        self,
        guest_ip: str,
        *,
        allow_cdp: bool,
        provider_url: str,
        api_key: str,
        timeout_s: int = 1800,
    ):
        self._guest_ip = guest_ip
        self._timeout_s = max(60, int(timeout_s))
        self._closed = False
        self._guest_contacted = False
        self._lock = threading.Lock()
        self._conn_sem = threading.BoundedSemaphore(MAX_GATEWAY_CONCURRENT_CONNS)
        self._proxy_sem = threading.BoundedSemaphore(MAX_PROXY_CONCURRENT_REQS)
        self._sockets: set[socket.socket] = set()
        self._servers: list[http.server.ThreadingHTTPServer] = []
        self.ssh_port = self._start_tcp_tunnel(guest_ip, 22, is_guest=True)
        self.http_port = self._start_tcp_tunnel(guest_ip, 5000, is_guest=True)
        self.cdp_port = (
            self._start_tcp_tunnel(guest_ip, 9222, is_guest=True) if allow_cdp else None
        )
        self.api_port: int | None = None
        self.api_base_url: str | None = None
        if provider_url:
            self.api_port, self.api_base_url = self._start_provider_proxy(provider_url, api_key)

    @property
    def guest_contacted(self) -> bool:
        with self._lock:
            return self._guest_contacted

    @property
    def allowed_ports(self) -> tuple[int, ...]:
        ports = [self.ssh_port, self.http_port]
        if self.cdp_port is not None:
            ports.append(self.cdp_port)
        if self.api_port is not None:
            ports.append(self.api_port)
        return tuple(ports)

    def _track(self, sock: socket.socket) -> socket.socket:
        with self._lock:
            if self._closed:
                sock.close()
                raise OSError("Gateway closed")
            self._sockets.add(sock)
        return sock

    def _untrack(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)
        with contextlib.suppress(OSError):
            sock.close()

    def _start_tcp_tunnel(
        self, target_host: str, target_port: int, *, is_guest: bool = True
    ) -> int:
        listener = self._track(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(32)
        port = int(listener.getsockname()[1])

        def pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    chunk = src.recv(16384)
                    if not chunk:
                        break
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    dst.shutdown(socket.SHUT_WR)

        def handle_client(client: socket.socket) -> None:
            upstream = None
            try:
                raw_up = socket.create_connection((target_host, target_port), timeout=15.0)
                raw_up.settimeout(None)
                client.settimeout(None)
                upstream = self._track(raw_up)
                t1 = threading.Thread(target=pump, args=(client, upstream), daemon=True)
                t2 = threading.Thread(target=pump, args=(upstream, client), daemon=True)
                t1.start()
                t2.start()
                t1.join()
                t2.join()
            except OSError:
                pass
            finally:
                if upstream is not None:
                    self._untrack(upstream)
                self._untrack(client)
                self._conn_sem.release()

        def accept_loop() -> None:
            while True:
                try:
                    client, _ = listener.accept()
                except OSError:
                    break
                if is_guest:
                    with self._lock:
                        self._guest_contacted = True
                if not self._conn_sem.acquire(blocking=False):
                    with contextlib.suppress(OSError):
                        client.close()
                    continue
                try:
                    self._track(client)
                except OSError:
                    self._conn_sem.release()
                    break
                threading.Thread(target=handle_client, args=(client,), daemon=True).start()

        threading.Thread(target=accept_loop, daemon=True).start()
        return port

    def _start_provider_proxy(self, provider_url: str, api_key: str) -> tuple[int, str]:
        parsed = urllib.parse.urlparse(provider_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid model provider URL: {provider_url!r}")
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        base_path = parsed.path.rstrip("/") or ""
        use_tls = parsed.scheme == "https"
        gateway = self

        class ProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = PROXY_CLIENT_TIMEOUT_S

            def log_message(self, fmt, *args):
                return

            def _read_bounded_body(self) -> tuple[bytes | None, bool]:
                if self.headers.get("Transfer-Encoding") is not None:
                    self.send_error(411, "Chunked request bodies are not supported")
                    return None, False
                raw_lengths = self.headers.get_all("Content-Length") or []
                if len(raw_lengths) > 1:
                    self.send_error(400, "Duplicate Content-Length header")
                    return None, False
                if not raw_lengths:
                    return None, True
                raw_val = raw_lengths[0].strip()
                if not re.fullmatch(r"[0-9]+", raw_val):
                    self.send_error(400, "Invalid Content-Length header")
                    return None, False
                length = int(raw_val)
                if length > MAX_PROXY_REQUEST_BYTES:
                    self.send_error(
                        413, f"Request body exceeds {MAX_PROXY_REQUEST_BYTES} bytes"
                    )
                    return None, False
                if length == 0:
                    return b"", True
                chunks: list[bytes] = []
                remaining = length
                read_deadline = time.monotonic() + PROXY_CLIENT_TIMEOUT_S
                while remaining > 0:
                    rem_time = read_deadline - time.monotonic()
                    if rem_time <= 0:
                        with contextlib.suppress(OSError):
                            self.send_error(408, "Client request body read timed out")
                        return None, False
                    self.connection.settimeout(min(PROXY_CLIENT_TIMEOUT_S, rem_time))
                    try:
                        piece = self.rfile.read(min(65536, remaining))
                    except (TimeoutError, OSError):
                        with contextlib.suppress(OSError):
                            self.send_error(408, "Client request body read timed out")
                        return None, False
                    if not piece:
                        with contextlib.suppress(OSError):
                            self.send_error(400, "Incomplete request body")
                        return None, False
                    chunks.append(piece)
                    remaining -= len(piece)
                return b"".join(chunks), True

            def _forward(self) -> None:
                self.close_connection = True
                req_path = self.path
                if base_path and not (
                    req_path == base_path
                    or req_path.startswith(base_path + "/")
                    or req_path.startswith(base_path + "?")
                ):
                    self.send_error(403, "Path outside configured provider base")
                    return
                body, ok = self._read_bounded_body()
                if not ok:
                    return
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower()
                    not in ("host", "authorization", "connection", "transfer-encoding")
                }
                fwd_headers["Host"] = host if parsed.port is None else f"{host}:{port}"
                fwd_headers["Connection"] = "close"
                if api_key:
                    fwd_headers["Authorization"] = f"Bearer {api_key}"
                conn_cls = http.client.HTTPSConnection if use_tls else http.client.HTTPConnection
                conn = conn_cls(host, port, timeout=gateway._timeout_s)
                try:
                    conn.request(self.command, req_path, body=body, headers=fwd_headers)
                    if conn.sock is not None:
                        gateway._track(conn.sock)
                    resp = conn.getresponse()
                    self.send_response_only(resp.status, resp.reason)
                    for hk, hv in resp.getheaders():
                        if hk.lower() in ("transfer-encoding", "connection"):
                            continue
                        self.send_header(hk, hv)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.flush()
                    while True:
                        chunk = resp.read(4096)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    if conn.sock is not None:
                        gateway._untrack(conn.sock)
                    conn.close()

            do_GET = _forward
            do_POST = _forward
            do_PUT = _forward
            do_DELETE = _forward

        class BoundedHTTPServer(http.server.ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 16

            def process_request(self, request, client_address):
                if not gateway._conn_sem.acquire(blocking=False):
                    self.shutdown_request(request)
                    return
                if not gateway._proxy_sem.acquire(blocking=False):
                    gateway._conn_sem.release()
                    self.shutdown_request(request)
                    return
                try:
                    request.settimeout(PROXY_CLIENT_TIMEOUT_S)
                    gateway._track(request)
                except OSError:
                    gateway._proxy_sem.release()
                    gateway._conn_sem.release()
                    self.shutdown_request(request)
                    return

                def _worker():
                    try:
                        self.process_request_thread(request, client_address)
                    finally:
                        gateway._untrack(request)
                        gateway._proxy_sem.release()
                        gateway._conn_sem.release()

                t = threading.Thread(target=_worker, daemon=True)
                try:
                    t.start()
                except RuntimeError:
                    gateway._untrack(request)
                    gateway._proxy_sem.release()
                    gateway._conn_sem.release()
                    self.shutdown_request(request)

        server = BoundedHTTPServer(("127.0.0.1", 0), ProxyHandler)
        self._track(server.socket)
        self._servers.append(server)
        listen_port = int(server.server_address[1])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return listen_port, f"http://127.0.0.1:{listen_port}{base_path}"

    def close(self) -> None:
        with self._lock:
            self._closed = True
            socks = list(self._sockets)
            self._sockets.clear()
        for srv in self._servers:
            with contextlib.suppress(Exception):
                srv.shutdown()
        for sock in socks:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()


def build_seatbelt_policy(
    *,
    sandbox_dir: Path,
    allowed_roots: tuple[Path, ...],
    protected_roots: tuple[Path, ...],
    real_home: Path,
    allowed_localhost_ports: tuple[int, ...] = (),
) -> str:
    """Build a default-deny macOS Seatbelt profile isolating filesystem, IPC and network."""
    sbox = sandbox_dir.resolve()
    home = real_home.resolve()
    secret_dirs = tuple(
        home / name for name in (".ssh", ".aws", ".gnupg", ".config", ".netrc", "Library")
    )
    forbidden = tuple(dict.fromkeys(p.resolve() for p in (*protected_roots, *secret_dirs)))
    resolved_allowed = tuple(dict.fromkeys(p.resolve() for p in allowed_roots))
    if not resolved_allowed:
        raise ValueError("At least one adapter runtime directory is required")
    for allowed in resolved_allowed:
        if allowed == home or home.is_relative_to(allowed):
            raise ValueError(
                f"Adapter runtime directory {allowed} cannot be HOME or an ancestor of HOME"
            )
        for bad in forbidden:
            if _paths_overlap(allowed, bad):
                raise ValueError(
                    f"Adapter runtime directory {allowed} overlaps protected path {bad}"
                )

    runtime_roots = [sbox, *resolved_allowed]
    base_py = Path(sys.base_prefix).resolve()
    if (
        base_py != home
        and not home.is_relative_to(base_py)
        and not any(_paths_overlap(base_py, bad) for bad in forbidden)
    ):
        runtime_roots.append(base_py)
    unique_runtime = tuple(dict.fromkeys(runtime_roots))

    meta_set = {f'(literal "{lit}")' for lit in _SYSTEM_METADATA_LITERALS}
    for target in unique_runtime:
        for anc in _ancestors(target):
            meta_set.add(f"(literal {_sbpl_quote(anc)})")
    meta_rules = "\n  ".join(sorted(meta_set))

    sys_read_rules = "\n  ".join(f'(subpath "{sp}")' for sp in _SYSTEM_READ_SUBPATHS)
    runtime_read_rules = "\n  ".join(f"(subpath {_sbpl_quote(p)})" for p in unique_runtime)
    deny_final_rules = "\n  ".join(f"(subpath {_sbpl_quote(p)})" for p in forbidden)

    ports = sorted({int(p) for p in allowed_localhost_ports if 1 <= int(p) <= 65535})
    port_rules = "".join(f'\n  (remote tcp "localhost:{port}")' for port in ports)

    # True default-deny Seatbelt profile: blocks host AppleEvents/osascript, host app launch,
    # unlisted Mach services, session detachment (setpgid=82, setsid=147), writes outside sbox,
    # reads outside system/runtime roots, and ALL network traffic except the runner's per-trial
    # loopback forwarder ports (no blanket localhost:* and no wildcard external TCP).
    return (
        "(version 1)\n"
        "(deny default)\n"
        "(deny appleevent-send)\n"
        "(allow process-fork)\n"
        "(allow process-exec)\n"
        "(deny process-exec\n"
        '  (literal "/usr/bin/osascript")\n'
        '  (literal "/usr/bin/open")\n'
        '  (literal "/usr/bin/automator")\n'
        '  (literal "/usr/bin/shortcuts")\n'
        '  (subpath "/Applications/UTM.app"))\n'
        "(deny syscall-unix (syscall-number 82) (syscall-number 147))\n"
        "(allow signal (target same-sandbox))\n"
        "(allow process-info* (target same-sandbox))\n"
        "(allow sysctl-read)\n"
        "(allow mach-lookup\n"
        '  (global-name "com.apple.system.logger")\n'
        '  (global-name "com.apple.system.notification_center")\n'
        '  (global-name "com.apple.system.opendirectoryd.libinfo")\n'
        '  (global-name "com.apple.trustd")\n'
        '  (global-name "com.apple.trustd.agent")\n'
        '  (global-name "com.apple.SecurityServer"))\n'
        "(allow file-ioctl\n"
        '  (literal "/dev/null")\n'
        '  (literal "/dev/zero")\n'
        '  (literal "/dev/random")\n'
        '  (literal "/dev/urandom")\n'
        '  (literal "/dev/dtracehelper"))\n'
        "(allow file-write*\n"
        f"  (subpath {_sbpl_quote(sbox)})\n"
        '  (literal "/dev/null")\n'
        '  (literal "/dev/zero")\n'
        '  (literal "/dev/dtracehelper"))\n'
        f"(allow file-read-metadata\n  {meta_rules})\n"
        '(allow file-read*\n  (literal "/")\n'
        f"  {sys_read_rules}\n"
        f"  {runtime_read_rules})\n"
        f"(deny file-read*\n  {deny_final_rules})\n"
        f"(allow network-bind\n  (local unix-socket (subpath {_sbpl_quote(sbox)})))\n"
        f"(allow network-outbound\n  (remote unix-socket (subpath {_sbpl_quote(sbox)})){port_rules})\n"
    )


def _valid_structured_output(data: dict, *, returncode: int) -> bool:
    """Return True if adapter output is a complete valid record usable verbatim."""
    status = data.get("status")
    effective_status = "completed" if status is None or status == "" else status
    if not isinstance(effective_status, str) or effective_status not in macarena.STOPS:
        return False
    if returncode != 0 and effective_status == "completed":
        return False
    for key in ("turns", "actions", "input_tokens", "cache_read_tokens", "output_tokens"):
        val = data.get(key)
        if val is not None and (type(val) is not int or val < 0):
            return False
    in_tok = data.get("input_tokens") or 0
    ca_tok = data.get("cache_read_tokens") or 0
    if ca_tok > in_tok:
        return False
    rep_ms = data.get("elapsed_ms")
    if rep_ms is not None and (type(rep_ms) is not int or rep_ms <= 0):
        return False
    timed_out_flag = data.get("timed_out")
    return timed_out_flag is None or isinstance(timed_out_flag, bool)


def invoke_adapter(
    adapter_cmd: str,
    *,
    product: str,
    product_meta: dict,
    profile: dict,
    task_id: str,
    instruction: str,
    guest_ip: str,
    guest_key: Path,
    guest_cdp: str,
    trace_dir: Path,
    protected_roots: tuple[Path, ...],
    adapter_roots: tuple[Path, ...] = (),
) -> dict:
    """Invoke an external product adapter inside an OS-enforced filesystem & network sandbox."""
    if not SANDBOX_EXEC.is_file() or not os.access(SANDBOX_EXEC, os.X_OK):
        raise InfraBootstrapError(
            f"MacArena live execution requires macOS Seatbelt ({SANDBOX_EXEC}) to isolate adapters"
        )
    trace_dir = trace_dir.resolve()
    guest_key = guest_key.resolve()
    found_cmd = shutil.which(adapter_cmd)
    exec_file = (Path(found_cmd) if found_cmd else Path(adapter_cmd)).resolve()
    exec_path = str(exec_file)
    allowed_roots = (exec_file.parent, *(Path(p).resolve() for p in adapter_roots))
    real_home = Path.home().resolve()

    model = profile["model"]
    reasoning_effort = profile["reasoning_effort"]
    max_turns = profile["max_turns"]
    timeout_s = profile["timeout_s"]

    raw_api_key = (
        os.environ.get("LIVESTAGE_MODEL_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    )
    provider_url = os.environ.get("LIVESTAGE_MODEL_BASE_URL") or (
        "https://api.deepseek.com/v1" if raw_api_key else ""
    )

    request_copy = trace_dir / "adapter_request.json"
    output_file = trace_dir / "agent_result.json"
    log_file = trace_dir / "adapter.log"
    grace_s = min(5, max(1, timeout_s // 20))
    trial_token = uuid.uuid4().hex

    gateway = _TrialGateway(
        guest_ip,
        allow_cdp=bool(guest_cdp),
        provider_url=provider_url,
        api_key=raw_api_key,
        timeout_s=timeout_s,
    )
    try:
        with (
            tempfile.TemporaryDirectory(prefix="livestage-macarena-sbox-") as raw_sbox,
            tempfile.TemporaryDirectory(prefix="livestage-macarena-pol-") as raw_pol,
        ):
            sbox = Path(raw_sbox).resolve()
            pol_dir = Path(raw_pol).resolve()
            sbox_home = sbox / "home"
            sbox_tmp = sbox / "tmp"
            sbox_cwd = sbox / "cwd"
            sbox_home.mkdir()
            sbox_tmp.mkdir()
            sbox_cwd.mkdir()

            staged_key = sbox / "guest_key"
            staged_key.write_bytes(guest_key.read_bytes())
            staged_key.chmod(0o600)
            staged_req = sbox / "request.json"
            staged_out = sbox / "result.json"

            req_payload = (
                json.dumps(
                    dict(
                        product=product,
                        product_name=product_meta["name"],
                        product_revision=product_meta["revision"],
                        product_repository=product_meta.get("repository"),
                        task_id=task_id,
                        instruction=instruction,
                        guest_ip="127.0.0.1",
                        guest_ssh_port=gateway.ssh_port,
                        guest_server_url=f"http://127.0.0.1:{gateway.http_port}",
                        guest_user="admin",
                        guest_ssh_key=str(staged_key),
                        guest_cdp_url=(
                            f"http://127.0.0.1:{gateway.cdp_port}" if gateway.cdp_port else None
                        ),
                        model=model,
                        reasoning_effort=reasoning_effort,
                        max_turns=max_turns,
                        timeout_s=timeout_s,
                        output_path=str(staged_out),
                    ),
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n"
            )
            staged_req.write_text(req_payload, encoding="utf-8")
            request_copy.write_text(req_payload, encoding="utf-8")

            policy_text = build_seatbelt_policy(
                sandbox_dir=sbox,
                allowed_roots=allowed_roots,
                protected_roots=(*protected_roots, pol_dir, ROOT),
                real_home=real_home,
                allowed_localhost_ports=gateway.allowed_ports,
            )
            policy_file = pol_dir / "adapter.sb"
            policy_file.write_text(policy_text, encoding="utf-8")

            env = {
                "HOME": str(sbox_home),
                "TMPDIR": str(sbox_tmp),
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "en_US.UTF-8",
                "LIVESTAGE_ADAPTER_REQUEST": str(staged_req),
                "LIVESTAGE_ADAPTER_OUTPUT": str(staged_out),
                "LIVESTAGE_TRIAL_TOKEN": trial_token,
            }
            if gateway.api_base_url:
                env["LIVESTAGE_MODEL_BASE_URL"] = gateway.api_base_url
                env["OPENAI_BASE_URL"] = gateway.api_base_url
                env["LIVESTAGE_MODEL_API_KEY"] = "livestage-sandbox-proxy"
                env["OPENAI_API_KEY"] = "livestage-sandbox-proxy"

            started = time.monotonic()
            deadline = started + timeout_s + grace_s
            timed_out = False
            quota_error: str | None = None
            returncode = None
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    _RLIMIT_TRAMPOLINE,
                    str(MAX_STAGE_FILE_BYTES),
                    str(SANDBOX_EXEC),
                    "-f",
                    str(policy_file),
                    exec_path,
                    str(staged_req),
                    str(staged_out),
                ],
                cwd=sbox_cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            log_thread = threading.Thread(
                target=_drain_bounded_log,
                args=(proc.stdout, log_file, MAX_LOG_BYTES),
                daemon=True,
            )
            log_thread.start()
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        _terminate_process_group(proc.pid, proc, trial_token)
                        break
                    try:
                        returncode = proc.wait(timeout=min(0.25, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        q_err = _staging_usage_exceeded(
                            sbox, MAX_STAGE_TOTAL_BYTES, MAX_STAGE_FILES
                        )
                        if q_err is not None:
                            quota_error = q_err
                            _terminate_process_group(proc.pid, proc, trial_token)
                            break
            finally:
                _terminate_process_group(proc.pid, proc, trial_token)
                log_thread.join(timeout=2.0)
                _restore_staging_permissions(sbox)
            wall_ms = max(1, round((time.monotonic() - started) * 1000))

            if quota_error is None:
                quota_error = _staging_usage_exceeded(
                    sbox, MAX_STAGE_TOTAL_BYTES, MAX_STAGE_FILES
                )
            staged_bytes = None
            size_error: str | None = quota_error
            if size_error is None:
                staged_bytes, size_error = _read_bounded_regular_file(
                    staged_out, MAX_RESULT_BYTES
                )
    finally:
        guest_contacted = gateway.guest_contacted
        gateway.close()

    decoded_dict: dict | None = None
    if staged_bytes is not None and size_error is None:
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(staged_bytes)
            if isinstance(loaded, dict):
                decoded_dict = loaded
    salvaged: dict = decoded_dict or {}

    if timed_out:
        elapsed_ms = max(wall_ms, timeout_s * 1000 + 1)
        in_tok = _nonneg_int(salvaged.get("input_tokens"))
        timeout_payload = dict(
            task_id=task_id,
            trial_token=trial_token,
            status="timeout",
            turns=_nonneg_int(salvaged.get("turns")),
            actions=_nonneg_int(salvaged.get("actions")),
            elapsed_ms=elapsed_ms,
            input_tokens=in_tok,
            cache_read_tokens=_nonneg_int(salvaged.get("cache_read_tokens"), cap=in_tok),
            output_tokens=_nonneg_int(salvaged.get("output_tokens")),
        )
        output_file.write_text(
            json.dumps(timeout_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return {**timeout_payload, "timed_out": True}

    # Only an explicit pre-action bootstrap/provider failure BEFORE the runner observed any
    # guest SSH/HTTP/CDP connection (and with zero turns/actions) is eligible for retry.
    if (
        not guest_contacted
        and size_error is None
        and decoded_dict is not None
        and decoded_dict.get("status") == "infra_failed"
        and type(decoded_dict.get("turns")) is int
        and decoded_dict.get("turns") == 0
        and type(decoded_dict.get("actions")) is int
        and decoded_dict.get("actions") == 0
    ):
        reason = str(
            decoded_dict.get("error") or _read_bounded_tail(log_file) or "bootstrap failure"
        )
        raise InfraBootstrapError(f"Pre-action adapter bootstrap failure: {reason[:240]}")

    if (
        size_error is None
        and staged_bytes is not None
        and decoded_dict is not None
        and _valid_structured_output(
            decoded_dict,
            returncode=0 if returncode is None else returncode,
        )
    ):
        output_file.write_bytes(staged_bytes)
        reported_ms = decoded_dict.get("elapsed_ms")
        actual_ms = max(wall_ms, reported_ms) if reported_ms is not None else wall_ms
        over_time = (
            actual_ms > timeout_s * 1000
            or decoded_dict.get("status") == "timeout"
            or bool(decoded_dict.get("timed_out"))
        )
        over_turns = int(decoded_dict.get("turns") or 0) > max_turns
        return {
            **decoded_dict,
            "elapsed_ms": actual_ms,
            "timed_out": over_time,
            "over_turns": over_turns,
        }

    # Any other crash, nonzero exit, quota/size violation, or missing/malformed result during
    # an established trial is preserved as a terminal zero-credit failed attempt.
    in_tok = _nonneg_int(salvaged.get("input_tokens"))
    actual_ms = max(wall_ms, _nonneg_int(salvaged.get("elapsed_ms")))
    over_time = actual_ms > timeout_s * 1000
    turns_val = _nonneg_int(salvaged.get("turns"))
    err_detail = size_error or _read_bounded_tail(log_file)
    crash_payload = dict(
        task_id=task_id,
        trial_token=trial_token,
        status="timeout" if over_time else "failed",
        exit_code=returncode,
        error=err_detail,
        turns=turns_val,
        actions=_nonneg_int(salvaged.get("actions")),
        elapsed_ms=actual_ms,
        input_tokens=in_tok,
        cache_read_tokens=_nonneg_int(salvaged.get("cache_read_tokens"), cap=in_tok),
        output_tokens=_nonneg_int(salvaged.get("output_tokens")),
    )
    output_file.write_text(
        json.dumps(crash_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return {
        **crash_payload,
        "timed_out": over_time,
        "over_turns": turns_val > max_turns,
        "crashed": True,
    }


def utmctl(*args: str) -> str:
    default_bin = Path("/Applications/UTM.app/Contents/MacOS/utmctl")
    exe = str(default_bin) if default_bin.is_file() else (shutil.which("utmctl") or "utmctl")
    cur_path = os.environ.get("PATH") or ""
    base_path = "/Applications/UTM.app/Contents/MacOS:/usr/bin:/bin:/usr/sbin:/sbin"
    env = {
        "HOME": str(Path.home()),
        "PATH": f"{base_path}:{cur_path}" if cur_path else base_path,
    }
    return subprocess.check_output([exe, *args], env=env, text=True, timeout=60).strip()


def run_single_trial(
    *,
    upstream: Path,
    work: Path,
    runs_root: Path,
    product: str,
    product_meta: dict,
    profile: dict,
    trial_spec: dict,
    ov: dict | None,
    template_name: str,
    adapter_cmd: str,
    adapter_roots: tuple[Path, ...] = (),
) -> None:
    upstream = upstream.resolve()
    work = work.resolve()
    runs_root = runs_root.resolve()
    max_turns = profile["max_turns"]
    timeout_s = profile["timeout_s"]
    uid = trial_spec["id"]
    task_file = upstream / trial_spec["path"]
    task_def = json.loads(task_file.read_bytes())
    guest_key = work / "guest_key"
    template_bundle = work / "templates" / f"{template_name}.utm"
    template_plist = template_bundle / "config.plist"
    if not guest_key.is_file() or not template_plist.is_file():
        raise FileNotFoundError(
            f"Prepared guest_key and template {template_plist} are required; see scripts/macarena/README.md"
        )
    tpl_uuid, _ = resolve_registered_vm(template_bundle, require_stopped=True)

    folder = runs_root / product / uid
    folder.mkdir(parents=True, exist_ok=True)
    attempt_file = folder / "attempt.json"
    res_file = folder / "result.json"
    if attempt_file.exists() or attempt_file.is_symlink():
        raise RuntimeError(
            f"Unfinalized established attempt exists for {product} {uid}; refusing automatic retry"
        )
    stamp = f"attempt-{int(time.time() * 1000)}"
    trace_dir = folder / stamp
    trace_dir.mkdir(parents=True, exist_ok=True)
    clone_name = f"livestage-{uid[:8]}-{os.getpid()}"
    clone_created = False
    clone_uuid = ""
    clone_bundle: Path | None = None
    ip = ""
    attempt_established = False

    try:
        with tempfile.TemporaryDirectory(prefix="livestage-macarena-grader-") as raw_grader:
            grader_dir = Path(raw_grader).resolve()
            with file_lock(work / "utm_clone.lock"):
                ensure_utm_name_available(clone_name)
                utmctl("clone", tpl_uuid, "--name", clone_name)
                clone_created = True
                post_clone = [
                    e for e in parse_utmctl_list(utmctl("list")) if e["name"] == clone_name
                ]
                if len(post_clone) == 1 and post_clone[0]["uuid"] != tpl_uuid:
                    clone_uuid = post_clone[0]["uuid"]
                clone_uuid, clone_bundle = locate_and_validate_clone(
                    template_bundle, clone_name, tpl_uuid
                )
                utmctl("start", clone_uuid)

            for _ in range(60):
                try:
                    candidate = utmctl("ip-address", clone_uuid).splitlines()
                except subprocess.CalledProcessError:
                    candidate = []
                if candidate and re.fullmatch(
                    r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", candidate[0].strip()
                ):
                    ip = candidate[0].strip()
                    break
                time.sleep(3)
            if not ip:
                raise RuntimeError(
                    f"Timed out waiting for UTM clone IP ({clone_name} / {clone_uuid})"
                )

            # Stage and start official MacArena :5000 server inside the disposable guest.
            stage = trace_dir / "vm_stage"
            shutil.copytree(upstream / "vm_files/server", stage / "server")
            shutil.copy2(HERE / "guest-start.sh", stage / "install.sh")
            ssh_opts = _ssh_base_opts(guest_key)
            subprocess.run(
                ["/usr/bin/scp", "-rq", *ssh_opts, str(stage), f"admin@{ip}:~/vm_files"],
                check=True,
                timeout=120,
            )
            shutil.rmtree(stage, ignore_errors=True)
            subprocess.run(
                ["/usr/bin/ssh", "-T", *ssh_opts, f"admin@{ip}", "sh ~/vm_files/install.sh"],
                check=True,
                timeout=120,
            )

            # Upload task fixtures and run pre_command (with reviewed override if applicable).
            for upload in task_def.get("pre_upload_files") or []:
                rel = str(upload["local_path"]).lstrip("/")
                src = (upstream / rel).resolve()
                if not src.is_relative_to(upstream.resolve()):
                    raise ValueError(f"Task upload path escapes checkout: {rel}")
                dst = str(upload.get("path") or upload["vm_path"])
                upload_guest_file(ip, src, dst)
            pre_cmd = (ov or {}).get("pre_command", task_def.get("pre_command"))
            if pre_cmd:
                pre_resp = run_guest_bash(ip, str(pre_cmd), timeout=180)
                if pre_resp.get("status") != "success":
                    raise RuntimeError(
                        f"pre_command failed: {(pre_resp.get('error') or pre_resp.get('output') or '')[:240]}"
                    )
            pre_delay = float(task_def.get("before_action_delay_seconds") or 0)
            if pre_delay > 0:
                time.sleep(min(pre_delay, 30.0))

            (trace_dir / "start.png").write_bytes(guest_http(ip, "/screenshot", timeout=30.0))
            cdp_url = probe_guest_cdp(ip, trial_spec["prompt"])
            grader_key = provision_grader_channel(ip, guest_key, grader_dir)

            # Persist a durable marker before launching the product adapter so an interrupted or
            # post-action-failed attempt can never appear unrun or silently receive a fresh retry.
            attempt_doc = dict(
                release=macarena.EDITION,
                product=product,
                product_meta=product_meta,
                profile=profile,
                id=uid,
                category=trial_spec["category"],
                task_sha256=trial_spec["sha256"],
                trace_dir=stamp,
                state="established",
            )
            _atomic_write_bytes(
                attempt_file,
                (json.dumps(attempt_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            )
            if res_file.is_file():
                with contextlib.suppress(OSError, ValueError):
                    if json.loads(res_file.read_bytes()).get("status") == "infra_failed":
                        res_file.unlink()
            attempt_established = True

            try:
                agent_out = invoke_adapter(
                    adapter_cmd,
                    product=product,
                    product_meta=product_meta,
                    profile=profile,
                    task_id=uid,
                    instruction=trial_spec["prompt"],
                    guest_ip=ip,
                    guest_key=guest_key,
                    guest_cdp=cdp_url,
                    trace_dir=trace_dir,
                    protected_roots=(upstream, work, runs_root.parent, runs_root, grader_dir),
                    adapter_roots=adapter_roots,
                )
            except InfraBootstrapError:
                attempt_established = False
                with contextlib.suppress(OSError):
                    attempt_file.unlink()
                raise

            # Enforce an end-of-trial guest boundary (terminating detached trial commands,
            # active admin SSH sessions, and the :5000 server while preserving evaluated apps),
            # then capture final screenshot and grade strictly via the root SSH channel.
            quiesce_guest_trial(ip, grader_key, timeout=30.0)
            (trace_dir / "final.png").write_bytes(
                capture_grader_screenshot(ip, grader_key, timeout=30.0)
            )

            over_time = bool(agent_out.get("timed_out"))
            over_turns = bool(agent_out.get("over_turns")) or (
                int(agent_out.get("turns") or 0) > max_turns
            )
            crashed = bool(agent_out.get("crashed"))
            if over_time:
                up_score = 0
                ver_score = 0
                status = "timeout"
            elif over_turns:
                up_score = 0
                ver_score = 0
                raw_st = str(agent_out.get("status") or "")
                status = raw_st if raw_st in ("max_turns", "failed") else "max_turns"
            elif crashed:
                up_score = 0
                ver_score = 0
                status = "failed"
            else:
                raw_wait = task_def.get("before_grading_delay_seconds")
                wait_s = float(5 if raw_wait is None else raw_wait)
                if wait_s > 0:
                    time.sleep(min(wait_s, 30.0))

                up_score, _ = eval_bash_spec(ip, grader_key, task_def.get("evaluator") or [])
                if ov and "evaluator" in ov:
                    ver_score, ver_err = eval_bash_spec(ip, grader_key, ov["evaluator"])
                    if ver_score is None:
                        raise RuntimeError(f"Verified override evaluator failed: {ver_err}")
                else:
                    if up_score is None:
                        raise RuntimeError("Upstream evaluator returned an execution error")
                    ver_score = up_score
                status = str(agent_out.get("status") or "completed")

            agent_bytes = (trace_dir / "agent_result.json").read_bytes()
            trace_sha = hashlib.sha256(agent_bytes).hexdigest()
            trial = dict(
                score=int(ver_score),
                upstream_score=up_score,
                status=status,
                turns=int(agent_out.get("turns") or 0),
                actions=int(agent_out.get("actions") or 0),
                elapsed_ms=int(agent_out["elapsed_ms"]),
                input_tokens=int(agent_out.get("input_tokens") or 0),
                cache_read_tokens=int(agent_out.get("cache_read_tokens") or 0),
                output_tokens=int(agent_out.get("output_tokens") or 0),
                trace=trace_sha,
            )
            macarena.check_trial(trial, max_turns=max_turns, timeout_s=timeout_s)
            record = dict(
                release=macarena.EDITION,
                product=product,
                product_meta=product_meta,
                profile=profile,
                id=uid,
                category=trial_spec["category"],
                task_sha256=trial_spec["sha256"],
                trace_dir=stamp,
                trial=trial,
            )
            encoded = (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            _atomic_write_bytes(trace_dir / "result.json", encoded)
            _atomic_write_bytes(res_file, encoded)
            with contextlib.suppress(OSError):
                attempt_file.unlink()
    except Exception as exc:  # noqa: BLE001
        if attempt_established:
            post_fail = dict(
                release=macarena.EDITION,
                product=product,
                product_meta=product_meta,
                profile=profile,
                id=uid,
                category=trial_spec["category"],
                task_sha256=trial_spec["sha256"],
                trace_dir=stamp,
                status="post_action_failed",
                error=str(exc)[:500],
            )
            _atomic_write_bytes(
                res_file,
                (json.dumps(post_fail, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            )
            raise
        fail_rec = dict(
            release=macarena.EDITION,
            product=product,
            id=uid,
            category=trial_spec["category"],
            task_sha256=trial_spec["sha256"],
            status="infra_failed",
            error=str(exc)[:500],
        )
        can_write_fail = not res_file.is_file()
        if not can_write_fail:
            with contextlib.suppress(OSError, ValueError):
                can_write_fail = json.loads(res_file.read_bytes()).get("status") == "infra_failed"
        if can_write_fail:
            _atomic_write_bytes(
                res_file,
                (json.dumps(fail_rec, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            )
        raise
    finally:
        if clone_created:
            target_vm = clone_uuid or clone_name
            with contextlib.suppress(Exception), file_lock(work / "utm_clone.lock"):
                utmctl("stop", target_vm)
            with contextlib.suppress(Exception), file_lock(work / "utm_clone.lock"):
                utmctl("delete", target_vm)
            if clone_bundle is not None and clone_bundle.exists():
                with contextlib.suppress(OSError):
                    shutil.rmtree(clone_bundle)


def resolve_profile(
    out_dir: Path,
    *,
    model: str | None,
    reasoning_effort: str | None,
    max_turns: int | None,
    timeout_s: int | None,
) -> dict:
    profile_path = out_dir / "profile.json"
    if profile_path.is_file():
        if profile_path.is_symlink():
            raise ValueError("Invalid symlinked profile.json")
        saved = macarena.check_profile(json.loads(profile_path.read_bytes()))
        for key, given in (
            ("model", model),
            ("reasoning_effort", reasoning_effort),
            ("max_turns", max_turns),
            ("timeout_s", timeout_s),
        ):
            if given is not None and saved[key] != given:
                raise ValueError(
                    f"Run directory is bound to {key}={saved[key]!r}; refusing {given!r}"
                )
        return saved
    created = macarena.check_profile(
        dict(
            model="deepseek-v4.1-flash-1214" if model is None else model,
            reasoning_effort="high" if reasoning_effort is None else reasoning_effort,
            max_turns=60 if max_turns is None else max_turns,
            timeout_s=1800 if timeout_s is None else timeout_s,
        )
    )
    profile_path.write_text(
        json.dumps(created, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return created


def resolve_product(
    out_dir: Path,
    product: str,
    name: str | None,
    revision: str | None,
    repository: str | None,
) -> dict:
    meta_path = out_dir / "products.json"
    existing = json.loads(meta_path.read_bytes()) if meta_path.is_file() else {}
    if product in existing:
        saved = existing[product]
        macarena.check_product_meta(product, saved)
        if revision is not None and saved["revision"] != revision:
            raise ValueError(
                f"Product {product!r} is bound to revision {saved['revision']}; refusing {revision}"
            )
        if name is not None and saved["name"] != name:
            raise ValueError(
                f"Product {product!r} is bound to name {saved['name']!r}; refusing {name!r}"
            )
        if repository is not None and saved.get("repository") != repository:
            raise ValueError(f"Product {product!r} repository differs from saved registration")
        return saved
    if not revision:
        raise ValueError(
            f"--product-revision (40-char commit SHA) is required when registering {product!r}"
        )
    entry = {"name": name or macarena.LABELS.get(product, product), "revision": revision}
    if repository:
        entry["repository"] = repository
    macarena.check_product_meta(product, entry)
    existing[product] = entry
    meta_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path, help="Clean MacPaw/MacArena checkout at dcdc7d3")
    parser.add_argument("work", type=Path, help="UTM template and guest_key working directory")
    parser.add_argument("output", type=Path, help="Run directory holding plan.json and runs/")
    parser.add_argument("--product", default="lexmount-cua", help="Product ID to run or check")
    parser.add_argument("--product-name", help="Display name when registering a product")
    parser.add_argument("--product-revision", help="40-char git commit SHA of the product")
    parser.add_argument("--product-repo", help="Optional public HTTPS repository URL")
    parser.add_argument("--adapter-cmd", help="Executable adapter invoked per trial")
    parser.add_argument(
        "--adapter-root",
        action="append",
        type=Path,
        default=[],
        help="Additional read-only runtime directory exposed inside the adapter sandbox",
    )
    parser.add_argument("--template", default=DEFAULT_TEMPLATE, help="Prepared stopped UTM name")
    parser.add_argument("--ids", nargs="+", help="Optional subset of task UUIDs to run")
    parser.add_argument("--model", help="Model name (defaults to deepseek-v4.1-flash-1214 on init)")
    parser.add_argument("--reasoning-effort", help="Reasoning effort (defaults to high on init)")
    parser.add_argument("--max-turns", type=int, help="Turn budget (defaults to 60 on init)")
    parser.add_argument("--timeout-s", type=int, help="Timeout in seconds (defaults to 1800)")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Verify saved trial evidence and export macarena.json without launching VMs",
    )
    parser.add_argument("--export", type=Path, help="Write exported macarena.json to this path")
    args = parser.parse_args()

    try:
        upstream = args.upstream.resolve()
        work = args.work.resolve()
        output = args.output.resolve()
        export_path = args.export.resolve() if args.export else None

        if args.offline:
            macarena.check_checkout(upstream)
            exported = macarena_results.export(
                output,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
                max_turns=args.max_turns,
                timeout_s=args.timeout_s,
            )
            text = json.dumps(exported, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
            if export_path:
                if export_path.exists():
                    parser.error(f"Choose a new export path: {export_path}")
                export_path.parent.mkdir(parents=True, exist_ok=True)
                export_path.write_text(text, encoding="utf-8")
            else:
                print(text, end="")
            return

        if not args.adapter_cmd:
            parser.error("--adapter-cmd is required for live execution (or pass --offline)")
        found_cmd = shutil.which(args.adapter_cmd)
        cmd_candidate = Path(found_cmd) if found_cmd else Path(args.adapter_cmd)
        adapter_path = str(cmd_candidate.resolve()) if cmd_candidate.is_file() else None
        if not adapter_path or not os.access(adapter_path, os.X_OK):
            parser.error(f"Adapter executable is unavailable: {args.adapter_cmd}")
        extra_roots = tuple(p.resolve() for p in args.adapter_root)

        output.mkdir(parents=True, exist_ok=True)
        profile = resolve_profile(
            output,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            max_turns=args.max_turns,
            timeout_s=args.timeout_s,
        )
        product_meta = resolve_product(
            output,
            args.product,
            args.product_name,
            args.product_revision,
            args.product_repo,
        )
        plan_file = output / "plan.json"
        if plan_file.is_file():
            saved_plan = json.loads(plan_file.read_bytes())
            prods = list(saved_plan.get("products") or [])
            if args.product not in prods:
                prods.append(args.product)
        else:
            prods = [args.product]

        current_plan = macarena.plan(upstream, tuple(prods))
        plan_file.write_text(
            json.dumps(current_plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        runs_root = output / "runs"
        todo = macarena.pending(
            current_plan,
            runs_root,
            args.product,
            args.ids,
            profile=profile,
            product_meta=product_meta,
        )
        ov_map = macarena.overrides()
        by_id = {t["id"]: t for t in current_plan["trials"]}
        infra_errors: list[str] = []
        for uid in todo:
            try:
                run_single_trial(
                    upstream=upstream,
                    work=work,
                    runs_root=runs_root,
                    product=args.product,
                    product_meta=product_meta,
                    profile=profile,
                    trial_spec=by_id[uid],
                    ov=ov_map.get(uid),
                    template_name=args.template,
                    adapter_cmd=adapter_path,
                    adapter_roots=extra_roots,
                )
            except Exception as trial_exc:  # noqa: BLE001
                infra_errors.append(f"{uid}: {trial_exc}")
                print(f"[infra_failed] {uid}: {trial_exc}", file=sys.stderr)
        if infra_errors:
            raise RuntimeError(
                f"{len(infra_errors)} task(s) hit infrastructure errors; rerun to retry: {infra_errors[0]}"
            )
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
