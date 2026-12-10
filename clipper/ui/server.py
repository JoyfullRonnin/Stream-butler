"""Веб-сервер панели: страница, события по WebSocket и небольшой API.

Слушает только 127.0.0.1 (по умолчанию): пароль OBS и управление стримом
не должны быть доступны из сети.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import WSMsgType, web

from ..obs import error_text as obs_error_text  # noqa: E402
from ..paths import personal_overlays  # noqa: E402

if TYPE_CHECKING:
    from ..controller import Controller

HERE = Path(__file__).parent
BUILTIN_OVERLAYS = ("replay", "cover", "deaths", "chat", "chatdock", "tts", "alerts")
TTS_SOURCE = "Stream Butler TTS"  # имя источника озвучки в OBS
ALERTS_SOURCE = "Stream Butler Alerts"  # отдельный источник алертов (на весь экран)
PLACE_FIELDS = ("sources_place", "own_scene", "own_scene_everywhere")
# (раздел, секрет, признак «задан») — секреты в панель не отдаются
SECRET_FIELDS = (("obs", "password", "has_password"), ("assistant", "api_key", "has_api_key"),
                 ("tts", "elevenlabs_key", "has_elevenlabs_key"),
                 ("chat", "tiktok_api_key", "has_tiktok_api_key"))


def public_config(cfg: dict) -> dict:
    """Конфиг для панели и MCP: без паролей и ключей (только признак, что
    они заданы: has_password, has_api_key, has_elevenlabs_key)."""
    out = copy.deepcopy(cfg)
    for section, secret, flag in SECRET_FIELDS:
        part = out.get(section)
        if isinstance(part, dict):
            part[flag] = bool(part.get(secret))
            part[secret] = ""
    return out


def clean_changes(changes: dict) -> dict:
    """Пустой пароль (и ключ API помощника) из панели значит «не менять»."""
    for section, secret, flag in SECRET_FIELDS:
        part = changes.get(section)
        if isinstance(part, dict):
            part.pop(flag, None)
            if not part.get(secret):
                part.pop(secret, None)
            if not part:
                changes.pop(section)
    return changes


def same_origin(request) -> bool:
    """POST только со страниц самой панели. Иначе любой сайт в браузере мог бы
    отправить запрос на 127.0.0.1 и поменять настройки. Браузер всегда
    ставит Origin на POST; у запросов не из браузера его нет."""
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    host = request.host  # 127.0.0.1:8765 или localhost:8765
    return origin in (f"http://{host}", f"https://{host}")


@web.middleware
async def origin_guard(request, handler):
    if request.method != "GET" and not same_origin(request):
        return web.json_response({"ok": False, "error": "чужой источник запроса"}, status=403)
    return await handler(request)


def make_app(ctl: Controller) -> web.Application:
    app = web.Application(middlewares=[origin_guard])
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request):
        return web.FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})

    @routes.get("/overlay/{name}")
    async def overlay(request):
        """Оверлеи для браузерных источников OBS: /overlay/cover, /overlay/deaths.
        Сначала ищем в личной папке пользователя (свои оверлеи или замена
        встроенных), потом среди встроенных."""
        name = request.match_info["name"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise web.HTTPNotFound()
        path = personal_overlays() / f"{name}.html"
        if not path.exists():
            path = HERE.parent / "overlays" / f"{name}.html"
            if name not in BUILTIN_OVERLAYS or not path.exists():
                raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "no-store"})

    @routes.get("/ws")
    async def ws_handler(request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        q = ctl.bus.subscribe()
        await ws.send_json({"type": "hello", "status": ctl.bus.status,
                            "history": list(ctl.bus.history), "chat": list(ctl.bus.chat)})

        async def pump():
            while True:
                msg = await q.get()
                await ws.send_json(msg)

        pump_task = asyncio.create_task(pump())
        player = ctl.tts.overlay
        alerts = getattr(ctl, "alerts", None)
        try:
            # панель ничего не шлёт; пишет сюда только источник озвучки в OBS
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                kind = data.get("type") if isinstance(data, dict) else None
                # плеером может стать только страница самой программы
                if kind == "tts_player" and same_origin(request):
                    player.add(ws)
                elif kind == "alerts_player" and alerts is not None and same_origin(request):
                    alerts.add(ws)
                elif kind == "tts_done" and ws in player.players:
                    player.done(data.get("id"))
        finally:
            pump_task.cancel()
            ctl.bus.unsubscribe(q)
            player.remove(ws)
            if alerts is not None:
                alerts.remove(ws)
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

    @routes.get("/api/data-location")
    async def data_location(request):
        from ..paths import config_root, data_home
        return web.json_response({"path": str(data_home()), "default": str(config_root())})

    @routes.post("/api/data-location")
    async def data_location_set(request):
        path = str((await request.json()).get("path", "")).strip()
        if not path:
            return web.json_response({"ok": False, "error": "укажи папку"}, status=400)
        try:
            new = await ctl.relocate(path)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True, "path": new})

    # --- вкладка «Приложение» ----------------------------------------------
    @routes.get("/api/app")
    async def app_info(request):
        from .. import __version__
        from ..models import installed
        from ..paths import config_root, data_home, is_frozen
        return web.json_response({
            "version": __version__, "data_dir": str(data_home()), "default_dir": str(config_root()),
            "frozen": is_frozen(),
            "installed": await asyncio.to_thread(installed), "update": ctl.update,
            "model_path": ctl.cfg["voice"]["model_path"],
        })

    @routes.get("/api/models")
    async def models_list(request):
        from ..models import fetch_catalog, installed
        if not getattr(ctl, "_catalog", None):
            ctl._catalog = await fetch_catalog(ctl.http())
        return web.json_response({"models": ctl._catalog,
                                  "installed": await asyncio.to_thread(installed)})

    @routes.post("/api/models/download")
    async def models_download(request):
        from ..models import fetch_catalog
        data = await request.json()
        catalog = getattr(ctl, "_catalog", None) or await fetch_catalog(ctl.http())
        model = next((m for m in catalog if m["name"] == data.get("name")), None)
        if not model:
            return web.json_response({"ok": False, "error": "нет такой модели"}, status=400)
        if not ctl.download_model(model, bool(data.get("use"))):
            return web.json_response({"ok": False, "error": "уже идёт загрузка"}, status=409)
        return web.json_response({"ok": True})

    @routes.post("/api/models/use")
    async def models_use(request):
        from ..models import installed
        data = await request.json()
        name = str(data.get("name", ""))
        if name not in await asyncio.to_thread(installed):
            return web.json_response({"ok": False, "error": "модель не скачана"}, status=400)
        ctl.use_model(name, str(data.get("lang", "")), bool(data.get("preset")))
        return web.json_response({"ok": True})

    @routes.get("/api/status")
    async def status(request):
        """Состояние для MCP и внешних помощников: то же, что видит панель."""
        from .. import __version__
        return web.json_response({"version": __version__, "status": ctl.bus.status, "update": ctl.update})

    @routes.post("/api/update/install")
    async def update_install(request):
        if not ctl.install_update():
            return web.json_response({"ok": False, "error": "обновление уже скачивается"}, status=409)
        return web.json_response({"ok": True})

    @routes.get("/api/mcp")
    async def mcp_info(request):
        from ..claude_link import claude_code_command, config_paths, mcp_command, snippet
        port = ctl.cfg["ui"]["port"]
        return web.json_response({"entry": mcp_command(port), "snippet": snippet(port),
                                  "claude_code": claude_code_command(port),
                                  "paths": [str(p) for p in config_paths()]})

    @routes.post("/api/mcp/connect-claude")
    async def mcp_connect(request):
        from ..claude_link import connect
        try:
            written = await asyncio.to_thread(connect, ctl.cfg["ui"]["port"])
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True, "paths": written})

    # --- озвучка сообщений ---------------------------------------------------
    TTS_FIELDS = {"enabled": bool, "engine": str, "voice": str, "rate": int, "volume": int,
                  "template": str, "max_chars": int, "filter_links": bool, "banned_words": list,
                  "skip_command": str, "elevenlabs_voice": str, "elevenlabs_model": str, "output": str,
                  "edge_voice": str, "voice_choice": bool, "voice_command": str}

    def tts_settings() -> dict:
        from ..config import load_config
        return load_config(ctl.config_path)["tts"]

    @routes.get("/api/tts")
    async def tts_state(request):
        from ..tts import EDGE_VOICES, ELEVEN_MODELS, windows_voices
        if getattr(ctl, "_win_voices", None) is None:
            ctl._win_voices = await asyncio.to_thread(windows_voices)
        s = tts_settings()
        pub = {k: v for k, v in s.items() if k != "elevenlabs_key"}
        return web.json_response({"settings": {**pub, "has_elevenlabs_key": bool(s.get("elevenlabs_key"))},
                                  "windows_voices": ctl._win_voices, "eleven_models": ELEVEN_MODELS,
                                  "edge_fallback": EDGE_VOICES,
                                  "speaking": ctl.tts.current is not None, "pending": ctl.tts.pending,
                                  "obs_players": len(ctl.tts.overlay.players), "obs_source": TTS_SOURCE})

    @routes.post("/api/tts/settings")
    async def tts_settings_set(request):
        """Настройки озвучки применяются сразу, без перезапуска программы."""
        from ..config import save_config
        data = await request.json()
        changes = {}
        for k, kind in TTS_FIELDS.items():
            if k not in data:
                continue
            v = data[k]
            try:
                changes[k] = ([str(x).strip() for x in v if str(x).strip()] if kind is list
                              else kind(v) if kind is not str else str(v).strip())
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": f"неверное значение: {k}"}, status=400)
        from ..tts import ENGINES, clean_presets
        if changes.get("engine", "windows") not in ENGINES:
            return web.json_response({"ok": False, "error": "неизвестный голос"}, status=400)
        if "presets" in data:
            changes["presets"] = clean_presets(data["presets"])
        if "voice_command" in changes and changes["voice_command"] and not changes["voice_command"].startswith("!"):
            changes["voice_command"] = "!" + changes["voice_command"]
        if changes.get("output", "device") not in ("device", "obs"):
            return web.json_response({"ok": False, "error": "неизвестный вывод звука"}, status=400)
        if data.get("elevenlabs_key"):
            changes["elevenlabs_key"] = str(data["elevenlabs_key"]).strip()
        if data.get("clear_key"):
            changes["elevenlabs_key"] = ""
        try:
            save_config(ctl.config_path, {"tts": changes})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True})

    @routes.post("/api/tts/eleven-voices")
    async def tts_eleven_voices(request):
        from ..tts import TtsError, eleven_voices
        import httpx
        key = str((await request.json()).get("key", "")).strip() or tts_settings().get("elevenlabs_key", "")
        if not key:
            return web.json_response({"ok": False, "error": "вставьте ключ ElevenLabs"}, status=400)
        try:
            with httpx.Client() as http:
                voices = await asyncio.to_thread(eleven_voices, http, key)
        except TtsError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        except httpx.HTTPError as e:
            return web.json_response({"ok": False, "error": f"ElevenLabs не отвечает ({e})"}, status=502)
        return web.json_response({"ok": True, "voices": voices})

    @routes.get("/api/tts/edge-voices")
    async def tts_edge_voices(request):
        """Голоса Microsoft Edge (через интернет); если сервис не ответил —
        короткий встроенный список русских и многоязычных."""
        from ..tts import EDGE_VOICES, edge_voices
        if not getattr(ctl, "_edge_voices", None):
            try:
                ctl._edge_voices = await asyncio.to_thread(edge_voices)
            except Exception as e:
                return web.json_response({"ok": True, "voices": EDGE_VOICES, "offline": True, "error": str(e)[:200]})
        return web.json_response({"ok": True, "voices": ctl._edge_voices})

    @routes.post("/api/tts/test")
    async def tts_test(request):
        """Проверка озвучки: обычным голосом, персонажем из списка (voice)
        или персонажем из таблицы, ещё не сохранённым (preset)."""
        from ..tts import clean_presets
        data = await request.json()
        text = str(data.get("text", "")).strip() or "Проверка озвучки"
        preset = None
        if isinstance(data.get("preset"), dict):  # у строки таблицы может ещё не быть имени
            preset = clean_presets([{**data["preset"], "name": data["preset"].get("name") or "проверка"}])[0]
        said = ctl.tts.say("Stream Butler", text, force=True, voice=str(data.get("voice") or ""), preset=preset)
        if not said:
            return web.json_response({"ok": False, "error": "сообщение отфильтровано"}, status=400)
        return web.json_response({"ok": True, "text": said})

    @routes.get("/api/tts/audio/{sid}")
    async def tts_audio(request):
        """WAV для источника озвучки в OBS; живёт, пока сообщение читается."""
        data = ctl.tts.overlay.audio.get(request.match_info["sid"])
        if data is None:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type="audio/wav", headers={"Cache-Control": "no-store"})

    @routes.post("/api/tts/obs-source")
    async def tts_obs_source(request):
        """Добавить в OBS источник озвучки и включить вывод в OBS."""
        from ..config import save_config
        app_, port = ctl.app, ctl.bus.overlay_port
        if app_ is None or not port:
            return web.json_response({"ok": False, "error": "программа ещё запускается"}, status=409)
        try:
            res = await add_obs_source(request, TTS_SOURCE, "tts", full=False)
        except Exception as e:
            return web.json_response({"ok": False, "error": obs_error_text(e)}, status=400)
        save_config(ctl.config_path, {"tts": {"output": "obs"}})
        return web.json_response({"ok": True, "name": TTS_SOURCE, **res})

    # --- источники программы в OBS: куда ставить ------------------------
    def obs_place() -> dict:
        from ..config import load_config
        o = load_config(ctl.config_path)["obs"]
        return {k: o[k] for k in PLACE_FIELDS}

    async def add_obs_source(request, name: str, overlay: str, full: bool) -> dict:
        """Добавить источник программы в OBS. В теле запроса можно прислать
        sources_place / own_scene / own_scene_everywhere — они запоминаются."""
        from ..config import save_config
        app_, port = ctl.app, ctl.bus.overlay_port
        if app_ is None or not port:
            raise ValueError("программа ещё запускается")
        try:
            data = await request.json()
        except Exception:
            data = {}
        place = obs_place()
        if isinstance(data, dict):
            if data.get("sources_place") in ("scenes", "scene"):
                place["sources_place"] = data["sources_place"]
            if str(data.get("own_scene") or "").strip():
                place["own_scene"] = " ".join(str(data["own_scene"]).split())[:100]
            if "own_scene_everywhere" in data:
                place["own_scene_everywhere"] = bool(data["own_scene_everywhere"])
        res = await asyncio.to_thread(app_.obs.ensure_browser_source, name,
                                      f"http://127.0.0.1:{port}/overlay/{overlay}", full,
                                      place["sources_place"], place["own_scene"],
                                      place["own_scene_everywhere"])
        save_config(ctl.config_path, {"obs": place})
        return res

    @routes.get("/api/obs/scenes")
    async def obs_scenes(request):
        """Сцены OBS для выбора своей сцены и где уже стоят наши источники."""
        app_ = ctl.app
        out = {"ok": True, **obs_place(), "scenes": [], "sources": {}}
        if app_ is None:
            return web.json_response(out)
        try:
            tree = await asyncio.to_thread(app_.obs.scene_tree)
        except Exception as e:
            return web.json_response({**out, "ok": False, "error": obs_error_text(e)})
        out["scenes"] = tree["scenes"]
        for src in (TTS_SOURCE, ALERTS_SOURCE):
            out["sources"][src] = [sc for sc, items in tree["items"].items() if src in items]
        return web.json_response(out)

    # --- алерты ----------------------------------------------------------
    @routes.get("/api/alerts")
    async def alerts_state(request):
        from ..config import load_config
        from ..alerts import MAX_UPLOAD
        return web.json_response({"alerts": load_config(ctl.config_path)["alerts"],
                                  "files": ctl.alerts.files(), "players": len(ctl.alerts.players),
                                  "obs_source": ALERTS_SOURCE, "max_upload": MAX_UPLOAD})

    @routes.post("/api/alerts/save")
    async def alerts_save(request):
        """Сохранить список алертов (действует сразу, без перезапуска)."""
        from ..alerts import clean_alerts
        from ..config import save_config
        data = await request.json()
        items = clean_alerts(data.get("alerts") if isinstance(data, dict) else None)
        save_config(ctl.config_path, {"alerts": items})
        return web.json_response({"ok": True, "alerts": items})

    # --- чат-бот -----------------------------------------------------------
    @routes.get("/api/bot")
    async def bot_state(request):
        from ..bot import FOLLOW_SCOPE, VARS
        from ..config import load_config
        app_ = ctl.app
        tw = app_.twitch if app_ else None
        counters = app_.bot.counters.data if app_ else {}
        bot_api = await app_.bot.bot_account() if app_ else None
        return web.json_response({"bot": load_config(ctl.config_path)["bot"], "vars": list(VARS),
                                  "login": (tw.login if tw else "") or "",
                                  "bot_login": (bot_api.login if bot_api else "") or "",
                                  "bot_error": app_.bot.bot_error if app_ else "",
                                  "follow_scope": bool(tw and FOLLOW_SCOPE in tw.scopes),
                                  "counters": counters})

    @routes.post("/api/bot/save")
    async def bot_save(request):
        """Сохранить настройки бота (действуют сразу, без перезапуска)."""
        from ..bot import clean_bot
        from ..config import save_config
        data = await request.json()
        bot = clean_bot(data.get("bot") if isinstance(data, dict) else None)
        save_config(ctl.config_path, {"bot": bot})
        return web.json_response({"ok": True, "bot": bot})

    @routes.post("/api/bot/login")
    async def bot_login(request):
        return web.json_response({"ok": True, "started": ctl.bot_login()})

    @routes.post("/api/bot/logout")
    async def bot_logout(request):
        await ctl.bot_logout()
        return web.json_response({"ok": True})

    @routes.post("/api/bot/preview")
    async def bot_preview(request):
        """Каким будет ответ команды (в чат не отправляется, счётчик не растёт)."""
        from ..bot import clean_bot, render
        app_ = ctl.app
        if not app_:
            return web.json_response({"ok": False, "error": "программа не запущена"}, status=409)
        data = await request.json()
        cmds = clean_bot({"commands": [data.get("command") or {}]})["commands"]
        if not cmds:
            return web.json_response({"ok": False, "error": "нет команды"}, status=400)
        c = cmds[0]
        tw = app_.twitch
        user = (tw.login if tw else "") or "streamer"
        args = str(data.get("args") or "").split()
        values = await app_.bot.values(c["reply"], user, (tw.user_id if tw else "") or "", args, c, bump=False)
        return web.json_response({"ok": True, "text": render(c["reply"], values)})

    @routes.post("/api/bot/counter")
    async def bot_counter(request):
        app_ = ctl.app
        if not app_:
            return web.json_response({"ok": False, "error": "программа не запущена"}, status=409)
        data = await request.json()
        n = app_.bot.counters.set(str(data.get("id") or ""), int(data.get("value") or 0))
        return web.json_response({"ok": True, "value": n})

    @routes.post("/api/alerts/test")
    async def alerts_test(request):
        """Показать алерт сейчас: по id сохранённого или несохранённый из формы."""
        from ..alerts import clean_alerts
        data = await request.json()
        a = data.get("alert") if isinstance(data, dict) else None
        if isinstance(a, dict):
            a = (clean_alerts([a]) or [None])[0]
        else:
            a = ctl.alerts.find(str(data.get("id") or ""))
        if a is None:
            return web.json_response({"ok": False, "error": "алерт не найден"}, status=404)
        if not ctl.alerts.fire(a, "Stream Butler", "panel"):
            return web.json_response({"ok": False, "error": "у алерта не выбран ни один файл"}, status=400)
        return web.json_response({"ok": True, "players": len(ctl.alerts.players)})

    @routes.post("/api/alerts/skip")
    async def alerts_skip(request):
        ctl.bus.publish("alerts_skip")
        return web.json_response({"ok": True})

    @routes.post("/api/alerts/upload")
    async def alerts_upload(request):
        """Загрузить файл алерта (картинка, видео, звук) в папку алертов."""
        from ..alerts import MAX_UPLOAD, media_kind, safe_filename
        reader = await request.multipart()
        part = await reader.next()
        while part is not None and part.name != "file":
            part = await reader.next()
        if part is None or not part.filename:
            return web.json_response({"ok": False, "error": "нет файла"}, status=400)
        from urllib.parse import unquote
        name = safe_filename(unquote(part.filename))  # некоторые клиенты кодируют имя как %D0%9C…
        if name is None:
            return web.json_response({"ok": False, "error": "такой тип файла не подходит"}, status=400)
        d = ctl.alerts.media_dir
        d.mkdir(parents=True, exist_ok=True)
        name = ctl.alerts.unique_name(name)
        tmp, size = d / (name + ".part"), 0
        try:
            with tmp.open("wb") as f:
                while chunk := await part.read_chunk(1 << 20):
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise ValueError("файл больше 300 МБ")
                    f.write(chunk)
            tmp.replace(d / name)
        except ValueError as e:
            tmp.unlink(missing_ok=True)
            return web.json_response({"ok": False, "error": str(e)}, status=413)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return web.json_response({"ok": True, "name": name, "kind": media_kind(name), "size": size})

    @routes.get("/alerts-media/{name}")
    async def alerts_media(request):
        path = ctl.alerts.media_path(request.match_info["name"])
        if path is None:
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    @routes.post("/api/alerts/obs-source")
    async def alerts_obs_source(request):
        """Добавить в OBS источник алертов (на весь холст, свой звук в микшере)."""
        try:
            res = await add_obs_source(request, ALERTS_SOURCE, "alerts", full=True)
        except Exception as e:
            return web.json_response({"ok": False, "error": obs_error_text(e)}, status=400)
        return web.json_response({"ok": True, "name": ALERTS_SOURCE, **res})

    @routes.post("/api/tts/skip")
    async def tts_skip(request):
        return web.json_response({"ok": True, "skipped": ctl.tts.skip()})

    @routes.post("/api/tts/clear")
    async def tts_clear(request):
        return web.json_response({"ok": True, "cleared": ctl.tts.clear()})

    # --- ИИ-помощник в панели ------------------------------------------------
    def assistant():
        from ..assistant import Assistant
        if ctl.assistant is None:
            ctl.assistant = Assistant(ctl.cfg["ui"]["port"], lambda **kw: ctl.bus.publish("assistant", **kw))
        return ctl.assistant

    def assistant_settings() -> dict:
        from ..config import load_config
        return load_config(ctl.config_path)["assistant"]

    @routes.get("/api/assistant")
    async def assistant_state(request):
        from ..assistant import ANTHROPIC_MODELS
        a, s = assistant(), assistant_settings()
        pub = {k: v for k, v in s.items() if k != "api_key"}
        return web.json_response({"log": a.log, "busy": a.busy, "models": ANTHROPIC_MODELS,
                                  "settings": {**pub, "has_api_key": bool(s.get("api_key"))}})

    @routes.post("/api/assistant/settings")
    async def assistant_settings_set(request):
        """Настройки помощника сохраняются без перезапуска программы."""
        from ..config import save_config
        data = await request.json()
        changes = {k: str(data[k]).strip() for k in ("provider", "model", "ollama_url", "ollama_model") if k in data}
        if changes.get("provider", "anthropic") not in ("anthropic", "ollama"):
            return web.json_response({"ok": False, "error": "неизвестный провайдер"}, status=400)
        if data.get("api_key"):
            changes["api_key"] = str(data["api_key"]).strip()
        if data.get("clear_key"):
            changes["api_key"] = ""
        try:
            save_config(ctl.config_path, {"assistant": changes})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True})

    @routes.post("/api/assistant/chat")
    async def assistant_chat(request):
        from ..assistant import AssistantError, Busy
        text = str((await request.json()).get("text", ""))
        try:
            r = await asyncio.to_thread(assistant().chat, assistant_settings(), text)
        except Busy:
            return web.json_response({"ok": False, "error": "помощник ещё отвечает на прошлое сообщение"}, status=409)
        except AssistantError as e:
            return web.json_response({"ok": False, "error": str(e), "log": assistant().log}, status=400)
        except Exception as e:
            return web.json_response({"ok": False, "error": f"{type(e).__name__}: {e}", "log": assistant().log}, status=500)
        return web.json_response({"ok": True, **r, "log": assistant().log})

    @routes.post("/api/assistant/reset")
    async def assistant_reset(request):
        a = assistant()
        if a.busy:
            return web.json_response({"ok": False, "error": "помощник ещё отвечает"}, status=409)
        a.reset()
        return web.json_response({"ok": True})

    @routes.post("/api/assistant/ollama-models")
    async def assistant_ollama(request):
        from ..assistant import AssistantError, ollama_models
        url = str((await request.json()).get("url", "")).strip()
        try:
            return web.json_response({"ok": True, "models": await asyncio.to_thread(ollama_models, url)})
        except AssistantError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)

    @routes.post("/api/update/check")
    async def update_check(request):
        return web.json_response({"ok": True, **(await ctl.check_updates())})

    @routes.post("/api/open-url")
    async def open_url_route(request):
        """Окно программы (pywebview) не открывает внешние ссылки само:
        панель просит открыть их браузером по умолчанию."""
        from ..osutil import open_url
        url = str((await request.json()).get("url", ""))
        if not url.startswith("https://"):
            return web.json_response({"ok": False, "error": "только https-ссылки"}, status=400)
        ok = await asyncio.to_thread(open_url, url)
        return web.json_response({"ok": ok})

    @routes.post("/api/open")
    async def open_path(request):
        """Открыть в Проводнике папку данных, лог или таблицу моментов."""
        import os
        from ..paths import LOG_FILE, data_home
        what = (await request.json()).get("what")
        home = data_home()
        if what == "alerts":
            ctl.alerts.media_dir.mkdir(parents=True, exist_ok=True)
        target = {"data": home, "models": home / "models", "log": home / LOG_FILE,
                  "alerts": ctl.alerts.media_dir,
                  "markers": home / ctl.cfg["output"]["log_file"]}.get(what)
        if target is None:
            return web.json_response({"ok": False, "error": "неизвестно, что открыть"}, status=400)
        if not target.exists():
            return web.json_response({"ok": False, "error": f"{target} пока нет"}, status=404)
        await asyncio.to_thread(os.startfile, str(target))
        return web.json_response({"ok": True})

    @routes.post("/api/config/export")
    async def config_export(request):
        """Сохранить настройки (без пароля OBS) в папку «Загрузки» и показать файл."""
        import subprocess
        import time
        from ..config import export_config
        text = await asyncio.to_thread(export_config, ctl.config_path)
        folder = Path.home() / "Downloads"
        if not folder.is_dir():
            folder = Path.home()
        out = folder / f"StreamButler-settings-{time.strftime('%Y%m%d-%H%M')}.toml"
        out.write_text(text, "utf-8")
        subprocess.Popen(["explorer", "/select,", str(out)])
        return web.json_response({"ok": True, "path": str(out)})

    @routes.post("/api/config/import")
    async def config_import(request):
        from ..config import import_config
        text = str((await request.json()).get("text", ""))
        try:
            await asyncio.to_thread(import_config, ctl.config_path, text)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        print("[ui] настройки загружены из файла, перезапускаю")
        ctl.restart()
        return web.json_response({"ok": True})

    # --- мастер первой настройки ---------------------------------------------
    @routes.get("/api/wizard")
    async def wizard_state(request):
        from ..config import setup_needed
        from ..obs import websocket_settings
        ws = websocket_settings()
        return web.json_response({
            "needed": setup_needed(ctl.config_path),
            "obs": None if ws is None else {k: ws[k] for k in ("enabled", "port", "auth")}
                   | {"has_password": bool(ws["password"])},
        })

    @routes.post("/api/wizard/obs")
    async def wizard_obs(request):
        """Проверить подключение к OBS; save=true — сразу записать в настройки.
        use_detected: пароль берётся из настроек OBS на сервере, в браузер не уходит."""
        from ..obs import probe, websocket_settings
        d = await request.json()
        host = str(d.get("host") or "localhost")
        port = int(d.get("port") or 4455)
        password = str(d.get("password") or "")
        if d.get("use_detected"):
            ws = websocket_settings() or {}
            password = ws.get("password", "")
            port = int(d.get("port") or ws.get("port") or 4455)
        elif not password and not d.get("no_password"):
            password = ctl.cfg["obs"].get("password", "")
        try:
            info = await asyncio.to_thread(probe, host, port, password)
        except Exception as e:
            return web.json_response({"ok": False, "error": obs_error_text(e)}, status=400)
        if d.get("save"):
            ctl.save({"obs": {"host": host, "port": port, "password": password}})
        return web.json_response({"ok": True, **info})

    @routes.post("/api/wizard/dry")
    async def wizard_dry(request):
        """Режим проверки голоса: команды видны в панели, но не выполняются."""
        import time
        on = bool((await request.json()).get("on"))
        ctl.bus.dry_run_until = time.time() + 300 if on else 0.0
        return web.json_response({"ok": True})

    @routes.post("/api/wizard/done")
    async def wizard_done(request):
        ctl.bus.dry_run_until = 0.0
        ctl.save({"ui": {"setup_done": True}})
        return web.json_response({"ok": True})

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
