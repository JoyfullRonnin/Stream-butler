import unittest
from types import SimpleNamespace

from clipper.multichat import (_Seen, _yt_continuation, _yt_live_video, nick_color, tiktok_message,
                               tiktok_user, youtube_message, youtube_target)


class TargetTest(unittest.TestCase):
    def test_youtube(self):
        self.assertEqual(youtube_target("@nedomeaso"), ("channel", "@nedomeaso"))
        self.assertEqual(youtube_target("nedomeaso"), ("channel", "@nedomeaso"))
        self.assertEqual(youtube_target("https://www.youtube.com/@nedomeaso/streams"), ("channel", "@nedomeaso"))
        self.assertEqual(youtube_target("https://youtube.com/channel/UCabcdefghijklmnopqrstuv"),
                         ("channel", "channel/UCabcdefghijklmnopqrstuv"))
        self.assertEqual(youtube_target("https://www.youtube.com/watch?v=4t4AQ15yj1M&t=3"), ("video", "4t4AQ15yj1M"))
        self.assertEqual(youtube_target("https://youtu.be/4t4AQ15yj1M"), ("video", "4t4AQ15yj1M"))
        self.assertEqual(youtube_target("https://www.youtube.com/live/4t4AQ15yj1M?si=x"), ("video", "4t4AQ15yj1M"))
        self.assertIsNone(youtube_target(""))
        self.assertIsNone(youtube_target("что-то с пробелами"))

    def test_tiktok(self):
        self.assertEqual(tiktok_user("@nick.name"), "nick.name")
        self.assertEqual(tiktok_user("https://www.tiktok.com/@nick_1/live"), "nick_1")
        self.assertEqual(tiktok_user(" nick "), "nick")
        self.assertEqual(tiktok_user("@NedomeasoManhwa"), "nedomeasomanhwa")
        self.assertEqual(tiktok_user("tiktok.com/@Nick_1"), "nick_1")


class YouTubeTest(unittest.TestCase):
    def test_live_video(self):
        html = '<link rel="canonical" href="https://www.youtube.com/watch?v=4t4AQ15yj1M">..."isLiveNow":true'
        self.assertEqual(_yt_live_video(html), "4t4AQ15yj1M")
        self.assertIsNone(_yt_live_video(html.replace('"isLiveNow":true', "")))

    def test_continuation(self):
        self.assertEqual(_yt_continuation([{"timedContinuationData": {"continuation": "abc", "timeoutMs": 5000}}]),
                         ("abc", 5000))
        self.assertIsNone(_yt_continuation([]))

    def test_text_with_emoji_and_role(self):
        item = {"liveChatTextMessageRenderer": {
            "id": "m1", "authorName": {"simpleText": "@viewer"}, "authorExternalChannelId": "UCx",
            "authorBadges": [{"liveChatAuthorBadgeRenderer": {"icon": {"iconType": "MODERATOR"}}}],
            "message": {"runs": [
                {"text": "привет "},
                {"emoji": {"emojiId": "UCx/abc", "shortcuts": [":wave:"], "isCustomEmoji": True,
                           "image": {"thumbnails": [{"url": "s"}, {"url": "https://yt3/e.png"}]}}},
                {"text": " и "},
                {"emoji": {"emojiId": "😀", "shortcuts": [":grin:"]}},
            ]}}}
        m = youtube_message(item)
        self.assertEqual((m.platform, m.user, m.id, m.user_id, m.role), ("youtube", "viewer", "m1", "UCx", "moderator"))
        self.assertTrue(m.is_mod)
        self.assertEqual(m.text, "привет :wave: и 😀")
        self.assertEqual(m.emotes, [(7, 12, "https://yt3/e.png")])
        self.assertEqual(m.text[7:13], ":wave:")
        self.assertEqual(m.color, nick_color("UCx"))

    def test_superchat_and_member(self):
        item = {"liveChatPaidMessageRenderer": {
            "id": "p1", "authorName": {"simpleText": "@rich"}, "purchaseAmountText": {"simpleText": "100 ₽"},
            "authorBadges": [{"liveChatAuthorBadgeRenderer": {"customThumbnail": {"thumbnails": []}}}],
            "message": {"runs": [{"text": "держи"}]}}}
        m = youtube_message(item)
        self.assertEqual(m.text, "💰 100 ₽ держи")
        self.assertEqual(m.role, "subscriber")

    def test_skips_other_items(self):
        self.assertIsNone(youtube_message({"liveChatViewerEngagementMessageRenderer": {}}))
        self.assertIsNone(youtube_message({"liveChatTextMessageRenderer": {
            "authorName": {"simpleText": "x"}, "message": {"runs": []}}}))


class TikTokTest(unittest.TestCase):
    def ev(self, login, nick="Ник", mod=False, text="привет"):
        user = SimpleNamespace(unique_id=login, nickname=nick, id=42, is_moderator=mod)
        return SimpleNamespace(content=text, user=user, common=SimpleNamespace(msg_id=777))

    def test_message(self):
        m = tiktok_message(self.ev("someone"), "streamer")
        self.assertEqual((m.platform, m.user, m.text, m.id, m.user_id, m.role),
                         ("tiktok", "Ник", "привет", "777", "42", ""))
        self.assertEqual(tiktok_message(self.ev("Streamer"), "streamer").role, "broadcaster")
        self.assertEqual(tiktok_message(self.ev("m", mod=True), "streamer").role, "moderator")
        self.assertIsNone(tiktok_message(self.ev("x", text="  "), "streamer"))


class SeenTest(unittest.TestCase):
    def test_dedupe_and_limit(self):
        s = _Seen(2)
        self.assertTrue(s.add("a"))
        self.assertFalse(s.add("a"))
        s.add("b"); s.add("c")
        self.assertTrue(s.add("a"))   # вытеснено
        self.assertTrue(s.add(""))    # без id не склеиваем


if __name__ == "__main__":
    unittest.main()
