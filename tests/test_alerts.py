"""Алерты зрителей: триггеры, права, кулдауны, файлы, сервер, награды."""
import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from clipper import alerts as al
from clipper.bus import Bus
from clipper.config import DEFAULTS, load_config, save_config


def make(items, media_dir=None):
    got = []
    a = al.Alerts(lambda: items, emit=lambda type_, **kw: got.append((type_, kw)), media_dir=media_dir)
    return a, got


class CleanTest(unittest.TestCase):
    def test_clean_alerts(self):
        out = al.clean_alerts([
            {"name": "  Бум  ", "triggers": "!бум, ура , ", "who": "кто", "cooldown": "-5",
             "media": "../../evil.png", "sound": "boom.exe", "duration": 999, "position": "x",
             "size": 1, "volume": "50"},
            {"id": "abcdef12", "media": "clip.mp4", "sound": "a.mp3", "enabled": False},
            {"id": "abcdef12"},  # повтор id — получит новый
            "мусор",
        ])
        self.assertEqual(len(out), 3)
        a, b, c = out
        self.assertEqual((a["name"], a["triggers"], a["who"], a["cooldown"]), ("Бум", ["!бум", "ура"], "all", 0))
        self.assertEqual((a["media"], a["sound"]), ("evil.png", ""))  # без путей; .exe не звук
        self.assertEqual((a["duration"], a["position"], a["size"], a["volume"]), (60, "center", 5, 50))
        self.assertEqual((b["id"], b["media"], b["sound"], b["enabled"]), ("abcdef12", "clip.mp4", "a.mp3", False))
        self.assertNotEqual(c["id"], "abcdef12")
        self.assertEqual(c["name"], "Алерт")

    def test_safe_filename(self):
        self.assertEqual(al.safe_filename("C:\\Users\\x\\Мой мем!.GIF"), "Мой мем.gif")
        self.assertIsNone(al.safe_filename("script.js"))
        self.assertIsNone(al.safe_filename("..png"))
        self.assertEqual(al.media_kind("a.webm"), "video")
        self.assertEqual(al.media_kind("a.ogg"), "audio")

    def test_saved_as_array_of_tables(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text("[obs]\nport = 4455\n", "utf-8")
            items = al.clean_alerts([{"name": "Бум", "triggers": ["!бум"], "sound": "b.mp3"}])
            save_config(p, {"alerts": items, "obs": {"sources_place": "scene", "own_scene": "Уведомления"}})
            self.assertIn("[[alerts]]", p.read_text("utf-8"))
            cfg = load_config(p)
            self.assertEqual(cfg["alerts"], items)
            self.assertEqual((cfg["obs"]["sources_place"], cfg["obs"]["own_scene"]), ("scene", "Уведомления"))
        self.assertEqual(DEFAULTS["alerts"], [])


class TriggerTest(unittest.TestCase):
    ITEMS = al.clean_alerts([
        {"id": "aaaaaa01", "name": "Бум", "triggers": ["!бум"], "sound": "b.mp3", "cooldown": 30},
        {"id": "aaaaaa02", "name": "Ёлка", "triggers": ["ёлка горит", "gg"], "media": "e.gif", "cooldown": 0,
         "user_cooldown": 60, "text": "{user} зажёг!"},
        {"id": "aaaaaa03", "name": "Мод", "triggers": ["!мод"], "sound": "m.mp3", "who": "mods", "cooldown": 0},
        {"id": "aaaaaa04", "name": "Выкл", "triggers": ["!выкл"], "sound": "m.mp3", "enabled": False},
    ])

    def test_match(self):
        a, _ = make(self.ITEMS)
        self.assertEqual(a.match("!БУМ всем")["id"], "aaaaaa01")
        self.assertIsNone(a.match("скажи !бум"))          # команда — только первое слово
        self.assertIsNone(a.match("!бумбокс"))
        self.assertEqual(a.match("о, елка горит!")["id"], "aaaaaa02")  # е/ё и регистр
        self.assertIsNone(a.match("ggwp"))                 # слово целиком
        self.assertEqual(a.match("это gg")["id"], "aaaaaa02")
        self.assertIsNone(a.match("!выкл"))
        self.assertIsNone(a.match(""))

    def test_roles_and_cooldowns(self):
        a, got = make(self.ITEMS)
        self.assertIsNone(a.on_chat("Боб", "1", "", "!мод"))
        self.assertIsNone(a.on_chat("Боб", "1", "vip", "!мод"))
        self.assertIsNotNone(a.on_chat("Мод", "2", "moderator", "!мод"))
        self.assertIsNotNone(a.on_chat("Боб", "1", "", "!бум"))
        self.assertIsNone(a.on_chat("Ann", "3", "", "!бум"))       # общий кулдаун 30 с
        self.assertIsNotNone(a.on_chat("Боб", "1", "", "gg"))
        self.assertIsNone(a.on_chat("Боб", "1", "", "gg"))         # личный кулдаун
        self.assertIsNotNone(a.on_chat("Ann", "3", "", "gg"))      # другому зрителю можно
        alerts = [kw for t, kw in got if t == "alert"]
        self.assertEqual(len(alerts), 4)
        self.assertEqual(alerts[2]["text"], "Боб зажёг!")
        self.assertEqual((alerts[2]["kind"], alerts[2]["media"]), ("image", "/alerts-media/e.gif"))
        self.assertEqual(alerts[1]["sound"], "/alerts-media/b.mp3")

    def test_find_and_empty(self):
        a, got = make(self.ITEMS + al.clean_alerts([{"name": "Пусто", "triggers": ["!пусто"]}]))
        self.assertEqual(a.find("ёлка")["id"], "aaaaaa02")
        self.assertEqual(a.find("aaaaaa01")["name"], "Бум")
        self.assertIsNone(a.find("нет"))
        self.assertIsNone(a.on_chat("Боб", "1", "", "!пусто"))  # без файлов не шлётся
        self.assertEqual(got, [])

    def test_media_path(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "a.png").write_bytes(b"x")
            (d / "x.txt").write_text("секрет")
            a, _ = make([], d)
            self.assertEqual(a.media_path("a.png"), d / "a.png")
            for bad in ("../a.png", "x.txt", "b.png", "..\\a.png", ""):
                self.assertIsNone(a.media_path(bad), bad)
            self.assertEqual(a.unique_name("a.png"), "a (2).png")
            self.assertEqual([f["name"] for f in a.files()], ["a.png"])


class ServerTest(unittest.TestCase):
    def test_api(self):
        from aiohttp import FormData
        from aiohttp.test_utils import TestClient, TestServer
        from clipper import tts
        from clipper.ui.server import make_app

        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfgp = d / "config.toml"
            cfgp.write_text("", "utf-8")
            bus = Bus()
            items = []
            alerts = al.Alerts(lambda: items, emit=bus.publish, media_dir=d / "alerts")
            ctl = types.SimpleNamespace(bus=bus, tts=tts.Speaker(lambda: DEFAULTS["tts"]), alerts=alerts,
                                        config_path=str(cfgp), app=None, cfg=DEFAULTS)

            async def go():
                bus.attach(asyncio.get_running_loop())
                async with TestClient(TestServer(make_app(ctl))) as client:
                    origin = f"http://{client.host}:{client.port}"
                    h = {"Origin": origin}
                    self.assertEqual((await client.get("/overlay/alerts")).status, 200)
                    # загрузка файла
                    fd = FormData()
                    fd.add_field("file", b"GIF89a", filename="../Мем.gif", content_type="image/gif")
                    r = await client.post("/api/alerts/upload", data=fd, headers=h)
                    j = await r.json()
                    self.assertEqual((r.status, j["name"], j["kind"]), (200, "Мем.gif", "image"))
                    fd = FormData()
                    fd.add_field("file", b"x", filename="a.exe")
                    self.assertEqual((await client.post("/api/alerts/upload", data=fd, headers=h)).status, 400)
                    r = await client.get("/alerts-media/Мем.gif")
                    self.assertEqual((r.status, await r.read()), (200, b"GIF89a"))
                    self.assertEqual((await client.get("/alerts-media/..%2Fconfig.toml")).status, 404)
                    # сохранение
                    r = await client.post("/api/alerts/save", headers=h, json={"alerts": [
                        {"name": "Мем", "triggers": "!мем", "media": "Мем.gif"}]})
                    saved = (await r.json())["alerts"]
                    self.assertEqual(load_config(cfgp)["alerts"], saved)
                    items[:] = saved
                    st = await (await client.get("/api/alerts")).json()
                    self.assertEqual((st["players"], [f["name"] for f in st["files"]]), (0, ["Мем.gif"]))
                    # источник в OBS регистрируется только со своей страницы
                    bad = await client.ws_connect("/ws", headers={"Origin": "https://evil.example"})
                    await bad.send_json({"type": "alerts_player"})
                    ws = await client.ws_connect("/ws", headers=h)
                    await ws.receive_json()  # hello
                    await ws.send_json({"type": "alerts_player"})
                    for _ in range(100):
                        if alerts.connected:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(len(alerts.players), 1)
                    r = await client.post("/api/alerts/test", headers=h, json={"id": saved[0]["id"]})
                    self.assertEqual((await r.json())["players"], 1)
                    while True:
                        m = await asyncio.wait_for(ws.receive_json(), 2)
                        if m["type"] == "alert":
                            break
                    self.assertEqual(m["media"], "/alerts-media/Мем.gif")
                    r = await client.post("/api/alerts/test", headers=h, json={"alert": {"name": "x"}})
                    self.assertEqual(r.status, 400)  # без файлов
                    # без панели (чужой Origin) сохранить нельзя
                    r = await client.post("/api/alerts/save", headers={"Origin": "https://evil.example"}, json={"alerts": []})
                    self.assertEqual(r.status, 403)
                    await ws.close(); await bad.close()
                    for _ in range(100):
                        if not alerts.connected:
                            break
                        await asyncio.sleep(0.01)
                    self.assertFalse(alerts.connected)

            with mock.patch("clipper.config._example_config", return_value=d / "нет.toml"):
                asyncio.run(go())


class RewardAlertTest(unittest.TestCase):
    def test_reward_fires_alert(self):
        from clipper.features import Features
        a, got = make(al.clean_alerts([{"name": "Бум", "sound": "b.mp3", "cooldown": 999}]))
        f = types.SimpleNamespace(app=types.SimpleNamespace(alerts=a), camfx=None, obs=None)
        asyncio.run(Features.reward_action(f, {"action": "alert", "target": " бум "}, "Боб"))
        asyncio.run(Features.reward_action(f, {"action": "alert", "target": "бум"}, "Ann"))  # награда — без кулдауна
        asyncio.run(Features.reward_action(f, {"action": "alert", "target": "нет такого"}, "Ann"))
        self.assertEqual(len([1 for t, _ in got if t == "alert"]), 2)


if __name__ == "__main__":
    unittest.main()
