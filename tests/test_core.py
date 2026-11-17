import tempfile
import unittest
from pathlib import Path

from clipper.app import CsvLog, TriggerMerger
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


class TestLoudness(unittest.TestCase):
    def test_spike_fires_once(self):
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.3)
        for _ in range(100):
            self.assertFalse(lt.feed(-35))
        fired = [lt.feed(-15) for _ in range(10)]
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
        self.assertEqual(match_command("ну бот давай клип а то уйдёт", "бот", cw, mw, 3),
                         "clip")  # с wake_word длина не ограничена

    def test_grammar(self):
        g = command_grammar({"grammar": ["клип", "Маркер"], "wake_word": "бот"})
        self.assertEqual(g, ["бот", "клип", "маркер", "[unk]"])
        self.assertIsNone(command_grammar({"grammar": [], "wake_word": ""}))


class TestLoudnessBaseline(unittest.TestCase):
    def test_frequent_shouting_keeps_baseline(self):
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.3)
        for _ in range(200):
            lt.feed(-35)
        fired = 0
        for _ in range(10):  # 3 с крика, 2 с речи, и так 10 раз
            fired += sum(lt.feed(-5) for _ in range(30))
            for _ in range(20):
                lt.feed(-35)
        self.assertAlmostEqual(lt.baseline(), -35, delta=0.5)
        self.assertEqual(fired, 10)  # каждый эпизод замечен

    def test_long_loud_becomes_new_normal(self):
        lt = LoudnessTracker(over_db=10, min_db=-30, min_seconds=0.3)
        for _ in range(200):
            lt.feed(-35)
        for _ in range(1200):  # 2 минуты громче на 15 dB
            lt.feed(-20)
        self.assertGreater(lt.baseline(), -25)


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
