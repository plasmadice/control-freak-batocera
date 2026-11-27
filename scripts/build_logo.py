#!/usr/bin/env python3
"""Deterministically derive the logo-only package art from proposal 1."""
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "assets/control-freak-logo-source.png"
TARGETS = [ROOT / "assets/control-freak-image.png", *(ROOT / f"assets/control-freak-logo-{number}.png" for number in range(1, 7))]


def main() -> None:
    source = Image.open(SOURCE).convert("RGB")
    # The mark and surrounding confetti occupy this region; the wordmark begins below it.
    mark = source.crop((72, 62, 1208, 520))
    canvas = Image.new("RGB", (1280, 720), source.getpixel((0, 0)))
    canvas.paste(mark, (72, 131))
    for target in TARGETS:
        canvas.save(target, format="PNG", optimize=True)


if __name__ == "__main__":
    main()
