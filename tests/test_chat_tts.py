"""Лента чата (разбор Twitch, смайлики, удаления) и озвучка сообщений."""
import asyncio
import copy
import io
import json
import tempfile
import threading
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
        app = types.SimpleNamespace(tts=types.SimpleNamespace(say=lambda u, t: got.append((u, t)) or t, pending=1))
        f = types.SimpleNamespace(app=app, camfx=None, obs=None)
        asyncio.run(Features.reward_action(f, {"action": "tts", "title": "Сказать голосом"}, "Боб", "привет"))
        self.assertEqual(got, [("Боб", "привет")])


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
