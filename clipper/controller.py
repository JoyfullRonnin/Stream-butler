"""Запуск с панелью управления: веб-сервер панели живёт всё время, а сама
программа (App) перезапускается после сохранения настроек."""
from __future__ import annotations

import asyncio
import traceback
from pathlib import Path

from .app import App
from .bus import Bus, install_tee
from .config import load_config, save_config


class Controller:
    def __init__(self, config_path: str = "config.toml"):
        self.config_path = Path(config_path)
        self.bus = Bus()
        self.app: App | None = None
        self.cfg: dict = load_config(self.config_path)
        self._restart = asyncio.Event()
        self._login_task: asyncio.Task | None = None
        self.stopped = asyncio.Event()
        self._move: tuple[str, asyncio.Future] | None = None
        self._http = None
        self.update: dict = {}
        self._model_task: asyncio.Task | None = None
        self._update_task: asyncio.Task | None = None
        # как закрыть программу целиком (окно или фоновый режим); задаёт __main__
        self.request_exit = None
        self.assistant = None  # ИИ-помощник панели, создаётся при первом обращении
        # озвучка сообщений: настройки голоса читаются из файла при каждом
        # сообщении, поэтому меняются из панели без перезапуска
        from .paths import data_home
        from .tts import Speaker, ViewerVoices
        self.tts = Speaker(lambda: load_config(self.config_path)["tts"],
                           publish=lambda **kw: self.bus.publish("tts", **kw),
                           emit=self.bus.publish,
                           choices=ViewerVoices(data_home() / "tts_voices.json"))
        # алерты зрителей: список читается из файла (с кэшем по времени
        # изменения), поэтому правки из панели действуют без перезапуска
        from .alerts import Alerts
        self._alerts_cache: tuple = (None, {"alerts": []})
        self.alerts = Alerts(self._alerts_list, emit=self.bus.publish, media_dir=data_home() / "alerts")

    def _alerts_list(self) -> list:
        from pathlib import Path
        try:
            mtime = Path(self.config_path).stat().st_mtime_ns
        except OSError:
            mtime = None
        if mtime is None or mtime != self._alerts_cache[0]:
            self._alerts_cache = (mtime, load_config(self.config_path))
        return self._alerts_cache[1]["alerts"]

    def live_cfg(self) -> dict:
        """Настройки из файла с кэшем по времени изменения (для алертов и бота)."""
        self._alerts_list()
        return self._alerts_cache[1]

    # --- управление из панели ----------------------------------------------
    def restart(self) -> None:
        self._restart.set()

    def save(self, changes: dict) -> None:
        save_config(self.config_path, changes)
        print("[ui] настройки сохранены, перезапускаю")
        self.restart()

    async def relocate(self, path: str) -> str:
        """Перенести папку данных: остановить программу, перенести файлы,
        запустить снова уже из новой папки."""
        if self._move:
            raise RuntimeError("перенос уже идёт")
        fut = asyncio.get_running_loop().create_future()
        self._move = (path, fut)
        self.restart()
        return await fut

    # --- сеть: обновления и модели речи -----------------------------------
    def http(self):
        if self._http is None:
            import httpx
            from . import __version__
            self._http = httpx.AsyncClient(headers={"User-Agent": f"StreamButler/{__version__}"})
        return self._http

    async def check_updates(self) -> dict:
        from .updates import check
        from .paths import is_frozen
        self.update = {**await check(self.http()), "frozen": is_frozen()}
        self.bus.set_status("update", **self.update)
        if self.update.get("newer"):
            print(f"[обновление] доступна версия {self.update['latest']}: {self.update['url']}")
        return self.update

    def install_update(self) -> bool:
        """Скачать установщик новой версии, проверить и запустить; программа
        закрывается, установщик ставит поверх и запускает её снова."""
        if self._update_task and not self._update_task.done():
            return False
        self._update_task = asyncio.create_task(self._install_update())
        return True

    async def _install_update(self) -> None:
        from .paths import data_home, is_frozen
        from .updater import download, latest_asset, launch_installer, is_newer
        pub = lambda **kw: self.bus.publish("update_dl", **kw)
        try:
            if not is_frozen():
                raise RuntimeError("обновление по кнопке работает в установленной версии; исходники обновляются через git pull")
            asset = await latest_asset(self.http())
            if not asset or not is_newer(asset["version"]):
                raise RuntimeError("новой версии нет")
            print(f"[обновление] скачиваю {asset['name']}")
            pub(progress=0.0, version=asset["version"])
            path = await download(self.http(), asset, data_home() / "updates",
                                  lambda p: pub(progress=p, version=asset["version"]))
        except Exception as e:
            print(f"[обновление] не удалось: {e}")
            pub(error=str(e)[:300])
            return
        print(f"[обновление] {path.name} проверен, запускаю установку")
        pub(done=True, version=asset["version"])
        await asyncio.sleep(0.8)          # панель успевает показать «устанавливаю»
        launch_installer(path)
        if self.request_exit:
            self.request_exit()

    def download_model(self, model: dict, use: bool) -> bool:
        """Скачать модель в фоне; прогресс идёт в панель событием model.
        use=True: после загрузки сразу переключить распознавание на неё."""
        if self._model_task and not self._model_task.done():
            return False
        self._model_task = asyncio.create_task(self._download_model(model, use))
        return True

    async def _download_model(self, model: dict, use: bool) -> None:
        from .models import download
        name = model["name"]
        pub = lambda **kw: self.bus.publish("model", name=name, **kw)
        pub(progress=0.0)
        print(f"[модели] скачиваю {name} (~{model.get('size_mb') or '?'} МБ)")
        try:
            await download(self.http(), model, lambda p: pub(progress=p))
        except Exception as e:
            print(f"[модели] не скачалась {name}: {e}")
            pub(error=str(e)[:300])
            return
        print(f"[модели] {name} установлена")
        pub(done=True)
        if use:
            self.use_model(name, model.get("lang", ""), preset=True)

    def use_model(self, name: str, lang: str, preset: bool) -> None:
        """Переключить распознавание на модель; preset — подставить слова
        команд по умолчанию для её языка (если они известны)."""
        from .models import MODELS_DIR, preset_for
        changes: dict = {"voice": {"model_path": (MODELS_DIR / name).as_posix(), "language": lang}}
        pr = preset_for(lang) if preset else None
        if pr:
            changes["voice"].update({k: pr[k] for k in ("wake_word", "clip_words", "marker_words", "grammar")})
            for sect in ("replay", "mute", "hide", "deaths"):
                changes[sect] = {"word": pr[sect]}
        self.save(changes)

    def twitch_login(self) -> bool:
        """Запускает вход в Twitch в фоне; код появится в панели."""
        if self._login_task and not self._login_task.done():
            return False
        self._login_task = asyncio.create_task(self._twitch_login())
        return True

    def bot_login(self) -> bool:
        """Вход бот-аккаунта в фоне; программа не перезапускается."""
        if self._login_task and not self._login_task.done():
            return False
        self._login_task = asyncio.create_task(self._bot_login())
        return True

    async def _bot_login(self) -> None:
        from .twitch import BOT_SCOPES, TwitchAPI, bot_token_file
        tc = load_config(self.config_path)["twitch"]
        if not tc["client_id"]:
            self.bus.publish("botauth", error="сначала впишите Client ID на вкладке Twitch")
            return
        api = TwitchAPI(tc["client_id"], bot_token_file(tc["token_file"]), scopes=BOT_SCOPES)
        try:
            await api.auth.device_login(api.http, scopes=BOT_SCOPES, open_browser=False,
                                        on_code=lambda uri, code: self.bus.publish("botauth", uri=uri, code=code))
            info = await api.auth.validate(api.http)
            if self.app:
                await self.app.bot.bot_account(force=True)
            self.bus.publish("botauth", done=True, login=(info or {}).get("login", ""))
            print(f"[бот] бот-аккаунт подключён: {(info or {}).get('login', '?')}")
        except Exception as e:
            self.bus.publish("botauth", error=str(e))
            print(f"[бот] вход бот-аккаунта не удался: {e}")
        finally:
            await api.close()

    async def bot_logout(self) -> None:
        from .twitch import bot_token_file
        tc = load_config(self.config_path)["twitch"]
        if self.app:
            await self.app.bot.drop_bot_account()
        Path(bot_token_file(tc["token_file"])).unlink(missing_ok=True)

    async def _twitch_login(self) -> None:
        from .twitch import TwitchAPI
        tc = load_config(self.config_path)["twitch"]
        if not tc["client_id"]:
            print("[twitch] сначала впиши Client ID на вкладке Twitch и сохрани")
            return
        api = TwitchAPI(tc["client_id"], tc["token_file"])
        try:
            await api.auth.device_login(
                api.http, on_code=lambda uri, code: self.bus.publish("auth", uri=uri, code=code))
            self.bus.publish("auth", done=True)
            print("[twitch] вход выполнен, перезапускаю")
            self.restart()
        except Exception as e:
            self.bus.publish("auth", error=str(e))
            print(f"[twitch] вход не удался: {e}")
        finally:
            await api.close()

    # --- основной цикл -------------------------------------------------------
    async def run(self, serve_ui: bool = True) -> None:
        loop = asyncio.get_running_loop()

        def quiet(loop_, context):
            # на Windows закрытие вкладки панели даёт безвредный ConnectionResetError
            if isinstance(context.get("exception"), (ConnectionResetError, ConnectionAbortedError)):
                return
            loop_.default_exception_handler(context)
        loop.set_exception_handler(quiet)
        self.bus.attach(loop)
        install_tee(self.bus)
        runner = None
        if serve_ui:
            from .ui.server import start_server
            runner = await start_server(self, self.cfg["ui"]["host"], self.cfg["ui"]["port"])
            self.bus.overlay_port = self.cfg["ui"]["port"]
        # установщик прошлого обновления больше не нужен
        from .paths import data_home
        import shutil
        shutil.rmtree(data_home() / "updates", ignore_errors=True)
        if self.cfg["ui"].get("check_updates"):
            asyncio.create_task(self.check_updates())
        try:
            while True:
                await self._run_app_once()
        finally:
            if runner:
                await runner.cleanup()
            if self._http is not None:
                await self._http.aclose()
            self.stopped.set()

    async def _run_app_once(self) -> None:
        self._restart.clear()
        try:
            self.cfg = load_config(self.config_path)
            self.app = App(self.cfg, bus=self.bus, interactive_twitch=False, tts=self.tts,
                           alerts=self.alerts, live_cfg=self.live_cfg)
        except Exception as e:
            self._fail(e)
            await self._restart.wait()
            await self._do_move()
            return
        self.bus.set_status("app", running=True, error="")
        task = asyncio.create_task(self.app.run())
        wait_restart = asyncio.create_task(self._restart.wait())
        try:
            done, _ = await asyncio.wait({task, wait_restart},
                                         return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            wait_restart.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        if task in done:  # программа упала: показать ошибку и ждать исправления настроек
            exc = task.exception()
            if exc:
                self._fail(exc)
            await wait_restart
        else:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        wait_restart.cancel()
        self.bus.set_status("app", running=False)
        await asyncio.sleep(0.3)  # дать микрофону и сокетам закрыться
        await self._do_move()

    async def _do_move(self) -> None:
        if not self._move:
            return
        path, fut = self._move
        self._move = None
        from .paths import relocate
        try:
            new = await asyncio.to_thread(relocate, path)
            print(f"[данные] папка данных теперь {new}")
            fut.set_result(str(new))
        except Exception as e:
            print(f"[данные] перенести не удалось: {e}")
            fut.set_exception(e)

    def _fail(self, exc: BaseException) -> None:
        print(f"[ошибка] программа остановилась: {exc}")
        traceback.print_exception(type(exc), exc, exc.__traceback__)
        self.bus.set_status("app", running=False, error=str(exc)[:300])
