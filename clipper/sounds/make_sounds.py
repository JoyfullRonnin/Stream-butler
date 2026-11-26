"""Генерирует встроенные 8-битные звуки (запускать при изменении):
python -m clipper.sounds.make_sounds"""
import wave
from pathlib import Path

import numpy as np

RATE = 44100
HERE = Path(__file__).parent


def square(freq: float, seconds: float, volume: float = 0.25) -> np.ndarray:
    t = np.arange(int(RATE * seconds)) / RATE
    wave_ = np.sign(np.sin(2 * np.pi * freq * t))
    env = np.minimum(1, (len(t) - np.arange(len(t))) / (RATE * 0.04))  # мягкий хвост без щелчка
    return wave_ * env * volume


def save(name: str, samples: np.ndarray) -> None:
    data = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(HERE / name), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(data.tobytes())


if __name__ == "__main__":
    # «монетка»: короткая нота и высокая длинная, как в старых платформерах
    save("reward.wav", np.concatenate([square(988, 0.07), square(1319, 0.32)]))
    print("ok")
