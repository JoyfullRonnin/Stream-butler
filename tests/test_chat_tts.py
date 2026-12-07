"""Лента чата (разбор Twitch, смайлики, удаления) и озвучка сообщений."""
import asyncio
import copy
import io
import json
import tempfile
import threading
import time
import types
import unittest
import wave
from pathlib import Path

import httpx

from clipper import tts
from clipper.bus import Bus
from clipper.chat import parse_clear, parse_emotes, parse_line
from clipper.chatfeed import fragments, removed, to_feed
from clipper.config import DEFAULTS, export_config, import_config
from clipper.ui.server import clean_changes, public_config

LINE = ("@badge-info=;badges=vip/1,subscriber/12;color=#0000FF;display-name=PixelFox;"
        "emotes=25:0-4,12-16;id=abc-1;mod=0;user-id=777 "
        ":pixelfox!pixelfox@pixelfox.tmi.twitch.tv PRIVMSG #chan :Kappa hello Kappa")


class ChatParseTest(unittest.TestCase):
    def test_privmsg_fields(self):
        m = parse_line(LINE)
        self.assertEqual((m.user, m.text, m.id, m.user_id, m.color, m.role, m.is_mod),
                         ("PixelFox", "Kappa hello Kappa", "abc-1", "777", "#0000FF", "vip", False))
        self.assertEqual([(a, b) for a, b, _ in m.emotes], [(0, 4), (12, 16)])
        self.assertIn("/v2/25/", m.emotes[0][2])

    def test_roles(self):
        mod = parse_line("@badges=moderator/1;display-name=Bob;mod=1 :bob!b@b PRIVMSG #c :hi")
        self.assertEqual((mod.role, mod.is_mod), ("moderator", True))
        owner = parse_line("@badges=broadcaster/1,subscriber/0;display-name=Me :me!m@m PRIVMSG #c :hi")
        self.assertEqual(owner.role, "broadcaster")
        self.assertEqual(parse_line(":x!x@x PRIVMSG #c :plain").role, "")

    def test_me_action(self):
        m = parse_line("@display-name=A :a!a@a PRIVMSG #c :\x01ACTION машет\x01")
        self.assertEqual(m.text, "машет")

    def test_emotes_bad_tag(self):
        self.assertEqual(parse_emotes(""), [])
        self.assertEqual(parse_emotes("25:x-y"), [])

    def test_clear(self):
        self.assertEqual(parse_clear("@target-msg-id=abc-1 :tmi.twitch.tv CLEARMSG #c :text"), {"id": "abc-1"})
        self.assertEqual(parse_clear("@target-user-id=777 :tmi.twitch.tv CLEARCHAT #c :pixelfox"),
                         {"user_id": "777", "user": "pixelfox"})
        self.assertEqual(parse_clear(":tmi.twitch.tv CLEARCHAT #c"), {"all": True})
        self.assertIsNone(parse_clear(LINE))


class FeedTest(unittest.TestCase):
    def test_fragments(self):
        parts = fragments("Kappa hello Kappa", [(0, 4, "u"), (12, 16, "u")])
        self.assertEqual(parts, [{"e": "u", "n": "Kappa"}, {"t": " hello "}, {"e": "u", "n": "Kappa"}])
        self.assertEqual(fragments("hi", [(5, 9, "u")]), [{"t": "hi"}])  # кривые позиции — текстом

    def test_removed(self):
        f = to_feed(parse_line(LINE))
        self.assertTrue(removed(f, {"platform": "twitch", "id": "abc-1"}))
        self.assertFalse(removed(f, {"platform": "twitch", "id": "zzz"}))
        self.assertTrue(removed(f, {"user_id": "777"}))
        self.assertTrue(removed(f, {"user": "PIXELFOX"}))
        self.assertTrue(removed(f, {"all": True}))
        self.assertFalse(removed(f, {"platform": "youtube", "all": True}))

    def test_bus_keeps_and_clears_history(self):
        bus = Bus()
        f = to_feed(parse_line(LINE))
        bus._fanout({"type": "chat", **f})
        bus._fanout({"type": "chat", **{**f, "id": "other", "user_id": "1", "user": "B"}})
        self.assertEqual(len(bus.chat), 2)
        bus._fanout({"type": "chat_clear", "platform": "twitch", "user_id": "777"})
        self.assertEqual([m["id"] for m in bus.chat], ["other"])
        self.assertEqual(len(bus.history), 0)  # чат не вытесняет лог


class TextTest(unittest.TestCase):
    def test_clean(self):
        cfg = {"filter_links": True, "max_chars": 200}
        self.assertEqual(tts.clean_text("смотри https://evil.com/x и ааааааа!!!!!!  тут", cfg), "смотри и ааа!!! тут")
        self.assertIsNone(tts.clean_text("   ", cfg))
        self.assertIsNone(tts.clean_text("ты дурак", {**cfg, "banned_words": ["Дурак"]}))
        self.assertEqual(tts.clean_text("слово " * 50, {"max_chars": 20}), "слово слово слово")
        self.assertIn("evil.com", tts.clean_text("evil.com", {"filter_links": False}))

    def test_phrase(self):
        self.assertEqual(tts.phrase("Боб", "привет", {"template": "{user} говорит: {text}"}), "Боб говорит: привет")
        self.assertEqual(tts.phrase("", "привет", {"template": "{user}: {text}"}), "привет")


def wav(seconds=0.05):
    return tts.pcm_to_wav(b"\x00\x00" * int(22050 * seconds), 22050)


class SpeakerTest(unittest.TestCase):
    def run_speaker(self, cfg, said, engine_wav=None):
        played = []

        def player(data, volume, stop):
            played.append((data, volume))

        sp = tts.Speaker(lambda: cfg, player=player)
        sp.synth = lambda text, c: engine_wav or wav()

        async def go():
            out = [sp.say(u, t) for u, t in said]
            while sp._worker and not sp._worker.done():
                await asyncio.sleep(0.01)
            return out
        return asyncio.run(go()), played

    def test_queue_plays_in_order(self):
        cfg = {**DEFAULTS["tts"]}
        out, played = self.run_speaker(cfg, [("A", "раз"), ("B", "два")])
        self.assertEqual(out, ["A говорит: раз", "B говорит: два"])
        self.assertEqual(len(played), 2)
        self.assertEqual(played[0][1], 100)

    def test_disabled_and_filtered(self):
        out, played = self.run_speaker({**DEFAULTS["tts"], "enabled": False}, [("A", "раз")])
        self.assertEqual((out, played), ([None], []))
        out, played = self.run_speaker({**DEFAULTS["tts"], "banned_words": ["раз"]}, [("A", "раз")])
        self.assertEqual((out, played), ([None], []))

    def test_skip_stops_playback(self):
        stop_seen = threading.Event()

        def player(data, volume, stop):
            stop.wait(2)
            if stop.is_set():
                stop_seen.set()

        sp = tts.Speaker(lambda: DEFAULTS["tts"], player=player)
        sp.synth = lambda text, c: wav()

        async def go():
            sp.say("A", "длинное сообщение")
            while sp.current is None:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            self.assertTrue(sp.skip())
            await sp._worker
        asyncio.run(go())
        self.assertTrue(stop_seen.is_set())
        self.assertFalse(sp.skip())  # нечего пропускать

    def test_windows_text_not_in_command(self):
        seen = {}

        def fake_run(args, **kw):
            seen["args"], seen["env"] = args, kw["env"]
            Path(kw["env"]["SB_TTS_OUT"]).write_bytes(wav())
            return types.SimpleNamespace(returncode=0, stderr=b"")

        orig = tts.subprocess.run
        tts.subprocess.run = fake_run
        try:
            evil = "'; Remove-Item C:\\ -Recurse; '"
            data = tts.synth_windows(evil, {"voice": "Microsoft Irina Desktop", "rate": 2})
        finally:
            tts.subprocess.run = orig
        self.assertNotIn(evil, " ".join(seen["args"]))
        self.assertEqual(seen["env"]["SB_TTS_VOICE"], "Microsoft Irina Desktop")
        self.assertTrue(data.startswith(b"RIFF"))


class OverlayOutputTest(unittest.TestCase):
    def test_plays_until_done(self):
        sent = []
        p = tts.OverlayPlayer(lambda t, **kw: sent.append((t, kw)))
        p.add("obs")
        stop = threading.Event()
        th = threading.Thread(target=p.play, args=(wav(1.0), 50, stop))
        th.start()
        while not any(t == "tts_play" for t, _ in sent):
            pass
        sid = sent[-1][1]["id"]
        self.assertEqual(sent[-1][1]["url"], f"/api/tts/audio/{sid}")
        data = p.audio[sid]
        with wave.open(io.BytesIO(data)) as w:
            self.assertEqual(w.getnframes(), 22050)
        p.done(sid)
        th.join(2)
        self.assertFalse(th.is_alive())
        self.assertEqual(p.audio, {})  # звук после проигрывания не хранится
        self.assertEqual(sent[0], ("tts_player", {"players": 1}))

    def test_skip_sends_stop_and_timeout(self):
        sent = []
        p = tts.OverlayPlayer(lambda t, **kw: sent.append(t))
        stop = threading.Event(); stop.set()
        p.play(wav(5), 100, stop)
        self.assertEqual(sent, ["tts_play", "tts_stop"])
        p.SLACK = 0.1  # источник молчит: ждём длительность звука с запасом
        t0 = time.monotonic()
        p.play(wav(0.1), 100, threading.Event())
        self.assertLess(time.monotonic() - t0, 1)

    def test_output_choice(self):
        cfg = {**DEFAULTS["tts"]}
        sp = tts.Speaker(lambda: cfg, player="device")
        self.assertEqual(sp.output(cfg), "device")
        cfg["output"] = "obs"
        self.assertEqual(sp.output(cfg), "device")  # источник не подключён — колонки
        sp.overlay.add("x")
        self.assertEqual(sp.output(cfg), sp.overlay.play)
        sp.overlay.remove("x")
        self.assertFalse(sp.overlay.connected)


class OverlayServerTest(unittest.TestCase):
    def test_ws_player_and_audio(self):
        from aiohttp.test_utils import TestClient, TestServer
        from clipper.ui.server import make_app
        sp = tts.Speaker(lambda: DEFAULTS["tts"])
        ctl = types.SimpleNamespace(bus=Bus(), tts=sp)

        async def go():
            ctl.bus.attach(asyncio.get_running_loop())
            async with TestClient(TestServer(make_app(ctl))) as client:
                r = await client.get("/overlay/tts")
                self.assertEqual(r.status, 200)
                origin = f"http://{client.host}:{client.port}"
                bad = await client.ws_connect("/ws", headers={"Origin": "https://evil.example"})
                await bad.send_json({"type": "tts_player"})
                ws = await client.ws_connect("/ws", headers={"Origin": origin})
                await ws.send_json({"type": "tts_player"})
                for _ in range(100):
                    if sp.overlay.connected:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(len(sp.overlay.players), 1)  # чужой сайт плеером не стал
                sp.overlay.audio["abc"] = b"RIFFdata"
                r = await client.get("/api/tts/audio/abc")
                self.assertEqual((r.status, await r.read()), (200, b"RIFFdata"))
                self.assertEqual((await client.get("/api/tts/audio/zzz")).status, 404)
                ev = sp.overlay._done["abc"] = threading.Event()
                await bad.send_json({"type": "tts_done", "id": "abc"})
                await ws.send_json({"type": "tts_done", "id": "abc"})
                for _ in range(100):
                    if ev.is_set():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(ev.is_set())
                await ws.close(); await bad.close()
                for _ in range(100):
                    if not sp.overlay.connected:
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(sp.overlay.connected)
        asyncio.run(go())


class FakeObs:
    """Сцены OBS для проверки раскладки: scenes = {сцена: [источники]},
    вложенная сцена — источник с именем другой сцены."""
    def __init__(self, scenes, inputs=None, canvas=(2560, 1440)):
        self.scenes = {k: list(v) for k, v in scenes.items()}
        self.inputs = dict(inputs or {})
        self.canvas, self.calls, self.n = canvas, [], 100

    def send(self, req, data=None, raw=False):
        self.calls.append((req, data))
        d = data or {}
        if req == "GetSceneList":
            return {"scenes": [{"sceneName": n} for n in reversed(list(self.scenes))]}
        if req == "GetInputList":
            return {"inputs": [{"inputName": n, "unversionedInputKind": k} for n, k in self.inputs.items()]}
        if req == "GetSceneItemList":
            return {"sceneItems": [{"sourceName": n, "sceneItemId": i,
                                    "sourceType": "OBS_SOURCE_TYPE_SCENE" if n in self.scenes else "OBS_SOURCE_TYPE_INPUT"}
                                   for i, n in enumerate(self.scenes[d["sceneName"]])]}
        if req == "GetSceneItemId":
            items = self.scenes[d["sceneName"]]
            if d["sourceName"] not in items:
                raise RuntimeError("нет")
            return {"sceneItemId": items.index(d["sourceName"])}
        if req == "RemoveSceneItem":
            self.scenes[d["sceneName"]].pop(d["sceneItemId"])
        if req == "CreateScene":
            self.scenes[d["sceneName"]] = []
        if req == "CreateInput":
            self.inputs[d["inputName"]] = d["inputKind"]
            self.scenes[d["sceneName"]].append(d["inputName"])
            return {"sceneItemId": len(self.scenes[d["sceneName"]]) - 1}
        if req == "CreateSceneItem":
            self.scenes[d["sceneName"]].append(d["sourceName"])
            return {"sceneItemId": len(self.scenes[d["sceneName"]]) - 1}
        if req == "GetVideoSettings":
            return {"baseWidth": self.canvas[0], "baseHeight": self.canvas[1]}
        return {}


def fake_obs(fake):
    from clipper.obs import OBS
    obs = OBS("h", 1, "")
    obs._cl = fake
    return obs


class ObsSourceTest(unittest.TestCase):
    TTS = "Stream Butler TTS"

    def test_added_to_every_scene(self):
        fake = FakeObs({"Игра": [self.TTS], "Перерыв": []}, {self.TTS: "browser_source"})
        res = fake_obs(fake).ensure_audio_source(self.TTS, "http://127.0.0.1:8765/overlay/tts")
        self.assertEqual(res["scenes"], ["Перерыв"])
        self.assertFalse(res["created"])
        settings = next(d for r, d in fake.calls if r == "SetInputSettings")["inputSettings"]
        self.assertTrue(settings["reroute_audio"])
        self.assertEqual(settings["width"], 64)
        self.assertEqual(fake.scenes, {"Игра": [self.TTS], "Перерыв": [self.TTS]})

        fake = FakeObs({"A": []}, {self.TTS: "image_source"})
        with self.assertRaises(ValueError):
            fake_obs(fake).ensure_audio_source(self.TTS, "u")

    def test_nested_scene_is_respected(self):
        # раскладка стримера: озвучка в сцене «Уведомления», та — во всех сценах
        fake = FakeObs({"Уведомления": [self.TTS], "Игра": ["Камера", "Уведомления"],
                        "Перерыв": ["Уведомления"]}, {self.TTS: "browser_source", "Камера": "dshow_input"})
        before = copy.deepcopy(fake.scenes)
        res = fake_obs(fake).ensure_browser_source(self.TTS, "u")
        self.assertEqual(res["scenes"], [])
        self.assertEqual(fake.scenes, before)
        # алерты в «каждую сцену»: только в верхние, а не в «Уведомления» и не дважды
        res = fake_obs(fake).ensure_browser_source("Stream Butler Alerts", "u", full=True)
        self.assertTrue(res["created"])
        self.assertEqual(sorted(res["scenes"]), ["Игра", "Перерыв"])
        settings = next(d for r, d in fake.calls if r == "CreateInput")["inputSettings"]
        self.assertEqual((settings["width"], settings["height"]), (2560, 1440))

    def test_own_scene(self):
        fake = FakeObs({"Игра": [self.TTS], "Перерыв": [self.TTS]}, {self.TTS: "browser_source"})
        obs = fake_obs(fake)
        res = obs.ensure_browser_source(self.TTS, "u", place="scene", own_scene="Stream Butler")
        self.assertEqual(res["own_scene"], "Stream Butler")
        self.assertEqual(sorted(res["removed"]), ["Игра", "Перерыв"])
        self.assertEqual(sorted(res["nested"]), ["Игра", "Перерыв"])
        self.assertEqual(fake.scenes, {"Игра": ["Stream Butler"], "Перерыв": ["Stream Butler"],
                                       "Stream Butler": [self.TTS]})
        # второй источник в ту же сцену: сцена второй раз не вкладывается
        res = obs.ensure_browser_source("Stream Butler Alerts", "u", True, "scene", "Stream Butler")
        self.assertEqual(res["nested"], [])
        self.assertEqual(fake.scenes["Stream Butler"], [self.TTS, "Stream Butler Alerts"])

    def test_existing_scene_without_nesting(self):
        fake = FakeObs({"Уведомления": [], "Игра": []}, {})
        res = fake_obs(fake).ensure_browser_source("Stream Butler Alerts", "u", True, "scene",
                                                   "Уведомления", everywhere=False)
        self.assertEqual(res["nested"], [])
        self.assertEqual(fake.scenes, {"Уведомления": ["Stream Butler Alerts"], "Игра": []})
        self.assertNotIn("CreateScene", [r for r, _ in fake.calls])


class ElevenTest(unittest.TestCase):
    def test_synth_and_voices(self):
        calls = []

        def handler(request):
            calls.append(request)
            if request.url.path.endswith("/voices"):
                return httpx.Response(200, json={"voices": [{"voice_id": "v2", "name": "Bella"}, {"voice_id": "v1", "name": "adam"}]})
            return httpx.Response(200, content=b"\x01\x00" * 100)

        http = httpx.Client(transport=httpx.MockTransport(handler))
        self.assertEqual([v["id"] for v in tts.eleven_voices(http, "k")], ["v1", "v2"])
        data = tts.synth_eleven(http, "привет", {"elevenlabs_key": "k", "elevenlabs_voice": "v1"})
        req = calls[-1]
        self.assertEqual(req.headers["xi-api-key"], "k")
        self.assertEqual(req.url.params["output_format"], "pcm_22050")
        self.assertEqual(json.loads(req.content)["model_id"], "eleven_flash_v2_5")
        with wave.open(io.BytesIO(data)) as w:
            self.assertEqual((w.getframerate(), w.getnframes()), (22050, 100))

    def test_error_falls_back_to_windows(self):
        http = httpx.Client(transport=httpx.MockTransport(
            lambda r: httpx.Response(401, json={"detail": {"status": "quota_exceeded", "message": "quota exceeded"}})))
        with self.assertRaises(tts.TtsError) as cm:
            tts.synth_eleven(http, "x", {"elevenlabs_key": "k", "elevenlabs_voice": "v"})
        self.assertIn("quota exceeded", str(cm.exception))
        sp = tts.Speaker(lambda: {}, http=http)
        orig = tts.synth_windows
        tts.synth_windows = lambda text, cfg: b"WIN"
        try:
            self.assertEqual(sp.synth("x", {"engine": "elevenlabs", "elevenlabs_key": "k", "elevenlabs_voice": "v"}), b"WIN")
        finally:
            tts.synth_windows = orig


class RewardTest(unittest.TestCase):
    def test_tts_reward_reads_user_input(self):
        from clipper.features import Features
        got = []
        app = types.SimpleNamespace(tts=types.SimpleNamespace(
            say=lambda u, t, **kw: got.append((u, t, kw)) or t, pending=1))
        f = types.SimpleNamespace(app=app, camfx=None, obs=None)
        asyncio.run(Features.reward_action(f, {"action": "tts", "title": "Сказать голосом"}, "Боб", "привет", "42"))
        asyncio.run(Features.reward_action(f, {"action": "tts", "target": " бурундук "}, "Боб", "пи", "42"))
        self.assertEqual(got, [("Боб", "привет", {"user_id": "42", "voice": ""}),
                               ("Боб", "пи", {"user_id": "42", "voice": "бурундук"})])


class VoicesTest(unittest.TestCase):
    def cfg(self, **kw):
        return {**copy.deepcopy(DEFAULTS["tts"]), **kw}

    def test_presets(self):
        cfg = self.cfg()
        self.assertEqual(tts.find_preset(cfg, "  ДМИТРИЙ ")["voice"], "ru-RU-DmitryNeural")
        self.assertIsNone(tts.find_preset(cfg, ""))
        edge = tts.preset_cfg({**cfg, "voice": "Microsoft Irina Desktop", "rate": 3}, tts.find_preset(cfg, "бурундук"))
        self.assertEqual((edge["engine"], edge["edge_voice"], edge["speed"], edge["pitch"], edge["rate"]),
                         ("edge", "ru-RU-SvetlanaNeural", 25, 50, 0))
        self.assertEqual(edge["base"], {"voice": "Microsoft Irina Desktop", "rate": 3})  # запасной голос
        win = tts.preset_cfg(cfg, {"name": "п", "engine": "windows", "voice": "onecore:Microsoft Pavel", "pitch": 999})
        self.assertEqual((win["engine"], win["voice"], win["pitch"]), ("windows", "onecore:Microsoft Pavel", 50))
        self.assertIs(tts.preset_cfg(cfg, None), cfg)

    def test_clean_presets(self):
        out = tts.clean_presets([{"name": " Бас  ", "engine": "x", "speed": "-80", "pitch": "7"},
                                 {"name": "бас", "engine": "windows"}, {"name": ""}, {"name": "сброс"}, "мусор"])
        self.assertEqual(out, [{"name": "Бас", "engine": "edge", "voice": "", "speed": -50, "pitch": 7}])

    def test_viewer_choice_saved(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "tts_voices.json"
            v = tts.ViewerVoices(path)
            v.set("", "Bob", "эмма")           # без id — по нику
            v.set("42", "Bob", "дмитрий")      # с id — запись по нику заменяется
            again = tts.ViewerVoices(path)
            self.assertEqual(again.get("42", "bob"), "дмитрий")
            self.assertEqual(again.data, {"twitch:42": "дмитрий"})
            again.set("42", "Bob", None)
            self.assertIsNone(tts.ViewerVoices(path).get("42", "Bob"))

    def test_voice_command(self):
        cfg = self.cfg()
        sp = tts.Speaker(lambda: cfg)
        listing = sp.voice_command("42", "Bob", "")
        self.assertIn("светлана", listing)
        self.assertIn("Сейчас: обычный", listing)
        self.assertIsNone(sp.voice_command("42", "Bob", " "))  # список не чаще раза в 15 секунд
        self.assertEqual(sp.voice_command("42", "Bob", "Дмитрий"), "@Bob теперь твой голос: дмитрий")
        self.assertEqual(sp.choices.get("42", "Bob"), "дмитрий")
        self.assertIn("такого голоса нет", sp.voice_command("42", "Bob", "кот"))
        self.assertIn("сброшен", sp.voice_command("42", "Bob", "сброс"))
        self.assertIsNone(sp.choices.get("42", "Bob"))
        cfg["voice_choice"] = False
        self.assertIsNone(sp.voice_command("42", "Bob", "дмитрий"))

    def test_say_uses_viewer_and_reward_voice(self):
        cfg = self.cfg()
        seen = []
        sp = tts.Speaker(lambda: cfg, player=lambda data, volume, stop: None)
        sp.synth = lambda text, c: seen.append((c["engine"], c.get("edge_voice"), c.get("pitch"))) or wav()
        sp.choices.set("42", "Bob", "дмитрий")

        async def go():
            sp.say("Bob", "раз", user_id="42")
            sp.say("Bob", "два", user_id="42", voice="бурундук")
            sp.say("Ann", "три", user_id="7")
            while sp._worker and not sp._worker.done():
                await asyncio.sleep(0.01)
        asyncio.run(go())
        self.assertEqual(seen, [("edge", "ru-RU-DmitryNeural", 0), ("edge", "ru-RU-SvetlanaNeural", 50),
                                ("windows", "ru-RU-SvetlanaNeural", None)])

    def test_fallback_to_windows(self):
        calls = []
        orig_e, orig_w = tts.synth_edge, tts.synth_windows
        tts.synth_edge = lambda text, cfg: (_ for _ in ()).throw(tts.TtsError("нет сети"))
        tts.synth_windows = lambda text, cfg: calls.append(cfg) or b"WIN"
        try:
            sp = tts.Speaker(lambda: {})
            base = {"engine": "windows", "voice": "Microsoft Irina Desktop", "rate": 2}
            c = tts.preset_cfg(base, {"name": "д", "engine": "edge", "voice": "ru-RU-DmitryNeural", "pitch": 20})
            self.assertEqual(sp.synth("x", c), b"WIN")
            self.assertEqual(calls[-1], {"voice": "Microsoft Irina Desktop", "rate": 2})  # без высоты персонажа
        finally:
            tts.synth_edge, tts.synth_windows = orig_e, orig_w

    def test_edge_pause_after_failure(self):
        import sys
        tries = []

        class Communicate:
            def __init__(self, text, voice, rate, pitch):
                tries.append((voice, rate, pitch))

            async def stream(self):
                raise ConnectionError("closed")
                yield  # noqa

        sys.modules["edge_tts"] = types.SimpleNamespace(Communicate=Communicate)
        tts._edge_down.clear()
        try:
            cfg = {"edge_voice": "ru-RU-DmitryNeural", "speed": 10, "pitch": -20, "rate": 1}
            with self.assertRaises(tts.TtsError):
                tts.synth_edge("x", cfg)
            self.assertEqual(tries, [("ru-RU-DmitryNeural", "+20%", "-30Hz")])
            with self.assertRaises(tts.TtsError) as cm:  # второй раз сервис даже не трогаем
                tts.synth_edge("x", cfg)
            self.assertIn("недавно", str(cm.exception))
            self.assertEqual(len(tries), 1)
        finally:
            del sys.modules["edge_tts"]
            tts._edge_down.clear()

    def test_ssml_and_onecore(self):
        x = tts.ssml("<b> & </b>", 20, -10)
        self.assertIn("&lt;b&gt; &amp; &lt;/b&gt;", x)
        self.assertIn('<prosody rate="+20%" pitch="-10%">', x)
        self.assertNotIn("prosody", tts.ssml("hi"))
        seen = {}

        def fake_run(args, **kw):
            seen["script"], seen["env"] = args[-1], kw["env"]
            seen["text"] = Path(kw["env"]["SB_TTS_IN"]).read_text("utf-8")
            Path(kw["env"]["SB_TTS_OUT"]).write_bytes(wav())
            return types.SimpleNamespace(returncode=0, stderr=b"")

        orig = tts.subprocess.run
        tts.subprocess.run = fake_run
        try:
            tts.synth_windows("привет", {"voice": "onecore:Microsoft Pavel", "rate": 2, "pitch": -30})
            self.assertIs(seen["script"], tts.PS_SPEAK_ONECORE)
            self.assertEqual(seen["env"]["SB_TTS_VOICE"], "Microsoft Pavel")
            self.assertIn('rate="+20%" pitch="-30%"', seen["text"])
            tts.synth_windows("привет", {"voice": "Microsoft Irina Desktop", "rate": 2})
            self.assertIs(seen["script"], tts.PS_SPEAK)
            self.assertEqual((seen["env"]["SB_TTS_SSML"], seen["env"]["SB_TTS_RATE"], seen["text"]), ("0", "2", "привет"))
        finally:
            tts.subprocess.run = orig

    def test_windows_voices_parse(self):
        out = "sapi|Microsoft Irina Desktop|ru-RU\r\nonecore|Microsoft Pavel|ru-RU\r\nмусор\r\n".encode("utf-8")
        orig = tts.subprocess.run
        tts.subprocess.run = lambda *a, **kw: types.SimpleNamespace(stdout=out)
        try:
            v = tts.windows_voices()
        finally:
            tts.subprocess.run = orig
        self.assertEqual([(x["id"], x["api"]) for x in v],
                         [("Microsoft Irina Desktop", "sapi"), ("onecore:Microsoft Pavel", "onecore")])

    def test_presets_saved_in_config(self):
        from clipper.config import load_config, save_config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('[tts]\nvolume = 80\n', "utf-8")
            save_config(p, {"tts": {"presets": tts.clean_presets([{"name": "Бас", "engine": "edge",
                                                                   "voice": "ru-RU-DmitryNeural", "pitch": -40}])}})
            save_config(p, {"tts": {"voice_command": "!voice"}})  # ключ после списка не должен в него попасть
            cfg = load_config(p)["tts"]
            self.assertEqual(cfg["presets"], [{"name": "Бас", "engine": "edge", "voice": "ru-RU-DmitryNeural",
                                               "speed": 0, "pitch": -40}])
            self.assertEqual((cfg["voice_command"], cfg["volume"]), ("!voice", 80))


class SecretTest(unittest.TestCase):
    def test_key_hidden_everywhere(self):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["tts"]["elevenlabs_key"] = "sk_secret"
        pub = public_config(cfg)
        self.assertNotIn("sk_secret", json.dumps(pub))
        self.assertTrue(pub["tts"]["has_elevenlabs_key"])
        self.assertEqual(clean_changes({"tts": {"elevenlabs_key": "", "has_elevenlabs_key": True}}), {})
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('[tts]\nelevenlabs_key = "sk_secret"\nengine = "elevenlabs"\n', "utf-8")
            text = export_config(p)
            self.assertNotIn("sk_secret", text)
            import_config(p, text)
            self.assertIn("sk_secret", p.read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
