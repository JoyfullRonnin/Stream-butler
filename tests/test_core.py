import json
import tempfile
import unittest
from pathlib import Path

import httpx

from clipper.app import CsvLog, TriggerMerger, clip_targets
from clipper.config import load_config
from clipper.twitch import TwitchAPI
from clipper.audio import LoudnessTracker, command_grammar, match_command
from clipper.chat import parse_line
from clipper.config import DEFAULTS
from clipper.detector import MomentDetector, count_hype
from clipper.events import Trigger


class TestHype(unittest.TestCase):
    def test_emotes(self):
        hype = DEFAULTS["auto"]["hype_emotes"]
        self.assertEqual(count_hype("KEKW KEKW", hype), 1)
        self.assertEqual(count_hype("ОРУ, жесть", hype), 2)
        self.assertGreaterEqual(count_hype("АХАХАХАХ", hype), 1)
        self.assertEqual(count_hype("kekw", hype), 0)  # эмоуты чувствительны к регистру
        self.assertEqual(count_hype("привет всем", hype), 0)


class TestDetector(unittest.TestCase):
    def make(self):
        return MomentDetector(DEFAULTS["auto"])

    def test_quiet_chat_no_trigger(self):
        d = self.make()
        for i in range(300):  # 1 сообщение каждые 2 с
            d.add_chat("привет", t=1000 + i * 2)
        self.assertIsNone(d.check(now=1600))

    def test_spike_plus_loud_triggers(self):
        d = self.make()
        for i in range(150):
            d.add_chat("обычное сообщение", t=1000 + i * 2)
        for i in range(30):  # 30 сообщений за 10 секунд
            d.add_chat("KEKW ахахах", t=1300 + i / 3)
        d.add_loud(t=1308)
        trig = d.check(now=1310)
        self.assertIsNotNone(trig)
        self.assertEqual(trig.source, "auto")
        self.assertIsNone(d.check(now=1311))  # кулдаун

    def test_loud_alone_not_enough(self):
        d = self.make()
        d.add_loud(t=1000)
        self.assertIsNone(d.check(now=1001))


def talk(lt, phrases, speech_db=-30):
    """Речь как на стриме: фраза 2 с (громкость гуляет ±6 dB), пауза 4 с.
    Возвращает, сколько раз сработал «громкий момент»."""
    fired = 0
    for _ in range(phrases):
        for i in range(20):
            fired += lt.feed(speech_db + (-6, -3, 0, 3, 6)[i % 5])
        for _ in range(40):
            fired += lt.feed(-60)
    return fired


class TestLoudness(unittest.TestCase):
    def test_spike_fires_once(self):
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.6)
        self.assertEqual(talk(lt, 10), 0)
        fired = [lt.feed(-5) for _ in range(10)]
        self.assertEqual(fired.count(True), 1)


class TestVoice(unittest.TestCase):
    def test_commands(self):
        cw, mw = ["клип"], ["маркер", "метк"]
        self.assertEqual(match_command("о клипни это", "", cw, mw), "clip")
        self.assertEqual(match_command("поставь метку", "", cw, mw), "marker")
        self.assertIsNone(match_command("просто болтаю", "", cw, mw))
        self.assertIsNone(match_command("клип", "бот", cw, mw))
        self.assertEqual(match_command("бот клип", "бот", cw, mw), "clip")

    def test_long_phrase_ignored_without_wake_word(self):
        cw, mw = ["клип"], ["маркер", "метк"]
        self.assertIsNone(match_command("вчера смотрел клипы на ютубе", "", cw, mw, 3))
        self.assertEqual(match_command("клипни", "", cw, mw, 3), "clip")
        self.assertEqual(match_command("ну бот клип а то уйдёт", "бот", cw, mw, 3),
                         "clip")  # с wake_word длина фразы не ограничена

    def test_command_right_after_wake_word(self):
        cw, mw = ["клип"], ["маркер"]
        ww = "джарвис"
        self.assertEqual(match_command("джарвис клип", ww, cw, mw), "clip")
        self.assertEqual(match_command("джарвис маркер", ww, cw, mw), "marker")
        self.assertIsNone(match_command("джарвис [unk] клип", ww, cw, mw))
        self.assertIsNone(match_command("маркер", ww, cw, mw))
        self.assertIsNone(match_command("клип джарвис", ww, cw, mw))
        self.assertEqual(match_command("[unk] джарвис маркер [unk]", ww, cw, mw), "marker")

    def test_standalone_phrase(self):
        from clipper.audio import command_table, match_action
        table = command_table({"clip_words": ["клип"], "marker_words": ["маркер"]},
                              {"игра": "Игра"})
        ww = "джарвис"
        ok = lambda t: match_action(t, ww, table, standalone=True)
        self.assertEqual(ok("джарвис клип"), "clip")
        self.assertEqual(ok("[unk] джарвис игра"), "scene:Игра")  # один неразборчивый звук можно
        self.assertIsNone(ok("старт повтор игра джарвис клип"))  # посреди длинной фразы
        self.assertIsNone(ok("маркер джарвис клип"))
        self.assertIsNone(ok("[unk] джарвис клип [unk]"))
        self.assertIsNone(ok("клип джарвис"))
        # без standalone длинная фраза по-прежнему проходит
        self.assertEqual(match_action("маркер джарвис клип", ww, table), "clip")

    def test_verify_phrase(self):
        from clipper.audio import command_word, verify_phrase
        self.assertEqual(command_word("[unk] джарвис клип", "джарвис"), "клип")
        self.assertTrue(verify_phrase("джарвис клип", "джарвис", "клип"))
        self.assertTrue(verify_phrase("джервис клипа", "джарвис", "клип"))   # похоже — ок
        self.assertTrue(verify_phrase("ну джарвис перерыв", "джарвис", "перерыв"))
        # так свободное распознавание на самом деле слышит настоящее «джарвис повтор»
        self.assertTrue(verify_phrase("жадность повтор", "джарвис", "повтор"))
        self.assertTrue(verify_phrase("женой запись повтор", "джарвис", "повтор"))
        self.assertFalse(verify_phrase("сталкер парк", "джарвис", "маркер"))
        self.assertFalse(verify_phrase("сталкер парк", "джарвис", "маркер"))
        self.assertFalse(verify_phrase("ну давай играть", "джарвис", "игра"))  # нет активатора
        self.assertFalse(verify_phrase("джарвис давай", "джарвис", "клип"))   # нет команды
        self.assertFalse(verify_phrase("", "джарвис", "клип"))

    def test_scene_commands(self):
        from clipper.audio import command_table, match_action
        vc = {"clip_words": ["клип"], "marker_words": ["маркер"]}
        table = command_table(vc, {"игра": "Игра", "Перерыв": "BRB", "клип": "Не важно"})
        ww = "джарвис"
        self.assertEqual(match_action("джарвис игра", ww, table), "scene:Игра")
        self.assertEqual(match_action("джарвис перерыв", ww, table), "scene:BRB")
        self.assertEqual(match_action("джарвис клип", ww, table), "clip")  # клип важнее
        self.assertIsNone(match_action("игра", ww, table))
        g = command_grammar({"grammar": ["клип"], "wake_word": ww}, ["игра", "Перерыв"])
        self.assertEqual(g, ["джарвис", "клип", "игра", "перерыв", "[unk]"])

    def test_confidence(self):
        from clipper.audio import phrase_confidence
        res = {"text": "[unk] маркер", "result": [
            {"word": "[unk]", "conf": 0.3}, {"word": "маркер", "conf": 0.62}]}
        self.assertAlmostEqual(phrase_confidence(res), 0.62)
        self.assertIsNone(phrase_confidence({"text": "клип"}))

    def test_grammar(self):
        g = command_grammar({"grammar": ["клип", "Маркер"], "wake_word": "бот"})
        self.assertEqual(g, ["бот", "клип", "маркер", "[unk]"])
        self.assertIsNone(command_grammar({"grammar": [], "wake_word": ""}))


class TestBaselineIgnoresPauses(unittest.TestCase):
    def _talk(self, lt, phrases, speech_db, rng):
        """Фразы по ~2 с речи (с колебаниями громкости) и паузы по ~4 с."""
        fired = 0
        for _ in range(phrases):
            for _ in range(20):
                fired += lt.feed(speech_db + rng.uniform(-6, 6))
            for _ in range(40):
                fired += lt.feed(-60 + rng.uniform(-2, 2))
        return fired

    def test_normal_speech_with_pauses_is_not_loud(self):
        import random
        rng = random.Random(1)
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.6)
        self.assertEqual(self._talk(lt, 20, speech_db=-20, rng=rng), 0)
        self.assertGreater(lt.baseline(), -25)  # норма = речь, а не тишина

    def test_shout_after_speech_is_loud(self):
        import random
        rng = random.Random(2)
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.6)
        self._talk(lt, 10, speech_db=-25, rng=rng)
        self.assertTrue(any(lt.feed(-5) for _ in range(10)))

    def test_no_speech_yet_no_baseline(self):
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.6)
        for _ in range(100):
            lt.feed(-60)
        for _ in range(10):  # 1 секунда первой фразы
            self.assertFalse(lt.feed(-20))


class TestNoiseGate(unittest.TestCase):
    def test_mutes_pauses_keeps_speech(self):
        import numpy as np
        from clipper.audio import NoiseGate, rms_db
        rng = np.random.default_rng(0)
        noise = lambda: (rng.normal(0, 30, 1600)).astype(np.int16)    # ~ -60 dB
        voice = lambda: (rng.normal(0, 3000, 1600)).astype(np.int16)  # ~ -20 dB
        g = NoiseGate(open_db=8, hold_seconds=0.2)
        for _ in range(50):
            g.process(noise(), rms_db(noise()))
        out_noise = g.process(b := noise(), rms_db(b))
        self.assertLess(rms_db(out_noise), -90)  # шум в паузе заглушен

        # первый блок речи выходит с задержкой в 1 блок, но целиком
        first = voice()
        g.process(first, rms_db(first))
        second = voice()
        out = g.process(second, rms_db(second))
        self.assertTrue(np.array_equal(out, first))

    def test_lookahead_keeps_word_start(self):
        import numpy as np
        from clipper.audio import NoiseGate, rms_db
        g = NoiseGate(open_db=8)
        quiet = np.full(1600, 20, dtype=np.int16)
        for _ in range(50):
            g.process(quiet, rms_db(quiet))
        onset = np.full(1600, 40, dtype=np.int16)   # тихое начало слова, ниже порога
        word = np.full(1600, 3000, dtype=np.int16)
        g.process(onset, rms_db(onset))
        out = g.process(word, rms_db(word))
        self.assertTrue(np.array_equal(out, onset))  # начало не заглушено


class TestGain(unittest.TestCase):
    def test_gain_and_clipping(self):
        import numpy as np
        from clipper.audio import apply_gain, rms_db
        quiet = (np.sin(np.arange(1600) / 5) * 30).astype(np.int16)
        louder = apply_gain(quiet, 10 ** (30 / 20))
        self.assertAlmostEqual(rms_db(louder) - rms_db(quiet), 30, delta=0.5)
        loud = np.full(100, 20000, dtype=np.int16)
        self.assertEqual(int(apply_gain(loud, 10).max()), 32767)  # без переполнения
        self.assertIs(apply_gain(quiet, 1.0), quiet)


class TestLoudnessBaseline(unittest.TestCase):
    def test_frequent_shouting_keeps_baseline(self):
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.6)
        talk(lt, 10)
        base = lt.baseline()
        fired = 0
        for _ in range(10):  # секунда крика, потом обычная фраза, 10 раз подряд
            fired += sum(lt.feed(-5) for _ in range(10))
            fired += talk(lt, 1)
        self.assertAlmostEqual(lt.baseline(), base, delta=1)
        self.assertEqual(fired, 10)  # каждый крик замечен, обычная речь нет

    def test_louder_mic_becomes_new_normal(self):
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.6)
        talk(lt, 10, speech_db=-30)
        talk(lt, 40, speech_db=-12)  # подняли усиление на 18 dB
        self.assertGreater(lt.baseline(), -15)
        self.assertEqual(talk(lt, 10, speech_db=-12), 0)  # речь больше не «крик»


class TestMerger(unittest.TestCase):
    def test_duplicates(self):
        m = TriggerMerger(15)
        self.assertTrue(m.accept(Trigger("clip", "voice", "", at=100)))
        self.assertFalse(m.accept(Trigger("clip", "auto", "", at=105)))
        self.assertFalse(m.accept(Trigger("marker", "chat", "", at=110)))  # клип уже был
        self.assertTrue(m.accept(Trigger("clip", "auto", "", at=120)))
        self.assertTrue(m.accept(Trigger("marker", "chat", "", at=140)))
        self.assertFalse(m.accept(Trigger("marker", "chat", "", at=145)))

    def test_manual_clip_resets_auto_cooldown(self):
        d = MomentDetector(DEFAULTS["auto"])
        d.note_trigger(1000)
        d.add_loud(t=1001)
        d.w_loud = 5  # громкость одна пробивает порог
        self.assertIsNone(d.check(now=1002))  # кулдаун после ручного клипа
        d.add_loud(t=1049)
        self.assertIsNotNone(d.check(now=1050))


class TestClipTargets(unittest.TestCase):
    def test_defaults(self):
        tw = DEFAULTS["twitch"]
        self.assertEqual(clip_targets(tw, "voice"), {"twitch"})
        self.assertEqual(clip_targets(tw, "chat"), {"twitch"})
        self.assertEqual(clip_targets(tw, "auto"), {"obs"})

    def test_both_and_garbage(self):
        self.assertEqual(clip_targets({"clip_target": "Both"}, "voice"), {"twitch", "obs"})
        self.assertEqual(clip_targets({"clip_target": "youtube"}, "voice"), {"obs"})

    def test_legacy_create_clips(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.toml"
            p.write_text("[twitch]\ncreate_clips = true\n", "utf-8")
            self.assertEqual(load_config(p)["twitch"]["clip_target"], "both")
            p.write_text("[twitch]\nclip_target = \"obs\"\n", "utf-8")
            self.assertEqual(load_config(p)["twitch"]["clip_target"], "obs")


class TestTwitchClip(unittest.IsolatedAsyncioTestCase):
    async def test_create_and_confirm(self):
        calls = []

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append((req.method, dict(req.url.params)))
            if req.method == "POST":
                return httpx.Response(202, json={"data": [
                    {"id": "Slug", "edit_url": "https://twitch.tv/x/clip/Slug"}]})
            if len(calls) < 3:  # первый опрос: клип ещё не готов
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": [
                {"id": "Slug", "url": "https://clips.twitch.tv/Slug"}]})

        with tempfile.TemporaryDirectory() as tmp:
            api = TwitchAPI("cid", str(Path(tmp) / "t.json"))
            api.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            api.user_id = "42"
            clip = await api.create_clip(duration=99)
            self.assertEqual(clip["id"], "Slug")
            self.assertEqual(calls[0][1], {"broadcaster_id": "42", "duration": "60.0"})
            url = await api.wait_clip("Slug", timeout=5, every=0.01)
            self.assertEqual(url, "https://clips.twitch.tv/Slug")
            await api.close()

    async def _api(self, handler, tmp):
        api = TwitchAPI("cid", str(Path(tmp) / "t.json"))
        api.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        api.user_id = "42"
        return api

    async def test_send_chat(self):
        seen = []

        def handler(req):
            seen.append(json.loads(req.content))
            msg = seen[-1]["message"]
            sent = "bad" not in msg
            return httpx.Response(200, json={"data": [{
                "message_id": "m", "is_sent": sent,
                "drop_reason": None if sent else {"code": "x", "message": "AutoMod"}}]})

        with tempfile.TemporaryDirectory() as tmp:
            api = await self._api(handler, tmp)
            self.assertTrue(await api.send_chat("Клип: url"))
            self.assertEqual(seen[0], {"broadcaster_id": "42", "sender_id": "42",
                                       "message": "Клип: url"})
            self.assertFalse(await api.send_chat("bad"))
            await api.close()

    async def test_old_token_without_chat_scope_needs_relogin(self):
        def handler(req):
            if req.url.path.endswith("/validate"):
                return httpx.Response(200, json={
                    "user_id": "42", "login": "me",
                    "scopes": ["channel:manage:broadcast", "clips:edit"]})
            return httpx.Response(400)

        with tempfile.TemporaryDirectory() as tmp:
            api = await self._api(handler, tmp)
            api.auth.tokens = {"access_token": "old"}
            with self.assertRaises(Exception):
                await api.start(interactive=False)
            await api.close()

    async def test_not_live(self):
        def handler(req):
            return httpx.Response(404, json={"message": "must be broadcasting live"})

        with tempfile.TemporaryDirectory() as tmp:
            api = TwitchAPI("cid", str(Path(tmp) / "t.json"))
            api.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            api.user_id = "42"
            self.assertIsNone(await api.create_clip())
            await api.close()


class _FakeTwitch:
    def __init__(self, ok: bool):
        self.ok = ok
        self.chat: list[str] = []

    async def send_chat(self, message):
        self.chat.append(message)
        return True

    async def create_clip(self, duration=30, title=""):
        return {"id": "S", "edit_url": "edit"} if self.ok else None

    async def wait_clip(self, clip_id, timeout=60, every=2):
        return "https://clips.twitch.tv/S"

    async def create_marker(self, d):
        return 125

    async def stream_started_at(self):
        return None


class TestAppClipFlow(unittest.IsolatedAsyncioTestCase):
    async def run_clip(self, ok: bool, source="voice", **twitch):
        from clipper.app import App
        import copy
        cfg = copy.deepcopy(DEFAULTS)
        cfg["twitch"].update(twitch)
        cfg["feedback"]["sound"] = False
        cfg["obs"]["record_chapters"] = False
        with tempfile.TemporaryDirectory() as tmp:
            cfg["output"]["log_file"] = str(Path(tmp) / "m.csv")
            app = App(cfg)
            app.twitch = _FakeTwitch(ok)
            self.fake = app.twitch
            app.obs.record_timecode = lambda: None
            saved = []

            async def fake_save(trig, row, flash=True):
                saved.append(trig.source)
                row["replay_file"] = "file.mkv"
            app._save_replay = fake_save
            await app._handle_inner(Trigger("clip", source, "test"))
            rows = (Path(tmp) / "m.csv").read_text("utf-8-sig")
        return saved, rows

    async def test_twitch_ok_no_local(self):
        saved, rows = await self.run_clip(ok=True)
        self.assertEqual(saved, [])
        self.assertIn("https://clips.twitch.tv/S", rows)
        self.assertEqual(self.fake.chat, ["Клип: https://clips.twitch.tv/S"])

    async def test_chat_off_and_template_without_url(self):
        await self.run_clip(ok=True, post_clip_to_chat=False)
        self.assertEqual(self.fake.chat, [])
        await self.run_clip(ok=True, chat_message="Новый клип!")
        self.assertEqual(self.fake.chat, ["Новый клип! https://clips.twitch.tv/S"])

    async def test_no_chat_when_clip_failed(self):
        await self.run_clip(ok=False)
        self.assertEqual(self.fake.chat, [])

    async def test_twitch_fails_fallback(self):
        saved, _ = await self.run_clip(ok=False)
        self.assertEqual(saved, ["voice"])

    async def test_twitch_fails_no_fallback(self):
        saved, _ = await self.run_clip(ok=False, clip_fallback_to_obs=False)
        self.assertEqual(saved, [])

    async def test_auto_goes_local(self):
        saved, rows = await self.run_clip(ok=True, source="auto")
        self.assertEqual(saved, ["auto"])
        self.assertNotIn("clips.twitch.tv", rows)

    async def test_both(self):
        saved, rows = await self.run_clip(ok=True, clip_target="both")
        self.assertEqual(saved, ["voice"])
        self.assertIn("https://clips.twitch.tv/S", rows)


class TestSceneSwitch(unittest.TestCase):
    def test_set_scene_case_insensitive(self):
        from clipper.obs import OBS
        sent = []

        class FakeClient:
            def send(self, req, data=None, raw=False):
                sent.append((req, data))
                if req == "GetSceneList":
                    return {"scenes": [{"sceneName": "Игра"}, {"sceneName": "BRB"}]}

        o = OBS("x", 1, "")
        o._cl = FakeClient()
        self.assertEqual(o.set_scene("brb"), "BRB")
        self.assertEqual(sent[-1], ("SetCurrentProgramScene", {"sceneName": "BRB"}))
        with self.assertRaises(ValueError):
            o.set_scene("Конец")


class TestCsvLog(unittest.TestCase):
    def test_locked_file_keeps_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = CsvLog(Path(tmp) / "m.csv")
            calls = {"n": 0}
            real = log._write

            def flaky(rows, path):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise PermissionError("locked")
                real(rows, path)

            log._write = flaky
            log.add({"kind": "clip"})
            self.assertEqual(len(log.pending), 1)
            log.add({"kind": "marker"})
            self.assertEqual(log.pending, [])
            lines = (Path(tmp) / "m.csv").read_text("utf-8-sig").splitlines()
            self.assertEqual(len(lines), 3)  # заголовок + 2 строки


class TestChat(unittest.TestCase):
    def test_privmsg(self):
        line = ("@badges=moderator/1;display-name=Vasya;mod=1 "
                ":vasya!vasya@vasya.tmi.twitch.tv PRIVMSG #chan :!clip вот это да")
        m = parse_line(line)
        self.assertEqual(m.user, "Vasya")
        self.assertEqual(m.text, "!clip вот это да")
        self.assertTrue(m.is_mod)

    def test_me_action(self):
        line = ":vasya!vasya@vasya.tmi.twitch.tv PRIVMSG #chan :\x01ACTION !clip\x01"
        self.assertEqual(parse_line(line).text, "!clip")

    def test_non_privmsg(self):
        self.assertIsNone(parse_line(":tmi.twitch.tv 001 justinfan1 :Welcome"))


if __name__ == "__main__":
    unittest.main()
