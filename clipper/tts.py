"""Озвучка сообщений зрителей (награда «Сказать голосом»).

Два голоса:
- Windows (System.Speech через PowerShell): бесплатно и без интернета;
- ElevenLabs: свой ключ стримера, звучит живее; если он не сработал,
  сообщение всё равно прочитает голос Windows.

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

ELEVEN_URL = "https://api.elevenlabs.io/v1"
ELEVEN_MODELS = [("eleven_flash_v2_5", "Flash v2.5"),
                 ("eleven_multilingual_v2", "Multilingual v2")]
ELEVEN_RATE = 22050          # pcm_22050 есть на всех тарифах
QUEUE_LIMIT = 20

URL_RE = re.compile(r"(https?://\S+|www\.\S+|\b\S+\.(?:com|ru|net|org|tv|gg|io|me|xyz|su|рф)\S*)", re.I)
REPEAT_RE = re.compile(r"(.)\1{3,}")

PS_SPEAK = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
if ($env:SB_TTS_VOICE) { $s.SelectVoice($env:SB_TTS_VOICE) }
$s.Rate = [int]$env:SB_TTS_RATE
$s.SetOutputToWaveFile($env:SB_TTS_OUT)
$s.Speak([IO.File]::ReadAllText($env:SB_TTS_IN, [Text.Encoding]::UTF8))
$s.Dispose()
"""

PS_VOICES = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
foreach ($v in $s.GetInstalledVoices()) { if ($v.Enabled) { $v.VoiceInfo.Name + '|' + $v.VoiceInfo.Culture.Name } }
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


# ------------------------------------------------------------------ голоса
def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def windows_voices() -> list[dict]:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_VOICES],
                             capture_output=True, timeout=30, creationflags=_no_window())
    except (OSError, subprocess.TimeoutExpired):
        return []
    voices = []
    for line in out.stdout.decode("utf-8", "replace").splitlines():
        name, _, lang = line.strip().partition("|")
        if name:
            voices.append({"name": name, "lang": lang})
    return voices


def synth_windows(text: str, cfg: dict) -> bytes:
    """WAV голосом Windows."""
    with tempfile.TemporaryDirectory(prefix="sb_tts_") as d:
        src, dst = Path(d) / "text.txt", Path(d) / "speech.wav"
        src.write_text(text, "utf-8")
        env = {**os.environ, "SB_TTS_IN": str(src), "SB_TTS_OUT": str(dst),
               "SB_TTS_VOICE": cfg.get("voice") or "", "SB_TTS_RATE": str(int(cfg.get("rate") or 0))}
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_SPEAK],
                               env=env, capture_output=True, timeout=60, creationflags=_no_window())
        except (OSError, subprocess.TimeoutExpired) as e:
            raise TtsError(f"голос Windows недоступен ({e})") from None
        if r.returncode != 0 or not dst.exists():
            err = r.stderr.decode("cp866", "replace").strip().splitlines()
            raise TtsError("голос Windows не сработал: " + (err[0] if err else f"код {r.returncode}"))
        return dst.read_bytes()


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

    def __init__(self, get_cfg: Callable[[], dict], http=None, player=play_wav, publish=None, emit=None):
        self.get_cfg = get_cfg
        self._http = http
        self.player = player
        self.publish = publish or (lambda **kw: None)
        self.overlay = OverlayPlayer(emit)
        self.queue: asyncio.Queue | None = None
        self._worker: asyncio.Task | None = None
        self._stop = threading.Event()
        self.current: dict | None = None

    def _client(self):
        if self._http is None:
            import httpx
            self._http = httpx.Client(timeout=60)
        return self._http

    @property
    def pending(self) -> int:
        return self.queue.qsize() if self.queue else 0

    def say(self, user: str, text: str, force: bool = False) -> str | None:
        """Поставить сообщение в очередь. Возвращает текст, который прочитают,
        или None, если читать не будем (выключено, пусто, запрещённые слова)."""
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
        self.queue.put_nowait({"user": user, "text": said})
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
        if cfg.get("engine") == "elevenlabs":
            try:
                return synth_eleven(self._client(), text, cfg)
            except Exception as e:
                print(f"[озвучка] {e}; читаю голосом Windows")
        return synth_windows(text, cfg)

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
                data = await asyncio.to_thread(self.synth, item["text"], cfg)
                if not self._stop.is_set():
                    print(f"[озвучка] {item['text']}")
                    await asyncio.to_thread(self.output(cfg), data, cfg.get("volume", 100), self._stop)
            except Exception as e:
                print(f"[озвучка] не получилось: {e}")
            finally:
                self.current = None
                self.publish(speaking=False, pending=self.pending)
