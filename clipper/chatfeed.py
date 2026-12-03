"""Лента чата для панели и виджета в OBS.

Сообщение любой площадки превращается в один и тот же словарь, поэтому
панель и виджет не знают, откуда оно пришло: новую площадку (YouTube,
TikTok…) достаточно научить выдавать ChatMessage.
"""
from __future__ import annotations

import time

from .events import ChatMessage


def fragments(text: str, emotes: list) -> list[dict]:
    """Текст со смайликами → [{"t": текст} | {"e": адрес, "n": название}]."""
    parts, pos = [], 0
    for start, end, url in sorted(emotes or []):
        if start < pos or end >= len(text):
            continue  # кривые позиции: оставляем текстом
        if start > pos:
            parts.append({"t": text[pos:start]})
        parts.append({"e": url, "n": text[start:end + 1]})
        pos = end + 1
    if pos < len(text):
        parts.append({"t": text[pos:]})
    return parts


def to_feed(msg: ChatMessage) -> dict:
    return {"platform": msg.platform, "id": msg.id, "user": msg.user, "user_id": msg.user_id,
            "color": msg.color, "role": msg.role, "parts": fragments(msg.text, msg.emotes),
            "text": msg.text, "at": time.time()}


def removed(feed: dict, what: dict) -> bool:
    """Удалено ли сообщение ленты событием chat_clear."""
    if what.get("platform") and what["platform"] != feed.get("platform"):
        return False
    if what.get("all"):
        return True
    if what.get("id"):
        return feed.get("id") == what["id"]
    if what.get("user_id"):
        return feed.get("user_id") == what["user_id"]
    return bool(what.get("user")) and feed.get("user", "").lower() == what["user"].lower()
