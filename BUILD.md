# Сборка под Windows

PyInstaller не умеет кросс-компиляцию, поэтому `.exe` и установщик собираются
только на Windows: локально или на GitHub Actions `windows-latest`.

## Что нужно установить

- Windows 10/11 x64.
- **Python 3.12** с python.org, галочка «Add Python to PATH».
- **Git for Windows**.
- **Inno Setup 6** — https://jrsoftware.org/isdl.php (только для установщика).

## Быстрая сборка

```powershell
git clone <repo> inventarizer
cd inventarizer
.\build_win.ps1
```

Результат: `packaging\windows\Output\Inventarizer-<версия>-setup.exe`.

Если PowerShell блокирует скрипт:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_win.ps1
```

## Что делает `build_win.ps1`

1. берёт версию из ближайшего тега, иначе из `pyproject.toml`;
2. создаёт `.venv-build` и ставит `.[gui,scan]` + PyInstaller;
3. собирает one-dir папку `dist\Inventarizer\`;
4. собирает установщик Inno Setup в `packaging\windows\Output\`.

## Ручная сборка

```powershell
python -m venv .venv-build
.\.venv-build\Scripts\python -m pip install -e ".[gui,scan]" pyinstaller==6.11.1
.\.venv-build\Scripts\python -m PyInstaller --noconfirm --clean packaging\windows\inventarizer.spec
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" `
    /DMyAppVersion=0.1.0 /DMyAppVerFile=0.1.0.0 `
    packaging\windows\inventarizer.iss
```

Только portable-папка без установщика — достаточно первых трёх команд
(`dist\Inventarizer\`).

## GitHub Actions

`.github/workflows/build-windows.yml` запускается:

- на тег `v*` — собирает установщик и прикрепляет его к GitHub Release;
- вручную через `workflow_dispatch` — только артефакт `Inventarizer-installer`.

Без тега версия берётся из `pyproject.toml`.

## Частые проблемы

| Симптом | Причина / решение |
|---|---|
| `python not found` | Python не в PATH |
| `ISCC.exe not found` | Не установлен Inno Setup 6 |
| PowerShell не запускает `.ps1` | `Set-ExecutionPolicy -Scope Process Bypass` |
| SmartScreen/антивирус ругается | Нет подписи кода; UPX отключён |
| Установщик не находит файлы | Сначала должен отработать PyInstaller |
