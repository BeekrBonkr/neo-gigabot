"""Build assets/quotes/cookie.webp and cookie.jpg for the fortune cookie quote style.

Sources (not kept in the repo):
  video: "A man breaking a fortune cookie" by RDNE Stock project on Pexels (Pexels License)
         https://www.pexels.com/video/a-man-breaking-a-fortune-cookie-6691559/
         curl -L https://www.pexels.com/download/video/6691559/ -o cookie.mp4
  photo: fortune cookie by Elena Koycheva on Unsplash (Unsplash License)
         https://unsplash.com/photos/GUYCM0jhuSA

  .venv/bin/python scripts/build_cookie_asset.py cookie.mp4 photo.jpg

The video's cracking shot is kept as frames; the photo is cropped to the
cookie and the fortune printed on its slip is erased (the slip's own shading
stays), so the quote style can print the quote there.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "assets" / "quotes"
FPS = 12
SIZE = (800, 450)
CRACK = (4.0, 5.0, 1.6)  # start seconds, length seconds, speed-up
PHOTO_CROP = (0, 2275, 4000, 4525)  # the cookie, at the output's shape
CARD_SIZE = (2400, 1350)
FORTUNE = (830, 612, 1560, 778)  # where the printed fortune is on the cropped card


def main() -> None:
    video, photo = Path(sys.argv[1]), Path(sys.argv[2])
    start, length, speed = CRACK
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(start), "-t", str(length), "-i", str(video),
                        "-vf", f"setpts=PTS/{speed},fps={FPS},scale={SIZE[0]}:{SIZE[1]}", str(Path(tmp) / "%04d.png")], check=True)
        frames = [Image.open(path).convert("RGB") for path in sorted(Path(tmp).glob("*.png"))]
    OUT.mkdir(parents=True, exist_ok=True)
    frames[0].save(OUT / "cookie.webp", save_all=True, append_images=frames[1:], duration=round(1000 / FPS), loop=0, quality=86, method=6)

    with Image.open(photo) as source:
        card = source.convert("RGB").crop(PHOTO_CROP).resize(CARD_SIZE, Image.LANCZOS)
    pixels = cv2.cvtColor(np.asarray(card), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(pixels, cv2.COLOR_BGR2GRAY)
    left, top, right, bottom = FORTUNE
    ink = np.zeros_like(gray)
    region = gray[top:bottom, left:right]
    ink[top:bottom, left:right] = (region < np.median(region) - 12).astype(np.uint8) * 255
    ink = cv2.dilate(ink, np.ones((9, 9), np.uint8))
    clean = cv2.inpaint(pixels, ink, 9, cv2.INPAINT_TELEA)
    Image.fromarray(cv2.cvtColor(clean, cv2.COLOR_BGR2RGB)).save(OUT / "cookie.jpg", quality=90)
    print(len(frames), "frames; card", CARD_SIZE)


if __name__ == "__main__":
    main()
