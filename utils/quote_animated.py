"""The animated quote styles: real footage with the quote worked into it.

The footage and the tracking data that goes with it are in assets/quotes
(see the README there for sources and licenses, and scripts/ for how they were
made). Each style returns a GIF.
"""

from __future__ import annotations

import dataclasses
import functools
import io
import json

from PIL import Image, ImageSequence

from utils import quote_styles as qs
from utils import richtext
from utils.imaging import write_animation

MAX_PAGES = 4  # subtitle screens; a longer quote is cut short
SUBTITLE_SIZES = ((26, 2), (22, 2), (20, 3))  # (font size, lines per screen), tried in order


@functools.lru_cache(maxsize=4)
def _tracking(name: str) -> dict:
    return json.loads((qs.ASSETS_DIR / f"{name}.json").read_text())


def _footage(name: str) -> list[Image.Image]:
    with Image.open(qs.ASSETS_DIR / f"{name}.webp") as clip:
        return [frame.convert("RGBA") for frame in ImageSequence.Iterator(clip)]


def _pages(text: richtext.RichText, width: int) -> list[richtext.Layout]:
    """The quote split into subtitle screens of a line or two each."""
    for size, per_page in SUBTITLE_SIZES:
        arranged = richtext.layout(text, qs.INTER_SEMI, size, width, stroke=2)
        if len(arranged.lines) <= MAX_PAGES * per_page:
            break
    else:
        arranged = qs.fit_quote(text, qs.INTER_SEMI, width, MAX_PAGES * per_page * (arranged.line_height + arranged.gap),
                                max_size=size, min_size=size, stroke=2)
    pages = []
    for start in range(0, len(arranged.lines), per_page):
        lines = arranged.lines[start:start + per_page]
        height = len(lines) * arranged.line_height + (len(lines) - 1) * arranged.gap + arranged.stroke * 2
        pages.append(dataclasses.replace(arranged, lines=lines, height=height,
                                         width=round(max(item.width for item in lines)) + arranged.stroke * 2))
    return pages[:MAX_PAGES]


def _schedule(pages: list[richtext.Layout], frames: int) -> list[int]:
    """Which page shows on each frame: each gets time in proportion to its length."""
    weights = [max(8, sum(len(item.piece.text) for line in page.lines for item in line.items)) for page in pages]
    total = sum(weights)
    plan, start = [], 0
    for index, weight in enumerate(weights):
        end = frames if index == len(pages) - 1 else start + round(frames * weight / total)
        plan += [index] * (end - start)
        start = end
    return plan


def stage_talk(quote: qs.Quote) -> tuple[bytes, str]:
    """A speaker on stage, wide shot then close-up, with the quoted person's
    avatar over his face and the quote as yellow subtitles."""
    data = _tracking("stagetalk")
    footage = _footage("stagetalk")
    faces = data["faces"]
    width, height = footage[0].size
    pages = _pages(quote.text, width - 80)
    order = list(range(len(footage)))
    if len(pages) > 2:  # a long quote: play the close-up again, so every screen gets time to be read
        order += list(range(data["cuts"][-1], len(footage)))

    avatar = quote.avatar_image()
    sized: dict[int, Image.Image] = {}
    byline = qs.line(quote.byline, qs.INTER_SEMI, 14, width - 40)
    plan = _schedule(pages, len(order))
    frames = []
    for step, index in enumerate(order):
        frame = footage[index].copy()
        x, y, size = faces[index]
        diameter = max(12, round(size * 1.2))
        if diameter not in sized:
            sized[diameter] = qs.circle_avatar(avatar, diameter)
        qs.paste(frame, sized[diameter], (x - diameter / 2, y - diameter / 2 - size * 0.04))

        page = pages[plan[step]]
        qs.draw_text(frame, page, 40, height - 22 - page.height, width - 80, fill=qs.hex_color("#ffe14d"))
        qs.fill_shape(frame, (12, 12, 12 + byline.width + 20, 12 + byline.height + 10), (0, 0, 0, 120), (byline.height + 10) // 2)
        qs.draw_text(frame, byline, 22, 17, align="left", fill=(255, 255, 255, 235))
        frames.append(frame)
    duration = round(1000 / data["fps"])
    return write_animation(frames, [duration] * len(frames), 0, keep_gif=True), "quote.gif"


for _style in (
    qs.Style("stagetalk", "Stage Talk", "A speaker on stage wearing your avatar, with subtitles (GIF)", stage_talk, animated=True),
):
    qs.register(_style)
