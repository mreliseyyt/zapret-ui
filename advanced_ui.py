from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from accounts import AccountManager, AccountError, InvalidPIN, AccountLocked
from app_info import (
    APP_AUTHOR,
    APP_NAME,
    APP_REPOSITORY,
    APP_VERSION,
    UPSTREAM_REPOSITORY,
    ZAPRET_VERSION,
)
from app_settings import AppSettings
from list_manager import ListManager
from legacy_converter import convert_legacy_arguments, needs_conversion
from service_manager import ServiceManager
from updater import UpdateManager
from strategy_catalog import (
    STRATEGIES,
    Strategy,
    discover_strategies,
    get_strategy,
    render_arguments,
    split_arguments,
)


APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)

_LEGACY_TITLES = {
    "standard": "Стандартная (YT + Discord)",
    "aggressive": "Агрессивная (если не грузит видео)",
    "discord": "Только Discord",
}
_LEGACY_BY_TITLE = {title: key for key, title in _LEGACY_TITLES.items()}


class CatalogCore:
    """Adapt the existing path/process core to the complete strategy catalog."""

    def __init__(self, legacy) -> None:
        self.legacy = legacy
        self.settings_root = (
            APP_DIR if (APP_DIR / "bin").is_dir() else legacy.resource_root
        )
        self.service = ServiceManager(self.settings_root)
        discovered = discover_strategies(APP_DIR)
        if not discovered:
            discovered = discover_strategies(legacy.resource_root)
        self.strategies = discovered or STRATEGIES
        converted = []
        for strategy in self.strategies:
            if needs_conversion(strategy.arguments, strategy.executable_name):
                strategy = Strategy(
                    key=strategy.key,
                    name=strategy.name,
                    source_file=strategy.source_file,
                    arguments=tuple(
                        convert_legacy_arguments(
                            strategy.arguments, self.legacy.resource(Path("bin"))
                        )
                    ),
                    executable_name="winws2.exe",
                    error=strategy.error,
                )
            converted.append(strategy)
        self.strategies = converted
        self._catalog_by_key = {strategy.key: strategy for strategy in self.strategies}
        self._catalog_by_title = {}
        for strategy in self.strategies:
            title = strategy.name
            if title in self._catalog_by_title:
                title = f"{strategy.name} ({strategy.source_file})"
            self._catalog_by_title[title] = strategy

    def __getattr__(self, name):
        return getattr(self.legacy, name)

    def strategy_titles(self) -> list[str]:
        return list(_LEGACY_TITLES.values()) + list(self._catalog_by_title)

    def default_strategy_title(self) -> str:
        return _LEGACY_TITLES["standard"]

    def strategy_key(self, title: str) -> str:
        if title in _LEGACY_BY_TITLE:
            return _LEGACY_BY_TITLE[title]
        strategy = self._catalog_by_title.get(title)
        return f"catalog:{strategy.key}" if strategy else "standard"

    def _catalog_strategy(self, key: str) -> Strategy:
        raw_key = key.split(":", 1)[1] if key.startswith("catalog:") else key
        if raw_key in self._catalog_by_key:
            return self._catalog_by_key[raw_key]
        return get_strategy(raw_key)

    def strategy_description(self, key: str) -> str:
        if key in _LEGACY_TITLES:
            return "Исходный предустановленный пресет приложения."
        strategy = self._catalog_strategy(key)
        error = f"; ошибка: {strategy.error}" if strategy.error else ""
        return (
            f"Источник: {strategy.source_file}; ядро: {strategy.executable_name}; "
            f"argv: {len(strategy.arguments)}{error}"
        )

    def executable_for(self, key: str) -> Path:
        if key in _LEGACY_TITLES:
            return self.legacy.executable
        strategy = self._catalog_strategy(key)
        if strategy.error:
            raise ValueError(f"{strategy.source_file}: {strategy.error}")
        executable = self.legacy.resource(Path("bin") / strategy.executable_name)
        if not executable.is_file():
            raise FileNotFoundError(
                f"Для стратегии {strategy.source_file} нужно {strategy.executable_name}. "
                f"Положите его в bin/. Сейчас доступен: {self.legacy.executable.name}"
            )
        return executable

    def _ensure_user_lists(self, lists_dir: Path) -> None:
        defaults = {
            "ipset-exclude-user.txt": "# User IP exclusions\n",
            "list-general-user.txt": "# User domains\n",
            "list-exclude-user.txt": "# User exclusions\n",
        }
        lists_dir.mkdir(parents=True, exist_ok=True)
        for name, content in defaults.items():
            path = lists_dir / name
            if not path.exists():
                path.write_text(content, encoding="utf-8")

    @staticmethod
    def _normalize_lua_path(argument: str, lua_dir: Path) -> str:
        prefix = "--lua-init=@"
        if not argument.startswith(prefix):
            return argument
        value = argument[len(prefix):].strip('"')
        normalized = value.replace("\\", "/")
        if normalized.startswith("../lua/") or normalized.startswith("lua/"):
            value = str(lua_dir / Path(normalized).name)
        return prefix + value

    def build_arguments(self, key: str) -> list[str]:
        if key in _LEGACY_TITLES:
            return self.legacy.build_arguments(key)
        strategy = self._catalog_strategy(key)
        if strategy.error:
            raise ValueError(f"{strategy.source_file}: {strategy.error}")
        game = self.service.get_game_filter_status()
        youtube = self.service.get_youtube_ws_status()
        lists_dir = self.legacy.resource(Path("lists"))
        lua_dir = self.legacy.resource(Path("lua"))
        self._ensure_user_lists(lists_dir)
        options = [
            self._normalize_lua_path(arg, lua_dir)
            for arg in split_arguments(youtube.get("options", ""))
        ]
        profile = [
            self._normalize_lua_path(arg, lua_dir)
            for arg in split_arguments(youtube.get("profile", ""))
        ]
        return render_arguments(
            strategy,
            self.legacy.resource(Path("bin")),
            lists_dir,
            lua_dir,
            game_tcp=game["game_filter_tcp"],
            game_udp=game["game_filter_udp"],
            youtube_options=options,
            youtube_profile=profile,
            domain_list=self.legacy.domain_list,
            game_filter=game["game_filter"],
        )


class AdvancedFeatures:
    """Additional tabs and actions mixed into the original desktop window."""

    def _build_advanced_ui(self) -> None:
        self.settings = AppSettings(APP_DIR)
        self.account_manager = AccountManager(APP_DIR, self.settings)
        self._account_unlocked = self.account_manager.active_account() is None
        self._account_busy = False
        self.service_manager = getattr(self.core, "service", None) or ServiceManager(
            self.core.resource_root
        )
        app_executable = (
            Path(sys.executable).resolve()
            if getattr(sys, "frozen", False)
            else (
                APP_DIR / "Zapret.exe"
                if (APP_DIR / "Zapret.exe").exists()
                else APP_DIR / "ZapretGuard.exe"
            )
        )
        self.update_manager = UpdateManager(APP_DIR, app_executable=app_executable)
        self._update_check_in_progress = False
        self._pending_update_result = None
        self._zapret_was_running = False
        self._list_dirty = False
        self.list_manager = ListManager(
            APP_DIR, Path(getattr(sys, "_MEIPASS", APP_DIR))
        )
        self._list_load_generation = 0
        self._current_list_encoding = "utf-8"
        self._compact_mode = False
        self._normal_geometry = "920x680"
        self._build_strategy_tab()
        self._build_list_manager_tab()
        self._build_settings_tab()
        self._build_tools_tab()
        self._build_service_tab()
        self._build_diagnostics_tab()
        self._build_accounts_tab()
        self._build_compact_frame()
        self._bind_app_hotkeys()
        self._refresh_profile_names()
        self._refresh_service_summary()
        self._build_modern_shell()
        self._last_content_signature = self._content_signature()
        self.after(2000, self._watch_content_changes)

    # ------------------------------------------------------------------
    # Strategies

    def _build_strategy_tab(self) -> None:
        tab = self.tabview.add("Стратегии")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(3, weight=1)
        ctk.CTkLabel(
            tab, text="Все стратегии из general*.bat", font=ctk.CTkFont(size=22, weight="bold")
        ).grid(row=0, column=0, padx=18, pady=(18, 8), sticky="w")
        self.strategy_search = ctk.CTkEntry(
            tab, placeholder_text="Поиск: ALT, SIMPLE, FAKE, EXP..."
        )
        self.strategy_search.grid(row=1, column=0, padx=18, pady=(0, 8), sticky="ew")
        self.strategy_search.bind("<KeyRelease>", self._filter_strategies)
        self.favorite_only_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            tab, text="Только избранное", variable=self.favorite_only_var,
            command=self._filter_strategies,
        ).grid(row=2, column=0, padx=18, pady=(0, 8), sticky="w")
        self.strategy_rows_frame = ctk.CTkScrollableFrame(tab)
        self.strategy_rows_frame.grid(row=3, column=0, padx=18, pady=(0, 12), sticky="nsew")
        self.strategy_rows = []
        for strategy in self.core.strategies:
            kernel_path = self.core.legacy.resource(Path("bin") / strategy.executable_name)
            kernel_note = "" if kernel_path.is_file() else f"  · нужно {strategy.executable_name}"
            row = ctk.CTkFrame(self.strategy_rows_frame, fg_color="transparent")
            button = ctk.CTkButton(
                row,
                text=f"{strategy.name}  ·  {strategy.source_file}{kernel_note}",
                anchor="w", command=lambda name=strategy.name: self.select_strategy(name),
            )
            button.pack(side="left", fill="x", expand=True, pady=3)
            favorite_button = ctk.CTkButton(
                row, text="☆", width=38, fg_color="transparent", text_color="#b6ef45",
                hover_color="#252a2e",
                command=lambda key=strategy.key: self.toggle_strategy_favorite(key),
            )
            favorite_button.pack(side="right", padx=4)
            row.pack(fill="x", pady=2)
            self.strategy_rows.append({
                "key": strategy.key, "name": strategy.name.lower(),
                "source": strategy.source_file.lower(), "frame": row,
                "favorite_button": favorite_button,
            })
        self._refresh_strategy_favorites()
        self.strategy_description_label = ctk.CTkLabel(
            tab, text="Выберите стратегию для запуска. ★ — добавить в избранное.",
            wraplength=850, justify="left"
        )
        self.strategy_description_label.grid(row=4, column=0, padx=18, pady=(0, 18), sticky="w")

    def _refresh_strategy_favorites(self) -> None:
        for row in self.strategy_rows:
            favorite = self.settings.is_favorite(row["key"])
            row["favorite_button"].configure(text="★" if favorite else "☆")
        self._filter_strategies()

    def toggle_strategy_favorite(self, key: str) -> None:
        enabled = self.settings.toggle_favorite(key)
        self._refresh_strategy_favorites()
        self._append_log(f"Избранное: {key} — {'добавлено' if enabled else 'удалено'}")

    def _filter_strategies(self, _event=None) -> None:
        query = self.strategy_search.get().strip().lower()
        favorites_only = bool(self.favorite_only_var.get())
        for row in self.strategy_rows:
            visible = query in row["name"] or query in row["source"]
            if favorites_only and not self.settings.is_favorite(row["key"]):
                visible = False
            if visible:
                row["frame"].pack(fill="x", pady=2)
            else:
                row["frame"].pack_forget()

    def select_strategy(self, title: str) -> None:
        self.preset_var.set(title)
        self._on_preset_user_change(title)
        self.tabview.set("Управление")

    # ------------------------------------------------------------------
    # All lists editor

    def _build_list_manager_tab(self) -> None:
        tab = self.tabview.add("Списки")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(3, weight=1)
        ctk.CTkLabel(
            tab, text="Редактор всех списков", font=ctk.CTkFont(size=22, weight="bold")
        ).grid(row=0, column=0, padx=18, pady=(18, 8), sticky="w")
        controls = ctk.CTkFrame(tab, fg_color="transparent")
        controls.grid(row=1, column=0, padx=18, pady=(0, 8), sticky="ew")
        self.list_file_var = ctk.StringVar(value="")
        self.list_file_menu = ctk.CTkOptionMenu(
            controls, variable=self.list_file_var, values=[],
            command=lambda _name: self._load_selected_list(), width=300,
        )
        self.list_file_menu.pack(side="left", padx=(0, 6))
        self.list_search = ctk.CTkEntry(controls, placeholder_text="Поиск файла", width=180)
        self.list_search.pack(side="left", padx=6)
        self.list_search.bind("<KeyRelease>", self._filter_list_files)
        ctk.CTkButton(controls, text="Обновить", command=self._refresh_list_files).pack(side="left", padx=3)
        ctk.CTkButton(controls, text="Новый", command=self._create_list).pack(side="left", padx=3)
        self.list_info_label = ctk.CTkLabel(tab, text="Выберите файл", anchor="w")
        self.list_info_label.grid(row=2, column=0, padx=18, pady=(0, 8), sticky="ew")
        self.list_editor = ctk.CTkTextbox(tab, wrap="none", font=ctk.CTkFont(family="Consolas", size=13))
        self.list_editor.grid(row=3, column=0, padx=18, pady=(0, 10), sticky="nsew")
        self.list_editor.bind("<KeyRelease>", lambda _event: setattr(self, "_list_dirty", True))
        buttons = ctk.CTkFrame(tab, fg_color="transparent")
        buttons.grid(row=4, column=0, padx=18, pady=(0, 18), sticky="ew")
        self.list_find_var = ctk.StringVar()
        ctk.CTkEntry(buttons, textvariable=self.list_find_var, placeholder_text="Поиск в тексте", width=150).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Найти", width=60, command=self._find_in_list).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Проверить", width=80, fg_color="gray", command=self._validate_selected_list).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Сохранить и перезапустить", command=self._save_selected_list).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Перечитать", fg_color="gray", command=self._load_selected_list).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Импорт", fg_color="gray", command=self._import_selected_list).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Экспорт", fg_color="gray", command=self._export_selected_list).pack(side="left", padx=3)
        self._refresh_list_files()

    def _refresh_list_files(self, select: str | None = None) -> None:
        self.list_manager.refresh()
        names = [str(path.relative_to(self.list_manager.root)) for path in self.list_manager.files()]
        self.list_file_menu.configure(values=names)
        selected = select or self.list_file_var.get()
        if selected not in names:
            selected = names[0] if names else ""
        self.list_file_var.set(selected)
        if selected:
            self._load_selected_list()
        else:
            self.list_info_label.configure(text="В папке lists нет текстовых списков")

    def _filter_list_files(self, _event=None) -> None:
        query = self.list_search.get().strip().lower()
        names = [
            str(path.relative_to(self.list_manager.root)) for path in self.list_manager.files()
            if query in str(path.relative_to(self.list_manager.root)).lower()
        ]
        self.list_file_menu.configure(values=names)

    def _load_selected_list(self) -> None:
        name = self.list_file_var.get()
        if not name:
            return
        self._list_load_generation += 1
        generation = self._list_load_generation
        self.list_info_label.configure(text=f"Загрузка {name}...")
        def done(result, error) -> None:
            if generation != self._list_load_generation:
                return
            if error:
                self.list_info_label.configure(text=f"Ошибка чтения: {error}")
                return
            self._current_list_encoding = result["encoding"]
            self._list_dirty = False
            self.list_editor.configure(state="normal")
            self.list_editor.delete("1.0", "end")
            self.list_editor.insert("1.0", result["text"])
            self.list_editor.configure(state="disabled")
            self.list_info_label.configure(
                text=(
                    f"{result['path']}  |  {result['size']} байт  |  "
                    f"{result['lines']} строк  |  {result['encoding']}"
                )
            )
        self._run_async(lambda: self.list_manager.read(name), done)

    def _save_selected_list(self) -> None:
        name = self.list_file_var.get()
        if not name:
            return
        content = self.list_editor.get("1.0", "end-1c")
        was_running = self.controller.running
        try:
            if was_running:
                self.stop_protection()
            result = self.list_manager.write(name, content, self._current_list_encoding)
            self._current_list_encoding = result["encoding"]
            self._list_dirty = False
            if name == "list-general.txt":
                self.domain_text.delete("1.0", "end")
                self.domain_text.insert("1.0", content)
            self.list_info_label.configure(text=f"Сохранено: {result['path']}")
            backup_note = f"; резервная копия: {result['backup_path']}" if result.get("backup_path") else ""
            self._append_log(f"Список сохранён: {name}{backup_note}")
        except Exception as exc:
            self.list_info_label.configure(text=f"Ошибка сохранения: {exc}")
        finally:
            if was_running:
                self.start_protection()

    def _find_in_list(self) -> None:
        query = self.list_find_var.get()
        if not query:
            return
        self.list_editor.configure(state="normal")
        position = self.list_editor.search(query, "1.0", stopindex="end")
        if position:
            self.list_editor.tag_remove("sel", "1.0", "end")
            self.list_editor.tag_add("sel", position, f"{position} + {len(query)}c")
            self.list_editor.see(position)
            self.list_info_label.configure(text=f"Найдено: {query}")
        else:
            self.list_info_label.configure(text=f"Не найдено: {query}")
        self.list_editor.configure(state="disabled")

    def _validate_selected_list(self) -> None:
        content = self.list_editor.get("1.0", "end-1c")
        result = self.list_manager.validate(content)
        lines = [f"Записей: {result['entries']}", f"Ошибок: {len(result['errors'])}"]
        lines.extend(result["errors"])
        lines.extend(result["warnings"])
        self.list_info_label.configure(text=" | ".join(lines[:3]))
        self._tool_message("\n".join(lines))

    def _create_list(self) -> None:
        name = ctk.CTkInputDialog(text="Имя нового .txt списка (можно с папкой)", title="Новый список").get_input()
        if not name:
            return
        try:
            path = self.list_manager.create(name)
            self._refresh_list_files(select=path.name)
        except Exception as exc:
            messagebox.showerror("Новый список", str(exc))

    def _import_selected_list(self) -> None:
        name = self.list_file_var.get()
        if not name:
            return
        filename = filedialog.askopenfilename(filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not filename:
            return
        try:
            data = Path(filename).read_bytes()
            content, encoding = self.list_manager._decode(data)
            was_running = self.controller.running
            if was_running:
                self.stop_protection()
            try:
                self.list_manager.write(name, content, encoding)
            finally:
                if was_running:
                    self.start_protection()
            self._current_list_encoding = encoding
            self._load_selected_list()
        except Exception as exc:
            messagebox.showerror("Импорт списка", str(exc))

    def _export_selected_list(self) -> None:
        name = self.list_file_var.get()
        if not name:
            return
        filename = filedialog.asksaveasfilename(defaultextension=".txt", initialfile=name)
        if not filename:
            return
        try:
            Path(filename).write_text(self.list_editor.get("1.0", "end-1c"), encoding="utf-8")
            self._append_log(f"Список экспортирован: {filename}")
        except Exception as exc:
            messagebox.showerror("Экспорт списка", str(exc))

    # ------------------------------------------------------------------
    # Settings and profiles

    def _build_settings_tab(self) -> None:
        tab = self.tabview.add("Настройки")
        tab.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            tab, text="Профили и поведение", font=ctk.CTkFont(size=22, weight="bold")
        ).grid(row=0, column=0, padx=18, pady=(18, 10), sticky="w")

        profiles = ctk.CTkFrame(tab)
        profiles.grid(row=1, column=0, padx=18, pady=(0, 12), sticky="ew")
        ctk.CTkLabel(profiles, text="Профиль:").pack(side="left", padx=(12, 6))
        self.profile_var = ctk.StringVar(value="")
        self.profile_menu = ctk.CTkOptionMenu(
            profiles, variable=self.profile_var, values=[], width=220
        )
        self.profile_menu.pack(side="left", padx=6)
        self.profile_name = ctk.CTkEntry(profiles, placeholder_text="Новый профиль", width=180)
        self.profile_name.pack(side="left", padx=6)
        ctk.CTkButton(profiles, text="Сохранить", command=self.save_current_profile).pack(
            side="left", padx=4
        )
        ctk.CTkButton(profiles, text="Применить", command=self.apply_selected_profile).pack(
            side="left", padx=4
        )
        ctk.CTkButton(profiles, text="Удалить", fg_color="gray", command=self.delete_selected_profile).pack(
            side="left", padx=4
        )

        self.autostart_switch = ctk.CTkSwitch(
            tab, text="Автозапуск с Windows", command=self.toggle_autostart
        )
        self.autostart_switch.grid(row=2, column=0, padx=24, pady=8, sticky="w")
        if self.settings.autostart_enabled():
            self.autostart_switch.select()
        self.portable_switch = ctk.CTkSwitch(
            tab, text="Портативный режим (настройки рядом с программой)", command=self.toggle_portable
        )
        self.portable_switch.grid(row=3, column=0, padx=24, pady=8, sticky="w")
        if self.settings.portable:
            self.portable_switch.select()
        self.compact_switch = ctk.CTkSwitch(
            tab, text="Компактный режим", command=self.toggle_compact
        )
        self.compact_switch.grid(row=4, column=0, padx=24, pady=8, sticky="w")
        self.notifications_switch = ctk.CTkSwitch(
            tab, text="Уведомления об ошибках", command=self.toggle_notifications
        )
        self.notifications_switch.grid(row=5, column=0, padx=24, pady=8, sticky="w")
        if self.settings.data.get("notifications", True):
            self.notifications_switch.select()
        self.auto_connect_switch = ctk.CTkSwitch(
            tab, text="Подключать защиту при запуске", command=self.toggle_auto_connect
        )
        self.auto_connect_switch.grid(row=6, column=0, padx=24, pady=8, sticky="w")
        if self.settings.data.get("auto_connect", False):
            self.auto_connect_switch.select()
        self.global_hotkeys_switch = ctk.CTkSwitch(
            tab, text="Глобальные горячие клавиши", command=self.toggle_global_hotkeys
        )
        self.global_hotkeys_switch.grid(row=7, column=0, padx=24, pady=8, sticky="w")
        if self.settings.data.get("global_hotkeys", True):
            self.global_hotkeys_switch.select()
        self.timer_switch = ctk.CTkSwitch(
            tab, text="Показывать время подключения", command=self.toggle_connection_timer
        )
        self.timer_switch.grid(row=8, column=0, padx=24, pady=8, sticky="w")
        if self.settings.data.get("show_connection_timer", True):
            self.timer_switch.select()
        ctk.CTkLabel(
            tab,
            text="Глобально: Ctrl+Alt+F9 — включить/выключить; Ctrl+Alt+F10 — свернуть/открыть; Ctrl+Alt+L — логи.",
            wraplength=850,
            justify="left",
        ).grid(row=9, column=0, padx=24, pady=12, sticky="w")

    def _refresh_profile_names(self) -> None:
        names = sorted(self.settings.profiles)
        self.profile_menu.configure(values=names)
        if self.profile_var.get() not in names:
            self.profile_var.set(names[0] if names else "")

    def _profile_values(self) -> dict:
        return {
            "strategy": self._preset_key(),
            "strategy_title": self.preset_var.get(),
            "game_filter": self.service_manager.get_game_filter_status(),
            "youtube_ws": self.service_manager.get_youtube_ws_mode(),
        }

    def save_current_profile(self) -> None:
        name = self.profile_name.get().strip() or self.profile_var.get().strip()
        if not name:
            messagebox.showinfo("Профиль", "Введите название профиля.")
            return
        try:
            self.settings.save_profile(name, self._profile_values())
            self.profile_var.set(name)
            self._refresh_profile_names()
            self._append_log(f"Профиль сохранён: {name}")
        except Exception as exc:
            messagebox.showerror("Профиль", str(exc))

    def apply_selected_profile(self) -> None:
        name = self.profile_var.get()
        if not name:
            return
        values = self.settings.apply_profile(name)
        self.settings.data["active_profile"] = name
        self.settings.save()
        title = values.get("strategy_title")
        if title:
            self.preset_var.set(title)
            self._on_preset_change(title)
        game = values.get("game_filter")
        if game:
            try:
                self.service_manager.set_game_filter(
                    game.get("mode", "disabled"),
                    game.get("tcp_range"),
                    game.get("udp_range"),
                )
            except Exception as exc:
                self._append_log(f"Ошибка применения game filter: {exc}")
        if values.get("youtube_ws"):
            try:
                self.service_manager.set_youtube_ws_mode(values["youtube_ws"])
            except Exception as exc:
                self._append_log(f"Ошибка применения YouTube WS: {exc}")
        if self.controller.running:
            self.restart_protection()
            self._append_log(f"Профиль применён и защита перезапущена: {name}")
        else:
            self._append_log(f"Профиль применён: {name}")
        self._refresh_service_summary()

    def delete_selected_profile(self) -> None:
        name = self.profile_var.get()
        if name and messagebox.askyesno("Профиль", f"Удалить профиль {name}?"):
            self.settings.delete_profile(name)
            self._refresh_profile_names()

    def toggle_autostart(self) -> None:
        enabled = self.autostart_switch.get() == 1
        try:
            self.settings.set_autostart(bool(enabled))
            self._append_log(f"Автозапуск: {'включён' if enabled else 'выключен'}")
        except Exception as exc:
            self.autostart_switch.deselect() if not enabled else self.autostart_switch.select()
            messagebox.showerror("Автозапуск", str(exc))

    def toggle_portable(self) -> None:
        enabled = self.portable_switch.get() == 1
        try:
            self.settings.set_portable(bool(enabled))
            self._append_log(f"Портативный режим: {'включён' if enabled else 'выключен'}")
        except Exception as exc:
            messagebox.showerror("Портативный режим", str(exc))

    def toggle_notifications(self) -> None:
        self.settings.set_preference("notifications", self.notifications_switch.get() == 1)

    def toggle_auto_connect(self) -> None:
        enabled = self.auto_connect_switch.get() == 1
        self.settings.set_preference("auto_connect", bool(enabled))
        self._append_log(f"Автоподключение: {'включено' if enabled else 'выключено'}")

    def toggle_global_hotkeys(self) -> None:
        enabled = self.global_hotkeys_switch.get() == 1
        self.settings.set_preference("global_hotkeys", bool(enabled))
        if hasattr(self, "_global_hotkeys"):
            if enabled:
                self._global_hotkeys.start()
            else:
                self._global_hotkeys.stop()
        self._append_log(f"Глобальные горячие клавиши: {'включены' if enabled else 'выключены'}")

    def toggle_connection_timer(self) -> None:
        enabled = self.timer_switch.get() == 1
        self.settings.set_preference("show_connection_timer", bool(enabled))

    def _bind_app_hotkeys(self) -> None:
        if os.name != "nt":
            self.bind_all("<Control-Alt-F9>", lambda _event: self.toggle_protection())
            self.bind_all(
                "<Control-Alt-F10>",
                lambda _event: self.hide_to_tray() if self.winfo_viewable() else self.show_window(),
            )

    def _content_signature(self) -> tuple:
        roots = []
        for root in (APP_DIR, getattr(self.core.legacy, "resource_root", APP_DIR)):
            if root not in roots:
                roots.append(root)
        files = {}
        for root in roots:
            for path in root.glob("*.bat"):
                files[path] = path
            lists = root / "lists"
            if lists.is_dir():
                for path in lists.rglob("*"):
                    if path.is_file() and path.suffix.lower() in (".txt", ".backup"):
                        files[path] = path
        signature = []
        for path in files.values():
            try:
                stat = path.stat()
                signature.append((str(path), stat.st_mtime_ns, stat.st_size))
            except OSError:
                continue
        return tuple(sorted(signature))

    def _watch_content_changes(self) -> None:
        if getattr(self, "_exiting", False):
            return
        try:
            signature = self._content_signature()
            if signature != self._last_content_signature and not getattr(self, "_account_busy", False):
                self.refresh_content(auto=True)
        except Exception as exc:
            self._append_log(f"Ошибка автообновления каталога: {exc}")
        self.after(2000, self._watch_content_changes)

    def refresh_content(self, auto: bool = False) -> None:
        """Reload bat strategies and list files without executing batch files."""
        selected = self.preset_var.get()
        try:
            self.tabview.set("Главная")
            self.tabview.delete("Стратегии")
        except Exception:
            # The tab may not exist yet during application construction.
            pass
        fresh = CatalogCore(self.core.legacy)
        self.core = fresh
        self.service_manager = fresh.service
        self._build_strategy_tab()
        self.list_manager.refresh()
        if not auto or not self._list_dirty:
            self._refresh_list_files()
        self._refresh_service_summary()
        if selected in self.core.strategy_titles():
            self.preset_var.set(selected)
            self._on_preset_change(selected)
        else:
            self.preset_var.set(self.core.default_strategy_title())
            self._on_preset_change(self.preset_var.get())
        self._last_content_signature = self._content_signature()
        if not auto:
            self._append_log("Стратегии и списки перечитаны")

    # ------------------------------------------------------------------
    # Import/export and compact mode

    def _build_tools_tab(self) -> None:
        tab = self.tabview.add("Инструменты")
        tab.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            tab, text="Файлы и профили", font=ctk.CTkFont(size=22, weight="bold")
        ).grid(row=0, column=0, padx=18, pady=(18, 12), sticky="w")
        ctk.CTkButton(tab, text="Импортировать список доменов", command=self.import_domains).grid(
            row=1, column=0, padx=18, pady=5, sticky="ew"
        )
        ctk.CTkButton(tab, text="Экспортировать список доменов", command=self.export_domains).grid(
            row=2, column=0, padx=18, pady=5, sticky="ew"
        )
        ctk.CTkButton(tab, text="Экспортировать лог", command=self.export_logs).grid(
            row=3, column=0, padx=18, pady=5, sticky="ew"
        )
        ctk.CTkButton(tab, text="Экспортировать выбранный профиль", command=self.export_profile).grid(
            row=4, column=0, padx=18, pady=5, sticky="ew"
        )
        ctk.CTkButton(tab, text="Импортировать профиль", command=self.import_profile).grid(
            row=5, column=0, padx=18, pady=5, sticky="ew"
        )
        ctk.CTkButton(tab, text="Проверить обновления", command=self.check_for_updates).grid(
            row=6, column=0, padx=18, pady=5, sticky="ew"
        )
        ctk.CTkButton(
            tab, text="Мой GitHub: mreliseyyt/zapret-ui",
            command=lambda: webbrowser.open(APP_REPOSITORY),
        ).grid(row=7, column=0, padx=18, pady=5, sticky="ew")
        ctk.CTkButton(
            tab, text="Исходный проект: Flowseal/zapret-discord-youtube",
            command=lambda: webbrowser.open(UPSTREAM_REPOSITORY),
        ).grid(row=8, column=0, padx=18, pady=5, sticky="ew")
        ctk.CTkButton(tab, text="Обновить стратегии и списки", command=self.refresh_content).grid(
            row=9, column=0, padx=18, pady=5, sticky="ew"
        )
        ctk.CTkButton(
            tab, text="Проверить сайты с выбранной стратегией",
            command=self.test_selected_strategy,
        ).grid(row=10, column=0, padx=18, pady=5, sticky="ew")
        self.tools_output = ctk.CTkTextbox(tab, height=220)
        self.tools_output.grid(row=11, column=0, padx=18, pady=12, sticky="nsew")
        tab.grid_rowconfigure(11, weight=1)

    def _notify_error(self, text: str) -> None:
        if not self.settings.data.get("notifications", True) or os.name != "nt":
            return
        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x10)

    def _tool_message(self, text: str) -> None:
        self.tools_output.configure(state="normal")
        self.tools_output.delete("1.0", "end")
        self.tools_output.insert("1.0", text)
        self.tools_output.configure(state="disabled")
        self._append_log(text.replace("\n", " | "))

    def import_domains(self) -> None:
        filename = filedialog.askopenfilename(filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not filename:
            return
        try:
            content = Path(filename).read_text(encoding="utf-8-sig")
            self.domain_text.delete("1.0", "end")
            self.domain_text.insert("1.0", content)
            self.save_domains()
        except Exception as exc:
            messagebox.showerror("Импорт доменов", str(exc))

    def export_domains(self) -> None:
        filename = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("Text files", "*.txt")])
        if not filename:
            return
        try:
            Path(filename).write_text(self.domain_text.get("1.0", "end-1c"), encoding="utf-8")
            self._tool_message(f"Список экспортирован: {filename}")
        except Exception as exc:
            messagebox.showerror("Экспорт доменов", str(exc))

    def export_logs(self) -> None:
        filename = filedialog.asksaveasfilename(defaultextension=".log", filetypes=[("Log files", "*.log"), ("Text files", "*.txt")])
        if not filename:
            return
        try:
            Path(filename).write_text(self.log_box.get("1.0", "end-1c"), encoding="utf-8")
            self._tool_message(f"Лог экспортирован: {filename}")
        except Exception as exc:
            messagebox.showerror("Экспорт лога", str(exc))

    def export_profile(self) -> None:
        name = self.profile_var.get()
        if not name:
            return
        filename = filedialog.asksaveasfilename(defaultextension=".json", initialfile=name + ".json")
        if not filename:
            return
        try:
            self.settings.export_profile(name, Path(filename))
            self._tool_message(f"Профиль экспортирован: {filename}")
        except Exception as exc:
            messagebox.showerror("Экспорт профиля", str(exc))

    def import_profile(self) -> None:
        filename = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
        if not filename:
            return
        try:
            name = self.settings.import_profile(Path(filename))
            self._refresh_profile_names()
            self.profile_var.set(name)
            self._tool_message(f"Профиль импортирован: {name}")
        except Exception as exc:
            messagebox.showerror("Импорт профиля", str(exc))

    def _run_async(self, function, callback) -> None:
        def worker() -> None:
            try:
                result = function()
                error = None
            except Exception as exc:
                result = None
                error = exc
            try:
                self.after(0, lambda: callback(result, error))
            except RuntimeError:
                # The window may already be closed while a large file is loading.
                pass
        threading.Thread(target=worker, daemon=True).start()

    def check_for_updates(self) -> None:
        if self._update_check_in_progress:
            return
        self._update_check_in_progress = True
        self._tool_message("Проверка обновлений приложения и zapret...")

        def done(result, error) -> None:
            self._update_check_in_progress = False
            if error:
                self._tool_message(f"Ошибка проверки: {error}")
                return
            self._pending_update_result = result
            self._tool_message(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            self._offer_app_update()

        self._run_async(self.update_manager.check_updates, done)

    def _offer_app_update(self) -> None:
        app = (self._pending_update_result or {}).get("app", {})
        if app.get("update_available"):
            if not app.get("available"):
                if messagebox.askyesno(
                    "Обновление программы",
                    f"Найдена версия {app.get('remote_version')}, но подходящего EXE/ZIP нет. Открыть страницу релиза?",
                ):
                    webbrowser.open(app.get("release_url") or app.get("download_url"))
            else:
                question = (
                    f"Достupno обновление Zapret Guard {app.get('remote_version')} "
                    f"(сейчас {app.get('local_version')}). Обновить программу через ваш GitHub?"
                )
                if messagebox.askyesno("Обновление программы", question):
                    self._run_async(
                        lambda: self.update_manager.update_app(confirmed=True),
                        self._app_update_done,
                    )
                    return
        self._offer_zapret_update()

    def _app_update_done(self, result, error) -> None:
        if error:
            self._tool_message(f"Ошибка обновления программы: {error}")
        else:
            self._tool_message(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            if result.get("updated"):
                messagebox.showinfo(
                    "Обновление программы",
                    "Файл обновлён. Перезапустите Zapret Guard, чтобы применить новую версию.",
                )
            elif result.get("staged_path"):
                messagebox.showwarning(
                    "Обновление программы",
                    f"EXE занят. Новый файл сохранён:\n{result['staged_path']}\n"
                    "Закройте программу и замените им старый EXE вручную.",
                )
        self._offer_zapret_update()

    def _offer_zapret_update(self) -> None:
        zapret = (self._pending_update_result or {}).get("zapret", {})
        if not zapret.get("update_available"):
            return
        if not zapret.get("available"):
            if messagebox.askyesno(
                "Обновление zapret",
                f"Найдена версия {zapret.get('remote_version')}, но подходящего архива нет. Открыть страницу релиза?",
            ):
                webbrowser.open(zapret.get("release_url") or zapret.get("download_url"))
            return
        question = (
            f"Достupno обновление zapret {zapret.get('remote_version')} "
            f"(сейчас {zapret.get('local_version')}). Обновить файлы zapret?\n"
            "Пользовательские списки и Zapret Guard файлы будут сохранены."
        )
        if not messagebox.askyesno("Обновление zapret", question):
            return
        self._zapret_was_running = self.controller.running
        if self._zapret_was_running:
            self.stop_protection()
        self._run_async(
            lambda: self.update_manager.update_zapret(confirmed=True),
            self._zapret_update_done,
        )

    def _zapret_update_done(self, result, error) -> None:
        if error:
            self._tool_message(f"Ошибка обновления zapret: {error}")
        else:
            self._tool_message(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            if result.get("updated"):
                self.refresh_content(auto=True)
                self._append_log(f"Zapret обновлён до {result.get('version')}")
        if self._zapret_was_running:
            self._zapret_was_running = False
            self.start_protection()

    # ------------------------------------------------------------------
    # Local accounts

    def _build_accounts_tab(self) -> None:
        tab = self.tabview.add("Аккаунты")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(5, weight=1)
        ctk.CTkLabel(
            tab, text="Твои локальные профили",
            font=ctk.CTkFont(size=24, weight="bold"), text_color="#f2f5f7",
        ).grid(row=0, column=0, padx=20, pady=(20, 4), sticky="w")
        ctk.CTkLabel(
            tab, text="Отдельная стратегия, настройки и списки для каждого профиля",
            text_color="#687078",
        ).grid(row=1, column=0, padx=20, pady=(0, 12), sticky="w")
        self.account_status_label = ctk.CTkLabel(
            tab, text="", wraplength=850, justify="left", anchor="w"
        )
        self.account_status_label.grid(row=2, column=0, padx=20, pady=(0, 12), sticky="ew")

        create = ctk.CTkFrame(tab, fg_color="#1b2024", corner_radius=14)
        create.grid(row=3, column=0, padx=20, pady=(0, 10), sticky="ew")
        ctk.CTkLabel(create, text="Новый профиль", font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=14, pady=(12, 8))
        create_fields = ctk.CTkFrame(create, fg_color="transparent")
        create_fields.pack(fill="x", padx=14, pady=(0, 12))
        self.account_name_entry = ctk.CTkEntry(create_fields, placeholder_text="Название аккаунта", width=190)
        self.account_name_entry.pack(side="left", padx=(0, 6))
        self.account_create_pin = ctk.CTkEntry(
            create_fields, placeholder_text="PIN 4–8 цифр", show="•", width=130
        )
        self.account_create_pin.pack(side="left", padx=6)
        ctk.CTkButton(
            create_fields, text="＋ Создать", command=self.create_account,
            fg_color="#b6ef45", text_color="#171a1d", hover_color="#c8ff62",
        ).pack(side="left", padx=6)

        select = ctk.CTkFrame(tab, fg_color="#1b2024", corner_radius=14)
        select.grid(row=4, column=0, padx=20, pady=(0, 12), sticky="ew")
        select_fields = ctk.CTkFrame(select, fg_color="transparent")
        select_fields.pack(fill="x", padx=14, pady=12)
        ctk.CTkLabel(select_fields, text="Вход:").pack(side="left", padx=(0, 8))
        self.account_var = ctk.StringVar(value="")
        self.account_menu = ctk.CTkOptionMenu(
            select_fields, variable=self.account_var, values=[], width=170
        )
        self.account_menu.pack(side="left", padx=5)
        self.account_pin_entry = ctk.CTkEntry(
            select_fields, placeholder_text="PIN аккаунта", show="•", width=125
        )
        self.account_pin_entry.pack(side="left", padx=5)
        ctk.CTkButton(
            select_fields, text="Войти / переключиться", command=self.switch_account
        ).pack(side="left", padx=5)

        self.account_cards_frame = ctk.CTkScrollableFrame(tab, fg_color="#14181b")
        self.account_cards_frame.grid(row=5, column=0, padx=20, pady=(0, 12), sticky="nsew")
        self.account_cards = []

        buttons = ctk.CTkFrame(tab, fg_color="transparent")
        buttons.grid(row=6, column=0, padx=20, pady=(0, 10), sticky="ew")
        ctk.CTkButton(buttons, text="Сохранить текущие настройки", command=self.save_active_account).pack(side="left", padx=4)
        ctk.CTkButton(buttons, text="Обновить", fg_color="gray", command=self._refresh_accounts).pack(side="left", padx=4)
        ctk.CTkButton(buttons, text="Удалить аккаунт", fg_color="#c84d5a", command=self.delete_account).pack(side="left", padx=4)
        ctk.CTkLabel(
            tab,
            text="PIN хранится только в виде PBKDF2-хэша. После 5 ошибок вход блокируется на 30 секунд.",
            wraplength=850, justify="left", text_color="#687078",
        ).grid(row=7, column=0, padx=20, pady=(0, 18), sticky="w")
        self._refresh_accounts()

    def _set_account_status(self, text: str, error: bool = False) -> None:
        self.account_status_label.configure(
            text=text, text_color="#f08080" if error else "#b6ef45"
        )

    @staticmethod
    def _account_initials(name: str) -> str:
        parts = [part for part in str(name).split() if part]
        if not parts:
            return "G"
        return "".join(part[0] for part in parts[:2]).upper()

    def _refresh_account_header(self) -> None:
        if not hasattr(self, "home_account_name"):
            return
        try:
            active = self.account_manager.active_account()
        except Exception:
            active = None
        if active is None:
            name, initials, status = "Гость", "G", "локальный режим"
            color = "#343c42"
        else:
            name = active["name"]
            initials = self._account_initials(name)
            if self._account_unlocked:
                status, color = "активен · локально", "#b6ef45"
            else:
                status, color = "заблокирован · PIN", "#f0b45a"
        self.home_account_name.configure(text=name)
        self.home_account_status.configure(text=status)
        self.home_account_avatar.configure(text=initials)
        self.home_account_avatar_frame.configure(fg_color=color)

    def _account_list_count(self, account_id: str) -> int:
        try:
            directory = self.account_manager.account_data_dir(account_id) / "lists"
            return sum(
                1 for path in directory.rglob("*")
                if path.is_file() and path.suffix.lower() in (".txt", ".backup")
            )
        except Exception:
            return 0

    def _select_account_card(self, name: str) -> None:
        self.account_var.set(name)
        self.account_pin_entry.focus_set()

    def _delete_account_card(self, name: str) -> None:
        self.account_var.set(name)
        self.delete_account()

    def _rebuild_account_cards(self, accounts: list[dict], active: dict | None) -> None:
        for child in self.account_cards_frame.winfo_children():
            child.destroy()
        self.account_cards.clear()
        if not accounts:
            ctk.CTkLabel(
                self.account_cards_frame,
                text="Пока нет локальных профилей.\nСоздайте первый аккаунт выше.",
                text_color="#687078", font=ctk.CTkFont(size=15),
            ).pack(pady=35)
            return
        for account in accounts:
            is_active = bool(active and active["id"] == account["id"])
            card = ctk.CTkFrame(
                self.account_cards_frame,
                fg_color="#293318" if is_active else "#1b2024",
                corner_radius=14,
            )
            card.pack(fill="x", padx=8, pady=6)
            row = ctk.CTkFrame(card, fg_color="transparent")
            row.pack(fill="x", padx=12, pady=10)
            avatar = ctk.CTkFrame(
                row, width=44, height=44, corner_radius=22,
                fg_color="#b6ef45" if is_active else "#343c42",
            )
            avatar.pack(side="left", padx=(0, 12))
            avatar.pack_propagate(False)
            ctk.CTkLabel(
                avatar, text=self._account_initials(account["name"]),
                text_color="#171a1d" if is_active else "#d7dee3",
                font=ctk.CTkFont(size=16, weight="bold"),
            ).pack(expand=True)
            details = ctk.CTkFrame(row, fg_color="transparent")
            details.pack(side="left", fill="x", expand=True)
            ctk.CTkLabel(
                details, text=account["name"],
                font=ctk.CTkFont(size=16, weight="bold"),
                text_color="#f2f5f7" if is_active else "#d7dee3",
            ).pack(anchor="w")
            strategy = account.get("data", {}).get("strategy_title", "Стратегия не задана")
            ctk.CTkLabel(
                details, text=strategy, text_color="#a8b0bc", anchor="w"
            ).pack(anchor="w", pady=(2, 0))
            status = (
                "Активен" if is_active and self._account_unlocked
                else "Заблокирован · PIN" if is_active
                else "Локальный профиль"
            )
            ctk.CTkLabel(
                details,
                text=f"{status}  ·  {self._account_list_count(account['id'])} файлов списков",
                text_color="#b6ef45" if is_active else "#687078",
                font=ctk.CTkFont(size=12),
            ).pack(anchor="w", pady=(4, 0))
            ctk.CTkButton(
                row, text="Выбрать", width=82, fg_color="#343c42",
                command=lambda name=account["name"]: self._select_account_card(name),
            ).pack(side="right", padx=4)
            ctk.CTkButton(
                row, text="×", width=34, fg_color="transparent", text_color="#f08080",
                hover_color="#3a2529",
                command=lambda name=account["name"]: self._delete_account_card(name),
            ).pack(side="right", padx=2)
            self.account_cards.append(card)

    def _refresh_accounts(self) -> None:
        try:
            accounts = self.account_manager.accounts()
            active = self.account_manager.active_account()
        except Exception as exc:
            self._set_account_status(str(exc), error=True)
            return
        names = sorted(account["name"] for account in accounts)
        selected = self.account_var.get()
        self.account_menu.configure(values=names)
        if selected not in names:
            selected = names[0] if names else ""
        self.account_var.set(selected)
        if active is None:
            text = "Гость: отдельный аккаунт не выбран"
        elif self._account_unlocked:
            text = f"Активный аккаунт: {active['name']}"
        else:
            text = f"Заблокирован: {active['name']} — выполните вход с PIN"
        self._set_account_status(text)
        self._rebuild_account_cards(accounts, active)
        self._refresh_account_header()

    def _account_values(self) -> dict:
        values = self._profile_values()
        for key, default in (
            ("compact", False), ("notifications", True), ("auto_connect", False),
            ("global_hotkeys", True), ("show_connection_timer", True),
        ):
            values[key] = self.settings.data.get(key, default)
        return values

    def _apply_account_data(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        title = data.get("strategy_title", "")
        if not title and data.get("strategy"):
            key = str(data["strategy"])
            for candidate in self.core.strategy_titles():
                if self.core.strategy_key(candidate) == key:
                    title = candidate
                    break
        if title:
            self.preset_var.set(title)
            self._on_preset_change(title)
        game = data.get("game_filter")
        if isinstance(game, dict):
            self.service_manager.set_game_filter(
                game.get("mode", "disabled"), game.get("tcp_range"), game.get("udp_range")
            )
        ws_mode = data.get("youtube_ws")
        if isinstance(ws_mode, dict):
            ws_mode = ws_mode.get("mode")
        if ws_mode:
            self.service_manager.set_youtube_ws_mode(ws_mode)
        for key, default in (
            ("compact", False), ("notifications", True), ("auto_connect", False),
            ("global_hotkeys", True), ("show_connection_timer", True),
        ):
            self.settings.data[key] = bool(data.get(key, default))
        self.settings.save()
        for attribute, key in (
            ("compact_switch", "compact"), ("notifications_switch", "notifications"),
            ("auto_connect_switch", "auto_connect"),
            ("global_hotkeys_switch", "global_hotkeys"),
            ("timer_switch", "show_connection_timer"),
        ):
            if hasattr(self, attribute):
                switch = getattr(self, attribute)
                if self.settings.data[key]:
                    switch.select()
                else:
                    switch.deselect()
        if hasattr(self, "_compact_mode") and self._compact_mode != self.settings.data["compact"]:
            self.toggle_compact()
        if hasattr(self, "_global_hotkeys"):
            if self.settings.data["global_hotkeys"]:
                self._global_hotkeys.start()
            else:
                self._global_hotkeys.stop()
        self._refresh_service_summary()

    def _save_account_snapshot(self, account_id: str) -> int:
        self.account_manager.update_data(account_id, self._account_values())
        return self.account_manager.snapshot_lists(self.list_manager.root, account_id)

    def save_active_account(self) -> None:
        if self._account_busy:
            return
        active = self.account_manager.active_account()
        if active is None:
            self._set_account_status("Сначала создайте или выберите аккаунт", error=True)
            return
        if not self._account_unlocked:
            self._set_account_status("Сначала выполните вход с PIN", error=True)
            return
        self._account_busy = True
        account_id = active["id"]
        data = self._account_values()

        def worker() -> int:
            self.account_manager.update_data(account_id, data)
            return self.account_manager.snapshot_lists(self.list_manager.root, account_id)

        def done(count, error) -> None:
            self._account_busy = False
            if error:
                self._set_account_status(f"Ошибка сохранения: {error}", error=True)
            else:
                self._set_account_status(f"Сохранено: {count} файлов списков")
                self._refresh_accounts()

        self._run_async(worker, done)

    def create_account(self) -> None:
        if self._account_busy:
            return
        name = self.account_name_entry.get().strip()
        pin = self.account_create_pin.get().strip()
        self._account_busy = True
        try:
            previous = self.account_manager.active_account()
            if previous and self._account_unlocked:
                self._save_account_snapshot(previous["id"])
            account = self.account_manager.create(name, pin)
            self._account_unlocked = True
            self.account_manager.update_data(account["id"], self._account_values())
            self.account_manager.snapshot_lists(self.list_manager.root, account["id"])
            self.account_name_entry.delete(0, "end")
            self.account_create_pin.delete(0, "end")
            self._refresh_accounts()
            self.account_var.set(account["name"])
            self._account_busy = False
            self._set_account_status(f"Аккаунт создан и активирован: {account['name']}")
        except Exception as exc:
            self._account_busy = False
            self._set_account_status(str(exc), error=True)

    def switch_account(self) -> None:
        if self._account_busy:
            return
        name = self.account_var.get().strip()
        pin = self.account_pin_entry.get().strip()
        if not name or not pin:
            self._set_account_status("Выберите аккаунт и введите PIN", error=True)
            return
        if not messagebox.askyesno(
            "Смена аккаунта",
            "Выполнить вход и применить стратегию, настройки и списки этого аккаунта?",
        ):
            return
        self._account_busy = True
        previous = self.account_manager.active_account()
        was_unlocked = self._account_unlocked
        try:
            account = self.account_manager.authenticate(name, pin)
        except Exception as exc:
            self._account_busy = False
            self._set_account_status(str(exc), error=True)
            return
        previous_id = previous["id"] if previous else ""
        was_running = self.controller.running
        try:
            if previous_id:
                self._save_account_snapshot(previous_id)
            if was_running:
                self.stop_protection()
            result = self.account_manager.restore_lists(
                self.list_manager.root, account["id"], previous_id
            )
            self._apply_account_data(account.get("data", {}))
            self._account_unlocked = True
            self.account_pin_entry.delete(0, "end")
            self._refresh_accounts()
            self._refresh_list_files()
            self._load_domain_list()
            if was_running:
                self.start_protection()
            self._account_busy = False
            self._set_account_status(
                f"Активен: {account['name']}; списков применено: {len(result['restored'])}"
            )
        except Exception as exc:
            if previous:
                try:
                    self.account_manager.set_active(previous["id"])
                    self.account_manager.restore_lists(
                        self.list_manager.root, previous["id"], account["id"]
                    )
                    self._apply_account_data(previous.get("data", {}))
                except Exception:
                    pass
            self._account_unlocked = was_unlocked
            if was_running:
                self.start_protection()
            self._account_busy = False
            self._set_account_status(f"Не удалось переключиться: {exc}", error=True)

    def delete_account(self) -> None:
        name = self.account_var.get().strip()
        if not name:
            return
        try:
            account = next(item for item in self.account_manager.accounts() if item["name"] == name)
        except StopIteration:
            self._set_account_status("Аккаунт не найден", error=True)
            return
        if not messagebox.askyesno("Удаление аккаунта", f"Удалить аккаунт {name} и его снимки списков?"):
            return
        try:
            self.account_manager.delete(account["id"])
            if self.account_manager.active_account() is None:
                self._account_unlocked = True
            self._refresh_accounts()
            self._set_account_status(f"Аккаунт удалён: {name}")
        except Exception as exc:
            self._set_account_status(str(exc), error=True)

    # ------------------------------------------------------------------
    # Modern dark shell

    def _build_modern_shell(self) -> None:
        self.configure(fg_color="#101214")
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.sidebar = ctk.CTkFrame(self, width=220, fg_color="#171a1d", corner_radius=0)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_columnconfigure(0, weight=1)
        self.tabview.grid(row=0, column=1, padx=18, pady=18, sticky="nsew")
        try:
            self.tabview._segmented_button.grid_remove()
        except (AttributeError, RuntimeError):
            pass

        logo = ctk.CTkFrame(self.sidebar, width=48, height=48, fg_color="#b6ef45", corner_radius=12)
        logo.pack(padx=20, pady=(24, 8))
        ctk.CTkLabel(logo, text="ZG", text_color="#171a1d", font=ctk.CTkFont(size=20, weight="bold")).pack(expand=True)
        ctk.CTkLabel(self.sidebar, text="ZAPRET", font=ctk.CTkFont(size=22, weight="bold"), text_color="#f2f5f7").pack(pady=(0, 24))
        self.modern_nav_buttons = {}
        for label, tab_name in (
            ("Главная", "Главная"),
            ("Аккаунты", "Аккаунты"),
            ("Управление", "Управление"),
            ("Стратегии", "Стратегии"),
            ("Списки", "Списки"),
            ("Службы", "Службы"),
            ("Настройки", "Настройки"),
            ("Диагностика", "Диагностика"),
            ("Инструменты", "Инструменты"),
            ("Логи", "Консоль / Логи"),
        ):
            button = ctk.CTkButton(
                self.sidebar, text=label, anchor="w", height=42,
                fg_color="transparent", text_color="#a8b0bc", hover_color="#252a2e",
                command=lambda name=tab_name: self._show_modern_tab(name),
            )
            button.pack(fill="x", padx=12, pady=3)
            self.modern_nav_buttons[tab_name] = button
        self.sidebar_version_label = ctk.CTkLabel(
            self.sidebar,
            text=f"{APP_NAME} {APP_VERSION}  |  ядро {self.service_manager.get_local_version()}",
            text_color="#687078",
        )
        self.sidebar_version_label.pack(side="bottom", pady=(18, 2))
        ctk.CTkLabel(
            self.sidebar, text=f"автор: {APP_AUTHOR}", text_color="#687078",
            font=ctk.CTkFont(size=11),
        ).pack(side="bottom", pady=(0, 18))

        home = self.tabview.add("Главная")
        home.grid_columnconfigure(0, weight=1)
        home.grid_rowconfigure(0, weight=0)
        home.grid_rowconfigure(1, weight=1)
        header_bar = ctk.CTkFrame(home, fg_color="transparent")
        header_bar.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 12))
        ctk.CTkLabel(
            header_bar, text="ОБЗОР ЗАЩИТЫ",
            font=ctk.CTkFont(size=13, weight="bold"), text_color="#687078",
        ).pack(side="left")
        self.home_account_frame = ctk.CTkFrame(
            header_bar, width=260, height=64, fg_color="#1b2024", corner_radius=16
        )
        self.home_account_frame.pack(side="right")
        self.home_account_frame.pack_propagate(False)
        self.home_account_avatar_frame = ctk.CTkFrame(
            self.home_account_frame, width=42, height=42, corner_radius=21,
            fg_color="#343c42",
        )
        self.home_account_avatar_frame.pack(side="left", padx=(10, 8), pady=10)
        self.home_account_avatar_frame.pack_propagate(False)
        self.home_account_avatar = ctk.CTkLabel(
            self.home_account_avatar_frame, text="G", text_color="#d7dee3",
            font=ctk.CTkFont(size=14, weight="bold"),
        )
        self.home_account_avatar.pack(expand=True)
        home_account_text = ctk.CTkFrame(self.home_account_frame, fg_color="transparent")
        home_account_text.pack(side="left", fill="x", expand=True)
        self.home_account_name = ctk.CTkLabel(
            home_account_text, text="Гость", anchor="w", wraplength=130,
            font=ctk.CTkFont(size=14, weight="bold"), text_color="#f2f5f7",
        )
        self.home_account_name.pack(anchor="w")
        self.home_account_status = ctk.CTkLabel(
            home_account_text, text="локальный режим", anchor="w", wraplength=130,
            font=ctk.CTkFont(size=10), text_color="#687078",
        )
        self.home_account_status.pack(anchor="w")
        ctk.CTkButton(
            self.home_account_frame, text="↗", width=28, fg_color="transparent",
            text_color="#a8b0bc", hover_color="#293318",
            command=lambda: self._show_modern_tab("Аккаунты"),
        ).pack(side="right", padx=8)

        dashboard = ctk.CTkFrame(home, fg_color="#171c20", corner_radius=20)
        dashboard.grid(row=1, column=0, sticky="nsew", padx=24, pady=(0, 24))
        dashboard.grid_columnconfigure(0, weight=1)
        dashboard.grid_rowconfigure(0, weight=1)
        center = ctk.CTkFrame(dashboard, fg_color="transparent")
        center.grid(row=0, column=0, pady=18)
        ctk.CTkLabel(
            center, text="СТАТУС ПОДКЛЮЧЕНИЯ",
            font=ctk.CTkFont(size=11, weight="bold"), text_color="#687078",
        ).pack(pady=(0, 10))
        power_wrap = ctk.CTkFrame(center, width=190, height=190, fg_color="transparent")
        power_wrap.pack(pady=(0, 14))
        power_wrap.pack_propagate(False)
        self.modern_power_button = ctk.CTkButton(
            power_wrap, text="", width=190, height=190, corner_radius=95,
            fg_color="#242a2e", hover_color="#343c42", text_color="#d7dee3",
            command=self.toggle_protection,
        )
        self.modern_power_button.pack(expand=True)
        self.modern_power_icon = ctk.CTkLabel(
            power_wrap, text="⏻", font=ctk.CTkFont(size=42),
            text_color="#d7dee3", fg_color="#242a2e", cursor="hand2",
        )
        self.modern_power_icon.place(relx=0.5, rely=0.5, anchor="center")
        self.modern_power_icon.bind("<Button-1>", lambda _event: self.toggle_protection())
        self.modern_status_label = ctk.CTkLabel(
            center, text="Нажмите для подключения", text_color="#a8b0bc",
            font=ctk.CTkFont(size=20, weight="bold"),
        )
        self.modern_status_label.pack(pady=(0, 8))
        self.modern_strategy_label = ctk.CTkLabel(
            center, text=self.preset_var.get(), text_color="#687078",
            font=ctk.CTkFont(size=13),
        )
        self.modern_strategy_label.pack(pady=(0, 8))
        self.modern_timer_label = ctk.CTkLabel(
            center, text="--:--:--", text_color="#b6ef45",
            font=ctk.CTkFont(family="Consolas", size=15),
        )
        self.modern_timer_label.pack(pady=(0, 14))
        quick = ctk.CTkFrame(center, fg_color="transparent")
        quick.pack()
        ctk.CTkButton(quick, text="Стратегии", height=36, fg_color="#252b2f", command=lambda: self._show_modern_tab("Стратегии")).pack(side="left", padx=5)
        ctk.CTkButton(quick, text="Списки", height=36, fg_color="#252b2f", command=lambda: self._show_modern_tab("Списки")).pack(side="left", padx=5)
        ctk.CTkButton(quick, text="Логи", height=36, fg_color="#252b2f", command=lambda: self._show_modern_tab("Консоль / Логи")).pack(side="left", padx=5)
        self._show_modern_tab("Главная")
        self._set_running(self.controller.running)
        self._refresh_account_header()

    def _show_modern_tab(self, name: str) -> None:
        self.tabview.set(name)
        for tab_name, button in self.modern_nav_buttons.items():
            active = tab_name == name
            button.configure(
                fg_color="#293318" if active else "transparent",
                text_color="#b6ef45" if active else "#a8b0bc",
            )

    def _build_compact_frame(self) -> None:
        self.compact_frame = ctk.CTkFrame(self)
        self.compact_frame.grid(row=0, column=0, padx=18, pady=18, sticky="nsew")
        self.compact_frame.grid_remove()
        self.compact_label = ctk.CTkLabel(self.compact_frame, text="Отключено")
        self.compact_label.pack(pady=18)
        self.compact_timer_label = ctk.CTkLabel(self.compact_frame, text="--:--:--")
        self.compact_timer_label.pack(pady=2)
        ctk.CTkButton(self.compact_frame, text="Подключить / Отключить", command=self.toggle_protection).pack(pady=5)
        ctk.CTkButton(self.compact_frame, text="Развернуть", command=self.toggle_compact).pack(pady=5)

    def toggle_compact(self) -> None:
        self._compact_mode = not self._compact_mode
        if hasattr(self, "compact_switch"):
            self.compact_switch.select() if self._compact_mode else self.compact_switch.deselect()
        if self._compact_mode:
            self._normal_geometry = self.geometry()
            self.tabview.grid_remove()
            if hasattr(self, "sidebar"):
                self.sidebar.grid_remove()
            self.compact_frame.grid(row=0, column=1, padx=18, pady=18, sticky="nsew")
            self.geometry("520x240")
        else:
            self.compact_frame.grid_remove()
            if hasattr(self, "sidebar"):
                self.sidebar.grid(row=0, column=0, sticky="nsew")
            self.tabview.grid(row=0, column=1, padx=18, pady=18, sticky="nsew")
            self.geometry(self._normal_geometry)

    # ------------------------------------------------------------------
    # Service and diagnostics tabs are implemented below.

    def _build_service_tab(self) -> None:
        tab = self.tabview.add("Службы")
        tab.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(tab, text="Функции service.bat", font=ctk.CTkFont(size=22, weight="bold")).grid(
            row=0, column=0, padx=18, pady=(18, 10), sticky="w"
        )
        self.service_output = ctk.CTkTextbox(tab, height=260)
        self.service_output.grid(row=1, column=0, padx=18, pady=(0, 10), sticky="nsew")
        tab.grid_rowconfigure(1, weight=1)
        buttons = ctk.CTkFrame(tab, fg_color="transparent")
        buttons.grid(row=2, column=0, padx=18, pady=(0, 18), sticky="ew")
        ctk.CTkButton(buttons, text="Статус", command=self._refresh_service_summary).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Очистить старые winws", command=self._stop_stale_winws).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Диагностика", command=self._run_diagnostics).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Удалить службы", fg_color="#c84d5a", command=self._remove_services).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Удалить конфликты", fg_color="#c84d5a", command=self._remove_conflicting_services).pack(side="left", padx=3)
        ctk.CTkButton(buttons, text="Очистить кэш Discord", fg_color="gray", command=self._clear_discord_cache).pack(side="left", padx=3)
        self._build_service_settings(tab)

    def _build_service_settings(self, tab) -> None:
        settings = ctk.CTkScrollableFrame(tab, height=360)
        settings.grid(row=3, column=0, padx=18, pady=(0, 18), sticky="nsew")
        tab.grid_rowconfigure(3, weight=1)
        ctk.CTkLabel(settings, text="Game Filter").pack(anchor="w", padx=8, pady=(8, 2))
        self.game_mode_var = ctk.StringVar(value=self.service_manager.get_game_filter_status()["mode"])
        ctk.CTkOptionMenu(settings, variable=self.game_mode_var, values=["disabled", "all", "tcp", "udp"]).pack(fill="x", padx=8, pady=3)
        self.game_tcp_var = ctk.StringVar(value=self.service_manager.get_game_filter_status()["tcp_range"])
        self.game_udp_var = ctk.StringVar(value=self.service_manager.get_game_filter_status()["udp_range"])
        ctk.CTkEntry(settings, textvariable=self.game_tcp_var, placeholder_text="TCP range").pack(fill="x", padx=8, pady=3)
        ctk.CTkEntry(settings, textvariable=self.game_udp_var, placeholder_text="UDP range").pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Сохранить Game Filter", command=self._save_game_filter).pack(fill="x", padx=8, pady=5)

        ctk.CTkLabel(settings, text="YouTube WS").pack(anchor="w", padx=8, pady=(12, 2))
        self.ws_mode_var = ctk.StringVar(value=self.service_manager.get_youtube_ws_mode())
        ctk.CTkOptionMenu(settings, variable=self.ws_mode_var, values=["disabled", "ws-fake", "ws-disorder", "ws-disorder2"]).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Сохранить YouTube WS", command=self._save_youtube_ws).pack(fill="x", padx=8, pady=5)

        ctk.CTkLabel(settings, text="IPSet").pack(anchor="w", padx=8, pady=(12, 2))
        self.ipset_button = ctk.CTkButton(settings, text="Переключить IPSet", command=self._cycle_ipset)
        self.ipset_button.pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Обновить IPSet", command=self._update_ipset).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Проверить hosts", command=self._check_hosts).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Установить hosts с резервной копией", command=self._install_hosts).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Включить TCP timestamps", command=self._enable_timestamps).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Базовые сетевые тесты", command=self._run_standard_tests).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="DPI-тесты: все цели из targets.txt", command=self._run_dpi_tests).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Запустить WinDivert", command=self._start_windivert_service).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Остановить WinDivert", fg_color="gray", command=self._stop_windivert_service).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Перезапустить WinDivert", command=self._restart_windivert_service).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="WinDivert: включить автозапуск", command=self._enable_windivert_autostart).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Автообновление: вкл/выкл", command=self._toggle_auto_updates).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Заменить active fake", command=self._replace_fake).pack(fill="x", padx=8, pady=3)
        ctk.CTkButton(settings, text="Установить службу запret", command=self._install_service).pack(fill="x", padx=8, pady=3)

    def _service_text(self, value) -> None:
        if isinstance(value, str):
            text = value
        else:
            text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        self.service_output.configure(state="normal")
        self.service_output.delete("1.0", "end")
        self.service_output.insert("1.0", text)
        self.service_output.configure(state="disabled")

    def _refresh_service_summary(self) -> None:
        try:
            status = self.service_manager.get_status()
            self._service_text(status)
            if hasattr(self, "sidebar_version_label"):
                self.sidebar_version_label.configure(
                    text=f"{APP_NAME} {APP_VERSION}  |  ядро {status.get('local_version', ZAPRET_VERSION)}"
                )
        except Exception as exc:
            self._service_text(f"Ошибка статуса: {exc}")

    def _save_game_filter(self) -> None:
        try:
            result = self.service_manager.set_game_filter(
                self.game_mode_var.get(), self.game_tcp_var.get(), self.game_udp_var.get()
            )
            self._service_text(result)
            self._append_log("Game Filter сохранён; перезапустите защиту")
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _save_youtube_ws(self) -> None:
        try:
            result = self.service_manager.set_youtube_ws_mode(self.ws_mode_var.get())
            self._service_text(result)
            self._append_log("YouTube WS сохранён; перезапустите защиту")
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _cycle_ipset(self) -> None:
        if not messagebox.askyesno("IPSet", "Изменить IPSet? Текущий список может быть заменён или очищен."):
            return
        try:
            self._service_text(self.service_manager.cycle_ipset_mode())
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _update_ipset(self) -> None:
        if not messagebox.askyesno("IPSet", "Скачать и заменить lists/ipset-all.txt?"):
            return
        self._run_async(self.service_manager.update_ipset_list, lambda result, error: self._service_text(error or result))

    def _check_hosts(self) -> None:
        self._run_async(self.service_manager.check_hosts_update, lambda result, error: self._service_text(error or result))

    def _install_hosts(self) -> None:
        if not messagebox.askyesno(
            "Hosts", "Скачать и заменить системный hosts файл? Будет создана резервная копия."
        ):
            return
        self._run_async(
            lambda: self.service_manager.install_hosts_data(confirmed=True),
            lambda result, error: self._service_text(error or result),
        )

    def _enable_timestamps(self) -> None:
        if not messagebox.askyesno("TCP timestamps", "Включить глобальные TCP timestamps в Windows?"):
            return
        try:
            self._service_text(self.service_manager.set_tcp_timestamps(True, confirmed=True))
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _run_standard_tests(self) -> None:
        if not messagebox.askyesno("Тесты", "Выполнить HTTP-тесты YouTube и Discord? Будет создано сетевое обращение."):
            return
        self._run_async(
            self.service_manager.run_standard_tests,
            lambda result, error: self._service_text(error or result),
        )

    def _run_dpi_tests(self) -> None:
        if not messagebox.askyesno(
            "DPI-тесты",
            "Выполнить HTTP/TLS и ping проверки из utils/targets.txt? Будут сетевые обращения.",
        ):
            return
        self._run_async(
            self.service_manager.run_dpi_tests,
            lambda result, error: self._service_text(error or result),
        )

    def test_selected_strategy(self) -> None:
        if getattr(self, "_strategy_test_in_progress", False):
            return
        if not messagebox.askyesno(
            "Проверка с стратегией",
            "Запустить выбранную стратегию и проверить сайты/ping?\n"
            "Текущее состояние защиты будет восстановлено после теста.",
        ):
            return
        self._strategy_test_in_progress = True
        self._strategy_test_was_running = self.controller.running
        self._strategy_test_previous_title = self.preset_var.get()
        self._strategy_test_title = self.preset_var.get()
        if self._strategy_test_was_running:
            self.stop_protection()
        self.start_protection()
        self._show_modern_tab("Инструменты")
        self._tool_message(f"Запуск стратегии для теста: {self._strategy_test_title}")
        self.after(1500, self._run_selected_strategy_tests)

    def _run_selected_strategy_tests(self) -> None:
        if not self.controller.running:
            self._strategy_test_in_progress = False
            self._tool_message("Не удалось запустить выбранную стратегию; тесты отменены.")
            self._restore_strategy_test_state()
            return
        self._run_async(self.service_manager.run_dpi_tests, self._selected_strategy_tests_done)

    def _selected_strategy_tests_done(self, result, error) -> None:
        self._strategy_test_in_progress = False
        if error:
            self._tool_message(f"Ошибка тестирования: {error}")
        else:
            payload = {
                "strategy": self._strategy_test_title,
                "tests": result.get("tests", []),
                "protection_state_restored": True,
            }
            self._tool_message(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        self._restore_strategy_test_state()

    def _restore_strategy_test_state(self) -> None:
        if getattr(self, "_strategy_test_was_running", False):
            self.preset_var.set(self._strategy_test_previous_title)
            self._on_preset_change(self._strategy_test_previous_title)
            self.start_protection()
        else:
            self.stop_protection()
        self._strategy_test_was_running = False

    def _start_windivert_service(self) -> None:
        self._run_async(
            lambda: self.service_manager.start_service("WinDivert", confirmed=True),
            lambda result, error: self._service_text(error or result),
        )

    def _stop_windivert_service(self) -> None:
        if not messagebox.askyesno(
            "WinDivert", "Остановить службу WinDivert? Это может прервать работающую защиту."
        ):
            return
        self._run_async(
            lambda: self.service_manager.stop_service("WinDivert", confirmed=True),
            lambda result, error: self._service_text(error or result),
        )

    def _restart_windivert_service(self) -> None:
        if not messagebox.askyesno(
            "WinDivert", "Перезапустить службу WinDivert? Защита будет временно прервана."
        ):
            return
        self._run_async(
            lambda: self.service_manager.restart_service("WinDivert", confirmed=True),
            lambda result, error: self._service_text(error or result),
        )

    def _enable_windivert_autostart(self) -> None:
        if not messagebox.askyesno(
            "WinDivert", "Настроить службу WinDivert на автоматический запуск при загрузке Windows?"
        ):
            return
        try:
            self._service_text(
                self.service_manager.set_service_start_type("WinDivert", "auto", confirmed=True)
            )
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _toggle_auto_updates(self) -> None:
        enabled = not self.service_manager.is_check_updates_enabled()
        self.service_manager.set_check_updates_enabled(enabled)
        self._service_text(self.service_manager.get_check_updates_status())

    def _replace_fake(self) -> None:
        target = ctk.CTkInputDialog(
            text="Цель: discord или game", title="Active fake"
        ).get_input()
        if target not in ("discord", "game"):
            return
        filename = filedialog.askopenfilename(initialdir=str(self.service_manager.bin_dir), filetypes=[("BIN", "*.bin")])
        if not filename:
            return
        if not messagebox.askyesno("Active fake", "Заменить выбранный ACTIVE fake файл?"):
            return
        try:
            self._service_text(self.service_manager.replace_active_fake(target, filename, confirmed=True))
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _install_service(self) -> None:
        if not messagebox.askyesno(
            "Установка службы",
            "Установить и запустить системную службу zapret с текущей стратегией? "
            "Это изменит системные службы и реестр.",
        ):
            return
        try:
            arguments = self.core.build_arguments(self._preset_key())
            preset_key = self._preset_key()
            result = self.service_manager.install_service_argv(
                self.preset_var.get(),
                arguments,
                executable=(
                    self.core.executable_for(preset_key)
                    if hasattr(self.core, "executable_for")
                    else self.core.executable
                ),
                confirmed=True,
            )
            self._service_text(result)
            self._append_log("Служба zapret установлена и запущена")
        except Exception as exc:
            self._service_text(f"Ошибка установки службы: {exc}")

    def _stop_stale_winws(self) -> None:
        if not messagebox.askyesno(
            "Старые процессы winws",
            "Завершить все запущенные winws.exe / winws2.exe? Это остановит и другие экземпляры из других папок.",
        ):
            return
        try:
            result = self.service_manager.terminate_processes_by_name(
                ("winws.exe", "winws2.exe"), confirmed=True
            )
            self._service_text(result)
            self._append_log("Старые процессы winws обработаны")
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _remove_services(self) -> None:
        if not messagebox.askyesno(
            "Удаление служб",
            "Остановить и удалить zapret, WinDivert и WinDivert14? Это изменит системные службы.",
        ):
            return
        try:
            self._service_text(self.service_manager.remove_services(confirmed=True))
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _remove_conflicting_services(self) -> None:
        if not messagebox.askyesno(
            "Конфликтующие службы",
            "Остановить и удалить GoodbyeDPI, discordfix_zapret, winws1, winws2, WinDivert и WinDivert14?",
        ):
            return
        results = []
        for name in ("GoodbyeDPI", "discordfix_zapret", "winws1", "winws2", "WinDivert", "WinDivert14"):
            try:
                results.append(self.service_manager.remove_service(name, confirmed=True))
            except Exception as exc:
                results.append({"name": name, "error": str(exc)})
        self._service_text(results)

    def _clear_discord_cache(self) -> None:
        if not messagebox.askyesno(
            "Кэш Discord", "Закрыть Discord и удалить его кэши? Это необратимо удалит локальные кэши."
        ):
            return
        app_data = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        roots = [app_data / name for name in ("discord", "discordptb", "discordcanary", "discorddevelopment")]
        paths = [
            root / cache
            for root in roots
            for cache in ("Cache", "Code Cache", "GPUCache")
            if (root / cache).exists()
        ]
        try:
            terminated = self.service_manager.terminate_processes_by_name(
                ("Discord.exe", "DiscordPTB.exe", "DiscordCanary.exe", "DiscordDevelopment.exe"),
                confirmed=True,
            )
            deleted = self.service_manager.clear_discord_cache(paths, confirmed=True, app_data=app_data)
            self._service_text({"processes": terminated, "cache": deleted})
        except Exception as exc:
            self._service_text(f"Ошибка: {exc}")

    def _build_diagnostics_tab(self) -> None:
        tab = self.tabview.add("Диагностика")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(tab, text="Read-only диагностика", font=ctk.CTkFont(size=22, weight="bold")).grid(
            row=0, column=0, padx=18, pady=(18, 10), sticky="w"
        )
        self.diagnostics_output = ctk.CTkTextbox(tab)
        self.diagnostics_output.grid(row=1, column=0, padx=18, pady=(0, 10), sticky="nsew")
        ctk.CTkButton(tab, text="Запустить диагностику", command=self._run_diagnostics).grid(
            row=2, column=0, padx=18, pady=(0, 18), sticky="ew"
        )

    def _run_diagnostics(self) -> None:
        self.diagnostics_output.configure(state="normal")
        self.diagnostics_output.delete("1.0", "end")
        self.diagnostics_output.insert("1.0", "Выполняется read-only диагностика...")
        self.diagnostics_output.configure(state="disabled")
        self._run_async(
            self.service_manager.run_diagnostics,
            lambda result, error: self._show_diagnostics(error or result),
        )

    def _show_diagnostics(self, result) -> None:
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2, default=str)
        self.diagnostics_output.configure(state="normal")
        self.diagnostics_output.delete("1.0", "end")
        self.diagnostics_output.insert("1.0", text)
        self.diagnostics_output.configure(state="disabled")
