"""Открыть ссылку в браузере по умолчанию.

В собранном .exe (окно pywebview) стандартный webbrowser.open молча не
срабатывает: ShellExecute из рабочего потока программы ничего не открывает.
Обработчик ссылок Windows через rundll32 работает из любого потока и без окна
консоли.
"""
from __future__ import annotations

import subprocess
import sys
import webbrowser


def open_url(url: str) -> bool:
    """True — браузер запущен. Принимаются только http(s)-ссылки."""
    if not url.startswith(("https://", "http://")):
        return False
    if sys.platform == "win32":
        try:
            subprocess.Popen(["rundll32", "url.dll,FileProtocolHandler", url],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                             close_fds=True)
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False
