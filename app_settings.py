from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


class AppSettings:
    """Persistent application settings, profiles and optional autostart."""

    # Legacy storage folder: changing it would hide existing profiles/accounts.
    APP_NAME = "Zapret Guard"
    RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    RUN_VALUE = "ZapretGuard"

    def __init__(self, app_dir: Path) -> None:
        self.app_dir = Path(app_dir)
        self.portable_flag = self.app_dir / "utils" / "guard_portable.flag"
        self.portable = self.portable_flag.exists()
        self.path = self._settings_path()
        self.data: dict[str, Any] = {
            "profiles": {},
            "active_profile": "",
            "autostart": False,
            "portable": self.portable,
            "compact": False,
            "notifications": True,
            "favorites": [],
            "auto_connect": False,
            "global_hotkeys": True,
            "show_connection_timer": True,
        }
        self.load()

    def _settings_path(self) -> Path:
        if self.portable:
            return self.app_dir / "utils" / "guard_settings.json"
        local = Path(os.environ.get("LOCALAPPDATA", str(self.app_dir)))
        return local / self.APP_NAME / "settings.json"

    def load(self) -> None:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                self.data.update(saved)
        except (OSError, ValueError, TypeError):
            pass
        if not isinstance(self.data.get("profiles"), dict):
            self.data["profiles"] = {}
        if not isinstance(self.data.get("favorites"), list):
            self.data["favorites"] = []
        self.data["favorites"] = [str(item) for item in self.data["favorites"]]
        self.portable = bool(self.data.get("portable", self.portable))
        self.path = self._settings_path()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, self.path)

    @property
    def profiles(self) -> dict[str, dict[str, Any]]:
        return self.data["profiles"]

    def save_profile(self, name: str, values: dict[str, Any]) -> None:
        name = name.strip()
        if not name:
            raise ValueError("Введите название профиля")
        self.profiles[name] = dict(values)
        self.data["active_profile"] = name
        self.save()

    def delete_profile(self, name: str) -> None:
        self.profiles.pop(name, None)
        if self.data.get("active_profile") == name:
            self.data["active_profile"] = ""
        self.save()

    def apply_profile(self, name: str) -> dict[str, Any]:
        return dict(self.profiles.get(name, {}))

    def set_portable(self, enabled: bool) -> None:
        self.portable = bool(enabled)
        self.data["portable"] = self.portable
        if self.portable:
            self.portable_flag.parent.mkdir(parents=True, exist_ok=True)
            self.portable_flag.touch()
        else:
            try:
                self.portable_flag.unlink()
            except FileNotFoundError:
                pass
        self.path = self._settings_path()
        self.save()

    def set_preference(self, key: str, value: Any) -> None:
        self.data[key] = value
        self.save()

    def is_favorite(self, strategy: str) -> bool:
        return str(strategy) in self.data["favorites"]

    def toggle_favorite(self, strategy: str) -> bool:
        """Toggle a stable strategy title and return its new state."""
        strategy = str(strategy)
        favorites = self.data["favorites"]
        if strategy in favorites:
            favorites.remove(strategy)
            enabled = False
        else:
            favorites.append(strategy)
            enabled = True
        self.save()
        return enabled

    def autostart_command(self) -> str:
        if getattr(sys, "frozen", False):
            return subprocess.list2cmdline([sys.executable])
        script = self.app_dir / "zapret_guard.py"
        return subprocess.list2cmdline([sys.executable, str(script)])

    def set_autostart(self, enabled: bool) -> None:
        if os.name != "nt":
            raise OSError("Автозапуск доступен только в Windows")
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, self.RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key, self.RUN_VALUE, 0, winreg.REG_SZ, self.autostart_command()
                )
            else:
                try:
                    winreg.DeleteValue(key, self.RUN_VALUE)
                except FileNotFoundError:
                    pass
        self.data["autostart"] = bool(enabled)
        self.save()

    def autostart_enabled(self) -> bool:
        if os.name != "nt":
            return False
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self.RUN_KEY, 0, winreg.KEY_READ
            ) as key:
                winreg.QueryValueEx(key, self.RUN_VALUE)
                return True
        except (OSError, FileNotFoundError):
            return False

    def export_profile(self, name: str, destination: Path) -> None:
        if name not in self.profiles:
            raise KeyError(name)
        payload = {"name": name, "values": self.profiles[name]}
        Path(destination).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def import_profile(self, source: Path) -> str:
        payload = json.loads(Path(source).read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("values"), dict):
            raise ValueError("Некорректный файл профиля")
        name = str(payload.get("name") or Path(source).stem).strip()
        if not name:
            raise ValueError("В файле профиля отсутствует название")
        self.save_profile(name, payload["values"])
        return name
