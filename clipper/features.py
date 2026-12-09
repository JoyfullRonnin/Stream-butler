"""Дополнительные возможности поверх клипов и сцен:

голос: «джарвис повтор / тишина / скрыть / смерть»;
перерыв: сообщение в чат и таймер на сцене перерыва;
чат: общий клип от зрителей и команда !смерти;
Twitch: награды за баллы канала и рейды (EventSub).
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .events import ChatMessage, Trigger
from .feedback import play_sound

if TYPE_CHECKING:
    from .app import App


OVERLAYS = Path(__file__).parent / "overlays"


def replay_overlay_url(seconds: float) -> str:
    """file:///…/replay.html?s=15&t=… — t заставляет OBS перезагрузить страницу."""
    return f"{(OVERLAYS / 'replay.html').resolve().as_uri()}?s={seconds:.1f}&t={time.time():.0f}"


def fmt(template: str, **values) -> str:
    """str.format, который не падает на опечатках в шаблоне."""
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return template


class CrowdClip:
    """Клип от чата: N разных зрителей написали команду за W секунд."""

    def __init__(self, users: int, seconds: float):
        self.users, self.seconds = users, seconds
        self._hits: dict[str, float] = {}

    def add(self, user: str, now: float | None = None) -> bool:
        if self.users <= 0:
            return False
        now = time.time() if now is None else now
        self._hits[user.lower()] = now
        self._hits = {u: t for u, t in self._hits.items() if now - t <= self.seconds}
        if len(self._hits) >= self.users:
            self._hits.clear()
            return True
        return False


class DeathCounter:
    def __init__(self, path: str):
        self.path = Path(path)
        self.count = 0
        try:
            self.count = int(json.loads(self.path.read_text("utf-8"))["count"])
        except Exception:
            pass

    def set(self, n: int) -> int:
        self.count = max(0, n)
        try:
            self.path.write_text(json.dumps({"count": self.count}), "utf-8")
        except OSError as e:
            print(f"[смерти] не удалось сохранить счётчик ({e})")
        return self.count


class Features:
    def __init__(self, app: App):
        self.app = app
        self.cfg = app.cfg
        self.deaths = DeathCounter(self.cfg["deaths"]["file"])
        cc = self.cfg["chat"]
        self.crowd = CrowdClip(cc["crowd_clip_users"], cc["crowd_clip_seconds"])
        from .camfx import CameraFX
        self.camfx = CameraFX(app.obs, self.cfg["camera"])
        self._break_task: asyncio.Task | None = None
        self._scene: str | None = None  # последняя известная сцена (нижний регистр)
        self._replay_busy = False

    @property
    def obs(self):
        return self.app.obs

    # --- голосовые команды ------------------------------------------------
    def voice_actions(self) -> dict[str, str]:
        """Слово -> "do:<действие>" для распознавания (только включённые)."""
        acts = {}
        for key in ("replay", "mute", "hide", "deaths"):
            c = self.cfg[key]
            if c.get("enabled", True) and c.get("word"):
                acts[c["word"]] = f"do:{key}"
        return acts

    async def run(self, action: str) -> None:
        handler = {"replay": self.replay, "mute": self.mute, "hide": self.hide,
                   "deaths": lambda: self.death(+1)}.get(action)
        if not handler:
            print(f"[команда] неизвестное действие {action}")
            return
        play_sound(self.cfg["feedback"])
        try:
            await handler()
        except Exception as e:
            print(f">>> {action}: ошибка ({e})")

    async def replay(self) -> None:
        """Мгновенный повтор: сохранить буфер, показать последние N секунд
        на сцене повтора и вернуться на прежнюю сцену."""
        rc = self.cfg["replay"]
        if not rc["scene"] or not rc["source"]:
            print(">>> повтор: в настройках не заданы сцена и медиа-источник повтора")
            return
        if self._replay_busy:
            print(">>> повтор уже идёт")
            return
        self._replay_busy = True
        try:
            await asyncio.to_thread(self.obs.ensure_replay_buffer)
            path = await asyncio.to_thread(self.obs.save_replay)
            if not path:
                print(">>> повтор: OBS не сохранил буфер повтора")
                return
            back = (await asyncio.to_thread(self.obs.status))["scene"]
            # видео и надпись готовим, пока сцена ещё не видна, потом переключаем
            play = await asyncio.to_thread(self.obs.play_media, rc["source"], path,
                                           float(rc["seconds"]))
            if rc["overlay_source"]:
                # анимированная надпись: перезапуск и полоса ровно на время повтора
                try:
                    await asyncio.to_thread(self.obs.set_browser_url, rc["overlay_source"],
                                            replay_overlay_url(play))
                except Exception as e:
                    print(f"[повтор] надпись «{rc['overlay_source']}» не обновлена ({e})")
            await asyncio.to_thread(self.obs.set_scene, rc["scene"])
            print(f">>> ПОВТОР: {play:.0f} с, потом вернусь на «{back}»")
            await asyncio.sleep(play + 0.3)
            cur = (await asyncio.to_thread(self.obs.status))["scene"]
            if cur.lower() == rc["scene"].lower():  # пока шёл повтор, сцену не меняли
                await asyncio.to_thread(self.obs.set_scene, back)
        finally:
            self._replay_busy = False

    async def mute(self) -> None:
        src = self.cfg["mute"]["source"]
        if not src:
            print(">>> тишина: в настройках не задан источник микрофона OBS")
            return
        muted = await asyncio.to_thread(self.obs.toggle_mute, src)
        print(f">>> МИКРОФОН В OBS: {'выключен' if muted else 'включён'}")
        self.app.bus.set_status("obs", mic_muted=muted)

    async def hide(self) -> None:
        src = self.cfg["hide"]["source"]
        if not src:
            print(">>> скрыть: в настройках не задан источник-заглушка")
            return
        on = await asyncio.to_thread(self.obs.toggle_source, src)
        print(f">>> ЗАГЛУШКА: {'показана' if on else 'убрана'}")
        self.app.bus.set_status("obs", hidden=on)

    async def death(self, delta: int = 1, absolute: int | None = None) -> int:
        n = self.deaths.set(absolute if absolute is not None else self.deaths.count + delta)
        dc = self.cfg["deaths"]
        if delta or absolute is not None:
            print(f">>> СМЕРТИ: {n}")
        if dc["source"]:
            try:
                await asyncio.to_thread(self.obs.set_text, dc["source"],
                                        fmt(dc["template"], n=n))
            except Exception as e:
                print(f"[смерти] текстовый источник «{dc['source']}» не обновлён ({e})")
        self.app.bus.set_status("deaths", count=n)
        return n

    # --- перерыв ----------------------------------------------------------
    async def on_scene(self, scene: str) -> None:
        """Вызывается при смене сцены: и командой программы, и вручную в OBS.
        Каждый вход на сцену перерыва запускает отсчёт заново."""
        bc = self.cfg["brb"]
        # одну и ту же смену сцены сообщают дважды (команда + опрос OBS):
        # реагируем только на настоящий переход
        if scene.lower() == self._scene:
            return
        self._scene = scene.lower()
        if self._break_task and not self._break_task.done():
            self._break_task.cancel()
        if bc["scene"] and scene.lower() == bc["scene"].lower():
            self._break_task = asyncio.create_task(self._break())

    async def _break(self) -> None:
        bc = self.cfg["brb"]
        minutes = float(bc["minutes"])
        end = time.time() + minutes * 60
        # для анимированного таймера (оверлей /overlay/brb)
        self.app.bus.set_status("brb", active=True, end=end, minutes=minutes)
        try:
            await self._break_inner(bc, minutes, end)
        finally:
            self.app.bus.set_status("brb", active=False)

    async def _break_inner(self, bc: dict, minutes: float, end: float) -> None:
        if bc["chat_message"] and self.app.twitch:
            try:
                await self.app.twitch.send_chat(fmt(bc["chat_message"], minutes=f"{minutes:g}"))
            except Exception as e:
                print(f"[перерыв] сообщение в чат не отправлено ({e!r})")
        if not bc["timer_source"]:
            # таймер рисует оверлей; ждём конца, чтобы статус «перерыв» жил до него
            await asyncio.sleep(max(0, end - time.time()) + 5)
            return
        try:
            while True:
                left = max(0, int(end - time.time()))
                text = fmt(bc["timer_template"], mm=f"{left // 60:02d}", ss=f"{left % 60:02d}") \
                    if left else bc["timer_done"]
                await asyncio.to_thread(self.obs.set_text, bc["timer_source"], text)
                if not left:
                    return
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[перерыв] таймер «{bc['timer_source']}» не обновляется ({e})")

    # --- чат ---------------------------------------------------------------
    def on_chat(self, msg: ChatMessage, is_clip_cmd: bool) -> None:
        cc = self.cfg["chat"]
        cmd = msg.text.strip().split(" ", 1)[0].lower()
        if is_clip_cmd and not msg.is_mod and self.crowd.add(msg.user):
            print(f"[чат] {cc['crowd_clip_users']} зрителей попросили клип")
            self.app.queue.put_nowait(Trigger("clip", "chat", "клип от зрителей"))
        dc = self.cfg["deaths"]
        if dc["chat_command"] and cmd == dc["chat_command"].lower() and self.app.twitch:
            asyncio.create_task(self._reply(fmt(dc["chat_reply"], n=self.deaths.count)))

    async def _reply(self, text: str) -> None:
        try:
            await self.app.twitch.send_chat(text)
        except Exception as e:
            print(f"[чат] ответ не отправлен ({e!r})")

    # --- EventSub: награды и рейды -----------------------------------------
    def on_event(self, type_: str, ev: dict) -> None:
        from .eventsub import FOLLOW, RAID, REWARD
        if type_ == FOLLOW:
            print(f">>> ФОЛЛОУ: {ev.get('user_name', '')}")
            self.app.bot.on_follow(ev)
        elif type_ == REWARD:
            asyncio.create_task(self._reward(ev))
        elif type_ == RAID:
            asyncio.create_task(self._raid(ev))

    def reward_alert(self) -> None:
        """Звук «монетки», когда зритель купил награду: слышно стримеру."""
        ra = self.cfg["reward_alert"]
        if not ra["enabled"]:
            return
        path = ra["sound_file"] or str(Path(__file__).parent / "sounds" / "reward.wav")
        play_sound({"sound": True, "sound_file": path})

    async def _reward(self, ev: dict) -> None:
        title = ev.get("reward", {}).get("title", "")
        user = ev.get("user_name", "")
        self.reward_alert()
        for r in self.cfg["rewards"]:
            if r.get("title", "").strip().lower() == title.strip().lower():
                print(f">>> НАГРАДА «{title}» от {user}: {r.get('action')}")
                await self.reward_action(r, user, ev.get("user_input", ""), ev.get("user_id", ""))
                return
        print(f"[награды] «{title}» от {user}: действие не настроено")

    async def reward_action(self, r: dict, user: str = "", text: str = "", user_id: str = "") -> None:
        action, target = r.get("action", ""), r.get("target", "")
        secs = float(r.get("seconds") or 0)
        try:
            if action.startswith("cam_"):  # эффект камеры: пиксели, DVD, вертолёт…
                if self.camfx.queue_len:
                    print(f"    эффект в очереди (впереди {self.camfx.queue_len})")
                await self.camfx.run(action[4:], secs or None)
            elif action == "shake":
                await asyncio.to_thread(self.obs.shake, target, secs or 1.5)
            elif action == "scene":
                back = (await asyncio.to_thread(self.obs.status))["scene"]
                await self.app._switch_scene(target)
                if secs:
                    await asyncio.sleep(secs)
                    await self.app._switch_scene(back)
            elif action == "filter":
                source, _, filt = target.partition(":")
                await asyncio.to_thread(self.obs.set_filter, source, filt, True)
                await asyncio.sleep(secs or 10)
                await asyncio.to_thread(self.obs.set_filter, source, filt, False)
            elif action == "source":
                await asyncio.to_thread(self.obs.set_source_visible, target, True)
                await asyncio.sleep(secs or 10)
                await asyncio.to_thread(self.obs.set_source_visible, target, False)
            elif action == "sound":
                play_sound({"sound": True, "sound_file": target})
            elif action in ("clip", "marker"):
                await self.app.queue.put(Trigger(action, "reward", f"награда от {user}"))
            elif action == "alert":  # алерт из вкладки «Алерты»; цель — его название
                a = self.app.alerts.find(target.strip())
                if a is None:
                    print(f"[награды] алерт «{target}» не найден (вкладка «Алерты»)")
                else:
                    self.app.alerts.fire(a, user, "reward")
            elif action == "tts":  # озвучить текст зрителя; цель — голос награды, если задан
                if self.app.tts.say(user, text, user_id=user_id, voice=target.strip()) and self.app.tts.pending > 1:
                    print(f"    озвучка в очереди (впереди {self.app.tts.pending - 1})")
            else:
                print(f"[награды] неизвестное действие «{action}»")
        except Exception as e:
            print(f"[награды] «{r.get('title')}» не выполнена ({e})")

    async def sync_rewards(self) -> dict:
        """Создаёт на Twitch награды из таблицы, которых там ещё нет.
        Существующие (с таким же названием) не трогает."""
        tw = self.app.twitch
        if not tw:
            raise RuntimeError("нет входа в Twitch")
        existing = {r["title"].strip().lower() for r in await tw.list_rewards()}
        created, skipped, failed = [], [], []
        for r in self.cfg["rewards"]:
            title = r.get("title", "").strip()
            if not title:
                continue
            if title.lower() in existing:
                skipped.append(title)
                continue
            tts = r.get("action") == "tts"
            err = await tw.create_reward(title, int(r.get("cost") or 100),
                                         prompt=r.get("prompt", "") or ("Напишите, что сказать голосом" if tts else ""),
                                         cooldown=int(r.get("cooldown") or 0), input_required=tts)
            (failed.append(f"{title}: {err}") if err else created.append(title))
        print(f"[награды] создано: {', '.join(created) or 'ничего'}; "
              f"уже были: {len(skipped)}; ошибки: {'; '.join(failed) or 'нет'}")
        return {"created": created, "skipped": skipped, "failed": failed}

    async def _raid(self, ev: dict) -> None:
        rc = self.cfg["raid"]
        name = ev.get("from_broadcaster_user_name", "")
        viewers = ev.get("viewers", 0)
        print(f">>> РЕЙД от {name}: {viewers} зрителей")
        self.app.bus.publish("raid", name=name, viewers=viewers)
        if rc["sound_file"]:
            play_sound({"sound": True, "sound_file": rc["sound_file"]})
        tw = self.app.twitch
        if not tw:
            return
        if rc["chat_message"]:
            await self._reply(fmt(rc["chat_message"], name=name, viewers=viewers))
        if rc["shoutout"]:
            try:
                if await tw.shoutout(ev.get("from_broadcaster_user_id", "")):
                    print(f"    шаут-аут {name} сделан")
            except Exception as e:
                print(f"    шаут-аут не сделан ({e!r})")
