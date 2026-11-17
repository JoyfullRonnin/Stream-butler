"""Определение «интересных моментов» по активности чата и громкости голоса.

Каждый сигнал даёт оценку 0..1.5, итог считается взвешенной суммой.
По умолчанию порог 1.0, поэтому обычно нужно совпадение двух сигналов
(например, всплеск чата + громкий смех), а не один из них.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from .events import Trigger


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def count_hype(text: str, hype: list[str], cap: int = 3) -> int:
    """Сколько хайп-эмоутов/слов в сообщении (не больше cap на сообщение).

    Латинские эмоуты сравниваются как отдельные слова с учётом регистра
    (KEKW), остальное (кириллица, «+++») ищется подстрокой без учёта регистра
    (ахахаха, ОРУ).
    """
    tokens = set(text.split())
    low = text.lower()
    hits = 0
    for h in hype:
        if h.isascii() and h.isalnum():
            if h in tokens:
                hits += 1
        elif h.lower() in low:
            hits += 1
        if hits >= cap:
            break
    return hits


@dataclass
class Score:
    chat: float
    emotes: float
    loud: float
    total: float
    chat_ratio: float
    emote_hits: int

    def describe(self) -> str:
        parts = []
        if self.chat > 0:
            parts.append(f"чат x{self.chat_ratio:.1f}")
        if self.emotes > 0:
            parts.append(f"эмоуты {self.emote_hits}")
        if self.loud > 0:
            parts.append("громко")
        return ", ".join(parts) or "—"


class MomentDetector:
    def __init__(self, cfg: dict):
        a = cfg
        self.threshold = a["threshold"]
        self.cooldown = a["cooldown_seconds"]
        self.window = a["chat_window_seconds"]
        self.baseline = a["chat_baseline_seconds"]
        self.spike_ratio = a["chat_spike_ratio"]
        self.min_msgs = a["chat_min_messages"]
        self.min_base_rate = a["chat_min_baseline_rate"]
        self.emote_min_hits = a["emote_min_hits"]
        self.emote_min_base_rate = a["emote_min_baseline_rate"]
        self.hype = a["hype_emotes"]
        self.loud_recent = a["loud_recent_seconds"]
        w = a["weights"]
        self.w_chat, self.w_emotes, self.w_loud = w["chat"], w["emotes"], w["loud"]

        self._msgs: deque[tuple[float, int]] = deque()  # (время, хайп-хиты)
        self._last_loud = -1e9
        self._last_trigger = -1e9

    # --- входные сигналы -------------------------------------------------
    def add_chat(self, text: str, t: float | None = None) -> None:
        t = time.time() if t is None else t
        self._msgs.append((t, count_hype(text, self.hype)))

    def add_loud(self, t: float | None = None) -> None:
        self._last_loud = time.time() if t is None else t

    def note_trigger(self, t: float) -> None:
        """Клип уже сделан другим способом (голос, чат): запускаем кулдаун."""
        self._last_trigger = max(self._last_trigger, t)

    # --- оценка ---------------------------------------------------------
    def _ratio_score(self, count: int, cur_rate: float, base_rate: float,
                     min_count: int, floor: float) -> tuple[float, float]:
        ratio = cur_rate / max(base_rate, floor)
        if count < min_count:
            return 0.0, ratio
        return _clamp((ratio - 1) / (self.spike_ratio - 1), 0.0, 1.5), ratio

    def score(self, now: float | None = None) -> Score:
        now = time.time() if now is None else now
        horizon = now - self.window - self.baseline
        while self._msgs and self._msgs[0][0] < horizon:
            self._msgs.popleft()

        win_start = now - self.window
        win_msgs = win_hits = base_msgs = base_hits = 0
        for t, h in self._msgs:
            if t >= win_start:
                win_msgs += 1
                win_hits += h
            else:
                base_msgs += 1
                base_hits += h

        chat, ratio = self._ratio_score(
            win_msgs, win_msgs / self.window, base_msgs / self.baseline,
            self.min_msgs, self.min_base_rate)
        emotes, _ = self._ratio_score(
            win_hits, win_hits / self.window, base_hits / self.baseline,
            self.emote_min_hits, self.emote_min_base_rate)
        loud = 1.0 if now - self._last_loud <= self.loud_recent else 0.0

        total = self.w_chat * chat + self.w_emotes * emotes + self.w_loud * loud
        return Score(chat, emotes, loud, total, ratio, win_hits)

    def check(self, now: float | None = None) -> Trigger | None:
        """Вызывать раз в секунду. Возвращает Trigger, если момент найден."""
        now = time.time() if now is None else now
        s = self.score(now)
        if s.total >= self.threshold and now - self._last_trigger >= self.cooldown:
            self._last_trigger = now
            return Trigger("clip", "auto", f"{s.describe()} (score {s.total:.2f})", at=now)
        return None
