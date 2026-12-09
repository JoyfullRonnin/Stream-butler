from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class Trigger:
    """Запрос на клип или маркер."""
    kind: str        # "clip" | "marker"
    source: str      # "voice" | "auto" | "chat"
    reason: str
    at: float = field(default_factory=time.time)


@dataclass
class ChatMessage:
    user: str
    text: str
    is_mod: bool = False
    # для ленты чата в панели и виджета в OBS
    platform: str = "twitch"
    id: str = ""
    user_id: str = ""
    color: str = ""
    role: str = ""        # broadcaster / moderator / vip / subscriber
    emotes: list = field(default_factory=list)  # [(начало, конец, адрес картинки)]
    bits: int = 0         # сколько битсов в сообщении
    first: bool = False   # первое сообщение зрителя в этом чате
