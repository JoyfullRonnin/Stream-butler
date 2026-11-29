"""Где программа хранит свои данные.

Файлы программы (код, панель, оверлеи, звуки) лежат в папке установки и
только читаются. Всё, что меняется (config.toml, токен Twitch, счётчик
смертей, модели речи, лог, личные оверлеи), живёт в папке данных.

Папка данных по умолчанию: %APPDATA%\\StreamButler. Установщик и панель
могут выбрать другую: тогда её путь записан в %APPDATA%\\StreamButler\\location.txt.
Переменная окружения STREAMBUTLER_HOME важнее всего остального.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

APP_DIR_NAME = "StreamButler"
LEGACY_DIR_NAMES = ("StreamClipper",)  # старое название программы
POINTER = "location.txt"
LOG_FILE = "clipper.log"

# что переносим из старой папки при первом запуске
_MOVE_FILES = ("config.toml", "twitch_tokens.json", "deaths.json", "markers.csv",
               "camfx_restore.json")
_MOVE_DIRS = ("models", "overlays")


def is_frozen() -> bool:
    """Запущено из собранного .exe (PyInstaller)."""
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """Папка с файлами программы: корень репозитория или _internal у .exe."""
    return Path(__file__).resolve().parent.parent


def _appdata() -> Path:
    base = os.environ.get("APPDATA")
    return Path(base) if base else Path.home() / ".config"


def config_root() -> Path:
    """Постоянное место в профиле: папка данных по умолчанию и файл-указатель."""
    return _appdata() / APP_DIR_NAME


def data_home() -> Path:
    env = os.environ.get("STREAMBUTLER_HOME")
    if env:
        return Path(env).expanduser().resolve()
    pointer = config_root() / POINTER
    try:
        text = pointer.read_text("utf-8-sig").strip()
    except OSError:
        text = ""
    return Path(text).expanduser() if text else config_root()


def personal_overlays() -> Path:
    """Свои оверлеи пользователя: /overlay/<имя> сначала ищется здесь."""
    return data_home() / "overlays"


def set_data_home(path: Path) -> None:
    """Запоминает папку данных (указатель в профиле пользователя)."""
    root = config_root()
    root.mkdir(parents=True, exist_ok=True)
    pointer = root / POINTER
    if Path(path).resolve() == root.resolve():
        pointer.unlink(missing_ok=True)
    else:
        pointer.write_text(str(Path(path).resolve()), "utf-8")


def migrate(old: Path, home: Path) -> list[str]:
    """Переносит данные из старой папки (исходники рядом с config.toml или
    папка старого названия программы) в папку данных. Только если там ещё
    нет своего config.toml."""
    if old.resolve() == home.resolve():
        return []
    if (home / "config.toml").exists() or not (old / "config.toml").exists():
        return []
    home.mkdir(parents=True, exist_ok=True)
    moved = []
    for name in _MOVE_FILES + _MOVE_DIRS:
        src, dst = old / name, home / name
        if src.exists() and not dst.exists():
            shutil.move(str(src), str(dst))
            moved.append(name)
    # личные оверлеи автора лежат в репозитории отдельно от встроенных
    extras = old / "extras" / "overlays"
    if extras.is_dir():
        (home / "overlays").mkdir(exist_ok=True)
        for f in extras.glob("*.html"):
            if not (home / "overlays" / f.name).exists():
                shutil.copy2(f, home / "overlays" / f.name)
                moved.append(f"overlays/{f.name}")
    return moved


def _legacy_sources() -> list[Path]:
    out = [_appdata() / n for n in LEGACY_DIR_NAMES]
    if not is_frozen():
        out.append(resource_root())
    return out


def enter_home() -> tuple[Path, list[str]]:
    """Создаёт папку данных, переносит старые данные и делает её текущей:
    относительные пути из конфига считаются от неё."""
    home = data_home()
    home.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for old in _legacy_sources():
        if not moved:
            moved = migrate(old, home)
    os.chdir(home)
    return home, moved


def relocate(new: str | Path) -> Path:
    """Переносит все данные в другую папку и переключается на неё.
    Программа в это время должна быть остановлена (микрофон, файлы)."""
    old = data_home().resolve()
    new = Path(new).expanduser()
    if not new.is_absolute():
        raise ValueError("нужен полный путь, например D:\\StreamButler")
    new = new.resolve()
    if new == old:
        return new
    if new.is_relative_to(old) or old.is_relative_to(new):
        raise ValueError("новая папка не может быть внутри старой и наоборот")
    if (new / "config.toml").exists():
        raise ValueError(f"в {new} уже есть настройки программы")
    new.mkdir(parents=True, exist_ok=True)
    # лог открыт этой программой: он остаётся на месте, новый начнётся
    # в новой папке при следующем запуске
    skip = {LOG_FILE} | ({POINTER} if old == config_root().resolve() else set())
    items = [p for p in old.iterdir() if p.name not in skip] if old.exists() else []
    # сначала копируем всё, и только потом удаляем старое
    for p in items:
        if p.is_dir():
            shutil.copytree(p, new / p.name, dirs_exist_ok=True)
        else:
            shutil.copy2(p, new / p.name)
    set_data_home(new)
    os.chdir(new)
    for p in items:
        try:
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        except OSError:
            pass  # например, лог ещё открыт: останется до перезапуска
    return new
