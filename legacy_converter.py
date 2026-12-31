from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable


class _Blobs:
    def __init__(self, bin_dir: Path) -> None:
        self.bin_dir = Path(bin_dir)
        self.arguments: list[str] = []
        self.counter = 0

    def get(self, value: str | None, default: str) -> str:
        if not value:
            return default
        if value.startswith("0x"):
            return value
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            return value
        bin_prefix = str(self.bin_dir)
        if not bin_prefix.endswith(("\\", "/")):
            bin_prefix += os.sep
        path_text = value.replace("{BIN}", bin_prefix)
        path = Path(path_text)
        if not path.is_absolute():
            path = self.bin_dir / path
        if not path.is_file():
            return default
        self.counter += 1
        name = f"legacy_blob_{self.counter}"
        self.arguments.append(f"--blob={name}@{value}")
        return name


def _payload_for(plain: list[str], modes: list[str], fake_kind: str | None) -> str:
    filters = " ".join(arg for arg in plain if arg.startswith(("--filter-tcp=", "--filter-udp=", "--filter-l7=")))
    if "discord" in filters or "stun" in filters:
        return "discord_ip_discovery,stun"
    if "dht" in filters:
        return "dht"
    if "wireguard" in filters:
        return "wireguard_initiation"
    if any(arg.startswith("--filter-udp=") for arg in plain) and not any(arg.startswith("--filter-tcp=") for arg in plain):
        return "quic_initial"
    if any(arg.startswith("--filter-tcp=80") for arg in plain) and not any("443" in arg for arg in plain if arg.startswith("--filter-tcp=")):
        return "http_req"
    if any(arg.startswith("--filter-tcp=") for arg in plain):
        if any("80" in arg for arg in plain if arg.startswith("--filter-tcp=")) and any("443" in arg for arg in plain if arg.startswith("--filter-tcp=")):
            return "tls_client_hello,http_req"
        return "tls_client_hello"
    if fake_kind == "http":
        return "http_req"
    if fake_kind == "quic":
        return "quic_initial"
    return "tls_client_hello,http_req"


def _fooling(value: str) -> list[str]:
    result = []
    for item in value.split(","):
        item = item.strip()
        if item == "badseq":
            result.append("badsum")
        elif item in ("md5sig", "md5"):
            result.append("tcp_md5")
        elif item == "ts":
            result.append("tcp_ts=-600000")
        elif item:
            result.append(item)
    return result


def _convert_rule(rule: list[str], blobs: _Blobs) -> list[str]:
    plain: list[str] = []
    modes: list[str] = []
    fake_values: dict[str, str] = {}
    fooling: list[str] = []
    repeats: str | None = None
    tls_mod: str | None = None
    host: str | None = None
    pos: str | None = None
    seqovl: str | None = None
    pattern: str | None = None
    ip_id: str | None = None
    out_range: str | None = None
    payload_override: str | None = None

    for argument in rule:
        if argument.startswith("--dpi-desync="):
            modes = argument.split("=", 1)[1].split(",")
        elif argument.startswith("--dpi-desync-repeats="):
            repeats = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-autottl="):
            autottl = argument.split("=", 1)[1]
            fooling.append("ip_autottl=" + (autottl if "," in autottl else autottl + ",1-64"))
        elif argument.startswith("--dpi-desync-fooling="):
            fooling.extend(_fooling(argument.split("=", 1)[1]))
        elif argument.startswith("--dpi-desync-fake-tls="):
            fake_values["tls"] = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-fake-quic="):
            fake_values["quic"] = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-fake-http="):
            fake_values["http"] = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-fake-unknown-udp="):
            fake_values["unknown"] = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-fake-dht="):
            fake_values["dht"] = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-fake-wireguard="):
            fake_values["wireguard"] = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-tls-mod="):
            tls_mod = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-hostfakesplit-mod=host="):
            host = argument.split("host=", 1)[1]
        elif argument.startswith("--dpi-desync-split-pos="):
            pos = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-split-seqovl="):
            seqovl = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-split-seqovl-pattern="):
            pattern = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-cutoff="):
            out_range = "--out-range=-" + argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-start="):
            # winws2 has no separate start range; cutoff is the closest equivalent.
            out_range = out_range or "--out-range=-" + argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-any-protocol="):
            payload_override = "all"
        elif argument == "--ip-id=zero" or argument == "--ip-id=seq" or argument == "--ip-id=rnd":
            ip_id = argument.split("=", 1)[1]
        elif argument.startswith("--dpi-desync-"):
            # Unsupported old options are intentionally not passed to winws2.
            continue
        else:
            plain.append(argument)

    if not modes and fake_values:
        modes = ["fake"]
    if not modes:
        return plain + ([out_range] if out_range else [])

    filter_text = " ".join(plain)
    if "discord" in filter_text or "stun" in filter_text:
        fake_kind = "discord"
    elif "dht" in filter_text:
        fake_kind = "dht"
    elif "wireguard" in filter_text:
        fake_kind = "wireguard"
    elif "http" in fake_values or any(arg.startswith("--filter-tcp=80") for arg in plain):
        fake_kind = "http"
    elif "quic" in fake_values or any(arg.startswith("--filter-udp=") for arg in plain):
        fake_kind = "quic"
    else:
        fake_kind = "tls"

    defaults = {
        "tls": "fake_default_tls",
        "http": "fake_default_http",
        "quic": "fake_default_quic",
        "unknown": "fake_default_quic",
        "discord": "ACTIVE_DISCORD",
        "dht": "fake_default_quic",
        "wireguard": "fake_default_quic",
    }
    fake_value = fake_values.get(fake_kind) or next(iter(fake_values.values()), None)
    blob = blobs.get(fake_value, defaults[fake_kind])
    payload = payload_override or _payload_for(plain, modes, fake_kind)
    common = list(fooling)
    if repeats:
        common.append("repeats=" + repeats)
    if ip_id:
        common.append("ip_id=" + ip_id)

    desync: list[str] = []
    for mode in modes:
        if mode == "fake":
            args = f"fake:blob={blob}"
            if fake_kind == "tls" and tls_mod:
                args += ":tls_mod=" + tls_mod
        elif mode in ("split", "split2", "multisplit"):
            args = "multisplit:pos=" + (pos or "method+2,midsld")
            if seqovl:
                args += ":seqovl=" + seqovl
            if pattern:
                args += ":seqovl_pattern=" + blobs.get(pattern, "0x00")
        elif mode in ("disorder", "multidisorder"):
            args = "multidisorder:pos=" + (pos or "method+2,midsld")
            if seqovl:
                args += ":seqovl=" + seqovl
            if pattern:
                args += ":seqovl_pattern=" + blobs.get(pattern, "0x00")
        elif mode == "hostfakesplit":
            args = "hostfakesplit:host=" + (host or "www.google.com")
        elif mode in ("fakedsplit", "fakeddisorder"):
            function = "fakedsplit" if mode == "fakedsplit" else "fakeddisorder"
            args = function + ":pos=" + (pos or "1")
            if pattern:
                args += ":pattern=" + blobs.get(pattern, "0x00")
        elif mode == "tcpseg":
            args = "tcpseg:pos=" + (pos or "1")
        elif mode == "syndata":
            args = "syndata:blob=" + blob
        elif mode == "tamper":
            args = f"fake:blob={blob}" if fake_values else "pktmod"
        else:
            args = "multisplit:pos=" + (pos or "1")
        if common:
            args += ":" + ":".join(common)
        desync.append("--lua-desync=" + args)

    return plain + ["--payload=" + payload] + desync + ([out_range] if out_range else [])


def convert_legacy_arguments(arguments: Iterable[str], bin_dir: str | Path) -> list[str]:
    """Convert a winws.exe argument list to winws2.exe arguments."""
    arguments = list(arguments)
    blobs = _Blobs(Path(bin_dir))
    result: list[str] = [
        "--lua-init=@{LUA}blobs.lua",
        "--lua-init=@{LUA}zapret-lib.lua",
        "--lua-init=@{LUA}zapret-antidpi.lua",
    ]
    rule: list[str] = []
    rule_active = False

    def finish_rule() -> None:
        nonlocal rule, rule_active
        if rule_active:
            result.extend(_convert_rule(rule, blobs))
            rule = []
            rule_active = False

    for argument in arguments:
        if argument == "--new":
            finish_rule()
            result.append(argument)
            continue
        is_rule = argument.startswith((
            "--filter-", "--hostlist", "--ipset=", "--dpi-desync", "--comment", "--name=",
        ))
        if is_rule:
            rule_active = True
        if rule_active:
            rule.append(argument)
        elif argument.startswith("--wf-tcp="):
            result.append("--wf-tcp-out=" + argument.split("=", 1)[1])
        elif argument.startswith("--wf-udp="):
            result.append("--wf-udp-out=" + argument.split("=", 1)[1])
        else:
            result.append(argument)
    finish_rule()
    # Blob arguments are collected while rules are converted; put them after
    # the Lua initialization and before the actual rules.
    lua_count = 3
    result[lua_count:lua_count] = blobs.arguments
    return result


def needs_conversion(arguments: Iterable[str], executable_name: str = "winws2.exe") -> bool:
    if executable_name.lower() == "winws.exe":
        return True
    return any(
        argument.startswith(("--dpi-desync", "--wf-tcp=", "--wf-udp="))
        for argument in arguments
    )
