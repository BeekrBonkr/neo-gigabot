"""Build assets/quotes/billboard.webp and billboard.json for the billboard quote style.

The source is a drone shot of a highway billboard in Lagos on Pexels (Pexels
License), not kept in the repo:
https://www.pexels.com/video/27199948/

  curl -L https://www.pexels.com/download/video/27199948/ -o billboard.mp4
  .venv/bin/python scripts/build_billboard_asset.py billboard.mp4

The drone flies toward a two-panel billboard over the highway. The board's
corners are tracked in every frame (feature matching against one frame whose
corners were measured by hand), and the crop follows the board so it stays
large, with the traffic below.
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
START, LENGTH = 9.0, 3.5
SIZE = (720, 405)
WORK = 1920  # tracking runs at this width; the crop is cut from the full 4K frame
REFERENCE_SECONDS = 11.0
# the whole board (both panels), at 1920 wide: top-left, top-right, bottom-right, bottom-left
REFERENCE_CORNERS = [(350, 230), (1700, 320), (1695, 480), (355, 345)]


def grab(video: Path, start: float, length: float, folder: Path) -> list[np.ndarray]:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(start), "-t", str(length), "-i", str(video),
                    "-vf", f"fps={FPS}", str(folder / "%04d.png")], check=True)
    frames = [cv2.imread(str(path)) for path in sorted(folder.glob("*.png"))]
    for path in folder.glob("*.png"):
        path.unlink()
    return frames


def track(frames: list[np.ndarray], reference: np.ndarray) -> list[np.ndarray]:
    orb = cv2.ORB_create(5000)
    small = lambda image: cv2.cvtColor(cv2.resize(image, (WORK, WORK * image.shape[0] // image.shape[1])), cv2.COLOR_BGR2GRAY)
    ref = small(reference)
    mask = np.zeros_like(ref)
    cv2.fillConvexPoly(mask, np.array(REFERENCE_CORNERS, np.int32), 255)
    ref_points, ref_desc = orb.detectAndCompute(ref, mask)
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
    corners = np.array(REFERENCE_CORNERS, np.float32).reshape(-1, 1, 2)
    found = []
    for frame in frames:
        points, desc = orb.detectAndCompute(small(frame), None)
        matches = sorted(matcher.match(ref_desc, desc), key=lambda m: m.distance)[:600]
        source = np.float32([ref_points[m.queryIdx].pt for m in matches]).reshape(-1, 1, 2)
        target = np.float32([points[m.trainIdx].pt for m in matches]).reshape(-1, 1, 2)
        homography, inliers = cv2.findHomography(source, target, cv2.RANSAC, 3.0)
        if homography is None or int(inliers.sum()) < 25:
            raise SystemExit(f"tracking lost at frame {len(found)}")
        found.append(cv2.perspectiveTransform(corners, homography).reshape(-1, 2) * (frame.shape[1] / WORK))
    array = np.array(found)
    return [array[max(0, i - 2):i + 3].mean(axis=0) for i in range(len(array))]


def main() -> None:
    video = Path(sys.argv[1])
    with tempfile.TemporaryDirectory() as tmp:
        frames = grab(video, START, LENGTH, Path(tmp))
        reference = grab(video, REFERENCE_SECONDS, 1 / FPS, Path(tmp))[0]
    boards = track(frames, reference)
    height, width = frames[0].shape[:2]
    # a crop round the board, at the output's shape, the board in its upper part: smoothed so it glides
    windows = []
    for board in boards:
        left, top = board.min(axis=0)
        right, bottom = board.max(axis=0)
        crop_width = min(width, (right - left) * 1.12)
        crop_height = crop_width * SIZE[1] / SIZE[0]
        x0 = np.clip((left + right) / 2 - crop_width / 2, 0, width - crop_width)
        y0 = np.clip(top - crop_height * 0.22, 0, height - crop_height)
        windows.append((x0, y0, crop_width, crop_height))
    windows = [np.array(windows[max(0, i - 4):i + 5]).mean(axis=0) for i in range(len(windows))]
    pictures, records = [], []
    for frame, board, (x0, y0, crop_width, crop_height) in zip(frames, boards, windows):
        crop = frame[int(y0):int(y0 + crop_height), int(x0):int(x0 + crop_width)]
        pictures.append(Image.fromarray(cv2.cvtColor(cv2.resize(crop, SIZE, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)))
        scale = SIZE[0] / crop_width
        records.append([[round(float((x - x0) * scale), 1), round(float((y - y0) * scale), 1)] for x, y in board])
    OUT.mkdir(parents=True, exist_ok=True)
    pictures[0].save(OUT / "billboard.webp", save_all=True, append_images=pictures[1:], duration=round(1000 / FPS), loop=0,
                     quality=80, method=6)
    (OUT / "billboard.json").write_text(json.dumps({
        "fps": FPS, "size": list(SIZE), "boards": records,
        "note": "boards: the whole billboard's corners (top-left, top-right, bottom-right, bottom-left) per frame, in output pixels",
    }) + "\n")
    print(len(pictures), "frames; first board", records[0], "last", records[-1])


if __name__ == "__main__":
    main()
