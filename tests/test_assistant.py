"""ИИ-помощник в панели: цикл с инструментами для Claude и Ollama (без сети)."""
import json
import unittest

import anthropic
import httpx
import httpx2  # транспорт SDK Anthropic

from clipper import assistant as A
from clipper.config import DEFAULTS
from clipper.ui.server import clean_changes, public_config
from tests.test_mcp_update import FakePanel


def msg(content, stop="end_turn"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5}}


def claude(replies):
    """Клиент Anthropic, который отвечает заготовками и запоминает запросы."""
    seen = []

    def handler(request):
        seen.append({"body": json.loads(request.content), "headers": request.headers})
        r = replies.pop(0)
        return httpx2.Response(r[0], json=r[1]) if isinstance(r, tuple) else httpx2.Response(200, json=r)

    client = anthropic.Anthropic(api_key="test", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    return client, seen


SETTINGS = {"provider": "anthropic", "model": "claude-opus-5-5", "api_key": "x"}


class ClaudeTest(unittest.TestCase):
    def test_tool_loop(self):
        client, seen = claude([
            msg([{"type": "tool_use", "id": "tu_1", "name": "set_voice_commands", "input": {"wake_word": "бот"}}], "tool_use"),
            msg([{"type": "text", "text": "Готово: кодовое слово «бот»."}]),
        ])
        events = []
        p = FakePanel()
        a = A.Assistant(0, lambda **kw: events.append(kw), panel=p, anthropic_client=client)
        r = a.chat(SETTINGS, "поставь кодовое слово бот")
        self.assertEqual(r, {"reply": "Готово: кодовое слово «бот».", "changed": True})
        self.assertEqual(p.saved[-1]["voice"]["wake_word"], "бот")
        first, second = seen[0], seen[1]
        self.assertEqual(first["body"]["fallbacks"], "default")
        self.assertIn(A.FALLBACK_BETA, first["headers"]["anthropic-beta"])
        self.assertEqual(first["body"]["output_config"], {"effort": "medium"})
        self.assertEqual({t["name"] for t in first["body"]["tools"]}, {t["name"] for t in A.TOOLS})
        result = second["body"]["messages"][-1]["content"][0]
        self.assertEqual((result["type"], result["tool_use_id"]), ("tool_result", "tu_1"))
        self.assertEqual([e["role"] for e in a.log], ["user", "tool", "assistant"])
        self.assertIn({"step": "set_voice_commands"}, events)

    def test_tool_error_goes_back_to_model(self):
        client, seen = claude([
            msg([{"type": "tool_use", "id": "tu_1", "name": "set_scene_words", "input": {"mapping": {"кино": "Кино"}}}], "tool_use"),
            msg([{"type": "text", "text": "Такой сцены нет."}]),
        ])
        a = A.Assistant(0, panel=FakePanel(), anthropic_client=client)
        r = a.chat(SETTINGS, "кино на сцену Кино")
        self.assertFalse(r["changed"])
        self.assertTrue(seen[1]["body"]["messages"][-1]["content"][0]["is_error"])
        self.assertFalse(a.log[1]["ok"])

    def test_haiku_has_no_fallbacks(self):
        client, seen = claude([msg([{"type": "text", "text": "привет"}])])
        a = A.Assistant(0, panel=FakePanel(), anthropic_client=client)
        a.chat({**SETTINGS, "model": "claude-haiku-5-5"}, "привет")
        self.assertNotIn("fallbacks", seen[0]["body"])

    def test_bad_key_rolls_back(self):
        client, _ = claude([(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})])
        a = A.Assistant(0, panel=FakePanel(), anthropic_client=client)
        with self.assertRaises(A.AssistantError) as cm:
            a.chat(SETTINGS, "привет")
        self.assertIn("Ключ API не подошёл", str(cm.exception))
        self.assertEqual(a.history, [])
        self.assertEqual(a.log[-1]["role"], "error")
        self.assertFalse(a.busy)

    def test_no_key(self):
        a = A.Assistant(0, panel=FakePanel())
        with self.assertRaises(A.AssistantError):
            a.chat({**SETTINGS, "api_key": ""}, "привет")

    def test_model_switch_starts_over(self):
        client, seen = claude([msg([{"type": "text", "text": "1"}]), msg([{"type": "text", "text": "2"}])])
        a = A.Assistant(0, panel=FakePanel(), anthropic_client=client)
        a.chat(SETTINGS, "раз")
        a.chat({**SETTINGS, "model": "claude-sonnet-5-5"}, "два")
        self.assertEqual(len(seen[1]["body"]["messages"]), 1)
        self.assertIn("note", [e["role"] for e in a.log])


class OllamaTest(unittest.TestCase):
    def test_tool_loop(self):
        seen = []
        replies = [
            {"message": {"role": "assistant", "content": "<think>хм</think>",
                         "tool_calls": [{"function": {"name": "check_words", "arguments": {"words": ["абракадабра"]}}}]}},
            {"message": {"role": "assistant", "content": "Слова «абракадабра» модель не знает."}},
        ]

        def handler(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json=replies.pop(0))

        http = httpx.Client(transport=httpx.MockTransport(handler))
        a = A.Assistant(0, panel=FakePanel(), http=http)
        r = a.chat({"provider": "ollama", "ollama_url": "http://ollama", "ollama_model": "qwen3"}, "проверь слово")
        self.assertEqual(r["reply"], "Слова «абракадабра» модель не знает.")
        self.assertEqual(seen[0]["messages"][0]["role"], "system")
        self.assertEqual(seen[1]["messages"][-1]["role"], "tool")
        self.assertIn("абракадабра", seen[1]["messages"][-1]["content"])

    def test_missing_model(self):
        http = httpx.Client(transport=httpx.MockTransport(
            lambda r: httpx.Response(404, json={"error": "model 'qwen9' not found"})))
        a = A.Assistant(0, panel=FakePanel(), http=http)
        with self.assertRaises(A.AssistantError) as cm:
            a.chat({"provider": "ollama", "ollama_model": "qwen9"}, "привет")
        self.assertIn("ollama pull qwen9", str(cm.exception))


class KeyHiddenTest(unittest.TestCase):
    def test_public_config_and_clean(self):
        import copy
        cfg = copy.deepcopy(DEFAULTS)
        cfg["assistant"]["api_key"] = "sk-ant-secret"
        pub = public_config(cfg)
        self.assertEqual(pub["assistant"]["api_key"], "")
        self.assertTrue(pub["assistant"]["has_api_key"])
        self.assertNotIn("sk-ant-secret", json.dumps(pub))
        self.assertEqual(clean_changes({"assistant": {"api_key": "", "has_api_key": True}}), {})
        self.assertEqual(clean_changes({"assistant": {"model": "m", "api_key": ""}}), {"assistant": {"model": "m"}})

    def test_export_drops_key_import_keeps_it(self):
        import tempfile
        from pathlib import Path
        from clipper.config import export_config, import_config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('[assistant]\napi_key = "sk-ant-secret"\nmodel = "claude-opus-5-5"\n', "utf-8")
            text = export_config(p)
            self.assertNotIn("sk-ant-secret", text)
            import_config(p, text)
            self.assertIn("sk-ant-secret", p.read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
