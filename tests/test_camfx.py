"""Эффекты камеры: центр элемента, возврат на место, очередь, фильтры, награды."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path

from clipper import camfx
from clipper.camfx import CameraFX, item_center

# как камера реально стоит в сценах (зеркало через отрицательный масштаб)
CHAT_CAM = {"alignment": 5, "positionX": 2560.0, "positionY": 0.0, "rotation": 0.0,
            "scaleX": -1.3333, "scaleY": 1.3333, "sourceWidth": 1920.0, "sourceHeight": 1080.0,
            "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0,
            "boundsType": "OBS_BOUNDS_NONE", "boundsWidth": 0.0, "boundsHeight": 0.0,
            "boundsAlignment": 0, "width": -2560.0, "height": 1440.0}
GAME_CAM = {**CHAT_CAM, "positionX": 2560.0, "positionY": 345.0, "scaleX": -0.4244,
            "scaleY": 0.4244, "cropLeft": 300, "cropTop": 60}


class FakeOBS:
    def __init__(self, transform):
        self.tr = copy.deepcopy(transform)
        self.calls = []
        self.filters = {}

    def _raw(self, req, data=None):
        self.calls.append((req, data))
        if req == "GetCurrentProgramScene":
            return {"currentProgramSceneName": "Игра"}
        if req == "GetSceneItemList":
            # как «Игра»: камера уже выше захвата игры, слой менять не нужно
            return {"sceneItems": [{"sourceName": "Захват игры", "sceneItemId": 1, "sceneItemIndex": 0,
                                    "inputKind": "game_capture", "sceneItemEnabled": True},
                                   {"sourceName": "Камера клон", "sceneItemId": 7, "sceneItemIndex": 1,
                                    "inputKind": "source-clone", "sceneItemEnabled": True}]}
        if req == "GetSceneItemTransform":
            return {"sceneItemTransform": copy.deepcopy(self.tr)}
        if req == "SetSceneItemTransform":
            t = data["sceneItemTransform"]
            # как настоящий OBS: рамка меньше 1 пикселя — ошибка 402
            for k in ("boundsWidth", "boundsHeight"):
                if k in t and t[k] < 1:
                    raise RuntimeError(f"code 402: `{k}` is below the minimum of `1.000000`")
            self.tr.update(t)
            return {}
        if req == "GetVideoSettings":
            return {"baseWidth": 2560, "baseHeight": 1440}
        if req == "GetSourceFilterList":
            return {"filters": [{"filterName": n} for n in self.filters]}
        if req == "CreateSourceFilter":
            self.filters[data["filterName"]] = {"enabled": True, **data}
            return {}
        if req == "SetSourceFilterEnabled":
            self.filters[data["filterName"]]["enabled"] = data["filterEnabled"]
            return {}
        return {}


class TestCenter(unittest.TestCase):
    def test_mirrored_fullscreen_camera(self):
        cx, cy, w, h = item_center(CHAT_CAM)
        self.assertAlmostEqual(cx, 1280, delta=1)
        self.assertAlmostEqual(cy, 720, delta=1)
        self.assertAlmostEqual(w, 2560, delta=1)

    def test_cropped_corner_camera(self):
        cx, cy, w, h = item_center(GAME_CAM)
        self.assertAlmostEqual(w, (1920 - 300) * 0.4244, delta=1)
        self.assertLess(cx, 2560)          # левее правого края
        self.assertGreater(cx, 2560 - w)   # но правее своей левой границы


class TestEffects(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._fps = camfx.FPS
        camfx.FPS = 200  # ускоряем анимации в тестах

    def tearDown(self):
        camfx.FPS = self._fps

    async def run_fx(self, effect, seconds=1.0, transform=GAME_CAM):
        obs = FakeOBS(transform)
        fx = CameraFX(obs, {"sources": ["Камера", "Камера клон"], "max_seconds": 60})
        await fx.run(effect, seconds)
        return obs

    async def test_every_move_effect_restores_position(self):
        keys = ("alignment", "positionX", "positionY", "rotation", "scaleX", "scaleY")
        for eff in ("spin", "flip", "mirror", "giant", "tiny", "jelly", "dvd", "shake"):
            with self.subTest(eff=eff):
                obs = await self.run_fx(eff, 1.0)
                for k in keys:
                    self.assertAlmostEqual(obs.tr[k], GAME_CAM[k], places=3, msg=k)
                sets = [c for c in obs.calls if c[0] == "SetSceneItemTransform"]
                self.assertGreater(len(sets), 2)  # действительно что-то двигалось

    async def test_mirror_only_flips_horizontally(self):
        obs = FakeOBS(CHAT_CAM)
        fx = CameraFX(obs, {"sources": ["Камера клон"]})
        await fx.run("mirror", 1.0)
        mids = [c[1]["sceneItemTransform"] for c in obs.calls if c[0] == "SetSceneItemTransform"]
        self.assertTrue(all(t["scaleY"] > 0 for t in mids))  # по вертикали не переворачивается
        self.assertTrue(any(t["scaleX"] > 0 for t in mids))  # а по горизонтали — да

    async def test_filter_effect_created_once_and_disabled_after(self):
        obs = FakeOBS(GAME_CAM)
        fx = CameraFX(obs, {"sources": ["Камера клон"]})
        await fx.run("pixel", 1.0)
        await fx.run("pixel", 1.0)
        creates = [c for c in obs.calls if c[0] == "CreateSourceFilter"]
        self.assertEqual(len(creates), 2)  # два фильтра масштаба, созданы один раз
        self.assertEqual(creates[1][1]["filterSettings"]["resolution"], "1920x1080")
        self.assertTrue(all(not f["enabled"] for f in obs.filters.values()))

    async def test_effects_queue_one_after_another(self):
        obs = FakeOBS(GAME_CAM)
        fx = CameraFX(obs, {"sources": ["Камера клон"]})
        await asyncio.gather(fx.run("tiny", 1.0), fx.run("giant", 1.0))
        self.assertAlmostEqual(obs.tr["positionX"], GAME_CAM["positionX"], places=3)
        self.assertAlmostEqual(obs.tr["scaleX"], GAME_CAM["scaleX"], places=3)

    async def test_no_camera_in_scene(self):
        obs = FakeOBS(GAME_CAM)
        fx = CameraFX(obs, {"sources": ["Веб-камера"]})
        with self.assertRaises(LookupError):
            await fx.run("spin", 1.0)

    async def test_finds_camera_clone_by_what_it_clones(self):
        obs = FakeOBS(GAME_CAM)
        base = obs._raw

        def raw(req, data=None):
            if req == "GetSceneItemList":
                return {"sceneItems": [{"sourceName": "Camera Clone", "sceneItemId": 9,
                                        "sceneItemEnabled": True, "inputKind": "source-clone"}]}
            if req == "GetInputSettings":
                return {"inputSettings": {"clone": "Камера"}}
            return base(req, data)
        obs._raw = raw
        fx = CameraFX(obs, {"sources": ["Камера"]})
        self.assertEqual(fx._find()[1:], (9, "Camera Clone"))

    async def test_duration_capped_at_15(self):
        obs = FakeOBS(GAME_CAM)
        fx = CameraFX(obs, {"sources": ["Камера клон"]})
        seen = []
        fx._run_sync = lambda eff, secs: seen.append(secs)
        await fx.run("dvd", 120)
        self.assertEqual(seen, [15.0])

    async def test_recover_after_interrupted_effect(self):
        import json as _json
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "restore.json"
            obs = FakeOBS({**GAME_CAM, "alignment": 0, "positionX": 1000.0, "rotation": 90.0})
            obs.filters["✨ Ч/Б"] = {"enabled": True}
            base = obs._raw

            def raw(req, data=None):
                if req == "GetSourceFilterList":
                    return {"filters": [{"filterName": n, "filterEnabled": f["enabled"]}
                                        for n, f in obs.filters.items()]}
                return base(req, data)
            obs._raw = raw
            keys = ("alignment", "positionX", "positionY", "rotation", "scaleX", "scaleY")
            state.write_text(_json.dumps({"scene": "Игра", "item": 7, "source": "Камера клон",
                                          "transform": {k: GAME_CAM[k] for k in keys}}), "utf-8")
            fx = CameraFX(obs, {"sources": ["Камера клон"]}, state_file=str(state))
            fx.recover()
            self.assertFalse(obs.filters["✨ Ч/Б"]["enabled"])
            self.assertEqual(obs.tr["positionX"], GAME_CAM["positionX"])
            self.assertEqual(obs.tr["rotation"], 0.0)
            self.assertFalse(state.exists())

    async def test_state_file_removed_after_normal_effect(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "restore.json"
            fx = CameraFX(FakeOBS(GAME_CAM), {"sources": ["Камера клон"]}, state_file=str(state))
            await fx.run("spin", 1.0)
            self.assertFalse(state.exists())

    async def test_raised_over_screen_capture_and_back(self):
        # как сцена «Прсомотр»: камера (2) под захватом экрана (3), выше — алерты и заглушка
        layers = [("Захват окна", "window_capture"), ("Изображение", "image_source"),
                  ("Camera Clone", "source-clone"), ("Захват экрана", "monitor_capture"),
                  ("Уведомление", None), ("Заглушка", None)]
        obs = FakeOBS(GAME_CAM)
        base = obs._raw
        order = [name for name, _ in layers]
        kinds = dict(layers)
        moves = []

        def raw(req, data=None):
            if req == "GetSceneItemList":
                return {"sceneItems": [{"sourceName": n, "sceneItemId": 100 + i if n != "Camera Clone" else 9,
                                        "sceneItemIndex": i, "sceneItemEnabled": True,
                                        "inputKind": kinds[n]} for i, n in enumerate(order)]}
            if req == "SetSceneItemIndex":
                order.remove("Camera Clone")
                order.insert(data["sceneItemIndex"], "Camera Clone")
                moves.append(data["sceneItemIndex"])
                return {}
            return base(req, data)
        obs._raw = raw
        fx = CameraFX(obs, {"sources": ["Camera Clone"]})
        seen = []
        orig_set = fx._set
        fx._set = lambda s, i, tr: (seen.append(order.index("Camera Clone")), orig_set(s, i, tr))
        await fx.run("dvd", 1.0)
        self.assertEqual(moves, [3, 2])  # подняли над захватом и вернули на место
        self.assertIn(3, seen)           # во время эффекта камера была над захватом
        self.assertLess(max(seen), order.index("Уведомление") + 1)  # но не выше алертов
        self.assertEqual(order.index("Camera Clone"), 2)

    async def test_filter_effect_does_not_change_layers(self):
        obs = FakeOBS(GAME_CAM)
        fx = CameraFX(obs, {"sources": ["Камера клон"]})
        await fx.run("bw", 1.0)
        self.assertFalse([c for c in obs.calls if c[0] == "SetSceneItemIndex"])

    async def test_unknown_effect(self):
        with self.assertRaises(ValueError):
            await self.run_fx("teleport")


class TestRewardsSync(unittest.IsolatedAsyncioTestCase):
    async def test_creates_only_missing(self):
        from tests.test_features import FakeApp
        from clipper.features import Features

        class Tw:
            created = []
            inputs = {}

            async def list_rewards(self):
                return [{"title": "Пиксели"}]

            async def create_reward(self, title, cost, prompt="", cooldown=0, input_required=False):
                Tw.created.append((title, cost, cooldown))
                Tw.inputs[title] = (input_required, prompt)
                return "дубликат" if title == "Плохая" else None

        with tempfile.TemporaryDirectory() as tmp:
            app = FakeApp(deaths__file=str(Path(tmp) / "d.json"))
            app.twitch = Tw()
            app.cfg["rewards"] = [
                {"title": "пиксели", "action": "cam_pixel", "cost": 300},
                {"title": "DVD", "action": "cam_dvd", "cost": 500, "cooldown": 120},
                {"title": "Плохая", "action": "cam_spin", "cost": 1},
                {"title": "", "action": "cam_bw"},
                {"title": "Сказать голосом", "action": "tts", "cost": 300},
            ]
            res = await Features(app).sync_rewards()
        self.assertEqual(res["skipped"], ["пиксели"])
        self.assertEqual(res["created"], ["DVD", "Сказать голосом"])
        self.assertEqual(Tw.inputs["DVD"], (False, ""))
        self.assertTrue(Tw.inputs["Сказать голосом"][0])  # зритель пишет текст для озвучки
        self.assertEqual(len(res["failed"]), 1)
        self.assertIn(("DVD", 500, 120), Tw.created)


if __name__ == "__main__":
    unittest.main()
