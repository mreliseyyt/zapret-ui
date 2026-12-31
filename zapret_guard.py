from __future__ import annotations

import atexit
import ctypes
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

import customtkinter as ctk
import pystray
from PIL import Image, ImageDraw

from advanced_ui import AdvancedFeatures, CatalogCore
from app_info import (
    APP_NAME,
    APP_DATA_NAME,
    APP_REPOSITORY,
    APP_VERSION,
    UPSTREAM_REPOSITORY,
    ZAPRET_VERSION,
    format_elapsed,
)
from global_hotkeys import GlobalHotkeys


APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR)).resolve()

PRESET_TITLES = {
    "standard": "Стандартная (YT + Discord)",
    "aggressive": "Агрессивная (если не грузит видео)",
    "discord": "Только Discord",
}
TITLE_TO_PRESET = {title: key for key, title in PRESET_TITLES.items()}

DEFAULT_DOMAIN_LIST = """# Domains for YouTube and Discord
youtube.com
youtu.be
googlevideo.com
discord.com
discordapp.com
discord.media
discord.gg
"""

YOUTUBE_FALLBACK_DOMAINS = (
    "youtube.com,youtu.be,youtube-nocookie.com,googlevideo.com,"
    "youtube.googleapis.com,youtubei.googleapis.com"
)
DISCORD_FALLBACK_DOMAINS = (
    "discord.com,discordapp.com,discordapp.net,discord.media,"
    "discord.gg,discord.app,discord.status"
)


class ZapretCore:
    """Paths and command-line presets for the winws kernel."""

    def __init__(self) -> None:
        self.resource_root = (
            APP_DIR if (APP_DIR / "bin").is_dir() else BUNDLE_DIR
        )
        self.executable = self._find_executable()
        self.domain_list = self._prepare_domain_list()
        self.lua_available = all(
            self.resource(Path("lua") / name).is_file()
            for name in ("blobs.lua", "zapret-lib.lua", "zapret-antidpi.lua")
        )

    def resource(self, relative: Path) -> Path:
        """Find a read-only resource next to the app or in a onefile bundle."""
        for root in (APP_DIR, BUNDLE_DIR):
            candidate = root / relative
            if candidate.exists():
                return candidate
        return APP_DIR / relative

    def _find_executable(self) -> Path:
        # winws2.exe is used by this project; winws.exe is supported too.
        for name in ("winws2.exe", "winws.exe"):
            candidate = self.resource(Path("bin") / name)
            if candidate.is_file():
                return candidate
        return APP_DIR / "bin" / "winws.exe"

    def _prepare_domain_list(self) -> Path:
        """Keep the editable list outside PyInstaller's temporary directory."""
        source = self.resource(Path("lists") / "list-general.txt")
        target = APP_DIR / "lists" / "list-general.txt"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                if source.is_file() and source != target:
                    shutil.copy2(source, target)
                else:
                    target.write_text(DEFAULT_DOMAIN_LIST, encoding="utf-8")
            return target
        except OSError:
            # This fallback is useful when the executable is in Program Files.
            local_root = Path(
                os.environ.get("LOCALAPPDATA", str(APP_DIR))
            ) / APP_DATA_NAME
            target = local_root / "lists" / "list-general.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                if source.is_file():
                    shutil.copy2(source, target)
                else:
                    target.write_text(DEFAULT_DOMAIN_LIST, encoding="utf-8")
            return target

    def _lua_arguments(self) -> list[str]:
        if not self.lua_available:
            return []
        return [
            f"--lua-init=@{self.resource(Path('lua') / name)}"
            for name in ("blobs.lua", "zapret-lib.lua", "zapret-antidpi.lua")
        ]

    def _google_list_arguments(self) -> list[str]:
        google_list = self.resource(Path("lists") / "list-google.txt")
        if google_list.is_file():
            return [f"--hostlist={google_list}"]
        return [f"--hostlist-domains={YOUTUBE_FALLBACK_DOMAINS}"]

    def _common_arguments(self) -> list[str]:
        args = [
            "--wf-tcp-out=80,443,2053,2083,2087,2096,8443",
            "--wf-udp-out=443,19294-19344,50000-50100",
        ]
        args.extend(self._lua_arguments())

        ipset_exclude = self.resource(Path("lists") / "ipset-exclude.txt")
        if ipset_exclude.is_file():
            args.extend(
                [
                    "--template=i",
                    f"--ipset-exclude={ipset_exclude}",
                    "--new",
                ]
            )

        host_exclude = self.resource(Path("lists") / "list-exclude.txt")
        if host_exclude.is_file():
            args.extend(
                [
                    "--template=h",
                    f"--hostlist-exclude={host_exclude}",
                    "--import=i",
                    "--new",
                ]
            )
        return args

    @staticmethod
    def _rule(args: list[str], name: str, *options: str) -> None:
        args.append(f"--name={name}")
        args.extend(options)
        args.append("--new")

    def _add_youtube_discord_rules(
        self, args: list[str], aggressive: bool = False
    ) -> None:
        general = str(self.domain_list)
        google = self._google_list_arguments()

        if aggressive:
            quic_desync = [
                "--lua-desync=fake:blob=quic_google2:repeats=4",
                "--lua-desync=fake:blob=quic_google3:repeats=1",
                "--lua-desync=send:repeats=1:dir=out",
            ]
            voice_desync = [
                "--lua-desync=fake:blob=ACTIVE_DISCORD:repeats=6",
                "--lua-desync=fake:blob=quic_google2:repeats=3",
            ]
            media_desync = [
                "--lua-desync=fake:blob=fake_default_tls:tls_mod=rnd,dupsid,sni=www.google.com:tcp_ts=-600000:ip_id=zero:repeats=5",
                "--lua-desync=fakedsplit:pos=1,sld+1,midsld+1:tcp_ts=-600000:nofake4:ip_id=zero:repeats=5",
            ]
            youtube_desync = [
                "--lua-desync=fake:blob=fake_default_tls:tls_mod=rnd,dupsid,sni=www.google.com:tcp_ts=-600000:ip_id=zero:repeats=6",
                "--lua-desync=fakedsplit:pos=1,sld+1,midsld+1:tcp_ts=-600000:seqovl=620:nofake4:ip_id=zero:repeats=5",
            ]
            domain_desync = [
                "--lua-desync=fake:blob=stun2:tcp_ts=-600000:repeats=6",
                "--lua-desync=fake:blob=tls_google2:tcp_ts=-600000:repeats=6",
                "--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6",
                "--lua-desync=fake:blob=tls_sferum:tcp_ts=-600000:repeats=6",
                "--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6",
            ]
        else:
            quic_desync = ["--lua-desync=fake:blob=quic_google:repeats=6"]
            voice_desync = ["--lua-desync=fake:blob=ACTIVE_DISCORD:repeats=6"]
            media_desync = [
                "--lua-desync=multisplit:pos=1:seqovl=681:seqovl_pattern=tls_google"
            ]
            youtube_desync = [
                "--lua-desync=multisplit:pos=1:seqovl=681:seqovl_pattern=tls_google:ip_id=zero"
            ]
            domain_desync = [
                "--lua-desync=multisplit:pos=1:seqovl=568:seqovl_pattern=tls_4pda"
            ]

        if not self.lua_available:
            quic_desync = []
            voice_desync = []
            media_desync = []
            youtube_desync = []
            domain_desync = []

        self._rule(
            args,
            "Domain QUIC",
            "--filter-udp=443",
            f"--hostlist={general}",
            *google,
            "--import=h",
            "--payload=quic_initial",
            *quic_desync,
        )
        self._rule(
            args,
            "Discord Voice",
            "--filter-udp=19294-19344,50000-50100",
            "--filter-l7=discord,stun",
            "--payload=discord_ip_discovery,stun",
            *voice_desync,
        )
        self._rule(
            args,
            "Discord Media",
            "--filter-tcp=2053,2083,2087,2096,8443",
            "--hostlist-domains=discord.media",
            "--payload=tls_client_hello",
            *media_desync,
        )
        self._rule(
            args,
            "Youtube",
            "--filter-tcp=443",
            *google,
            "--payload=tls_client_hello",
            *youtube_desync,
        )
        self._rule(
            args,
            "Domain TLS",
            "--filter-tcp=80,443",
            f"--hostlist={general}",
            "--import=h",
            "--payload=tls_client_hello,http_req",
            *domain_desync,
        )

    def _add_discord_only_rules(self, args: list[str]) -> None:
        voice_desync = (
            ["--lua-desync=fake:blob=ACTIVE_DISCORD:repeats=6"]
            if self.lua_available
            else []
        )
        media_desync = (
            [
                "--lua-desync=multisplit:pos=1:seqovl=681:seqovl_pattern=tls_google"
            ]
            if self.lua_available
            else []
        )
        tls_desync = (
            [
                "--lua-desync=multisplit:pos=1:seqovl=568:seqovl_pattern=tls_4pda"
            ]
            if self.lua_available
            else []
        )
        self._rule(
            args,
            "Discord Voice",
            "--filter-udp=19294-19344,50000-50100",
            "--filter-l7=discord,stun",
            "--payload=discord_ip_discovery,stun",
            *voice_desync,
        )
        self._rule(
            args,
            "Discord Media",
            "--filter-tcp=2053,2083,2087,2096,8443",
            "--hostlist-domains=discord.media",
            "--payload=tls_client_hello",
            *media_desync,
        )
        self._rule(
            args,
            "Discord TLS",
            "--filter-tcp=443",
            f"--hostlist-domains={DISCORD_FALLBACK_DOMAINS}",
            "--payload=tls_client_hello,http_req",
            *tls_desync,
        )

    def build_arguments(self, preset: str) -> list[str]:
        if preset not in PRESET_TITLES:
            raise ValueError(f"Unknown preset: {preset}")
        args = self._common_arguments()
        if preset == "discord":
            self._add_discord_only_rules(args)
        else:
            self._add_youtube_discord_rules(
                args, aggressive=preset == "aggressive"
            )
        return args


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class WindowsJob:
    """Job object for containment, with tree termination as a fallback."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectBasicLimitInformation = 2
    PROCESS_TERMINATE = 0x0001
    PROCESS_SET_QUOTA = 0x0100

    def __init__(self) -> None:
        self.handle = None
        self.kernel32 = None
        self.last_error = 0
        if os.name != "nt":
            return

        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.CreateJobObjectW.argtypes = [
            ctypes.c_void_p,
            wintypes.LPCWSTR,
        ]
        self.kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        self.kernel32.SetInformationJobObject.restype = wintypes.BOOL
        self.kernel32.OpenProcess.argtypes = [
            ctypes.c_uint32,
            wintypes.BOOL,
            ctypes.c_uint32,
        ]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        self.kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.restype = wintypes.BOOL

        self.handle = self.kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            self.last_error = ctypes.get_last_error()
            return
        info = _JobObjectBasicLimitInformation()
        info.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.kernel32.SetInformationJobObject(
            self.handle,
            self.JobObjectBasicLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            # Some Windows builds reject this optional flag. Keep a valid job
            # handle and rely on explicit descendant termination instead.
            self.last_error = ctypes.get_last_error()
            info.LimitFlags = 0
            if self.kernel32.SetInformationJobObject(
                self.handle,
                self.JobObjectBasicLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                self.last_error = 0

    def assign(self, pid: int) -> bool:
        if not self.handle or not self.kernel32:
            return False
        process_handle = self.kernel32.OpenProcess(
            self.PROCESS_SET_QUOTA | self.PROCESS_TERMINATE, False, pid
        )
        if not process_handle:
            self.last_error = ctypes.get_last_error()
            return False
        try:
            assigned = bool(
                self.kernel32.AssignProcessToJobObject(
                    self.handle, process_handle
                )
            )
            if not assigned:
                self.last_error = ctypes.get_last_error()
            return assigned
        finally:
            self.kernel32.CloseHandle(process_handle)

    def close(self) -> None:
        if self.handle and self.kernel32:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None


class _ThreadEntry32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


def resume_process(pid: int) -> bool:
    """Resume the primary thread of a process created with CREATE_SUSPENDED."""
    if os.name != "nt":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return False
    entry = _ThreadEntry32()
    entry.dwSize = ctypes.sizeof(entry)
    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
    kernel32.Thread32First.restype = wintypes.BOOL
    kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
    kernel32.Thread32Next.restype = wintypes.BOOL
    thread_id = None
    try:
        if not kernel32.Thread32First(snapshot, ctypes.byref(entry)):
            return False
        while True:
            if entry.th32OwnerProcessID == pid:
                thread_id = entry.th32ThreadID
                break
            if not kernel32.Thread32Next(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(snapshot)
    if thread_id is None:
        return False
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE
    thread = kernel32.OpenThread(0x0002, False, thread_id)  # THREAD_SUSPEND_RESUME
    if not thread:
        return False
    try:
        kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel32.ResumeThread.restype = wintypes.DWORD
        return kernel32.ResumeThread(thread) != 0xFFFFFFFF
    finally:
        kernel32.CloseHandle(thread)


def terminate_process_tree(pid: int) -> list[int]:
    """Best-effort descendant termination when Job Object assignment fails."""
    if os.name != "nt":
        return []
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return []
    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]
    entry = ProcessEntry()
    entry.dwSize = ctypes.sizeof(entry)
    kernel32.Process32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32First.restype = wintypes.BOOL
    kernel32.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32Next.restype = wintypes.BOOL
    parents: dict[int, int] = {}
    try:
        if kernel32.Process32First(snapshot, ctypes.byref(entry)):
            while True:
                parents[entry.th32ProcessID] = entry.th32ParentProcessID
                if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(snapshot)
    descendants: list[int] = []
    changed = True
    while changed:
        changed = False
        for child, parent in parents.items():
            if child not in descendants and (parent == pid or parent in descendants):
                descendants.append(child)
                changed = True
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    terminated: list[int] = []
    for child in reversed(descendants):
        handle = kernel32.OpenProcess(0x0001, False, child)  # PROCESS_TERMINATE
        if handle:
            try:
                if kernel32.TerminateProcess(handle, 1):
                    terminated.append(child)
            finally:
                kernel32.CloseHandle(handle)
    return terminated


class _ServiceStatus(ctypes.Structure):
    _fields_ = [
        ("ServiceType", ctypes.c_uint32),
        ("CurrentState", ctypes.c_uint32),
        ("ControlsAccepted", ctypes.c_uint32),
        ("Win32ExitCode", ctypes.c_uint32),
        ("ServiceSpecificExitCode", ctypes.c_uint32),
        ("CheckPoint", ctypes.c_uint32),
        ("WaitHint", ctypes.c_uint32),
    ]


class WinDivertService:
    """Stop the WinDivert driver service through the Windows SCM API."""

    SC_MANAGER_CONNECT = 0x0001
    SERVICE_QUERY_STATUS = 0x0004
    SERVICE_STOP = 0x0020
    SERVICE_CONTROL_STOP = 0x00000001
    SERVICE_STOPPED = 0x00000001
    ERROR_SERVICE_DOES_NOT_EXIST = 1060
    ERROR_SERVICE_NOT_ACTIVE = 1062
    ERROR_INVALID_SERVICE_CONTROL = 1061

    def stop(self, service_name: str = "WinDivert") -> tuple[bool, str | None]:
        if os.name != "nt":
            return True, None

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.OpenSCManagerW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_uint32,
        ]
        advapi32.OpenSCManagerW.restype = wintypes.HANDLE
        advapi32.OpenServiceW.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCWSTR,
            ctypes.c_uint32,
        ]
        advapi32.OpenServiceW.restype = wintypes.HANDLE
        advapi32.ControlService.argtypes = [
            wintypes.HANDLE,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        advapi32.ControlService.restype = wintypes.BOOL
        advapi32.QueryServiceStatus.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
        ]
        advapi32.QueryServiceStatus.restype = wintypes.BOOL
        advapi32.CloseServiceHandle.argtypes = [wintypes.HANDLE]
        advapi32.CloseServiceHandle.restype = wintypes.BOOL

        manager = advapi32.OpenSCManagerW(
            None, None, self.SC_MANAGER_CONNECT
        )
        if not manager:
            return False, self._last_error(advapi32)
        try:
            service = advapi32.OpenServiceW(
                manager,
                service_name,
                self.SERVICE_QUERY_STATUS | self.SERVICE_STOP,
            )
            if not service:
                error = ctypes.get_last_error()
                if error == self.ERROR_SERVICE_DOES_NOT_EXIST:
                    return True, None
                return False, self._last_error(advapi32)
            try:
                status = _ServiceStatus()
                if not advapi32.ControlService(
                    service, self.SERVICE_CONTROL_STOP, ctypes.byref(status)
                ):
                    error = ctypes.get_last_error()
                    if error in (
                        self.ERROR_SERVICE_NOT_ACTIVE,
                        self.ERROR_INVALID_SERVICE_CONTROL,
                    ):
                        return True, None
                    return False, self._last_error(advapi32)

                deadline = time.monotonic() + 3
                while True:
                    if not advapi32.QueryServiceStatus(
                        service, ctypes.byref(status)
                    ):
                        return False, self._last_error(advapi32)
                    if status.CurrentState == self.SERVICE_STOPPED:
                        return True, None
                    if time.monotonic() >= deadline:
                        return False, f"Служба {service_name} не остановилась за 3 секунды"
                    time.sleep(0.05)
            finally:
                advapi32.CloseServiceHandle(service)
        finally:
            advapi32.CloseServiceHandle(manager)

    @staticmethod
    def _last_error(library) -> str:
        error = ctypes.get_last_error()
        try:
            return ctypes.FormatError(error).strip()
        except (AttributeError, ValueError):
            return f"Windows API error {error}"


class WinwsController:
    """Owns the hidden child process and its stdout stream."""

    def __init__(self, events: queue.Queue) -> None:
        self.events = events
        self._process: subprocess.Popen | None = None
        self._job: WindowsJob | None = None
        self._lock = threading.RLock()
        self._reader: threading.Thread | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            process = self._process
            return bool(process is not None and process.poll() is None)

    def start(
        self,
        executable: Path,
        arguments: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("winws already is running")
            if not executable.is_file():
                raise FileNotFoundError(
                    f"Ядро не найдено: {executable}. Положите winws.exe или winws2.exe в bin/."
                )

            self._job = WindowsJob()
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt":
                # Assign the process to the Job Object before it can spawn children.
                flags |= getattr(subprocess, "CREATE_SUSPENDED", 0)
            try:
                process = subprocess.Popen(
                    [str(executable), *arguments],
                    cwd=str(cwd),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=flags,
                    close_fds=True,
                )
            except Exception:
                self._close_job()
                raise
            self._process = process
            job_assigned = bool(self._job and self._job.assign(process.pid))
            if self._job and not job_assigned:
                self.events.put(
                    (
                        "log",
                        "WARNING: Job Object не назначен "
                        f"(Win32 error {self._job.last_error}); будет использоваться "
                        "завершение дерева процессов.",
                    )
                )
            if not resume_process(process.pid):
                terminate_process_tree(process.pid)
                try:
                    process.kill()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                self._process = None
                self._close_job()
                raise RuntimeError("Не удалось запустить основной поток winws")

        self.events.put(("log", f"Запущен: {executable} (PID {process.pid})"))
        self.events.put(("state", True, None))
        self._reader = threading.Thread(
            target=self._read_output,
            args=(process,),
            name="winws-output",
            daemon=True,
        )
        self._reader.start()

    def _read_output(self, process: subprocess.Popen) -> None:
        return_code = None
        try:
            if process.stdout is not None:
                for line in iter(process.stdout.readline, ""):
                    self.events.put(("log", line.rstrip("\r\n")))
                process.stdout.close()
        except (OSError, ValueError):
            pass
        finally:
            try:
                return_code = process.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                return_code = process.poll()
            with self._lock:
                if self._process is process:
                    # The main process may exit while leaving descendants alive.
                    terminate_process_tree(process.pid)
                    self._process = None
                    self._close_job()
                    # Ignore a stale reader if a new process was started already.
                    self.events.put(("state", False, return_code))

    def stop(self) -> None:
        with self._lock:
            process = self._process
        if process is None:
            self._close_job()
            return

        try:
            if process.poll() is None:
                descendants = terminate_process_tree(process.pid)
                if descendants:
                    self.events.put((
                        "log",
                        "Завершены дочерние процессы: " + ", ".join(map(str, descendants)),
                    ))
                process.terminate()
                try:
                    process.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
            except OSError:
                pass
        finally:
            self._close_job()
            self.events.put(("log", "Процесс winws остановлен"))

    def _close_job(self) -> None:
        with self._lock:
            job = self._job
            self._job = None
        if job is not None:
            job.close()

    def close(self) -> None:
        self.stop()


class ZapretApp(AdvancedFeatures, ctk.CTk):
    def __init__(
        self, core: ZapretCore, controller: WinwsController, events: queue.Queue
    ) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        self.core = core
        self.controller = controller
        self.events = events
        self.windivert = WinDivertService()
        self._windivert_started_by_app = False
        self.tray_icon = None
        self._exiting = False
        self._connected_at: float | None = None
        self._running_strategy_key: str | None = None
        self._global_hotkeys = GlobalHotkeys(events)
        self._log_lines: list[str] = []
        self._log_filter_active = False
        self._log_query = ""

        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("920x680")
        self.minsize(760, 540)
        self.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        self._build_ui()
        self._build_advanced_ui()
        self._load_domain_list()
        self._create_tray_icon()
        if self.settings.data.get("global_hotkeys", True):
            self._global_hotkeys.start()
        self.after(1000, self._update_connection_timer)
        self.after(500, self._auto_connect_if_requested)
        self.after(2000, self._auto_check_updates_if_requested)
        self._append_log(f"Рабочая папка: {APP_DIR}")
        self._append_log(
            f"Версия приложения: {APP_VERSION}; версия zapret: {self.service_manager.get_local_version()}"
        )
        self._append_log(f"Репозиторий: {APP_REPOSITORY}")
        self._append_log(f"Основа: {UPSTREAM_REPOSITORY}")
        self._append_log(f"Ядро: {self.core.executable}")
        if not self.core.lua_available:
            self._append_log(
                "WARNING: Lua-файлы не найдены; используются только payload-параметры."
            )
        self.after(100, self._poll_events)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.tabview = ctk.CTkTabview(self)
        self.tabview.grid(row=0, column=0, padx=18, pady=18, sticky="nsew")
        self.tabview.add("Управление")
        self.tabview.add("Списки доменов")
        self.tabview.add("Консоль / Логи")

        management = self.tabview.tab("Управление")
        management.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            management,
            text="Управление защитой",
            font=ctk.CTkFont(size=26, weight="bold"),
        ).grid(row=0, column=0, padx=24, pady=(30, 8), sticky="w")
        self.status_label = ctk.CTkLabel(
            management, text="Отключено", font=ctk.CTkFont(size=18)
        )
        self.status_label.grid(row=1, column=0, padx=24, pady=(0, 24), sticky="w")

        ctk.CTkLabel(management, text="Стратегия обхода:").grid(
            row=2, column=0, padx=24, pady=(0, 6), sticky="w"
        )
        preset_titles = (
            self.core.strategy_titles()
            if hasattr(self.core, "strategy_titles")
            else list(PRESET_TITLES.values())
        )
        self.preset_var = ctk.StringVar(value=preset_titles[0])
        self.preset_menu = ctk.CTkOptionMenu(
            management,
            variable=self.preset_var,
            values=preset_titles,
            command=self._on_preset_user_change,
            height=38,
        )
        self.preset_menu.grid(row=3, column=0, padx=24, pady=(0, 12), sticky="ew")
        self.preset_description = ctk.CTkLabel(
            management,
            text="YouTube и Discord: стандартный набор параметров.",
            wraplength=820,
            justify="left",
            text_color=("#5b6470", "#a8b0bc"),
        )
        self.preset_description.grid(
            row=4, column=0, padx=24, pady=(0, 24), sticky="w"
        )

        self.toggle_button = ctk.CTkButton(
            management,
            text="Подключить",
            command=self.toggle_protection,
            height=62,
            font=ctk.CTkFont(size=20, weight="bold"),
            fg_color="#2d9d78",
            hover_color="#238365",
        )
        self.toggle_button.grid(
            row=5, column=0, padx=24, pady=(0, 20), sticky="ew"
        )
        ctk.CTkLabel(
            management,
            text="Окно сворачивается в трей. Для работы нужны права администратора.",
            text_color=("#5b6470", "#a8b0bc"),
        ).grid(row=6, column=0, padx=24, pady=(0, 8), sticky="w")
        self.connection_timer_label = ctk.CTkLabel(
            management, text="Время подключения: --:--:--",
            font=ctk.CTkFont(family="Consolas", size=14),
            text_color=("#5b6470", "#a8b0bc"),
        )
        self.connection_timer_label.grid(row=7, column=0, padx=24, pady=(0, 20), sticky="w")

        domains = self.tabview.tab("Списки доменов")
        domains.grid_columnconfigure(0, weight=1)
        domains.grid_rowconfigure(2, weight=1)
        ctk.CTkLabel(
            domains,
            text="Редактор list-general.txt",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).grid(row=0, column=0, padx=20, pady=(20, 6), sticky="w")
        self.domain_path_label = ctk.CTkLabel(
            domains, text=str(self.core.domain_list), wraplength=850, justify="left"
        )
        self.domain_path_label.grid(
            row=1, column=0, padx=20, pady=(0, 10), sticky="w"
        )
        self.domain_text = ctk.CTkTextbox(domains, wrap="none", font=ctk.CTkFont(family="Consolas", size=14))
        self.domain_text.grid(row=2, column=0, padx=20, pady=(0, 12), sticky="nsew")
        domain_buttons = ctk.CTkFrame(domains, fg_color="transparent")
        domain_buttons.grid(row=3, column=0, padx=20, pady=(0, 20), sticky="ew")
        ctk.CTkButton(
            domain_buttons, text="Сохранить и перезапустить", command=self.save_domains
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            domain_buttons,
            text="Перечитать файл",
            fg_color="gray",
            command=self._load_domain_list,
        ).pack(side="left")

        logs = self.tabview.tab("Консоль / Логи")
        logs.grid_columnconfigure(0, weight=1)
        logs.grid_rowconfigure(0, weight=1)
        self.log_box = ctk.CTkTextbox(logs, wrap="word", font=ctk.CTkFont(family="Consolas", size=13))
        self.log_box.grid(row=0, column=0, padx=20, pady=(20, 10), sticky="nsew")
        log_controls = ctk.CTkFrame(logs, fg_color="transparent")
        log_controls.grid(row=1, column=0, padx=20, pady=(0, 20), sticky="ew")
        self.log_search_var = ctk.StringVar()
        ctk.CTkEntry(
            log_controls, textvariable=self.log_search_var,
            placeholder_text="Поиск в логах", width=180,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            log_controls, text="Фильтр", width=70,
            command=self.filter_logs,
        ).pack(side="left", padx=3)
        ctk.CTkButton(
            log_controls, text="Показать все", width=100, fg_color="gray",
            command=self.show_all_logs,
        ).pack(side="left", padx=3)
        ctk.CTkButton(
            log_controls, text="Экспорт", width=75, fg_color="gray",
            command=self.export_logs,
        ).pack(side="left", padx=3)
        ctk.CTkButton(
            log_controls, text="Очистить", width=75, fg_color="gray",
            command=self.clear_logs,
        ).pack(side="right", padx=3)

    def _on_preset_change(self, title: str) -> None:
        key = self._preset_key()
        if hasattr(self.core, "strategy_description"):
            description = self.core.strategy_description(key)
        else:
            descriptions = {
                "standard": "YouTube и Discord: стандартный набор параметров.",
                "aggressive": "Более агрессивные fake/multisplit-параметры для проблемных видео.",
                "discord": "Только голос, медиа и TLS-соединения Discord.",
            }
            description = descriptions.get(title, "")
        self.preset_description.configure(text=description)
        if hasattr(self, "modern_strategy_label"):
            self.modern_strategy_label.configure(text=title)
        if hasattr(self, "strategy_description_label"):
            self.strategy_description_label.configure(text=description)

    def _on_preset_user_change(self, title: str) -> None:
        """Apply a user selection and restart only an active, changed preset."""
        if hasattr(self.core, "strategy_key"):
            new_key = self.core.strategy_key(title)
        else:
            new_key = TITLE_TO_PRESET.get(title, "standard")
        self._on_preset_change(title)
        if self.controller.running and new_key != self._running_strategy_key:
            self.restart_protection()

    def _load_domain_list(self) -> None:
        try:
            data = self.core.domain_list.read_bytes()
            content = (
                self.list_manager._decode(data)[0]
                if hasattr(self, "list_manager")
                else data.decode("utf-8-sig", errors="replace")
            )
        except (OSError, UnicodeError) as exc:
            content = ""
            self._append_log(f"Не удалось прочитать список доменов: {exc}")
        self.domain_text.delete("1.0", "end")
        self.domain_text.insert("1.0", content)
        self.domain_path_label.configure(text=str(self.core.domain_list))

    def save_domains(self) -> None:
        content = self.domain_text.get("1.0", "end-1c")
        path = self.core.domain_list
        was_running = self.controller.running
        try:
            if was_running:
                self.stop_protection()
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(content, encoding="utf-8")
            os.replace(temporary, path)
            self._append_log(f"Список доменов сохранён: {path}")
        except OSError as exc:
            self._append_log(f"Ошибка сохранения списка: {exc}")
        finally:
            if was_running:
                self.start_protection()

    def _set_log_text(self, text: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        if text:
            self.log_box.insert("1.0", text)
        self.log_box.configure(state="disabled")

    def clear_logs(self) -> None:
        self._log_lines.clear()
        self._log_filter_active = False
        self._set_log_text("")

    def _append_log(self, message: str) -> None:
        message = str(message)
        self._log_lines.append(message)
        if self._log_filter_active:
            self._refresh_log_view()
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def filter_logs(self) -> None:
        self._log_query = self.log_search_var.get().strip().lower()
        self._log_filter_active = bool(self._log_query)
        self._refresh_log_view()

    def show_all_logs(self) -> None:
        self._log_filter_active = False
        self._refresh_log_view()

    def _refresh_log_view(self) -> None:
        if self._log_filter_active:
            lines = [
                line for line in self._log_lines
                if self._log_query in line.lower()
            ]
        else:
            lines = self._log_lines
        self._set_log_text("\n".join(lines) + ("\n" if lines else ""))
        self.log_box.see("end")

    def _update_connection_timer(self) -> None:
        if self._exiting:
            return
        elapsed = (
            time.monotonic() - self._connected_at
            if self._connected_at is not None else 0
        )
        show_timer = getattr(self, "settings", None) is not None and self.settings.data.get(
            "show_connection_timer", True
        )
        text = (
            f"Время подключения: {format_elapsed(elapsed)}"
            if self._connected_at is not None and show_timer
            else ("Время подключения: скрыто" if not show_timer else "Время подключения: --:--:--")
        )
        if hasattr(self, "connection_timer_label"):
            self.connection_timer_label.configure(text=text)
        timer_text = (
            format_elapsed(elapsed)
            if self._connected_at is not None and show_timer else "--:--:--"
        )
        if hasattr(self, "modern_timer_label"):
            self.modern_timer_label.configure(text=timer_text)
        if hasattr(self, "compact_timer_label"):
            self.compact_timer_label.configure(text=timer_text)
        self.after(1000, self._update_connection_timer)

    def _set_running(self, running: bool, return_code: int | None = None) -> None:
        if running and self._connected_at is None:
            self._connected_at = time.monotonic()
        elif not running:
            self._connected_at = None
        if hasattr(self, "compact_label"):
            self.compact_label.configure(text="Защита активна" if running else "Отключено")
        if hasattr(self, "modern_status_label"):
            self.modern_status_label.configure(
                text="Защита активна" if running else "Нажмите для подключения",
                text_color="#b6ef45" if running else "#a8b0bc",
            )
        if hasattr(self, "modern_power_button"):
            self.modern_power_button.configure(
                fg_color="#b6ef45" if running else "#242a2e",
                text_color="#171a1d" if running else "#d7dee3",
            )
        if hasattr(self, "modern_power_icon"):
            self.modern_power_icon.configure(
                fg_color="#b6ef45" if running else "#242a2e",
                text_color="#171a1d" if running else "#d7dee3",
            )
        if running:
            self.status_label.configure(text="Защита активна", text_color="#42d392")
            self.toggle_button.configure(
                text="Отключить", fg_color="#c84d5a", hover_color="#a93b47"
            )
        else:
            self.status_label.configure(text="Отключено", text_color="#f08080")
            self.toggle_button.configure(
                text="Подключить", fg_color="#2d9d78", hover_color="#238365"
            )
            if return_code == 34:
                self._append_log(
                    "WinDivert error 34: закройте другие winws-процессы и проверьте службу WinDivert."
                )
            if return_code not in (None, 0, 1):
                self._append_log(f"winws завершился с кодом {return_code}")

    def _poll_events(self) -> None:
        if self._exiting:
            return
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "log":
                    self._append_log(event[1])
                elif event[0] == "state":
                    self._set_running(event[1], event[2])
                elif event[0] == "hotkey":
                    self._on_global_hotkey(event[1])
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

    def _preset_key(self) -> str:
        if hasattr(self.core, "strategy_key"):
            return self.core.strategy_key(self.preset_var.get())
        return TITLE_TO_PRESET.get(self.preset_var.get(), "standard")

    def _ensure_windivert(self) -> bool:
        if not hasattr(self, "service_manager"):
            return True
        try:
            status = self.service_manager.get_service_status("WinDivert")
            if not status.get("exists"):
                # winws2 can load the driver itself when no service is installed.
                self._windivert_started_by_app = False
                return True
            if status.get("running"):
                # Do not stop a driver that was already working before we started.
                self._windivert_started_by_app = False
                return True
            result = self.service_manager.start_service("WinDivert", confirmed=True)
            self._windivert_started_by_app = bool(result.get("started"))
            return True
        except Exception as exc:
            self._append_log(f"Не удалось запустить WinDivert: {exc}")
            return False

    def _stop_windivert(self, only_if_managed: bool = False) -> bool:
        if not self._windivert_started_by_app:
            return True
        stopped, error = self.windivert.stop()
        if not stopped:
            self._append_log(f"Не удалось остановить WinDivert: {error}")
            return False
        self._windivert_started_by_app = False
        return True

    def _auto_connect_if_requested(self) -> None:
        if (
            not self._exiting
            and getattr(self, "settings", None) is not None
            and self.settings.data.get("auto_connect", False)
            and not self.controller.running
        ):
            self.start_protection()

    def _auto_check_updates_if_requested(self) -> None:
        if (
            not self._exiting
            and hasattr(self, "service_manager")
            and self.service_manager.is_check_updates_enabled()
        ):
            self.check_for_updates()

    def start_protection(self) -> None:
        if self.controller.running:
            return
        if hasattr(self, "service_manager"):
            try:
                existing = self.service_manager.get_winws_processes()
            except Exception:
                existing = []
            if existing:
                pids = ", ".join(str(item.get("pid")) for item in existing)
                message = f"Уже запущен winws: PID {pids}. Завершите старый процесс или используйте кнопку очистки в разделе «Службы»."
                self._append_log(message)
                if hasattr(self, "_notify_error"):
                    self._notify_error(message)
                self._set_running(False)
                return
        if not self._ensure_windivert():
            return
        try:
            preset_key = self._preset_key()
            arguments = self.core.build_arguments(preset_key)
            executable = (
                self.core.executable_for(preset_key)
                if hasattr(self.core, "executable_for")
                else self.core.executable
            )
            env = os.environ.copy()
            env["EXEDIR"] = str(self.core.resource_root)
            self.controller.start(
                executable,
                arguments,
                executable.parent,
                env,
            )
            self._running_strategy_key = preset_key
            self._append_log(f"Пресет: {self.preset_var.get()}")
        except Exception as exc:
            self._append_log(f"Ошибка запуска: {exc}")
            if hasattr(self, "_notify_error"):
                self._notify_error(str(exc))
            self._set_running(False)

    def stop_protection(self) -> None:
        self.controller.stop()
        self._running_strategy_key = None
        self._stop_windivert(only_if_managed=True)
        self._set_running(False)

    def restart_protection(self) -> None:
        """Stop the old kernel completely before starting the selected preset."""
        if not self.controller.running:
            return
        self._append_log("Смена стратегии: остановка старого winws")
        self.stop_protection()
        self._append_log("Запуск новой стратегии")
        self.start_protection()

    def toggle_protection(self) -> None:
        if self.controller.running:
            self.stop_protection()
        else:
            self.start_protection()

    def _on_global_hotkey(self, hotkey_id: int) -> None:
        if hotkey_id == self._global_hotkeys.TOGGLE:
            self.toggle_protection()
        elif hotkey_id == self._global_hotkeys.WINDOW:
            self.hide_to_tray() if self.winfo_viewable() else self.show_window()
        elif hotkey_id == self._global_hotkeys.LOGS:
            self.show_window()
            self._show_modern_tab("Консоль / Логи")

    def hide_to_tray(self) -> None:
        self.withdraw()

    def show_window(self) -> None:
        if self._exiting:
            return
        self.deiconify()
        self.lift()

    def exit_app(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        if getattr(self, "account_manager", None) is not None and getattr(self, "_account_unlocked", False):
            try:
                active = self.account_manager.active_account()
                if active:
                    self._save_account_snapshot(active["id"])
            except Exception as exc:
                self._append_log(f"Не удалось сохранить аккаунт при выходе: {exc}")
        self._global_hotkeys.stop()
        self.controller.close()
        self._stop_windivert(only_if_managed=True)
        if self.tray_icon is not None:
            self.tray_icon.stop()
        self.destroy()

    @staticmethod
    def _tray_image() -> Image.Image:
        image = Image.new("RGBA", (64, 64), (24, 28, 38, 255))
        draw = ImageDraw.Draw(image)
        draw.ellipse((5, 5, 59, 59), fill=(45, 157, 120, 255))
        draw.polygon(
            [(32, 13), (49, 20), (46, 39), (32, 51), (18, 39), (15, 20)],
            fill=(255, 255, 255, 255),
        )
        draw.rectangle((25, 29, 39, 41), fill=(45, 157, 120, 255))
        draw.arc((26, 20, 38, 34), 180, 360, fill=(45, 157, 120, 255), width=3)
        return image

    def _create_tray_icon(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("Открыть окно", lambda *_: self._tray_call(self.show_window)),
            pystray.MenuItem(
                "Включить / Выключить", lambda *_: self._tray_call(self.toggle_protection)
            ),
            pystray.MenuItem("Выход", lambda *_: self._tray_call(self.exit_app)),
        )
        try:
            self.tray_icon = pystray.Icon(
                APP_NAME, self._tray_image(), APP_NAME, menu
            )
            threading.Thread(
                target=self._run_tray, name="system-tray", daemon=True
            ).start()
        except Exception as exc:
            self._append_log(f"Трей недоступен: {exc}")

    def _run_tray(self) -> None:
        try:
            if self.tray_icon is not None:
                self.tray_icon.run()
        except Exception as exc:
            self.events.put(("log", f"Ошибка трея: {exc}"))

    def _tray_call(self, callback) -> None:
        try:
            self.after(0, callback)
        except RuntimeError:
            pass


def is_admin() -> bool:
    if os.name != "nt":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def ensure_admin() -> bool:
    """Relaunch through UAC when running from source without a manifest."""
    if is_admin():
        return True
    if os.name != "nt":
        return True

    if getattr(sys, "frozen", False):
        executable = sys.executable
        parameters = subprocess.list2cmdline(sys.argv[1:])
    else:
        executable = sys.executable
        parameters = subprocess.list2cmdline(
            [str(Path(__file__).resolve()), *sys.argv[1:]]
        )

    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_ssize_t
    result = shell32.ShellExecuteW(
        None, "runas", executable, parameters, None, 1
    )
    if result <= 32:
        ctypes.windll.user32.MessageBoxW(
            None,
            "Не удалось запросить права администратора.",
            APP_NAME,
            0x10,
        )
    return False


def main() -> None:
    if not ensure_admin():
        return
    events: queue.Queue = queue.Queue()
    core = CatalogCore(ZapretCore())
    controller = WinwsController(events)
    app = ZapretApp(core, controller, events)
    atexit.register(controller.close)
    app.mainloop()


if __name__ == "__main__":
    main()
