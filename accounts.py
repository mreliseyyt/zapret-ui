"""Local PIN-protected accounts and per-account list snapshots.

PINs are never stored or logged in plaintext. Credentials are protected with
PBKDF2-HMAC-SHA256 and a random salt. This is a local convenience lock, not a
replacement for Windows user accounts or disk encryption.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app_info import APP_DATA_NAME


class AccountError(RuntimeError):
    pass


class AccountNotFound(AccountError):
    pass


class InvalidPIN(AccountError):
    pass


class AccountLocked(AccountError):
    def __init__(self, retry_after: float) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"Слишком много попыток. Попробуйте через {self.retry_after} сек.")


class AccountManager:
    ITERATIONS = 120_000
    MAX_ATTEMPTS = 5
    LOCK_SECONDS = 30

    def __init__(self, app_dir: str | os.PathLike[str], settings: Any) -> None:
        self.app_dir = Path(app_dir).resolve()
        self.settings = settings
        self._lock = threading.RLock()

    @property
    def storage_dir(self) -> Path:
        if getattr(self.settings, "portable", False):
            return self.app_dir / "utils" / "accounts"
        local = Path(os.environ.get("LOCALAPPDATA", str(self.app_dir)))
        return local / APP_DATA_NAME / "accounts"

    @property
    def path(self) -> Path:
        return self.storage_dir / "accounts.json"

    def _empty(self) -> dict[str, Any]:
        return {"version": 1, "active_account": "", "accounts": []}

    def _load_unlocked(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._empty()
        except (OSError, ValueError, TypeError) as exc:
            raise AccountError(f"Не удалось прочитать аккаунты: {exc}") from exc
        if not isinstance(value, dict) or not isinstance(value.get("accounts"), list):
            raise AccountError("Некорректный файл аккаунтов")
        value.setdefault("active_account", "")
        value.setdefault("version", 1)
        return value

    def _save_unlocked(self, value: dict[str, Any]) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        temporary_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.storage_dir,
                prefix="accounts.", suffix=".tmp", delete=False,
            ) as temporary:
                temporary_name = temporary.name
                json.dump(value, temporary, ensure_ascii=False, indent=2)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_name, self.path)
            temporary_name = None
        finally:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)

    @staticmethod
    def _public(account: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(account)
        for key in ("salt", "pin_hash", "failed_attempts", "locked_until"):
            result.pop(key, None)
        return result

    def _find_unlocked(self, value: dict[str, Any], name_or_id: str) -> dict[str, Any]:
        text = str(name_or_id).strip()
        for account in value["accounts"]:
            if account.get("id") == text or str(account.get("name", "")).casefold() == text.casefold():
                return account
        raise AccountNotFound("Аккаунт не найден")

    @staticmethod
    def _validate_name_pin(name: str, pin: str) -> tuple[str, str]:
        name = str(name).strip()
        pin = str(pin).strip()
        if not name:
            raise AccountError("Введите название аккаунта")
        if len(name) > 40:
            raise AccountError("Название слишком длинное")
        if not pin.isdigit() or not 4 <= len(pin) <= 8:
            raise InvalidPIN("PIN должен содержать 4–8 цифр")
        return name, pin

    @classmethod
    def _hash_pin(cls, pin: str, salt: bytes) -> str:
        return hashlib.pbkdf2_hmac(
            "sha256", pin.encode("utf-8"), salt, cls.ITERATIONS
        ).hex()

    def accounts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public(account) for account in self._load_unlocked()["accounts"]]

    def get(self, account_id: str) -> dict[str, Any]:
        with self._lock:
            account = self._find_unlocked(self._load_unlocked(), account_id)
            return self._public(account)

    def active_account(self) -> dict[str, Any] | None:
        with self._lock:
            value = self._load_unlocked()
            active_id = value.get("active_account", "")
            if not active_id:
                return None
            try:
                return self._public(self._find_unlocked(value, active_id))
            except AccountNotFound:
                return None

    def create(self, name: str, pin: str) -> dict[str, Any]:
        name, pin = self._validate_name_pin(name, pin)
        with self._lock:
            value = self._load_unlocked()
            if any(str(item.get("name", "")).casefold() == name.casefold() for item in value["accounts"]):
                raise AccountError("Аккаунт с таким названием уже существует")
            salt = secrets.token_bytes(16)
            account = {
                "id": uuid.uuid4().hex,
                "name": name,
                "salt": salt.hex(),
                "pin_hash": self._hash_pin(pin, salt),
                "iterations": self.ITERATIONS,
                "created_at": time.time(),
                "last_used": time.time(),
                "failed_attempts": 0,
                "locked_until": 0,
                "data": {},
            }
            value["accounts"].append(account)
            value["active_account"] = account["id"]
            self._save_unlocked(value)
            return self._public(account)

    def authenticate(self, name_or_id: str, pin: str) -> dict[str, Any]:
        pin = str(pin).strip()
        with self._lock:
            value = self._load_unlocked()
            account = self._find_unlocked(value, name_or_id)
            locked_until = float(account.get("locked_until", 0) or 0)
            if locked_until > time.time():
                raise AccountLocked(locked_until - time.time())
            salt = bytes.fromhex(account["salt"])
            iterations = int(account.get("iterations", self.ITERATIONS))
            candidate = hashlib.pbkdf2_hmac(
                "sha256", pin.encode("utf-8"), salt, iterations
            ).hex()
            if not hmac.compare_digest(candidate, account["pin_hash"]):
                account["failed_attempts"] = int(account.get("failed_attempts", 0)) + 1
                if account["failed_attempts"] >= self.MAX_ATTEMPTS:
                    account["locked_until"] = time.time() + self.LOCK_SECONDS
                    account["failed_attempts"] = 0
                    self._save_unlocked(value)
                    raise AccountLocked(self.LOCK_SECONDS)
                self._save_unlocked(value)
                raise InvalidPIN("Неверный PIN")
            account["failed_attempts"] = 0
            account["locked_until"] = 0
            account["last_used"] = time.time()
            value["active_account"] = account["id"]
            self._save_unlocked(value)
            return self._public(account)

    def set_active(self, account_id: str) -> dict[str, Any]:
        with self._lock:
            value = self._load_unlocked()
            account = self._find_unlocked(value, account_id)
            value["active_account"] = account["id"]
            self._save_unlocked(value)
            return self._public(account)

    def update_data(self, account_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            value = self._load_unlocked()
            account = self._find_unlocked(value, account_id)
            account["data"] = copy.deepcopy(dict(data))
            self._save_unlocked(value)
            return self._public(account)

    def delete(self, account_id: str) -> None:
        with self._lock:
            value = self._load_unlocked()
            account = self._find_unlocked(value, account_id)
            value["accounts"] = [item for item in value["accounts"] if item["id"] != account["id"]]
            if value.get("active_account") == account["id"]:
                value["active_account"] = ""
            self._save_unlocked(value)
            shutil.rmtree(self.account_data_dir(account["id"]), ignore_errors=True)

    def account_data_dir(self, account_id: str) -> Path:
        # IDs are generated internally; do not allow path traversal from callers.
        if (
            not isinstance(account_id, str) or len(account_id) != 32
            or not all(c in "0123456789abcdef" for c in account_id)
        ):
            raise AccountError("Некорректный ID аккаунта")
        return self.storage_dir / "data" / account_id

    def snapshot_lists(self, list_root: str | os.PathLike[str], account_id: str) -> int:
        source = Path(list_root).resolve()
        destination = self.account_data_dir(account_id) / "lists"
        if not source.is_dir():
            return 0
        temporary = destination.with_name(destination.name + ".tmp")
        shutil.rmtree(temporary, ignore_errors=True)
        temporary.mkdir(parents=True, exist_ok=True)
        count = 0
        try:
            for path in source.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in (".txt", ".backup"):
                    continue
                target = temporary / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                count += 1
            shutil.rmtree(destination, ignore_errors=True)
            os.replace(temporary, destination)
        finally:
            shutil.rmtree(temporary, ignore_errors=True)
        return count

    @staticmethod
    def _snapshot_files(directory: Path) -> dict[Path, Path]:
        if not directory.is_dir():
            return {}
        return {
            path.relative_to(directory): path
            for path in directory.rglob("*")
            if path.is_file() and path.suffix.lower() in (".txt", ".backup")
        }

    def restore_lists(
        self,
        list_root: str | os.PathLike[str],
        account_id: str,
        previous_account_id: str = "",
    ) -> dict[str, Any]:
        root = Path(list_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        target_files = self._snapshot_files(self.account_data_dir(account_id) / "lists")
        previous_files = (
            self._snapshot_files(self.account_data_dir(previous_account_id) / "lists")
            if previous_account_id else {}
        )
        removed: list[str] = []
        restored: list[str] = []
        # Remove files belonging only to the previous account, with backups.
        for relative in sorted(set(previous_files) - set(target_files)):
            destination = root / relative
            if destination.exists():
                backup = destination.with_name(destination.name + ".guard-backup")
                shutil.copy2(destination, backup)
                destination.unlink()
                removed.append(str(relative))
        for relative, source in target_files.items():
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                shutil.copy2(destination, destination.with_name(destination.name + ".guard-backup"))
            temporary = destination.with_name(destination.name + ".account-tmp")
            shutil.copy2(source, temporary)
            os.replace(temporary, destination)
            restored.append(str(relative))
        return {"restored": restored, "removed": removed}


__all__ = [
    "AccountManager", "AccountError", "AccountNotFound", "InvalidPIN",
    "AccountLocked",
]
