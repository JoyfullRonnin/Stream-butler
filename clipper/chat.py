"""Чтение чата Twitch анонимно через IRC по WebSocket (токен не нужен)."""
from __future__ import annotations

import asyncio
import random
from typing import Callable

import websockets

from .events import ChatMessage

IRC_URL = "wss://irc-ws.chat.twitch.tv:443"


def parse_line(line: str) -> ChatMessage | None:
    """Разбирает строку IRC. Возвращает ChatMessage только для PRIVMSG."""
    tags: dict[str, str] = {}
    rest = line
    if rest.startswith("@"):
        raw_tags, _, rest = rest[1:].partition(" ")
        for kv in raw_tags.split(";"):
            k, _, v = kv.partition("=")
            tags[k] = v
    if not rest.startswith(":"):
        return None
    prefix, _, rest = rest[1:].partition(" ")
    command, _, rest = rest.partition(" ")
    if command != "PRIVMSG":
        return None
    _channel, _, text = rest.partition(" :")
    if text.startswith("\x01ACTION ") and text.endswith("\x01"):  # сообщение через /me
        text = text[len("\x01ACTION "):-1]
    user = tags.get("display-name") or prefix.split("!", 1)[0]
    badges = tags.get("badges", "")
    is_mod = (tags.get("mod") == "1" or "broadcaster/" in badges
              or "moderator/" in badges)
    return ChatMessage(user=user, text=text, is_mod=is_mod)


async def run_chat(channel: str, on_message: Callable[[ChatMessage], None],
                   on_status: Callable[[bool], None] | None = None) -> None:
    channel = channel.lower().lstrip("#")
    backoff = 1
    status = on_status or (lambda ok: None)
    while True:
        try:
            async with websockets.connect(IRC_URL, ping_interval=None) as ws:
                await ws.send("CAP REQ :twitch.tv/tags twitch.tv/commands")
                await ws.send("PASS SCHMOOPIIE")
                await ws.send(f"NICK justinfan{random.randint(10000, 99999)}")
                await ws.send(f"JOIN #{channel}")
                print(f"[chat] подключён к #{channel}")
                status(True)
                backoff = 1
                async for raw in ws:
                    for line in str(raw).split("\r\n"):
                        if not line:
                            continue
                        if line.startswith("PING"):
                            await ws.send("PONG :tmi.twitch.tv")
                            continue
                        if " RECONNECT" in line:
                            raise ConnectionError("Twitch попросил переподключиться")
                        msg = parse_line(line)
                        if msg:
                            on_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # сеть, разрыв и т.п.
            status(False)
            print(f"[chat] соединение потеряно ({e}); повтор через {backoff} с")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
