"""Эффекты камеры для наград за баллы канала и кнопок панели.

Два вида эффектов:
- движение (вертолёт, вверх ногами, зеркало, великан, малыш, желе, DVD, тряска)
  меняют положение/размер/поворот элемента сцены с камерой;
- фильтры (пиксели, ч/б, кислота, ночное зрение) включают фильтры на
  источнике камеры; программа создаёт их сама при первом использовании.

Эффекты идут по очереди (если зрители купили несколько наград сразу), и
после каждого камера возвращается ровно туда, где была.
"""
from __future__ import annotations

import asyncio
import json
import math
import random
import time
from pathlib import Path

# название эффекта -> (подпись, длительность по умолчанию, с)
EFFECTS: dict[str, tuple[str, float]] = {
    "pixel": ("Пиксели", 15),
    "bw": ("Чёрно-белое кино", 15),
    "acid": ("Кислота", 15),
    "night": ("Ночное зрение", 15),
    "flip": ("Вверх ногами", 15),
    "mirror": ("Зеркало", 15),
    "spin": ("Вертолёт", 3),
    "giant": ("Великан", 10),
    "tiny": ("Малыш", 15),
    "jelly": ("Желе", 5),
    "dvd": ("DVD", 15),
    "shake": ("Землетрясение", 3),
}
MAX_SECONDS = 15  # верхний предел по умолчанию для любого эффекта

FPS = 30
# на время эффекта движения камера поднимается над этими источниками
# (захват экрана/окна/игры), но остаётся под алертами и заглушкой
CAPTURE_KINDS = {"monitor_capture", "window_capture", "game_capture",
                 "xcomposite_input", "xshm_input", "screen_capture"}
FILTER_PREFIX = "✨ "  # так фильтры программы видно в списке фильтров OBS
_TRANSFORM_KEYS = ("alignment", "positionX", "positionY", "rotation", "scaleX", "scaleY",
                   "boundsType", "boundsWidth", "boundsHeight", "boundsAlignment")

LEFT, RIGHT, TOP, BOTTOM = 1, 2, 4, 8


def item_center(tr: dict) -> tuple[float, float, float, float]:
    """Центр и видимый размер элемента сцены (с учётом кадрирования,
    отрицательного масштаба-зеркала и точки привязки)."""
    sw, sh = tr["sourceWidth"], tr["sourceHeight"]
    dw = (sw - tr.get("cropLeft", 0) - tr.get("cropRight", 0)) * tr["scaleX"]
    dh = (sh - tr.get("cropTop", 0) - tr.get("cropBottom", 0)) * tr["scaleY"]
    if tr.get("boundsType", "OBS_BOUNDS_NONE") != "OBS_BOUNDS_NONE":
        dw = math.copysign(tr["boundsWidth"], tr["scaleX"])
        dh = math.copysign(tr["boundsHeight"], tr["scaleY"])
    al = tr.get("alignment", LEFT | TOP)
    cx = tr["positionX"] + (dw / 2 if al & LEFT else -dw / 2 if al & RIGHT else 0)
    cy = tr["positionY"] + (dh / 2 if al & TOP else -dh / 2 if al & BOTTOM else 0)
    return cx, cy, abs(dw), abs(dh)


def ease(t: float) -> float:
    """Плавный разгон и торможение, 0..1 -> 0..1."""
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


class CameraFX:
    def __init__(self, obs, cfg: dict, state_file: str = "camfx_restore.json"):
        self.obs = obs
        self.cfg = cfg  # раздел [camera]
        self._lock = asyncio.Lock()
        self.queue_len = 0
        # пока идёт эффект движения, здесь лежит исходное положение камеры:
        # если программу закроют посреди эффекта, при запуске вернём камеру
        self.state_file = Path(state_file)
        self._source_name = ""

    def recover(self) -> None:
        """При запуске: выключить фильтры эффектов и вернуть камеру после
        эффекта, который прервался (программу закрыли посреди него)."""
        for src in self.cfg["sources"]:
            try:
                flt = self.obs._raw("GetSourceFilterList", {"sourceName": src})["filters"]
            except Exception:
                continue
            for f in flt:
                if f["filterName"].startswith(FILTER_PREFIX) and f["filterEnabled"]:
                    self._enable(src, [f["filterName"]], False)
                    print(f"[камера] выключил оставшийся фильтр «{f['filterName']}» на «{src}»")
        if self.state_file.exists():
            try:
                st = json.loads(self.state_file.read_text("utf-8"))
                self._restore(st["scene"], st["item"], st["transform"], st.get("index"))
                print(f"[камера] вернул «{st['source']}» на место после прерванного эффекта")
            except Exception as e:
                print(f"[камера] не удалось вернуть камеру после прерванного эффекта ({e})")
            self.state_file.unlink(missing_ok=True)

    # --- поиск камеры -----------------------------------------------------
    def _find(self) -> tuple[str, int, str]:
        """(сцена, id элемента, источник) камеры в текущей сцене эфира."""
        scene = self.obs._raw("GetCurrentProgramScene")["currentProgramSceneName"]
        items = [it for it in self.obs._raw("GetSceneItemList", {"sceneName": scene})["sceneItems"]
                 if it["sceneItemEnabled"]]
        names = list(self.cfg["sources"])
        for name in names:
            for it in items:
                if it["sourceName"] == name:
                    return scene, it["sceneItemId"], name
        # клон камеры (плагин Source Clone) под другим именем — тоже камера
        for it in items:
            if it.get("inputKind") == "source-clone":
                try:
                    cloned = self.obs._raw("GetInputSettings", {
                        "inputName": it["sourceName"]})["inputSettings"].get("clone")
                except Exception:
                    continue
                if cloned in names:
                    return scene, it["sceneItemId"], it["sourceName"]
        raise LookupError(f"в сцене «{scene}» нет камеры ({', '.join(names)})")

    # --- запуск -----------------------------------------------------------
    async def run(self, effect: str, seconds: float | None = None) -> None:
        if effect not in EFFECTS:
            raise ValueError(f"неизвестный эффект «{effect}»")
        secs = float(seconds) if seconds else EFFECTS[effect][1]
        secs = max(1.0, min(secs, float(self.cfg.get("max_seconds", MAX_SECONDS))))
        self.queue_len += 1
        try:
            async with self._lock:  # по очереди: два эффекта сразу перепутали бы позицию
                await asyncio.to_thread(self._run_sync, effect, secs)
        finally:
            self.queue_len -= 1

    def _run_sync(self, effect: str, secs: float) -> None:
        scene, item, source = self._find()
        self._source_name = source
        print(f">>> КАМЕРА: {EFFECTS[effect][0]} на {secs:g} с ({source})")
        if effect in ("pixel", "bw", "acid", "night"):
            self._filter_effect(effect, source, secs, scene, item)
        else:
            self._move_effect(effect, scene, item, secs)

    # --- движение ---------------------------------------------------------
    def _get(self, scene: str, item: int) -> dict:
        return self.obs._raw("GetSceneItemTransform", {
            "sceneName": scene, "sceneItemId": item})["sceneItemTransform"]

    def _set(self, scene: str, item: int, tr: dict) -> None:
        self.obs._raw("SetSceneItemTransform", {
            "sceneName": scene, "sceneItemId": item, "sceneItemTransform": tr})

    def _move_effect(self, effect: str, scene: str, item: int, secs: float) -> None:
        orig = self._get(scene, item)
        bounded = orig.get("boundsType", "OBS_BOUNDS_NONE") != "OBS_BOUNDS_NONE"
        # поля рамки (bounds) отправляем, только если камера ими пользуется:
        # OBS отвергает boundsWidth = 0, и возврат на место сорвался бы
        keys = _TRANSFORM_KEYS if bounded else tuple(k for k in _TRANSFORM_KEYS
                                                     if not k.startswith("bounds"))
        saved = {k: orig[k] for k in keys if k in orig}
        orig_index = self._raise_over_captures(scene, item)
        try:
            self.state_file.write_text(json.dumps({"scene": scene, "item": item,
                                                   "source": self._source_name, "transform": saved,
                                                   "index": orig_index},
                                                  ensure_ascii=False), "utf-8")
        except OSError:
            pass
        cx, cy, w, h = item_center(orig)
        W, H = self._canvas()
        sx, sy, rot = orig["scaleX"], orig["scaleY"], orig.get("rotation", 0.0)
        # работаем от центра элемента: так поворот и масштаб идут «на месте»
        base = {"alignment": 0, "positionX": cx, "positionY": cy}

        def frame(k: float = 1.0, x: float = cx, y: float = cy, r: float = rot,
                  fx: float = 1.0, fy: float = 1.0) -> None:
            """k — общий масштаб, fx/fy — дополнительно по осям (минус = отразить)."""
            tr = {**base, "positionX": x, "positionY": y, "rotation": r % 360}
            if bounded:
                tr["boundsWidth"] = orig["boundsWidth"] * k * abs(fx)
                tr["boundsHeight"] = orig["boundsHeight"] * k * abs(fy)
                tr["scaleX"] = math.copysign(abs(sx), sx * fx)
                tr["scaleY"] = math.copysign(abs(sy), sy * fy)
            else:
                tr["scaleX"], tr["scaleY"] = sx * k * fx, sy * k * fy
            self._set(scene, item, tr)

        def animate(duration: float, step) -> None:
            start = time.time()
            while True:
                t = (time.time() - start) / duration if duration else 1
                step(min(t, 1.0))
                if t >= 1:
                    return
                time.sleep(1 / FPS)

        try:
            if effect == "spin":
                animate(secs, lambda t: frame(r=rot + 360 * ease(t) * max(1, round(secs / 1.5))))
            elif effect == "flip":
                animate(0.6, lambda t: frame(r=rot + 180 * ease(t)))
                time.sleep(max(0, secs - 1.2))
                animate(0.6, lambda t: frame(r=rot + 180 + 180 * ease(t)))
            elif effect == "mirror":
                animate(0.4, lambda t: frame(fx=math.cos(math.pi * ease(t)) or 0.01))
                time.sleep(max(0, secs - 0.8))
                animate(0.4, lambda t: frame(fx=-math.cos(math.pi * ease(t)) or 0.01))
            elif effect in ("giant", "tiny"):
                if effect == "giant":
                    # во весь экран, а если камера и так на весь экран — наезд крупным планом
                    k = min(4.0, max(min(W / w, H / h), 1.6))
                    tx, ty = W / 2, H / 2
                else:
                    k, tx, ty = 0.35, cx, cy
                grow = lambda t: frame(k=1 + (k - 1) * ease(t), x=cx + (tx - cx) * ease(t),
                                       y=cy + (ty - cy) * ease(t))
                animate(0.5, grow)
                time.sleep(max(0, secs - 1.0))
                animate(0.5, lambda t: grow(1 - t))
            elif effect == "jelly":
                animate(secs, lambda t: frame(
                    fx=1 + 0.18 * math.sin(t * secs * 9) * (1 - t),
                    fy=1 - 0.18 * math.sin(t * secs * 9) * (1 - t)))
            elif effect == "dvd":
                k = min(1.0, 0.3 * W / w)  # уменьшаем до ~трети ширины экрана
                hw, hh = w * k / 2, h * k / 2
                x, y = cx, cy
                vx, vy = random.choice((-1, 1)) * W * 0.28, random.choice((-1, 1)) * H * 0.28
                animate(0.4, lambda t: frame(k=1 + (k - 1) * ease(t)))
                end, last = time.time() + max(1, secs - 0.8), time.time()
                while time.time() < end:
                    now = time.time()
                    dt, last = now - last, now
                    x, y = x + vx * dt, y + vy * dt
                    if x - hw < 0 or x + hw > W:
                        vx = -vx
                        x = min(max(x, hw), W - hw)
                    if y - hh < 0 or y + hh > H:
                        vy = -vy
                        y = min(max(y, hh), H - hh)
                    frame(k=k, x=x, y=y)
                    time.sleep(1 / FPS)
                fx_, fy_ = x, y
                animate(0.4, lambda t: frame(k=k + (1 - k) * ease(t), x=fx_ + (cx - fx_) * ease(t),
                                             y=fy_ + (cy - fy_) * ease(t)))
            elif effect == "shake":
                strength = 0.03 * W
                end = time.time() + secs
                while time.time() < end:
                    frame(x=cx + random.uniform(-strength, strength),
                          y=cy + random.uniform(-strength, strength),
                          r=rot + random.uniform(-3, 3))
                    time.sleep(1 / FPS)
        finally:
            self._restore(scene, item, saved, orig_index)
            self.state_file.unlink(missing_ok=True)

    def _raise_over_captures(self, scene: str, item: int) -> int | None:
        """Поднять камеру над захватом экрана/окна/игры, если она под ним.
        Возвращает прежний слой (чтобы вернуть) или None, если не трогали."""
        if not self.cfg.get("raise_on_move", True):
            return None
        items = self.obs._raw("GetSceneItemList", {"sceneName": scene})["sceneItems"]
        mine = next((i.get("sceneItemIndex") for i in items if i["sceneItemId"] == item), None)
        if mine is None:
            return None
        above = [i["sceneItemIndex"] for i in items
                 if i.get("inputKind") in CAPTURE_KINDS and i.get("sceneItemIndex", -1) > mine]
        if not above:
            return None
        self.obs._raw("SetSceneItemIndex", {"sceneName": scene, "sceneItemId": item,
                                            "sceneItemIndex": max(above)})
        return mine

    def _restore(self, scene: str, item: int, saved: dict, index: int | None = None) -> None:
        """Вернуть камеру ровно как было (и на прежний слой); при ошибке — хотя бы
        положение, поворот и масштаб, чтобы камера не осталась сдвинутой."""
        try:
            self._set(scene, item, saved)
        except Exception as e:
            core = {k: saved[k] for k in ("alignment", "positionX", "positionY",
                                          "rotation", "scaleX", "scaleY") if k in saved}
            print(f"[камера] полный возврат не удался ({e}), возвращаю положение")
            self._set(scene, item, core)
        if index is not None:
            try:
                self.obs._raw("SetSceneItemIndex", {"sceneName": scene, "sceneItemId": item,
                                                    "sceneItemIndex": index})
            except Exception as e:
                print(f"[камера] не удалось вернуть слой ({e})")

    def _canvas(self) -> tuple[float, float]:
        v = self.obs._raw("GetVideoSettings")
        return float(v["baseWidth"]), float(v["baseHeight"])

    # --- фильтры ------------------------------------------------------------
    def _ensure_filter(self, source: str, name: str, kind: str, settings: dict) -> str:
        full = FILTER_PREFIX + name
        have = {f["filterName"] for f in self.obs._raw("GetSourceFilterList", {"sourceName": source})["filters"]}
        if full not in have:
            self.obs._raw("CreateSourceFilter", {"sourceName": source, "filterName": full,
                                                 "filterKind": kind, "filterSettings": settings})
            self.obs._raw("SetSourceFilterEnabled", {"sourceName": source, "filterName": full,
                                                     "filterEnabled": False})
        else:
            self.obs._raw("SetSourceFilterSettings", {"sourceName": source, "filterName": full,
                                                      "filterSettings": settings})
        return full

    def _enable(self, source: str, names: list[str], on: bool) -> None:
        for n in names:
            self.obs._raw("SetSourceFilterEnabled", {"sourceName": source, "filterName": n,
                                                     "filterEnabled": on})

    def _filter_effect(self, effect: str, source: str, secs: float, scene: str, item: int) -> None:
        tr = self._get(scene, item)
        sw, sh = int(tr["sourceWidth"]), int(tr["sourceHeight"])
        if effect == "pixel":
            # уменьшить до 64×36 «по точкам» и растянуть обратно — крупные пиксели
            names = [self._ensure_filter(source, "Пиксели 1", "scale_filter",
                                         {"sampling": "point", "resolution": "64x36"}),
                     self._ensure_filter(source, "Пиксели 2", "scale_filter",
                                         {"sampling": "point", "resolution": f"{sw}x{sh}"})]
        elif effect == "bw":
            names = [self._ensure_filter(source, "Ч/Б", "color_filter_v2",
                                         {"saturation": -1.0, "contrast": 0.35, "gamma": -0.1})]
        elif effect == "night":
            names = [self._ensure_filter(source, "Ночное зрение", "color_filter_v2",
                                         {"saturation": -1.0, "contrast": 0.4, "brightness": 0.05,
                                          "color_multiply": 0xFF55FF55})]
        else:  # acid
            names = [self._ensure_filter(source, "Кислота", "color_filter_v2",
                                         {"hue_shift": 0.0, "saturation": 1.0, "contrast": 0.2})]
        self._enable(source, names, True)
        try:
            if effect == "acid":
                end, start = time.time() + secs, time.time()
                while time.time() < end:
                    hue = ((time.time() - start) * 240) % 360 - 180
                    self.obs._raw("SetSourceFilterSettings", {
                        "sourceName": source, "filterName": names[0],
                        "filterSettings": {"hue_shift": hue}})
                    time.sleep(1 / 20)
            else:
                time.sleep(secs)
        finally:
            self._enable(source, names, False)
