#!/usr/bin/env python3
"""Run a local TC22 theme editor that previews the station firmware's own renderer."""

import argparse
import base64
import functools
import io
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import webbrowser
import zipfile
from urllib.parse import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tc22_preview import (
    STATES, available_states, find_iron, load_package, locate, png_data, render, supported_package,
)
from tc22_theme import (
    COLORS, COLOR_OFFSET, IMAGE_END, IMAGE_OFFSET, SIZE, encode_pixels, make_gbn,
    parse_color, rgb565, rgb888,
)

VERSION = "1.0"  # shown in the editor header; the Mac app reads it too
MAX_IMAGE = 8 * 1024 * 1024
MAX_OVERLAY_IMAGE = 2 * 1024 * 1024  # the browser shrinks an overlay picture to at most 640 pixels wide
MAX_REQUEST = (MAX_IMAGE + MAX_OVERLAY_IMAGE) * 4 // 3 + 4096
MAX_FIRMWARE = 1024 * 1024
MAX_UPLOAD = 16 * 1024 * 1024  # a downloaded zip can carry notes alongside the firmware


class EditorHTTPServer(ThreadingHTTPServer):
    """Keep the editor origin exclusive on Windows, where SO_REUSEADDR is unsafe."""

    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
# The fifth palette slot ("warning") is never read by any known build (1.22-1.31): tracing the
# renderer on every screen and scanning the code found no use. The editor leaves it
# at the base package's value instead of offering a control that changes nothing.
EDITABLE_COLORS = ("work", "sleep", "shutdown", "info")


FILLS = ("solid", "linear", "radial")
SHAPES = ("ellipse", "circle")
MAX_STOPS = 16
BAYER = (0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5)


def number(value, low, high, name):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{name} must be {low}–{high}")
    return float(value)


def stop_color(stops, t):
    """Interpolate sorted (position, (r, g, b)) stops at t, as CSS does."""
    if t <= stops[0][0]:
        return stops[0][1]
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if t <= p1:
            mix = (t - p0) / (p1 - p0) if p1 > p0 else 1.0
            return tuple(a + (b - a) * mix for a, b in zip(c0, c1))
    return stops[-1][1]


PATTERNS = ("grid", "dots", "diagonal", "lines", "checker", "crosshatch", "waves", "plus", "rings", "spiral")
FIELD_PATTERNS = ("rings", "spiral")  # drawn across the whole screen around its center, not tiled


PATTERN_SPAN = 400  # a square this wide covers the 320 x 240 screen turned to any angle


def pattern_alpha(kind, size, weight=1):
    """One tile of a built-in pattern as (width, height, alpha bytes), in screen pixels. `size` is
    the pattern's spacing: from one line, dot or square to the next; `weight` is how thick its
    lines are (or how much bigger its dots), in pixels.

    The browser draws its live preview from the same definitions, so keep them in step
    with patternTile() in tc22_editor.html.
    """
    if kind == "grid":
        return size, size, bytes(255 if x < weight or y < weight else 0 for y in range(size) for x in range(size))
    if kind == "dots":
        middle = size / 2
        return size, size, bytes(
            round(255 * min(1, max(0, 0.7 + weight - math.hypot(x + 0.5 - middle, y + 0.5 - middle))))
            for y in range(size) for x in range(size)
        )
    if kind == "diagonal":
        step = size
        return step, step, bytes(255 if (x + y) % step < weight else 0 for y in range(step) for x in range(step))
    if kind == "checker":
        return size, size, bytes(255 if (2 * x < size) != (2 * y < size) else 0 for y in range(size) for x in range(size))
    if kind == "crosshatch":
        step = size
        return step, step, bytes(
            255 if (x + y) % step < weight or (x - y) % step < weight else 0 for y in range(step) for x in range(step)
        )
    if kind == "waves":
        width, height = 2 * size, size
        middle = (height - 1) / 2

        def wave(x, y):
            # Distance across the line, not straight down, so it is as thick on the slopes as on
            # the crests; and to the nearest of this tile's wave or its neighbors', so thick waves
            # aren't cut flat at the tile's edge.
            phase = 2 * math.pi * (x + 0.5) / width
            slope = middle * 2 * math.pi / width * math.cos(phase)
            off = y - middle - middle * math.sin(phase)
            across = min(abs(off - k) for k in (-height, 0, height)) / math.hypot(1, slope)
            return max(0, 1 - max(0, across - (weight - 1) / 2))

        return width, height, bytes(round(255 * wave(x, y)) for y in range(height) for x in range(width))
    if kind == "plus":
        middle, arm = size // 2, max(1, round(size / 6), weight)
        low = middle - (weight - 1) // 2  # the bar's first row or column
        bar = lambda v: low <= v < low + weight  # noqa: E731
        return size, size, bytes(
            255 if (bar(x) and abs(y - middle) <= arm) or (bar(y) and abs(x - middle) <= arm) else 0
            for y in range(size) for x in range(size)
        )
    return 1, size, bytes(255 if y < weight else 0 for y in range(size))  # lines


FOCAL = 120  # the perspective camera's focal length: the horizon reaches the screen's top at 45°
# Past 90° the camera looks up and the horizon drops toward the screen's bottom. A floor (or a
# ceiling) alone would be gone past MAX_TILT; with both the camera can look on up at the ceiling,
# to just short of straight up (which is the flat pattern again).
MAX_TILT, MAX_TILT_BOTH = 133, 179
SURFACES = ("floor", "ceiling", "both")  # a ceiling is the floor seen upside down


@functools.lru_cache(maxsize=8)
def ring_alpha(distance, weight):
    """A ring or spiral line's alpha at `distance` pixels from its middle."""
    return max(0, 1 - max(0, distance - (weight - 1) / 2))


def floor_alpha(kind, size, rotation, tilt, fade, mirror, weight=1):
    """The pattern laid on a floor and seen by a camera tilted `tilt` degrees up from looking
    straight down, as alpha bytes for the whole screen. `rotation` turns it on the floor, `fade`
    (0-1) is the part of the floor, measured from the horizon down, over which it fades in, and
    `mirror` reflects the floor into the sky above the horizon. Where one screen pixel covers
    more floor than the pattern can show, it takes the pattern's average instead of shimmering.
    Keep in step with patternFloor() in tc22_editor.html."""
    width, height = SIZE
    field = kind in FIELD_PATTERNS
    if field:
        mean = min(1, weight / size)
    else:
        tile_w, tile_h, tile = pattern_alpha(kind, size, weight)
        mean = sum(tile) / (255 * len(tile))
    t, turn = math.radians(tilt), math.radians(rotation)
    cos_t, sin_t, cos_r, sin_r = math.cos(t), math.sin(t), math.cos(turn), math.sin(turn)
    horizon = -FOCAL * cos_t / sin_t  # rows are measured from the screen's middle
    # The fade runs from the horizon to the farthest row that shows floor: the bottom, or with the
    # reflection and the horizon low (looking up), the top.
    span = max(height / 2 - horizon, horizon + height / 2) if mirror else height / 2 - horizon

    def ground(dy):  # a row's floor scale and its distance along the floor, or None in the sky
        if dy <= horizon:
            if not mirror:
                return None
            dy = 2 * horizon - dy
        depth = FOCAL * cos_t + dy * sin_t
        if depth <= 1e-6:
            return None
        scale = FOCAL / depth
        return scale, scale * (dy * cos_t - FOCAL * sin_t)

    def sample(u, v):
        x, y = u * cos_r + v * sin_r, -u * sin_r + v * cos_r
        if field:
            rings = math.hypot(x, y) / size
            if kind == "spiral":
                rings -= math.atan2(y, x) / (2 * math.pi)
            return ring_alpha(abs(rings - round(rings)) * size, weight)
        return tile[math.floor(y + height / 2) % tile_h * tile_w + math.floor(x + width / 2) % tile_w] / 255

    alpha = bytearray(width * height)
    for row in range(height):
        dy = row + 0.5 - height / 2
        middle = ground(dy)
        if middle is None:
            continue
        nearness = (abs(dy - horizon)) / span  # 0 at the horizon, 1 at the bottom
        strength = 1 if fade <= 0 else min(1, nearness / fade)
        strength = strength * strength * (3 - 2 * strength)
        if strength <= 0:
            continue
        scale = middle[0]
        across, down = min(3, max(1, math.ceil(scale))), min(3, max(1, math.ceil(scale * scale)))
        spacing = max(scale / across, scale * scale / down)
        blend = min(1, max(0, (spacing - 1) / max(1, size / 2 - 1)))
        rows = [ground(dy + (j + 0.5) / down - 0.5) for j in range(down)]
        offsets = [(i + 0.5) / across - width / 2 for i in range(across)]
        for column in range(width):
            total = 0
            if blend < 1:
                for got in rows:
                    if got is not None:
                        for offset in offsets:
                            total += sample(got[0] * (column + offset), got[1])
                total /= across * down
            a = strength * ((1 - blend) * total + blend * mean)
            alpha[row * width + column] = round(255 * a)
    return bytes(alpha)


def field_alpha(kind, size, rotation, weight=1):
    """Rings or a spiral around the screen's center, `size` pixels apart, as alpha bytes for the
    whole screen. The spiral turns clockwise by `rotation` degrees. Keep in step with patternField()
    in tc22_editor.html."""
    turn = math.radians(rotation)
    alpha = bytearray()
    for y in range(SIZE[1]):
        for x in range(SIZE[0]):
            dx, dy = x + 0.5 - SIZE[0] / 2, y + 0.5 - SIZE[1] / 2
            rings = math.hypot(dx, dy) / size
            if kind == "spiral":
                rings -= (math.atan2(dy, dx) - turn) / (2 * math.pi)
            alpha.append(round(255 * ring_alpha(abs(rings - round(rings)) * size, weight)))
    return bytes(alpha)


def size_in(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be {low}–{high}")
    return value


def faded(layer, opacity):
    layer.putalpha(layer.getchannel("A").point(lambda value: round(value * opacity)))
    return layer


@functools.cache
def linear_picture(start, end, angle):
    """A screen-sized linear gradient from `start` to `end` (RGB tuples) at `angle` degrees, with
    the same geometry as a linear background (gradient_pixels), undithered."""
    from PIL import Image

    width, height = SIZE
    dx, dy = math.sin(math.radians(angle)), -math.cos(math.radians(angle))
    span = abs(width * dx) + abs(height * dy)
    stops = [(0.0, start), (1.0, end)]
    data = bytearray()
    for y in range(height):
        py = y + 0.5 - height / 2
        for x in range(width):
            t = ((x + 0.5 - width / 2) * dx + py * dy) / span + 0.5
            data += bytes(round(v) for v in stop_color(stops, t))
    return Image.frombytes("RGB", SIZE, bytes(data))


def pattern_gradient(pattern):
    """The pattern's second color and angle, as (end RGB, angle), or None for one color."""
    gradient = pattern.get("gradient")
    if gradient is None:
        return None
    if not isinstance(gradient, dict) or set(gradient) - {"color", "angle"}:
        raise ValueError("pattern gradient needs a color and an angle")
    color = gradient.get("color")
    if not isinstance(color, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
        raise ValueError("pattern gradient color must be a hex color like #ffffff")
    return bytes.fromhex(color.removeprefix("#")), number(gradient.get("angle", 180), 0, 360, "pattern gradient angle")


def pattern_overlay(pattern):
    """The pattern as a full-screen RGBA layer, its opacity already applied, or None. With a
    gradient, the layer's color runs from the pattern color to the gradient's, across the screen."""
    layer = pattern_shape(pattern)
    if layer is None:
        return None
    gradient = pattern_gradient(pattern)
    if gradient is None:
        return layer
    start = bytes.fromhex(pattern.get("color", "#ffffff").removeprefix("#"))
    colored = linear_picture(tuple(start), tuple(gradient[0]), gradient[1]).convert("RGBA")
    colored.putalpha(layer.getchannel("A"))
    return colored


def pattern_shape(pattern):
    """The pattern in its own color as a full-screen RGBA layer, its opacity already applied, or None."""
    if pattern is None:
        return None
    if not isinstance(pattern, dict) or pattern.get("kind") not in PATTERNS:
        raise ValueError("unknown background pattern")
    opacity = number(pattern.get("opacity"), 0, 100, "pattern opacity") / 100
    size = size_in(pattern.get("size"), 2, 64, "pattern size")
    color = pattern.get("color", "#ffffff")
    if not isinstance(color, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
        raise ValueError("pattern color must be a hex color like #ffffff")
    from PIL import Image

    rotation = number(pattern.get("rotation", 0), -180, 180, "pattern rotation")
    weight = size_in(pattern.get("weight", 1), 1, 16, "pattern line weight")
    surface = pattern.get("surface", "floor")
    if surface not in SURFACES:
        raise ValueError("pattern surface must be floor, ceiling or both")
    tilt = number(pattern.get("tilt", 0), 0, MAX_TILT_BOTH if surface == "both" else MAX_TILT, "pattern tilt")
    fade = number(pattern.get("fade", 35), 0, 100, "pattern fog")
    if tilt:
        layer = Image.new("RGBA", SIZE, "#" + color.removeprefix("#"))
        alpha = Image.frombytes("L", SIZE, floor_alpha(pattern["kind"], size, rotation, tilt, fade / 100, surface == "both", weight))
        layer.putalpha(alpha.transpose(Image.Transpose.FLIP_TOP_BOTTOM) if surface == "ceiling" else alpha)
        return faded(layer, opacity)
    if pattern["kind"] in FIELD_PATTERNS:
        layer = Image.new("RGBA", SIZE, "#" + color.removeprefix("#"))
        layer.putalpha(Image.frombytes("L", SIZE, field_alpha(pattern["kind"], size, rotation, weight)))
        return faded(layer, opacity)
    width, height, alpha = pattern_alpha(pattern["kind"], size, weight)
    tile = Image.new("RGBA", (width, height), "#" + color.removeprefix("#"))
    tile.putalpha(Image.frombytes("L", (width, height), alpha))
    if not rotation:
        layer = Image.new("RGBA", SIZE, (0, 0, 0, 0))
        for y in range(0, SIZE[1], height):
            for x in range(0, SIZE[0], width):
                layer.paste(tile, (x, y))
        return faded(layer, opacity)
    # Turned clockwise about the screen's center: tile a square that covers the screen at any
    # angle, with a tile corner on the screen's top left as at 0°, turn it, and cut the screen out.
    # The browser's preview does the same (paintLayers in tc22_editor.html).
    side = PATTERN_SPAN
    left, top = (side - SIZE[0]) // 2, (side - SIZE[1]) // 2
    square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    for y in range(top % height - height, side, height):
        for x in range(left % width - width, side, width):
            square.paste(tile, (x, y))
    square = square.rotate(-rotation, resample=Image.Resampling.BICUBIC)
    return faded(square.crop((left, top, left + SIZE[0], top + SIZE[1])), opacity)


MAX_PLACED = 1280  # a picture can be drawn up to four times the screen's width


def open_picture(data, what):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(data)) as source:
        if source.width * source.height > 20_000_000:
            raise ValueError(f"use a {what} with at most 20 million pixels")
        return ImageOps.exif_transpose(source).convert("RGBA")


# The firmware's own picture, as it comes: the whole 320 x 240 screen.
STOCK_PLACEMENT = {"width": 320, "height": 240, "x": 50, "y": 50, "opacity": 100, "repeat": False}


FILTERS = ("pixelate", "blur", "duotone", "darken")


def photo_filters(tile, filters):
    """The photo's filters on its placed picture, in this order: pixelate (blocks of that many
    screen pixels, from the picture's top left), blur (Gaussian, that radius in screen pixels),
    duotone (brightness mapped from the first color to the second) and darken (percent).

    The browser's live preview approximates these (photoFilterCss in tc22_editor.html); the frame
    the firmware draws is this.
    """
    if filters is None:
        return tile
    if not isinstance(filters, dict) or set(filters) - set(FILTERS):
        raise ValueError("unknown photo filter")
    from PIL import Image, ImageFilter, ImageOps

    block = size_in(filters.get("pixelate", 0), 0, 32, "pixelate")
    if block > 1:
        columns, rows = -(-tile.width // block), -(-tile.height // block)
        small = tile.resize((columns, rows), Image.Resampling.BOX)
        tile = small.resize((columns * block, rows * block), Image.Resampling.NEAREST).crop((0, 0, tile.width, tile.height))
    radius = number(filters.get("blur", 0), 0, 20, "blur")
    if radius:
        tile = tile.filter(ImageFilter.GaussianBlur(radius))
    duotone = filters.get("duotone")
    if duotone is not None:
        if not isinstance(duotone, list) or len(duotone) != 2 or not all(isinstance(c, str) for c in duotone):
            raise ValueError("duotone needs two colors")
        dark, light = (rgb888(parse_color(color)) for color in duotone)
        alpha = tile.getchannel("A")
        tile = ImageOps.colorize(tile.convert("L"), dark, light).convert("RGBA")
        tile.putalpha(alpha)
    darken = number(filters.get("darken", 0), 0, 90, "darken")
    if darken:
        keep = 1 - darken / 100
        alpha = tile.getchannel("A")
        tile = tile.convert("RGB").point(lambda value: round(value * keep)).convert("RGBA")
        tile.putalpha(alpha)
    return tile


def placed_picture(image, placement, what, filters=None):
    """A picture sized to width x height, centered on x, y (percent of the screen), drawn once or
    repeated in both directions, with its opacity applied, as a full-screen RGBA layer.

    The background photo and the overlay picture are both placed this way. The browser draws its
    live preview with the same arithmetic; keep it in step with placedCss() in tc22_editor.html.
    """
    if not isinstance(placement, dict):
        raise ValueError(f"supply where to place the {what}")
    opacity = number(placement.get("opacity"), 0, 100, f"{what} opacity") / 100
    width = size_in(placement.get("width"), 1, MAX_PLACED, f"{what} width")
    height = size_in(placement.get("height"), 1, MAX_PLACED, f"{what} height")
    x = number(placement.get("x"), 0, 100, f"{what} position")
    y = number(placement.get("y"), 0, 100, f"{what} position")
    repeat = placement.get("repeat", False)
    if type(repeat) is not bool:
        raise ValueError(f"{what} repeat must be true or false")
    from PIL import Image

    tile = photo_filters(image.resize((width, height), Image.Resampling.LANCZOS), filters)
    left = round(SIZE[0] * x / 100 - width / 2)
    top = round(SIZE[1] * y / 100 - height / 2)
    layer = Image.new("RGBA", SIZE, (0, 0, 0, 0))
    if repeat:
        for row in range(top % height - height, SIZE[1], height):
            for column in range(left % width - width, SIZE[0], width):
                layer.paste(tile, (column, row))
    else:
        layer.paste(tile, (left, top))
    return faded(layer, opacity)


def picture_overlay(overlay):
    """The overlay picture as a full-screen RGBA layer, or None."""
    if overlay is None:
        return None
    if not isinstance(overlay, dict) or not isinstance(overlay.get("image"), str):
        raise ValueError("choose a picture for the overlay")
    data = base64.b64decode(overlay["image"], validate=True)
    if len(data) > MAX_OVERLAY_IMAGE:
        raise ValueError("use a smaller overlay picture")
    return placed_picture(open_picture(data, "overlay picture"), overlay, "overlay picture")


BLENDS = ("normal", "screen", "multiply", "overlay", "soft-light", "difference")


def blend(mode, below, above):
    """One channel (0-255) of `above` blended onto `below`, by the W3C compositing formulas that
    CSS mix-blend-mode uses for the browser's preview."""
    b, s = below / 255, above / 255
    if mode == "screen":
        out = b + s - b * s
    elif mode == "multiply":
        out = b * s
    elif mode == "overlay":
        out = s * 2 * b if b <= 0.5 else 1 - (1 - s) * (1 - (2 * b - 1))
    elif mode == "soft-light":
        if s <= 0.5:
            out = b - (1 - 2 * s) * b * (1 - b)
        else:
            d = ((16 * b - 12) * b + 4) * b if b <= 0.25 else math.sqrt(b)
            out = b + (2 * s - 1) * (d - b)
    elif mode == "difference":
        out = abs(b - s)
    else:
        out = s
    return out * 255


def grain_value(x, y):
    """Film grain at one screen pixel, 0-255: a fixed hash, so every render has the same grain.
    The browser makes the same values (grainValue in tc22_editor.html)."""
    h = (x * 374761393 + y * 668265263) & 0xFFFFFFFF
    h = ((h ^ (h >> 13)) * 1274126177) & 0xFFFFFFFF
    return (h ^ (h >> 16)) & 255


@functools.cache
def grain_layer(amount):
    """Grain over the whole screen at `amount` percent, blended with "overlay"."""
    from PIL import Image

    noise = Image.frombytes("L", SIZE, bytes(grain_value(x, y) for y in range(SIZE[1]) for x in range(SIZE[0])))
    layer = Image.merge("RGB", (noise, noise, noise)).convert("RGBA")
    layer.putalpha(round(255 * amount / 100))
    return layer


def overlays(edits):
    """The layers drawn over the background, bottom first, as (RGBA layer, blend mode, color)
    where the layer is one color, else None: the pattern, the overlay picture, then grain. Or None."""
    layers = []
    pattern = edits.get("pattern")
    layer = pattern_overlay(pattern)
    if layer is not None:
        mode = pattern.get("blend", "normal")
        if mode not in BLENDS:
            raise ValueError("unknown pattern blend")
        one = pattern_gradient(pattern) is None
        layers.append((layer, mode, tuple(bytes.fromhex(pattern.get("color", "#ffffff").removeprefix("#"))) if one else None))
    picture = picture_overlay(edits.get("overlay"))
    if picture is not None:
        layers.append((picture, "normal", None))
    grain = edits.get("grain")
    if grain is not None:
        amount = size_in(grain, 0, 60, "grain")
        if amount:
            layers.append((grain_layer(amount), "overlay", None))
    return layers or None


def on_black(image, placement, filters=None):
    """A placed photo over black, which shows around it and through it when faded."""
    from PIL import Image

    screen = Image.new("RGBA", SIZE, "black")
    screen.alpha_composite(placed_picture(image, placement, "photo", filters))
    return screen.convert("RGB")


def with_overlay(image, overlay):
    """Encode an RGB image as theme pixels, with the pattern and overlay picture drawn over it."""
    from PIL import Image

    for layer, mode, color in overlay or ():
        if mode == "normal":
            image = image.convert("RGBA")
            image.alpha_composite(layer)
            continue
        if color is None:  # a layer of many colors (grain, a pattern gradient): blended pixel by pixel
            from PIL import ImageChops

            below, above = image.convert("RGB"), layer.convert("RGB")
            if mode in ("screen", "multiply", "overlay", "difference"):
                mixed = getattr(ImageChops, mode)(below, above)
            else:
                mixed = Image.frombytes("RGB", SIZE, bytes(
                    round(blend(mode, b, a)) for b, a in zip(below.tobytes(), above.tobytes())))
            image = Image.composite(mixed, below, layer.getchannel("A"))
            continue
        # One color blended onto every value of each channel: a lookup table per channel.
        image = image.convert("RGB")
        table = [round(blend(mode, below, above)) for above in color for below in range(256)]
        image = Image.composite(image.point(table), image, layer.getchannel("A"))
    return encode_pixels(image)


def decode_pixels(pixels):
    from PIL import Image

    return Image.frombytes("RGB", SIZE, bytes(
        channel for (pixel,) in struct.iter_unpack(">H", pixels) for channel in rgb888(pixel)
    ))


def gradient_pixels(fill, overlay=None):
    """Draw a CSS-style gradient as big-endian RGB565, dithered against banding.

    Linear: stops lie along a line through the screen center at `angle`
    (0° bottom to top, 90° left to right), from 0% to 100% of the line that
    just reaches the corners — the same geometry as CSS linear-gradient.

    Radial: stops run outward from `center` (percent of width and height), and
    the 100% stop lands on the farthest corner, like CSS's default extent. Stop
    positions set the reach, so no separate size is needed. An ellipse keeps the
    screen's proportions; a circle does not.
    """
    width, height = SIZE
    stops = fill["stops"]
    if fill["kind"] == "linear":
        dx = math.sin(math.radians(fill["angle"]))
        dy = -math.cos(math.radians(fill["angle"]))
        span = abs(width * dx) + abs(height * dy)
        cx, cy = width / 2, height / 2
    else:
        cx = width * fill["center"][0] / 100
        cy = height * fill["center"][1] / 100
        far_x, far_y = max(cx, width - cx), max(cy, height - cy)
        if fill["shape"] == "circle":
            rx = ry = math.hypot(far_x, far_y)
        else:
            rx, ry = far_x * math.sqrt(2), far_y * math.sqrt(2)
    # Blend the pattern in before dithering, so the overlay doesn't band either.
    over = [(list(layer.getdata()), mode) for layer, mode, _ in overlay or ()]
    out = bytearray()
    for y in range(height):
        py = y + 0.5 - cy
        for x in range(width):
            px = x + 0.5 - cx
            if fill["kind"] == "linear":
                t = (px * dx + py * dy) / span + 0.5
            else:
                t = math.hypot(px / rx, py / ry)
            color = stop_color(stops, t)
            for data, mode in over:
                *top, alpha = data[y * width + x]
                if alpha:
                    mix = alpha / 255
                    if mode != "normal":
                        top = [blend(mode, a, b) for a, b in zip(color, top)]
                    color = tuple(a + (b - a) * mix for a, b in zip(color, top))
            threshold = (BAYER[(y & 3) * 4 + (x & 3)] + 0.5) / 16
            channels = [
                min(255 // step, int(value / step + threshold)) * step
                for value, step in zip(color, (8, 4, 8))
            ]
            out += struct.pack(">H", rgb565(*channels))
    return bytes(out)


def background_fill(fill, overlay=None):
    if not isinstance(fill, dict) or fill.get("kind") not in FILLS:
        raise ValueError("unknown background color fill")
    if fill["kind"] == "solid":
        color = fill.get("color")
        if not isinstance(color, str):
            raise ValueError("supply a background color")
        if overlay is None:
            return struct.pack(">H", parse_color(color)) * (SIZE[0] * SIZE[1])
        from PIL import Image

        return with_overlay(Image.new("RGB", SIZE, rgb888(parse_color(color))), overlay)
    raw = fill.get("stops")
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_STOPS:
        raise ValueError(f"a gradient needs 2–{MAX_STOPS} color stops")
    stops = []
    for stop in raw:
        if not isinstance(stop, dict) or not isinstance(stop.get("color"), str):
            raise ValueError("each color stop needs a color and a position")
        parse_color(stop["color"])  # validates the hex format
        position = number(stop.get("position"), 0, 100, "stop position") / 100
        stops.append((position, tuple(bytes.fromhex(stop["color"].removeprefix("#")))))
    stops.sort(key=lambda stop: stop[0])
    clean = {"kind": fill["kind"], "stops": stops}
    if fill["kind"] == "linear":
        clean["angle"] = number(fill.get("angle", 180), 0, 360, "gradient angle")
    else:
        center = fill.get("center", [50, 50])
        if not isinstance(center, list) or len(center) != 2:
            raise ValueError("radial center needs x and y")
        clean["center"] = [number(value, 0, 100, "radial center") for value in center]
        if fill.get("shape", "ellipse") not in SHAPES:
            raise ValueError("radial shape must be ellipse or circle")
        clean["shape"] = fill.get("shape", "ellipse")
    return gradient_pixels(clean, overlay)


def matte_png(on_black, on_white):
    """The firmware's text and icons alone, with transparency, from one screen drawn on black and on white.

    Each pixel is color × alpha over black and color × alpha + (1 − alpha) over white, so the
    difference gives the alpha and the black frame is the color already multiplied by it.
    """
    from PIL import Image, ImageChops

    black = Image.open(io.BytesIO(base64.b64decode(png_data(on_black)))).convert("RGB")
    white = Image.open(io.BytesIO(base64.b64decode(png_data(on_white)))).convert("RGB")
    seen = ImageChops.subtract(white, black).convert("L")  # how much background shows through
    alpha = ImageChops.invert(seen).point(lambda value: 0 if value < 12 else value)
    layer = Image.merge("RGBa", (*black.split(), alpha)).convert("RGBA")
    png = io.BytesIO()
    layer.save(png, format="PNG")
    return png.getvalue()


def apply_edits(base, edits):
    if not isinstance(edits, dict):
        raise ValueError("expected theme settings")
    colors = edits.get("colors")
    if not isinstance(colors, dict) or set(colors) != set(EDITABLE_COLORS):
        raise ValueError(f"supply the {len(EDITABLE_COLORS)} theme text colors")
    state = edits.get("state")
    if type(state) is not int or not 0 <= state < len(STATES):
        raise ValueError("unknown station state")
    payload = bytearray(base)
    for index, name in enumerate(COLORS):
        if name not in EDITABLE_COLORS:
            continue  # keep the base package's value
        color = colors[name]
        if not isinstance(color, str):
            raise ValueError(f"{name} color must be a hex string")
        struct.pack_into("<H", payload, COLOR_OFFSET + 2 * index, parse_color(color))
    encoded = edits.get("image")
    fill = edits.get("backgroundFill")
    overlay = overlays(edits)
    if fill is not None:
        if edits.get("filters") is not None:
            raise ValueError("photo filters need a photo background")
        if encoded is not None:
            raise ValueError("supply a background color or an image, not both")
        payload[IMAGE_OFFSET:IMAGE_END] = background_fill(fill, overlay)
    elif encoded is not None:
        if not isinstance(encoded, str):
            raise ValueError("invalid image upload")
        data = base64.b64decode(encoded, validate=True)
        if len(data) > MAX_IMAGE:
            raise ValueError("use an image smaller than 8 MiB")
        payload[IMAGE_OFFSET:IMAGE_END] = with_overlay(
            on_black(open_picture(data, "photo"), edits.get("photo"), edits.get("filters")), overlay
        )
    else:  # the firmware's own picture, placed like a photo when it has been moved or resized
        placement = edits.get("photo")
        filters = edits.get("filters")
        moved = placement is not None and placement != STOCK_PLACEMENT
        if moved or filters is not None or overlay is not None:
            stock = decode_pixels(payload[IMAGE_OFFSET:IMAGE_END])
            if moved or filters is not None:
                stock = on_black(stock.convert("RGBA"), placement or STOCK_PLACEMENT, filters)
            payload[IMAGE_OFFSET:IMAGE_END] = with_overlay(stock, overlay)
    return payload, state


def loads(content, name):
    try:
        load_package(content, name)
        return True
    except Exception:
        return False


def unpack_firmware(data, name):
    """Return (firmware bytes, file name) from a dropped file.

    Geeboon ships firmware as a zip holding the .bin and a text note, so a zip
    is opened here and its one firmware file picked out. Anything else is
    passed through unchanged for load_package to judge."""
    if not data.startswith(b"PK\x03\x04"):
        if len(data) > MAX_FIRMWARE:
            raise ValueError("that file is too large to be TC22/HC24 firmware")
        return data, name
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        entries = [
            entry for entry in archive.infolist()
            if not entry.is_dir()
            and not entry.filename.startswith("__MACOSX/")
            and not Path(entry.filename).name.startswith(".")
            and Path(entry.filename).suffix.lower() in (".bin", ".gbn")
        ]
        found = []
        for entry in entries:
            if entry.file_size > MAX_FIRMWARE:
                continue
            with archive.open(entry) as member:
                content = member.read(MAX_FIRMWARE + 1)  # don't trust the size the zip claims
            if len(content) <= MAX_FIRMWARE:
                found.append((content, Path(entry.filename).name))
    except zipfile.BadZipFile:
        raise ValueError(f"{name} is not a readable zip file") from None
    if len(found) > 1:  # only then is it worth checking which ones are really firmware
        found = [(content, inner) for content, inner in found if loads(content, inner)]
    if len(found) == 1:
        return found[0]
    if found:
        raise ValueError(f"{name} holds more than one firmware file. Unzip it and drop the one you want.")
    raise ValueError(f"{name} has no TC22/HC24 firmware inside.")


def cache_dir():
    if sys.platform == "darwin":
        root = Path.home() / "Library/Caches"
    elif sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise OSError("Windows did not provide a Local App Data folder")
        return Path(local_app_data) / "TC22 Firmware Tool" / "Cache"
    else:
        root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return root / "tc22-firmware-tool"


def remembered(name, base, valid, work):
    """Facts about a build found by emulation take seconds and never change for a given file,
    so they are remembered by its SHA-256 in the cache file `name`."""
    import hashlib

    path = cache_dir() / name
    key = hashlib.sha256(base).hexdigest()
    try:
        known = json.loads(path.read_text())
    except (OSError, ValueError):
        known = {}
    if key in known and valid(known[key]):
        return known[key]
    known[key] = answer = work()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(known))
    except OSError:
        pass  # only a speed-up
    return answer


def cached_states(base, layout):
    """Which screens a build draws."""
    def work():
        print("Checking which screens this firmware draws…", flush=True)
        return available_states(base, layout)
    return remembered("screens.json", base,
                      lambda s: isinstance(s, list) and s and all(type(n) is int and 0 <= n < len(STATES) for n in s), work)


def cached_iron(base, layout):
    """Where the build keeps the iron type (None if it couldn't be found)."""
    return remembered("irons.json", base, lambda a: a is None or (type(a) is int and 0x20000000 <= a < 0x20020000),
                      lambda: find_iron(base, layout))


class Firmware:
    """The firmware being customized, and what the preview needs to know about it."""

    def __init__(self, base, version, name):
        self.base, self.version, self.name = base, version, name
        self.layout = locate(base)  # theme edits never move code, so one layout serves every preview
        self.states = cached_states(base, self.layout)
        self.iron = cached_iron(base, self.layout)  # shown as a C245, the usual handle
    def settings(self):
        return {
            "loaded": True,
            "name": self.name,
            "version": self.version,
            "colors": {
                name: "#" + bytes(rgb888(color)).hex()
                for name, color in zip(COLORS, struct.unpack_from("<5H", self.base, COLOR_OFFSET))
                if name in EDITABLE_COLORS
            },
            "states": [STATES[state] for state in self.states],
            "stateIds": self.states,
        }


SEND_UNSUPPORTED = (
    "This system can customize and save a package, but live transfer is supported only on "
    "macOS, Linux, and Windows (see the README)."
)


def send_supported():
    return sys.platform in ("darwin", "win32") or sys.platform.startswith("linux")


def station_status():
    """Whether exactly one Geeboon station in USB update mode is attached. Never writes."""
    if sys.platform == "win32":
        import tc22_windows

        # "manual": File Explorer is the fallback when sending isn't possible.
        try:
            tc22_windows.discover()
        except tc22_windows.NoStation:
            return {"connected": False, "action": "send", "manual": True}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return {
                "connected": False,
                "action": "send",
                "manual": True,
                "problem": f"The station is connected but not ready: {error}",
            }
        return {"connected": True, "action": "send", "manual": True}
    if not send_supported():
        return {
            "connected": False,
            "unsupported": True,
            "action": "unsupported",
            "problem": SEND_UNSUPPORTED,
        }
    import tc22_flash

    try:
        tc22_flash.station_check()
    except ValueError as error:
        if "found 0" in str(error):
            return {"connected": False, "action": "send"}
        if "found" in str(error):
            return {
                "connected": False,
                "action": "send",
                "problem": "More than one Geeboon station is connected. Connect only one.",
            }
        return {
            "connected": False,
            "action": "send",
            "problem": f"The station is connected but not ready: {error}",
        }
    except (OSError, subprocess.SubprocessError) as error:
        return {
            "connected": False,
            "action": "send",
            "problem": f"Could not check for the station: {error}",
        }
    return {"connected": True, "action": "send"}


def flasher_command(flasher, path):
    """The command that runs the flasher with the rights it needs on this system."""
    if sys.platform == "darwin":
        # The flasher stays unprivileged and asks Apple's authopen for the disk, which
        # shows the password dialog; see tc22_flash.authopen for why not sudo.
        return [sys.executable, "-B", str(flasher), "--write", str(path)]
    if sys.platform == "win32":
        # The flasher runs itself again as administrator (the Windows permission prompt).
        return [sys.executable, "-B", str(flasher), "--write", str(path)]
    # Linux: polkit asks for the password (a desktop dialog, or the terminal without one).
    pkexec = shutil.which("pkexec")
    if pkexec is None:
        raise ValueError(f"pkexec (polkit) is not installed. Save the file and run: "
                         f"sudo {sys.executable} {flasher} --write <file>")
    return [pkexec, sys.executable, "-B", str(flasher), "--write", str(path)]


def send_stage(line):
    """Map a line of flasher output to (stage, done, total) for the page, or None."""
    if line.startswith(("Theme package embeds", "Verified GEEBOON-MSD", "Unmounting")):
        return ("station", 0, 0)
    if line.startswith("Waiting for authorization"):
        return ("password", 0, 0)
    match = re.match(r"Validated (\d+) ordered writes", line)
    if match:
        return ("writing", 0, int(match.group(1)))
    match = re.match(r"Write (\d+)/(\d+):", line)
    if match:
        return ("writing", int(match.group(1)), int(match.group(2)))
    return None


def prepare_manual_transfer(package, directory, progress=lambda stage, done, total: None):
    """Windows fallback: stage the package locally and open two File Explorer views to drag between."""
    import tc22_windows

    progress("station", 0, 0)
    try:
        source, root = tc22_windows.prepare_transfer(package, directory)
    except tc22_windows.NoStation:
        return {
            "ok": False,
            "error": (
                "The station isn't connected. Plug it in and wait for USB ON, "
                "then open the transfer folders again."
            ),
        }
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {"ok": False, "error": str(error)}
    return {
        "ok": True,
        "prepared": True,
        "package": str(source),
        "station": str(root),
    }


def send_to_station(package, progress=lambda stage, done, total: None):
    """Write a theme package to the station via tc22_flash.py. Returns a dict describing the outcome.

    progress(stage, done, total) is called as the flasher reports each step."""
    if not send_supported():
        return {"ok": False, "error": SEND_UNSUPPORTED}
    flasher = Path(__file__).with_name("tc22_flash.py")
    with tempfile.TemporaryDirectory(prefix="tc22-send-") as directory:
        path = Path(directory) / "theme.gbn"
        path.write_bytes(package)
        os.chmod(directory, 0o755)  # the elevated flasher may run as another user
        try:
            args = flasher_command(flasher, path)
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        # On Linux polkit asks for the password before the flasher prints anything.
        progress("password" if sys.platform.startswith("linux") else "checking", 0, 0)
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        timer = threading.Timer(600, process.kill)
        timer.start()
        lines = []
        try:
            for line in process.stdout:
                lines.append(line.rstrip())
                stage = send_stage(line)
                if stage:
                    progress(*stage)
            stderr = process.stderr.read()
            process.wait()
        finally:
            timed_out = not timer.is_alive()
            timer.cancel()
        if timed_out:
            return {"ok": False, "error": "Timed out waiting for the password dialog or the station."}
    output = "\n".join(lines).strip()
    result = subprocess.CompletedProcess(args, process.returncode, output, stderr)
    if result.returncode == 0:
        return {"ok": True, "output": output}
    error = result.stderr.strip() or output
    if "authorization was cancelled" in error or (sys.platform.startswith("linux") and result.returncode == 126):
        return {"ok": False, "cancelled": True, "error": "Cancelled. Nothing was sent."}
    if sys.platform.startswith("linux") and result.returncode == 127 and "tc22_flash" not in error:
        return {"ok": False, "error": "Couldn't get administrator rights (no polkit password prompt was available)."}
    error = (error.splitlines() or ["unknown error"])[-1]
    error = re.sub(r"^tc22_flash\.py: ", "", error)
    if "found 0" in error:
        error = "the station isn't connected. Plug it in and wait for USB ON, then send again."
    elif sys.platform == "darwin" and "Operation not permitted" in error and "/dev/rdisk" in error:
        # Privacy protection refuses the removable disk unless the app the editor runs
        # in has Full Disk Access: the Unofficial TC22 Firmware Tool app, or Terminal for the launcher.
        app = "Unofficial TC22 Firmware Tool" if os.environ.get("__CFBundleIdentifier") == "io.github.dfrysinger.tc22-firmware-tool" else "Terminal"
        return {"ok": False, "permission": True, "error": (
            f"macOS blocked access to the station. Nothing was sent. In System Settings → "
            f"Privacy & Security → Full Disk Access, turn on {app}, then quit and reopen {app} "
            f"and send again.")}
    return {"ok": False, "error": error}


def serve(firmware, port, open_browser=True, wrapper_token=None):
    from PIL import Image
    from unicorn import UcError

    template = Path(__file__).with_suffix(".html").read_bytes().replace(b"{{version}}", VERSION.encode())
    favicon_path = Path(__file__).with_name("icons") / "tc22-firmware-tool.ico"
    favicon = favicon_path.read_bytes() if favicon_path.is_file() else None
    # The station pictures framing the preview: plain, and with its cable while one is plugged in;
    # the knob in three layers (base, the tick that turns, the shine over it); the knob's hint icon.
    pictures = {
        f"/{name.removeprefix('tc22_').replace('_', '-')}": path.read_bytes()
        for name in ("tc22_station.webp", "tc22_station_cord.webp", "tc22_knob_base.webp",
                     "tc22_knob_tick.webp", "tc22_knob_shine.webp", "tc22_surprise.webp")
        if (path := Path(__file__).with_name(name)).is_file()
    }
    # The emulator isn't safe to run on two threads at once, and the browser asks for
    # several screens in a row.
    render_lock = threading.Lock()
    windows_transfer_directory = None
    if sys.platform == "win32":
        import tc22_windows

        windows_transfer_directory = tc22_windows.new_staging_path()
    current = {
        "firmware": firmware,
        "windows_transfer_directory": windows_transfer_directory,
    }
    # The send in progress, if any. A send can wait minutes on the password dialog,
    # so it runs in the background and the page polls GET /send for its stage.
    sending = {"running": False, "stage": None, "done": 0, "total": 0, "result": None}
    send_lock = threading.Lock()

    def run_send(package, manual):
        def progress(stage, done, total):
            sending.update(stage=stage, done=done, total=total)

        try:
            if manual:
                result = prepare_manual_transfer(
                    package, current["windows_transfer_directory"], progress
                )
            else:
                result = send_to_station(package, progress)
        except Exception as error:  # report, never leave the page waiting
            result = {"ok": False, "error": f"unexpected error: {error}"}
        print("Send:", "ok" if result["ok"] else result["error"], flush=True)
        for line in (result.get("output") or "").splitlines():
            print("  " + line, flush=True)
        sending.update(result=result, running=False)

    class Editor(BaseHTTPRequestHandler):
        def reply(self, status, content_type, data):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if wrapper_token:
                self.send_header("X-TC22-Wrapper-Token", wrapper_token)
            self.end_headers()
            self.wfile.write(data)

        def valid_host(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.valid_host():
                self.send_error(403)
            elif self.path == "/":
                self.reply(200, "text/html; charset=utf-8", template)
            elif self.path == "/favicon.ico" and favicon:
                self.reply(200, "image/x-icon", favicon)
            elif self.path in pictures:
                self.reply(200, "image/webp", pictures[self.path])
            elif self.path == "/background.png" and current["firmware"]:
                pixels = current["firmware"].base[IMAGE_OFFSET:IMAGE_END]
                self.reply(200, "image/png", base64.b64decode(png_data(pixels)))
            elif self.path == "/settings":
                loaded = current["firmware"]
                settings = loaded.settings() if loaded else {"loaded": False}
                self.reply(200, "application/json", json.dumps(settings).encode())
            elif self.path == "/station":
                self.reply(200, "application/json", json.dumps(station_status()).encode())
            elif self.path == "/send":
                self.reply(200, "application/json", json.dumps(sending).encode())
            else:
                self.send_error(404)

        def do_POST(self):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if not self.valid_host() or self.headers.get("Origin") not in (None, origin):
                self.send_error(403)
                return
            if self.path not in ("/load", "/preview", "/backdrop", "/export", "/send", "/prepare"):
                self.send_error(404)
                return
            expected = "application/octet-stream" if self.path == "/load" else "application/json"
            if self.headers.get_content_type() != expected:
                self.send_error(415)
                return
            send_reserved = False
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.path == "/load":
                    if not 0 < length <= MAX_UPLOAD:
                        raise ValueError("that file is empty or too large to be TC22/HC24 firmware")
                    data, name = unpack_firmware(
                        self.rfile.read(length), Path(unquote(self.headers.get("X-Filename", ""))).name
                    )
                    base, version = load_package(data, name)
                    current["firmware"] = Firmware(base, version, name)
                    self.reply(200, "application/json", json.dumps(current["firmware"].settings()).encode())
                    return
                loaded = current["firmware"]
                if loaded is None:
                    raise ValueError("choose a firmware file first")
                if not 0 < length <= MAX_REQUEST:
                    raise ValueError("upload is empty or exceeds 8 MiB")
                if self.path == "/prepare" and sys.platform != "win32":
                    raise ValueError("the File Explorer transfer is only for Windows")
                if self.path in ("/send", "/prepare"):
                    with send_lock:
                        if sending["running"]:
                            raise ValueError("a send is already in progress")
                        sending.update(
                            running=True, stage="checking", done=0, total=0
                        )
                    send_reserved = True
                    if self.path == "/prepare":
                        import tc22_windows

                        tc22_windows.clear_staged_package(
                            current["windows_transfer_directory"]
                        )
                edits = json.loads(self.rfile.read(length))
                matte = isinstance(edits, dict) and edits.pop("matte", False) is True and self.path == "/preview"
                payload, state = apply_edits(loaded.base, edits)
                if state not in loaded.states:
                    raise ValueError("this firmware has no such screen")
                if self.path == "/backdrop":  # the background as the station will show it, for the readability check
                    self.reply(200, "image/png", base64.b64decode(png_data(payload[IMAGE_OFFSET:IMAGE_END])))
                elif self.path == "/export":
                    self.reply(200, "application/octet-stream", make_gbn(payload))
                elif self.path in ("/send", "/prepare"):
                    package = make_gbn(payload)
                    previous_result = sending["result"]
                    sending["result"] = None
                    try:
                        threading.Thread(
                            target=run_send, args=(package, self.path == "/prepare"), daemon=True
                        ).start()
                    except RuntimeError as error:
                        sending["result"] = previous_result
                        raise ValueError(f"could not start the transfer: {error}") from error
                    send_reserved = False
                    self.reply(200, "application/json", json.dumps({"started": True}).encode())
                else:
                    with render_lock:
                        frame = render(payload, state, 300, 320, loaded.layout, iron=loaded.iron)
                        if matte:  # the same screen on white too, to tell the text and icons from the background
                            edits["backgroundFill"] = {"kind": "solid", "color": "#ffffff"}
                            on_white = render(apply_edits(loaded.base, edits)[0], state, 300, 320, loaded.layout, iron=loaded.iron)
                    if matte:
                        png = matte_png(frame, on_white)
                    else:
                        png = base64.b64decode(png_data(frame))
                    self.reply(200, "image/png", png)
            except (BrokenPipeError, ConnectionResetError):
                return
            except (ValueError, OSError, argparse.ArgumentTypeError, Image.DecompressionBombError, UcError) as error:
                self.reply(400, "text/plain; charset=utf-8", str(error).encode())
            finally:
                if send_reserved:
                    sending.update(running=False, stage=None)

    try:
        # Threaded: a browser or web view may hold an idle connection open, which would
        # otherwise stall every other request until it times out.
        with EditorHTTPServer(("127.0.0.1", port), Editor) as server:
            url = f"http://127.0.0.1:{server.server_port}/"
            print(f"Open {url} — Ctrl+C to stop", flush=True)
            if open_browser:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        if windows_transfer_directory is not None:
            tc22_windows.cleanup_staging_directory(windows_transfer_directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, nargs="?",
                        help="stock TC22/HC24 BIN or GBN; omit to choose one in the browser")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="don't open the editor in a browser")
    parser.add_argument("--wrapper-token", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        firmware = None
        if args.package:
            _, base, version = supported_package(args.package)
            firmware = Firmware(base, version, args.package.name)
        serve(
            firmware,
            args.port,
            open_browser=not args.no_browser,
            wrapper_token=args.wrapper_token,
        )
    except ImportError:
        parser.exit(1, "Install the editor dependencies: python3 -m pip install unicorn Pillow\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
