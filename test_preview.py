import struct
import unittest

import tc22_preview as preview

FLASH = preview.FLASH


def synthetic_firmware():
    """A blank image holding only the instruction patterns the address search looks for."""
    fw = bytearray(0x5A200)

    def put(offset, *halfwords):
        struct.pack_into(f"<{len(halfwords)}H", fw, offset, *halfwords)

    def word(offset, value):
        struct.pack_into("<I", fw, offset, value)

    # LCD window routine opening.
    fw[0x100:0x10C] = bytes.fromhex("f0b5044681b00d4616461f46")
    # Screen-drawing routine: push; ldr.w r5,=display; ...; then the fault and buzzer reads.
    put(0x1000, 0xB530, 0xF8DF, 0x50FC, 0x7828, 0x2800, 0xB093, 0xD054,
        0x2100, 0x80E9, 0x23F0, 0xF44F, 0x72A0, 0x2000)
    put(0x1040, 0x4830, 0x7800, 0x7969)          # ldr r0,=fault; ldrb r0,[r0]; ldrb r1,[r5,#5]
    put(0x1060, 0x4A29, 0x7BD3, 0xF013, 0x0F0F)  # ldr r2,=settings; ldrb r3,[r2,#15]; tst.w r3,#15
    word(0x1100, 0x20001840)
    word(0x1104, 0x200010D2)
    word(0x1108, 0x20000008)
    # Power bar: push; ldr.w r4,=power; ldr.w r5,=k; ldr r0,[r4]; rsb r0,r0,#1000.
    put(0x2000, 0xB570, 0xF8DF, 0x40FC, 0xF8DF, 0x50FC, 0x6820, 0xF5C0, 0x707A)
    word(0x2100, 0x200010F4)
    word(0x2104, 0x51EB851F)
    # Language selector: ldr.w r2,=settings; ldrb r2,[r2,#18]; cbz; cmp r2,#1; bne; mov r0,r1; bx lr.
    put(0x3000, 0xF8DF, 0x20FC, 0x7C92, 0xB12A, 0x2A01, 0xD101, 0x4608, 0x4770)
    word(0x3100, 0x20000430)
    return fw


class LocateTests(unittest.TestCase):
    def test_finds_every_input_from_instruction_patterns(self):
        found = preview.locate(synthetic_firmware())
        self.assertEqual(found.draw, FLASH + 0x1000)
        self.assertEqual(found.window, FLASH + 0x100)
        self.assertEqual(found.display, 0x20001840)
        self.assertEqual(found.fault, 0x200010D2)
        self.assertEqual(found.status, 0x200010D3)
        self.assertEqual(found.power, 0x200010F4)
        self.assertEqual(found.buzzer, 0x20000017)
        self.assertEqual(found.language, 0x20000442)

    def test_same_file_gives_same_layout(self):
        self.assertEqual(preview.locate(synthetic_firmware()), preview.locate(bytes(synthetic_firmware())))

    def test_missing_pattern_is_refused(self):
        with self.assertRaisesRegex(ValueError, "0 candidates for the screen-drawing routine"):
            preview.locate(bytes(0x5A200))

    def test_ambiguous_pattern_is_refused(self):
        fw = synthetic_firmware()
        fw[0x4000:0x4200] = fw[0x1000:0x1200]  # a second copy of the drawing routine and its literals
        with self.assertRaisesRegex(ValueError, "2 candidates for the screen-drawing routine"):
            preview.locate(fw)

    def test_language_is_optional(self):
        fw = synthetic_firmware()
        fw[0x3000:0x3010] = bytes(16)
        self.assertIsNone(preview.locate(fw).language)


if __name__ == "__main__":
    unittest.main()


class IronTests(unittest.TestCase):
    """find_iron takes only the candidate that changes the iron's name and handle, nothing else."""

    def run_with(self, effects):
        from unittest.mock import patch
        width, height = preview.SIZE
        blank = bytes(width * height * 2)

        def fake_render(firmware, state, temperature, target, layout=None, *, iron=None, **_):
            frame = bytearray(blank)
            for x, y in effects.get(iron, ()):
                frame[(y * width + x) * 2] = 0xFF
            return bytes(frame)

        layout = preview.Layout(draw=0, window=0, display=0x20001840, fault=0, power=0, buzzer=0, language=None)
        with patch.object(preview, "render", fake_render):
            return preview.find_iron(b"", layout)

    def test_takes_the_byte_that_changes_the_iron_corner_only(self):
        self.assertEqual(self.run_with({0x20001840 - 0x64: [(300, 10), (300, 200)]}), 0x20001840 - 0x64)

    def test_refuses_a_byte_that_changes_anything_else(self):
        self.assertIsNone(self.run_with({0x20001840 - 0x60: [(300, 10), (100, 200)]}))

    def test_refuses_a_byte_that_changes_nothing_in_the_corner(self):
        self.assertIsNone(self.run_with({0x20001840 - 0x60: [(300, 200)]}))
