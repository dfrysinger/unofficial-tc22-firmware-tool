#!/usr/bin/env python3
"""Check the theme gallery: every file in themes/ is a share image made by the editor.

Runs on each pull request that touches themes/ (see .github/workflows/themes.yml), so a
maintainer only has to judge how a theme looks. A share image passes when it is:

- a PNG of at most 4 MiB, named like "My theme.png" (letters, digits, spaces and . _ ( ) ' -);
- 1200 x 1000 pixels, the size of the editor's share image;
- made of ordinary picture chunks plus exactly one "tc22theme" text chunk, so it carries
  nothing besides the picture and the theme (no camera data, no other text);
- holding a tc22-theme version 1 file whose pictures, if any, are real images within the
  editor's limits.

The editor applies the same name and size limits when it shows the gallery.

Usage: python check_themes.py [folder]   (default: themes/ next to this file)
"""

import base64
import binascii
import io
import json
import re
import struct
import sys
import warnings
import zlib
from pathlib import Path

MAX_BYTES = 4 * 1024 * 1024
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()'-]{0,79}\.png")
SIZE = (1200, 1000)
KEYWORD = b"tc22theme"
SIGNATURE = b"\x89PNG\r\n\x1a\n"
PICTURE_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"sRGB", b"gAMA", b"cHRM", b"iCCP", b"pHYs", b"tRNS"}
PICTURE_LIMITS = {"photo": 12 * 1024 * 1024, "overlay": 3 * 1024 * 1024}  # base64 characters, as the editor
ALLOWED_FILES = {"README.md"}


def chunks(data):
    """The PNG's chunks as (type, body); raises ValueError if it isn't a well-formed PNG."""
    if not data.startswith(SIGNATURE):
        raise ValueError("not a PNG file")
    at, found = len(SIGNATURE), []
    while True:
        if at + 12 > len(data):
            raise ValueError("the PNG is cut short")
        (length,) = struct.unpack(">I", data[at:at + 4])
        kind, body = data[at + 4:at + 8], data[at + 8:at + 8 + length]
        if len(body) != length or at + 12 + length > len(data):
            raise ValueError("the PNG is cut short")
        (crc,) = struct.unpack(">I", data[at + 8 + length:at + 12 + length])
        if zlib.crc32(kind + body) != crc:
            raise ValueError(f"the PNG's {kind.decode('latin-1')!r} chunk is damaged")
        found.append((kind, body))
        at += 12 + length
        if kind == b"IEND":
            break
    if at != len(data):
        raise ValueError("there is extra data after the end of the PNG")
    return found


def theme_text(body):
    """The text of an iTXt chunk with the tc22theme keyword, or None for any other keyword."""
    keyword, _, rest = body.partition(b"\0")
    if keyword != KEYWORD:
        return None
    if rest[:2] != b"\0\0":
        raise ValueError("the theme inside is compressed; share images from the editor aren't")
    language, _, rest = rest[2:].partition(b"\0")
    translated, _, text = rest.partition(b"\0")
    if language or translated:
        raise ValueError("the theme text has extra fields")
    return text.decode("utf-8")


def check_picture(slot, value):
    if value is None:
        return
    if not isinstance(value, dict) or not isinstance(value.get("data"), str):
        raise ValueError(f"the theme's {slot} picture isn't in the editor's format")
    data = value["data"]
    if len(data) > PICTURE_LIMITS[slot]:
        raise ValueError(f"the theme's {slot} picture is larger than the editor accepts")
    try:
        raw = base64.b64decode(data, validate=True)
    except binascii.Error:
        raise ValueError(f"the theme's {slot} picture isn't valid base64") from None
    from PIL import Image

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as picture:
                picture.verify()
    except Exception:
        raise ValueError(f"the theme's {slot} picture isn't an image") from None


def check_share_image(path):
    """Raise ValueError saying what is wrong with one gallery file."""
    if not NAME.fullmatch(path.name):
        raise ValueError("name it after the theme using letters, digits, spaces and . _ ( ) ' - only, ending in .png")
    data = path.read_bytes()
    if len(data) > MAX_BYTES:
        raise ValueError(f"it is {len(data) / 1048576:.1f} MiB; the gallery takes up to 4 MiB")
    found = chunks(data)
    if found[0][0] != b"IHDR" or struct.unpack(">II", found[0][1][:8]) != SIZE:
        raise ValueError("it isn't 1200 x 1000; use the picture from Share image as it is")
    texts = []
    for kind, body in found:
        if kind == b"iTXt" and (text := theme_text(body)) is not None:
            texts.append(text)
        elif kind not in PICTURE_CHUNKS:
            raise ValueError(f"it carries a {kind.decode('latin-1')!r} chunk; only the picture and the theme are allowed")
    if len(texts) != 1:
        raise ValueError("it has no theme inside; use the picture from Share image, not a screenshot or an edited copy")
    try:
        theme = json.loads(texts[0])
    except ValueError:
        raise ValueError("the theme inside isn't readable") from None
    if not isinstance(theme, dict) or theme.get("format") != "tc22-theme" or theme.get("version") != 1:
        raise ValueError("the theme inside isn't a tc22-theme version 1 file")
    name = theme.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise ValueError("the theme inside has no name")
    pictures = theme.get("pictures") or {}
    if not isinstance(pictures, dict) or set(pictures) - set(PICTURE_LIMITS):
        raise ValueError("the theme's pictures aren't in the editor's format")
    for slot in PICTURE_LIMITS:
        check_picture(slot, pictures.get(slot))
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as picture:
            picture.load()
    except Exception:
        raise ValueError("the picture itself doesn't decode") from None


def check_folder(folder):
    """[(file name, problem)] for every file in the folder that doesn't belong."""
    problems = []
    for path in sorted(folder.iterdir(), key=lambda path: path.name):
        if path.name in ALLOWED_FILES:
            continue
        if not path.is_file() or path.is_symlink():
            problems.append((path.name, "only share images (.png files) go in this folder"))
            continue
        try:
            check_share_image(path)
        except ValueError as error:
            problems.append((path.name, str(error)))
    return problems


def main(argv):
    folder = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent / "themes"
    if not folder.is_dir():
        print(f"{folder}: no such folder")
        return 1
    problems = check_folder(folder)
    for name, problem in problems:
        print(f"::error file=themes/{name}::{name}: {problem}")
    count = sum(1 for path in folder.iterdir() if path.suffix.lower() == ".png")
    print(f"{count} theme(s) checked, {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
