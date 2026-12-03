"""Шина событий для панели управления.

Всё, что программа хочет показать в панели (строки лога, статусы, уровень
микрофона, клипы), публикуется сюда. Публиковать можно из любого потока:
микрофон живёт в отдельном потоке, OBS-вызовы идут через to_thread.
"""
from __future__ import annotations

import asyncio
import io
import sys
import time
from collections import deque

# события, которые панель должна увидеть и после переподключения
_KEEP = {"log", "clip"}
CHAT_HISTORY = 100


class Bus:
    def __init__(self, history: int = 400):
        self.loop: asyncio.AbstractEventLoop | None = None
        self._subs: set[asyncio.Queue] = set()
        self.history: deque[dict] = deque(maxlen=history)
        # последние сообщения чата: панель и виджет OBS получают их при подключении
        self.chat: deque[dict] = deque(maxlen=CHAT_HISTORY)
        self.status: dict = {}
        # мастер: до этого времени голосовые команды только показываются,
        # а не выполняются (с запасом: если страницу закрыли, режим сам выключится)
        self.dry_run_until = 0.0
        # порт панели, если она запущена: с него OBS берёт оверлеи
        self.overlay_port: int | None = None
        # оверлеи в OBS уже перезагружены для текущего подключения к OBS
        # (живёт дольше App: перезапуск после сохранения настроек их не трогает)
        self.overlays_fresh = False

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def publish(self, type_: str, **data) -> None:
        msg = {"type": type_, "t": time.time(), **data}
        if self.loop is None:
            return
        try:
            self.loop.call_soon_threadsafe(self._fanout, msg)
        except RuntimeError:  # цикл уже закрыт (выход из программы)
            pass

    def set_status(self, part: str, **data) -> None:
        """Обновляет кусок статуса (obs, twitch, mic, chat, app) и рассылает целиком."""
        def apply():
            self.status[part] = {**self.status.get(part, {}), **data}
            self._fanout({"type": "status", "t": time.time(), "status": self.status})
        if self.loop:
            try:
                self.loop.call_soon_threadsafe(apply)
            except RuntimeError:
                pass

    def _fanout(self, msg: dict) -> None:
        if msg["type"] in _KEEP:
            self.history.append(msg)
        elif msg["type"] == "chat":
            self.chat.append(msg)
        elif msg["type"] == "chat_clear":
            from .chatfeed import removed
            keep = [m for m in self.chat if not removed(m, msg)]
            self.chat.clear(); self.chat.extend(keep)
        for q in list(self._subs):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass  # медленный клиент: пропускаем, уровень микрофона не критичен

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)


class TeeStdout(io.TextIOBase):
    """Пишет в обычную консоль и отправляет каждую строку в шину как лог.
    Так все существующие print() сразу видны в панели."""

    def __init__(self, bus: Bus, original):
        self.bus = bus
        self.original = original
        self._buf = ""

    def write(self, s: str) -> int:
        try:
            self.original.write(s)
        except Exception:
            pass
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = line.rstrip("\r")
            if line.strip():
                self.bus.publish("log", text=line.strip())
        return len(s)

    def flush(self) -> None:
        try:
            self.original.flush()
        except Exception:
            pass

    @property
    def encoding(self):  # type: ignore[override]
        return getattr(self.original, "encoding", "utf-8")


def install_tee(bus: Bus) -> None:
    if not isinstance(sys.stdout, TeeStdout):
        sys.stdout = TeeStdout(bus, sys.stdout)
