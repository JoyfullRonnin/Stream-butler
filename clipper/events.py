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
