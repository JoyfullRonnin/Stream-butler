"""Каждая строка интерфейса панели, которая проходит через t(), должна иметь
английский перевод в I18N.en (clipper/ui/index.html)."""
import re
import unittest
from pathlib import Path

HTML = Path(__file__).resolve().parent.parent / "clipper" / "ui" / "index.html"
STR = r'"((?:[^"\\]|\\.)*)"'


def _parts():
    s = HTML.read_text("utf-8")
    script = s[s.index("<script>"):s.index("</script>")]
    start = script.index("const I18N")
    end = script.index("}};", start)
    return script[start:end], script[end:]


class I18nTest(unittest.TestCase):
    def test_every_string_translated(self):
        dict_src, code = _parts()
        keys = set(re.findall(STR + ":", dict_src))
        need = set(re.findall(r"\bt\(" + STR, code))
        # подписи в массивах (вкладки, схема настроек, эффекты) переводятся через t(переменная)
        for line in code.splitlines():
            if line.strip().startswith("["):
                need |= {m for m in re.findall(STR, line) if re.search("[А-Яа-яЁё]", m)}
        missing = sorted(need - keys)
        self.assertEqual(missing, [], "нет перевода: " + " | ".join(missing))

    def test_no_unused_translations(self):
        dict_src, code = _parts()
        keys = set(re.findall(STR + ":", dict_src))
        unused = sorted(k for k in keys if '"' + k + '"' not in code)
        self.assertEqual(unused, [])


if __name__ == "__main__":
    unittest.main()
