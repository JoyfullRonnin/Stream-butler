"""События Twitch в реальном времени (EventSub по WebSocket):
награды за баллы канала и входящие рейды."""
from __future__ import annotations

import asyncio
import json
from typing import Callable

import websockets

EVENTSUB_URL = "wss://eventsub.wss.twitch.tv/ws"
REWARD = "channel.channel_points_custom_reward_redemption.add"
RAID = "channel.raid"
FOLLOW = "channel.follow"
NAMES = {REWARD: "награды", RAID: "рейды", FOLLOW: "фоллоу"}


def wanted_subscriptions(user_id: str, rewards: bool, raids: bool,
                         follows: bool = False) -> list[tuple[str, dict]]:
    subs = []
    if follows:
        subs.append((FOLLOW, {"broadcaster_user_id": user_id, "moderator_user_id": user_id}))
    if rewards:
        subs.append((REWARD, {"broadcaster_user_id": user_id}))
    if raids:
        subs.append((RAID, {"to_broadcaster_user_id": user_id}))
    return subs


async def run_eventsub(api, subs: list[tuple[str, dict]],
                       on_event: Callable[[str, dict], None],
                       on_status: Callable[[bool], None] | None = None) -> None:
    """Держит соединение, подписывается на события и передаёт их в on_event.
    Переподключается сам: по просьбе Twitch (session_reconnect) без
    повторной подписки, после обрыва — с новой подпиской."""
    status = on_status or (lambda ok: None)
    url, resubscribe, backoff = EVENTSUB_URL, True, 1
    while True:
        try:
            async with websockets.connect(url) as ws:
                keepalive = 30
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=keepalive + 10)
                    msg = json.loads(raw)
                    kind = msg["metadata"]["message_type"]
                    payload = msg.get("payload", {})
                    if kind == "session_welcome":
                        session = payload["session"]
                        keepalive = session.get("keepalive_timeout_seconds") or 30
                        if resubscribe:
                            ok = [await (api.eventsub_subscribe(t, c, session["id"], version="2")
                                         if t == FOLLOW else api.eventsub_subscribe(t, c, session["id"]))
                                  for t, c in subs]
                            names = ", ".join(NAMES.get(t, t) for (t, _), good in zip(subs, ok) if good)
                            print(f"[eventsub] подключён: {names or 'подписок нет'}")
                        status(True)
                        backoff = 1
                    elif kind == "notification":
                        on_event(payload["subscription"]["type"], payload["event"])
                    elif kind == "session_reconnect":
                        url = payload["session"]["reconnect_url"]
                        resubscribe = False  # подписки переедут на новое соединение сами
                        break
                    elif kind == "revocation":
                        print(f"[eventsub] Twitch отозвал подписку "
                              f"{payload['subscription']['type']}: "
                              f"{payload['subscription'].get('status')}")
                    # session_keepalive: просто признак жизни
            # сюда попадаем только после session_reconnect: идём на новый url
        except asyncio.CancelledError:
            raise
        except Exception as e:
            status(False)
            print(f"[eventsub] соединение потеряно ({e!r}); повтор через {backoff} с")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
            url, resubscribe = EVENTSUB_URL, True
