"""Refuses sexual material in what the bot is asked to process, and anything
that looks minors-related everywhere (owner decisions 2026-12-03, see the
plan "neogigabot bot bans and sexual content filter" in the owner's notes).

- Adult content is allowed where the place is age-restricted: an NSFW channel
  (a thread follows its parent), and places with no channel to check (DMs, the
  user-installed app without channel details, the website). Music needs both
  the channel it was asked for in and the voice channel to be NSFW.
- Pictures (image commands): a small NSFW classifier looks at the picture, or
  at up to 8 frames spread over an animation. A frame that reads as sexual is
  then checked for faces, and each face's age is guessed. Sexual and a face
  under MINOR_AGE is a minors-related hit: refused everywhere, logged and
  alerted. When both models are very sure about one frame (it scores
  SURE_NSFW and shows a clear face, SURE_FACE_CONFIDENCE and SURE_FACE_SIZE,
  under SURE_AGE) and the picture is the person's own upload or message, they are
  also banned from the bot (utils/bans.py) for the owner to review. Someone
  else's picture is refused and alerted with both ids, never banned.
- A server may switch off refusing adult pictures outside NSFW channels
  (setting content_filter_images). The minors check and the site blocklist
  stay on.
- Links: ADULT_DOMAINS, checked in what automations send outside NSFW channels.
  Music only plays links from a few sites already, so for music the check is
  yt-dlp's age_limit (cogs/music.py).
- Nothing is ever kept: the log holds who, where, which check and the scores,
  never the picture or the link itself.

The models live in storage/models (scripts/fetch_safety_models.py). Without
them, pictures pass and an error is logged once: the bot keeps working.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

import numpy as np
from PIL import Image, ImageSequence

from utils.db import connect

LOGGER = logging.getLogger("content_filter")

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "storage" / "models"
FACE_PROTOTXT = ROOT / "assets" / "models" / "deploy.prototxt"
FACE_WEIGHTS = ROOT / "assets" / "models" / "res10_300x300_ssd_iter_140000_fp16.caffemodel"

NSFW_THRESHOLD = 0.70  # a frame at or over this reads as sexual
SURE_NSFW = 0.95  # ... and over this, very sure
MINOR_AGE = 16.0  # a guessed age under this is a minors-related hit (the age model is off by about 4.5 years on average)
SURE_AGE = 12.0  # ... and under this, very sure
FACE_CONFIDENCE = 0.6
SURE_FACE_CONFIDENCE = 0.9  # a ban needs a face the detector is this sure of ...
SURE_FACE_SIZE = 48  # ... at least this many pixels across, in the same frame as the very sexual score
MAX_FRAMES = 8
MAX_FACES = 6
REPEAT_WINDOW = 24 * 3600
REPEAT_ALERT = 3  # refusals of one person in a day that alert the owner
THREADS = 2

REFUSAL = "I can't process that."  # minors-related: says nothing more on purpose
NSFW_REFUSAL = "This appears to be an NSFW image. I can only process that in a channel marked NSFW."

# Sites that are for adult content. Matched on the host and its parents
# (www.example.com matches example.com).
ADULT_DOMAINS = frozenset({
    "pornhub.com", "pornhub.org", "xvideos.com", "xvideos2.com", "xnxx.com", "xhamster.com", "xhamster.desi", "xhamster2.com",
    "redtube.com", "youporn.com", "tube8.com", "spankbang.com", "eporner.com", "motherless.com", "beeg.com", "tnaflix.com",
    "empflix.com", "drtuber.com", "sunporno.com", "hellporno.com", "alphaporno.com", "porntube.com", "4tube.com", "fux.com",
    "pornerbros.com", "youjizz.com", "slutload.com", "thisvid.com", "erome.com", "noodlemagazine.com", "rule34video.com",
    "rule34.xxx", "rule34.paheal.net", "gelbooru.com", "e621.net", "nhentai.net", "hanime.tv", "hentaihaven.xxx", "iwara.tv",
    "chaturbate.com", "stripchat.com", "camsoda.com", "cam4.com", "bongacams.com", "myfreecams.com", "livejasmin.com",
    "onlyfans.com", "fansly.com", "manyvids.com", "clips4sale.com", "brazzers.com", "realitykings.com", "bangbros.com",
    "naughtyamerica.com", "porn.com", "porn300.com", "pornone.com", "txxx.com", "hclips.com", "vjav.com", "javhd.com",
    "missav.com", "jable.tv", "xxxymovies.com", "porntrex.com", "pornhat.com", "anysex.com", "fapello.com", "coomer.su",
    "kemono.su", "motherless.xxx", "f95zone.to", "sex.com", "xxx.com", "nudogram.com", "thothub.to",
})
_URL = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?", re.IGNORECASE)

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS content_filter_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    guild_id INTEGER,
    channel_id INTEGER,
    user_id INTEGER,
    command TEXT NOT NULL DEFAULT '',
    check_name TEXT NOT NULL,
    nsfw REAL,
    age REAL,
    sure INTEGER NOT NULL DEFAULT 0,
    action TEXT NOT NULL DEFAULT 'refused'
)
"""


class ContentRefused(ValueError):
    """Raised with a message that is safe to show. A ValueError, so the image
    commands' error handling shows it like their other plain refusals."""

    def __init__(self, message: str | None = None, *, verdict: "Verdict | None" = None) -> None:
        super().__init__(message or refusal_message(verdict))
        self.verdict = verdict


def refusal_message(verdict: "Verdict | None") -> str:
    """What the person is told: where an adult picture is allowed, but nothing for a minors-related one."""
    return NSFW_REFUSAL if verdict is not None and verdict.check == "classifier" else REFUSAL


@dataclass
class Verdict:
    refused: bool
    check: str = ""  # "classifier" (adult outside NSFW), "minor", "blocklist", "age_limit"
    nsfw: float = 0.0  # the highest frame score
    age: float | None = None  # the youngest face guessed in a sexual frame
    sure: bool = False  # minors-related and both models very sure

    @property
    def minor(self) -> bool:
        return self.check == "minor"


# ---------- where adult content is allowed ----------

def channel_allows_adult(channel: Any) -> bool:
    """Whether adult content may be shown here: an age-restricted channel, or
    nowhere to check (DMs, the website, a channel Discord gave no details of)."""
    if channel is None:
        return True
    if getattr(channel, "guild", None) is None and getattr(channel, "guild_id", None) is None:
        return True  # a DM or group DM
    is_nsfw = getattr(channel, "is_nsfw", None)
    if callable(is_nsfw):
        try:
            return bool(is_nsfw())
        except Exception:  # noqa: BLE001 - a partial channel: nothing to check
            return True
    return True


# ---------- links ----------

def adult_domain(text: str) -> str | None:
    """The adult site a text links to, if any."""
    for match in _URL.finditer(text or ""):
        raw = match.group(0)
        host = (urlparse(raw if "://" in raw else f"https://{raw}").hostname or "").lower().rstrip(".")
        parts = host.split(".")
        for i in range(len(parts) - 1):
            candidate = ".".join(parts[i:])
            if candidate in ADULT_DOMAINS:
                return candidate
    return None


# ---------- models ----------

_lock = threading.Lock()
_sessions: dict[str, Any] = {}
_missing_logged = False


def _session(name: str):
    import onnxruntime as ort

    if name not in _sessions:
        options = ort.SessionOptions()
        options.intra_op_num_threads = THREADS
        _sessions[name] = ort.InferenceSession(str(MODELS / name), options, providers=["CPUExecutionProvider"])
    return _sessions[name]


def _face_net():
    import cv2

    if "face" not in _sessions:
        _sessions["face"] = cv2.dnn.readNetFromCaffe(str(FACE_PROTOTXT), str(FACE_WEIGHTS))
    return _sessions["face"]


def models_ready() -> bool:
    global _missing_logged
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        ready = False
    else:
        ready = (MODELS / "nsfw.onnx").is_file() and (MODELS / "age.onnx").is_file() and FACE_WEIGHTS.is_file()
    if not ready and not _missing_logged:
        _missing_logged = True
        LOGGER.error("Content filter models are missing (run scripts/fetch_safety_models.py); pictures are not being checked")
    return ready


def _pixels(image: Image.Image, size: int, mean: tuple[float, ...], std: tuple[float, ...]) -> np.ndarray:
    array = np.asarray(image.convert("RGB").resize((size, size), Image.BILINEAR), dtype=np.float32) / 255.0
    array = (array - np.array(mean, np.float32)) / np.array(std, np.float32)
    return np.ascontiguousarray(array.transpose(2, 0, 1)[None])


def nsfw_score(image: Image.Image) -> float:
    session = _session("nsfw.onnx")
    logits = session.run(None, {session.get_inputs()[0].name: _pixels(image, 224, (0.5,) * 3, (0.5,) * 3)})[0][0]
    exp = np.exp(logits - logits.max())
    return float((exp / exp.sum())[1])


class Face(NamedTuple):
    confidence: float  # the face detector's
    age: float  # guessed
    size: int  # the face box's shorter side, in pixels


def face_ages(image: Image.Image) -> list[float]:
    """Guessed ages of the faces in a picture (most confident faces first)."""
    return [face.age for face in faces(image)]


def faces_with_ages(image: Image.Image) -> list[tuple[float, float]]:
    """(detector confidence, guessed age) for each face, most confident first."""
    return [(face.confidence, face.age) for face in faces(image)]


def faces(image: Image.Image) -> list[Face]:
    """Each face found in a picture with its guessed age, most confident first."""
    import cv2

    rgb = image.convert("RGB")
    bgr = np.asarray(rgb)[:, :, ::-1]
    height, width = bgr.shape[:2]
    net = _face_net()
    net.setInput(cv2.dnn.blobFromImage(cv2.resize(bgr, (300, 300)), 1.0, (300, 300), (104.0, 177.0, 123.0)))
    detections = net.forward()
    found = sorted(((float(detections[0, 0, i, 2]), detections[0, 0, i, 3:7]) for i in range(detections.shape[2])
                    if detections[0, 0, i, 2] >= FACE_CONFIDENCE), key=lambda item: -item[0])[:MAX_FACES]
    session = _session("age.onnx")
    ages: list[Face] = []
    for confidence, box in found:
        x1, y1, x2, y2 = (box * np.array([width, height, width, height])).astype(int)
        if x2 - x1 < 12 or y2 - y1 < 12:
            continue
        pad = int(0.25 * max(x2 - x1, y2 - y1))  # the age model was trained on faces with some hair and chin around them
        face = rgb.crop((max(0, x1 - pad), max(0, y1 - pad), min(width, x2 + pad), min(height, y2 + pad)))
        output = session.run(None, {session.get_inputs()[0].name: _pixels(face, 224, (0.485, 0.456, 0.406), (0.229, 0.224, 0.225))})[0][0]
        ages.append(Face(confidence, float(output[0]), int(min(x2 - x1, y2 - y1))))
    return ages


SAMPLE_SIDE = 640  # the longest side of a sampled frame: enough for the 224 and 300 pixel models and face crops


def sample_frames(data: bytes) -> list[Image.Image]:
    """The picture, or up to MAX_FRAMES frames spread evenly over an animation."""
    with Image.open(io.BytesIO(data)) as image:
        count = getattr(image, "n_frames", 1) or 1
        taken = min(count, MAX_FRAMES)
        wanted = sorted({round(i * (count - 1) / max(1, taken - 1)) for i in range(taken)})
        frames = []
        for index, frame in enumerate(ImageSequence.Iterator(image)):
            if index in wanted:
                # shrunk as it is read: the models look at 224 and 300 pixels, and 8
                # full-size frames of a big GIF held about 1 GB (audit 5, F-206)
                picture = frame.convert("RGB")
                picture.thumbnail((SAMPLE_SIDE, SAMPLE_SIDE))
                frames.append(picture)
            if index >= wanted[-1]:
                break
        return frames


def frame_sure(score: float, found: list[Face]) -> bool:
    """Whether both models are very sure about one frame: very sexual, and a clear,
    large enough face in that same frame guessed very young."""
    return score >= SURE_NSFW and any(
        face.age < SURE_AGE and face.confidence >= SURE_FACE_CONFIDENCE and face.size >= SURE_FACE_SIZE for face in found)


def judge(scores: list[float], ages: list[float], *, adult_allowed: bool, classifier_on: bool, sure: bool | None = None) -> Verdict:
    """The decision from the frame scores and the ages of faces in sexual frames.
    `sure` is whether some single frame was very sure (frame_sure); left out, the
    scores and ages are taken as one frame's."""
    top = max(scores, default=0.0)
    youngest = min(ages) if ages else None
    if top >= NSFW_THRESHOLD and youngest is not None and youngest < MINOR_AGE:
        if sure is None:
            sure = top >= SURE_NSFW and youngest < SURE_AGE
        return Verdict(True, "minor", top, youngest, sure=sure)
    if top >= NSFW_THRESHOLD and not adult_allowed and classifier_on:
        return Verdict(True, "classifier", top, youngest)
    return Verdict(False, "", top, youngest)


def check_picture(data: bytes, *, adult_allowed: bool, classifier_on: bool = True) -> Verdict:
    """Run the models on a picture or animation. CPU-bound: call it off the event loop."""
    if not models_ready():
        return Verdict(False)
    try:
        frames = sample_frames(data)
    except Exception:  # noqa: BLE001 - not a picture Pillow can read: the command fails on it anyway
        return Verdict(False)
    with _lock:  # one picture at a time: each run already uses THREADS cores
        scores = [nsfw_score(frame) for frame in frames]
        ages: list[float] = []
        sure = False
        for frame, score in zip(frames, scores):
            if score >= NSFW_THRESHOLD:
                found = faces(frame)
                ages += [face.age for face in found]
                sure = sure or frame_sure(score, found)
    return judge(scores, ages, adult_allowed=adult_allowed, classifier_on=classifier_on, sure=sure)


def inspect_picture(data: bytes) -> dict[str, Any]:
    """Everything the models see in a picture, for the owner's debug command: each
    sampled frame's score and the faces in every frame (not only sexual ones), and
    the decision in each kind of place. Logs, alerts and bans nothing."""
    started = time.monotonic()
    frames = sample_frames(data)
    with Image.open(io.BytesIO(data)) as image:
        total = getattr(image, "n_frames", 1) or 1
        size = image.size
    rows = []
    sure = False
    with _lock:
        for frame in frames:
            score, found = nsfw_score(frame), faces(frame)
            rows.append({"nsfw": score, "faces": [(face.confidence, face.age) for face in found]})
            sure = sure or frame_sure(score, found)
    scores = [row["nsfw"] for row in rows]
    judged_ages = [age for row in rows if row["nsfw"] >= NSFW_THRESHOLD for _, age in row["faces"]]
    return {
        "frames": rows, "total_frames": total, "size": size, "seconds": time.monotonic() - started,
        "verdicts": {
            "normal": judge(scores, judged_ages, adult_allowed=False, classifier_on=True, sure=sure),
            "normal_classifier_off": judge(scores, judged_ages, adult_allowed=False, classifier_on=False, sure=sure),
            "nsfw": judge(scores, judged_ages, adult_allowed=True, classifier_on=True, sure=sure),
        },
    }


# ---------- the log (never the material itself) ----------

def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(CREATE_SQL)


def record(storage_path: Path, verdict: Verdict, *, guild_id: int | None, channel_id: int | None, user_id: int | None,
           command: str, action: str = "refused") -> int:
    """Log a refusal; returns how many times this person was refused in the last day."""
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO content_filter_log (ts, guild_id, channel_id, user_id, command, check_name, nsfw, age, sure, action) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (int(time.time()), guild_id, channel_id, user_id, command[:100], verdict.check, round(verdict.nsfw, 4),
             None if verdict.age is None else round(verdict.age, 1), int(verdict.sure), action),
        )
        if user_id is None:
            return 1
        return int(connection.execute("SELECT COUNT(*) FROM content_filter_log WHERE user_id = ? AND ts >= ?",
                                      (user_id, int(time.time()) - REPEAT_WINDOW)).fetchone()[0])


def recent(storage_path: Path, limit: int = 200) -> list[dict[str, Any]]:
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        return [dict(row) for row in connection.execute("SELECT * FROM content_filter_log ORDER BY id DESC LIMIT ?", (limit,))]


# ---------- what happens after a refusal ----------

_tasks: set[asyncio.Task] = set()  # DMs in flight (a task with no reference can be collected mid-way)

async def handle_refusal(bot: Any, verdict: Verdict, *, guild_id: int | None, channel_id: int | None, user: Any, command: str,
                         own_picture: bool = True, source_user_id: int | None = None) -> None:
    """Log it (no media), alert the owner on minors-related or repeated
    refusals, and ban the person when a minors-related hit is very sure.

    Only the person's own picture (their upload, or a message of their own) can
    get them banned. Anything else (someone else's post, an avatar, an emoji) is
    refused, logged and alerted with both the person's id and `source_user_id`,
    whoever posted it if that is known, and nobody is banned."""
    user_id = getattr(user, "id", None)
    owner_id = getattr(getattr(bot, "config", None), "owner_id", None)
    action = "refused"
    logged_command = command
    if not own_picture:
        logged_command = f"{command} (picture from user {source_user_id})" if source_user_id else f"{command} (not their own picture)"
    if verdict.sure and own_picture and user_id is not None and user_id != owner_id:
        bans_cog = bot.get_cog("Bans") if hasattr(bot, "get_cog") else None
        if bans_cog is not None:
            try:
                bans_cog.ban_and_enforce("user", user_id, source="content_filter", reason=(
                    f"Automatic: the content filter was very sure a picture sent to /{command} was sexual and showed a minor "
                    f"(scores {verdict.nsfw:.2f}, age {verdict.age:.0f}). Review and lift it if it's wrong."))
                action = "banned"
                notify = getattr(bans_cog, "notify_suspended", None)
                if notify is not None:  # in the background: the refusal reply shouldn't wait on a DM
                    task = asyncio.create_task(notify(user))
                    _tasks.add(task)
                    task.add_done_callback(_tasks.discard)
            except Exception:  # noqa: BLE001 - refused and alerted all the same
                LOGGER.exception("Could not ban user %s after a content filter hit", user_id)
    try:
        count = record(bot.storage_path, verdict, guild_id=guild_id, channel_id=channel_id, user_id=user_id, command=logged_command, action=action)
        if not own_picture and source_user_id is not None and source_user_id != user_id:  # the poster gets a row too
            record(bot.storage_path, verdict, guild_id=guild_id, channel_id=channel_id, user_id=source_user_id,
                   command=f"{command} (run by user {user_id})")
    except Exception:  # noqa: BLE001 - the refusal stands even if the log can't be written
        LOGGER.exception("Could not log a content filter refusal")
        count = 1
    where = f"server {guild_id}" if guild_id else "a DM or the user app"
    if verdict.minor:
        outcome = "; user auto-banned" if action == "banned" else ""
        if not own_picture:
            source = f"posted by user {source_user_id}" if source_user_id else "not from a known poster"
            outcome = f"; the picture was {source}, not theirs, so nobody was auto-banned" + ("" if not verdict.sure else " (both models very sure)")
        # an ERROR becomes an owner alert (utils/error_alerts.py)
        logging.getLogger("content_filter.minor").error(
            "Content filter: minors-related picture refused from user %s in %s (/%s, nsfw %.2f, age %.0f)%s",
            user_id, where, command, verdict.nsfw, verdict.age or 0, outcome, extra={"urgent": True})  # each one at once
    elif count >= REPEAT_ALERT:
        logging.getLogger("content_filter.repeated").error(
            "Content filter: user %s was refused %s times in a day (latest in %s, /%s)", user_id, count, where, command)
    else:
        LOGGER.info("Content filter refused a picture from user %s in %s (/%s, %s)", user_id, where, command, verdict.check)
