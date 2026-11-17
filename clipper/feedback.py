"""Звуковой сигнал, что команда принята.

Звук идёт на устройство вывода Windows по умолчанию. Если OBS захватывает
«Звук рабочего стола» с того же устройства, сигнал услышат и зрители.
"""
from __future__ import annotations

from pathlib import Path


def play_sound(cfg: dict) -> None:
    if not cfg.get("sound"):
        return
    try:
        import winsound
    except ImportError:  # не Windows
        return
    try:
        f = cfg.get("sound_file") or ""
        if f and Path(f).exists():
            winsound.PlaySound(f, winsound.SND_FILENAME | winsound.SND_ASYNC)
        else:
            winsound.MessageBeep(winsound.MB_OK)
    except Exception as e:
        print(f"[feedback] звук не проигран ({e})")
