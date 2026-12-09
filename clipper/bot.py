"""Чат-бот: свои команды, таймеры и ответы на события Twitch.

Пишет в чат от имени аккаунта стримера (тот же вход, что для клипов).
Настройки — раздел [bot] в config.toml, меняются из вкладки «Бот» без
перезапуска программы.

Команда — первое слово сообщения («!дс»), у неё могут быть псевдонимы.
В ответе можно подставлять переменные: {user}, {target}, {args}, {count},
{uptime}, {game}, {title}, {followage}, {time}, {deaths}, {channel},
{random} или {random:1-6}. Команда может ещё и запустить действие программы:
эффект камеры, алерт, озвучку, сцену, клип, маркер или шаут-аут.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import secrets
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .alerts import ALLOWED, WHO, norm

if TYPE_CHECKING:
    from .app import App
    from .events import ChatMessage

ACTIONS = ("", "shoutout", "clip", "marker", "alert", "tts", "scene")
EVENTS = ("follow", "sub", "resub", "gift", "bits", "first")
VARS = ("user", "target", "args", "count", "uptime", "game", "title", "followage",
        "time", "deaths", "channel", "random")
FOLLOW_SCOPE = "moderator:read:followers"
MAX_COMMANDS, MAX_TIMERS = 200, 30

DEFAULT_COMMANDS = [
    {"id": "uptime00", "name": "!uptime", "aliases": ["!аптайм"], "reply": "Стрим идёт {uptime}"},
    {"id": "game0000", "name": "!игра", "aliases": ["!game"], "reply": "Сейчас играем: {game}"},
    {"id": "follow00", "name": "!followage", "aliases": ["!фоллоу"], "reply": "{target} фоллоуит канал: {followage}"},
    {"id": "time0000", "name": "!время", "aliases": ["!time"], "reply": "У стримера сейчас {time}"},
    {"id": "shout000", "name": "!so", "aliases": [], "action": "shoutout", "who": "mods", "cooldown": 5,
     "reply": "Загляните к {target}: https://twitch.tv/{target}"},
]
DEFAULT_EVENTS = {
    "follow": {"enabled": False, "message": "{user}, спасибо за фоллоу!"},
    "sub": {"enabled": False, "message": "{user}, спасибо за подписку!"},
    "resub": {"enabled": False, "message": "{user}, спасибо за {months}-й месяц подписки!"},
    "gift": {"enabled": False, "message": "{user} дарит подписки: {count}! Спасибо!"},
    "bits": {"enabled": False, "message": "{user}, спасибо за {bits} битс!", "min": 1},
    "first": {"enabled": False, "message": "{user}, добро пожаловать в чат!"},
}


def _num(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def cmd_name(s) -> str:
    """«дс» и «!ДС» → «!дс»: одно слово с «!» в начале."""
    word = str(s or "").strip().split(" ")[0].lower().lstrip("!")
    return ("!" + word)[:30] if word else ""


def _id(v, seen: set) -> str:
    v = str(v or "")
    if not re.fullmatch(r"[a-z0-9]{6,16}", v) or v in seen:
        v = secrets.token_hex(4)
    seen.add(v)
    return v


def _action(v) -> str:
    v = str(v or "")
    return v if v in ACTIONS or re.fullmatch(r"cam_[a-z0-9_]{1,30}", v) else ""


def clean_bot(data) -> dict:
    """Настройки бота из панели: значения в пределах, у команд и таймеров id."""
    data = data if isinstance(data, dict) else {}
    seen: set = set()
    names: set = set()
    commands = []
    for c in (data.get("commands") or [])[:MAX_COMMANDS]:
        if not isinstance(c, dict) or not (name := cmd_name(c.get("name"))):
            continue
        aliases = c.get("aliases") or []
        if isinstance(aliases, str):
            aliases = aliases.split(",")
        aliases = [a for a in dict.fromkeys(cmd_name(x) for x in aliases) if a and a != name][:10]
        commands.append({
            "id": _id(c.get("id"), seen),
            "enabled": bool(c.get("enabled", True)),
            "name": name,
            "aliases": aliases,
            "reply": str(c.get("reply") or "")[:500],
            "action": _action(c.get("action")),
            "target": str(c.get("target") or "")[:100],
            "who": c.get("who") if c.get("who") in WHO else "all",
            "cooldown": int(_num(c.get("cooldown"), 0, 3600, 10)),
            "user_cooldown": int(_num(c.get("user_cooldown"), 0, 3600, 0)),
            "live_only": bool(c.get("live_only", False)),
        })
        names.add(name)
    timers = []
    for tm in (data.get("timers") or [])[:MAX_TIMERS]:
        if not isinstance(tm, dict):
            continue
        msgs = tm.get("messages") or []
        if isinstance(msgs, str):
            msgs = [msgs]
        msgs = [str(m).strip()[:500] for m in msgs if str(m).strip()][:10]
        timers.append({
            "id": _id(tm.get("id"), seen),
            "enabled": bool(tm.get("enabled", True)),
            "messages": msgs,
            "minutes": int(_num(tm.get("minutes"), 1, 240, 15)),
            "min_messages": int(_num(tm.get("min_messages"), 0, 100, 5)),
            "live_only": bool(tm.get("live_only", True)),
        })
    raw_ev = data.get("events") if isinstance(data.get("events"), dict) else {}
    events = {}
    for k, d in DEFAULT_EVENTS.items():
        e = raw_ev.get(k) if isinstance(raw_ev.get(k), dict) else {}
        events[k] = {"enabled": bool(e.get("enabled", d["enabled"])),
                     "message": str(e.get("message", d["message"]) or "")[:500]}
        if "min" in d:
            events[k]["min"] = int(_num(e.get("min"), 1, 1_000_000, d["min"]))
    return {"enabled": bool(data.get("enabled", False)),
            "account": "bot" if data.get("account") == "bot" else "own",
            "commands": commands, "timers": timers, "events": events}


# --- подстановка переменных ------------------------------------------------
_VAR = re.compile(r"\{(\w+)(?::([^{}]*))?\}")


def used_vars(template: str) -> set[str]:
    return {m.group(1) for m in _VAR.finditer(template or "")}


def render(template: str, values: dict) -> str:
    """{name} → значение; {random} и {random:1-6} — случайное число.
    Неизвестные переменные остаются как есть."""
    def sub(m: re.Match) -> str:
        name, arg = m.group(1), m.group(2)
        if name == "random":
            lo, hi = 1, 100
            if arg and (r := re.fullmatch(r"\s*(-?\d+)\s*-\s*(-?\d+)\s*", arg)):
                lo, hi = sorted((int(r.group(1)), int(r.group(2))))
            return str(random.randint(lo, hi))
        return str(values[name]) if name in values else m.group(0)
    return _VAR.sub(sub, template or "")


def fmt_uptime(seconds: float | None, en: bool = False) -> str:
    if seconds is None:
        return "offline" if en else "сейчас не идёт"
    m = int(seconds // 60)
    h, m = divmod(m, 60)
    if en:
        return f"{h}h {m}m" if h else f"{m}m"
    return f"{h} ч {m} мин" if h else f"{m} мин"


def fmt_age(since: datetime, now: datetime | None = None, en: bool = False) -> str:
    """Сколько времени прошло: «1 г. 3 мес. 5 дн.»."""
    now = now or datetime.now(timezone.utc)
    days = max(0, (now - since).days)
    y, rest = divmod(days, 365)
    mo, d = divmod(rest, 30)
    units = ("y", "mo", "d") if en else ("г.", "мес.", "дн.")
    parts = [f"{n} {u}" if not en else f"{n}{u}" for n, u in zip((y, mo, d), units) if n]
    return " ".join(parts) or ("today" if en else "с сегодняшнего дня")


TIERS = {"Prime": "Prime", "1000": "1", "2000": "2", "3000": "3"}


class Counters:
    """Счётчики команд ({count}) в отдельном файле, чтобы не трогать config.toml."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict[str, int] = {}
        if path and path.exists():
            try:
                self.data = {str(k): int(v) for k, v in json.loads(path.read_text("utf-8")).items()}
            except Exception:
                self.data = {}

    def get(self, key: str) -> int:
        return self.data.get(key, 0)

    def set(self, key: str, value: int) -> int:
        self.data[key] = max(0, int(value))
        if self.path:
            try:
                self.path.write_text(json.dumps(self.data), "utf-8")
            except OSError as e:
                print(f"[бот] счётчики не сохранены ({e})")
        return self.data[key]

    def bump(self, key: str) -> int:
        return self.set(key, self.get(key) + 1)


class Bot:
    def __init__(self, app: App, get_cfg: Callable[[], dict], counters_file: Path | None = None):
        self.app = app
        self.get_cfg = get_cfg
        self.counters = Counters(counters_file)
        self._last: dict[str, float] = {}
        self._last_user: dict[tuple[str, str], float] = {}
        self._sent: deque[tuple[str, float]] = deque(maxlen=30)
        self._send_lock = asyncio.Lock()
        self._last_send = 0.0
        self.chat_count = 0
        self._timers: dict[str, dict] = {}
        self._info: tuple[float, dict] = (0.0, {})
        self._bot_api = None           # вход бот-аккаунта (если выбран)
        self._bot_key = None           # время изменения файла токена при входе
        self._bot_tried = 0.0
        self.bot_error = ""

    @property
    def cfg(self) -> dict:
        try:
            return self.get_cfg() or {}
        except Exception as e:
            print(f"[бот] настройки не прочитаны ({e})")
            return {}

    @property
    def en(self) -> bool:
        return str(self.app.cfg.get("ui", {}).get("lang", "")).startswith("en")

    def find(self, word: str) -> dict | None:
        word = word.lower()
        for c in self.cfg.get("commands", []):
            if c.get("enabled", True) and (word == c.get("name") or word in c.get("aliases", [])):
                return c
        return None

    # --- приём сообщений -----------------------------------------------------
    def _own_echo(self, msg: ChatMessage) -> bool:
        """Своё же сообщение бота, вернувшееся из чата: на него не отвечаем."""
        tw = self.app.twitch
        mine = {(tw.login or "").lower()} if tw else set()
        if self._bot_api and self._bot_api.login:
            mine.add(self._bot_api.login.lower())
        if msg.user.lower() not in mine:
            return False
        text, now = norm(msg.text), time.time()
        for i, (t, at) in enumerate(self._sent):
            if t == text and now - at < 20:
                del self._sent[i]
                return True
        return False

    def allowed(self, c: dict, msg: ChatMessage, now: float | None = None) -> bool:
        """Права и кулдауны. Стримеру кулдауны не мешают."""
        roles = ALLOWED.get(c.get("who", "all"))
        if roles is not None and msg.role not in roles:
            return False
        if msg.role == "broadcaster":
            return True
        now = time.time() if now is None else now
        if now - self._last.get(c["id"], -1e9) < c.get("cooldown", 0):
            return False
        key = (c["id"], msg.user_id or msg.user.lower())
        if now - self._last_user.get(key, -1e9) < c.get("user_cooldown", 0):
            return False
        return True

    def on_chat(self, msg: ChatMessage) -> asyncio.Task | None:
        if self._own_echo(msg):
            return None
        self.chat_count += 1
        cfg = self.cfg
        if not cfg.get("enabled"):
            return None
        ev = cfg.get("events", {})
        if msg.first and ev.get("first", {}).get("enabled"):
            self._spawn(self.event("first", user=msg.user))
        if msg.bits and ev.get("bits", {}).get("enabled") and msg.bits >= ev["bits"].get("min", 1):
            self._spawn(self.event("bits", user=msg.user, bits=msg.bits))
        words = msg.text.strip().split()
        if not words or not words[0].startswith("!"):
            return None
        c = self.find(words[0])
        if not c or not self.allowed(c, msg):
            return None
        now = time.time()
        self._last[c["id"]] = now
        self._last_user[(c["id"], msg.user_id or msg.user.lower())] = now
        return self._spawn(self.run_command(c, msg.user, msg.user_id, words[1:]))

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        task.add_done_callback(lambda t: not t.cancelled() and t.exception() and print(
            f"[бот] ошибка: {t.exception()!r}"))
        return task

    # --- команды ------------------------------------------------------------
    async def is_live(self) -> bool:
        tw = self.app.twitch
        if not tw:
            return False
        try:
            return await tw.stream_started_at() is not None
        except Exception:
            return False

    async def values(self, template: str, user: str, user_id: str, args: list[str],
                     cmd: dict | None = None, bump: bool = True) -> dict:
        """Значения переменных, которые встречаются в шаблоне (только нужные:
        запросы к Twitch делаются, лишь если переменная есть в тексте)."""
        need = used_vars(template)
        target = args[0].lstrip("@") if args else user
        tw = self.app.twitch
        v = {"user": user, "target": target, "args": " ".join(args),
             "time": datetime.now().strftime("%H:%M"),
             "channel": (tw.login if tw else "") or "",
             "deaths": self.app.features.deaths.count}
        if "count" in need and cmd:
            key = cmd["id"]
            v["count"] = self.counters.bump(key) if bump else self.counters.get(key) + 1
        if "uptime" in need:
            started = None
            if tw:
                try:
                    started = await tw.stream_started_at()
                except Exception:
                    pass
            secs = (datetime.now(timezone.utc) - started).total_seconds() if started else None
            v["uptime"] = fmt_uptime(secs, self.en)
        if need & {"game", "title"}:
            info = await self.channel_info()
            v["game"] = info.get("game_name") or "—"
            v["title"] = info.get("title") or "—"
        if "followage" in need:
            v["followage"] = await self.followage(target if args else "", user_id)
        return v

    async def channel_info(self) -> dict:
        at, info = self._info
        tw = self.app.twitch
        if tw and time.time() - at > 60:
            try:
                info = await tw.channel_info()
                self._info = (time.time(), info)
            except Exception as e:
                print(f"[бот] нет данных о канале ({e!r})")
        return info

    async def followage(self, login: str, user_id: str) -> str:
        tw = self.app.twitch
        if not tw:
            return "—"
        if FOLLOW_SCOPE not in tw.scopes:
            return "нужен повторный вход в Twitch" if not self.en else "re-login to Twitch needed"
        try:
            if login:
                u = await tw.get_user(login)
                if not u:
                    return "такого канала нет" if not self.en else "no such channel"
                user_id = u["id"]
            since = await tw.followed_at(user_id)
        except Exception as e:
            print(f"[бот] followage не узнать ({e!r})")
            return "—"
        if since is None:
            return "не фоллоуит" if not self.en else "not following"
        return fmt_age(since, en=self.en)

    async def run_command(self, c: dict, user: str, user_id: str, args: list[str]) -> str:
        if c.get("live_only") and not await self.is_live():
            return ""
        print(f"[бот] {user}: {c['name']} {' '.join(args)}".rstrip())
        action = c.get("action", "")
        if action:
            await self.do_action(c, user, user_id, args)
        text = ""
        if c.get("reply"):
            text = render(c["reply"], await self.values(c["reply"], user, user_id, args, c))
            await self.say(text)
        return text

    async def do_action(self, c: dict, user: str, user_id: str, args: list[str]) -> None:
        action, target = c.get("action", ""), c.get("target", "")
        if action == "shoutout":
            tw = self.app.twitch
            if not tw or not args:
                return
            try:
                u = await tw.get_user(args[0].lstrip("@"))
                if u and await tw.shoutout(u["id"]):
                    print(f"    шаут-аут {u.get('display_name') or args[0]} сделан")
            except Exception as e:
                print(f"    шаут-аут не сделан ({e!r})")
            return
        if action == "scene" and not target and args:
            target = " ".join(args)
        r = {"title": c["name"], "action": action, "target": target, "seconds": 0}
        await self.app.features.reward_action(r, user, " ".join(args), user_id)

    # --- от чьего имени писать ----------------------------------------------
    def bot_token_path(self) -> Path | None:
        tc = self.app.cfg.get("twitch") or {}
        if not tc.get("token_file"):
            return None
        from .twitch import bot_token_file
        return Path(bot_token_file(tc["token_file"]))

    async def bot_account(self, force: bool = False):
        """Вход бот-аккаунта; заново, если файл токена поменялся (новый вход из панели)."""
        path = self.bot_token_path()
        key = path.stat().st_mtime if path and path.exists() else None
        if key is None:
            await self.drop_bot_account()
            self.bot_error = ""
            return None
        if self._bot_api and self._bot_key == key:
            return self._bot_api
        if not force and self._bot_key == key and time.time() - self._bot_tried < 60:
            return None  # недавно не получилось, не долбим Twitch
        await self.drop_bot_account()
        from .twitch import BOT_SCOPES, TwitchAPI
        self._bot_key, self._bot_tried = key, time.time()
        api = TwitchAPI(self.app.cfg["twitch"]["client_id"], str(path), scopes=BOT_SCOPES)
        try:
            await api.start(interactive=False)
        except Exception as e:
            await api.close()
            self.bot_error = str(e)
            print(f"[бот] бот-аккаунт не вошёл: {e}")
            return None
        self._bot_api, self.bot_error = api, ""
        print(f"[бот] пишу от бот-аккаунта {api.login}")
        return api

    async def drop_bot_account(self) -> None:
        api, self._bot_api, self._bot_key = self._bot_api, None, None
        if api:
            await api.close()

    async def sender(self):
        """(кто пишет, в чей канал) с учётом выбора «свой аккаунт / бот-аккаунт»."""
        tw = self.app.twitch
        if not tw:
            return None, None
        if self.cfg.get("account") != "bot":
            return tw, None
        api = await self.bot_account()
        return api, tw.user_id

    async def say(self, text: str) -> bool:
        text = " ".join(text.split())[:500]
        if not text:
            return False
        if not self.app.twitch:
            print(f"[бот] нет входа в Twitch, не отправлено: {text}")
            return False
        tw, channel = await self.sender()
        if not tw:
            print(f"[бот] бот-аккаунт не подключён (вкладка «Бот»), не отправлено: {text}")
            return False
        async with self._send_lock:  # Twitch не любит очередь сообщений без пауз
            wait = self._last_send + 1.1 - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            self._sent.append((norm(text), time.time()))
            try:
                ok = await (tw.send_chat(text, broadcaster_id=channel) if channel else tw.send_chat(text))
            except Exception as e:
                print(f"[бот] сообщение не отправлено ({e!r})")
                ok = False
            self._last_send = time.time()
        return ok

    # --- события --------------------------------------------------------------
    async def event(self, kind: str, **values) -> str:
        e = self.cfg.get("events", {}).get(kind, {})
        if not self.cfg.get("enabled") or not e.get("enabled") or not e.get("message"):
            return ""
        text = render(e["message"], {"user": values.get("user", ""), **values})
        print(f"[бот] событие {kind}: {values.get('user', '')}")
        await self.say(text)
        return text

    def on_notice(self, n: dict) -> None:
        """Подписки и подарки из чата (USERNOTICE)."""
        kind, user = n.get("kind", ""), n.get("user") or ("Аноним" if not self.en else "Anonymous")
        tier = TIERS.get(n.get("plan", ""), n.get("plan", ""))
        if kind == "sub":
            self._spawn(self.event("sub", user=user, tier=tier, months=1))
        elif kind == "resub":
            self._spawn(self.event("resub", user=user, tier=tier, months=n.get("months") or 1))
        elif kind in ("subgift", "anonsubgift"):
            if n.get("community"):  # часть массового подарка: о нём уже сказали
                return
            self._spawn(self.event("gift", user=user, count=1, recipient=n.get("recipient", ""), tier=tier))
        elif kind in ("submysterygift", "anonsubmysterygift"):
            self._spawn(self.event("gift", user=user, count=n.get("count") or 1, recipient="", tier=tier))

    def on_follow(self, ev: dict) -> None:
        self._spawn(self.event("follow", user=ev.get("user_name") or ev.get("user_login", "")))

    # --- таймеры -----------------------------------------------------------
    async def tick_timers(self, now: float | None = None, live: bool | None = None) -> list[str]:
        """Один проход по таймерам: что пора, то и отправить."""
        now = time.time() if now is None else now
        cfg = self.cfg
        sent: list[str] = []
        if not cfg.get("enabled"):
            return sent
        for tm in cfg.get("timers", []):
            if not tm.get("enabled", True) or not tm.get("messages"):
                continue
            st = self._timers.setdefault(tm["id"], {"at": now, "seen": self.chat_count, "idx": 0})
            if now - st["at"] < tm.get("minutes", 15) * 60:
                continue
            if self.chat_count - st["seen"] < tm.get("min_messages", 0):
                continue
            if tm.get("live_only", True):
                if live is None:
                    live = await self.is_live()
                if not live:
                    continue
            text = tm["messages"][st["idx"] % len(tm["messages"])]
            st.update(at=now, seen=self.chat_count, idx=st["idx"] + 1)
            values = await self.values(text, (self.app.twitch.login if self.app.twitch else "") or "", "", [])
            text = render(text, values)
            await self.say(text)
            sent.append(text)
        return sent

    async def run(self) -> None:
        try:
            if self.cfg.get("account") == "bot":
                await self.bot_account()  # войти заранее, чтобы первое сообщение не ждало
            while True:
                await asyncio.sleep(20)
                try:
                    await self.tick_timers()
                except Exception as e:
                    print(f"[бот] таймеры: ошибка ({e!r})")
        finally:
            await self.drop_bot_account()
