"""MCP-сервер, подключение к Claude Desktop и обновление по кнопке."""
import asyncio
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from clipper import claude_link, mcp_server, updater

SETUP = "StreamButler-Setup-0.2.0.exe"


class UpdaterTest(unittest.TestCase):
    def test_pick_asset(self):
        rel = {"assets": [
            {"name": "notes.txt", "digest": "sha256:aa", "browser_download_url": "https://github.com/x/notes.txt"},
            {"name": SETUP, "size": 10, "digest": "sha256:ABCD",
             "browser_download_url": "https://github.com/JoyfullRonnin/Stream-butler/releases/download/v0.2.0/" + SETUP}]}
        a = updater.pick_asset(rel)
        self.assertEqual((a["version"], a["sha256"]), ("0.2.0", "abcd"))

    def test_pick_asset_needs_digest_and_github(self):
        self.assertIsNone(updater.pick_asset({"assets": [{"name": SETUP, "browser_download_url": "https://github.com/a"}]}))
        self.assertIsNone(updater.pick_asset({"assets": [{"name": SETUP, "digest": "sha256:aa",
                                                           "browser_download_url": "https://evil.example/" + SETUP}]}))

    def _download(self, payload: bytes, sha: str):
        class Resp:
            headers = {"content-length": str(len(payload))}
            def raise_for_status(self): pass
            async def aiter_bytes(self, n):
                for i in range(0, len(payload), 4):
                    yield payload[i:i + 4]
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        class Http:
            def stream(self, *a, **kw): return Resp()

        d = tempfile.mkdtemp()
        asset = {"name": SETUP, "url": "https://github.com/x", "size": len(payload), "sha256": sha}
        seen = []
        try:
            path = asyncio.run(updater.download(Http(), asset, Path(d), seen.append))
            return path, seen, Path(d)
        except ValueError:
            return None, seen, Path(d)

    def test_download_checks_hash(self):
        data = b"installer bytes!" * 10
        path, seen, d = self._download(data, hashlib.sha256(data).hexdigest())
        self.assertEqual(path.read_bytes(), data)
        self.assertTrue(seen)
        path, _, d = self._download(data, "0" * 64)
        self.assertIsNone(path)
        self.assertEqual(list(d.iterdir()), [])   # ни файла, ни .part

    def test_installer_args(self):
        app = Path("E:/Stream Helpers/StreamButler")
        args = updater.installer_args(Path("C:/x/" + SETUP), app)
        self.assertIn(f"/DIR={app}", args)     # ставим туда, откуда запущены
        self.assertIn("/SILENT", args)
        self.assertIn("/RELAUNCH", args)


class ClaudeLinkTest(unittest.TestCase):
    def test_merge_keeps_other_servers(self):
        old = json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"})
        new = json.loads(claude_link.merge(old, {"command": "sb.exe", "args": []}))
        self.assertEqual(new["theme"], "dark")
        self.assertEqual(set(new["mcpServers"]), {"other", "stream-butler"})
        self.assertEqual(json.loads(claude_link.merge("", {"command": "a"}))["mcpServers"]["stream-butler"], {"command": "a"})
        with self.assertRaises(ValueError):
            claude_link.merge("[1,2]", {})

    def test_connect_writes_and_backs_up(self):
        with tempfile.TemporaryDirectory() as d:
            a = Path(d) / "Claude" / "claude_desktop_config.json"
            b = Path(d) / "Pkg" / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json"
            a.parent.mkdir(parents=True); a.write_text('{"mcpServers": {"x": {"command": "x"}}}', "utf-8")
            written = claude_link.connect(8765, [a, b])
            self.assertEqual(len(written), 2)
            self.assertIn("x", json.loads(a.read_text("utf-8"))["mcpServers"])
            self.assertTrue(a.with_name(a.name + ".bak").exists())
            entry = json.loads(b.read_text("utf-8"))["mcpServers"]["stream-butler"]
            self.assertEqual(entry["args"][-2:], ["--port", "8765"])


class FakePanel(mcp_server.Panel):
    def __init__(self):
        super().__init__(0)
        self.cfg = {"voice": {"grammar": ["клип"]}, "scenes": {"игра": "Игра"}, "rewards": [], "camera": {"sources": ["Камера"]}}
        self.saved = []

    def call(self, path, body=None, timeout=30, retry=12):
        if path == "/api/config":
            return self.cfg
        if path == "/api/vocab":
            return {"missing": [w for w in body["words"] if w == "абракадабра"]}
        if path == "/api/meta":
            return {"scenes": ["Игра", "Чаттинг"], "inputs": ["Камера"], "devices": []}
        if path == "/api/status":
            return {"status": {"app": {"running": True}}}
        return {"ok": True}

    def save(self, changes):
        self.saved.append(changes)


class McpTest(unittest.TestCase):
    def rpc(self, panel, method, params=None, mid=1):
        return mcp_server.handle(panel, {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})

    def test_initialize_and_list(self):
        p = FakePanel()
        r = self.rpc(p, "initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["capabilities"])
        self.assertEqual(self.rpc(p, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"], mcp_server.PROTOCOLS[0])
        names = {t["name"] for t in self.rpc(p, "tools/list")["result"]["tools"]}
        self.assertTrue({"get_status", "set_scene_words", "setup_camera_rewards"} <= names)
        self.assertIsNone(mcp_server.handle(p, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.rpc(p, "nope")["error"]["code"], -32601)

    def call(self, p, name, args):
        return self.rpc(p, "tools/call", {"name": name, "arguments": args})["result"]

    def test_scene_words(self):
        p = FakePanel()
        r = self.call(p, "set_scene_words", {"mapping": {"Чат": "чаттинг"}})
        self.assertFalse(r["isError"])
        self.assertEqual(p.saved[-1]["scenes"], {"игра": "Игра", "чат": "Чаттинг"})
        r = self.call(p, "set_scene_words", {"mapping": {"кино": "Кино"}})
        self.assertTrue(r["isError"])
        self.assertIn("нет сцен", r["content"][0]["text"])

    def test_voice_words_checked(self):
        p = FakePanel()
        r = self.call(p, "set_voice_commands", {"wake_word": "абракадабра"})
        self.assertTrue(r["isError"])
        r = self.call(p, "set_voice_commands", {"wake_word": "бот", "clip_words": ["Клип"]})
        self.assertFalse(r["isError"])
        self.assertEqual(p.saved[-1]["voice"]["wake_word"], "бот")
        self.assertEqual(p.saved[-1]["voice"]["clip_words"], ["клип"])

    def test_camera_rewards(self):
        p = FakePanel()
        r = self.call(p, "setup_camera_rewards", {"effects": ["pixel", "dvd"], "cost": 75, "camera_source": "Вебка"})
        self.assertFalse(r["isError"])
        rw = p.saved[-1]["rewards"]
        self.assertEqual([x["action"] for x in rw], ["cam_pixel", "cam_dvd"])
        self.assertEqual(rw[0]["cost"], 75)
        self.assertEqual(p.saved[-1]["camera"]["sources"][0], "Вебка")

    def test_stdio_loop(self):
        lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                 json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 "not json",
                 json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})]
        out = io.BytesIO()
        orig = mcp_server.Panel
        mcp_server.Panel = lambda port: FakePanel()
        try:
            mcp_server.serve(0, io.BytesIO(("\n".join(lines) + "\n").encode("utf-8")), out)
        finally:
            mcp_server.Panel = orig
        replies = [json.loads(x) for x in out.getvalue().decode("utf-8").splitlines()]
        self.assertEqual([r.get("id") for r in replies], [1, None, 2])
        self.assertEqual(replies[1]["error"]["code"], -32700)


if __name__ == "__main__":
    unittest.main()


class ClaudePathsTest(unittest.TestCase):
    def test_new_claude_data_folder_wins(self):
        import os
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            local, roaming = Path(d) / "Local", Path(d) / "Roaming"
            (local / "Claude-Data" / "claude_abc123").mkdir(parents=True)
            (local / "Packages" / "Claude_xyz").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local), "APPDATA": str(roaming)}):
                self.assertEqual(claude_link.config_paths(),
                                 [local / "Claude-Data" / "claude_abc123" / "claude_desktop_config.json"])
            (local / "Claude-Data" / "claude_abc123").rmdir()
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local), "APPDATA": str(roaming)}):
                paths = claude_link.config_paths()
            self.assertEqual(paths[0], roaming / "Claude" / "claude_desktop_config.json")
            self.assertIn("LocalCache", str(paths[1]))
