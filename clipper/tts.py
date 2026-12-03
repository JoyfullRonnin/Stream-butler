"""Озвучка сообщений зрителей (награда «Сказать голосом»).

Два голоса:
- Windows (System.Speech через PowerShell): бесплатно и без интернета;
- ElevenLabs: свой ключ стримера, звучит живее; если он не сработал,
  сообщение всё равно прочитает голос Windows.

Сообщения идут по очереди. Звук играет в устройство вывода Windows по
умолчанию, как и другие звуки программы: если OBS захватывает «Звук рабочего
стола», озвучку услышат зрители. Текст зрителя никогда не попадает в командную
строку: PowerShell получает его через файл, а путь к файлу — через переменную
окружения.
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import subprocess
import tempfile
import threading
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
def play_wav(data: bytes, volume: int, stop: threading.Event) -> None:
    """Играет WAV в устройство вывода по умолчанию; stop прерывает."""
    import numpy as np
    import sounddevice as sd
    with wave.open(io.BytesIO(data)) as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if width != 2:
        raise TtsError("неподдерживаемый формат звука")
    audio = np.frombuffer(frames, dtype=np.int16).reshape(-1, ch)
    gain = max(0, min(int(volume if volume is not None else 100), 150)) / 100
    if gain != 1:
        audio = np.clip(audio.astype(np.float32) * gain, -32768, 32767).astype(np.int16)
    block = max(1, rate // 10)
    with sd.OutputStream(samplerate=rate, channels=ch, dtype="int16") as out:
        for i in range(0, len(audio), block):
            if stop.is_set():
                break
            out.write(audio[i:i + block])


# ------------------------------------------------------------------ очередь
class Speaker:
    """Очередь озвучки. get_cfg() — актуальный раздел [tts] (настройки голоса
    меняются без перезапуска программы)."""

    def __init__(self, get_cfg: Callable[[], dict], http=None, player=play_wav, publish=None):
        self.get_cfg = get_cfg
        self._http = http
        self.player = player
        self.publish = publish or (lambda **kw: None)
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
                    await asyncio.to_thread(self.player, data, cfg.get("volume", 100), self._stop)
            except Exception as e:
                print(f"[озвучка] не получилось: {e}")
            finally:
                self.current = None
                self.publish(speaking=False, pending=self.pending)
