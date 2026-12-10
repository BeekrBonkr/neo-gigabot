"""Build assets/quotes/bottle.webp, bottle.jpg and bottle.json for the message in a bottle quote style.

Sources (not kept in the repo):
  video: bottle washing up on a beach, by ROMAN ODINTSOV on Pexels (Pexels License)
         https://www.pexels.com/video/9185692/
         curl -L https://www.pexels.com/download/video/9185692/ -o bottle.mp4
  photo: a blank card on sand, on Pexels (Pexels License)
         https://www.pexels.com/photo/8361428/

  .venv/bin/python scripts/build_bottle_asset.py bottle.mp4 card.jpg

Two shots from the video (the bottle tumbling in on the surf, then a hand
picking it up), and the card photo cropped to 16:9 with the card's corners
recorded, so the quote style can write the note on it.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "assets" / "quotes"
FPS = 12
SIZE = (576, 324)
SHOTS = ((0.3, 4.2, 1.7), (8.0, 2.4, 1.0))  # start seconds, length seconds, speed-up
PHOTO_CROP = (405, 600, 6272, 3900)  # 16:9 round the card
NOTE_SIZE = (1600, 900)
# the card's corners in the full photo: top-left, top-right, bottom-right, bottom-left
CARD = [(2838, 829), (4560, 1260), (3990, 3612), (2272, 3200)]  # top-left is under the twig


def main() -> None:
    video, photo = Path(sys.argv[1]), Path(sys.argv[2])
    frames, cuts = [], []
    with tempfile.TemporaryDirectory() as tmp:
        for start, length, speed in SHOTS:
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(start), "-t", str(length), "-i", str(video),
                            "-vf", f"setpts=PTS/{speed},fps={FPS},scale={SIZE[0]}:{SIZE[1]}", str(Path(tmp) / "%04d.png")], check=True)
            paths = sorted(Path(tmp).glob("*.png"))
            frames += [Image.open(path).convert("RGB") for path in paths]
            for path in paths:
                path.unlink()
            cuts.append(len(frames))
    OUT.mkdir(parents=True, exist_ok=True)
    frames[0].save(OUT / "bottle.webp", save_all=True, append_images=frames[1:], duration=round(1000 / FPS), loop=0, quality=82, method=6)

    left, top, right, bottom = PHOTO_CROP
    with Image.open(photo) as source:
        note = source.convert("RGB").crop(PHOTO_CROP).resize(NOTE_SIZE, Image.LANCZOS)
    note.save(OUT / "bottle.jpg", quality=90)
    scale = NOTE_SIZE[0] / (right - left)
    card = [[round((x - left) * scale, 1), round((y - top) * scale, 1)] for x, y in CARD]
    (OUT / "bottle.json").write_text(json.dumps({
        "fps": FPS, "size": list(SIZE), "cuts": cuts[:-1], "card": card,
        "note": "cuts: frames where a new shot starts; card: the card's corners on bottle.jpg (top-left, top-right, bottom-right, bottom-left)",
    }) + "\n")
    print(len(frames), "frames, cuts", cuts, "card", card)


if __name__ == "__main__":
    main()
