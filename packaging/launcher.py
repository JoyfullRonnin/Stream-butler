"""Точка входа для сборки .exe (PyInstaller) и для запуска MCP-сервера из исходников."""
import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    # запуск из исходников (например, Claude Desktop стартует MCP-сервер): пакет clipper в корне репозитория
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.__main__ import main  # noqa: E402

if __name__ == "__main__":
    main()
