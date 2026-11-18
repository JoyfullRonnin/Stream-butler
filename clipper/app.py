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


CLIP_TARGETS = {"twitch": {"twitch"}, "obs": {"obs"}, "both": {"twitch", "obs"}}


def clip_targets(twitch_cfg: dict, source: str) -> set[str]:
    """Куда сохранять клип: команды (голос, чат) идут в clip_target,
    авто-клипы в auto_clip_target. Значения: twitch / obs / both."""
    key = "auto_clip_target" if source == "auto" else "clip_target"
    value = str(twitch_cfg.get(key, "obs")).lower()
    if value not in CLIP_TARGETS:
        print(f"[config] {key} = «{value}» не понят, использую obs")
        value = "obs"
    return set(CLIP_TARGETS[value])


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
        if kind.startswith("scene:"):
            if self.loop:
                asyncio.run_coroutine_threadsafe(self._switch_scene(kind[6:]), self.loop)
            return
        self.submit(Trigger(kind, "voice", text))

    async def _switch_scene(self, name: str) -> None:
        play_sound(self.cfg["feedback"])
        try:
            scene = await asyncio.to_thread(self.obs.set_scene, name)
            print(f">>> СЦЕНА: {scene}")
        except Exception as e:
            print(f">>> сцена не переключена: {e}")

    async def _check_scenes(self) -> None:
        """При запуске: все ли сцены из [scenes] есть в OBS."""
        wanted = self.cfg["scenes"]
        if not wanted:
            return
        try:
            have = {s.lower() for s in await asyncio.to_thread(self.obs.scene_names)}
        except Exception:
            return  # OBS не подключён, об этом уже сказано выше
        missing = [f"«{w}» -> «{s}»" for w, s in wanted.items() if s.lower() not in have]
        if missing:
            print(f"[obs] ВНИМАНИЕ: в OBS нет сцен для команд: {', '.join(missing)}. "
                  f"Поправь [scenes] в config.toml")
        else:
            print(f"[obs] голосовые сцены: {', '.join(wanted)}")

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

    async def _twitch_clip_create(self, trig: Trigger, row: dict) -> dict | None:
        """Запрос клипа на Twitch. Возвращает {"id", "edit_url"} или None."""
        tc = self.cfg["twitch"]
        try:
            title = tc["clip_title"].format(source=trig.source, reason=trig.reason) \
                if tc["clip_title"] else ""
        except (KeyError, IndexError, ValueError):
            title = tc["clip_title"]
        try:
            clip = await self.twitch.create_clip(tc["clip_duration"], title)
        except Exception as e:
            print(f"    Twitch недоступен ({e!r}), клип не создан")
            return None
        if clip:
            row["twitch_clip"] = clip.get("edit_url", "")
            print(f"    Twitch-клип создаётся: {row['twitch_clip']}")
        return clip

    async def _twitch_clip_confirm(self, clip: dict, row: dict, trig: Trigger) -> None:
        try:
            url = await self.twitch.wait_clip(clip["id"])
        except Exception as e:
            url = None
            print(f"    не удалось проверить клип ({e!r})")
        if url:
            row["twitch_clip"] = url
            print(f"    Twitch-клип готов: {url}")
            await self._post_clip_to_chat(url, trig)
        else:
            print("    Twitch не подтвердил клип за 60 с, проверь ссылку выше вручную")

    async def _post_clip_to_chat(self, url: str, trig: Trigger) -> None:
        tc = self.cfg["twitch"]
        if not tc["post_clip_to_chat"]:
            return
        try:
            msg = tc["chat_message"].format(url=url, source=trig.source, reason=trig.reason)
        except (KeyError, IndexError, ValueError):
            msg = f"{tc['chat_message']} {url}"
        if url not in msg:  # в шаблоне забыли {url}
            msg = f"{msg} {url}"
        try:
            if await self.twitch.send_chat(msg):
                print("    ссылка отправлена в чат")
        except Exception as e:
            print(f"    сообщение в чат не отправлено ({e!r})")

    async def _twitch_marker(self, trig: Trigger, row: dict) -> None:
        """Маркер на VOD и время эфира. Ошибки сети не мешают OBS."""
        if not self.twitch:
            return
        stream_pos = None
        try:
            if self.cfg["twitch"]["create_markers"]:
                stream_pos = await self.twitch.create_marker(f"[{trig.source}] {trig.reason}")
            if stream_pos is None:
                stream_pos = uptime_seconds(await self.twitch.stream_started_at())
        except Exception as e:
            print(f"    Twitch недоступен ({e!r}), маркер не поставлен")
        row["stream_time"] = fmt_hms(stream_pos)

    async def _handle_inner(self, trig: Trigger) -> None:
        label = "КЛИП" if trig.kind == "clip" else "МАРКЕР"
        print(f"\n>>> {label} [{trig.source}] {trig.reason}")
        row = {"time": datetime.fromtimestamp(trig.at).strftime("%Y-%m-%d %H:%M:%S"),
               "kind": trig.kind, "source": trig.source, "reason": trig.reason}

        targets = clip_targets(self.cfg["twitch"], trig.source) if trig.kind == "clip" else set()
        # клип на Twitch просим сразу: его окно и так заканчивается ~5 с после вызова
        clip_req = None
        if "twitch" in targets:
            if self.twitch:
                clip_req = asyncio.create_task(self._twitch_clip_create(trig, row))
            else:
                print("    вход в Twitch не выполнен (run.bat --auth), клип на Twitch невозможен")

        await self._twitch_marker(trig, row)

        row["obs_record_time"] = await asyncio.to_thread(self.obs.record_timecode) or ""
        if self.cfg["obs"]["record_chapters"] and row["obs_record_time"]:
            await asyncio.to_thread(self.obs.add_chapter, f"{trig.source}: {trig.reason}"[:60])

        if trig.kind == "clip":
            clip = await clip_req if clip_req else None
            confirm = None
            if clip:
                await self._flash()
                confirm = asyncio.create_task(self._twitch_clip_confirm(clip, row, trig))
            fallback = ("twitch" in targets and not clip
                        and self.cfg["twitch"]["clip_fallback_to_obs"])
            if fallback:
                print("    сохраняю клип локально через OBS вместо Twitch")
            if "obs" in targets or fallback:
                await self._save_replay(trig, row, flash=not clip)
            if confirm:
                await confirm  # в CSV попадёт готовая ссылка на клип
        else:
            await self._flash()

        if row.get("stream_time"):
            print(f"    время эфира: {row['stream_time']}")
        self.log.add(row)

    async def _save_replay(self, trig: Trigger, row: dict, flash: bool = True) -> None:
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
            if path and flash:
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
        await self._check_scenes()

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
                              on_loud=self._on_loud if cfg["auto"]["enabled"] else None,
                              scenes=cfg["scenes"])
            mic.start()

        ww = cfg["voice"]["wake_word"]
        say = (lambda w: f"«{ww} {w}»") if ww else (lambda w: f"«{w}»")
        hints = [say(cfg["voice"]["clip_words"][0]), say(cfg["voice"]["marker_words"][0])]
        if cfg["scenes"]:
            hints.append(say(next(iter(cfg["scenes"]))) + " (сцена)")
        print(f"\nГотово. Говори {', '.join(hints)}. Ctrl+C — выход.\n")
        try:
            await asyncio.gather(*tasks)
        finally:
            if mic:
                mic.stop()
            self.log.close()
            if self.twitch:
                await self.twitch.close()
