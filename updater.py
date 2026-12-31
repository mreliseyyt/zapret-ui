"""Safe GitHub release updates for Zapret Guard and the zapret files.

No batch file is executed. Downloads are staged first; applying a zapret
update requires explicit confirmation and creates backups of replaced files.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from app_info import (
    APP_REPOSITORY,
    APP_VERSION,
    UPSTREAM_REPOSITORY,
    ZAPRET_VERSION,
)


class UpdateError(RuntimeError):
    pass


class UpdateConfirmationRequired(UpdateError):
    pass


def version_tuple(value: str) -> tuple[int, ...]:
    numbers = tuple(int(part) for part in re.findall(r"\d+", str(value)))
    if not numbers:
        raise UpdateError(f"Некорректная версия: {value}")
    return numbers


def is_newer_version(remote: str, local: str) -> bool:
    left = version_tuple(remote)
    right = version_tuple(local)
    length = max(len(left), len(right))
    return left + (0,) * (length - len(left)) > right + (0,) * (length - len(right))


def _slug(repository: str) -> str:
    return repository.rstrip("/").split("github.com/", 1)[-1].strip("/")


class UpdateManager:
    """Download and apply updates without running any downloaded code."""

    APP_OWNED_ROOT_FILES = {
        "zapret_guard.py", "advanced_ui.py", "app_settings.py", "app_info.py",
        "global_hotkeys.py", "legacy_converter.py", "list_manager.py",
        "service_manager.py", "strategy_catalog.py", "updater.py", "accounts.py",
        "zapretguard.exe", "zapret.exe", "app_icon.ico", "app_manifest.xml",
        "requirements.txt", "readme.md", "zapret_guard_readme.md", "app_version.txt",
    }
    PRESERVED_CUSTOM_BAT = {
        "anime.bat", "aws+tg.bat", "aws.bat", "discord.bat", "games.bat",
        "hypixel.bat", "telegram.bat",
    }

    def __init__(
        self,
        root: str | os.PathLike[str],
        app_repository: str = APP_REPOSITORY,
        upstream_repository: str = UPSTREAM_REPOSITORY,
        app_executable: str | os.PathLike[str] | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.root = Path(root).resolve()
        self.app_slug = _slug(app_repository)
        self.upstream_slug = _slug(upstream_repository)
        self.app_repository = app_repository
        self.upstream_repository = upstream_repository
        if app_executable is not None:
            self.app_executable = Path(app_executable).resolve()
        else:
            new_name = self.root / "Zapret.exe"
            legacy_name = self.root / "ZapretGuard.exe"
            self.app_executable = new_name if new_name.exists() or not legacy_name.exists() else legacy_name
        self.timeout = timeout
        self.update_dir = self.root / "updates"

    @staticmethod
    def _confirmed(confirmed: bool) -> None:
        if confirmed is not True:
            raise UpdateConfirmationRequired("Обновление требует подтверждения")

    def _request(self, url: str, accept: str = "application/vnd.github+json", max_bytes: int = 256 * 1024 * 1024) -> bytes:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"Zapret/{APP_VERSION}",
                "Accept": accept,
                "Cache-Control": "no-cache",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise UpdateError("Слишком большой ответ сервера")
                return data
        except urllib.error.HTTPError as exc:
            raise UpdateError(f"GitHub HTTP {exc.code}: {url}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise UpdateError(f"Не удалось получить {url}: {exc}") from exc

    def _json(self, url: str, missing_ok: bool = False) -> dict[str, Any] | None:
        try:
            data = self._request(url, max_bytes=4 * 1024 * 1024)
        except UpdateError as exc:
            if missing_ok and "HTTP 404" in str(exc):
                return None
            raise
        value = json.loads(data.decode("utf-8-sig"))
        if not isinstance(value, dict):
            raise UpdateError("Неожиданный ответ GitHub API")
        return value

    def _release(self, slug: str) -> dict[str, Any] | None:
        return self._json(f"https://api.github.com/repos/{slug}/releases/latest", missing_ok=True)

    @staticmethod
    def _asset(release: dict[str, Any], predicate) -> dict[str, Any] | None:
        for asset in release.get("assets", []):
            if predicate(str(asset.get("name", "")).lower()):
                return asset
        return None

    def check_app(self) -> dict[str, Any]:
        release = self._release(self.app_slug)
        if release:
            remote = str(release.get("tag_name") or release.get("name") or "")
            executable = self._asset(release, lambda name: name == "zapretguard.exe" or name.endswith(".exe"))
            archive = self._asset(release, lambda name: name.endswith((".zip", ".tar.gz", ".tgz")))
            selected = executable or archive
            return {
                "available": bool(selected),
                "update_available": bool(remote) and is_newer_version(remote, APP_VERSION),
                "local_version": APP_VERSION,
                "remote_version": remote,
                "download_url": selected.get("browser_download_url") if selected else release.get("html_url"),
                "asset_name": selected.get("name") if selected else "",
                "release_url": release.get("html_url") or f"{self.app_repository}/releases",
                "kind": "app-release",
            }
        # Also support a simple repository-file distribution for users who do
        # not create GitHub releases.
        version_item = self._json(
            f"https://api.github.com/repos/{self.app_slug}/contents/app_version.txt",
            missing_ok=True,
        )
        exe_item = None
        for executable_path in (
            "Zapret.exe", "ZapretGuard.exe", "dist/Zapret.exe", "dist/ZapretGuard.exe"
        ):
            exe_item = self._json(
                f"https://api.github.com/repos/{self.app_slug}/contents/{executable_path}",
                missing_ok=True,
            )
            if exe_item:
                break
        if version_item and exe_item and exe_item.get("download_url"):
            import base64
            remote = base64.b64decode(version_item.get("content", "")).decode("utf-8-sig").strip()
            return {
                "available": True,
                "update_available": is_newer_version(remote, APP_VERSION),
                "local_version": APP_VERSION,
                "remote_version": remote,
                "download_url": exe_item["download_url"],
                "asset_name": exe_item.get("name", "Zapret.exe"),
                "release_url": f"{self.app_repository}/releases",
                "kind": "app-file",
            }
        return {
            "available": False,
            "update_available": False,
            "local_version": APP_VERSION,
            "remote_version": "",
            "release_url": f"{self.app_repository}/releases",
            "reason": "В репозитории нет релиза или app_version.txt + ZapretGuard.exe",
        }

    def check_zapret(self) -> dict[str, Any]:
        release = self._release(self.upstream_slug)
        if release:
            remote = str(release.get("tag_name") or release.get("name") or "")
            archive = self._asset(release, lambda name: name.endswith(".zip"))
            if archive is None:
                archive = self._asset(release, lambda name: name.endswith((".tar.gz", ".tgz")))
            return {
                "available": bool(archive),
                "update_available": bool(remote) and is_newer_version(remote, self.local_zapret_version()),
                "local_version": self.local_zapret_version(),
                "remote_version": remote,
                "download_url": archive.get("browser_download_url") if archive else release.get("html_url"),
                "asset_name": archive.get("name") if archive else "",
                "release_url": release.get("html_url") or f"{self.upstream_repository}/releases",
                "kind": "zapret-release",
            }
        version_url = f"https://raw.githubusercontent.com/{self.upstream_slug}/main/.service/version.txt"
        try:
            remote = self._request(version_url, accept="text/plain", max_bytes=1024).decode("utf-8-sig").strip()
        except UpdateError as exc:
            return {"available": False, "update_available": False, "error": str(exc)}
        return {
            "available": True,
            "update_available": is_newer_version(remote, self.local_zapret_version()),
            "local_version": self.local_zapret_version(),
            "remote_version": remote,
            "download_url": f"https://github.com/{self.upstream_slug}/archive/refs/heads/main.zip",
            "asset_name": "main.zip",
            "release_url": f"{self.upstream_repository}/releases",
            "kind": "zapret-branch",
        }

    def local_zapret_version(self) -> str:
        version_file = self.root / ".service" / "version.txt"
        try:
            return version_file.read_text(encoding="utf-8-sig").strip() or ZAPRET_VERSION
        except OSError:
            return ZAPRET_VERSION

    def check_updates(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, method in (("app", self.check_app), ("zapret", self.check_zapret)):
            try:
                result[key] = method()
            except Exception as exc:
                result[key] = {"available": False, "update_available": False, "error": str(exc)}
        return result

    def _stage(self, info: dict[str, Any]) -> tuple[Path, str]:
        if not info.get("download_url"):
            raise UpdateError("Для этого релиза нет подходящего файла для обновления")
        data = self._request(info["download_url"], accept="application/octet-stream")
        self.update_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="staging-", dir=self.update_dir))
        name = str(info.get("asset_name") or "download.zip").lower()
        try:
            if name.endswith(".exe"):
                target = staging / "ZapretGuard.exe"
                target.write_bytes(data)
                return staging, "exe"
            buffer = io.BytesIO(data)
            if zipfile.is_zipfile(buffer):
                buffer.seek(0)
                with zipfile.ZipFile(buffer) as archive:
                    self._extract_zip(archive, staging)
                return staging, "tree"
            buffer.seek(0)
            try:
                with tarfile.open(fileobj=buffer, mode="r:*") as archive:
                    self._extract_tar(archive, staging)
                return staging, "tree"
            except tarfile.TarError:
                pass
            raise UpdateError("Поддерживаются EXE, ZIP и TAR.GZ; RAR необходимо распаковать вручную")
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    @staticmethod
    def _target(root: Path, name: str) -> Path:
        pure = PurePosixPath(name.replace("\\", "/"))
        if pure.is_absolute() or ".." in pure.parts:
            raise UpdateError(f"Небезопасный путь в архиве: {name}")
        target = (root / Path(*pure.parts)).resolve()
        if target != root.resolve() and root.resolve() not in target.parents:
            raise UpdateError(f"Путь выходит за пределы архива: {name}")
        return target

    @classmethod
    def _extract_zip(cls, archive: zipfile.ZipFile, destination: Path) -> None:
        total = 0
        for member in archive.infolist():
            if member.is_dir():
                continue
            mode = member.external_attr >> 16
            if mode & 0o170000 == 0o120000:
                raise UpdateError("Ссылки в ZIP-архиве не поддерживаются")
            total += member.file_size
            if total > 256 * 1024 * 1024 or member.file_size > 64 * 1024 * 1024:
                raise UpdateError("Архив слишком большой")
            target = cls._target(destination, member.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)

    @classmethod
    def _extract_tar(cls, archive: tarfile.TarFile, destination: Path) -> None:
        total = 0
        for member in archive.getmembers():
            if not member.isfile():
                continue
            total += member.size
            if total > 256 * 1024 * 1024 or member.size > 64 * 1024 * 1024:
                raise UpdateError("Архив слишком большой")
            target = cls._target(destination, member.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                continue
            with source, target.open("wb") as output:
                shutil.copyfileobj(source, output)

    @staticmethod
    def _source_root(staging: Path) -> Path:
        children = [item for item in staging.iterdir() if not item.name.startswith(".")]
        # GitHub archives normally contain one top-level folder. Prefer it when
        # it contains the expected zapret directories.
        if len(children) == 1 and children[0].is_dir():
            candidate = children[0]
            if any((candidate / name).exists() for name in ("bin", "lists", "lua", "general.bat")):
                return candidate
        return staging

    def _should_update(self, relative: Path) -> bool:
        parts = relative.parts
        lowered = [part.lower() for part in parts]
        if any(part in {".git", ".github", "__pycache__", "dist", "updates"} for part in lowered):
            return False
        if len(parts) == 1 and relative.name.lower() in self.APP_OWNED_ROOT_FILES:
            return False
        if parts[0].lower() == "lists":
            name = relative.name.lower()
            if "user" in name or name.endswith(".guard-backup"):
                return False
        if parts[0].lower() == "utils" and (
            relative.name.lower().startswith("guard_") or "accounts" in lowered[1:]
        ):
            return False
        if len(parts) == 1 and relative.suffix.lower() == ".bat":
            name = relative.name.lower()
            if name in self.PRESERVED_CUSTOM_BAT:
                return False
            if name != "service.bat" and not name.startswith("general"):
                return False
        return True

    def _new_backup_dir(self) -> Path:
        return self.update_dir / "backups" / f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}"

    def _apply_tree(self, source: Path, backup_dir: Path) -> dict[str, Any]:
        updated: list[str] = []
        created: list[Path] = []
        backups: dict[Path, Path] = {}
        temporary_paths: list[Path] = []
        skipped: list[str] = []
        try:
            for input_file in source.rglob("*"):
                if not input_file.is_file() or input_file.is_symlink():
                    continue
                relative = input_file.relative_to(source)
                if not self._should_update(relative):
                    skipped.append(str(relative))
                    continue
                destination = self.root / relative
                try:
                    if destination.exists() and destination.read_bytes() == input_file.read_bytes():
                        skipped.append(str(relative))
                        continue
                except OSError:
                    pass
                destination.parent.mkdir(parents=True, exist_ok=True)
                existed = destination.exists()
                if existed:
                    backup = backup_dir / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(destination, backup)
                    backups[relative] = backup
                else:
                    created.append(relative)
                temporary = destination.with_name(destination.name + ".update-tmp")
                temporary_paths.append(temporary)
                shutil.copy2(input_file, temporary)
                os.replace(temporary, destination)
                updated.append(relative)
        except Exception:
            # Roll back files already replaced during this transaction.
            for relative in reversed(updated):
                destination = self.root / relative
                backup = backups.get(relative)
                try:
                    if backup is not None and backup.exists():
                        shutil.copy2(backup, destination)
                    elif relative in created:
                        destination.unlink(missing_ok=True)
                except OSError:
                    pass
            for temporary in temporary_paths:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return {
            "updated_files": [str(path) for path in updated],
            "skipped_files": skipped,
            "backup_dir": str(backup_dir),
        }

    def update_zapret(self, confirmed: bool = False) -> dict[str, Any]:
        self._confirmed(confirmed)
        info = self.check_zapret()
        if not info.get("update_available"):
            return {"updated": False, "reason": "Обновление zapret не требуется", "check": info}
        staging, kind = self._stage(info)
        try:
            if kind != "tree":
                raise UpdateError("Для zapret нужен ZIP/TAR.GZ архив")
            source = self._source_root(staging)
            backup_dir = self._new_backup_dir()
            result = self._apply_tree(source, backup_dir)
            result.update({"updated": True, "version": info["remote_version"], "check": info})
            return result
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def update_app(self, confirmed: bool = False) -> dict[str, Any]:
        self._confirmed(confirmed)
        info = self.check_app()
        if not info.get("update_available"):
            return {"updated": False, "reason": "Обновление программы не требуется", "check": info}
        staging, kind = self._stage(info)
        try:
            if kind == "tree":
                candidates = [
                    path for path in staging.rglob("*.exe")
                    if path.is_file() and "zapret" in path.name.lower()
                ]
                if not candidates:
                    raise UpdateError("В ZIP-релизе программы не найден EXE")
                executable = staging / "ZapretGuard.exe"
                if not executable.exists():
                    executable = candidates[0]
            else:
                executable = staging / "ZapretGuard.exe"
            target = self.app_executable
            target.parent.mkdir(parents=True, exist_ok=True)
            backup_dir = self._new_backup_dir()
            backup_dir.mkdir(parents=True, exist_ok=True)
            if target.exists():
                shutil.copy2(target, backup_dir / target.name)
            try:
                os.replace(executable, target)
                return {
                    "updated": True,
                    "restart_required": True,
                    "version": info["remote_version"],
                    "executable": str(target),
                    "backup_dir": str(backup_dir),
                }
            except OSError as exc:
                staged_target = target.with_name(target.stem + "-updated" + target.suffix)
                shutil.copy2(executable, staged_target)
                return {
                    "updated": False,
                    "restart_required": True,
                    "staged_path": str(staged_target),
                    "error": f"Не удалось заменить запущенный EXE: {exc}. Новый файл сохранён: {staged_target}",
                }
        finally:
            shutil.rmtree(staging, ignore_errors=True)


__all__ = ["UpdateManager", "UpdateError", "UpdateConfirmationRequired", "is_newer_version", "version_tuple"]
