"""Перезагрузка оверлеев программы в OBS при подключении."""
import asyncio
import types
import unittest

from clipper import app as app_mod
from clipper.bus import Bus
from clipper.obs import OBS, is_own_overlay


class FakeClient:
    def __init__(self, urls):
        self.urls, self.pressed = urls, []

    def get_input_list(self, kind=None):
        assert kind == "browser_source"
        return types.SimpleNamespace(inputs=[{"inputName": n} for n in self.urls])

    def get_input_settings(self, name):
        return types.SimpleNamespace(input_settings={"url": self.urls[name]})

    def press_input_properties_button(self, name, prop):
        self.pressed.append((name, prop))


class OverlayUrlTest(unittest.TestCase):
    def test_is_own_overlay(self):
        self.assertTrue(is_own_overlay("http://127.0.0.1:8765/overlay/brb#selive-notify-url=x", 8765))
        self.assertTrue(is_own_overlay("http://localhost:8765/overlay/watch?layer=bg", 8765))
        self.assertFalse(is_own_overlay("http://127.0.0.1:8766/overlay/brb", 8765))
        self.assertFalse(is_own_overlay("http://127.0.0.1:8765/api/status", 8765))
        self.assertFalse(is_own_overlay("https://widgets.streamelements.com/overlay/x", 8765))
        self.assertFalse(is_own_overlay("file:///E:/x/overlays/replay.html", 8765))
        self.assertFalse(is_own_overlay("", 8765))
        self.assertFalse(is_own_overlay("http://[bad", 8765))

    def test_refresh_only_own(self):
        o = OBS("h", 1, "")
        o._cl = FakeClient({"Игра фон": "http://127.0.0.1:8765/overlay/game?cam=1",
                            "Донат": "https://www.donationalerts.com/widget/alerts",
                            "Заглушка": "http://localhost:8765/overlay/cover"})
        self.assertEqual(o.refresh_overlays(8765), ["Игра фон", "Заглушка"])
        self.assertEqual(o._cl.pressed, [("Игра фон", "refreshnocache"), ("Заглушка", "refreshnocache")])


class OncePerConnectionTest(unittest.TestCase):
    def _app(self, port):
        bus = Bus()
        bus.overlay_port = port
        calls = []
        fake = types.SimpleNamespace(bus=bus, obs=types.SimpleNamespace(
            refresh_overlays=lambda p: calls.append(p) or ["x"]))
        return fake, bus, calls

    def test_refresh_marks_fresh(self):
        fake, bus, calls = self._app(8765)
        asyncio.run(app_mod.App._refresh_overlays(fake))
        self.assertEqual(calls, [8765])
        self.assertTrue(bus.overlays_fresh)

    def test_no_panel_no_refresh(self):
        fake, bus, calls = self._app(None)
        asyncio.run(app_mod.App._refresh_overlays(fake))
        self.assertEqual(calls, [])
        self.assertTrue(bus.overlays_fresh)


if __name__ == "__main__":
    unittest.main()
