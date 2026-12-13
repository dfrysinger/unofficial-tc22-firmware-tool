#!/usr/bin/env python3
"""Build an interactive HTML preview using the station firmware's own display renderer."""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import io
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from tc22_theme import COLOR_OFFSET, IMAGE_END, IMAGE_OFFSET, SIZE, parse_base, rgb888

FLASH = 0x0800C000
LCD_GPIO_DATA = 0x40011010  # LCD data port; same board in every known build
STATES = ("Work", "Sleep", "Shutdown", "Scalding", "No tool", "Error")
# States drawn by the fault screen instead of the heating screen, with the fault
# code the firmware reads from its fault byte. Codes seen: 1 no tool,
# 2 voltage error, 4 over-current, 8 open circuit.
FAULTS = {4: 1, 5: 4}
# The iron the station reports, which picks the handle name and picture at the screen's right.
IRONS = ("T12", "C245", "C210", "C470", "C115")
IRON = IRONS.index("C245")  # the handle most stations ship with
POWER = {0: 1000, 1: 50}  # sample heater power in tenths of a percent: Work 100%, Sleep 5%


@dataclass(frozen=True)
class Layout:
    """Where one firmware build keeps the renderer and the inputs it reads."""

    draw: int       # routine that draws the whole screen
    window: int     # routine that opens an LCD drawing window (x0, y0, x1, y1 in r0-r3)
    display: int    # display block: +0 redraw flag, +12 colour-table pointer
    fault: int      # fault code byte; the next byte is the heating status
    power: int      # heater power, int32 tenths of a percent
    buzzer: int     # buzzer setting byte; a non-zero low nibble shows sound on
    language: int | None  # language byte, where the build has one (1 = English)

    # Inputs found at fixed distances from the fault byte or display block in
    # every known build. Each is confirmed by a test render in verify_layout.
    @property
    def status(self):
        return self.fault + 1

    @property
    def temperature(self):
        return self.fault + 0x1E  # float, °C

    @property
    def wattage(self):
        return self.fault - 0x90  # uint16 shown at top left, e.g. "320W"

    @property
    def tool(self):
        return self.display - 0x4C  # pointer to the active tool's settings


def _halfwords(buf):
    return struct.unpack(f"<{len(buf) // 2}H", buf[:len(buf) // 2 * 2])


def _literal(firmware, offset):
    """Decode a PC-relative LDR at file offset; return (register, value, size) or None."""
    hw = firmware[offset] | firmware[offset + 1] << 8
    pc = (FLASH + offset + 4) & ~3
    if hw >> 11 == 0b01001:  # LDR (literal), 16-bit
        address = pc + (hw & 0xFF) * 4
        register, size = (hw >> 8) & 7, 2
    elif hw & 0xFF7F == 0xF85F:  # LDR.W (literal)
        hw2 = firmware[offset + 2] | firmware[offset + 3] << 8
        address = pc + (hw2 & 0xFFF) * (1 if hw & 0x80 else -1)
        register, size = hw2 >> 12, 4
    else:
        return None
    at = address - FLASH
    if not 0 <= at <= len(firmware) - 4:
        return None
    return register, struct.unpack_from("<I", firmware, at)[0], size


def _unique(name, hits):
    if len(hits) != 1:
        raise ValueError(f"cannot preview this firmware: found {len(hits)} candidates for the {name}")
    return hits[0]


def _find_draw(firmware, hw):
    # push {r4,r5,lr}; ldr r5,=display; ldrb r0,[r5]; cmp r0,#0; sub sp,#n; beq;
    # movs r1,#0; strh r1,[r5,#6]; movs r3,#240; mov.w r2,#320; movs r0,#0
    hits = []
    for i, word in enumerate(hw):
        if word != 0xB530:
            continue
        lit = _literal(firmware, 2 * i + 2)
        if not lit or lit[0] != 5 or lit[2] != 4:
            continue
        rest = hw[i + 3:i + 13]
        if (len(rest) == 10 and rest[0:2] == (0x7828, 0x2800) and rest[2] & 0xFF80 == 0xB080
                and rest[3] & 0xFF00 == 0xD000
                and rest[4:10] == (0x2100, 0x80E9, 0x23F0, 0xF44F, 0x72A0, 0x2000)):
            hits.append((FLASH + 2 * i, lit[1], 2 * i))
    return _unique("screen-drawing routine", hits)


def _find_fault(firmware, draw_offset):
    # ldr r0,=fault; ldrb r0,[r0]; ldrb r1,[r5,#5]  (compare with the cached fault)
    hits = []
    for offset in range(draw_offset, draw_offset + 0x200, 2):
        lit = _literal(firmware, offset)
        if lit and lit[0] == 0:
            after = firmware[offset + lit[2]:offset + lit[2] + 4]
            if after == bytes.fromhex("0078 6979".replace(" ", "")):
                hits.append(lit[1])
    return _unique("fault byte", hits)


def _find_buzzer(firmware, draw_offset):
    # ldr rB,=settings; ... ldrb rX,[rB,#n]; ... tst.w rX,#15  (speaker icon choice)
    hits = []
    for offset in range(draw_offset, draw_offset + 0x200, 2):
        lit = _literal(firmware, offset)
        if not lit:
            continue
        base_reg, base = lit[0], lit[1]
        for k in range(offset + lit[2], offset + lit[2] + 8, 2):
            hw = firmware[k] | firmware[k + 1] << 8
            if hw >> 11 == 0b01111 and (hw >> 3) & 7 == base_reg:  # LDRB rX,[rB,#imm]
                reg, imm = hw & 7, (hw >> 6) & 31
                for j in range(k + 2, k + 14, 2):
                    if firmware[j:j + 4] == bytes((0x10 | reg, 0xF0, 0x0F, 0x0F)):  # TST.W rX,#15
                        hits.append(base + imm)
                break
    return _unique("buzzer setting", sorted(set(hits)))


def _find_power(firmware, hw):
    # push {r4,r5,r6,lr}; ldr.w r4,=power; ldr.w r5,=k; ldr r0,[r4]; rsb r0,r0,#1000
    hits = []
    for i, word in enumerate(hw):
        if word != 0xB570:
            continue
        lit = _literal(firmware, 2 * i + 2)
        if (lit and lit[0] == 4 and lit[2] == 4 and _literal(firmware, 2 * i + 6)
                and firmware[2 * i + 10:2 * i + 16] == bytes.fromhex("2068c0f57a70")):
            hits.append(lit[1])
    return _unique("heater power", hits)


def _find_window(firmware):
    # LCD window routine: identical opening bytes in every known build.
    sig = bytes.fromhex("f0b5044681b00d4616461f46")
    hits, i = [], firmware.find(sig)
    while i >= 0:
        if i % 2 == 0:
            hits.append(FLASH + i)
        i = firmware.find(sig, i + 1)
    return _unique("LCD window routine", hits)


def _find_language(firmware, hw):
    # Picks between two strings: ldr.w r2,=settings; ldrb r2,[r2,#n]; cbz r2; cmp r2,#1;
    # bne; mov r0,r1 (second string, English); bx lr
    hits = []
    for i in range(len(hw) - 8):
        lit = _literal(firmware, 2 * i)
        if not lit or lit[0] != 2 or lit[2] != 4:
            continue
        a, b, c, d, e, f = hw[i + 2:i + 8]
        if (a & 0xF83F == 0x7812 and b & 0xFD07 == 0xB102 and c == 0x2A01
                and d & 0xFF00 == 0xD100 and e == 0x4608 and f == 0x4770):
            hits.append(lit[1] + ((a >> 6) & 31))
    return hits[0] if len(set(hits)) == 1 else None


@lru_cache(maxsize=8)
def _locate(firmware):
    hw = _halfwords(firmware)
    draw, display, draw_offset = _find_draw(firmware, hw)
    return Layout(
        draw=draw, window=_find_window(firmware), display=display,
        fault=_find_fault(firmware, draw_offset), power=_find_power(firmware, hw),
        buzzer=_find_buzzer(firmware, draw_offset), language=_find_language(firmware, hw),
    )


def locate(firmware):
    """Find the renderer and its inputs in a firmware image by instruction patterns.

    Deterministic: the same file always gives the same layout. Raises ValueError
    if any pattern is missing or ambiguous rather than guessing.
    """
    return _locate(bytes(firmware))


def verify_layout(firmware, layout=None):
    """Confirm each located input really drives the screen, by changing it and re-rendering.

    Every screen must render completely, and each input must change the picture
    when changed. Raises ValueError naming the first input that has no effect.
    """
    layout = layout or locate(firmware)
    work = render(firmware, 0, 300, 320, layout)
    checks = {
        "heating status": render(firmware, 1, 300, 320, layout),
        "fault code": render(firmware, 5, 300, 320, layout),
        "tip temperature": render(firmware, 0, 188, 320, layout),
        "set temperature": render(firmware, 0, 300, 250, layout, wattage=320),
        "wattage": render(firmware, 0, 300, 320, layout, wattage=150),
        "heater power": render(firmware, 0, 300, 320, layout, power=300),
        "buzzer setting": render(firmware, 0, 300, 320, layout, sound=False),
    }
    # The theme's background image and work colour must be what the screen shows.
    themed = bytearray(firmware)
    themed[IMAGE_OFFSET:IMAGE_END] = b"\x1f\xf8" * (SIZE[0] * SIZE[1])  # magenta, little-endian RGB565
    struct.pack_into("<H", themed, COLOR_OFFSET, 0x07E0)  # work colour: green
    themed = bytes(themed)
    checks["theme background"] = checks["theme work colour"] = render(themed, 0, 300, 320, layout)
    for name, frame in checks.items():
        if frame == work:
            raise ValueError(f"cannot preview this firmware: changing the {name} did not change the screen")
    if checks["theme background"].count(b"\xf8\x1f") < SIZE[0] * SIZE[1] // 2:
        raise ValueError("cannot preview this firmware: it does not draw the theme background from the theme file")
    for state in range(2, len(STATES)):
        render(firmware, state, 300, 320, layout)
    return layout


def find_iron(firmware, layout=None):
    """Find the byte that says which iron is plugged in, or None.

    Builds keep it just below the display block, at different distances. Each
    candidate is tried by rendering: the right one changes only the iron's name
    in the top-right corner and the handle drawn down the right edge. Nothing is
    guessed: if no candidate behaves that way the screen keeps its default.
    """
    layout = layout or locate(firmware)
    base = render(firmware, 0, 300, 320, layout)
    width = SIZE[0]

    def left(frame):  # everything left of the iron's name and handle
        return b"".join(frame[y * width * 2:(y * width + 250) * 2] for y in range(SIZE[1]))

    for distance in (0x60, 0x64):
        address = layout.display - distance
        try:
            frame = render(firmware, 0, 300, 320, layout, iron=address)
        except ValueError:
            continue
        corner = b"".join(frame[(y * width + 250) * 2:(y + 1) * width * 2] for y in range(26))
        base_corner = b"".join(base[(y * width + 250) * 2:(y + 1) * width * 2] for y in range(26))
        if corner != base_corner and left(frame) == left(base):
            return address
    return None


def available_states(firmware, layout=None):
    """Return the indexes of STATES this build draws.

    Heating statuses a build does not have (Scalding before 1.28) draw the same
    screen as a status value no build uses.
    """
    layout = layout or locate(firmware)
    unused = render(firmware, 15, 300, 320, layout)
    return [state for state in range(len(STATES))
            if state in FAULTS or render(firmware, state, 300, 320, layout) != unused]


def render(firmware, state, temperature, target, layout=None, *, power=None, wattage=None, sound=True, iron=None):
    """Emulate the firmware drawing one screen. `iron` is the address of the iron-type byte
    (from find_iron); without it the firmware shows its default, the T12."""
    layout = layout or locate(firmware)
    from unicorn import (
        UC_ARCH_ARM, UC_HOOK_CODE, UC_HOOK_MEM_WRITE, UC_MODE_MCLASS, UC_MODE_THUMB, Uc,
    )
    from unicorn.arm_const import (
        UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
        UC_ARM_REG_R3, UC_ARM_REG_SP,
    )

    width, height = SIZE
    cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    cpu.mem_map(FLASH, 0x70000)
    cpu.mem_write(FLASH, bytes(firmware))
    cpu.mem_map(0x20000000, 0x20000)
    cpu.mem_map(0x40010000, 0x3000)  # LCD GPIO registers
    cpu.mem_map(0x40000000, 0x1000)  # backlight timer registers
    cpu.mem_map(0, 0x1000)  # Cortex-M flash alias
    cpu.mem_write(0, bytes(firmware[:0x1000]))
    cpu.reg_write(UC_ARM_REG_SP, 0x2001FFF0)
    cpu.reg_write(UC_ARM_REG_LR, FLASH | 1)

    # Renderer inputs: redraw flag, colour-table pointer, active tool, selected
    # temperatures, measured temperature, station status, and display settings.
    tool = 0x20010000  # scratch RAM for the active tool's settings
    cpu.mem_write(layout.display, b"\x01\xff")
    cpu.mem_write(layout.display + 12, struct.pack("<I", FLASH + COLOR_OFFSET))
    cpu.mem_write(layout.tool, struct.pack("<I", tool))
    cpu.mem_write(tool, struct.pack("<HH", target, target))
    cpu.mem_write(layout.wattage, struct.pack("<H", target if wattage is None else wattage))
    cpu.mem_write(layout.temperature, struct.pack("<f", temperature))
    # Heater power in tenths of a percent; drives the left bar and its label.
    cpu.mem_write(layout.power, struct.pack("<i", POWER.get(state, 0) if power is None else power))
    # Buzzer setting: a zero low nibble draws the muted speaker.
    cpu.mem_write(layout.buzzer, b"\x01" if sound else b"\x00")
    if layout.language is not None:
        cpu.mem_write(layout.language, b"\x01")  # English
    if iron is not None:
        cpu.mem_write(iron, bytes([IRON]))
    if state in FAULTS:
        # Any non-zero fault code switches the renderer to its fault screen.
        cpu.mem_write(layout.fault, bytes([FAULTS[state]]))
    else:
        cpu.mem_write(layout.status, bytes([state]))

    frame = bytearray(width * height * 2)
    window = None
    high_byte = None
    full_window = False
    drawn = 0

    def lcd_window(uc, _address, _size, _user):
        nonlocal window, high_byte, full_window
        if high_byte is not None:
            raise ValueError("firmware ended an LCD window midway through a pixel")
        x0, y0, x1, y1 = (uc.reg_read(reg) for reg in (
            UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3,
        ))
        full_window |= (x0, y0, x1, y1) == (0, 0, width - 1, height - 1)
        window = [x0, x1, y1, x0, y0]
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def lcd_data(_uc, _access, _address, _size, value, _user):
        nonlocal high_byte, drawn
        if window is None:
            raise ValueError("firmware sent LCD pixel data outside a window")
        if high_byte is None:
            high_byte = value & 255
            return
        x0, x1, y1, x, y = window
        if y <= y1 and x < width and y < height:
            offset = (width * y + x) * 2
            frame[offset:offset + 2] = bytes((high_byte, value & 255))
            drawn += 1
        window[3] = x + 1 if x < x1 else x0
        window[4] = y if x < x1 else y + 1
        high_byte = None

    cpu.hook_add(UC_HOOK_CODE, lcd_window, begin=layout.window, end=layout.window)
    cpu.hook_add(UC_HOOK_MEM_WRITE, lcd_data, begin=LCD_GPIO_DATA, end=LCD_GPIO_DATA)
    cpu.emu_start(layout.draw | 1, FLASH, timeout=10_000_000, count=10_000_000)
    if cpu.reg_read(UC_ARM_REG_PC) != FLASH or high_byte is not None:
        raise ValueError("firmware did not finish rendering the screen")
    if not full_window or drawn < width * height:
        raise ValueError("firmware did not draw a complete frame")
    return bytes(frame)


def png_data(pixels):
    from PIL import Image

    rgb = bytes(channel for (pixel,) in struct.iter_unpack(">H", pixels)
                for channel in rgb888(pixel))
    png = io.BytesIO()
    Image.frombytes("RGB", SIZE, rgb).save(png, format="PNG")
    return base64.b64encode(png.getvalue()).decode("ascii")


def page(packages, temperature, target):
    controls = []
    panels = []
    styles = []
    for state, label in enumerate(STATES):
        checked = " checked" if state == 0 else ""
        controls.append(
            f'<input type="radio" name="state" id="state-{state}"{checked}>'
            f'<label for="state-{state}">{label}</label>'
        )
        images = []
        for name, firmware in packages:
            data = png_data(render(firmware, state, temperature, target))
            images.append(
                f'<figure><img width="320" height="240" src="data:image/png;base64,{data}" '
                f'alt="{label} screen"><figcaption>{html.escape(name)}</figcaption></figure>'
            )
        panels.append(f'<section class="panels" id="panel-{state}">' + "".join(images) + "</section>")
        styles.append(f"#state-{state}:checked ~ #panel-{state} {{ display: flex; }}")
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Geeboon TC22 · Firmware preview</title>
<style>
  :root {{ color-scheme: dark; font: 17px system-ui; background: #11151a; color: #eef3f8; }}
  body {{ max-width: 810px; margin: auto; padding: 36px 20px; }}
  h1 {{ margin-bottom: 8px; }} p, figcaption {{ color: #bfccd7; }}
  fieldset {{ padding: 20px; border: 1px solid #495462; border-radius: 12px; }}
  input {{ position: absolute; opacity: 0; }}
  label {{ display: inline-block; padding: 8px 12px; margin: 0 6px 8px 0;
           border: 1px solid #607081; border-radius: 6px; cursor: pointer; }}
  input:checked + label {{ background: #9de8fa; color: #10171c; border-color: #9de8fa; }}
  input:focus-visible + label {{ outline: 2px solid white; outline-offset: 2px; }}
  .panels {{ display: none; flex-wrap: wrap; gap: 18px; margin-top: 14px; }}
  figure {{ margin: 0; max-width: 100%; }} figcaption {{ margin-top: 6px; overflow-wrap: anywhere; }}
  img {{ max-width: 100%; height: auto; image-rendering: pixelated; border: 1px solid #495462; }}
  {''.join(styles)}
</style>
<main>
  <h1>Geeboon TC22</h1>
  <p>Firmware display preview · Simulated tip: {temperature} °C · Setpoint: {target} °C</p>
  <fieldset><legend>Simulated station state</legend>{''.join(controls)}{''.join(panels)}</fieldset>
  <p>Screen pixels are drawn by the firmware. This preview does not connect to or control the iron.</p>
</main>
</html>
"""


def supported_package(path):
    """Load a firmware package and confirm the preview can drive its renderer.

    Listed stock builds were each verified when added, so they only need the
    (fast) address search. Any other build is fully verified with test renders
    first, which takes several seconds. Returns (label, firmware, version).
    """
    firmware, version = load_package(path.read_bytes(), path.name)
    return f"{path.name} (firmware {version})", firmware, version


def load_package(data, filename):
    """Like supported_package, for bytes (e.g. a dropped file). Returns (firmware, version)."""
    try:
        firmware, version = parse_base(data, Path(filename).suffix.lower(), require_known=False)
        if version is None:
            verify_layout(firmware)
            version = "unlisted build"
    except ValueError as error:
        raise ValueError(f"This doesn't look like TC22/HC24 firmware ({error}).") from error
    else:
        locate(firmware)
    return firmware, version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, help="stock TC22/HC24 BIN or GBN")
    parser.add_argument("output", type=Path, help="new standalone HTML file")
    parser.add_argument("--compare", type=Path, help="second BIN or GBN to compare")
    parser.add_argument("--temperature", type=int, default=300)
    parser.add_argument("--target", type=int, default=320)
    args = parser.parse_args()
    try:
        from unicorn import UcError
        from PIL import Image  # noqa: F401 — check before starting the renders
    except ImportError:
        parser.exit(1, "Install the preview dependencies: python3 -m pip install unicorn Pillow\n")
    try:
        if args.output.suffix.lower() != ".html":
            raise ValueError("output filename must end in .html")
        if not 0 <= args.temperature <= 480 or not 100 <= args.target <= 480:
            raise ValueError("use a tip temperature of 0–480 and a target of 100–480 °C")
        paths = [args.package, args.compare] if args.compare else [args.package]
        preview = page([supported_package(path)[:2] for path in paths], args.temperature, args.target)
        with args.output.open("x", encoding="utf-8") as output:
            output.write(preview)
    except (OSError, ValueError, UcError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
