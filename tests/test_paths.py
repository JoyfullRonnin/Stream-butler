import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipper import paths


class PathsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.appdata = Path(self.tmp.name) / "Roaming"
        self.appdata.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "STREAMBUTLER_HOME"}
        env["APPDATA"] = str(self.appdata)
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        self.env.stop()
        self.tmp.cleanup()

    def test_default_home_in_appdata(self):
        self.assertEqual(paths.data_home(), self.appdata / "StreamButler")

    def test_home_from_env(self):
        d = Path(self.tmp.name) / "env"
        with mock.patch.dict(os.environ, {"STREAMBUTLER_HOME": str(d)}):
            self.assertEqual(paths.data_home(), d.resolve())
            self.assertEqual(paths.personal_overlays(), d.resolve() / "overlays")

    def test_pointer_chooses_home(self):
        d = Path(self.tmp.name) / "D" / "Butler data"
        paths.set_data_home(d)
        self.assertEqual(paths.data_home(), d.resolve())
        # указатель от установщика: UTF-8 с BOM
        (self.appdata / "StreamButler" / "location.txt").write_text("﻿" + str(d) + "\r\n", "utf-8")
        self.assertEqual(paths.data_home(), d)
        paths.set_data_home(self.appdata / "StreamButler")
        self.assertFalse((self.appdata / "StreamButler" / "location.txt").exists())

    def test_migrate_moves_data_once(self):
        old, home = Path(self.tmp.name) / "old", Path(self.tmp.name) / "home"
        old.mkdir()
        (old / "config.toml").write_text("[obs]\n", "utf-8")
        (old / "twitch_tokens.json").write_text("{}", "utf-8")
        (old / "models" / "m").mkdir(parents=True)
        (old / "extras" / "overlays").mkdir(parents=True)
        (old / "extras" / "overlays" / "brb.html").write_text("x", "utf-8")
        moved = paths.migrate(old, home)
        self.assertIn("config.toml", moved)
        self.assertIn("models", moved)
        self.assertTrue((home / "models" / "m").is_dir())
        self.assertTrue((home / "overlays" / "brb.html").exists())
        self.assertFalse((old / "config.toml").exists())
        (old / "config.toml").write_text("new", "utf-8")
        self.assertEqual(paths.migrate(old, home), [])
        self.assertEqual((home / "config.toml").read_text("utf-8"), "[obs]\n")

    def test_enter_home_takes_data_of_old_name(self):
        old = self.appdata / "StreamClipper"
        (old / "overlays").mkdir(parents=True)
        (old / "config.toml").write_text("[obs]\n", "utf-8")
        (old / "overlays" / "watch.html").write_text("w", "utf-8")
        with mock.patch.object(paths, "is_frozen", return_value=True):
            home, moved = paths.enter_home()
        self.assertEqual(home, self.appdata / "StreamButler")
        self.assertIn("config.toml", moved)
        self.assertTrue((home / "overlays" / "watch.html").exists())
        self.assertEqual(Path.cwd().resolve(), home.resolve())

    def test_relocate_moves_everything(self):
        home = paths.data_home()
        (home / "models" / "ru").mkdir(parents=True)
        (home / "config.toml").write_text("[obs]\n", "utf-8")
        new = Path(self.tmp.name) / "D" / "Stream Butler"
        self.assertEqual(paths.relocate(new), new.resolve())
        self.assertEqual(paths.data_home(), new.resolve())
        self.assertTrue((new / "config.toml").exists())
        self.assertTrue((new / "models" / "ru").is_dir())
        self.assertFalse((home / "config.toml").exists())
        self.assertTrue((home / "location.txt").exists())  # указатель остаётся
        # и обратно в папку по умолчанию
        paths.relocate(home)
        self.assertEqual(paths.data_home(), home)
        self.assertTrue((home / "config.toml").exists())
        self.assertFalse((home / "location.txt").exists())

    def test_relocate_refuses_bad_targets(self):
        home = paths.data_home()
        home.mkdir(parents=True)
        (home / "config.toml").write_text("", "utf-8")
        with self.assertRaises(ValueError):
            paths.relocate("relative/dir")
        with self.assertRaises(ValueError):
            paths.relocate(home / "inside")
        busy = Path(self.tmp.name) / "busy"
        busy.mkdir()
        (busy / "config.toml").write_text("", "utf-8")
        with self.assertRaises(ValueError):
            paths.relocate(busy)


if __name__ == "__main__":
    unittest.main()
