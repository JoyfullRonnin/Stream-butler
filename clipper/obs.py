"""Управление OBS через встроенный obs-websocket (OBS 28+)."""
from __future__ import annotations

import threading
import time
from pathlib import Path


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
