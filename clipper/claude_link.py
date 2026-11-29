"""Подключение MCP-сервера Stream Butler к Claude Desktop.

Claude Desktop читает claude_desktop_config.json; где он лежит у разных версий,
решает config_paths(). Старый файл сохраняется как .bak, чужие серверы и
настройки Claude не трогаются (проверено: работающий Claude, пересохраняя
файл, оставляет раздел mcpServers на месте).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SERVER_NAME = "stream-butler"


def mcp_command(port: int) -> dict:
    """Чем Claude запускает наш сервер: .exe рядом с программой или python из исходников."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).with_name("StreamButlerMCP.exe")
        return {"command": str(exe), "args": ["--port", str(port)]}
    py = Path(sys.executable)
    if py.name.lower() == "pythonw.exe":
        py = py.with_name("python.exe")
    launcher = Path(__file__).resolve().parent.parent / "packaging" / "launcher.py"
    return {"command": str(py), "args": [str(launcher), "--mcp", "--port", str(port)]}


def config_paths() -> list[Path]:
    """Файлы настроек Claude Desktop, которые он действительно читает.

    Новые версии держат данные в %LOCALAPPDATA%/Claude-Data/<профиль>/ (там же
    README «не удаляйте эту папку»); старые — в %APPDATA%/Claude или, у версии из
    Microsoft Store, в папке пакета. Если новая папка есть, пишем только в неё.
    """
    appdata, local = os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")
    if local:
        data = Path(local) / "Claude-Data"
        if data.is_dir():
            found = sorted(p / "claude_desktop_config.json" for p in data.iterdir()
                           if p.is_dir() and p.name.lower().startswith("claude"))
            if found:
                return found
    out = []
    if appdata:
        out.append(Path(appdata) / "Claude" / "claude_desktop_config.json")
    if local:
        pkgs = Path(local) / "Packages"
        if pkgs.is_dir():
            for p in sorted(pkgs.glob("Claude_*")):
                out.append(p / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json")
    return out


def merge(text: str, entry: dict) -> str:
    """Добавить или обновить наш сервер в тексте конфига Claude."""
    data = json.loads(text) if text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("файл настроек Claude испорчен: ожидался JSON-объект")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcpServers в настройках Claude не объект")
    servers[SERVER_NAME] = entry
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def connect(port: int, paths: list[Path] | None = None) -> list[str]:
    """Записать сервер в настройки Claude Desktop. Возвращает пути файлов."""
    entry = mcp_command(port)
    written = []
    for path in paths if paths is not None else config_paths():
        old = path.read_text("utf-8") if path.exists() else ""
        new = merge(old, entry)
        path.parent.mkdir(parents=True, exist_ok=True)
        if old:
            path.with_name(path.name + ".bak").write_text(old, "utf-8")
        path.write_text(new, "utf-8")
        written.append(str(path))
    return written


def snippet(port: int) -> str:
    return json.dumps({"mcpServers": {SERVER_NAME: mcp_command(port)}}, ensure_ascii=False, indent=2)


def claude_code_command(port: int) -> str:
    e = mcp_command(port)
    parts = [f'"{e["command"]}"'] + [f'"{a}"' if " " in a else a for a in e["args"]]
    return f"claude mcp add {SERVER_NAME} -- " + " ".join(parts)
