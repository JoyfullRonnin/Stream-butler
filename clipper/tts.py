"""Озвучка сообщений зрителей (награда «Сказать голосом»).

Голоса (engine):
- windows: голоса Windows, бесплатно и без интернета. Старые (SAPI, System.Speech)
  и новые (OneCore, Windows.Media.SpeechSynthesis: например, русский Pavel);
  у новых id начинается с "onecore:". Пакеты вроде RHVoice ставятся как
  голоса SAPI и появляются в списке сами;
- edge: нейросетевые голоса Microsoft Edge («Читать вслух»), бесплатно и без
  ключа, но через интернет и неофициально: сервис могут закрыть или поменять;
- elevenlabs: свой ключ стримера.
Если Edge или ElevenLabs не сработали, сообщение читает голос Windows.

Голоса для зрителей (presets): именованные «персонажи» — движок, голос,
скорость и высота. Зритель выбирает себе персонажа командой в чате
(!голос дмитрий), выбор хранится в tts_voices.json. Награда может читать
всегда одним персонажем (его имя в поле «цель» награды).

Сообщения идут по очереди. Куда идёт звук (настройка output):
- "device": устройство вывода Windows по умолчанию, как и другие звуки
  программы; зрители услышат, если OBS захватывает «Звук рабочего стола»;
- "obs": невидимый браузерный источник /overlay/tts в OBS. У озвучки там своя
  дорожка в микшере. Если источник не подключён, звук играет в колонки.

Текст зрителя никогда не попадает в командную строку: PowerShell получает его
через файл, а путь к файлу — через переменную окружения.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape

ELEVEN_URL = "https://api.elevenlabs.io/v1"
ELEVEN_MODELS = [("eleven_flash_v2_5", "Flash v2.5"),
                 ("eleven_multilingual_v2", "Multilingual v2")]
ELEVEN_RATE = 22050          # pcm_22050 есть на всех тарифах
EDGE_RATE = 24000            # Edge отдаёт MP3 24 кГц
ENGINES = ("windows", "edge", "elevenlabs")
ONECORE = "onecore:"         # префикс id новых голосов Windows
QUEUE_LIMIT = 20
SPEED = (-50, 100)           # скорость персонажа, %
PITCH = (-50, 50)            # высота персонажа, %
RESET_WORDS = {"сброс", "сбросить", "обычный", "reset", "default", "off"}

# если список голосов Edge не загрузился: русские и многоязычные (читают и по-русски)
EDGE_VOICES = [
    {"id": "ru-RU-DmitryNeural", "name": "Dmitry", "lang": "ru-RU", "gender": "Male"},
    {"id": "ru-RU-SvetlanaNeural", "name": "Svetlana", "lang": "ru-RU", "gender": "Female"},
    {"id": "en-US-AndrewMultilingualNeural", "name": "Andrew Multilingual", "lang": "en-US", "gender": "Male"},
    {"id": "en-US-BrianMultilingualNeural", "name": "Brian Multilingual", "lang": "en-US", "gender": "Male"},
    {"id": "en-US-AvaMultilingualNeural", "name": "Ava Multilingual", "lang": "en-US", "gender": "Female"},
    {"id": "en-US-EmmaMultilingualNeural", "name": "Emma Multilingual", "lang": "en-US", "gender": "Female"},
]

URL_RE = re.compile(r"(https?://\S+|www\.\S+|\b\S+\.(?:com|ru|net|org|tv|gg|io|me|xyz|su|рф)\S*)", re.I)
REPEAT_RE = re.compile(r"(.)\1{3,}")

# SSML собирает Python (текст экранирован), язык голоса подставляет PowerShell
LANG_MARK = "__SB_LANG__"

PS_SPEAK = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
if ($env:SB_TTS_VOICE) { $s.SelectVoice($env:SB_TTS_VOICE) }
$s.Rate = [int]$env:SB_TTS_RATE
$s.SetOutputToWaveFile($env:SB_TTS_OUT)
$t = [IO.File]::ReadAllText($env:SB_TTS_IN, [Text.Encoding]::UTF8)
if ($env:SB_TTS_SSML -eq '1') {
  $s.SpeakSsml($t.Replace('__SB_LANG__', $s.Voice.Culture.Name))
} else { $s.Speak($t) }
$s.Dispose()
"""

PS_SPEAK_ONECORE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType = WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
function Wait-Op($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); $task.Wait(); $task.Result }
$v = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices |
  Where-Object DisplayName -eq $env:SB_TTS_VOICE | Select-Object -First 1
if (-not $v) { throw "voice not found: $env:SB_TTS_VOICE" }
$s = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
$s.Voice = $v
$t = [IO.File]::ReadAllText($env:SB_TTS_IN, [Text.Encoding]::UTF8).Replace('__SB_LANG__', $v.Language)
$stream = Wait-Op ($s.SynthesizeSsmlToStreamAsync($t)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
$size = [uint32]$stream.Size
$reader = New-Object Windows.Storage.Streams.DataReader($stream.GetInputStreamAt(0))
$null = Wait-Op ($reader.LoadAsync($size)) ([uint32])
$bytes = New-Object byte[] $size
$reader.ReadBytes($bytes)
[IO.File]::WriteAllBytes($env:SB_TTS_OUT, $bytes)
"""

PS_VOICES = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
foreach ($v in $s.GetInstalledVoices()) { if ($v.Enabled) { 'sapi|' + $v.VoiceInfo.Name + '|' + $v.VoiceInfo.Culture.Name } }
try {
  $null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
  foreach ($v in [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices) { 'onecore|' + $v.DisplayName + '|' + $v.Language }
} catch {}
"""


class TtsError(Exception):
    pass


# ------------------------------------------------------------------ текст
def clean_text(text: str, cfg: dict) -> str | None:
    """Текст для озвучки или None, если сообщение читать нельзя."""
    text = " ".join((text or "").split())
    if cfg.get("filter_links", True):
        text = URL_RE.sub("", text)
    text = " ".join(REPEAT_RE.sub(lambda m: m.group(1) * 3, text).split())
    low = text.lower()
    if any(w.strip() and w.strip().lower() in low for w in cfg.get("banned_words") or []):
        return None
    limit = int(cfg.get("max_chars") or 200)
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] or text[:limit]
    return text or None


def phrase(user: str, text: str, cfg: dict) -> str:
    tpl = cfg.get("template") or "{text}"
    return tpl.replace("{user}", user or "").replace("{text}", text).strip(" :,")


def _clamp(v, lo_hi) -> int:
    try:
        v = int(round(float(v or 0)))
    except (TypeError, ValueError):
        v = 0
    return max(lo_hi[0], min(lo_hi[1], v))


def ssml(text: str, speed: int = 0, pitch: int = 0) -> str:
    """SSML с экранированным текстом; язык голоса подставит PowerShell."""
    body = escape(text)
    attrs = []
    if speed:
        attrs.append(f'rate="{speed:+d}%"')
    if pitch:
        attrs.append(f'pitch="{pitch:+d}%"')
    if attrs:
        body = f"<prosody {' '.join(attrs)}>{body}</prosody>"
    return ('<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
            f'xml:lang="{LANG_MARK}">{body}</speak>')


# ------------------------------------------------------------------ голоса
def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def windows_voices() -> list[dict]:
    """Голоса Windows: старые (SAPI) и новые (OneCore, id с префиксом onecore:)."""
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_VOICES],
                             capture_output=True, timeout=30, creationflags=_no_window())
    except (OSError, subprocess.TimeoutExpired):
        return []
    voices = []
    for line in out.stdout.decode("utf-8", "replace").splitlines():
        api, _, rest = line.strip().partition("|")
        name, _, lang = rest.partition("|")
        if not name:
            continue
        vid = ONECORE + name if api == "onecore" else name
        voices.append({"id": vid, "name": name, "lang": lang, "api": api})
    return voices


def synth_windows(text: str, cfg: dict) -> bytes:
    """WAV голосом Windows. cfg: voice, rate (−10…10, как в Windows),
    speed и pitch (% — для персонажей)."""
    voice = cfg.get("voice") or ""
    onecore = voice.startswith(ONECORE)
    rate = _clamp(cfg.get("rate"), (-10, 10))
    speed, pitch = _clamp(cfg.get("speed"), SPEED), _clamp(cfg.get("pitch"), PITCH)
    if onecore:  # у новых голосов скорость только через SSML
        speed, rate = _clamp(speed + rate * 10, SPEED), 0
    use_ssml = onecore or speed or pitch
    with tempfile.TemporaryDirectory(prefix="sb_tts_") as d:
        src, dst = Path(d) / "text.txt", Path(d) / "speech.wav"
        src.write_text(ssml(text, speed, pitch) if use_ssml else text, "utf-8")
        env = {**os.environ, "SB_TTS_IN": str(src), "SB_TTS_OUT": str(dst),
               "SB_TTS_VOICE": voice[len(ONECORE):] if onecore else voice,
               "SB_TTS_RATE": str(rate), "SB_TTS_SSML": "1" if use_ssml else "0"}
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                                PS_SPEAK_ONECORE if onecore else PS_SPEAK],
                               env=env, capture_output=True, timeout=60, creationflags=_no_window())
        except (OSError, subprocess.TimeoutExpired) as e:
            raise TtsError(f"голос Windows недоступен ({e})") from None
        if r.returncode != 0 or not dst.exists():
            err = r.stderr.decode("cp866", "replace").strip().splitlines()
            raise TtsError("голос Windows не сработал: " + (err[0] if err else f"код {r.returncode}"))
        return dst.read_bytes()


def _edge_label(v: dict) -> str:
    name = v.get("ShortName", "")
    short = name.split("-", 2)[-1].replace("Neural", "").replace("Multilingual", " Multilingual")
    return short.strip() or name


def edge_voices() -> list[dict]:
    """Все голоса Edge: сначала русские, потом многоязычные, потом остальные."""
    import edge_tts

    async def fetch():
        return await asyncio.wait_for(edge_tts.list_voices(), 20)
    raw = asyncio.run(fetch())
    voices = [{"id": v["ShortName"], "name": _edge_label(v), "lang": v.get("Locale", ""),
               "gender": v.get("Gender", "")} for v in raw if v.get("ShortName")]

    def order(v):
        return (0 if v["lang"].startswith("ru") else 1 if "Multilingual" in v["id"] else 2, v["lang"], v["name"])
    return sorted(voices, key=order)


def mp3_to_wav(mp3: bytes, rate: int = EDGE_RATE) -> bytes:
    import miniaudio
    dec = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=rate)
    return pcm_to_wav(dec.samples.tobytes(), rate)


EDGE_TIMEOUT = 15.0     # сервис, отказывая, обычно рвёт соединение через ~12 с
EDGE_PAUSE = 180.0      # голос, который не ответил, столько секунд не пробуем
_edge_down: dict[str, float] = {}


def synth_edge(text: str, cfg: dict, tries: int = 1) -> bytes:
    """WAV голосом Microsoft Edge. Сервис бывает нестабилен: отдельные голоса
    подолгу не отвечают. Такой голос на EDGE_PAUSE секунд пропускаем сразу,
    чтобы очередь не ждала (сообщение прочитает голос Windows)."""
    import edge_tts
    voice = cfg.get("edge_voice") or EDGE_VOICES[0]["id"]
    if time.monotonic() < _edge_down.get(voice, 0):
        raise TtsError(f"голос Edge {voice} недавно не ответил")
    speed = _clamp(_clamp(cfg.get("speed"), SPEED) + _clamp(cfg.get("rate"), (-10, 10)) * 10, SPEED)
    pitch = _clamp(cfg.get("pitch"), PITCH)

    async def run() -> bytes:
        c = edge_tts.Communicate(text, voice, rate=f"{speed:+d}%", pitch=f"{round(pitch * 1.5):+d}Hz")
        chunks = [ch["data"] async for ch in c.stream() if ch["type"] == "audio"]
        return b"".join(chunks)

    last: Exception | None = None
    for _ in range(max(1, tries)):
        try:
            mp3 = asyncio.run(asyncio.wait_for(run(), EDGE_TIMEOUT))
            if mp3:
                _edge_down.pop(voice, None)
                return mp3_to_wav(mp3)
            last = TtsError("пустой ответ")
        except Exception as e:  # noqa: BLE001 — сеть, сервис, неверный голос
            last = e
    _edge_down[voice] = time.monotonic() + EDGE_PAUSE
    raise TtsError(f"голос Edge {voice} не ответил ({type(last).__name__})")


# ------------------------------------------------------------------ персонажи
def norm(name: str) -> str:
    return " ".join((name or "").lower().replace("ё", "е").split())


def find_preset(cfg: dict, name: str) -> dict | None:
    key = norm(name)
    if not key:
        return None
    return next((p for p in cfg.get("presets") or [] if norm(p.get("name", "")) == key), None)


def preset_cfg(cfg: dict, preset: dict | None) -> dict:
    """Настройки озвучки с голосом персонажа. Голос Windows по умолчанию
    остаётся в "base": им читаем, если голос персонажа не сработал."""
    if not preset:
        return cfg
    c = {**cfg, "base": {"voice": cfg.get("voice", ""), "rate": cfg.get("rate", 0)}}
    engine = preset.get("engine") if preset.get("engine") in ENGINES else "edge"
    voice = str(preset.get("voice") or "")
    c["engine"], c["rate"] = engine, 0
    c[{"windows": "voice", "edge": "edge_voice", "elevenlabs": "elevenlabs_voice"}[engine]] = voice
    c["speed"], c["pitch"] = _clamp(preset.get("speed"), SPEED), _clamp(preset.get("pitch"), PITCH)
    return c


def clean_presets(items) -> list[dict]:
    """Персонажи из панели: без пустых и повторных имён, значения в пределах."""
    out, seen = [], set()
    for p in items or []:
        if not isinstance(p, dict):
            continue
        name = " ".join(str(p.get("name", "")).split())[:30]
        if not name or norm(name) in seen or norm(name) in RESET_WORDS:
            continue
        seen.add(norm(name))
        engine = p.get("engine") if p.get("engine") in ENGINES else "edge"
        out.append({"name": name, "engine": engine, "voice": str(p.get("voice") or "").strip(),
                    "speed": _clamp(p.get("speed"), SPEED), "pitch": _clamp(p.get("pitch"), PITCH)})
    return out


class ViewerVoices:
    """Какой голос выбрал зритель (tts_voices.json; без пути — только в памяти)."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else None
        self.data: dict[str, str] = {}
        if self.path and self.path.exists():
            try:
                self.data = {str(k): str(v) for k, v in json.loads(self.path.read_text("utf-8")).items()}
            except (OSError, ValueError, AttributeError):
                self.data = {}

    @staticmethod
    def _keys(user_id: str, user: str) -> list[str]:
        keys = [f"twitch:{user_id}"] if user_id else []
        if user:
            keys.append(f"twitch:@{user.lower()}")
        return keys

    def get(self, user_id: str = "", user: str = "") -> str | None:
        return next((self.data[k] for k in self._keys(user_id, user) if k in self.data), None)

    def set(self, user_id: str, user: str, name: str | None) -> None:
        keys = self._keys(user_id, user)
        for k in keys:
            self.data.pop(k, None)
        if name and keys:
            self.data[keys[0]] = name
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), "utf-8")
            tmp.replace(self.path)




def eleven_voices(http, key: str) -> list[dict]:
    r = http.get(f"{ELEVEN_URL}/voices", headers={"xi-api-key": key}, timeout=20)
    if r.status_code == 401:
        raise TtsError("ключ ElevenLabs не подошёл")
    r.raise_for_status()
    return sorted(({"id": v["voice_id"], "name": v.get("name", v["voice_id"])} for v in r.json().get("voices", [])),
                  key=lambda v: v["name"].lower())


def synth_eleven(http, text: str, cfg: dict) -> bytes:
    """WAV голосом ElevenLabs (сырой PCM 16 бит, оборачиваем сами)."""
    key, voice = (cfg.get("elevenlabs_key") or "").strip(), cfg.get("elevenlabs_voice") or ""
    if not key or not voice:
        raise TtsError("для ElevenLabs нужны ключ и голос")
    r = http.post(f"{ELEVEN_URL}/text-to-speech/{voice}", params={"output_format": f"pcm_{ELEVEN_RATE}"},
                  headers={"xi-api-key": key}, timeout=60,
                  json={"text": text, "model_id": cfg.get("elevenlabs_model") or ELEVEN_MODELS[0][0]})
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
            msg = detail.get("message") if isinstance(detail, dict) else str(detail)
        except ValueError:
            msg = r.text[:200]
        raise TtsError(f"ElevenLabs: {msg or r.status_code}")
    return pcm_to_wav(r.content, ELEVEN_RATE)


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(pcm[:len(pcm) // 2 * 2])
    return buf.getvalue()


# ------------------------------------------------------------------ звук
def _read_wav(data: bytes):
    with wave.open(io.BytesIO(data)) as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if width != 2:
        raise TtsError("неподдерживаемый формат звука")
    return rate, ch, frames


def _gain(frames: bytes, volume) -> bytes:
    gain = max(0, min(int(volume if volume is not None else 100), 150)) / 100
    if gain == 1:
        return frames
    import numpy as np
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) * gain
    return np.clip(audio, -32768, 32767).astype(np.int16).tobytes()


def wav_duration(data: bytes) -> float:
    with wave.open(io.BytesIO(data)) as w:
        return w.getnframes() / (w.getframerate() or 1)


def scale_wav(data: bytes, volume) -> bytes:
    """Тот же WAV с громкостью volume % (0–150)."""
    rate, ch, frames = _read_wav(data)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(ch); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(_gain(frames, volume))
    return buf.getvalue()


def play_wav(data: bytes, volume: int, stop: threading.Event) -> None:
    """Играет WAV в устройство вывода по умолчанию; stop прерывает."""
    import numpy as np
    import sounddevice as sd
    rate, ch, frames = _read_wav(data)
    audio = np.frombuffer(_gain(frames, volume), dtype=np.int16).reshape(-1, ch)
    block = max(1, rate // 10)
    with sd.OutputStream(samplerate=rate, channels=ch, dtype="int16") as out:
        for i in range(0, len(audio), block):
            if stop.is_set():
                break
            out.write(audio[i:i + block])


class OverlayPlayer:
    """Играет озвучку через источник /overlay/tts в OBS.

    Страница источника подключается к /ws и сообщает, что она плеер
    (tts_player). Программа шлёт ей tts_play с адресом WAV, страница играет
    его и отвечает tts_done. Если ответа нет (страница перезагрузилась или
    зависла), ждём длительность звука с запасом и идём дальше."""

    SLACK = 4.0  # запас на загрузку звука в OBS

    def __init__(self, emit: Callable[..., None] | None = None):
        self.emit = emit or (lambda type_, **kw: None)
        self.players: set = set()
        self.audio: dict[str, bytes] = {}
        self._done: dict[str, threading.Event] = {}

    @property
    def connected(self) -> bool:
        return bool(self.players)

    def add(self, key) -> None:
        self.players.add(key)
        self.emit("tts_player", players=len(self.players))

    def remove(self, key) -> None:
        if key in self.players:
            self.players.discard(key)
            self.emit("tts_player", players=len(self.players))

    def done(self, sid) -> None:
        ev = self._done.get(str(sid))
        if ev:
            ev.set()

    def play(self, data: bytes, volume: int, stop: threading.Event) -> None:
        sid = uuid.uuid4().hex
        self.audio[sid] = scale_wav(data, volume)
        finished = self._done[sid] = threading.Event()
        deadline = time.monotonic() + wav_duration(data) + self.SLACK
        try:
            self.emit("tts_play", id=sid, url=f"/api/tts/audio/{sid}")
            while time.monotonic() < deadline and not finished.is_set():
                if stop.wait(0.05):
                    self.emit("tts_stop", id=sid)
                    break
        finally:
            self.audio.pop(sid, None)
            self._done.pop(sid, None)


# ------------------------------------------------------------------ очередь
class Speaker:
    """Очередь озвучки. get_cfg() — актуальный раздел [tts] (настройки голоса
    меняются без перезапуска программы)."""

    REPLY_COOLDOWN = 15.0  # не чаще одного ответа со списком голосов одному зрителю

    def __init__(self, get_cfg: Callable[[], dict], http=None, player=play_wav, publish=None, emit=None,
                 choices: ViewerVoices | None = None):
        self.get_cfg = get_cfg
        self._http = http
        self.player = player
        self.publish = publish or (lambda **kw: None)
        self.overlay = OverlayPlayer(emit)
        self.choices = choices or ViewerVoices()
        self.queue: asyncio.Queue | None = None
        self._worker: asyncio.Task | None = None
        self._stop = threading.Event()
        self.current: dict | None = None
        self._replied: dict[str, float] = {}

    def _client(self):
        if self._http is None:
            import httpx
            self._http = httpx.Client(timeout=60)
        return self._http

    @property
    def pending(self) -> int:
        return self.queue.qsize() if self.queue else 0

    def voice_for(self, cfg: dict, user_id: str = "", user: str = "", voice: str = "") -> dict | None:
        """Персонаж для сообщения: заданный наградой, иначе выбранный зрителем."""
        if voice:
            p = find_preset(cfg, voice)
            if p is None:
                print(f"[озвучка] голоса «{voice}» нет в списке, читаю обычным")
            return p
        if cfg.get("voice_choice", True):
            return find_preset(cfg, self.choices.get(user_id, user) or "")
        return None

    def voice_command(self, user_id: str, user: str, arg: str) -> str | None:
        """Команда зрителя «!голос [имя|сброс]». Возвращает ответ для чата
        или None, если отвечать не нужно."""
        cfg = self.get_cfg()
        names = [p["name"] for p in cfg.get("presets") or [] if p.get("name")]
        if not (cfg.get("enabled", True) and cfg.get("voice_choice", True) and names):
            return None
        cmd = cfg.get("voice_command") or "!голос"
        arg = " ".join((arg or "").split())
        if not arg:
            now = time.monotonic()
            key = (user_id or user).lower()
            if now - self._replied.get(key, -1e9) < self.REPLY_COOLDOWN:
                return None
            self._replied[key] = now
            cur = find_preset(cfg, self.choices.get(user_id, user) or "")
            return (f"@{user} голоса: {', '.join(names)}. Сейчас: {cur['name'] if cur else 'обычный'}. "
                    f"Выбрать: {cmd} имя, вернуть обычный: {cmd} сброс")[:450]
        if norm(arg) in RESET_WORDS:
            self.choices.set(user_id, user, None)
            return f"@{user} голос сброшен, теперь обычный"
        p = find_preset(cfg, arg)
        if p is None:
            return f"@{user} такого голоса нет. Есть: {', '.join(names)}"[:450]
        self.choices.set(user_id, user, p["name"])
        print(f"[озвучка] {user} выбрал голос «{p['name']}»")
        return f"@{user} теперь твой голос: {p['name']}"

    def say(self, user: str, text: str, force: bool = False, user_id: str = "",
            voice: str = "", preset: dict | None = None) -> str | None:
        """Поставить сообщение в очередь. Возвращает текст, который прочитают,
        или None, если читать не будем (выключено, пусто, запрещённые слова).
        voice — имя персонажа (награда с заданным голосом), preset — персонаж
        целиком (проверка из панели до сохранения)."""
        cfg = self.get_cfg()
        if not cfg.get("enabled", True) and not force:
            return None
        clean = clean_text(text, cfg)
        if not clean:
            print(f"[озвучка] сообщение от {user or 'зрителя'} пропущено (пустое или запрещённые слова)")
            return None
        if self.queue is None:
            self.queue = asyncio.Queue()
        if self.queue.qsize() >= QUEUE_LIMIT:
            print(f"[озвучка] очередь переполнена, сообщение от {user} пропущено")
            return None
        said = phrase(user, clean, cfg)
        chosen = preset or self.voice_for(cfg, user_id, user, voice)
        self.queue.put_nowait({"user": user, "text": said, "preset": chosen})
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_running_loop().create_task(self._run())
        return said

    def skip(self) -> bool:
        """Остановить то, что читается сейчас."""
        if self.current is None:
            return False
        self._stop.set()
        return True

    def clear(self) -> int:
        n = 0
        while self.queue and not self.queue.empty():
            self.queue.get_nowait(); n += 1
        self.skip()
        return n

    def synth(self, text: str, cfg: dict) -> bytes:
        """WAV выбранным голосом. Если Edge, ElevenLabs или голос персонажа не
        сработали — голосом Windows по умолчанию."""
        engine = cfg.get("engine")
        try:
            if engine == "elevenlabs":
                return synth_eleven(self._client(), text, cfg)
            if engine == "edge":
                return synth_edge(text, cfg)
            return synth_windows(text, cfg)
        except Exception as e:
            base = cfg.get("base")
            if engine not in ("elevenlabs", "edge") and base is None:
                raise
            print(f"[озвучка] {e}; читаю голосом Windows")
            fb = base or cfg
            return synth_windows(text, {"voice": fb.get("voice", ""), "rate": fb.get("rate", 0)})

    def output(self, cfg: dict):
        """Чем играть: источником в OBS, если он выбран и подключён, иначе в колонки."""
        if cfg.get("output") == "obs":
            if self.overlay.connected:
                return self.overlay.play
            print("[озвучка] источник озвучки в OBS не подключён, играю в колонки")
        return self.player

    async def _run(self) -> None:
        while self.queue and not self.queue.empty():
            item = self.queue.get_nowait()
            cfg = self.get_cfg()
            self.current = item
            self._stop.clear()
            self.publish(speaking=True, user=item["user"], text=item["text"], pending=self.pending)
            try:
                data = await asyncio.to_thread(self.synth, item["text"], preset_cfg(cfg, item.get("preset")))
                if not self._stop.is_set():
                    print(f"[озвучка] {item['text']}")
                    await asyncio.to_thread(self.output(cfg), data, cfg.get("volume", 100), self._stop)
            except Exception as e:
                print(f"[озвучка] не получилось: {e}")
            finally:
                self.current = None
                self.publish(speaking=False, pending=self.pending)
