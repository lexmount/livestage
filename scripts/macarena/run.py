"""Run or verify the 49-task MacArena suite on disposable UTM macOS clones."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import hmac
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
import ssl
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
import zlib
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
MAX_PROXY_RESPONSE_BYTES = 16 * 1024 * 1024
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


class GraderCleanupError(RuntimeError):
    """Raised when a timed-out or disconnected guest evaluator cannot be verified terminated."""


class CloneCleanupError(RuntimeError):
    """Raised when a disposable UTM clone cannot be unregistered and deleted cleanly."""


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
_VALIDATED_UTM_SECTIONS = frozenset(
    {
        "Backend",
        "ConfigurationVersion",
        "Information",
        "System",
        "Virtualization",
        "Sharing",
        "SharedDirectory",
        "SharedDirectories",
        "Display",
        "Displays",
        "Drive",
        "Drives",
        "Network",
        "Networks",
        "Serial",
        "Serials",
        "Input",
        "Sound",
        "QEMU",
        "FileDrives",
    }
)
MAX_TLS_CLIENT_HELLO_BYTES = 65536
MAX_TLS_CLIENT_HELLO_RECORDS = 32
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
                _check_no_external_refs(drv, section=f"{key}[{idx}]")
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

    unknown_sections = set(cfg) - _VALIDATED_UTM_SECTIONS
    if unknown_sections:
        raise ValueError(
            f"Unvalidated UTM config sections: {sorted(str(k) for k in unknown_sections)!r}"
        )
    backend = cfg.get("Backend")
    if backend is not None and backend not in ("Apple", "QEMU"):
        raise ValueError(f"Unsupported UTM Backend {backend!r} in {bundle_dir}")
    cfg_ver = cfg.get("ConfigurationVersion")
    if cfg_ver is not None and (type(cfg_ver) is not int or cfg_ver < 1):
        raise ValueError(f"Invalid UTM ConfigurationVersion {cfg_ver!r} in {bundle_dir}")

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
    _check_no_external_refs(
        info,
        section="Information",
        allow_clipboard_flag=allow_pre_seal_clipboard,
    )

    qemu = cfg.get("QEMU")
    if qemu is not None:
        if not isinstance(qemu, dict):
            raise ValueError("Invalid QEMU section in UTM config.plist")
        if qemu.get("AdditionalArguments"):
            raise ValueError("UTM template cannot specify custom QEMU AdditionalArguments")

    _validate_drives(cfg, bundle_root)
    _validate_networks(cfg)
    for empty_list_sec in ("SharedDirectory", "SharedDirectories", "FileDrives"):
        if empty_list_sec in cfg and cfg[empty_list_sec] is not None:
            val = cfg[empty_list_sec]
            if not isinstance(val, list) or len(val) > 0:
                raise ValueError(
                    f"UTM template contains host attachments in {empty_list_sec}"
                )
    for serial_sec in ("Serial", "Serials"):
        if serial_sec in cfg and cfg[serial_sec] is not None:
            serials = cfg[serial_sec]
            if not isinstance(serials, list):
                raise ValueError(f"Invalid {serial_sec} section in UTM config.plist")
            for idx, entry in enumerate(serials):
                if not isinstance(entry, dict):
                    raise ValueError(
                        f"Invalid serial entry {serial_sec}[{idx}] in UTM config.plist"
                    )
                smode = entry.get("Mode")
                if smode not in (None, "", "Builtin", "None"):
                    raise ValueError(
                        f"UTM template {serial_sec}[{idx}] uses disallowed Mode={smode!r}"
                    )
                _check_no_external_refs(
                    entry,
                    section=f"{serial_sec}[{idx}]",
                    allow_clipboard_flag=allow_pre_seal_clipboard,
                )
    if "Input" in cfg and cfg["Input"] is not None:
        inp = cfg["Input"]
        if not isinstance(inp, dict):
            raise ValueError("Invalid Input section in UTM config.plist")
        if bool(inp.get("UsbSharing")) or int(inp.get("MaximumUsbShare") or 0) > 0:
            raise ValueError("UTM template enables host USB sharing in Input")
        _check_no_external_refs(
            inp,
            section="Input",
            allow_clipboard_flag=allow_pre_seal_clipboard,
        )
    for sec in ("Sharing", "QEMU", "Display", "Displays", "Sound"):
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
    if "System" in cfg and cfg["System"] is not None:
        sys_cfg = cfg["System"]
        if not isinstance(sys_cfg, dict):
            raise ValueError("Invalid System section in UTM config.plist")
        sys_rest = dict(sys_cfg)
        if "MacPlatform" in sys_rest and sys_rest["MacPlatform"] is not None:
            platform = sys_rest.pop("MacPlatform")
            if isinstance(platform, dict) and "AuxiliaryStoragePath" in platform:
                # MacPaw's Apple VM stores firmware state beside the guest disk.
                platform = platform.copy()
                aux = bundle_root / "Data" / "AuxiliaryStorage"
                if platform.pop("AuxiliaryStoragePath") != aux.name or not aux.is_file():
                    raise ValueError("Expected bundle-local Data/AuxiliaryStorage")
            _validate_platform_identity(
                platform,
                section="System.MacPlatform",
                allowed_keys=frozenset({"HardwareModel", "MachineIdentifier"}),
            )
        if "GenericPlatform" in sys_rest and sys_rest["GenericPlatform"] is not None:
            _validate_platform_identity(
                sys_rest.pop("GenericPlatform"),
                section="System.GenericPlatform",
                allowed_keys=frozenset({"MachineIdentifier"}),
            )
        if "Boot" in sys_rest and sys_rest["Boot"] is not None:
            _validate_boot_section(
                sys_rest.pop("Boot"),
                section="System.Boot",
                allow_clipboard_flag=allow_pre_seal_clipboard,
            )
        _check_no_external_refs(
            sys_rest,
            section="System",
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

    cfg.pop("SharedDirectory", None)
    cfg.pop("SharedDirectories", None)
    cfg.pop("FileDrives", None)
    if "Input" in cfg and isinstance(cfg["Input"], dict):
        inp_copy = dict(cfg["Input"])
        inp_copy["UsbSharing"] = False
        inp_copy.pop("MaximumUsbShare", None)
        cfg["Input"] = inp_copy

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

    for disp_key in ("Display", "Displays"):
        displays = cfg.get(disp_key)
        if isinstance(displays, list) and displays:
            cleaned_displays = []
            for d_entry in displays:
                if isinstance(d_entry, dict):
                    dcopy = dict(d_entry)
                    dcopy["DynamicResolution"] = False
                    cleaned_displays.append(dcopy)
                else:
                    cleaned_displays.append(d_entry)
            cfg[disp_key] = cleaned_displays

    rand_mac = mac_addr or ("02:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(5)))
    for net_key in ("Network", "Networks"):
        nets = cfg.get(net_key)
        if isinstance(nets, list) and nets:
            cleaned_nets = []
            for idx, entry in enumerate(nets):
                if not isinstance(entry, dict):
                    raise ValueError(f"Invalid {net_key}[{idx}] entry in UTM config.plist")
                ncopy = dict(entry)
                ncopy["MacAddress"] = (
                    rand_mac
                    if idx == 0
                    else ("02:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(5)))
                )
                if "NetworkMode" in ncopy:
                    ncopy["NetworkMode"] = "Shared"
                else:
                    ncopy["Mode"] = "Shared"
                ncopy.pop("PortForward", None)
                cleaned_nets.append(ncopy)
            cfg[net_key] = cleaned_nets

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


def discover_host_ip_for_guest(guest_ip: str) -> str:
    """Determine the local runner host IPv4 address routed to `guest_ip`."""
    target = ipaddress.IPv4Address(guest_ip.strip())
    if target.is_loopback:
        return "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((str(target), 22))
            local_ip = ipaddress.IPv4Address(probe.getsockname()[0])
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"Unable to determine runner host IPv4 route to guest {target}: {exc}"
        ) from exc
    if local_ip.is_unspecified or local_ip.is_multicast:
        raise RuntimeError(f"Invalid runner host source IPv4 {local_ip} for guest {target}")
    return str(local_ip)


TASK_ALLOWED_EGRESS_HOSTS: dict[str, tuple[str, ...]] = {
    "0824270c-c41f-4db0-a4f7-70e716f0f53c": (
        "marketplace.visualstudio.com",
        "open-vsx.org",
        "esbenp.gallery.vsassets.io",
        "esbenp.gallerycdn.vsassets.io",
        "gallery.vsassets.io",
    ),
    "a08d4ef6-e2de-476a-8097-d3a07776d619": (
        "repo.anaconda.com",
        "conda.anaconda.org",
        "pypi.org",
        "files.pythonhosted.org",
    ),
    "5649b5ef-5592-4c35-bed0-631809292b61": (
        "raw.githubusercontent.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    ),
    "f2031b4e-3098-4eae-8b57-9153189b81ba": (
        "example.com",
        "www.example.com",
    ),
}


def build_guest_pf_conf(
    *,
    runner_host_ips: tuple[str, ...] = ("192.168.64.1",),
    extra_blocked_cidrs: tuple[str, ...] = (),
    egress_proxy_port: int | None = None,
) -> str:
    """Build a default-deny macOS pf ruleset restricting inbound and guest-originated egress."""
    valid_hosts: list[str] = []
    for raw_host in runner_host_ips:
        host_addr = ipaddress.IPv4Address(raw_host.strip())
        if (
            host_addr.is_unspecified
            or host_addr.is_multicast
            or host_addr == ipaddress.IPv4Address("255.255.255.255")
        ):
            raise ValueError(
                f"Invalid runner host IPv4 address for guest pf allowlist: {raw_host!r}"
            )
        hs = str(host_addr)
        if hs not in valid_hosts:
            valid_hosts.append(hs)
    if not valid_hosts:
        raise ValueError(
            "At least one runner host IPv4 address is required for guest pf inbound isolation"
        )
    if egress_proxy_port is not None and (
        type(egress_proxy_port) is not int or not 1 <= egress_proxy_port <= 65535
    ):
        raise ValueError(f"Invalid guest egress proxy port: {egress_proxy_port!r}")

    merged_nets: list[str] = []
    for raw in (*DEFAULT_PRIVATE_IPV4_CIDRS, *extra_blocked_cidrs):
        net = ipaddress.IPv4Network(raw.strip(), strict=False)
        s = str(net)
        if s not in merged_nets:
            merged_nets.append(s)

    lines = [
        f"table <livestage_host> const {{ {', '.join(valid_hosts)} }}",
        f"table <livestage_private> const {{ {', '.join(merged_nets)} }}",
        "pass quick on lo0 all",
        "block drop in quick inet6 all",
        "block return out quick inet6 all",
        "pass in quick inet proto udp from any port 67 to any port 68 keep state",
        "pass in quick inet proto tcp from <livestage_host> to any port { 22, 5000, 9222 } flags S/SA keep state",
        "block drop in quick all",
        "pass out quick inet proto udp from any port 68 to any port 67 keep state",
    ]
    if egress_proxy_port is not None:
        lines.append(
            f"pass out quick inet proto tcp from any to <livestage_host> port {egress_proxy_port} flags S/SA keep state"
        )
    lines.extend(
        [
            "block return out quick inet from any to <livestage_private>",
            "block return out quick all",
        ]
    )
    return "\n".join(lines) + "\n"


def _reassemble_tls_client_hello(records: bytes) -> bytes | None:
    """Reassemble a complete TLS ClientHello handshake message across one or more TLS records."""
    pos = 0
    rec_count = 0
    hs_buf = bytearray()
    target_len: int | None = None
    while pos < len(records):
        if rec_count >= MAX_TLS_CLIENT_HELLO_RECORDS or len(records) - pos < 5:
            return None
        if records[pos] != 0x16 or records[pos + 1] != 0x03:
            return None
        rec_len = int.from_bytes(records[pos + 3 : pos + 5], "big")
        if rec_len <= 0 or rec_len > 16384 or pos + 5 + rec_len > len(records):
            return None
        hs_buf.extend(records[pos + 5 : pos + 5 + rec_len])
        pos += 5 + rec_len
        rec_count += 1
        if len(hs_buf) > MAX_TLS_CLIENT_HELLO_BYTES:
            return None
        if target_len is None and len(hs_buf) >= 4:
            if hs_buf[0] != 0x01:
                return None
            hs_len = int.from_bytes(hs_buf[1:4], "big")
            if hs_len < 38 or 4 + hs_len > MAX_TLS_CLIENT_HELLO_BYTES:
                return None
            target_len = 4 + hs_len
        if target_len is not None and len(hs_buf) >= target_len:
            if len(hs_buf) != target_len or pos != len(records):
                return None
            return bytes(hs_buf)
    return None


def _extract_tls_sni(record: bytes) -> str | None:
    """Extract the RFC 6066 Server Name Indication hostname from single- or multi-record TLS ClientHello bytes."""
    payload = _reassemble_tls_client_hello(record)
    if payload is None or len(payload) < 42 or payload[0] != 0x01:
        return None
    hs_len = int.from_bytes(payload[1:4], "big")
    if len(payload) != 4 + hs_len:
        return None
    end = len(payload)
    pos = 38
    if pos >= end:
        return None
    sid_len = payload[pos]
    pos += 1 + sid_len
    if sid_len > 32 or pos + 2 > end:
        return None
    cs_len = int.from_bytes(payload[pos : pos + 2], "big")
    pos += 2 + cs_len
    if cs_len == 0 or cs_len % 2 != 0 or pos + 1 > end:
        return None
    comp_len = payload[pos]
    pos += 1 + comp_len
    if comp_len == 0 or pos + 2 > end:
        return None
    ext_total = int.from_bytes(payload[pos : pos + 2], "big")
    pos += 2
    if pos + ext_total != end:
        return None
    while pos + 4 <= end:
        ext_type = int.from_bytes(payload[pos : pos + 2], "big")
        ext_len = int.from_bytes(payload[pos + 2 : pos + 4], "big")
        pos += 4
        if pos + ext_len > end:
            return None
        if ext_type == 0x0000 and ext_len >= 5:
            list_len = int.from_bytes(payload[pos : pos + 2], "big")
            if 2 + list_len != ext_len:
                return None
            q = pos + 2
            q_end = pos + ext_len
            while q + 3 <= q_end:
                name_type = payload[q]
                name_len = int.from_bytes(payload[q + 1 : q + 3], "big")
                q += 3
                if q + name_len > q_end:
                    return None
                if name_type == 0x00:
                    try:
                        return payload[q : q + name_len].decode("ascii").strip().lower().rstrip(".")
                    except UnicodeDecodeError:
                        return None
                q += name_len
        pos += ext_len
    return None


def _reject_ip_literal(host: str) -> None:
    """Reject raw IPv4, IPv6, bracketed IPv6, and numeric shorthand IP literals."""
    unbracketed = host[1:-1] if (host.startswith("[") and host.endswith("]")) else host
    try:
        ipaddress.ip_address(unbracketed)
    except ValueError:
        pass
    else:
        raise ValueError("Raw IP literals are forbidden in guest egress proxy")
    if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", unbracketed):
        raise ValueError("Numeric IP literals are forbidden in guest egress proxy")


def _resolve_public_egress_ip(
    hostname: str, blocked_nets: tuple[ipaddress.IPv4Network, ...]
) -> str:
    """Resolve an allowlisted hostname to a verified global IPv4 address outside blocked CIDRs."""
    host = hostname.strip().lower().rstrip(".")
    if not host:
        raise ValueError("Empty hostname")
    _reject_ip_literal(host)
    infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    for info in infos:
        addr = ipaddress.IPv4Address(info[4][0])
        if (
            addr.is_global
            and not addr.is_private
            and not addr.is_loopback
            and not addr.is_link_local
            and not addr.is_multicast
            and not addr.is_unspecified
            and not any(addr in net for net in blocked_nets)
        ):
            return str(addr)
    raise ValueError(f"No permitted public IPv4 address resolved for {host}")


def _resolve_provider_ip(
    hostname: str, blocked_nets: tuple[ipaddress.IPv4Network, ...]
) -> str:
    """Resolve the model provider hostname to a verified global IPv4 address at startup and dial time."""
    return _resolve_public_egress_ip(hostname, blocked_nets)


class _GuestEgressProxy:
    """Host-enforced domain & TLS-SNI allowlist proxy preventing guest-originated LLM inference."""

    def __init__(
        self,
        *,
        bind_ip: str,
        expected_guest_ip: str,
        allowed_hosts: tuple[str, ...],
        blocked_cidrs: tuple[str, ...] = (),
    ):
        self._allowed_hosts = frozenset(
            h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip()
        )
        if not self._allowed_hosts:
            raise ValueError("At least one allowlisted egress domain is required")
        for candidate in self._allowed_hosts:
            _reject_ip_literal(candidate)
        self._expected_guest_ip = expected_guest_ip.strip()
        self._blocked_nets = tuple(
            ipaddress.IPv4Network(c.strip(), strict=False)
            for c in (*DEFAULT_PRIVATE_IPV4_CIDRS, *blocked_cidrs)
        )
        self._closed = False
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._intake_sem = threading.BoundedSemaphore(128)
        self._sem = threading.BoundedSemaphore(16)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((bind_ip, 0))
            listener.listen(64)
        except BaseException:
            listener.close()
            raise
        self._sockets.add(listener)
        self._listener = listener
        self.port = int(listener.getsockname()[1])
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _track(self, sock: socket.socket) -> socket.socket:
        with self._lock:
            if self._closed:
                sock.close()
                raise OSError("Egress proxy closed")
            self._sockets.add(sock)
        return sock

    def _untrack(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)
        with contextlib.suppress(OSError):
            sock.close()

    def _dial_allowed_upstream(self, hostname: str, port: int) -> socket.socket:
        resolved_ip = _resolve_public_egress_ip(hostname, self._blocked_nets)
        up = socket.create_connection((resolved_ip, port), timeout=15.0)
        up.settimeout(None)
        return self._track(up)

    def _read_exact(self, sock: socket.socket, count: int, deadline: float) -> bytes | None:
        buf = bytearray()
        while len(buf) < count:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            chunk = sock.recv(count - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _read_tls_client_hello_records(
        self, sock: socket.socket, deadline: float
    ) -> bytes | None:
        raw_records = bytearray()
        hs_buf = bytearray()
        rec_count = 0
        target_len: int | None = None
        while True:
            if rec_count >= MAX_TLS_CLIENT_HELLO_RECORDS:
                return None
            tls_hdr = self._read_exact(sock, 5, deadline)
            if tls_hdr is None or tls_hdr[0] != 0x16 or tls_hdr[1] != 0x03:
                return None
            rec_len = int.from_bytes(tls_hdr[3:5], "big")
            if rec_len <= 0 or rec_len > 16384:
                return None
            if len(hs_buf) + rec_len > MAX_TLS_CLIENT_HELLO_BYTES:
                return None
            tls_body = self._read_exact(sock, rec_len, deadline)
            if tls_body is None:
                return None
            raw_records.extend(tls_hdr)
            raw_records.extend(tls_body)
            hs_buf.extend(tls_body)
            rec_count += 1
            if target_len is None and len(hs_buf) >= 4:
                if hs_buf[0] != 0x01:
                    return None
                hs_len = int.from_bytes(hs_buf[1:4], "big")
                if hs_len < 38 or 4 + hs_len > MAX_TLS_CLIENT_HELLO_BYTES:
                    return None
                target_len = 4 + hs_len
            if target_len is not None and len(hs_buf) >= target_len:
                if len(hs_buf) != target_len:
                    return None
                return bytes(raw_records)

    def _handle_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        tunnel_acquired = False
        try:
            deadline = time.monotonic() + 1.5
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                rem = deadline - time.monotonic()
                if rem <= 0 or len(raw) >= 16384:
                    client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                    return
                client.settimeout(rem)
                piece = client.recv(4096)
                if not piece:
                    return
                raw.extend(piece)
            head_bytes, leftover = bytes(raw).split(b"\r\n\r\n", 1)
            lines = head_bytes.decode("latin-1", errors="replace").split("\r\n")
            req_parts = lines[0].split()
            if len(req_parts) != 3:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            method, target, _ver = req_parts
            hdrs: dict[str, str] = {}
            for hline in lines[1:]:
                if ":" in hline:
                    hk, hv = hline.split(":", 1)
                    hdrs[hk.strip().lower()] = hv.strip()

            if method == "CONNECT":
                host_part, sep, port_part = target.rpartition(":")
                host_clean = host_part.strip().lower().rstrip(".")
                if (
                    not sep
                    or port_part != "443"
                    or host_clean not in self._allowed_hosts
                    or leftover
                ):
                    client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    return
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                tls_deadline = time.monotonic() + 1.5
                hello_records = self._read_tls_client_hello_records(client, tls_deadline)
                if hello_records is None or _extract_tls_sni(hello_records) != host_clean:
                    return
                if not self._sem.acquire(timeout=2.0):
                    return
                tunnel_acquired = True
                upstream = self._dial_allowed_upstream(host_clean, 443)
                upstream.sendall(hello_records)
                client.settimeout(None)

                def pump(src: socket.socket, dst: socket.socket) -> None:
                    try:
                        while True:
                            data = src.recv(16384)
                            if not data:
                                break
                            dst.sendall(data)
                    except OSError:
                        pass
                    finally:
                        with contextlib.suppress(OSError):
                            dst.shutdown(socket.SHUT_WR)

                t1 = threading.Thread(target=pump, args=(client, upstream), daemon=True)
                t2 = threading.Thread(target=pump, args=(upstream, client), daemon=True)
                t1.start()
                t2.start()
                t1.join()
                t2.join()
                return

            if method not in ("GET", "HEAD"):
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
                return
            if "transfer-encoding" in hdrs or int(hdrs.get("content-length") or "0") != 0:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            split = urllib.parse.urlsplit(target)
            host_clean = (split.hostname or "").strip().lower().rstrip(".")
            host_hdr = hdrs.get("host", "").partition(":")[0].strip().lower().rstrip(".")
            if (
                split.scheme.lower() != "http"
                or split.port not in (None, 80)
                or host_clean not in self._allowed_hosts
                or (host_hdr and host_hdr != host_clean)
            ):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            if not self._sem.acquire(timeout=2.0):
                client.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n")
                return
            tunnel_acquired = True
            rel_path = split.path or "/"
            if split.query:
                rel_path = f"{rel_path}?{split.query}"
            upstream = self._dial_allowed_upstream(host_clean, 80)
            out_lines = [
                f"{method} {rel_path} HTTP/1.1",
                f"Host: {host_clean}",
                "Connection: close",
            ]
            for hk, hv in hdrs.items():
                if hk not in ("host", "proxy-connection", "connection", "proxy-authorization"):
                    out_lines.append(f"{hk}: {hv}")
            upstream.sendall(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))
            while True:
                chunk = upstream.recv(16384)
                if not chunk:
                    break
                client.sendall(chunk)
        except (OSError, ValueError):
            with contextlib.suppress(OSError):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
        finally:
            if upstream is not None:
                self._untrack(upstream)
            self._untrack(client)
            if tunnel_acquired:
                self._sem.release()
            self._intake_sem.release()

    def _accept_loop(self) -> None:
        while True:
            try:
                client, addr = self._listener.accept()
            except OSError:
                break
            peer_ip = addr[0]
            if peer_ip != self._expected_guest_ip or not self._intake_sem.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    client.close()
                continue
            try:
                self._track(client)
            except OSError:
                self._intake_sem.release()
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            socks = list(self._sockets)
            self._sockets.clear()
        for sock in socks:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()


def _fsync_directory(dir_path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(str(dir_path), flags)
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EROFS):
            raise
    finally:
        os.close(dir_fd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    parent = path.parent
    missing_dirs: list[Path] = []
    cur = parent
    while not cur.exists():
        missing_dirs.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    parent.mkdir(parents=True, exist_ok=True)
    for created_dir in reversed(missing_dirs):
        if created_dir.parent != created_dir and created_dir.parent.is_dir():
            _fsync_directory(created_dir.parent)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        _fsync_directory(parent)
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


_RUN_LOCK_GUARD = threading.Lock()
_ACTIVE_RUN_LOCKS: dict[Path, tuple[int, int, int]] = {}


@contextlib.contextmanager
def run_directory_lock(runs_root: Path):
    """Acquire an exclusive lifetime lock on `runs_root` across threads and processes."""
    raw_root = Path(runs_root)
    if raw_root.is_symlink():
        raise ValueError(f"Invalid symlinked runs directory: {raw_root}")
    raw_root.mkdir(parents=True, exist_ok=True)
    canon_root = raw_root.resolve()
    lock_file = canon_root / ".runner.lock"
    if lock_file.is_symlink():
        raise ValueError(f"Invalid symlinked runner lock file: {lock_file}")

    tid = threading.get_ident()
    with _RUN_LOCK_GUARD:
        existing = _ACTIVE_RUN_LOCKS.get(canon_root)
        if existing is not None:
            owner_tid, fd, depth = existing
            if owner_tid != tid:
                raise RuntimeError(
                    f"Run directory {canon_root} is already locked by another active runner"
                )
            _ACTIVE_RUN_LOCKS[canon_root] = (owner_tid, fd, depth + 1)
        else:
            open_flags = (
                os.O_CREAT
                | os.O_RDWR
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(str(lock_file), open_flags, 0o600)
            try:
                fd_flags = fcntl.fcntl(fd, fcntl.F_GETFD)
                fcntl.fcntl(fd, fcntl.F_SETFD, fd_flags | fcntl.FD_CLOEXEC)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Runner lock path is not a regular file: {lock_file}")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError(
                        f"Run directory {canon_root} is already locked by another active runner"
                    ) from exc
            except BaseException:
                os.close(fd)
                raise
            _ACTIVE_RUN_LOCKS[canon_root] = (tid, fd, 1)

    try:
        yield
    finally:
        with _RUN_LOCK_GUARD:
            owner_tid, fd, depth = _ACTIVE_RUN_LOCKS[canon_root]
            if depth > 1:
                _ACTIVE_RUN_LOCKS[canon_root] = (owner_tid, fd, depth - 1)
            else:
                del _ACTIVE_RUN_LOCKS[canon_root]
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirects are not allowed", headers, fp)


_NO_PROXY = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def _read_bounded_http_response(
    resp, *, max_bytes: int, label: str = "Guest HTTP"
) -> bytes:
    """Read an HTTP response incrementally with hard size and truncation enforcement."""
    status = getattr(resp, "status", 200)
    if type(status) is int and not (200 <= status < 300):
        raise RuntimeError(f"{label} returned HTTP {status}")
    headers = getattr(resp, "headers", None)
    raw_cl = headers.get("Content-Length") if headers is not None else None
    expected_len: int | None = None
    if raw_cl is not None:
        cl_str = str(raw_cl).strip()
        if not re.fullmatch(r"[0-9]+", cl_str):
            raise ValueError(f"{label} returned invalid Content-Length {raw_cl!r}")
        expected_len = int(cl_str)
        if expected_len > max_bytes:
            raise ValueError(
                f"{label} Content-Length {expected_len} exceeds {max_bytes} bytes"
            )
    buf = bytearray()
    while True:
        chunk = resp.read(32768)
        if not chunk:
            break
        if len(buf) + len(chunk) > max_bytes:
            raise ValueError(f"{label} response exceeded {max_bytes} bytes")
        buf.extend(chunk)
    rem_len = getattr(resp, "length", None)
    if (expected_len is not None and len(buf) != expected_len) or rem_len not in (None, 0):
        raise ValueError(f"{label} response truncated before declared Content-Length")
    return bytes(buf)


def guest_http(
    ip: str,
    endpoint: str,
    payload: dict | None = None,
    timeout: float = 30.0,
    *,
    max_bytes: int | None = None,
) -> bytes:
    url = f"http://{ip}:5000{endpoint}"
    cap = (
        (MAX_SCREENSHOT_BYTES if endpoint == "/screenshot" else MAX_GRADER_OUTPUT_BYTES)
        if max_bytes is None
        else int(max_bytes)
    )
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
        return _read_bounded_http_response(resp, max_bytes=cap, label=f"Guest {endpoint}")


class _MultipartUploadStream:
    """Stream a bounded multipart/form-data body without reading the fixture into memory."""

    def __init__(self, prefix: bytes, file_obj, file_size: int, suffix: bytes):
        self._prefix = prefix
        self._file = file_obj
        self._expected_file_size = file_size
        self._file_read = 0
        self._suffix = suffix
        self._stage = 0
        self._stage_pos = 0

    def read(self, size: int = -1) -> bytes:
        want = 65536 if (size is None or size < 0) else int(size)
        if want == 0:
            return b""
        while True:
            if self._stage == 0:
                rem = len(self._prefix) - self._stage_pos
                if rem > 0:
                    take = min(want, rem)
                    out = self._prefix[self._stage_pos : self._stage_pos + take]
                    self._stage_pos += take
                    return out
                self._stage = 1
            elif self._stage == 1:
                rem = self._expected_file_size - self._file_read
                if rem > 0:
                    chunk = self._file.read(min(want, rem))
                    if not chunk:
                        raise ValueError("Task upload fixture truncated during upload")
                    self._file_read += len(chunk)
                    return chunk
                if self._file.read(1):
                    raise ValueError("Task upload fixture grew beyond declared size during upload")
                self._stage = 2
                self._stage_pos = 0
            else:
                rem = len(self._suffix) - self._stage_pos
                if rem <= 0:
                    return b""
                take = min(want, rem)
                out = self._suffix[self._stage_pos : self._stage_pos + take]
                self._stage_pos += take
                return out


def upload_guest_file(
    ip: str,
    local_file: Path,
    guest_path: str,
    timeout: float = 60.0,
    *,
    max_bytes: int = MAX_STAGE_FILE_BYTES,
) -> None:
    """Stream a bounded task fixture through the guest server /setup/upload endpoint."""
    if "\r" in guest_path or "\n" in guest_path:
        raise ValueError(f"Invalid control characters in guest upload path: {guest_path!r}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(local_file), flags)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Missing task upload fixture: {local_file}") from exc
    except OSError as exc:
        raise ValueError(f"Invalid or symlinked task upload fixture {local_file}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Task upload fixture is not a regular file: {local_file}")
        file_size = int(st.st_size)
        if file_size > max_bytes:
            raise ValueError(
                f"Task upload fixture {local_file} ({file_size} bytes) exceeds {max_bytes} bytes"
            )
        file_obj = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise

    with file_obj:
        boundary = f"----LiveStageMacArena{os.getpid()}{int(time.time() * 1000)}"
        raw_filename = Path(guest_path).name or local_file.name
        filename = re.sub(r'[\r\n"\\]', "_", raw_filename)
        prefix = (
            f"--{boundary}\r\n".encode()
            + b'Content-Disposition: form-data; name="file_path"\r\n\r\n'
            + guest_path.encode("utf-8")
            + f"\r\n--{boundary}\r\n".encode()
            + f'Content-Disposition: form-data; name="file_data"; filename="{filename}"\r\n'.encode()
            + b"Content-Type: application/octet-stream\r\n\r\n"
        )
        suffix = f"\r\n--{boundary}--\r\n".encode()
        total_length = len(prefix) + file_size + len(suffix)
        stream = _MultipartUploadStream(prefix, file_obj, file_size, suffix)
        req = urllib.request.Request(
            f"http://{ip}:5000/setup/upload",
            data=stream,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(total_length),
            },
            method="POST",
        )
        with _NO_PROXY.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Guest file upload failed ({resp.status}) for {guest_path}")
            _ = _read_bounded_http_response(
                resp, max_bytes=MAX_GRADER_OUTPUT_BYTES, label="Guest upload"
            )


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
    """Communicate with a subprocess while bounding stdin delivery and stdout/stderr within `timeout`."""
    deadline = time.monotonic() + max(0.0, float(timeout))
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
            with contextlib.suppress(OSError, ValueError):
                pipe.close()

    stdin_pipe = proc.stdin
    proc.stdin = None

    def writer(pipe, payload: bytes | None) -> None:
        if pipe is None:
            return
        try:
            if payload:
                view = memoryview(payload)
                offset = 0
                while offset < len(view):
                    chunk = view[offset : offset + 32768]
                    written = pipe.write(chunk)
                    if written is None:
                        offset += len(chunk)
                    elif written <= 0:
                        break
                    else:
                        offset += written
                pipe.flush()
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError, ValueError):
                pipe.close()

    t_out = threading.Thread(
        target=reader, args=(proc.stdout, out_chunks, max_stdout, False), daemon=True
    )
    t_err = threading.Thread(
        target=reader, args=(proc.stderr, err_chunks, max_stderr, True), daemon=True
    )
    t_in: threading.Thread | None = None
    if stdin_pipe is not None:
        t_in = threading.Thread(target=writer, args=(stdin_pipe, input_bytes), daemon=True)
    t_out.start()
    t_err.start()
    if t_in is not None:
        t_in.start()
    try:
        if t_in is not None:
            t_in.join(timeout=max(0.0, deadline - time.monotonic()))
            if t_in.is_alive():
                raise subprocess.TimeoutExpired(proc.args, timeout)
        proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)
        if t_in is not None:
            t_in.join(timeout=2.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        raise
    if t_in is not None:
        t_in.join(timeout=2.0)
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    return b"".join(out_chunks), b"".join(err_chunks), out_over, err_over


_GUEST_ROOT_PYTHON_CANDIDATES = " ".join(
    (
        "/opt/homebrew/Caskroom/miniconda/base/envs/server/bin/python3",
        "/opt/homebrew/Caskroom/miniconda/base/bin/python3",
        "/opt/homebrew/anaconda3/bin/python3",
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
        "/usr/bin/python3",
    )
)
_RESOLVE_GUEST_PYTHON_SH = (
    f"SYS_PY={GRADER_BIN_DIR}/python3; "
    'if [ ! -x "$SYS_PY" ]; then '
    "SYS_PY=''; "
    f"for cand in {_GUEST_ROOT_PYTHON_CANDIDATES}; do "
    'if [ -x "$cand" ] && "$cand" -I -c "import sys" >/dev/null 2>&1; then '
    'SYS_PY="$cand"; break; '
    "fi; "
    "done; "
    "fi; "
    '[ -n "$SYS_PY" ] && [ -x "$SYS_PY" ]'
)


def provision_grader_channel(
    ip: str,
    bootstrap_key: Path,
    grader_dir: Path,
    *,
    runner_host_ip: str | None = None,
    egress_proxy_port: int | None = None,
) -> Path:
    """Install guest pf inbound/outbound isolation, root grading SSH key, and revoke admin escalation."""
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
    host_source_ip = str(
        ipaddress.IPv4Address((runner_host_ip or discover_host_ip_for_guest(ip)).strip())
    )
    blocked_list = discover_host_blocked_cidrs()
    pf_conf = build_guest_pf_conf(
        runner_host_ips=(host_source_ip,),
        extra_blocked_cidrs=blocked_list,
        egress_proxy_port=egress_proxy_port,
    )
    proxy_setup_sh = (
        (
            f"PROXY_URL='http://{host_source_ip}:{egress_proxy_port}'\n"
            "if [ -x /usr/sbin/networksetup ]; then\n"
            "  /usr/sbin/networksetup -listallnetworkservices 2>/dev/null | tail -n +2 | sed 's/^\\*//' | while IFS= read -r svc; do\n"
            '    [ -n "$svc" ] || continue\n'
            f'    /usr/sbin/networksetup -setwebproxy "$svc" {host_source_ip} {egress_proxy_port} >/dev/null 2>&1 || true\n'
            f'    /usr/sbin/networksetup -setsecurewebproxy "$svc" {host_source_ip} {egress_proxy_port} >/dev/null 2>&1 || true\n'
            '    /usr/sbin/networksetup -setwebproxystate "$svc" on >/dev/null 2>&1 || true\n'
            '    /usr/sbin/networksetup -setsecurewebproxystate "$svc" on >/dev/null 2>&1 || true\n'
            "  done\n"
            "fi\n"
            'ADMIN_UID_PROXY=$(/usr/bin/id -u admin)\n'
            'for pv in http_proxy https_proxy HTTP_PROXY HTTPS_PROXY; do\n'
            '  /bin/launchctl asuser "$ADMIN_UID_PROXY" /bin/launchctl setenv "$pv" "$PROXY_URL" 2>/dev/null || true\n'
            "done\n"
        )
        if egress_proxy_port is not None
        else (
            "if [ -x /usr/sbin/networksetup ]; then\n"
            "  /usr/sbin/networksetup -listallnetworkservices 2>/dev/null | tail -n +2 | sed 's/^\\*//' | while IFS= read -r svc; do\n"
            '    [ -n "$svc" ] || continue\n'
            '    /usr/sbin/networksetup -setwebproxystate "$svc" off >/dev/null 2>&1 || true\n'
            '    /usr/sbin/networksetup -setsecurewebproxystate "$svc" off >/dev/null 2>&1 || true\n'
            "  done\n"
            "fi\n"
            'ADMIN_UID_PROXY=$(/usr/bin/id -u admin)\n'
            'for pv in http_proxy https_proxy HTTP_PROXY HTTPS_PROXY; do\n'
            '  /bin/launchctl asuser "$ADMIN_UID_PROXY" /bin/launchctl unsetenv "$pv" 2>/dev/null || true\n'
            "done\n"
        )
    )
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
        "rm -f /etc/ssh/sshd_config.d/00-livestage-revoke-admin.conf\n"
        "if [ ! -f /etc/ssh/sshd_config.d/99-livestage-grader.conf ]; then\n"
        "  printf 'PermitRootLogin prohibit-password\\n' > /etc/ssh/sshd_config.d/99-livestage-grader.conf\n"
        "  chmod 644 /etc/ssh/sshd_config.d/99-livestage-grader.conf\n"
        "  launchctl kickstart -k system/com.openssh.sshd 2>/dev/null || true\n"
        "fi\n"
        "cat > /etc/pf.anchors/com.livestage.isolation <<'EOF_PF'\n"
        f"{pf_conf}"
        "EOF_PF\n"
        "chown root:wheel /etc/pf.anchors/com.livestage.isolation\n"
        "chmod 600 /etc/pf.anchors/com.livestage.isolation\n"
        "/sbin/pfctl -nf /etc/pf.anchors/com.livestage.isolation\n"
        "/sbin/pfctl -Ef /etc/pf.anchors/com.livestage.isolation >/dev/null 2>&1 || (\n"
        "  /sbin/pfctl -f /etc/pf.anchors/com.livestage.isolation >/dev/null 2>&1\n"
        "  /sbin/pfctl -e >/dev/null 2>&1 || true\n"
        ")\n"
        "/sbin/pfctl -s info 2>/dev/null | grep -qi 'Status: Enabled'\n"
        "/sbin/pfctl -s rules 2>/dev/null | grep -q 'livestage_host'\n"
        "/sbin/pfctl -s rules 2>/dev/null | grep -q 'block drop in quick all'\n"
        "/sbin/pfctl -s rules 2>/dev/null | grep -q 'block return out quick all'\n"
        "/sbin/pfctl -s rules 2>/dev/null | grep -q 'livestage_private'\n"
        f"{proxy_setup_sh}"
        "chown -R root:wheel /opt/homebrew /usr/local 2>/dev/null || true\n"
        "chmod -R go-w /opt/homebrew /usr/local 2>/dev/null || true\n"
        "chown root:wheel /Applications 2>/dev/null || true\n"
        "chmod 0755 /Applications 2>/dev/null || true\n"
        f"mkdir -p {GRADER_WORK_DIR} {GRADER_BIN_DIR}\n"
        f"rm -rf {GRADER_WORK_DIR}/* {GRADER_WORK_DIR}/.[!.]* {GRADER_WORK_DIR}/..?* 2>/dev/null || true\n"
        "VERIFIED_PY=''\n"
        f"for candidate in {_GUEST_ROOT_PYTHON_CANDIDATES}; do\n"
        '  if [ -x "$candidate" ] && "$candidate" -I -c "import sys" >/dev/null 2>&1; then\n'
        '    VERIFIED_PY="$candidate"\n'
        "    break\n"
        "  fi\n"
        "done\n"
        'if [ -z "$VERIFIED_PY" ]; then\n'
        '  echo "No working root-owned python3 interpreter found on guest" >&2\n'
        "  exit 127\n"
        "fi\n"
        "{\n"
        "  printf '#!/bin/sh\\n'\n"
        '  printf \'exec "%s" -I "$@"\\n\' "$VERIFIED_PY"\n'
        f"}} > {GRADER_BIN_DIR}/python3\n"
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
        f'{GRADER_BIN_DIR}/python3 -I - "$ADMIN_UID" /var/root/.livestage-baseline-launchd.json <<\'EOF_LAUNCHD_SNAP\'\n'
        f"{_GUEST_LAUNCHD_SNAPSHOT_PY}\n"
        "EOF_LAUNCHD_SNAP\n"
        "/usr/bin/touch /var/root/.livestage-trial-start\n"
        "chmod 600 /var/root/.livestage-baseline-pids /var/root/.livestage-baseline-launchd.json /var/root/.livestage-trial-start\n"
        "rm -f /var/root/.livestage-pf-flushed\n"
        "( /bin/sleep 0.1; /sbin/pfctl -F states >/dev/null 2>&1; /usr/bin/touch /var/root/.livestage-pf-flushed && /bin/chmod 600 /var/root/.livestage-pf-flushed ) </dev/null >/dev/null 2>&1 &\n"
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
    verify_cmd = (
        'test "$(/usr/bin/id -u)" = 0 '
        "&& test -f /var/root/.livestage-pf-flushed "
        "&& ! /usr/bin/sudo -n -u admin /usr/bin/sudo -n true 2>/dev/null "
        "&& /sbin/pfctl -s info 2>/dev/null | /usr/bin/grep -qi 'Status: Enabled' "
        "&& /sbin/pfctl -s rules 2>/dev/null | /usr/bin/grep -q 'livestage_host' "
        "&& /sbin/pfctl -s rules 2>/dev/null | /usr/bin/grep -q 'block drop in quick all' "
        "&& /sbin/pfctl -s rules 2>/dev/null | /usr/bin/grep -q 'block return out quick all' "
        "&& /sbin/pfctl -s rules 2>/dev/null | /usr/bin/grep -q 'livestage_private'"
    )
    verify = None
    for attempt_idx in range(10):
        verify = subprocess.run(
            [
                "/usr/bin/ssh",
                "-T",
                *_ssh_base_opts(grader_key),
                f"root@{ip}",
                verify_cmd,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if verify.returncode == 0:
            break
        if attempt_idx + 1 < 10:
            time.sleep(0.15)
    if verify is None or verify.returncode != 0:
        err_msg = verify.stderr.strip()[:200] if verify is not None else "no response"
        raise RuntimeError(f"Unable to verify independent root grading channel: {err_msg}")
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
_ROOT_BIN_PREFIXES = ("/opt/homebrew/", "/usr/local/", "/Library/")
_ROOT_INTERP_PREFIXES = (
    "/opt/homebrew/",
    "/usr/local/",
    "/Library/",
    "/usr/bin/",
    "/Applications/Xcode.app/",
)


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
    verified_launchd_pids: set[int] | frozenset[int] = frozenset(),
    ppid: int = 1,
    killed_parents: set[int] | frozenset[int] = frozenset(),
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
            if (
                exe_base_low.startswith("python")
                and len(tokens) >= 3
                and tokens[1] == "-m"
                and tokens[2] in ("jupyter", "notebook", "jupyterlab", "jupyter_server")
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

    # Verified non-scripting macOS system services/XPC daemons: require trusted baseline PID
    # or provenance-verified launchd ownership (ppid == 1), never path prefix alone.
    if (
        ppid not in killed_parents
        and exe.startswith(_APPLE_SYSTEM_SERVICE_PREFIXES)
        and (pid in baseline_pids or (ppid == 1 and pid in verified_launchd_pids))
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


_TRUSTED_BASELINE_PLIST_PREFIXES = (
    "/System/",
    "/Library/LaunchAgents/",
    "/Library/LaunchDaemons/",
)
_LAUNCHD_PROVENANCE_KEYS = (
    "type",
    "path",
    "managed_by",
    "bundle_id",
    "program",
    "program_identifier",
    "parent_bundle_identifier",
    "btm_uuid",
    "working_directory",
    "run_interval",
    "properties",
    "arguments",
    "environment",
)
_LAUNCHD_DOMAIN_HEADER = re.compile(r"^(gui|user)/[0-9]+/\S+\s*=\s*\{\s*$")


def _read_verified_plist_provenance(
    plist_path: str,
    *,
    plist_map: dict[str, str] | None = None,
) -> tuple[int | None, str | None, bool]:
    """Read uid and SHA-256 of a launchd plist without following symlinks in any path component."""
    target = plist_path
    if plist_map and plist_path in plist_map:
        target = plist_map[plist_path]
    p = Path(target)
    if not p.is_absolute() or ".." in p.parts:
        return None, None, True
    cur = Path(p.anchor)
    try:
        st = os.lstat(cur)
        for part in p.parts[1:]:
            cur = cur / part
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode):
                return None, None, True
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
            return None, None, True
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(cur, flags)
        try:
            fst = os.fstat(fd)
            if (
                not stat.S_ISREG(fst.st_mode)
                or fst.st_dev != st.st_dev
                or fst.st_ino != st.st_ino
                or fst.st_size > 1024 * 1024
            ):
                return None, None, True
            chunks: list[bytes] = []
            total = 0
            while True:
                piece = os.read(fd, 65536)
                if not piece:
                    break
                chunks.append(piece)
                total += len(piece)
                if total > 1024 * 1024:
                    return None, None, True
            digest = hashlib.sha256(b"".join(chunks)).hexdigest()
            return int(fst.st_uid), digest, False
        finally:
            os.close(fd)
    except OSError:
        return None, None, True


def extract_launchd_job_provenance(
    print_output: str,
    *,
    resolve_plist: bool = False,
    plist_map: dict[str, str] | None = None,
) -> dict:
    """Extract immutable definition and provenance fields from `launchctl print` output."""
    fields: dict[str, str] = {}
    arguments: list[str] = []
    env_entries: list[str] = []
    block_stack: list[str] = []
    detected_domain = ""

    for raw_line in print_output.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        m_hdr = _LAUNCHD_DOMAIN_HEADER.match(s)
        if m_hdr and not block_stack:
            detected_domain = m_hdr.group(1)
            block_stack.append("__root__")
            continue
        if s == "}":
            if block_stack:
                block_stack.pop()
            continue
        if s.endswith("= {"):
            key_name = s[:-3].strip()
            block_stack.append(key_name)
            continue
        at_top = not block_stack or block_stack == ["__root__"]
        in_args = block_stack in (["arguments"], ["__root__", "arguments"])
        in_env = block_stack in (["environment"], ["__root__", "environment"])
        if in_args:
            arguments.append(s)
        elif in_env:
            env_entries.append(s)
        elif at_top and " = " in s:
            k, v = s.split(" = ", 1)
            k_clean = k.strip()
            if k_clean not in fields:
                fields[k_clean] = v.strip()

    raw_prog = fields.get("program", "")
    norm_prog = _normalize_verified_exe_path(raw_prog) if raw_prog else ""
    raw_path = fields.get("path", "")
    prov: dict = {
        "type": fields.get("type", ""),
        "path": raw_path,
        "managed_by": fields.get("managed_by", ""),
        "bundle_id": fields.get("bundle id", ""),
        "program": norm_prog,
        "program_identifier": fields.get("program identifier", ""),
        "parent_bundle_identifier": fields.get("parent bundle identifier", ""),
        "btm_uuid": fields.get("BTM uuid", ""),
        "working_directory": fields.get("working directory", ""),
        "run_interval": fields.get("run interval", ""),
        "properties": fields.get("properties", ""),
        "arguments": arguments,
        "environment": sorted(env_entries),
    }
    if detected_domain:
        prov["domain"] = detected_domain
    if resolve_plist and raw_path.startswith("/"):
        p_uid, p_sha, p_inv = _read_verified_plist_provenance(raw_path, plist_map=plist_map)
        prov["plist_uid"] = p_uid
        prov["plist_sha256"] = p_sha
        prov["plist_invalid"] = p_inv
    return prov


def _is_disallowed_baseline_program(exe_path: str) -> bool:
    if not exe_path:
        return False
    norm = _normalize_verified_exe_path(exe_path)
    base = os.path.basename(norm)
    return (
        base in _KILL_BASENAMES
        or base.lower().startswith(_INTERPRETER_PREFIXES)
        or any(marker in norm for marker in _EXECUTION_HOST_MARKERS)
    )


def _matches_verified_baseline_provenance(
    cur_prov: dict,
    base_prov: dict | None,
    *,
    trusted_plist_uid: int = 0,
) -> bool:
    if not isinstance(base_prov, dict) or not base_prov:
        return False
    if not (
        cur_prov.get("type")
        or cur_prov.get("path")
        or cur_prov.get("program")
        or cur_prov.get("arguments")
    ):
        return False
    for key in _LAUNCHD_PROVENANCE_KEYS:
        if cur_prov.get(key) != base_prov.get(key):
            return False
    raw_path = str(cur_prov.get("path") or "")
    if not raw_path:
        return False
    if raw_path.startswith("/"):
        if not raw_path.startswith(_TRUSTED_BASELINE_PLIST_PREFIXES):
            return False
        if cur_prov.get("plist_invalid") or base_prov.get("plist_invalid"):
            return False
        if "plist_sha256" in base_prov or "plist_sha256" in cur_prov:
            if (
                base_prov.get("plist_uid") != trusted_plist_uid
                or cur_prov.get("plist_uid") != trusted_plist_uid
                or not base_prov.get("plist_sha256")
                or cur_prov.get("plist_sha256") != base_prov.get("plist_sha256")
            ):
                return False
    elif raw_path.startswith("(submitted by launchctl"):
        return False

    eff_prog = str(cur_prov.get("program") or "")
    if not eff_prog:
        args = cur_prov.get("arguments") or []
        if args:
            eff_prog = _normalize_verified_exe_path(str(args[0]))
    return not _is_disallowed_baseline_program(eff_prog)


def should_unload_guest_launchd_job(
    label: str,
    print_output: str,
    *,
    baseline_jobs: dict[str, dict],
    domain: str | None = None,
    resolve_plist: bool = False,
    trusted_plist_uid: int = 0,
    plist_map: dict[str, str] | None = None,
) -> bool:
    """Return True if a user launchd job was added or replaced by the trial and must be unloaded."""
    lbl = label.strip()
    if not lbl:
        return False
    low_lbl = lbl.lower()
    if "vm_files" in low_lbl or "ui-harness" in low_lbl or "vm_files" in print_output:
        return True
    cur_prov = extract_launchd_job_provenance(
        print_output,
        resolve_plist=resolve_plist,
        plist_map=plist_map,
    )
    dom_key = domain or str(cur_prov.get("domain") or "")
    saved_for_label = baseline_jobs.get(lbl)
    base_prov: dict | None = None
    if isinstance(saved_for_label, dict):
        if dom_key and isinstance(saved_for_label.get(dom_key), dict):
            base_prov = saved_for_label[dom_key]
        elif not dom_key and ("path" in saved_for_label or "type" in saved_for_label):
            base_prov = saved_for_label
        elif not dom_key and len(saved_for_label) == 1:
            only_val = next(iter(saved_for_label.values()))
            if isinstance(only_val, dict):
                base_prov = only_val
    if _matches_verified_baseline_provenance(
        cur_prov,
        base_prov,
        trusted_plist_uid=trusted_plist_uid,
    ):
        return False
    # Only genuine GUI apps launched via macOS LaunchServices/runningboardd (no user plist, no
    # KeepAlive/StartInterval respawn policy, and non-script-host .app program) may remain loaded.
    prog = str(cur_prov.get("program") or "")
    if (
        lbl.startswith("application.")
        and cur_prov.get("managed_by") == "com.apple.runningboard"
        and str(cur_prov.get("path") or "").startswith("(submitted by runningboardd.")
        and prog.startswith(("/Applications/", "/System/Applications/", *_VERIFIED_APPLE_KEEP_APPS))
        and not any(marker in prog for marker in _EXECUTION_HOST_MARKERS)
    ):
        return False
    return True


_GUEST_LAUNCHD_COMMON_PY = """
import ctypes, hashlib, json, os, pathlib, re, shlex, signal, stat, subprocess, sys, time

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
ROOT_BIN_PREFIXES = ("/opt/homebrew/", "/usr/local/", "/Library/")
ROOT_INTERP_PREFIXES = (
    "/opt/homebrew/",
    "/usr/local/",
    "/Library/",
    "/usr/bin/",
    "/Applications/Xcode.app/",
)
TRUSTED_PLIST_PREFIXES = (
    "/System/",
    "/Library/LaunchAgents/",
    "/Library/LaunchDaemons/",
)
PROVENANCE_KEYS = (
    "type",
    "path",
    "managed_by",
    "bundle_id",
    "program",
    "program_identifier",
    "parent_bundle_identifier",
    "btm_uuid",
    "working_directory",
    "run_interval",
    "properties",
    "arguments",
    "environment",
)
DOMAIN_HDR_RE = re.compile(r"^(gui|user)/[0-9]+/\\S+\\s*=\\s*\\{\\s*$")

def normalize_exe(p):
    exe = p.strip()
    if exe.endswith(" (deleted)"):
        exe = exe[:-10]
    for pref in ("/System/Volumes/Preboot/Cryptexes/App", "/System/Volumes/Data"):
        if exe.startswith(pref + "/"):
            exe = exe[len(pref):]
    return exe

def read_verified_plist(plist_path, plist_overrides):
    target = plist_overrides.get(plist_path, plist_path)
    p = pathlib.Path(target)
    if not p.is_absolute() or ".." in p.parts:
        return None, None, True
    cur = pathlib.Path(p.anchor)
    try:
        st = os.lstat(cur)
        for part in p.parts[1:]:
            cur = cur / part
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode):
                return None, None, True
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1048576:
            return None, None, True
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(cur), flags)
        try:
            fst = os.fstat(fd)
            if (
                not stat.S_ISREG(fst.st_mode)
                or fst.st_dev != st.st_dev
                or fst.st_ino != st.st_ino
                or fst.st_size > 1048576
            ):
                return None, None, True
            chunks = []
            total = 0
            while True:
                piece = os.read(fd, 65536)
                if not piece:
                    break
                chunks.append(piece)
                total += len(piece)
                if total > 1048576:
                    return None, None, True
            return int(fst.st_uid), hashlib.sha256(b"".join(chunks)).hexdigest(), False
        finally:
            os.close(fd)
    except OSError:
        return None, None, True

def extract_provenance(print_output, plist_overrides):
    fields = {}
    arguments = []
    env_entries = []
    stack = []
    for raw_line in print_output.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if DOMAIN_HDR_RE.match(s) and not stack:
            stack.append("__root__")
            continue
        if s == "}":
            if stack:
                stack.pop()
            continue
        if s.endswith("= {"):
            stack.append(s[:-3].strip())
            continue
        at_top = (not stack) or stack == ["__root__"]
        if stack in (["arguments"], ["__root__", "arguments"]):
            arguments.append(s)
        elif stack in (["environment"], ["__root__", "environment"]):
            env_entries.append(s)
        elif at_top and " = " in s:
            k, v = s.split(" = ", 1)
            kc = k.strip()
            if kc not in fields:
                fields[kc] = v.strip()
    raw_prog = fields.get("program", "")
    raw_path = fields.get("path", "")
    prov = {
        "type": fields.get("type", ""),
        "path": raw_path,
        "managed_by": fields.get("managed_by", ""),
        "bundle_id": fields.get("bundle id", ""),
        "program": normalize_exe(raw_prog) if raw_prog else "",
        "program_identifier": fields.get("program identifier", ""),
        "parent_bundle_identifier": fields.get("parent bundle identifier", ""),
        "btm_uuid": fields.get("BTM uuid", ""),
        "working_directory": fields.get("working directory", ""),
        "run_interval": fields.get("run interval", ""),
        "properties": fields.get("properties", ""),
        "arguments": arguments,
        "environment": sorted(env_entries),
    }
    if raw_path.startswith("/"):
        p_uid, p_sha, p_inv = read_verified_plist(raw_path, plist_overrides)
        prov["plist_uid"] = p_uid
        prov["plist_sha256"] = p_sha
        prov["plist_invalid"] = p_inv
    return prov

def list_user_launchd_labels(uid):
    labels = set()
    r_list = subprocess.run(
        ["/bin/launchctl", "asuser", str(uid), "/bin/launchctl", "list"],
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
    for dom in ("gui/%d" % uid, "user/%d" % uid):
        r_dom = subprocess.run(["/bin/launchctl", "print", dom], capture_output=True, text=True)
        if r_dom.returncode == 0:
            for line in r_dom.stdout.splitlines():
                m = svc_row.match(line)
                if m:
                    labels.add(m.group(1))
    return labels

def inspect_launchd_domains(uid, label):
    doms = {}
    for dk in ("gui", "user"):
        r = subprocess.run(
            ["/bin/launchctl", "print", "%s/%d/%s" % (dk, uid, label)],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0 and r.stdout.strip():
            doms[dk] = r.stdout
    return doms
""".strip()

_GUEST_LAUNCHD_SNAPSHOT_PY = (
    _GUEST_LAUNCHD_COMMON_PY
    + """

snap_uid = int(sys.argv[1])
snap_out = sys.argv[2]
plist_map_arg = sys.argv[3] if len(sys.argv) > 3 else ""
snap_plist_overrides = {}
if plist_map_arg and os.path.isfile(plist_map_arg):
    with open(plist_map_arg, "r", encoding="utf-8") as fh:
        snap_plist_overrides = {str(k): str(v) for k, v in json.load(fh).items()}

snapshot = {}
for lbl in sorted(list_user_launchd_labels(snap_uid)):
    dom_outs = inspect_launchd_domains(snap_uid, lbl)
    if not dom_outs:
        continue
    snapshot[lbl] = {
        dk: extract_provenance(out_txt, snap_plist_overrides)
        for dk, out_txt in dom_outs.items()
    }
with open(snap_out, "w", encoding="utf-8") as fh:
    json.dump(snapshot, fh, indent=2, sort_keys=True)
    fh.write("\\n")
"""
)

_GUEST_QUIESCE_PY = (
    _GUEST_LAUNCHD_COMMON_PY
    + """

target_uid = int(sys.argv[1])
baseline_path = sys.argv[2] if len(sys.argv) > 2 else "/var/root/.livestage-baseline-pids"
launchd_base_path = sys.argv[3] if len(sys.argv) > 3 else "/var/root/.livestage-baseline-launchd.json"
exe_map_path = sys.argv[4] if len(sys.argv) > 4 else ""
plist_map_path = sys.argv[5] if len(sys.argv) > 5 else ""
trusted_plist_uid = int(sys.argv[6]) if len(sys.argv) > 6 else 0

baseline = set()
if os.path.isfile(baseline_path):
    with open(baseline_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if s.isdigit():
                baseline.add(int(s))
baseline_launchd = {}
if os.path.isfile(launchd_base_path):
    with open(launchd_base_path, "r", encoding="utf-8") as fh:
        loaded_ld = json.load(fh)
        if isinstance(loaded_ld, dict):
            baseline_launchd = loaded_ld
exe_overrides = {}
if exe_map_path and os.path.isfile(exe_map_path):
    with open(exe_map_path, "r", encoding="utf-8") as fh:
        exe_overrides = {int(k): str(v) for k, v in json.load(fh).items()}
plist_overrides = {}
if plist_map_path and os.path.isfile(plist_map_path):
    with open(plist_map_path, "r", encoding="utf-8") as fh:
        plist_overrides = {str(k): str(v) for k, v in json.load(fh).items()}

_libproc = None
if sys.platform == "darwin":
    try:
        _libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    except OSError:
        _libproc = None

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

def classify(pid, ppid, exe_path, args, killed_parents, verified_ld_pids):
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
            if (
                exe_low.startswith("python")
                and len(tokens) >= 3
                and tokens[1] == "-m"
                and tokens[2] in ("jupyter", "notebook", "jupyterlab", "jupyter_server")
            ):
                return "freeze"
        return "kill"
    if exe_low.startswith(INTERP_PREFIXES):
        return "kill"
    if exe.startswith(VERIFIED_APPLE_KEEP_APPS):
        return "keep"
    if exe.startswith("/System/Applications/"):
        return "freeze"
    if (
        ppid not in killed_parents
        and exe.startswith(APPLE_SYS_SERVICES)
        and (pid in baseline or (ppid == 1 and pid in verified_ld_pids))
    ):
        return "keep"
    return "kill"

def is_disallowed_prog(exe_path):
    if not exe_path:
        return False
    norm = normalize_exe(exe_path)
    base = os.path.basename(norm)
    return (
        base in KILL_BASENAMES
        or base.lower().startswith(INTERP_PREFIXES)
        or any(m in norm for m in EXEC_HOSTS)
    )

def matches_baseline_provenance(cur_prov, base_prov):
    if not isinstance(base_prov, dict) or not base_prov:
        return False
    if not (
        cur_prov.get("type")
        or cur_prov.get("path")
        or cur_prov.get("program")
        or cur_prov.get("arguments")
    ):
        return False
    for key in PROVENANCE_KEYS:
        if cur_prov.get(key) != base_prov.get(key):
            return False
    raw_path = str(cur_prov.get("path") or "")
    if not raw_path:
        return False
    if raw_path.startswith("/"):
        if not raw_path.startswith(TRUSTED_PLIST_PREFIXES):
            return False
        if cur_prov.get("plist_invalid") or base_prov.get("plist_invalid"):
            return False
        if (
            base_prov.get("plist_uid") != trusted_plist_uid
            or cur_prov.get("plist_uid") != trusted_plist_uid
            or not base_prov.get("plist_sha256")
            or cur_prov.get("plist_sha256") != base_prov.get("plist_sha256")
        ):
            return False
    elif raw_path.startswith("(submitted by launchctl"):
        return False
    eff_prog = str(cur_prov.get("program") or "")
    if not eff_prog:
        args = cur_prov.get("arguments") or []
        if args:
            eff_prog = normalize_exe(str(args[0]))
    return not is_disallowed_prog(eff_prog)

def should_unload_domain_job(label, dom_kind, info):
    lbl = label.strip()
    if not lbl:
        return False
    low = lbl.lower()
    if "vm_files" in low or "ui-harness" in low or "vm_files" in info:
        return True
    cur_prov = extract_provenance(info, plist_overrides)
    saved_doms = baseline_launchd.get(lbl)
    base_prov = saved_doms.get(dom_kind) if isinstance(saved_doms, dict) else None
    if matches_baseline_provenance(cur_prov, base_prov):
        return False
    prog = str(cur_prov.get("program") or "")
    if (
        lbl.startswith("application.")
        and cur_prov.get("managed_by") == "com.apple.runningboard"
        and str(cur_prov.get("path") or "").startswith("(submitted by runningboardd.")
        and (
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
    for lbl in sorted(list_user_launchd_labels(target_uid)):
        dom_outs = inspect_launchd_domains(target_uid, lbl)
        if not dom_outs:
            found.append(("list", lbl, ""))
            continue
        for dk, info in sorted(dom_outs.items()):
            if should_unload_domain_job(lbl, dk, info):
                found.append((dk, lbl, info))
    return found

def unload_and_verify_launchd():
    # Boot out trial-added and baseline-replaced user launchd registrations without
    # unlinking user-controlled paths as root (immune to symlinked parent directories).
    flagged = find_trial_launchd_jobs()
    by_label = {}
    for dk, lbl, _info in flagged:
        by_label.setdefault(lbl, set()).add(dk)
    for lbl in sorted(by_label):
        dom_kinds = by_label[lbl]
        if "gui" in dom_kinds or "list" in dom_kinds:
            subprocess.run(
                ["/bin/launchctl", "bootout", "gui/%d/%s" % (target_uid, lbl)],
                capture_output=True,
            )
        if "user" in dom_kinds or "list" in dom_kinds:
            subprocess.run(
                ["/bin/launchctl", "bootout", "user/%d/%s" % (target_uid, lbl)],
                capture_output=True,
            )
        remaining_doms = inspect_launchd_domains(target_uid, lbl)
        if not any(dk not in dom_kinds for dk in remaining_doms):
            subprocess.run(
                ["/bin/launchctl", "asuser", str(target_uid), "/bin/launchctl", "remove", lbl],
                capture_output=True,
            )
    remaining = ["%s/%s" % (dk, lbl) for dk, lbl, _ in find_trial_launchd_jobs()]
    if remaining:
        sys.stderr.write("Retained trial launchd job(s) refused to unload: %s\\n" % ", ".join(remaining))
        sys.exit(1)

def collect_verified_launchd_pids():
    active_by_label = {}
    pid_row = re.compile(r"^\\s*([1-9][0-9]*)\\s+-?[0-9]+\\s+(\\S+)\\s*$")
    r_list = subprocess.run(
        ["/bin/launchctl", "asuser", str(target_uid), "/bin/launchctl", "list"],
        capture_output=True,
        text=True,
    )
    if r_list.returncode == 0:
        for line in r_list.stdout.splitlines()[1:]:
            m = pid_row.match(line)
            if m:
                active_by_label.setdefault(m.group(2), set()).add(int(m.group(1)))
    for dom in ("gui/%d" % target_uid, "user/%d" % target_uid):
        r_dom = subprocess.run(["/bin/launchctl", "print", dom], capture_output=True, text=True)
        if r_dom.returncode == 0:
            for line in r_dom.stdout.splitlines():
                m = pid_row.match(line)
                if m:
                    active_by_label.setdefault(m.group(2), set()).add(int(m.group(1)))
    verified = set()
    for lbl, pids in active_by_label.items():
        dom_outs = inspect_launchd_domains(target_uid, lbl)
        if dom_outs and all(
            not should_unload_domain_job(lbl, dk, info) for dk, info in dom_outs.items()
        ):
            verified.update(pids)
    return verified

me = os.getpid()
killed = set()
frozen = set()
last_signal_errors = []

def snapshot_target_processes():
    ids_out = subprocess.check_output(["/bin/ps", "-axo", "uid=,pid=,ppid=,state="], text=True)
    args_out = subprocess.check_output(["/bin/ps", "-axo", "pid=,args="], text=True)
    args_by_pid = {}
    for line in args_out.splitlines():
        ap = line.strip().split(None, 1)
        if ap:
            try:
                args_by_pid[int(ap[0])] = ap[1] if len(ap) > 1 else ""
            except ValueError:
                pass
    entries = []
    for raw in ids_out.splitlines():
        parts = raw.split()
        if len(parts) < 4:
            continue
        try:
            uid, pid, ppid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        st = parts[3].upper()
        if uid != target_uid or pid == me or pid <= 1 or st.startswith("Z"):
            continue
        args = args_by_pid.get(pid, "")
        exe_path = resolve_exe(pid)
        entries.append((pid, ppid, st, exe_path, args))
    return entries

def sweep_processes(kill_now):
    verified_ld_pids = collect_verified_launchd_pids()
    to_kill = []
    to_freeze = []
    for pid, ppid, st, exe_path, args in snapshot_target_processes():
        act = classify(pid, ppid, exe_path, args, killed, verified_ld_pids)
        if act == "kill":
            to_kill.append(pid)
        elif act == "freeze" and (pid not in frozen or not st.startswith("T")):
            to_freeze.append(pid)
    for pid in to_freeze:
        try:
            os.kill(pid, signal.SIGSTOP)
        except ProcessLookupError:
            frozen.discard(pid)
        except OSError as exc:
            frozen.discard(pid)
            last_signal_errors.append("SIGSTOP pid %d: %s" % (pid, exc))
        else:
            frozen.add(pid)
    for pid in to_kill:
        try:
            os.kill(pid, signal.SIGSTOP)
        except ProcessLookupError:
            killed.add(pid)
            continue
        except OSError as exc:
            last_signal_errors.append("SIGSTOP pid %d: %s" % (pid, exc))
        if kill_now:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                killed.add(pid)
            except OSError as exc:
                last_signal_errors.append("SIGKILL pid %d: %s" % (pid, exc))
            else:
                killed.add(pid)
    return len(to_kill)

def verify_processes_quiesced():
    survivors = []
    unstopped = []
    for attempt in range(10):
        verified_ld_pids = collect_verified_launchd_pids()
        survivors = []
        unstopped = []
        for pid, ppid, st, exe_path, args in snapshot_target_processes():
            act = classify(pid, ppid, exe_path, args, killed, verified_ld_pids)
            if act == "kill":
                survivors.append("%d(%s)" % (pid, st))
            elif act == "freeze" and not st.startswith("T"):
                unstopped.append("%d(%s)" % (pid, st))
        if not survivors and not unstopped:
            return
        if attempt < 9:
            for item in unstopped:
                p = int(item.split("(", 1)[0])
                try:
                    os.kill(p, signal.SIGSTOP)
                except OSError as exc:
                    frozen.discard(p)
                    last_signal_errors.append("SIGSTOP pid %d: %s" % (p, exc))
                else:
                    frozen.add(p)
            for item in survivors:
                p = int(item.split("(", 1)[0])
                try:
                    os.kill(p, signal.SIGKILL)
                except ProcessLookupError:
                    killed.add(p)
                except OSError as exc:
                    last_signal_errors.append("SIGKILL pid %d: %s" % (p, exc))
                else:
                    killed.add(p)
            time.sleep(0.05)
    details = []
    if survivors:
        details.append("surviving kill targets: " + ", ".join(survivors))
    if unstopped:
        details.append("runnable freeze targets: " + ", ".join(unstopped))
    if last_signal_errors:
        details.append("signal errors: " + "; ".join(last_signal_errors[-5:]))
    sys.stderr.write("Guest process quiescence verification failed: " + "; ".join(details) + "\\n")
    sys.exit(1)

# 1) Freeze all active processes first so none can register new launchd jobs during unload.
sweep_processes(kill_now=False)
# 2) Unload all trial-registered or baseline-replaced launchd jobs and fail closed if any remain.
unload_and_verify_launchd()
# 3) SIGSTOP + SIGKILL all trial workers/kernels/shells across sweeps, then verify zero survivors.
for _ in range(3):
    if sweep_processes(kill_now=True) == 0:
        break
    time.sleep(0.1)
unload_and_verify_launchd()
verify_processes_quiesced()
"""
)


_REVOKE_ADMIN_SSH_SH = (
    "mkdir -p /etc/ssh/sshd_config.d && "
    "TMP_REV=/etc/ssh/sshd_config.d/.00-livestage-revoke-admin.conf.$$ && "
    "printf 'AllowUsers root\\nDenyUsers admin\\n' > \"$TMP_REV\" && "
    '/usr/sbin/chown root:wheel "$TMP_REV" && '
    '/bin/chmod 0644 "$TMP_REV" && '
    '/bin/mv "$TMP_REV" /etc/ssh/sshd_config.d/00-livestage-revoke-admin.conf && '
    'if [ -f /var/run/sshd.pid ]; then /bin/kill -HUP "$(/bin/cat /var/run/sshd.pid)" 2>/dev/null || true; fi'
)


def quiesce_guest_trial(ip: str, grader_key: Path, timeout: float = 30.0) -> None:
    """Stop active admin SSH/server sessions, launchd jobs, and trial commands before grading."""
    quiesce_script = (
        "set -eu\n"
        f"{_REVOKE_ADMIN_SSH_SH}\n"
        "/usr/bin/crontab -u admin -r 2>/dev/null || true\n"
        "ADMIN_UID=$(/usr/bin/id -u admin)\n"
        f"{_RESOLVE_GUEST_PYTHON_SH}\n"
        '"$SYS_PY" -I - "$ADMIN_UID" /var/root/.livestage-baseline-pids /var/root/.livestage-baseline-launchd.json <<\'EOF_QUIESCE\'\n'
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
    """Revoke admin SSH access via root-owned sshd_config.d and capture final guest screenshot."""
    remote_cmd = (
        "set -eu; umask 077; "
        f"{_REVOKE_ADMIN_SSH_SH}; "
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


_GRADER_SUPERVISOR_PY = """
import os, signal, subprocess, sys, threading, time

timeout_s = float(sys.argv[1])
max_bytes = int(sys.argv[2])
token = sys.argv[3]
cmd = sys.argv[4:]
me = os.getpid()
my_pgid = os.getpgrp()
needle = "LIVESTAGE_GRADER_TOKEN=" + token
script_marker = ".livestage-grader-" + token + ".sh"

def find_matching_pids(root_pgid):
    has_proc = os.path.isdir("/proc")
    ps_cmd = (
        ["/bin/ps", "-axo", "pid=,ppid=,pgid=,state=,args="]
        if has_proc
        else ["/bin/ps", "-axwwE", "-o", "pid=,ppid=,pgid=,state=,command="]
    )
    out = subprocess.check_output(ps_cmd, text=True, errors="replace")
    parsed = []
    ppid_by_pid = {}
    for raw in out.splitlines():
        parts = raw.strip().split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
        except ValueError:
            continue
        st = parts[3].upper()
        cmd_s = parts[4] if len(parts) > 4 else ""
        ppid_by_pid[pid] = ppid
        parsed.append((pid, ppid, pgid, st, cmd_s))

    ancestors = set([me])
    cur_anc = me
    while cur_anc in ppid_by_pid:
        nxt = ppid_by_pid[cur_anc]
        if nxt <= 1 or nxt in ancestors:
            break
        ancestors.add(nxt)
        cur_anc = nxt

    rows = []
    direct = set()
    pgids = set()
    if root_pgid > 1 and root_pgid != my_pgid:
        pgids.add(root_pgid)
    for pid, ppid, pgid, st, cmd_s in parsed:
        if pid <= 1 or pid in ancestors or pgid == my_pgid or st.startswith("Z"):
            continue
        rows.append((pid, ppid, pgid))
        hit = (
            (root_pgid > 1 and pgid == root_pgid)
            or (needle in cmd_s)
            or (script_marker in cmd_s)
        )
        if not hit and has_proc:
            try:
                with open("/proc/%d/environ" % pid, "rb") as fh:
                    if needle.encode("utf-8") in fh.read(262144):
                        hit = True
            except OSError:
                pass
        if hit:
            direct.add(pid)
            if pgid > 1 and pgid != my_pgid:
                pgids.add(pgid)
    changed = True
    while changed:
        changed = False
        for pid, ppid, pgid in rows:
            if pid not in direct and (ppid in direct or pgid in pgids):
                direct.add(pid)
                if pgid > 1 and pgid != my_pgid:
                    pgids.add(pgid)
                changed = True
    return direct, pgids

def terminate_and_verify(proc_obj, root_pgid):
    for _ in range(25):
        if proc_obj is not None:
            proc_obj.poll()
        pids, pgids = find_matching_pids(root_pgid)
        if not pids:
            if proc_obj is not None:
                try:
                    proc_obj.wait(timeout=0.2)
                except Exception:
                    pass
            return True
        for g in pgids:
            try:
                os.killpg(g, signal.SIGSTOP)
            except OSError:
                pass
        for p in pids:
            try:
                os.kill(p, signal.SIGSTOP)
            except OSError:
                pass
        for g in pgids:
            try:
                os.killpg(g, signal.SIGKILL)
            except OSError:
                pass
        for p in pids:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        if proc_obj is not None:
            try:
                proc_obj.wait(timeout=0.1)
            except Exception:
                pass
        time.sleep(0.05)
    if proc_obj is not None:
        proc_obj.poll()
    rem_pids, _ = find_matching_pids(root_pgid)
    return len(rem_pids) == 0

if not cmd:
    try:
        ok = terminate_and_verify(None, 0)
    except Exception:
        ok = False
    sys.exit(0 if ok else 125)

out_chunks = []
err_chunks = []
out_len = [0]
err_len = [0]

def drain(pipe, sink, counter):
    if pipe is None:
        return
    try:
        while True:
            chunk = pipe.read(32768)
            if not chunk:
                break
            rem = max_bytes - counter[0]
            if rem > 0:
                sink.append(chunk[:rem])
            counter[0] += len(chunk)
    except OSError:
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass

proc = subprocess.Popen(
    cmd,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    start_new_session=True,
)
t_o = threading.Thread(target=drain, args=(proc.stdout, out_chunks, out_len), daemon=True)
t_e = threading.Thread(target=drain, args=(proc.stderr, err_chunks, err_len), daemon=True)
t_o.start()
t_e.start()
timed_out = False
try:
    rc = proc.wait(timeout=timeout_s)
except subprocess.TimeoutExpired:
    timed_out = True
    rc = -1
try:
    clean_ok = terminate_and_verify(proc, proc.pid)
except Exception:
    clean_ok = False
t_o.join(timeout=1.0)
t_e.join(timeout=1.0)
sys.stdout.buffer.write(b"".join(out_chunks))
sys.stdout.buffer.flush()
sys.stderr.buffer.write(b"".join(err_chunks))
sys.stderr.buffer.flush()
if not clean_ok:
    sys.exit(125)
if timed_out:
    sys.exit(124)
if out_len[0] > max_bytes or err_len[0] > max_bytes:
    sys.exit(126)
if rc == 0:
    sys.exit(0)
if rc in (124, 125, 126) or rc < 0 or rc > 255:
    sys.exit(1)
sys.exit(rc)
""".strip()


def _cleanup_timed_out_grader(
    ip: str,
    grader_key: Path,
    grader_token: str,
    *,
    timeout: float = 15.0,
) -> None:
    """Terminate and verify zero surviving processes for a timed-out or disconnected grader run."""
    sup_quoted = shlex.quote(_GRADER_SUPERVISOR_PY)
    script_path = f"/private/var/run/.livestage-grader-{grader_token}.sh"
    cleanup_cmd = (
        "set -eu; "
        f"rm -f {script_path}; "
        f"{_RESOLVE_GUEST_PYTHON_SH}; "
        f'"$SYS_PY" -I -c {sup_quoted} 0 {MAX_GRADER_OUTPUT_BYTES} {grader_token}'
    )
    try:
        res = subprocess.run(
            ["/usr/bin/ssh", "-T", *_ssh_base_opts(grader_key), f"root@{ip}", cleanup_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GraderCleanupError(
            f"Unable to verify cleanup of timed-out guest evaluator ({grader_token}): {exc}"
        ) from exc
    if res.returncode != 0:
        raise GraderCleanupError(
            f"Guest evaluator process-group cleanup failed verification ({res.returncode})"
        )


def run_grader_bash(ip: str, grader_key: Path, script: str, timeout: float = 30) -> dict:
    """Execute a grader script via root SSH with a guest-side deadline and verified group cleanup."""
    grader_token = uuid.uuid4().hex
    timeout_val = max(0.1, float(timeout))
    sup_quoted = shlex.quote(_GRADER_SUPERVISOR_PY)
    script_path = f"/private/var/run/.livestage-grader-{grader_token}.sh"
    remote_cmd = (
        "set -eu; umask 022; "
        f"mkdir -p {GRADER_WORK_DIR}; "
        f"/usr/sbin/chown root:wheel {GRADER_WORK_DIR}; "
        f"/bin/chmod 0555 {GRADER_WORK_DIR}; "
        f"GRADER_SCRIPT={script_path}; "
        'trap "rm -f $GRADER_SCRIPT" EXIT; '
        '/bin/cat > "$GRADER_SCRIPT"; '
        '/usr/sbin/chown root:wheel "$GRADER_SCRIPT"; '
        '/bin/chmod 0444 "$GRADER_SCRIPT"; '
        f"{_RESOLVE_GUEST_PYTHON_SH}; "
        "ADMIN_UID=$(/usr/bin/id -u admin); "
        f"cd {GRADER_WORK_DIR}; "
        f'"$SYS_PY" -I -c {sup_quoted} {timeout_val!r} {MAX_GRADER_OUTPUT_BYTES} {grader_token} '
        '/bin/launchctl asuser "$ADMIN_UID" /usr/bin/sudo -n -u admin /usr/bin/env -i '
        "HOME=/Users/admin USER=admin LOGNAME=admin LANG=en_US.UTF-8 "
        f"PATH={GRADER_BIN_DIR}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin "
        "PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 "
        f"LIVESTAGE_GRADER_TOKEN={grader_token} "
        '/bin/bash --noprofile --norc "$GRADER_SCRIPT"'
    )
    proc = subprocess.Popen(
        ["/usr/bin/ssh", "-T", *_ssh_base_opts(grader_key), f"root@{ip}", remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out_b, err_b, out_over, err_over = _communicate_bounded(
            proc,
            input_bytes=script.encode("utf-8"),
            max_stdout=MAX_GRADER_OUTPUT_BYTES,
            max_stderr=MAX_GRADER_OUTPUT_BYTES,
            timeout=timeout_val + 15.0,
        )
    except subprocess.TimeoutExpired:
        _cleanup_timed_out_grader(ip, grader_key, grader_token)
        return {
            "status": "timeout",
            "output": "",
            "error": "timeout",
            "returncode": -1,
            "cleanup_verified": True,
        }
    out_s = out_b.decode("utf-8", errors="replace")
    err_s = err_b.decode("utf-8", errors="replace")
    if proc.returncode == 125:
        raise GraderCleanupError("Unable to verify guest evaluator process-group cleanup")
    if proc.returncode == 124:
        return {
            "status": "timeout",
            "output": out_s,
            "error": err_s or "timeout",
            "returncode": -1,
            "cleanup_verified": True,
        }
    if proc.returncode == 255:
        _cleanup_timed_out_grader(ip, grader_key, grader_token)
        return {
            "status": "error",
            "output": out_s,
            "error": err_s or "ssh_disconnected",
            "returncode": -1,
            "cleanup_verified": True,
        }
    if proc.returncode == 126 or out_over or err_over:
        return {
            "status": "error",
            "output": out_s,
            "error": "grader output exceeded size limit",
            "returncode": proc.returncode if proc.returncode else 126,
            "cleanup_verified": True,
        }
    return {
        "status": "success" if proc.returncode == 0 else "error",
        "output": out_s,
        "error": err_s,
        "returncode": proc.returncode,
        "cleanup_verified": True,
    }


def _parse_evaluator_bool(output: str) -> bool | None:
    """Parse a strict boolean (`true`/`false`) from the final non-empty stdout line."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    verdict = lines[-1].lower()
    if verdict == "true":
        return True
    if verdict == "false":
        return False
    return None


def eval_bash_spec(
    ip: str,
    grader_key: Path,
    spec: list,
    *,
    timeout: float = 30,
) -> tuple[int | None, str | None]:
    """Evaluate a MacArena [[bash_cmd, weight], ...] grader spec via the root grading channel."""
    checks = [item for item in spec if isinstance(item, list) and len(item) >= 2 and item[1] == 100]
    if not checks:
        return None, "no_100pt_check"
    first_exec_error: str | None = None
    for command, _ in checks:
        try:
            resp = run_grader_bash(ip, grader_key, str(command), timeout=timeout)
        except GraderCleanupError:
            raise
        except (OSError, ValueError) as exc:
            if first_exec_error is None:
                first_exec_error = str(exc)
            continue
        if not resp.get("cleanup_verified", True):
            raise GraderCleanupError("Guest evaluator cleanup was not verified")
        status = resp.get("status")
        output = str(resp.get("output") or "")
        error = str(resp.get("error") or "")
        if "SyntaxError" in error or "SyntaxError" in output:
            if first_exec_error is None:
                first_exec_error = f"SyntaxError: {(error or output)[:240]}"
            continue
        if status != "success":
            if first_exec_error is None:
                rc = resp.get("returncode")
                first_exec_error = (
                    f"Evaluator error ({status}, rc={rc}): {(error or output)[:240]}"
                )
            continue
        parsed = _parse_evaluator_bool(output)
        if parsed is None:
            if first_exec_error is None:
                first_exec_error = (
                    f"Evaluator produced non-boolean output: {(output or error).strip()[:240]}"
                )
            continue
        if parsed:
            return 1, None
    if first_exec_error is not None:
        return None, first_exec_error
    return 0, None


def probe_guest_cdp(ip: str, instruction: str) -> str:
    if _FORBIDS_CDP.search(instruction):
        return ""
    try:
        with _NO_PROXY.open(f"http://{ip}:9222/json/version", timeout=2.5) as resp:
            if resp.status == 200:
                raw = _read_bounded_http_response(
                    resp, max_bytes=MAX_GRADER_OUTPUT_BYTES, label="Guest CDP probe"
                )
                data = json.loads(raw.decode("utf-8", errors="replace"))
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
    walk_errors: list[OSError] = []

    try:
        root_st = root.lstat()
    except OSError as exc:
        return f"Staging directory stat failed: {exc}"
    if not stat.S_ISDIR(root_st.st_mode):
        return "Staging root is not a directory"
    if (root_st.st_mode & 0o500) != 0o500 or not os.access(root, os.R_OK | os.X_OK):
        return f"Staging root lacks read/traverse permissions ({oct(root_st.st_mode & 0o777)})"

    def _on_walk_error(exc: OSError) -> None:
        walk_errors.append(exc)

    for dirpath, dirnames, filenames in os.walk(
        root, topdown=True, onerror=_on_walk_error, followlinks=False
    ):
        if walk_errors:
            return f"Staging directory traversal failed: {walk_errors[0]}"
        total_files += len(dirnames) + len(filenames)
        if total_files > max_files:
            return f"Staging file count exceeded {max_files}"
        base = Path(dirpath)
        for dname in dirnames:
            dp = base / dname
            try:
                dst = dp.lstat()
            except FileNotFoundError as exc:
                if not os.access(base, os.R_OK | os.X_OK):
                    return f"Staging directory stat failed: {exc}"
                continue
            except OSError as exc:
                return f"Staging directory stat failed: {exc}"
            if stat.S_ISDIR(dst.st_mode) and (
                (dst.st_mode & 0o500) != 0o500 or not os.access(dp, os.R_OK | os.X_OK)
            ):
                return (
                    f"Staging directory {dp.name!r} lacks read/traverse permissions "
                    f"({oct(dst.st_mode & 0o777)})"
                )
            d_blocks = getattr(dst, "st_blocks", 0) * 512
            total_bytes += max(dst.st_size, d_blocks)
            if total_bytes > max_bytes:
                return f"Staging storage exceeded {max_bytes} bytes ({total_bytes})"
        for fname in filenames:
            fp = base / fname
            try:
                fst = fp.lstat()
            except FileNotFoundError as exc:
                if not os.access(base, os.R_OK | os.X_OK):
                    return f"Staging file stat failed: {exc}"
                continue
            except OSError as exc:
                return f"Staging file stat failed: {exc}"
            f_blocks = getattr(fst, "st_blocks", 0) * 512
            total_bytes += max(fst.st_size, f_blocks)
            if total_bytes > max_bytes:
                return f"Staging storage exceeded {max_bytes} bytes ({total_bytes})"
    if walk_errors:
        return f"Staging directory traversal failed: {walk_errors[0]}"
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


MAX_PROVIDER_REQUESTS = 512


def validate_provider_inference_payload(
    payload: dict,
    *,
    expected_model: str,
    expected_reasoning_effort: str,
    endpoint_kind: str | None = None,
) -> tuple[bool, str, str | None, str | None]:
    """Validate that an inference JSON payload explicitly matches the profile model and effort."""
    req_model = payload.get("model")
    obs_model = req_model if isinstance(req_model, str) else None
    if expected_model == macarena.LEX_PLANNER and expected_reasoning_effort == macarena.LEX_EFFORT:
        inputs = payload.get("input")
        valid = isinstance(inputs, list) and bool(inputs)
        if endpoint_kind == "/decisions":
            valid = (
                valid
                and obs_model in ("gpt-6-luna", macarena.LEX_DECIDER)
                and set(payload) == {"model", "input", "questions"}
                and isinstance(payload["questions"], list)
                and bool(payload["questions"])
            )
        elif endpoint_kind == "/responses":
            valid = (
                valid
                and obs_model == macarena.LEX_PLANNER
                and set(payload) == {"model", "input", "max_output_tokens", "stream", "store"}
                and payload["max_output_tokens"] == 4096
                and payload["stream"] is True
                and payload["store"] is False
            )
        else:
            valid = False
        if not valid:
            return (False, "Unexpected Lex-Freefall request", obs_model, None)
        return (True, "", macarena.lex_route("/v1" + endpoint_kind), macarena.LEX_EFFORT)
    if not isinstance(req_model, str) or req_model != expected_model:
        return (
            False,
            f"Inference model {req_model!r} differs from profile model {expected_model!r}",
            obs_model,
            None,
        )

    efforts: list[str] = []
    if "reasoning_effort" in payload:
        top_eff = payload.get("reasoning_effort")
        if not isinstance(top_eff, str) or not top_eff.strip():
            return (False, "Invalid reasoning_effort field", obs_model, None)
        efforts.append(top_eff)

    if "reasoning" in payload and payload["reasoning"] is not None:
        r_obj = payload["reasoning"]
        if not isinstance(r_obj, dict):
            return (False, "Invalid reasoning field", obs_model, None)
        if "effort" in r_obj:
            nest_eff = r_obj.get("effort")
            if not isinstance(nest_eff, str) or not nest_eff.strip():
                return (False, "Invalid reasoning.effort field", obs_model, None)
            efforts.append(nest_eff)

    if not efforts:
        return (
            False,
            f"Missing reasoning_effort (expected {expected_reasoning_effort!r})",
            obs_model,
            None,
        )
    for eff in efforts:
        if eff != expected_reasoning_effort:
            return (
                False,
                f"Inference reasoning_effort {eff!r} differs from profile {expected_reasoning_effort!r}",
                obs_model,
                eff,
            )

    is_disabled_profile = expected_reasoning_effort.lower() in ("none", "disabled", "off")
    if "enable_thinking" in payload:
        en_th = payload["enable_thinking"]
        if (
            not isinstance(en_th, bool)
            or (not is_disabled_profile and not en_th)
            or (is_disabled_profile and en_th)
        ):
            return (
                False,
                "enable_thinking conflicts with profile reasoning_effort",
                obs_model,
                efforts[0],
            )
    if "thinking" in payload and payload["thinking"] is not None:
        th = payload["thinking"]
        if not isinstance(th, dict):
            return (False, "Invalid thinking field", obs_model, efforts[0])
        if "effort" in th and th.get("effort") != expected_reasoning_effort:
            return (
                False,
                "thinking.effort conflicts with profile reasoning_effort",
                obs_model,
                str(th.get("effort")),
            )
        th_type = th.get("type")
        if (th_type == "disabled" and not is_disabled_profile) or (
            th_type == "enabled" and is_disabled_profile
        ):
            return (
                False,
                "thinking.type conflicts with profile reasoning_effort",
                obs_model,
                efforts[0],
            )

    if "stream" in payload and payload["stream"] is not None and not isinstance(
        payload["stream"], bool
    ):
        return (False, "Invalid stream field", obs_model, efforts[0])

    if endpoint_kind in ("/chat/completions", "/messages") and not isinstance(
        payload.get("messages"), list
    ):
        return (
            False,
            f"Endpoint {endpoint_kind} requires a messages list",
            obs_model,
            efforts[0],
        )
    if endpoint_kind == "/responses" and payload.get("input") is None:
        return (
            False,
            "Endpoint /responses requires an input payload",
            obs_model,
            efforts[0],
        )

    return (True, "", obs_model, expected_reasoning_effort)


def _decompress_one_stream(raw_bytes: bytes, wbits: int, max_bytes: int) -> bytes | None:
    decomp = zlib.decompressobj(wbits)
    out = decomp.decompress(raw_bytes, max_bytes + 1)
    if decomp.unconsumed_tail or len(out) > max_bytes:
        return None
    rem = max_bytes + 1 - len(out)
    if rem <= 0:
        return None
    out += decomp.flush(rem)
    if len(out) > max_bytes or not decomp.eof:
        return None
    return out


def _decompress_bounded_response(
    raw_bytes: bytes, content_encoding: str, max_bytes: int = MAX_PROXY_RESPONSE_BYTES
) -> tuple[bytes | None, str]:
    enc = content_encoding.strip().lower()
    if enc in ("", "identity"):
        if len(raw_bytes) > max_bytes:
            return None, "Provider response exceeded size limit"
        return raw_bytes, ""
    if enc in ("gzip", "x-gzip"):
        candidates = (16 + zlib.MAX_WBITS,)
    elif enc == "deflate":
        candidates = (zlib.MAX_WBITS, -zlib.MAX_WBITS)
    else:
        return None, f"Unsupported upstream Content-Encoding {content_encoding!r}"
    saw_corrupt = False
    for wbits in candidates:
        try:
            out = _decompress_one_stream(raw_bytes, wbits, max_bytes)
        except (zlib.error, ValueError):
            saw_corrupt = True
            continue
        if out is None:
            return None, "Decompressed provider response exceeded limit or was truncated"
        return out, ""
    if saw_corrupt:
        return None, "Corrupt compressed provider response"
    return None, "Decompressed provider response exceeded limit or was truncated"


def lex_usage(raw: bytes, endpoint: str, request: dict) -> dict:
    """Require complete model output and account for usage reported to the gateway."""
    if endpoint == "/decisions":
        reply = json.loads(raw)
        names = [q["name"] for q in request["questions"]]
        actual = [a["name"] for a in reply["answers"]]
        if len(names) != len(set(names)) or sorted(actual) != sorted(names):
            raise ValueError("Mismatched Luna answers")
    else:
        reply = {}
        for line in raw.splitlines():
            if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                continue
            event = json.loads(line[5:])
            if event.get("type") == "response.completed":
                reply = event["response"]
        if reply.get("model") not in ("gpt-6.1-terra", macarena.LEX_PLANNER):
            raise ValueError("Missing or incorrect Terra completion")
    usage = reply["usage"]
    values = dict(
        input_tokens=usage.get("input_tokens", usage.get("prompt_tokens")),
        cache_read_tokens=usage.get(
            "input_tokens_details", usage.get("prompt_tokens_details", {})
        ).get("cached_tokens", 0),
        output_tokens=usage.get("output_tokens", usage.get("completion_tokens", 0)),
    )
    if (
        any(type(v) is not int or v < 0 for v in values.values())
        or values["cache_read_tokens"] > values["input_tokens"]
    ):
        raise ValueError("Invalid provider usage")
    return values


def validate_provider_inference_response(
    raw_bytes: bytes,
    *,
    content_type: str,
    endpoint_kind: str,
) -> tuple[bool, str]:
    """Validate that an HTTP 200 provider response body is a complete inference output."""
    if not raw_bytes:
        return False, "Empty provider response body"
    media_type = content_type.split(";", 1)[0].strip().lower()
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, "Provider response body is not valid UTF-8"

    if media_type == "application/json":
        try:
            doc = json.loads(text)
        except ValueError:
            return False, "Provider JSON response is malformed"
        if not isinstance(doc, dict):
            return False, "Provider JSON response must be an object"
        if doc.get("error") or doc.get("type") == "error":
            return False, "Provider response reported an error payload"
        if doc.get("status") in ("failed", "cancelled"):
            return False, f"Provider response status is {doc.get('status')!r}"
        if "model" in doc and doc["model"] is not None and (
            not isinstance(doc["model"], str) or not doc["model"].strip()
        ):
            return False, "Provider response contains invalid model field"
        if endpoint_kind == "/decisions":
            answers = doc.get("answers")
            if (
                doc.get("model") not in ("gpt-6-luna", macarena.LEX_DECIDER)
                or not isinstance(answers, list)
                or not answers
                or not all(isinstance(a, dict) and a.get("name") for a in answers)
            ):
                return False, "Invalid Decisions response"
            return True, ""
        if endpoint_kind == "/chat/completions":
            choices = doc.get("choices")
            if (
                not isinstance(choices, list)
                or not choices
                or not all(
                    isinstance(c, dict) and isinstance(c.get("message"), dict)
                    for c in choices
                )
            ):
                return False, "Chat completion response missing valid choices[].message"
            return True, ""
        if endpoint_kind == "/responses":
            output = doc.get("output")
            if (
                not isinstance(output, list)
                or not output
                or not all(isinstance(item, dict) for item in output)
            ):
                return False, "Responses endpoint output missing non-empty output[] items"
            return True, ""
        if endpoint_kind == "/messages":
            content = doc.get("content")
            if (
                doc.get("type") != "message"
                or not isinstance(content, list)
                or not content
                or not all(isinstance(block, dict) for block in content)
            ):
                return False, "Messages endpoint output missing valid content[] blocks"
            return True, ""
        return False, f"Unsupported inference endpoint {endpoint_kind!r}"

    if media_type == "text/event-stream":
        saw_valid_chunk = False
        saw_terminal = False
        event_data_lines: list[str] = []

        def _process_event(data_str: str) -> tuple[bool, str]:
            nonlocal saw_valid_chunk, saw_terminal
            stripped = data_str.strip()
            if not stripped:
                return True, ""
            if stripped == "[DONE]":
                saw_terminal = True
                return True, ""
            try:
                ev = json.loads(stripped)
            except ValueError:
                return False, "Malformed JSON in provider SSE stream"
            if not isinstance(ev, dict):
                return False, "Non-object event in provider SSE stream"
            ev_type = ev.get("type")
            if ev.get("error") or ev_type in ("error", "response.failed", "response.cancelled"):
                return False, "Provider SSE stream reported an error event"
            resp_obj = ev.get("response")
            if isinstance(resp_obj, dict) and (
                resp_obj.get("error") or resp_obj.get("status") in ("failed", "cancelled")
            ):
                return False, "Provider SSE response failed"
            if endpoint_kind == "/chat/completions":
                choices = ev.get("choices")
                if isinstance(choices, list) and any(
                    isinstance(c, dict)
                    and (isinstance(c.get("delta"), dict) or isinstance(c.get("message"), dict))
                    for c in choices
                ):
                    saw_valid_chunk = True
                if isinstance(choices, list) and any(
                    isinstance(c, dict) and bool(c.get("finish_reason")) for c in choices
                ):
                    saw_terminal = True
            elif endpoint_kind == "/responses":
                if (
                    ev_type in ("response.completed", "response.incomplete")
                    and isinstance(resp_obj, dict)
                    and isinstance(resp_obj.get("output"), list)
                    and len(resp_obj["output"]) > 0
                ):
                    saw_valid_chunk = True
                    saw_terminal = True
                elif isinstance(ev_type, str) and ev_type.startswith("response."):
                    saw_valid_chunk = True
            elif endpoint_kind == "/messages":
                if ev_type == "message_start" and isinstance(ev.get("message"), dict):
                    saw_valid_chunk = True
                elif ev_type == "message_stop":
                    saw_terminal = True
            return True, ""

        for raw_line in text.splitlines():
            if raw_line == "":
                if event_data_lines:
                    ok, reason = _process_event("\n".join(event_data_lines))
                    if not ok:
                        return False, reason
                    event_data_lines.clear()
                continue
            if raw_line.startswith(":"):
                continue
            if raw_line.startswith("data:"):
                val = raw_line[5:]
                if val.startswith(" "):
                    val = val[1:]
                event_data_lines.append(val)
        if event_data_lines:
            ok, reason = _process_event("\n".join(event_data_lines))
            if not ok:
                return False, reason
        if not (saw_valid_chunk and saw_terminal):
            return False, "Incomplete or empty provider SSE stream"
        return True, ""

    return False, f"Unexpected provider Content-Type {content_type!r}"


def _verify_gateway_auth(headers, expected_token: str) -> bool:
    """Verify per-trial proxy authentication via Bearer token or X-API-Key in constant time."""
    if not expected_token:
        return False
    auth_vals = headers.get_all("Authorization") or []
    xkey_vals = headers.get_all("X-API-Key") or []
    if len(auth_vals) > 1 or len(xkey_vals) > 1:
        return False
    if not auth_vals and not xkey_vals:
        return False
    if auth_vals:
        raw_auth = auth_vals[0].strip()
        parts = raw_auth.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
            return False
        if not hmac.compare_digest(parts[1], expected_token):
            return False
    if xkey_vals:
        raw_xkey = xkey_vals[0].strip()
        if not raw_xkey or not hmac.compare_digest(raw_xkey, expected_token):
            return False
    return True


LEX_API = "https://token-va.local.lexmount.net/v1"


class _TrialGateway:
    """Loopback-only TCP/HTTP forwarder binding a trial solely to its guest VM and provider."""

    def __init__(
        self,
        guest_ip: str,
        *,
        allow_cdp: bool,
        provider_url: str,
        api_key: str,
        profile: dict | None = None,
        timeout_s: int = 1800,
    ):
        self._lex_api = bool(profile and profile.get("model") == macarena.LEX_PLANNER)
        if self._lex_api and (
            profile.get("reasoning_effort") != macarena.LEX_EFFORT
            or provider_url != LEX_API
            or not api_key
        ):
            raise ValueError("Lex-Freefall requires the pinned Token VA service")
        self._guest_ip = guest_ip
        self._timeout_s = max(60, int(timeout_s))
        self._closed = False
        self._guest_contacted = False
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._conn_sem = threading.BoundedSemaphore(MAX_GATEWAY_CONCURRENT_CONNS)
        self._proxy_sem = threading.BoundedSemaphore(MAX_PROXY_CONCURRENT_REQS)
        self._sockets: set[socket.socket] = set()
        self._servers: list[http.server.ThreadingHTTPServer] = []
        self._proxy_configured = bool(provider_url)
        self._provider_base_path = ""
        self.proxy_auth_token = f"lsgw-{secrets.token_urlsafe(32)}" if provider_url else ""
        self._expected_model = ""
        self._expected_effort = ""
        self._accepted_count = 0
        self._rejected_count = 0
        self._upstream_error_count = 0
        self._overflow_rejected_count = 0
        self._unauthenticated_count = 0
        self._in_flight_requests = 0
        self._provider_requests: list[dict] = []
        self.ssh_port = 0
        self.http_port = 0
        self.cdp_port: int | None = None
        self.api_port: int | None = None
        self.api_base_url: str | None = None
        try:
            if provider_url:
                checked_prof = macarena.check_profile(profile)
                self._expected_model = checked_prof["model"]
                self._expected_effort = checked_prof["reasoning_effort"]
            self.ssh_port = self._start_tcp_tunnel(guest_ip, 22, is_guest=True)
            self.http_port = self._start_tcp_tunnel(guest_ip, 5000, is_guest=True)
            self.cdp_port = (
                self._start_tcp_tunnel(guest_ip, 9222, is_guest=True) if allow_cdp else None
            )
            if provider_url:
                self.api_port, self.api_base_url = self._start_provider_proxy(provider_url, api_key)
        except BaseException:
            self.close()
            raise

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

    def _build_provider_entry(
        self,
        *,
        seq: int,
        method: str,
        path: str,
        accepted: bool,
        violation: bool = False,
        model: str | None,
        reasoning_effort: str | None,
        body: bytes,
        status_code: int,
        response_sha256: str | None = None,
        error: str = "",
    ) -> dict:
        digest = hashlib.sha256(body).hexdigest()
        bounded_model = model[:128] if isinstance(model, str) else None
        bounded_effort = reasoning_effort[:64] if isinstance(reasoning_effort, str) else None
        entry: dict = {
            "seq": seq,
            "method": method[:16],
            "path": path[:256],
            "accepted": bool(accepted),
            "violation": bool(violation) and not bool(accepted),
            "model": bounded_model,
            "reasoning_effort": bounded_effort,
            "body_sha256": digest,
            "status_code": int(status_code),
            "response_valid": bool(accepted),
        }
        if accepted and response_sha256 is not None:
            entry["response_sha256"] = response_sha256
        if not accepted and error:
            entry["error"] = error[:240]
        return entry

    def _record_provider_request(
        self,
        *,
        method: str,
        path: str,
        accepted: bool,
        violation: bool = True,
        model: str | None,
        reasoning_effort: str | None,
        body: bytes,
        status_code: int,
        response_sha256: str | None = None,
        error: str = "",
    ) -> dict | None:
        with self._lock:
            if len(self._provider_requests) + self._in_flight_requests >= MAX_PROVIDER_REQUESTS:
                self._rejected_count += 1
                self._overflow_rejected_count += 1
                return None
            eff_violation = bool(violation) and not bool(accepted)
            if accepted:
                self._accepted_count += 1
            elif eff_violation:
                self._rejected_count += 1
            else:
                self._upstream_error_count += 1
            entry = self._build_provider_entry(
                seq=len(self._provider_requests) + 1,
                method=method,
                path=path,
                accepted=accepted,
                violation=eff_violation,
                model=model,
                reasoning_effort=reasoning_effort,
                body=body,
                status_code=status_code,
                response_sha256=response_sha256,
                error=error,
            )
            self._provider_requests.append(entry)
            return entry

    def _reserve_provider_slot(self) -> bool:
        with self._lock:
            if (
                self._closed
                or len(self._provider_requests) + self._in_flight_requests >= MAX_PROVIDER_REQUESTS
            ):
                self._rejected_count += 1
                self._overflow_rejected_count += 1
                return False
            self._in_flight_requests += 1
            return True

    def _complete_in_flight_request(
        self,
        *,
        method: str,
        path: str,
        accepted: bool,
        model: str | None,
        reasoning_effort: str | None,
        body: bytes,
        status_code: int,
        response_sha256: str | None = None,
        error: str = "",
        usage: dict | None = None,
    ) -> dict:
        with self._cond:
            self._in_flight_requests = max(0, self._in_flight_requests - 1)
            if accepted:
                self._accepted_count += 1
            else:
                self._upstream_error_count += 1
            entry = self._build_provider_entry(
                seq=len(self._provider_requests) + 1,
                method=method,
                path=path,
                accepted=accepted,
                violation=False,
                model=model,
                reasoning_effort=reasoning_effort,
                body=body,
                status_code=status_code,
                response_sha256=response_sha256,
                error=error,
            )
            if usage is not None:
                entry["usage"] = usage
            self._provider_requests.append(entry)
            if self._in_flight_requests == 0:
                self._cond.notify_all()
            return entry

    def export_provider_evidence(
        self,
        *,
        product: str,
        task_id: str,
        trial_token: str,
        expected_model: str,
        expected_reasoning_effort: str,
    ) -> dict:
        with self._cond:
            self._cond.wait_for(lambda: self._in_flight_requests == 0, timeout=2.0)
            reqs = [dict(r) for r in self._provider_requests]
            acc = self._accepted_count
            rej = self._rejected_count
            up_err = self._upstream_error_count
            overflow = self._overflow_rejected_count
            unauth = self._unauthenticated_count
            bpath = self._provider_base_path
        doc = dict(
            product=product,
            task_id=task_id,
            trial_token=trial_token,
            proxy_configured=self._proxy_configured,
            expected_model=expected_model,
            expected_reasoning_effort=expected_reasoning_effort,
            accepted_count=acc,
            rejected_count=rej,
            upstream_error_count=up_err,
            truncated_rejected_count=overflow,
            unauthenticated_count=unauth,
            requests=reqs,
        )
        if self._proxy_configured:
            doc["base_path"] = bpath
        return doc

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
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"Invalid model provider URL: {provider_url!r}")
        host = parsed.hostname.strip().lower().rstrip(".")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        blocked_nets = tuple(
            ipaddress.IPv4Network(c.strip(), strict=False)
            for c in (*DEFAULT_PRIVATE_IPV4_CIDRS, *discover_host_blocked_cidrs())
        )
        if not self._lex_api:
            _ = _resolve_provider_ip(host, blocked_nets)
        base_path = parsed.path.rstrip("/") or ""
        self._provider_base_path = base_path
        use_tls = parsed.scheme == "https"
        tls_context = ssl.create_default_context() if use_tls else None
        gateway = self

        class _ValidatedHTTPConnection(http.client.HTTPConnection):
            def connect(self) -> None:
                verified_ip = _resolve_provider_ip(host, blocked_nets)
                raw_sock = socket.create_connection((verified_ip, self.port), self.timeout)
                self.sock = gateway._track(raw_sock)

        class _ValidatedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self) -> None:
                verified_ip = _resolve_provider_ip(host, blocked_nets)
                raw_sock = socket.create_connection((verified_ip, self.port), self.timeout)
                try:
                    assert tls_context is not None
                    wrapped = tls_context.wrap_socket(raw_sock, server_hostname=host)
                except BaseException:
                    raw_sock.close()
                    raise
                self.sock = gateway._track(wrapped)

        class ProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = PROXY_CLIENT_TIMEOUT_S

            def log_message(self, fmt, *args):
                return

            def _reject_early(self, status_code: int, message: str) -> tuple[bytes | None, bool]:
                gateway._record_provider_request(
                    method=self.command,
                    path=self.path,
                    accepted=False,
                    model=None,
                    reasoning_effort=None,
                    body=b"",
                    status_code=status_code,
                    error=message,
                )
                with contextlib.suppress(OSError):
                    self.send_error(status_code, message)
                return None, False

            def _read_bounded_body(self) -> tuple[bytes | None, bool]:
                if self.headers.get("Transfer-Encoding") is not None:
                    return self._reject_early(411, "Chunked request bodies are not supported")
                raw_lengths = self.headers.get_all("Content-Length") or []
                if len(raw_lengths) > 1:
                    return self._reject_early(400, "Duplicate Content-Length header")
                if not raw_lengths:
                    return None, True
                raw_val = raw_lengths[0].strip()
                if not re.fullmatch(r"[0-9]+", raw_val):
                    return self._reject_early(400, "Invalid Content-Length header")
                length = int(raw_val)
                if length > MAX_PROXY_REQUEST_BYTES:
                    return self._reject_early(
                        413, f"Request body exceeds {MAX_PROXY_REQUEST_BYTES} bytes"
                    )
                if length == 0:
                    return b"", True
                chunks: list[bytes] = []
                remaining = length
                read_deadline = time.monotonic() + PROXY_CLIENT_TIMEOUT_S
                while remaining > 0:
                    rem_time = read_deadline - time.monotonic()
                    if rem_time <= 0:
                        return self._reject_early(408, "Client request body read timed out")
                    self.connection.settimeout(min(PROXY_CLIENT_TIMEOUT_S, rem_time))
                    try:
                        piece = self.rfile.read(min(65536, remaining))
                    except (TimeoutError, OSError):
                        return self._reject_early(408, "Client request body read timed out")
                    if not piece:
                        return self._reject_early(400, "Incomplete request body")
                    chunks.append(piece)
                    remaining -= len(piece)
                return b"".join(chunks), True

            def _forward(self) -> None:
                self.close_connection = True
                if not _verify_gateway_auth(self.headers, gateway.proxy_auth_token):
                    with gateway._lock:
                        gateway._unauthenticated_count += 1
                    with contextlib.suppress(OSError):
                        self.send_error(401, "Missing or invalid gateway authentication token")
                    return
                req_path = self.path
                body, ok = self._read_bounded_body()
                if not ok:
                    return
                raw_body = body or b""
                if self.command != "POST":
                    gateway._record_provider_request(
                        method=self.command,
                        path=req_path,
                        accepted=False,
                        model=None,
                        reasoning_effort=None,
                        body=raw_body,
                        status_code=405,
                        error="Only POST inference requests are permitted",
                    )
                    self.send_error(405, "Only POST inference requests are permitted")
                    return
                if gateway._lex_api:
                    endpoint_kind = req_path[3:] if macarena.lex_route(req_path) else None
                else:
                    endpoint_kind = macarena.classify_inference_endpoint(
                        req_path, base_path=base_path
                    )
                if endpoint_kind is None:
                    gateway._record_provider_request(
                        method=self.command,
                        path=req_path,
                        accepted=False,
                        model=None,
                        reasoning_effort=None,
                        body=raw_body,
                        status_code=403,
                        error="Disallowed provider inference endpoint",
                    )
                    self.send_error(403, "Disallowed provider inference endpoint")
                    return
                try:
                    decoded_req = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    decoded_req = None
                if not isinstance(decoded_req, dict):
                    gateway._record_provider_request(
                        method=self.command,
                        path=req_path,
                        accepted=False,
                        model=None,
                        reasoning_effort=None,
                        body=raw_body,
                        status_code=400,
                        error="Inference request body must be a JSON object",
                    )
                    self.send_error(400, "Inference request body must be a JSON object")
                    return
                valid_prof, reason, obs_model, obs_effort = validate_provider_inference_payload(
                    decoded_req,
                    expected_model=gateway._expected_model,
                    expected_reasoning_effort=gateway._expected_effort,
                    endpoint_kind=endpoint_kind,
                )
                if not valid_prof:
                    gateway._record_provider_request(
                        method=self.command,
                        path=req_path,
                        accepted=False,
                        model=obs_model,
                        reasoning_effort=obs_effort,
                        body=raw_body,
                        status_code=422,
                        error=reason,
                    )
                    self.send_error(422, "Inference request violates execution profile")
                    return
                if not gateway._reserve_provider_slot():
                    self.send_error(429, "Too many provider requests")
                    return
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower()
                    not in (
                        "host",
                        "authorization",
                        "x-api-key",
                        "connection",
                        "transfer-encoding",
                        "accept-encoding",
                    )
                }
                fwd_headers["Host"] = host if parsed.port is None else f"{host}:{port}"
                fwd_headers["Accept-Encoding"] = "identity"
                fwd_headers["Connection"] = "close"
                if api_key:
                    fwd_headers["Authorization"] = f"Bearer {api_key}"
                conn_cls = (
                    _ValidatedHTTPSConnection if use_tls else _ValidatedHTTPConnection
                )
                if gateway._lex_api:
                    # The controller owns this fixed TLS destination and both paths.
                    # Forward no adapter-selected headers or URL components.
                    body = json.dumps({**decoded_req, "model": obs_model}).encode()
                    fwd_headers = {
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    }
                    conn_cls = http.client.HTTPSConnection
                conn = conn_cls(host, port, timeout=gateway._timeout_s)
                req_accepted = False
                obs_status = 502
                err_reason = "Upstream provider connection failed"
                usage = None
                resp_sha256: str | None = None
                headers_sent = False
                slot_completed = False

                def _finish_slot() -> None:
                    nonlocal slot_completed
                    if slot_completed:
                        return
                    slot_completed = True
                    gateway._complete_in_flight_request(
                        method=self.command,
                        path=req_path,
                        accepted=req_accepted,
                        model=obs_model,
                        reasoning_effort=obs_effort,
                        body=raw_body,
                        status_code=obs_status,
                        response_sha256=resp_sha256,
                        error=err_reason,
                        usage=usage,
                    )

                try:
                    conn.request(self.command, req_path, body=body, headers=fwd_headers)
                    if conn.sock is not None:
                        gateway._track(conn.sock)
                    resp = conn.getresponse()
                    obs_status = int(resp.status)
                    resp_ctype = resp.getheader("Content-Type") or ""
                    resp_cenc = resp.getheader("Content-Encoding") or ""
                    resp_raw_cl = resp.getheader("Content-Length")

                    resp_buf = bytearray()
                    oversized_resp = False
                    incomplete_read = False
                    expected_resp_len: int | None = None
                    if resp_raw_cl is not None:
                        cl_clean = resp_raw_cl.strip()
                        if not re.fullmatch(r"[0-9]+", cl_clean):
                            incomplete_read = True
                        else:
                            expected_resp_len = int(cl_clean)
                            if expected_resp_len > MAX_PROXY_RESPONSE_BYTES:
                                oversized_resp = True

                    if not oversized_resp and not incomplete_read:
                        try:
                            while True:
                                chunk = resp.read(8192)
                                if not chunk:
                                    break
                                if len(resp_buf) + len(chunk) > MAX_PROXY_RESPONSE_BYTES:
                                    oversized_resp = True
                                    break
                                resp_buf.extend(chunk)
                        except (http.client.HTTPException, OSError, TimeoutError):
                            incomplete_read = True

                    if (
                        expected_resp_len is not None
                        and not oversized_resp
                        and len(resp_buf) != expected_resp_len
                    ):
                        incomplete_read = True

                    if oversized_resp:
                        err_reason = (
                            f"Upstream provider response exceeded {MAX_PROXY_RESPONSE_BYTES} bytes"
                        )
                        _finish_slot()
                        with contextlib.suppress(OSError):
                            self.send_error(502, "Upstream provider response exceeded size limit")
                        headers_sent = True
                    elif incomplete_read or getattr(resp, "length", None) not in (None, 0):
                        err_reason = "Incomplete upstream provider response"
                        _finish_slot()
                        with contextlib.suppress(OSError):
                            self.send_error(502, "Incomplete upstream provider response")
                        headers_sent = True
                    elif obs_status != 200:
                        err_reason = f"Upstream provider returned HTTP {obs_status}"
                        _finish_slot()
                        raw_err_body = bytes(resp_buf)
                        with contextlib.suppress(OSError):
                            self.send_response_only(obs_status, resp.reason)
                            if resp_ctype:
                                self.send_header("Content-Type", resp_ctype)
                            if resp_cenc:
                                self.send_header("Content-Encoding", resp_cenc)
                            self.send_header("Content-Length", str(len(raw_err_body)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            headers_sent = True
                            if raw_err_body:
                                self.wfile.write(raw_err_body)
                            self.wfile.flush()
                    else:
                        raw_resp = bytes(resp_buf)
                        decomp_bytes, decomp_err = _decompress_bounded_response(
                            raw_resp, resp_cenc
                        )
                        if decomp_bytes is None:
                            err_reason = decomp_err
                            _finish_slot()
                            with contextlib.suppress(OSError):
                                self.send_error(502, "Invalid upstream provider response encoding")
                            headers_sent = True
                        else:
                            resp_ok, resp_err = validate_provider_inference_response(
                                decomp_bytes,
                                content_type=resp_ctype,
                                endpoint_kind=endpoint_kind,
                            )
                            if resp_ok and gateway._lex_api:
                                try:
                                    usage = lex_usage(decomp_bytes, endpoint_kind, decoded_req)
                                except (KeyError, TypeError, ValueError, AttributeError):
                                    resp_ok, resp_err = (
                                        False,
                                        "Incomplete Lex-Freefall model response",
                                    )
                            if not resp_ok:
                                err_reason = resp_err
                                _finish_slot()
                                with contextlib.suppress(OSError):
                                    self.send_error(
                                        502, "Invalid upstream provider inference response"
                                    )
                                headers_sent = True
                            else:
                                try:
                                    self.send_response_only(200, "OK")
                                    self.send_header("Content-Type", resp_ctype)
                                    self.send_header("Content-Length", str(len(decomp_bytes)))
                                    self.send_header("Connection", "close")
                                    self.end_headers()
                                    headers_sent = True
                                    self.wfile.write(decomp_bytes)
                                    self.wfile.flush()
                                except OSError:
                                    err_reason = (
                                        "Adapter disconnected before reading provider response"
                                    )
                                else:
                                    req_accepted = True
                                    err_reason = ""
                                    resp_sha256 = hashlib.sha256(decomp_bytes).hexdigest()
                                _finish_slot()
                except (http.client.HTTPException, OSError, TimeoutError, ValueError) as exc:
                    err_reason = f"Upstream provider error: {type(exc).__name__}"
                    _finish_slot()
                    if not headers_sent:
                        with contextlib.suppress(OSError):
                            self.send_error(502, "Upstream provider error")
                finally:
                    _finish_slot()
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
        with self._cond:
            self._cond.wait_for(lambda: self._in_flight_requests == 0, timeout=2.0)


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
    for py_root in (Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve()):
        if (
            py_root != home
            and not home.is_relative_to(py_root)
            and not any(_paths_overlap(py_root, bad) for bad in forbidden)
        ):
            runtime_roots.append(py_root)
    unique_runtime = tuple(dict.fromkeys(runtime_roots))

    meta_set = {f'(literal "{lit}")' for lit in _SYSTEM_METADATA_LITERALS}
    for target in unique_runtime:
        for anc in _ancestors(target):
            meta_set.add(f"(literal {_sbpl_quote(anc)})")
    meta_rules = "\n  ".join(sorted(meta_set))

    sys_read_rules = "\n  ".join(f'(subpath "{sp}")' for sp in _SYSTEM_READ_SUBPATHS)
    sys_exec_subpaths = (
        "/bin",
        "/sbin",
        "/usr/bin",
        "/usr/sbin",
        "/usr/libexec",
        "/usr/local",
        "/opt/homebrew",
        "/Library/Apple",
        "/Library/Developer",
        "/Library/Frameworks",
        "/System/Library/Frameworks",
        "/System/Library/PrivateFrameworks",
        "/System/Volumes/Preboot/Cryptexes/App/usr",
        "/Applications/Xcode.app",
    )
    sys_exec_rules = "\n  ".join(f'(subpath "{sp}")' for sp in sys_exec_subpaths)
    runtime_read_rules = "\n  ".join(f"(subpath {_sbpl_quote(p)})" for p in unique_runtime)
    deny_final_rules = "\n  ".join(f"(subpath {_sbpl_quote(p)})" for p in forbidden)

    ports = sorted({int(p) for p in allowed_localhost_ports if 1 <= int(p) <= 65535})
    port_rules = "".join(f'\n  (remote tcp "localhost:{port}")' for port in ports)

    # True default-deny Seatbelt profile: blocks host AppleEvents/osascript, host keychain/SecurityServer,
    # unlisted Mach services, session detachment (setpgid=82, setsid=147), writes outside sbox,
    # reads/execs outside allowlisted system/runtime roots, and ALL network traffic except per-trial
    # loopback forwarder ports (no blanket localhost:* and no wildcard external TCP).
    return (
        "(version 1)\n"
        "(deny default)\n"
        "(deny appleevent-send)\n"
        "(allow process-fork)\n"
        f"(allow process-exec\n  {sys_exec_rules}\n  {runtime_read_rules})\n"
        "(deny process-exec\n"
        '  (literal "/usr/bin/security")\n'
        '  (literal "/usr/bin/osascript")\n'
        '  (literal "/usr/bin/open")\n'
        '  (literal "/usr/bin/automator")\n'
        '  (literal "/usr/bin/shortcuts")\n'
        '  (literal "/bin/launchctl")\n'
        '  (literal "/usr/sbin/screencapture")\n'
        '  (literal "/usr/bin/pbcopy")\n'
        '  (literal "/usr/bin/pbpaste")\n'
        '  (subpath "/System/Applications")\n'
        '  (subpath "/Applications/UTM.app")\n'
        f"  {deny_final_rules})\n"
        "(deny syscall-unix (syscall-number 82) (syscall-number 147))\n"
        "(allow signal (target same-sandbox))\n"
        "(allow process-info* (target same-sandbox))\n"
        "(allow sysctl-read)\n"
        "(allow mach-lookup\n"
        '  (global-name "com.apple.system.logger")\n'
        '  (global-name "com.apple.system.notification_center")\n'
        '  (global-name "com.apple.system.opendirectoryd.libinfo"))\n'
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

    if model == macarena.LEX_PLANNER:
        if product != "lex-freefall":
            raise ValueError("Dual model route requires Lex-Freefall")
        provider_url = os.environ.get("TOKEN_VA_BASE_URL", "").rstrip("/")
        raw_api_key = os.environ.get("TOKEN_VA_API_KEY", "")
    request_copy = trace_dir / "adapter_request.json"
    provider_file = trace_dir / "provider_requests.json"
    output_file = trace_dir / "agent_result.json"
    log_file = trace_dir / "adapter.log"
    grace_s = min(5, max(1, timeout_s // 20))
    trial_token = uuid.uuid4().hex

    gateway: _TrialGateway | None = None
    guest_contacted = False
    try:
        gateway = _TrialGateway(
            guest_ip,
            allow_cdp=bool(guest_cdp),
            provider_url=provider_url,
            api_key=raw_api_key,
            profile=profile,
            timeout_s=timeout_s,
        )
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

            req_obj = dict(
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
            )
            staged_req.write_text(
                json.dumps(req_obj, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            request_copy.write_text(
                json.dumps(
                    {**req_obj, "trial_token": trial_token},
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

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
                "PYTHONDONTWRITEBYTECODE": "1",
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "en_US.UTF-8",
                "LIVESTAGE_ADAPTER_REQUEST": str(staged_req),
                "LIVESTAGE_ADAPTER_OUTPUT": str(staged_out),
                "LIVESTAGE_TRIAL_TOKEN": trial_token,
            }
            if gateway.api_base_url:
                env["LIVESTAGE_MODEL_BASE_URL"] = gateway.api_base_url
                env["OPENAI_BASE_URL"] = gateway.api_base_url
                env["LIVESTAGE_MODEL_API_KEY"] = gateway.proxy_auth_token
                env["OPENAI_API_KEY"] = gateway.proxy_auth_token
                env["ANTHROPIC_API_KEY"] = gateway.proxy_auth_token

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
                        returncode = proc.wait(timeout=min(0.1, remaining))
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
                if quota_error is None:
                    quota_error = _staging_usage_exceeded(
                        sbox, MAX_STAGE_TOTAL_BYTES, MAX_STAGE_FILES
                    )
                _restore_staging_permissions(sbox)
                if quota_error is None:
                    quota_error = _staging_usage_exceeded(
                        sbox, MAX_STAGE_TOTAL_BYTES, MAX_STAGE_FILES
                    )
            wall_ms = max(1, round((time.monotonic() - started) * 1000))
            staged_bytes = None
            size_error: str | None = quota_error
            if size_error is None:
                staged_bytes, size_error = _read_bounded_regular_file(
                    staged_out, MAX_RESULT_BYTES
                )
    finally:
        if gateway is not None:
            guest_contacted = gateway.guest_contacted
            gateway.close()

    provider_doc = (
        gateway.export_provider_evidence(
            product=product,
            task_id=task_id,
            trial_token=trial_token,
            expected_model=model,
            expected_reasoning_effort=reasoning_effort,
        )
        if gateway is not None
        else dict(
            product=product,
            task_id=task_id,
            trial_token=trial_token,
            proxy_configured=bool(provider_url),
            expected_model=model,
            expected_reasoning_effort=reasoning_effort,
            accepted_count=0,
            rejected_count=0,
            upstream_error_count=0,
            unauthenticated_count=0,
            requests=[],
            **(
                {"base_path": urllib.parse.urlparse(provider_url).path.rstrip("/") or ""}
                if provider_url
                else {}
            ),
        )
    )
    provider_bytes = (
        json.dumps(provider_doc, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    provider_file.write_bytes(provider_bytes)
    provider_sha256 = hashlib.sha256(provider_bytes).hexdigest()

    decoded_dict: dict | None = None
    if staged_bytes is not None and size_error is None:
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(staged_bytes)
            if isinstance(loaded, dict):
                decoded_dict = loaded
    if model == macarena.LEX_PLANNER and decoded_dict is not None:
        for field in ("input_tokens", "cache_read_tokens", "output_tokens"):
            decoded_dict[field] = sum(
                r.get("usage", {}).get(field, 0) for r in provider_doc["requests"]
            )
    salvaged: dict = decoded_dict or {}

    profile_violation: str | None = None
    if provider_doc["rejected_count"] > 0:
        first_err = next(
            (r.get("error") for r in provider_doc["requests"] if r.get("violation")),
            "request violated execution profile",
        )
        profile_violation = f"Provider request violated execution profile: {first_err}"
    elif (
        provider_doc["proxy_configured"]
        and provider_doc["accepted_count"] == 0
        and decoded_dict is not None
    ):
        raw_st = decoded_dict.get("status")
        eff_st = "completed" if raw_st is None or raw_st == "" else raw_st
        if (
            eff_st in ("completed", "max_turns")
            or _nonneg_int(decoded_dict.get("turns")) > 0
            or _nonneg_int(decoded_dict.get("input_tokens")) > 0
            or _nonneg_int(decoded_dict.get("output_tokens")) > 0
        ):
            if provider_doc.get("upstream_error_count", 0) > 0:
                first_up = next(
                    (r.get("error") for r in provider_doc["requests"] if not r["accepted"]),
                    "upstream provider failure",
                )
                profile_violation = (
                    f"Trial claimed model execution without any successful provider response: {first_up}"
                )
            else:
                profile_violation = (
                    "Trial claimed model execution without any verified gateway provider request"
                )

    if timed_out:
        elapsed_ms = max(wall_ms, timeout_s * 1000 + 1)
        in_tok = _nonneg_int(salvaged.get("input_tokens"))
        timeout_payload = dict(
            product=product,
            task_id=task_id,
            trial_token=trial_token,
            provider_requests_sha256=provider_sha256,
            status="timeout",
            timed_out=True,
            turns=_nonneg_int(salvaged.get("turns")),
            actions=_nonneg_int(salvaged.get("actions")),
            elapsed_ms=elapsed_ms,
            input_tokens=in_tok,
            cache_read_tokens=_nonneg_int(salvaged.get("cache_read_tokens"), cap=in_tok),
            output_tokens=_nonneg_int(salvaged.get("output_tokens")),
        )
        if profile_violation is not None:
            timeout_payload["profile_violation"] = True
            timeout_payload["error"] = profile_violation
        output_file.write_text(
            json.dumps(timeout_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return timeout_payload

    # Only an explicit pre-action bootstrap/provider failure BEFORE the runner observed any
    # guest SSH/HTTP/CDP connection (and with zero turns/actions/profile violations) may retry.
    if (
        not guest_contacted
        and profile_violation is None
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
        profile_violation is None
        and size_error is None
        and staged_bytes is not None
        and decoded_dict is not None
        and _valid_structured_output(
            decoded_dict,
            returncode=0 if returncode is None else returncode,
        )
    ):
        reported_ms = decoded_dict.get("elapsed_ms")
        actual_ms = max(wall_ms, reported_ms) if reported_ms is not None else wall_ms
        raw_st = decoded_dict.get("status")
        base_status = "completed" if raw_st is None or raw_st == "" else str(raw_st)
        turns_val = int(decoded_dict.get("turns") or 0)
        actions_val = int(decoded_dict.get("actions") or 0)
        in_tok = int(decoded_dict.get("input_tokens") or 0)
        ca_tok = int(decoded_dict.get("cache_read_tokens") or 0)
        out_tok = int(decoded_dict.get("output_tokens") or 0)
        over_time = (
            actual_ms > timeout_s * 1000
            or base_status == "timeout"
            or bool(decoded_dict.get("timed_out"))
        )
        over_turns = turns_val > max_turns
        if over_time:
            norm_status = "timeout"
        elif over_turns:
            norm_status = (
                base_status if base_status in ("max_turns", "failed") else "max_turns"
            )
        else:
            norm_status = base_status
        cleaned = {
            k: v
            for k, v in decoded_dict.items()
            if k not in ("profile_violation", "provider_requests_sha256", "grader_result_sha256")
        }
        authenticated_payload = {
            **cleaned,
            "product": product,
            "task_id": task_id,
            "trial_token": trial_token,
            "provider_requests_sha256": provider_sha256,
            "status": norm_status,
            "timed_out": over_time,
            "turns": turns_val,
            "actions": actions_val,
            "elapsed_ms": actual_ms,
            "input_tokens": in_tok,
            "cache_read_tokens": ca_tok,
            "output_tokens": out_tok,
        }
        output_file.write_text(
            json.dumps(authenticated_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return {
            **authenticated_payload,
            "over_turns": over_turns,
        }

    # Any other crash, nonzero exit, quota/size/profile violation, or missing/malformed result
    # during an established trial is preserved as a terminal zero-credit failed attempt.
    in_tok = _nonneg_int(salvaged.get("input_tokens"))
    actual_ms = max(wall_ms, _nonneg_int(salvaged.get("elapsed_ms")))
    over_time = actual_ms > timeout_s * 1000
    turns_val = _nonneg_int(salvaged.get("turns"))
    err_detail = profile_violation or size_error or _read_bounded_tail(log_file)
    crash_payload = dict(
        product=product,
        task_id=task_id,
        trial_token=trial_token,
        provider_requests_sha256=provider_sha256,
        status="timeout" if over_time else "failed",
        timed_out=over_time,
        exit_code=returncode,
        error=err_detail,
        turns=turns_val,
        actions=_nonneg_int(salvaged.get("actions")),
        elapsed_ms=actual_ms,
        input_tokens=in_tok,
        cache_read_tokens=_nonneg_int(salvaged.get("cache_read_tokens"), cap=in_tok),
        output_tokens=_nonneg_int(salvaged.get("output_tokens")),
    )
    if profile_violation is not None:
        crash_payload["profile_violation"] = True
    output_file.write_text(
        json.dumps(crash_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return {
        **crash_payload,
        "over_turns": turns_val > max_turns,
        "crashed": True,
    }


_CLONE_NAME_RE = re.compile(r"^livestage-[A-Za-z0-9_-]{1,64}$")


def _read_bundle_uuid(bundle_path: Path) -> str | None:
    if bundle_path.is_symlink() or not bundle_path.is_dir():
        return None
    pfile = bundle_path / "config.plist"
    if pfile.is_symlink() or not pfile.is_file():
        return None
    try:
        cfg = plistlib.loads(pfile.read_bytes())
    except Exception:  # noqa: BLE001
        return None
    info = cfg.get("Information") if isinstance(cfg, dict) else None
    raw_u = info.get("UUID") if isinstance(info, dict) else None
    if not isinstance(raw_u, str) or not raw_u.strip():
        return None
    try:
        return str(uuid.UUID(raw_u.strip())).upper()
    except ValueError:
        return None


def _destroy_disposable_clone(
    work: Path,
    *,
    clone_uuid: str,
    clone_name: str,
    clone_bundle: Path | None,
    extra_bundle_dirs: tuple[Path, ...] = (),
    pre_clone_uuids: tuple[str, ...] = (),
    template_uuid: str = "",
    retries: int = 3,
    retry_delay_s: float = 0.5,
) -> None:
    """Stop, unregister, and delete a UUID-verified disposable UTM clone under approved roots."""
    target_vm = clone_uuid or clone_name
    last_err: Exception | None = None
    attempts = max(1, int(retries))
    if clone_name and not _CLONE_NAME_RE.fullmatch(clone_name):
        raise ValueError(f"Refusing to delete unexpected clone name: {clone_name!r}")
    norm_uuid = str(uuid.UUID(clone_uuid)).upper() if clone_uuid else ""
    forbidden_uuids = {str(uuid.UUID(u)).upper() for u in pre_clone_uuids if u}
    if template_uuid:
        forbidden_uuids.add(str(uuid.UUID(template_uuid)).upper())
    if norm_uuid and norm_uuid in forbidden_uuids:
        raise CloneCleanupError(f"Refusing to delete protected UTM VM {norm_uuid}")

    approved_roots = tuple(
        dict.fromkeys(Path(d).resolve() for d in (work / "templates", *extra_bundle_dirs))
    )
    candidate_bundles: list[Path] = []
    if clone_name:
        expected_name = f"{clone_name}.utm"
        for root_dir in approved_roots:
            cand = root_dir / expected_name
            if cand not in candidate_bundles:
                candidate_bundles.append(cand)
    if clone_bundle is not None:
        if not clone_name or clone_bundle.name != f"{clone_name}.utm":
            raise ValueError(
                f"Refusing to delete bundle outside clone naming convention: {clone_bundle}"
            )
        if clone_bundle.parent.resolve() not in approved_roots:
            raise ValueError(
                f"Refusing to delete bundle outside approved UTM roots: {clone_bundle}"
            )
        if clone_bundle not in candidate_bundles:
            candidate_bundles.append(clone_bundle)

    for attempt_idx in range(attempts):
        try:
            with file_lock(work / "utm_clone.lock"):
                entries = parse_utmctl_list(utmctl("list"))
                if norm_uuid:
                    matching = [e for e in entries if e["uuid"] == norm_uuid]
                    verified_uuid = norm_uuid
                else:
                    name_matches = [
                        e for e in entries if clone_name and e["name"] == clone_name
                    ]
                    if len(name_matches) > 1:
                        raise CloneCleanupError(
                            f"Refusing ambiguous name-only cleanup for {clone_name!r}"
                        )
                    if len(name_matches) == 1:
                        cand_uuid = name_matches[0]["uuid"]
                        if cand_uuid in forbidden_uuids:
                            raise CloneCleanupError(
                                f"Refusing to delete pre-existing VM {cand_uuid} for {clone_name!r}"
                            )
                        matching = name_matches
                        verified_uuid = cand_uuid
                        norm_uuid = cand_uuid
                    else:
                        if any(
                            bpath.exists() or bpath.is_symlink()
                            for bpath in candidate_bundles
                        ):
                            raise CloneCleanupError(
                                f"Refusing name-only bundle deletion without a verified clone UUID: {clone_name!r}"
                            )
                        return

                verified_bundles: list[Path] = []
                for bpath in candidate_bundles:
                    if not bpath.exists() and not bpath.is_symlink():
                        continue
                    if bpath.is_symlink():
                        raise CloneCleanupError(
                            f"Refusing to delete symlinked UTM bundle: {bpath}"
                        )
                    buuid = _read_bundle_uuid(bpath)
                    if buuid != verified_uuid:
                        raise CloneCleanupError(
                            f"Refusing to delete UTM bundle {bpath} with UUID {buuid!r} != {verified_uuid!r}"
                        )
                    verified_bundles.append(bpath)

                for entry in matching:
                    vm_id = entry["uuid"]
                    if entry["status"] != "stopped":
                        with contextlib.suppress(Exception):
                            utmctl("stop", vm_id)
                    utmctl("delete", vm_id)
                for bpath in verified_bundles:
                    if bpath.exists():
                        shutil.rmtree(bpath)

                after_entries = parse_utmctl_list(utmctl("list"))
                still_registered = [
                    e for e in after_entries if e["uuid"] == verified_uuid
                ]
                bundle_remains = any(
                    bpath.exists() or bpath.is_symlink() for bpath in verified_bundles
                )
                if not still_registered and not bundle_remains:
                    return
                last_err = RuntimeError(
                    f"Clone remnants persist (registered={len(still_registered)}, "
                    f"bundle_exists={bundle_remains})"
                )
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        if attempt_idx + 1 < attempts and retry_delay_s > 0:
            time.sleep(retry_delay_s)

    raise CloneCleanupError(
        f"Disposable UTM clone cleanup failed for {target_vm!r} ({clone_bundle}): {last_err}"
    ) from last_err


def reconcile_in_progress_clones(work: Path, runs_root: Path) -> None:
    """Reconcile any leftover `clone_in_progress.json` markers after an interrupted clone."""
    work = work.resolve()
    root = Path(runs_root)
    if root.is_symlink():
        raise ValueError(f"Invalid symlinked runs directory: {root}")
    if not root.exists():
        return
    with run_directory_lock(root):
        canon_root = root.resolve()
        for prod_dir in sorted(root.iterdir()):
            if prod_dir.is_symlink():
                raise ValueError(f"Invalid symlinked product directory: {prod_dir}")
            if not prod_dir.is_dir():
                continue
            if prod_dir.resolve().parent != canon_root:
                raise ValueError(f"Product directory escapes runs root: {prod_dir}")
            canon_prod = prod_dir.resolve()
            for task_dir in sorted(prod_dir.iterdir()):
                if task_dir.is_symlink():
                    raise ValueError(f"Invalid symlinked task directory: {task_dir}")
                if not task_dir.is_dir():
                    continue
                if task_dir.resolve().parent != canon_prod:
                    raise ValueError(f"Task directory escapes product folder: {task_dir}")
                cleanup_file = task_dir / "cleanup_failed.json"
                in_prog_file = task_dir / "clone_in_progress.json"
                if cleanup_file.exists() or cleanup_file.is_symlink():
                    continue
                if not in_prog_file.exists() and not in_prog_file.is_symlink():
                    continue
                if in_prog_file.is_symlink():
                    raise ValueError(f"Invalid symlinked clone_in_progress.json in {task_dir}")
                try:
                    marker_doc = json.loads(in_prog_file.read_bytes())
                    if not isinstance(marker_doc, dict):
                        raise ValueError("clone_in_progress.json must be a JSON object")
                    cname = str(marker_doc.get("clone_name") or "").strip()
                    cuuid = str(marker_doc.get("clone_uuid") or "").strip()
                    if not cname or not _CLONE_NAME_RE.fullmatch(cname):
                        raise ValueError(
                            f"Invalid clone_name in clone_in_progress.json: {cname!r}"
                        )
                    if cuuid:
                        cuuid = str(uuid.UUID(cuuid)).upper()
                    tpl_u = str(marker_doc.get("template_uuid") or "").strip()
                    if tpl_u:
                        tpl_u = str(uuid.UUID(tpl_u)).upper()
                    raw_pre = marker_doc.get("pre_clone_uuids") or []
                    if not isinstance(raw_pre, list):
                        raise ValueError("Invalid pre_clone_uuids in clone_in_progress.json")
                    pre_uuids = tuple(str(uuid.UUID(str(u))).upper() for u in raw_pre if u)
                    _destroy_disposable_clone(
                        work,
                        clone_uuid=cuuid,
                        clone_name=cname,
                        clone_bundle=None,
                        extra_bundle_dirs=(work / "templates", _utm_documents_dir()),
                        pre_clone_uuids=pre_uuids,
                        template_uuid=tpl_u,
                    )
                except Exception as exc:  # noqa: BLE001
                    cleanup_doc = dict(
                        release=macarena.EDITION,
                        product=prod_dir.name,
                        id=task_dir.name,
                        error=str(exc)[:500],
                    )
                    with contextlib.suppress(OSError):
                        _atomic_write_bytes(
                            cleanup_file,
                            (json.dumps(cleanup_doc, indent=2, ensure_ascii=False) + "\n").encode(
                                "utf-8"
                            ),
                        )
                    if isinstance(exc, CloneCleanupError):
                        raise
                    raise CloneCleanupError(
                        f"Failed to reconcile interrupted clone for {prod_dir.name} {task_dir.name}: {exc}"
                    ) from exc
                in_prog_file.unlink(missing_ok=True)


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
    if Path(runs_root).is_symlink():
        raise ValueError(f"Invalid symlinked runs directory: {runs_root}")
    with run_directory_lock(Path(runs_root)):
        _run_single_trial_locked(
            upstream=upstream,
            work=work,
            runs_root=runs_root,
            product=product,
            product_meta=product_meta,
            profile=profile,
            trial_spec=trial_spec,
            ov=ov,
            template_name=template_name,
            adapter_cmd=adapter_cmd,
            adapter_roots=adapter_roots,
        )


def _run_single_trial_locked(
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
    reconcile_in_progress_clones(work, runs_root)
    macarena.check_clean_vm_state(runs_root)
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
    clone_marker_file = folder / "clone_in_progress.json"
    expected_clone_bundle = template_bundle.parent / f"{clone_name}.utm"
    clone_cleanup_armed = False
    clone_uuid = ""
    pre_clone_uuids: tuple[str, ...] = ()
    clone_bundle: Path | None = None
    egress_proxy: _GuestEgressProxy | None = None
    ip = ""
    attempt_established = False

    primary_exc: BaseException | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="livestage-macarena-grader-") as raw_grader:
            grader_dir = Path(raw_grader).resolve()
            with file_lock(work / "utm_clone.lock"):
                pre_clone_uuids = tuple(
                    sorted(e["uuid"] for e in parse_utmctl_list(utmctl("list")))
                )
                ensure_utm_name_available(clone_name)
                marker_payload = dict(
                    release=macarena.EDITION,
                    product=product,
                    id=uid,
                    clone_name=clone_name,
                    template_uuid=tpl_uuid,
                    pre_clone_uuids=list(pre_clone_uuids),
                    pid=os.getpid(),
                )
                _atomic_write_bytes(
                    clone_marker_file,
                    (
                        json.dumps(marker_payload, indent=2, ensure_ascii=False) + "\n"
                    ).encode("utf-8"),
                )
                clone_cleanup_armed = True
                utmctl("clone", tpl_uuid, "--name", clone_name)
                post_clone = [
                    e
                    for e in parse_utmctl_list(utmctl("list"))
                    if e["name"] == clone_name
                    and e["uuid"] not in pre_clone_uuids
                    and e["uuid"] != tpl_uuid
                ]
                if len(post_clone) == 1:
                    clone_uuid = post_clone[0]["uuid"]
                    marker_payload["clone_uuid"] = clone_uuid
                    _atomic_write_bytes(
                        clone_marker_file,
                        (
                            json.dumps(marker_payload, indent=2, ensure_ascii=False) + "\n"
                        ).encode("utf-8"),
                    )
                clone_uuid, clone_bundle = locate_and_validate_clone(
                    template_bundle, clone_name, tpl_uuid
                )
                if marker_payload.get("clone_uuid") != clone_uuid:
                    marker_payload["clone_uuid"] = clone_uuid
                    _atomic_write_bytes(
                        clone_marker_file,
                        (
                            json.dumps(marker_payload, indent=2, ensure_ascii=False) + "\n"
                        ).encode("utf-8"),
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

            # Start task-scoped host egress proxy ONLY for the 4 non-inference web/package tasks,
            # then install default-deny guest pf inbound/outbound firewall BEFORE starting :5000.
            allowed_egress_domains = TASK_ALLOWED_EGRESS_HOSTS.get(uid, ())
            if allowed_egress_domains:
                host_ip_for_guest = discover_host_ip_for_guest(ip)
                egress_proxy = _GuestEgressProxy(
                    bind_ip=host_ip_for_guest,
                    expected_guest_ip=ip,
                    allowed_hosts=allowed_egress_domains,
                    blocked_cidrs=discover_host_blocked_cidrs(),
                )
                grader_key = provision_grader_channel(
                    ip,
                    guest_key,
                    grader_dir,
                    runner_host_ip=host_ip_for_guest,
                    egress_proxy_port=egress_proxy.port,
                )
            else:
                grader_key = provision_grader_channel(ip, guest_key, grader_dir)

            # Stage and start official MacArena :5000 server inside the isolated disposable guest.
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

            if product == "lex-freefall":
                # Check the helper and display before establishing a scored attempt.
                probe = subprocess.run(
                    [
                        "/usr/bin/ssh",
                        "-T",
                        *ssh_opts,
                        f"admin@{ip}",
                        "exec ~/livestage-macarena-guest",
                    ],
                    input=b"screen\n",
                    stdout=subprocess.PIPE,
                    timeout=20,
                    check=True,
                )
                if not probe.stdout.startswith(b"/9j/"):
                    raise InfraBootstrapError("MacArena guest capture unavailable")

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
            finally:
                if egress_proxy is not None:
                    egress_proxy.close()
                    egress_proxy = None

            over_time = bool(agent_out.get("timed_out"))
            over_turns = bool(agent_out.get("over_turns")) or (
                int(agent_out.get("turns") or 0) > max_turns
            )
            crashed = bool(agent_out.get("crashed"))
            if not over_time and not over_turns and not crashed:
                # Allow in-flight application saves to settle BEFORE quiescing guest processes,
                # while adapter->guest tunnels are already closed.
                raw_wait = task_def.get("before_grading_delay_seconds")
                wait_s = float(5 if raw_wait is None else raw_wait)
                if wait_s > 0:
                    time.sleep(min(wait_s, 30.0))

            # Enforce the final pre-grading guest boundary (unloading trial/replaced launchd jobs,
            # SIGKILLing shells/kernels/scripts, and SIGSTOP-freezing apps/Jupyter servers so
            # required daemons remain visible to pgrep without executing code during grading).
            quiesce_guest_trial(ip, grader_key, timeout=30.0)
            (trace_dir / "final.png").write_bytes(
                capture_grader_screenshot(ip, grader_key, timeout=30.0)
            )

            raw_agent_status = str(agent_out.get("status") or "completed")
            graded = False
            forced_zero = True
            raw_up_score: int | None = None
            raw_ver_score: int | None = None
            if over_time:
                up_score = 0
                ver_score = 0
                status = "timeout"
            elif over_turns:
                up_score = 0
                ver_score = 0
                status = raw_agent_status if raw_agent_status in ("max_turns", "failed") else "max_turns"
            elif crashed or raw_agent_status in ("failed", "stopped"):
                up_score = 0
                ver_score = 0
                status = "stopped" if (not crashed and raw_agent_status == "stopped") else "failed"
            elif raw_agent_status == "max_turns" and int(agent_out.get("turns") or 0) < max_turns:
                up_score = 0
                ver_score = 0
                status = "max_turns"
            else:
                graded = True
                forced_zero = False
                raw_up_score, up_err = eval_bash_spec(
                    ip, grader_key, task_def.get("evaluator") or []
                )
                if ov and "evaluator" in ov:
                    raw_ver_score, ver_err = eval_bash_spec(ip, grader_key, ov["evaluator"])
                    if raw_ver_score is None:
                        raise RuntimeError(f"Verified override evaluator failed: {ver_err}")
                else:
                    if raw_up_score is None:
                        raise RuntimeError(
                            f"Upstream evaluator returned an execution error: {up_err}"
                        )
                    raw_ver_score = raw_up_score
                up_score = raw_up_score
                ver_score = raw_ver_score
                status = raw_agent_status

            start_sha = hashlib.sha256((trace_dir / "start.png").read_bytes()).hexdigest()
            final_sha = hashlib.sha256((trace_dir / "final.png").read_bytes()).hexdigest()
            agent_doc = json.loads((trace_dir / "agent_result.json").read_bytes())
            grader_doc = dict(
                product=product,
                task_id=uid,
                trial_token=str(agent_doc["trial_token"]),
                task_sha256=trial_spec["sha256"],
                override_type=ov.get("override_type") if ov else None,
                has_evaluator_override=bool(ov and "evaluator" in ov),
                graded=graded,
                forced_zero=forced_zero,
                raw_upstream_score=raw_up_score,
                raw_verified_score=raw_ver_score,
                score=int(ver_score),
                upstream_score=up_score,
            )
            grader_bytes = (
                json.dumps(grader_doc, indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            _atomic_write_bytes(trace_dir / "grader_result.json", grader_bytes)
            grader_sha = hashlib.sha256(grader_bytes).hexdigest()
            agent_doc["start_screenshot_sha256"] = start_sha
            agent_doc["final_screenshot_sha256"] = final_sha
            agent_doc["grader_result_sha256"] = grader_sha
            agent_bytes = (json.dumps(agent_doc, indent=2, ensure_ascii=False) + "\n").encode(
                "utf-8"
            )
            _atomic_write_bytes(trace_dir / "agent_result.json", agent_bytes)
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
                status=status,
                trace_dir=stamp,
                trial=trial,
            )
            encoded = (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            _atomic_write_bytes(trace_dir / "result.json", encoded)
            _atomic_write_bytes(res_file, encoded)
            with contextlib.suppress(OSError):
                attempt_file.unlink()
    except Exception as exc:  # noqa: BLE001
        primary_exc = exc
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
        if egress_proxy is not None:
            egress_proxy.close()
        if clone_cleanup_armed:
            eff_bundle = clone_bundle if clone_bundle is not None else expected_clone_bundle
            try:
                _destroy_disposable_clone(
                    work,
                    clone_uuid=clone_uuid,
                    clone_name=clone_name,
                    clone_bundle=eff_bundle,
                    extra_bundle_dirs=(template_bundle.parent, _utm_documents_dir()),
                    pre_clone_uuids=pre_clone_uuids,
                    template_uuid=tpl_uuid,
                )
            except CloneCleanupError as cleanup_exc:
                cleanup_doc = dict(
                    release=macarena.EDITION,
                    product=product,
                    id=uid,
                    clone_uuid=clone_uuid,
                    clone_name=clone_name,
                    clone_bundle=str(eff_bundle),
                    error=str(cleanup_exc)[:500],
                )
                with contextlib.suppress(OSError):
                    _atomic_write_bytes(
                        folder / "cleanup_failed.json",
                        (
                            json.dumps(cleanup_doc, indent=2, ensure_ascii=False) + "\n"
                        ).encode("utf-8"),
                    )
                if primary_exc is not None:
                    raise cleanup_exc from primary_exc
                raise
            else:
                with contextlib.suppress(OSError):
                    clone_marker_file.unlink()


def resolve_profile(
    out_dir: Path,
    *,
    model: str | None,
    reasoning_effort: str | None,
    max_turns: int | None,
    timeout_s: int | None,
) -> dict:
    profile_path = out_dir / "profile.json"
    if profile_path.is_symlink():
        raise ValueError("Invalid symlinked profile.json")
    if profile_path.is_file():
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
            model="deepseek-flash" if model is None else model,
            reasoning_effort="high" if reasoning_effort is None else reasoning_effort,
            max_turns=60 if max_turns is None else max_turns,
            timeout_s=1800 if timeout_s is None else timeout_s,
        )
    )
    _atomic_write_bytes(
        profile_path,
        (json.dumps(created, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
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
    if meta_path.is_symlink():
        raise ValueError("Invalid symlinked products.json")
    existing = json.loads(meta_path.read_bytes()) if meta_path.is_file() else {}
    if not isinstance(existing, dict):
        raise ValueError("Invalid products.json metadata")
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
    _atomic_write_bytes(
        meta_path,
        (json.dumps(existing, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    )
    return entry


def configure_lex_pilot(args):
    """Limit this integration to the selected model and the locked MacPaw subset."""
    from livestage.lex_pilot import REVISION

    plan = json.loads((ROOT / "docs/next-run.json").read_bytes())
    method = plan["methods"]["lex-freefall"]
    pilot = plan["benchmarks"]["macarena"]
    ids = pilot["pilot"]
    if (
        method["candidates"][method["selected"]]["model"] != macarena.LEX_PLANNER
        or plan["routes"]["decider"]["model"] != macarena.LEX_DECIDER
        or plan["upstream"]["revision"] != REVISION
        or pilot["revision"] != macarena.REVISION
        or len(set(ids)) != 3
        or len(ids) != 3
        or (args.ids is not None and (not set(args.ids) <= set(ids) or not args.ids))
    ):
        raise ValueError("Outside the locked MacArena pilot")
    if getattr(args, "all_macpaw", False):
        if args.ids is not None:
            raise ValueError("Select the full inventory or a pilot subset")
        ids = [row["id"] for row in macarena.inventory()]
        if len(set(ids)) != pilot["tasks"] or len(ids) != 49:
            raise ValueError("Unexpected MacPaw inventory")
    args.ids = args.ids or ids
    for key, value in dict(
        model=macarena.LEX_PLANNER,
        reasoning_effort=macarena.LEX_EFFORT,
        timeout_s=pilot["seconds_per_task"],
        max_turns=pilot["freefall_turns"],
        product_revision=REVISION,
        product_name="Lex-Freefall",
    ).items():
        if getattr(args, key) not in (None, value):
            raise ValueError(f"Unexpected Lex-Freefall {key}")
        setattr(args, key, value)


def main(argv: list[str] | None = None):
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
    parser.add_argument(
        "--all-macpaw", action="store_true", help="Run all 49 MacPaw tasks with Lex-Freefall"
    )
    parser.add_argument("--template", default=DEFAULT_TEMPLATE, help="Prepared stopped UTM name")
    parser.add_argument("--ids", nargs="+", help="Optional subset of task UUIDs to run")
    parser.add_argument("--model", help="Model name (defaults to deepseek-flash on init)")
    parser.add_argument("--reasoning-effort", help="Reasoning effort (defaults to high on init)")
    parser.add_argument("--max-turns", type=int, help="Turn budget (defaults to 60 on init)")
    parser.add_argument("--timeout-s", type=int, help="Timeout in seconds (defaults to 1800)")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Verify saved trial evidence and export macarena.json without launching VMs",
    )
    parser.add_argument("--export", type=Path, help="Write exported macarena.json to this path")
    args = parser.parse_args(argv)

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

        if args.all_macpaw and args.product != "lex-freefall":
            parser.error("--all-macpaw requires --product lex-freefall")
        if args.product == "lex-freefall":
            configure_lex_pilot(args)
            if os.environ.get("TOKEN_VA_BASE_URL", "").rstrip("/") != LEX_API or not os.environ.get(
                "TOKEN_VA_API_KEY"
            ):
                parser.error("Set the Token VA controller credentials before booting a guest")
        if not args.adapter_cmd:
            parser.error("--adapter-cmd is required for live execution (or pass --offline)")
        found_cmd = shutil.which(args.adapter_cmd)
        cmd_candidate = Path(found_cmd) if found_cmd else Path(args.adapter_cmd)
        adapter_path = str(cmd_candidate.resolve()) if cmd_candidate.is_file() else None
        if not adapter_path or not os.access(adapter_path, os.X_OK):
            parser.error(f"Adapter executable is unavailable: {args.adapter_cmd}")
        extra_roots = tuple(p.resolve() for p in args.adapter_root)

        if output.is_symlink():
            raise ValueError(f"Invalid symlinked output directory: {output}")
        output.mkdir(parents=True, exist_ok=True)
        runs_root = output / "runs"
        with run_directory_lock(runs_root):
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
            if plan_file.is_symlink():
                raise ValueError("Invalid symlinked plan.json")
            if plan_file.is_file():
                saved_plan = json.loads(plan_file.read_bytes())
                if not isinstance(saved_plan, dict):
                    raise ValueError("Invalid plan.json metadata")
                prods = list(saved_plan.get("products") or [])
                if args.product not in prods:
                    prods.append(args.product)
            else:
                prods = [args.product]

            current_plan = macarena.plan(upstream, tuple(prods))
            _atomic_write_bytes(
                plan_file,
                (json.dumps(current_plan, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            )

            reconcile_in_progress_clones(work, runs_root)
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
                except CloneCleanupError:
                    raise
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
