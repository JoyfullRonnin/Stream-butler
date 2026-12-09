"""Чат-бот: команды, права, кулдауны, переменные, таймеры, события."""
import asyncio
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from clipper import bot as b
from clipper.chat import parse_line, parse_notice
from clipper.config import DEFAULTS, load_config, save_config
from clipper.events import ChatMessage


class FakeTw:
    def __init__(self, live=True):
        self.login, self.user_id = "streamer", "1"
        self.scopes = {b.FOLLOW_SCOPE}
        self.sent = []
        self.live = live

    async def send_chat(self, text):
        self.sent.append(text)
        return True

    async def stream_started_at(self):
        return datetime.now(timezone.utc) - timedelta(minutes=75) if self.live else None

    async def channel_info(self):
        return {"game_name": "Elden Ring", "title": "Умираем"}

    async def get_user(self, login):
        return {"id": "42", "display_name": login}

    async def followed_at(self, user_id):
        return datetime.now(timezone.utc) - timedelta(days=400) if user_id == "42" else None

    async def shoutout(self, to_id):
        self.shout = to_id
        return True


def make(cfg, live=True, twitch=True):
    app = types.SimpleNamespace(
        twitch=FakeTw(live) if twitch else None, cfg={"ui": {"lang": ""}},
        features=types.SimpleNamespace(deaths=types.SimpleNamespace(count=7),
                                       reward_action=mock.AsyncMock()))
    return b.Bot(app, lambda: cfg), app


def msg(text, user="vasya", role="", **kw):
    return ChatMessage(user=user, text=text, user_id=user + "_id", role=role, **kw)


def run(coro):
    return asyncio.run(coro)


async def chat(bot, m):
    t = bot.on_chat(m)
    if t:
        await t


class CleanTest(unittest.TestCase):
    def test_clean(self):
        out = b.clean_bot({"enabled": 1, "commands": [
            {"name": "ДС", "aliases": "!discord, дс, !ДИСКОРД", "who": "x", "cooldown": -3,
             "action": "rm -rf", "reply": "x" * 900},
            {"name": "!cam", "action": "cam_heli"},
            {"name": "  "}, "мусор"],
            "timers": [{"messages": "привет", "minutes": 0}],
            "events": {"bits": {"enabled": True, "min": 0}}})
        c = out["commands"]
        self.assertTrue(out["enabled"])
        self.assertEqual(len(c), 2)
        self.assertEqual(c[0]["name"], "!дс")
        self.assertEqual(c[0]["aliases"], ["!discord", "!дискорд"])
        self.assertEqual((c[0]["who"], c[0]["cooldown"], c[0]["action"]), ("all", 0, ""))
        self.assertEqual(len(c[0]["reply"]), 500)
        self.assertEqual(c[1]["action"], "cam_heli")
        self.assertEqual(out["timers"][0]["messages"], ["привет"])
        self.assertEqual(out["timers"][0]["minutes"], 1)
        self.assertEqual(out["events"]["bits"]["min"], 1)
        self.assertFalse(out["events"]["follow"]["enabled"])

    def test_defaults_and_roundtrip(self):
        self.assertFalse(DEFAULTS["bot"]["enabled"])
        self.assertIn("!uptime", [c["name"] for c in DEFAULTS["bot"]["commands"]])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            path.write_text("", "utf-8")
            bot = b.clean_bot({"enabled": True, "commands": [{"name": "!дс", "aliases": ["!discord"],
                                                               "reply": "Дискорд: {args}"}],
                               "timers": [{"messages": ["раз", "два"], "minutes": 10}]})
            save_config(path, {"bot": bot})
            got = load_config(path)["bot"]
        self.assertEqual(got, bot)


class RenderTest(unittest.TestCase):
    def test_render(self):
        self.assertEqual(b.render("{user} обнял {target} {нет}", {"user": "A", "target": "B"}), "A обнял B {нет}")
        for _ in range(30):
            self.assertIn(b.render("{random:2-3}", {}), ("2", "3"))
            self.assertTrue(1 <= int(b.render("{random}", {})) <= 100)
        self.assertEqual(b.used_vars("{a} {b:1} x"), {"a", "b"})

    def test_formats(self):
        self.assertEqual(b.fmt_uptime(3600 + 5 * 60), "1 ч 5 мин")
        self.assertEqual(b.fmt_uptime(None), "сейчас не идёт")
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(b.fmt_age(now - timedelta(days=365 + 35), now), "1 г. 1 мес. 5 дн.")


class CommandTest(unittest.TestCase):
    def cfg(self, **c):
        cmd = {"name": "!обнять", "aliases": ["!hug"], "reply": "{user} обнимает {target}! Всего: {count}", **c}
        return b.clean_bot({"enabled": True, "commands": [cmd]})

    def test_reply_alias_and_counter(self):
        cfg = self.cfg(cooldown=0)
        bot, app = make(cfg)
        async def go():
            await chat(bot, msg("!HUG @Петя"))
            await chat(bot, msg("!обнять"))
        run(go())
        self.assertEqual(app.twitch.sent, ["vasya обнимает Петя! Всего: 1", "vasya обнимает vasya! Всего: 2"])

    def test_disabled_bot_and_plain_text(self):
        cfg = self.cfg()
        cfg["enabled"] = False
        bot, app = make(cfg)
        self.assertIsNone(bot.on_chat(msg("!обнять")))
        cfg["enabled"] = True
        self.assertIsNone(bot.on_chat(msg("просто обнять")))

    def test_rights_and_cooldowns(self):
        bot, _ = make(self.cfg(who="mods", cooldown=30))
        c = bot.find("!обнять")
        self.assertFalse(bot.allowed(c, msg("!обнять", role="vip")))
        self.assertTrue(bot.allowed(c, msg("!обнять", role="moderator")))
        bot._last[c["id"]] = 1000
        self.assertFalse(bot.allowed(c, msg("!обнять", role="moderator"), now=1010))
        self.assertTrue(bot.allowed(c, msg("!обнять", role="broadcaster"), now=1010))
        self.assertTrue(bot.allowed(c, msg("!обнять", role="moderator"), now=1031))
        bot2, _ = make(self.cfg(cooldown=0, user_cooldown=60))
        c2 = bot2.find("!hug")
        bot2._last_user[(c2["id"], "vasya_id")] = 1000
        self.assertFalse(bot2.allowed(c2, msg("!hug"), now=1030))
        self.assertTrue(bot2.allowed(c2, msg("!hug", user="petya"), now=1030))

    def test_own_echo_ignored(self):
        bot, app = make(self.cfg(cooldown=0, reply="!обнять тебя"))
        async def go():
            await chat(bot, msg("!обнять"))
            # бот видит своё сообщение в чате: оно начинается с команды, но отвечать нельзя
            self.assertIsNone(bot.on_chat(msg("!обнять тебя", user="Streamer", role="broadcaster")))
            # то же, но написанное стримером руками позже, — это команда
            t = bot.on_chat(msg("!обнять тебя", user="Streamer", role="broadcaster"))
            self.assertIsNotNone(t)
            await t
        run(go())
        self.assertEqual(len(app.twitch.sent), 2)

    def test_live_only(self):
        bot, app = make(self.cfg(live_only=True), live=False)
        run(chat(bot, msg("!обнять")))
        self.assertEqual(app.twitch.sent, [])

    def test_variables(self):
        reply = "{uptime}|{game}|{title}|{followage}|{deaths}|{channel}"
        bot, app = make(b.clean_bot({"enabled": True, "commands": [{"name": "!инфо", "reply": reply}]}))
        run(chat(bot, msg("!инфо @друг")))
        self.assertEqual(app.twitch.sent, ["1 ч 15 мин|Elden Ring|Умираем|1 г. 1 мес. 5 дн.|7|streamer"])
        app.twitch.sent.clear()
        bot._last.clear()
        run(chat(bot, msg("!инфо")))  # сам зритель (vasya_id) не фоллоуит
        self.assertTrue(app.twitch.sent[0].endswith("|не фоллоуит|7|streamer"))

    def test_followage_without_scope(self):
        bot, app = make(b.clean_bot({"enabled": True, "commands": [{"name": "!f", "reply": "{followage}"}]}))
        app.twitch.scopes = set()
        run(chat(bot, msg("!f")))
        self.assertEqual(app.twitch.sent, ["нужен повторный вход в Twitch"])

    def test_actions(self):
        cfg = b.clean_bot({"enabled": True, "commands": [
            {"name": "!вертолёт", "action": "cam_heli", "reply": ""},
            {"name": "!so", "action": "shoutout", "who": "mods", "reply": "к {target}"}]})
        bot, app = make(cfg)
        run(chat(bot, msg("!вертолёт")))
        r = app.features.reward_action.call_args.args[0]
        self.assertEqual(r["action"], "cam_heli")
        self.assertEqual(app.twitch.sent, [])
        self.assertIsNone(bot.on_chat(msg("!so друг")))  # не модер
        run(chat(bot, msg("!so @друг", role="moderator")))
        self.assertEqual(app.twitch.shout, "42")
        self.assertEqual(app.twitch.sent, ["к друг"])

    def test_no_twitch(self):
        bot, _ = make(self.cfg(), twitch=False)
        self.assertFalse(run(bot.say("привет")))


class AccountTest(unittest.TestCase):
    def test_clean_account(self):
        self.assertEqual(b.clean_bot({})["account"], "own")
        self.assertEqual(b.clean_bot({"account": "bot"})["account"], "bot")
        self.assertEqual(b.clean_bot({"account": "чужой"})["account"], "own")

    def test_bot_account_sends_to_channel(self):
        cfg = b.clean_bot({"enabled": True, "account": "bot",
                           "commands": [{"name": "!дс", "reply": "дискорд", "cooldown": 0}]})
        bot, app = make(cfg)

        class BotApi:
            login, user_id = "streamer_bot", "99"
            sent = []
            async def send_chat(self, text, broadcaster_id=None):
                self.sent.append((text, broadcaster_id))
                return True
        api = BotApi()
        bot.bot_account = mock.AsyncMock(return_value=api)
        bot._bot_api = api
        async def go():
            await chat(bot, msg("!дс"))
            # эхо бот-аккаунта не считается командой
            self.assertIsNone(bot.on_chat(msg("дискорд", user="streamer_bot")))
        run(go())
        self.assertEqual(api.sent, [("дискорд", "1")])
        self.assertEqual(app.twitch.sent, [])

    def test_bot_account_missing_is_silent(self):
        cfg = b.clean_bot({"enabled": True, "account": "bot", "commands": [{"name": "!дс", "reply": "x"}]})
        bot, app = make(cfg)
        bot.bot_account = mock.AsyncMock(return_value=None)
        run(chat(bot, msg("!дс")))
        self.assertEqual(app.twitch.sent, [])  # от основного аккаунта молча не пишем

    def test_token_path(self):
        from clipper.twitch import bot_token_file
        self.assertEqual(Path(bot_token_file("d/twitch_tokens.json")), Path("d/twitch_bot_tokens.json"))


class TimerTest(unittest.TestCase):
    def test_timers(self):
        cfg = b.clean_bot({"enabled": True, "timers": [
            {"messages": ["раз", "два {channel}"], "minutes": 10, "min_messages": 2}]})
        bot, app = make(cfg)
        async def go():
            self.assertEqual(await bot.tick_timers(now=0), [])          # запомнили старт
            self.assertEqual(await bot.tick_timers(now=601), [])        # в чате тихо
            bot.chat_count += 2
            self.assertEqual(await bot.tick_timers(now=602), ["раз"])
            bot.chat_count += 5
            self.assertEqual(await bot.tick_timers(now=900), [])        # 10 минут не прошло
            self.assertEqual(await bot.tick_timers(now=1203), ["два streamer"])
            bot.chat_count += 5
            self.assertEqual(await bot.tick_timers(now=1900, live=False), [])  # только в эфире
        run(go())
        self.assertEqual(app.twitch.sent, ["раз", "два streamer"])


class EventTest(unittest.TestCase):
    def test_parse(self):
        m = parse_line("@badges=;bits=100;first-msg=1;display-name=Вася;user-id=5 "
                       ":vasya!vasya@vasya.tmi.twitch.tv PRIVMSG #ch :Cheer100 привет")
        self.assertEqual((m.bits, m.first), (100, True))
        n = parse_notice("@msg-id=resub;display-name=Петя;msg-param-cumulative-months=7;"
                         "msg-param-sub-plan=1000 :tmi.twitch.tv USERNOTICE #ch :ура")
        self.assertEqual((n["kind"], n["user"], n["months"], n["plan"]), ("resub", "Петя", 7, "1000"))
        self.assertIsNone(parse_notice(":x PRIVMSG #ch :hi"))

    def test_events(self):
        cfg = b.clean_bot({"enabled": True, "events": {
            "resub": {"enabled": True, "message": "{user} {months} мес, тир {tier}"},
            "gift": {"enabled": True, "message": "{user} дарит {count}"},
            "bits": {"enabled": True, "message": "{user} {bits}", "min": 50},
            "first": {"enabled": True, "message": "привет, {user}"},
            "follow": {"enabled": True, "message": "фоллоу {user}"}}})
        bot, app = make(cfg)
        async def go():
            bot.on_notice({"kind": "resub", "user": "Петя", "months": 7, "plan": "1000"})
            bot.on_notice({"kind": "submysterygift", "user": "Щедрый", "count": 5})
            bot.on_notice({"kind": "subgift", "user": "Щедрый", "community": True})  # часть подарка
            bot.on_chat(msg("cheer10 мало", bits=10))
            bot.on_chat(msg("cheer60 много", user="Богач", bits=60, first=True))
            bot.on_follow({"user_name": "Новый"})
            await asyncio.sleep(6)
        run(go())
        self.assertCountEqual(app.twitch.sent, ["Петя 7 мес, тир 1", "Щедрый дарит 5", "Богач 60",
                                                "привет, Богач", "фоллоу Новый"])


if __name__ == "__main__":
    unittest.main()
