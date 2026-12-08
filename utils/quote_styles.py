"""The looks /image text quote and the Quote Message menu can draw.

Each style takes a `Quote` (the words, who said them, where and when, and
their avatar) and returns the finished file. Every style shows the year, the
server's name and the author's real username, whatever else it shows.

Styles are drawn with Pillow alone and run in a worker thread (the caller's
job). Animated styles live in `quote_animated` and are registered here too, so
this module is the one list of styles.
"""

from __future__ import annotations

import io
import math
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from utils import richtext
from utils.richtext import RichText

# ---------- fonts (assets/fonts, all SIL Open Font License) ----------

INTER = "Inter-Regular.ttf"
INTER_SEMI = "Inter-SemiBold.ttf"
INTER_BOLD = "Inter-Bold.ttf"
PLAYFAIR_ITALIC = "PlayfairDisplay-MediumItalic.ttf"
PLAYFAIR_SEMI = "PlayfairDisplay-SemiBold.ttf"
PLAYFAIR_HEAVY = "PlayfairDisplay-ExtraBold.ttf"
OUTFIT_SEMI = "Outfit-SemiBold.ttf"
CAVEAT = "Caveat-SemiBold.ttf"
OSWALD_BOLD = "Oswald-Bold.ttf"
LORA_ITALIC = "Lora-Italic.ttf"

ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets" / "quotes"
SUPERSAMPLE = 4  # shapes are drawn this much bigger and scaled down, for smooth edges
SHRINK_FLOOR = 20  # a quote is never cut shorter than this many characters
SHRINK_ATTEMPTS = 30


@dataclass(slots=True)
class Quote:
    text: RichText
    display_name: str
    username: str
    server: str
    channel: str | None
    when: datetime
    avatar: bytes
    color: tuple[int, int, int] | None = None  # the author's role color; None when they have none

    @property
    def year(self) -> int:
        return self.when.year

    @property
    def date(self) -> str:
        return f"{self.when:%b} {self.when.day}, {self.when.year}"

    @property
    def long_date(self) -> str:
        return f"{self.when:%B} {self.when.day}, {self.when.year}"

    @property
    def byline(self) -> str:
        return f"@{self.username} · {self.server} · {self.year}"

    def accent(self, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
        return self.color or fallback

    def avatar_image(self) -> Image.Image:
        with Image.open(io.BytesIO(self.avatar)) as source:
            source.seek(0)  # an animated avatar: its first frame
            return source.convert("RGBA")


@dataclass(frozen=True, slots=True)
class Style:
    key: str
    label: str
    description: str
    render: Callable[[Quote], tuple[bytes, str]]
    animated: bool = False
    # A photo whose license asks for its credit wherever it is shown (CC BY): posted with every quote in the style (audit 5, F-269).
    credit: str = ""


# ---------- drawing helpers ----------

def hex_color(value: str, alpha: int = 255) -> tuple[int, int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16), alpha


def rgba(color: tuple[int, ...], alpha: int = 255) -> tuple[int, int, int, int]:
    return color[0], color[1], color[2], alpha


def cover(image: Image.Image, size: tuple[int, int], centering: tuple[float, float] = (0.5, 0.5)) -> Image.Image:
    return ImageOps.fit(image, size, Image.LANCZOS, centering=centering)


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    width, height = size
    big = Image.new("L", (width * SUPERSAMPLE, height * SUPERSAMPLE), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * SUPERSAMPLE, fill=255)
    return big.resize(size, Image.LANCZOS)


def circle_mask(diameter: int) -> Image.Image:
    big = Image.new("L", (diameter * SUPERSAMPLE,) * 2, 0)
    ImageDraw.Draw(big).ellipse((0, 0, big.width - 1, big.height - 1), fill=255)
    return big.resize((diameter, diameter), Image.LANCZOS)


def masked(image: Image.Image, mask: Image.Image) -> Image.Image:
    out = image.copy()
    out.putalpha(Image.fromarray(np.minimum(np.asarray(image.getchannel("A")), np.asarray(mask))))
    return out


def circle_avatar(avatar: Image.Image, diameter: int) -> Image.Image:
    return masked(cover(avatar, (diameter, diameter)), circle_mask(diameter))


def rounded_avatar(avatar: Image.Image, side: int, radius: int) -> Image.Image:
    return masked(cover(avatar, (side, side)), rounded_mask((side, side), radius))


def paste(canvas: Image.Image, image: Image.Image, xy: tuple[int, int]) -> None:
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(image, (round(xy[0]), round(xy[1])), image)
    canvas.alpha_composite(layer)


def fill_shape(canvas: Image.Image, box: tuple[int, int, int, int], color: tuple[int, int, int, int], radius: int = 0) -> None:
    left, top, right, bottom = (round(v) for v in box)
    size = (max(1, right - left), max(1, bottom - top))
    shape = Image.new("RGBA", size, color)
    if radius:
        shape = masked(shape, rounded_mask(size, radius))
    paste(canvas, shape, (left, top))


def outline_shape(canvas: Image.Image, box: tuple[int, int, int, int], color: tuple[int, int, int, int], radius: int, width: int) -> None:
    left, top, right, bottom = (round(v) for v in box)
    size = (right - left, bottom - top)
    outer = np.asarray(rounded_mask(size, radius)).astype(np.int16)
    inner = np.zeros_like(outer)
    inner_size = (size[0] - width * 2, size[1] - width * 2)
    inner[width:width + inner_size[1], width:width + inner_size[0]] = np.asarray(rounded_mask(inner_size, max(1, radius - width)))
    ring = Image.fromarray(np.clip(outer - inner, 0, 255).astype(np.uint8))
    shape = Image.new("RGBA", size, color)
    shape.putalpha(Image.fromarray((np.asarray(ring).astype(np.float32) * color[3] / 255).astype(np.uint8)))
    paste(canvas, shape, (left, top))


def drop_shadow(canvas: Image.Image, box: tuple[int, int, int, int], radius: int, blur: int, offset: int = 0, alpha: int = 120) -> None:
    left, top, right, bottom = (round(v) for v in box)
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle((left, top + offset, right, bottom + offset), radius, fill=(0, 0, 0, alpha))
    canvas.alpha_composite(layer.filter(ImageFilter.GaussianBlur(blur)))


def linear_mask(size: tuple[int, int], angle: float, stops: list[tuple[float, float]]) -> Image.Image:
    """A gradient like CSS linear-gradient: `angle` in degrees, 90 runs left to
    right, 180 top to bottom. Stops are (position 0 to 1, value 0 to 255)."""
    width, height = size
    radians = math.radians(angle)
    dx, dy = math.sin(radians), -math.cos(radians)
    span = abs(width * dx) + abs(height * dy)
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    position = ((xs - width / 2) * dx + (ys - height / 2) * dy) / span + 0.5
    values = np.interp(position, [p for p, _ in stops], [v for _, v in stops])
    return Image.fromarray(np.clip(values, 0, 255).astype(np.uint8), "L")


def grayscale_mix(image: Image.Image, amount: float) -> Image.Image:
    gray = ImageOps.grayscale(image.convert("RGB")).convert("RGBA")
    gray.putalpha(image.getchannel("A"))
    return Image.blend(image, gray, amount)


def adjust(image: Image.Image, *, color: float = 1.0, contrast: float = 1.0, brightness: float = 1.0) -> Image.Image:
    alpha = image.getchannel("A")
    out = image.convert("RGB")
    if color != 1.0:
        out = ImageEnhance.Color(out).enhance(color)
    if contrast != 1.0:
        out = ImageEnhance.Contrast(out).enhance(contrast)
    if brightness != 1.0:
        out = ImageEnhance.Brightness(out).enhance(brightness)
    out = out.convert("RGBA")
    out.putalpha(alpha)
    return out


def blurred_backdrop(avatar: Image.Image, size: tuple[int, int], blur: int, *, color: float = 1.0, brightness: float = 1.0,
                     zoom: float = 1.2) -> Image.Image:
    """The avatar blown up past the edges and blurred into a wash of its colors."""
    width, height = size
    big = cover(avatar, (round(width * zoom), round(height * zoom)))
    small = big.resize((max(1, big.width // 4), max(1, big.height // 4)), Image.LANCZOS)  # blur at a quarter size: much faster
    small = small.filter(ImageFilter.GaussianBlur(max(1, blur // 4)))
    big = adjust(small.resize(big.size, Image.LANCZOS), color=color, brightness=brightness)
    left, top = (big.width - width) // 2, (big.height - height) // 2
    return big.crop((left, top, left + width, top + height))


def perspective(quad: list[tuple[float, float]], size: tuple[int, int]) -> list[float]:
    """Pillow PERSPECTIVE coefficients that put a picture of `size` onto the
    four corners of `quad` (top-left, top-right, bottom-right, bottom-left)."""
    width, height = size
    source = [(0, 0), (width, 0), (width, height), (0, height)]
    rows, values = [], []
    for (x, y), (u, v) in zip(quad, source):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values += [u, v]
    return list(np.linalg.solve(np.array(rows, dtype=np.float64), np.array(values, dtype=np.float64)))


def warp_onto(canvas: Image.Image, image: Image.Image, quad: list[tuple[float, float]]) -> None:
    warped = image.convert("RGBA").transform(canvas.size, Image.PERSPECTIVE, perspective(quad, image.size), Image.BICUBIC)
    canvas.alpha_composite(warped)


# ---------- text helpers ----------

def fit_quote(text: RichText, font: str, width: int, height: int, *, max_size: int, min_size: int,
              wrap: Callable[[RichText], RichText] = lambda t: t, gap: int | None = None, stroke: int = 0) -> richtext.Layout:
    """The quote at the largest size that fits the box. When even `min_size`
    is too big, the quote is cut shorter (ending in an ellipsis) until it fits."""
    pieces = richtext.clusters(text.text)
    keep, attempts, current = len(pieces), 0, text
    while True:
        arranged = richtext.fit(wrap(current), font, width, height, min_size=min_size, max_size=max_size, gap=gap, stroke=stroke)
        if (arranged.height <= height and arranged.width <= width) or keep <= SHRINK_FLOOR or attempts >= SHRINK_ATTEMPTS:
            return arranged
        attempts += 1
        keep = max(SHRINK_FLOOR, keep - max(10, keep // 10))
        current = RichText("".join(pieces[:keep]).rstrip() + richtext.ELLIPSIS, text.images)


def quoted(text: RichText) -> RichText:
    return "“" + text + "”"


def line(text: str | RichText, font: str, size: int, max_width: int, *, min_size: int | None = None) -> richtext.Layout:
    return richtext.fit_line(text, font, size, max_width, min_size=min_size if min_size is not None else max(10, size * 2 // 3))


def draw_text(canvas: Image.Image, arranged: richtext.Layout, left: int, top: int, box_width: int | None = None, *,
              fill=(255, 255, 255, 255), align: str = "center", shadow=None, stroke_fill=(0, 0, 0, 255), blur_shadow: int = 0,
              shadow_color=(0, 0, 0, 160)) -> None:
    """Draw on a layer of its own and composite it, so see-through colors blend
    with what is underneath instead of punching holes in it."""
    if blur_shadow:
        under = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        arranged.draw(under, round(left), round(top + blur_shadow // 3), box_width, fill=shadow_color, stroke_fill=shadow_color, align=align)
        canvas.alpha_composite(under.filter(ImageFilter.GaussianBlur(blur_shadow)))
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    arranged.draw(layer, round(left), round(top), box_width, fill=fill, align=align, shadow=shadow, stroke_fill=stroke_fill)
    canvas.alpha_composite(layer)


class Tracked:
    """Letter-spaced capitals on one line, for small labels: each character is
    laid out on its own (whitespace inside a layout only ever becomes one
    word gap, so spacing characters cannot do this). Draws like a Layout."""

    def __init__(self, text: str, font: str, size: int, tracking: int | None = None):
        tracking = round(size * 0.22) if tracking is None else tracking
        word_gap = round(size * 0.35) + tracking * 2
        self.parts: list[tuple[richtext.Layout, int]] = []
        x = 0
        for index, word in enumerate(text.upper().split()):
            if index:
                x += word_gap
            for cluster in richtext.clusters(word):
                arranged = richtext.layout(cluster, font, size)
                self.parts.append((arranged, x))
                x += arranged.width + tracking
            x -= tracking
        self.width = max(0, x)
        self.height = max((arranged.height for arranged, _ in self.parts), default=0)

    def draw(self, image: Image.Image, left: int, top: int, box_width: int | None = None, *, fill=(255, 255, 255, 255),
             align: str = "center", shadow=None, stroke_fill=(0, 0, 0, 255)) -> None:
        if box_width is not None and align == "center":
            left += (box_width - self.width) // 2
        elif box_width is not None and align == "right":
            left += box_width - self.width
        for arranged, x in self.parts:
            arranged.draw(image, left + x, top, fill=fill, align="left", shadow=shadow, stroke_fill=stroke_fill)


def to_png(image: Image.Image, stem: str) -> tuple[bytes, str]:
    output = io.BytesIO()
    image.convert("RGB").save(output, "PNG", optimize=False)
    return output.getvalue(), f"{stem}.png"


# ---------- the still styles ----------

def portrait(quote: Quote) -> tuple[bytes, str]:
    """The avatar in color on the left, fading into black on a slant, with an
    italic serif quote on the right."""
    width, height = 1200, 630
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    photo = adjust(cover(quote.avatar_image(), (820, height), (0.5, 0.4)), contrast=1.05, brightness=0.95)
    # the fade runs a little clockwise of left-to-right, and ends before the photo's right edge everywhere
    photo.putalpha(linear_mask(photo.size, 108, [(0.0, 255), (0.40, 255), (0.76, 0), (1.0, 0)]))
    paste(canvas, photo, (-50, 0))

    left, right = 610, 1150
    body = fit_quote(quote.text, PLAYFAIR_ITALIC, right - left, 330, max_size=60, min_size=24, wrap=quoted)
    name = line(f"- {quote.display_name}", INTER_SEMI, 30, right - left)
    byline = line(quote.byline, INTER, 22, right - left)
    total = body.height + 36 + name.height + 12 + byline.height
    top = (height - total) // 2
    draw_text(canvas, body, left, top, right - left, blur_shadow=6)
    top += body.height + 36
    draw_text(canvas, name, left, top, right - left)
    draw_text(canvas, byline, left, top + name.height + 12, right - left, fill=hex_color("#9a9a9a"))
    return to_png(canvas, "quote")


def message_card(quote: Quote) -> tuple[bytes, str]:
    """The message redrawn as a chat message, on a blur of the avatar's colors."""
    width, height = 1200, 630
    canvas = blurred_backdrop(quote.avatar_image(), (width, height), 60, color=1.3, brightness=0.55)
    card_width, pad, avatar_size = 1060, 40, 92
    text_left = pad + avatar_size + 28
    text_width = card_width - text_left - pad

    name_color = rgba(quote.accent((242, 243, 245)))
    name = line(quote.display_name, INTER_SEMI, 34, text_width // 2)
    meta = line(f"@{quote.username}  ·  {quote.date}", INTER, 24, text_width - name.width - 16)
    body = fit_quote(quote.text, INTER, text_width, 330, max_size=36, min_size=18)
    content_height = max(avatar_size, name.height + 12 + body.height)
    card_height = content_height + pad * 2
    card_left, card_top = (width - card_width) // 2, (height - card_height) // 2 - 12

    drop_shadow(canvas, (card_left, card_top, card_left + card_width, card_top + card_height), 28, 26, 16, 140)
    fill_shape(canvas, (card_left, card_top, card_left + card_width, card_top + card_height), hex_color("#313338"), 28)
    paste(canvas, circle_avatar(quote.avatar_image(), avatar_size), (card_left + pad, card_top + pad))
    x, y = card_left + text_left, card_top + pad
    draw_text(canvas, name, x, y, align="left", fill=name_color)
    draw_text(canvas, meta, x + name.width + 16, y + (name.height - meta.height) // 2 + 2, align="left", fill=hex_color("#949ba4"))
    draw_text(canvas, body, x, y + name.height + 12, text_width, align="left", fill=hex_color("#dbdee1"))

    where = f"#{quote.channel}  ·  {quote.server}" if quote.channel else quote.server
    footer = line(where, INTER_SEMI, 22, width - 80)
    draw_text(canvas, footer, width - 32 - footer.width, height - 26 - footer.height, align="left", fill=(255, 255, 255, 150))
    return to_png(canvas, "quote")


def editorial(quote: Quote) -> tuple[bytes, str]:
    """A magazine pull quote: cream paper, a big quotation mark in the role
    color, a serif quote and a byline."""
    width, height = 1200, 630
    ink, soft = hex_color("#1d1a16"), hex_color("#6b6458")
    canvas = Image.new("RGBA", (width, height), hex_color("#f4efe4"))
    mark = richtext.layout("“", PLAYFAIR_HEAVY, 300)
    draw_text(canvas, mark, 50, -70, align="left", fill=rgba(quote.accent((192, 57, 43))))

    left, right = 72, width - 72
    body = fit_quote(quote.text, PLAYFAIR_SEMI, right - left, 300, max_size=54, min_size=22)
    draw_text(canvas, body, left, 150, right - left, align="left", fill=ink)

    fill_shape(canvas, (left, 466, left + 120, 470), ink)
    avatar_size = 76
    paste(canvas, circle_avatar(quote.avatar_image(), avatar_size), (left, 500))
    date = line(quote.long_date, LORA_ITALIC, 26, 300)
    text_left = left + avatar_size + 20
    room = right - text_left - date.width - 30
    name = line(quote.display_name, INTER_SEMI, 28, room)
    sub = line(f"@{quote.username} in {quote.server}", INTER, 22, room)
    block = name.height + 6 + sub.height
    y = 500 + (avatar_size - block) // 2
    draw_text(canvas, name, text_left, y, align="left", fill=ink)
    draw_text(canvas, sub, text_left, y + name.height + 6, align="left", fill=soft)
    draw_text(canvas, date, right - date.width, 500 + (avatar_size - date.height) // 2, align="left", fill=soft)
    return to_png(canvas, "quote")


def aura(quote: Quote) -> tuple[bytes, str]:
    """The avatar blurred into a wash of its own colors, with a frosted card."""
    size = 800
    avatar = quote.avatar_image()
    canvas = blurred_backdrop(avatar, (size, size), 110, color=1.8, zoom=1.6)
    card_width, pad, avatar_size = 660, 52, 140
    inner = card_width - pad * 2
    body = fit_quote(quote.text, OUTFIT_SEMI, inner, 330, max_size=44, min_size=20)
    name = line(f"- {quote.display_name}", INTER_SEMI, 26, inner)
    byline = line(quote.byline, INTER, 20, inner)
    card_height = pad + avatar_size + 24 + body.height + 24 + name.height + 8 + byline.height + pad - 8
    left, top = (size - card_width) // 2, (size - card_height) // 2
    box = (left, top, left + card_width, top + card_height)

    drop_shadow(canvas, box, 44, 30, 12, 70)
    # frosted: the backdrop under the card blurred again and lightened
    frosted = canvas.crop(box).filter(ImageFilter.GaussianBlur(18))
    frosted = Image.alpha_composite(frosted, Image.new("RGBA", frosted.size, (255, 255, 255, 40)))
    paste(canvas, masked(frosted, rounded_mask(frosted.size, 44)), (left, top))
    outline_shape(canvas, box, (255, 255, 255, 100), 44, 2)

    ring = avatar_size + 12
    fill_shape(canvas, ((size - ring) // 2, top + pad - 6, (size + ring) // 2, top + pad - 6 + ring), (255, 255, 255, 210), ring // 2)
    paste(canvas, circle_avatar(avatar, avatar_size), ((size - avatar_size) // 2, top + pad))
    y = top + pad + avatar_size + 24
    draw_text(canvas, body, left + pad, y, inner, blur_shadow=8, shadow_color=(0, 0, 0, 110))
    y += body.height + 24
    draw_text(canvas, name, left + pad, y, inner, fill=(255, 255, 255, 235), blur_shadow=6, shadow_color=(0, 0, 0, 90))
    draw_text(canvas, byline, left + pad, y + name.height + 8, inner, fill=(255, 255, 255, 200), blur_shadow=6, shadow_color=(0, 0, 0, 90))
    return to_png(canvas, "quote")


def night_market(quote: Quote) -> tuple[bytes, str]:
    """The bot's own panel colors: a dark grid, blue and magenta glows."""
    width, height = 1200, 630
    canvas = Image.new("RGBA", (width, height), hex_color("#0b0c18"))
    grid = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(grid)
    for x in range(0, width, 48):
        draw.line((x, 0, x, height), fill=hex_color("#262a47", 130), width=2)
    for y in range(0, height, 48):
        draw.line((0, y, width, y), fill=hex_color("#262a47", 130), width=2)
    canvas.alpha_composite(grid)
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(glow)
    draw.ellipse((-160, -280, 480, 360), fill=hex_color("#7d9bff", 140))
    draw.ellipse((780, 310, 1420, 950), fill=hex_color("#e06fdc", 140))
    canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(130)))

    avatar_size, radius = 240, 52
    avatar_left, avatar_top = 64, (height - avatar_size) // 2
    halo = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(halo).rounded_rectangle((avatar_left - 14, avatar_top - 14, avatar_left + avatar_size + 14, avatar_top + avatar_size + 14),
                                           radius + 14, fill=hex_color("#7d9bff", 150))
    canvas.alpha_composite(halo.filter(ImageFilter.GaussianBlur(24)))
    fill_shape(canvas, (avatar_left - 10, avatar_top - 10, avatar_left + avatar_size + 10, avatar_top + avatar_size + 10), hex_color("#7d9bff"), radius + 10)
    fill_shape(canvas, (avatar_left - 6, avatar_top - 6, avatar_left + avatar_size + 6, avatar_top + avatar_size + 6), hex_color("#14162a"), radius + 6)
    paste(canvas, rounded_avatar(quote.avatar_image(), avatar_size, radius), (avatar_left, avatar_top))

    left, right = avatar_left + avatar_size + 56, width - 60
    room = right - left
    body = fit_quote(quote.text, OUTFIT_SEMI, room, 330, max_size=50, min_size=20, wrap=quoted)
    name = line(quote.display_name, INTER_SEMI, 30, room * 5 // 10)
    pill_text = line(quote.server, INTER_SEMI, 22, room - name.width - 60)
    byline = line(f"@{quote.username} · {quote.year}", INTER, 22, room)
    total = body.height + 28 + name.height + 10 + byline.height
    y = (height - total) // 2
    draw_text(canvas, body, left, y, room, align="left", fill=hex_color("#f1f2fb"))
    y += body.height + 28
    draw_text(canvas, name, left, y, align="left", fill=rgba(quote.accent((185, 200, 255))))
    pill_left, pill_height = left + name.width + 16, pill_text.height + 10
    pill_top = y + (name.height - pill_height) // 2
    fill_shape(canvas, (pill_left, pill_top, pill_left + pill_text.width + 28, pill_top + pill_height), hex_color("#e06fdc", 46), pill_height // 2)
    draw_text(canvas, pill_text, pill_left + 14, pill_top + 5, align="left", fill=hex_color("#f0a6ec"))
    draw_text(canvas, byline, left, y + name.height + 10, align="left", fill=hex_color("#9195b5"))
    return to_png(canvas, "quote")


def cinematic(quote: Quote) -> tuple[bytes, str]:
    """A film still: the avatar across the frame, letterbox bars and yellow
    subtitles."""
    width, height, bar = 1200, 630, 68
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    photo = cover(quote.avatar_image(), (width, height), (0.5, 0.35))
    photo = adjust(grayscale_mix(photo, 0.35), contrast=1.15, brightness=0.72)
    canvas.alpha_composite(photo)
    shade = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    shade.putalpha(linear_mask((width, height), 180, [(0.0, 0), (0.42, 0), (1.0, 210)]))
    canvas.alpha_composite(shade)
    fill_shape(canvas, (0, 0, width, bar), (0, 0, 0, 255))
    fill_shape(canvas, (0, height - bar, width, height), (0, 0, 0, 255))

    left, right = 90, width - 90
    body = fit_quote(quote.text, INTER_SEMI, right - left, 190, max_size=42, min_size=20, stroke=3)
    label = Tracked(quote.display_name, OSWALD_BOLD, 22)
    if label.width > right - left:
        label = line(quote.display_name.upper(), OSWALD_BOLD, 22, right - left)
    bottom = height - bar - 30
    draw_text(canvas, body, left, bottom - body.height, right - left, fill=hex_color("#ffe14d"), stroke_fill=(0, 0, 0, 255))
    draw_text(canvas, label, left, bottom - body.height - 12 - label.height, right - left, fill=hex_color("#dddddd"))
    credit = line(quote.byline, INTER, 18, width - 120)
    draw_text(canvas, credit, 60, height - bar + (bar - credit.height) // 2, width - 120, fill=hex_color("#8a8a8a"))
    return to_png(canvas, "quote")


def _minimal(quote: Quote, dark: bool) -> tuple[bytes, str]:
    size = 800
    page, card = (hex_color("#0b0c18"), hex_color("#1d2038")) if dark else (hex_color("#eef0f5"), hex_color("#ffffff"))
    ink, muted = (hex_color("#f1f2fb"), hex_color("#9195b5")) if dark else (hex_color("#12132a"), hex_color("#62668a"))
    canvas = Image.new("RGBA", (size, size), page)
    card_width, pad, avatar_size = 680, 52, 80
    inner = card_width - pad * 2
    name = line(quote.display_name, INTER_BOLD, 30, inner - avatar_size - 20)
    handle = line(f"@{quote.username}", INTER, 24, inner - avatar_size - 20)
    body = fit_quote(quote.text, INTER_SEMI, inner, 400, max_size=48, min_size=20, gap=8)
    date = line(quote.date, INTER, 22, inner // 2)
    server = line(quote.server, INTER, 22, inner - date.width - 24)
    card_height = pad + avatar_size + 30 + body.height + 34 + date.height + pad
    left, top = (size - card_width) // 2, (size - card_height) // 2
    if dark:
        drop_shadow(canvas, (left, top, left + card_width, top + card_height), 44, 30, 14, 160)
    else:
        drop_shadow(canvas, (left, top, left + card_width, top + card_height), 44, 3, 2, 14)
        drop_shadow(canvas, (left, top, left + card_width, top + card_height), 44, 30, 18, 30)
    fill_shape(canvas, (left, top, left + card_width, top + card_height), card, 44)

    x, y = left + pad, top + pad
    paste(canvas, circle_avatar(quote.avatar_image(), avatar_size), (x, y))
    block = name.height + 4 + handle.height
    draw_text(canvas, name, x + avatar_size + 20, y + (avatar_size - block) // 2, align="left", fill=ink)
    draw_text(canvas, handle, x + avatar_size + 20, y + (avatar_size - block) // 2 + name.height + 4, align="left", fill=muted)
    y += avatar_size + 30

    # a highlighter stroke in the role color under each line of the quote
    accent = quote.accent((125, 155, 255))
    band = max(6, round(body.size * 0.36))
    for row, placed in enumerate(body.lines):
        line_top = y + row * (body.line_height + body.gap)
        base = line_top + body.ascent + max(2, body.size // 10)
        fill_shape(canvas, (x - 2, base - band, x + placed.width + 4, base), rgba(accent, 150 if not dark else 170))
    draw_text(canvas, body, x, y, inner, align="left", fill=ink)
    y += body.height + 34
    draw_text(canvas, server, x, y, align="left", fill=muted)
    draw_text(canvas, date, x + inner - date.width, y, align="left", fill=muted)
    return to_png(canvas, "quote")


def minimal_light(quote: Quote) -> tuple[bytes, str]:
    return _minimal(quote, dark=False)


def minimal_dark(quote: Quote) -> tuple[bytes, str]:
    return _minimal(quote, dark=True)


# The print in assets/quotes/polaroid.jpg: its photo area and the writing
# area of the strip under it, as corners (top-left, top-right, bottom-right, bottom-left).
POLAROID_PHOTO = [(287, 270), (924, 279), (928, 1135), (279, 1134)]
POLAROID_STRIP = [(297, 1152), (912, 1158), (915, 1335), (294, 1329)]


def polaroid(quote: Quote) -> tuple[bytes, str]:
    """A real instant photo on a wooden table: the avatar in its picture and
    the quote handwritten underneath."""
    with Image.open(ASSETS_DIR / "polaroid.jpg") as source:
        canvas = source.convert("RGBA")
    photo = cover(quote.avatar_image(), (640 * 2, 858 * 2), (0.5, 0.4))
    photo = adjust(photo, color=1.08, contrast=0.92, brightness=1.03)
    photo = Image.alpha_composite(photo, Image.new("RGBA", photo.size, (255, 214, 160, 26)))  # instant film's warm cast
    photo = Image.alpha_composite(photo, Image.new("RGBA", photo.size, (40, 30, 60, 18)))  # and its lifted blacks
    warp_onto(canvas, photo, POLAROID_PHOTO)

    strip_size = (1230, 354)  # twice the strip's size, for smooth handwriting
    strip = Image.new("RGBA", strip_size, (0, 0, 0, 0))
    ink = (38, 38, 46, 235)
    byline = line(f"- @{quote.username}, {quote.server}, {quote.year}", CAVEAT, 58, strip_size[0] - 20)
    body = fit_quote(quote.text, CAVEAT, strip_size[0] - 20, strip_size[1] - byline.height - 18, max_size=100, min_size=42, gap=0)
    top = max(0, (strip_size[1] - byline.height - 10 - body.height) // 2)
    draw_text(strip, body, 10, top, strip_size[0] - 20, fill=ink)
    draw_text(strip, byline, strip_size[0] - 10 - byline.width, strip_size[1] - byline.height - 4, align="left", fill=(70, 70, 80, 225))
    warp_onto(canvas, strip, POLAROID_STRIP)
    return to_png(canvas, "quote")


CAKE_TOP = [(430, 175), (960, 175), (1010, 660), (390, 660)]  # the writing area on the cake's top, in assets/quotes/cake.jpg
CAKE_FLAT = (1200, 1200)  # the writing as piped, before it is laid onto the top in perspective


def _piped(layer: Image.Image, color: tuple[int, int, int]) -> Image.Image:
    """Text drawn in white on `layer`, turned into piped icing: thickened,
    tinted (emoji keep their colors, tinted a little), lit from the top left
    and casting a soft shadow on the frosting."""
    alpha = layer.getchannel("A").filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(1.2))
    tint = Image.new("RGB", layer.size, color)
    body = ImageChops.multiply(layer.convert("RGB"), tint)
    body = Image.composite(body, tint, layer.getchannel("A"))  # the thickened rim takes the icing color
    lit = ImageChops.subtract(alpha, ImageChops.offset(alpha, 4, 4)).filter(ImageFilter.GaussianBlur(2))
    dark = ImageChops.subtract(alpha, ImageChops.offset(alpha, -4, -4)).filter(ImageFilter.GaussianBlur(2))
    body = Image.composite(Image.new("RGB", layer.size, (255, 255, 255)), body, lit.point(lambda v: v * 3 // 5))
    body = Image.composite(Image.new("RGB", layer.size, (40, 20, 30)), body, dark.point(lambda v: v * 2 // 5))
    out = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    shadow = ImageChops.offset(alpha, 6, 9).filter(ImageFilter.GaussianBlur(6)).point(lambda v: v * 2 // 5)
    out.paste((70, 45, 20, 255), (0, 0), shadow)
    out.alpha_composite(Image.merge("RGBA", (*body.split(), alpha)))
    return out


def cake(quote: Quote) -> tuple[bytes, str]:
    """A real frosted cake with the quote piped on top in icing, for the server's day."""
    with Image.open(ASSETS_DIR / "cake.jpg") as source:
        canvas = source.convert("RGBA")
    width, height = CAKE_FLAT
    margin = 40
    pink, blue = (236, 112, 158), (92, 150, 222)
    title = Image.new("RGBA", CAKE_FLAT, (0, 0, 0, 0))
    happy = line(f"Happy {quote.server} Day!", CAVEAT, 120, width - margin * 2, min_size=56)
    who = line(f"@{quote.username} · {quote.year}", CAVEAT, 92, width - margin * 2, min_size=48)
    draw_text(title, happy, (width - happy.width) // 2, margin, align="left")
    draw_text(title, who, (width - who.width) // 2, height - margin - who.height, align="left")
    room_top = margin + happy.height + 50
    room = height - room_top - who.height - margin - 50
    words = Image.new("RGBA", CAKE_FLAT, (0, 0, 0, 0))
    body = fit_quote(quoted(quote.text), CAVEAT, width - margin * 3, room, max_size=240, min_size=62, gap=0)
    draw_text(words, body, margin * 3 // 2, room_top + (room - body.height) // 2, width - margin * 3)
    piping = _piped(title, blue)
    piping.alpha_composite(_piped(words, pink))
    warp_onto(canvas, piping, CAKE_TOP)
    return to_png(canvas, "quote")


PLAQUE_TEXT = (330, 318, 860, 776)  # the blank tablet between its carved rosettes, in assets/quotes/plaque.jpg


def _carve(canvas: Image.Image, mask: Image.Image, depth: int = 2) -> None:
    """Cut the shapes in `mask` into the stone of `canvas`: the letters are
    darker inside, the light from the top left leaves their upper walls in
    shadow and catches their lower walls."""
    stone = canvas.convert("RGB")
    inside = ImageEnhance.Brightness(stone).enhance(0.52)
    shadowed = ImageEnhance.Brightness(stone).enhance(0.38)
    lit = ImageEnhance.Brightness(stone).enhance(1.22)
    upper = ImageChops.subtract(mask, ImageChops.offset(mask, depth, depth))
    lower = ImageChops.subtract(mask, ImageChops.offset(mask, -depth, -depth))
    out = Image.composite(inside, stone, mask)
    out = Image.composite(shadowed, out, upper.filter(ImageFilter.GaussianBlur(0.6)))
    out = Image.composite(lit, out, lower.point(lambda v: v * 3 // 4).filter(ImageFilter.GaussianBlur(0.6)))
    canvas.paste(out.convert("RGBA"))


def plaque(quote: Quote) -> tuple[bytes, str]:
    """A real carved stone memorial, never inscribed until now: the quote engraved in it."""
    with Image.open(ASSETS_DIR / "plaque.jpg") as source:
        canvas = source.convert("RGBA")
    left, top, right, bottom = PLAQUE_TEXT
    scale = 3  # cut at three times the size, for crisp letter edges
    width, height = (right - left) * scale, (bottom - top) * scale
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    room = width - 60
    heading = Tracked("In memory of", PLAYFAIR_SEMI, 54)
    name = line(f"@{quote.username}", PLAYFAIR_HEAVY, 120, room, min_size=60)
    footer = Tracked(f"{quote.server} · {quote.year}", PLAYFAIR_SEMI, 48)
    if footer.width > room:
        footer = line(f"{quote.server} · {quote.year}", PLAYFAIR_SEMI, 50, room, min_size=30)
    rule = 6
    above = heading.height + 16 + name.height + 46 + rule + 46
    below = 46 + rule + 46 + footer.height
    body = fit_quote(quoted(quote.text), PLAYFAIR_ITALIC, room, height - above - below, max_size=104, min_size=40, gap=8)
    y = (height - above - below - body.height) // 2
    white = (255, 255, 255, 255)
    for item in (heading, name):
        draw_text(layer, item, (width - item.width) // 2, y, align="left", fill=white)
        y += item.height + 16
    y += 30
    draw = ImageDraw.Draw(layer)
    draw.rectangle((width // 2 - 140, y, width // 2 + 140, y + rule), fill=white)
    y += rule + 46
    draw_text(layer, body, 30, y, room, fill=white)
    y += body.height + 46
    draw.rectangle((width // 2 - 140, y, width // 2 + 140, y + rule), fill=white)
    y += rule + 46
    draw_text(layer, footer, (width - footer.width) // 2, y, align="left", fill=white)
    mask = Image.new("L", canvas.size, 0)
    mask.paste(layer.getchannel("A").resize((right - left, bottom - top), Image.LANCZOS), (left, top))
    _carve(canvas, mask)
    return to_png(canvas, "quote")


STYLES: dict[str, Style] = {}


def register(style: Style) -> None:
    STYLES[style.key] = style


for _style in (
    Style("portrait", "Portrait", "Your avatar fading into black with a serif quote", portrait),
    Style("message", "Message Card", "The message redrawn as a chat message", message_card),
    Style("editorial", "Editorial", "A magazine pull quote on cream paper", editorial),
    Style("aura", "Aura", "A frosted card on your avatar's colors", aura),
    Style("nightmarket", "Night Market", "The bot's own dark grid and glows", night_market),
    Style("cinematic", "Cinematic", "A film still with yellow subtitles", cinematic),
    Style("polaroid", "Polaroid", "An instant photo with the quote handwritten under it", polaroid),
    Style("cake", "Cake", "The quote piped in icing on a real cake for your server's day", cake),
    Style("plaque", "Memorial", "The quote engraved in a real stone memorial", plaque,
          credit="Photo: \"Boynton, St Andrew's church, blank memorial\" by Jules & Jenny, CC BY 2.0, cropped"),
    Style("minimal", "Minimal (light)", "A clean white card with a highlighter", minimal_light),
    Style("minimal_dark", "Minimal (dark)", "The clean card in dark colors", minimal_dark),
):
    register(_style)


from utils import quote_animated  # noqa: E402,F401  (registers the animated styles; it imports this module)
