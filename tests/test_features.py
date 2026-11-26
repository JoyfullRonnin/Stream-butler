"""Тесты панели управления и новых команд (повтор, смерти, награды, рейды)."""
import asyncio
import copy
import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from clipper.config import DEFAULTS, load_config, save_config
from clipper.events import ChatMessage
from clipper.features import CrowdClip, DeathCounter, Features, fmt


class TestSaveConfig(unittest.TestCase):
    def test_keeps_comments_and_coerces_types(self):
        src = ('# мой конфиг\n[voice]\nwake_word = "джарвис"  # активатор\ngain_db = 6\n'
               '\n[scenes]\n"игра" = "Игра"\n')
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.toml"
            p.write_text(src, "utf-8")
            save_config(p, {
                "voice": {"gain_db": "12", "noise_gate": "true", "clip_words": "клип, запись"},
                "scenes": {"Чат": "Чаттинг", " ": "пусто"},
                "rewards": [{"title": "Тряска", "action": "shake", "target": "Камера",
                             "seconds": "2"}],
                "replay": {"scene": "Повтор"},
            })
            text = p.read_text("utf-8")
            self.assertIn("# мой конфиг", text)
            self.assertIn("# активатор", text)
            data = tomllib.loads(text)
            self.assertEqual(data["voice"]["gain_db"], 12)
            self.assertIs(data["voice"]["noise_gate"], True)
            self.assertEqual(data["voice"]["clip_words"], ["клип", "запись"])
            self.assertEqual(data["scenes"], {"чат": "Чаттинг"})  # сцены заменены целиком
            self.assertEqual(data["rewards"][0]["seconds"], 2.0)
            self.assertEqual(load_config(p)["replay"]["scene"], "Повтор")


class TestServerHelpers(unittest.TestCase):
    def test_password_hidden_and_kept(self):
        from clipper.ui.server import clean_changes, public_config
        cfg = copy.deepcopy(DEFAULTS)
        cfg["obs"]["password"] = "secret"
        pub = public_config(cfg)
        self.assertEqual(pub["obs"]["password"], "")
        self.assertTrue(pub["obs"]["has_password"])
        self.assertEqual(cfg["obs"]["password"], "secret")  # оригинал не тронут
        self.assertEqual(clean_changes({"obs": {"password": "", "port": 1}}), {"obs": {"port": 1}})
        self.assertEqual(clean_changes({"obs": {"password": ""}}), {})
        self.assertEqual(clean_changes({"obs": {"password": "new"}}), {"obs": {"password": "new"}})


class TestServerApi(unittest.IsolatedAsyncioTestCase):
    async def test_config_roundtrip(self):
        from aiohttp.test_utils import TestClient, TestServer
        from clipper.bus import Bus
        from clipper.ui.server import make_app

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.toml"
            path.write_text('[obs]\npassword = "secret"\n', "utf-8")

            class FakeCtl:
                config_path = path
                bus = Bus()
                app = None
                cfg = load_config(path)
                restarted = 0

                def save(self, changes):
                    save_config(self.config_path, changes)
                    FakeCtl.restarted += 1

                def restart(self):
                    FakeCtl.restarted += 1

            async with TestClient(TestServer(make_app(FakeCtl()))) as client:
                r = await client.get("/api/config")
                cfg = await r.json()
                self.assertEqual(cfg["obs"]["password"], "")
                r = await client.post("/api/config", json={"obs": {"password": ""},
                                                           "voice": {"wake_word": "бот"}})
                self.assertEqual((await r.json())["ok"], True)
                saved = tomllib.loads(path.read_text("utf-8"))
                self.assertEqual(saved["obs"]["password"], "secret")  # пустой пароль не стёр
                self.assertEqual(saved["voice"]["wake_word"], "бот")
                self.assertEqual(FakeCtl.restarted, 1)
                r = await client.post("/api/action", json={"kind": "clip"})
                self.assertEqual(r.status, 409)  # программа не запущена
                r = await client.get("/")
                self.assertIn("Stream", await r.text())


class TestCrowdAndDeaths(unittest.TestCase):
    def test_crowd_clip(self):
        c = CrowdClip(users=3, seconds=10)
        self.assertFalse(c.add("a", 100))
        self.assertFalse(c.add("A", 101))  # тот же зритель
        self.assertFalse(c.add("b", 102))
        self.assertFalse(c.add("c", 115))  # «a» и «b» уже вне окна 10 с
        self.assertFalse(c.add("d", 116))
        self.assertTrue(c.add("e", 117))   # c, d, e — трое за 2 секунды
        self.assertFalse(CrowdClip(0, 10).add("x", 1))  # выключено

    def test_death_counter_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "d.json")
            d = DeathCounter(p)
            self.assertEqual(d.set(d.count + 2), 2)
            self.assertEqual(DeathCounter(p).count, 2)
            self.assertEqual(d.set(-5), 0)

    def test_fmt_survives_typos(self):
        self.assertEqual(fmt("Смертей: {n}", n=3), "Смертей: 3")
        self.assertEqual(fmt("Смертей: {count}", n=3), "Смертей: {count}")


class FakeOBS:
    def __init__(self):
        self.calls = []
        self.scene = "Игра"

    def __getattr__(self, name):
        def rec(*a):
            self.calls.append((name, *a))
            if name == "status":
                return {"scene": self.scene}
            if name == "toggle_mute":
                return True
            if name == "set_scene":
                self.scene = a[0]
                return a[0]
            if name == "save_replay":
                return "C:/v/replay.mp4"
            if name == "play_media":
                return 0.01
            return None
        return rec


class FakeTwitch:
    def __init__(self):
        self.chat, self.shouts = [], []

    async def send_chat(self, m):
        self.chat.append(m)
        return True

    async def shoutout(self, uid):
        self.shouts.append(uid)
        return True


class FakeApp:
    def __init__(self, **over):
        from clipper.bus import Bus
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["feedback"]["sound"] = False
        self.cfg["reward_alert"]["enabled"] = False  # в тестах без звука
        for path, v in over.items():
            sec, key = path.split("__")
            self.cfg[sec][key] = v
        self.obs = FakeOBS()
        self.bus = Bus()
        self.twitch = FakeTwitch()
        self.queue = asyncio.Queue()
        self.switched = []

    async def _switch_scene(self, name):
        self.switched.append(name)
        self.obs.scene = name


class TestFeatures(unittest.IsolatedAsyncioTestCase):
    def make(self, tmp, **over):
        app = FakeApp(deaths__file=str(Path(tmp) / "d.json"), **over)
        return app, Features(app)

    async def test_voice_actions_and_mute(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, f = self.make(tmp, mute__source="Mic", hide__enabled=False)
            acts = f.voice_actions()
            self.assertEqual(acts["тишина"], "do:mute")
            self.assertNotIn("скрыть", acts)
            await f.run("mute")
            self.assertIn(("toggle_mute", "Mic"), app.obs.calls)

    async def test_replay_returns_to_scene(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, f = self.make(tmp, replay__scene="Повтор", replay__source="Видео")
            await f.replay()
            names = [c[0] for c in app.obs.calls]
            self.assertIn("save_replay", names)
            self.assertIn(("play_media", "Видео", "C:/v/replay.mp4", 15.0), app.obs.calls)
            self.assertEqual(app.obs.scene, "Игра")  # вернулись назад

    async def test_deaths_text_and_chat_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, f = self.make(tmp, deaths__source="Смерти")
            await f.death(+1)
            await f.death(+1)
            self.assertIn(("set_text", "Смерти", "Смертей: 2"), app.obs.calls)
            f.on_chat(ChatMessage("vasya", "!смерти"), is_clip_cmd=False)
            await asyncio.sleep(0.01)
            self.assertEqual(app.twitch.chat, ["Смертей на стриме: 2"])

    async def test_crowd_clip_from_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, f = self.make(tmp)
            for u in ("a", "b", "c"):
                f.on_chat(ChatMessage(u, "!clip"), is_clip_cmd=True)
            trig = app.queue.get_nowait()
            self.assertEqual((trig.kind, trig.source), ("clip", "chat"))

    async def test_rewards_and_raid(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, f = self.make(tmp)
            app.cfg["rewards"] = [{"title": "Тряска", "action": "shake", "target": "Камера",
                                   "seconds": 1},
                                  {"title": "Сцена", "action": "scene", "target": "БРБ",
                                   "seconds": 0.01}]
            await f._reward({"reward": {"title": "тряска"}, "user_name": "u"})
            self.assertIn(("shake", "Камера", 1.0), app.obs.calls)
            await f._reward({"reward": {"title": "Сцена"}, "user_name": "u"})
            self.assertEqual(app.switched, ["БРБ", "Игра"])
            await f._raid({"from_broadcaster_user_name": "Друг",
                           "from_broadcaster_user_id": "77", "viewers": 12})
            self.assertEqual(app.twitch.shouts, ["77"])
            self.assertIn("Друг", app.twitch.chat[-1])
            self.assertIn("12", app.twitch.chat[-1])

    async def test_reward_plays_alert_sound(self):
        import clipper.features as feat
        with tempfile.TemporaryDirectory() as tmp:
            app, f = self.make(tmp)
            app.cfg["reward_alert"]["enabled"] = True
            played = []
            orig = feat.play_sound
            feat.play_sound = lambda cfg: played.append(cfg["sound_file"])
            try:
                await f._reward({"reward": {"title": "Ненастроенная"}, "user_name": "u"})
                app.cfg["reward_alert"]["enabled"] = False
                await f._reward({"reward": {"title": "Ненастроенная"}, "user_name": "u"})
            finally:
                feat.play_sound = orig
            self.assertEqual(len(played), 1)  # звук и для любой награды, но не когда выключен
            self.assertTrue(played[0].endswith("reward.wav"))
            self.assertTrue(Path(played[0]).exists())

    async def test_break_message_and_timer(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, f = self.make(tmp, brb__scene="БРБ", brb__timer_source="Таймер",
                               brb__minutes=0.02)
            await f.on_scene("брб")
            await asyncio.sleep(1.5)
            self.assertIn("Перерыв", app.twitch.chat[0])
            texts = [c[2] for c in app.obs.calls if c[0] == "set_text"]
            self.assertTrue(texts and texts[0].startswith("Вернусь через 00:0"))
            self.assertEqual(texts[-1], "Уже возвращаюсь!")


class TestBreakOverlayStatus(unittest.IsolatedAsyncioTestCase):
    async def test_status_without_text_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = FakeApp(deaths__file=str(Path(tmp) / "d.json"), brb__scene="БРБ",
                          brb__minutes=0.01, brb__chat_message="")
            seen = []
            app.bus.set_status = lambda part, **d: seen.append((part, d))
            f = Features(app)
            await f.on_scene("БРБ")
            await asyncio.sleep(0.05)
            part, d = seen[0]
            self.assertEqual(part, "brb")
            self.assertTrue(d["active"])
            self.assertGreater(d["end"], 0)
            await f.on_scene("Игра")  # ушли со сцены перерыва
            await asyncio.sleep(0.05)
            self.assertEqual(seen[-1], ("brb", {"active": False}))
            self.assertFalse([c for c in app.obs.calls if c[0] == "set_text"])

    async def test_each_entry_restarts_and_duplicates_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = FakeApp(deaths__file=str(Path(tmp) / "d.json"), brb__scene="БРБ",
                          brb__minutes=5)
            starts = []
            app.bus.set_status = lambda part, **d: d.get("active") and starts.append(d["end"])
            f = Features(app)
            await f.on_scene("БРБ")
            await f.on_scene("БРБ")  # та же смена из опроса OBS — не считается
            await asyncio.sleep(0.02)
            self.assertEqual(len(starts), 1)
            self.assertEqual(len(app.twitch.chat), 1)
            await f.on_scene("Игра")
            await asyncio.sleep(0.02)
            await f.on_scene("брб")  # снова на перерыв — новый отсчёт
            await asyncio.sleep(0.02)
            self.assertEqual(len(starts), 2)
            self.assertGreater(starts[1], starts[0])
            await f.on_scene("Игра")


class TestEventSub(unittest.IsolatedAsyncioTestCase):
    async def test_welcome_subscribe_and_notification(self):
        import clipper.eventsub as es

        msgs = [
            {"metadata": {"message_type": "session_welcome"},
             "payload": {"session": {"id": "S1", "keepalive_timeout_seconds": 10}}},
            {"metadata": {"message_type": "notification"},
             "payload": {"subscription": {"type": es.RAID},
                         "event": {"from_broadcaster_user_name": "x"}}},
        ]

        class FakeWS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def recv(self):
                if msgs:
                    return json.dumps(msgs.pop(0))
                await asyncio.sleep(3600)

        class Api:
            subs = []

            async def eventsub_subscribe(self, t, c, sid):
                Api.subs.append((t, sid))
                return True

        got = []
        orig = es.websockets.connect
        es.websockets.connect = lambda url: FakeWS()
        try:
            task = asyncio.create_task(es.run_eventsub(
                Api(), es.wanted_subscriptions("42", True, True), lambda t, e: got.append(t)))
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            es.websockets.connect = orig
        self.assertEqual(Api.subs, [(es.REWARD, "S1"), (es.RAID, "S1")])
        self.assertEqual(got, [es.RAID])


if __name__ == "__main__":
    unittest.main()
