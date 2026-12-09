"""Алерты: звук, картинка со звуком или видео в OBS по команде или слову в чате.

Стример сам заводит алерты в панели (вкладка «Алерты»): триггеры, кто может
запускать, кулдауны, файлы, подпись, место на экране. Файлы лежат локально в
папке данных: <данные>/alerts. Показывает их отдельный браузерный источник
OBS /overlay/alerts (на весь экран, звук через микшер OBS) — не тот, что у
озвучки сообщений. Алерт можно запустить и наградой за баллы (действие «alert»).

Триггер, начинающийся с «!», — команда: совпадает с первым словом сообщения.
Остальные — слова или фразы: целиком, в любом месте сообщения, без учёта
регистра и разницы «е/ё».
"""
from __future__ import annotations

import re
import secrets
import time
from pathlib import Path
from typing import Callable

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".apng"}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".m4v"}
AUDIO_EXT = {".mp3", ".wav", ".ogg", ".m4a", ".opus", ".flac"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT
MAX_UPLOAD = 300 * 1024 * 1024
WHO = ("all", "subs", "vip", "mods")
POSITIONS = ("center", "top", "bottom", "left", "right", "top-left", "top-right", "bottom-left", "bottom-right")
# кто подходит под «кто может запускать»: роль — старшая метка зрителя в чате
ALLOWED = {
    "all": None,
    "subs": {"subscriber", "vip", "moderator", "broadcaster"},
    "vip": {"vip", "moderator", "broadcaster"},
    "mods": {"moderator", "broadcaster"},
}
SAFE_NAME = re.compile(r"[^\w.\- ()]+", re.UNICODE)


def media_kind(name: str) -> str | None:
    ext = Path(name or "").suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    return None


def safe_filename(name: str) -> str | None:
    """Имя файла для папки алертов: без путей и странных символов."""
    name = Path(str(name or "").replace("\\", "/")).name
    stem, ext = Path(name).stem, Path(name).suffix.lower()
    stem = SAFE_NAME.sub("_", stem).strip(" ._")[:80]
    if not stem or media_kind("f" + ext) is None:
        return None
    return stem + ext


def norm(s: str) -> str:
    return " ".join((s or "").lower().replace("ё", "е").split())


def _num(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def clean_alerts(items) -> list[dict]:
    """Алерты из панели: значения в пределах, у каждого постоянный id."""
    out, ids = [], set()
    for a in items or []:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("id") or "")
        if not re.fullmatch(r"[a-z0-9]{6,16}", aid) or aid in ids:
            aid = secrets.token_hex(4)
        ids.add(aid)
        triggers = a.get("triggers") or []
        if isinstance(triggers, str):
            triggers = triggers.split(",")
        triggers = [" ".join(str(x).split()) for x in triggers if str(x).strip()][:50]
        media = safe_filename(a.get("media")) if a.get("media") else ""
        sound = safe_filename(a.get("sound")) if a.get("sound") else ""
        out.append({
            "id": aid,
            "name": " ".join(str(a.get("name") or "").split())[:60] or "Алерт",
            "enabled": bool(a.get("enabled", True)),
            "triggers": triggers,
            "who": a.get("who") if a.get("who") in WHO else "all",
            "cooldown": int(_num(a.get("cooldown"), 0, 3600, 30)),
            "user_cooldown": int(_num(a.get("user_cooldown"), 0, 3600, 0)),
            "media": media if media and media_kind(media) in ("image", "video") else "",
            "sound": sound if sound and media_kind(sound) == "audio" else "",
            "text": str(a.get("text") or "")[:200],
            "duration": round(_num(a.get("duration"), 1, 60, 5), 1),
            "position": a.get("position") if a.get("position") in POSITIONS else "center",
            "size": int(_num(a.get("size"), 5, 100, 40)),
            "volume": int(_num(a.get("volume"), 0, 100, 80)),
        })
    return out


def _trigger_re(word: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + re.escape(norm(word)) + r"(?!\w)")


class Alerts:
    """Срабатывание алертов. get_alerts() — актуальный список из настроек
    (меняется из панели без перезапуска), emit(type, **data) — в шину."""

    def __init__(self, get_alerts: Callable[[], list], emit: Callable[..., None] | None = None,
                 media_dir: Path | None = None):
        self.get_alerts = get_alerts
        self.emit = emit or (lambda type_, **kw: None)
        self.media_dir = media_dir
        self.players: set = set()
        self._last: dict[str, float] = {}
        self._last_user: dict[tuple[str, str], float] = {}

    # --- источник в OBS -------------------------------------------------
    @property
    def connected(self) -> bool:
        return bool(self.players)

    def add(self, key) -> None:
        self.players.add(key)
        self.emit("alerts_player", players=len(self.players))

    def remove(self, key) -> None:
        if key in self.players:
            self.players.discard(key)
            self.emit("alerts_player", players=len(self.players))

    # --- срабатывание ---------------------------------------------------
    def match(self, text: str) -> dict | None:
        """Первый включённый алерт, чей триггер есть в сообщении."""
        msg = norm(text)
        if not msg:
            return None
        first = msg.split(" ", 1)[0]
        for a in self.get_alerts():
            if not a.get("enabled", True):
                continue
            for trig in a.get("triggers") or []:
                t = norm(trig)
                if not t:
                    continue
                if t.startswith("!"):
                    if first == t:
                        return a
                elif _trigger_re(t).search(msg):
                    return a
        return None

    def on_chat(self, user: str, user_id: str, role: str, text: str) -> dict | None:
        """Сообщение чата: запустить алерт, если триггер совпал и можно."""
        a = self.match(text)
        if a is None:
            return None
        allowed = ALLOWED.get(a.get("who", "all"))
        if allowed is not None and role not in allowed:
            return None
        now = time.monotonic()
        if now - self._last.get(a["id"], -1e9) < float(a.get("cooldown") or 0):
            return None
        ukey = (a["id"], (user_id or user).lower())
        if now - self._last_user.get(ukey, -1e9) < float(a.get("user_cooldown") or 0):
            return None
        self._last_user[ukey] = now
        return a if self.fire(a, user, "chat") else None

    def find(self, name_or_id: str) -> dict | None:
        key = norm(name_or_id)
        return next((a for a in self.get_alerts() if a.get("id") == name_or_id or norm(a.get("name")) == key), None)

    def fire(self, a: dict, user: str = "", source: str = "chat") -> bool:
        """Показать алерт в OBS (без проверок прав; кулдаун отсчитывается)."""
        if not (a.get("media") or a.get("sound")):
            print(f"[алерты] «{a.get('name')}»: не выбран ни один файл")
            return False
        self._last[a["id"]] = time.monotonic()
        if not self.connected:
            print(f"[алерты] «{a.get('name')}»: источник алертов в OBS не подключён")
        else:
            print(f"[алерты] «{a.get('name')}» от {user or 'панели'} ({source})")
        self.emit("alert", **self.payload(a, user))
        return True

    @staticmethod
    def payload(a: dict, user: str = "") -> dict:
        def url(name):
            return f"/alerts-media/{name}" if name else ""
        return {"id": a["id"], "name": a.get("name", ""), "kind": media_kind(a.get("media", "")) or "",
                "media": url(a.get("media")), "sound": url(a.get("sound")),
                "text": (a.get("text") or "").replace("{user}", user or ""),
                "duration": a.get("duration", 5), "position": a.get("position", "center"),
                "size": a.get("size", 40), "volume": a.get("volume", 80)}

    # --- файлы ----------------------------------------------------------
    def files(self) -> list[dict]:
        d = self.media_dir
        if not d or not d.exists():
            return []
        out = []
        for p in sorted(d.iterdir(), key=lambda p: p.name.lower()):
            kind = media_kind(p.name)
            if p.is_file() and kind:
                out.append({"name": p.name, "kind": kind, "size": p.stat().st_size})
        return out

    def media_path(self, name: str) -> Path | None:
        """Путь к файлу из папки алертов; только существующие файлы с
        разрешёнными расширениями, без выхода за пределы папки."""
        if not self.media_dir or safe_filename(name) != name:
            return None
        p = self.media_dir / name
        return p if p.is_file() else None

    def unique_name(self, name: str) -> str:
        p = self.media_dir / name
        n = 2
        while p.exists():
            p = self.media_dir / f"{Path(name).stem} ({n}){Path(name).suffix}"
            n += 1
        return p.name
