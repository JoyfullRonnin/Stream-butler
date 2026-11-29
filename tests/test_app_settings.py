"""Вкладка «Приложение»: модели речи, обновления, перенос настроек, защита API."""
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from clipper import models, updates
from clipper.config import export_config, import_config
from clipper.ui.server import same_origin


class ModelsTest(unittest.TestCase):
    def test_small_models_filter(self):
        raw = [
            {"name": "vosk-model-small-ru-0.22", "lang": "ru", "lang_text": "Russian", "type": "small",
             "obsolete": "false", "size": 45_000_000, "url": "https://x/vosk-model-small-ru-0.22.zip"},
            {"name": "vosk-model-ru-0.42", "lang": "ru", "lang_text": "Russian", "type": "big",
             "obsolete": "false", "size": 1, "url": "https://x/big.zip"},
            {"name": "vosk-model-small-ru-0.4", "lang": "ru", "type": "small", "obsolete": "true",
             "url": "https://x/old.zip"},
            {"name": "vosk-model-small-en-us-0.15", "lang": "en-us", "lang_text": "English", "type": "small",
             "obsolete": "false", "size": "40000000", "url": "https://x/en.zip"},
        ]
        out = models.small_models(raw)
        self.assertEqual([m["name"] for m in out], ["vosk-model-small-en-us-0.15", "vosk-model-small-ru-0.22"])
        self.assertEqual(out[1]["size_mb"], 45)

    def test_presets(self):
        self.assertEqual(models.preset_for("en-us")["wake_word"], "jarvis")
        self.assertEqual(models.preset_for("ru")["clip_words"], ["клип"])
        self.assertIsNone(models.preset_for("de"))

    def test_extract_and_installed(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            z = d / "m.zip"
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("vosk-model-small-xx-0.1/am/final.mdl", "x")
                f.writestr("vosk-model-small-xx-0.1/conf/model.conf", "x")
            target = models.extract(z, "vosk-model-small-xx-0.1", d / "models")
            self.assertTrue((target / "am" / "final.mdl").exists())
            self.assertEqual(models.installed(d / "models"), ["vosk-model-small-xx-0.1"])
            # во временной папке ничего не осталось
            self.assertEqual([p.name for p in (d / "models").iterdir()], ["vosk-model-small-xx-0.1"])

    def test_extract_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            z = d / "bad.zip"
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("../../evil.txt", "x")
            with self.assertRaises(ValueError):
                models.extract(z, "bad", d / "models")
            self.assertFalse((d / "evil.txt").exists())


class UpdatesTest(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(updates.parse_version("v0.10.2"), (0, 10, 2))
        self.assertTrue(updates.is_newer("v0.2.0", "0.1.9"))
        self.assertTrue(updates.is_newer("0.10.0", "0.9.0"))
        self.assertFalse(updates.is_newer("0.1.0", "0.1.0"))
        self.assertFalse(updates.is_newer("", "0.1.0"))


class TransferTest(unittest.TestCase):
    def test_export_drops_password(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('[obs]\nport = 4455\npassword = "secret"  # пароль\n[voice]\nwake_word = "джарвис"\n', "utf-8")
            text = export_config(p)
            self.assertNotIn("secret", text)
            self.assertEqual(tomllib.loads(text)["voice"]["wake_word"], "джарвис")

    def test_import_keeps_password_and_backup(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('[obs]\npassword = "secret"\n', "utf-8")
            import_config(p, '[obs]\nport = 4460\n[voice]\nwake_word = "jarvis"\n')
            data = tomllib.loads(p.read_text("utf-8"))
            self.assertEqual(data["obs"], {"port": 4460, "password": "secret"})
            self.assertEqual(data["voice"]["wake_word"], "jarvis")
            self.assertIn("secret", (Path(d) / "config.toml.bak").read_text("utf-8"))

    def test_import_rejects_garbage(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text("[obs]\n", "utf-8")
            with self.assertRaises(Exception):
                import_config(p, "это не toml = = =")
            with self.assertRaises(ValueError):
                import_config(p, "[something]\nx = 1\n")
            self.assertEqual(p.read_text("utf-8"), "[obs]\n")


class OriginTest(unittest.TestCase):
    def req(self, origin):
        headers = {} if origin is None else {"Origin": origin}
        return SimpleNamespace(headers=headers, host="127.0.0.1:8765")

    def test_same_origin(self):
        self.assertTrue(same_origin(self.req(None)))
        self.assertTrue(same_origin(self.req("http://127.0.0.1:8765")))
        self.assertFalse(same_origin(self.req("https://evil.example")))
        self.assertFalse(same_origin(self.req("http://127.0.0.1:9999")))
        self.assertFalse(same_origin(self.req("null")))


if __name__ == "__main__":
    unittest.main()


class SetupNeededTest(unittest.TestCase):
    def test_flag(self):
        from clipper.config import save_config, setup_needed
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            self.assertTrue(setup_needed(p))                 # конфига ещё нет
            save_config(p, {"voice": {"gain_db": 3}})        # первый шаг мастера
            self.assertTrue(setup_needed(p))                 # бросили мастер: покажем снова
            save_config(p, {"ui": {"setup_done": True}})
            self.assertFalse(setup_needed(p))
            p.write_text("[obs]\nport = 4455\n", "utf-8")    # старый конфиг без ключа
            self.assertFalse(setup_needed(p))


class ObsErrorTextTest(unittest.TestCase):
    def test_messages(self):
        from clipper.ui.server import obs_error_text
        self.assertIn("не запущен", obs_error_text(ConnectionRefusedError(10061, "x")))
        self.assertIn("пароль", obs_error_text(Exception("authentication failed")))
        self.assertIn("вовремя", obs_error_text(TimeoutError("timed out")))
