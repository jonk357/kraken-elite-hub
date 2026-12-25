# SPDX-License-Identifier: GPL-3.0-or-later
"""Kraken Elite LCD frames: colored gauges and big-number sensor layouts.

Renderers return private /dev/shm PNG paths for liquidctl static pushes.
"""
import io
import logging
import math
import os
import re
import secrets
import shutil
import stat
from functools import lru_cache
from datetime import datetime
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageChops, ImageSequence

from .config import DIR as CONFIG_DIR

CANVAS = 640
RADIUS = 320
OUTER_RADIUS = 306  # 14px outside margin; stroke extends inward.
RING_WIDTH = 80  # Existing base gauge; slider default 76 maps to this width.
SWEEP = 270

# Palette.
BG = (0, 0, 0)
RING_BG = (34, 34, 34)  # the unlit part of a ring
TEXT = (255, 255, 255)
TEXT_DIM = TEXT
WARN = (255, 165, 0)
CRIT = (255, 0, 0)
KE = tuple(bytes.fromhex(s) for s in
           ("00FF00", "84FF00", "BAFF00", "FFFF00", "FFAE00", "FF4800", "FF0000"))
BASE = (KE[0], KE[3], KE[6])  # green/yellow/red at 0/50/100%
DUAL = ((107, 0, 222), (214, 0, 191), (129, 129, 129))
TRIPLE = ((0, 180, 255), (241, 0, 255))

# Single user-facing ring palette; preserve old renderer defaults when no
# gradient is explicitly supplied (Phase 20 pixel-geometry compatibility).
GRADIENTS = {
    "thermal": ("Thermal", ("#00FF00", "#FFFF00", "#FF0000")),
    "purple_magenta": ("Purple → Magenta", ("#6B00DE", "#D600BF")),
    "cyan_magenta": ("Cyan → Magenta", ("#00B4FF", "#F100FF")),
    "blue_purple": ("Blue → Purple", ("#4FC5FA", "#8221FF")),
    "purple_orange": ("Purple → Orange", ("#9000FF", "#FF9F00")),
    "rainbow": ("Rainbow", ("#FF0000", "#FF9F00", "#FFFF00", "#00FF00", "#00B4FF", "#0000FF", "#D600BF")),
    "ice": ("Ice", ("#00E5FF", "#FFFFFF")),
    "sunset": ("Sunset", ("#FF9E00", "#FF0040")),
    "neon": ("Neon", ("#00FF85", "#00B4FF")),
    "plasma": ("Plasma", ("#D600BF", "#FF6EC7")),
}


def valid_hex(value):
    """Accept only opaque RGB values from persisted user config."""
    return (isinstance(value, str) and len(value) == 7 and value.startswith("#")
            and all(c in "0123456789abcdefABCDEF" for c in value[1:]))


def gradient_stops(name, custom=None):
    """One validated source for UI swatches and every LCD render path."""
    stops = (custom if name == "custom" else GRADIENTS.get(name, GRADIENTS["thermal"])[1])
    if (not isinstance(stops, (tuple, list)) or len(stops) != 2 and name == "custom"
            or len(stops) < 2 or len(stops) > 7 or not all(map(valid_hex, stops))):
        stops = GRADIENTS["thermal"][1]
    return tuple(tuple(bytes.fromhex(s[1:])) for s in stops)

# Swatches: cold/arc A, hot/arc B, third, text, background, track.
PALETTES = {
    "base": ("#00FF00", "#FFFF00", "#FF0000", "#FFFFFF", "#000000", "#222222"),
    "cam_dual": ("#6B00DE", "#D600BF", "#818181", "#FFFFFF", "#000000", "#818181"),
    "cam_triple": ("#FFFF00", "#00FF00", "#818181", "#FFFFFF", "#000000", "#222222"),
    "square": ("#6B00DE", "#D600BF", "#818181", "#FFFFFF", "#000000", "#404040"),
    "dual_bar": ("#6B00DE", "#D600BF", "#818181", "#FFFFFF", "#000000", "#404040"),
    "clock_analog": ("#8A00FC", "#FFFFFF", "#818181", "#FFFFFF", "#000000", "#404040"),
    "clock_digital": ("#4FC5FA", "#8221FF", "#818181", "#FFFFFF", "#000000", "#404040"),
    "clock_gradient": ("#4FC5FA", "#8221FF", "#818181", "#FFFFFF", "#000000", "#404040"),
}
for _mode, _source in (("base_gif", "base"), ("dual_gif", "cam_dual"),
                       ("triple_gif", "cam_triple")):
    PALETTES[_mode] = PALETTES[_source]
PALETTE_NAMES = ("Cold / Arc A", "Hot / Arc B", "Third / Inactive", "Text", "Background", "Track")
# The user's own typeface and animation for the glass, in a folder the repository does not hold
# (licence review items 2 and 3): fonts/bold.otf or .ttf and fonts/regular.otf or .ttf for the faces' text,
# media/background.gif for the faces drawn over an animation. Without them the text is set in a free
# font of the system's (FREE_FONTS) and those faces use the GIF the user picked.
LOCAL_FONTS = CONFIG_DIR / "fonts"
LOCAL_MEDIA = CONFIG_DIR / "media"
FREE_FONTS = {  # where the larger distributions install Noto Sans and DejaVu Sans
    True: tuple(f"/usr/share/fonts/{path}" for path in (
        "noto/NotoSans-Bold.ttf", "truetype/noto/NotoSans-Bold.ttf", "google-noto/NotoSans-Bold.ttf",
        "TTF/DejaVuSans-Bold.ttf", "truetype/dejavu/DejaVuSans-Bold.ttf", "dejavu-sans-fonts/DejaVuSans-Bold.ttf")),
    False: tuple(f"/usr/share/fonts/{path}" for path in (
        "noto/NotoSans-Regular.ttf", "truetype/noto/NotoSans-Regular.ttf", "google-noto/NotoSans-Regular.ttf",
        "TTF/DejaVuSans.ttf", "truetype/dejavu/DejaVuSans.ttf", "dejavu-sans-fonts/DejaVuSans.ttf")),
}

# Thresholds per metric (warn, crit) — from OpenKraken _THRESHOLDS
THRESHOLDS = {
    "cpu": (75, 88),
    "gpu": (85, 100),
    "liquid": (42, 50),
}

# A single catalog drives labels, units and independently normalized gauges.
METRICS = {
    "cpu_temp": ("CPU", "°", 20, 90),
    "gpu_temp": ("GPU TEMP", "°", 20, 90),
    "liquid": ("LIQUID", "°", 20, 60),
    "gpu_load": ("GPU LOAD", "%", 0, 100),
    "gpu_mem": ("GPU MEM", "%", 0, 100),
    "ram": ("MEM", "%", 0, 100),
}
DEFAULT_METRICS = {"base": ("liquid",), "cam_dual": ("cpu_temp", "gpu_temp"),
                   "cam_triple": ("gpu_temp", "cpu_temp", "liquid"),
                   "info_triple": ("cpu_temp", "gpu_temp", "liquid")}

DEV_SHM = Path("/dev/shm") / f"hardware-hub-{os.getuid()}"
MAX_PREVIEW_PIXELS = 25_000_000  # Keep untrusted images responsive on the UI thread.
# The only picture types a file of the user's is read as, whatever its name (F23): the four the
# file picker offers. Pillow refuses any other with UnidentifiedImageError.
PICTURE_FORMATS = ("PNG", "JPEG", "BMP", "GIF")
# A GIF for the pump's own GIF mode is read whole into memory and decoded whole before it is sent
# (prepare_gif, F23): at most this many bytes, and this many pixels over all its frames.
GIF_BYTES = 64 * 2 ** 20
GIF_PIXELS = 250_000_000


def _within_limits(image, frames=True):
    """The limits every file of the user's is read within, besides PICTURE_FORMATS: 25 MP, and 1000
    frames where its frames are used (F23)."""
    if image.width * image.height > MAX_PREVIEW_PIXELS:
        raise ValueError("Image exceeds 25 MP preview limit")
    if frames and getattr(image, "n_frames", 1) > 1000:
        raise ValueError("GIF exceeds 1000 frames")



def _interpolate_color(c1, c2, t):
    t = max(0.0, min(1.0, t))
    return tuple(round(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))

def _gradient_color(stops, progress):
    """Sample equally spaced gradient stops along the full sweep."""
    position = max(0.0, min(1.0, progress)) * (len(stops) - 1)
    index = min(int(position), len(stops) - 2)
    return _interpolate_color(stops[index], stops[index + 1], position - index)


def palette(mode, overrides=None, gradient=None):
    """Preserve Phase 20 palette callers; gradient overrides only the color slots."""
    defaults = PALETTES[mode]
    candidate = overrides if isinstance(overrides, (list, tuple)) and len(overrides) == 6 else defaults
    def parse(item, fallback):
        if isinstance(item, str) and len(item) == 7 and item.startswith('#'):
            try:
                return tuple(bytes.fromhex(item[1:]))
            except ValueError:
                pass
        return tuple(bytes.fromhex(fallback[1:]))
    colors = tuple(parse(item, fallback) for item, fallback in zip(candidate, defaults))
    return (gradient[0], gradient[-1], *colors[2:]) if gradient else colors

def _arc_color(temp: float, warn: float, crit: float) -> tuple:
    """Compatibility for older probes; gauge geometry uses its own min/max."""
    return _gradient_color(KE, temp / max(1, crit))

def _draw_ring(draw, cx, cy, radius, width, progress, stops, track=RING_BG):
    """Full 270° track from 12 o'clock, then position-colored active arc."""
    bbox = (cx - radius, cy - radius, cx + radius, cy + radius)
    draw.arc(bbox, -90, -90 + SWEEP, fill=track, width=width)
    extent = SWEEP * max(0.0, min(1.0, progress))
    for degree in range(math.ceil(extent)):
        color = _gradient_color(stops, degree / SWEEP)
        draw.arc(bbox, -90 + degree, -90 + min(degree + 1, extent),
                 fill=color, width=width)
    if extent:
        angle = math.radians(-90 + extent)
        draw.line(((cx + radius * math.cos(angle), cy + radius * math.sin(angle)),
                   (cx + (radius - width + 1) * math.cos(angle),
                    cy + (radius - width + 1) * math.sin(angle))),
                  fill=_gradient_color(stops, extent / SWEEP), width=1)


def _metric_norm(key, value):
    """Clamp a reading to its own live gauge range."""
    _, _, low, high = METRICS[key]
    return max(0.0, min(1.0, (value - low) / (high - low)))


def _metric_stops(key, gradient=None):
    """Temperature and utilization have distinct ramps, all shaped by the chosen palette."""
    chosen = gradient or BASE
    if key == "cpu_temp":
        return chosen
    accents = {"gpu_temp": (107, 0, 222), "liquid": (0, 180, 255),
               "gpu_load": (255, 159, 0), "gpu_mem": (255, 80, 150),
               "ram": (0, 255, 180)}
    accent = accents[key]
    return tuple(_interpolate_color(stop, accent, .42) for stop in chosen)


def _draw_sweep(draw, bbox, start, sweep, width, key, value, gradient, track):
    """Draw inactive arc then progressively colored active degrees to the live endpoint."""
    draw.arc(bbox, start, start + sweep, fill=track, width=width)
    extent = sweep * _metric_norm(key, value)
    stops = _metric_stops(key, gradient)
    for degree in range(math.ceil(extent)):
        draw.arc(bbox, start + degree, start + min(degree + 1, extent),
                 fill=_gradient_color(stops, degree / sweep), width=width)
    return start + extent


# ---------- Celsius or Fahrenheit ----------
# Temperatures are read, eased, compared and stored in Celsius everywhere. Only the text that is
# shown converts, here, so gauges, colours, thresholds and alarms are the same in both units.

def shown_temp(celsius, unit="c"):
    """A Celsius reading as the number shown: in Fahrenheit for unit "f", else as it is."""
    return celsius * 9 / 5 + 32 if unit == "f" else celsius


def unit_mark(unit):
    """The unit as the window writes it after a temperature."""
    return "°F" if unit == "f" else "°C"


def _temp_text(celsius, unit="c"):
    """A temperature as it stands on the glass.

    Celsius is drawn as it always was: cut to a whole degree, with a bare degree sign. Fahrenheit
    is rounded to the nearest degree and says "°F". The one place to change either.
    """
    return f"{round(shown_temp(celsius, unit))}°F" if unit == "f" else f"{int(celsius)}°"


def _metric_label(key, value, short=False, unit="c"):
    """Keep default short captions, but expose the full metric name for substitutions."""
    return ("GPU" if short and key == "gpu_temp" else METRICS[key][0],
            _temp_text(value, unit) if METRICS[key][1] == "°" else f"{int(value)}{METRICS[key][1]}")


def _font_fit(draw, text, maximum, width, bold=True, at=None, within=None):
    """Shrink long non-default labels/values into their original cell, never clip.

    A Fahrenheit reading is measured as three digits whatever it reads ("95°F" as "000°F"), so its
    size stays the same as it passes 100 °F, which is 37.8 °C: an everyday temperature.
    Given `at` and `within`, the text centred on `at` must also stay inside the circle of radius
    `within` around the middle of the glass: the inner edge of a ring, however thick it is set.
    """
    text = re.sub(r"\d+(?=°F)", "000", text)

    def fits(font):
        if draw.textbbox((0, 0), text, font=font)[2] > width:
            return False
        if within is None:
            return True
        box = draw.textbbox(at, text, font=font, anchor="mm")
        return max(math.hypot(x - 320, y - 320) for x in box[::2] for y in box[1::2]) <= within

    size = maximum
    while size > 18 and not fits(_load_font(size, bold)):
        size -= 2
    return _load_font(size, bold)


def _clear(img, draw, at, text, font, air=0):
    """The font for a text centred on `at`, made smaller until the text stands clear on the glass.

    Clear means: 4 px inside the edge of the round glass and on nothing that is drawn already (a
    band, a divider, another text), with `air` px to spare all round. A text that stands clear
    keeps the font it came with: only a picture in which something touched is drawn differently.
    """
    while font.size > 12:
        left, top, right, bottom = draw.textbbox(at, text, font=font, anchor="mm")
        box = (math.floor(left) - air, math.floor(top) - air, math.ceil(right) + air, math.ceil(bottom) + air)
        reach = max(math.hypot(x - RADIUS, y - RADIUS) for x in box[::2] for y in box[1::2])
        if reach <= RADIUS - 4 and all(low == high for low, high in img.crop(box).getextrema()):
            break
        font = font.font_variant(size=font.size - 2)
    return font


def _value_font(img, draw, at, text, font, unit):
    """A value's font, made smaller where a Celsius value of three digits would not stand clear.

    "100°" and "100%" were the values that crossed a band, a divider or the edge of the glass.
    Below 100 a value keeps the font it came with, so the glass looks as it always did, and a
    Fahrenheit value is fitted where it is sized (_font_fit).
    Measured with every digit as a 0 and 2 px of air: digits differ by up to 2 px in this font, so
    the size follows how many digits a value has and never which ones.
    """
    if unit == "f" or len(re.findall(r"\d", text)) < 3:
        return font
    return _clear(img, draw, at, re.sub(r"\d", "0", text), font, air=2)


def _mask_circular(img):
    """Apply circular mask — outside radius becomes transparent."""
    mask = Image.new("L", (CANVAS, CANVAS), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.ellipse(
        ((CANVAS//2 - RADIUS, CANVAS//2 - RADIUS),
         (CANVAS//2 + RADIUS, CANVAS//2 + RADIUS)),
        fill=255
    )
    out = img.convert("RGBA")
    out.putalpha(mask)
    return out


def _private_file(name: str):
    """A file of our own in the frame folder, opened for writing: (path, file). Reject a swapped or
    foreign runtime directory, and a link put in the file's place."""
    DEV_SHM.mkdir(mode=0o700, exist_ok=True)
    info = DEV_SHM.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError("LCD frame directory is not user-owned")
    if info.st_mode & 0o077:
        DEV_SHM.chmod(0o700)
    path = DEV_SHM / name
    target = os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb")
    os.fchmod(target.fileno(), 0o600)
    return path, target


def _save_frame(img, name: str) -> str:
    """Save a private frame; reject a swapped or foreign runtime directory."""
    path, target = _private_file(f"nzxt_{name}.png")
    with target:
        img.save(target, "PNG")
    return str(path)


def _load_font(size: int, bold: bool = True):
    """The glass's typeface: the user's own (LOCAL_FONTS), else a free font of the system's, else
    Pillow's own. None of them ships with the app (licence review item 2). A file there that is no font Pillow
    can read is passed over, with one warning (L1)."""
    names = ("bold.otf", "bold.ttf") if bold else ("regular.otf", "regular.ttf")
    for path in (*(LOCAL_FONTS / name for name in names), *FREE_FONTS[bold]):
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError as e:
                if str(path) not in _unreadable_fonts:
                    _unreadable_fonts.add(str(path))
                    logging.getLogger(__name__).warning("Font %s cannot be read, passed over: %s", path, e)
    return ImageFont.load_default(size)


_unreadable_fonts = set()  # warned about once each


def _center_text(draw, pos, text, font, fill):
    """Draw centered text with anchor='mm'."""
    draw.text(pos, text, font=font, fill=fill + (255,), anchor="mm")


# ---------- Base and CPU gauges ----------

def render_liquid_ring(temp: float, label: str = "LIQUID",
                       warn: float = 42, crit: float = 50,
                       temp_min: float = 20, temp_max: float = 60,
                       arc_color_override: tuple | None = None,
                       ring_gradient: tuple = BASE, colors=None,
                       metric_key="liquid", thickness=76, unit="c") -> str:
    """Base geometry remains fixed; selected metric supplies the range and unit."""
    chosen = palette("base", colors) if colors else None
    img = Image.new("RGB", (CANVAS, CANVAS), chosen[4] if chosen else BG)
    draw = ImageDraw.Draw(img)
    cx = cy = CANVAS // 2

    # Preserve the shipped liquid/CPU gauge pixels for the exact default selection.
    is_default = metric_key == "liquid" and label == "LIQUID"
    norm = (temp - temp_min) / max(1, temp_max - temp_min) if is_default or label == "CPU" and metric_key == "liquid" else _metric_norm(metric_key, temp)
    stops = (chosen[:3] if chosen else ring_gradient if is_default else _metric_stops(metric_key, ring_gradient))
    if arc_color_override is not None:
        stops = (arc_color_override, arc_color_override)
    _draw_ring(draw, cx, cy, OUTER_RADIUS, thickness + 4, norm, stops, chosen[5] if chosen else RING_BG)

    # Face size/placement are unchanged; long percentages fit the same center.
    value = _metric_label(metric_key, temp, unit=unit)[1]
    color = (_gradient_color(stops, norm) if chosen or not is_default else
             CRIT if temp >= crit else WARN if temp >= warn else TEXT)
    _center_text(draw, (cx, cy - 8), value, _font_fit(draw, value, 110, 380), color)
    _center_text(draw, (cx, cy + 62), label, _load_font(28, bold=False), chosen[3] if chosen else TEXT)
    return _save_frame(img, "liquid_ring")

# ---------- Multi-sensor faces: side arcs, not mini 270° gauges ----------

def render_cam_dual(cpu: float, gpu: float, colors=None, gradient=None,
                    metrics=None, thickness=76, unit="c") -> str:
    """Two fixed side bands, each filled to its own sensor's endpoint."""
    p = palette("cam_dual", colors, gradient)
    img = Image.new("RGB", (CANVAS, CANVAS), p[4])
    draw = ImageDraw.Draw(img)
    bbox = (34, 34, 606, 606)
    readings = metrics or (("cpu_temp", cpu), ("gpu_temp", gpu))
    for start, (key, value) in zip((125, -55), readings):
        _draw_sweep(draw, bbox, start, 110, thickness, key, value, gradient or p[:2], p[5])
    # A Fahrenheit value is wider ("212°F"): it gets a narrower cell, so it stays clear of the band,
    # and it is kept inside the band's inner edge (4 px off it) at any ring thickness.
    room, inside = (176, 286 - thickness - 4) if unit == "f" else (207, None)
    for x, (key, value) in zip((210, 430), readings):
        label, text = _metric_label(key, value, short=tuple(k for k, _ in readings) == DEFAULT_METRICS["cam_dual"], unit=unit)
        color = _gradient_color(_metric_stops(key, gradient or p[:2]), _metric_norm(key, value))
        # A Celsius "100°" or "100%" would lie over the band (the default ring is thick enough), and
        # so would a long label such as "GPU TEMP" with a thicker ring, in either unit: each is
        # made smaller until it stands clear of the band.
        font = _font_fit(draw, text, 79, room, at=(x, 317), within=inside)
        _center_text(draw, (x, 317), text, _value_font(img, draw, (x, 317), text, font, unit), color)
        font = _font_fit(draw, label, 34, 207, bold=False)
        _center_text(draw, (x, 392), label, _clear(img, draw, (x, 392), label, font), color)
    return _save_frame(img, "cam_dual")

def render_cam_triple(gpu: float, cpu: float, liquid: float, colors=None, gradient=None,
                      metrics=None, thickness=76, unit="c") -> str:
    """Fixed three-cell layout with a live CPU arc and white traveling tip."""
    p = palette("cam_triple", colors, gradient)
    img = Image.new("RGB", (CANVAS, CANVAS), p[4])
    draw = ImageDraw.Draw(img)
    readings = metrics or (("gpu_temp", gpu), ("cpu_temp", cpu), ("liquid", liquid))
    (gpu_key, gpu), (cpu_key, cpu), (liq_key, liquid) = readings
    bbox = (34, 34, 606, 606)
    angle = _draw_sweep(draw, bbox, 90, 180, thickness, cpu_key, cpu, gradient or p[:2], p[5])
    a = math.radians(angle)
    x, y = 320 + 286 * math.cos(a), 320 + 286 * math.sin(a)
    draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill=TEXT)
    default = tuple(key for key, _ in readings) == DEFAULT_METRICS["cam_triple"]
    # Fahrenheit: the large cell is narrower, so "212°F" ends before the two right-hand values begin,
    # and its value is kept inside the ring's inner edge (4 px off it) at any ring thickness.
    # Celsius: the large cell ends 2 px before a right-hand "100%" begins (x 424). Only a large
    # "100%" is that wide; "100°" and every two-digit value keep the 120 px they always had.
    large, inside = (252, 286 - thickness - 4) if unit == "f" else (278, None)
    for x, y, size, label_size, width, (key, value) in (
            (283, 305, 120, 35, large, (cpu_key, cpu)),
            (491, 275, 51, 23, 220, (gpu_key, gpu)),
            (491, 402, 51, 23, 220, (liq_key, liquid))):
        label, text = _metric_label(key, value, short=default, unit=unit)
        color = _gradient_color(_metric_stops(key, gradient or p[:2]), _metric_norm(key, value))
        font = _font_fit(draw, text, size, width, at=(x, y), within=inside if x == 283 else None)
        if x == 283:  # a large Celsius "100°" would lie over a ring thicker than 107 px
            font = _value_font(img, draw, (x, y), text, font, unit)
        _center_text(draw, (x, y), text, font, color)
        _center_text(draw, (x, 395 if x == 283 else y + 38), label,
                     _font_fit(draw, label, label_size, width, bold=False), color)
    return _save_frame(img, "cam_triple")


# Draw a 250px dial inside the 28px-safe rim; readings sit in the open center.
def render_clock(mode, cpu, gpu, liquid, colors=None, is12=False, now=None, gradient=None, unit="c"):
    p = palette(mode, colors, gradient)
    now = now or datetime.now().astimezone()
    img = Image.new("RGB", (CANVAS, CANVAS), p[4])
    draw = ImageDraw.Draw(img)
    if mode == "clock_analog":
        draw.ellipse((68, 68, 572, 572), outline=p[1], width=5)
        for tick in range(12):
            a = math.radians(tick * 30 - 90)
            r1 = 228 if tick % 3 else 214
            draw.line(((320 + r1 * math.cos(a), 320 + r1 * math.sin(a)),
                       (320 + 243 * math.cos(a), 320 + 243 * math.sin(a))), fill=p[1], width=5)
        for angle, length, width, color in (
            (((now.hour % 12 + now.minute / 60) * 30 - 90), 120, 12, p[1]),
            ((now.minute + now.second / 60) * 6 - 90, 174, 7, p[1]),
            (now.second * 6 - 90, 194, 3, p[0]),
        ):
            a = math.radians(angle)
            draw.line(((320, 320), (320 + length * math.cos(a),
                                     320 + length * math.sin(a))), fill=color, width=width)
        draw.ellipse((309, 309, 331, 331), fill=p[0])
    else:
        if mode in ("clock_digital", "clock_gradient"):
            # Clip the vertical background gradient to the circular safe dial.
            for y in range(70, 571):
                half_width = math.isqrt(250 * 250 - (y - 320) ** 2)
                draw.line((320 - half_width, y, 320 + half_width, y),
                          fill=_gradient_color(gradient or p[:2], (y - 70) / 500))
            if mode == "clock_digital":
                draw.rounded_rectangle((120, 205, 520, 400), radius=24, fill=p[4])
                draw.ellipse((70, 70, 570, 570), outline=p[3], width=5)
        else:
            draw.ellipse((70, 70, 570, 570), outline=p[3], width=5)
        time_text = now.strftime("%I:%M %p" if is12 else "%H:%M")
        _center_text(draw, (320, 285), time_text, _load_font(98), p[3])
        _center_text(draw, (320, 360), now.strftime("%a %d %b"), _load_font(32, False), p[3])
    # LCD-side clock geometry is unknown; shared sensor footer is deliberately inside the dial.
    # 340 px is the dial's width at the footer's height; only a Fahrenheit footer is ever wider.
    footer = "   ".join(f"{name} {_temp_text(value, unit)}" for name, value in (("CPU", cpu), ("GPU", gpu), ("LIQ", liquid)))
    _center_text(draw, (320, 476), footer, _font_fit(draw, footer, 23, 340, bold=False), p[3])
    return _save_frame(img, mode)


def render_square(liquid, colors=None, gradient=None, thickness=76, unit="c"):
    p = palette("square", colors, gradient)
    img = Image.new("RGB", (CANVAS, CANVAS), p[4])
    draw = ImageDraw.Draw(img)
    norm = (liquid - 20) / 40
    _draw_ring(draw, 320, 320, OUTER_RADIUS, round(thickness * 28 / 76), norm, gradient or p[:2], p[5])
    draw.rounded_rectangle((164, 177, 476, 463), radius=24, outline=p[2], width=4)
    # 280 px keeps the value inside the box; only a three-digit Fahrenheit value is ever wider.
    text = _temp_text(liquid, unit)
    _center_text(draw, (320, 292), text, _font_fit(draw, text, 110, 280),
                 _gradient_color(gradient or p[:2], norm))
    _center_text(draw, (320, 375), "LIQUID", _load_font(30, False), p[3])
    return _save_frame(img, "square")


def render_dual_bar(cpu, gpu, colors=None, gradient=None, thickness=76, unit="c"):
    """Grow each rounded filled bar from zero using its own moving color ramp."""
    p = palette("dual_bar", colors, gradient)
    img = Image.new("RGB", (CANVAS, CANVAS), p[4])
    draw = ImageDraw.Draw(img)
    height = round(thickness * 28 / 76)
    for y, key, value, label in ((230, "cpu_temp", cpu, "CPU"),
                                 (404, "gpu_temp", gpu, "GPU")):
        color = _gradient_color(_metric_stops(key, gradient or p[:2]), _metric_norm(key, value))
        _center_text(draw, (320, y - 57), f"{label}  {_temp_text(value, unit)}", _load_font(54), color)
        draw.rounded_rectangle((116, y, 524, y + height), radius=height // 2, fill=p[5])
        width = round(_metric_norm(key, value) * 408)
        if width:
            mask = Image.new("L", img.size)
            ImageDraw.Draw(mask).rounded_rectangle((116, y, 116 + width, y + height),
                                                    radius=min(height // 2, width // 2), fill=255)
            fill = Image.new("RGB", img.size, p[4])
            colored = ImageDraw.Draw(fill)
            for x in range(116, 116 + width + 1):
                colored.line((x, y, x, y + height),
                             fill=_gradient_color(_metric_stops(key, gradient or p[:2]), (x - 116) / 408))
            img.paste(fill, mask=mask)
    return _save_frame(img, "dual_bar")


def render_gif_overlay(path, elapsed_ms, media=None):
    """Composite a sensor face over an animation: the user's own background (LOCAL_MEDIA) if there is
    one, else the GIF the user picked for the face (`media`). None ships with the app (licence review item 3)."""
    background = LOCAL_MEDIA / "background.gif"
    media = background if background.is_file() else media
    if not media or not Path(media).is_file():
        raise ValueError("Choose a GIF for this face")
    with Image.open(path) as layer, Image.open(media, formats=PICTURE_FORMATS) as animation:
        _within_limits(animation)
        foreground = layer.convert("RGB")
        bg = foreground.getpixel((0, 0))
        mask = ImageChops.difference(foreground, Image.new("RGB", foreground.size, bg))
        mask = mask.convert("L").point(lambda value: 255 if value else 0)
        _seek_at(animation, media, elapsed_ms)  # by the animation's own frame delays (L2)
        frame = animation.convert("RGB")
        if frame.size != foreground.size:  # a file of any size: its centre square, at the face's size
            side = min(frame.size)
            left, top = (frame.width - side) // 2, (frame.height - side) // 2
            frame = frame.crop((left, top, left + side, top + side)).resize(foreground.size, Image.Resampling.LANCZOS)
        if bg != BG:
            frame = Image.blend(frame, Image.new("RGB", frame.size, bg), 0.4)
        frame.paste(foreground, (0, 0), mask)
    return _save_frame(frame, "gif_overlay")


# ---------- Big-number layouts: one to four readings ----------

# Each reading's cell, as fractions of the canvas: centre x, centre y, number size, label size,
# widest number. Our own grid: two cells side by side at a quarter and three quarters of the width;
# of three, the large left cell takes the room left of the divider, which stands at 0.55 of the
# width (else at the middle), 0.6 of the canvas high; four are pulled in to 0.27 and 0.73 across and
# 0.34 and 0.66 down, so that their outer corners stay on the round glass.
LAYOUT = {
    1: ((0.5, 0.45, 0.28, 0.07, 0.65),),
    2: ((0.25, 0.45, 0.2, 0.07, 0.42), (0.75, 0.45, 0.2, 0.07, 0.42)),
    3: ((0.28, 0.48, 0.3, 0.07, 0.38), (0.76, 0.36, 0.16, 0.04, 0.34), (0.76, 0.64, 0.16, 0.04, 0.34)),
    4: ((0.27, 0.34, 0.185, 0.055, 0.42), (0.73, 0.34, 0.185, 0.055, 0.42),
        (0.27, 0.66, 0.185, 0.055, 0.42), (0.73, 0.66, 0.185, 0.055, 0.42)),
}
DIVIDER_X = {3: 0.55}  # of the width; the others stand at the middle
DIVIDER_HEIGHT = 0.6


def _divider(draw, x, y, height=round(DIVIDER_HEIGHT * CANVAS), color=TEXT_DIM):
    """Vertical divider between the cells, semi-transparent."""
    c = color + (int(255 * 0.3),)
    draw.line([(x, y - height // 2), (x, y + height // 2)], fill=c, width=2)


def render_legacy_metrics(readings, gradient=None, unit="c"):
    """One to four readings in big numbers (LAYOUT); substituted readings fit the same cells."""
    count = len(readings)
    if not 1 <= count <= 4:
        raise ValueError("Legacy face requires one to four metrics")
    img = Image.new("RGB", (CANVAS, CANVAS), BG)
    draw = ImageDraw.Draw(img)
    positions = {n: tuple(tuple(round(part * CANVAS) for part in cell) for cell in cells)
                 for n, cells in LAYOUT.items()}
    default_keys = {1: ("cpu_temp",), 2: ("cpu_temp", "gpu_temp"),
                    3: DEFAULT_METRICS["info_triple"],
                    4: ("cpu_temp", "gpu_temp", "liquid", "gpu_load")}
    default = tuple(key for key, _ in readings) == default_keys[count]
    # Fahrenheit values are wider ("212°F" against "100°") and are always fitted to their cell.
    # Where the Celsius cell would let one reach the divider or the edge of the glass it gets
    # this room instead; the large left cell of three has room to spare and stays the largest.
    f_room = {3: (290, 203, 203), 4: (248, 248, 248, 248)}.get(count) if unit == "f" else None
    # Thermal Reset keeps the original colors at the frozen default values;
    # changes in a live reading still move its own color toward cold/hot.
    old_colors = {1: (TEXT,), 2: DUAL[:2], 3: (TRIPLE[0], TRIPLE[1], TRIPLE[0]),
                  4: (TEXT,) * 4}
    reference = {"cpu_temp": 45, "gpu_temp": 51, "liquid": 34, "gpu_load": 55}
    original_palette = default and (gradient is None or gradient == gradient_stops("thermal"))
    # The divider is drawn first, so a number can be kept clear of it.
    if count > 1:
        _divider(draw, round(DIVIDER_X.get(count, 0.5) * CANVAS), CANVAS // 2,
                 color=(DUAL[2] if count == 2 else TEXT_DIM) if original_palette else
                       gradient[0] if gradient else DUAL[2] if count == 2 else TEXT_DIM)
    for index, ((x, y, num_size, label_size, width), (key, value)) in enumerate(zip(positions[count], readings)):
        label, text = _metric_label(key, value, short=True, unit=unit)
        # Preserve the shipped capitalization on default Legacy positions.
        if default and key == "liquid" and count >= 3:
            label = "Liquid"
        if default and key == "gpu_load" and count == 4:
            label = "Load"
        if original_palette:
            offset = _metric_norm(key, value) - _metric_norm(key, reference[key])
            color = _interpolate_color(old_colors[count][index],
                                       BASE[-1] if offset >= 0 else BASE[0],
                                       min(1, abs(offset) * 1.5))
        else:
            color = _gradient_color(_metric_stops(key, gradient), _metric_norm(key, value))
        # Default Celsius positions keep their shipped size ...
        number_font = (_load_font(num_size) if default and unit != "f" else
                       _font_fit(draw, text, num_size, f_room[index] if f_room else width))
        # ... but a Celsius "100°" or "100%" would cross the divider or the edge of the glass, and
        # is made smaller until it does not.
        number_font = _value_font(img, draw, (x, y), text, number_font, unit)
        label_font = _load_font(label_size, False) if default else _font_fit(draw, label, label_size, width, bold=False)
        # Every text clear of the edge of the glass, the divider and the other texts in any typeface:
        # one that stands clear keeps its font (_clear), so a face that fitted is drawn as before. A
        # number is measured by how many digits it has (Fahrenheit as three), never by which ones.
        number_font = _clear(img, draw, (x, y), re.sub(r"\d", "0", re.sub(r"\d+(?=°F)", "000", text)), number_font)
        _center_text(draw, (x, y), text, number_font, color)
        under = (x, y + num_size // 2 + label_size // 2 + 12)
        _center_text(draw, under, label, _clear(img, draw, under, label, label_font), TEXT if original_palette else color)
    return _save_frame(img, "infographic_selected")


# ---------- Static image prep (user-supplied file → LCD frame) ----------

@lru_cache(maxsize=4)
def _gif_delays(path, mtime_ns, size, frames):
    """Read frame timings once per file version, not on every carousel tick."""
    with Image.open(path, formats=PICTURE_FORMATS) as image:
        durations = []
        for index in range(frames):
            image.seek(index)
            durations.append(max(20, image.info.get("duration", 100)))
        return tuple(durations)


def _seek_at(image, path, elapsed_ms):
    """Go to the frame of an animation (the open file of `path`) that its own delays put at `elapsed_ms`."""
    frames = getattr(image, "n_frames", 1)
    if frames < 2:
        return
    info = os.stat(path)
    delays = _gif_delays(str(path), info.st_mtime_ns, info.st_size, frames)
    position = elapsed_ms % sum(delays)
    for index, delay in enumerate(delays):
        if position < delay:
            # ponytail: frame seek still runs on UI thread; use a worker if
            # high-frame-count GIFs measurably miss the 200 ms cadence.
            image.seek(index)
            return
        position -= delay


def prepare_static_image(path: str, out_name: str = "static", elapsed_ms=None) -> str:
    """Bound decode and crop; optionally advance an uploaded GIF by its real delays."""
    with Image.open(path, formats=PICTURE_FORMATS) as source:
        frames = getattr(source, "n_frames", 1)
        _within_limits(source, frames=elapsed_ms is not None and frames > 1)
        if elapsed_ms is not None:
            _seek_at(source, path, elapsed_ms)
        img = source.convert("RGB")
    w, h = img.size
    side = min(w, h)
    img = img.crop(((w - side) // 2, (h - side) // 2,
                    (w + side) // 2, (h + side) // 2))
    img = img.resize((CANVAS, CANVAS), Image.Resampling.LANCZOS)
    return _save_frame(_mask_circular(img), out_name)


def prepare_gif(path) -> str:
    """The user's GIF for the pump's own GIF mode, which liquidctl decodes once more, with Pillow and
    without the checks here (F23, F36). The file is read once, GIF_BYTES at most, and decoded whole
    from those very bytes within the limits of every file of the user's (PICTURE_FORMATS,
    _within_limits) and GIF_PIXELS over all its frames; only then are the bytes written to a fresh
    copy in the frame folder, a name of its own for each transfer, which the sender removes once it
    has been sent. Raises for a file that fails any of that, and leaves nothing behind then."""
    with open(path, "rb") as source:
        data = source.read(GIF_BYTES + 1)
    if len(data) > GIF_BYTES:
        raise ValueError(f"GIF larger than {GIF_BYTES // 2 ** 20} MiB")
    with Image.open(io.BytesIO(data), formats=PICTURE_FORMATS) as image:
        _within_limits(image)
        pixels = 0
        for frame in ImageSequence.Iterator(image):
            pixels += frame.width * frame.height
            if pixels > GIF_PIXELS:
                raise ValueError(f"GIF frames exceed {GIF_PIXELS // 1_000_000} MP in all")
            frame.load()  # every frame, whole: a truncated or damaged one raises here
    copy, target = _private_file(f"nzxt_gif_{secrets.token_hex(8)}.gif")
    try:
        with target:
            target.write(data)
    except BaseException:
        copy.unlink(missing_ok=True)
        raise
    return str(copy)


if __name__ == "__main__":
    # Self-check: render one frame of each style headless, print arc colors.
    print(render_liquid_ring(45))
    print(render_cam_dual(65, 70))
    print(render_cam_triple(70, 65, 35))
    print("arc color @45C:", _arc_color(45, 75, 88))
    print("arc color @90C:", _arc_color(90, 75, 88))
    print(render_legacy_metrics((("cpu_temp", 45), ("gpu_temp", 60), ("liquid", 31))))
    print(prepare_static_image(render_liquid_ring(45), "static_selfcheck"))

    # Font sanity: at 110px the rendered bbox for "64" must be >= 60px tall.
    f = _load_font(110)
    bbox = f.getbbox("64")
    left, top, right, bottom = bbox
    height = bottom - top
    print(f"font 110px bbox '64': top={top} left={left} bottom={bottom} right={right} height={height}")
    assert height >= 60, f"font too small: {height}px"
