"""Twitch: вход через Device Code Flow (без секрета), маркеры и клипы через Helix API."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

# маркеры, клипы и сообщения в чат от имени стримера
SCOPES = ("channel:manage:broadcast clips:edit user:write:chat "
          # награды за баллы канала и шаут-аут при рейде
          "channel:read:redemptions moderator:manage:shoutouts "
          # создание наград (эффекты камеры) из панели
          "channel:manage:redemptions "
          # чат-бот: фоллоу и !followage (без него остальное работает)
          "moderator:read:followers")
# без этих прав программа не требует повторного входа, просто часть функций молчит
OPTIONAL_SCOPES = {"moderator:read:followers"}
# отдельный аккаунт для чат-бота: ему нужно только писать в чат
BOT_SCOPES = "user:write:chat"


def bot_token_file(token_file: str) -> str:
    """Где лежит токен бот-аккаунта: рядом с основным."""
    return str(Path(token_file).with_name("twitch_bot_tokens.json"))
ID_URL = "https://id.twitch.tv/oauth2"
HELIX = "https://api.twitch.tv/helix"


class TwitchError(Exception):
    pass


class TwitchAuth:
    def __init__(self, client_id: str, token_file: str):
        self.client_id = client_id
        self.path = Path(token_file)
        self.tokens: dict = {}
        if self.path.exists():
            self.tokens = json.loads(self.path.read_text("utf-8"))

    def _save(self) -> None:
        self.path.write_text(json.dumps(self.tokens, indent=2), "utf-8")

    @property
    def access_token(self) -> str | None:
        return self.tokens.get("access_token")

    async def device_login(self, http: httpx.AsyncClient, on_code=None, scopes: str = SCOPES,
                           open_browser: bool = True) -> None:
        """on_code(uri, code): показать код в панели вместо консоли."""
        r = await http.post(f"{ID_URL}/device",
                            data={"client_id": self.client_id, "scopes": scopes})
        if r.status_code != 200:
            raise TwitchError(f"Не удалось начать вход: {r.text}")
        d = r.json()
        print("\n=== Вход в Twitch ===")
        print(f"Открой {d['verification_uri']} и подтверди код: {d['user_code']}")
        if on_code:
            on_code(d["verification_uri"], d["user_code"])
        from .osutil import open_url
        if open_browser and not open_url(d["verification_uri"]):
            print("Браузер не открылся сам: открой ссылку выше вручную.")
        interval = d.get("interval", 5)
        deadline = time.time() + d.get("expires_in", 1800)
        while time.time() < deadline:
            await asyncio.sleep(interval)
            r = await http.post(f"{ID_URL}/token", data={
                "client_id": self.client_id, "scopes": scopes,
                "device_code": d["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            })
            if r.status_code == 200:
                self.tokens = r.json()
                self._save()
                print("Вход выполнен, токен сохранён.\n")
                return
            msg = r.json().get("message", "")
            if "pending" not in msg:
                raise TwitchError(f"Вход не удался: {msg}")
        raise TwitchError("Время на подтверждение кода истекло")

    async def refresh(self, http: httpx.AsyncClient) -> bool:
        rt = self.tokens.get("refresh_token")
        if not rt:
            return False
        r = await http.post(f"{ID_URL}/token", data={
            "client_id": self.client_id, "grant_type": "refresh_token",
            "refresh_token": rt,
        })
        if r.status_code != 200:
            return False
        self.tokens = r.json()
        self._save()
        return True

    async def validate(self, http: httpx.AsyncClient) -> dict | None:
        if not self.access_token:
            return None
        r = await http.get(f"{ID_URL}/validate",
                           headers={"Authorization": f"OAuth {self.access_token}"})
        return r.json() if r.status_code == 200 else None


class TwitchAPI:
    def __init__(self, client_id: str, token_file: str, scopes: str = SCOPES):
        self.client_id = client_id
        self.need_scopes = scopes
        self.auth = TwitchAuth(client_id, token_file)
        self.http = httpx.AsyncClient(timeout=10)
        self.user_id: str | None = None
        self.login: str | None = None
        self._started_at: datetime | None = None
        self._started_checked = 0.0
        self.scopes: set[str] = set()

    async def start(self, interactive: bool = True) -> None:
        info = await self.auth.validate(self.http)
        if not info and await self.auth.refresh(self.http):
            info = await self.auth.validate(self.http)
        missing = set(self.need_scopes.split()) - OPTIONAL_SCOPES - set(info.get("scopes", [])) if info else set()
        if missing:
            # программа обновилась и просит новые права (например, писать в чат)
            print(f"[twitch] у токена нет прав: {', '.join(sorted(missing))}. Нужен повторный вход.")
        if not info or missing:
            if not interactive:
                raise TwitchError("Нет входа в Twitch. Запусти: python -m clipper --auth")
            await self.auth.device_login(self.http, scopes=self.need_scopes)
            info = await self.auth.validate(self.http)
        if not info:
            raise TwitchError("Токен Twitch недействителен")
        self.user_id, self.login = info["user_id"], info["login"]
        self.scopes = set(info.get("scopes") or [])
        print(f"[twitch] вход как {self.login}")

    async def close(self) -> None:
        await self.http.aclose()

    async def _req(self, method: str, path: str, **kw) -> httpx.Response:
        for attempt in range(2):
            headers = {"Authorization": f"Bearer {self.auth.access_token}",
                       "Client-Id": self.client_id}
            r = await self.http.request(method, f"{HELIX}{path}", headers=headers, **kw)
            if r.status_code == 401 and attempt == 0 and await self.auth.refresh(self.http):
                continue
            return r
        return r

    async def create_marker(self, description: str) -> int | None:
        """Маркер на VOD. Работает только во время эфира. Возвращает секунду эфира."""
        r = await self._req("POST", "/streams/markers",
                            json={"user_id": self.user_id, "description": description[:140]})
        if r.status_code != 200:
            print(f"[twitch] маркер не создан: {_message(r)}")
            return None
        return r.json()["data"][0].get("position_seconds")

    async def create_clip(self, duration: float = 60, title: str = "") -> dict | None:
        """Запускает создание клипа. Twitch берёт окно примерно 85 с до вызова
        и 5 с после, а публикует последние `duration` секунд (5..60).
        Возвращает {"id", "edit_url"} или None (не в эфире, клипы выключены…)."""
        params = {"broadcaster_id": self.user_id,
                  "duration": round(min(60.0, max(5.0, float(duration))), 1)}
        if title:
            params["title"] = title[:140]
        r = await self._req("POST", "/clips", params=params)
        if r.status_code == 400 and title:
            # заголовок мог не пройти AutoMod: пробуем со стандартным
            params.pop("title")
            r = await self._req("POST", "/clips", params=params)
        if r.status_code != 202:
            print(f"[twitch] клип не создан: {_message(r)}")
            return None
        return r.json()["data"][0]

    async def wait_clip(self, clip_id: str, timeout: float = 60, every: float = 2) -> str | None:
        """Клип создаётся асинхронно. Ждём, пока Get Clips его вернёт
        (по документации Twitch — до 60 с), и отдаём публичную ссылку."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            await asyncio.sleep(every)
            r = await self._req("GET", "/clips", params={"id": clip_id})
            if r.status_code == 200 and r.json().get("data"):
                return r.json()["data"][0].get("url")
        return None

    async def list_rewards(self) -> list[dict]:
        """Все награды за баллы на канале (нужен статус компаньона/партнёра)."""
        r = await self._req("GET", "/channel_points/custom_rewards",
                            params={"broadcaster_id": self.user_id})
        if r.status_code != 200:
            raise TwitchError(f"награды не получены: {_message(r)}")
        return r.json().get("data", [])

    async def create_reward(self, title: str, cost: int, prompt: str = "",
                            cooldown: int = 0, input_required: bool = False) -> str | None:
        """Создаёт награду. Возвращает текст ошибки или None, если всё хорошо."""
        body = {"title": title[:45], "cost": max(1, cost), "is_enabled": True,
                "should_redemptions_skip_request_queue": True}
        if input_required:  # зритель пишет текст (например, для озвучки)
            body["is_user_input_required"] = True
        if prompt:
            body["prompt"] = prompt[:200]
        if cooldown > 0:
            body.update(is_global_cooldown_enabled=True, global_cooldown_seconds=cooldown)
        r = await self._req("POST", "/channel_points/custom_rewards",
                            params={"broadcaster_id": self.user_id}, json=body)
        return None if r.status_code == 200 else _message(r)

    async def shoutout(self, to_id: str) -> bool:
        """Шаут-аут каналу (Twitch разрешает раз в 2 минуты и только в эфире)."""
        r = await self._req("POST", "/chat/shoutouts", params={
            "from_broadcaster_id": self.user_id, "to_broadcaster_id": to_id,
            "moderator_id": self.user_id})
        if r.status_code != 204:
            print(f"[twitch] шаут-аут не сделан: {_message(r)}")
            return False
        return True

    async def eventsub_subscribe(self, type_: str, condition: dict, session_id: str,
                                 version: str = "1") -> bool:
        r = await self._req("POST", "/eventsub/subscriptions", json={
            "type": type_, "version": version, "condition": condition,
            "transport": {"method": "websocket", "session_id": session_id}})
        if r.status_code != 202:
            print(f"[eventsub] подписка {type_} не удалась: {_message(r)}")
            return False
        return True

    async def send_chat(self, message: str, broadcaster_id: str | None = None) -> bool:
        """Сообщение в чат от имени этого аккаунта (Helix Send Chat Message).
        broadcaster_id: в чей канал; по умолчанию в свой."""
        r = await self._req("POST", "/chat/messages", json={
            "broadcaster_id": broadcaster_id or self.user_id, "sender_id": self.user_id,
            "message": message[:500]})
        if r.status_code != 200:
            print(f"[twitch] сообщение в чат не отправлено: {_message(r)}")
            return False
        d = r.json()["data"][0]
        if not d.get("is_sent"):
            reason = (d.get("drop_reason") or {}).get("message", "без причины")
            print(f"[twitch] Twitch не пропустил сообщение в чат: {reason}")
            return False
        return True

    async def get_user(self, login: str) -> dict | None:
        r = await self._req("GET", "/users", params={"login": login.lower()})
        data = r.json().get("data", []) if r.status_code == 200 else []
        return data[0] if data else None

    async def channel_info(self) -> dict:
        """Игра и название стрима: {"game_name", "title", …}."""
        r = await self._req("GET", "/channels", params={"broadcaster_id": self.user_id})
        if r.status_code != 200:
            raise TwitchError(_message(r))
        data = r.json().get("data", [])
        return data[0] if data else {}

    async def followed_at(self, user_id: str) -> datetime | None:
        """Когда зритель зафоллоил канал (None — не фоллоуит)."""
        r = await self._req("GET", "/channels/followers",
                            params={"broadcaster_id": self.user_id, "user_id": user_id})
        if r.status_code != 200:
            raise TwitchError(_message(r))
        data = r.json().get("data", [])
        return datetime.fromisoformat(data[0]["followed_at"].replace("Z", "+00:00")) if data else None

    async def stream_started_at(self) -> datetime | None:
        if time.time() - self._started_checked > 60:
            self._started_checked = time.time()
            r = await self._req("GET", "/streams", params={"user_id": self.user_id})
            data = r.json().get("data", []) if r.status_code == 200 else []
            self._started_at = (datetime.fromisoformat(data[0]["started_at"].replace("Z", "+00:00"))
                                if data else None)
        return self._started_at


def _message(r: httpx.Response) -> str:
    try:
        return r.json().get("message") or r.text
    except ValueError:
        return f"HTTP {r.status_code}"


def fmt_hms(seconds: float | int | None) -> str:
    if seconds is None:
        return ""
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def uptime_seconds(started: datetime | None) -> float | None:
    if not started:
        return None
    return (datetime.now(timezone.utc) - started).total_seconds()
