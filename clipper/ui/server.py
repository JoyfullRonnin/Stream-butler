"""Веб-сервер панели: страница, события по WebSocket и небольшой API.

Слушает только 127.0.0.1 (по умолчанию): пароль OBS и управление стримом
не должны быть доступны из сети.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import WSMsgType, web

if TYPE_CHECKING:
    from ..controller import Controller

HERE = Path(__file__).parent


def public_config(cfg: dict) -> dict:
    """Конфиг для панели: без пароля OBS (только признак, что он задан)."""
    out = copy.deepcopy(cfg)
    out["obs"]["has_password"] = bool(out["obs"].get("password"))
    out["obs"]["password"] = ""
    return out


def clean_changes(changes: dict) -> dict:
    """Пустой пароль из панели значит «не менять»."""
    obs = changes.get("obs")
    if isinstance(obs, dict):
        obs.pop("has_password", None)
        if not obs.get("password"):
            obs.pop("password", None)
        if not obs:
            changes.pop("obs")
    return changes


def make_app(ctl: Controller) -> web.Application:
    app = web.Application()
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request):
        return web.FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})

    @routes.get("/overlay/{name}")
    async def overlay(request):
        """Оверлеи для браузерных источников OBS: /overlay/brb, /overlay/deaths."""
        name = request.match_info["name"]
        path = HERE.parent / "overlays" / f"{name}.html"
        if name not in ("brb", "deaths", "replay", "cover", "watch", "game") or not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "no-store"})

    @routes.get("/ws")
    async def ws_handler(request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        q = ctl.bus.subscribe()
        await ws.send_json({"type": "hello", "status": ctl.bus.status,
                            "history": list(ctl.bus.history)})

        async def pump():
            while True:
                msg = await q.get()
                await ws.send_json(msg)

        pump_task = asyncio.create_task(pump())
        try:
            async for msg in ws:  # панель сама ничего не шлёт, только держим соединение
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            pump_task.cancel()
            ctl.bus.unsubscribe(q)
        return ws

    @routes.get("/api/config")
    async def get_config(request):
        from ..config import load_config
        return web.json_response(public_config(load_config(ctl.config_path)))

    @routes.post("/api/config")
    async def post_config(request):
        changes = clean_changes(await request.json())
        try:
            ctl.save(changes)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True})

    @routes.post("/api/restart")
    async def restart(request):
        ctl.restart()
        return web.json_response({"ok": True})

    @routes.post("/api/action")
    async def action(request):
        data = await request.json()
        app_ = ctl.app
        if not app_ or not app_.loop:
            return web.json_response({"ok": False, "error": "программа не запущена"}, status=409)
        try:
            await app_.ui_action(data.get("kind", ""), data.get("scene", ""), data.get("value"))
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True})

    @routes.post("/api/twitch/login")
    async def twitch_login(request):
        started = ctl.twitch_login()
        return web.json_response({"ok": True, "started": started})

    @routes.post("/api/twitch/rewards/sync")
    async def rewards_sync(request):
        """Создать на Twitch награды из таблицы, которых там ещё нет."""
        app_ = ctl.app
        if not app_ or not app_.loop:
            return web.json_response({"ok": False, "error": "программа не запущена"}, status=409)
        try:
            res = await app_.features.sync_rewards()
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True, **res})

    @routes.get("/api/meta")
    async def meta(request):
        """Списки для выпадающих меню: микрофоны, сцены и источники OBS."""
        out = {"devices": [], "scenes": [], "inputs": [], "obs_error": ""}
        try:
            out["devices"] = await asyncio.to_thread(_devices)
        except Exception as e:
            out["devices_error"] = str(e)
        app_ = ctl.app
        if app_:
            try:
                out["scenes"] = await asyncio.to_thread(app_.obs.scene_names)
                out["inputs"] = await asyncio.to_thread(app_.obs.input_names)
            except Exception as e:
                out["obs_error"] = str(e)
        return web.json_response(out)

    @routes.post("/api/vocab")
    async def vocab(request):
        """Какие слова модель распознавания не знает."""
        from ..audio import missing_words
        words = [w.strip().lower() for w in (await request.json()).get("words", []) if w.strip()]
        model = ctl.cfg["voice"]["model_path"]
        if not words or not Path(model).exists():
            return web.json_response({"missing": []})
        missing = await asyncio.to_thread(missing_words, model, words)
        return web.json_response({"missing": missing})

    app.add_routes(routes)
    return app


def _devices() -> list[dict]:
    import sounddevice as sd
    default_in = sd.default.device[0]
    hostapis = sd.query_hostapis()
    out = []
    for i, d in enumerate(sd.query_devices()):
        # MME (первый host API) даёт каждое устройство один раз и с понятным именем
        if d["max_input_channels"] > 0 and d["hostapi"] == 0:
            out.append({"index": i, "name": d["name"], "default": i == default_in,
                        "api": hostapis[d["hostapi"]]["name"]})
    return out


async def start_server(ctl: Controller, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(make_app(ctl), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    try:
        await site.start()
    except OSError as e:
        await runner.cleanup()
        raise RuntimeError(f"порт {port} занят: программа уже запущена? ({e})") from e
    print(f"[ui] панель управления: http://{host}:{port}")
    return runner


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)
