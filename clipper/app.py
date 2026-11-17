"""Главный цикл: собирает сигналы (голос, чат, громкость) и выполняет действия."""
from __future__ import annotations

import asyncio
import csv
import time
from datetime import datetime
from pathlib import Path

from .audio import MicListener
from .chat import run_chat
from .detector import MomentDetector
from .events import ChatMessage, Trigger
from .obs import OBS, rename_replay
from .twitch import TwitchAPI, fmt_hms, uptime_seconds

CSV_FIELDS = ["time", "kind", "source", "reason", "stream_time",
              "obs_record_time", "replay_file", "twitch_clip"]


class App:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.obs = OBS(cfg["obs"]["host"], cfg["obs"]["port"], cfg["obs"]["password"])
        self.twitch: TwitchAPI | None = None
        self.detector = MomentDetector(cfg["auto"])
        self.queue: asyncio.Queue[Trigger] = asyncio.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.app_started = time.time()
        self.log_path = Path(cfg["output"]["log_file"])

    # --- приём событий из других потоков ---------------------------------
    def submit(self, trig: Trigger) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, trig)

    def _on_voice(self, kind: str, text: str) -> None:
        print(f"[voice] команда «{text}» -> {kind}")
        self.submit(Trigger(kind, "voice", text))

    def _on_loud(self) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self.detector.add_loud)

    def _on_chat(self, msg: ChatMessage) -> None:
        self.detector.add_chat(msg.text)
        cc = self.cfg["chat"]
        cmd = msg.text.strip().split(" ", 1)[0].lower()
        allowed = msg.is_mod or not cc["commands_mods_only"]
        if allowed and cmd in [c.lower() for c in cc["commands_clip"]]:
            self.queue.put_nowait(Trigger("clip", "chat", f"{msg.user}: {msg.text}"))
        elif allowed and cmd in [c.lower() for c in cc["commands_marker"]]:
            self.queue.put_nowait(Trigger("marker", "chat", f"{msg.user}: {msg.text}"))

    # --- задачи -----------------------------------------------------------
    async def _detector_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            trig = self.detector.check()
            if trig:
                await self.queue.put(trig)

    async def _trigger_loop(self) -> None:
        while True:
            trig = await self.queue.get()
            asyncio.create_task(self._handle(trig))

    async def _handle(self, trig: Trigger) -> None:
        label = "КЛИП" if trig.kind == "clip" else "МАРКЕР"
        print(f"\n>>> {label} [{trig.source}] {trig.reason}")
        row = {"time": datetime.fromtimestamp(trig.at).strftime("%Y-%m-%d %H:%M:%S"),
               "kind": trig.kind, "source": trig.source, "reason": trig.reason}

        stream_pos = None
        clip_task = None
        if self.twitch:
            if self.cfg["twitch"]["create_markers"]:
                stream_pos = await self.twitch.create_marker(f"[{trig.source}] {trig.reason}")
            if stream_pos is None:
                stream_pos = uptime_seconds(await self.twitch.stream_started_at())
            if trig.kind == "clip" and self.cfg["twitch"]["create_clips"]:
                clip_task = asyncio.create_task(self.twitch.create_clip())
        row["stream_time"] = fmt_hms(stream_pos)

        row["obs_record_time"] = await asyncio.to_thread(self.obs.record_timecode) or ""
        if self.cfg["obs"]["record_chapters"] and row["obs_record_time"]:
            await asyncio.to_thread(self.obs.add_chapter, f"{trig.source}: {trig.reason}"[:60])

        if trig.kind == "clip":
            await asyncio.sleep(self.cfg["obs"]["replay_seconds_after"])
            try:
                path = await asyncio.to_thread(self.obs.save_replay)
                if path and self.cfg["obs"]["rename_replays"]:
                    path = await asyncio.to_thread(rename_replay, path, trig.source)
                row["replay_file"] = path or ""
                print(f"    сохранено: {path}" if path else "    OBS не вернул файл повтора")
            except Exception as e:
                print(f"    OBS: не удалось сохранить повтор ({e})")
            if clip_task:
                row["twitch_clip"] = await clip_task or ""
                if row["twitch_clip"]:
                    print(f"    Twitch-клип: {row['twitch_clip']}")

        if row["stream_time"]:
            print(f"    время эфира: {row['stream_time']}")
        self._log(row)

    def _log(self, row: dict) -> None:
        new = not self.log_path.exists()
        with self.log_path.open("a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)

    # --- запуск -----------------------------------------------------------
    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        cfg = self.cfg

        try:
            print(f"[obs] {await asyncio.to_thread(self.obs.check)}")
            if cfg["obs"]["start_replay_buffer"] and await asyncio.to_thread(self.obs.ensure_replay_buffer):
                print("[obs] буфер повтора запущен")
        except Exception as e:
            print(f"[obs] не подключился ({e}). Проверь: Инструменты -> Настройки WebSocket-сервера")

        if cfg["twitch"]["client_id"]:
            self.twitch = TwitchAPI(cfg["twitch"]["client_id"], cfg["twitch"]["token_file"])
            try:
                await self.twitch.start()
            except Exception as e:
                print(f"[twitch] {e}. Маркеры и клипы Twitch отключены.")
                self.twitch = None
        else:
            print("[twitch] client_id не задан — маркеры Twitch отключены")

        tasks = [self._trigger_loop()]
        channel = cfg["twitch"]["channel"] or (self.twitch.login if self.twitch else "")
        if cfg["chat"]["enabled"] and channel:
            tasks.append(run_chat(channel, self._on_chat))
        if cfg["auto"]["enabled"]:
            tasks.append(self._detector_loop())

        mic = None
        if cfg["voice"]["enabled"] or cfg["auto"]["enabled"]:
            mic = MicListener(cfg["voice"], cfg["auto"], on_command=self._on_voice,
                              on_loud=self._on_loud if cfg["auto"]["enabled"] else None)
            mic.start()

        print("\nГотово. Говори «клип» / «маркер», или жди авто-клипов. Ctrl+C — выход.\n")
        try:
            await asyncio.gather(*tasks)
        finally:
            if mic:
                mic.stop()
            if self.twitch:
                await self.twitch.close()
