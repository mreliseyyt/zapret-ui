# Zapret

Desktop controller для `winws2.exe` / `winws.exe`  
**Автор:** `mreliseyyt`  
**Версия приложения:** `1.0.0`

- **Версия zapret:** `2.0.0`
- **Мой репозиторий:** https://github.com/mreliseyyt/zapret-ui
- **Основа:** https://github.com/Flowseal/zapret-discord-youtube

Батники не запускаются и не открывают `cmd.exe`; они читаются только как данные
для импорта стратегий. `winws2.exe` запускается напрямую со скрытым окном.

## Запуск

```text
py -m pip install -r requirements.txt
py zapret_guard.py
```

При первом запуске Windows может запросить права администратора (UAC).

## Возможности

- большая кнопка питания, статус и **время подключения** `HH:MM:SS`;
- динамический каталог стратегий и автоматическая конвертация старых
  `--dpi-desync` аргументов в формат `winws2.exe`;
- поиск стратегий и избранное (★), сохраняемое в настройках;
- локальные аккаунты с PIN: отдельные стратегии, настройки и снимки списков;
  PIN хранится только как PBKDF2-хэш, после 5 ошибок вход блокируется;
- профили, экспорт/импорт профилей, автозапуск с Windows и автоподключение;
- редактор всех `.txt` и `.backup` файлов в `lists`, включая вложенные папки;
- поиск по файлам и внутри текста, проверка доменов/IP, атомарное сохранение
  и резервная копия `.guard-backup` перед заменой;
- фильтрация и экспорт логов;
- глобальные горячие клавиши Windows:
  - `Ctrl+Alt+F9` — включить/выключить защиту;
  - `Ctrl+Alt+F10` — свернуть/открыть окно;
  - `Ctrl+Alt+L` — открыть логи;
- трей, компактный режим, портативные настройки и уведомления;
- функции `service.bat` через Python/Win32: Game Filter, YouTube WS, IPSet,
  hosts, TCP timestamps, active fakes, диагностика, сетевые и DPI-тесты,
  установка/удаление служб и управление WinDivert;
- проверка других `winws`-процессов и завершение дерева процессов при
  остановке. Операции с системными службами, hosts, кэшем Discord, IPSet и
  TCP timestamps требуют подтверждения.

## Обновления и перезагрузка данных

- **Программа:** проверяется Latest Release в `mreliseyyt/zapret-ui`.
  Поддерживаются asset `Zapret.exe` / `ZapretGuard.exe`, ZIP с EXE, либо файлы
  `app_version.txt` + EXE в репозитории. Если релиза нет,
  программа сообщает об этом и ничего не заменяет.
- **Zapret:** проверяется Latest Release upstream. ZIP/TAR.GZ распаковывается
  во временную папку; перед заменой запрашивается подтверждение. Создаются
  резервные копии в `updates/backups`.
- При обновлении zapret сохраняются файлы Zapret Guard, пользовательские
  списки (`*user*`), `.guard-backup`, локальные аккаунты и пользовательские
  `.bat` стратегии.
  Обычные `general*.bat`, `service.bat`, `bin`, `lua`, `lists` и `utils`
  обновляются из архива.
- Кнопка **Обновить стратегии и списки** перечитывает каталог. Автоматически
  изменения `.bat` и списков обнаруживаются каждые 2 секунды; после обновления
  zapret каталог перезагружается сразу.
- Кнопка **Проверить сайты с выбранной стратегией** перезапускает выбранный
  пресет, выполняет HTTP и ping проверки из `utils/targets.txt`, а затем
  восстанавливает предыдущее состояние.

## Сборка EXE

```text
py -m PyInstaller --noconsole --onefile --name Zapret --icon app_icon.ico --version-file version_info.txt --add-data "bin;bin" --add-data "lists;lists" --add-data "lua;lua" --add-data "utils;utils" --add-data ".service;.service" --collect-submodules pystray --manifest app_manifest.xml --uac-admin zapret_guard.py
```

Результат: `dist\Zapret.exe`. Держите `bin`, `lists`, `lua` и `utils`
рядом с EXE для постоянного редактирования файлов и DPI-тестов.
