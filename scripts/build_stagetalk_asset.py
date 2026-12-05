"""Build assets/quotes/stagetalk.webp and stagetalk.json for the stage-talk quote style.

The source clips are two Pexels videos of the same speaker by Max Medyk
(Pexels License), not kept in the repo:

  wide:  https://www.pexels.com/video/engaging-business-presentation-by-a-speaker-34917491/
  close: https://www.pexels.com/video/engaging-business-conference-speaker-presentation-34917507/

Download them (`curl -L https://www.pexels.com/download/video/<id>/ -o <id>.mp4`) and run:

  .venv/bin/python scripts/build_stagetalk_asset.py 34917491.mp4 34917507.mp4

The wide shot plays first, then it cuts to the close-up. Every frame's face is
found with the bot's own face detector and smoothed, so the quote style can
cover it with the quoted person's avatar.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "assets" / "models"
OUT = ROOT / "assets" / "quotes"
FPS = 12
SIZE = (640, 360)
# (start seconds, length seconds, ffmpeg crop "w:h:x:y") for each shot, in order
SHOTS = (
    ("wide", 2.5, 2.5, "1280:720:220:140"),
    ("close", 3.5, 3.0, "1080:608:0:260"),
)


def frames(video: Path, start: float, length: float, crop: str, folder: Path) -> list[Image.Image]:
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-ss", str(start), "-t", str(length), "-i", str(video),
         "-vf", f"crop={crop},fps={FPS}", str(folder / "%04d.png")],
        check=True,
    )
    found = [Image.open(path).convert("RGB") for path in sorted(folder.glob("*.png"))]
    for path in folder.glob("*.png"):
        path.unlink()
    return found


def detector() -> cv2.dnn.Net:
    return cv2.dnn.readNetFromCaffe(str(MODELS / "deploy.prototxt"), str(MODELS / "res10_300x300_ssd_iter_140000_fp16.caffemodel"))


def detect(net: cv2.dnn.Net, image: Image.Image, tile: int | None) -> tuple[float, tuple[float, float, float, float]] | None:
    """The most confident face as (confidence, (left, top, right, bottom)).
    Small faces are looked for in overlapping tiles."""
    bgr = np.array(image)[:, :, ::-1]
    height, width = bgr.shape[:2]
    windows = [(0, 0, width, height)]
    if tile:
        step = tile * 2 // 3
        windows = [(x, y, min(width, x + tile), min(height, y + tile))
                   for y in range(0, max(1, height - tile // 3), step) for x in range(0, max(1, width - tile // 3), step)]
    best = None
    for left, top, right, bottom in windows:
        part = np.ascontiguousarray(bgr[top:bottom, left:right])
        blob = cv2.dnn.blobFromImage(cv2.resize(part, (300, 300)), 1.0, (300, 300), (104.0, 177.0, 123.0))
        net.setInput(blob)
        found = net.forward()
        for i in range(found.shape[2]):
            confidence = float(found[0, 0, i, 2])
            if confidence < 0.35 or (best and confidence <= best[0]):
                continue
            x1, y1, x2, y2 = found[0, 0, i, 3:7] * np.array([right - left, bottom - top, right - left, bottom - top])
            if x2 - x1 < 8 or y2 - y1 < 8:
                continue
            best = (confidence, (left + x1, top + y1, left + x2, top + y2))
    return best


def smooth(track: list[list[float] | None], window: int = 2) -> list[list[float]]:
    """Fill frames the detector missed from their neighbors, then average
    each frame with the ones around it to take the jitter out."""
    known = [i for i, item in enumerate(track) if item is not None]
    if not known:
        raise SystemExit("no face found in a shot")
    filled = []
    for i in range(len(track)):
        if track[i] is not None:
            filled.append(np.array(track[i]))
            continue
        before = max((k for k in known if k < i), default=None)
        after = min((k for k in known if k > i), default=None)
        if before is None or after is None:
            filled.append(np.array(track[before if after is None else after]))
        else:
            t = (i - before) / (after - before)
            filled.append(np.array(track[before]) * (1 - t) + np.array(track[after]) * t)
    out = []
    for i in range(len(filled)):
        near = filled[max(0, i - window):i + window + 1]
        out.append([round(float(v), 1) for v in np.mean(near, axis=0)])
    return out


def main() -> None:
    wide, close = Path(sys.argv[1]), Path(sys.argv[2])
    net = detector()
    all_frames: list[Image.Image] = []
    faces: list[list[float]] = []
    cuts: list[int] = []
    with tempfile.TemporaryDirectory() as tmp:
        for (name, start, length, crop), video in zip(SHOTS, (wide, close)):
            shot = frames(video, start, length, crop, Path(tmp))
            scale = SIZE[0] / shot[0].width
            track: list[list[float] | None] = []
            for frame in shot:
                hit = detect(net, frame, tile=300 if name == "wide" else None)
                if hit is None:
                    track.append(None)
                    continue
                left, top, right, bottom = (v * scale for v in hit[1])
                track.append([(left + right) / 2, (top + bottom) / 2, max(right - left, bottom - top)])
            print(f"{name}: {len(shot)} frames, face found in {sum(item is not None for item in track)}")
            if all_frames:
                cuts.append(len(all_frames))
            faces += smooth(track)
            all_frames += [frame.resize(SIZE, Image.LANCZOS) for frame in shot]

    OUT.mkdir(parents=True, exist_ok=True)
    duration = round(1000 / FPS)
    all_frames[0].save(OUT / "stagetalk.webp", save_all=True, append_images=all_frames[1:], duration=duration, loop=0,
                       quality=82, method=6)
    (OUT / "stagetalk.json").write_text(json.dumps(
        {"fps": FPS, "size": list(SIZE), "cuts": cuts, "faces": faces,
         "note": "faces: [center x, center y, size] per frame, in output pixels"}, indent=None) + "\n")
    print("wrote", OUT / "stagetalk.webp", (OUT / "stagetalk.webp").stat().st_size, "bytes")


if __name__ == "__main__":
    main()
