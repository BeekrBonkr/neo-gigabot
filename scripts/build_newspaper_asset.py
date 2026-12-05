"""Build assets/quotes/newspaper.webp, newspaper_hands.png and newspaper.json
for the newspaper quote style.

The footage is from "County on the Move" (1957-58, Bergen County Board of
Chosen Freeholders), Prelinger Archives, public domain:
https://archive.org/details/6162_County_on_the_Move_00_26_52_08

Download the film, cut 0:22 to 0:42 from it (`ffmpeg -ss 22 -t 20 -i <film> -an
-c:v libx264 trim.mp4`), and run:

  .venv/bin/python scripts/build_newspaper_asset.py trim.mp4

Three shots: a paperboy runs up a front walk, the paper lands on the step, then
hands hold the front page up. In the last shot the page's corners are tracked
from frame to frame (feature matching against one frame whose corners were
measured by hand), and the hands holding it are masked so the quote style can
draw them back over the new page.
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
SIZE = (640, 480)
# (start seconds, length seconds) in the trim
SHOTS = ((3.0, 2.6), (6.0, 0.9), (11.6, 4.0))
# The held-page shot's reference frame and the page's corners there
# (top-left, top-right, bottom-right, bottom-left of the printed page, in pixels).
REFERENCE_SECONDS = 13.0
# The sheet bends toward the camera at the bottom, so the bottom-left corner
# (under the arm) sits lower than a flat page's would.
REFERENCE_CORNERS = [(285, 27), (512, 141), (403, 317), (148, 293)]


def grab(video: Path, start: float, length: float, folder: Path) -> list[np.ndarray]:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(start), "-t", str(length), "-i", str(video),
                    "-vf", f"fps={FPS},scale={SIZE[0]}:{SIZE[1]}", str(folder / "%04d.png")], check=True)
    frames = [cv2.imread(str(path)) for path in sorted(folder.glob("*.png"))]
    for path in folder.glob("*.png"):
        path.unlink()
    return frames


def page_mask(corners, grow: int = 25) -> np.ndarray:
    mask = np.zeros((SIZE[1], SIZE[0]), np.uint8)
    cv2.fillConvexPoly(mask, np.array(corners, np.int32), 255)
    return cv2.dilate(mask, np.ones((grow, grow), np.uint8))


def track(frames: list[np.ndarray], reference: np.ndarray) -> list[list[list[float]]]:
    """The page's corners in every frame, from a homography between the
    reference frame and each frame, fitted on features found on the page."""
    orb = cv2.ORB_create(3000)
    gray_ref = cv2.cvtColor(reference, cv2.COLOR_BGR2GRAY)
    ref_points, ref_desc = orb.detectAndCompute(gray_ref, page_mask(REFERENCE_CORNERS, 1))
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
    corners = np.array(REFERENCE_CORNERS, np.float32).reshape(-1, 1, 2)
    found = []
    for frame in frames:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        guess = found[-1] if found else REFERENCE_CORNERS
        points, desc = orb.detectAndCompute(gray, page_mask(guess, 61))
        homography = None
        if desc is not None and len(points) >= 12:
            matches = sorted(matcher.match(ref_desc, desc), key=lambda m: m.distance)[:400]
            if len(matches) >= 12:
                source = np.float32([ref_points[m.queryIdx].pt for m in matches]).reshape(-1, 1, 2)
                target = np.float32([points[m.trainIdx].pt for m in matches]).reshape(-1, 1, 2)
                homography, inliers = cv2.findHomography(source, target, cv2.RANSAC, 3.0)
                if homography is not None and int(inliers.sum()) < 15:
                    homography = None
        if homography is None:
            found.append(list(map(list, guess)))
            print("  frame kept from the last one (tracking lost)")
            continue
        found.append(cv2.perspectiveTransform(corners, homography).reshape(-1, 2).tolist())
    # take the jitter out: average each corner over the frames around it
    array = np.array(found)
    smoothed = [np.mean(array[max(0, i - 2):i + 3], axis=0) for i in range(len(array))]
    return [[[round(float(x), 1), round(float(y), 1)] for x, y in item] for item in smoothed]


def hands(frame: np.ndarray, corners) -> np.ndarray:
    """Where skin covers the page: kept from the footage over the new page."""
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    skin = cv2.inRange(hsv, (0, 55, 70), (22, 210, 255)) | cv2.inRange(hsv, (170, 55, 70), (180, 210, 255))
    skin = cv2.morphologyEx(skin, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    skin = cv2.morphologyEx(skin, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    skin &= page_mask(corners, 9)
    return cv2.GaussianBlur(skin, (5, 5), 0)


def main() -> None:
    video = Path(sys.argv[1])
    with tempfile.TemporaryDirectory() as tmp:
        shots = [grab(video, start, length, Path(tmp)) for start, length in SHOTS]
        reference = grab(video, REFERENCE_SECONDS, 1 / FPS, Path(tmp))[0]
    held = shots[-1]
    pages = track(held, reference)
    frames = [frame for shot in shots for frame in shot]
    first_held = len(frames) - len(held)
    masks = [hands(frame, corners) for frame, corners in zip(held, pages)]

    OUT.mkdir(parents=True, exist_ok=True)
    duration = round(1000 / FPS)
    pictures = [Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)) for frame in frames]
    pictures[0].save(OUT / "newspaper.webp", save_all=True, append_images=pictures[1:], duration=duration, loop=0, quality=80, method=6)
    # the held shot's hand masks stacked top to bottom in one picture (an animated WebP would merge identical frames)
    Image.fromarray(np.vstack(masks)).save(OUT / "newspaper_hands.png", optimize=True)
    cuts, total = [], 0
    for shot in shots[:-1]:
        total += len(shot)
        cuts.append(total)
    (OUT / "newspaper.json").write_text(json.dumps({
        "fps": FPS, "size": list(SIZE), "cuts": cuts, "page_from": first_held, "pages": pages,
        "note": "pages: the printed page's corners (top-left, top-right, bottom-right, bottom-left) per frame from page_from on",
    }) + "\n")
    print(f"{len(frames)} frames, page tracked in {len(pages)}; wrote", OUT / "newspaper.webp")


if __name__ == "__main__":
    main()
