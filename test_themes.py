import base64
import contextlib
import io
import json
import re
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from PIL import Image

import check_themes


def png(size=(1200, 1000), color=(20, 30, 40)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def with_chunks(data, *extra):
    end = data.rindex(b"IEND") - 4
    return data[:end] + b"".join(extra) + data[end:]


def theme_chunk(theme, keyword=b"tc22theme", compressed=b"\0"):
    return chunk(b"iTXt", keyword + b"\0" + compressed + b"\0\0\0" + json.dumps(theme).encode())


def theme(**changes):
    value = {"format": "tc22-theme", "version": 1, "name": "Neon Night", "colors": {"work": "#ffffff"},
             "pictures": {"photo": None, "overlay": None}}
    value.update(changes)
    return value


class ShareImageCheck(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def write(self, data, name="Neon Night.png"):
        path = self.folder / name
        path.write_bytes(data)
        return path

    def problem(self, data, name="Neon Night.png"):
        try:
            check_themes.check_share_image(self.write(data, name))
        except ValueError as error:
            return str(error)
        return None

    def test_a_share_image_passes(self):
        self.assertIsNone(self.problem(with_chunks(png(), theme_chunk(theme()))))

    def test_a_share_image_with_a_photo_passes(self):
        photo = base64.b64encode(png((40, 30))).decode()
        data = with_chunks(png(), chunk(b"sRGB", b"\0"), theme_chunk(theme(pictures={"photo": {"data": photo, "name": "a.png", "type": "image/png"}, "overlay": None})))
        self.assertIsNone(self.problem(data))

    def test_a_plain_picture_is_refused(self):
        self.assertIn("no theme inside", self.problem(png()))

    def test_two_themes_are_refused(self):
        self.assertIn("no theme inside", self.problem(with_chunks(png(), theme_chunk(theme()), theme_chunk(theme()))))

    def test_other_text_and_camera_data_are_refused(self):
        for kind in (b"tEXt", b"zTXt", b"eXIf"):
            with self.subTest(kind=kind):
                self.assertIn("chunk", self.problem(with_chunks(png(), chunk(kind, b"Author\0me"), theme_chunk(theme()))))
        other = chunk(b"iTXt", b"Comment\0\0\0\0\0hello")
        self.assertIn("chunk", self.problem(with_chunks(png(), other, theme_chunk(theme()))))

    def test_wrong_size_is_refused(self):
        self.assertIn("1200 x 1000", self.problem(with_chunks(png((600, 500)), theme_chunk(theme()))))

    def test_names_are_limited(self):
        data = with_chunks(png(), theme_chunk(theme()))
        for name in ("../x.png", "-x.png", "x.PNG.exe", "naïve.png", ".png", "a" * 81 + ".png"):
            with self.subTest(name=name):
                self.assertFalse(check_themes.NAME.fullmatch(name))
        self.assertIsNone(self.problem(data, "Rock 'n' roll (v2)_x-1.png"))

    def test_too_large_is_refused(self):
        data = with_chunks(png(), chunk(b"IDAT", b"\0" * (check_themes.MAX_BYTES)), theme_chunk(theme()))
        self.assertIn("4 MiB", self.problem(data))

    def test_damage_and_trailing_data_are_refused(self):
        good = with_chunks(png(), theme_chunk(theme()))
        self.assertIn("extra data", self.problem(good + b"hidden"))
        broken = bytearray(good)
        broken[40] ^= 0xFF
        self.assertIn("damaged", self.problem(bytes(broken)))
        self.assertIn("not a PNG", self.problem(b"GIF89a" + good[6:]))

    def test_the_theme_inside_is_checked(self):
        self.assertIn("version 1", self.problem(with_chunks(png(), theme_chunk(theme(format="other")))))
        self.assertIn("no name", self.problem(with_chunks(png(), theme_chunk(theme(name="  ")))))
        self.assertIn("compressed", self.problem(with_chunks(png(), theme_chunk(theme(), compressed=b"\1"))))
        bad = theme(pictures={"photo": {"data": base64.b64encode(b"not an image").decode()}, "overlay": None})
        self.assertIn("isn't an image", self.problem(with_chunks(png(), theme_chunk(bad))))
        extra = theme(pictures={"script": None})
        self.assertIn("format", self.problem(with_chunks(png(), theme_chunk(extra))))

    def test_folder_check(self):
        self.write(with_chunks(png(), theme_chunk(theme())))
        self.write(png(), "Plain.png")
        (self.folder / "README.md").write_text("hi")
        (self.folder / "notes.txt").write_text("hi")
        names = [name for name, _ in check_themes.check_folder(self.folder)]
        self.assertEqual(names, ["Plain.png", "notes.txt"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check_themes.main(["x", str(self.folder)]), 1)
        (self.folder / "Plain.png").unlink()
        (self.folder / "notes.txt").unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check_themes.main(["x", str(self.folder)]), 0)

    def test_the_repository_gallery_passes(self):
        folder = Path(__file__).resolve().parent / "themes"
        if folder.is_dir():
            self.assertEqual(check_themes.check_folder(folder), [])

    def test_every_built_in_theme_is_in_the_gallery(self):
        # The editor's built-in themes can be changed or deleted, and the gallery is how to get one
        # back, so each must be in themes/ with the same text colors.
        root = Path(__file__).resolve().parent
        html = (root / "tc22_editor.html").read_text(encoding="utf-8")
        block = html[html.index("const THEME_PRESETS = ["):html.index('["Stock", {}')]
        built_in = re.findall(r'\["([^"]+)", \{colors: \{work: "(#[0-9a-f]{6})"', block)
        self.assertGreaterEqual(len(built_in), 7)
        for name, work in built_in:
            with self.subTest(name=name):
                data = (root / "themes" / f"{name}.png").read_bytes()
                texts = [check_themes.theme_text(body) for kind, body in check_themes.chunks(data) if kind == b"iTXt"]
                theme = json.loads(next(text for text in texts if text))
                self.assertEqual(theme["name"], name)
                self.assertEqual(theme["colors"]["work"], work)


if __name__ == "__main__":
    unittest.main()
