# Сборка: .venv\Scripts\python -m PyInstaller packaging\StreamButler.spec --noconfirm
# Результат: dist\StreamButler\StreamButler.exe (папка целиком нужна установщику)
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).parent
datas = [
    (str(ROOT / "clipper" / "ui" / "index.html"), "clipper/ui"),
    (str(ROOT / "clipper" / "overlays"), "clipper/overlays"),
    (str(ROOT / "clipper" / "sounds" / "reward.wav"), "clipper/sounds"),
    (str(ROOT / "config.example.toml"), "."),
]
binaries, hiddenimports = [], []
for pkg in ("vosk", "webview", "_sounddevice_data", "TikTokLive", "TikTokLiveProto", "betterproto2"):
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hiddenimports += h

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports + ["clipper.ui.server", "clipper.controller", "clipper.assistant",
                                   "edge_tts", "miniaudio", "_miniaudio"],
    excludes=["tkinter", "PyInstaller", "pytest", "PIL"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="StreamButler",
    icon=str(ROOT / "packaging" / "icon.ico"),
    console=False,
    version=None,
)
# консольный вход для MCP: Claude Desktop и Claude Code общаются с ним через stdio
exe_mcp = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="StreamButlerMCP",
    icon=str(ROOT / "packaging" / "icon.ico"),
    console=True,
)
coll = COLLECT(exe, exe_mcp, a.binaries, a.datas, name="StreamButler")
