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


def apply_gain(block: np.ndarray, gain: float) -> np.ndarray:
    """Программное усиление int16-блока с обрезкой, чтобы не было переполнения.
    Действует только внутри скрипта: OBS получает исходный сигнал."""
    if gain == 1.0:
        return block
    return np.clip(block.astype(np.float32) * gain, -32768, 32767).astype(np.int16)


class NoiseGate:
    """Шумовой гейт для распознавания: в паузах между фразами глушит звук,
    чтобы Vosk не пытался слышать слова в шуме вентилятора и клавиатуры.

    Порог считается сам: уровень фона (10-й перцентиль за 30 с) + open_db.
    После речи гейт держится открытым hold_seconds, чтобы не съедать концы слов.
    """

    def __init__(self, open_db: float = 8, hold_seconds: float = 0.4,
                 attenuation_db: float = -40, history_seconds: float = 30):
        self.open_db = open_db
        self.hold_blocks = max(1, round(hold_seconds / BLOCK_SECONDS))
        self.att = 10 ** (attenuation_db / 20)
        self.hist: deque[float] = deque(maxlen=int(history_seconds / BLOCK_SECONDS))
        self._hold = 0
        self._prev: tuple[np.ndarray, bool] | None = None  # задержка на 1 блок
        self.is_open = True

    def floor(self) -> float | None:
        if len(self.hist) < 20:  # первые 2 секунды без гейта
            return None
        return float(np.percentile(np.fromiter(self.hist, float), 10))

    def process(self, block: np.ndarray, db: float) -> np.ndarray:
        """Возвращает блок с задержкой 100 мс: так гейт успевает открыться
        до начала тихого слова (заглядывает на блок вперёд)."""
        floor = self.floor()
        self.hist.append(db)
        speech = floor is None or db >= floor + self.open_db
        if speech:
            self._hold = self.hold_blocks
            self.is_open = True
        elif self._hold > 0:
            self._hold -= 1
            self.is_open = True
        else:
            self.is_open = False

        prev, self._prev = self._prev, (block, self.is_open)
        if prev is None:
            return np.zeros_like(block)
        prev_block, prev_open = prev
        if prev_open or speech:
            return prev_block
        return (prev_block.astype(np.float32) * self.att).astype(np.int16)


class LoudnessTracker:
    """Ищет моменты, когда голос заметно громче обычного (крик, смех).

    «Обычный» уровень = 80-й перцентиль громкости речи (без пауз)
    за последние 2 минуты.
    """

    def __init__(self, over_db: float, min_db: float, min_seconds: float,
                 history_seconds: float = 120, adapt_seconds: float = 30,
                 adapt_share: float = 0.25):
        self.over_db = over_db
        self.min_db = min_db
        self.min_blocks = max(1, round(min_seconds / BLOCK_SECONDS))
        self.hist: deque[float] = deque(maxlen=int(history_seconds / BLOCK_SECONDS))
        self._recent: deque[bool] = deque(maxlen=int(adapt_seconds / BLOCK_SECONDS))
        self._recent_loud = 0
        self.adapt_share = adapt_share
        self._run = 0
        self._fired = False

    VOICE_OVER_FLOOR_DB = 10   # блок громче фона на столько dB считается речью
    MIN_VOICED_BLOCKS = 30     # ~3 секунды речи, прежде чем ловить крики

    def baseline(self) -> float | None:
        """Уровень обычной речи: 80-й перцентиль только по блокам с речью.

        Паузы между фразами в расчёт не идут, иначе при редкой речи «норма»
        опускается к тишине и любая фраза кажется криком."""
        if len(self.hist) < 50:  # первые ~5 секунд просто копим историю
            return None
        arr = np.fromiter(self.hist, float)
        floor, top = np.percentile(arr, [10, 90])
        if top - floor < self.VOICE_OVER_FLOOR_DB:
            # уровень почти не меняется: скорее всего, это фоновый шум, и речи
            # ещё не было. Считать его нормой нельзя, иначе первая фраза = крик
            return None
        voiced = arr[arr > floor + self.VOICE_OVER_FLOOR_DB]
        if voiced.size < self.MIN_VOICED_BLOCKS:
            return None  # речи пока слишком мало, чтобы понять её обычный уровень
        return float(np.percentile(voiced, 80))

    def feed(self, db: float) -> bool:
        """Возвращает True ровно один раз на каждый громкий эпизод."""
        base = self.baseline()
        loud = base is not None and db >= max(base + self.over_db, self.min_db)
        if loud:
            self._run += 1
        else:
            self._run = 0
            self._fired = False
        if len(self._recent) == self._recent.maxlen and self._recent[0]:
            self._recent_loud -= 1
        self._recent.append(loud)
        self._recent_loud += loud
        # Редкие громкие эпизоды (смех, крик) не поднимают «норму», иначе
        # частые крики делают детектор глухим. Но если «громко» больше
        # adapt_share времени за последние adapt_seconds, это уже новая норма
        # (например, подняли усиление микрофона).
        new_normal = self._recent_loud > self.adapt_share * self._recent.maxlen
        self.hist.append(base if loud and not new_normal else db)
        if self._run >= self.min_blocks and not self._fired:
            self._fired = True
            return True
        return False


def phrase_confidence(result: dict) -> float | None:
    """Наименьшая уверенность Vosk среди распознанных слов (без [unk]).
    В режиме команд Vosk всегда выбирает ближайшее слово из списка, поэтому
    обычная речь иногда превращается в «маркер», но с низкой уверенностью."""
    confs = [w.get("conf", 1.0) for w in result.get("result", [])
             if w.get("word") != "[unk]"]
    return min(confs) if confs else None


def command_table(voice_cfg: dict, scenes: dict | None = None) -> dict[str, str]:
    """Слово команды -> действие: "clip", "marker" или "scene:<имя сцены OBS>"."""
    table = {w.lower(): "clip" for w in voice_cfg.get("clip_words", [])}
    table.update({w.lower(): "marker" for w in voice_cfg.get("marker_words", [])})
    for word, scene in (scenes or {}).items():
        table.setdefault(word.lower(), f"scene:{scene}")
    return table


def match_command(text: str, wake_word: str, clip_words: list[str],
                  marker_words: list[str], max_words: int = 0) -> str | None:
    """'клип' / 'маркер' по распознанной фразе (обёртка над match_action)."""
    table = command_table({"clip_words": clip_words, "marker_words": marker_words})
    return match_action(text, wake_word, table, max_words)


def match_action(text: str, wake_word: str, table: dict[str, str],
                 max_words: int = 0, standalone: bool = False) -> str | None:
    """Ищет в распознанной фразе слово команды и возвращает действие из table.
    Слова сравниваются по началу (стему): 'клип' ловит 'клипа'.

    С wake_word команда должна идти сразу за ним: «джарвис клип».
    standalone: вся фраза между паузами должна быть только «джарвис клип»
    (допускается один неразборчивый звук [unk]). В режиме команд модель
    подгоняет обычную речь под слова из списка, и в длинной фразе пара
    «джарвис + команда» может сложиться случайно — это её отсекает.
    Без wake_word команда должна быть короткой фразой (не длиннее max_words
    слов), чтобы «вчера смотрел клипы на ютубе» не создавало клип.
    0 = без ограничения."""
    def kind_of(w: str) -> str | None:
        for key, action in table.items():
            if w.startswith(key):
                return action
        return None

    words = text.lower().split()
    if wake_word:
        ww = wake_word.lower()
        if standalone:
            real = [w for w in words if w != "[unk]"]
            if len(real) != 2 or len(words) - len(real) > 1:
                return None
            return kind_of(real[1]) if real[0].startswith(ww) else None
        # команда должна идти сразу за словом-активатором: «джарвис клип»
        for w, nxt in zip(words, words[1:]):
            if w.startswith(ww) and (kind := kind_of(nxt)):
                return kind
        return None
    if max_words and len(words) > max_words:
        return None
    for w in words:
        if kind := kind_of(w):
            return kind
    return None


def command_word(text: str, wake_word: str) -> str:
    """Слово команды из распознанной фразы: следующее после активатора."""
    words = [w for w in text.lower().split() if w != "[unk]"]
    if wake_word:
        for w, nxt in zip(words, words[1:]):
            if w.startswith(wake_word.lower()):
                return nxt
    return words[-1] if words else ""


def _similar(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio()


def _first_sound(word: str) -> str:
    """Первый звук слова: «джарвис» и «жадность» оба начинаются на «ж»."""
    w = word.lower()
    if w.startswith("дж"):
        w = w[1:]
    return {"ш": "ж", "щ": "ж", "ч": "ж"}.get(w[:1], w[:1])


def verify_phrase(free_text: str, wake_word: str, cmd: str, min_ratio: float = 0.6) -> bool:
    """Перепроверка свободным распознаванием (без списка слов).

    Слово команды должно быть услышано уверенно: оно обычное («клип», «повтор»),
    и свободное распознавание пишет его точно. Активатор — редкое слово, его
    свободное распознавание часто заменяет на похожее («джарвис» -> «жадность»,
    «женой»), поэтому для него хватает похожего слова или слова на тот же звук
    прямо перед командой."""
    words = free_text.lower().split()
    if not words:
        return False

    def like(w: str, t: str) -> bool:
        return w.startswith(t) or (t.startswith(w) and len(w) >= 3) or _similar(w, t) >= min_ratio

    cmd_at = [i for i, w in enumerate(words) if like(w, cmd.lower())] if cmd else [len(words)]
    if not cmd_at:
        return False
    if not wake_word:
        return True
    ww = wake_word.lower()
    if any(_similar(w, ww) >= min_ratio for w in words):
        return True
    # «женой запись повтор»: свободное распознавание может разбить «джарвис»
    # на два слова, поэтому смотрим два слова перед командой
    target = _first_sound(ww)
    return any(_first_sound(words[j]) == target
               for i in cmd_at for j in range(max(0, i - 2), i))


def vocab_check(model_path: str) -> None:
    """Выполняется в отдельном процессе: Vosk пишет в stderr, каких слов
    из грамматики (JSON на stdin) нет в словаре модели."""
    import sys
    from vosk import KaldiRecognizer, Model, SetLogLevel
    SetLogLevel(0)
    KaldiRecognizer(Model(model_path), SAMPLE_RATE, sys.stdin.buffer.read().decode("utf-8"))


def missing_words(model_path: str, words: list[str]) -> list[str]:
    """Слова, которых нет в словаре модели. Vosk пишет о них только в stderr
    своей DLL (у неё на Windows свой stderr, из Python его не перехватить),
    поэтому проверяем в отдельном процессе."""
    import re
    import subprocess
    import sys
    try:
        model_path = str(Path(model_path).resolve())  # у подпроцесса другая папка
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--vocab-check", model_path]
        else:
            cmd = [sys.executable, "-m", "clipper", "--vocab-check", model_path]
        r = subprocess.run(cmd, cwd=str(Path(__file__).resolve().parent.parent)
                           if not getattr(sys, "frozen", False) else None,
                           input=json.dumps(words, ensure_ascii=False).encode("utf-8"),
                           capture_output=True, timeout=60)
    except Exception:
        return []
    log = r.stderr.decode("utf-8", "replace")
    return list(dict.fromkeys(re.findall(r"missing in vocabulary: '([^']+)'", log)))


def _grammar_recognizer(model, grammar: list[str], model_path: str):
    from vosk import KaldiRecognizer
    rec = KaldiRecognizer(model, SAMPLE_RATE, json.dumps(grammar, ensure_ascii=False))
    return rec, missing_words(model_path, grammar)


def command_grammar(voice_cfg: dict, extra_words: list[str] | tuple = ()) -> list[str] | None:
    """Словарь для Vosk: слова команд + extra_words (слова сцен) + wake_word
    + [unk]. None = свободная речь."""
    words = [w.lower() for w in voice_cfg.get("grammar", [])]
    if not words:
        return None
    # слова клипа и маркера нужны всегда, даже если их забыли вписать в grammar
    words += [w.lower() for w in voice_cfg.get("clip_words", [])]
    words += [w.lower() for w in voice_cfg.get("marker_words", [])]
    words += [w.lower() for w in extra_words]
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
    on_level(db), on_loud(), on_text(text), on_command(kind, text).
    kind: "clip", "marker" или "scene:<имя сцены>"."""

    def __init__(self, voice_cfg: dict, auto_cfg: dict, *,
                 on_command: Callable[[str, str], None],
                 on_loud: Callable[[], None] | None = None,
                 on_text: Callable[[str], None] | None = None,
                 on_level: Callable[[float], None] | None = None,
                 on_state: Callable[..., None] | None = None,
                 scenes: dict | None = None,
                 extra_actions: dict | None = None):
        self.vc = voice_cfg
        self.on_state = on_state or (lambda ok, err="": None)
        self.actions = command_table(voice_cfg, scenes)
        # прочие голосовые команды (повтор, тишина, смерть…): слово -> действие
        for word, action in (extra_actions or {}).items():
            self.actions.setdefault(word.lower(), action)
        self.gain = 10 ** (float(voice_cfg.get("gain_db", 0)) / 20)
        self.on_command = on_command
        self.on_loud = on_loud
        self.on_text = on_text
        self.on_level = on_level
        self.loud = LoudnessTracker(auto_cfg["loud_db_over_baseline"],
                                    auto_cfg["loud_min_db"],
                                    auto_cfg["loud_min_seconds"])
        self.gate = NoiseGate(voice_cfg.get("noise_gate_db", 8)) \
            if voice_cfg.get("noise_gate") else None
        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._last_cmd = 0.0
        self.recognizer = None
        self.verifier = None
        self._free: deque[tuple[float, str]] = deque(maxlen=6)  # что слышит «свободный»
        if voice_cfg["enabled"]:
            words = list(scenes or {}) + list(extra_actions or {})
            grammar = command_grammar(voice_cfg, words)
            self.recognizer, model = self._load_vosk(voice_cfg["model_path"], grammar)
            if grammar and voice_cfg.get("verify"):
                # второй распознаватель без списка слов: перепроверяет команды
                from vosk import KaldiRecognizer
                self.verifier = KaldiRecognizer(model, SAMPLE_RATE)
                print("[voice] перепроверка команд свободным распознаванием включена")

    @staticmethod
    def _load_vosk(model_path: str, grammar: list[str] | None):
        from vosk import KaldiRecognizer, Model, SetLogLevel
        SetLogLevel(-1)
        if not Path(model_path).exists():
            raise FileNotFoundError(
                f"Модель распознавания речи не найдена: {model_path}. Скачайте её в панели: "
                f"вкладка «Приложение» → «Язык речи» (или пройдите мастер настройки)")
        print("[voice] загружаю модель распознавания…")
        model = Model(model_path)
        if grammar:
            # распознаём только слова команд, всё остальное станет [unk]:
            # точнее и быстрее, чем свободная речь
            rec, missing = _grammar_recognizer(model, grammar, model_path)
            known = [w for w in grammar[:-1] if w not in missing]
            print(f"[voice] режим команд: {', '.join(known)}")
            if missing:
                print(f"[voice] ВНИМАНИЕ: модель не знает слова {', '.join(missing)}, "
                      f"они не будут распознаваться. Убери их из grammar в config.toml")
        else:
            rec = KaldiRecognizer(model, SAMPLE_RATE)
        rec.SetWords(True)  # нужна уверенность по каждому слову
        return rec, model

    def _callback(self, indata, frames, t, status):
        try:
            self._q.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass  # обработка не успевает — пропускаем блок

    def _process(self, block: np.ndarray) -> None:
        block = apply_gain(block, self.gain)
        db = rms_db(block)
        if self.on_level:
            self.on_level(db)
        if self.loud.feed(db) and self.on_loud:
            self.on_loud()
        if self.gate:  # громкость меряем по исходному звуку, гейт только для Vosk
            block = self.gate.process(block, db)
        data = block.tobytes()
        if self.verifier and self.verifier.AcceptWaveform(data):
            free = json.loads(self.verifier.Result()).get("text", "")
            if free:
                self._free.append((time.time(), free))
        if self.recognizer and self.recognizer.AcceptWaveform(data):
            res = json.loads(self.recognizer.Result())
            text = res.get("text", "")
            if not text or all(w == "[unk]" for w in text.split()):
                return
            conf = phrase_confidence(res)
            if self.on_text:
                self.on_text(text if conf is None else f"{text} (уверенность {conf:.2f})")
            self._handle_phrase(text, conf)

    def _reject(self, text: str, why: str) -> None:
        """Отклонённая команда: видно и в тесте микрофона, и в ленте панели."""
        msg = f"[voice] «{text}» не принято: {why}"
        if self.on_text:
            self.on_text(msg)
        else:
            print(msg)

    def _handle_phrase(self, text: str, conf: float | None) -> None:
        vc, ww = self.vc, self.vc["wake_word"]
        standalone = bool(ww) and vc.get("standalone_command", True)
        kind = match_action(text, ww, self.actions, vc["max_command_words"], standalone)
        if not kind:
            # сказали бы без проверки «отдельной фразой» — объясняем, почему нет
            if standalone and match_action(text, ww, self.actions, vc["max_command_words"]):
                self._reject(text, "команда внутри длинной фразы, нужна отдельная фраза")
            return
        min_conf = vc["min_confidence"]
        if conf is not None and conf < min_conf:
            self._reject(text, f"уверенность {conf:.2f} < {min_conf}")
            return
        now = time.time()
        if self.verifier:
            heard = " ".join(t for ts, t in self._free if now - ts <= 4)
            heard += " " + json.loads(self.verifier.PartialResult()).get("partial", "")
            heard = heard.strip()
            if not verify_phrase(heard, ww, command_word(text, ww), vc.get("verify_similarity", 0.6)):
                self._reject(text, f"перепроверка услышала «{heard or '…'}»")
                return
            if self.on_text:
                self.on_text(f"перепроверка: «{heard}» — ок")
            self._free.clear()
        if now - self._last_cmd >= vc["debounce_seconds"]:
            self._last_cmd = now
            self.on_command(kind, text)

    def _run(self) -> None:
        import sounddevice as sd
        try:
            device = find_device(self.vc["device"])
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                blocksize=BLOCK, device=device, callback=self._callback):
                print("[mic] микрофон слушается")
                self.on_state(True)
                while not self._stop.is_set():
                    try:
                        block = self._q.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    try:
                        self._process(block)
                    except Exception as e:
                        print(f"[mic] ошибка обработки: {e}")
        except Exception as e:  # микрофон не найден, занят и т.п.
            print(f"[mic] микрофон не запустился: {e}")
            self.on_state(False, str(e)[:200])

    def start(self) -> threading.Thread:
        th = threading.Thread(target=self._run, name="mic", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()
