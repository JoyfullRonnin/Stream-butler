"""Чат YouTube и TikTok для общей ленты (мультичат).

Сообщения обеих площадок превращаются в ChatMessage с platform="youtube"
или "tiktok" и дальше идут тем же путём, что и чат Twitch: лента в панели,
виджет чата в OBS, детектор всплесков.

YouTube читается без ключей и входа: как страница чата в браузере, через
внутренний API сайта (youtubei/v1/live_chat/get_live_chat). Эфир канала
программа находит сама по адресу youtube.com/@ник/live.

TikTok читается библиотекой TikTokLive. Подключение к эфиру подписывает
сервис Euler Stream: без ключа число подключений в день ограничено, свой
бесплатный ключ это ограничение поднимает.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from typing import Awaitable, Callable

from .events import ChatMessage

OnMsg = Callable[[ChatMessage], None]
OnStatus = Callable[..., None]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
YT_HEADERS = {"User-Agent": UA, "Accept-Language": "ru,en;q=0.8"}
YT_COOKIES = {"SOCS": "CAI", "CONSENT": "YES+"}  # без них в Европе страница согласия
WAIT_OFFLINE = 60      # как часто проверять, не начался ли эфир, с
RETRY_ERROR = 30       # пауза после ошибки, с


# цвета ников по умолчанию, как у Twitch: на YouTube и в TikTok своих нет
NICK_COLORS = ("#FF0000", "#0000FF", "#008000", "#B22222", "#FF7F50", "#9ACD32", "#FF4500", "#2E8B57",
               "#DAA520", "#D2691E", "#5F9EA0", "#1E90FF", "#FF69B4", "#8A2BE2", "#00FF7F")


def nick_color(key: str) -> str:
    """Постоянный цвет ника для зрителя (один и тот же между запусками)."""
    import zlib
    return NICK_COLORS[zlib.crc32(key.encode("utf-8")) % len(NICK_COLORS)]


class _Seen:
    """Последние id сообщений: после переподключения не показывать их снова."""

    def __init__(self, size: int = 500):
        self.q: deque[str] = deque(maxlen=size)
        self.s: set[str] = set()

    def add(self, key: str) -> bool:
        """True, если сообщение новое."""
        if not key:
            return True
        if key in self.s:
            return False
        if len(self.q) == self.q.maxlen:
            self.s.discard(self.q[0])
        self.q.append(key)
        self.s.add(key)
        return True


# --- YouTube ------------------------------------------------------------------

def youtube_target(text: str) -> tuple[str, str] | None:
    """Что ввёл пользователь → ("video", id) или ("channel", путь вида @ник
    или channel/UC…). None — не похоже ни на канал, ни на видео."""
    s = (text or "").strip()
    if not s:
        return None
    m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([\w-]{11})(?![\w-])", s)
    if m:
        return "video", m.group(1)
    m = re.search(r"youtube\.com/(@[\w.\-%]+|channel/UC[\w-]{22}|c/[\w.\-%]+|user/[\w.\-%]+)", s)
    if m:
        return "channel", m.group(1)
    if re.fullmatch(r"UC[\w-]{22}", s):
        return "channel", "channel/" + s
    if re.fullmatch(r"@?[\w.\-]{3,100}", s):
        return "channel", "@" + s.lstrip("@")
    return None


def _json_after(html: str, marker: str) -> dict | None:
    i = html.find(marker)
    if i < 0:
        return None
    i = html.find("{", i)
    try:
        return json.JSONDecoder().raw_decode(html[i:])[0]
    except ValueError:
        return None


def _yt_live_video(html: str) -> str | None:
    """id эфира со страницы youtube.com/<канал>/live, если канал сейчас в эфире."""
    if '"isLiveNow":true' not in html and '"isLive":true' not in html:
        return None
    m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{11})"', html)
    return m.group(1) if m else None


def _yt_continuation(cont_list: list) -> tuple[str, int] | None:
    for c in cont_list or []:
        for v in c.values():
            if isinstance(v, dict) and v.get("continuation"):
                return v["continuation"], int(v.get("timeoutMs") or 3000)
    return None


YT_ROLES = {"OWNER": "broadcaster", "MODERATOR": "moderator"}


def youtube_message(item: dict) -> ChatMessage | None:
    """Элемент addChatItemAction.item → ChatMessage (текст и суперчаты)."""
    kind, r = next(iter(item.items()), (None, None))
    if kind not in ("liveChatTextMessageRenderer", "liveChatPaidMessageRenderer") or not isinstance(r, dict):
        return None
    text, emotes = "", []
    for run in r.get("message", {}).get("runs", []):
        if "text" in run:
            text += run["text"]
            continue
        em = run.get("emoji") or {}
        if not em.get("isCustomEmoji"):
            text += em.get("emojiId", "")  # обычный эмодзи: просто символ
            continue
        name = (em.get("shortcuts") or [em.get("emojiId", "")])[0]
        thumbs = em.get("image", {}).get("thumbnails") or []
        if not thumbs or not name:
            text += name
            continue
        emotes.append((len(text), len(text) + len(name) - 1, thumbs[-1]["url"]))
        text += name
    if kind == "liveChatPaidMessageRenderer":
        amount = r.get("purchaseAmountText", {}).get("simpleText", "")
        if amount:
            shift = len(amount) + 3
            emotes = [(a + shift, b + shift, u) for a, b, u in emotes]
            text = f"💰 {amount} " + text
    role = ""
    for b in r.get("authorBadges", []):
        br = b.get("liveChatAuthorBadgeRenderer", {})
        icon = br.get("icon", {}).get("iconType", "")
        if icon in YT_ROLES:
            role = YT_ROLES[icon]
            break
        if br.get("customThumbnail") and not role:
            role = "subscriber"  # спонсор канала
    user = r.get("authorName", {}).get("simpleText", "").lstrip("@")
    if not user or not text.strip():
        return None
    return ChatMessage(user=user, text=text, is_mod=role in ("broadcaster", "moderator"),
                       platform="youtube", id=r.get("id", ""), user_id=r.get("authorExternalChannelId", ""),
                       color=nick_color(r.get("authorExternalChannelId") or user), role=role, emotes=emotes)


async def run_youtube(target_text: str, on_msg: OnMsg, on_status: OnStatus,
                      sleep: Callable[[float], Awaitable] = asyncio.sleep) -> None:
    """Бесконечно: ждёт эфир канала, читает его чат, после эфира снова ждёт."""
    import httpx
    target = youtube_target(target_text)
    if not target:
        on_status(ok=False, channel=target_text, waiting=False, error="не понял, какой это канал YouTube")
        return
    kind, value = target
    seen = _Seen()
    async with httpx.AsyncClient(headers=YT_HEADERS, cookies=YT_COOKIES, follow_redirects=True,
                                 timeout=20) as http:
        while True:
            try:
                if kind == "video":
                    video = value
                else:
                    r = await http.get(f"https://www.youtube.com/{value}/live")
                    if r.status_code == 404:
                        on_status(ok=False, channel=value, waiting=False, error="канал не найден")
                        await sleep(WAIT_OFFLINE * 5)
                        continue
                    video = _yt_live_video(r.text)
                if not video:
                    on_status(ok=None, channel=value, waiting=True, error="")
                    await sleep(WAIT_OFFLINE)
                    continue
                await _youtube_chat(http, video, value, on_msg, on_status, seen, sleep)
                on_status(ok=None, channel=value, waiting=True, error="")
                await sleep(WAIT_OFFLINE if kind == "channel" else WAIT_OFFLINE * 5)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[youtube] {e!r}")
                on_status(ok=False, channel=value, waiting=False, error=str(e)[:200] or type(e).__name__)
                await sleep(RETRY_ERROR)


async def _youtube_chat(http, video: str, label: str, on_msg: OnMsg, on_status: OnStatus,
                        seen: _Seen, sleep) -> None:
    """Читает чат эфира, пока он идёт."""
    r = await http.get("https://www.youtube.com/live_chat", params={"v": video, "is_popout": 1})
    data = _json_after(r.text, 'window["ytInitialData"]') or _json_after(r.text, "ytInitialData =")
    m = re.search(r'"INNERTUBE_CONTEXT_CLIENT_VERSION":"([^"]+)"', r.text)
    lcr = (data or {}).get("contents", {}).get("liveChatRenderer")
    if not lcr or not m:
        return  # чата нет: эфир закончился или чат выключен
    # то, что уже было в чате до подключения, не показываем: только новое
    for a in lcr.get("actions", []):
        it = a.get("addChatItemAction", {}).get("item", {})
        for v in it.values():
            if isinstance(v, dict):
                seen.add(v.get("id", ""))
    cont = _yt_continuation(lcr.get("continuations"))
    body = {"context": {"client": {"clientName": "WEB", "clientVersion": m.group(1)}}}
    print(f"[youtube] читаю чат эфира {video}")
    on_status(ok=True, channel=label, waiting=False, error="", video=video)
    while cont:
        resp = await http.post("https://www.youtube.com/youtubei/v1/live_chat/get_live_chat",
                               params={"prettyPrint": "false"}, json={**body, "continuation": cont[0]})
        resp.raise_for_status()
        lc = resp.json().get("continuationContents", {}).get("liveChatContinuation")
        if not lc:
            print("[youtube] чат эфира закрыт")
            return
        for a in lc.get("actions", []):
            item = a.get("addChatItemAction", {}).get("item")
            if item:
                msg = youtube_message(item)
                if msg and seen.add(msg.id):
                    on_msg(msg)
        cont = _yt_continuation(lc.get("continuations"))
        if cont:
            await sleep(min(max(cont[1], 1000), 8000) / 1000)


# --- TikTok -------------------------------------------------------------------

def tiktok_user(text: str) -> str:
    """@ник, ник или ссылка tiktok.com/@ник → ник без @, строчными.
    TikTok различает регистр: на «NedomeasoManhwa» отвечает «пользователь
    не найден», а «nedomeasomanhwa» находит. Ники там всегда строчные."""
    s = (text or "").strip()
    m = re.search(r"tiktok\.com/@([\w.\-]+)", s)
    if m:
        return m.group(1).lower()
    return s.lstrip("@").strip("/").lower()


def tiktok_message(event, streamer: str) -> ChatMessage | None:
    """CommentEvent библиотеки TikTokLive → ChatMessage."""
    text = (getattr(event, "content", "") or "").strip()
    u = getattr(event, "user", None)
    if not text or u is None:
        return None
    login = (getattr(u, "unique_id", "") or "").strip()
    role = ""
    if login and login.lower() == streamer.lower():
        role = "broadcaster"
    else:
        try:
            if u.is_moderator:
                role = "moderator"
        except Exception:
            pass
    common = getattr(event, "common", None)
    msg_id = str(getattr(common, "msg_id", "") or "") if common else ""
    user_id = str(getattr(u, "id", "") or login)
    return ChatMessage(user=(getattr(u, "nickname", "") or login or "?").strip(), text=text,
                       is_mod=bool(role), platform="tiktok", id=msg_id, user_id=user_id,
                       color=nick_color(login or user_id), role=role)


async def run_tiktok(user_text: str, on_msg: OnMsg, on_status: OnStatus, api_key: str = "",
                     sleep: Callable[[float], Awaitable] = asyncio.sleep) -> None:
    """Бесконечно: ждёт эфир в TikTok, читает его чат, после эфира снова ждёт."""
    user = tiktok_user(user_text)
    if not user:
        return
    try:
        from TikTokLive import TikTokLiveClient
        from TikTokLive.client.errors import (SignatureRateLimitError, UserNotFoundError,
                                              UserOfflineError)
        from TikTokLive.client.web.web_settings import WebDefaults
        from TikTokLive.events import CommentEvent, ConnectEvent, DisconnectEvent
    except ImportError as e:
        on_status(ok=False, channel=user, waiting=False, error=f"нет библиотеки TikTokLive ({e})")
        return
    WebDefaults.tiktok_sign_api_key = api_key.strip() or None
    seen = _Seen()
    while True:
        client = TikTokLiveClient(unique_id="@" + user)

        @client.on(ConnectEvent)
        async def _connected(_ev):
            print(f"[tiktok] читаю чат эфира @{user}")
            on_status(ok=True, channel=user, waiting=False, error="")

        @client.on(CommentEvent)
        async def _comment(ev):
            try:
                msg = tiktok_message(ev, user)
            except Exception as e:
                print(f"[tiktok] не разобрал сообщение ({e!r})")
                return
            if msg and seen.add(msg.id):
                on_msg(msg)

        @client.on(DisconnectEvent)
        async def _disconnected(_ev):
            on_status(ok=None, channel=user, waiting=True, error="")

        try:
            if not await client.is_live():
                on_status(ok=None, channel=user, waiting=True, error="")
                await sleep(WAIT_OFFLINE)
                continue
            # не client.connect(): при отмене он гасит все задачи цикла asyncio
            task = await client.start(fetch_live_check=False)
            await task
            on_status(ok=None, channel=user, waiting=True, error="")
            await sleep(10)
        except asyncio.CancelledError:
            raise
        except UserOfflineError:
            on_status(ok=None, channel=user, waiting=True, error="")
            await sleep(WAIT_OFFLINE)
        except UserNotFoundError:
            on_status(ok=False, channel=user, waiting=False, error="аккаунт TikTok не найден")
            await sleep(WAIT_OFFLINE * 5)
        except Exception as e:
            err = str(e) or type(e).__name__
            print(f"[tiktok] {err[:300]}")
            if isinstance(e, ValueError) and "Expecting value" in err:
                # TikTok иногда отдаёт пустую страницу вместо ответа: просто повторим
                on_status(ok=None, channel=user, waiting=True, error="")
                await sleep(RETRY_ERROR)
                continue
            if isinstance(e, SignatureRateLimitError) or "429" in err:
                err = "исчерпан лимит подключений Euler Stream. Подождите или укажите свой ключ."
            on_status(ok=False, channel=user, waiting=False, error=err[:200])
            await sleep(RETRY_ERROR * 2)
        finally:
            try:
                await client.disconnect(close_client=True)
            except (Exception, asyncio.CancelledError):
                pass  # отмена, если она была, всё равно пойдёт дальше
