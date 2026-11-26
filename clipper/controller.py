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

    # --- управление из панели ----------------------------------------------
    def restart(self) -> None:
        self._restart.set()

    def save(self, changes: dict) -> None:
        save_config(self.config_path, changes)
        print("[ui] настройки сохранены, перезапускаю")
        self.restart()

    def twitch_login(self) -> bool:
        """Запускает вход в Twitch в фоне; код появится в панели."""
        if self._login_task and not self._login_task.done():
            return False
        self._login_task = asyncio.create_task(self._twitch_login())
        return True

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
        try:
            while True:
                await self._run_app_once()
        finally:
            if runner:
                await runner.cleanup()
            self.stopped.set()

    async def _run_app_once(self) -> None:
        self._restart.clear()
        try:
            self.cfg = load_config(self.config_path)
            self.app = App(self.cfg, bus=self.bus, interactive_twitch=False)
        except Exception as e:
            self._fail(e)
            await self._restart.wait()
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

    def _fail(self, exc: BaseException) -> None:
        print(f"[ошибка] программа остановилась: {exc}")
        traceback.print_exception(type(exc), exc, exc.__traceback__)
        self.bus.set_status("app", running=False, error=str(exc)[:300])
