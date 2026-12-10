"""Главный цикл: собирает сигналы (голос, чат, громкость) и выполняет действия."""
from __future__ import annotations

import asyncio
import csv
import time
from datetime import datetime
from pathlib import Path

from .audio import MicListener
from .bus import Bus
from .obs import error_text as obs_error_text
from .chat import run_chat
from .chatfeed import to_feed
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
    def __init__(self, cfg: dict, bus: Bus | None = None, interactive_twitch: bool = True, tts=None,
                 alerts=None, live_cfg=None):
        self.cfg = cfg
        # без панели шина просто никуда не шлёт (нет цикла)
        self.bus = bus or Bus()
        # озвучка живёт у контроллера (её очередь переживает перезапуск после
        # сохранения настроек); без контроллера — своя
        if tts is None:
            from .tts import Speaker
            tts = Speaker(lambda: self.cfg["tts"])
        self.tts = tts
        if alerts is None:
            from .alerts import Alerts
            from .paths import data_home
            alerts = Alerts(lambda: self.cfg.get("alerts", []), emit=self.bus.publish,
                            media_dir=data_home() / "alerts")
        self.alerts = alerts
        # в консольном режиме вход в Twitch спрашивается прямо при запуске,
        # с панелью он запускается кнопкой и не блокирует старт
        self.interactive_twitch = interactive_twitch
        self.mic: MicListener | None = None
        self._last_level = 0.0
        self.obs = OBS(cfg["obs"]["host"], cfg["obs"]["port"], cfg["obs"]["password"])
        self.twitch: TwitchAPI | None = None
        self.detector = MomentDetector(cfg["auto"])
        self.merger = TriggerMerger(cfg["triggers"]["merge_seconds"])
        self.queue: asyncio.Queue[Trigger] = asyncio.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.app_started = time.time()
        self.log = CsvLog(Path(cfg["output"]["log_file"]))
        self._tasks: set[asyncio.Task] = set()
        # последним: дополнительным функциям нужны obs, очередь и т.д.
        from .features import Features
        self.features = Features(self)
        # чат-бот читает свой раздел настроек «вживую»: правки из панели без перезапуска
        from .bot import Bot
        from .paths import data_home
        live = live_cfg or (lambda: self.cfg)
        self.bot = Bot(self, lambda: live().get("bot", {}),
                       counters_file=data_home() / "bot_counters.json" if live_cfg else None)

    # --- приём событий из других потоков ---------------------------------
    def submit(self, trig: Trigger) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, trig)

    def _on_voice(self, kind: str, text: str) -> None:
        self.bus.publish("voice", kind=kind, text=text)
        if getattr(self.bus, "dry_run_until", 0) > time.time():  # мастер: только показать
            print(f"[мастер] услышал команду «{text}» -> {kind}")
            return
        print(f"[voice] команда «{text}» -> {kind}")
        if kind.startswith("scene:"):
            if self.loop:
                asyncio.run_coroutine_threadsafe(self._switch_scene(kind[6:]), self.loop)
            return
        if kind.startswith("do:"):  # повтор, тишина, скрыть, смерть
            if self.loop:
                asyncio.run_coroutine_threadsafe(self.features.run(kind[3:]), self.loop)
            return
        self.submit(Trigger(kind, "voice", text))

    async def _switch_scene(self, name: str) -> None:
        play_sound(self.cfg["feedback"])
        try:
            scene = await asyncio.to_thread(self.obs.set_scene, name)
            print(f">>> СЦЕНА: {scene}")
            self.bus.set_status("obs", scene=scene)
        except Exception as e:
            print(f">>> сцена не переключена: {e}")
            return
        await self.features.on_scene(scene)

    # --- действия из панели ----------------------------------------------
    async def ui_action(self, kind: str, scene: str = "", value=None) -> None:
        f = self.features
        if kind == "scene":
            await self._switch_scene(scene)
        elif kind in ("clip", "marker"):
            print(f"[ui] кнопка «{'Клип' if kind == 'clip' else 'Маркер'}»")
            await self.queue.put(Trigger(kind, "ui", "кнопка в панели"))
        elif kind in ("replay", "mute", "hide"):
            await f.run(kind)
        elif kind == "death":
            await f.death(int(value or 1))
        elif kind == "death_set":
            await f.death(0, absolute=int(value or 0))
        elif kind == "reward_test":  # проверить действие награды без Twitch
            f.reward_alert()
            await f.reward_action(value or {}, "панель", "Проверка озвучки")
        elif kind == "reward_sound":  # прослушать звук награды
            f.reward_alert()
        elif kind == "camfx":  # кнопка эффекта камеры на пульте
            v = value if isinstance(value, dict) else {"effect": value}
            # не ждём конца: эффект длится секунды, а кнопка должна ответить сразу
            task = asyncio.create_task(f.camfx.run(str(v.get("effect")), v.get("seconds") or None))
            task.add_done_callback(lambda t: not t.cancelled() and t.exception() and print(
                f">>> эффект камеры не выполнен: {t.exception()}"))
        else:
            raise ValueError(f"неизвестное действие {kind}")

    def _on_level(self, db: float) -> None:
        """Уровень микрофона для шкалы в панели (из потока микрофона)."""
        now = time.time()
        if now - self._last_level < 0.1:
            return
        self._last_level = now
        mic = self.mic
        base = mic.loud.baseline() if mic else None
        thr = None
        if base is not None:
            a = self.cfg["auto"]
            thr = max(base + a["loud_db_over_baseline"], a["loud_min_db"])
        gate = None if not (mic and mic.gate) else mic.gate.is_open
        self.bus.publish("level", db=round(db, 1), base=base and round(base, 1),
                         loud=thr and round(thr, 1), gate=gate)

    async def _obs_status_loop(self) -> None:
        """Раз в секунду: подключён ли OBS, какая сцена, идёт ли эфир."""
        first = True
        while True:
            try:
                st = await asyncio.to_thread(self.obs.status)
                self.bus.set_status("obs", ok=True, **st)
                if not self.bus.overlays_fresh:
                    await self._refresh_overlays()
                if first:
                    # сцену при запуске только запоминаем: перезапуск программы
                    # на сцене перерыва не должен заново писать в чат
                    self.features._scene = st["scene"].lower()
                    first = False
                else:
                    # сцену могли переключить прямо в OBS, не голосом
                    await self.features.on_scene(st["scene"])
            except Exception as e:
                self.bus.set_status("obs", ok=False, error=obs_error_text(e)[:200])
                self.bus.overlays_fresh = False  # OBS переподключится: обновим оверлеи снова
            await asyncio.sleep(1)

    async def _refresh_overlays(self) -> None:
        """Один раз на подключение к OBS: перезагрузить наши оверлеи, чтобы не
        остались пустыми после запуска OBS раньше программы или её обновления."""
        self.bus.overlays_fresh = True
        port = self.bus.overlay_port
        if not port:
            return
        try:
            names = await asyncio.to_thread(self.obs.refresh_overlays, port)
        except Exception as e:
            print(f"[obs] не удалось обновить оверлеи: {obs_error_text(e)}")
            return
        if names:
            print(f"[obs] оверлеи обновлены: {', '.join(names)}")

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

    def _on_chat_clear(self, what: dict) -> None:
        """Модератор удалил сообщение или забанил зрителя: убрать из ленты и виджета."""
        self.bus.publish("chat_clear", platform="twitch", **what)

    def _start_multichat(self, cfg: dict, tasks: list) -> None:
        """Чат YouTube и TikTok: в ленту, виджет и детектор всплесков."""
        from .multichat import run_tiktok, run_youtube
        cc = cfg["chat"]
        yt, tt = cc["youtube_channel"].strip(), cc["tiktok_user"].strip()
        if cc["enabled"] and yt:
            tasks.append(run_youtube(yt, self._on_multichat,
                                     lambda **kw: self.bus.set_status("youtube", off="", **kw)))
        else:
            self.bus.set_status("youtube", ok=None, off="выключен", channel="", error="", waiting=False)
        if cc["enabled"] and tt:
            tasks.append(run_tiktok(tt, self._on_multichat,
                                    lambda **kw: self.bus.set_status("tiktok", off="", **kw),
                                    api_key=cc["tiktok_api_key"]))
        else:
            self.bus.set_status("tiktok", ok=None, off="выключен", channel="", error="", waiting=False)

    def _on_multichat(self, msg: ChatMessage) -> None:
        """Сообщение YouTube или TikTok. Команды клипа, бот и награды живут
        в Twitch, поэтому здесь только лента и всплески чата."""
        self.bus.publish("chat", **to_feed(msg))
        self.detector.add_chat(msg.text)

    def _on_chat(self, msg: ChatMessage) -> None:
        self.bus.publish("chat", **to_feed(msg))
        self.detector.add_chat(msg.text)
        cc = self.cfg["chat"]
        cmd = msg.text.strip().split(" ", 1)[0].lower()
        if cmd.startswith("!"):  # настройки озвучки меняются без перезапуска
            tcfg = self.tts.get_cfg()
            skip = (tcfg.get("skip_command") or "").lower()
            if msg.is_mod and skip and cmd == skip and self.tts.skip():
                print(f"[озвучка] {msg.user} пропустил сообщение")
            vcmd = (tcfg.get("voice_command") or "").lower()
            if vcmd and cmd == vcmd:  # зритель выбирает себе голос озвучки
                reply = self.tts.voice_command(msg.user_id, msg.user, msg.text.strip()[len(cmd):])
                if reply and self.twitch:
                    asyncio.create_task(self.features._reply(reply))
        try:  # алерты зрителей: команда или слово в чате
            self.alerts.on_chat(msg.user, msg.user_id, msg.role, msg.text)
        except Exception as e:
            print(f"[алерты] ошибка: {e}")
        allowed = msg.is_mod or not cc["commands_mods_only"]
        is_clip = cmd in [c.lower() for c in cc["commands_clip"]]
        if allowed and is_clip:
            self.queue.put_nowait(Trigger("clip", "chat", f"{msg.user}: {msg.text}"))
        elif allowed and cmd in [c.lower() for c in cc["commands_marker"]]:
            self.queue.put_nowait(Trigger("marker", "chat", f"{msg.user}: {msg.text}"))
        self.features.on_chat(msg, is_clip and not allowed)
        self.bot.on_chat(msg)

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
        self.bus.publish("clip", row=row)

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
            print(f"[obs] не подключился: {obs_error_text(e)}")
        await self._check_scenes()

        if cfg["twitch"]["client_id"]:
            self.twitch = TwitchAPI(cfg["twitch"]["client_id"], cfg["twitch"]["token_file"])
            try:
                await self.twitch.start(interactive=self.interactive_twitch)
                self.bus.set_status("twitch", ok=True, login=self.twitch.login,
                                    need_login=False, error="")
            except Exception as e:
                msg = str(e)
                if not self.interactive_twitch and "--auth" in msg:
                    msg = "Нужен вход в Twitch: кнопка «Войти в Twitch» в панели"
                print(f"[twitch] {msg}. Клипы, маркеры и чат Twitch пока отключены.")
                await self.twitch.close()
                self.twitch = None
                self.bus.set_status("twitch", ok=False, login="", need_login=True,
                                    error=msg[:200])
        else:
            print("[twitch] client_id не задан — маркеры Twitch отключены")
            self.bus.set_status("twitch", ok=False, login="", need_login=False,
                                error="не задан Client ID")

        tasks = [self._trigger_loop(), self._obs_status_loop()]
        channel = cfg["twitch"]["channel"] or (self.twitch.login if self.twitch else "")
        if cfg["chat"]["enabled"] and channel:
            tasks.append(run_chat(channel, self._on_chat, on_status=lambda ok: self.bus.set_status(
                "chat", ok=ok, channel=channel), on_clear=self._on_chat_clear,
                on_notice=self.bot.on_notice))
        else:
            self.bus.set_status("chat", ok=False, channel="",
                                off="выключен" if not cfg["chat"]["enabled"] else "нет канала")
        self._start_multichat(cfg, tasks)
        if cfg["auto"]["enabled"]:
            tasks.append(self._detector_loop())
        tasks.append(self.bot.run())

        # награды за баллы и рейды
        want_rewards = bool(cfg["rewards"])
        want_raid = cfg["raid"]["enabled"]
        from .bot import FOLLOW_SCOPE
        want_follow = bool(self.twitch and FOLLOW_SCOPE in self.twitch.scopes)
        if self.twitch and (want_rewards or want_raid or want_follow):
            from .eventsub import run_eventsub, wanted_subscriptions
            subs = wanted_subscriptions(self.twitch.user_id, want_rewards, want_raid, want_follow)
            tasks.append(run_eventsub(self.twitch, subs, self.features.on_event,
                                      on_status=lambda ok: self.bus.set_status("events", ok=ok)))
        else:
            self.bus.set_status("events", ok=False)

        await self.features.death(0)  # показать счётчик смертей в OBS и панели
        try:  # камера после эффекта, прерванного закрытием программы
            await asyncio.to_thread(self.features.camfx.recover)
        except Exception as e:
            print(f"[камера] проверка после запуска не удалась ({e})")

        mic = None
        if cfg["voice"]["enabled"] or cfg["auto"]["enabled"]:
            mic = MicListener(cfg["voice"], cfg["auto"], on_command=self._on_voice,
                              on_loud=self._on_loud if cfg["auto"]["enabled"] else None,
                              on_level=self._on_level,
                              on_state=lambda ok, err="": self.bus.set_status(
                                  "mic", ok=ok, error=err),
                              scenes=cfg["scenes"],
                              extra_actions=self.features.voice_actions())
            self.mic = mic
            mic.start()
        else:
            self.bus.set_status("mic", ok=False, error="голос и авто-клипы выключены")

        ww = cfg["voice"]["wake_word"]
        say = (lambda w: f"«{ww} {w}»") if ww else (lambda w: f"«{w}»")
        hints = [say(cfg["voice"]["clip_words"][0]), say(cfg["voice"]["marker_words"][0])]
        if cfg["scenes"]:
            hints.append(say(next(iter(cfg["scenes"]))) + " (сцена)")
        print(f"\nГотово. Говори {', '.join(hints)}. Ctrl+C — выход.\n")
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in list(self._tasks):
                t.cancel()
            if mic:
                mic.stop()
                self.bus.set_status("mic", ok=False, error="остановлен")
            self.log.close()
            if self.twitch:
                await self.twitch.close()
