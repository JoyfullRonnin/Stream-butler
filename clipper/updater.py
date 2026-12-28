"""Обновление по кнопке: скачать установщик последнего релиза с GitHub,
проверить SHA-256 (GitHub публикует его у каждого файла релиза) и запустить
установку поверх. Работает только в установленной версии (.exe)."""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

from .updates import API, is_newer

ASSET_RE = re.compile(r"^StreamButler-Setup-(\d+(?:\.\d+)*)\.exe$")


def pick_asset(release: dict) -> dict | None:
    """Установщик из ответа GitHub API: имя, ссылка, размер, sha256."""
    for a in release.get("assets", []):
        m = ASSET_RE.match(str(a.get("name", "")))
        digest = str(a.get("digest") or "")
        url = str(a.get("browser_download_url", ""))
        if m and digest.startswith("sha256:") and url.startswith("https://github.com/"):
            return {"name": a["name"], "version": m.group(1), "url": url,
                    "size": int(a.get("size") or 0), "sha256": digest.split(":", 1)[1].lower()}
    return None


async def latest_asset(http) -> dict | None:
    r = await http.get(API, timeout=15, follow_redirects=True,
                       headers={"Accept": "application/vnd.github+json"})
    r.raise_for_status()
    return pick_asset(r.json())


async def download(http, asset: dict, folder: Path, on_progress: Callable[[float], None]) -> Path:
    """Скачивает во временный файл и переименовывает только после проверки хэша."""
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / asset["name"]
    part = dst.with_suffix(".part")
    h = hashlib.sha256()
    try:
        async with http.stream("GET", asset["url"], timeout=60, follow_redirects=True) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or asset.get("size") or 0)
            done, last = 0, -1.0
            with part.open("wb") as f:
                async for chunk in r.aiter_bytes(1 << 16):
                    f.write(chunk); h.update(chunk); done += len(chunk)
                    if total and done / total - last >= 0.02:
                        last = done / total
                        on_progress(last)
        if h.hexdigest() != asset["sha256"]:
            raise ValueError("контрольная сумма не совпала: файл повреждён или подменён")
        part.replace(dst)
        return dst
    finally:
        part.unlink(missing_ok=True)


def installer_args(path: Path, app_dir: Path) -> list[str]:
    """Тихая установка поверх с окном прогресса; /RELAUNCH — запустить программу
    после установки (см. packaging/StreamButler.iss).
    /DIR — папка запущенной копии. Без него установщик берёт папку из реестра,
    и если копий две, обновляется не та, из которой нажали кнопку."""
    return [str(path), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/RELAUNCH", f"/DIR={app_dir}"]


def launch_installer(path: Path, app_dir: Path | None = None) -> None:
    app_dir = app_dir or Path(sys.executable).resolve().parent
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(installer_args(path, app_dir), creationflags=flags, close_fds=True)


__all__ = ["pick_asset", "latest_asset", "download", "installer_args", "launch_installer", "is_newer"]
