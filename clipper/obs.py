"""Управление OBS через встроенный obs-websocket (OBS 28+)."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

# obsws-python печатает полный traceback на каждую неудачную попытку
# подключения; статус OBS мы показываем сами, поэтому глушим его лог
logging.getLogger("obsws_python").setLevel(logging.CRITICAL)


class OBS:
    def __init__(self, host: str, port: int, password: str):
        self.host, self.port, self.password = host, port, password
        self._cl = None
        self._lock = threading.Lock()

    def _client(self):
        if self._cl is None:
            import obsws_python as obsws
            self._cl = obsws.ReqClient(host=self.host, port=self.port,
                                       password=self.password, timeout=5)
        return self._cl

    def _call(self, fn):
        with self._lock:
            try:
                return fn(self._client())
            except Exception:
                self._cl = None  # переподключимся при следующем вызове
                raise

    def check(self) -> str:
        v = self._call(lambda c: c.get_version())
        return f"OBS {v.obs_version}, websocket {v.obs_web_socket_version}"

    def ensure_replay_buffer(self) -> bool:
        def f(c):
            if not c.get_replay_buffer_status().output_active:
                c.start_replay_buffer()
                return True
            return False
        return self._call(f)

    def _last_replay(self, c) -> str | None:
        try:
            return c.get_last_replay_buffer_replay().saved_replay_path
        except Exception:
            return None

    def save_replay(self, wait: float = 10.0) -> str | None:
        """Сохраняет буфер повтора и возвращает путь к файлу."""
        def f(c):
            before = self._last_replay(c)
            c.save_replay_buffer()
            deadline = time.time() + wait
            while time.time() < deadline:
                time.sleep(0.5)
                path = self._last_replay(c)
                if path and path != before:
                    return path
            return None
        return self._call(f)

    def record_timecode(self) -> str | None:
        """Таймкод локальной записи OBS, если она идёт (для поиска в CapCut)."""
        def f(c):
            s = c.get_record_status()
            return s.output_timecode.split(".")[0] if s.output_active else None
        try:
            return self._call(f)
        except Exception:
            return None

    # --- для панели и новых команд ---------------------------------------
    def _raw(self, req: str, data: dict | None = None) -> dict:
        return self._call(lambda c: c.send(req, data, raw=True)) or {}

    def status(self) -> dict:
        """Сцена, эфир, запись, буфер повтора — для статуса в панели."""
        scene = self._raw("GetCurrentProgramScene")["currentProgramSceneName"]
        stream = self._raw("GetStreamStatus").get("outputActive", False)
        rec = self._raw("GetRecordStatus").get("outputActive", False)
        try:
            replay = self._raw("GetReplayBufferStatus").get("outputActive", False)
        except Exception:
            replay = False  # буфер повтора выключен в настройках OBS
        return {"scene": scene, "streaming": stream, "recording": rec, "replay": replay}

    def input_names(self) -> list[str]:
        return [i["inputName"] for i in self._raw("GetInputList").get("inputs", [])]

    def toggle_mute(self, name: str) -> bool:
        """Переключает «без звука» у источника. Возвращает True, если теперь выключен."""
        return self._raw("ToggleInputMute", {"inputName": name})["inputMuted"]

    def set_text(self, name: str, text: str) -> None:
        """Текст в источнике «Текст (GDI+)» / FreeType."""
        self._raw("SetInputSettings", {"inputName": name, "inputSettings": {"text": text}})

    def _item_in_current(self, name: str) -> tuple[str, int]:
        scene = self._raw("GetCurrentProgramScene")["currentProgramSceneName"]
        item = self._raw("GetSceneItemId", {"sceneName": scene, "sourceName": name})["sceneItemId"]
        return scene, item

    def toggle_source(self, name: str) -> bool:
        """Показать/спрятать источник в текущей сцене. True = теперь виден."""
        scene, item = self._item_in_current(name)
        on = not self._raw("GetSceneItemEnabled", {
            "sceneName": scene, "sceneItemId": item})["sceneItemEnabled"]
        self._raw("SetSceneItemEnabled", {"sceneName": scene, "sceneItemId": item,
                                          "sceneItemEnabled": on})
        return on

    def set_source_visible(self, name: str, on: bool) -> None:
        scene, item = self._item_in_current(name)
        self._raw("SetSceneItemEnabled", {"sceneName": scene, "sceneItemId": item,
                                          "sceneItemEnabled": on})

    def set_filter(self, source: str, filt: str, on: bool) -> None:
        self._raw("SetSourceFilterEnabled", {"sourceName": source, "filterName": filt,
                                             "filterEnabled": on})

    def play_media(self, name: str, path: str, last_seconds: float) -> float:
        """Загружает файл в медиа-источник и включает последние last_seconds.
        Возвращает, сколько секунд будет играть."""
        self._raw("SetInputSettings", {"inputName": name, "inputSettings": {
            "local_file": path.replace("\\", "/"), "is_local_file": True,
            "close_when_inactive": False, "restart_on_activate": False}})
        self._raw("TriggerMediaInputAction", {
            "inputName": name, "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"})
        duration = 0.0
        for _ in range(20):  # длительность известна не сразу после загрузки
            time.sleep(0.1)
            st = self._raw("GetMediaInputStatus", {"inputName": name})
            if st.get("mediaDuration"):
                duration = st["mediaDuration"] / 1000
                break
        if duration > last_seconds:
            self._raw("SetMediaInputCursor", {
                "inputName": name, "mediaCursor": int((duration - last_seconds) * 1000)})
            return last_seconds
        return duration or last_seconds

    def set_browser_url(self, name: str, url: str) -> None:
        """Новый адрес браузерного источника (страница перезагрузится)."""
        self._raw("SetInputSettings", {"inputName": name, "inputSettings": {
            "is_local_file": False, "url": url}})

    def ensure_audio_source(self, name: str, url: str) -> dict:
        """Невидимый браузерный источник со звуком через микшер OBS («Управлять
        звуком через OBS»), добавленный во все сцены: звук источника слышен
        только из активной сцены. Повторный вызов чинит настройки и добавляет
        источник в новые сцены. Возвращает {"created", "scenes"}."""
        settings = {"url": url, "is_local_file": False, "width": 64, "height": 64,
                    "reroute_audio": True, "shutdown": False, "restart_when_active": False}

        def f(c):
            send = lambda req, data=None: c.send(req, data, raw=True) or {}
            scenes = [s["sceneName"] for s in reversed(send("GetSceneList")["scenes"])]
            if not scenes:
                raise ValueError("в OBS нет ни одной сцены")
            kinds = {i["inputName"]: i.get("unversionedInputKind") or i.get("inputKind")
                     for i in send("GetInputList")["inputs"]}
            created, added = name not in kinds, []
            if not created and kinds[name] != "browser_source":
                raise ValueError(f"в OBS уже есть источник «{name}», и он не «Браузер»")
            if created:
                item = send("CreateInput", {"sceneName": scenes[0], "inputName": name,
                                            "inputKind": "browser_source", "inputSettings": settings,
                                            "sceneItemEnabled": True})["sceneItemId"]
                send("SetSceneItemLocked", {"sceneName": scenes[0], "sceneItemId": item,
                                            "sceneItemLocked": True})
                added.append(scenes[0])
            else:
                send("SetInputSettings", {"inputName": name, "inputSettings": settings})
            for scene in scenes:
                try:
                    send("GetSceneItemId", {"sceneName": scene, "sourceName": name})
                    continue  # уже есть
                except Exception:
                    pass
                item = send("CreateSceneItem", {"sceneName": scene, "sourceName": name,
                                                "sceneItemEnabled": True})["sceneItemId"]
                send("SetSceneItemLocked", {"sceneName": scene, "sceneItemId": item,
                                            "sceneItemLocked": True})
                added.append(scene)
            try:  # стример тоже слышит озвучку (в устройство мониторинга OBS)
                send("SetInputAudioMonitorType", {"inputName": name,
                                                  "monitorType": "OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT"})
            except Exception:
                pass
            return {"created": created, "scenes": [s for s in scenes if s in added]}
        return self._call(f)

    def refresh_overlays(self, port: int) -> list[str]:
        """Перезагрузить браузерные источники с оверлеями программы. Если OBS
        открыл их, пока программа была закрыта или перезапускалась, они так и
        остаются пустыми: сам OBS такие страницы заново не грузит."""
        def f(c):
            done = []
            for i in c.get_input_list("browser_source").inputs:
                name = i["inputName"]
                if is_own_overlay(c.get_input_settings(name).input_settings.get("url", ""), port):
                    c.press_input_properties_button(name, "refreshnocache")
                    done.append(name)
            return done
        return self._call(f)

    def shake(self, name: str, seconds: float = 1.0, strength: float = 25) -> None:
        """Трясёт источник в текущей сцене и возвращает его на место."""
        import random
        scene, item = self._item_in_current(name)
        tr = self._raw("GetSceneItemTransform", {
            "sceneName": scene, "sceneItemId": item})["sceneItemTransform"]
        x, y = tr["positionX"], tr["positionY"]
        try:
            end = time.time() + seconds
            while time.time() < end:
                self._raw("SetSceneItemTransform", {
                    "sceneName": scene, "sceneItemId": item, "sceneItemTransform": {
                        "positionX": x + random.uniform(-strength, strength),
                        "positionY": y + random.uniform(-strength, strength)}})
                time.sleep(0.04)
        finally:
            self._raw("SetSceneItemTransform", {
                "sceneName": scene, "sceneItemId": item,
                "sceneItemTransform": {"positionX": x, "positionY": y}})

    def scene_names(self) -> list[str]:
        return [s["sceneName"] for s in
                self._call(lambda c: c.send("GetSceneList", raw=True))["scenes"]]

    def set_scene(self, name: str) -> str:
        """Переключает программную сцену. Имя сравнивается без учёта регистра.
        Возвращает точное имя сцены; если такой нет, ValueError со списком."""
        scenes = self.scene_names()
        exact = next((s for s in scenes if s.lower() == name.lower()), None)
        if exact is None:
            raise ValueError(f"сцены «{name}» нет в OBS. Есть: {', '.join(scenes)}")
        self._call(lambda c: c.send("SetCurrentProgramScene", {"sceneName": exact}))
        return exact

    def flash_source(self, name: str, seconds: float) -> bool:
        """Показать источник (например, текст «Клип сохранён») в текущей сцене
        на несколько секунд. Источник должен быть добавлен в эту сцену и скрыт."""
        def find(c):
            scene = c.send("GetCurrentProgramScene", raw=True)["currentProgramSceneName"]
            item = c.send("GetSceneItemId", {"sceneName": scene, "sourceName": name},
                          raw=True)["sceneItemId"]
            return scene, item

        def set_enabled(scene, item, on):
            self._call(lambda c: c.send("SetSceneItemEnabled", {
                "sceneName": scene, "sceneItemId": item, "sceneItemEnabled": on}))

        try:
            scene, item = self._call(find)
            set_enabled(scene, item, True)
            time.sleep(seconds)
            set_enabled(scene, item, False)
            return True
        except Exception as e:
            print(f"    OBS: источник «{name}» не найден в текущей сцене ({e})")
            return False

    def add_chapter(self, name: str) -> bool:
        """Глава в записи (OBS 30.2+, только формат Hybrid MP4)."""
        try:
            self._call(lambda c: c.send("CreateRecordChapter", {"chapterName": name}))
            return True
        except Exception:
            return False


def is_own_overlay(url: str, port: int) -> bool:
    """Адрес оверлея этой программы: http://127.0.0.1:<порт>/overlay/..."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url or "")
        return (u.scheme in ("http", "https") and u.hostname in ("127.0.0.1", "localhost")
                and u.port == port and u.path.startswith("/overlay/"))
    except ValueError:
        return False


def rename_replay(path: str, tag: str) -> str:
    """Replay 2026-11-17 21-03-11.mkv -> Replay 2026-11-17 21-03-11 [voice].mkv"""
    p = Path(path)
    for _ in range(10):  # OBS может ещё держать файл
        try:
            new = p.with_name(f"{p.stem} [{tag}]{p.suffix}")
            p.rename(new)
            return str(new)
        except PermissionError:
            time.sleep(0.5)
        except OSError:
            break
    return path


def websocket_settings() -> dict | None:
    """Настройки obs-websocket из профиля OBS (Windows): включён ли сервер,
    порт и пароль. None — OBS не установлен или ещё ни разу не запускался."""
    import json
    import os
    base = os.environ.get("APPDATA")
    if not base:
        return None
    p = Path(base) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"
    try:
        d = json.loads(p.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return {"enabled": bool(d.get("server_enabled")), "port": int(d.get("server_port") or 4455),
            "auth": bool(d.get("auth_required")), "password": str(d.get("server_password") or "")}


def probe(host: str, port: int, password: str) -> dict:
    """Пробное подключение: версия OBS, сцены и источники."""
    import obsws_python as obsws
    cl = obsws.ReqClient(host=host, port=port, password=password, timeout=3)
    try:
        v = cl.get_version()
        scenes = [s["sceneName"] for s in reversed(cl.get_scene_list().scenes)]
        inputs = [i["inputName"] for i in cl.get_input_list().inputs]
        return {"version": f"OBS {v.obs_version}", "scenes": scenes, "inputs": inputs}
    finally:
        try:
            cl.disconnect()
        except Exception:
            pass


def error_text(e: Exception) -> str:
    """Понятная причина, почему не удалось подключиться к OBS."""
    msg = str(e)
    if isinstance(e, ConnectionRefusedError) or "10061" in msg or "refused" in msg.lower():
        return "OBS не запущен или в нём выключен WebSocket-сервер (Инструменты → Настройки WebSocket-сервера)."
    if "auth" in msg.lower() or "4009" in msg or "password" in msg.lower():
        return "OBS отказал: неверный пароль WebSocket."
    if isinstance(e, TimeoutError) or "timed out" in msg.lower():
        return "OBS не ответил вовремя: проверьте адрес и порт."
    return msg[:300] or type(e).__name__
