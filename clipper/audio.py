"""Микрофон: голосовые команды (Vosk, офлайн) и детектор громких моментов."""
from __future__ import annotations

import json
import math
import queue
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

import numpy as np

SAMPLE_RATE = 16000
BLOCK_SECONDS = 0.1
BLOCK = int(SAMPLE_RATE * BLOCK_SECONDS)


def rms_db(block: np.ndarray) -> float:
    x = block.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
    return 20 * math.log10(rms + 1e-9)


class LoudnessTracker:
    """Ищет моменты, когда голос заметно громче обычного (крик, смех).

    «Обычный» уровень = 80-й перцентиль громкости за последние 2 минуты,
    то есть примерно уровень обычной речи, а не тишины.
    """

    def __init__(self, over_db: float, min_db: float, min_seconds: float,
                 history_seconds: float = 120, adapt_seconds: float = 10):
        self.over_db = over_db
        self.adapt_seconds = adapt_seconds
        self.min_db = min_db
        self.min_blocks = max(1, round(min_seconds / BLOCK_SECONDS))
        self.hist: deque[float] = deque(maxlen=int(history_seconds / BLOCK_SECONDS))
        self._run = 0
        self._fired = False

    def baseline(self) -> float | None:
        if len(self.hist) < 50:  # первые ~5 секунд просто копим историю
            return None
        return float(np.percentile(np.fromiter(self.hist, float), 80))

    def feed(self, db: float) -> bool:
        """Возвращает True ровно один раз на каждый громкий эпизод."""
        base = self.baseline()
        loud = base is not None and db >= max(base + self.over_db, self.min_db)
        if loud:
            self._run += 1
        else:
            self._run = 0
            self._fired = False
        # Короткие громкие эпизоды (смех, крик) не поднимают «норму», иначе
        # частые крики делают детектор глухим. Если громко дольше
        # adapt_seconds, это новая норма (например, подняли усиление микрофона).
        if loud and self._run * BLOCK_SECONDS < self.adapt_seconds:
            self.hist.append(base)
        else:
            self.hist.append(db)
        if self._run >= self.min_blocks and not self._fired:
            self._fired = True
            return True
        return False


def match_command(text: str, wake_word: str, clip_words: list[str],
                  marker_words: list[str], max_words: int = 0) -> str | None:
    """'клип' / 'маркер' по распознанной фразе. Слова сравниваются по началу
    (стему): 'клип' ловит 'клипни', 'клипа'; 'метк' ловит 'метку'.

    Без wake_word команда должна быть короткой фразой (не длиннее max_words
    слов), чтобы «вчера смотрел клипы на ютубе» не создавало клип.
    0 = без ограничения."""
    words = text.lower().split()
    if wake_word:
        ww = wake_word.lower()
        idx = next((i for i, w in enumerate(words) if w.startswith(ww)), None)
        if idx is None:
            return None
        words = words[idx + 1:]
    elif max_words and len(words) > max_words:
        return None
    for w in words:
        if any(w.startswith(k.lower()) for k in clip_words):
            return "clip"
        if any(w.startswith(k.lower()) for k in marker_words):
            return "marker"
    return None


def command_grammar(voice_cfg: dict) -> list[str] | None:
    """Словарь для Vosk: слова команд + wake_word + [unk]. None = свободная речь."""
    words = [w.lower() for w in voice_cfg.get("grammar", [])]
    if not words:
        return None
    ww = voice_cfg.get("wake_word", "").lower()
    if ww and ww not in words:
        words.insert(0, ww)
    return list(dict.fromkeys(words)) + ["[unk]"]


def find_device(spec: str):
    """'' = устройство по умолчанию; число = индекс; иначе часть имени."""
    if not spec:
        return None
    if str(spec).isdigit():
        return int(spec)
    import sounddevice as sd
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and str(spec).lower() in d["name"].lower():
            return i
    raise ValueError(f"Микрофон '{spec}' не найден. Запусти: python -m clipper --devices")


def list_devices() -> None:
    import sounddevice as sd
    default_in = sd.default.device[0]
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            mark = "  <- по умолчанию" if i == default_in else ""
            print(f"{i:3d}: {d['name']}{mark}")


class MicListener:
    """Читает микрофон в отдельном потоке и вызывает колбэки:
    on_level(db), on_loud(), on_text(text), on_command(kind, text)."""

    def __init__(self, voice_cfg: dict, auto_cfg: dict, *,
                 on_command: Callable[[str, str], None],
                 on_loud: Callable[[], None] | None = None,
                 on_text: Callable[[str], None] | None = None,
                 on_level: Callable[[float], None] | None = None):
        self.vc = voice_cfg
        self.on_command = on_command
        self.on_loud = on_loud
        self.on_text = on_text
        self.on_level = on_level
        self.loud = LoudnessTracker(auto_cfg["loud_db_over_baseline"],
                                    auto_cfg["loud_min_db"],
                                    auto_cfg["loud_min_seconds"])
        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._last_cmd = 0.0
        self.recognizer = None
        if voice_cfg["enabled"]:
            self.recognizer = self._load_vosk(voice_cfg["model_path"],
                                              command_grammar(voice_cfg))

    @staticmethod
    def _load_vosk(model_path: str, grammar: list[str] | None):
        from vosk import KaldiRecognizer, Model, SetLogLevel
        SetLogLevel(-1)
        if not Path(model_path).exists():
            raise FileNotFoundError(
                f"Модель Vosk не найдена: {model_path}. Запусти setup.bat "
                f"или скачай vosk-model-small-ru-0.22 в папку models/")
        print("[voice] загружаю модель распознавания…")
        model = Model(model_path)
        if grammar:
            # распознаём только слова команд, всё остальное станет [unk]:
            # точнее и быстрее, чем свободная речь
            print(f"[voice] режим команд: {', '.join(grammar[:-1])}")
            return KaldiRecognizer(model, SAMPLE_RATE, json.dumps(grammar, ensure_ascii=False))
        return KaldiRecognizer(model, SAMPLE_RATE)

    def _callback(self, indata, frames, t, status):
        try:
            self._q.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass  # обработка не успевает — пропускаем блок

    def _process(self, block: np.ndarray) -> None:
        db = rms_db(block)
        if self.on_level:
            self.on_level(db)
        if self.loud.feed(db) and self.on_loud:
            self.on_loud()
        if self.recognizer and self.recognizer.AcceptWaveform(block.tobytes()):
            text = json.loads(self.recognizer.Result()).get("text", "")
            if not text or all(w == "[unk]" for w in text.split()):
                return
            if self.on_text:
                self.on_text(text)
            kind = match_command(text, self.vc["wake_word"],
                                 self.vc["clip_words"], self.vc["marker_words"],
                                 self.vc["max_command_words"])
            now = time.time()
            if kind and now - self._last_cmd >= self.vc["debounce_seconds"]:
                self._last_cmd = now
                self.on_command(kind, text)

    def _run(self) -> None:
        import sounddevice as sd
        device = find_device(self.vc["device"])
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                            blocksize=BLOCK, device=device, callback=self._callback):
            print("[mic] микрофон слушается")
            while not self._stop.is_set():
                try:
                    block = self._q.get(timeout=0.5)
                except queue.Empty:
                    continue
                try:
                    self._process(block)
                except Exception as e:
                    print(f"[mic] ошибка обработки: {e}")

    def start(self) -> threading.Thread:
        th = threading.Thread(target=self._run, name="mic", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()
