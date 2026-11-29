"""Рисует пиксельную иконку программы: packaging/icon.ico (нужен Pillow)."""
from pathlib import Path

from PIL import Image

# 16×16: тёмная плитка, хлопушка-«клип» и красная точка записи
ART = [
    "................",
    ".##############.",
    ".#ccwwccwwccww#.",
    ".#wwccwwccwwcc#.",
    ".##############.",
    ".#dddddddddddd#.",
    ".#dddddddddddd#.",
    ".#ddddrrrrdddd#.",
    ".#dddrrRRrrddd#.",
    ".#dddrRRRRrddd#.",
    ".#dddrRRRRrddd#.",
    ".#dddrrRRrrddd#.",
    ".#ddddrrrrdddd#.",
    ".#dddddddddddd#.",
    ".##############.",
    "................",
]
COLORS = {
    ".": (0, 0, 0, 0), "#": (242, 247, 255, 255), "c": (94, 234, 212, 255),
    "w": (24, 23, 28, 255), "d": (24, 23, 28, 255), "r": (230, 57, 70, 255),
    "R": (255, 120, 120, 255),
}


def main() -> None:
    img = Image.new("RGBA", (16, 16))
    for y, row in enumerate(ART):
        for x, ch in enumerate(row[:16]):
            img.putpixel((x, y), COLORS[ch])
    out = Path(__file__).with_name("icon.ico")
    sizes = [16, 24, 32, 48, 64, 128, 256]
    big = img.resize((256, 256), Image.NEAREST)
    big.save(out, sizes=[(s, s) for s in sizes])
    img.resize((512, 512), Image.NEAREST).save(out.with_suffix(".png"))
    print(f"готово: {out}")


if __name__ == "__main__":
    main()
