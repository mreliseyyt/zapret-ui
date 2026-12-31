"""Python service manager for the zapret desktop application.

This module is a *static* Python counterpart of the useful parts of
``service.bat``.  It never executes a batch file, and importing it has no
side effects.  All network access is performed explicitly by the caller with
:mod:`urllib.request`; no update, installation, or removal runs at startup.

Windows service and process operations use the Win32 API through ``ctypes``.
The only external program used by the read-only diagnostics is ``netsh.exe``
(for TCP timestamp state), invoked directly without a command shell.

The original batch file's interactive tests, automatic conflict removal,
automatic timestamp enabling, browser opening, and automatic hosts-file edit
are intentionally not reproduced.  Hosts data can be downloaded and inspected,
but installing it into the Windows hosts file remains a manual operation.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from ctypes import wintypes

from app_info import (
    APP_REPOSITORY,
    APP_VERSION,
    UPSTREAM_REPOSITORY,
    ZAPRET_VERSION,
)
from updater import is_newer_version


PathLike = Union[str, os.PathLike]

LOCAL_VERSION = ZAPRET_VERSION
REPOSITORY = "Flowseal/zapret-discord-youtube"
VERSION_URL = (
    "https://raw.githubusercontent.com/Flowseal/zapret-discord-youtube/"
    "main/.service/version.txt"
)
RELEASE_URL = "https://github.com/Flowseal/zapret-discord-youtube/releases/tag/"
DOWNLOAD_URL = "https://github.com/Flowseal/zapret-discord-youtube/releases/latest"
IPSET_URL = (
    "https://raw.githubusercontent.com/Flowseal/zapret-discord-youtube/"
    "refs/heads/main/.service/ipset-service.txt"
)
HOSTS_URL = (
    "https://raw.githubusercontent.com/Flowseal/zapret-discord-youtube/"
    "refs/heads/main/.service/hosts"
)

IPSET_NONE_ENTRY = "203.0.113.113/32"
YOUTUBE_WS_MODES = ("disabled", "ws-fake", "ws-disorder", "ws-disorder2")
GAME_FILTER_MODES = ("disabled", "all", "tcp", "udp")

# The values are kept in sync with :youtube_ws_mode in service.bat.  They are
# returned to callers so a GUI can display the exact arguments used by winws2.
YOUTUBE_WS_ACTIONS = {
    "disabled": "",
    "ws-fake": (
        "--lua-desync=fake:blob=gz:tcp_seq=-10000:tcp_ack=-66000:"
        "ip_id=zero:repeats=5 "
        "--lua-desync=multidisorder:pos=1,midsld:ip_id=zero"
    ),
    "ws-disorder": "--lua-desync=multidisorder:pos=1,midsld-1:ip_id=zero",
    "ws-disorder2": (
        "--lua-desync=multidisorder:pos=1,sld+2,midsld+2,endhost-3:ip_id=zero"
    ),
}
YOUTUBE_WS_EXTRA = {
    "disabled": "",
    "ws-fake": "--blob=gz:0x00000000",
    "ws-disorder": "",
    "ws-disorder2": "",
}


class ServiceManagerError(RuntimeError):
    """Base error for service-manager operations."""


class ConfirmationRequired(ServiceManagerError):
    """Raised when a destructive operation was not explicitly confirmed."""


class WindowsOnlyError(ServiceManagerError):
    """Raised when a Windows-only operation is requested on another OS."""


# ---------------------------------------------------------------------------
# Small Win32 declarations.  They are defined on every platform so this module
# remains importable on development machines which only edit settings files.


class SERVICE_STATUS_PROCESS(ctypes.Structure):
    _fields_ = [
        ("dwServiceType", wintypes.DWORD),
        ("dwCurrentState", wintypes.DWORD),
        ("dwControlsAccepted", wintypes.DWORD),
        ("dwWin32ExitCode", wintypes.DWORD),
        ("dwServiceSpecificExitCode", wintypes.DWORD),
        ("dwCheckPoint", wintypes.DWORD),
        ("dwWaitHint", wintypes.DWORD),
        ("dwProcessId", wintypes.DWORD),
        ("dwServiceFlags", wintypes.DWORD),
    ]


class ENUM_SERVICE_STATUS_PROCESSW(ctypes.Structure):
    _fields_ = [
        ("lpServiceName", wintypes.LPWSTR),
        ("lpDisplayName", wintypes.LPWSTR),
        ("ServiceStatusProcess", SERVICE_STATUS_PROCESS),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


SERVICE_STATES = {
    0x00000001: "STOPPED",
    0x00000002: "START_PENDING",
    0x00000003: "STOP_PENDING",
    0x00000004: "RUNNING",
    0x00000005: "CONTINUE_PENDING",
    0x00000006: "PAUSE_PENDING",
    0x00000007: "PAUSED",
}


def _require_windows() -> None:
    if os.name != "nt":
        raise WindowsOnlyError("This operation requires Windows and Win32 APIs")


def _last_error(message: str) -> ServiceManagerError:
    error = ctypes.get_last_error()
    return ServiceManagerError(f"{message} (Win32 error {error})")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write *data* beside *path* and atomically replace the destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=str(path.parent), prefix=path.name + ".", delete=False
        ) as temporary:
            temporary_name = temporary.name
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, str(path))
        temporary_name = None
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _atomic_copy(source: Path, destination: Path) -> None:
    """Copy a file without deleting the destination before the copy succeeds."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=str(destination.parent), prefix=destination.name + ".", delete=False
        ) as temporary:
            temporary_name = temporary.name
            with source.open("rb") as input_file:
                shutil.copyfileobj(input_file, temporary)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, str(destination))
        temporary_name = None
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _natural_key(name: str) -> List[Union[str, int]]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


class ServiceManager:
    """Manage zapret settings and Windows services.

    ``root`` defaults to the directory containing this module.  Every public
    mutating method is explicit; there is no background thread, startup hook,
    or automatic update check.
    """

    def __init__(self, root: Optional[PathLike] = None) -> None:
        self.root = Path(root).resolve() if root is not None else Path(__file__).resolve().parent
        self.bin_dir = self.root / "bin"
        self.utils_dir = self.root / "utils"
        self.lists_dir = self.root / "lists"
        self.game_filter_file = self.utils_dir / "game_filter.enabled"
        self.youtube_ws_file = self.utils_dir / "youtube_ws.enabled"
        self.check_updates_file = self.utils_dir / "check_updates.enabled"
        self.ipset_file = self.lists_dir / "ipset-all.txt"
        self.ipset_backup_file = self.lists_dir / "ipset-all.txt.backup"
        self.hosts_file = Path(
            os.environ.get("SystemRoot", r"C:\Windows")
        ) / "System32" / "drivers" / "etc" / "hosts"

    # ------------------------------------------------------------------
    # General helpers

    @staticmethod
    def _confirmed(confirmed: bool) -> None:
        if confirmed is not True:
            raise ConfirmationRequired("This operation requires confirmed=True")

    @staticmethod
    def _fetch_bytes(url: str, timeout: float = 10.0, max_bytes: int = 32 * 1024 * 1024) -> bytes:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "zapret-service-manager/1.0",
                "Cache-Control": "no-cache",
                "Accept": "*/*",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
                if status != 200:
                    raise ServiceManagerError(f"HTTP {status} while fetching {url}")
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ServiceManagerError(f"Response from {url} is too large")
                return data
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            raise ServiceManagerError(f"Could not fetch {url}: {exc}") from exc

    # ------------------------------------------------------------------
    # utils/game_filter.enabled

    @staticmethod
    def validate_port_range(value: Any) -> str:
        """Validate and normalize a zapret port/range expression.

        Examples: ``1024-65535`` and ``1024-1934,1936-65535``.  Ports may
        not be zero, ranges may not be reversed, and whitespace is ignored.
        """
        text = re.sub(r"\s+", "", str(value))
        if not text:
            raise ValueError("Port range cannot be empty")
        for item in text.split(","):
            match = re.fullmatch(r"([1-9][0-9]{0,4})(?:-([1-9][0-9]{0,4}))?", item)
            if not match:
                raise ValueError(f"Invalid port/range: {item!r}")
            start = int(match.group(1))
            end = int(match.group(2) or match.group(1))
            if start > 65535 or end > 65535 or start > end:
                raise ValueError(f"Invalid port/range: {item!r}")
        return text

    def get_game_filter_status(self) -> Dict[str, Any]:
        """Read game-filter settings, using service.bat's defaults."""
        mode = "disabled"
        tcp_range = "1024-65535"
        udp_range = "1024-65535"
        tcp_candidate: Optional[str] = None
        udp_candidate: Optional[str] = None

        if self.game_filter_file.exists():
            try:
                lines = self.game_filter_file.read_text(encoding="utf-8-sig").splitlines()
            except OSError as exc:
                raise ServiceManagerError(f"Could not read {self.game_filter_file}: {exc}") from exc
            for raw_line in lines:
                line = raw_line.strip()
                if not line or line.startswith(("#", ";", "rem ")):
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    key = key.strip().lower()
                    value = value.strip()
                else:
                    key, value = line.lower(), ""
                if key == "mode":
                    mode = value.lower()
                elif key == "all":
                    mode = "all"
                elif key == "udp":
                    if value:
                        udp_candidate = value
                    else:
                        mode = "udp"
                elif key == "tcp":
                    if value:
                        tcp_candidate = value
                    else:
                        mode = "tcp"

        if tcp_candidate is not None:
            try:
                tcp_range = self.validate_port_range(tcp_candidate)
            except ValueError:
                pass
        if udp_candidate is not None:
            try:
                udp_range = self.validate_port_range(udp_candidate)
            except ValueError:
                pass
        if mode not in GAME_FILTER_MODES:
            mode = "disabled"

        if mode == "all":
            status = "enabled (TCP and UDP)"
            game_filter = tcp_range
            filter_tcp, filter_udp = tcp_range, udp_range
        elif mode == "tcp":
            status = "enabled (TCP)"
            game_filter, filter_tcp, filter_udp = tcp_range, tcp_range, "12"
        elif mode == "udp":
            status = "enabled (UDP)"
            game_filter, filter_tcp, filter_udp = udp_range, "12", udp_range
        else:
            mode = "disabled"
            status = "disabled"
            game_filter, filter_tcp, filter_udp = "12", "12", "12"

        return {
            "enabled": mode != "disabled",
            "mode": mode,
            "status": status,
            "tcp_range": tcp_range,
            "udp_range": udp_range,
            "game_filter": game_filter,
            "game_filter_tcp": filter_tcp,
            "game_filter_udp": filter_udp,
            "path": str(self.game_filter_file),
        }

    def set_game_filter(
        self,
        mode: str = "disabled",
        tcp_range: Optional[Any] = None,
        udp_range: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Write ``utils/game_filter.enabled`` and return its parsed state."""
        mode = str(mode).lower()
        if mode not in GAME_FILTER_MODES:
            raise ValueError(f"Game filter mode must be one of {GAME_FILTER_MODES}")
        current = self.get_game_filter_status()
        tcp = current["tcp_range"] if tcp_range is None else self.validate_port_range(tcp_range)
        udp = current["udp_range"] if udp_range is None else self.validate_port_range(udp_range)
        _atomic_write_text(self.game_filter_file, f"mode={mode}\ntcp={tcp}\nudp={udp}\n")
        return self.get_game_filter_status()

    # Convenient explicit read/write aliases for desktop frontends.
    read_game_filter = get_game_filter_status
    write_game_filter = set_game_filter

    # ------------------------------------------------------------------
    # utils/youtube_ws.enabled

    def get_youtube_ws_status(self) -> Dict[str, Any]:
        """Read the YouTube WebSocket mode and its winws2 arguments."""
        requested = "ws-disorder"  # service.bat default when the file is absent
        if self.youtube_ws_file.exists():
            try:
                lines = self.youtube_ws_file.read_text(encoding="utf-8-sig").splitlines()
            except OSError as exc:
                raise ServiceManagerError(f"Could not read {self.youtube_ws_file}: {exc}") from exc
            for raw_line in lines:
                match = re.fullmatch(r"\s*mode=([a-z][a-z0-9-]*)\s*", raw_line, re.IGNORECASE)
                if match:
                    requested = match.group(1).lower()
        mode = requested if requested in YOUTUBE_WS_MODES else "disabled"
        actions = YOUTUBE_WS_ACTIONS[mode]
        extra = YOUTUBE_WS_EXTRA[mode]
        options = "--wf-tcp-empty=1 --ipcache-hostname=1 --lua-init=@\"..\\lua\\wssize-retry.lua\""
        if extra:
            options += " " + extra
        profile = (
            "--name=GooglevideoWS --filter-tcp=443 "
            "--hostlist-domains=googlevideo.com --payload=all "
            "--lua-desync=wssize_first_retry "
            "--lua-desync=wssize_fixer:wsize=1:scale=1 "
            f"--payload=tls_client_hello {actions} --new"
        ).strip()
        if mode == "disabled":
            options = ""
            profile = ""
        return {
            "mode": mode,
            "enabled": mode != "disabled",
            "options": options,
            "profile": profile,
            "path": str(self.youtube_ws_file),
        }

    def set_youtube_ws_mode(self, mode: str) -> Dict[str, Any]:
        """Write one of disabled/ws-fake/ws-disorder/ws-disorder2."""
        mode = str(mode).lower()
        if mode not in YOUTUBE_WS_MODES:
            raise ValueError(f"YouTube WS mode must be one of {YOUTUBE_WS_MODES}")
        _atomic_write_text(self.youtube_ws_file, f"mode={mode}\n")
        return self.get_youtube_ws_status()

    def get_youtube_ws_mode(self) -> str:
        return self.get_youtube_ws_status()["mode"]

    read_youtube_ws = get_youtube_ws_status
    write_youtube_ws = set_youtube_ws_mode

    # ------------------------------------------------------------------
    # utils/check_updates.enabled

    def get_check_updates_status(self) -> Dict[str, Any]:
        enabled = self.check_updates_file.exists()
        return {
            "enabled": enabled,
            "status": "enabled" if enabled else "disabled",
            "path": str(self.check_updates_file),
        }

    def set_check_updates_enabled(self, enabled: bool) -> Dict[str, Any]:
        if enabled:
            _atomic_write_text(self.check_updates_file, "ENABLED\n")
        else:
            try:
                self.check_updates_file.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise ServiceManagerError(f"Could not remove {self.check_updates_file}: {exc}") from exc
        return self.get_check_updates_status()

    def is_check_updates_enabled(self) -> bool:
        return self.check_updates_file.exists()

    read_check_updates = get_check_updates_status
    write_check_updates = set_check_updates_enabled

    # ------------------------------------------------------------------
    # IPSet list and backup cycling

    def get_ipset_status(self) -> Dict[str, Any]:
        """Return any/none/loaded using the same sentinel as service.bat."""
        try:
            data = self.ipset_file.read_bytes() if self.ipset_file.exists() else b""
        except OSError as exc:
            raise ServiceManagerError(f"Could not read {self.ipset_file}: {exc}") from exc
        lines = [line.strip() for line in data.decode("utf-8-sig", errors="replace").splitlines() if line.strip()]
        if not lines:
            status = "any"
        elif IPSET_NONE_ENTRY in lines:
            status = "none"
        else:
            status = "loaded"
        return {
            "status": status,
            "mode": status,
            "line_count": len(lines),
            "path": str(self.ipset_file),
            "backup_path": str(self.ipset_backup_file),
            "has_backup": self.ipset_backup_file.exists(),
        }

    def set_ipset_mode(self, mode: str) -> Dict[str, Any]:
        """Switch IPSet mode while preserving the loaded list in a backup.

        The cycle is loaded -> none -> any -> loaded, matching service.bat.
        ``none`` saves the current list as ``ipset-all.txt.backup``; ``any``
        leaves that backup intact; ``loaded`` restores and consumes it.
        """
        mode = str(mode).lower()
        if mode not in ("any", "none", "loaded"):
            raise ValueError("IPSet mode must be any, none, or loaded")
        if mode == "none":
            original = self.ipset_file.read_bytes() if self.ipset_file.exists() else b""
            _atomic_write_bytes(self.ipset_backup_file, original)
            _atomic_write_text(self.ipset_file, IPSET_NONE_ENTRY + "\n")
        elif mode == "any":
            _atomic_write_bytes(self.ipset_file, b"")
        else:
            if not self.ipset_backup_file.exists():
                raise ServiceManagerError(
                    "No IPSet backup to restore; fetch/update the IPSet list first"
                )
            backup = self.ipset_backup_file.read_bytes()
            _atomic_write_bytes(self.ipset_file, backup)
            try:
                self.ipset_backup_file.unlink()
            except OSError as exc:
                raise ServiceManagerError(f"Restored IPSet list but could not remove backup: {exc}") from exc
        return self.get_ipset_status()

    def cycle_ipset_mode(self) -> Dict[str, Any]:
        current = self.get_ipset_status()["status"]
        return self.set_ipset_mode({"loaded": "none", "none": "any", "any": "loaded"}[current])

    def fetch_ipset_data(self, timeout: float = 10.0) -> bytes:
        """Download the current upstream IPSet data without changing the list."""
        return self._fetch_bytes(IPSET_URL, timeout=timeout)

    def update_ipset_list(self, data: Optional[bytes] = None, timeout: float = 10.0) -> Dict[str, Any]:
        """Explicitly replace ``lists/ipset-all.txt`` with downloaded data."""
        if data is None:
            data = self.fetch_ipset_data(timeout=timeout)
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("IPSet data must be bytes")
        _atomic_write_bytes(self.ipset_file, bytes(data))
        result = self.get_ipset_status()
        result["bytes_written"] = len(data)
        result["source_url"] = IPSET_URL
        return result

    # ------------------------------------------------------------------
    # Remote version and hosts data

    def get_local_version(self) -> str:
        version_file = self.root / ".service" / "version.txt"
        try:
            return version_file.read_text(encoding="utf-8-sig").strip() or ZAPRET_VERSION
        except OSError:
            return ZAPRET_VERSION

    def get_remote_version(self, timeout: float = 5.0) -> str:
        data = self._fetch_bytes(VERSION_URL, timeout=timeout)
        version = data.decode("utf-8-sig", errors="replace").strip()
        if not version:
            raise ServiceManagerError("The remote version file is empty")
        return version

    def check_remote_version(self, timeout: float = 5.0) -> Dict[str, Any]:
        remote = self.get_remote_version(timeout=timeout)
        local = self.get_local_version()
        return {
            "app_version": APP_VERSION,
            "local_version": local,
            "zapret_version": local,
            "remote_version": remote,
            "update_available": is_newer_version(remote, local),
            "release_url": RELEASE_URL + remote,
            "download_url": DOWNLOAD_URL,
            "app_repository": APP_REPOSITORY,
            "upstream_repository": UPSTREAM_REPOSITORY,
        }

    def fetch_hosts_data(self, timeout: float = 10.0) -> bytes:
        """Download hosts data without modifying the Windows hosts file."""
        # A cache buster mirrors the batch file's behavior for proxies which
        # cache raw.githubusercontent.com responses.
        url = HOSTS_URL + "?t=" + os.urandom(8).hex()
        return self._fetch_bytes(url, timeout=timeout)

    def check_hosts_update(self, remote_data: Optional[bytes] = None, timeout: float = 10.0) -> Dict[str, Any]:
        """Compare downloaded hosts boundaries with the local hosts file.

        This is read-only.  It deliberately does not edit the hosts file or
        open an editor, unlike the interactive batch menu.
        """
        if remote_data is None:
            remote_data = self.fetch_hosts_data(timeout=timeout)
        remote_text = bytes(remote_data).decode("utf-8-sig", errors="replace")
        remote_lines = [line for line in remote_text.splitlines() if line.strip()]
        first = remote_lines[0] if remote_lines else ""
        last = remote_lines[-1] if remote_lines else ""
        try:
            local_text = self.hosts_file.read_text(encoding="utf-8-sig", errors="replace")
            local_exists = True
        except FileNotFoundError:
            local_text = ""
            local_exists = False
        except OSError as exc:
            raise ServiceManagerError(f"Could not read {self.hosts_file}: {exc}") from exc
        needs_update = not local_exists or not first or not last or first not in local_text or last not in local_text
        return {
            "needs_update": needs_update,
            "hosts_path": str(self.hosts_file),
            "local_exists": local_exists,
            "remote_first_line": first,
            "remote_last_line": last,
            "source_url": HOSTS_URL,
            "remote_data": remote_data,
        }

    # Short aliases useful to UI code.
    check_for_updates = check_remote_version
    fetch_ipset = fetch_ipset_data
    fetch_hosts = fetch_hosts_data

    # ------------------------------------------------------------------
    # Active fake files

    def list_fake_files(self) -> List[Dict[str, Any]]:
        if not self.bin_dir.is_dir():
            return []
        files: List[Dict[str, Any]] = []
        for path in sorted(self.bin_dir.glob("*.bin"), key=lambda p: _natural_key(p.name)):
            if not path.is_file() or path.name.upper().startswith("ACTIVE_"):
                continue
            files.append({"name": path.stem, "file_name": path.name, "path": str(path), "sha256": _sha256(path)})
        return files

    def get_active_fakes(self) -> Dict[str, Any]:
        candidates = self.list_fake_files()
        result: Dict[str, Any] = {}
        for key, file_name in (("discord", "ACTIVE_DISCORD_UDP.bin"), ("game", "ACTIVE_GAME_UDP.bin")):
            path = self.bin_dir / file_name
            item: Dict[str, Any] = {"path": str(path), "exists": path.is_file()}
            if path.is_file():
                item["sha256"] = _sha256(path)
                matches = [candidate["name"] for candidate in candidates if candidate["sha256"].lower() == item["sha256"].lower()]
                item["matching_fake"] = matches[0] if matches else None
            else:
                item["sha256"] = None
                item["matching_fake"] = None
            result[key] = item
        return result

    def replace_active_fake(self, target: str, source: PathLike, confirmed: bool = False) -> Dict[str, Any]:
        """Replace an ACTIVE_*_UDP.bin from a selected non-active bin file.

        Confirmation is required because this replaces an executable input
        used by zapret.  The source must be a direct ``.bin`` child of ``bin``
        and cannot itself be an ACTIVE file.
        """
        self._confirmed(confirmed)
        target_name = target.strip().lower()
        targets = {
            "discord": "ACTIVE_DISCORD_UDP.bin",
            "active_discord_udp": "ACTIVE_DISCORD_UDP.bin",
            "active_discord_udp.bin": "ACTIVE_DISCORD_UDP.bin",
            "game": "ACTIVE_GAME_UDP.bin",
            "active_game_udp": "ACTIVE_GAME_UDP.bin",
            "active_game_udp.bin": "ACTIVE_GAME_UDP.bin",
        }
        if target_name not in targets:
            raise ValueError("Target must identify Discord UDP or Game UDP")
        source_path = Path(source)
        if not source_path.is_absolute():
            source_path = self.bin_dir / source_path
        source_path = source_path.resolve()
        bin_root = self.bin_dir.resolve()
        if source_path.parent != bin_root or source_path.suffix.lower() != ".bin":
            raise ValueError("Source must be a .bin file directly inside the zapret bin directory")
        if source_path.name.upper().startswith("ACTIVE_"):
            raise ValueError("Source cannot be an ACTIVE_* file")
        if not source_path.is_file():
            raise FileNotFoundError(source_path)
        destination = self.bin_dir / targets[target_name]
        _atomic_copy(source_path, destination)
        return {
            "target": targets[target_name],
            "target_path": str(destination),
            "source_path": str(source_path),
            "sha256": _sha256(destination),
        }

    # ------------------------------------------------------------------
    # Windows service status and process status

    @staticmethod
    def _open_scm(desired_access: int):
        _require_windows()
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        advapi.OpenSCManagerW.restype = wintypes.HANDLE
        handle = advapi.OpenSCManagerW(None, None, desired_access)
        if not handle:
            raise _last_error("OpenSCManager failed")
        return advapi, handle

    @staticmethod
    def _close_handle(handle: int) -> None:
        if handle:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            kernel.CloseHandle(handle)

    def get_service_status(self, name: str = "zapret") -> Dict[str, Any]:
        """Query a service through OpenService/QueryServiceStatusEx."""
        if os.name != "nt":
            return {"name": name, "exists": False, "available": False, "error": "Windows only"}
        advapi, scm = self._open_scm(0x0001)  # SC_MANAGER_CONNECT
        service = None
        try:
            advapi.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
            advapi.OpenServiceW.restype = wintypes.HANDLE
            service = advapi.OpenServiceW(scm, name, 0x0004)  # SERVICE_QUERY_STATUS
            if not service:
                error = ctypes.get_last_error()
                if error == 1060:  # ERROR_SERVICE_DOES_NOT_EXIST
                    return {"name": name, "exists": False, "available": True}
                raise _last_error(f"OpenService failed for {name}")
            status = SERVICE_STATUS_PROCESS()
            advapi.QueryServiceStatusEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(SERVICE_STATUS_PROCESS), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            advapi.QueryServiceStatusEx.restype = wintypes.BOOL
            needed = wintypes.DWORD()
            if not advapi.QueryServiceStatusEx(service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
                raise _last_error(f"QueryServiceStatusEx failed for {name}")
            state = SERVICE_STATES.get(status.dwCurrentState, str(status.dwCurrentState))
            return {
                "name": name,
                "exists": True,
                "available": True,
                "state": state,
                "state_code": status.dwCurrentState,
                "running": status.dwCurrentState == 0x00000004,
                "pid": status.dwProcessId,
            }
        finally:
            if service:
                self._close_handle(service)
            self._close_handle(scm)

    def start_service(self, name: str = "WinDivert", confirmed: bool = False) -> Dict[str, Any]:
        """Start an existing Windows service without changing its configuration."""
        self._confirmed(confirmed)
        _require_windows()
        advapi, scm = self._open_scm(0x0001)  # SC_MANAGER_CONNECT
        service = None
        try:
            advapi.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
            advapi.OpenServiceW.restype = wintypes.HANDLE
            service = advapi.OpenServiceW(scm, name, 0x0004 | 0x0010)  # QUERY_STATUS | START
            if not service:
                error = ctypes.get_last_error()
                if error == 1060:
                    return {"name": name, "exists": False, "started": False}
                raise _last_error(f"OpenService failed for {name}")
            status = SERVICE_STATUS_PROCESS()
            advapi.QueryServiceStatusEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(SERVICE_STATUS_PROCESS), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            advapi.QueryServiceStatusEx.restype = wintypes.BOOL
            needed = wintypes.DWORD()
            if not advapi.QueryServiceStatusEx(service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
                raise _last_error(f"QueryServiceStatusEx failed for {name}")
            if status.dwCurrentState == 0x00000004:
                return {"name": name, "exists": True, "started": False, "running": True}
            advapi.StartServiceW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.LPCWSTR)]
            advapi.StartServiceW.restype = wintypes.BOOL
            if not advapi.StartServiceW(service, 0, None):
                error = ctypes.get_last_error()
                if error != 1056:  # already running
                    raise _last_error(f"StartService failed for {name}")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if not advapi.QueryServiceStatusEx(service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
                    raise _last_error(f"QueryServiceStatusEx failed for {name}")
                if status.dwCurrentState == 0x00000004:
                    return {"name": name, "exists": True, "started": True, "running": True}
                time.sleep(0.1)
            raise ServiceManagerError(f"Timed out starting {name}")
        finally:
            if service:
                self._close_handle(service)
            self._close_handle(scm)

    def stop_service(self, name: str = "WinDivert", confirmed: bool = False) -> Dict[str, Any]:
        """Stop an existing service through the Windows SCM API."""
        self._confirmed(confirmed)
        _require_windows()
        advapi, scm = self._open_scm(0x0001)
        service = None
        try:
            advapi.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
            advapi.OpenServiceW.restype = wintypes.HANDLE
            service = advapi.OpenServiceW(scm, name, 0x0004 | 0x0020)
            if not service:
                error = ctypes.get_last_error()
                if error == 1060:
                    return {"name": name, "exists": False, "stopped": False}
                raise _last_error(f"OpenService failed for {name}")
            status = SERVICE_STATUS_PROCESS()
            advapi.QueryServiceStatusEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(SERVICE_STATUS_PROCESS), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            advapi.QueryServiceStatusEx.restype = wintypes.BOOL
            needed = wintypes.DWORD()
            if not advapi.QueryServiceStatusEx(service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
                raise _last_error(f"QueryServiceStatusEx failed for {name}")
            if status.dwCurrentState != 0x00000004:
                return {"name": name, "exists": True, "stopped": True, "running": False}
            advapi.ControlService.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(SERVICE_STATUS_PROCESS)]
            advapi.ControlService.restype = wintypes.BOOL
            if not advapi.ControlService(service, 0x00000001, ctypes.byref(status)):
                error = ctypes.get_last_error()
                if error not in (1062, 1061):
                    raise _last_error(f"Could not stop {name}")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if not advapi.QueryServiceStatusEx(service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
                    raise _last_error(f"Could not query stopped state for {name}")
                if status.dwCurrentState == 0x00000001:
                    return {"name": name, "exists": True, "stopped": True, "running": False}
                time.sleep(0.1)
            raise ServiceManagerError(f"Timed out stopping {name}")
        finally:
            if service:
                self._close_handle(service)
            self._close_handle(scm)

    def restart_service(self, name: str = "WinDivert", confirmed: bool = False) -> Dict[str, Any]:
        self._confirmed(confirmed)
        stopped = self.stop_service(name, confirmed=True)
        if stopped.get("exists") and not stopped.get("stopped", False):
            raise ServiceManagerError(f"Could not stop {name}")
        started = self.start_service(name, confirmed=True)
        return {"name": name, "stopped": stopped, "started": started, "service": self.get_service_status(name)}

    def set_service_start_type(self, name: str, start_type: str, confirmed: bool = False) -> Dict[str, Any]:
        """Set automatic, manual or disabled startup without using sc.exe."""
        self._confirmed(confirmed)
        _require_windows()
        values = {"auto": 0x00000002, "automatic": 0x00000002, "manual": 0x00000003, "disabled": 0x00000004}
        key = str(start_type).strip().lower()
        if key not in values:
            raise ValueError("start_type must be auto, manual or disabled")
        advapi, scm = self._open_scm(0x0001)
        service = None
        try:
            advapi.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
            advapi.OpenServiceW.restype = wintypes.HANDLE
            service = advapi.OpenServiceW(scm, name, 0x0004 | 0x0002)
            if not service:
                error = ctypes.get_last_error()
                if error == 1060:
                    return {"name": name, "exists": False, "changed": False}
                raise _last_error(f"OpenService failed for {name}")
            advapi.ChangeServiceConfigW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPDWORD,
                wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
            ]
            advapi.ChangeServiceConfigW.restype = wintypes.BOOL
            if not advapi.ChangeServiceConfigW(
                service, 0xFFFFFFFF, values[key], 0xFFFFFFFF,
                None, None, None, None, None, None, None,
            ):
                raise _last_error(f"ChangeServiceConfig failed for {name}")
            return {"name": name, "exists": True, "changed": True, "start_type": key}
        finally:
            if service:
                self._close_handle(service)
            self._close_handle(scm)

    def get_services_status(self) -> Dict[str, Dict[str, Any]]:
        return {name: self.get_service_status(name) for name in ("zapret", "WinDivert", "WinDivert14", "BFE")}

    def get_winws_processes(self) -> List[Dict[str, Any]]:
        """Enumerate winws.exe/winws2.exe with Toolhelp, without tasklist."""
        if os.name != "nt":
            return []
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if snapshot == wintypes.HANDLE(-1).value or not snapshot:
            raise _last_error("CreateToolhelp32Snapshot failed")
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel.Process32FirstW.restype = wintypes.BOOL
        kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel.Process32NextW.restype = wintypes.BOOL
        result: List[Dict[str, Any]] = []
        try:
            if not kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
                raise _last_error("Process32FirstW failed")
            while True:
                name = entry.szExeFile
                if name.lower() in ("winws.exe", "winws2.exe"):
                    result.append({"name": name, "pid": entry.th32ProcessID})
                if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
        finally:
            self._close_handle(snapshot)
        return result

    def get_installed_strategy(self) -> Optional[str]:
        if os.name != "nt":
            return None
        import winreg

        key_path = r"System\CurrentControlSet\Services\zapret"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                value, _ = winreg.QueryValueEx(key, "zapret-discord-youtube")
                return str(value)
        except (FileNotFoundError, OSError):
            return None

    def get_status(self) -> Dict[str, Any]:
        """Return a JSON-friendly snapshot of services and winws processes."""
        processes = self.get_winws_processes()
        services = self.get_services_status()
        return {
            "windows": os.name == "nt",
            "root": str(self.root),
            "services": services,
            "winws_processes": processes,
            "winws_running": bool(processes),
            "windivert64_sys_exists": (self.bin_dir / "WinDivert64.sys").is_file(),
            "installed_strategy": self.get_installed_strategy(),
            "app_version": APP_VERSION,
            "local_version": self.get_local_version(),
            "zapret_version": self.get_local_version(),
            "app_repository": APP_REPOSITORY,
            "upstream_repository": UPSTREAM_REPOSITORY,
        }

    # ------------------------------------------------------------------
    # Strategy parsing and Win32 service installation/removal

    def list_strategies(self) -> List[Dict[str, str]]:
        """List selectable strategy batch files without executing them."""
        if not self.root.is_dir():
            return []
        strategies = [
            path for path in self.root.glob("*.bat")
            if path.is_file() and not path.name.lower().startswith("service")
        ]
        strategies.sort(key=lambda path: _natural_key(path.name))
        return [{"name": path.name, "path": str(path)} for path in strategies]

    def _parse_strategy_arguments(self, strategy: Path) -> str:
        """Extract winws2 arguments using service.bat's placeholder rules."""
        try:
            lines = strategy.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError as exc:
            raise ServiceManagerError(f"Could not read strategy {strategy}: {exc}") from exc
        args_line: Optional[str] = None
        index = 0
        while index < len(lines):
            line = lines[index]
            # The batch file recognizes a start line containing winws2.exe and
            # takes everything following that executable name.
            match = re.search(r"(?i)\bstart\b.*?winws2\.exe(.*)$", line)
            if match:
                tail = match.group(1).strip()
                # The quote immediately after winws2.exe is the closing quote
                # of the executable, not part of its argument list.
                if tail.startswith('"'):
                    tail = tail[1:].lstrip()
                parts = [tail]
                # for /f skips blank lines.  Continue through every non-blank
                # line ending in a batch line-continuation caret.
                while parts[-1].rstrip().endswith("^"):
                    parts[-1] = parts[-1].rstrip()[:-1].rstrip()
                    next_index = index + 1
                    while next_index < len(lines) and not lines[next_index].strip():
                        next_index += 1
                    if next_index >= len(lines):
                        break
                    index = next_index
                    parts.append(lines[index].strip())
                args_line = " ".join(part for part in parts if part).strip()
                break
            index += 1
        if args_line is None:
            raise ServiceManagerError(f"Could not find a winws2 start command in {strategy.name}")

        game = self.get_game_filter_status()
        youtube = self.get_youtube_ws_status()
        replacements = {
            "BIN": ".\\",
            "LISTS": "..\\lists\\",
            "LUA": "..\\lua\\",
            "GameFilter": game["game_filter"],
            "GameFilterTCP": game["game_filter_tcp"],
            "GameFilterUDP": game["game_filter_udp"],
            "YoutubeWSOptions": youtube["options"],
            "YoutubeWSProfile": youtube["profile"],
        }
        # In a batch file %%name%% denotes the literal %name% placeholder;
        # accept both spellings so this also works with extracted strategies.
        for name, value in replacements.items():
            args_line = args_line.replace(f"%%{name}%%", value)
            args_line = args_line.replace(f"%{name}%", value)
        return ("--chdir " + args_line).strip()

    @staticmethod
    def _set_service_description(advapi: Any, service: int, description: str) -> None:
        class SERVICE_DESCRIPTIONW(ctypes.Structure):
            _fields_ = [("lpDescription", wintypes.LPWSTR)]

        advapi.ChangeServiceConfig2W.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
        advapi.ChangeServiceConfig2W.restype = wintypes.BOOL
        info = SERVICE_DESCRIPTIONW(description)
        if not advapi.ChangeServiceConfig2W(service, 1, ctypes.byref(info)):  # SERVICE_CONFIG_DESCRIPTION
            raise _last_error("ChangeServiceConfig2W failed")

    def _set_installed_strategy(self, strategy_name: str) -> None:
        import winreg

        key_path = r"System\CurrentControlSet\Services\zapret"
        with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            winreg.SetValueEx(key, "zapret-discord-youtube", 0, winreg.REG_SZ, strategy_name)

    def install_service_argv(
        self,
        strategy_name: str,
        arguments: Sequence[str],
        executable: Optional[PathLike] = None,
        confirmed: bool = False,
    ) -> Dict[str, Any]:
        """Install a service from already-rendered argv, never from a batch file."""
        self._confirmed(confirmed)
        _require_windows()
        executable_path = Path(executable) if executable is not None else self.bin_dir / "winws2.exe"
        if not executable_path.is_file():
            raise FileNotFoundError(executable_path)
        if self.get_service_status("zapret").get("exists"):
            raise ServiceManagerError("The zapret service is already installed; remove it explicitly first")
        command_line = subprocess.list2cmdline(
            [str(executable_path), "--chdir", *[str(arg) for arg in arguments]]
        )
        advapi, scm = self._open_scm(0x0002)  # SC_MANAGER_CREATE_SERVICE
        service = None
        try:
            advapi.CreateServiceW.argtypes = [
                wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
                wintypes.LPCWSTR, wintypes.LPDWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                wintypes.LPCWSTR, wintypes.LPCWSTR,
            ]
            advapi.CreateServiceW.restype = wintypes.HANDLE
            service = advapi.CreateServiceW(
                scm, "zapret", "zapret", 0x000F01FF,
                0x00000010, 0x00000002, 0x00000001, command_line,
                None, None, None, None, None, None, None,
            )
            if not service:
                raise _last_error("CreateServiceW failed for zapret")
            self._set_service_description(advapi, service, "Zapret DPI bypass software")
            self._set_installed_strategy(str(strategy_name))
            advapi.StartServiceW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.LPCWSTR)]
            advapi.StartServiceW.restype = wintypes.BOOL
            if not advapi.StartServiceW(service, 0, None):
                raise _last_error("Service was created but StartServiceW failed")
            return {
                "installed": True,
                "started": True,
                "service": self.get_service_status("zapret"),
                "strategy": str(strategy_name),
                "command_line": command_line,
            }
        finally:
            if service:
                self._close_handle(service)
            self._close_handle(scm)

    def install_service(self, strategy: PathLike, confirmed: bool = False) -> Dict[str, Any]:
        """Install and start the ``zapret`` service from a selected strategy.

        The strategy file is parsed, never run.  ``confirmed=True`` and
        administrator privileges are required.  An already installed service
        is not silently removed; call :meth:`remove_service` explicitly first.
        """
        self._confirmed(confirmed)
        _require_windows()
        strategy_path = Path(strategy)
        if not strategy_path.is_absolute():
            strategy_path = self.root / strategy_path
        strategy_path = strategy_path.resolve()
        if strategy_path.parent != self.root.resolve() or strategy_path.suffix.lower() != ".bat":
            raise ValueError("Strategy must be a .bat file directly inside the zapret root")
        if not strategy_path.is_file():
            raise FileNotFoundError(strategy_path)
        executable = self.bin_dir / "winws2.exe"
        if not executable.is_file():
            raise FileNotFoundError(executable)
        if self.get_service_status("zapret").get("exists"):
            raise ServiceManagerError("The zapret service is already installed; remove it explicitly first")
        arguments = self._parse_strategy_arguments(strategy_path)
        binary_path = f'"{executable}" {arguments}'

        advapi, scm = self._open_scm(0x0002)  # SC_MANAGER_CREATE_SERVICE
        service = None
        try:
            advapi.CreateServiceW.argtypes = [
                wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
                wintypes.LPCWSTR, wintypes.LPDWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                wintypes.LPCWSTR, wintypes.LPCWSTR,
            ]
            advapi.CreateServiceW.restype = wintypes.HANDLE
            service = advapi.CreateServiceW(
                scm, "zapret", "zapret", 0x000F01FF,  # SERVICE_ALL_ACCESS
                0x00000010,  # SERVICE_WIN32_OWN_PROCESS
                0x00000002,  # SERVICE_AUTO_START
                0x00000001,  # SERVICE_ERROR_NORMAL
                binary_path, None, None, None, None, None, None,
            )
            if not service:
                raise _last_error("CreateServiceW failed for zapret")
            self._set_service_description(advapi, service, "Zapret DPI bypass software")
            self._set_installed_strategy(strategy_path.stem)
            advapi.StartServiceW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.LPCWSTR)]
            advapi.StartServiceW.restype = wintypes.BOOL
            if not advapi.StartServiceW(service, 0, None):
                raise _last_error("Service was created but StartServiceW failed")
            return {"installed": True, "started": True, "service": self.get_service_status("zapret"), "strategy": strategy_path.name}
        finally:
            if service:
                self._close_handle(service)
            self._close_handle(scm)

    def _remove_service_impl(self, name: str) -> Dict[str, Any]:
        advapi, scm = self._open_scm(0x0001)
        service = None
        try:
            advapi.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
            advapi.OpenServiceW.restype = wintypes.HANDLE
            # SERVICE_QUERY_STATUS | SERVICE_STOP | SERVICE_DELETE
            service = advapi.OpenServiceW(scm, name, 0x0004 | 0x0020 | 0x00010000)
            if not service:
                error = ctypes.get_last_error()
                if error == 1060:
                    return {"name": name, "existed": False, "removed": False}
                raise _last_error(f"OpenService failed for {name}")
            status = SERVICE_STATUS_PROCESS()
            advapi.QueryServiceStatusEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(SERVICE_STATUS_PROCESS), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            advapi.QueryServiceStatusEx.restype = wintypes.BOOL
            needed = wintypes.DWORD()
            if not advapi.QueryServiceStatusEx(service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
                raise _last_error(f"QueryServiceStatusEx failed for {name}")
            if status.dwCurrentState == 0x00000004:
                advapi.ControlService.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(SERVICE_STATUS_PROCESS)]
                advapi.ControlService.restype = wintypes.BOOL
                if not advapi.ControlService(service, 0x00000001, ctypes.byref(status)):  # SERVICE_CONTROL_STOP
                    raise _last_error(f"Could not stop {name}")
                deadline = time.monotonic() + 15
                while status.dwCurrentState != 0x00000001 and time.monotonic() < deadline:
                    time.sleep(0.1)
                    if not advapi.QueryServiceStatusEx(service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
                        raise _last_error(f"Could not query stopped state for {name}")
                if status.dwCurrentState != 0x00000001:
                    raise ServiceManagerError(f"Timed out stopping {name}")
            advapi.DeleteService.argtypes = [wintypes.HANDLE]
            advapi.DeleteService.restype = wintypes.BOOL
            if not advapi.DeleteService(service):
                raise _last_error(f"DeleteService failed for {name}")
            return {"name": name, "existed": True, "removed": True}
        finally:
            if service:
                self._close_handle(service)
            self._close_handle(scm)

    def remove_service(self, name: str = "zapret", confirmed: bool = False) -> Dict[str, Any]:
        """Stop and delete one Windows service; requires ``confirmed=True``."""
        self._confirmed(confirmed)
        _require_windows()
        if not name or "\x00" in name:
            raise ValueError("Invalid service name")
        return self._remove_service_impl(name)

    def _terminate_process(self, pid: int) -> bool:
        _require_windows()
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        if not handle:
            return False
        try:
            kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.TerminateProcess.restype = wintypes.BOOL
            return bool(kernel.TerminateProcess(handle, 1))
        finally:
            self._close_handle(handle)

    def remove_services(self, confirmed: bool = False) -> Dict[str, Any]:
        """Remove zapret/WinDivert services and stop winws processes.

        This is the explicit equivalent of the batch file's Remove Services
        action.  It never invokes ``net``, ``sc``, ``taskkill``, cmd.exe, or a
        batch file.
        """
        self._confirmed(confirmed)
        _require_windows()
        results = [self._remove_service_impl(name) for name in ("zapret", "WinDivert", "WinDivert14")]
        terminated: List[Dict[str, Any]] = []
        for process in self.get_winws_processes():
            terminated.append({**process, "terminated": self._terminate_process(process["pid"])})
        return {"services": results, "processes": terminated}

    # ------------------------------------------------------------------
    # Read-only diagnostics

    def _enumerate_services(self) -> List[Dict[str, Any]]:
        if os.name != "nt":
            return []
        advapi, scm = self._open_scm(0x0004)  # SC_MANAGER_ENUMERATE_SERVICE
        try:
            advapi.EnumServicesStatusExW.argtypes = [
                wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, wintypes.DWORD,
                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR,
            ]
            advapi.EnumServicesStatusExW.restype = wintypes.BOOL
            size = 64 * 1024
            while True:
                buffer = ctypes.create_string_buffer(size)
                needed = wintypes.DWORD()
                count = wintypes.DWORD()
                resume = wintypes.DWORD(0)
                ok = advapi.EnumServicesStatusExW(
                    scm, 0, 0x00000030, 0x00000003, buffer, size,
                    ctypes.byref(needed), ctypes.byref(count), ctypes.byref(resume), None,
                )
                if ok:
                    break
                error = ctypes.get_last_error()
                if error != 234 or needed.value <= size:  # ERROR_MORE_DATA
                    raise _last_error("EnumServicesStatusExW failed")
                size = needed.value
            result: List[Dict[str, Any]] = []
            offset = 0
            for _ in range(count.value):
                if offset + ctypes.sizeof(ENUM_SERVICE_STATUS_PROCESSW) > needed.value and needed.value:
                    break
                entry = ctypes.cast(
                    ctypes.addressof(buffer) + offset, ctypes.POINTER(ENUM_SERVICE_STATUS_PROCESSW)
                ).contents
                state = SERVICE_STATES.get(entry.ServiceStatusProcess.dwCurrentState, str(entry.ServiceStatusProcess.dwCurrentState))
                result.append({
                    "name": entry.lpServiceName,
                    "display_name": entry.lpDisplayName,
                    "state": state,
                    "pid": entry.ServiceStatusProcess.dwProcessId,
                })
                offset += ctypes.sizeof(ENUM_SERVICE_STATUS_PROCESSW)
            return result
        finally:
            self._close_handle(scm)

    @staticmethod
    def _registry_value(root: Any, key_path: str, value_name: str) -> Any:
        import winreg

        try:
            with winreg.OpenKey(root, key_path) as key:
                value, _ = winreg.QueryValueEx(key, value_name)
                return value
        except (FileNotFoundError, OSError):
            return None

    def _tcp_timestamps(self) -> Dict[str, Any]:
        if os.name != "nt":
            return {"available": False, "enabled": None}
        import locale
        import subprocess

        try:
            completed = subprocess.run(
                ["netsh.exe", "interface", "tcp", "show", "global"],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output = completed.stdout.decode(locale.getpreferredencoding(False), errors="replace")
            if completed.returncode != 0:
                return {"available": True, "enabled": None, "error": "netsh returned an error"}
            # The English netsh output contains "Timestamp ... Enabled"; the
            # regular expression also tolerates spacing between the words.
            match = re.search(r"timestamps?\s+.*?enabled", output, re.IGNORECASE | re.DOTALL)
            if not match:
                match = re.search(r"timestamps?[^\r\n]*enabled", output, re.IGNORECASE)
            enabled = bool(match and re.search(r"enabled", match.group(0), re.IGNORECASE))
            return {"available": True, "enabled": enabled, "raw": output}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"available": True, "enabled": None, "error": str(exc)}

    def _hosts_diagnostics(self) -> Dict[str, Any]:
        try:
            text = self.hosts_file.read_text(encoding="utf-8-sig", errors="replace")
            return {
                "path": str(self.hosts_file),
                "exists": True,
                "youtube_entries": bool(re.search(r"youtube\.com|youtu\.be", text, re.IGNORECASE)),
            }
        except FileNotFoundError:
            return {"path": str(self.hosts_file), "exists": False, "youtube_entries": False}
        except OSError as exc:
            return {"path": str(self.hosts_file), "exists": False, "error": str(exc)}

    def run_diagnostics(self) -> Dict[str, Any]:
        """Collect diagnostics without changing services, registry, or files."""
        windows = os.name == "nt"
        services = self.get_services_status() if windows else {}
        all_services = self._enumerate_services() if windows else []
        conflicts: List[Dict[str, str]] = []
        for service in all_services:
            name = service["name"] or ""
            display = service["display_name"] or ""
            haystack = (name + " " + display).lower()
            category = None
            if "killer" in haystack:
                category = "Killer"
            elif "intel" in haystack and "connectivity" in haystack and "network" in haystack:
                category = "Intel Connectivity Network"
            elif "tracsrvwrapper" in haystack or "epwd" in haystack:
                category = "Check Point"
            elif "smartbyte" in haystack:
                category = "SmartByte"
            elif "vpn" in haystack and "happ" in haystack:
                category = "VPN"
            if category:
                conflicts.append({"category": category, **service})
        bypass_names = ("GoodbyeDPI", "discordfix_zapret", "winws1", "winws2")
        bypass_conflicts = []
        if windows:
            for name in bypass_names:
                status = self.get_service_status(name)
                if status.get("exists"):
                    bypass_conflicts.append(status)
        processes = self.get_winws_processes() if windows else []
        adguard_running = False
        if windows:
            # Toolhelp is reused for the one additional process check without
            # invoking tasklist or a shell.
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
            if snapshot and snapshot != wintypes.HANDLE(-1).value:
                entry = PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(entry)
                kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
                kernel.Process32FirstW.restype = wintypes.BOOL
                kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
                kernel.Process32NextW.restype = wintypes.BOOL
                try:
                    if kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
                        while True:
                            if entry.szExeFile.lower() == "adguardsvc.exe":
                                adguard_running = True
                                break
                            if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                                break
                finally:
                    self._close_handle(snapshot)

        proxy_enabled = None
        proxy_server = None
        if windows:
            import winreg

            proxy_key = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
            proxy_enabled = self._registry_value(winreg.HKEY_CURRENT_USER, proxy_key, "ProxyEnable")
            proxy_server = self._registry_value(winreg.HKEY_CURRENT_USER, proxy_key, "ProxyServer")

        path_text = str(self.root)
        onedrive_vars = [os.environ.get(name, "") for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
        onedrive = any(folder and folder.lower() in path_text.lower() for folder in onedrive_vars)
        windivert_status = services.get("WinDivert", {}) if windows else {}
        return {
            "windows": windows,
            "root": path_text,
            "cyrillic_path": bool(re.search(r"[\u0400-\u04ff]", path_text)),
            "onedrive_path": onedrive,
            "services": services,
            "bfe_running": bool(services.get("BFE", {}).get("running", False)),
            "proxy": {"enabled": proxy_enabled, "server": proxy_server},
            "tcp_timestamps": self._tcp_timestamps(),
            "hosts": self._hosts_diagnostics(),
            "conflicting_services": conflicts,
            "conflicting_bypass_services": bypass_conflicts,
            "adguard_running": adguard_running,
            "winws_processes": processes,
            "windivert": {
                "service": windivert_status,
                "sys_exists": (self.bin_dir / "WinDivert64.sys").is_file(),
                "dll_exists": (self.bin_dir / "WinDivert.dll").is_file(),
                "active_without_winws": bool(windivert_status.get("running")) and not processes,
            },
            "read_only": True,
        }

    get_diagnostics = run_diagnostics

    def set_tcp_timestamps(self, enabled: bool = True, confirmed: bool = False) -> Dict[str, Any]:
        """Explicitly change the Windows global TCP timestamp setting."""
        self._confirmed(confirmed)
        _require_windows()
        value = "enabled" if enabled else "disabled"
        completed = subprocess.run(
            ["netsh.exe", "interface", "tcp", "set", "global", f"timestamps={value}"],
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            raise ServiceManagerError(completed.stdout.decode(errors="replace") or completed.stderr.decode(errors="replace"))
        return self._tcp_timestamps()

    def install_hosts_data(self, data: Optional[bytes] = None, confirmed: bool = False) -> Dict[str, Any]:
        """Install downloaded hosts data after creating a local backup."""
        self._confirmed(confirmed)
        _require_windows()
        if data is None:
            data = self.fetch_hosts_data()
        if not data:
            raise ValueError("Hosts data is empty")
        self.hosts_file.parent.mkdir(parents=True, exist_ok=True)
        backup = self.hosts_file.with_name(self.hosts_file.name + ".zapretguard-backup")
        if self.hosts_file.exists():
            shutil.copy2(self.hosts_file, backup)
        _atomic_write_bytes(self.hosts_file, bytes(data))
        return {"installed": True, "hosts_path": str(self.hosts_file), "backup_path": str(backup), "bytes_written": len(data)}

    def terminate_processes_by_name(self, names: Iterable[str], confirmed: bool = False) -> Dict[str, Any]:
        """Terminate only explicitly named processes through Toolhelp/Win32."""
        self._confirmed(confirmed)
        _require_windows()
        allowed = {name.lower() for name in names}
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snapshot or snapshot == wintypes.HANDLE(-1).value:
            raise _last_error("CreateToolhelp32Snapshot failed")
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel.Process32FirstW.restype = wintypes.BOOL
        kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel.Process32NextW.restype = wintypes.BOOL
        terminated: List[Dict[str, Any]] = []
        try:
            if kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
                while True:
                    name = entry.szExeFile
                    if name.lower() in allowed:
                        terminated.append({"name": name, "pid": entry.th32ProcessID, "terminated": self._terminate_process(entry.th32ProcessID)})
                    if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                        break
        finally:
            self._close_handle(snapshot)
        return {"processes": terminated}

    def run_standard_tests(self, targets: Optional[Iterable[str]] = None, timeout: float = 8.0) -> Dict[str, Any]:
        """Run non-destructive HTTP connectivity checks without changing zapret state."""
        if targets is None:
            targets = ("https://www.youtube.com/", "https://discord.com/")
        results: List[Dict[str, Any]] = []
        for target in targets:
            item: Dict[str, Any] = {"url": target}
            try:
                request = urllib.request.Request(
                    target,
                    headers={"User-Agent": "ZapretGuard/1.0", "Range": "bytes=0-0"},
                )
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    item.update({"status": response.status, "final_url": response.geturl()})
                    response.read(1)
            except urllib.error.HTTPError as exc:
                item.update({"status": exc.code, "note": "HTTP response received"})
            except Exception as exc:
                item.update({"error": str(exc)})
            results.append(item)
        return {"tests": results, "changed_zapret_state": False}

    def run_dpi_tests(self, targets: Optional[Iterable[str]] = None, timeout: float = 5.0) -> Dict[str, Any]:
        """Run the endpoint checks from utils/targets.txt without changing state."""
        if targets is None:
            targets = []
            target_file = self.utils_dir / "targets.txt"
            if target_file.is_file():
                for raw_line in target_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                    match = re.match(r"^\s*\w+\s*=\s*[\"']([^\"']+)[\"']\s*$", raw_line)
                    if match:
                        targets.append(match.group(1))
            if not targets:
                targets = ("https://www.youtube.com/", "https://discord.com/")
        results: List[Dict[str, Any]] = []
        for target in targets:
            target = str(target).strip()
            item: Dict[str, Any] = {"target": target}
            try:
                if target.startswith("PING:"):
                    host = target[5:].strip()
                    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", host):
                        raise ValueError("Invalid ping host")
                    completed = subprocess.run(
                        ["ping.exe", "-n", "1", "-w", str(max(1, int(timeout * 1000))), host],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        timeout=timeout + 2,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    output = completed.stdout.decode("utf-8", errors="replace")
                    item.update({"status": completed.returncode, "output": output[-2000:]})
                else:
                    if not target.lower().startswith(("http://", "https://")):
                        raise ValueError("Only HTTP(S) and PING targets are supported")
                    request = urllib.request.Request(
                        target,
                        headers={"User-Agent": f"ZapretGuard/{APP_VERSION}", "Range": "bytes=0-0"},
                    )
                    with urllib.request.urlopen(request, timeout=timeout) as response:
                        item.update({"status": response.status, "final_url": response.geturl()})
                        response.read(1)
            except urllib.error.HTTPError as exc:
                item.update({"status": exc.code, "note": "HTTP response received"})
            except Exception as exc:
                item.update({"error": str(exc)})
            results.append(item)
        return {"tests": results, "changed_zapret_state": False}

    # ------------------------------------------------------------------
    # Discord cache deletion

    def clear_discord_cache(
        self,
        paths: Union[PathLike, Iterable[PathLike]],
        confirmed: bool = False,
        app_data: Optional[PathLike] = None,
    ) -> Dict[str, Any]:
        """Delete explicitly supplied Discord cache directories.

        ``paths`` must contain exact ``Cache``, ``Code Cache``, or ``GPUCache``
        directories directly below one of Discord's stable/PTB/Canary/
        Development roots in ``%APPDATA%``.  Relative paths are resolved below
        ``%APPDATA%``.  No Discord process is killed automatically.
        """
        self._confirmed(confirmed)
        if isinstance(paths, (str, os.PathLike)):
            paths = [paths]
        paths = list(paths)
        if not paths:
            raise ValueError("Explicit Discord cache paths are required")
        base_value = app_data if app_data is not None else os.environ.get("APPDATA")
        if not base_value:
            raise ServiceManagerError("APPDATA is not available; pass app_data explicitly")
        base = Path(base_value).resolve()
        allowed_roots = {
            (base / name).resolve()
            for name in ("discord", "discordptb", "discordcanary", "discorddevelopment")
        }
        allowed_names = {"cache", "code cache", "gpucache"}
        deleted: List[str] = []
        missing: List[str] = []
        errors: List[Dict[str, str]] = []
        for raw_path in paths:
            path = Path(raw_path)
            if not path.is_absolute():
                path = base / path
            path = path.resolve()
            if path.name.lower() not in allowed_names or path.parent not in allowed_roots:
                raise ValueError(f"Refusing non-Discord cache path: {path}")
            if not path.exists():
                missing.append(str(path))
                continue
            if not path.is_dir():
                errors.append({"path": str(path), "error": "Not a directory"})
                continue
            try:
                shutil.rmtree(path)
                deleted.append(str(path))
            except OSError as exc:
                errors.append({"path": str(path), "error": str(exc)})
        return {"deleted": deleted, "missing": missing, "errors": errors}


__all__ = [
    "ServiceManager",
    "ServiceManagerError",
    "ConfirmationRequired",
    "WindowsOnlyError",
    "LOCAL_VERSION",
    "APP_VERSION",
    "ZAPRET_VERSION",
    "YOUTUBE_WS_MODES",
    "GAME_FILTER_MODES",
    "IPSET_NONE_ENTRY",
]
