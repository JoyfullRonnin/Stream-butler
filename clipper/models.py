"""Модели распознавания речи Vosk: каталог, установленные, загрузка.

Каталог берётся с alphacephei.com (тот же список, что на странице моделей).
В панели показываем только малые модели: они быстрые и весят 40–100 МБ.
Модели лежат в папке models внутри папки данных.
"""
from __future__ import annotations

import asyncio
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Callable

MODEL_LIST_URL = "https://alphacephei.com/vosk/models/model-list.json"
MODELS_DIR = Path("models")  # относительно папки данных (она текущая)

# если сайт недоступен: хотя бы русская и английская
FALLBACK = [
    {"name": "vosk-model-small-ru-0.22", "lang": "ru", "lang_text": "Russian", "size_mb": 45,
     "url": "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip"},
    {"name": "vosk-model-small-en-us-0.15", "lang": "en-us", "lang_text": "English", "size_mb": 40,
     "url": "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"},
]

# слова команд по умолчанию для языков, где мы их знаем
PRESETS: dict[str, dict] = {
    "ru": {"wake_word": "джарвис", "clip_words": ["клип"], "marker_words": ["маркер"],
           "grammar": ["клип", "маркер"], "replay": "повтор", "mute": "тишина",
           "hide": "скрыть", "deaths": "смерть"},
    "en": {"wake_word": "jarvis", "clip_words": ["clip"], "marker_words": ["marker"],
           "grammar": ["clip", "marker"], "replay": "replay", "mute": "silence",
           "hide": "hide", "deaths": "death"},
}


def preset_for(lang: str) -> dict | None:
    """ru → ru, en-us / en-in → en."""
    return PRESETS.get((lang or "").lower().split("-")[0])


def small_models(raw: list[dict]) -> list[dict]:
    """Из каталога alphacephei: только актуальные малые модели, по языку."""
    out = []
    for m in raw:
        if str(m.get("type")) != "small" or str(m.get("obsolete")).lower() == "true":
            continue
        name, url = str(m.get("name", "")), str(m.get("url", ""))
        if not name or not url.endswith(".zip"):
            continue
        try:
            size = round(float(m.get("size", 0)) / 1e6)
        except (TypeError, ValueError):
            size = 0
        out.append({"name": name, "lang": str(m.get("lang", "")),
                    "lang_text": str(m.get("lang_text", "")) or str(m.get("lang", "")),
                    "size_mb": size, "url": url})
    out.sort(key=lambda m: (m["lang_text"].lower(), m["name"]))
    return out


async def fetch_catalog(http) -> list[dict]:
    try:
        r = await http.get(MODEL_LIST_URL, timeout=15, follow_redirects=True)
        r.raise_for_status()
        models = small_models(r.json())
        return models or FALLBACK
    except Exception:
        return FALLBACK


def installed(models_dir: Path = MODELS_DIR) -> list[str]:
    """Папки моделей, которые уже скачаны (в модели Vosk есть папка am или conf)."""
    if not models_dir.is_dir():
        return []
    return sorted(p.name for p in models_dir.iterdir()
                  if p.is_dir() and ((p / "am").exists() or (p / "conf").exists()))


def extract(zip_path: Path, name: str, models_dir: Path = MODELS_DIR) -> Path:
    """Распаковывает архив модели. В архиве одна папка с именем модели;
    распаковываем во временную папку и переносим, чтобы не оставить
    полмодели, если что-то пойдёт не так."""
    models_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=models_dir) as tmp:
        with zipfile.ZipFile(zip_path) as z:
            root = Path(tmp).resolve()
            for member in z.namelist():  # защита от путей вида ../../
                if not (root / member).resolve().is_relative_to(root):
                    raise ValueError(f"подозрительный путь в архиве: {member}")
            z.extractall(tmp)
        inner = Path(tmp) / name
        if not inner.is_dir():
            dirs = [p for p in Path(tmp).iterdir() if p.is_dir()]
            if len(dirs) != 1:
                raise ValueError("в архиве нет папки модели")
            inner = dirs[0]
        target = models_dir / name
        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(inner), str(target))
    return target


async def download(http, model: dict, on_progress: Callable[[float], None],
                   models_dir: Path = MODELS_DIR) -> Path:
    """Скачивает и распаковывает модель. on_progress получает 0..1."""
    models_dir.mkdir(parents=True, exist_ok=True)
    zip_path = models_dir / f"{model['name']}.zip.part"
    try:
        async with http.stream("GET", model["url"], timeout=60, follow_redirects=True) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done, last = 0, -1.0
            with zip_path.open("wb") as f:
                async for chunk in r.aiter_bytes(1 << 16):
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        p = done / total
                        if p - last >= 0.02:
                            on_progress(p)
                            last = p
        return await asyncio.to_thread(extract, zip_path, model["name"], models_dir)
    finally:
        zip_path.unlink(missing_ok=True)
