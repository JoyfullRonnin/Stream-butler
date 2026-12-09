"""Чтение чата Twitch анонимно через IRC по WebSocket (токен не нужен)."""
from __future__ import annotations

import asyncio
import random
from typing import Callable

import websockets

from .events import ChatMessage

IRC_URL = "wss://irc-ws.chat.twitch.tv:443"
EMOTE_URL = "https://static-cdn.jtvnw.net/emoticons/v2/{id}/default/dark/2.0"
ROLES = ("broadcaster", "moderator", "vip", "subscriber")
ACTION = "\x01ACTION "


def _split(line: str) -> tuple[dict[str, str], str, str, str]:
    """Строка IRC → (теги, префикс, команда, остаток)."""
    tags: dict[str, str] = {}
    rest = line
    if rest.startswith("@"):
        raw_tags, _, rest = rest[1:].partition(" ")
        for kv in raw_tags.split(";"):
            k, _, v = kv.partition("=")
            tags[k] = v
    if not rest.startswith(":"):
        return tags, "", "", ""
    prefix, _, rest = rest[1:].partition(" ")
    command, _, rest = rest.partition(" ")
    return tags, prefix, command, rest


def parse_emotes(tag: str) -> list[tuple[int, int, str]]:
    """«25:0-4,12-16/1902:6-10» → [(0, 4, адрес), (6, 10, …), (12, 16, …)]."""
    out = []
    for part in filter(None, (tag or "").split("/")):
        eid, _, spans = part.partition(":")
        for span in filter(None, spans.split(",")):
            a, _, b = span.partition("-")
            try:
                out.append((int(a), int(b), EMOTE_URL.format(id=eid)))
            except ValueError:
                pass
    return sorted(out)


def parse_line(line: str) -> ChatMessage | None:
    """Разбирает строку IRC. Возвращает ChatMessage только для PRIVMSG."""
    tags, prefix, command, rest = _split(line)
    if command != "PRIVMSG":
        return None
    _channel, _, text = rest.partition(" :")
    if text.startswith(ACTION) and text.endswith("\x01"):  # сообщение через /me
        text = text[len(ACTION):-1]
    user = tags.get("display-name") or prefix.split("!", 1)[0]
    badges = tags.get("badges", "")
    is_mod = (tags.get("mod") == "1" or "broadcaster/" in badges
              or "moderator/" in badges)
    have = {b.split("/", 1)[0] for b in badges.split(",") if b}
    role = next((r for r in ROLES if r in have), "moderator" if is_mod else "")
    return ChatMessage(user=user, text=text, is_mod=is_mod, id=tags.get("id", ""),
                       user_id=tags.get("user-id", ""), color=tags.get("color", ""), role=role,
                       emotes=parse_emotes(tags.get("emotes", "")),
                       bits=_int(tags.get("bits")), first=tags.get("first-msg") == "1")


def _int(v) -> int:
    try:
        return int(v or 0)
    except ValueError:
        return 0


def parse_notice(line: str) -> dict | None:
    """USERNOTICE: подписка, продление, подарочные подписки."""
    tags, _prefix, command, _rest = _split(line)
    if command != "USERNOTICE":
        return None
    return {"kind": tags.get("msg-id", ""),
            "user": tags.get("display-name") or tags.get("login", ""),
            "plan": tags.get("msg-param-sub-plan", ""),
            "months": _int(tags.get("msg-param-cumulative-months")),
            "recipient": tags.get("msg-param-recipient-display-name", ""),
            "count": _int(tags.get("msg-param-mass-gift-count")),
            "community": bool(tags.get("msg-param-community-gift-id"))}


def parse_clear(line: str) -> dict | None:
    """Удаление из чата: CLEARMSG (одно сообщение) или CLEARCHAT (бан/таймаут
    зрителя или очистка всего чата)."""
    tags, _prefix, command, rest = _split(line)
    if command == "CLEARMSG":
        return {"id": tags.get("target-msg-id", "")}
    if command == "CLEARCHAT":
        _channel, _, user = rest.partition(" :")
        if tags.get("target-user-id") or user.strip():
            return {"user_id": tags.get("target-user-id", ""), "user": user.strip()}
        return {"all": True}
    return None


async def run_chat(channel: str, on_message: Callable[[ChatMessage], None],
                   on_status: Callable[[bool], None] | None = None,
                   on_clear: Callable[[dict], None] | None = None,
                   on_notice: Callable[[dict], None] | None = None) -> None:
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
                        elif on_clear and (gone := parse_clear(line)):
                            on_clear(gone)
                        elif on_notice and (note := parse_notice(line)):
                            on_notice(note)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # сеть, разрыв и т.п.
            status(False)
            print(f"[chat] соединение потеряно ({e}); повтор через {backoff} с")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
