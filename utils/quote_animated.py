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

import math

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps, ImageSequence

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


def _dithered_gif(frames: list[Image.Image], durations: list[int]) -> bytes:
    """A GIF whose frames are dithered to their 256 colors, for smooth skies and
    paper that would otherwise break into blotches. Saved directly:
    write_animation would convert the frames again and lose the dithering."""
    frames = [frame.convert("RGB") for frame in frames]
    # one palette for the whole GIF, chosen from a sheet of sample frames
    # (choosing one per frame takes seconds; mapping to a palette is quick)
    samples = frames[::max(1, len(frames) // 12)]
    tile = (frames[0].width // 2, frames[0].height // 2)
    sheet = Image.new("RGB", (tile[0] * 4, tile[1] * ((len(samples) + 3) // 4)))
    for index, sample in enumerate(samples):
        sheet.paste(sample.resize(tile, Image.BILINEAR), ((index % 4) * tile[0], (index // 4) * tile[1]))
    palette = sheet.quantize(256, method=Image.Quantize.MAXCOVERAGE)
    paletted = [frame.quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG) for frame in frames]
    output = io.BytesIO()
    paletted[0].save(output, format="GIF", save_all=True, append_images=paletted[1:], loop=0, duration=durations, disposal=2)
    return output.getvalue()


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


NEWSPAPER_OUT = (560, 420)
NEWSPAPER_ZOOM_FRAMES = 14  # how long the push-in onto the held page takes
PAPER, INK = (224, 216, 210, 255), (38, 31, 33, 255)


def _front_page(quote: qs.Quote) -> Image.Image:
    """The page the paperboy delivers: above the fold of a 1950s front page,
    with the server as the masthead and the quote as the headline."""
    width, height = 1000, 800
    page = Image.new("RGBA", (width, height), PAPER)
    extra = qs.line("EXTRA!", qs.OSWALD_BOLD, 34, 200)
    qs.draw_text(page, extra, 40, 30, align="left", fill=INK)
    price = qs.line("5 CENTS", qs.OSWALD_BOLD, 26, 200)
    qs.draw_text(page, price, width - 40 - price.width, 36, align="left", fill=INK)
    mast = qs.line(f"The {quote.server} Gazette", qs.PLAYFAIR_HEAVY, 92, width - 300, min_size=40)
    qs.draw_text(page, mast, (width - mast.width) // 2, 18 + (110 - mast.height) // 2, align="left", fill=INK)
    qs.fill_shape(page, (30, 138, width - 30, 144), INK)
    date = qs.line(f"{quote.long_date}  ·  Late City Edition", qs.LORA_ITALIC, 26, width - 80)
    qs.draw_text(page, date, (width - date.width) // 2, 150, align="left", fill=INK)
    qs.fill_shape(page, (30, 192, width - 30, 195), INK)
    qs.fill_shape(page, (30, 199, width - 30, 201), INK)

    # the byline sits high: the hands holding the paper cover its bottom-left corner
    photo = ImageOps.grayscale(qs.cover(quote.avatar_image(), (104, 104)).convert("RGB"))
    page.paste(ImageOps.autocontrast(photo, cutoff=2).convert("RGBA"), (40, 214))
    name = qs.line(f"By {quote.display_name}", qs.PLAYFAIR_SEMI, 40, width - 220)
    byline = qs.line(f"@{quote.username}  ·  {quote.server}  ·  {quote.year}", qs.INTER_SEMI, 26, width - 220)
    qs.draw_text(page, name, 166, 220, align="left", fill=INK)
    qs.draw_text(page, byline, 166, 228 + name.height + 8, align="left", fill=(70, 62, 62, 255))
    qs.fill_shape(page, (30, 334, width - 30, 337), INK)

    # and the headline stops above the corner the hands cover
    headline = qs.fit_quote(qs.quoted(quote.text.upper()), qs.OSWALD_BOLD, width - 80, 290, max_size=150, min_size=32, gap=0)
    qs.draw_text(page, headline, 40, 352 + (290 - headline.height) // 2, width - 80, fill=INK)
    return page


def _film_look(page: Image.Image, seed: int) -> Image.Image:
    """Grain and softness, so the new page sits in 1950s film like the rest."""
    rng = np.random.default_rng(seed)
    pixels = np.asarray(page).astype(np.int16)
    grain = rng.normal(0, 9, pixels.shape[:2])[..., None].astype(np.int16)
    pixels[..., :3] = np.clip(pixels[..., :3] + grain, 0, 255)
    return Image.fromarray(pixels.astype(np.uint8), "RGBA").filter(ImageFilter.GaussianBlur(1.4))


def _zoom_box(pages: list, size: tuple[int, int]) -> tuple[float, float, float, float]:
    """The crop the push-in ends on: the held page with a margin, at the frame's shape."""
    points = np.array(pages).reshape(-1, 2)
    left, top = points.min(axis=0)
    right, bottom = points.max(axis=0)
    width, height = (right - left) * 1.14, (bottom - top) * 1.14
    aspect = size[0] / size[1]
    width, height = max(width, height * aspect), max(height, width / aspect)
    cx, cy = (left + right) / 2, (top + bottom) / 2
    left = min(max(0, cx - width / 2), size[0] - width)
    top = min(max(0, cy - height / 2), size[1] - height)
    return left, top, left + width, top + height


def newspaper(quote: qs.Quote) -> tuple[bytes, str]:
    """Real 1950s footage: a paperboy runs up the walk, the paper lands on the
    step, and the front page held up to the camera carries the quote."""
    data = _tracking("newspaper")
    footage = _footage("newspaper")
    start, pages = data["page_from"], data["pages"]
    with Image.open(qs.ASSETS_DIR / "newspaper_hands.png") as strip:
        strip = strip.convert("L")
    width, height = footage[0].size
    page = _front_page(quote)
    looks = [_film_look(page, seed) for seed in range(3)]  # grain that changes from frame to frame, made once
    full = (0.0, 0.0, float(width), float(height))
    target = _zoom_box(pages, (width, height))
    frames = []
    for index, frame in enumerate(footage):
        frame = frame.copy()
        box = full
        if index >= start:
            step = index - start
            qs.warp_onto(frame, looks[step % len(looks)], pages[step])
            hands = strip.crop((0, step * height, width, (step + 1) * height))
            frame = Image.composite(footage[index], frame, hands)
            t = min(1.0, step / NEWSPAPER_ZOOM_FRAMES)
            t = t * t * (3 - 2 * t)  # ease in and out
            box = tuple(a + (b - a) * t for a, b in zip(full, target))
        frames.append(frame.crop(tuple(round(v) for v in box)).resize(NEWSPAPER_OUT, Image.LANCZOS))
    duration = round(1000 / data["fps"])
    durations = [duration] * len(frames)
    durations[-1] = 1500  # rest on the page before the GIF starts over
    return write_animation(frames, durations, 0, keep_gif=True), "quote.gif"


BANNER_INK = (150, 34, 42, 240)  # the dark red of the real banner's letters
BANNER_GAP = 0.24  # how far down the tow line the new banner starts (the old one hung much further back)


def _banner_strip(text: str, size: int, room: int) -> tuple[richtext.Layout, Image.Image]:
    arranged = richtext.fit_line(text, qs.OSWALD_BOLD, size, room, min_size=11)
    pad = 6
    strip = Image.new("RGBA", (arranged.width + pad * 2, arranged.height + pad * 2), (0, 0, 0, 0))
    arranged.draw(strip, pad, pad, align="left", fill=BANNER_INK)
    return arranged, strip


def _ripple(strip: Image.Image, phase: float, amplitude: float) -> Image.Image:
    """Fabric in the wind: each column of letters nudged up or down a little."""
    pixels = np.asarray(strip)
    out = np.zeros_like(pixels)
    height = pixels.shape[0]
    for x in range(pixels.shape[1]):
        shift = int(round(amplitude * math.sin(x / 38.0 - phase)))
        if shift >= 0:
            out[shift:, x] = pixels[:height - shift, x]
        else:
            out[:shift, x] = pixels[-shift:, x]
    return Image.fromarray(out, "RGBA")


def _smoothed(values: list[list[float]], window: int = 3) -> list[np.ndarray]:
    array = np.array(values, dtype=np.float64)
    return [array[max(0, i - window):i + window + 1].mean(axis=0) for i in range(len(array))]


def banner(quote: qs.Quote) -> tuple[bytes, str]:
    """Real footage of a small plane towing a letter banner, with the quote on the banner."""
    data = _tracking("banner")
    footage = _footage("banner")
    records = data["frames"]
    width, height = footage[0].size
    tails = _smoothed([record["tail"] for record in records])
    anchors = _smoothed([record["banner"] for record in records])
    angle = float(np.mean([record["angle"] for record in records]))

    text = f"“{quote.text.text.upper()}” - {quote.display_name.upper()}"
    # the banner's length is fixed by where it starts: the same for every frame
    start0 = tails[0] + (anchors[0] - tails[0]) * BANNER_GAP
    room = int((width - 18 - start0[0]) / math.cos(angle))
    arranged, strip = _banner_strip(text, 30, room)
    baseline = 6 + arranged.ascent  # in the strip
    pole_height = arranged.size * 1.25
    byline = qs.line(quote.byline, qs.INTER_SEMI, 15, width - 40)

    frames = []
    cos, sin = math.cos(angle), math.sin(angle)
    for step, frame in enumerate(footage):
        frame = frame.copy()
        tail, anchor = tails[step], anchors[step]
        start = tail + (anchor - tail) * BANNER_GAP
        waved = _ripple(strip, step * 0.9, max(1.0, arranged.size * 0.07))
        sx, sy = start
        layer = waved.transform((width, height), Image.AFFINE,
                                (cos, sin, -cos * sx - sin * sy + 6, -sin, cos, sin * sx - cos * sy + baseline),
                                Image.BICUBIC)
        draw = ImageDraw.Draw(frame)
        draw.line([tuple(tail), (sx, sy - pole_height * 0.4)], fill=(80, 80, 92, 110), width=1)  # the tow line
        top = (sx + sin * pole_height * 0.9, sy - cos * pole_height * 0.9)
        bottom = (sx - sin * pole_height * 0.15, sy + cos * pole_height * 0.15)
        draw.line([top, bottom], fill=(70, 66, 72, 230), width=2)  # the lead pole
        frame.alpha_composite(layer.filter(ImageFilter.GaussianBlur(0.4)))  # a touch of haze, like the rest of the shot
        qs.fill_shape(frame, (12, height - 22 - byline.height, 12 + byline.width + 20, height - 12), (0, 0, 0, 90), (byline.height + 10) // 2)
        qs.draw_text(frame, byline, 22, height - 17 - byline.height, align="left", fill=(255, 255, 255, 235))
        frames.append(frame)
    return _dithered_gif(frames, [round(1000 / data["fps"])] * len(frames)), "quote.gif"


COOKIE_FORTUNE = (842, 616, 1548, 748)  # where the fortune is printed on assets/quotes/cookie.jpg
COOKIE_LUCKY = (880, 752, 1500, 786)  # the small line under it
COOKIE_ZOOM = (640, 390, 1760, 1020)  # the push-in ends on the slip
COOKIE_OUT = (800, 450)


def fortune_cookie(quote: qs.Quote) -> tuple[bytes, str]:
    """Real hands crack a fortune cookie, then the slip inside carries the quote."""
    crack = _footage("cookie")
    with Image.open(qs.ASSETS_DIR / "cookie.jpg") as source:
        card = source.convert("RGBA")
    ink = (58, 58, 66, 235)
    left, top, right, bottom = COOKIE_FORTUNE
    body = qs.fit_quote(quote.text, qs.INTER, right - left, bottom - top, max_size=46, min_size=18, gap=4)
    qs.draw_text(card, body, left, top + (bottom - top - body.height) // 2, right - left, fill=ink)
    left, top, right, bottom = COOKIE_LUCKY
    lucky = qs.line(f"Lucky numbers: @{quote.username}  ·  {quote.server}  ·  {quote.year}", qs.INTER, 22, right - left, min_size=12)
    qs.draw_text(card, lucky, left + (right - left - lucky.width) // 2, top, align="left", fill=(70, 70, 80, 200))
    card = card.filter(ImageFilter.GaussianBlur(0.6))  # printed ink is never razor sharp

    frames = [frame.convert("RGB") for frame in crack]
    full = (0.0, 0.0, float(card.width), float(card.height))
    push = 18
    for step in range(push + 1):
        t = step / push
        t = t * t * (3 - 2 * t)
        box = tuple(round(a + (b - a) * t) for a, b in zip(full, COOKIE_ZOOM))
        frames.append(card.crop(box).convert("RGB").resize(COOKIE_OUT, Image.LANCZOS))
    duration = round(1000 / 12)
    durations = [duration] * len(frames)
    durations[-1] = 2500  # time to read it before the GIF starts over
    return _dithered_gif(frames, durations), "quote.gif"


BOARD_PANEL = (1200, 400)  # one of the billboard's two panels, as drawn before it is warped onto the footage


def _billboard_face(quote: qs.Quote) -> Image.Image:
    """Both panels side by side: who said it on the left, the quote on the
    right (the panel nearer the camera, so the bigger one)."""
    width, height = BOARD_PANEL
    face = Image.new("RGBA", (width * 2, height), (0, 0, 0, 255))
    # left panel: the bot's dark colors, the avatar and the byline
    left = Image.new("RGBA", (width, height), qs.hex_color("#14162a"))
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((-200, -260, 520, 460), fill=qs.hex_color("#7d9bff", 120))
    ImageDraw.Draw(glow).ellipse((760, 120, 1400, 760), fill=qs.hex_color("#e06fdc", 110))
    left.alpha_composite(glow.filter(ImageFilter.GaussianBlur(90)))
    side = 280
    qs.fill_shape(left, (54, (height - side) // 2 - 8, 54 + side + 16, (height + side) // 2 + 8), (255, 255, 255, 255), (side + 16) // 2)
    qs.paste(left, qs.circle_avatar(quote.avatar_image(), side), (62, (height - side) // 2))
    room = width - 62 - side - 60 - 40
    name = qs.line(quote.display_name, qs.OUTFIT_SEMI, 92, room, min_size=40)
    handle = qs.line(f"@{quote.username}", qs.INTER_SEMI, 52, room, min_size=26)
    where = qs.line(f"{quote.server} · {quote.year}", qs.INTER, 44, room, min_size=22)
    block = name.height + 14 + handle.height + 10 + where.height
    x, y = 62 + side + 60, (height - block) // 2
    qs.draw_text(left, name, x, y, align="left", fill=(255, 255, 255, 255))
    qs.draw_text(left, handle, x, y + name.height + 14, align="left", fill=qs.hex_color("#f0a6ec"))
    qs.draw_text(left, where, x, y + name.height + 14 + handle.height + 10, align="left", fill=qs.hex_color("#c3c6e0"))
    face.paste(left, (0, 0))
    # right panel: the quote, big and black on bright yellow, the way billboards shout
    right = Image.new("RGBA", (width, height), qs.hex_color("#ffd166"))
    body = qs.fit_quote(qs.quoted(quote.text), qs.OSWALD_BOLD, width - 150, height - 70, max_size=200, min_size=34, gap=0)
    qs.draw_text(right, body, 60, (height - body.height) // 2, width - 150, fill=qs.hex_color("#15131a"))
    face.paste(right, (width, 0))
    ImageDraw.Draw(face).line((width, 0, width, height), fill=(20, 20, 24, 255), width=10)  # the seam between the panels
    return face


def billboard(quote: qs.Quote) -> tuple[bytes, str]:
    """A drone flies toward a real highway billboard carrying the quote."""
    data = _tracking("billboard")
    footage = _footage("billboard")
    face = _billboard_face(quote)
    # daylight on a printed vinyl: a little flatter and hazier than the screen version
    face = qs.adjust(face, contrast=0.9, brightness=0.97).filter(ImageFilter.GaussianBlur(1.2))
    frames = []
    for frame, corners in zip(footage, data["boards"]):
        frame = frame.copy()
        qs.warp_onto(frame, face, corners)
        frames.append(frame)
    duration = round(1000 / data["fps"])
    durations = [duration] * len(frames)
    durations[-1] = 1200
    return write_animation(frames, durations, 0, keep_gif=True), "quote.gif"


BOTTLE_NOTE_FLAT = (780, 1000)  # the note as written, before it is laid onto the card in the photo
BOTTLE_ZOOM = (110, 36, 1520, 829)  # the push-in ends on the card (on bottle.jpg)


def _bottle_note(quote: qs.Quote) -> Image.Image:
    """The card, aged and written on by hand: transparent where the photo's own
    card shows through."""
    width, height = BOTTLE_NOTE_FLAT
    note = Image.new("RGBA", (width, height), (214, 178, 118, 70))  # the sea has yellowed it
    edges = Image.new("L", (width, height), 0)
    ImageDraw.Draw(edges).rectangle((0, 0, width - 1, height - 1), outline=255, width=46)
    edges = edges.filter(ImageFilter.GaussianBlur(40))
    note.alpha_composite(Image.merge("RGBA", (*Image.new("RGB", (width, height), (150, 104, 52)).split(), edges.point(lambda v: v * 3 // 4))))
    ink = (66, 42, 26, 230)
    margin = 70
    sign = qs.line(f"- {quote.display_name} (@{quote.username})", qs.CAVEAT, 54, width - margin * 2, min_size=28)
    where = qs.line(f"{quote.server}, {quote.year}", qs.CAVEAT, 48, width - margin * 2, min_size=26)
    room = height - margin * 2 - sign.height - where.height - 40
    body = qs.fit_quote(quote.text, qs.CAVEAT, width - margin * 2, room, max_size=96, min_size=34, gap=0)
    qs.draw_text(note, body, margin, margin + (room - body.height) // 3, width - margin * 2, align="left", fill=ink)
    bottom = height - margin
    qs.draw_text(note, where, width - margin - where.width, bottom - where.height, align="left", fill=ink)
    qs.draw_text(note, sign, width - margin - sign.width, bottom - where.height - 8 - sign.height, align="left", fill=ink)
    return note.filter(ImageFilter.GaussianBlur(0.8))


def message_in_a_bottle(quote: qs.Quote) -> tuple[bytes, str]:
    """A real bottle washes up and is picked up, then the note from it lies on the sand."""
    data = _tracking("bottle")
    frames = [frame.convert("RGB") for frame in _footage("bottle")]
    with Image.open(qs.ASSETS_DIR / "bottle.jpg") as source:
        photo = source.convert("RGBA")
    original = photo.copy()
    qs.warp_onto(photo, _bottle_note(quote), data["card"])
    # the twig lies across the card's top corner: put it back over the note (it is far darker than the card)
    twig = original.convert("L").point(lambda v: 255 if v < 150 else 0).filter(ImageFilter.GaussianBlur(1.5))
    area = Image.new("L", photo.size, 0)
    ImageDraw.Draw(area).polygon([tuple(point) for point in data["card"]], fill=255)
    photo.paste(original, (0, 0), ImageChops.multiply(twig, area))
    size = tuple(data["size"])
    full = (0.0, 0.0, float(photo.width), float(photo.height))
    push = 16
    for step in range(push + 1):
        t = step / push
        t = t * t * (3 - 2 * t)
        box = tuple(round(a + (b - a) * t) for a, b in zip(full, BOTTLE_ZOOM))
        frames.append(photo.crop(box).convert("RGB").resize(size, Image.LANCZOS))
    durations = [round(1000 / data["fps"])] * len(frames)
    durations[-1] = 2500
    return _dithered_gif(frames, durations), "quote.gif"


for _style in (
    qs.Style("cookie", "Fortune Cookie", "Real hands crack a cookie with your quote inside (GIF)", fortune_cookie, animated=True),
    qs.Style("billboard", "Billboard", "A drone flies up to a real highway billboard with your quote (GIF)", billboard, animated=True),
    qs.Style("bottle", "Message in a Bottle", "A bottle washes up with your quote on the note inside (GIF)", message_in_a_bottle, animated=True),
    qs.Style("banner", "Airplane Banner", "A real plane towing your quote across the sky (GIF)", banner, animated=True),
    qs.Style("newspaper", "Newspaper", "1950s footage of the quote on a front page (GIF)", newspaper, animated=True),
    qs.Style("stagetalk", "Stage Talk", "A speaker on stage wearing your avatar, with subtitles (GIF)", stage_talk, animated=True),
):
    qs.register(_style)
