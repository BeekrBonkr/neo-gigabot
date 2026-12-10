"""Build assets/quotes/banner.webp and banner.json for the airplane banner quote style.

The source is "Marriage Proposal in the Sky" by Bethany Ferr on Pexels (Pexels
License), not kept in the repo:
https://www.pexels.com/video/marriage-proposal-in-the-sky-5183205/

Download it (`curl -L https://www.pexels.com/download/video/5183205/ -o banner.mp4`) and run:

  .venv/bin/python scripts/build_banner_asset.py banner.mp4

A small plane tows a letter banner across the sky. For each frame the plane is
found, the banner's letters are found and painted over with sky, and the crop
follows the plane, so the quote style can draw a new banner behind it.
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
OUT = ROOT / "assets" / "quotes"
FPS = 12
START, LENGTH = 7.6, 2.8  # after the person in the foreground has mostly left the frame
SIZE = (800, 450)
CROP = (2900, 1631)  # source pixels around the plane, at the output's shape
PLANE_MARGIN = (260, 420)  # where the plane sits in the crop: from its left and top edges


def grab(video: Path, folder: Path) -> list[np.ndarray]:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(START), "-t", str(LENGTH), "-i", str(video),
                    "-vf", f"fps={FPS}", str(folder / "%04d.png")], check=True)
    return [cv2.imread(str(path)) for path in sorted(folder.glob("*.png"))]


def background(frame: np.ndarray) -> np.ndarray:
    small = cv2.resize(frame, None, fx=0.125, fy=0.125, interpolation=cv2.INTER_AREA)
    return cv2.resize(cv2.medianBlur(small, 21), (frame.shape[1], frame.shape[0]), interpolation=cv2.INTER_LINEAR)


def find_plane(frame: np.ndarray, sky: np.ndarray, hint: tuple[float, float] | None) -> tuple[float, float, float, float]:
    """The plane's center and its tail (where the tow line starts), from what
    stands out of the smooth sky in the left part of the frame."""
    width = frame.shape[1]
    diff = cv2.absdiff(frame, sky).max(axis=2)
    diff[:, width // 2:] = 0
    if hint is not None:  # stay near where it was
        mask = np.zeros_like(diff)
        cv2.circle(mask, (int(hint[0]), int(hint[1])), 300, 255, -1)
        diff = np.where(mask > 0, diff, 0)
    blobs = cv2.connectedComponentsWithStats((diff > 28).astype(np.uint8))
    _, labels, stats, centroids = blobs
    best = max(range(1, len(stats)), key=lambda i: stats[i, cv2.CC_STAT_AREA])
    left, top, w, h = stats[best, :4]
    cx, cy = centroids[best]
    return float(cx), float(cy), float(left + w), float(cy)


def find_letters(frame: np.ndarray, plane: tuple[float, float, float, float]) -> tuple[np.ndarray, tuple[float, float], float, float]:
    """The banner: a mask covering all of it, the left end of its baseline,
    its slope (radians) and the letters' height."""
    b, g, r = (frame[..., i].astype(np.int16) for i in range(3))
    red = ((r - b > 12) & (r - g > 25)).astype(np.uint8) * 255
    # only where the banner can be: far behind the plane and a little below it
    # (the person's red hair is further right)
    keep = np.zeros_like(red)
    px, py = int(plane[0]), int(plane[1])
    keep[max(0, py + 150):py + 900, px + 1300:px + 2700] = 1
    red *= keep
    red = cv2.morphologyEx(red, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    points = cv2.findNonZero(red)
    vx, vy, x0, y0 = cv2.fitLine(points, cv2.DIST_L2, 0, 0.01, 0.01).flatten()
    angle = float(np.arctan2(vy, vx))
    if abs(angle) > np.pi / 2:
        angle -= np.pi * np.sign(angle)
    xs = points[:, 0, 0].astype(np.float32)
    ys = points[:, 0, 1].astype(np.float32)
    along = (xs - x0) * np.cos(angle) + (ys - y0) * np.sin(angle)
    across = -(xs - x0) * np.sin(angle) + (ys - y0) * np.cos(angle)
    height = float(np.percentile(across, 98) - np.percentile(across, 2))
    start = float(np.percentile(along, 0.5))
    end = float(np.percentile(along, 99.5))
    left = (float(x0 + start * np.cos(angle)), float(y0 + start * np.sin(angle)))
    # the whole strip the banner flies in, with a margin: the red test misses the
    # darker, blurrier letters, so the strip is replaced, not just what it found
    margin, half = 60, height * 1.6 + 25
    corners = []
    for a, c in ((start - margin, -half), (end + margin * 4, -half), (end + margin * 4, half), (start - margin, half)):
        corners.append((x0 + a * np.cos(angle) - c * np.sin(angle), y0 + a * np.sin(angle) + c * np.cos(angle)))
    band = np.zeros(frame.shape[:2], np.uint8)
    cv2.fillConvexPoly(band, np.array(corners, np.int32), 255)
    return band, left, angle, height


def main() -> None:
    video = Path(sys.argv[1])
    with tempfile.TemporaryDirectory() as tmp:
        frames = grab(video, Path(tmp))
    planes, letters = [], []
    hint = None
    for frame in frames:
        sky = background(frame)
        plane = find_plane(frame, sky, hint)
        hint = plane[:2]
        planes.append(plane)
        letters.append(find_letters(frame, plane))
    # a steady crop: follow the plane's smoothed path
    path = np.array([plane[:2] for plane in planes])
    smooth = np.array([path[max(0, i - 3):i + 4].mean(axis=0) for i in range(len(path))])
    scale = SIZE[0] / CROP[0]
    pictures, records = [], []
    for frame, plane, (red, left, angle, height), center in zip(frames, planes, letters, smooth):
        # the banner's strip becomes smooth sky (feathered at its edges), with the film's grain put back
        weight = (cv2.GaussianBlur(red, (0, 0), 12).astype(np.float32) / 255.0)[..., None]
        sky = background(frame).astype(np.float32)
        grain = np.random.default_rng(len(pictures)).normal(0, 1.6, frame.shape[:2])[..., None].astype(np.float32)
        clean = np.clip(frame * (1 - weight) + (sky + grain) * weight, 0, 255).astype(np.uint8)
        x0 = int(np.clip(center[0] - PLANE_MARGIN[0], 0, frame.shape[1] - CROP[0]))
        y0 = int(np.clip(center[1] - PLANE_MARGIN[1], 0, frame.shape[0] - CROP[1]))
        crop = clean[y0:y0 + CROP[1], x0:x0 + CROP[0]]
        pictures.append(Image.fromarray(cv2.cvtColor(cv2.resize(crop, SIZE, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)))
        to_out = lambda x, y: [round((x - x0) * scale, 1), round((y - y0) * scale, 1)]
        records.append({"tail": to_out(plane[2], plane[3]), "banner": to_out(*left), "angle": round(angle, 4),
                        "letters": round(height * scale, 1)})
    OUT.mkdir(parents=True, exist_ok=True)
    pictures[0].save(OUT / "banner.webp", save_all=True, append_images=pictures[1:], duration=round(1000 / FPS), loop=0,
                     quality=94, method=6)
    (OUT / "banner.json").write_text(json.dumps({
        "fps": FPS, "size": list(SIZE), "frames": records,
        "note": "per frame, in output pixels: the plane's tail, the left end of the old banner's baseline, its slope (radians), its letter height",
    }) + "\n")
    print(len(pictures), "frames; first:", records[0], "last:", records[-1])


if __name__ == "__main__":
    main()
