from __future__ import annotations

import ipaddress
import os
import re
import shutil
import tempfile
from pathlib import Path


class ListManager:
    """Read and atomically edit every text list in the lists directory."""

    def __init__(self, app_dir: Path, bundle_dir: Path | None = None) -> None:
        self.app_dir = Path(app_dir)
        self.bundle_dir = Path(bundle_dir) if bundle_dir else self.app_dir
        self.root = self._choose_root()
        self._sync_files()

    def _choose_root(self) -> Path:
        candidates = [self.app_dir / "lists", self.bundle_dir / "lists"]
        for candidate in candidates:
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                probe = candidate / ".write-test"
                probe.write_text("ok", encoding="utf-8")
                probe.unlink()
                return candidate
            except OSError:
                continue
        fallback = Path(os.environ.get("LOCALAPPDATA", str(self.app_dir))) / "Zapret Guard" / "lists"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

    @staticmethod
    def _has_list_suffix(path: Path) -> bool:
        return path.suffix.lower() in (".txt", ".backup")

    @classmethod
    def _is_list_file(cls, path: Path) -> bool:
        return path.is_file() and cls._has_list_suffix(path)

    def _sync_files(self) -> None:
        for source_root in (self.app_dir / "lists", self.bundle_dir / "lists"):
            if not source_root.is_dir():
                continue
            for source in source_root.rglob("*"):
                if not self._is_list_file(source):
                    continue
                target = self.root / source.relative_to(source_root)
                if not target.exists():
                    try:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, target)
                    except OSError:
                        pass

    def refresh(self) -> None:
        self._sync_files()

    def files(self) -> list[Path]:
        return sorted(
            (path for path in self.root.rglob("*") if self._is_list_file(path)),
            key=lambda path: path.name.lower(),
        )

    def resolve(self, path: str | os.PathLike[str]) -> Path:
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        candidate = candidate.resolve()
        root = self.root.resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError("Файл должен находиться внутри lists")
        if not self._has_list_suffix(candidate):
            raise ValueError("Поддерживаются только .txt и .backup файлы")
        return candidate

    @staticmethod
    def _decode(data: bytes) -> tuple[str, str]:
        for encoding in ("utf-8-sig", "cp1251", "latin-1"):
            try:
                return data.decode(encoding), encoding
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace"), "utf-8"

    def read(self, path: str | os.PathLike[str]) -> dict:
        target = self.resolve(path)
        data = target.read_bytes()
        text, encoding = self._decode(data)
        return {
            "path": str(target),
            "name": target.name,
            "text": text,
            "encoding": encoding,
            "size": len(data),
            "lines": len(text.splitlines()),
        }

    def write(
        self,
        path: str | os.PathLike[str],
        text: str,
        encoding: str = "utf-8",
        backup: bool = True,
    ) -> dict:
        target = self.resolve(path)
        try:
            data = text.encode(encoding)
        except (UnicodeEncodeError, LookupError):
            encoding = "utf-8"
            data = text.encode(encoding)
        target.parent.mkdir(parents=True, exist_ok=True)
        backup_path = None
        if backup and target.exists():
            backup_path = target.with_name(target.name + ".guard-backup")
            shutil.copy2(target, backup_path)
        temporary_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target.parent, prefix=target.name + ".", delete=False
            ) as temporary:
                temporary_name = temporary.name
                temporary.write(data)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_name, target)
            temporary_name = None
        finally:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)
        result = self.read(target)
        result["backup_path"] = str(backup_path) if backup_path else None
        return result

    @staticmethod
    def validate(text: str) -> dict:
        """Validate common hostlist lines without rejecting zapret extensions."""
        errors: list[str] = []
        warnings: list[str] = []
        entries = 0
        domain_pattern = re.compile(
            r"^(?:\*\.)?(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+"
            r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$",
            re.IGNORECASE,
        )
        for number, raw_line in enumerate(text.splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            # Hostlist files may use !/+/− prefixes and inline comments.
            candidate = line.split(" #", 1)[0].strip()
            candidate = candidate.lstrip("!+-").strip()
            if not candidate:
                continue
            entries += 1
            try:
                ipaddress.ip_network(candidate, strict=False)
                continue
            except ValueError:
                pass
            if domain_pattern.fullmatch(candidate):
                continue
            if any(char in candidate for char in ("*", "?", "/", ":")):
                warnings.append(f"Строка {number}: особый синтаксис zapret: {line}")
            else:
                errors.append(f"Строка {number}: некорректный домен или IP: {line}")
        return {
            "valid": not errors,
            "entries": entries,
            "errors": errors,
            "warnings": warnings,
        }

    def create(self, name: str) -> Path:
        name = name.strip().replace("\\", "/")
        if not name:
            raise ValueError("Введите имя файла")
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or relative.drive:
            raise ValueError("Имя должно быть относительным внутри lists")
        if not name.lower().endswith(".txt"):
            name += ".txt"
        target = self.resolve(name)
        if target.exists():
            raise FileExistsError(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# New list\n", encoding="utf-8")
        self.refresh()
        return target
