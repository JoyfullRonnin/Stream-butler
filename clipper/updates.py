"""Проверка новой версии на GitHub Releases."""
from __future__ import annotations

import re

from . import __version__

REPO = "JoyfullRonnin/Stream-butler"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases"


def parse_version(v: str) -> tuple[int, ...]:
    """'v0.2.1' -> (0, 2, 1); всё нечисловое отбрасывается."""
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:4])


def is_newer(latest: str, current: str = __version__) -> bool:
    return parse_version(latest) > parse_version(current)


async def check(http) -> dict:
    """{current, latest, newer, url} или {current, error}."""
    out = {"current": __version__}
    try:
        r = await http.get(API, timeout=10, follow_redirects=True,
                           headers={"Accept": "application/vnd.github+json"})
        if r.status_code == 404:
            return {**out, "latest": "", "newer": False, "url": RELEASES, "none": True}
        r.raise_for_status()
        d = r.json()
        tag = str(d.get("tag_name", ""))
        return {**out, "latest": tag.lstrip("v"), "newer": is_newer(tag),
                "url": d.get("html_url") or RELEASES}
    except Exception as e:
        return {**out, "error": str(e)[:200]}
