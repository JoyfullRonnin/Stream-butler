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
from .feedback import play_sound
from .obs import OBS, rename_replay
from .twitch import TwitchAPI, fmt_hms, uptime_seconds

CSV_FIELDS = ["time", "kind", "source", "reason", "stream_time",
              "obs_record_time", "replay_file", "twitch_clip"]


class TriggerMerger:
    """Склеивает почти одновременные триггеры, чтобы не было дубликатов.

    Клип, пришедший в пределах merge_seconds после другого клипа, пропускается.
    Маркер пропускается, если недавно уже был клип или маркер (клип и так
    ставит маркер).
    """

    def __init__(self, merge_seconds: float):
        self.merge = merge_seconds
        self._last = {"clip": -1e9, "marker": -1e9}

    def accept(self, trig: Trigger) -> bool:
        recent = [self._last["clip"]]
        if trig.kind == "marker":
            recent.append(self._last["marker"])
        if any(trig.at - t < self.merge for t in recent):
            return False
        self._last[trig.kind] = trig.at
        return True


class CsvLog:
    """markers.csv. Если файл занят (открыт в Excel), строки копятся в памяти
    и дописываются при следующей удачной попытке или при выходе."""

    def __init__(self, path: Path):
        self.path = path
        self.pending: list[dict] = []

    def _write(self, rows: list[dict], path: Path) -> None:
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if new:
                w.writeheader()
            w.writerows(rows)

    def add(self, row: dict) -> None:
        self.pending.append(row)
        try:
            self._write(self.pending, self.path)
            self.pending.clear()
        except PermissionError:
            print(f"    {self.path} занят (открыт в Excel?). Запись отложена, "
                  f"в очереди: {len(self.pending)}")

    def close(self) -> None:
        if not self.pending:
            return
        try:
            self._write(self.pending, self.path)
        except PermissionError:
            alt = self.path.with_name(
                f"{self.path.stem}-{datetime.now():%Y%m%d-%H%M%S}{self.path.suffix}")
            self._write(self.pending, alt)
            print(f"{self.path} занят, несохранённые строки записаны в {alt}")
        self.pending.clear()


class App:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.obs = OBS(cfg["obs"]["host"], cfg["obs"]["port"], cfg["obs"]["password"])
        self.twitch: TwitchAPI | None = None
        self.detector = MomentDetector(cfg["auto"])
        self.merger = TriggerMerger(cfg["triggers"]["merge_seconds"])
        self.queue: asyncio.Queue[Trigger] = asyncio.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.app_started = time.time()
        self.log = CsvLog(Path(cfg["output"]["log_file"]))
        self._tasks: set[asyncio.Task] = set()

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
            if not self.merger.accept(trig):
                print(f"[{trig.source}] {trig.kind} пропущен: только что уже сохраняли")
                continue
            if trig.kind == "clip":
                # ручной клип сбрасывает кулдаун авто-клипов, чтобы не было дубля
                self.detector.note_trigger(trig.at)
            play_sound(self.cfg["feedback"])
            task = asyncio.create_task(self._handle(trig))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _handle(self, trig: Trigger) -> None:
        try:
            await self._handle_inner(trig)
        except Exception as e:  # одна ошибка не должна ронять остальные
            print(f"    ошибка при обработке {trig.kind} [{trig.source}]: {e!r}")

    async def _twitch_part(self, trig: Trigger, row: dict) -> asyncio.Task | None:
        """Маркер и (по желанию) клип на Twitch. Ошибки сети не мешают OBS."""
        if not self.twitch:
            return None
        stream_pos = None
        clip_task = None
        try:
            if self.cfg["twitch"]["create_markers"]:
                stream_pos = await self.twitch.create_marker(f"[{trig.source}] {trig.reason}")
            if stream_pos is None:
                stream_pos = uptime_seconds(await self.twitch.stream_started_at())
            if trig.kind == "clip" and self.cfg["twitch"]["create_clips"]:
                clip_task = asyncio.create_task(self.twitch.create_clip())
        except Exception as e:
            print(f"    Twitch недоступен ({e!r}), маркер не поставлен")
        row["stream_time"] = fmt_hms(stream_pos)
        return clip_task

    async def _handle_inner(self, trig: Trigger) -> None:
        label = "КЛИП" if trig.kind == "clip" else "МАРКЕР"
        print(f"\n>>> {label} [{trig.source}] {trig.reason}")
        row = {"time": datetime.fromtimestamp(trig.at).strftime("%Y-%m-%d %H:%M:%S"),
               "kind": trig.kind, "source": trig.source, "reason": trig.reason}

        clip_task = await self._twitch_part(trig, row)

        row["obs_record_time"] = await asyncio.to_thread(self.obs.record_timecode) or ""
        if self.cfg["obs"]["record_chapters"] and row["obs_record_time"]:
            await asyncio.to_thread(self.obs.add_chapter, f"{trig.source}: {trig.reason}"[:60])

        if trig.kind == "clip":
            await self._save_replay(trig, row)
            if clip_task:
                try:
                    row["twitch_clip"] = await clip_task or ""
                except Exception as e:
                    print(f"    Twitch-клип не создан ({e!r})")
                if row.get("twitch_clip"):
                    print(f"    Twitch-клип: {row['twitch_clip']}")
        else:
            await self._flash()

        if row.get("stream_time"):
            print(f"    время эфира: {row['stream_time']}")
        self.log.add(row)

    async def _save_replay(self, trig: Trigger, row: dict) -> None:
        if self.cfg["obs"]["start_replay_buffer"]:
            # OBS могли запустить позже программы: буфер тогда выключен
            try:
                if await asyncio.to_thread(self.obs.ensure_replay_buffer):
                    print("    буфер повтора был выключен, включил. Этот клип будет коротким")
            except Exception:
                pass  # сообщение об ошибке будет ниже, при сохранении
        await asyncio.sleep(self.cfg["obs"]["replay_seconds_after"])
        try:
            path = await asyncio.to_thread(self.obs.save_replay)
            if path and self.cfg["obs"]["rename_replays"]:
                path = await asyncio.to_thread(rename_replay, path, trig.source)
            row["replay_file"] = path or ""
            print(f"    сохранено: {path}" if path else "    OBS не вернул файл повтора")
            if path:
                await self._flash()
        except Exception as e:
            print(f"    OBS: не удалось сохранить повтор ({e})")

    async def _flash(self) -> None:
        fb = self.cfg["feedback"]
        if fb["obs_source"]:
            await asyncio.to_thread(self.obs.flash_source, fb["obs_source"],
                                    fb["obs_source_seconds"])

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
            self.log.close()
            if self.twitch:
                await self.twitch.close()
