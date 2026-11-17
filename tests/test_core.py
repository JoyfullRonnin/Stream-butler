import unittest

from clipper.audio import LoudnessTracker, match_command
from clipper.chat import parse_line
from clipper.config import DEFAULTS
from clipper.detector import MomentDetector, count_hype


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


class TestChat(unittest.TestCase):
    def test_privmsg(self):
        line = ("@badges=moderator/1;display-name=Vasya;mod=1 "
                ":vasya!vasya@vasya.tmi.twitch.tv PRIVMSG #chan :!clip вот это да")
        m = parse_line(line)
        self.assertEqual(m.user, "Vasya")
        self.assertEqual(m.text, "!clip вот это да")
        self.assertTrue(m.is_mod)

    def test_non_privmsg(self):
        self.assertIsNone(parse_line(":tmi.twitch.tv 001 justinfan1 :Welcome"))


if __name__ == "__main__":
    unittest.main()
