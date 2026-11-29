"""MCP-сервер Stream Butler: настройка программы через ИИ (Claude Desktop,
Claude Code и другие MCP-клиенты).

Транспорт stdio: по строке JSON-RPC 2.0 на сообщение. Сервер ничего не хранит
сам: он обращается к уже запущенной программе через её локальный API
(http://127.0.0.1:<порт>), поэтому всё, что делает ИИ, видно и в панели.
Запуск: StreamButlerMCP.exe --port 8765 (или python -m clipper --mcp --port 8765).
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

from . import __version__

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

CAM_FX = {  # ключ: (название в программе, длительность по умолчанию, кулдаун)
    "pixel": ("Пиксели", 15, 60), "bw": ("Чёрно-белое кино", 15, 60), "acid": ("Кислота", 15, 60),
    "night": ("Ночное зрение", 15, 60), "flip": ("Вверх ногами", 15, 60), "mirror": ("Зеркало", 15, 60),
    "spin": ("Вертолёт", 3, 30), "giant": ("Великан", 10, 60), "tiny": ("Малыш", 15, 60),
    "jelly": ("Желе", 5, 30), "dvd": ("DVD", 15, 60), "shake": ("Землетрясение", 3, 30),
}

INSTRUCTIONS = (
    "Stream Butler is a Windows helper for streamers on OBS and Twitch: voice commands "
    "(a wake word plus a command word, e.g. 'джарвис клип'), Twitch clips and markers, OBS scene "
    "switching by voice, and camera effects bought with channel points. Use these tools to inspect "
    "and configure it for the user. Start with get_status and get_settings. Every settings change "
    "restarts the app for a couple of seconds. Command words must exist in the speech model's "
    "vocabulary: check them with check_words before saving. Ask before run_action with kind=clip "
    "or marker while the user is live: those create real Twitch clips and markers."
)


class Panel:
    """HTTP-клиент локального API программы."""

    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"

    def call(self, path: str, body=None, timeout: float = 30, retry: float = 12):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        deadline = time.time() + retry
        while True:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode("utf-8") or "{}")
            except urllib.error.HTTPError as e:
                try:
                    msg = json.loads(e.read().decode("utf-8")).get("error") or str(e)
                except Exception:
                    msg = str(e)
                raise ToolError(msg) from None
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                if time.time() > deadline:  # программа закрыта или перезапускается дольше обычного
                    raise ToolError(f"Stream Butler не отвечает на {self.base}: запустите программу ({e})") from None
                time.sleep(0.7)

    def save(self, changes: dict) -> None:
        self.call("/api/config", changes)
        time.sleep(1.5)  # программа перезапускается с новыми настройками
        for _ in range(30):
            try:
                if self.call("/api/status", retry=3).get("status", {}).get("app", {}).get("running"):
                    return
            except ToolError:
                pass
            time.sleep(0.5)


class ToolError(Exception):
    pass


# ---------------------------------------------------------------- инструменты
def _obj(props: dict, required=()):
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


TOOLS = [
    {"name": "get_status", "description": "Current state: OBS connection and scene, Twitch login, microphone, chat, rewards, app version and whether an update is available.",
     "inputSchema": _obj({})},
    {"name": "get_settings", "description": "All current settings (the OBS password is hidden). Sections: obs, twitch, voice, scenes, triggers, feedback, chat, auto, output, replay, mute, hide, deaths, brb, rewards, camera, reward_alert, raid, ui.",
     "inputSchema": _obj({})},
    {"name": "list_obs", "description": "OBS scenes, OBS sources (inputs) and microphones available to the app.",
     "inputSchema": _obj({})},
    {"name": "check_words", "description": "Which of these words the speech model does NOT know (it cannot hear them). Use before saving wake words, command words or scene words.",
     "inputSchema": _obj({"words": {"type": "array", "items": {"type": "string"}}}, ["words"])},
    {"name": "set_voice_commands", "description": "Set the wake word and the command words. Unknown words are rejected unless force=true.",
     "inputSchema": _obj({
         "wake_word": {"type": "string", "description": "Wake word said before every command, e.g. 'джарвис'. Empty string = no wake word."},
         "clip_words": {"type": "array", "items": {"type": "string"}},
         "marker_words": {"type": "array", "items": {"type": "string"}},
         "replay_word": {"type": "string"}, "mute_word": {"type": "string"},
         "hide_word": {"type": "string"}, "death_word": {"type": "string"},
         "force": {"type": "boolean"}})},
    {"name": "set_scene_words", "description": "Voice scene switching: map spoken words to OBS scene names ('<wake word> <word>' switches the scene). Scene names must exist in OBS (see list_obs).",
     "inputSchema": _obj({
         "mapping": {"type": "object", "additionalProperties": {"type": "string"}, "description": "word -> exact OBS scene name"},
         "replace": {"type": "boolean", "description": "true: replace all scene words; false (default): add or update these"},
         "force": {"type": "boolean"}}, ["mapping"])},
    {"name": "list_camera_effects", "description": "Camera effects viewers can buy with channel points, with default durations.",
     "inputSchema": _obj({})},
    {"name": "setup_camera_rewards", "description": "Add channel-point rewards for camera effects (skips effects that already have a reward), optionally set the OBS camera source, and optionally create the rewards on Twitch (requires Twitch login and an affiliate or partner channel).",
     "inputSchema": _obj({
         "effects": {"type": "array", "items": {"type": "string", "enum": list(CAM_FX)}, "description": "effect keys; omit for all"},
         "cost": {"type": "integer", "minimum": 1, "description": "price in channel points, default 50"},
         "camera_source": {"type": "string", "description": "OBS source with the webcam"},
         "create_on_twitch": {"type": "boolean"}})},
    {"name": "update_settings", "description": "Change any settings with a partial object, e.g. {\"auto\": {\"enabled\": false}} or {\"twitch\": {\"clip_duration\": 30}}. Lists replace the old list. The app restarts.",
     "inputSchema": _obj({"changes": {"type": "object"}}, ["changes"])},
    {"name": "speech_models", "description": "Speech recognition models: the catalog (one small model per language) and which are installed.",
     "inputSchema": _obj({})},
    {"name": "set_speech_language", "description": "Switch speech recognition to a model by name (see speech_models). Downloads it first if needed. preset=true also sets the standard command words for Russian or English.",
     "inputSchema": _obj({"model": {"type": "string"}, "preset": {"type": "boolean"}}, ["model"])},
    {"name": "run_action", "description": "Do something right now, as if pressed in the panel: clip, marker, replay, mute, hide, death, scene (needs scene) or camfx (needs effect; a test of a camera effect). clip and marker create real Twitch clips/markers.",
     "inputSchema": _obj({
         "kind": {"type": "string", "enum": ["clip", "marker", "replay", "mute", "hide", "death", "scene", "camfx"]},
         "scene": {"type": "string"}, "effect": {"type": "string", "enum": list(CAM_FX)},
         "seconds": {"type": "number"}}, ["kind"])},
]


def _missing(panel: Panel, words) -> list[str]:
    words = [w.strip().lower() for w in words if w and w.strip()]
    return panel.call("/api/vocab", {"words": words}).get("missing", []) if words else []


def run_tool(panel: Panel, name: str, args: dict):
    if name == "get_status":
        return panel.call("/api/status")
    if name == "get_settings":
        return panel.call("/api/config")
    if name == "list_obs":
        m = panel.call("/api/meta")
        return {"scenes": m.get("scenes", []), "sources": m.get("inputs", []),
                "microphones": [d["name"] for d in m.get("devices", [])], "obs_error": m.get("obs_error", "")}
    if name == "check_words":
        return {"unknown": _missing(panel, args.get("words", []))}
    if name == "list_camera_effects":
        return [{"key": k, "name": n, "default_seconds": s} for k, (n, s, _) in CAM_FX.items()]
    if name == "set_voice_commands":
        voice, extra = {}, {}
        if "wake_word" in args:
            voice["wake_word"] = args["wake_word"].strip().lower()
        for key in ("clip_words", "marker_words"):
            if args.get(key):
                voice[key] = [w.strip().lower() for w in args[key] if w.strip()]
        for arg, sect in (("replay_word", "replay"), ("mute_word", "mute"), ("hide_word", "hide"), ("death_word", "deaths")):
            if args.get(arg):
                extra[sect] = {"word": args[arg].strip().lower()}
        words = [voice.get("wake_word", "")] + voice.get("clip_words", []) + voice.get("marker_words", []) + [v["word"] for v in extra.values()]
        miss = _missing(panel, words)
        if miss and not args.get("force"):
            raise ToolError(f"модель распознавания не знает слов: {', '.join(miss)}. Выберите другие или передайте force=true")
        if voice:
            cur = panel.call("/api/config")["voice"]
            voice["grammar"] = list(dict.fromkeys(voice.get("clip_words", []) + voice.get("marker_words", []) + cur.get("grammar", [])))
        panel.save({**({"voice": voice} if voice else {}), **extra})
        return {"saved": True, "unknown_words": miss}
    if name == "set_scene_words":
        mapping = {str(w).strip().lower(): str(s) for w, s in args["mapping"].items() if str(w).strip()}
        scenes = panel.call("/api/meta").get("scenes", [])
        if scenes:
            lower = {s.lower(): s for s in scenes}
            bad = [s for s in mapping.values() if s.lower() not in lower]
            if bad:
                raise ToolError(f"в OBS нет сцен: {', '.join(bad)}. Есть: {', '.join(scenes)}")
            mapping = {w: lower[s.lower()] for w, s in mapping.items()}
        miss = _missing(panel, list(mapping))
        if miss and not args.get("force"):
            raise ToolError(f"модель распознавания не знает слов: {', '.join(miss)}")
        cur = {} if args.get("replace") else panel.call("/api/config").get("scenes", {})
        panel.save({"scenes": {**cur, **mapping}})
        return {"saved": True, "scenes": {**cur, **mapping}}
    if name == "setup_camera_rewards":
        cfg = panel.call("/api/config")
        keys = args.get("effects") or list(CAM_FX)
        cost = int(args.get("cost") or 50)
        rewards = list(cfg.get("rewards", []))
        have = {r.get("action") for r in rewards}
        added = []
        for k in keys:
            if k in CAM_FX and f"cam_{k}" not in have:
                n, sec, cd = CAM_FX[k]
                rewards.append({"title": n, "action": f"cam_{k}", "target": "", "seconds": sec, "cost": cost, "cooldown": cd})
                added.append(n)
        changes = {"rewards": rewards}
        if args.get("camera_source"):
            src = args["camera_source"]
            changes["camera"] = {"sources": [src] + [s for s in cfg.get("camera", {}).get("sources", []) if s != src]}
        panel.save(changes)
        out = {"added": added}
        if args.get("create_on_twitch"):
            out["twitch"] = panel.call("/api/twitch/rewards/sync", {})
        return out
    if name == "update_settings":
        if not isinstance(args.get("changes"), dict) or not args["changes"]:
            raise ToolError("changes должен быть непустым объектом")
        panel.save(args["changes"])
        return {"saved": True}
    if name == "speech_models":
        return panel.call("/api/models")
    if name == "set_speech_language":
        models = panel.call("/api/models")
        m = next((x for x in models.get("models", []) if x["name"] == args["model"]), None)
        if not m:
            raise ToolError("нет такой модели; список — в speech_models")
        if m["name"] in models.get("installed", []):
            panel.call("/api/models/use", {"name": m["name"], "lang": m["lang"], "preset": bool(args.get("preset", True))})
            return {"switched": True}
        panel.call("/api/models/download", {"name": m["name"], "use": True})
        return {"downloading": True, "note": "модель скачивается (обычно до минуты), потом программа сама переключится на неё"}
    if name == "run_action":
        kind = args["kind"]
        body = {"kind": kind}
        if kind == "scene":
            body["scene"] = args.get("scene", "")
        if kind == "camfx":
            body["value"] = {"effect": args.get("effect", "pixel"), "seconds": args.get("seconds", 0)}
        panel.call("/api/action", body)
        return {"done": kind}
    raise ToolError(f"неизвестный инструмент: {name}")


# ---------------------------------------------------------------- протокол
def handle(panel: Panel, msg: dict) -> dict | None:
    """Ответ на одно сообщение JSON-RPC (None для уведомлений)."""
    mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
    if mid is None:  # уведомление (notifications/initialized и т.п.)
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        want = params.get("protocolVersion", PROTOCOLS[0])
        return ok({"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "stream-butler", "title": "Stream Butler", "version": __version__},
                   "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        try:
            result = run_tool(panel, params.get("name", ""), params.get("arguments") or {})
            text, err = json.dumps(result, ensure_ascii=False, indent=1), False
        except ToolError as e:
            text, err = str(e), True
        except Exception as e:  # не роняем сервер из-за одного вызова
            text, err = f"{type(e).__name__}: {e}", True
        return ok({"content": [{"type": "text", "text": text}], "isError": err})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"метод не поддерживается: {method}"}}


def serve(port: int, stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    panel = Panel(port)
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw.decode("utf-8"))
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(panel, msg) if isinstance(msg, dict) else None
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            stdout.flush()


def main(argv: list[str]) -> None:
    port = 8765
    if "--port" in argv:
        try:
            port = int(argv[argv.index("--port") + 1])
        except (IndexError, ValueError):
            pass
    serve(port)
